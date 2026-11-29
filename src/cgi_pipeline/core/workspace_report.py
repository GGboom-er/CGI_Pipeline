"""Workspace report publication; operation receipts remain synchronous."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import logging
import re
from pathlib import Path

_LOGGER = logging.getLogger(__name__)
_dispatcher = ContextVar("workspace_report_dispatcher", default=None)


@contextmanager
def deferred_refresh(dispatch):
    """Use the caller's tracked work lifecycle for derived summary publication."""
    token = _dispatcher.set(dispatch)
    try:
        yield
    finally:
        _dispatcher.reset(token)


def render_summary(run_dir: Path, state: dict, *, path_projection=None) -> None:
    from cgi_pipeline.core.workspace import (
        WorkspaceError, _operation_snapshot, _resolved_path, _read, operation_paths,
    )

    if path_projection is None and state.get('relocation'):
        from cgi_pipeline.core.workspace_relocation_view import report_projection
        path_projection = report_projection(run_dir, state)
    info = run_dir / '.info'
    ids = {path.name[:-len('_state.json')] for path in info.glob('*_state.json')
           if path.name != 'run_state.json'}
    ids.update(path.parent.name for path in (info / 'operations').glob('*/state.json'))
    resolved_root = _resolved_path(run_dir)
    paths_by_id, records = {}, []
    for task_id in ids:
        paths, record = _operation_snapshot(run_dir, task_id, resolved_root=resolved_root)
        # Preserve the existing failure if an enumerated state disappears.
        if record is None:
            record = _read(paths['state'])
        paths_by_id[task_id] = paths
        records.append(record)
    records.sort(key=lambda row: (row['submitted_at'], row['task_id']))
    task_label = f" · Business task: `{state['business_task_id']}`" if state.get('business_task_id') else ''
    lines = [f"# {state.get('asset_name', 'untitled')} — Workspace Report", '',
             f"Workspace: `{state['wf_id']}` · Project: `{state['project']}`{task_label}", '',
             '| Operation | Action | Status | Report |', '|---|---|---|---|']
    for row in records:
        task_id = row['task_id']
        action = str(row.get('api_id') or row.get('workflow_id') or row['kind']).replace('|', '\\|')
        report = paths_by_id[task_id]['report'].relative_to(run_dir).as_posix()
        lines.append(f"| `{task_id}` | {action} | {row['status']} | [Details]({report}) |")
    if records:
        latest = records[-1]
        # Keep a fresh guard immediately before reading the latest report,
        # including unselected-layout links, conflicts and state identity.
        report = operation_paths(run_dir, latest['task_id'])['report']
        lines += ['', f"## Latest operation: `{latest['task_id']}`", '',
                  f"Status: **{latest['status']}**", '']
        if report.is_file():
            details = report.read_text(encoding='utf-8')
            details = re.sub(r'^\s*<!--\s*report:block:(?:start|end).*?-->\s*$', '', details, flags=re.MULTILINE)
            prefix = report.parent.relative_to(run_dir).as_posix()
            def rebase(match):
                target = match.group(2)
                if path_projection:
                    current = path_projection(target)
                    if current != target:
                        return match.group(1) + current + match.group(3)
                if (target.startswith(('#', '/')) or re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', target)):
                    return match.group(0)
                return match.group(1) + prefix + '/' + target + match.group(3)
            details = re.sub(r'(!?\[[^\]]*\]\()([^\s)]+)(\))', rebase, details)
            lines.append(details.rstrip())
        else:
            lines.append('Detailed report is pending publication.')
    temporary = run_dir / 'REPORT.md.tmp'
    if temporary.is_symlink() or (run_dir / 'REPORT.md').is_symlink():
        raise WorkspaceError('WORKSPACE_PATH_INVALID', 'Workspace report cannot be a file link.')
    temporary.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    temporary.replace(run_dir / 'REPORT.md')
    if state.get('relocation'):
        from cgi_pipeline.core.workspace_relocation_view import record_report_view
        record_report_view(run_dir, state)


def refresh_summary(run_dir: Path) -> None:
    """Coalesce generations without making an MCP reply wait for history scans.

    Direct CLI/worker callers keep synchronous publication. MCP supplies its
    existing tracked thread dispatcher, so draining waits for the actual writer.
    """
    from cgi_pipeline.core import workspace
    from filelock import FileLock, Timeout

    report_lock_path = run_dir / '.info' / 'workspace_report.lock'
    if report_lock_path.is_symlink():
        raise workspace.WorkspaceError('WORKSPACE_PATH_INVALID', 'Workspace report lock cannot be a file link.')
    # Acquisition is transferred to the tracked writer thread with this object.
    report_lock = FileLock(str(report_lock_path), timeout=0, thread_local=False)
    state_path = run_dir / '.info' / 'run_state.json'
    with workspace._lock(run_dir):
        state = workspace._read(state_path)
        state['report_generation'] = state.get('report_generation', 0) + 1
        workspace._write(state_path, state)
        try:
            report_lock.acquire()
        except Timeout:
            return
    dispatch = _dispatcher.get()
    if dispatch is None:
        _publish(run_dir, report_lock, False)
        return
    try:
        dispatch(_publish, run_dir, report_lock, True)
    except BaseException:
        report_lock.release()
        raise


def _publish(run_dir, report_lock, deferred):
    from cgi_pipeline.core import workspace

    state_path = run_dir / '.info' / 'run_state.json'
    generation = None
    try:
        while True:
            state = workspace._read(state_path)
            generation = state['report_generation']
            workspace._render_summary(run_dir, state)
            with workspace._lock(run_dir):
                current = workspace._read(state_path)
                current['report_published_generation'] = generation
                current.pop('report_refresh_error', None)
                workspace._write(state_path, current)
                if current['report_generation'] == generation:
                    # Release during the transaction: a later refresh either
                    # joins this writer or acquires its own, never falls between.
                    report_lock.release()
                    return
    except Exception as exc:
        if not deferred:
            raise
        # This is a detached publication boundary, not the native operation.
        # Retain diagnostics and allow the next refresh to recover the view.
        with workspace._lock(run_dir):
            current = workspace._read(state_path)
            current['report_refresh_error'] = {
                'generation': generation, 'error': str(exc),
                'error_type': type(exc).__name__,
            }
            workspace._write(state_path, current)
        _LOGGER.exception('Workspace report refresh failed for %s', run_dir)
    finally:
        report_lock.release()
