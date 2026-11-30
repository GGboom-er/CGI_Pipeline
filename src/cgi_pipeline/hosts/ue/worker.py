"""A CGI-owned Unreal Editor using the existing project bridge."""
from pathlib import Path
import hashlib
import json
import os
import re
import time
import uuid

from filelock import FileLock
from cgi_pipeline.paths import REPOSITORY_ROOT
from cgi_pipeline.hosts.runtime import dcc_environment, host_runtime
from cgi_pipeline.hosts.managed_process import ManagedProcess
from cgi_pipeline.hosts.ue import foreground_client as bridge
from cgi_pipeline.core.path_guard import is_protected_path


class UnrealWorker(ManagedProcess):
    host = 'ue'

    def __init__(self, project):
        self.project = Path(project or '').resolve()
        if (not self.project.is_file() or self.project.suffix.lower() != '.uproject'
                or is_protected_path(str(self.project))):
            raise ValueError('Specify a writable working copy of an Unreal .uproject')
        self.runtime = host_runtime(REPOSITORY_ROOT)
        if not self.runtime.enabled:
            raise ValueError('Owned Unreal Editors require an isolated runtime')
        self.worker_id = uuid.uuid4().hex
        self.process = self.exit_report = self.port = None
        self.result_dir = self.runtime.root / 'host_exits'
        self.crash_dir = self.project.parent / 'Saved' / 'Crashes'
        self.old_crashes = set(self.crash_dir.glob('*'))

    def start(self):
        family = json.loads(self.project.read_text(encoding='utf-8-sig')).get('EngineAssociation', '')
        configured = os.environ.get('UE_EDITOR_PATH')
        if not configured and not re.fullmatch(r'\d+\.\d+', family):
            raise ValueError('Set UE_EDITOR_PATH for a custom Unreal build')
        exe = Path(configured) if configured else (Path(os.environ.get('ProgramFiles', r'C:\Program Files')) /
                'Epic Games' / ('UE_' + family) / 'Engine/Binaries/Win64/UnrealEditor-Cmd.exe')
        if not exe.is_file():
            raise FileNotFoundError(str(exe))
        locks = REPOSITORY_ROOT / 'runtime' / 'ue_projects'
        locks.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(os.path.normcase(str(self.project)).encode()).hexdigest()
        lock = FileLock(str(locks / (key + '.lock')), timeout=0)
        with lock:
            if any(Path(r['project_path']).resolve() == self.project for r in bridge._running_unreal_processes()):
                raise ValueError('This project already has an editor; select its existing bridge or another copy')
            env = dcc_environment()
            env['TEMP'] = str(self.runtime.root / 'temp' / 'ue')
            self.spawn([str(exe), str(self.project), '-unattended', '-nosplash', '-RenderOffscreen',
                        '-nullrhi', '-nosound', '-stdout', '-FullStdOutLogOutput', '-UTF8Output'],
                       env, self.runtime.root / 'logs')
            deadline = time.monotonic() + 120
            try:
                while self.process.poll() is None and time.monotonic() < deadline:
                    port = bridge._read_bridge_port(self.project, self.process.pid)
                    if port:
                        try:
                            bridge.probe_bridge(port, timeout=2)
                        except bridge.UEBridgeError:
                            pass
                        else:
                            self.port = port
                            return
                    time.sleep(.4)
                raise RuntimeError('Unreal Editor did not publish a ready, PID-matched UE_MCP_Bridge')
            except Exception:
                report = self.shutdown(reason='UE startup failed')
                raise RuntimeError(f'UE startup failed: {report["report_path"]}')

    def python(self, code):
        if self.process.poll() is not None or self.port is None or bridge._read_bridge_port(self.project, self.process.pid) != self.port:
            raise RuntimeError('Owned Unreal Editor bridge identity is unavailable')
        reply = bridge.execute_python(self.port, code, 'CGI runtime control', timeout=8)
        if reply['status'] != 'SUCCESS':
            raise RuntimeError(reply.get('error') or 'Unreal Editor bridge failed')
        return reply['result']

    def dirty_state(self):
        dirty = self.python('import unreal\nutils = unreal.EditorLoadingAndSavingUtils\n'
                            'result = bool(utils.get_dirty_map_packages() or utils.get_dirty_content_packages())')
        if type(dirty) is not bool:
            raise ValueError('Unreal Editor did not confirm its dirty state')
        return dict(host='ue', dirty=dirty, scene=str(self.project))

    def request_shutdown(self, task_id):
        # The tick runs after the bridge reply. The engine then executes its native exit path.
        code = ("import unreal, os\n"
                "def quit_on_tick(delta):\n"
                "    unreal.unregister_slate_post_tick_callback(handle)\n"
                "    unreal.SystemLibrary.quit_editor()\n"
                "handle = unreal.register_slate_post_tick_callback(quit_on_tick)\n"
                "result = os.getpid()")
        if self.python(code) != self.process.pid:
            raise RuntimeError('Unreal quit acknowledgement did not match owned PID')
        return True

    def crash_directories(self):
        return [self.temp_dir, *(set(self.crash_dir.glob('*')) - self.old_crashes)]

    def _cleanup_ipc_dirs(self):
        pass  # The bridge owns its project lockfile.

    def get_memory_gb(self):
        import psutil
        return psutil.Process(self.process.pid).memory_info().rss / 1024**3
