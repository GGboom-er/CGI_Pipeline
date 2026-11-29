# cgi_pipeline/server/internals.py
# ── 内部工具函数 ──
# 从 server.py 拆分：Celery 提交、审计读取、Worker 管理等内部逻辑

import os
import sys
import json
import uuid
import time
import subprocess
from pathlib import Path
try:
    import psutil
    _HAS_PSUTIL = True
except ImportError:
    _HAS_PSUTIL = False
from dotenv import load_dotenv
from cgi_pipeline.paths import REPOSITORY_ROOT

load_dotenv(REPOSITORY_ROOT / '.env')

PROJECT_ROOT = REPOSITORY_ROOT
AUDIT_DIR = PROJECT_ROOT / 'audit'

from cgi_pipeline.core.audit_journal import append_submission
from cgi_pipeline.core.capability_registry import get_executor, resolve_api_id
from cgi_pipeline.core.manifest import get_executor_queue
from cgi_pipeline.core.task_status import TERMINAL_STATUSES, business_status
from cgi_pipeline.catalog import snapshot
from cgi_pipeline.contracts import ApiContractError, validate_params
from cgi_pipeline.core.workspace import WorkspaceError, start_operation, finish_operation, workspace_result
from cgi_pipeline.core.runtime_pool import RuntimePoolError
from cgi_pipeline.server.runtime_dispatch import prepare_dispatch, send_task, dispatch_error, execute_control
from cgi_pipeline.server.http_lifecycle import lifecycle

from cgi_pipeline.server import task_results
from cgi_pipeline.server.task_results import _attach_api_receipts, _manifest_for_artifact, render_step_checklist


def _is_pid_alive(pid: int) -> bool:
    """进程存活检测"""
    if _HAS_PSUTIL:
        return psutil.pid_exists(pid)
    else:
        try:
            import os
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def _ensure_worker(executor: str) -> tuple[bool, str]:
    """Keep submission fast; full Celery health checks run outside the hot path."""
    from cgi_pipeline.core.service_manager import ensure_worker_available
    return ensure_worker_available(executor)


def _append_submission_audit(task_id: str, api_id: str, queue: str, status: str = 'SUBMITTED',
                             detail: str = '', metadata: dict | None = None, *, durable: bool = False) -> Path:
    return append_submission(AUDIT_DIR, task_id, api_id, queue, status, detail, metadata, durable=durable)


def _send_to_queue(app, name, payload, queue):
    send_task(app, name, payload, queue)
    try:
        _append_submission_audit(payload['task_id'], payload.get('api_id') or payload.get('workflow_id') or 'chain',
                                 queue, 'DISPATCHED', '队列已接受原作业。',
                                 metadata={'scope': 'dispatch', 'dispatched': True}, durable=True)
    except OSError:
        pass  # A broker ACK is real even if its redundant frontend audit could not be appended.


def _bind_workspace(payload: dict, kind: str, *, foreground: bool = False) -> dict | None:
    try:
        if payload.get('scene_action', 'continue') not in ('continue', 'open'):
            raise WorkspaceError('WORKSPACE_SCENE_ACTION_INVALID', 'scene_action must be continue or open.')
        if foreground and payload.get('scene_action') == 'open':
            raise WorkspaceError('WORKSPACE_FOREGROUND_OPEN_UNSUPPORTED', 'Foreground calls operate on the selected live scene; scene_action=open is background-only.')
        metadata = start_operation(payload, kind, foreground=foreground)
        if metadata:
            _append_submission_audit(payload['task_id'], payload.get('api_id', kind), 'foreground' if foreground else '',
                                     'WORKSPACE' if metadata.get('workspace_report_path') else 'TASK_LINK',
                                     json.dumps({**metadata, **_operation_title(payload)}, ensure_ascii=False))
            payload.setdefault('api_context', {}).update(metadata)
    except (WorkspaceError, OSError, ValueError) as exc:
        return {'task_id': payload['task_id'], 'status': 'ERROR',
                'error_code': getattr(exc, 'code', 'WORKSPACE_STATE_INVALID'), 'error': str(exc)}
    return None


def _operation_title(payload):
    return {'operation_title': payload['operation_title']} if payload.get('operation_title') else {}


def _workspace_submission(function):
    from functools import wraps
    @wraps(function)
    def wrapped(*args, **kwargs):
        payload = kwargs.get('payload') or args[-1]
        try:
            from cgi_pipeline.server.runtime_dispatch import MCP_VERSION, runtime_version
            if payload.get('api_id') != 'pipeline.runtime.status':
                runtime_version.require_local(MCP_VERSION, 'MCP')
            result = function(*args, **kwargs)
        except RuntimePoolError as exc:
            result = dispatch_error(payload, exc)
        metadata = workspace_result(payload)
        if metadata.get('workspace_report_path') and result.get('status') != 'SUBMITTED' and not result.get('workspace_report_path'):
            from cgi_pipeline.core import task_report_writer as writer
            if not Path(payload['report_path']).exists():
                writer.init_report(payload['report_path'], payload)
                writer.finalize_report(payload['report_path'], payload, result.get('status', 'ERROR'), error=result.get('error', ''))
            finish_operation(payload, result.get('status', 'ERROR'))
            _append_submission_audit(payload['task_id'], payload.get('api_id', payload.get('workflow_id', 'chain')), '',
                                     result.get('status', 'ERROR'), json.dumps({**metadata, **result}, ensure_ascii=False, default=str))
        return {**metadata, **_operation_title(payload), **result}
    return wrapped


def _run_foreground_workspace(function, payload: dict, **kwargs):
    """Keep foreground scene behavior while retaining an explicit workspace report."""
    target = (payload.get('api_context') or {}).get('session_ref')
    if target:
        original = function
        def function(payload, **options):
            from cgi_pipeline.server.session_targets import resolve
            try:
                live = resolve(target['session_id'], target['host'])
                if live.get('port') != target.get('port') or live['pid'] != target['pid']:
                    raise ApiContractError('Selected foreground process changed')
            except (ApiContractError, OSError) as exc:
                return {'task_id': payload['task_id'], 'status': 'BLOCKED',
                        'error_code': 'SESSION_UNAVAILABLE', 'error': str(exc)}
            return original(payload, **options)
    metadata = workspace_result(payload)
    if not metadata.get('workspace_report_path'):
        try:
            result = function(payload, **kwargs)
            result = _normalize_execution_result(result)
        except Exception as exc:
            result = {'task_id': payload['task_id'], 'status': 'ERROR', 'error': str(exc)}
        result = _append_foreground_outcome(result, payload, metadata)
        return {**metadata, **result}
    metadata['scene_session'] = {'status': 'FOREGROUND', 'staged': False, 'opened': False,
                                 'foreground_port': payload.get('api_context', {}).get('foreground_port')}
    from cgi_pipeline.core import task_report_writer as writer
    report = payload['report_path']
    try:
        writer.init_report(report, payload)
    except Exception as exc:
        result = {'task_id': payload['task_id'], 'status': 'ERROR',
                  'error_code': 'REPORT_INITIALIZATION_FAILED', 'error': str(exc)}
        result = _append_foreground_outcome(result, payload, metadata)
        finish_operation(payload, 'ERROR')
        return {**metadata, **result}
    try:
        result = function(payload, **kwargs)
    except Exception as exc:
        result = {'task_id': payload['task_id'], 'status': 'ERROR', 'error': str(exc)}
    result = _normalize_execution_result(result)
    try:
        _publish_foreground_report(writer, report, payload, result)
    except Exception as exc:
        result['report_error'] = str(exc)
    try:
        finish_operation(payload, result.get('status', 'ERROR'))
    except Exception as exc:
        result['workspace_error'] = str(exc)
    result = _append_foreground_outcome(result, payload, metadata)
    return {**metadata, **result}


def _normalize_execution_result(result: dict) -> dict:
    """Preserve diagnostics from business receipts or transport envelopes alike."""
    nested = result.get('receipt') or result.get('detail')
    if isinstance(nested, str):
        try:
            nested = json.loads(nested)
        except ValueError:
            nested = None
    nested = nested if isinstance(nested, dict) else {}
    diagnostics = {key: result.get(key) or nested[key] for key in ('error', 'error_code', 'error_type', 'recovery_hint')
                   if result.get(key) or nested.get(key)}
    return {**result, **diagnostics, 'status': business_status(result)}


def _dispatch_foreground(function, payload: dict, *, wait: bool, **kwargs) -> dict:
    """Share one async dispatch path across atomic APIs and literal batches."""
    if wait:
        return _run_foreground_workspace(function, payload, **kwargs)
    metadata = workspace_result(payload)
    try:
        _append_submission_audit(payload['task_id'], payload.get('api_id', 'batch'), 'foreground', metadata=metadata)
    except OSError as error:
        return {**metadata, 'task_id': payload['task_id'], 'api_id': payload.get('api_id', 'batch'),
                'status': 'SUBMIT_FAILED', 'error_code': 'FOREGROUND_AUDIT_UNAVAILABLE',
                'error': str(error), 'dispatched': False,
                'recovery_hint': 'Repair audit storage before submitting; no host request was dispatched.'}
    lifecycle.spawn_thread(_run_foreground_workspace, function, payload, **kwargs)
    return {**metadata, 'task_id': payload['task_id'], 'status': 'SUBMITTED',
            'api_id': payload.get('api_id', 'batch'),
            'recovery_hint': 'Recover this task_id with get_task_result; do not resubmit.'}


def _validate_service_execution(execution_mode: str, foreground_port: int | None, *,
                                invalid_mode_code: str = 'API_CONTRACT_ERROR',
                                spec: dict | None = None) -> dict | None:
    """Reject invalid service routing before workspace or transport side effects."""
    if execution_mode == 'local':
        return {
            'status': 'ERROR', 'error_code': 'SERVICE_EXECUTION_MODE_UNSUPPORTED',
            'error': 'execution_mode=local cannot run through the CGI service.',
            'recovery_hint': 'Run api.execute_local(...) inside the selected DCC host, or choose background/foreground service execution.',
        }
    if execution_mode not in ('background', 'foreground'):
        return {
            'status': 'ERROR', 'error_code': invalid_mode_code,
            'error': 'execution_mode must be background or foreground.',
            'recovery_hint': 'Choose background, or foreground with an explicit foreground_port.',
        }
    if execution_mode == 'foreground' and not foreground_port:
        return {
            'status': 'ERROR', 'error_code': 'FOREGROUND_PORT_REQUIRED',
            'error': 'foreground execution requires an explicit foreground_port.',
            'recovery_hint': 'Select the target DCC session and pass its foreground_port; no session was selected automatically.',
        }
    if spec is not None and execution_mode not in spec['execution_modes']:
        return {
            'status': 'ERROR', 'error_code': 'API_CONTRACT_ERROR',
            'error': f"{spec['api_id']} does not support execution_mode={execution_mode}",
            'recovery_hint': 'Read api_help for supported execution modes.',
        }
    return None


@_workspace_submission
def _submit_api_to_celery(api_id: str, payload: dict) -> dict:
    """Submit one catalog API through the existing Worker/report path.

    API execution deliberately reuses ``execute_api_operation`` as the transport
    task.  The DCC adapter dispatches ``api_id`` to ``cgi_pipeline.execution``; no second
    queue, worker, or workflow implementation is created.
    """
    requested_api_id = str(api_id or '')
    selected_snapshot = snapshot()
    context = dict(payload.get('context') or {})
    execution_mode = context.get('execution_mode', 'background')
    execution_error = _validate_service_execution(execution_mode, context.get('foreground_port'))
    if execution_error:
        return {'api_id': requested_api_id, **execution_error}
    expected = context.get('expected_catalog_version')
    if expected is not None and expected != selected_snapshot[1]:
        return {
            'status': 'ERROR', 'error_code': 'CATALOG_VERSION_STALE',
            'catalog_version': selected_snapshot[1],
            'error': 'Capability catalog changed before submission.',
            'recovery_hint': 'Refresh api_help and submit again; no DCC was started.',
        }
    context['expected_catalog_version'] = selected_snapshot[1]
    try:
        api_id = resolve_api_id(requested_api_id, catalog_snapshot=selected_snapshot)
        spec = selected_snapshot[0][api_id]
    except KeyError as exc:
        task_id = payload.get('task_id', f"api-{uuid.uuid4().hex[:12]}")
        return {
            'task_id': task_id,
            'status': 'ERROR',
            'api_id': requested_api_id,
            'error_code': 'API_NOT_FOUND',
            'error': str(exc),
            'recovery_hint': 'Use list_apis or api_help to select a registered API.',
        }

    task_id = payload.get('task_id', f"api-{uuid.uuid4().hex[:12]}")
    payload['task_id'] = task_id
    payload['api_id'] = api_id
    payload['submitted_at'] = time.time()

    try:
        normalized_params = validate_params(spec, payload.get('params') or {})
    except ApiContractError as exc:
        return {
            'task_id': task_id,
            'status': 'ERROR',
            'api_id': api_id,
            'error_code': 'API_CONTRACT_ERROR',
            'error': str(exc),
            'recovery_hint': 'Read api_help for required inputs and choices.',
        }

    execution_error = _validate_service_execution(execution_mode, context.get('foreground_port'), spec=spec)
    if execution_error:
        return {'task_id': task_id, 'api_id': api_id, **execution_error}

    payload['api_params'] = normalized_params
    if api_id in {'maya.asset.save_scene', 'blender.asset.save_scene'}:
        from cgi_pipeline.core.task_display import save_title
        payload['operation_title'] = save_title(api_id, normalized_params)
    payload['api_context'] = {
        **context,
        'task_id': task_id,
        'execution_mode': execution_mode,
        'project': payload.get('project', context.get('project', '')),
        'asset_name': payload.get('asset_name', context.get('asset_name', '')),
        'source_path': payload.get('source_path', context.get('source_path', '')),
        'run_dir': context.get('run_dir', ''),
        'workspace_id': payload.get('workspace_id', ''),
        'business_task_id': payload.get('business_task_id', ''),
    }
    if payload.get('workspace_project') is not None:
        payload['api_context']['workspace_project'] = payload['workspace_project']
    payload.pop('params', None)
    payload.pop('context', None)
    if spec.get('execution_strategy', 'worker') == 'control':
        return execute_control(payload, spec, selected_snapshot, _append_submission_audit)
    workspace_error = _bind_workspace(payload, 'api', foreground=execution_mode == 'foreground')
    if workspace_error:
        return workspace_error
    if execution_mode == 'foreground':
        executor = spec['executor']
        if executor == 'maya':
            from cgi_pipeline.server.foreground_client import submit_foreground_task
        elif executor == 'blender':
            from cgi_pipeline.hosts.blender.foreground_client import submit_foreground_task
        elif executor == 'ue':
            from cgi_pipeline.hosts.ue.foreground_client import submit_foreground_task
        else:
            return {
                'task_id': task_id,
                'status': 'SUBMIT_FAILED',
                'api_id': api_id,
                'error': f'Foreground mode is not supported for executor: {executor}',
            }
        return _dispatch_foreground(submit_foreground_task, payload,
                                    wait=bool(context.get('sync', True)), sync=True)

    executor = spec['executor']
    queue = prepare_dispatch(payload, executor, _ensure_worker)
    from cgi_pipeline.core.service_manager import start_redis
    if not start_redis():
        return {
            'task_id': task_id,
            'status': 'SUBMIT_FAILED',
            'api_id': api_id,
            'error': 'Redis 未运行且启动失败',
            'recovery_hint': '请检查 CGI 运行时服务状态。',
        }
    try:
        from cgi_pipeline.core.service_manager import get_celery_app
        app = get_celery_app()
        _append_submission_audit(
            task_id, api_id, queue, status='DISPATCHING',
            detail=f'准备提交 API 至 {queue} 队列',
            metadata={**workspace_result(payload), **_operation_title(payload)},
        )
        _send_to_queue(app, 'cgi_pipeline.core.tasks.execute_api_operation', payload, queue)
        return {
            'task_id': task_id,
            'status': 'SUBMITTED',
            'api_id': api_id,
            'message': f'API 已提交至 {queue} 队列',
        }
    except RuntimePoolError:
        raise
    except Exception as exc:
        try:
            _append_submission_audit(
                task_id, api_id, queue, status='SUBMIT_FAILED',
                detail=f'API 提交失败: {exc}',
            )
        except Exception:
            pass
        return {
            'task_id': task_id,
            'status': 'SUBMIT_FAILED',
            'api_id': api_id,
            'error': str(exc),
            'recovery_hint': '请检查 Redis、Celery Worker 与 DCC 环境。',
        }

@_workspace_submission
def _submit_chain(payload: dict) -> dict:
    """提交链式执行任务"""
    task_id = f"chain-{uuid.uuid4().hex[:8]}"
    payload['task_id'] = task_id
    payload['submitted_at'] = time.time()

    execution_mode = payload.get('execution_mode', 'background')
    if execution_mode == 'foreground':
        return {
            'task_id': task_id,
            'status': 'SUBMIT_FAILED',
            'error': '前台模式目前暂不支持链式执行 (Execute Chain)，请对单个API使用前台模式。',
        }

    api_chain = payload.get('api_chain', [])
    selected_snapshot = snapshot()
    api_context = dict(payload.get('api_context') or {})
    expected = api_context.get('expected_catalog_version')
    if expected is not None and expected != selected_snapshot[1]:
        return {
            'task_id': task_id, 'status': 'ERROR', 'error_code': 'CATALOG_VERSION_STALE',
            'catalog_version': selected_snapshot[1],
            'error': 'Capability catalog changed before submission.',
            'recovery_hint': 'Refresh api_help and submit again; no DCC was started.',
        }
    payload['api_context'] = {**api_context, 'expected_catalog_version': selected_snapshot[1]}
    from cgi_pipeline.core.schemas import ApiChainPayloadSchema
    try:
        validated = ApiChainPayloadSchema.model_validate(
            payload, context={'catalog_snapshot': selected_snapshot})
        api_chain = validated.api_chain
        if len({selected_snapshot[0][step['api_id']]['executor'] for step in api_chain}) != 1:
            raise ValueError('All chain APIs must use the same executor.')
        if any(selected_snapshot[0][step['api_id']].get('execution_strategy') == 'control' for step in api_chain):
            raise ValueError('Runtime control APIs are standalone calls; they cannot run inside a scene batch.')
    except (ValueError, KeyError) as exc:
        return {'task_id': task_id, 'status': 'ERROR', 'error_code': 'BATCH_CONTRACT_ERROR', 'error': str(exc)}
    first_step = api_chain[0] if api_chain else {}
    first_api_id = resolve_api_id(str(first_step.get('api_id') or ''), catalog_snapshot=selected_snapshot)
    first_step['api_id'] = first_api_id
    payload['api_chain'] = api_chain
    executor = selected_snapshot[0][first_api_id]['executor']
    workspace_error = _bind_workspace(payload, 'batch' if payload.get('batch_mode') else 'chain')
    if workspace_error:
        return workspace_error
    queue = prepare_dispatch(payload, executor, _ensure_worker)

    try:
        from cgi_pipeline.core.service_manager import get_celery_app
        _app = get_celery_app()
        _append_submission_audit(task_id, 'chain', queue, status='DISPATCHING', metadata=workspace_result(payload))
        send_task(_app, 'cgi_pipeline.core.tasks.execute_api_chain', payload, queue)
        return {
            'task_id': task_id,
            'status': 'SUBMITTED',
            'dispatched': True,
            'steps': len(api_chain),
            'message': f'链式任务已提交至 {queue}，共 {len(api_chain)} 步',
        }
    except RuntimePoolError:
        raise
    except Exception as e:
        return {
            'task_id': task_id,
            'status': 'SUBMIT_FAILED',
            'dispatched': False,
            'error': str(e),
            'recovery_hint': '请检查 Redis 和 Celery Worker 状态',
        }


@_workspace_submission
def _submit_workflow(payload: dict) -> dict:
    """提交工作流到唯一 CGI 队列；workflow 内部顺序执行各 DCC 段。"""
    task_id = payload.get("task_id") or f"wf-{uuid.uuid4().hex[:8]}"
    payload['task_id'] = task_id
    payload['submitted_at'] = time.time()

    queue = 'cgi_queue'

    # 先校验工作流定义，再只确保一个 CGI Worker。
    from cgi_pipeline.core.workflow_engine import compile_workflow, load_workflow, validate_workflow_inputs
    try:
        definition = load_workflow(payload['workflow_id'])
        from cgi_pipeline.core.task_display import workflow_title
        payload['operation_title'] = workflow_title(definition, payload.get('asset_name'), payload.get('source_path'))
        if definition.get('status') == 'retired':
            return {
                'status': 'BLOCKED',
                'error_code': 'WORKFLOW_RETIRED',
                'workflow_id': payload['workflow_id'],
                'dispatched': False,
                'error': '该工作流已退役。',
                'recovery_hint': f"使用 Skill {definition['successor_skill']} 处理新工单。"
                                 if definition.get('successor_skill') else '从现行入口处理新工单。',
            }
        workflow = compile_workflow(definition, payload.get('extra_params'))
        payload['extra_params'] = workflow['extra_params']
        validate_workflow_inputs(workflow, payload)
        payload['_workflow_plan'] = workflow
        workflow_state = {'effective_parameters': workflow['effective_parameters'],
                          'save_requested': workflow['save_requested'],
                          'result_saved': False, 'saved_results': []}
    except ApiContractError as exc:
        return {'task_id': task_id, 'status': 'ERROR', 'error_code': 'WORKFLOW_INPUT_INVALID',
                'workflow_id': payload.get('workflow_id', ''), 'error': str(exc),
                'recovery_hint': 'Bind the list_workflows input_contract/template before submitting; no worker was started.'}
    except Exception as exc:
        return {
            'task_id': task_id,
            'status': 'SUBMIT_FAILED',
            'workflow_id': payload.get('workflow_id', ''),
            'error': f'工作流定义不可用: {exc}',
        }

    workspace_error = _bind_workspace(payload, 'workflow')
    if workspace_error:
        return workspace_error
    queue = prepare_dispatch(payload, 'cgi', _ensure_worker)

    try:
        from cgi_pipeline.core.service_manager import get_celery_app
        _app = get_celery_app()
        _append_submission_audit(task_id, payload['workflow_id'], queue, status='DISPATCHING',
                                 metadata={**workspace_result(payload), **workflow_state, **_operation_title(payload)})
        _send_to_queue(_app, 'cgi_pipeline.core.tasks.execute_workflow', payload, queue)
        return {
            'task_id': task_id,
            'status': 'SUBMITTED',
            'workflow_id': payload['workflow_id'],
            **workflow_state,
            'message': f'工作流已提交至 {queue}',
        }
    except RuntimePoolError:
        raise
    except Exception as e:
        return {
            'task_id': task_id,
            'status': 'SUBMIT_FAILED',
            'error': str(e),
        }


def _read_audit(task_id: str) -> dict:
    return task_results.read_audit(task_id, AUDIT_DIR)


def get_task_result(task_id: str) -> dict:
    return task_results.query_task_result(task_id, AUDIT_DIR, read=_read_audit, steps_for=collect_workflow_steps)


def collect_workflow_steps(task_id: str) -> list[dict]:
    return task_results.collect_workflow_steps(task_id, AUDIT_DIR)


def _find_audit_file(task_id: str, audit_dir=None, *, include_archives=True):
    """定位某 task_id 的审计文件（按日期分目录优先，扁平回退）。"""
    from cgi_pipeline.core.task_audit import find_audit_file
    return find_audit_file(task_id, audit_dir if audit_dir is not None else AUDIT_DIR,
                           include_archives=include_archives)


def reload_internals():
    """热重载内部状态（由 reload_server tool 调用）"""
    from cgi_pipeline.core.capability_registry import reload as _reload_registry
    from cgi_pipeline.core.manifest import reload as _reload_manifest
    _reload_registry()
    _reload_manifest()


def _append_foreground_outcome(result, payload, metadata):
    """Audit publication must not replace an already observed host outcome."""
    try:
        if result.get('audit_persisted') is False:
            # Recover the canonical receipt only if the transport did not
            # publish it. A second normal copy would be read as another step.
            detail = json.dumps(result.get('detail', result), ensure_ascii=False, default=str)
        elif metadata.get('workspace_report_path'):
            detail = json.dumps(result, ensure_ascii=False, default=str)
        else:
            detail = result.get('error', '')
        _append_submission_audit(payload['task_id'], payload.get('api_id', 'batch'), 'foreground',
                                 result.get('status', 'ERROR'), detail,
                                 metadata={**metadata, **{key: result[key] for key in (
                                     'error', 'error_code', 'error_type', 'recovery_hint',
                                     'audit_error', 'audit_persisted', 'audit_warning') if key in result}})
    except Exception as error:
        from cgi_pipeline.server.foreground_client import _audit_warning
        return _audit_warning(result, error)
    return result


def _publish_foreground_report(writer, report, payload, result):
    """Report publication cannot erase the already completed native receipt."""
    raw = result.get('detail', result)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = result
    rows = raw.get('results', [raw]) if isinstance(raw, dict) else [result]
    steps = payload.get('api_chain') or [{'api_id': payload.get('api_id', ''), 'parameters': payload.get('api_params', {})}]
    for index, row in enumerate(rows):
        step = steps[index] if index < len(steps) else {}
        api_id = step.get('api_id', payload.get('api_id', 'batch'))
        status = row.get('status', result.get('status', 'ERROR')) if isinstance(row, dict) else result.get('status', 'ERROR')
        receipt = writer.extract_receipt(row, api_id, status)
        writer.upsert_step_finished(report, {'step_index': index, 'step_total': len(steps),
                                            'api_id': api_id, 'parameters': step.get('parameters', {})},
                                    receipt, worker_status=status)
    writer.finalize_report(report, payload, result.get('status', 'ERROR'), error=result.get('error', ''))
