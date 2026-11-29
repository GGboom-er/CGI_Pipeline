"""Native Maya open with host-registered migrated scene dependencies."""

from pathlib import Path

from cgi_pipeline.core import storage_routes
from cgi_pipeline.paths import REPOSITORY_ROOT


def _registered_directories(data_root):
    from cgi_pipeline.core.path_guard import is_protected_path

    for row in storage_routes.load(data_root).get('migrations', []):
        if any(is_protected_path(row[key]) for key in ('source', 'target')):
            raise ValueError('Maya 依赖映射不得涉及受保护的路径。')
        source, target = (storage_routes.local_path(row[key]) for key in ('source', 'target'))
        # Maya treats mappings as string prefixes, even with trailing slashes.
        # A managed child keeps any prefix match inside the registered root.
        for name in ('projects', 'runs'):
            destination = target / name
            if destination.is_dir():
                origin, destination = (source / name).as_posix(), destination.as_posix()
                if is_protected_path(origin) or is_protected_path(destination):
                    raise ValueError('Maya 依赖映射不得涉及受保护的路径。')
                yield origin, storage_routes.local_path(destination).as_posix()


def _conflicts(source, target, existing_source, existing_target):
    if source.startswith(existing_source):
        return Path(existing_target + source[len(existing_source):]) != Path(target)
    if existing_source.startswith(source):
        return Path(target + existing_source[len(source):]) != Path(existing_target)
    return False


def _configure_directory_mappings(cmds, data_root):
    configured = list(_registered_directories(data_root))
    if not configured:
        return
    native = cmds.dirmap(getAllMappings=True) or []
    if len(native) % 2:
        raise RuntimeError('Maya 返回的目录映射不完整，无法安全打开场景。')
    existing = dict(zip(native[::2], native[1::2]))
    enabled = bool(cmds.dirmap(query=True, enable=True))
    if not enabled and any(pair not in configured for pair in existing.items()):
        raise RuntimeError('Maya 有其他已停用的目录映射，请使用独立会话打开迁移场景。')
    pending = []
    for source, target in configured:
        if any(_conflicts(source, target, other, destination) for other, destination in existing.items()):
            raise RuntimeError(f'Maya 已有目录映射与 CGI 迁移冲突：{source}')
        if source not in existing:
            pending.append((source, target))
            existing[source] = target
    added = []
    try:
        for source, target in pending:
            cmds.dirmap(mapDirectory=(source, target))
            added.append(source)
        if not enabled:
            cmds.dirmap(enable=True)
    except Exception:
        for source in reversed(added):
            cmds.dirmap(unmapDirectory=source)
        raise


def open_maya_scene(cmds, source_path, *, force, data_root=None):
    if source_path:
        _configure_directory_mappings(cmds, REPOSITORY_ROOT if data_root is None else data_root)
        cmds.file(source_path, open=True, force=force)
    else:
        cmds.file(new=True, force=force)
    return cmds.file(query=True, sceneName=True) or ''
