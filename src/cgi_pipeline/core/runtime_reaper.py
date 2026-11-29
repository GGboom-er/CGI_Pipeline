"""Idle cleanup of resident background runtimes and owned GUI Maya sessions.

One detached process per machine, started when a resident runtime or GUI session
starts, and exiting once nothing is left to watch. Every sweep reads
RuntimeControl.status (which already frees confirmed-dead slots), then releases
clean resident runtimes and GUI sessions idle longer than the timeout. Unsaved or
unknown host state is only recorded; nothing is discarded here.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path

from filelock import FileLock, Timeout

from cgi_pipeline.paths import REPOSITORY_ROOT, SOURCE_ROOT

_LOGGER = logging.getLogger('cgi_pipeline.runtime_reaper')
STOPPED = ('EXITED', 'ERROR', 'LOST')


def _lock_path() -> Path:
    path = REPOSITORY_ROOT / 'runtime' / 'reaper.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def idle_timeout_sec() -> float:
    """CGI_RUNTIME_IDLE_TIMEOUT_MIN (default 30); 0 turns idle release off."""
    return float(os.getenv('CGI_RUNTIME_IDLE_TIMEOUT_MIN', '30')) * 60


def ensure_running(*, spawn=None, source_root=None) -> bool:
    """Start the reaper unless one already holds its lock. Never fails the caller."""
    try:
        probe = FileLock(str(_lock_path()), timeout=0)
        try:
            probe.acquire()
        except Timeout:
            return False
        probe.release()
        from cgi_pipeline.core import service_manager
        env = service_manager._managed_python_env()
        env['PYTHONPATH'] = os.pathsep.join(dict.fromkeys(
            item for item in (str(source_root or SOURCE_ROOT), *env.get('PYTHONPATH', '').split(os.pathsep)) if item))
        # A second concurrent start exits at once on the same lock.
        (spawn or service_manager._spawn_shared_process)(
            [sys.executable, '-m', 'cgi_pipeline.core.runtime_reaper'], cwd=REPOSITORY_ROOT, env=env)
        return True
    except Exception as exc:
        _LOGGER.warning('Idle reaper did not start: %s', exc)
        return False


def _stop_session(session):
    from cgi_pipeline.capabilities.pipeline.gui_session import handler
    folder = Path(session['run_dir']) / '.info' / 'gui_sessions'
    return handler._stop(folder, session['session_id'], discard=False, expected_idle=session['idle_since'])


def _workflow_is_terminal(row):
    from cgi_pipeline.core.runtime_control import _audit_path
    from cgi_pipeline.core.runtime_pool import RuntimePool
    from cgi_pipeline.core.task_audit import read_entries, task_state
    operation = row.get('operation_id')
    if not operation:
        return False
    try:
        state = task_state(read_entries(_audit_path(operation)))
        return (state.get('terminal') is True and state.get('task_id') == operation
                and state.get('workspace_id') == row['workspace_id']
                and isinstance(state.get('runtime'), dict) and RuntimePool._match(row, state['runtime']))
    except (OSError, ValueError):
        return False


def sweep(control=None, *, now=None, timeout=None, stop_session=None):
    """Return (watched, actions). watched counts runtimes and sessions still open."""
    from cgi_pipeline.core.runtime_control import RuntimeControl
    from cgi_pipeline.core.runtime_pool import RuntimePoolError
    control = control or RuntimeControl()
    timeout = idle_timeout_sec() if timeout is None else timeout
    stop_session = stop_session or _stop_session
    status = control.status({})
    now = time.time() if now is None else now
    watched, actions = 0, [{'reclaimed': item} for item in status.get('reclaimed', [])]
    for item in status['slots']:
        row, health = item['lease'], item['health']
        if row['state'] == 'LOST':
            continue
        watched += 1
        if (timeout <= 0 or row['state'] != 'IDLE' or row['active_task']
                or row['pending'] or health.get('state') != 'LIVE'):
            continue
        idle_since = row.get('idle_since') or row['updated_at']
        if now - idle_since < timeout or (row.get('idle_release_blocked') or {}).get('idle_since') == idle_since:
            continue
        if row.get('lifecycle') == 'workflow' and not _workflow_is_terminal(row):
            continue
        identity = {key: row[key] for key in ('project', 'workspace_id', 'runtime_id', 'generation')}
        try:
            outcome = control.release({**identity, 'discard': False})
        except RuntimePoolError as exc:
            outcome = {'status': 'BLOCKED', 'error_code': exc.code, 'error': str(exc), 'released': False}
        if outcome.get('status') == 'BLOCKED' and outcome.get('error_code') in (
                'RUNTIME_HOST_DIRTY', 'WORKER_VERSION_MISMATCH'):
            try:
                control.pool.mark_idle_blocked(row, {'idle_since': idle_since, 'at': now,
                                                     'error_code': outcome['error_code'],
                                                     'error': outcome.get('error', ''),
                                                     'hosts': outcome.get('hosts', [])})
            except RuntimePoolError:
                pass  # Reassigned or released meanwhile; the next sweep reads it fresh.
        if outcome.get('released') is True:
            watched -= 1
        actions.append({'runtime': identity, 'idle_sec': round(now - idle_since), 'outcome': outcome})
    for session in status.get('gui_sessions', []):
        if session.get('state') in STOPPED:
            continue
        watched += 1
        idle_since = session.get('idle_since') or 0.0
        if (timeout <= 0 or session.get('state') != 'PORT_LISTENING' or now - idle_since < timeout
                or (session.get('idle_release_blocked') or {}).get('idle_since') == idle_since):
            continue
        try:
            outcome = stop_session(session)
        except Exception as exc:
            outcome = {'stopped': False, 'error': str(exc)}
        if outcome.get('stopped') is True:
            watched -= 1
        actions.append({'gui_session': session['session_id'], 'workspace_id': session['workspace_id'],
                        'idle_sec': round(now - idle_since), 'outcome': outcome})
    return watched, actions


def _next_release():
    """Follow a committed fixed release only after its shared worker is ready."""
    from cgi_pipeline.core.runtime_version import worker_version
    current = SOURCE_ROOT.parent
    if current.parent.name != 'releases':
        return None
    active = json.loads((current.parent.parent / 'active.json').read_text(encoding='utf-8-sig'))
    target = Path(active['release']).resolve()
    if target == current or target.parent != current.parent:
        return None
    manifest = json.loads((target / 'release_manifest.json').read_text(encoding='utf-8'))
    if (manifest['version'] != target.name or Path(manifest['data_root']).resolve() != REPOSITORY_ROOT
            or worker_version()['version'] != active['implementation_version']):
        return None
    return target / 'src'


def main() -> int:
    log = REPOSITORY_ROOT / 'runtime' / 'logs' / 'reaper.log'
    log.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=str(log), level=logging.INFO,
                        format='%(asctime)s %(process)d %(levelname)s %(message)s')
    lock = FileLock(str(_lock_path()), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        return 0
    interval = float(os.getenv('CGI_RUNTIME_REAPER_INTERVAL_SEC', '60'))
    _LOGGER.info('reaper started from %s; idle timeout %.0fs, interval %.0fs', SOURCE_ROOT, idle_timeout_sec(), interval)
    successor = None
    try:
        while True:
            try:
                successor = _next_release()
                if successor:
                    _LOGGER.info('handoff to active release %s', successor)
                    break
                watched, actions = sweep()
            except Exception:
                _LOGGER.exception('sweep failed; retrying next interval')
                watched, actions = 1, []
            for action in actions:
                _LOGGER.info('%s', action)
            if watched <= 0:
                _LOGGER.info('nothing left to watch; reaper exits')
                return 0
            time.sleep(interval)
    finally:
        lock.release()
    if successor:
        ensure_running(source_root=successor)


if __name__ == '__main__':
    sys.exit(main())
