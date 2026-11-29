"""Check lost writes, recovered evidence, and the public routing response."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from fastmcp import Client
import psutil
import pytest

from cgi_pipeline.core import run_archive, workspace
from cgi_pipeline.core.audit_journal import append_submission, read_entries, task_state
from cgi_pipeline.core.foreground_result import record_save_receipt
from cgi_pipeline.core.workspace_relocation import relocation_for_root
from cgi_pipeline.hosts.file_ipc import FileIpcTransport, exchange_scene_save
from cgi_pipeline.server import tools_readonly, tools_scoped
from cgi_pipeline.server.operation_display import with_display
from cgi_pipeline.server.receipt_contract import validated_receipt
from cgi_pipeline.server.server import PipelineMCP
from cgi_pipeline.server.task_results import _orphaned_admission
from test_workspace import root


@pytest.mark.parametrize('exit_sequence,result,status,dispatched', [
    ([74], None, 'BLOCKED', False),
    ([None, 74], None, 'NEEDS_ATTENTION', None),
    ([None, 74], {'status': 'SUCCESS'}, 'SUCCESS', True),
])
def test_background_save_exit_reuses_only_observed_result(tmp_path, monkeypatch, exit_sequence, result, status, dispatched):
    polls = iter(exit_sequence)
    process = SimpleNamespace(poll=lambda: next(polls, 74))
    transport = FileIpcTransport('abc', tmp_path)
    published = []

    def send(payload):
        published.append(payload)
        if result:
            transport.publish_result(payload['task_id'], result['status'], 'confirmed same task')

    monkeypatch.setattr(transport, 'send', send)
    owner = SimpleNamespace(process=process, exit_report=None, ipc=transport, shutdown=lambda **_: None)
    receipt = exchange_scene_save(owner, {'task_id': 'api-proof'}, 0.01)
    assert receipt['status'] == status
    assert receipt.get('dispatched', True) is dispatched
    assert len(published) == (0 if dispatched is False else 1)


def test_anonymous_unicode_workspace_never_uses_display_name_as_business_id(tmp_path, monkeypatch):
    monkeypatch.setattr(run_archive, 'PROJECT_ROOT', tmp_path)
    run = tmp_path / 'projects/default/20261128_103843_验收样件'
    state = run / '.info/run_state.json'
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({'wf_id': 'wf-original', 'project': 'default', 'business_task_id': ''}))
    monkeypatch.setattr(run_archive, '_cached_run_dir', lambda _: str(run))
    assert relocation_for_root(run) is None
    assert run_archive.get_run_dir('wf-original') == run


def test_new_anonymous_maya_workspace_separates_machine_directory_from_display_name(root):
    def allocate(task_id, api_id, **fields):
        payload = {'task_id': task_id, 'project': 'default', 'asset_name': '验收样件',
                   '_workflow_plan': {'steps': [{'api_id': api_id}]}, **fields}
        return workspace.start_operation(payload, 'workflow'), payload

    maya, source = allocate('wf-new-maya', 'maya.asset.save_scene')
    assert source['asset_name'] == '验收样件'
    assert Path(maya['run_dir']).name == 'wf-new-maya'

    blender, _ = allocate('wf-new-blender', 'blender.asset.save_scene')
    assert Path(blender['run_dir']).name.endswith('_验收样件')

    old = run_archive.create_run_dir('wf-existing', 'default', '验收样件')
    replayed, _ = allocate('wf-existing', 'maya.asset.save_scene')
    assert Path(replayed['run_dir']) == old and '验收样件' in old.name

    selected, _ = allocate('wf-explicit', 'maya.asset.save_scene', business_task_id='QA031')
    assert Path(selected['run_dir']).name == 'QA031'


def test_owner_loss_requires_run_identity_and_no_dispatch_evidence(tmp_path):
    path = append_submission(tmp_path, 'api-valid', 'maya.asset.save_scene', 'cgi-queue', 'DISPATCHING')
    journal = json.loads(path.read_text(encoding='utf-8'))
    assert journal['dispatch_owner']['pid'] == psutil.Process().pid
    assert not _orphaned_admission([journal])
    wrong_birth = {'dispatch_owner': {**journal['dispatch_owner'], 'create_time': 0}}
    assert _orphaned_admission([wrong_birth])
    assert not _orphaned_admission([wrong_birth, {'dispatched': True}])
    assert not _orphaned_admission([wrong_birth, {'status': 'TASK_RUNNING'}])


def test_host_authenticated_save_supersedes_lost_reply_without_a_second_dispatch(tmp_path):
    task_id, api_id = 'api-save', 'maya.asset.save_scene'
    path = append_submission(tmp_path, task_id, api_id, 'foreground', 'DISPATCHING')
    record_save_receipt(tmp_path, task_id, api_id, {'api_id': api_id, 'api_version': '1.0.0',
                        'status': 'SUCCESS', 'input': {}, 'output': {}, 'elapsed_sec': 0, 'artifacts': [],
                        'error': '', 'error_code': '', 'recovery_hint': ''})
    append_submission(tmp_path, task_id, api_id, 'foreground', 'NEEDS_ATTENTION',
                      metadata={'dispatched': None})
    entries = read_entries(path)
    assert task_state(entries)['status'] == 'SUCCESS'
    assert sum(entry.get('evidence_kind') == 'foreground_api_commit' for entry in entries) == 1


def test_display_uses_versioned_output_and_never_promises_placeholder_report(tmp_path):
    scene = tmp_path / 'snapshot_v001.ma'
    scene.write_text('proof')
    audit = tmp_path / 'audit.json'
    audit.write_text('{}')
    fixture = {'status': 'SUCCESS', 'operation_title': 'Maya 保存场景快照 snapshot.ma',
               'receipt': {'api_id': 'maya.asset.save_scene', 'status': 'SUCCESS',
                           'artifacts': [str(scene)], 'output': {'action': 'snapshot'}},
               'audit_path': str(audit), 'report_path': str(tmp_path / 'missing.md')}
    actual = with_display(fixture)['display']
    assert actual['title'] == 'Maya 保存场景快照 snapshot_v001.ma'
    assert {item['path'] for item in actual['evidence']} == {str(scene), str(audit)}
    progress = with_display({'status': 'PROGRESS', 'business_status': 'WORKFLOW_SUCCESS'})
    assert '处理中' in progress['display']['summary']


def test_forged_terminal_and_unsafe_unknown_redirect_fail_closed():
    key = 'cgi-proof-123'
    identity = {'service': 'cgi', 'operation_key': key, 'task_id': 'api-original'}
    contradictory = {'status': 'SUCCESS', 'business_status': 'RUNNING', 'terminal': True,
                     'receipt': {'api_id': 'maya.asset.save_scene', 'status': 'ERROR'}, **identity}
    for redirected in ('save_scene', 'get_task_result'):
        result = validated_receipt({'status': 'OUTCOME_UNKNOWN', 'business_status': 'OUTCOME_UNKNOWN',
                                    'terminal': False, **identity, 'next_call': {
                                        'tool': redirected, 'arguments': {'params': {'operation_key': 'cgi-foreign'}}}})
        assert result['next_call']['tool'] == 'get_task_result'
        assert result['next_call']['arguments']['params']['operation_key'] == key
    assert validated_receipt(contradictory)['status'] == 'OUTCOME_UNKNOWN'


def test_wrong_query_nesting_has_one_same_identity_correction(monkeypatch):
    def forbidden(task_id):
        raise AssertionError('Invalid query reached result lookup')

    monkeypatch.setattr(tools_readonly, 'get_task_result', forbidden)
    server = PipelineMCP('CGI query contract test')
    tools_readonly.register_readonly_tools(server)

    async def probe():
        async with Client(server) as client:
            result = await client.call_tool('get_task_result', {
                'params': {'task_id': 'wf-origin'}, 'detail': True}, raise_on_error=False)
            assert result.is_error
            assert result.structured_content['next_call'] == {
                'tool': 'get_task_result', 'arguments': {'params': {'task_id': 'wf-origin', 'detail': True}}}

    asyncio.run(probe())


def test_multiple_live_sessions_keep_rows_and_refuse_to_pick_by_order(monkeypatch):
    rows = [{'host': 'maya', 'state': 'LIVE', 'project': 'default', 'workspace_id': code, 'session_id': f'resident:{code}'}
            for code in ('QA031', 'QA032')]
    monkeypatch.setattr(tools_scoped.session_targets, 'inventory', lambda host: rows)
    result = asyncio.run(tools_scoped.list_sessions('maya'))
    assert result['sessions'] == rows
    assert result['selection']['status'] == 'MULTIPLE_LIVE_SESSIONS'
    assert '不' in result['selection']['summary'] or '勿' in result['selection']['summary']
