"""Executed in the Anthias server container with the mounted data volume."""
import hashlib
import json
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit, unquote

data = Path('/data')
stage, version = sys.argv[1:]
backup = data / ('.monthly-' + version)


def inventory(root):
    media = {}
    for f in sorted((root / 'anthias_assets').rglob('*')):
        assert not f.is_symlink()
        if f.is_file():
            with f.open('rb') as stream:
                media[f.relative_to(root).as_posix()] = hashlib.file_digest(stream, 'sha256').hexdigest()
    db = root / '.anthias/anthias.db'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        assert conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
        rows = conn.execute("""SELECT asset_id,name,uri,mimetype,duration,is_enabled,play_order,
            start_date,end_date,play_days,play_time_from,play_time_to,nocache,skip_asset_check,
            skip_ssl_verify FROM assets ORDER BY asset_id""").fetchall()
    assert media and rows
    for row in rows:
        url = urlsplit(row[2])
        if url.scheme in ('file', '') and 'anthias_assets/' in url.path:
            assert 'anthias_assets/' + unquote(url.path.split('anthias_assets/', 1)[1]) in media
    digest = lambda x: hashlib.sha256(json.dumps(x, sort_keys=True).encode()).hexdigest()
    return dict(count=len(rows), files=len(media), playlist=digest(rows), media=digest(media))


if stage == 'export':
    with tarfile.open(fileobj=sys.stdout.buffer, mode='w|') as tar:
        for name in ['.anthias', 'anthias_assets']:
            tar.add(backup / name, arcname=name)
else:
    if stage == 'before' and not backup.exists():
        size = sum(f.stat().st_size for f in (data / 'anthias_assets').rglob('*') if f.is_file())
        assert shutil.disk_usage(data).free > size + 2 * 1024 ** 3
        with tempfile.TemporaryDirectory(dir=data) as tmp:
            dest = Path(tmp) / 'snapshot'
            conf = dest / '.anthias'
            conf.mkdir(parents=True, mode=0o700)
            dest.chmod(0o700)
            for name in ('anthias.conf', 'default_assets.yml'):
                if (data / '.anthias' / name).is_file():
                    shutil.copy2(data / '.anthias' / name, conf / name)
            assert (conf / 'anthias.conf').is_file()
            with closing(sqlite3.connect('file:/data/.anthias/anthias.db?mode=ro', uri=True)) as src:
                with closing(sqlite3.connect(conf / 'anthias.db')) as dst:
                    src.backup(dst)
            shutil.copytree(data / 'anthias_assets', dest / 'anthias_assets', symlinks=True)
            assert inventory(data) == inventory(dest)
            dest.rename(backup)
    live = inventory(data)
    if stage != 'check':
        assert live == inventory(backup)
    print(json.dumps(live))
