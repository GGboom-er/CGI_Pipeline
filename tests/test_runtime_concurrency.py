"""Independent operation/runtime locks, using real cross-process OS locks."""
import json
import multiprocessing
import os
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import threading

from cgi_pipeline.core import runtime_operation, workspace, workflow_runtime
from cgi_pipeline.core.runtime_pool import RuntimePool
from test_workspace import root, begin
from test_workflow_runtime import controller
from test_runtime_operation import operation, success


def test_workflow_intermediates_are_disjoint_even_for_identical_source_names(controller):
    payload, pool, _, _, _ = controller
    other = dict(payload, task_id='wf-second')
    workspace.start_operation(other, 'workflow')
    inputs = []
    for value in (payload, other):
        lease = pool.acquire_workflow('default', value['workspace_id'], value['task_id'])
        value['runtime'] = lease
        inputs.append(workspace.operation_info_dir(value, Path(value['run_dir'])))
    assert inputs[0] != inputs[1]
    for directory in inputs:
        directory.mkdir(parents=True)
        (directory / 'same-source.abc').write_text(str(directory))
    assert all((directory / 'same-source.abc').read_text() == str(directory) for directory in inputs)
    segment = dict(payload, task_id=payload['task_id'] + '_seg1',
                   workflow_id=payload['task_id'], _workspace_subchain=True)
    assert workspace.operation_info_dir(segment, Path(payload['run_dir'])) == inputs[0]


def _writer(project_root, pool_root, payload, peer, ready, output):
    from cgi_pipeline.core import run_archive
    run_archive.PROJECT_ROOT = Path(project_root)
    run_archive.PROJECTS_DIR = Path(project_root) / 'projects'
    run_archive.RUNS_DIR = Path(project_root) / 'runs'
    pool = RuntimePool(pool_root, allow_external_root=True)
    # Process identity fencing is covered by test_runtime_operation; this probe
    # exercises the actual operation and runtime locks in independent processes.
    runtime_operation._runtime = lambda value: (pool, pool.validate(value['runtime']))
    runtime_operation._publish = lambda *args, **kwargs: None
    runtime_operation._release_claim = lambda *args, **kwargs: None
    def execute(self, value):
        Path(output).write_text(value['task_id'])
        ready.set()
        seen = peer.wait(8)
        return dict(success(value), peer_seen=seen)
    guarded = runtime_operation.runtime_operation_guard(execute, audit_path=lambda _: Path(output + '.audit'))
    result = guarded(None, payload)
    Path(output + '.result').write_text(json.dumps(result))


def test_same_workspace_distinct_runtime_writers_overlap_across_processes(operation):
    first = dict(operation.payload)
    second = dict(first, task_id='operation-two')
    workspace.start_operation(second, 'api')
    lease = operation.pool.acquire_workflow('default', first['workspace_id'], second['task_id'])
    worker = dict(first['runtime']['worker'], runtime_id=lease['runtime_id'],
                  generation=lease['generation'], root=lease['root'])
    lease = operation.pool.set_worker_info(lease, worker)
    operation.pool.reserve(lease, second['task_id'])
    second['runtime'] = lease
    ctx = multiprocessing.get_context('spawn')
    events = [ctx.Event(), ctx.Event()]
    paths = [str(operation.root / name) for name in ('writer-a', 'writer-b')]
    children = [ctx.Process(target=_writer, args=(str(operation.root), str(operation.pool.root), payload,
                events[1-i], events[i], paths[i])) for i, payload in enumerate((first, second))]
    try:
        for child in children:
            child.start()
        for child in children:
            child.join(25)
            assert child.exitcode == 0
        results = [json.loads(Path(path + '.result').read_text()) for path in paths]
        assert all(result['status'] == 'SUCCESS' and result['peer_seen'] for result in results)
        assert runtime_operation._paths(first)[-1] != runtime_operation._paths(second)[-1]
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(5)


def test_workflow_admission_does_not_wait_for_unrelated_workspace_operation(controller):
    from filelock import FileLock
    payload, pool, service, app, sent = controller
    unrelated = dict(payload, task_id='api-unrelated')
    workspace.start_operation(unrelated, 'api')
    with FileLock(str(runtime_operation._paths(unrelated)[-1]), timeout=0):
        assert not workflow_runtime.advance(payload, pool=pool, service=service, app=app)
    assert len(sent) == 1
    assert workflow_runtime._record(payload)['phase'] == 'DISPATCHED'


def test_same_runtime_operations_wait_for_scene_lock(operation, monkeypatch):
    second = dict(operation.payload, task_id='operation-two')
    workspace.start_operation(second, 'api')
    operation.pool.reserve(operation.lease, second['task_id'])
    entered, release, later = threading.Event(), threading.Event(), threading.Event()
    def execute(self, payload):
        if payload['task_id'] == operation.payload['task_id']:
            entered.set()
            assert release.wait(5)
        else:
            later.set()
        return success(payload)
    guarded = operation.wrap(execute)
    with ThreadPoolExecutor(2) as executor:
        first = executor.submit(guarded, None, operation.payload)
        assert entered.wait(5)
        second_call = executor.submit(guarded, None, second)
        try:
            assert not later.wait(.2)
        finally:
            release.set()
        assert first.result(5)['status'] == second_call.result(5)['status'] == 'SUCCESS'
    assert later.is_set()
