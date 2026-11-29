"""Shared report rendering must not serialize unrelated foreground sessions."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading

import pytest

from cgi_pipeline.core import workspace
from test_workspace import begin, root


def _child_writer(directory, entered, release):
    from cgi_pipeline.core import workspace_report
    original = workspace._render_summary
    threads, calls = [], []

    def slow(*args):
        calls.append(True)
        if len(calls) == 1:
            entered.set()
            assert release.wait(10)
        return original(*args)

    def dispatch(function, *args):
        thread = threading.Thread(target=function, args=args)
        threads.append(thread)
        thread.start()

    workspace._render_summary = slow
    with workspace_report.deferred_refresh(dispatch):
        workspace._refresh_summary(Path(directory))
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive()


def test_slow_summary_allows_submission_completion_and_coalesces_updates(root, monkeypatch):
    initial = begin('first', business_task_id='CONCURRENT')
    run_dir = Path(initial['run_dir'])
    entered, release = threading.Event(), threading.Event()
    original = workspace._render_summary
    calls = []

    def render(directory, state):
        calls.append(state['report_generation'])
        original(directory, state)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr(workspace, '_render_summary', render)
    with ThreadPoolExecutor(max_workers=3) as pool:
        rendering = pool.submit(begin, 'rendering', workspace_id='CONCURRENT')
        try:
            assert entered.wait(2)
            second = pool.submit(begin, 'second', workspace_id='CONCURRENT').result(timeout=2)
            pool.submit(workspace.finish_operation, second, 'SUCCESS').result(timeout=2)
            pool.submit(workspace.record_scene_binding, run_dir, 'maya', {'port': 7001}).result(timeout=2)
            pool.submit(workspace.record_scene_binding, run_dir, 'blender', {'port': 7002}).result(timeout=2)
        finally:
            release.set()
        rendering.result(timeout=5)
    summary = (run_dir / 'REPORT.md').read_text(encoding='utf-8')
    assert '| `first` |' in summary and '| `second` |' in summary
    assert '| SUCCESS |' in summary
    assert len(calls) == 2
    state = workspace._read(run_dir / '.info/run_state.json')
    assert state['scene_hosts'] == {'maya': {'port': 7001}, 'blender': {'port': 7002}}


def test_renderer_exception_releases_lock_and_next_refresh_recovers(root, monkeypatch):
    operation = begin('first', business_task_id='RETRY')
    run_dir = Path(operation['run_dir'])
    original = workspace._render_summary
    def broken(*args):
        raise OSError('publication unavailable')
    monkeypatch.setattr(workspace, '_render_summary', broken)
    with pytest.raises(OSError, match='publication unavailable'):
        workspace._refresh_summary(run_dir)
    monkeypatch.setattr(workspace, '_render_summary', original)
    workspace.finish_operation(operation, 'SUCCESS')
    assert '| SUCCESS |' in (run_dir / 'REPORT.md').read_text(encoding='utf-8')


def test_public_reply_does_not_wait_for_summary_and_drain_tracks_publication(root, monkeypatch):
    import asyncio
    from fastmcp.tools.tool import ToolResult
    from cgi_pipeline.server import mcp_audit
    from cgi_pipeline.server.http_lifecycle import HttpLifecycle, LifecycleError
    from test_mcp_public_contract import _audit_context

    initial = begin('first', business_task_id='PUBLIC')
    directory = Path(initial['run_dir'])
    entered, release = threading.Event(), threading.Event()
    original = workspace._render_summary
    calls, threads = [], []
    owner = HttpLifecycle()
    spawn = owner.spawn_thread

    def track(*args, **kwargs):
        thread = spawn(*args, **kwargs)
        threads.append(thread)
        return thread

    def slow(*args):
        calls.append(True)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(owner, 'spawn_thread', track)
    monkeypatch.setattr(mcp_audit, 'lifecycle', owner)
    monkeypatch.setattr(workspace, '_render_summary', slow)
    audit = mcp_audit.McpCallAuditMiddleware(root / 'audit.jsonl')

    async def call_next(context):
        operation = await owner.run_sync(begin, 'public', workspace_id='PUBLIC')
        await owner.run_sync(workspace.finish_operation, operation, 'SUCCESS')
        return ToolResult(structured_content={'status': 'SUCCESS'})

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            reply = pool.submit(asyncio.run, audit.on_call_tool(_audit_context(), call_next))
            try:
                assert entered.wait(2)
                reply.result(timeout=1)
                assert not release.is_set()
                assert len(threads) == 1
                assert owner.status()['active_count'] == 1
                epoch = owner.drain(0, 15)['lease_epoch']
                with pytest.raises(LifecycleError, match='active'):
                    owner.commit_stop(epoch, lambda: None)
            finally:
                release.set()
    finally:
        release.set()
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
    assert owner.status()['active_count'] == 0
    assert owner.commit_stop(epoch, lambda: None)['state'] == 'stopping'
    state = workspace._read(directory / '.info/run_state.json')
    assert state['report_published_generation'] == state['report_generation']
    assert '| `public` |' in (directory / 'REPORT.md').read_text(encoding='utf-8')


def test_deferred_report_failure_is_recorded_and_next_refresh_recovers(root, monkeypatch):
    from cgi_pipeline.core import workspace_report

    operation = begin('first', business_task_id='ERROR')
    directory = Path(operation['run_dir'])
    original = workspace._render_summary
    threads = []

    def dispatch(function, *args):
        thread = threading.Thread(target=function, args=args)
        threads.append(thread)
        thread.start()

    def broken(*args):
        raise OSError('publication unavailable')

    monkeypatch.setattr(workspace, '_render_summary', broken)
    with workspace_report.deferred_refresh(dispatch):
        workspace._refresh_summary(directory)
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
    state = workspace._read(directory / '.info/run_state.json')
    assert state['report_refresh_error']['error'] == 'publication unavailable'
    assert workspace._read(workspace.operation_paths(directory, 'first')['state'])['status'] == 'SUBMITTED'
    monkeypatch.setattr(workspace, '_render_summary', original)
    workspace.finish_operation(operation, 'SUCCESS')
    state = workspace._read(directory / '.info/run_state.json')
    assert 'report_refresh_error' not in state
    assert state['report_published_generation'] == state['report_generation']


def test_deferred_writer_coalesces_updates_from_another_process(root):
    import multiprocessing

    first = begin('first', business_task_id='PROCESSES')
    directory = Path(first['run_dir'])
    ctx = multiprocessing.get_context('spawn')
    entered, release = ctx.Event(), ctx.Event()
    child = ctx.Process(target=_child_writer, args=(str(directory), entered, release))
    child.start()
    try:
        assert entered.wait(5)
        with ThreadPoolExecutor(max_workers=1) as pool:
            second = pool.submit(begin, 'second', workspace_id='PROCESSES').result(timeout=2)
            pool.submit(workspace.finish_operation, second, 'SUCCESS').result(timeout=2)
    finally:
        release.set()
        child.join(15)
        if child.is_alive():
            child.terminate()
            child.join(5)
    assert child.exitcode == 0
    state = workspace._read(directory / '.info/run_state.json')
    assert state['report_published_generation'] == state['report_generation']
    assert '| `second` |' in (directory / 'REPORT.md').read_text(encoding='utf-8')


def test_dispatch_failure_releases_report_lock_for_sync_recovery(root):
    from cgi_pipeline.core import workspace_report

    operation = begin('first', business_task_id='DISPATCH')
    directory = Path(operation['run_dir'])

    def broken(*args):
        raise RuntimeError('thread unavailable')

    with workspace_report.deferred_refresh(broken):
        with pytest.raises(RuntimeError, match='thread unavailable'):
            workspace._refresh_summary(directory)
    workspace.finish_operation(operation, 'SUCCESS')
    assert '| SUCCESS |' in (directory / 'REPORT.md').read_text(encoding='utf-8')


def test_summary_link_refusal_keeps_existing_error_contract(root, monkeypatch):
    operation = begin('first', business_task_id='LINK')
    directory = Path(operation['run_dir'])
    original = Path.is_symlink
    monkeypatch.setattr(Path, 'is_symlink', lambda path:
                        path.name == 'REPORT.md.tmp' or original(path))
    with pytest.raises(workspace.WorkspaceError) as rejected:
        workspace._refresh_summary(directory)
    assert rejected.value.code == 'WORKSPACE_PATH_INVALID'
