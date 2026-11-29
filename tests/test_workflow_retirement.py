from cgi_pipeline.core import workflow_engine
from cgi_pipeline.server import internals


def test_retired_binding_workflow_is_not_submitted_or_discoverable(monkeypatch):
    workflow_id = 'tex_to_rig_verify_and_sync'

    def forbidden(*args, **kwargs):
        raise AssertionError('A retired workflow must stop before binding or starting any worker.')

    monkeypatch.setattr(internals, '_bind_workspace', forbidden)
    monkeypatch.setattr(internals, '_ensure_worker', forbidden)
    assert workflow_id not in {item['workflow_id'] for item in workflow_engine.list_workflows()}
    assert workflow_engine.load_workflow(workflow_id)['status'] == 'retired'
    result = internals._submit_workflow({'workflow_id': workflow_id, 'extra_params': {'mode': 'check'}})
    assert result['status'] == 'BLOCKED' and result['error_code'] == 'WORKFLOW_RETIRED'
    assert result['dispatched'] is False
    assert 'rig-update-latest-asset' in result['recovery_hint']
