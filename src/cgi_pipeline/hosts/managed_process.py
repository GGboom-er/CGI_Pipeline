"""Ownership, native shutdown and exit evidence for CGI-launched DCC processes."""
import json
import os
from pathlib import Path
import subprocess

import psutil

from cgi_pipeline.hosts.runtime import record_host_launch, record_host_process, record_failed_spawn


def crash_artifacts(folders):
    return sorted(str(f) for folder in folders for f in folder.rglob('*')
                  if f.is_file() and (f.name.lower().startswith('mayacrashlog') or
                      f.name.lower().endswith(('.dmp', '.mdmp', '.crash.txt', '.runtime-xml'))))


def clean_exit(code, *, requested, acknowledged, forced=False, fatal=False, crashes=()):
    return (type(code) is int and code == 0 and requested is True and acknowledged is True
            and not forced and not fatal and not crashes)


class ManagedProcess:
    def spawn(self, cmd, env, log_dir, *, launch=record_host_launch, publish=record_host_process):
        self.temp_dir = Path(env.get('TEMP') or self.runtime.root / 'temp') / self.worker_id
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        env['TEMP'] = env['TMP'] = str(self.temp_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        name = 'mayapy' if self.host == 'maya' else self.host
        self._stderr_log = (log_dir / f'{name}_{self.worker_id}.log').open('wb')
        try:
            launch(self.runtime, self.host, self.worker_id)
            flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            try:
                self.process = subprocess.Popen(cmd, env=env, stdout=self._stderr_log,
                                                stderr=subprocess.STDOUT, creationflags=flags)
            except OSError:
                record_failed_spawn(self.runtime, self.host, self.worker_id)
                raise
            publish(self.runtime, self.host, self.worker_id, self.process)
        except Exception:
            if self.process:
                try:
                    self._kill_process_tree()
                    self.process.wait(timeout=10)
                finally:
                    self._stderr_log.close()
            else:
                self._stderr_log.close()
            raise

    def request_shutdown(self, task_id):
        self.ipc.send({'api_id': '__DIE__', 'task_id': task_id})
        return False  # Adapter acknowledges by file after leaving its main loop.

    def crash_directories(self):
        return [self.temp_dir]

    def _cleanup_ipc_dirs(self):
        self.ipc.close()

    @property
    def shutdown_pending(self):
        return bool(getattr(self, '_shutdown_request', None)) and self.exit_report is None

    def shutdown(self, reason='release', *, allow_force=True):
        if self.exit_report is not None:
            return self.exit_report
        if not self.process:
            self._cleanup_ipc_dirs()
            return None
        task_id = 'shutdown-' + self.worker_id
        request = getattr(self, '_shutdown_request', None)
        requested = request is not None or self.process.poll() is None
        forced = reason.startswith(('IPC timeout:', 'batch IPC timeout:'))
        error = ''
        if self.process.poll() is None:
            try:
                if request is None:
                    request = self._shutdown_request = {'task_id': task_id, 'acknowledged': False}
                    request['acknowledged'] = self.request_shutdown(task_id)
                self.process.wait(timeout=60)
            except Exception as exc:
                error = f'Graceful {self.host} shutdown did not complete: {exc}'
                if self.process.poll() is None:
                    if not allow_force:
                        return {'status': 'NEEDS_ATTENTION', 'host': self.host, 'worker_id': self.worker_id,
                                'pid': self.process.pid, 'shutdown_task_id': task_id, 'requested': True,
                                'shutdown_ack': bool(request and request['acknowledged']), 'forced': False,
                                'error': error}
                    forced = True
                    self._kill_process_tree()
                    self.process.wait(timeout=10)
        acknowledged = bool(request and request['acknowledged'])
        if hasattr(self, '_stderr_log') and self._stderr_log:
            self._stderr_log.close()
        ack_path = self.result_dir / (task_id + '.json')
        try:
            ack = json.loads(ack_path.read_text()) if ack_path.is_file() else {}
        except (ValueError, OSError):
            ack = {}
        acknowledged = acknowledged or (isinstance(ack, dict) and ack.get('task_id') == task_id
                                        and ack.get('status') == 'SUCCESS')
        crash_files = crash_artifacts(self.crash_directories())
        stderr = Path(self._stderr_log.name)
        fatal = False
        normal_exit_marker = self.host != 'ue'
        with stderr.open('rb') as stream:
            for line in stream:
                line = line.lower()
                if any(token in line for token in (b'fatal error.', b'fatal error:', b'stack trace:',
                       b'access_violation', b'exception_access_violation', b'segmentation fault')):
                    fatal = True
                if b'logexit: exiting.' in line:
                    normal_exit_marker = True
        clean = clean_exit(self.process.returncode, requested=requested, forced=forced,
                           acknowledged=acknowledged and normal_exit_marker, fatal=fatal, crashes=crash_files)
        report = dict(host=self.host, worker_id=self.worker_id, pid=self.process.pid,
                      runtime_id=self.runtime.runtime_id, generation=self.runtime.generation,
                      reason=reason, requested=requested, shutdown_task_id=task_id,
                      shutdown_ack=acknowledged, forced=forced,
                      exit_code=self.process.returncode, crash_files=crash_files, fatal_stderr=fatal,
                      status='SUCCESS' if clean else 'ERROR', error=error,
                      stderr=str(stderr), temp_dir=str(self.temp_dir))
        if self.host == 'ue':
            report['native_exit_marker'] = normal_exit_marker
        if self.host == 'maya':
            report['uninitialized'] = acknowledged
        directory = self.runtime.root / 'host_exits'
        directory.mkdir(exist_ok=True)
        path = directory / (self.worker_id + '.json')
        report['report_path'] = str(path)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(report), encoding='utf-8')
        tmp.replace(path)
        self.exit_report = report
        self._cleanup_ipc_dirs()
        return report

    def _kill_process_tree(self):
        try:
            parent = psutil.Process(self.process.pid)
            for child in parent.children(recursive=True):
                child.kill()
            parent.kill()
        except psutil.NoSuchProcess:
            pass
