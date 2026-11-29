"""Short control operations over existing runtime ownership and host transports."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
import uuid

from filelock import FileLock, Timeout as LockTimeout

from cgi_pipeline.contracts import ApiContractError
from cgi_pipeline.core.runtime_pool import RuntimePool, RuntimePoolError
from cgi_pipeline.core.runtime_services import RuntimeService
from cgi_pipeline.core.runtime_state import process_state, read_identity


def _publication_complete(lease):
    from cgi_pipeline.core.runtime_state import publication_complete
    return publication_complete(lease)


def _identity(lease):
    return {key: lease[key] for key in ('runtime_id', 'generation', 'root')}


def _result(lease, status, code='', error='', **output):
    return dict(status=status, runtime=_identity(lease), error_code=code, error=error, **output)


def _audit_path(task_id):
    from cgi_pipeline.core.bootstrap import cfg
    from cgi_pipeline.core.task_audit import find_audit_file
    root = Path(cfg.PROJECT_ROOT) / 'audit'
    return find_audit_file(task_id, root, include_archives=False) or root / f'{task_id}.json'


def _settle_abandoned(lease, audit_path):
    from cgi_pipeline.core import runtime_operation, workspace
    tasks = lease.get('abandoned_tasks') or {}
    if not tasks:
        return
    run_dir = workspace._resolve(lease['workspace_id'], lease['project'])
    for task_id in tasks:
        paths = workspace.operation_paths(run_dir, task_id)
        record = workspace._read(paths['state'])
        payload = dict(record, task_id=task_id, project=record.get('project') or lease['project'],
                       workspace_project=lease['project'], workspace_id=lease['workspace_id'],
                       run_dir=str(run_dir), operation_dir=str(paths['operation_dir']),
                       report_path=str(paths['report']), workspace_report_path=str(run_dir / 'REPORT.md'))
        _, state_path, result_path, _ = runtime_operation._paths(payload)
        saved = runtime_operation._cached(run_dir, result_path, task_id)
        if saved is not None:
            runtime_operation._restore(payload, saved, audit_path, trusted_control=True)
            continue
        result = {**workspace.workspace_result(payload), 'task_id': task_id, 'status': 'NEEDS_ATTENTION',
                  'api_id': record.get('api_id', 'chain'), 'runtime': _identity(lease),
                  'error_code': 'RUNTIME_OWNER_DIED', 'error': 'Runtime worker died; operation effects are unknown.',
                  'recovery_hint': 'Inspect existing scene/output evidence; do not replay the abandoned operation.'}
        runtime_operation._store(run_dir, state_path, result_path, result)
        runtime_operation._publish(payload, result, audit_path)


def _rejected_pending(row, task_id, audit_path):
    """Recognize only the old guard's exact pre-business path refusal."""
    from cgi_pipeline.core import runtime_operation, workspace
    path = Path(audit_path(task_id))
    if path.is_symlink():
        return None
    entries = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
    if (not entries or any(not isinstance(entry, dict) or entry.get('task_id') != task_id
                           or entry.get('status') not in ('WORKSPACE', 'DISPATCHING', 'BLOCKED')
                           for entry in entries)):
        return None
    terminal = entries[-1]
    dispatches = [entry for entry in entries[:-1] if entry.get('status') == 'DISPATCHING']
    if (len(dispatches) != 1 or terminal.get('scope') != 'task' or terminal.get('status') != 'BLOCKED'
            or terminal.get('error_code') != 'RUNTIME_OPERATION_INVALID'
            or terminal.get('error') != 'Operation does not belong to this workspace and task.'):
        return None
    dispatch = dispatches[0]
    for source in (dispatch, terminal):
        descriptor = source.get('runtime')
        if (not RuntimePool._match(row, descriptor)
                or not RuntimePool._match_worker(row, descriptor.get('worker'))
                or source.get('workspace_id') != row['workspace_id']):
            return None
    if dispatch.get('queue') != row['queue'] or terminal.get('api_id') != dispatch.get('api_id'):
        return None
    for field in ('business_task_id', 'run_dir', 'operation_dir', 'report_path', 'workspace_report_path'):
        if field not in dispatch or field not in terminal:
            return None
        if (dispatch[field] != terminal[field] if field == 'business_task_id' else
                Path(dispatch[field]).resolve() != Path(terminal[field]).resolve()):
            return None
    payload = dict(dispatch, project=row['project'])
    run_dir, state_path, result_path, execution_lock = runtime_operation._paths(payload)
    record = workspace._read(state_path)
    if record.get('status') not in ('SUBMITTED', 'BLOCKED') or record.get('api_id') != dispatch.get('api_id'):
        return None
    result = {key: value for key, value in terminal.items() if key not in ('scope', 'ts', 'detail')}
    saved = runtime_operation._cached(run_dir, result_path, task_id)
    if saved is not None and saved != result:
        return None
    attempt = record.get('execution_attempt')
    if attempt and (saved is None or attempt.get('attempt_id') or attempt.get('status') != 'TERMINAL'
                    or attempt.get('result_status') != 'BLOCKED'):
        return None
    return payload, result, (run_dir, state_path, result_path, execution_lock)


def _gui_sessions(project, workspace_id):
    from cgi_pipeline.capabilities.pipeline.gui_session.handler import list_sessions
    return list_sessions(project, workspace_id)


class RuntimeControl:
    def __init__(self, pool=None, service=None, *, rpc=None, publication_complete=None, audit_path=None,
                 gui_sessions=None, reaper=None):
        self.pool = pool or RuntimePool()
        self.service = service or RuntimeService(self.pool)
        self.rpc = rpc or self._rpc
        self.publication_complete = publication_complete or _publication_complete
        self.audit_path = audit_path or _audit_path
        # GUI sessions and the idle reaper belong to the canonical pool only;
        # other roots are test or tool pools.
        canonical = not self.pool.namespace
        self.gui_sessions = gui_sessions or (_gui_sessions if canonical else lambda *_: [])
        if reaper is None:
            from cgi_pipeline.core.runtime_reaper import ensure_running
            reaper = ensure_running if canonical else (lambda: False)
        self.reaper = reaper

    @staticmethod
    def _rpc(lease, discard, target=None):
        from cgi_pipeline.core.service_manager import get_celery_app
        from cgi_pipeline.core import runtime_version
        required = runtime_version.require_local(runtime_version.LOADED_VERSION, 'runtime controller')
        try:
            worker = runtime_version.check_worker(required, lease)
            if not discard and worker.get('control_protocol') != runtime_version.CONTROL_PROTOCOL:
                return _result(lease, 'BLOCKED', 'WORKER_CONTROL_PROTOCOL_MISMATCH',
                               'The owning Worker has no verified no-force shutdown protocol.',
                               hosts_released=False, safe_to_resume=True)
        except RuntimePoolError as exc:
            # Cross-release clean control requires a worker attesting no-force shutdown.
            compatible = (runtime_version.compatible_clean_control_version(lease)
                          if exc.code == 'WORKER_VERSION_MISMATCH' and not discard and not target else None)
            if not compatible:
                return _result(lease, 'BLOCKED', exc.code, str(exc), hosts_released=False, safe_to_resume=True)
            required = compatible
        result = get_celery_app().send_task('cgi_pipeline.core.tasks.execute_runtime_control',
                                          args=[lease, discard, target, required], queue=lease['queue'])
        return result.get(timeout=90, disable_sync_subtasks=False)

    def _reclaim_dead(self, row):
        """A confirmed-dead owner holds no scene; free its slot and keep the LOST binding."""
        try:
            return self.release({**{key: row[key] for key in ('project', 'workspace_id', 'runtime_id', 'generation')},
                                 'discard': True})
        except RuntimePoolError as exc:
            return _result(row, 'BLOCKED', exc.code, str(exc), released=False)

    def status(self, params, *, maintenance=True):
        checked_at = time.time()
        project, workspace_id = params.get('project', ''), params.get('workspace_id', '')
        rows = self.pool.status(project, workspace_id)
        result, reclaimed = [], []
        for row in rows:
            try:
                health = (dict(state='LOST', checked_at=checked_at, dirty_state='UNKNOWN')
                          if row['state'] == 'LOST' else self.service.health(row))
                if maintenance and health.get('confirmed_dead') is True:
                    outcome = self._reclaim_dead(row)
                    reclaimed.append(outcome)
                    if outcome.get('recovered') is True:
                        row = dict(row, state='LOST')
                        health = dict(health, state='LOST', reclaimed=True)
                    else:
                        # An incomplete reclaim leaves the slot DRAINING; report the fresh state.
                        row = self.pool.validate(row)
            except RuntimePoolError as exc:
                # The ownership snapshot may race a completed release/reassignment.
                health = dict(state='UNKNOWN', checked_at=time.time(), dirty_state='UNKNOWN',
                              error_code=exc.code, error=str(exc))
            hosts = []
            for file in (Path(row['root']) / 'hosts').glob('*.json'):
                try:
                    record = read_identity(file, row)
                    if record:
                        hosts.append({key: record[key] for key in ('host', 'pid', 'worker_id')} |
                                     {'state': process_state(record, row)})
                except RuntimePoolError as exc:
                    hosts.append({'worker_id': file.stem, 'state': 'UNKNOWN', 'error': str(exc)})
            if not self.pool.namespace:
                from cgi_pipeline.core.runtime_version import worker_version
                health['worker_version'] = worker_version(row)['version']
            result.append({'lease': row, 'health': health, 'hosts': hosts})
        if not maintenance and self.gui_sessions is _gui_sessions:
            from cgi_pipeline.capabilities.pipeline.gui_session.handler import list_sessions
            sessions = list_sessions(project, workspace_id, reconcile=False)
        else:
            sessions = self.gui_sessions(project, workspace_id)
        if maintenance and (any(item['lease']['state'] != 'LOST' for item in result)
                or any(item.get('state') not in ('EXITED', 'ERROR', 'LOST') for item in sessions)):
            # Restart idle cleanup after a reboot or reaper exit; a running one keeps its lock.
            self.reaper()
        from cgi_pipeline.core import runtime_version
        import sys
        frontend = sys.modules.get('cgi_pipeline.server.runtime_dispatch')
        versions = {'installed': runtime_version.installed_version(),
                    'mcp': getattr(frontend, 'MCP_VERSION', None),
                    'shared_worker': runtime_version.worker_version() if not self.pool.namespace else None}
        return {'versions': versions, 'pool_root': str(self.pool.root.resolve()), 'max_slots': self.pool.max_slots,
                'slots': result, 'reclaimed': reclaimed, 'gui_sessions': sessions, 'checked_at': checked_at}

    @staticmethod
    def _unknown(lease, error, code='RUNTIME_CONTROL_UNKNOWN', **evidence):
        return _result(lease, 'NEEDS_ATTENTION', code, error, released=False, **evidence)

    def _recover(self, row):
        complete, reason = self.publication_complete(row)
        row = self.pool.begin_recovery(row, explicit_discard=True, confirmed_worker_dead=True)
        _settle_abandoned(row, self.audit_path)
        if not complete:
            return self._unknown(row, reason, 'RUNTIME_PUBLICATION_UNKNOWN')
        return self._stop(row, recovered=True)

    def _stop(self, row, *, recovered=False, discarded=False, hosts=None):
        complete, reason = self.publication_complete(row)
        if not complete:
            return self._unknown(row, reason, 'RUNTIME_PUBLICATION_UNKNOWN')
        if self.service.stop(row) is not True:
            return self._unknown(row, 'Owned process stop is not confirmed.')
        complete, reason = self.publication_complete(row)
        if not complete:
            return self._unknown(row, reason, 'RUNTIME_PUBLICATION_UNKNOWN')
        if recovered:
            self.pool.mark_lost(row, confirmed_dead=True)
            return _result(row, 'NEEDS_ATTENTION', 'RUNTIME_OWNER_DIED',
                           'Recovered resources after worker death; clean host exits were not verified.',
                           released=True, recovered=True, binding_state='LOST')
        self.pool.finish_release(row, True)
        return _result(row, 'SUCCESS', released=True, recovered=False, discarded=discarded, hosts=hosts or [])

    def _settle_rejected_pending(self, row):
        from cgi_pipeline.core import runtime_operation
        if row['active_task'] or row['state'] != 'IDLE':
            return row
        for task_id in tuple(row['pending']):
            try:
                candidate = _rejected_pending(row, task_id, self.audit_path)
                if candidate is None:
                    continue
                _, _, paths = candidate
                with FileLock(str(paths[3]), timeout=0):
                    current = self.pool.validate(row)
                    worker = self.service._worker(current)
                    if (current['active_task'] or current['state'] != 'IDLE'
                            or task_id not in current['pending']
                            or not self.pool._match_worker(current, worker)
                            or process_state(worker, current, self.service.process_factory) != 'LIVE'):
                        continue
                    candidate = _rejected_pending(current, task_id, self.audit_path)
                    if candidate is None:
                        continue
                    payload, result, (run_dir, state_path, result_path, _) = candidate
                    runtime_operation._store(run_dir, state_path, result_path, result)
                    runtime_operation._publish(payload, result, self.audit_path)
                    self.pool.unreserve(current, task_id, worker=worker)
            except (ApiContractError, OSError, ValueError, KeyError, TypeError, LockTimeout):
                # Missing, foreign, running or unknown evidence retains admission fencing.
                continue
        return self.pool.validate(row)

    def _release(self, row, discard):
        worker = self.service._worker(row)
        state = process_state(worker, row, self.service.process_factory) if worker else 'UNKNOWN'
        if state == 'DEAD':
            if not discard:
                return _result(row, 'BLOCKED', 'RUNTIME_DISCARD_REQUIRED',
                               'Dead runtime recovery requires explicit discard.', released=False)
            return self._recover(row)
        if state != 'LIVE':
            return self._unknown(row, f'Worker identity is not confirmed live or dead: {state}.')
        row = self._settle_rejected_pending(row)
        already_draining = row['state'] == 'DRAINING'
        row = self.pool.begin_release(row)
        from cgi_pipeline.core.runtime_state import confirmed_host_exits
        exits = confirmed_host_exits(row, worker, self.service.process_factory)
        if exits:
            return self._stop(row, hosts=exits)
        if discard and already_draining:
            # A previous read-only control RPC may be stuck in its host query.
            # Explicit discard is authorized exact-owned stop, not another queue item.
            outcome = self._stop(row, discarded=True)
            if outcome.get('released'):
                outcome.update(status='NEEDS_ATTENTION', error_code='RUNTIME_FORCED_RELEASE',
                               error='Forced recovery after an unconfirmed shutdown; clean exit not verified.')
            return outcome
        try:
            result = self.rpc(row, discard)
            if not isinstance(result, dict) or result.get('runtime') != _identity(row):
                return self._unknown(row, 'Runtime control reply has no matching process identity.')
            if (result.get('status') == 'BLOCKED' and result.get('safe_to_resume') is True
                    and result.get('hosts_released') is False):
                if not already_draining:
                    self.pool.finish_release(row, False)
                return _result(row, 'BLOCKED', result.get('error_code', 'RUNTIME_HOST_DIRTY'),
                               result.get('error', 'Host dirty state refuses release.'), released=False,
                               hosts=result.get('hosts', []))
            if result.get('hosts_released') is True and result.get('error_code') == 'RUNTIME_HOST_EXIT_FAILED':
                outcome = self._stop(row, discarded=discard, hosts=result.get('hosts', []))
                outcome.update(status='ERROR', error_code=result['error_code'], error=result['error'])
                return outcome
            if result.get('status') != 'SUCCESS' or result.get('hosts_released') is not True:
                return self._unknown(row, result.get('error') or 'Host shutdown outcome is unknown.',
                                     result.get('error_code') or 'RUNTIME_CONTROL_UNKNOWN',
                                     hosts=result.get('hosts', []))
            return self._stop(row, discarded=discard, hosts=result.get('hosts', []))
        except Exception as exc:
            # A late RPC or stop may still be executing. Keep admission fenced.
            return self._unknown(row, str(exc))

    def stop(self, params):
        target = (params['host'], params['worker_id'])
        path, digest = params.get('delivery_path'), params.get('verified_sha256')
        if path or digest:
            if not (path and digest) or params['host'] != 'maya' or params.get('discard'):
                raise ValueError('Final delivery requires an owned Maya, path and digest with discard=false')
            target += (path, digest)
        return self._control(params, target=target)

    def _stop_host(self, row, discard, target):
        worker = self.service._worker(row)
        if not worker or process_state(worker, row, self.service.process_factory) != 'LIVE':
            return self._unknown(row, 'The assigned worker cannot confirm this host exit.')
        row = self.pool.begin_release(row)
        result = self.rpc(row, discard, target)
        if not isinstance(result, dict) or result.get('runtime') != _identity(row):
            return self._unknown(row, 'Host stop acknowledgement did not match the runtime.')
        stopped = result.get('hosts_released') is True
        if stopped or result.get('safe_to_resume') is True:
            self.pool.finish_release(row, False)
        return dict(result, stopped=stopped, released=False)

    def release(self, params):
        return self._control(params)

    def _control(self, params, target=None):
        self.pool._key(params['project'], params['workspace_id'])
        rows = self.pool.status(params['project'], params['workspace_id'])
        row = next((row for row in rows if all(row[key] == params[key]
                   for key in ('runtime_id', 'generation'))), None)
        if row is None:
            raise RuntimePoolError('RUNTIME_GENERATION_MISMATCH', 'Workspace runtime identity does not match.')
        root = Path(row['root'])
        root.mkdir(parents=True, exist_ok=True)
        lock = root / 'release.lock'
        if lock.is_symlink():
            raise RuntimePoolError('RUNTIME_IDENTITY_UNKNOWN', 'Runtime release lock cannot be a link.')
        try:
            with FileLock(str(lock), timeout=0):
                current = self.pool.validate(row)
                try:
                    if target:
                        return self._stop_host(current, bool(params.get('discard')), target)
                    return self._release(current, bool(params.get('discard', False)))
                except RuntimePoolError:
                    raise
                except Exception as exc:
                    return self._unknown(current, str(exc))
        except LockTimeout as exc:
            raise RuntimePoolError('RUNTIME_CONTROL_BUSY', 'Another release owns this runtime lifecycle.') from exc


def _host_state(worker, host, lease, delivery=None):
    if host == 'blender' and getattr(worker, 'pristine', False) is True:
        return {'host': host, 'dirty': False, 'scene': '', 'dirty_basis': 'unused_owned_process'}
    if host == 'ue':
        try:
            return worker.dirty_state()
        except Exception as exc:
            return {'host': host, 'dirty': 'UNKNOWN', 'error': str(exc)}
    code = ("import maya.cmds as cmds\nresult = {'dirty': bool(cmds.file(query=True, modified=True)), "
            "'scene': cmds.file(query=True, sceneName=True) or ''}" if host == 'maya' else
            "import bpy\nresult = {'dirty': bool(bpy.data.is_dirty), 'scene': bpy.data.filepath or '', "
            "'background': bool(bpy.app.background)}")
    if delivery:
        code = ("import maya.cmds as cmds\nfrom cgi_pipeline.core.maya_delivery import prepare_exit\n"
                f"result = prepare_exit(cmds, {delivery[0]!r}, {delivery[1]!r})")
    try:
        reply = worker.run_api({'task_id': f'release-probe-{uuid.uuid4().hex[:12]}',
                               'api_id': 'maya.asset.exec_code' if host == 'maya' else 'blender.asset.blender_exec_code',
                               'api_params': {'code': code, 'description': 'Read fresh host dirty state before release'},
                               'api_context': {'execution_mode': 'background', 'project': lease['project']},
                               # A host IPC timeout kills that host. Only the outer
                               # RPC may time out; a dirty read must never discard it.
                               'timeout': 0, 'release_probe': True})
        if not isinstance(reply, dict) or reply.get('status') != 'SUCCESS':
            raise ValueError('Host transport did not confirm the query.')
        receipt = reply.get('detail', reply)
        receipt = json.loads(receipt) if isinstance(receipt, str) else receipt
        state = (receipt.get('output') or {}).get('result') if receipt.get('status') == 'SUCCESS' else None
        if not isinstance(state, dict) or type(state.get('dirty')) is not bool or not isinstance(state.get('scene'), str):
            raise ValueError('Host dirty query has no confirmed bool dirty/string scene result.')
        if host == 'blender':
            if type(state.get('background')) is not bool:
                raise ValueError('Blender dirty query has no confirmed background mode.')
            if state['background']:
                state = {**state, 'native_dirty': state['dirty'], 'dirty': 'UNKNOWN',
                         'clean_state': 'UNKNOWN', 'dirty_basis': 'native_notifier_unconsumed'}
        return {'host': host, **state}
    except Exception as exc:
        return {'host': host, 'dirty': 'UNKNOWN', 'error': str(exc)}


def release_hosts(lease, discard=False, target=None):
    """Run serially inside the assigned Celery worker; never create a DCC host."""
    pool = RuntimePool()
    row = pool.validate(lease)
    for env, field in [('CGI_RUNTIME_ID', 'runtime_id'), ('CGI_RUNTIME_GENERATION', 'generation'),
                       ('CGI_RUNTIME_ROOT', 'root')]:
        if os.environ.get(env) != row[field]:
            raise RuntimePoolError('RUNTIME_PROCESS_MISMATCH', 'Control task reached a foreign runtime worker.')
    if row['state'] != 'DRAINING' or row['active_task'] or row['pending']:
        raise RuntimePoolError('RUNTIME_BUSY', 'Host release requires a drained exact runtime.')
    return shutdown_owned_hosts(row, discard, target)


def shutdown_owned_hosts(row, discard, target=None):
    """Called in the owning serial lane, for both tool release and workflow teardown."""
    complete, reason = _publication_complete(row)
    if not complete:
        return _result(row, 'NEEDS_ATTENTION', 'RUNTIME_PUBLICATION_UNKNOWN', reason,
                       hosts_released=False, safe_to_resume=False)
    from cgi_pipeline.core import dcc_factory
    delivery = target[2:] if target and len(target) == 4 else None
    target = target[:2] if target else None
    selected = []
    for host, entry in list(dcc_factory._warm_pool.items()):
        worker = entry.get('worker')
        if target and (host, worker.worker_id) != tuple(target):
            continue
        runtime = getattr(worker, 'runtime', None)
        if host in ('maya', 'blender', 'ue') and runtime and runtime.enabled and (
                runtime.runtime_id, runtime.generation, str(runtime.root)) == (
                row['runtime_id'], row['generation'], row['root']):
            selected.append((host, entry, worker))
    states = []
    for host, _, worker in selected:
        if getattr(worker, 'shutdown_pending', False):
            states.append({'host': host, 'dirty': 'NOT_QUERIED', 'shutdown_pending': True})
        elif discard or (worker.process and worker.process.poll() is not None):
            states.append({'host': host, 'dirty': False if not discard else 'NOT_QUERIED'})
        else:
            if delivery:
                state = _host_state(worker, host, row, delivery)
                protected = (state.get('file_sha256') == delivery[1] and
                             (state.get('dirty') is False or bool(state.get('recovery_sha256'))))
                if not protected:
                    return _result(row, 'BLOCKED', 'DELIVERY_NOT_VERIFIED', 'Final Maya check failed.',
                                   hosts=[state], hosts_released=False, safe_to_resume=True)
                states.append(dict(state, delivery_verified=True))
            else:
                states.append(_host_state(worker, host, row))
    known_ids = {getattr(worker, 'worker_id', None) for _, _, worker in selected}
    missing_exits = []
    unowned = False
    try:
        for path in (Path(row['root']) / 'hosts').glob('*.json'):
            record = read_identity(path, row)
            if target and record and (record.get('host'), record.get('worker_id')) != tuple(target):
                continue
            if record and record.get('worker_id') not in known_ids:
                if process_state(record, row) != 'DEAD':
                    unowned = True
                    states.append({'host': record.get('host', 'unknown'), 'dirty': 'UNKNOWN',
                                   'error': 'Published host has no process-local warm pool owner.'})
                else:
                    missing_exits.append(record)
    except RuntimePoolError as exc:
        unowned = True
        states.append({'host': 'unknown', 'dirty': 'UNKNOWN', 'error': str(exc)})
    if unowned:
        return _result(row, 'NEEDS_ATTENTION', 'RUNTIME_HOST_STOP_UNKNOWN', 'Missing live host owner.',
                       hosts=states, hosts_released=False, safe_to_resume=False)
    if delivery and not any(state.get('delivery_verified') for state in states):
        return _result(row, 'BLOCKED', 'DELIVERY_NOT_VERIFIED', 'Live Maya did not verify the delivery.',
                       hosts=states, hosts_released=False, safe_to_resume=True)
    if not discard and any(state['dirty'] is not False and not state.get('delivery_verified')
                           and not state.get('shutdown_pending') for state in states):
        return _result(row, 'BLOCKED', 'RUNTIME_HOST_DIRTY', 'Dirty or unknown host state refuses release.',
                       hosts=states, hosts_released=False, safe_to_resume=True)
    try:
        for index, (host, entry, worker) in enumerate(selected):
            exit_report = worker.shutdown(allow_force=discard)
            if exit_report is None and getattr(worker, 'process', None) and getattr(worker, 'host', None):
                raise RuntimeError(f'{host} returned no shutdown receipt')
            if isinstance(exit_report, dict):
                if exit_report.get('status') == 'NEEDS_ATTENTION':
                    states[index]['shutdown'] = exit_report
                    return _result(row, 'NEEDS_ATTENTION', 'RUNTIME_HOST_STOP_UNKNOWN', exit_report['error'],
                                   hosts=states, hosts_released=False, safe_to_resume=False)
                states[index]['exit'] = exit_report
            if worker.process and worker.process.poll() is None:
                raise RuntimeError(f'{host} host shutdown is not confirmed.')
            if dcc_factory._warm_pool.get(host) is entry:
                dcc_factory._warm_pool.pop(host)
    except Exception as exc:
        return _result(row, 'NEEDS_ATTENTION', 'RUNTIME_HOST_STOP_UNKNOWN', str(exc),
                       hosts=states, hosts_released=False, safe_to_resume=False)
    # Include earlier PIDs retired or replaced in this same runtime generation.
    known_exits = {s['exit']['worker_id'] for s in states if s.get('exit')}
    for path in (Path(row['root']) / 'host_exits').glob('*.json'):
        report = json.loads(path.read_text(encoding='utf-8'))
        if target and (report.get('host'), report.get('worker_id')) != tuple(target):
            continue
        if report.get('generation') == row['generation'] and report['worker_id'] not in known_exits:
            states.append({'host': report['host'], 'exit': report})
            known_exits.add(report['worker_id'])
    for record in missing_exits:
        if record['worker_id'] not in known_exits:
            states.append({'host': record['host'], 'exit': {'worker_id': record['worker_id'], 'pid': record['pid'],
                           'exit_code': None, 'report_path': None, 'status': 'ERROR',
                           'error': 'DCC disappeared without a shutdown receipt.'}})
    if target and not states:
        return _result(row, 'BLOCKED', 'RUNTIME_HOST_NOT_FOUND', 'The requested host identity does not belong to this runtime.',
                       hosts=[], hosts_released=False, safe_to_resume=True)
    failed = [s['exit'] for s in states if s.get('exit', {}).get('status') == 'ERROR']
    if failed:
        return _result(row, 'ERROR', 'RUNTIME_HOST_EXIT_FAILED',
                       f"DCC did not exit cleanly: {[(r['pid'], r['exit_code'], r['report_path']) for r in failed]}",
                       hosts=states, hosts_released=True, safe_to_resume=False)
    return _result(row, 'SUCCESS', hosts=states, hosts_released=True, safe_to_resume=False)
