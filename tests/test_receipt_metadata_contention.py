"""Workspace JSON publication can briefly deny concurrent receipt readers."""

import errno
import json
from pathlib import Path

import pytest

from cgi_pipeline.contracts import make_api_receipt
from cgi_pipeline.core import workspace
from cgi_pipeline.server.task_results import query_task_result


@pytest.mark.parametrize(('shared_reads', 'has_receipt'), [(2, True), (4, True), (4, False)])
def test_open_scene_keeps_original_result_when_operation_state_is_busy(
    tmp_path, monkeypatch, shared_reads, has_receipt
):
    task_id = 'api-a82838c29c10'
    operation = tmp_path / 'workspace' / '.info' / 'operations' / task_id
    operation.mkdir(parents=True)
    state_path = operation / 'state.json'
    state_path.write_text(json.dumps({'task_id': task_id}), encoding='utf-8')
    report = operation / 'REPORT.md'
    report.touch()
    result = {'task_id': task_id, 'status': 'SUCCESS', 'terminal': True, 'report_path': str(report)}
    if has_receipt:
        result['receipt'] = make_api_receipt(
            'maya.asset.maya_open_scene', '1.1.0', 'SUCCESS', 0.0,
            output={'scene': 'seed.ma', 'modified': False, 'mesh_count': 1, 'joint_count': 1})
    read_text = Path.read_text
    seen = []

    def contended(path, *args, **kwargs):
        if path == state_path:
            seen.append(path)
            if len(seen) <= shared_reads:
                raise PermissionError(errno.EACCES, 'Permission denied', str(path))
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', contended)
    monkeypatch.setattr(workspace.time, 'sleep', lambda _: None)
    reply = query_task_result(task_id, tmp_path / 'audit', read=lambda _: dict(result), steps_for=lambda _: [])
    assert reply['task_id'] == task_id
    assert len(seen) == min(shared_reads + 1, 4)
    if has_receipt:
        assert reply['status'] == 'SUCCESS' and reply['receipt'] == result['receipt']
    else:
        assert reply['status'] == 'NEEDS_ATTENTION'
        assert reply['error_code'] == 'WORKSPACE_METADATA_UNAVAILABLE'
        assert 'get_task_result' in reply['recovery_hint']
