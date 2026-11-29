"""Exercise project/flow storage through the existing workspace and move owners."""
import json
from pathlib import Path

import pytest

from cgi_pipeline.core import run_archive, workspace
from cgi_pipeline.core import workspace_relocation as move
from cgi_pipeline.core import workspace_relocation_evidence as evidence
from test_workspace import root
from test_workspace_relocation import relocation_case, seal, add_old_operation, recover


def begin(task_id, **kwargs):
    payload = dict(task_id=task_id, project='default', asset_name='one-task')
    payload.update(kwargs)
    workspace.start_operation(payload, 'api')
    return payload


@pytest.mark.parametrize('namespace', ['ysj/blenderToMaya', 'ysj/RigUpdate', 'ysj/proxyRig'])
def test_allocate_resume_and_verify_flow(root, namespace):
    first = begin('api-first', project='ysj', workspace_project=namespace,
                  business_task_id='PL900')
    expected = root / 'projects' / namespace / 'PL900'
    assert Path(first['run_dir']) == expected
    assert workspace.verify_workspace_identity(expected, 'PL900', namespace, 'PL900')['project'] == namespace
    second = begin('api-second', project='ysj', workspace_project=namespace,
                   business_task_id='PL900', workspace_id='PL900')
    assert second['run_dir'] == first['run_dir']
    assert run_archive._find_existing_run_dir('PL900', namespace) == expected
    assert first['project'] == 'ysj'


@pytest.mark.parametrize('namespace', [
    '', '/ysj', 'ysj/', 'ysj//proxyRig', 'ysj/../proxyRig',
    'ysj/..', '../ysj', 'ysj/./proxyRig', 'ysj\\proxyRig',
    'ysj/proxyRig/extra', 'X:/outside', 'ysj/flow:other',
])
def test_reject_unsafe_storage_namespace(root, namespace):
    with pytest.raises(workspace.WorkspaceError):
        workspace.workspace_project({'workspace_project': namespace})


def test_exact_flow_identity_not_other_flow(root):
    first = begin('api-first', workspace_project='ysj/proxyRig', business_task_id='PL900')
    with pytest.raises(workspace.WorkspaceError):
        workspace.verify_workspace_identity(first['run_dir'], 'PL900', 'ysj/RigUpdate', 'PL900')


def test_flat_to_flow_move_and_original_operation_recovery(relocation_case):
    c = relocation_case
    original, paths, audit = add_old_operation(c)
    audit_before = audit.read_bytes()
    c.target = c.root / 'projects/ysj/proxyRig/TARGET'
    c.target.parent.mkdir(parents=True)
    c.params['target_project'] = 'ysj/proxyRig'
    c.manifest.update(target_project='ysj/proxyRig', target_root=str(c.target))
    seal(c)
    receipt = move.relocate_workspace(c.params, c.context)
    assert receipt['status'] == 'SUCCESS'
    assert receipt['output']['binding']['project'] == 'ysj/proxyRig'
    assert not c.source.exists()
    assert (c.target / 'outputs/original.ma').read_bytes() == b'opaque production bytes\x00\xff'
    assert audit.read_bytes() == audit_before
    workspace.verify_workspace_identity(c.target, 'TARGET', 'ysj/proxyRig', 'TARGET', 'api-relocate')
    recovered = recover(c)
    assert recovered['status'] == 'SUCCESS'
    assert move.relocation_for_root(c.source)['binding']['workspace_root'] == str(c.target)
    from cgi_pipeline.server.internals import get_task_result
    old = get_task_result('api-old')
    assert old['status'] == 'SUCCESS'
    assert Path(old['run_dir']) == c.target
    assert old['workspace_project'] == 'ysj/proxyRig'


def test_nested_source_route_does_not_recreate_old_root(relocation_case):
    c = relocation_case
    source = c.root / 'projects/ysj/blenderToMaya/TARGET'
    source.parent.mkdir(parents=True)
    c.source.rename(source)
    c.source = source
    workspace._write(source / '.info/run_state.json',
                     dict(wf_id='TARGET', project='ysj/blenderToMaya', business_task_id='TARGET'))
    c.params['source_project'] = 'ysj/blenderToMaya'
    c.manifest.update(source_project='ysj/blenderToMaya', source_root=str(source))
    c.activity.update(target_project='ysj/blenderToMaya', workspace_root=str(source))
    seal(c)
    assert move.relocate_workspace(c.params, c.context)['status'] == 'SUCCESS'
    assert move.relocation_for_root(source)['target_root'] == str(c.target)
    with pytest.raises(workspace.WorkspaceError, match='committed storage namespace'):
        move.assert_submission_location('ysj/blenderToMaya', 'TARGET')


def test_nested_maintenance_records_keep_full_namespace(relocation_case):
    c = relocation_case
    nested = c.root / 'projects/cgi_pipeline/maintenance/MAINT'
    nested.parent.mkdir(parents=True)
    c.maintenance.rename(nested)
    c.maintenance = nested
    workspace._write(nested / '.info/run_state.json',
                     dict(wf_id='MAINT', project='cgi_pipeline/maintenance', business_task_id='MAINT'))
    c.context.extras['workspace_project'] = 'cgi_pipeline/maintenance'
    seal(c)
    result = move.relocate_workspace(c.params, c.context)
    assert result['status'] == 'SUCCESS'
    state = workspace._read(workspace.operation_paths(nested, 'api-relocate')['state'])
    assert state['workspace_project'] == 'cgi_pipeline/maintenance'


def test_public_mcp_model_accepts_project_flow():
    from cgi_pipeline.server.models import ExecuteApiInput
    value = ExecuteApiInput(api_id='pipeline.workspace.relocate',
                            workspace_project='ysj/proxyRig', business_task_id='PL900')
    assert value.workspace_project == 'ysj/proxyRig'


@pytest.mark.parametrize('namespace', ['ysj/blenderToMaya', 'ysj', 'ysj/RigUpdate', 'default'])
def test_workflow_and_resident_pool_use_the_same_namespace(namespace):
    from cgi_pipeline.core.runtime_pool import RuntimePool
    from cgi_pipeline.server.models import ExecuteWorkflowInput
    model = ExecuteWorkflowInput(workflow_id='blender_to_maya_full_build', workspace_project=namespace)
    assert model.workspace_project == namespace
    assert json.loads(RuntimePool._key(namespace, 'PL900')) == [namespace, 'PL900']


@pytest.mark.parametrize('namespace', ['ysj/flow.', 'ysj/CON', 'ysj/proxyRig/extra'])
def test_workflow_storage_and_resident_pool_reject_invalid_names(namespace):
    from pydantic import ValidationError
    from cgi_pipeline.core.runtime_pool import RuntimePool, RuntimePoolError
    from cgi_pipeline.server.models import ExecuteWorkflowInput
    with pytest.raises(ValidationError):
        ExecuteWorkflowInput(workflow_id='blender_to_maya_full_build', workspace_project=namespace)
    with pytest.raises(workspace.WorkspaceError):
        workspace.workspace_project({'workspace_project': namespace})
    with pytest.raises(RuntimePoolError):
        RuntimePool._key(namespace, 'PL900')
