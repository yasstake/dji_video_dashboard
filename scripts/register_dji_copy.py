"""Register a generated snapshot as a new project in a closed DJI Studio catalog (Mac)."""
import argparse
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
from dji_project_overlay import active_generation, load_signed


def register(support, snapshot, name):
    generation = active_generation(snapshot)
    manifest = load_signed(generation / 'manifest.json')
    data = load_signed(generation / 'draft.json')
    draft = next(n for n in data['nodes'] if n['__type__'] == 'Draft')
    if draft['persistent_id'] != manifest['project_id']:
        raise ValueError('Draft identifier mismatch')
    root = support / 'project'
    catalog = support / 'media_db/data.db'
    db = sqlite3.connect(catalog.resolve(strict=True).as_uri() + '?mode=rw', uri=True)
    added = None
    try:
        db.execute('BEGIN IMMEDIATE')
        for folder in root.iterdir():
            if not (folder / 'nova/draft.proj/project.meta').is_file():
                continue
            other = folder / 'nova/draft.proj/manifest.json'
            if not other.is_file():
                other = active_generation(folder) / 'manifest.json'
            existing = json.loads(other.read_bytes())['data']
            existing_id = existing.get('project_id') or existing['draft_id']
            if existing_id == draft['persistent_id']:
                raise ValueError(f'Already registered in {folder}')
        now = round(time.time()*1000)
        # The catalog duration uses 30,000 ticks/s in the verified projects.
        duration = round(manifest['meta']['duration_us'] * .03)
        cursor = db.execute('''insert into project_draft_v2
            (version,name,suffixNumber,size,duration,modifyTime,createTime,projectPath,is_deleted,deleteTime)
            values (0,?,0,0,?,?,?,?,0,0)''', (name,duration,now,now,str(root)))
        destination = root / str(cursor.lastrowid)
        if destination.exists():
            raise FileExistsError(destination)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            staged = Path(tmp) / 'copy'
            shutil.copytree(snapshot, staged)
            staged.rename(destination)
        added = destination
        db.commit()
        print(destination)
    except BaseException:
        if db.in_transaction:
            db.rollback()
            if added:
                shutil.rmtree(added)
        raise
    finally:
        db.close()


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('snapshot', type=Path)
    p.add_argument('--name', required=True)
    p.add_argument('--support', type=Path, default=Path.home()/'Library/Application Support/DJI Studio')
    args = p.parse_args()
    status = subprocess.run(['pgrep', '-x', 'DJIStudio'], capture_output=True)
    if status.returncode != 1 or status.stderr:
        p.error('Quit DJI Studio before registering, and run in a terminal with process visibility.')
    register(args.support, args.snapshot, args.name)
