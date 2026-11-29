from __future__ import annotations

import os
import json
import runpy
import sys
from types import SimpleNamespace

import pytest
from cgi_pipeline.hosts.maya.worker import _build_env
from cgi_pipeline.paths import SOURCE_ROOT


@pytest.mark.parametrize('host', ['maya', 'blender', 'ue'])
@pytest.mark.parametrize('exit_code,ack,fatal,crash,expected', [
    (0, True, False, False, 'SUCCESS'),
    (23, True, False, False, 'ERROR'),
    (0, False, False, False, 'ERROR'),
    (0, True, True, False, 'ERROR'),
    (0, True, False, True, 'ERROR'),
])
def test_shutdown_requires_clean_exit_and_ack(tmp_path, host, exit_code, ack, fatal, crash, expected):
    from unittest.mock import Mock
    from cgi_pipeline.hosts.maya.worker import MayaWorker
    worker = MayaWorker.__new__(MayaWorker)
    worker.host = host
    worker.worker_id, worker.exit_report = 'test-maya', None
    worker.runtime = SimpleNamespace(root=tmp_path, runtime_id='slot', generation='generation')
    worker.temp_dir = tmp_path / 'temp'
    worker.temp_dir.mkdir()
    if crash:
        (worker.temp_dir / 'MayaCrashLog-test.log').touch()
    worker.result_dir = tmp_path
    worker.ipc = Mock()
    def acknowledge(cmd):
        if ack:
            (tmp_path / (cmd['task_id'] + '.json')).write_text(json.dumps(
                {'task_id': cmd['task_id'], 'status': 'SUCCESS'}))
    worker.ipc.send.side_effect = acknowledge
    worker.process = Mock(pid=123, returncode=exit_code)
    worker.process.poll.return_value = None
    worker._stderr_log = (tmp_path / 'stderr').open('w')
    if host == 'ue':
        worker._stderr_log.write('LogExit: Exiting.\\n')
    if fatal:
        worker._stderr_log.write('Fatal Error. Stack trace:')
    report = worker.shutdown()
    assert (report['status'], report['exit_code'], report['shutdown_ack']) == (expected, exit_code, ack)
    assert report['fatal_stderr'] == fatal and bool(report['crash_files']) == crash
    assert json.loads((tmp_path / 'host_exits/test-maya.json').read_text()) == report
    assert worker.shutdown() == report
    worker.process.wait.assert_called_once()


def test_mayapy_uses_host_packages_without_brain_site_packages(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", r"C:\existing")
    monkeypatch.setenv("PYTHONNOUSERSITE", "0")

    env = _build_env("test-worker")

    assert env["PYTHONNOUSERSITE"] == "1"
    assert env["PYTHONPATH"].split(os.pathsep) == [
        str(SOURCE_ROOT),
        r"C:\existing",
    ]


@pytest.mark.parametrize('cleanup_error', [False, True])
def test_maya_adapter_uninitializes_on_shutdown(monkeypatch, tmp_path, cleanup_error):
    events = []
    def uninitialize():
        events.append('uninitialize')
        if cleanup_error:
            raise RuntimeError('cleanup failed')
    standalone = SimpleNamespace(initialize=lambda **kwargs: events.append('initialize'),
                                 uninitialize=uninitialize)
    cmds = SimpleNamespace(optionVar=lambda **kwargs: None, file=lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, 'maya', SimpleNamespace(standalone=standalone, cmds=cmds))
    monkeypatch.setitem(sys.modules, 'maya.standalone', standalone)
    monkeypatch.setitem(sys.modules, 'maya.cmds', cmds)
    monkeypatch.setenv('CGI_PROJECT_ROOT', str(tmp_path))
    monkeypatch.setenv('CGI_WORKER_ID', 'shutdown')
    from cgi_pipeline.hosts.file_ipc import FileIpcTransport
    ipc = FileIpcTransport('shutdown', tmp_path)
    ipc.send({'api_id': '__DIE__'})
    adapter = str(SOURCE_ROOT / 'cgi_pipeline' / 'hosts' / 'maya' / 'adapter.py')
    if cleanup_error:
        with pytest.raises(RuntimeError, match='cleanup failed'):
            runpy.run_path(adapter, run_name='__main__')
    else:
        runpy.run_path(adapter, run_name='__main__')
    assert events == ['initialize', 'uninitialize']


@pytest.mark.parametrize('host', ['maya', 'blender'])
def test_background_adapter_uses_deployed_root_and_shared_transport(tmp_path, monkeypatch, host):
    from cgi_pipeline.hosts.file_ipc import FileIpcTransport
    monkeypatch.setenv('CGI_PROJECT_ROOT', str(tmp_path))
    monkeypatch.setenv('CGI_WORKER_ID', 'deployed')
    worker = FileIpcTransport('deployed', tmp_path)
    worker.send({'task_id': 'queued', 'api_id': 'test.api'})
    if host == 'maya':
        standalone = SimpleNamespace(initialize=lambda **kwargs: None)
        cmds = SimpleNamespace(optionVar=lambda **kwargs: None)
        monkeypatch.setitem(sys.modules, 'maya', SimpleNamespace(standalone=standalone, cmds=cmds))
        monkeypatch.setitem(sys.modules, 'maya.standalone', standalone)
        monkeypatch.setitem(sys.modules, 'maya.cmds', cmds)
    else:
        monkeypatch.setitem(sys.modules, 'bpy', SimpleNamespace())
    namespace = runpy.run_path(str(SOURCE_ROOT / 'cgi_pipeline' / 'hosts' / host / 'adapter.py'))
    assert isinstance(namespace['IPC'], FileIpcTransport)
    assert namespace['IPC'].claim()['task_id'] == 'queued'
    namespace['_write_result']('queued', 'SUCCESS', 'done')
    assert worker.exchange({'task_id': 'queued'}) == {
        'task_id': 'queued', 'status': 'SUCCESS', 'detail': 'done'}
