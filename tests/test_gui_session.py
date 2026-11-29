from types import SimpleNamespace
from pathlib import Path
import runpy
import sys

import pytest

from cgi_pipeline.capabilities.pipeline.gui_session import handler
from cgi_pipeline.core import workspace


@pytest.fixture
def bound(tmp_path, monkeypatch):
    root = tmp_path / 'cgi'
    task = root / 'projects/default/PL295'
    (task / '.info').mkdir(parents=True)
    monkeypatch.setattr(handler, 'REPOSITORY_ROOT', root)
    calls = []
    monkeypatch.setattr(handler.service_manager, '_spawn_shared_process',
                        lambda *args, **kwargs: calls.append((args, kwargs)) or SimpleNamespace(pid=1234))
    context = SimpleNamespace(run_dir=str(task), reapers=[], root=root)
    monkeypatch.setattr(handler.runtime_reaper, 'ensure_running', lambda: context.reapers.append(1))
    monkeypatch.setattr(handler.foreground_activity, 'last_use', lambda port: 0.0)
    return context, calls


def running(context, monkeypatch, port=7003):
    """A started session whose exact owned Maya listens on its port."""
    session_id = handler.execute({'action': 'start'}, context)['output']['session_id']
    path = handler._root(context) / session_id / 'session.json'
    record = workspace._read(path)
    record.update(state='RUNNING', started_at=100.0, maya={'pid': 71, 'started_at': 1.0},
                  helper={'pid': 72, 'started_at': 2.0})
    workspace._write(path, record)

    def listening(folder, sid):
        result = workspace._read(folder / sid / 'session.json')
        if result.get('state') == 'RUNNING':
            result = {**result, 'state': 'PORT_LISTENING', 'maya': {**result['maya'], 'port': port}}
        return result
    monkeypatch.setattr(handler, '_status', listening)
    return session_id, path


def test_start_starts_idle_reaper(bound):
    context, _calls = bound
    handler.execute({'action': 'start'}, context)
    assert context.reapers == [1]


def test_gui_startup_binds_once_with_native_query_syntax(monkeypatch):
    pending, opened, attempts = [], set(), []

    def command_port(*args, name=None, sourceType=None, echoOutput=None, query=False):
        if query:
            assert name is None and len(args) == 1
            return args[0] in opened
        assert name and sourceType == 'python' and echoOutput
        attempts.append(name)
        if name.endswith(':7001'):
            raise RuntimeError('occupied')
        opened.add(name)

    cmds = SimpleNamespace(about=lambda **kw: False, commandPort=command_port)
    utils = SimpleNamespace(executeDeferred=pending.append)
    monkeypatch.setitem(sys.modules, 'maya', SimpleNamespace(cmds=cmds, utils=utils))
    monkeypatch.setitem(sys.modules, 'maya.cmds', cmds)
    monkeypatch.setitem(sys.modules, 'maya.utils', utils)
    monkeypatch.setattr(sys, '_cgi_maya_command_port', None, raising=False)
    from cgi_pipeline.server import ports
    monkeypatch.setattr(ports, 'maya_scan_ports', lambda: [7001, 7012])
    runpy.run_path(str(Path(__file__).resolve().parents[1] / 'deploy' / 'userSetup.py'))
    pending[0]()
    pending[0]()
    assert attempts == ['127.0.0.1:7001', '127.0.0.1:7012']


def test_release_failure_reports_underlying_cause(monkeypatch, tmp_path):
    from cgi_pipeline.server import foreground_client
    def mismatch(*args, **kwargs):
        assert kwargs['maintenance'] is True
        return dict(status='ERROR', detail='FOREGROUND_RELEASE_VERSION_MISMATCH\nTraceback')
    monkeypatch.setattr(foreground_client, 'submit_foreground_task', mismatch)
    with pytest.raises(RuntimeError, match='FOREGROUND_RELEASE_VERSION_MISMATCH'):
        handler._quit_host(7012, False, 1001, tmp_path / 'quit.ack')


def test_new_activity_cancels_idle_close(bound, monkeypatch):
    context, _ = bound
    sid, _ = running(context, monkeypatch, port=7012)
    monkeypatch.setattr(handler, '_quit_host', lambda *a: pytest.fail('foreground used meanwhile'))
    result = handler._stop(handler._root(context), sid, expected_idle=51.0)
    assert result['stopped'] is False and result['reason'] == 'activity_changed'


def test_clean_stop_quits_owned_maya_and_waits_for_both_processes(bound, monkeypatch):
    context, _calls = bound
    session_id, path = running(context, monkeypatch)
    asked = []

    def quit_host(port, discard, pid, marker):
        asked.append((port, discard))
        marker.write_text(str(pid), encoding='ascii')
        workspace._write(path, {**workspace._read(path), 'state': 'EXITED', 'exit_code': 0})
        return {'dirty': False, 'scene': '', 'quit_scheduled': True}
    monkeypatch.setattr(handler, '_quit_host', quit_host)
    monkeypatch.setattr(handler, '_confirmed_absent', lambda identity: True)
    result = handler.execute({'action': 'stop', 'session_id': session_id}, context)
    assert result['status'] == 'SUCCESS' and asked == [(7003, False)]
    assert result['output']['stopped'] is True and result['output']['exit_code'] == 0
    assert result['output']['discarded'] is False


def test_dirty_stop_leaves_maya_open_and_records_refusal(bound, monkeypatch):
    context, _calls = bound
    session_id, path = running(context, monkeypatch)
    monkeypatch.setattr(handler, '_quit_host', lambda port, discard, pid, marker: {
        'dirty': True, 'scene': 'C:/work/a.ma', 'quit_scheduled': False})
    monkeypatch.setattr(handler, '_confirmed_absent', lambda identity: pytest.fail('must not wait for exit'))
    result = handler.execute({'action': 'stop', 'session_id': session_id}, context)
    assert result['status'] == 'BLOCKED' and result['error_code'] == 'GUI_SESSION_DIRTY'
    assert workspace._read(path)['state'] == 'RUNNING'
    marker = workspace._read(path.parent / 'idle_release.json')
    assert marker['idle_since'] == 100.0 and marker['scene'] == 'C:/work/a.ma'
    listed = handler.list_sessions(root=context.root)
    assert listed[0]['idle_release_blocked'] == marker


def test_discard_stop_is_explicit(bound, monkeypatch):
    context, _calls = bound
    session_id, path = running(context, monkeypatch)
    asked = []

    def quit_host(port, discard, pid, marker):
        asked.append(discard)
        return {'dirty': True, 'scene': '', 'quit_scheduled': True}
    monkeypatch.setattr(handler, '_quit_host', quit_host)
    monkeypatch.setattr(handler, '_confirmed_absent', lambda identity: True)
    result = handler.execute({'action': 'stop', 'session_id': session_id, 'discard': True}, context)
    assert asked == [True] and result['output']['discarded'] is True
    # The holder ended without writing EXITED, so the stop records LOST.
    assert result['output']['state'] == 'LOST'


def test_stop_without_confirmed_port_never_asks_maya(bound, monkeypatch):
    context, _calls = bound
    session_id = handler.execute({'action': 'start'}, context)['output']['session_id']
    monkeypatch.setattr(handler, '_quit_host', lambda *a: pytest.fail('no exact port'))
    result = handler.execute({'action': 'stop', 'session_id': session_id}, context)
    assert result['status'] == 'BLOCKED' and result['error_code'] == 'GUI_SESSION_FAILED'


def test_stop_reports_unconfirmed_exit_instead_of_killing(bound, monkeypatch):
    context, _calls = bound
    session_id, _path = running(context, monkeypatch)
    monkeypatch.setattr(handler, '_quit_host', lambda port, discard, pid, marker: {
        'dirty': False, 'scene': '', 'quit_scheduled': True})
    monkeypatch.setattr(handler, '_confirmed_absent', lambda identity: False)
    with pytest.raises(RuntimeError, match='has not exited'):
        handler._stop(handler._root(context), session_id, wait_sec=0)


def test_list_sessions_uses_workspace_identity_and_reconciles_absent(bound, monkeypatch):
    context, _calls = bound
    session_id, path = running(context, monkeypatch)
    nested = context.root / 'projects/default/PL295/work/x/cgi/projects/default/PL9/.info/gui_sessions'
    nested.mkdir(parents=True)
    workspace._write(nested / 'active.json', {'session_id': 'b' * 32})
    listed = handler.list_sessions(root=context.root)
    assert [(row['project'], row['workspace_id'], row['state']) for row in listed] == [
        ('default', 'PL295', 'PORT_LISTENING')]
    assert handler.list_sessions('ysj', root=context.root) == []
    monkeypatch.setattr(handler, '_status', lambda folder, sid: {**workspace._read(folder / sid / 'session.json'),
                                                                 'state': 'UNKNOWN'})
    monkeypatch.setattr(handler, '_confirmed_absent', lambda identity: True)
    listed = handler.list_sessions(root=context.root)
    assert listed[0]['state'] == 'LOST' and listed[0]['reconciled'] is True
    assert workspace._read(path)['state'] == 'LOST'


def test_start_records_owned_session_and_blocks_duplicate(bound):
    context, calls = bound
    result = handler.execute({'action': 'start', 'approved_packages': ['perseus']}, context)
    assert result['status'] == 'SUCCESS'
    session_id = result['output']['session_id']
    folder = handler._root(context)
    assert workspace._read(folder / 'active.json')['session_id'] == session_id
    assert workspace._read(folder / session_id / 'session.json')['state'] == 'STARTING'
    assert handler.execute({'action': 'start'}, context)['status'] == 'BLOCKED'
    assert len(calls) == 1


def test_mismatched_process_is_unknown_and_never_restarted(bound, monkeypatch):
    context, calls = bound
    first = handler.execute({'action': 'start'}, context)
    session_id = first['output']['session_id']
    path = handler._root(context) / session_id / 'session.json'
    record = workspace._read(path)
    record.update(state='RUNNING', maya={'pid': 71, 'started_at': 1})
    workspace._write(path, record)
    monkeypatch.setattr(handler, '_identity', lambda *a: None)
    assert handler.execute({'action': 'status', 'session_id': session_id}, context)['output']['state'] == 'UNKNOWN'
    assert handler.execute({'action': 'start'}, context)['status'] == 'BLOCKED'
    assert len(calls) == 1


def test_exited_session_allows_new_launch_and_invalid_queries_fail(bound):
    context, calls = bound
    first = handler.execute({'action': 'start'}, context)
    path = handler._root(context) / first['output']['session_id'] / 'session.json'
    record = workspace._read(path)
    record['state'] = 'EXITED'
    workspace._write(path, record)
    assert handler.execute({'action': 'start'}, context)['status'] == 'SUCCESS'
    assert len(calls) == 2
    assert handler.execute({'action': 'status', 'session_id': '../x'}, context)['status'] == 'BLOCKED'
    assert handler.execute({'action': 'start', 'maya_version': '2026'}, context)['status'] == 'BLOCKED'


def test_refuses_unmanaged_workspace(tmp_path):
    result = handler.execute({'action': 'start'}, SimpleNamespace(run_dir=str(tmp_path)))
    assert result['status'] == 'BLOCKED'


def test_reconcile_requires_both_exact_owned_processes_absent(bound, monkeypatch):
    context, calls = bound
    session_id = handler.execute({'action': 'start'}, context)['output']['session_id']
    path = handler._root(context) / session_id / 'session.json'
    record = workspace._read(path)
    record.update(state='RUNNING', maya={'pid': 71, 'started_at': 1.0},
                  helper={'pid': 72, 'started_at': 2.0})
    workspace._write(path, record)
    monkeypatch.setattr(handler, '_confirmed_absent', lambda identity: identity['pid'] == 71)
    assert handler.execute({'action': 'reconcile', 'session_id': session_id}, context)['status'] == 'BLOCKED'
    assert workspace._read(path)['state'] == 'RUNNING'
    monkeypatch.setattr(handler, '_confirmed_absent', lambda identity: True)
    result = handler.execute({'action': 'reconcile', 'session_id': session_id}, context)
    assert result['status'] == 'ERROR'
    assert result['output']['state'] == 'LOST'
    assert result['output']['exit_code'] is None
    assert handler.execute({'action': 'start'}, context)['status'] == 'SUCCESS'
    assert len(calls) == 2


def test_reconcile_refuses_unverifiable_identity(bound, monkeypatch):
    context, _calls = bound
    session_id = handler.execute({'action': 'start'}, context)['output']['session_id']
    path = handler._root(context) / session_id / 'session.json'
    record = workspace._read(path)
    record.update(state='RUNNING', maya={'pid': 71, 'started_at': 1.0}, helper={})
    workspace._write(path, record)
    monkeypatch.setattr(handler.psutil, 'Process', lambda _pid: (_ for _ in ()).throw(handler.psutil.AccessDenied()))
    assert handler.execute({'action': 'reconcile', 'session_id': session_id}, context)['status'] == 'BLOCKED'
    assert workspace._read(path)['state'] == 'RUNNING'

@pytest.mark.parametrize('code,ack,crash,expected', [
    (0, True, False, 'SUCCESS'), (23, True, False, 'ERROR'), (None, True, False, 'ERROR'),
    (0, False, False, 'ERROR'), (0, True, True, 'ERROR'), (False, True, False, 'ERROR')])
def test_terminal_status_and_repeated_stop_use_same_evidence(bound, monkeypatch, code, ack, crash, expected):
    context, _ = bound
    session_id = handler.execute({'action': 'start'}, context)['output']['session_id']
    path = handler._root(context) / session_id / 'session.json'
    record = workspace._read(path)
    record.update(state='EXITED', maya={'pid': 71, 'started_at': 1.0}, exit_code=code)
    workspace._write(path, record)
    if ack:
        (path.parent / 'quit.ack').write_text('71')
    if crash:
        folder = path.parent / 'maya_temp'
        folder.mkdir()
        (folder / 'exception.dmp').touch()
    monkeypatch.setattr(handler, '_confirmed_absent', lambda _: True)
    for action in ('status', 'stop', 'stop'):
        receipt = handler.execute({'action': action, 'session_id': session_id}, context)
        assert receipt['status'] == expected and receipt['output']['exit_status'] == expected
