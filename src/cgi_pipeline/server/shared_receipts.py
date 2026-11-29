"""Workspace ownership of the original named workflow receipt."""

from typing import NamedTuple

from cgi_pipeline.core.audit_journal import find_audit_file, read_entries
from cgi_pipeline.server.receipt_contract import key_identity


class ReceiptOwner(NamedTuple):
    project: str
    workspace_project: str
    workspace_id: str
    business_task_id: str
    workflow_id: str


def workflow_owner(params):
    return ReceiptOwner(*(getattr(params, name) for name in ReceiptOwner._fields))


def allows_receipt(connection, owner):
    if not owner or not connection.binding or not connection.workflow(owner.workflow_id):
        return False
    binding = connection.binding
    return (
        (owner.project, owner.workspace_project, owner.workspace_id) ==
        (binding.project, binding.workspace_project, binding.workspace_id)
        and binding.business_task_id in (None, owner.business_task_id)
    )


def legacy_owner(task_id, audit_dir):
    """Derive ownership from a previous registered dispatch, with an exact ID."""
    if not task_id.startswith('wf-'):
        return None
    path = find_audit_file(task_id, audit_dir)
    if path is None or path.resolve() != path.absolute():
        return None
    owners = set()
    for entry in read_entries(path):
        if entry.get('task_id') != task_id or entry.get('status') != 'DISPATCHING':
            continue
        fields = tuple(entry.get(name) for name in ReceiptOwner._fields[:-1]) + (entry.get('api_id'),)
        if all(isinstance(value, str) and value for value in fields):
            owners.add(ReceiptOwner(*fields))
    return owners.pop() if len(owners) == 1 else None


def receipt_unavailable(key=None):
    # Same projection for unknown and foreign operations.
    return {'status': 'BLOCKED', 'terminal': True, 'dispatched': False,
            'error_code': 'SHARED_RECEIPT_UNAVAILABLE',
            'error': '无法在当前已授权的工单中核对这份回执。请核对原操作或在宿主重新选择工单。',
            **(key_identity(key) if key is not None else {})}
