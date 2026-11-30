import json
import os
import time
import threading
import uuid
from datetime import datetime
from filelock import Timeout
from cgi_pipeline.hosts.maya.worker import (MayaCommandPortWorker, ForegroundExecutionUnknown,
                                           ForegroundSubmissionFailed)
from cgi_pipeline.paths import REPOSITORY_ROOT
from cgi_pipeline.contracts import validate_batch_result
from cgi_pipeline.core import foreground_activity

PROJECT_ROOT = REPOSITORY_ROOT
AUDIT_DIR = PROJECT_ROOT / 'audit'
_WORKERS = {}
_WORKER_LOCKS = {}
_POOL_LOCK = threading.Lock()


def _get_worker(port: int):
    """按 Maya commandPort 复用 Worker 和 RPyC 连接，并串行化同端口请求。"""
    with _POOL_LOCK:
        worker = _WORKERS.get(port)
        if worker is None:
            worker = MayaCommandPortWorker(host='127.0.0.1', port=port)
            _WORKERS[port] = worker
            _WORKER_LOCKS[port] = threading.RLock()
        return worker, _WORKER_LOCKS[port]

def attach_maya_output(session, path):
    """Share the existing bridge lock without extending the session's business idle time."""
    port = session['port']
    worker, worker_lock = _get_worker(port)
    try:
        with foreground_activity.port_lock(port).acquire(timeout=0):
            if not worker_lock.acquire(blocking=False):
                return False
            try:
                return worker.attach_output_listener(path, session['session_id'], session['pid'])
            finally:
                worker_lock.release()
    except Timeout:
        return False


def _write_audit(task_id: str, status: str, api_id: str, detail: str = '',
                 foreground_port: int | None = None, *, metadata=None):
    """同步写入审计日志，模拟 Celery 任务的状态流转"""
    entry = {
        'task_id': task_id,
        'api_id': api_id,
        'status': status,
        'ts': time.time(),
        'detail': detail,
        'execution_mode': 'foreground',
        'foreground_port': foreground_port,
        **(metadata or {}),
    }
    try:
        diagnostics = json.loads(detail) if isinstance(detail, str) else detail
    except ValueError:
        diagnostics = None
    if isinstance(diagnostics, dict):
        for key in ('error', 'error_code', 'error_type', 'recovery_hint'):
            if key in diagnostics:
                entry[key] = diagnostics[key]
    date_str = datetime.now().strftime('%Y-%m-%d')
    date_dir = AUDIT_DIR / date_str
    date_dir.mkdir(parents=True, exist_ok=True)
    audit_path = date_dir / f'{task_id}.json'

    with open(audit_path, 'a', encoding='utf-8') as f:
        f.write(json.dumps(entry, ensure_ascii=False) + '\n')

from cgi_pipeline.server.ports import maya_scan_ports, discover_maya_ports


def _auto_discover_maya_port() -> int:
    """仅在唯一 Maya commandPort 存活时自动选择端口。"""
    active_ports = discover_maya_ports()
    if len(active_ports) == 1:
        return active_ports[0]
    return None


def _audit_warning(result, error):
    """Retain an observed business outcome when its terminal audit cannot persist."""
    result = dict(result)
    notice = ('Terminal audit storage failed; retain this task_id and returned outcome. '
              'Task recovery may be incomplete; inspect the host/outputs and do not replay or resubmit.')
    previous = result.get('audit_error')
    diagnostic = str(error) if not previous or previous == str(error) else previous + '; subsequent audit: ' + str(error)
    result.update(audit_error=diagnostic, audit_persisted=False, audit_warning=notice)
    detail = result.get('detail')
    hint = result.get('recovery_hint') or (detail.get('recovery_hint', '') if isinstance(detail, dict) else '')
    result['recovery_hint'] = hint if notice in hint else (hint + ' ' + notice).strip()
    return result


def _terminal_audit(result, task_id, api_id, port):
    try:
        _write_audit(task_id, result['status'], api_id,
                     json.dumps(result.get('detail', result), ensure_ascii=False, default=str), port)
    except Exception as error:
        return _audit_warning(result, error)
    return result


def _started_audit(task_id, api_id, port):
    try:
        _write_audit(task_id, 'STARTED', api_id, 'Foreground execution initiated', port)
    except Exception as error:
        return {'task_id': task_id, 'api_id': api_id, 'status': 'SUBMIT_FAILED',
                'error_code': 'FOREGROUND_AUDIT_UNAVAILABLE', 'error': str(error),
                'recovery_hint': 'Repair audit storage before submitting; no host request was dispatched.',
                'execution_mode': 'foreground', 'foreground_port': port}
    return None

def submit_foreground_task(payload: dict, sync: bool = False, *, maintenance=False) -> dict:
    """通过 TCP Socket 将任务直接发送给 Maya commandPort。

    sync=False（默认）：fire-and-forget，调用方用 query_task 轮询拿结果（保持原有异步行为）。
    sync=True：端到端同步等 RPyC 返回，并把 receipt 直接塞进响应的 'detail' 字段，
               免去额外一次 query_task 往返。专用于 exec_code 交互式提速，亚秒级响应。
    """
    task_id = payload.get('task_id')
    api_id = payload.get('api_id', 'unknown')
    context = payload.get('api_context', {})

    port = context.get('foreground_port')
    if not port:
        active_ports = discover_maya_ports()
        if not active_ports:
            ports = maya_scan_ports()
            err_msg = f"无感连接失败：未能在已登记的 {ports} 端口中发现活跃 Maya，请确保 Maya 已开启并执行了 userSetup.py"
            _write_audit(task_id, 'ERROR', api_id, err_msg)
            return {
                'task_id': task_id,
                'status': 'SUBMIT_FAILED',
                'error': err_msg
            }
        if len(active_ports) > 1:
            err_msg = "发现多个 Maya commandPort 会话，foreground 模式必须显式传 foreground_port，避免误连。"
            _write_audit(task_id, 'ERROR', api_id, err_msg)
            return {
                'task_id': task_id,
                'status': 'NEEDS_ATTENTION',
                'error': err_msg,
                'active_ports': active_ports,
                'recovery_hint': '请在执行上下文中传入 foreground_port，例如 foreground_port=7009。',
            }
        port = active_ports[0]
    port = int(port)

    failure = _started_audit(task_id, api_id, port)
    if failure:
        return failure

    try:
        worker, worker_lock = _get_worker(port)
        with foreground_activity.dispatch(port, maintenance), worker_lock:
            worker.start()  # 检查端口存活 + bootstrap RPyC
            try:
                result = worker.run_api(payload)

                # worker.run_api 返回 API receipt 本身；对齐 celery PipelineWorker 的
                # {status, detail=json.dumps(receipt)} 外壳写入 audit，query_task 才能读到 outputs/items。
                if isinstance(result, dict) and 'api_id' in result and 'status' in result:
                    status = result.get('status', 'ERROR')
                    detail = json.dumps(result, ensure_ascii=False, default=str)
                    receipt = result
                else:
                    status = result.get('status', 'ERROR') if isinstance(result, dict) else 'ERROR'
                    detail = result.get('detail', '') if isinstance(result, dict) else str(result)
                    receipt = result if isinstance(result, dict) else None

            except ForegroundExecutionUnknown as exc:
                receipt = {**exc.result, 'task_id': task_id}
            except Exception as e:
                receipt = ForegroundExecutionUnknown(task_id, api_id, e, port).result
    except Exception as e:
        err_msg = str(e)
        receipt = {
            'task_id': task_id,
            'status': 'SUBMIT_FAILED',
            'error': err_msg,
            'recovery_hint': f'请确保 Maya 中已执行 cmds.commandPort(name="127.0.0.1:{port}", sourceType="python", echoOutput=False)'
        }

    outcome = {
            'task_id': task_id,
            'status': receipt.get('status', 'ERROR') if isinstance(receipt, dict) else 'ERROR',
            'api_id': api_id,
            'detail': receipt,
            'execution_mode': 'foreground',
            'foreground_port': port,
            'sync': True,
        }
    outcome = _terminal_audit(outcome, task_id, api_id, port)
    # A terminal audit failure cannot be hidden behind a SUBMITTED response:
    # the synchronous outcome may now be the caller's only durable evidence.
    if sync or outcome.get('audit_error') or outcome['status'] == 'SUBMIT_FAILED':
        return outcome

    # ── 异步模式：保持原语义返回 SUBMITTED ──
    return {
        'task_id': task_id,
        'status': 'SUBMITTED',
        'api_id': api_id,
        'message': f'任务已通过前台模式派发到 Maya 端口 {port} 并执行完毕',
        'execution_mode': 'foreground',
        'foreground_port': port,
    }


def submit_foreground_batch_task(payload: dict) -> dict:
    """Run a literal Maya batch through the persistent foreground worker."""
    task_id = payload.get('task_id', f"batch-{uuid.uuid4()}")
    calls = payload.get('api_chain') or []
    batch_context = dict(payload.get('api_context') or {})
    port = int(batch_context.get('foreground_port') or 0)
    if not port:
        return {'task_id': task_id, 'status': 'ERROR', 'error_code': 'FOREGROUND_PORT_REQUIRED',
                'error': 'foreground batch 必须指定 foreground_port。'}
    failure = _started_audit(task_id, '__BATCH__', port)
    if failure:
        return failure
    dispatched = False
    try:
        worker, worker_lock = _get_worker(port)
        batch_context.update({
            'task_id': task_id,
            'execution_mode': 'foreground',
            'foreground_port': port,
            'project': payload.get('project', batch_context.get('project', 'default')),
            'asset_name': payload.get('asset_name', batch_context.get('asset_name', 'untitled')),
            'source_path': payload.get('source_path', batch_context.get('source_path', '')),
        })
        with foreground_activity.dispatch(port), worker_lock:
            worker.start()
            dispatched = True
            detail = worker.run_batch([
                {'task_id': f'{task_id}_s{i}', 'api_id': step.get('api_id', ''),
                 'api_params': step.get('parameters', {}),
                 'project': payload.get('project', 'default'),
                 'asset_name': payload.get('asset_name', 'untitled'),
                 'source_path': payload.get('source_path', ''),
                 'api_context': dict(batch_context)}
                for i, step in enumerate(calls)
            ], atomic=bool(payload.get('atomic', True)))
        validate_batch_result(detail, len(calls), bool(payload.get('atomic', True)))
        detail = dict(detail, execution_mode='foreground', foreground_port=port)
        status = detail['status']
        result = {'task_id': task_id, 'status': status, 'api_id': '__BATCH__', 'detail': detail,
                'execution_mode': 'foreground', 'foreground_port': port, 'sync': True}
    except ForegroundExecutionUnknown as exc:
        receipt = {**exc.result, 'task_id': task_id}
        result = {**receipt, 'detail': receipt, 'sync': True}
    except Exception as exc:
        if dispatched and not isinstance(exc, ForegroundSubmissionFailed):
            receipt = ForegroundExecutionUnknown(task_id, '__BATCH__', exc, port).result
            result = {**receipt, 'detail': receipt, 'sync': True}
        else:
            result = {'task_id': task_id, 'status': 'SUBMIT_FAILED', 'api_id': '__BATCH__', 'detail': str(exc),
                'execution_mode': 'foreground', 'foreground_port': port, 'sync': True}
    return _terminal_audit(result, task_id, '__BATCH__', port)
