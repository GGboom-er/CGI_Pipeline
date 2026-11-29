"""Host-owned output locations, independent of the CGI source checkout.

The local map is deployment configuration. API arguments cannot supply a map
or extend its roots. Existing workspace identities remain unchanged on migration.
"""
from __future__ import annotations

import json
from pathlib import Path


def load(data_root: Path) -> dict:
    path = data_root / 'storage_map.json'
    if not path.exists():
        return {}
    if path.is_symlink():
        raise ValueError('Storage map must be a local deployment file.')
    value = json.loads(path.read_text(encoding='utf-8'))
    if value.get('schema_version') != 1:
        raise ValueError('Unsupported CGI storage map version.')
    return value


def local_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('Registered output locations must be absolute and cannot redirect.')
    return path


def workspace_path(data_root: Path, workspace_id: str, project: str | None) -> Path | None:
    routes = load(data_root)
    matches = [row for row in routes.get('workspaces', [])
               if row['workspace_id'] == workspace_id
               and (project is None or row['project'] == project)]
    if len(matches) > 1:
        raise ValueError('Workspace ID requires its original storage project.')
    return local_path(matches[0]['path']) if matches else None


def project_root(data_root: Path, project: str) -> Path:
    root = load(data_root).get('projects', {}).get(project)
    return local_path(root) if root else data_root / 'projects' / project


def task_path(data_root: Path, business_task_id: str) -> Path | None:
    root = load(data_root).get('tasks', {}).get(business_task_id)
    return local_path(root) if root else None


def relocated_path(data_root: Path, value: str | Path) -> Path:
    path = Path(value)
    if not path.is_absolute():
        return path
    resolved = path.resolve()
    for row in load(data_root).get('migrations', []):
        source = local_path(row['source'])
        if resolved.is_relative_to(source):
            target = local_path(row['target'])
            moved = target / resolved.relative_to(source)
            if not moved.resolve().is_relative_to(target):
                raise ValueError('Relocated artifact redirects outside its registered root.')
            return moved
    return path


def accepts(data_root: Path, path: Path, project: str | None = None) -> bool:
    """Accept only an exact registered workspace or a direct project child."""
    if not path.is_absolute() or path.resolve() != path:
        return False
    routes = load(data_root)
    for row in routes.get('workspaces', []):
        if (project is None or row['project'] == project) and path == local_path(row['path']):
            return True
    if path in [local_path(root) for root in routes.get('tasks', {}).values()]:
        return True
    return any((project is None or namespace == project) and path.parent == local_path(root)
               for namespace, root in routes.get('projects', {}).items())


def containing_workspace(data_root: Path, path: Path) -> Path | None:
    for candidate in (path, *path.parents):
        if accepts(data_root, candidate) and (candidate / '.info/run_state.json').is_file():
            return candidate
    return None


def project_result(data_root: Path, result: dict) -> dict:
    """Expose current locations while keeping signed receipts and raw outputs."""
    value = dict(result)
    original = dict(value.get('original_paths') or {})
    def current(item):
        if isinstance(item, dict):
            return {key: current(child) for key, child in item.items()}
        if isinstance(item, list):
            return [current(child) for child in item]
        if isinstance(item, str) and Path(item).is_absolute():
            mapped = relocated_path(data_root, item)
            return str(mapped) if mapped != Path(item) else item
        return item
    for key in ('run_dir', 'operation_dir', 'report_path', 'workspace_report_path',
                'info_dir', 'manifest_path', 'audit_path'):
        before = value.get(key)
        after = current(before)
        if after != before:
            original.setdefault(key, before)
            value[key] = after
    for key in ('outputs', 'saved_results'):
        if key in value:
            value['effective_' + key] = current(value[key])
    receipt = value.get('receipt')
    artifacts = (receipt if isinstance(receipt, dict) else value).get('artifacts', [])
    if artifacts:
        projected = []
        for artifact in artifacts:
            before = artifact.get('path') if isinstance(artifact, dict) else artifact
            after = current(before)
            if isinstance(after, str):
                projected.append({'original': before, 'current': after, 'exists': Path(after).is_file()})
        value['effective_artifacts'] = projected
    if original:
        value['original_paths'] = original
    return value
