"""Task journal I/O and status, shared by DCC bridges, workers and readers."""

import json
import os
from pathlib import Path
import time

from cgi_pipeline.core.task_status import TERMINAL_STATUSES


def _valid_task_id(task_id):
    return bool(task_id) and all(
        c in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in task_id)


def _audit_roots(root, *, include_archives=True):
    yield root
    if include_archives and root.name == 'audit':
        from cgi_pipeline.core import storage_routes
        archives = dict.fromkeys(storage_routes.local_path(path)
                                 for path in storage_routes.load(root.parent).get('audit_roots', []))
        yield from (archive for archive in archives if archive != root)


def _audit_candidates(root):
    """Use newest dated entries before flat entries within this root."""
    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        return [], []
    # Most entries are flat audit files. Do not stat each as a possible directory.
    dated = sorted((path for path in entries if len(path.name) == 10 and path.is_dir()), reverse=True)
    return dated, entries


def find_audit_file(task_id, root, *, include_archives=True):
    root = Path(root)
    if not _valid_task_id(task_id):
        return None
    filename = f'{task_id}.json'
    for audit_root in _audit_roots(root, include_archives=include_archives):
        dated, _ = _audit_candidates(audit_root)
        for directory in dated:
            candidate = directory / filename
            if candidate.is_file():
                return candidate
        flat = audit_root / filename
        if flat.is_file():
            return flat
    return None


def find_audit_files(root):
    """Return each task once, taking the active root before registered archives."""
    files = {}

    def collect(entries):
        for path in entries:
            if path.suffix == '.json' and _valid_task_id(path.stem):
                files.setdefault(path.stem, path)

    for audit_root in _audit_roots(Path(root)):
        dated, flat_entries = _audit_candidates(audit_root)
        for directory in dated:
            try:
                collect(directory.iterdir())
            except FileNotFoundError:
                continue  # Another process may have moved a dated directory.
        collect(flat_entries)
    return files


def read_entries(path):
    if not path or not Path(path).exists():
        return []
    entries = []
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # A concurrent append may not have finished its line yet.
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def task_state(entries):
    """Completion beats a racing request; progress cannot erase a request.

    New executors delimit an attempt with TASK_RUNNING and a scope=task result.
    Legacy records retain their existing terminal interpretation.
    """
    start = next((i for i in range(len(entries) - 1, -1, -1)
                  if entries[i].get('status') == 'TASK_RUNNING'), 0)
    attempt = entries[start:]
    modern = bool(attempt and attempt[0].get('status') == 'TASK_RUNNING')
    # A host's validated save receipt outlives its reply connection. Frontend
    # transport errors appended later do not overwrite the observed business outcome.
    for entry in reversed(attempt):
        if (entry.get('evidence_kind') == 'foreground_api_commit' and entry.get('scope') == 'task'
                and entry.get('status') in TERMINAL_STATUSES and entry.get('dispatched') is True):
            return {**entry, 'terminal': True}
    terminal_candidates = reversed(attempt) if modern else [next(
        (entry for entry in reversed(attempt) if entry.get('status') != 'CANCEL_REQUESTED'), {})]
    for entry in terminal_candidates:
        if entry.get('status') in TERMINAL_STATUSES and (
            entry.get('scope') == 'task' or (not modern and entry.get('scope') != 'segment')
        ):
            return {**entry, 'terminal': True}
    pending_start = next((i + 1 for i in range(start - 1, -1, -1)
                          if entries[i].get('scope') == 'task'
                          and entries[i].get('status') in TERMINAL_STATUSES), 0)
    for entry in reversed(entries[pending_start:]):
        if entry.get('status') == 'CANCEL_REQUESTED':
            return {**entry, 'terminal': False}
    latest = (next((entry for entry in reversed(attempt) if entry.get('scope') != 'dispatch'), attempt[-1])
              if modern else attempt[-1] if attempt else {'status': 'UNKNOWN'})
    if modern and latest.get('status') in TERMINAL_STATUSES:
        latest = {**latest, 'status': 'RUNNING'}
    return {**latest, 'terminal': False}


def append_submission(audit_dir: Path, task_id: str, api_id: str, queue: str, status: str = 'SUBMITTED', detail: str = '', metadata: dict | None = None, *, durable: bool = False) -> Path:
    """记录提交阶段，避免排队任务或提交中断伪装成 NOT_FOUND。"""
    audit_dir.mkdir(parents=True, exist_ok=True)
    audit_path = find_audit_file(task_id, audit_dir, include_archives=False)
    if audit_path is None:
        directory = audit_dir / time.strftime('%Y-%m-%d') if queue == 'foreground' else audit_dir
        directory.mkdir(parents=True, exist_ok=True)
        audit_path = directory / f'{task_id}.json'
    entry = {
        'task_id': task_id,
        'api_id': api_id,
        'status': status,
        'ts': time.time(),
        'detail': detail or (f'任务已结束: {status}' if status in TERMINAL_STATUSES
                             else f'任务已提交至 {queue}，等待 Worker 开始执行'),
        'queue': queue,
        **(metadata or {}),
    }
    if status == 'DISPATCHING':
        import psutil
        try:
            process = psutil.Process()
            entry['dispatch_owner'] = {'pid': process.pid, 'create_time': process.create_time()}
        except psutil.Error:
            pass
    with audit_path.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
        if durable:
            handle.flush()
            os.fsync(handle.fileno())
    return audit_path
