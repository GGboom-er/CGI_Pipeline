"""Pin the implementation loaded by each MCP/worker and attest the exact consuming process."""
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path

from cgi_pipeline.paths import DEPLOYMENT_ROOT, PACKAGE_ROOT, REPOSITORY_ROOT


@lru_cache(maxsize=2048)
def _file_hash(path, size, modified):
    return hashlib.sha256(path.read_bytes()).digest()


# These projections affect MCP responses only. Workers never import this module.
_RESPONSE_ONLY = frozenset({"server/receipt_view.py"})


def _implementation_version(*, execution_only=False):
    digest = hashlib.sha256()
    files = list(PACKAGE_ROOT.glob('*.py'))
    # A worker validates submissions against its own generated catalog.
    files.append(PACKAGE_ROOT / 'data' / 'capabilities.json')
    for directory in ('core', 'server', 'hosts', 'capabilities'):
        files.extend((PACKAGE_ROOT / directory).rglob('*.py'))
    for path in sorted(files):
        ref = path.relative_to(PACKAGE_ROOT).as_posix()
        if execution_only and ref in _RESPONSE_ONLY:
            continue
        stat = path.stat()
        digest.update(ref.encode() + b'\0')
        digest.update(_file_hash(path, stat.st_size, stat.st_mtime_ns))
    # The shared worker launches GUI Maya using its own release's startup script.
    startup = DEPLOYMENT_ROOT / 'deploy' / 'userSetup.py'
    stat = startup.stat()
    digest.update(b'deploy/userSetup.py\0' + _file_hash(startup, stat.st_size, stat.st_mtime_ns))
    if execution_only:
        digest.update(b'cgi-execution-v1\0')
        # Workflows and configuration are independently edited business inputs.
        for folder in (DEPLOYMENT_ROOT / 'config', DEPLOYMENT_ROOT / 'workflows',
                       DEPLOYMENT_ROOT / 'deploy', PACKAGE_ROOT / 'vendor', PACKAGE_ROOT / 'data'):
            for path in sorted(folder.rglob('*')):
                if path.is_file() and path.suffix not in {'.pyc', '.pyo'}:
                    stat = path.stat()
                    digest.update(path.relative_to(DEPLOYMENT_ROOT).as_posix().encode() + b'\0')
                    digest.update(_file_hash(path, stat.st_size, stat.st_mtime_ns))
    return digest.hexdigest()[:20]


def installed_version():
    return _implementation_version()


def installed_execution_version():
    return 'cgi-execution-v1:' + _implementation_version(execution_only=True)


# Protocol 2 prohibits a forced kill during a normal shutdown.
CONTROL_PROTOCOL = 2


# Captured during process bootstrap, never recomputed as that process's loaded version.
LOADED_VERSION = installed_version()
LOADED_EXECUTION_VERSION = installed_execution_version()


def require_local(loaded, role):
    required = installed_version()
    if loaded != required:
        from cgi_pipeline.core.runtime_pool import RuntimePoolError

        raise RuntimePoolError('RUNTIME_VERSION_MISMATCH',
            f'{role} loaded {loaded or "unknown"}, installed {required}. Reconnect or drain and restart {role}.')
    return required


def _record_path(pid):
    return REPOSITORY_ROOT / 'runtime' / 'worker_versions' / f'{pid}.json'


def publish_worker(sender, **kwargs):
    import psutil

    proc = psutil.Process()
    path = _record_path(proc.pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = dict(version=LOADED_VERSION, pid=proc.pid, created=proc.create_time(),
                  generation=os.getenv('CGI_RUNTIME_GENERATION', ''), node=sender.hostname,
                  control_protocol=CONTROL_PROTOCOL, execution_version=LOADED_EXECUTION_VERSION)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(record), encoding='utf-8')
    tmp.replace(path)


def worker_version(lease=None):
    import psutil

    from cgi_pipeline.core import service_manager
    if lease:
        identity = lease.get('worker') or {}
        pid = identity.get('pid')
    else:
        _, pid = service_manager.is_worker_alive('cgi')
        identity = {}
    result = dict(pid=pid, version=None)
    if not pid:
        return result
    try:
        record = json.loads(_record_path(pid).read_text(encoding='utf-8'))
        created = psutil.Process(pid).create_time()
        if (record['pid'] == pid and abs(record['created'] - created) < .001 and
                (not lease or (abs(identity['create_time'] - created) < .001 and
                 record['node'] == identity['node'])) and
                record['generation'] == (lease['generation'] if lease else '')):
            result['version'] = record['version']
            if isinstance(record.get('execution_version'), str):
                result['execution_version'] = record['execution_version']
            if type(record.get('control_protocol')) is int:
                result['control_protocol'] = record['control_protocol']
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        pass
    return result


def check_worker(required, lease=None, *, allow_execution_compatible=False):
    observed = worker_version(lease)
    matched = observed["version"] == required
    if allow_execution_compatible and (execution_version := observed.get("execution_version")):
        matched = (bool(observed["version"]) and execution_version == LOADED_EXECUTION_VERSION
                   and (matched or installed_execution_version() == LOADED_EXECUTION_VERSION))
    if not required or not matched:
        from cgi_pipeline.core.runtime_pool import RuntimePoolError

        raise RuntimePoolError('WORKER_VERSION_MISMATCH',
            f'Worker PID {observed["pid"]} loaded {observed["version"] or "unknown"}, required {required}. '
            'Drain and restart the owning worker before submitting work.')
    return observed


def execution_delivery_version(required, lease=None):
    # The worker still validates the exact target version on consumption.
    return check_worker(required, lease, allow_execution_compatible=True)["version"]


def compatible_clean_control_version(lease):
    observed = worker_version(lease)
    return observed['version'] if observed.get('control_protocol') == CONTROL_PROTOCOL else None


def check_delivery(payload):
    required = payload.get('runtime_version')
    if required != LOADED_VERSION:
        from cgi_pipeline.core.runtime_pool import RuntimePoolError

        raise RuntimePoolError('WORKER_VERSION_MISMATCH',
            f'Submission version {required or "unknown"}, worker loaded {LOADED_VERSION}. '
            'Reconnect the MCP frontend before submitting work.')
