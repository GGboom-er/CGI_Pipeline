"""Dispatch uncertainty and the host's own save receipt in the task audit."""

import json
import os
import time
from pathlib import Path

from cgi_pipeline.core.audit_journal import find_audit_file, read_entries

SAVE_APIS = frozenset({'maya.asset.save_scene', 'blender.asset.save_scene'})


def interrupted(error, may_have_sent):
    return {
        'status': 'NEEDS_ATTENTION' if may_have_sent else 'SUBMIT_FAILED',
        'error_code': 'FOREGROUND_OUTCOME_UNKNOWN' if may_have_sent else 'FOREGROUND_NOT_DISPATCHED',
        'error_type': type(error).__name__,
        'error': str(error),
        'dispatched': None if may_have_sent else False,
    }


def record_save_receipt(audit_dir, task_id, api_id, receipt):
    """Write to the pre-existing, exact admission audit before replying to the bridge."""
    if api_id not in SAVE_APIS or not isinstance(task_id, str) or not task_id:
        return
    path = find_audit_file(task_id, audit_dir, include_archives=False)
    if path is None:
        return  # SDK-only or unmanaged callers do not have an admitted MCP task.
    root = Path(audit_dir).resolve(strict=True)
    if path.is_symlink() or path.parent.is_symlink() or not path.resolve(strict=True).is_relative_to(root):
        raise OSError('Foreground audit is outside its managed root.')
    entries = read_entries(path)
    if not any(row.get('task_id') == task_id and row.get('api_id') == api_id and row.get('status') in
               {'DISPATCHING', 'STARTED', 'SUBMITTED'} for row in entries):
        return
    from cgi_pipeline.contracts import validate_receipt
    result = validate_receipt(receipt, api_id=api_id, api_version=receipt.get('api_version'))
    entry = {'task_id': task_id, 'api_id': api_id, 'status': result['status'], 'scope': 'task',
             'evidence_kind': 'foreground_api_commit', 'dispatched': True, 'ts': time.time(),
             'detail': json.dumps(result, ensure_ascii=False, allow_nan=False)}
    with path.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
        handle.flush()
        os.fsync(handle.fileno())
