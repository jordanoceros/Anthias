const fs = require('node:fs')
const path = require('node:path')
const {createHash} = require('node:crypto')
const {execFileSync} = require('node:child_process')
const {finished} = require('node:stream/promises')
const {Client, utils} = require('ssh2')
const sdk = require('balena-sdk').getSdk()
const state = f => path.join(process.env.STATE, f)
const devices = ['Break Room', 'Lobby']
const hashes = [
  'b2a5674435f458711bf805fce583e3a3943a45dd39f5e051ecfe64e983ce0677',
  'db395a6462742cf3cea6a4a344787c3eccaf3487b8b8d6aaf665988ddcab15f8'
]
const fleets = ['it71/anthias-pi3', 'it71/anthias-pi5']
const pause = ms => new Promise(r => setTimeout(r, ms))
const info = s => {
  console.log(s)
  fs.appendFileSync(process.env.GITHUB_STEP_SUMMARY, s+'\n\n')
}
const requireOk = (v,msg) => { if(!v) throw new Error(msg) }
const read = async query => (await sdk.request.send({
  method:'GET',baseUrl: await sdk.settings.get('apiUrl'),url:'/v7/'+query
})).body.d
const id = x => x?.__id
const get = f => JSON.parse(fs.readFileSync(state(f)))
const save = (f,x) => fs.writeFileSync(state(f),JSON.stringify(x),{mode:0o600})
const plan = get('plan.json')
const dry = process.env.MODE === 'check'
let phase = 'authentication'
let username
async function inventory(){
  const apps = await Promise.all(fleets.map(f=>sdk.models.application.get(f)))
  const rows = await read('device?$filter=belongs_to__application eq '+apps[0].id+' or belongs_to__application eq '+apps[1].id+
    '&$select=uuid,ip_address,is_web_accessible,belongs_to__application,is_online,overall_status,is_running__release,is_pinned_on__release,should_be_running__release')
  requireOk(rows.length===2,'Unexpected fleet membership')
  return hashes.map(hash=>{
    const d = rows.find(r=>createHash('sha256').update(r.uuid).digest('hex')===hash)
    requireOk(d && id(d.belongs_to__application)===apps[0].id && d.is_online && d.ip_address && d.is_web_accessible,'Unexpected or offline device')
    return {uuid:d.uuid,ip:d.ip_address,online:d.overall_status==='operational',pin:id(d.is_pinned_on__release)||null,
      running:id(d.is_running__release),target:id(d.should_be_running__release)}
  })
}
async function cleanup(){
  if(!fs.existsSync(state('key-id'))) return
  await sdk.models.key.remove(get('key-id'))
  fs.unlinkSync(state('key-id'))
}
async function withSSH(fn){
  const pair = utils.generateKeyPairSync('ed25519')
  const key = await sdk.models.key.create('Anthias temporary '+process.env.GITHUB_RUN_ID,pair.public)
  save('key-id',key.id)
  try {
    await pause(4000)
    await fn((uuid,cmd,file)=>new Promise((resolve,reject)=>{
      const c = new Client(), chunks = []
      const timer = setTimeout(()=>done(Error('SSH timeout')), 45*60000)
      function done(err){
        clearTimeout(timer)
        c.end()
        if(err) reject(err)
        else resolve(Buffer.concat(chunks).toString().trim())
      }
      c.on('error',done).on('ready',()=>c.exec('host '+uuid+' '+cmd,(err,stream)=>{
        if(err) return done(err)
        stream.stderr.resume()
        let output
        if(file){
          const out=fs.createWriteStream(file,{flags:'wx',mode:0o600})
          output=finished(out)
          output.catch(done)
          stream.pipe(out)
        } else stream.on('data',d=>chunks.push(d))
        stream.on('close',async code=>{
          if(code) return done(Error('Remote command failed'))
          try { await output; done() } catch(e){done(e)}
        })
      })).connect({host:'ssh.balena-devices.com',username,privateKey:pair.private,keepaliveInterval:12000,
        algorithms:{serverHostKey:['ssh-ed25519']},
        hostVerifier:k=>k.toString('base64')==='AAAAC3NzaC1lZDI1NTE5AAAAIG80GholVdACDYXvQ8qziiEgCYu4lg2qEpA28YCfPcEI'})
    }))
  } finally { await cleanup() }
}
async function snapshot(exec,uuid,step,file){
  const cid=await exec(uuid,'balena ps -q --filter name=anthias-server')
  requireOk(/^[0-9a-f]{12}$/.test(cid),'No unique server')
  const py=fs.readFileSync(path.join(__dirname,'snapshot.py')).toString('base64')
  const data=await exec(uuid,'echo '+py+' | base64 -d | balena exec -i '+cid+' python - '+step+' '+plan.version,file)
  if(file) return
  const m=JSON.parse(data)
  requireOk(m.count>0 && m.files>0 && m.media && m.playlist,'Invalid inventory')
  return m
}
async function web(uuid){
  const u=await sdk.models.device.getDeviceUrl(uuid)
  const page=await fetch(new URL('/',u),{signal:AbortSignal.timeout(30000)})
  requireOk(page.ok && new URL(page.url).origin===new URL(u).origin && (await page.text()).toLowerCase().includes('anthias'),'Web page unavailable')
  const api=await fetch(new URL('/api/v2/assets',u),{redirect:'manual',signal:AbortSignal.timeout(30000)})
  requireOk([200,302].includes(api.status),'Invalid API response')
  return [u,new URL(page.url).pathname,api.status,api.headers.get('location')||'']
}
async function prepare(){
  phase='checking device identities and current releases'
  const list=await inventory()
  for(const d of list){
    requireOk(d.online && !d.pin && d.running===d.target && d.running===list[0].running,'Pending rollout or pinned player')
  }
  for(const f of fleets){
    const app=await sdk.models.application.get(f)
    const [r]=await read('release('+id(app.should_be_running__release)+')?$select=status,raw_version')
    requireOk(r.status==='success' && r.raw_version.split('+')[0]===plan.current,'Fleet differs from fork')
  }
  await withSSH(async exec=>{
    for(const [i,d] of list.entries()){
      phase=devices[i]+' web and inventory checks'
      d.web=await web(d.uuid)
      d.manifest=await snapshot(exec,d.uuid,dry?'check':'before')
      if(!dry){
        phase=devices[i]+' encrypted export'
        const file=state('screen-'+i+'.tar')
        await snapshot(exec,d.uuid,'export',file)
        execFileSync('python3',[path.join(__dirname,'seal.py'),'seal',file,JSON.stringify(d.manifest)],{stdio:'pipe'})
      }
      info(devices[i]+(dry?' access and inventory verified.':' recovery copy verified and encrypted.'))
    }
  })
  save('players.json',list)
}
function validate(r,board){
  const s=r.composition.services
  const names=['anthias-server','anthias-viewer','anthias-celery','redis','anthias-wifi-connect','anthias-caddy']
  requireOk(r.status==='success' && !r.is_invalidated && !r.known_issue_list?.length && Object.keys(s).length===names.length,'Unexpected release')
  requireOk(r.contract.assets.logo.data.url.endsWith('/.balena/anthias-icon-512.png'),'Missing logo')
  for(const n of names){
    const source=n==='redis'?'anthias-redis':n==='anthias-celery'?'anthias-server':n
    const image=n==='anthias-wifi-connect'?'ghcr.io/screenly-labs/wifi-connect:2026.11.2':'ghcr.io/screenly/'+source+':'+plan.image+'-'+board
    const volume=n==='redis'?'redis-data:/var/lib/redis':n==='anthias-caddy'?'anthias-caddy-data:/data':'resin-data:/data'
    requireOk(s[n]?.image===image && s[n].volumes.includes(volume),'Unexpected image or mount for '+n)
  }
  requireOk(JSON.stringify(s['anthias-server'].command).includes('.pre-upgrade-'+plan.version),'Missing snapshot hook')
}
async function build(board,fleet){
  phase='building '+board
  const dir=state(board)
  fs.mkdirSync(dir)
  const src=fs.readFileSync(state('candidate/docker-compose.balena.yml.tmpl'),'utf8')
  const compose=src.replaceAll('${BOARD}',board).replaceAll('${GIT_SHORT_HASH}',plan.image).replaceAll('${SHM_SIZE}','256mb')
  requireOk(!compose.includes('${'),'Unresolved compose variable')
  fs.writeFileSync(path.join(dir,'docker-compose.yml'),compose)
  const manifest=fs.readFileSync('balena.yml','utf8').replace(/^version:.*$/gm,'')
  fs.writeFileSync(path.join(dir,'balena.yml'),manifest+'\nversion: '+plan.version.split('.').map(Number).join('.')+'\n')
  const job=process.env.GITHUB_RUN_ID
  const note='[View Anthias logo](https://raw.githubusercontent.com/jordanoceros/Anthias/'+plan.head+'/.balena/anthias-icon-512.png) · [Source](https://github.com/jordanoceros/Anthias/commit/'+plan.head+')'
  execFileSync('balena',['push',fleet,'--source',dir,'--note',note,'--release-tag','anthias-build',job],{stdio:'pipe',timeout:1800000,maxBuffer:16000000})
  const app=await sdk.models.application.get(fleet)
  const rid=id(app.should_be_running__release)
  const r=await sdk.models.release.get(rid)
  requireOk(r.note===note && id(r.belongs_to__application)===app.id,'Release target changed')
  validate(r,board)
  await sdk.models.release.asset.upload({release:rid,asset_key:'logo',asset:path.resolve('.balena/anthias-icon-512.png')})
  info(board+' release verified with persistent data and logo.')
  return rid
}
async function waitFor(label,minutes,fn){
  phase=label
  const deadline=Date.now()+minutes*60000
  while(Date.now()<deadline){
    try{if(await fn()) return}catch{}
    await pause(20000)
  }
  throw Error('Timed out')
}
async function deploy(){
  requireOk(!dry,'Check mode')
  const list=get('players.json')
  const old=list[0].running
  async function verify(versions,pins){
    const now=await inventory()
    for(const [i,d] of now.entries()){
      const orig=list[i]
      requireOk(d.online && d.uuid===orig.uuid && d.ip===orig.ip && d.running===versions[i] &&
        d.target===versions[i] && d.pin===pins[i],'Unexpected state, address or pin')
    }
  }
  phase='holding original releases'
  await verify([old,old],[null,null])
  await sdk.models.device.pinToRelease(list.map(d=>d.uuid),old)
  await verify([old,old],[old,old])
  await build('pi5',fleets[1])
  const target=await build('pi3',fleets[0])
  const versions=[old,old]
  for(const [i,d] of list.entries()){
    const room=devices[i]
    phase=room+' preflight'
    await verify(versions,versions)
    await withSSH(async exec=>{
      requireOk(JSON.stringify(await snapshot(exec,d.uuid,'check'))===JSON.stringify(d.manifest),'Playlist changed during maintenance')
    })
    const start=Date.now()
    await sdk.models.device.pinToRelease(d.uuid,target)
    versions[i]=target
    await waitFor(room+' installation and playback',100,async()=>{
      await verify(versions,versions)
      const logs=(await sdk.logs.history(d.uuid,{count:1000})).filter(x=>x.timestamp>=start)
      const k=logs.findIndex(x=>x.message.includes('Pre-upgrade snapshot: '+d.manifest.count+' asset rows'))
      if(k<0)return false
      const msgs=logs.slice(k).map(x=>x.message)
      const count=msgs.filter(x=>x.includes('Showing asset ')).length
      if(count<2 || msgs.filter(x=>x.includes('Playing video for')).length<2 ||
         msgs.filter(x=>x.includes('gst_fbdev_player: INFO source')).length<2)return false
      return JSON.stringify(await web(d.uuid))===JSON.stringify(d.web)
    })
    phase=room+' database and media comparison'
    await withSSH(async exec=>{
      requireOk(JSON.stringify(await snapshot(exec,d.uuid,'after'))===JSON.stringify(d.manifest),'Data changed')
    })
    info(room+' verified. Addresses, access, schedules, media and video playback checked.')
  }
  phase='restoring fleet tracking'
  await verify(versions,versions)
  for(const d of list){
    requireOk(id((await sdk.models.application.get(fleets[0])).should_be_running__release)===target,'Unexpected fleet release')
    await sdk.models.device.trackApplicationRelease(d.uuid)
  }
  await verify(versions,[null,null])
  info('Both displays running Anthias '+plan.version+'. Normal fleet tracking restored.')
}
async function main(){
  await sdk.auth.loginWithToken(process.env.BALENA_TOKEN)
  username=(await sdk.auth.whoami()).username
  if(process.argv[2]==='cleanup')return cleanup()
  if(process.argv[2]==='prepare'){
    if(dry)for(const [i,f] of fleets.entries()){
      const app=await sdk.models.application.get(f)
      validate(await sdk.models.release.get(id(app.should_be_running__release)),i?'pi5':'pi3')
    }
    return prepare()
  }
  if(process.argv[2]==='deploy')return deploy()
  throw Error('Unknown mode')
}
main().catch(e=>{
  // Never publish device URLs, playlists, credentials or raw service logs.
  info('Stopped during '+phase+' ('+e.name+(Number.isInteger(e.statusCode)?' '+e.statusCode:'')+'). Inspect the fleet before retrying.')
  process.exitCode=1
})
