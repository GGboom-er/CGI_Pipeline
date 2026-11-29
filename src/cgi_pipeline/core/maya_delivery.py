"""Verify an accepted Maya file and preserve any later in-memory changes before exit."""
from hashlib import sha256
from pathlib import Path
import re
import time

from cgi_pipeline.core.path_guard import is_protected_path
from cgi_pipeline.core.scene_files import is_managed_path
from cgi_pipeline.paths import REPOSITORY_ROOT


def file_digest(path):
    digest = sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def verify_file(filename, expected):
    path = Path(filename)
    if not path.is_absolute() or path.suffix.lower() not in {'.ma', '.mb'}:
        raise ValueError('An absolute accepted Maya file path is required')
    path = path.resolve(strict=True)
    if is_protected_path(str(path)) or not is_managed_path(path, REPOSITORY_ROOT):
        raise ValueError('Accepted delivery must be a managed file')
    if not re.fullmatch('[0-9a-f]{64}', expected) or not path.stat().st_size or file_digest(path) != expected:
        raise ValueError('Accepted delivery SHA-256 does not match the file on disk')
    return {'output_path': str(path), 'file_sha256': expected}


def prepare_exit(cmds, filename, expected):
    proof = verify_file(filename, expected)
    scene = cmds.file(query=True, sceneName=True)
    if not scene or Path(scene).resolve() != Path(proof['output_path']):
        raise ValueError('The selected Maya must have the accepted delivery open')
    dirty = bool(cmds.file(query=True, modified=True))
    if dirty:
        from cgi_pipeline.capabilities.maya.asset.save_scene.snapshot import export_snapshot
        path = Path(scene)
        target = path.with_name(path.stem + '_recovery' + path.suffix)
        result = export_snapshot(cmds, str(target), REPOSITORY_ROOT, time.time())
        if result.get('status') != 'SUCCESS':
            raise RuntimeError(result.get('error') or 'Final recovery snapshot failed')
        recovery = Path(result['output']['output_path'])
        proof.update(recovery_path=str(recovery), recovery_sha256=file_digest(recovery))
    return dict(proof, scene=scene, dirty=dirty)
