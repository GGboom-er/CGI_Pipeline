"""Manage a character's immutable geometry payloads through one host-free owner."""
import hashlib
from pathlib import Path
import re
import time
from filelock import FileLock
from cgi_pipeline.contracts import make_api_receipt
from cgi_pipeline.capabilities.maya.asset.proxy_rig import safety
from cgi_pipeline.capabilities.maya.asset.mesh_reduce import cache_registry as registry

API_ID = 'pipeline.rig.proxy_cache'


def fingerprint(data):
    # Reference existence and file bytes are rechecked at cleanup, never just age.
    return hashlib.sha256(str([(r['key'], hashlib.sha256(Path(r['path']).read_bytes()).hexdigest(),
        r['cleanup_candidate'], r.get('uses', [])) for r in data['entries']]).encode()).hexdigest()


def manage(params, context):
    character = params['character']
    if not re.fullmatch(r'[A-Za-z0-9_-]+', character) or not re.fullmatch(r'[A-Za-z0-9_-]+', context.project):
        raise ValueError('Canonical character and business project are required')
    base = safety.managed(safety.REPOSITORY_ROOT / 'projects' / context.project / 'proxyRig' / character)
    root, legacy = registry.roots(base)
    root.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(root.parent / 'geometry.lock'), timeout=0):
        action = params.get('action', 'inspect')
        if action not in ('inspect', 'migrate', 'cleanup', 'report'):
            raise ValueError('Unknown cache action')
        receipt = None
        # Validate and register existing payload provenance before moving any file.
        if params.get('build_path'):
            build_path = safety.managed(params['build_path'], suffix={'.json'})
            build = registry.load(build_path)
            if build['character'] != character:
                raise ValueError('Build belongs to a different character')
            if params.get('recipe_path'):
                recipe_path = safety.managed(params['recipe_path'], suffix={'.json'})
                if not recipe_path.is_file() or not recipe_path.is_relative_to(base / 'reduction_recipes'):
                    raise ValueError('Recipe must be retained under this character')
            source = registry.load(safety.managed(build['source_inventory_path'], suffix={'.json'}))
            if source['scene_fingerprint'] != build['source_fingerprint']:
                raise ValueError('Source inventory does not match build')
            registry.register_build(root, build, source, build_path=str(build_path), recipe_path=params.get('recipe_path', ''))
        if action == 'migrate':
            paths = sorted(legacy.glob('*.json.gz'))
            rows = []
            for path in paths:
                source = safety.managed(path)
                target = safety.managed(root / path.name)
                if not source.is_relative_to(base) or not target.is_relative_to(base):
                    raise ValueError('Cache path escapes character directory')
                digest = hashlib.sha256(source.read_bytes()).hexdigest()
                if target.exists():
                    raise ValueError('Target already exists; reconcile recorded migration before retrying: ' + target.name)
                rows.append({'source': str(source), 'target': str(target), 'sha256': digest})
            receipt = safety.write_report(safety.artifact_root({'run_dir': context.run_dir}, str(base)), 'cache_migration',
                {'status': 'planned', 'files': rows, 'authorization': 'Explicit cache migration action; payload bytes remain unchanged.'})
            root.mkdir(parents=True, exist_ok=True)
            completed = []
            try:
                for row in rows:
                    source, target = Path(row['source']), Path(row['target'])
                    if hashlib.sha256(source.read_bytes()).hexdigest() != row['sha256']:
                        raise ValueError('Cache changed during migration')
                    source.rename(target)
                    completed.append(row)
                    if hashlib.sha256(target.read_bytes()).hexdigest() != row['sha256']:
                        raise ValueError('Migrated cache checksum differs')
            except Exception:
                for row in reversed(completed):
                    Path(row['target']).rename(row['source'])
                raise
            registry.save(receipt, {'status': 'complete', 'files': rows})
            if legacy.is_dir() and not any(legacy.iterdir()):
                legacy.rmdir()
        data = registry.inspect(base)
        digest = fingerprint(data)
        if action == 'cleanup':
            if not params.get('cleanup_digest') or params['cleanup_digest'] != digest:
                raise ValueError('Preview cleanup again; files or retained references differ')
            removed = []
            for row in data['entries']:
                if row['cleanup_candidate']:
                    path = safety.managed(row['path'])
                    if not path.is_relative_to(base):
                        raise ValueError('Cleanup path escapes character directory')
                    path.unlink()
                    removed.append(row['key'])
            receipt = safety.write_report(safety.artifact_root({'run_dir': context.run_dir}, str(base)), 'cache_cleanup',
                {'removed': removed, 'preview_digest': digest, 'rebuild': 'Apply the recorded reduction plan to its original Master.'})
            data = registry.inspect(base)
        rendered = {}
        if action == 'report':
            from cgi_pipeline.capabilities.maya.asset.proxy_rig.cache_report import refresh
            rendered = refresh(params['delivery_state_path'], base, context.run_dir)
        return {**data, **rendered, 'cleanup_digest': fingerprint(data), 'operation_receipt': receipt}


def execute(params, context):
    started = time.perf_counter()
    try:
        result = manage(params, context)
        return make_api_receipt(API_ID, '1.0.2', 'SUCCESS', started, output=result,
            artifacts=[p for p in [result['index_path'], result['operation_receipt']] if p and Path(p).is_file()])
    except (ValueError, KeyError, TypeError, OSError, TimeoutError) as exc:
        return make_api_receipt(API_ID, '1.0.2', 'BLOCKED', started, error_code='PROXY_CACHE_INVALID', error=str(exc),
            recovery_hint='Keep unknown caches; inspect references and the migration receipt before retrying.')
