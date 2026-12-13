"""Windows Anthias release operator. Run py -3 anthias_update.py --help.

check previews versions. update selects components and runs an approved plan
now. prepare and queue schedule a single interactive Friday run. apply resumes
that window. setup uses balena CLI's matching SDK or installs it with npm.
There is no recurring job. App releases require Git for Windows
authenticated for push to jordanoceros/Anthias, Python 3.11+, and balena access.
Use Anthias Settings > Get backup when prompted. Keep the workstation awake,
signed in and available at the maintenance window. State and private backups
are stored under %LOCALAPPDATA%/AnthiasReleaseOperator, outside the Git repo.
"""
import argparse
import datetime as dt
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import quote, urlsplit, unquote
from urllib.request import Request, urlopen

FORK = "jordanoceros/Anthias"
UPSTREAM = "Screenly/Anthias"
FLEETS = {"it71/anthias-pi3": "pi3", "it71/anthias-pi5": "pi5"}
WF = ".github/workflows/balena-deploy.yml"
ROOT = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AnthiasReleaseOperator"
STATE = ROOT / "active.json"
TOKEN = None
COMPONENTS = ("os", "supervisor", "app")
SDK_DIR = ROOT / "sdk"
SDK_VERSION = "23.4.0"
CLI = Path.home() / "AppData/Local/Programs/balena-cli"

def bundled_sdk():
    meta = CLI / "node_modules/balena-sdk/package.json"
    return (CLI / "bin/node.exe").is_file() and meta.is_file() and json.loads(meta.read_text(encoding="utf8"))["version"] == SDK_VERSION

# Use balena's board-specific HUP eligibility rules and its managed release
# operations. dataDirectory:false keeps the SDK session token in memory.
SDK_JS = r"""
const fs = require('node:fs');
async function main() {
    const q = JSON.parse(fs.readFileSync(0, 'utf8'));
    const sdk = require('balena-sdk').getSdk({dataDirectory:false});
    await sdk.auth.loginWithToken(q.token);
    const model = sdk.models.device;
    const os = sdk.models.os;
    const d = await model.get(q.uuid, {
        $select:['uuid','os_version','os_variant','supervisor_version','is_online',
                 'should_be_operated_by__release','should_be_managed_by__release'],
        $expand:{is_of__device_type:{$select:['slug','is_of__cpu_architecture']}}
    });
    const board = d.is_of__device_type[0];
    const current = model.getOsVersion(d);
    const clean = v => v.replace(/^balenaOS\s+|^v|\.(dev|prod)$/g,'');
    if (!current || !d.supervisor_version) throw Error('Device version unavailable');
    const proposed = {};
    if (q.parts.includes('os')) {
        const channel = parseInt(clean(current)) >= 2018 ? 'esr' : 'default';
        const info = await os.getSupportedOsUpdateVersions(board.slug,current,{osType:channel,includeDraft:false});
        const target = info.recommended;
        if (target && clean(target) !== clean(current)) {
            const kind = await os.getOsUpdateType(board.slug,current,target);
            if (!['balenahup','resinhup12','resinhup11'].includes(kind))
                throw Error('OS update requires '+kind+'; stopped to protect device data');
            proposed.os = {version:target, from:current, pin:d.should_be_operated_by__release?.__id ?? null};
        }
    }
    if (q.parts.includes('supervisor')) {
        const arch = board.is_of__cpu_architecture.__id;
        const available = await os.getSupervisorReleasesForCpuArchitecture(arch);
        const latest = available.find(r => /^\d+\.\d+\.\d+$/.test(r.raw_version) && !r.known_issue_list?.length);
        if (!latest) throw Error('No stable Supervisor target for '+board.slug);
        const now = d.supervisor_version.replace(/^v/,'');
        if (!/^\d+\.\d+\.\d+$/.test(now)) throw Error('Review nonstandard Supervisor version '+now);
        const old = now.split('.').map(Number), next = latest.raw_version.split('.').map(Number);
        const k = next.findIndex((n,i)=>n !== old[i]);
        if (k >= 0 && next[k] > old[k]) {
            if (parseInt(clean(current)) < 2 || /^2\.([0-9]|10|11)\./.test(clean(current)))
                throw Error('Independent Supervisor updates require balenaOS 2.12 or later');
            proposed.supervisor = {version:latest.raw_version,id:latest.id,from:now,pin:d.should_be_managed_by__release?.__id ?? null};
        }
    }
    if (q.action === 'start') {
        const p = proposed[q.part];
        if (!d.is_online || !p || p.version !== q.target.version || p.from !== q.target.from ||
            p.pin !== q.target.pin || (q.part === 'supervisor' && p.id !== q.target.id))
            throw Error('Device or target changed; review before starting');
        if (q.part === 'os') await model.pinToOsRelease(q.uuid,p.version);
        else await model.pinToSupervisorRelease(q.uuid,p.id);
    }
    console.log(JSON.stringify({os:current,supervisor:d.supervisor_version,proposed}));
}
main().catch(e => {console.error(e.message);process.exitCode=1;});
"""

def setup_sdk():
    if bundled_sdk():
        print("Using balena CLI's bundled Node and SDK",SDK_VERSION)
        return
    npm = shutil.which("npm.cmd")
    require(npm, "Install Node.js 24 LTS with npm, then rerun setup.")
    SDK_DIR.mkdir(parents=True, exist_ok=True)
    subprocess.run([npm,"install","--ignore-scripts","--no-audit","--no-fund",
                    "--save-exact","balena-sdk@"+SDK_VERSION],cwd=SDK_DIR,check=True)

def sdk(uuid, parts, action="plan", part=None, target=None):
    directory = CLI if bundled_sdk() else SDK_DIR
    node = str(CLI / "bin/node.exe") if directory == CLI else shutil.which("node")
    require(node and (directory/"node_modules/balena-sdk/package.json").exists(),
            "Run the script's setup command once with Node.js 24 LTS installed.")
    request = dict(token=TOKEN,uuid=uuid,parts=parts,action=action,part=part,target=target)
    result = subprocess.check_output([node,"-e",SDK_JS],input=json.dumps(request),
                                     text=True,cwd=directory,timeout=180)
    return json.loads(result)

def selection(value):
    if not value:
        value=input("Components [Enter = yes to all; or type os, supervisor, app]: ").strip()
    parts = list(COMPONENTS) if value.lower() in ("","all","yes","y") else [v.strip().lower() for v in value.split(",")]
    require(set(parts)<=set(COMPONENTS),"Choose all or a comma-separated subset of os,supervisor,app.")
    return [part for part in COMPONENTS if part in parts]

def planned_prepare(s,tag,requested):
    if s:
        require(not requested or selection(requested)==s.get("selection",["app"]),"Resume the existing selection.")
        if s["phase"]=="prepare": prepare(s,tag)
        return
    parts=selection(requested)
    if "app" in parts:
        _,_,choices=candidates()
        if choices:
            tag=tag or max(choices)
            require(tag in choices,"Choose an eligible Anthias milestone.")
            s["selection"]=parts
            prepare(s,tag)
            return
        require(not tag,"Requested Anthias tag is not eligible.")
        parts.remove("app")
    if not parts:
        print("No eligible component update.")
        return
    require(not tag,"An app tag requires selecting app.")
    label="Platform maintenance ("+", ".join(parts)+")"
    require(input(label+". Prepare this plan? [y/N] ").strip().lower() in ("y","yes"),"Approval withheld.")
    s.update(selection=parts,phase="approved",commit="platform-"+str(time.time_ns()),
             tag=label,devices={},releases={})
    save(s)

def require(ok, message):
    if not ok:
        raise RuntimeError(message)

def api(url, data=None, method=None):
    headers = {"User-Agent": "AnthiasReleaseOperator", "Content-Type": "application/json"}
    if url.startswith("https://api.balena-cloud.com/"):
        headers["Authorization"] = "Bearer " + TOKEN
    elif url.startswith("https://api.github.com/") and os.getenv("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    request = Request(url, headers=headers, method=method,
                      data=None if data is None else json.dumps(data).encode())
    with urlopen(request, timeout=45) as response:
        body = response.read()
    return json.loads(body) if body else None

def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

def gh(repo, path):
    return api(f"https://api.github.com/repos/{repo}/{path}")

def branch():
    return gh(FORK, "branches/master")["commit"]["sha"]

def save(s):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=2), encoding="utf8")
    os.replace(tmp, STATE)

def candidates():
    import base64
    head = branch()
    raw = gh(FORK, f"contents/{WF}?ref={head}")
    wf = base64.b64decode(raw["content"]).decode()
    pin = re.search(r"--short-hash ([a-f0-9]{7,40})\b", wf)
    require(pin, "Could not identify the deployed image pin in the fork workflow.")
    meta = gh(UPSTREAM, "contents/pyproject.toml?ref=" + pin[1])
    current = re.search(r'^version = "([\d.]+)"', base64.b64decode(meta["content"]).decode(), re.M)[1]
    releases = gh(UPSTREAM, "releases?per_page=100")
    choices = []
    for r in releases:
        tag = r["tag_name"]
        if not (r["draft"] or r["prerelease"]) and re.fullmatch(r"v\d{4}\.(0[1-9]|1[0-2])\.0", tag):
            if tuple(map(int, tag[1:].split("."))) > tuple(map(int, current.split("."))):
                choices.append(tag)
    print("Current fork image version:", current, "| eligible stable milestones:", ", ".join(sorted(choices)) or "none")
    return head, pin[1], choices

def prepare_release_icon(repo):
    source = repo / "website/static/img/anthias-icon.svg"
    icon = ".balena/anthias-icon-512.png"
    dest = repo / icon
    dest.parent.mkdir(exist_ok=True)
    ps("""
Add-Type -AssemblyName PresentationCore,WindowsBase
$svg = ([xml][IO.File]::ReadAllText($env:ANTHIAS_SVG)).DocumentElement
$drawing = [Windows.Media.DrawingGroup]::new()
$ctx = $drawing.Open()
foreach ($p in $svg.ChildNodes) {
    if ($p.LocalName -ne 'path' -or $p.Attributes.Count -ne 2) { throw 'Review changed Anthias SVG structure.' }
    $color = [Windows.Media.ColorConverter]::ConvertFromString($p.GetAttribute('fill'))
    $ctx.DrawGeometry([Windows.Media.SolidColorBrush]::new($color), $null, [Windows.Media.Geometry]::Parse('F1 '+$p.GetAttribute('d')))
}
$ctx.Close()
$box = [Windows.Rect]::Parse($svg.GetAttribute('viewBox'))
$scale = 512 / [Math]::Max($box.Width, $box.Height)
$visual = [Windows.Media.DrawingVisual]::new()
$ctx = $visual.RenderOpen()
$ctx.PushTransform([Windows.Media.TranslateTransform]::new((512-$box.Width*$scale)/2-$box.X*$scale,(512-$box.Height*$scale)/2-$box.Y*$scale))
$ctx.PushTransform([Windows.Media.ScaleTransform]::new($scale,$scale))
$ctx.DrawDrawing($drawing)
$ctx.Close()
$bitmap = [Windows.Media.Imaging.RenderTargetBitmap]::new(512,512,96,96,[Windows.Media.PixelFormats]::Pbgra32)
$bitmap.Render($visual)
$png = [Windows.Media.Imaging.PngBitmapEncoder]::new()
$png.Frames.Add([Windows.Media.Imaging.BitmapFrame]::Create($bitmap))
$stream = [IO.File]::Create($env:ANTHIAS_PNG)
try { $png.Save($stream) } finally { $stream.Dispose() }
""", dict(os.environ, ANTHIAS_SVG=str(source.resolve()), ANTHIAS_PNG=str(dest.resolve())))
    manifest = repo / "balena.yml"
    original = manifest.read_text(encoding="utf8")
    url = f"https://raw.githubusercontent.com/{FORK}/master/{icon}"
    updated, count = re.subn(r'(?m)(^  logo:\n    type: "blob\.asset"\n    data:\n      url: )"[^"\n]+"',
                             lambda m: m[1] + '"' + url + '"', original)
    require(count == 1, "Review the changed logo section of balena.yml.")
    manifest.write_text(updated, encoding="utf8")
    return icon

def prepare(s, tag):
    if not s.get("phase"):
        head, old, choices = candidates()
        if not choices:
            return
        require(tag in choices, "Choose an eligible tag with prepare --tag vYYYY.MM.0")
        commit = gh(UPSTREAM, "commits/" + tag)["sha"]
        s.update(tag=tag, old=old, base=head, upstream=commit, devices={}, releases={},
                 repo=str(ROOT / (tag + "-" + head[:8] + "-" + str(time.time_ns()))), phase="prepare")
        save(s)
    require(s["phase"] == "prepare" and tag in (None, s["tag"]), "An approved or different release is already pending.")
    repo = Path(s["repo"])
    if not repo.exists():
        subprocess.run(["git","clone","--no-tags","https://github.com/"+FORK+".git",str(repo)], check=True)
    if not s.get("merge_started"):
        git(repo, "checkout", "--detach", s["base"])
        git(repo, "fetch", "--no-tags", "https://github.com/"+UPSTREAM+".git","refs/tags/"+s["tag"])
        require(git(repo,"rev-parse","FETCH_HEAD^{commit}")==s["upstream"], "Upstream tag moved.")
        result = subprocess.run(["git","-C",str(repo),"merge","--no-ff","--no-commit",s["upstream"]])
        require((repo/".git/MERGE_HEAD").exists(), "Git could not begin the merge. Check your Git identity and retry.")
        s["merge_started"]=True
        save(s)
    require(git(repo,"rev-parse","HEAD")==s["base"] and git(repo,"rev-parse","MERGE_HEAD")==s["upstream"],"Unexpected local merge parents.")
    git(repo,"restore","--source="+s["base"],"--staged","--worktree","--",".github/workflows")
    conflicts = git(repo,"diff","--name-only","--diff-filter=U")
    require(not conflicts, f"Resolve these fork conflicts in {repo}, git add the resolved files, then rerun prepare. Leave the merge uncommitted.\n{conflicts}")
    workflow = repo/WF
    text = workflow.read_text(encoding="utf8")
    require(text.count("--short-hash "+s["old"])==1, "Workflow pin format changed.")
    workflow.write_text(text.replace("--short-hash "+s["old"],"--short-hash "+s["upstream"][:7])
                        .replace("published v"+version_from_git(repo,s["old"])+" images","published "+s["tag"]+" images"),encoding="utf8")
    compose=repo/"docker-compose.balena.yml.tmpl"
    tmpl=compose.read_text(encoding="utf8")
    old_snapshot=".pre-upgrade-"+version_from_git(repo,s["old"])
    new_snapshot=".pre-upgrade-"+s["tag"][1:]
    require(old_snapshot in tmpl or new_snapshot in tmpl, "Pre-migration snapshot hook changed. Review the merge.")
    compose.write_text(tmpl.replace(old_snapshot,new_snapshot),encoding="utf8")
    for svc, mount in [("anthias-server","resin-data:/data"),("anthias-viewer","resin-data:/data"),("anthias-celery","resin-data:/data"),("redis","redis-data:/var/lib/redis")]:
        block=re.search(r"^  "+svc+r":\n(.*?)(?=^  [\w-]+:|^volumes:|\Z)",tmpl,re.M|re.S)
        require(block and "- "+mount in block[1],"Persistent mount changed for "+svc)
    require("src.backup(copy)" in tmpl and "shutil.copytree(media" in tmpl, "Review the asset recovery hook before deployment.")
    icon = prepare_release_icon(repo)
    git(repo,"add","--",WF,compose.name,"balena.yml",icon)
    require(not git(repo,"diff","--name-only"),"Stage remaining intended changes before approval.")
    git(repo,"diff","--cached","--check",s["upstream"])
    print(git(repo,"diff","--cached","--stat",s["upstream"]))
    print("Review release notes: https://github.com/"+UPSTREAM+"/releases/tag/"+s["tag"])
    print("Review the staged fork differences with git diff --cached "+s["upstream"]+" in",repo)
    require(input("Type APPROVE "+s["tag"]+" to approve this merge: ").strip()=="APPROVE "+s["tag"],"Approval withheld.")
    git(repo,"commit","-m","Deploy approved Anthias "+s["tag"]+" to balena fleets")
    s.update(commit=git(repo,"rev-parse","HEAD"),phase="approved")
    save(s)
    print("Approved locally. Run queue to schedule or apply at Friday 6 AM Eastern.")

def version_from_git(repo, ref):
    return re.search(r'^version = "([\d.]+)"',git(repo,"show",ref+":pyproject.toml"),re.M)[1]

def ps(script, env=None):
    return subprocess.check_output(["powershell.exe","-NoProfile","-Command","$ErrorActionPreference='Stop';"+script],
                                   env=env,text=True).strip()

def eastern():
    return dt.datetime.fromisoformat(ps("[TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow,'Eastern Standard Time').ToString('yyyy-MM-ddTHH:mm:ss')"))

def window():
    now=eastern()
    require(now.weekday()==4 and now.hour==6, "Start the deployment Friday between 6:00 and 6:59 a.m. Eastern. Use queue beforehand.")

def queue(s):
    require(s.get("commit"),"Prepare and approve a release before queuing it.")
    now=eastern()
    when=(now+dt.timedelta(days=(4-now.weekday())%7)).replace(hour=6,minute=0,second=0,microsecond=0)
    if when<=now:
        when+=dt.timedelta(days=7)
    env=dict(os.environ, ANTHIAS_WHEN=when.isoformat(), ANTHIAS_TOOL=str(Path(__file__).resolve()),
             ANTHIAS_PY=sys.executable, ANTHIAS_APPROVED=s["commit"])
    ps("""
$d=[datetime]::SpecifyKind([datetime]::Parse($env:ANTHIAS_WHEN),'Unspecified')
$utc=[TimeZoneInfo]::ConvertTimeToUtc($d,[TimeZoneInfo]::FindSystemTimeZoneById('Eastern Standard Time'))
$a=New-ScheduledTaskAction -Execute $env:ANTHIAS_PY -Argument ('"'+$env:ANTHIAS_TOOL+'" apply --approved '+$env:ANTHIAS_APPROVED)
$t=New-ScheduledTaskTrigger -Once -At $utc.ToLocalTime()
Register-ScheduledTask -TaskName 'Anthias approved Friday release' -Action $a -Trigger $t -User ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -Force | Out-Null
""",env)
    print("One interactive run scheduled for",when,"Eastern. Stay signed in and available for the device backup and playback prompts.")

def bal(path, **kwargs):
    return api("https://api.balena-cloud.com/v7/"+path,**kwargs)

def rows(table, filt, fields):
    result=bal(table+"?$filter="+quote(filt)+"&$select="+fields)
    require(not result.get("__next") and not result.get("nextLink"),"Inventory pagination requires review.")
    return result["d"]

def rid(item,key):
    return (item.get(key) or {}).get("__id")

def device(i):
    return bal(f"device({int(i)})?$select=id,device_name,uuid,ip_address,is_web_accessible,is_online,overall_status,is_pinned_on__release,is_running__release,should_be_running__release,belongs_to__application")["d"][0]

def setpin(i, release):
    bal(f"device({int(i)})",data={"is_pinned_on__release":release},method="PATCH")

def until(check, minutes, label):
    end=time.monotonic()+minutes*60
    while True:
        result=check()
        if result: return result
        require(time.monotonic()<end,"Timed out waiting for "+label+". Rerun apply to resume.")
        time.sleep(15)

def inventory(s):
    fleets={}
    ids=set()
    for slug in FLEETS:
        f=rows("application","slug eq '"+slug+"'","id,slug,should_be_running__release")
        require(len(f)==1,"Cannot read fleet "+slug)
        fid=f[0]["id"]
        fleets[slug]=fid
        for item in rows("device",f"belongs_to__application eq {fid}","id,uuid,is_online,is_running__release,is_pinned_on__release,should_be_running__release,device_name"):
            i=str(item["id"])
            ids.add(i)
            if i not in s["devices"]:
                require(s["phase"]=="approved","Fleet membership changed after staging. Review device targets before continuing.")
                prior=rid(item,"is_running__release")
                require(prior and prior==rid(item,"should_be_running__release"),"Device already has another pending deployment: "+item["device_name"])
                s["devices"][i]=dict(uuid=item["uuid"],name=item["device_name"],slug=slug,old=prior,
                                     pin=rid(item,"is_pinned_on__release"),stage="hold")
    require(ids==set(s["devices"]),"Device membership changed. Review the saved rollout.")
    return fleets

def inventory_archive(path):
    media={}
    with tarfile.open(path,"r:gz") as tar, tempfile.TemporaryDirectory() as td:
        db=None
        for member in tar:
            name=member.name.removeprefix("./")
            if not member.isfile(): continue
            if name in (".anthias/anthias.db",".screenly/screenly.db"):
                require(db is None,"Ambiguous playlist database in archive.")
                db=Path(td)/"playlist.db"
                with db.open("wb") as out:
                    shutil.copyfileobj(tar.extractfile(member),out)
            if name.startswith(("anthias_assets/","screenly_assets/")):
                key=name.split("/",1)[1]
                require(key not in media,"Duplicate asset path in backup.")
                media[key]=hashlib.file_digest(tar.extractfile(member),"sha256").hexdigest()
            require(not name.endswith((".db-wal",".db-journal")), "Export contains a live database journal. Obtain a consistent backup.")
        require(db,"Backup has no recognized playlist database.")
        con=sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)
        try:
            require(con.execute("pragma integrity_check").fetchall()==[("ok",)],"Backup database failed integrity check.")
            cols="asset_id,name,uri,mimetype,duration,is_enabled,play_order,start_date,end_date,play_days,play_time_from,play_time_to"
            playlist=con.execute("select "+cols+" from assets order by asset_id").fetchall()
        finally: con.close()
        for row in playlist:
            uri=unquote(urlsplit(row[2] or "").path)
            match=re.search(r"(?:^|/)(?:anthias_assets|screenly_assets)/(.+)$",uri)
            if match and urlsplit(row[2] or "").scheme in ("","file"):
                require(match[1] in media,"Backup is missing local media for "+str(row[1]))
        return {"playlist":[list(r) for r in playlist],"media":media}

def backup(s,i,which):
    d=s["devices"][i]
    print(f"Open {d['name']} ({d['uuid']}) in Anthias. Download a fresh Settings > Get backup archive for this device.")
    start=time.time()
    path=Path(input("Path to the newly downloaded "+which+" .tar.gz: ").strip().strip('"'))
    require(path.is_file() and path.stat().st_mtime>=start-300,"Choose a fresh export from this screen.")
    dest=ROOT/"backups"/s["commit"] / i
    dest.mkdir(parents=True,exist_ok=True)
    out=dest/(which+"-"+str(time.time_ns())+".tar.gz")
    shutil.copyfile(path,out)
    manifest=inventory_archive(out)
    print(which,":",len(manifest["playlist"]),"rows and",len(manifest["media"]),"media files verified in",out)
    return str(out),manifest

def platform_version(value):
    return re.sub(r"\.(dev|prod)$","",value.removeprefix("balenaOS ").removeprefix("v"))

def run_platform(s,i,parts):
    d=s["devices"][i]
    completed=d.setdefault("platform_done",[])
    for part in parts:
        if part in completed: continue
        target=d.get("platform_pending")
        if not target:
            require(device(i)["overall_status"]=="operational","Wait for the device to be operational before updating "+part)
            plan=sdk(d["uuid"],[part])
            target=plan["proposed"].get(part)
            if target:
                print(f"{d['name']} {part}: {target['from']} -> {target['version']}")
                if target["version"]!=d.get("approved_versions",{}).get(part):
                    require(input("New target since approval. Apply this version? [y/N] ").strip().lower() in ("y","yes"),"Version approval withheld.")
                # Persist the exact approved target before issuing a request.
                d["platform_pending"]=target
                save(s)
        if target:
            field="os_version" if part=="os" else "supervisor_version"
            pin_field="should_be_operated_by__release" if part=="os" else "should_be_managed_by__release"
            def status():
                return bal(f"device({int(i)})?$select=uuid,is_online,overall_status,{field},{pin_field},is_running__release")["d"][0]
            def reached(row):
                return (row["uuid"]==d["uuid"] and row["is_online"] and row["overall_status"]=="operational"
                        and platform_version(row[field] or "")==platform_version(target["version"])
                        and rid(row,"is_running__release")==d["old"])
            row=status()
            if not reached(row):
                pin=rid(row,pin_field)
                pinned_version=bal(f"release({pin})?$select=raw_version")["d"][0]["raw_version"] if pin else ""
                already_targeted=platform_version(pinned_version)==platform_version(target["version"])
                if not already_targeted or not target.get("requested"):
                    require((already_targeted or pin==target["pin"]) and
                            (already_targeted or not pin or platform_version(pinned_version)==platform_version(row[field])),
                            "Another platform update is pending. Review the device in balenaCloud.")
                    # A resumed request may already have changed the pin. Reuse
                    # it; a first request explicitly pins even an inherited target.
                    if not already_targeted or pin==target["pin"]:
                        sdk(d["uuid"],[part],"start",part,target)
                    target["requested"]=True
                    save(s)
                print("Waiting for",d["name"],part,target["version"],"and the existing app to be operational.")
                until(lambda: reached(status()),180,part+" health check")
        else:
            print(d["name"],part,"has no newer eligible version.")
        completed.append(part)
        d.pop("platform_pending",None)
        save(s)

def apply(s, expected, manual=False):
    global TOKEN
    require(s.get("commit") and (not expected or expected==s["commit"]),"No matching approved release.")
    started=eastern()
    parts=s.get("selection",["app"])
    app_update="app" in parts
    platform=[part for part in parts if part!="app"]
    may_start=manual or (started.weekday()==4 and started.hour==6)
    TOKEN=os.getenv("BALENA_TOKEN") or getpass.getpass("balena API token (hidden): ")
    fleets=inventory(s)
    if platform:
        # Check the SDK and show targets before changing any application pins.
        for i,d in s["devices"].items():
            if d["stage"]=="hold" and device(i)["is_online"]:
                report=sdk(d["uuid"],platform)
                print(d["name"],"OS",report["os"],"Supervisor",report["supervisor"],
                      "| eligible:",{k:v["version"] for k,v in report["proposed"].items()})
    if not app_update and s["phase"]=="approved":
        require(any(device(i)["is_online"] for i in s["devices"]),"No online screen to update.")
        s["phase"]="devices"
        save(s)
    if s["phase"]=="approved":
        if not manual: window()
        require(branch()==s["base"],"Fork master changed since approval. Review before pushing.")
        git(s["repo"],"push","--dry-run","origin",s["commit"]+":refs/heads/master")
        require(any(device(i)["is_online"] for i in s["devices"]),"An online canary is required.")
        save(s)
        for i,d in s["devices"].items():
            live=device(i)
            require(rid(live,"is_running__release")==d["old"] and rid(live,"is_pinned_on__release") in (d["pin"],d["old"]), "Unexpected device target.")
            if rid(live,"is_pinned_on__release")!=d["old"]: setpin(i,d["old"])
            require(rid(device(i),"is_pinned_on__release")==d["old"],"Could not hold "+d["name"])
        s["phase"]="push"
        save(s)
    if s["phase"]=="push":
        if branch()!=s["commit"]:
            if not manual: window()
            require(branch()==s["base"],"Fork master moved. Do not overwrite it.")
            for i,d in s["devices"].items():
                require(rid(device(i),"is_pinned_on__release")==d["old"],"Device hold changed.")
            git(s["repo"],"push","origin",s["commit"]+":refs/heads/master")
        s["phase"]="build"
        save(s)
    if s["phase"]=="build":
        def built():
            runs=gh(FORK,"actions/workflows/balena-deploy.yml/runs?event=push&head_sha="+s["commit"])["workflow_runs"]
            if not runs or runs[0]["status"]!="completed": return False
            require(runs[0]["conclusion"]=="success","Fleet build failed. Inspect or rerun the failed jobs at "+runs[0]["html_url"])
            return True
        until(built,90,"both fork builds")
        for slug,fid in fleets.items():
            app=bal(f"application({fid})?$select=should_be_running__release")["d"][0]
            target=rid(app,"should_be_running__release")
            release=bal(f"release({target})?$select=status,raw_version,composition")["d"][0]
            comp=release["composition"]
            if isinstance(comp,str): comp=json.loads(comp)
            require(release["status"]=="success" and release["raw_version"].split("+")[0]==s["tag"][1:],"Wrong fleet release.")
            require(set(comp["services"])=={"anthias-server","anthias-viewer","anthias-celery","redis","anthias-caddy","anthias-wifi-connect"},
                    "Service layout changed. Review the fleet release before updating screens.")
            for name,svc in comp["services"].items():
                if name=="anthias-wifi-connect":
                    require(svc["image"]=="ghcr.io/screenly-labs/wifi-connect:2026.11.2" and "resin-data:/data" in svc.get("volumes",[]),"Review Wi-Fi setup service.")
                    continue
                if name=="anthias-caddy":
                    require({"anthias-caddy-run:/run/anthias-caddy","anthias-caddy-data:/data","anthias-caddy-state:/config"}.issubset(svc.get("volumes",[])),"Review Caddy storage.")
                    require(svc["image"]==f"ghcr.io/screenly/anthias-caddy:{s['upstream'][:7]}-{FLEETS[slug]}","Review Caddy image.")
                    continue
                mount="redis-data:/var/lib/redis" if name=="redis" else "resin-data:/data"
                require(mount in svc.get("volumes",[]),"Unexpected storage mount in published release.")
                image="server" if name=="anthias-celery" else name.removeprefix("anthias-")
                require(svc["image"]==f"ghcr.io/screenly/anthias-{image}:{s['upstream'][:7]}-{FLEETS[slug]}","Unexpected image in fleet release.")
            s["releases"][slug]=target
        s["phase"]="devices"
        save(s)
    if app_update:
        require(branch()==s["commit"], "Fork changed during rollout. Review the pending devices.")
    for i,d in sorted(s["devices"].items(),key=lambda p:(p[1]["stage"]=="hold",p[1]["slug"],p[1]["name"]!="ancient-rain",p[0])):
        if d["stage"]=="done": continue
        live=device(i)
        if not live["is_online"]:
            print("Offline, held:",d["name"])
            require(d["stage"]=="hold","An in-progress screen went offline. Resume after it reconnects.")
            continue
        target=s["releases"].get(d["slug"],d["old"])
        if d["stage"]=="hold":
            require(may_start and eastern().date()==started.date(),"Device held for the next Friday window. Run apply Friday at 6 a.m. Eastern.")
            require(rid(live,"is_pinned_on__release")== (d["old"] if app_update else d["pin"])
                    and rid(live,"is_running__release")==d["old"] and rid(live,"should_be_running__release")==d["old"],
                    "Unexpected pre-update device release.")
            if platform:
                proposed=sdk(d["uuid"],platform)["proposed"]
                d["approved_versions"]={part:t["version"] for part,t in proposed.items()}
                if not app_update and not proposed:
                    print("Already current:",d["name"])
                    d["stage"]="done"
                    save(s)
                    continue
                for part,t in proposed.items():
                    print(f"{d['name']} {part}: {t['from']} -> {t['version']}")
            if app_update: print(d["name"],"Anthias ->",s["tag"])
            if not any(x["stage"]=="done" for x in s["devices"].values()): print("First screen (canary):",d["name"])
            d["address"]=live["ip_address"]
            d["public_url_enabled"]=live["is_web_accessible"]
            d["backup"],_=backup(s,i,"before")
            require(input("Type the device name to start its update: ").strip()==d["name"],"Device approval withheld.")
            d["stage"]="update"
            save(s)
        if d["stage"]=="update":
            if platform and not d.get("platform_done"):
                require(rid(live,"is_running__release")==d["old"] and rid(live,"should_be_running__release")==d["old"],
                        "The application release changed before platform maintenance. Review the screen.")
            run_platform(s,i,platform)
            pin=rid(device(i),"is_pinned_on__release")
            if app_update:
                require(pin in (d["old"],target),"Device pin changed independently.")
                if pin!=target: setpin(i,target)
            print("Waiting for",d["name"],"to install the approved release.")
            until(lambda: (lambda x: x["is_online"] and x["overall_status"]=="operational" and rid(x,"is_running__release")==target)(device(i)),240,d["name"])
            current=device(i)
            require(current["uuid"]==d["uuid"] and current["ip_address"]==d["address"] and
                    current["is_web_accessible"]==d["public_url_enabled"],
                    "Device identity, network address or public URL setting changed. Further screens held.")
            _,after=backup(s,i,"after")
            require(inventory_archive(Path(d["backup"]))==after,"Playlist, schedule or media differs. Further screens are held. Inspect the before/after archives.")
            require(input("Watch the screen cycle through its expected assets. Type PLAYBACK OK when verified: ").strip()=="PLAYBACK OK","Playback not confirmed. Remaining screens held.")
            d["stage"]="verified"
            save(s)
        if app_update and d["pin"] is None:
            app=bal(f"application({fleets[d['slug']]})?$select=should_be_running__release")["d"][0]
            require(rid(app,"should_be_running__release")==target,"Fleet target moved. Keeping device pinned.")
            setpin(i,None)
        d["stage"]="done"
        save(s)
    if all(d["stage"]=="done" for d in s["devices"].values()):
        STATE.replace(ROOT/(s["commit"]+"-completed.json"))
        print("Rollout verified. Backups retained in",ROOT/"backups")
    else: print("Offline devices remain pending. Resume when they reconnect.")

def cancel(s):
    global TOKEN
    require(s.get("phase") in ("prepare","approved","push"), "Only an unpublished rollout can be canceled.")
    require("app" not in s.get("selection",["app"]) or not s.get("commit") or branch()!=s["commit"],"This commit has already been published.")
    require(input("Type CANCEL "+s["tag"]+" to discard this approval: ").strip()=="CANCEL "+s["tag"],"Kept the current plan.")
    if s["devices"]:
        TOKEN=os.getenv("BALENA_TOKEN") or getpass.getpass("balena API token (hidden): ")
        for i,d in s["devices"].items():
            live=device(i)
            require(live["uuid"]==d["uuid"] and rid(live,"is_running__release")==d["old"],"Device state changed. Review its hold.")
            if d["pin"] is None and rid(live,"is_pinned_on__release")==d["old"]:
                fleet=bal(f"application({rid(live,'belongs_to__application')})?$select=should_be_running__release")["d"][0]
                require(rid(fleet,"should_be_running__release")==d["old"],"Fleet moved independently. Keeping the hold.")
                setpin(i,None)
    STATE.replace(ROOT/("canceled-"+str(time.time_ns())+".json"))
    print("Approval canceled. Any queued task checks its approved commit before applying.")

def main():
    p=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action",choices=["check","setup","update","prepare","queue","apply","cancel"],nargs="?",default="check")
    p.add_argument("--components",help="for check, prepare or update: all (default), or a comma-separated subset of os,supervisor,app")
    p.add_argument("--tag")
    p.add_argument("--approved",help=argparse.SUPPRESS)
    args=p.parse_args()
    require(sys.version_info>=(3,11),"Python 3.11 or later required.")
    require(not args.components or args.action in ("check","prepare","update"),"Component selection is saved during prepare or update.")
    if args.action=="setup":
        setup_sdk()
        return
    if args.action=="check":
        parts=selection(args.components or "all")
        if "app" in parts: candidates()
        platform=[part for part in parts if part!="app"]
        if platform:
            global TOKEN
            TOKEN=os.getenv("BALENA_TOKEN") or getpass.getpass("balena API token (hidden): ")
            for slug in FLEETS:
                fleets=rows("application","slug eq '"+slug+"'","id")
                require(len(fleets)==1,"Cannot read fleet "+slug)
                devices=rows("device",f"belongs_to__application eq {fleets[0]['id']}","uuid,device_name,is_online")
                if not devices: print(slug,"has no devices.")
                for d in devices:
                    report=sdk(d["uuid"],platform)
                    print(slug,d["device_name"],"online" if d["is_online"] else "offline (last reported)",
                          "| OS",report["os"],"| Supervisor",report["supervisor"],"| eligible:",
                          {k:v["version"] for k,v in report["proposed"].items()} or "none")
        if STATE.exists():
            s=json.loads(STATE.read_text(encoding="utf8"))
            print("Pending local rollout:",s["tag"],s["phase"])
        return
    import msvcrt
    ROOT.mkdir(parents=True,exist_ok=True)
    with (ROOT/"operator.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        s=json.loads(STATE.read_text(encoding="utf8")) if STATE.exists() else {}
        if args.action in ("prepare","update"):
            planned_prepare(s,args.tag,args.components)
            if args.action=="update" and s.get("commit"):
                require(input("Start or resume this rollout NOW? Type UPDATE: ").strip()=="UPDATE","Plan saved.")
                apply(s,None,manual=True)
        elif args.action=="queue": queue(s)
        elif args.action=="cancel": cancel(s)
        else: apply(s,args.approved)

if __name__=="__main__":
    try:
        main()
    except (Exception,KeyboardInterrupt) as err:
        print("Stopped:",err,file=sys.stderr)
        print("State and backups:",ROOT,file=sys.stderr)
        if "--approved" in sys.argv:
            input("Press Enter to close.")
        sys.exit(1)
