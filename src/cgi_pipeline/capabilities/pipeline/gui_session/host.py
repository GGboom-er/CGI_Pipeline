"""Hold a separate desktop until its explicitly owned Maya exits."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import time

import psutil
import pywintypes
import win32con
import win32event
import win32process
import win32service

from cgi_pipeline.core import workspace
from cgi_pipeline.hosts.runtime import dcc_environment
from cgi_pipeline.paths import DEPLOYMENT_ROOT, REPOSITORY_ROOT, SOURCE_ROOT


def main(directory, packages, version):
    directory = Path(directory).resolve()
    root = REPOSITORY_ROOT.resolve()
    if not any(directory.is_relative_to((root / name).resolve()) for name in ('projects', 'runs')):
        raise ValueError('Session must belong to a managed workspace')
    state = directory / 'session.json'
    record = workspace._read(state)
    if record.get('session_id') != directory.name or record.get('state') != 'STARTING':
        raise ValueError('Session launch identity is invalid')
    own = psutil.Process()
    record['helper'] = {'pid': own.pid, 'started_at': own.create_time()}
    record['desktop'] = 'CGI_MAYA_' + record['session_id']
    record['profile'] = str(directory / 'profile')
    workspace._write(state, record)
    process = desktop = None
    launch_attempted = False
    try:
        profile = directory / 'profile'
        spec = importlib.util.spec_from_file_location('gui_isolated_security', DEPLOYMENT_ROOT / 'deploy/maya/isolated_security.py')
        security = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(security)
        security.prepare(profile, packages, version)
        attrs = pywintypes.SECURITY_ATTRIBUTES()
        attrs.bInheritHandle = False
        desktop = win32service.CreateDesktop(record['desktop'], 0, win32con.MAXIMUM_ALLOWED, attrs)
        startup = win32process.STARTUPINFO()
        startup.lpDesktop = 'WinSta0\\' + record['desktop']
        env = dcc_environment()
        temp_dir = directory / 'maya_temp'
        temp_dir.mkdir()
        env['TEMP'] = env['TMP'] = str(temp_dir)
        env['MAYA_APP_DIR'] = str(profile)
        env['NOTES_MAYA_STARTUP_PACKAGES'] = json.dumps(packages)
        env['MAYA_SAFEMODE_LOG_DIR'] = str(profile)
        env['MAYA_SCRIPT_PATH'] = str(DEPLOYMENT_ROOT / 'deploy')
        env['PYTHONPATH'] = os.pathsep.join([str(DEPLOYMENT_ROOT / 'deploy'), str(SOURCE_ROOT)])
        maya = Path(os.getenv('MAYA_BIN_DIR', r'C:\Program Files\Autodesk\Maya2025\bin')) / 'maya.exe'
        if not maya.is_file():
            raise FileNotFoundError(str(maya))
        launch_attempted = True
        process, thread, pid, _ = win32process.CreateProcess(
            str(maya), '"' + str(maya) + '" -nosplash -noAutoloadPlugins', None, None,
            False, 0, env, str(directory), startup)
        thread.Close()
        record.update(state='RUNNING', maya={'pid': pid, 'started_at': psutil.Process(pid).create_time()},
                      started_at=time.time())
        workspace._write(state, record)
        if win32event.WaitForSingleObject(process, win32event.INFINITE) != win32event.WAIT_OBJECT_0:
            raise RuntimeError('Maya process exit was not confirmed')
        record.update(state='EXITED', exit_code=win32process.GetExitCodeProcess(process), ended_at=time.time())
        workspace._write(state, record)
    except Exception as exc:
        # Once a process was created, failure to observe its exit is not a safe retry.
        record.update(state='UNKNOWN' if launch_attempted else 'ERROR', error=repr(exc), ended_at=time.time())
        workspace._write(state, record)
        raise
    finally:
        if process is not None:
            process.Close()
        if desktop is not None:
            desktop.CloseDesktop()


if __name__ == '__main__':
    main(sys.argv[1], json.loads(sys.argv[2]), sys.argv[3])
