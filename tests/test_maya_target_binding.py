"""Maya metadata discovery grants no session execution authority."""

import asyncio

from fastmcp import Client
import pytest

from cgi_pipeline.server import session_targets, tools_scoped
from cgi_pipeline.server.server import PipelineMCP


@pytest.fixture
def setup(monkeypatch):
    for name in ('SESSION_ID', 'WORKSPACE_ID', 'PROJECT'):
        monkeypatch.delenv('CGI_MAYA_TARGET_' + name, raising=False)
    rows = [
        {'session_id': f'resident:r{number}:g1:w{number}', 'kind': 'resident', 'state': 'LIVE',
         'host': 'maya', 'project': 'default', 'workspace_id': workspace, 'pid': number}
        for number, workspace in ((31, 'QA031'), (32, 'QA032'))
    ]
    dispatched = []

    def inventory(host='all', **kwargs):
        return [row for row in rows if host in ('all', row['host'])]

    async def dispatch(params):
        dispatched.append((params.api_id, params._session_ref['session_id'], params.workspace_id))
        return {'status': 'SUCCESS', 'business_status': 'SUCCESS', 'task_id': 'api-probe'}

    monkeypatch.setattr(session_targets, 'inventory', inventory)
    monkeypatch.setattr(tools_scoped, 'execute_api_tool', dispatch)
    cgi = PipelineMCP('CGI session binding test')
    tools_scoped.register_scoped_tools(cgi)
    return cgi, rows, dispatched


def inspect(session_id):
    return {'session_id': session_id, 'call': {'api_id': 'maya.scene.selection.get'}}


def save(session_id, workspace):
    return {'session_id': session_id,
            'workspace': {'workspace_id': workspace, 'workspace_project': 'default'},
            'operation_key': 'cgi-maya-target-gate-1',
            'call': {'api_id': 'maya.asset.save_scene', 'params': {'save_path': 'proof.ma'}}}


def test_discovery_and_metadata_cannot_mint_a_binding(setup):
    cgi, rows, dispatched = setup

    async def check():
        async with Client(cgi) as client:
            listing = (await client.call_tool('list_sessions', {'host': 'maya'})).structured_content
            guesses = [row['session_id'] for row in listing['sessions']]
            assert listing['selection']['status'] == 'MULTIPLE_LIVE_SESSIONS'
            assert 'session_id' not in listing['selection']
            for guess, row in zip(guesses, rows):
                meta = (await client.call_tool('get_session', {'session_id': guess})).structured_content
                assert meta['session']['workspace_id'] == row['workspace_id']
                for tool, args in (('inspect_scene', inspect(guess)), ('save_scene', save(guess, row['workspace_id']))):
                    reply = await client.call_tool(tool, args, raise_on_error=False)
                    receipt = reply.structured_content
                    assert reply.is_error
                    assert receipt['error_code'] == 'MAYA_TARGET_CONFIRMATION_REQUIRED'
                    assert receipt['dispatched'] is False and 'task_id' not in receipt

    asyncio.run(check())
    assert dispatched == []


def test_trusted_work_order_maps_to_one_live_session_and_rejects_conflicts(setup, monkeypatch):
    cgi, rows, dispatched = setup
    monkeypatch.setenv('CGI_MAYA_TARGET_WORKSPACE_ID', 'QA032')
    monkeypatch.setenv('CGI_MAYA_TARGET_PROJECT', 'default')
    wanted = rows[1]['session_id']

    async def check():
        async with Client(cgi) as client:
            listing = (await client.call_tool('list_sessions', {'host': 'maya'})).structured_content
            assert listing['selection'] == {'status': 'BOUND', 'source': 'host_workspace',
                                            'session_id': wanted, 'project': 'default', 'workspace_id': 'QA032'}
            wrong = await client.call_tool('inspect_scene', inspect(rows[0]['session_id']), raise_on_error=False)
            assert wrong.structured_content['error_code'] == 'MAYA_TARGET_BINDING_CONFLICT'
            other_work_order = await client.call_tool('save_scene', save(wanted, 'QA031'), raise_on_error=False)
            assert other_work_order.structured_content['error_code'] == 'SESSION_TARGET_CONFLICT'
            assert (await client.call_tool('inspect_scene', inspect(wanted))).structured_content['status'] == 'SUCCESS'
            assert (await client.call_tool('save_scene', save(wanted, 'QA032'))).structured_content['status'] == 'SUCCESS'

    asyncio.run(check())
    assert dispatched == [('maya.scene.selection.get', wanted, 'QA032'), ('maya.asset.save_scene', wanted, 'QA032')]


def test_old_exact_session_call_with_unique_target_or_host_selection_still_works(setup, monkeypatch):
    cgi, rows, dispatched = setup
    wanted = rows[0]['session_id']
    other = rows.pop()

    async def check():
        async with Client(cgi) as client:
            assert (await client.call_tool('inspect_scene', inspect(wanted))).structured_content['status'] == 'SUCCESS'
            rows.append(other)
            monkeypatch.setenv('CGI_MAYA_TARGET_SESSION_ID', wanted)
            assert (await client.call_tool('inspect_scene', inspect(wanted))).structured_content['status'] == 'SUCCESS'
            monkeypatch.setenv('CGI_MAYA_TARGET_SESSION_ID', 'resident:closed:g0:old')
            missing = await client.call_tool('inspect_scene', inspect(wanted), raise_on_error=False)
            assert missing.structured_content['error_code'] == 'MAYA_TARGET_BINDING_UNAVAILABLE'

    asyncio.run(check())
    assert len(dispatched) == 2


def test_same_work_order_in_two_storage_namespaces_requires_a_unique_host_binding(setup, monkeypatch):
    _, rows, _ = setup
    rows[0].update(project='sandbox/alternate', workspace_id='QA032')
    monkeypatch.setenv('CGI_MAYA_TARGET_WORKSPACE_ID', 'QA032')
    assert session_targets.maya_selection(rows)['status'] == 'HOST_BINDING_UNAVAILABLE'
    monkeypatch.setenv('CGI_MAYA_TARGET_PROJECT', 'default')
    assert session_targets.maya_selection(rows)['session_id'] == rows[1]['session_id']


@pytest.mark.parametrize(('live_count', 'trusted_workspace', 'target', 'error'), [
    (1, '', 'QA031', ''),
    (2, 'QA032', 'QA032', ''),
    (2, '', '', 'MAYA_TARGET_CONFIRMATION_REQUIRED'),
    (2, 'QA099', '', 'MAYA_TARGET_BINDING_UNAVAILABLE'),
    (0, '', '', 'MAYA_TARGET_BINDING_UNAVAILABLE'),
])
def test_current_scene_overview_uses_the_server_bound_target(setup, monkeypatch, live_count,
                                                            trusted_workspace, target, error):
    cgi, rows, dispatched = setup
    del rows[live_count:]
    if trusted_workspace:
        monkeypatch.setenv('CGI_MAYA_TARGET_WORKSPACE_ID', trusted_workspace)

    async def check():
        async with Client(cgi) as client:
            tools = await client.list_tools()
            tool = next(entry for entry in tools if entry.name == 'inspect_current_scene')
            assert tool.annotations.readOnlyHint is True
            assert not tool.inputSchema.get('required') and not tool.inputSchema.get('properties')
            assert all(field in tool.description for field in (
                'scene.path', 'scene.modified', 'statistics.meshes', 'statistics.joints'))
            response = await client.call_tool('inspect_current_scene', {}, raise_on_error=False)
            receipt = response.structured_content
            if target:
                selected = next(row for row in rows if row['workspace_id'] == target)
                assert receipt['status'] == 'SUCCESS'
                assert dispatched == [('maya.asset.maya_get_scene_info', selected['session_id'], target)]
            else:
                assert response.is_error
                assert receipt['error_code'] == error
                assert receipt['dispatched'] is False
                assert not dispatched
                assert 'session_id' not in receipt['selection']
                if rows:
                    assert [candidate['label'] for candidate in receipt['selection']['candidates']] == [
                        row['workspace_id'] for row in rows]

    asyncio.run(check())
