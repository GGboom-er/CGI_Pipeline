"""Export a whole-memory snapshot without renaming or saving the source scene."""
from pathlib import Path

from cgi_pipeline.core.path_guard import is_protected_path
from cgi_pipeline.core.receipt import make_receipt
from cgi_pipeline.core.scene_files import directory_lock, is_managed_path, next_version_path


def state(cmds):
    return {'scene': cmds.file(query=True, sceneName=True) or '',
            'modified': bool(cmds.file(query=True, modified=True)),
            'selection': list(cmds.ls(selection=True, long=True) or []),
            'frame': cmds.currentTime(query=True)}


def export_snapshot(cmds, path, repository_root, started):
    before = None
    target = ''
    try:
        if not path or not Path(path).is_absolute():
            raise ValueError('snapshot requires an explicit absolute save_path')
        destination = Path(path).resolve()
        if (destination.suffix.lower() not in {'.ma', '.mb'} or
                is_protected_path(str(destination)) or not is_managed_path(destination, repository_root)):
            raise ValueError('snapshot destination must be a managed unprotected .ma/.mb path')
        before = state(cmds)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with directory_lock(destination.parent, timeout=10):
            target = next_version_path(str(destination))
            if is_protected_path(target) or not is_managed_path(target, repository_root):
                raise ValueError('Allocated snapshot target is outside managed roots')
            cmds.file(target, exportAll=True, force=False,
                      type='mayaAscii' if destination.suffix.lower() == '.ma' else 'mayaBinary')
        after = state(cmds)
        if after != before:
            raise RuntimeError('Snapshot export changed current scene identity, dirty state, selection or frame')
        if not Path(target).is_file() or not Path(target).stat().st_size:
            raise RuntimeError('Snapshot output is missing or empty')
        return make_receipt('save_scene', 'SUCCESS', started,
                            output={'action': 'snapshot', 'output_path': target,
                                    'source_before': before, 'source_after': after})
    except Exception as exc:
        return make_receipt('save_scene', 'ERROR', started, error=str(exc),
                            output={'action': 'snapshot', 'output_path': target,
                                    'source_before': before},
                            recovery_hint='Inspect the actual snapshot file and current scene; do not replay unknown exports.')
