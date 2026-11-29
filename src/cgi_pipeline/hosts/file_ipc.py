"""Host-safe atomic file transport for background Maya and Blender workers."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Callable

from cgi_pipeline.paths import REPOSITORY_ROOT, ipc_root


def _segment(value: str, name: str) -> str:
    if (not isinstance(value, str) or not value or value in ('.', '..')
            or any(token in value for token in '/\\:\0')):
        raise ValueError(f'IPC {name} must be a single path segment')
    return value


class FileIpcTransport:
    """Own one worker's files; process lifecycle and business decoding stay outside."""

    def __init__(self, worker_id: str, project_root: str | Path = REPOSITORY_ROOT, *,
                 clean_stale: bool = False):
        self.worker_id = _segment(worker_id, 'worker_id')
        self.root = ipc_root(project_root).resolve()
        self._command_dir = self.root / 'cmd' / self.worker_id
        self._result_dir = self.root / 'result' / self.worker_id
        self.cmd_file = self._command_dir / 'pending.json'
        self.result_dir = self._result_dir
        for directory in self._owned_directories():
            directory.mkdir(parents=True, exist_ok=True)
        if clean_stale:
            self.cmd_file.unlink(missing_ok=True)
            for path in self.result_dir.glob('*.json'):
                path.unlink(missing_ok=True)

    def _owned_directories(self) -> tuple[Path, Path]:
        for directory in (self._command_dir, self._result_dir):
            resolved = directory.resolve()
            if resolved != directory or not resolved.is_relative_to(directory.parent):
                raise ValueError(f'IPC directory escapes worker ownership: {directory}')
        return self._command_dir, self._result_dir

    @staticmethod
    def _publish(path: Path, payload: dict) -> None:
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(payload))
        os.replace(temporary, path)

    def send(self, payload: dict) -> None:
        if 'task_id' in payload:
            _segment(payload['task_id'], 'task_id')
        self._publish(self.cmd_file, payload)

    def claim(self) -> dict | None:
        if not self.cmd_file.exists():
            return None
        processing = self.cmd_file.with_name('processing.json')
        try:
            os.replace(self.cmd_file, processing)
        except OSError:
            time.sleep(0.01)
            return None
        raw = processing.read_text()
        processing.unlink()
        return json.loads(raw)

    def publish_result(self, task_id: str, status: str, detail='') -> None:
        task_id = _segment(task_id, 'task_id')
        self._publish(self.result_dir / f'{task_id}.json',
                      {'task_id': task_id, 'status': status, 'detail': detail})

    @staticmethod
    def _take_result(path: Path, task_id: str) -> dict | None:
        if not path.is_file():
            return None
        result = json.loads(path.read_text())
        path.unlink()
        if (not isinstance(result, dict) or result.get('task_id') != task_id
                or not isinstance(result.get('status'), str) or not result['status'].strip()
                or 'detail' not in result):
            raise ValueError(f'IPC result must contain matching task_id={task_id}, status and detail')
        return result

    def exchange(self, payload: dict, *, timeout: float | None = 0,
                 check_process: Callable[[], dict | None] | None = None,
                 retain_write_evidence: bool = False) -> dict:
        task_id = _segment(payload['task_id'], 'task_id')
        result_file = self.result_dir / f'{task_id}.json'
        self.send(payload)
        if retain_write_evidence:
            try:
                return self._wait(result_file, task_id, timeout, check_process, retain_write_evidence=True)
            except TimeoutError as exc:
                raise WriteReplyUnavailable('DCC_WRITE_REPLY_TIMEOUT', str(exc)) from exc
            except (OSError, ValueError) as exc:
                raise WriteReplyUnavailable('DCC_WRITE_REPLY_INVALID', str(exc)) from exc
        return self._wait(result_file, task_id, timeout, check_process)

    def _wait(self, result_file, task_id, timeout, check_process, *, retain_write_evidence=False):
        deadline = time.time() + timeout if timeout and timeout > 0 else None
        while deadline is None or time.time() < deadline:
            if check_process is not None:
                stopped = check_process()
                if stopped is not None:
                    if retain_write_evidence:
                        return self._take_result(result_file, task_id) or stopped
                    return stopped
            result = self._take_result(result_file, task_id)
            if result is not None:
                return result
            time.sleep(0.5)
        raise TimeoutError(f'Task {task_id} IPC timeout after {timeout}s')

    def close(self) -> None:
        for directory in self._owned_directories():
            if directory.exists():
                shutil.rmtree(directory)


class WriteReplyUnavailable(RuntimeError):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code


def write_reply_unknown(task_id, reason, code='DCC_WRITE_HOST_EXITED'):
    return {'task_id': task_id, 'status': 'NEEDS_ATTENTION', 'error_code': code,
            'dispatched': None, 'host_command_published': True, 'error': reason, 'detail': reason}


def exchange_scene_save(worker, payload, timeout):
    """Separate local admission, reply acquisition and host cleanup for a save."""
    task_id = payload['task_id']
    process = worker.process
    if process is None or worker.exit_report or process.poll() is not None:
        reason = '原 DCC 进程在发表保存命令前已不可用。'
        return {'task_id': task_id, 'status': 'BLOCKED', 'error_code': 'DCC_WRITE_NOT_DISPATCHED',
                'dispatched': False, 'error': reason, 'detail': reason}

    def observe_process():
        code = process.poll()
        if code is not None:
            return write_reply_unknown(task_id, f'保存命令已发表，DCC 进程退出（{code}），未取得业务回执。')
        return None

    try:
        result = worker.ipc.exchange(payload, timeout=timeout, check_process=observe_process, retain_write_evidence=True)
    except WriteReplyUnavailable as exc:
        if exc.code == 'DCC_WRITE_REPLY_TIMEOUT':
            worker._kill_process_tree()
        result = write_reply_unknown(task_id, str(exc), exc.code)
    except (OSError, ValueError) as exc:
        return {'task_id': task_id, 'status': 'BLOCKED', 'error_code': 'DCC_WRITE_NOT_DISPATCHED',
                'dispatched': False, 'error': str(exc), 'detail': str(exc)}

    if process.poll() is not None or result.get('error_code') == 'DCC_WRITE_REPLY_TIMEOUT':
        worker.shutdown(reason=f'IPC save owner stopped: {task_id}')
    return result
