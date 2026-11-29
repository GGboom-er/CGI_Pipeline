"""Managed independent Maya GUI launch with explicit process ownership."""
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

from filelock import FileLock
import psutil

from cgi_pipeline.contracts import make_api_receipt
from cgi_pipeline.core import foreground_activity, runtime_reaper, service_manager, workspace
from cgi_pipeline.paths import REPOSITORY_ROOT
from cgi_pipeline.hosts.managed_process import clean_exit, crash_artifacts

API = 'pipeline.gui_session.manage'
VERSION = '1.3.0'
STOPPED = ('EXITED', 'ERROR', 'LOST')
# One main-thread call reads the scene state and schedules quit only when allowed,
# so no edit can land between the check and the quit (same as proxy_rig delivery).
_QUIT_CODE = ("import os, maya.cmds as cmds\n"
              "from pathlib import Path\n"
              "assert os.getpid() == {pid}, 'GUI Maya PID changed'\n"
              "dirty = bool(cmds.file(query=True, modified=True))\n"
              "scene = cmds.file(query=True, sceneName=True) or ''\n"
              "{decision}\n"
              "if quit_now:\n"
              "    def close_owned_gui():\n"
              "        Path({marker!r}).write_text(str(os.getpid()), encoding='ascii')\n"
              "        cmds.quit(force=True)\n"
              "    cmds.evalDeferred(close_owned_gui)\n"
              "result = {{'dirty': dirty, 'scene': scene, 'quit_scheduled': quit_now}}")


def _root(context):
    root = Path(context.run_dir).resolve()
    if not context.run_dir or not any(root.is_relative_to((REPOSITORY_ROOT / x).resolve()) for x in ('projects', 'runs')):
        raise ValueError('An existing managed task workspace is required')
    if not (root / '.info').is_dir() or (root / '.info').is_symlink():
        raise ValueError('Workspace metadata is missing or redirects')
    path = root / '.info' / 'gui_sessions'
    if path.is_symlink():
        raise ValueError('GUI session directory cannot redirect')
    path.mkdir(exist_ok=True)
    return path


def _identity(pid, started):
    try:
        proc = psutil.Process(pid)
        return proc if abs(proc.create_time() - started) < .01 and proc.is_running() else None
    except (psutil.Error, ValueError, TypeError):
        return None


def _confirmed_absent(identity):
    """Distinguish a missing/reused PID from an uninspectable process."""
    pid, started = identity.get('pid'), identity.get('started_at')
    if not isinstance(pid, int) or pid <= 0 or not isinstance(started, (int, float)):
        raise ValueError('Recorded process identity is incomplete')
    try:
        proc = psutil.Process(pid)
        return abs(proc.create_time() - started) >= .01 or not proc.is_running()
    except psutil.NoSuchProcess:
        return True
    except psutil.Error as exc:
        raise ValueError('Cannot verify recorded process identity') from exc


def _reconcile(folder, session_id):
    if not re.fullmatch(r'[0-9a-f]{32}', session_id or ''):
        raise ValueError('A valid exact session_id is required')
    with FileLock(str(folder / 'gui_session.lock'), timeout=10):
        active = workspace._read(folder / 'active.json')
        if active.get('session_id') != session_id:
            raise ValueError('Session is not the active owned session')
        directory = folder / session_id
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError('Unknown GUI session')
        path = directory / 'session.json'
        record = workspace._read(path)
        if record.get('session_id') != session_id or record.get('state') != 'RUNNING':
            raise ValueError('Only a recorded running session can be reconciled')
        if not (_confirmed_absent(record.get('maya') or {}) and
                _confirmed_absent(record.get('helper') or {})):
            raise ValueError('Owned Maya or desktop holder is still running')
        record.update(state='LOST', reconciled_at=time.time(),
                      reconciliation='Both recorded process identities are absent; exit code is unknown')
        workspace._write(path, record)
        return record


def _exit_evidence(directory, record):
    marker = directory / 'quit.ack'
    pid = (record.get('maya') or {}).get('pid')
    ack = type(pid) is int and marker.is_file() and marker.read_text(encoding='ascii') == str(pid)
    crashes = crash_artifacts([directory / 'maya_temp'])
    code = record.get('exit_code')
    ok = clean_exit(code, requested=ack, acknowledged=ack and record['state'] == 'EXITED', crashes=crashes)
    return dict(record, exit_status='SUCCESS' if ok else 'ERROR', exit_code=code,
                shutdown_ack=ack, crash_files=crashes)


def _observed_receipt(action, output, params, started):
    if output.get('exit_status') == 'ERROR' or output.get('state') == 'UNKNOWN':
        return make_api_receipt(API, VERSION, 'ERROR', started, input_data=params, output=output,
                                error_code='GUI_SESSION_EXIT_FAILED',
                                error=f"GUI Maya {action}: state={output.get('state')}, "
                                      f"exit_code={output.get('exit_code')}, shutdown_ack={output.get('shutdown_ack')}")
    return make_api_receipt(API, VERSION, 'SUCCESS', started, input_data=params, output=output)


def _status(folder, session_id):
    if not re.fullmatch(r'[0-9a-f]{32}', session_id or ''):
        raise ValueError('A valid exact session_id is required')
    directory = folder / session_id
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('Unknown GUI session')
    record = workspace._read(directory / 'session.json')
    if record.get('session_id') != session_id:
        raise ValueError('GUI session identity mismatch')
    result = dict(record)
    if record.get('state') != 'RUNNING':
        return _exit_evidence(directory, record) if record['state'] in STOPPED else result
    maya = record.get('maya') or {}
    proc = _identity(maya.get('pid'), maya.get('started_at'))
    if not proc:
        result['state'] = 'UNKNOWN'
        return result
    from cgi_pipeline.server.ports import maya_scan_ports
    allowed = set(maya_scan_ports())
    ports = sorted({c.laddr.port for c in proc.net_connections(kind='tcp')
                    if c.status == psutil.CONN_LISTEN and c.laddr.port in allowed
                    and c.laddr.ip == '127.0.0.1'})
    if len(ports) == 1:
        result['state'] = 'PORT_LISTENING'
        result['maya'] = {**maya, 'port': ports[0]}
    try:
        import win32con, win32gui, win32process, win32service
        desktop = win32service.OpenDesktop(record['desktop'], 0, False, win32con.MAXIMUM_ALLOWED)
        try:
            result['windows'] = [{'title': win32gui.GetWindowText(h), 'visible': bool(win32gui.IsWindowVisible(h))}
                for h in desktop.EnumDesktopWindows() if win32process.GetWindowThreadProcessId(h)[1] == maya['pid']
                and win32gui.IsWindowVisible(h)]
        finally:
            desktop.CloseDesktop()
    except Exception as exc:
        result['window_observation_error'] = str(exc)
    return result


def _idle_since(record):
    port = (record.get('maya') or {}).get('port')
    used = foreground_activity.last_use(port) if port else 0.0
    return max(float(record.get('started_at') or record.get('created_at') or 0.0), used)


def _quit_host(port, discard, pid, marker, project='default', delivery=None):
    from cgi_pipeline.server.foreground_client import submit_foreground_task
    task_id = f'gui-session-stop-{uuid.uuid4().hex[:12]}'
    decision = f'quit_now = {bool(discard)} or not dirty'
    if delivery:
        decision = ("from cgi_pipeline.core.maya_delivery import prepare_exit\n"
                   f"proof = prepare_exit(cmds, {delivery[0]!r}, {delivery[1]!r})\n"
                   "import json\n"
                   f"Path({str(marker.with_name('final_delivery.json'))!r}).write_text(json.dumps(proof), encoding='utf-8')\n"
                   "quit_now = True")
    code = _QUIT_CODE.format(decision=decision, pid=pid, marker=str(marker))
    response = submit_foreground_task(dict(
        task_id=task_id, api_id='maya.asset.exec_code', project=project,
        api_params={'code': code,
                    'description': 'Check unsaved changes, then quit the owned GUI Maya'},
        api_context=dict(project=project, execution_mode='foreground', foreground_port=port)), sync=True,
        maintenance=True)
    if response.get('status') != 'SUCCESS':
        detail = response.get('error') or response.get('detail')
        if isinstance(detail, dict):
            detail = detail.get('error') or detail.get('error_code')
        reason = str(detail or response.get('status')).splitlines()[0]
        raise RuntimeError(f'Owned Maya stop {task_id} failed on port {port}: {reason}')
    receipt = response.get('detail')
    receipt = json.loads(receipt) if isinstance(receipt, str) else receipt
    state = ((receipt or {}).get('output') or {}).get('result')
    if (response.get('status') != 'SUCCESS' or not isinstance(state, dict)
            or type(state.get('dirty')) is not bool or type(state.get('quit_scheduled')) is not bool):
        raise RuntimeError('Owned Maya did not confirm its unsaved-change state; nothing was closed')
    return state


def _stop(folder, session_id, discard=False, *, quit_host=None, wait_sec=60.0, poll=0.5, expected_idle=None):
    """Quit the owned Maya only after it confirms no unsaved changes (or explicit discard)."""
    current = _status(folder, session_id)
    if current.get('state') in STOPPED:
        if any(identity and not _confirmed_absent(identity)
               for identity in (current.get('maya'), current.get('helper'))):
            raise RuntimeError('Maya or its desktop holder is still running')
        return {**_exit_evidence(folder / session_id, current), 'stopped': True, 'already_stopped': True}
    if current.get('state') != 'PORT_LISTENING':
        raise ValueError('Owned Maya has no confirmed listening port; inspect it or reconcile '
                         'after both processes are absent')
    port = current['maya']['port']
    from filelock import Timeout
    try:
        with foreground_activity.port_lock(port).acquire(timeout=0):
            current = _status(folder, session_id)
            if current.get('state') != 'PORT_LISTENING' or current['maya']['port'] != port:
                raise ValueError('Owned Maya port identity changed before shutdown')
            if expected_idle is not None and _idle_since(current) != expected_idle:
                return {**current, 'stopped': False, 'reason': 'activity_changed'}
            return _stop_listening(folder, session_id, current, discard, quit_host, wait_sec, poll)
    except Timeout:
        return {**current, 'stopped': False, 'reason': 'foreground_busy'}


def _stop_listening(folder, session_id, current, discard, quit_host, wait_sec, poll):
    port = current['maya']['port']
    directory = folder / session_id
    state = (quit_host or _quit_host)(port, discard, current['maya']['pid'], directory / 'quit.ack')
    if not state['quit_scheduled']:
        # Unsaved work stays open; record the refusal so idle cleanup does not repeat it.
        marker = {'idle_since': _idle_since(current), 'at': time.time(), 'scene': state.get('scene', '')}
        workspace._write(directory / 'idle_release.json', marker)
        return {**current, 'stopped': False, 'dirty': True, 'scene': state.get('scene', ''),
                'idle_release_blocked': marker}
    deadline = time.monotonic() + wait_sec
    while True:
        record = workspace._read(directory / 'session.json')
        if _confirmed_absent(record.get('maya') or {}) and _confirmed_absent(record.get('helper') or {}):
            if record.get('state') == 'RUNNING':
                # The holder ended without recording the exit code.
                record = _reconcile(folder, session_id)
            return {**_exit_evidence(directory, record), 'stopped': True, 'dirty': state['dirty'], 'discarded': state['dirty']}
        if time.monotonic() >= deadline:
            raise RuntimeError('Quit was scheduled but Maya or its desktop holder has not exited; '
                               'inspect status, do not force-terminate')
        time.sleep(poll)


def _workspace_folders(root=None):
    base = Path(root or REPOSITORY_ROOT)
    # Storage namespaces have one or two levels; fixed depth avoids walking task outputs.
    for pattern in ('projects/*/*/.info/gui_sessions', 'projects/*/*/*/.info/gui_sessions',
                    'runs/*/.info/gui_sessions'):
        for folder in base.glob(pattern):
            if (folder / 'active.json').is_file() and not folder.is_symlink():
                run_dir = folder.parent.parent
                parts = run_dir.relative_to(base).parts
                yield folder, ('/'.join(parts[1:-1]) if parts[0] == 'projects' else ''), run_dir


def list_sessions(project='', workspace_id='', *, root=None, reconcile=True):
    """Active owned GUI session per workspace; absent processes are reconciled to LOST."""
    result = []
    for folder, namespace, run_dir in _workspace_folders(root):
        if (project and namespace != project) or (workspace_id and run_dir.name != workspace_id):
            continue
        entry = {'project': namespace, 'workspace_id': run_dir.name, 'run_dir': str(run_dir)}
        try:
            session_id = workspace._read(folder / 'active.json')['session_id']
            record = _status(folder, session_id)
            if reconcile and record.get('state') == 'UNKNOWN':
                try:
                    record = {**_reconcile(folder, session_id), 'reconciled': True}
                except ValueError:
                    pass
            marker = folder / session_id / 'idle_release.json'
            entry.update(session_id=session_id, state=record.get('state'), maya=record.get('maya'),
                         helper=record.get('helper'), idle_since=_idle_since(record),
                         reconciled=record.get('reconciled', False))
            if record.get('state') in STOPPED:
                evidence = _exit_evidence(folder / session_id, record)
                entry.update({key: evidence[key] for key in ('exit_status', 'exit_code', 'shutdown_ack', 'crash_files')})
            if marker.is_file():
                entry['idle_release_blocked'] = workspace._read(marker)
        except Exception as exc:
            entry.update(state='UNKNOWN', error=str(exc))
        result.append(entry)
    return result


def execute(params, context):
    started = time.perf_counter()
    session_id = params.get('session_id', '')
    try:
        folder = _root(context)
        action = params['action']
        if action == 'status':
            return _observed_receipt(action, _status(folder, session_id), params, started)
        if action == 'reconcile':
            return _observed_receipt(action, _exit_evidence(folder / session_id, _reconcile(folder, session_id)), params, started)
        if action == 'stop':
            if not re.fullmatch(r'[0-9a-f]{32}', session_id or ''):
                raise ValueError('A valid exact session_id is required')
            delivery = (params.get('delivery_path', ''), params.get('verified_sha256', ''))
            quit_host = None
            if any(delivery):
                if not all(delivery) or params.get('discard'):
                    raise ValueError('Final delivery requires path and digest with discard=false')
                from functools import partial
                quit_host = partial(_quit_host, delivery=delivery)
            output = _stop(folder, session_id, bool(params.get('discard', False)), quit_host=quit_host)
            if any(delivery) and output['stopped']:
                proof = workspace._read(folder / session_id / 'final_delivery.json')
                if Path(proof['output_path']) != Path(delivery[0]).resolve() or proof['file_sha256'] != delivery[1]:
                    raise ValueError('Final delivery does not match the recorded shutdown')
                output.update(delivery=proof, discarded=False)
            if not output['stopped']:
                if output.get('reason') == 'foreground_busy':
                    return make_api_receipt(API, VERSION, 'BLOCKED', started, input_data=params, output=output,
                                            error_code='GUI_SESSION_BUSY', error='A foreground operation is active.')
                return make_api_receipt(API, VERSION, 'BLOCKED', started, input_data=params, output=output,
                                        error_code='GUI_SESSION_DIRTY',
                                        error='Owned Maya has unsaved changes; it was left open.',
                                        recovery_hint='Save the scene, or stop again with discard=true '
                                                      'only when the user chose to abandon the changes.')
            return _observed_receipt(action, output, params, started)
        if session_id:
            raise ValueError('start allocates its own session_id')
        packages = params.get('approved_packages', [])
        if not isinstance(packages, list) or any(not isinstance(x, str) or not x for x in packages):
            raise ValueError('approved_packages must be explicit package IDs')
        if str(params.get('maya_version', '2025')) != '2025':
            raise ValueError('Only Maya 2025 is supported by this GUI launcher')
        with FileLock(str(folder / 'gui_session.lock'), timeout=10):
            active = folder / 'active.json'
            if active.exists():
                old_id = workspace._read(active)['session_id']
                old = _status(folder, old_id)
                if old.get('state') not in ('EXITED', 'ERROR', 'LOST'):
                    raise ValueError('An existing GUI session must be closed or investigated: ' + old_id)
            session_id = uuid.uuid4().hex
            directory = folder / session_id
            directory.mkdir()
            record = {'session_id': session_id, 'state': 'STARTING', 'created_at': time.time()}
            workspace._write(directory / 'session.json', record)
            workspace._write(active, {'session_id': session_id})
            command = [sys.executable, '-m', 'cgi_pipeline.capabilities.pipeline.gui_session.host',
                       str(directory), json.dumps(packages), str(params.get('maya_version', '2025'))]
            try:
                process = service_manager._spawn_shared_process(command, cwd=REPOSITORY_ROOT, env=dict(os.environ))
            except Exception as exc:
                workspace._write(directory / 'launch_error.json', {'error': str(exc), 'state': 'UNKNOWN'})
                raise RuntimeError('Launch outcome unknown; inspect session ' + session_id) from exc
            runtime_reaper.ensure_running()
            return make_api_receipt(API, VERSION, 'SUCCESS', started, input_data=params,
                                    output={**record, 'helper_pid': process.pid})
    except Exception as exc:
        return make_api_receipt(API, VERSION, 'BLOCKED', started, input_data=params,
                                output={'session_id': session_id}, error_code='GUI_SESSION_FAILED',
                                error=str(exc), recovery_hint='Inspect this exact session before retrying.')
