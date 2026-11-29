"""Freeze a verified runtime, keeping mutable business state in its existing roots.

Publishing never activates a release and never restarts any process.
"""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import uuid

STATIC_DIRS=('src','config','workflows','integrations','bin','packages','tools','deploy','.agents')
STATIC_FILES=('.mcp.json','.env','pyproject.toml','README.md','DEPLOYMENT.md','environment.yml')

def files(root):
    result={}
    for directory in STATIC_DIRS:
        path=root/directory
        if path.is_dir():
            for p in path.rglob('*'):
                if p.is_file() and not any(x in p.parts for x in ('__pycache__','.git','.pytest_cache')) and p.suffix not in ('.pyc','.pyo'):
                    result[p.relative_to(root).as_posix()]=hashlib.sha256(p.read_bytes()).hexdigest()
    for name in STATIC_FILES:
        if (root/name).is_file():result[name]=hashlib.sha256((root/name).read_bytes()).hexdigest()
    return result

def publish(source, release_parent, *, base=None, include=(), data_root=None, preview=False):
    source=Path(source).resolve();release_parent=Path(release_parent).resolve()
    if not source.is_dir() or not (source/'src/cgi_pipeline').is_dir():raise ValueError('Invalid source deployment')
    if data_root is not None and base is None:
        raise ValueError('A separate data root requires a pinned base release')
    data_root = Path(data_root).resolve() if data_root is not None else source
    if not data_root.is_dir():
        raise ValueError('Invalid data root')

    def inventory():
        if base is None:
            return files(source)
        manifest=json.loads((base/'release_manifest.json').read_text(encoding='utf8'))
        previous=files(base)
        if (base.parent!=release_parent or base.name!=manifest['version']
                or Path(manifest['data_root']).resolve()!=data_root or previous!=manifest['files']):
            raise ValueError('Pinned base does not match the existing deployment')
        selected=files(source)
        if not include or not set(include)<=selected.keys():
            raise ValueError('Select existing managed source files for a scoped release')
        return {**previous, **{name:selected[name] for name in include}}
    base=Path(base).resolve() if base else None
    before=inventory()
    version=hashlib.sha256(json.dumps(before,sort_keys=True,separators=(',',':')).encode()).hexdigest()[:20]
    target=release_parent/version
    receipt = {'release': str(target), 'version': version, 'file_count': len(before),
               'data_root': str(data_root)}
    if target.exists():
        recorded = json.loads((target/'release_manifest.json').read_text(encoding='utf8'))
        if (recorded['version'] != version or Path(recorded['data_root']).resolve() != data_root
                or recorded['files'] != before or files(target) != before):
            raise RuntimeError('Existing release differs; refusing overwrite')
        return {'status': 'EXISTS', **receipt}
    if preview:
        return {'status': 'PREVIEW', 'source': str(source), 'base': str(base) if base else None,
                'included': sorted(set(include)), **receipt}
    release_parent.mkdir(parents=True,exist_ok=True)
    staging=release_parent/('candidate_'+uuid.uuid4().hex)
    staging.mkdir()
    for relative in before:
        dest=staging/relative;dest.parent.mkdir(parents=True,exist_ok=True)
        origin=source if base is None or relative in include else base
        shutil.copy2(origin/relative,dest)
    if inventory()!=before or files(staging)!=before:
        raise RuntimeError('Source changed while publishing; candidate preserved and not activated')
    (staging/'release_manifest.json').write_text(json.dumps({'version':version,'source':str(source),'data_root':str(data_root),'files':before},indent=2),encoding='utf8')
    staging.rename(target)
    return {'status': 'PUBLISHED', **receipt}

if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', required=True)
    parser.add_argument('--releases', required=True)
    parser.add_argument('--base')
    parser.add_argument('--include', action='append', default=[])
    parser.add_argument('--data-root', help='Keep the existing data root from the pinned base.')
    parser.add_argument('--preview', action='store_true', help='Compute the package without writing files.')
    args = parser.parse_args()
    result = publish(args.source, args.releases, base=args.base, include=args.include,
                     data_root=args.data_root, preview=args.preview)
    print(json.dumps(result, separators=(',', ':')))
