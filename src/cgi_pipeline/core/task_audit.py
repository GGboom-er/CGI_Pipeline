"""Shared task audit lookup and task-level state projection."""
import json
import os
from pathlib import Path

from cgi_pipeline.core.audit_journal import (
    _valid_task_id, find_audit_file, find_audit_files, read_entries, task_state,
)


def prepare_adoption_route(task_id, root, route):
    """Durably route the original control ID before its workspace commit."""
    if not _valid_task_id(task_id) or find_audit_file(task_id, root) is not None:
        raise ValueError('Adoption requires a fresh server-generated operation ID.')
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    from cgi_pipeline.core.workspace_adoption_evidence import local_chain
    local_chain(root.absolute())
    path = root / (task_id + '.json')
    row = dict(route, task_id=task_id, kind='workspace_adoption_route', status='ADOPTION_PREPARED')
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    return row


def read_adoption_route(task_id, root):
    """Only the exact durable first line is a route; later ERROR/partial appends cannot replace it."""
    if not _valid_task_id(task_id):
        return None
    path = Path(root) / (task_id + '.json')
    try:
        from cgi_pipeline.core.workspace_adoption_evidence import local_chain
        local_chain(path.absolute())
        with path.open('rb') as stream:
            raw = stream.readline(65537)
    except FileNotFoundError:
        return None
    if len(raw) > 65536 or not raw.endswith(b'\n'):
        return None
    try:
        row = json.loads(raw)
    except ValueError:
        return None
    return row if isinstance(row, dict) and row.get('kind') == 'workspace_adoption_route' else None


def prepare_relocation_route(task_id, root, route):
    """Publish a separate control operation route, never append to old tasks."""
    if not _valid_task_id(task_id) or find_audit_file(task_id, root) is not None:
        raise ValueError('Relocation requires a fresh server-generated operation ID.')
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    from cgi_pipeline.core.workspace_adoption_evidence import local_chain
    local_chain(root.absolute())
    row = {**route, 'task_id': task_id, 'kind': 'workspace_relocation_route', 'status': 'RELOCATION_PREPARED'}
    with (root / (task_id + '.json')).open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    return row


def read_relocation_route(task_id, root):
    if not _valid_task_id(task_id):
        return None
    path = Path(root) / (task_id + '.json')
    try:
        from cgi_pipeline.core.workspace_adoption_evidence import local_chain
        local_chain(path.absolute())
        with path.open('rb') as stream:
            raw = stream.readline(65537)
    except FileNotFoundError:
        return None
    if len(raw) > 65536 or not raw.endswith(b'\n'):
        return None
    try:
        row = json.loads(raw)
    except ValueError:
        return None
    return row if isinstance(row, dict) and row.get('kind') == 'workspace_relocation_route' else None
