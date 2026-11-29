"""Hosted MCP selection accepts only the connection's verified workspace."""

import asyncio
from hashlib import sha256
import json
from secrets import token_urlsafe
import time

from fastmcp import Client
import httpx

from cgi_pipeline.core import run_archive
from cgi_pipeline.core.audit_journal import append_submission
from cgi_pipeline.server import operation_keys, session_targets, tools_operations, tools_readonly, tools_scoped
from cgi_pipeline.server.host_context import configured_http_verifier
from cgi_pipeline.server.server import PipelineMCP


def make_server(monkeypatch, tmp_path):
    monkeypatch.setattr(operation_keys, 'REPOSITORY_ROOT', tmp_path)
    monkeypatch.setattr(run_archive, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(run_archive, '_cached_run_dir', lambda _id: None)
    for order in ('QA031', 'QA032'):
        run_archive._write_run_state(tmp_path / 'projects' / 'default' / order, order,
                                     'default', '验收样件', order)
    cgi = PipelineMCP('host selection regression', auth=configured_http_verifier())
    tools_readonly.register_readonly_tools(cgi)
    tools_scoped.register_scoped_tools(cgi)
    return cgi


def test_strict_stdio_workflow_lookup_and_zero_registration(monkeypatch, tmp_path):
    monkeypatch.delenv('CGI_MCP_HTTP_GRANTS_FILE', raising=False)
    monkeypatch.delenv('CGI_MAYA_TARGET_WORKSPACE_ID', raising=False)
    monkeypatch.setenv('CGI_MCP_REQUIRE_WORK_ORDER', '1')
    cgi = make_server(monkeypatch, tmp_path)
    dispatches = []

    def submit(payload):
        dispatches.append(payload)
        return {'status': 'SUBMITTED', 'task_id': payload['task_id']}

    monkeypatch.setattr(tools_operations, '_submit_workflow', submit)
    workflow = {'workflow_id': 'blender_to_maya_full_build', 'wait': False,
                'source_path': 'fixture.blend', 'operation_key': 'cgi-workorder-key'}

    async def run():
        async with Client(cgi) as client:
            async def call(tool, arguments):
                return (await client.call_tool(tool, arguments, raise_on_error=False)).structured_content

            lookup = await call('list_workflows', {})
            assert lookup['work_order']['status'] == 'SELECTION_REQUIRED'
            assert '已登记的工单' in lookup['work_order']['summary']
            assert 'arguments' not in lookup['workflows'][0]['mcp_call_template']
            for guessed in ({}, {'business_task_id': 'QA031'}, {'business_task_id': 'QA999'}):
                refusal = await call('run_workflow', {'params': {**workflow, **guessed}})
                assert refusal['error_code'] == 'WORK_ORDER_CONFIRMATION_REQUIRED'
                assert refusal['display']['summary'] == lookup['work_order']['summary']
                assert refusal['dispatched'] is False and 'task_id' not in refusal
            assert dispatches == []
            assert not (tmp_path / 'mcp-operations.sqlite3').exists()
            monkeypatch.setenv('CGI_MAYA_TARGET_PROJECT', 'default')
            monkeypatch.setenv('CGI_MAYA_TARGET_WORKSPACE_ID', 'QA999')
            missing = await call('run_workflow', {'params': workflow})
            assert missing['error_code'] == 'WORK_ORDER_BINDING_UNAVAILABLE'
            monkeypatch.setenv('CGI_MAYA_TARGET_WORKSPACE_ID', 'QA031')
            order = (await call('list_workflows', {}))['work_order']
            assert order['label'] == 'QA031《验收样件》'
            args = order['arguments']
            assert args == {'project': 'default', 'workspace_project': 'default',
                            'workspace_id': 'QA031', 'business_task_id': 'QA031'}
            for disagree in ({'business_task_id': 'QA032'}, {'project': 'other'},
                             {'workspace_project': 'other'}, {'workspace_id': None}):
                refusal = await call('run_workflow', {'params': {**workflow, **disagree}})
                assert refusal['error_code'] == 'WORK_ORDER_BINDING_CONFLICT'
                assert refusal['dispatched'] is False and 'task_id' not in refusal
            assert dispatches == []
            assert not (tmp_path / 'mcp-operations.sqlite3').exists()
            first = await call('run_workflow', {'params': workflow})
            second = await call('run_workflow', {'params': {**workflow, **args}})
            assert first['task_id'] == second['task_id']
            assert len(dispatches) == 1
            assert all(dispatches[0][key] == value for key, value in args.items())

            monkeypatch.delenv('CGI_MCP_REQUIRE_WORK_ORDER')
            legacy = {'params': {**workflow, 'business_task_id': 'LEGACY-new', 'operation_key': 'cgi-legacy-create'}}
            assert (await call('run_workflow', legacy))['status'] == 'SUBMITTED'
            assert dispatches[1]['business_task_id'] == 'LEGACY-new'
            assert dispatches[1]['workspace_id'] is None

    asyncio.run(run())


def test_native_http_connections_isolate_selection_and_revoke(monkeypatch, tmp_path):
    registry = tmp_path / 'connections.json'
    monkeypatch.setenv('CGI_MCP_HTTP_GRANTS_FILE', str(registry))
    monkeypatch.setenv('CGI_MAYA_TARGET_WORKSPACE_ID', 'QA031')
    monkeypatch.setenv('CGI_MAYA_TARGET_PROJECT', 'default')
    expires = int(time.time()) + 120
    grants, tokens = {}, {}
    workflow_id = 'blender_to_maya_full_build'

    def source_for(order):
        return (tmp_path / (order or 'no-order') / 'seed.blend').as_posix()

    def grant(name, order=None, session=None, expiry=expires):
        secret = token_urlsafe(32)
        tokens[name] = secret
        binding = None if order is None else {'project': 'default', 'workspace_project': 'default',
                                               'workspace_id': order, 'maya_session_id': session}
        fingerprint = sha256(secret.encode('ascii')).hexdigest()
        grants[fingerprint] = {'user_id': name, 'client_id': 'fixture-native-host',
                               'connection_id': f'connection-{name}', 'expires_at': expiry, 'binding': binding,
                               'workflows': [{'workflow_id': workflow_id, 'source_path': source_for(order)}]}
        return fingerprint

    maya_a, maya_b = 'resident:qa31:current:local', 'resident:qa32:current:local'
    grant_a = grant('alice', 'QA031', maya_a)
    grant('bob', 'QA032', maya_b)
    grant('unbound')
    grant('expired', 'QA031', maya_a, expires - 240)
    grant('restarted', 'QA031', 'resident:qa31:old:local')

    def set_registry():
        registry.write_text(json.dumps({'grants': grants}), encoding='utf-8')

    set_registry()
    cgi = make_server(monkeypatch, tmp_path)
    rows = [{'session_id': session, 'kind': 'resident', 'state': 'LIVE', 'host': 'maya',
             'project': 'default', 'workspace_id': order}
            for session, order in ((maya_a, 'QA031'), (maya_b, 'QA032'))]
    side_effects = []
    workflow_submissions, result_reads = [], []
    audit_dir = tmp_path / 'audit'

    def inventory(host='all', **_kwargs):
        return [row for row in rows if host in ('all', row['host'])]

    async def dispatch(params):
        side_effects.append((params._session_ref['session_id'], params.workspace_id))
        return {'status': 'SUCCESS', 'task_id': 'api-maya-selection'}

    def submit_workflow(payload):
        workflow_submissions.append(payload)
        return {'status': 'WORKFLOW_SUCCESS', 'task_id': payload['task_id'], 'workflow_id': payload['workflow_id']}

    def read_result(task_id):
        result_reads.append(task_id)
        return {'status': 'WORKFLOW_SUCCESS', 'task_id': task_id, 'workflow_id': workflow_id}

    monkeypatch.setattr(session_targets, 'inventory', inventory)
    monkeypatch.setattr(tools_scoped, 'execute_api_tool', dispatch)
    monkeypatch.setattr(tools_operations, '_submit_workflow', submit_workflow)
    monkeypatch.setattr(tools_readonly, 'get_task_result', read_result)
    monkeypatch.setattr(tools_readonly, 'AUDIT_DIR', audit_dir)
    monkeypatch.setattr(tools_operations, 'AUDIT_DIR', audit_dir)
    app = cgi.http_app(transport='streamable-http', stateless_http=True, json_response=True)

    async def verify():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1'
        ) as client:
            async def invoke(name, tool=None, args=None):
                headers = {'accept': 'application/json, text/event-stream', 'MCP-Protocol-Version': '2025-06-18',
                           'Mcp-Session-Id': 'untrusted-client-value', 'X-CGI-Workspace': 'QA031'}
                if name:
                    headers['authorization'] = f'Bearer {tokens[name]}'
                body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
                if tool:
                    body.update(method='tools/call', params={'name': tool, 'arguments': args})
                return await client.post('/mcp', headers=headers, json=body)

            async def call(name, tool, args):
                reply = await invoke(name, tool, args)
                assert reply.status_code == 200, reply.text
                return reply.json()['result']['structuredContent']

            for name in (None, 'expired'):
                assert (await invoke(name, 'list_sessions', {'host': 'maya'})).status_code == 401
            advertised = (await invoke('alice')).json()['result']['tools']
            assert {tool['name'] for tool in advertised} == {
                'list_apis', 'api_help', 'list_workflows', 'run_workflow', 'get_task_result',
                'list_sessions', 'get_session', 'inspect_current_scene', 'inspect_scene',
            }
            for tool in ('start_session', 'release_workspace', 'write_files', 'inspect_files', 'run_script'):
                assert (await call('alice', tool, {}))['error_code'] == 'SHARED_PROFILE_TOOL_UNAVAILABLE'
            apis = (await call('alice', 'list_apis', {}))['apis']
            assert {api['api_id'] for api in apis} == {'maya.asset.maya_get_scene_info', 'maya.scene.selection.get'}
            assert (await call('alice', 'api_help', {'api_id': 'maya.asset.save_scene'}))['status'] == 'BLOCKED'
            alice, bob = await asyncio.gather(
                call('alice', 'list_sessions', {'host': 'maya'}), call('bob', 'list_sessions', {'host': 'maya'}))
            assert [row['session_id'] for row in alice['sessions']] == [maya_a]
            assert [row['session_id'] for row in bob['sessions']] == [maya_b]
            assert alice['selection']['source'] == bob['selection']['source'] == 'authenticated_host'
            assert (await call('alice', 'get_session', {'session_id': maya_b}))['status'] == 'BLOCKED'
            for name, code in (('unbound', 'MAYA_TARGET_CONFIRMATION_REQUIRED'),
                               ('restarted', 'MAYA_TARGET_BINDING_UNAVAILABLE')):
                refusal = await call(name, 'inspect_current_scene', {})
                assert refusal['error_code'] == code and refusal['dispatched'] is False
                assert '在宿主' in refusal['error']
            wrong = {'session_id': maya_b, 'call': {'api_id': 'maya.asset.save_scene',
                     'params': {'save_path': 'never.ma'}}, 'operation_key': 'cgi-cross-workspace'}
            assert (await call('alice', 'save_scene', wrong))['error_code'] == 'SHARED_PROFILE_TOOL_UNAVAILABLE'
            cross = {'session_id': maya_b, 'call': {'api_id': 'maya.asset.maya_get_scene_info'}}
            assert (await call('alice', 'inspect_scene', cross))['error_code'] == 'MAYA_TARGET_BINDING_CONFLICT'
            refused = await call('alice', 'run_workflow', {'params': {'workflow_id': 'approval',
                                 'business_task_id': 'QA032', 'operation_key': 'cgi-cross-workflow'}})
            assert refused['error_code'] == 'WORK_ORDER_BINDING_CONFLICT'
            unbound = await call('unbound', 'list_workflows', {})
            assert unbound['work_order']['status'] == 'SELECTION_REQUIRED'
            assert 'error_code' not in unbound['work_order']
            assert 'arguments' not in unbound['workflows'][0]['mcp_call_template']
            alice_catalog = await call('alice', 'list_workflows', {})
            options = alice_catalog['work_order']
            assert options['asset_name'] == '验收样件' and 'asset_name' not in options['arguments']
            approved = alice_catalog['workflows'][0]['mcp_call_template']['arguments']['params']
            assert approved['source_path'] == source_for('QA031')
            command = {**approved, 'operation_key': 'cgi-workflow-scope', 'wait': False}
            for change in ({'source_path': source_for('QA032')}, {'extra_params': {'pack_textures': True}},
                           {'scene_action': 'open'}):
                reply = await call('alice', 'run_workflow', {'params': {**command, **change}})
                assert reply['error_code'] == 'WORKFLOW_INPUT_NOT_AUTHORIZED'
            assert side_effects == [] and workflow_submissions == []
            assert not (tmp_path / 'mcp-operations.sqlite3').exists()

            first = await call('alice', 'run_workflow', {'params': command})
            task_id = first['task_id']
            assert first['status'] == 'WORKFLOW_SUCCESS' and len(workflow_submissions) == 1
            by_id = {'params': {'task_id': task_id, 'wait_sec': 0}}
            by_key = {'params': {'operation_key': command['operation_key'], 'wait_sec': 0}}
            assert (await call('alice', 'get_task_result', by_id))['task_id'] == task_id
            assert (await call('alice', 'get_task_result', by_key))['task_id'] == task_id
            denied = await call('bob', 'get_task_result', by_id)
            assert denied == await call('bob', 'get_task_result', {'params': {'task_id': 'wf-nonexistent'}})
            assert denied['error_code'] == 'SHARED_RECEIPT_UNAVAILABLE' and 'task_id' not in denied
            assert (await call('bob', 'get_task_result', by_key))['error_code'] == 'SHARED_RECEIPT_UNAVAILABLE'
            bob_template = (await call('bob', 'list_workflows', {}))['workflows'][0]['mcp_call_template']['arguments']['params']
            assert (await call('bob', 'run_workflow', {'params': {**bob_template,
                          'operation_key': command['operation_key']}}))['error_code'] == 'SHARED_RECEIPT_UNAVAILABLE'
            assert (await call('alice', 'run_workflow', {'params': command}))['task_id'] == task_id
            assert len(workflow_submissions) == 1 and result_reads == [task_id]
            unkeyed = await call('alice', 'run_workflow', {'params': {**approved, 'wait': False}})
            assert (await call('alice', 'get_task_result', {'params': {'task_id': unkeyed['task_id']}}))['task_id'] == unkeyed['task_id']
            assert (await call('bob', 'get_task_result', {'params': {'task_id': unkeyed['task_id']}}))['error_code'] == 'SHARED_RECEIPT_UNAVAILABLE'

            old_id, old_key = 'wf-033accepted', 'old-workflow-key'
            operation_keys._claim(old_key, 'legacy-fingerprint', old_id)
            operation_keys._store(old_key, {'status': 'WORKFLOW_SUCCESS', 'task_id': old_id})
            append_submission(audit_dir, old_id, workflow_id, 'cgi_queue', 'DISPATCHING',
                              metadata=options['arguments'])
            original = {'params': {'operation_key': old_key, 'wait_sec': 0}}
            assert (await call('alice', 'get_task_result', original))['task_id'] == old_id
            assert (await call('bob', 'get_task_result', original))['error_code'] == 'SHARED_RECEIPT_UNAVAILABLE'
            await asyncio.gather(call('alice', 'inspect_current_scene', {}), call('bob', 'inspect_current_scene', {}))
            assert sorted(side_effects) == [(maya_a, 'QA031'), (maya_b, 'QA032')]
            grants.pop(grant_a)
            set_registry()
            assert (await invoke('alice', 'inspect_current_scene', {})).status_code == 401
            assert (await call('bob', 'list_workflows', {}))['work_order']['arguments']['workspace_id'] == 'QA032'
            assert len(side_effects) == 2

    asyncio.run(verify())
