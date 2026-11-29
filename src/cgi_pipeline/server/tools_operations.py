"""Public execution tools: atomic APIs, literal batches and workflows."""

from __future__ import annotations

import asyncio
import functools
import json
import sqlite3
import uuid
import time
from cgi_pipeline.server.host_context import authenticated_connection
from cgi_pipeline.server.http_lifecycle import lifecycle
from cgi_pipeline.server import operation_keys
from cgi_pipeline.server.operation_display import with_display
from cgi_pipeline.server.receipt_contract import expose_unknown, validated_receipt, wrong_key_service
from cgi_pipeline.server.shared_receipts import workflow_owner
from cgi_pipeline.server.workflow_admission import bind_workflow

from cgi_pipeline.server.internals import (
    AUDIT_DIR,
    _append_submission_audit,
    _find_audit_file,
    _submit_api_to_celery,
    _submit_chain,
    _submit_workflow,
    _bind_workspace,
    _dispatch_foreground,
    _validate_service_execution,
    collect_workflow_steps,
    get_task_result,
    render_step_checklist,
)
from cgi_pipeline.core.task_audit import read_entries, task_state
from cgi_pipeline.core.task_display import save_title
from cgi_pipeline.core.task_status import is_terminal
from cgi_pipeline.server.models import ExecuteApiInput, ExecuteWorkflowInput
from cgi_pipeline.server.models import ExecuteBatchInput
from cgi_pipeline.server.public_surface import EXPOSED_TOOLS
from cgi_pipeline.server.receipt_view import max_wait_sec, project_result

WORKSPACE_FIELDS = ('workspace_id', 'business_task_id', 'run_dir', 'report_path',
                    'workspace_report_path', 'operation_dir', 'scene_session', 'runtime', 'operation_title')


def _execution_state(submit, state):
    return {**{key: submit[key] for key in WORKSPACE_FIELDS if key in submit}, **state}


def _catalog_version_guard(expected: str | None, *, current_version: str | None = None) -> tuple[str, dict | None]:
    """Reject a stale cached contract before validation or DCC startup."""
    from cgi_pipeline.catalog import catalog_version

    current = catalog_version() if current_version is None else current_version
    if expected is not None and expected != current:
        return current, {
            "status": "ERROR",
            "error_code": "CATALOG_VERSION_STALE",
            "catalog_version": current,
            "error": f"cached catalog version {expected} does not match current version {current}",
            "recovery_hint": (
                "Call list_apis/api_help once, update the cached contract and catalog version, "
                "then submit again. No DCC was started."
            ),
        }
    return current, None


def _with_catalog_version(result: dict, version: str) -> dict:
    return {"catalog_version": version, **result}


async def prune_tools_to_whitelist(mcp):
    """Keep the public MCP surface limited to the catalog tools."""
    for tool in await mcp.list_tools():
        name = getattr(tool, "name", None)
        if name and name not in EXPOSED_TOOLS:
            mcp.local_provider.remove_tool(name)


async def _wait_for_task(task_id: str, timeout_sec: int | None, poll_interval_sec: float) -> dict:
    """Wait for one CGI queue task without blocking the MCP event loop.

    The wait is capped below the client tool timeout so the caller receives a
    recoverable state instead of a transport timeout.
    """
    timeout_sec = min(timeout_sec or max_wait_sec(), max_wait_sec())
    deadline = asyncio.get_running_loop().time() + timeout_sec
    state = {}
    while True:
        state = await lifecycle.run_sync(get_task_result, task_id)
        if is_terminal(state.get("status", "")) or ("dispatched" in state and state["dispatched"] is None):
            return state
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(poll_interval_sec, remaining))
    return {
        **{key: state[key] for key in (*WORKSPACE_FIELDS, "audit_path", "step", "api_id", "progress", "event_type")
           if key in state},
        "task_id": task_id,
        "status": "PROGRESS",
        "last_status": state.get("status", ""),
        "message": f"已等待 {timeout_sec}s 未达终态，任务仍在后台执行。",
        "recovery_hint": "调用 get_task_result(task_id) 继续等待同一任务（服务端等待，无需客户端轮询），不要重新提交。",
    }


def _dispatch_with_recovery(dispatch, task_id, api_id):
    try:
        result = dispatch()
    except Exception as exc:
        result = {
            "task_id": task_id,
            "status": "NEEDS_ATTENTION",
            "error_code": "FOREGROUND_OUTCOME_UNKNOWN",
            "error_type": type(exc).__name__,
            "error": "前台调用中断，结果未确认。先核场景和原操作，不要重提。",
        }
    if result.get('error_code') == 'FOREGROUND_OUTCOME_UNKNOWN':
        recovered = get_task_result(task_id)
        if recovered.get('recovery_source') == 'foreground_host_audit' and recovered.get('dispatched') is True:
            return recovered
        if recovered.get('audit_path') and recovered.get('task_id') == task_id:
            result['audit_path'] = recovered['audit_path']
    if is_terminal(result.get("status")):
        entries = read_entries(_find_audit_file(task_id))
        if not task_state(entries)["terminal"]:
            diagnostics = {name: result[name] for name in ("error_code", "error", "error_type", "recovery_hint", "dispatched")
                           if name in result}
            _append_submission_audit(task_id, api_id, "foreground", result["status"],
                                     json.dumps(result, ensure_ascii=False, default=str),
                                     metadata=diagnostics, durable=True)
    return result


async def _foreground_within_cap(dispatch, task_id: str, timeout_sec: int | None, *, api_id: str,
                                 operation_title: str | None = None) -> dict:
    """Run a waiting foreground call unchanged, but never past the client-safe cap.

    A call that finishes in time returns its full synchronous result (scene_session,
    report). A longer DCC call (Maya foreground can run an hour) keeps running on its
    shielded thread and the caller gets PROGRESS + task_id instead of a client timeout;
    get_task_result recovers the terminal audit the thread writes when it ends.
    """
    timeout_sec = min(timeout_sec or max_wait_sec(), max_wait_sec())
    metadata = {"operation_title": operation_title} if operation_title else {}
    await lifecycle.run_sync(_append_submission_audit, task_id, api_id, "foreground", "DISPATCHING",
                             "前台任务已接收，等待所选会话开始执行。", metadata=metadata, durable=True)
    job = asyncio.ensure_future(lifecycle.run_sync(_dispatch_with_recovery, dispatch, task_id, api_id))
    done, _running = await asyncio.wait({job}, timeout=timeout_sec)
    if job in done:
        return job.result()
    return {
        "task_id": task_id,
        "status": "PROGRESS",
        "last_status": "DISPATCHING",
        **metadata,
        "message": f"前台调用已等待 {timeout_sec}s，尚未取得终态。",
        "recovery_hint": "调用 get_task_result(task_id) 继续等待同一任务（服务端等待，无需客户端轮询），不要重新提交。",
    }


async def execute_batch_tool(params: ExecuteBatchInput) -> dict:
    """Run literal calls in one DCC worker boundary; workflows remain for templates/cross-DCC steps."""
    from cgi_pipeline.catalog import snapshot
    from cgi_pipeline.contracts import ApiContractError, validate_params
    from cgi_pipeline.core.capability_registry import resolve_api_id
    selected_snapshot = snapshot()
    current_version, stale = _catalog_version_guard(
        params.expected_catalog_version, current_version=selected_snapshot[1])
    if stale:
        return stale

    execution_error = _validate_service_execution(
        params.execution_mode, params.foreground_port,
        invalid_mode_code="BATCH_EXECUTION_MODE_INVALID",
    )
    if execution_error:
        return _with_catalog_version(execution_error, current_version)

    normalized_calls = []
    executor = None
    for index, call in enumerate(params.calls):
        try:
            api_id = resolve_api_id(str(call.get("api_id") or ""), catalog_snapshot=selected_snapshot)
            spec = selected_snapshot[0][api_id]
            if spec.get('execution_strategy') == 'control':
                raise ApiContractError('Control APIs require a standalone execute_api call.')
            if executor is None:
                executor = spec["executor"]
            elif spec["executor"] != executor:
                raise ApiContractError(
                    f"batch 不能混合 DCC executor：第 0 项为 {executor}，第 {index} 项为 {spec['executor']}"
                )
            execution_error = _validate_service_execution(
                params.execution_mode, params.foreground_port, spec=spec,
            )
            if execution_error:
                if params.execution_mode == "foreground" and executor != "maya":
                    execution_error["error_code"] = "BATCH_FOREGROUND_UNSUPPORTED"
                return _with_catalog_version({"failed_index": index, **execution_error}, current_version)
            values = validate_params(spec, call.get("params", call.get("api_params", {})) or {})
            normalized_calls.append({"api_id": api_id, "parameters": values})
        except (KeyError, ApiContractError, TypeError, ValueError) as exc:
            return _with_catalog_version({
                "status": "ERROR", "error_code": "BATCH_CONTRACT_ERROR",
                "failed_index": index, "error": str(exc),
                "recovery_hint": "读取对应 api_help，修正 api_id、executor 或参数后重试；本次未启动 DCC。",
            }, current_version)
    if params.execution_mode == "foreground":
        if executor != "maya":
            return _with_catalog_version(
                {"status": "ERROR", "error_code": "BATCH_FOREGROUND_UNSUPPORTED",
                 "error": "当前 batch 前台路径只支持 Maya。"},
                current_version,
            )
        from cgi_pipeline.server.runtime_dispatch import MCP_VERSION, runtime_version
        from cgi_pipeline.core.runtime_pool import RuntimePoolError
        try:
            await lifecycle.run_sync(runtime_version.require_local, MCP_VERSION, 'MCP')
        except RuntimePoolError as exc:
            return _with_catalog_version({'status': 'BLOCKED', 'dispatched': False,
                                          'error_code': exc.code, 'error': str(exc)}, current_version)
        from cgi_pipeline.server.foreground_client import submit_foreground_batch_task
        payload = {
            "task_id": f"batch-{uuid.uuid4()}", "api_chain": normalized_calls,
            "workspace_project": params.workspace_project,
            "project": params.project, "asset_name": params.asset_name,
            "source_path": params.source_path,
            "workspace_id": params.workspace_id,
            "business_task_id": params.business_task_id,
            "scene_action": params.scene_action,
            "api_context": {
                "expected_catalog_version": current_version,
                "execution_mode": "foreground",
                "foreground_port": params.foreground_port,
                **({"session_ref": params._session_ref} if params._session_ref else {}),
                "project": params.project,
                "asset_name": params.asset_name,
                "source_path": params.source_path,
            },
            "atomic": params.atomic,
        }
        error = await lifecycle.run_sync(_bind_workspace, payload, 'batch', foreground=True)
        if error:
            return _with_catalog_version(error, current_version)
        dispatch = functools.partial(_dispatch_foreground, submit_foreground_batch_task, payload, wait=params.wait)
        result = (await _foreground_within_cap(dispatch, payload["task_id"], params.wait_timeout_sec, api_id="batch")
                  if params.wait else await lifecycle.run_sync(dispatch))
        return project_result(_with_catalog_version(result, current_version), params.detail)
    submit = await lifecycle.run_sync(_submit_chain, {
        "workspace_project": params.workspace_project,
        "workspace_id": params.workspace_id,
        "business_task_id": params.business_task_id,
        "scene_action": params.scene_action,
        "source_path": params.source_path, "project": params.project,
        "asset_name": params.asset_name,
        "api_chain": normalized_calls,
        "api_context": {"expected_catalog_version": current_version,
                        **({"session_ref": params._session_ref} if params._session_ref else {})},
        "batch_mode": True, "atomic": params.atomic,
    })
    if not params.wait or submit.get("status") != "SUBMITTED":
        return project_result(_with_catalog_version(submit, current_version), params.detail)
    result = await _wait_for_task(
        submit["task_id"], params.wait_timeout_sec, params.poll_interval_sec,
    )
    return project_result(_with_catalog_version(_execution_state(submit, result), current_version), params.detail)


async def _audit_now(task_id):
    return await lifecycle.run_sync(get_task_result, task_id)


async def execute_api_tool(params: ExecuteApiInput) -> dict:
    if params.operation_key is None:
        return await _execute_api(params)
    if params.api_id not in {"maya.asset.save_scene", "blender.asset.save_scene"} or params.params.get("action") == "finish":
        return {"status": "BLOCKED", "error_code": "OPERATION_NOT_SUPPORTED", "dispatched": False}
    task_id = f"api-{uuid.uuid4().hex[:12]}"
    full = params.model_copy(update={"detail": True})
    result = await operation_keys.execute("save_scene", params, task_id,
                                          lambda: _execute_api(full, task_id), _audit_now)
    return project_result(result, params.detail)


async def _execute_api(params: ExecuteApiInput, task_id=None) -> dict:
    """Run one manifest-backed API and return its final receipt by default.

    Read api_help when selecting an unknown API or after a stale-contract
    response. For a known contract, pass expected_catalog_version and execute
    directly. The wait is capped below the client tool timeout; a PROGRESS
    result is resumed with get_task_result, which waits server-side, never by
    resubmitting. Results over 4 KiB are summarized; pass detail=True for the
    full receipt.
    """
    current_version, stale = _catalog_version_guard(params.expected_catalog_version)
    if stale:
        return stale
    # 30-day audit retention; background, at most once a day, never blocks the call (PL360).
    from cgi_pipeline.core.service_manager import schedule_audit_cleanup
    schedule_audit_cleanup()

    started = time.perf_counter()
    foreground_wait = params.wait and params.execution_mode == "foreground"
    task_id = task_id or f"api-{uuid.uuid4().hex[:12]}"
    dispatch = functools.partial(
        _submit_api_to_celery,
        params.api_id,
        {
            # Known before dispatch so a capped foreground wait can still hand it back.
            "task_id": task_id,
            "workspace_project": params.workspace_project,
            "project": params.project,
            "workspace_id": params.workspace_id,
            "business_task_id": params.business_task_id,
            "scene_action": params.scene_action,
            "asset_name": params.asset_name,
            "source_path": params.source_path,
            "params": params.params,
            "context": {
                "sync": params.wait,
                "expected_catalog_version": current_version,
                "execution_mode": params.execution_mode,
                "foreground_port": params.foreground_port,
                **({"session_ref": params._session_ref} if params._session_ref else {}),
                "project": params.project,
                "asset_name": params.asset_name,
                "source_path": params.source_path,
            },
        },
    )
    heading = (save_title(params.api_id, params.params)
               if params.api_id in {'maya.asset.save_scene', 'blender.asset.save_scene'} else None)
    submit = (await _foreground_within_cap(dispatch, task_id, params.wait_timeout_sec, api_id=params.api_id,
                                           operation_title=heading)
              if foreground_wait else await lifecycle.run_sync(dispatch))
    submit['timings_ms'] = {'dispatch_return_ms': (time.perf_counter() - started) * 1000}
    if not params.wait or submit.get("status") != "SUBMITTED":
        return project_result(_with_catalog_version(submit, current_version), params.detail)

    wait_started = time.perf_counter()
    state = await _wait_for_task(
        submit["task_id"], params.wait_timeout_sec, params.poll_interval_sec,
    )
    state = _execution_state(submit, state)
    state['timings_ms'] = {**submit['timings_ms'], 'recovery_wait_ms': (time.perf_counter() - wait_started) * 1000}
    receipt = state.get("receipt")
    if receipt:
        return project_result(_with_catalog_version({
            "task_id": submit["task_id"],
            "api_id": params.api_id,
            "status": receipt["status"],
            "worker_status": state.get("status"),
            "receipt": receipt,
            **{
                key: state[key]
                for key in (*WORKSPACE_FIELDS, "audit_path", "timings_ms")
                if key in state
            },
        }, current_version), params.detail)
    return project_result(_with_catalog_version(state, current_version), params.detail)


async def execute_workflow_tool(params: ExecuteWorkflowInput) -> dict:
    if wrong_service := wrong_key_service(params.operation_key):
        return wrong_service
    params, refusal = await bind_workflow(params)
    if refusal:
        refusal['display'] = {'title': '确认工作流工单', 'summary': refusal['error'], 'evidence': []}
        return validated_receipt(refusal)
    full = params.model_copy(update={"detail": True})
    connection = authenticated_connection()
    owner = workflow_owner(params) if connection else None
    task_id = f"wf-{uuid.uuid4().hex[:8]}" if (params.operation_key or owner) else None
    if params.operation_key is None:
        if owner:
            try:
                await lifecycle.run_sync(operation_keys.record_shared_admission, task_id, owner)
            except (sqlite3.Error, OSError):
                return {'status': 'ERROR', 'error_code': 'OPERATION_CLAIM_UNAVAILABLE', 'dispatched': False,
                        'error': '这次工作流未能登记，请核对共享入口再试。'}
        result = await _execute_workflow(full, task_id) if task_id else await _execute_workflow(full)
    else:
        async def authorized(previous_task_id):
            return await operation_keys.can_recover_shared(previous_task_id, connection, AUDIT_DIR)

        result = await operation_keys.execute("run_workflow", params, task_id,
                                              lambda: _execute_workflow(full, task_id), _audit_now,
                                              owner=owner, authorized=authorized if connection else None)
    return validated_receipt(project_result(with_display(validated_receipt(expose_unknown(result)), fallback='执行已登记工作流'), params.detail))


async def _execute_workflow(params: ExecuteWorkflowInput, original_task_id=None) -> dict:
    """Run a registered workflow using its declared runtime lifecycle.

    wait=True is the default and returns the final step checklist and report,
    or PROGRESS with the task_id when the client-safe wait cap is reached;
    get_task_result then waits server-side for the same task. A client
    timeout is not a reason to resubmit. Results over 4 KiB are summarized;
    pass detail=True for the full result.
    """
    submit = await lifecycle.run_sync(_submit_workflow,
        {
            "workspace_project": params.workspace_project,
            "workflow_id": params.workflow_id,
            **({"task_id": original_task_id} if original_task_id else {}),
            "workspace_id": params.workspace_id,
            "business_task_id": params.business_task_id,
            "scene_action": params.scene_action,
            "source_path": params.source_path,
            "project": params.project,
            "asset_name": params.asset_name,
            "extra_params": params.extra_params or {},
        }
    )
    if not params.wait or submit.get("status") != "SUBMITTED":
        return project_result(submit, params.detail)

    task_id = submit["task_id"]
    state = await _wait_for_task(
        task_id, params.wait_timeout_sec, params.poll_interval_sec,
    )
    state = _execution_state(submit, state)
    if state.get("status") == "PROGRESS":
        state["workflow_id"] = params.workflow_id
        return project_result(state, params.detail)

    steps = await lifecycle.run_sync(collect_workflow_steps, task_id)
    final_status = state.get("status", "UNKNOWN")
    result = {
        "task_id": task_id,
        "workflow_id": params.workflow_id,
        "status": final_status,
        "steps": steps,
        "step_checklist": render_step_checklist(steps),
    }
    for key in (*WORKSPACE_FIELDS, "audit_path", "error_code", "error", "failed_segment",
                "step_receipts", "receipt", "receipt_ref", "terminal",
                "effective_parameters", "save_requested", "result_saved", "saved_results", "host_exits",
                "dispatched", "host_command_published", "recovery_source"):
        if key in state:
            result[key] = state[key]
    if final_status not in {"WORKFLOW_SUCCESS", "SUCCESS", "CHAIN_SUCCESS"}:
        result["recovery_hint"] = (
            f"工作流未成功({final_status})。查看 step_checklist 和 report_path 定位。"
        )
    return project_result(result, params.detail)
