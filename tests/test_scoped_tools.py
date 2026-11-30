"""Public boundary tests through the same FastMCP schema used by clients."""
import asyncio
import copy
from types import SimpleNamespace

import jsonschema
import pytest
from fastmcp import Client

from cgi_pipeline.catalog import snapshot
from cgi_pipeline.contracts import ApiContractError
from cgi_pipeline.server import session_targets, tools_scoped
from cgi_pipeline.server.public_surface import SCOPED_TOOLS
from cgi_pipeline.server.scope_routes import require_scope
from cgi_pipeline.server.scoped_templates import scoped_templates
from test_mcp_contract_delivery import make_server


def test_every_manifest_has_bindable_scoped_templates():
    async def scenario():
        async with Client(make_server()) as client:
            schemas = {t.name: t.inputSchema for t in await client.list_tools()}
            specs, version = snapshot()
            for spec in specs.values():
                for template in scoped_templates(spec, version):
                    assert template['tool'] in SCOPED_TOOLS
                    args = copy.deepcopy(template['arguments'])
                    for item in template['requires_binding']:
                        value = (item.get('choices') or [None])[0]
                        kind = item.get('type', 'string')
                        if value is None:
                            value = {'string': 'fixture', 'integer': 1, 'int': 1, 'object': {},
                                     'number': 1.0, 'boolean': True, 'array': []}[kind]
                        parent = args
                        for key in item['path'][:-1]:
                            parent = parent[key]
                        parent[item['path'][-1]] = value
                    jsonschema.validate(args, schemas[template['tool']])
    asyncio.run(scenario())


@pytest.mark.parametrize('api,values', [
    ('maya.asset.exec_code', {'code': 'pass'}),
    ('maya.asset.save_scene', {'save_path': 'scene.ma'}),
    ('maya.asset.maya_master_cleanup', {'mode':'fix'}),
    ('maya.animation.time.manage', {'action': 'set_current', 'time': 1}),
    ('blender.scene.nodes.create', {'items': []}),
    ('pipeline.runtime.status', {}),
    ('pipeline.window.capture', {}),
    ('maya.scene.geometry.fit_chain_evidence', {'chains': [], 'write_views': True}),
])
def test_inspect_rejects_cross_scope_before_target_resolution(monkeypatch, api, values):
    def forbid(*args, **kwargs):
        pytest.fail('a rejected call selected a DCC or dispatched work')
    monkeypatch.setattr(tools_scoped, 'selected', forbid)
    monkeypatch.setattr(tools_scoped, 'submit', forbid)
    result = asyncio.run(tools_scoped.scoped_session_call('inspect_scene')(
        'missing', tools_scoped.Call(api_id=api, params=values)))
    assert result['status'] == 'BLOCKED' and result['dispatched'] is False


def test_batch_rejects_last_cross_scope_step_before_first_edit(monkeypatch):
    monkeypatch.setattr(tools_scoped, 'selected', lambda *_: pytest.fail('batch partly admitted'))
    calls = [tools_scoped.Call(api_id='maya.scene.nodes.create', params={'items': []}),
             tools_scoped.Call(api_id='maya.asset.exec_code', params={'code': 'pass'})]
    result = asyncio.run(tools_scoped.edit_scene('missing', calls))
    assert result['status'] == 'BLOCKED' and 'run_script' in result['error']


def test_read_write_branches_are_distinct():
    specs, _ = snapshot()
    spec = specs['maya.animation.time.manage']
    assert require_scope(spec, {'action': 'query'}, 'inspect_scene')['action'] == 'query'
    with pytest.raises(ApiContractError, match='inspect_scene'):
        require_scope(spec, {'action': 'query'}, 'edit_scene')


def test_discovery_only_observes(monkeypatch):
    from cgi_pipeline.capabilities.pipeline.gui_session import handler
    monkeypatch.setattr(session_targets, 'RuntimePool', lambda: SimpleNamespace(status=lambda: []))
    def observe(*, reconcile):
        assert reconcile is False
        return []
    monkeypatch.setattr(handler, 'list_sessions', observe)
    assert session_targets.inventory(foreground=False) == []


def test_gui_session_discovery_uses_allocated_id(tmp_path, monkeypatch):
    from cgi_pipeline.capabilities.pipeline.gui_session import handler
    from cgi_pipeline.core import workspace

    project = "ysj/proxyRig"
    allocated_id = "api-c12345678901"
    folder = tmp_path / "projects/ysj/proxyRig/20261117_ttxgC"
    (folder / ".info").mkdir(parents=True)
    workspace._write(folder / ".info/run_state.json", {"wf_id": allocated_id, "project": project})
    monkeypatch.setattr(workspace.run_archive, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(handler, "list_sessions", lambda *, reconcile: [
        {"project": project, "workspace_id": folder.name, "run_dir": str(folder),
         "session_id": "a"*32, "maya": {"pid": 1, "port": 7004}, "state": "PORT_LISTENING"}
    ])

    session_id = session_targets.gui_id(project, allocated_id, "a"*32)
    rows = session_targets.inventory("maya", resident=False, foreground=False)
    assert rows[0]["session_id"] == session_id
    assert rows[0]["workspace_id"] == allocated_id

    workspace._write(folder / ".info/run_state.json", {"wf_id": allocated_id, "project": "other"})
    assert session_targets.inventory("maya", resident=False, foreground=False) == []


def test_expired_host_never_relaunches(monkeypatch):
    from cgi_pipeline.core import dcc_factory, workspace
    monkeypatch.setattr(dcc_factory, '_warm_pool', {})
    monkeypatch.setattr(dcc_factory, 'WarmWorkerProxy', lambda *_: pytest.fail('recreated host'))
    ref = dict(host='maya', worker_id='old', pid=123, generation='a', runtime_id='slot-1')
    with pytest.raises(workspace.WorkspaceError, match='no longer live'):
        dcc_factory.existing_host({'api_context': {'session_ref': ref}, 'runtime': ref}, 'maya')



def test_receiving_dcc_refuses_changed_session_pid(monkeypatch):
    import os
    from cgi_pipeline import execution
    monkeypatch.setattr(execution, 'load_handler', lambda *a, **kw: pytest.fail('wrong process ran handler'))
    result = execution.execute_api('maya.scene.selection.get', {}, {'execution_mode': 'foreground',
                    'foreground_port': 7001, 'session_ref': {'pid': os.getpid() + 10, 'host': 'maya'}})
    assert result['error_code'] == 'SESSION_UNAVAILABLE' and result['status'] == 'BLOCKED'


def test_workflow_help_matches_source_requirement():
    from cgi_pipeline.core.workflow_engine import load_workflow, workflow_input_contract
    info = workflow_input_contract(load_workflow('blender_to_maya_full_build'))
    template = info['mcp_call_template']
    assert template['tool'] == 'run_workflow'
    assert len(template['requires_binding'][0]['alternatives']) == 3



def test_public_geometry_help_marks_explicit_intermediate_input():
    specs, version = snapshot()
    spec = specs["maya.scene.geometry.inspect"]
    assert spec["inputs"]["allow_intermediate"]["default"] is False
    assert "intermediate" in spec["outputs"]
    assert scoped_templates(spec, version)[0]["arguments"]["call"]["params"]["allow_intermediate"] is False


def test_task_recovery_options_are_discoverable_in_both_identity_branches():
    from cgi_pipeline.server.models import TaskQueryInput

    async def scenario():
        async with Client(make_server()) as client:
            schema = next(t.inputSchema for t in await client.list_tools() if t.name == "get_task_result")
            # Validate the published schema, then verify what a oneOf-only client sees.
            for identity in ({"task_id": "api-fixture"}, {"operation_key": "cgi-fixturea"}):
                jsonschema.validate({"params": {**identity, "detail": True, "wait_sec": 0}}, schema)
                assert TaskQueryInput.model_validate({**identity, "detail": True, "wait_sec": 0}).detail
            params = schema["properties"]["params"]
            if "$ref" in params:
                params = schema["$defs"][params["$ref"].split("/")[-1]]
            assert len(params["oneOf"]) == 2
            assert all({"detail", "wait_sec"} <= branch["properties"].keys() for branch in params["oneOf"])

    asyncio.run(scenario())


def test_scene_script_and_single_and_batch_edits_preserve_workspace(monkeypatch):
    submitted = []
    external = {"host": "maya", "kind": "external", "port": 7001}

    async def selected(*args, **kwargs):
        return external

    async def collect(model):
        submitted.append(model)
        return {"status": "SUCCESS"}

    monkeypatch.setattr(tools_scoped, "selected", selected)
    monkeypatch.setattr(tools_scoped, "execute_api_tool", collect)
    monkeypatch.setattr(tools_scoped, "execute_batch_tool", collect)
    workspace = tools_scoped.Workspace(project="ysj", business_task_id="P049", asset_name="sunWuKong")
    call = tools_scoped.Call(api_id="maya.scene.nodes.create", params={"items": []})
    asyncio.run(tools_scoped.run_script("external", "result = {}", workspace=workspace))
    asyncio.run(tools_scoped.edit_scene("external", [call], workspace=workspace))
    asyncio.run(tools_scoped.edit_scene("external", [call, call], workspace=workspace))
    assert len(submitted) == 3
    for model in submitted:
        assert (model.project, model.business_task_id, model.asset_name) == ("ysj", "P049", "sunWuKong")

    external.update(project="ysj/current", workspace_id="P050")
    for submit in (
        tools_scoped.run_script("external", "result = {}", workspace=workspace),
        tools_scoped.edit_scene("external", [call, call], workspace=workspace),
    ):
        result = asyncio.run(submit)
        assert result["error_code"] == "SESSION_TARGET_CONFLICT" and result["dispatched"] is False
    assert len(submitted) == 3
