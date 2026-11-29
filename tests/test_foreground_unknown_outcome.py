"""Post-dispatch transport loss never certifies failure or retries native effects."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from cgi_pipeline.hosts.maya.worker import (MayaCommandPortWorker, ForegroundExecutionUnknown,
                                           ForegroundSubmissionFailed)
from cgi_pipeline.server import foreground_client, internals
from cgi_pipeline.contracts import make_api_receipt


def connection(worker, error):
    calls = []
    def execute(*args):
        calls.append(args)  # Represents a native edit whose reply is lost.
        raise error
    conn = SimpleNamespace(modules={'maya.utils': SimpleNamespace(executeInMainThreadWithResult=execute)})
    worker._ensure_connection = lambda: conn
    worker._get_remote_func = lambda *args, **kwargs: 'remote-function'
    worker.shutdown = lambda: None
    return calls


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('error', [EOFError('reply lost'), TimeoutError('host may still run')])
def test_submitted_request_unknown_preserves_root_id_and_runs_once(batch, error):
    worker = MayaCommandPortWorker(port=7123)
    calls = connection(worker, error)
    payload = {'task_id': 'root_s0', 'api_id': 'maya.scene.nodes.create',
               'api_context': {'task_id': 'root'}}
    with pytest.raises(ForegroundExecutionUnknown) as raised:
        worker.run_batch([payload]) if batch else worker.run_api(dict(payload, task_id='root'))
    result = raised.value.result
    assert len(calls) == 1
    assert result['task_id'] == 'root'
    assert result['status'] == 'NEEDS_ATTENTION'
    assert result['error_code'] == 'FOREGROUND_EXECUTION_UNKNOWN'
    assert 'do not replay or resubmit' in result['recovery_hint']
    assert result['foreground_port'] == 7123


@pytest.mark.parametrize('batch', [False, True])
def test_preflight_never_certifies_business_dispatch(batch):
    worker = MayaCommandPortWorker(port=7123)
    worker._ensure_connection = lambda: (_ for _ in ()).throw(ConnectionRefusedError('not connected'))
    if batch:
        with pytest.raises(ForegroundSubmissionFailed):
            worker.run_batch([{'task_id': 'root'}])
    else:
        result = worker.run_api({'task_id': 'root', 'api_id': 'test.api'})
        assert result['status'] == 'SUBMIT_FAILED'


@pytest.mark.parametrize('response', ['not-json', '{}', '[]', '{"api_id":"other.api","status":"SUCCESS"}'])
def test_single_corrupt_receipt_after_dispatch_is_unknown(response):
    worker = MayaCommandPortWorker(port=7123)
    calls = []
    def execute(*args):
        calls.append(args)
        return response
    worker._ensure_connection = lambda: SimpleNamespace(modules={
        'maya.utils': SimpleNamespace(executeInMainThreadWithResult=execute)})
    worker._get_remote_func = lambda *args, **kwargs: 'remote-function'
    worker.shutdown = lambda: None
    with pytest.raises(ForegroundExecutionUnknown) as error:
        worker.run_api({'task_id': 'root', 'api_id': 'test.api'})
    assert error.value.result['task_id'] == 'root'
    assert error.value.result['status'] == 'NEEDS_ATTENTION'
    assert len(calls) == 1


def test_complete_foreign_api_receipt_cannot_be_normalized_into_requested_identity():
    worker = MayaCommandPortWorker(port=7123)
    foreign = make_api_receipt('other.api', '9.9.9', 'SUCCESS', time.perf_counter(), output={'foreign': True})
    calls = []
    worker._ensure_connection = lambda: SimpleNamespace(modules={'maya.utils': SimpleNamespace(
        executeInMainThreadWithResult=lambda *args: calls.append(args) or json.dumps(foreign))})
    worker._get_remote_func = lambda *args: 'remote-function'
    worker.shutdown = lambda: None
    with pytest.raises(ForegroundExecutionUnknown) as error:
        worker.run_api({'task_id': 'root', 'api_id': 'requested.api'})
    assert len(calls) == 1
    assert error.value.result['api_id'] == 'requested.api'
    assert error.value.result['status'] == 'NEEDS_ATTENTION'
    assert 'identity differs' in error.value.result['error']


@pytest.mark.parametrize('batch', [False, True])
def test_public_foreground_response_audit_and_task_recovery_keep_attention(batch, tmp_path, monkeypatch):
    worker = MayaCommandPortWorker(port=7123)
    calls = connection(worker, EOFError('lost after edit'))
    worker.start = lambda: None
    monkeypatch.setattr(foreground_client, '_get_worker', lambda port: (worker, threading.RLock()))
    monkeypatch.setattr(foreground_client, 'AUDIT_DIR', tmp_path)
    monkeypatch.setattr(internals, 'AUDIT_DIR', tmp_path)
    from cgi_pipeline.core import progress, service_manager, workflow_runtime
    monkeypatch.setattr(progress, 'get_latest_state', lambda *args: None)
    monkeypatch.setattr(service_manager, 'get_celery_app', lambda: SimpleNamespace(AsyncResult=lambda _: SimpleNamespace(state='PENDING')))
    monkeypatch.setattr(workflow_runtime, 'attach_progress', lambda value: value)
    payload = {'task_id': 'root', 'api_id': 'maya.scene.nodes.create',
               'api_context': {'foreground_port': 7123},
               'api_chain': [{'api_id': 'maya.scene.nodes.create', 'parameters': {}}]}
    response = (foreground_client.submit_foreground_batch_task(payload) if batch else
                foreground_client.submit_foreground_task(payload, sync=True))
    normalized = internals._normalize_execution_result(response)
    assert normalized['status'] == 'NEEDS_ATTENTION'
    assert normalized['error_code'] == 'FOREGROUND_EXECUTION_UNKNOWN'
    assert 'do not replay' in normalized['recovery_hint']
    recovered = internals.get_task_result('root')
    assert recovered['task_id'] == 'root' and recovered['status'] == 'NEEDS_ATTENTION'
    assert recovered['terminal'] is True
    assert recovered['error_code'] == 'FOREGROUND_EXECUTION_UNKNOWN'
    assert 'do not replay' in recovered['recovery_hint']
    assert len(calls) == 1
    terminal = json.loads(next(tmp_path.rglob('root.json')).read_text().splitlines()[-1])
    assert terminal['status'] == 'NEEDS_ATTENTION'


@pytest.mark.parametrize('batch', [False, True])
def test_public_bootstrap_failure_is_submission_failure(batch, monkeypatch):
    def fail():
        raise ConnectionRefusedError('not started')
    worker = SimpleNamespace(start=fail)
    monkeypatch.setattr(foreground_client, '_get_worker', lambda port: (worker, threading.RLock()))
    monkeypatch.setattr(foreground_client, '_write_audit', lambda *args: None)
    payload = {'task_id': 'root', 'api_id': 'test.api', 'api_context': {'foreground_port': 7123}, 'api_chain': []}
    result = (foreground_client.submit_foreground_batch_task(payload) if batch else
              foreground_client.submit_foreground_task(payload, sync=True))
    assert result['status'] == 'SUBMIT_FAILED'


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('outcome', ['SUCCESS', 'UNKNOWN'])
@pytest.mark.parametrize('sync', [False, True])
def test_terminal_audit_failure_retains_observed_result_once(batch, outcome, sync, monkeypatch):
    calls, audits = [], []
    def execute(*args, **kwargs):
        calls.append(args)
        if outcome == 'UNKNOWN':
            raise ForegroundExecutionUnknown('root', '__BATCH__' if batch else 'test.api', EOFError('reply lost'), 7123)
        if batch:
            return {'status': 'SUCCESS', 'results': [{'status': 'SUCCESS'}], 'completed': 1,
                    'requested': 1, 'atomic': True, 'rolled_back': False}
        return make_api_receipt('test.api', '1.0.0', 'SUCCESS', time.perf_counter(), output={'changed': True})
    worker = SimpleNamespace(start=lambda: None, run_api=execute, run_batch=execute)
    monkeypatch.setattr(foreground_client, '_get_worker', lambda port: (worker, threading.RLock()))
    def audit(task_id, status, *args):
        audits.append(status)
        if status != 'STARTED':
            raise OSError('terminal audit storage failed')
    monkeypatch.setattr(foreground_client, '_write_audit', audit)
    payload = {'task_id': 'root', 'api_id': 'test.api', 'api_context': {'foreground_port': 7123},
               'api_chain': [{'api_id': 'test.api'}]}
    result = (foreground_client.submit_foreground_batch_task(payload) if batch else
              foreground_client.submit_foreground_task(payload, sync=sync))
    expected = 'SUCCESS' if outcome == 'SUCCESS' else 'NEEDS_ATTENTION'
    assert result['status'] == expected and result['detail']['status'] == expected
    assert result['task_id'] == 'root' and result['audit_persisted'] is False
    assert result['audit_error'] == 'terminal audit storage failed'
    assert 'do not replay' in result['recovery_hint']
    assert audits == ['STARTED', expected] and len(calls) == 1
    if outcome == 'UNKNOWN':
        assert result['detail']['error_code'] == 'FOREGROUND_EXECUTION_UNKNOWN'


@pytest.mark.parametrize('batch', [False, True])
def test_started_audit_failure_never_gets_or_starts_worker(batch, monkeypatch):
    monkeypatch.setattr(foreground_client, '_write_audit', lambda *a: (_ for _ in ()).throw(OSError('audit unavailable')))
    monkeypatch.setattr(foreground_client, '_get_worker', lambda *a: pytest.fail('must not touch worker'))
    payload = {'task_id': 'root', 'api_id': 'test.api', 'api_context': {'foreground_port': 7123}, 'api_chain': []}
    result = (foreground_client.submit_foreground_batch_task(payload) if batch else
              foreground_client.submit_foreground_task(payload, sync=True))
    assert result['status'] == 'SUBMIT_FAILED' and result['task_id'] == 'root'
    assert result['error_code'] == 'FOREGROUND_AUDIT_UNAVAILABLE'
    assert 'no host request was dispatched' in result['recovery_hint']


@pytest.mark.parametrize('workspace_bound', [False, True])
@pytest.mark.parametrize('status', ['SUCCESS', 'NEEDS_ATTENTION'])
def test_workspace_final_audit_cannot_erase_returned_receipt(workspace_bound, status, monkeypatch, tmp_path):
    payload = {'task_id': 'root', 'api_id': 'test.api', 'report_path': str(tmp_path / 'report.md')}
    metadata = {'workspace_report_path': str(tmp_path / 'workspace.md')} if workspace_bound else {}
    monkeypatch.setattr(internals, 'workspace_result', lambda *args: metadata)
    monkeypatch.setattr(internals, '_append_submission_audit', lambda *a, **k: (_ for _ in ()).throw(OSError('final audit failed')))
    finished = []
    monkeypatch.setattr(internals, 'finish_operation', lambda p, value: finished.append(value))
    from cgi_pipeline.core import task_report_writer
    monkeypatch.setattr(task_report_writer, 'init_report', lambda *a: None)
    monkeypatch.setattr(internals, '_publish_foreground_report', lambda *a: None)
    receipt = make_api_receipt('test.api', '1.0.0', status, time.perf_counter(),
                               recovery_hint='Inspect the same task; do not replay.' if status == 'NEEDS_ATTENTION' else '')
    calls = []
    def execute(*args, **kwargs):
        calls.append(args)
        return {'task_id': 'root', 'status': status, 'detail': receipt}
    result = internals._run_foreground_workspace(execute, payload)
    assert result['status'] == status and result['detail'] is receipt
    assert result['audit_error'] == 'final audit failed' and result['audit_persisted'] is False
    assert 'do not replay' in result['recovery_hint'] and len(calls) == 1
    assert finished == ([status] if workspace_bound else [])


def test_async_submission_audit_failure_never_spawns_execution(monkeypatch):
    monkeypatch.setattr(internals, 'workspace_result', lambda *args: {})
    monkeypatch.setattr(internals, '_append_submission_audit', lambda *a, **k: (_ for _ in ()).throw(OSError('audit unavailable')))
    monkeypatch.setattr(internals.lifecycle, 'spawn_thread', lambda *a, **k: pytest.fail('must not spawn'))
    result = internals._dispatch_foreground(lambda *a: pytest.fail('must not execute'),
                                            {'task_id': 'root', 'api_id': 'test.api'}, wait=False)
    assert result['status'] == 'SUBMIT_FAILED' and result['task_id'] == 'root'


def test_outer_audit_can_recover_native_receipt_after_inner_audit_failed(tmp_path, monkeypatch):
    receipt = make_api_receipt('test.api', '1.0.0', 'SUCCESS', time.perf_counter(), output={'changed': True})
    calls = []
    worker = SimpleNamespace(start=lambda: None, run_api=lambda p: calls.append(p) or receipt)
    monkeypatch.setattr(foreground_client, '_get_worker', lambda p: (worker, threading.RLock()))
    original_write = foreground_client._write_audit
    def audit(task_id, status, *args):
        if status == 'SUCCESS':
            raise OSError('first terminal write failed')
        original_write(task_id, status, *args)
    monkeypatch.setattr(foreground_client, '_write_audit', audit)
    monkeypatch.setattr(foreground_client, 'AUDIT_DIR', tmp_path)
    monkeypatch.setattr(internals, 'AUDIT_DIR', tmp_path)
    monkeypatch.setattr(internals, 'workspace_result', lambda *a: {})
    from cgi_pipeline.core import progress, service_manager, workflow_runtime
    monkeypatch.setattr(progress, 'get_latest_state', lambda *args: None)
    monkeypatch.setattr(service_manager, 'get_celery_app', lambda: SimpleNamespace(AsyncResult=lambda _: SimpleNamespace(state='PENDING')))
    monkeypatch.setattr(workflow_runtime, 'attach_progress', lambda value: value)
    payload = {'task_id': 'root', 'api_id': 'test.api', 'api_context': {'foreground_port': 7123}}
    result = internals._run_foreground_workspace(foreground_client.submit_foreground_task, payload, sync=True)
    assert result['status'] == 'SUCCESS' and result['audit_error'] == 'first terminal write failed'
    recovered = internals.get_task_result('root')
    assert recovered['status'] == 'SUCCESS' and recovered['receipt']['output'] == {'changed': True}
    assert 'do not replay' in recovered['recovery_hint']
    assert len(calls) == 1
