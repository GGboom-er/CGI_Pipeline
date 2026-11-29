"""Execute one registered capability inside an explicitly selected runtime."""

from __future__ import annotations

import os
import time
import traceback
import uuid
from typing import Any, Mapping

from .catalog import load_handler, snapshot as get_catalog_snapshot
from .contracts import (ApiContext, ApiContractError, make_api_receipt, resolve_mode,
                        validate_params, validate_receipt)


def execute_api(api_id: str, params: Mapping[str, Any] | None = None,
                context: Mapping[str, Any] | None = None, *,
                catalog_snapshot=None) -> dict[str, Any]:
    started_at = time.perf_counter()
    try:
        specs, version = get_catalog_snapshot() if catalog_snapshot is None else catalog_snapshot
        raw_context = dict(context or {})
        expected = raw_context.get("expected_catalog_version")
        if expected is not None and expected != version:
            return make_api_receipt(
                api_id, "", "ERROR", started_at,
                output={"catalog_version": version},
                error_code="CATALOG_VERSION_STALE",
                error=f"cached catalog version {expected} does not match host version {version}",
                recovery_hint="Refresh api_help and submit again; no handler was executed.",
            )
        spec = specs[api_id]
    except KeyError as exc:
        return make_api_receipt(api_id, "", "ERROR", started_at,
                                error_code="API_NOT_FOUND", error=str(exc),
                                recovery_hint="Use api.list or api.help to select a registered API.")
    except ApiContractError as exc:
        return make_api_receipt(api_id, "", "ERROR", started_at,
                                error_code="API_CONTRACT_ERROR", error=str(exc),
                                recovery_hint="Repair or regenerate the capability catalog before retrying.")
    try:
        execution_mode = str(raw_context.get("execution_mode") or "background")
        if execution_mode not in spec["execution_modes"]:
            raise ApiContractError(f"{api_id} does not support execution_mode={execution_mode}")
        host = str(raw_context.get("host") or "")
        if execution_mode == "local" and host not in spec["surfaces"]:
            raise ApiContractError(f"{api_id} does not support host surface={host}")
        if execution_mode == "foreground" and not raw_context.get("foreground_port"):
            raise ApiContractError("foreground API execution requires foreground_port")
        target = raw_context.get('session_ref')
        if target and (spec['executor'] != 'ue' or api_id not in ('ue.editor.action.invoke', 'ue.editor.python.execute')):
            if target.get('host') != spec['executor'] or target.get('pid') != os.getpid():
                return make_api_receipt(api_id, spec['version'], 'BLOCKED', started_at,
                                        error_code='SESSION_UNAVAILABLE', error='Receiving DCC identity changed')
        values = validate_params(spec, params)
        raw_context["_api_mode"] = resolve_mode(spec, values)
        raw_context.setdefault("_api_id", api_id)
        raw_context.setdefault("_api_version", spec["version"])
        ctx = ApiContext.from_mapping(raw_context, spec["executor"])
        result = load_handler(api_id, spec=spec)(dict(values), ctx)
        return validate_receipt(result, api_id=api_id, api_version=spec["version"])
    except ApiContractError as exc:
        return make_api_receipt(api_id, spec["version"], "ERROR", started_at,
                                error_code="API_CONTRACT_ERROR", error=str(exc),
                                recovery_hint="Read api.help for inputs, modes, and runtime surfaces.")
    except Exception as exc:
        return make_api_receipt(api_id, spec["version"], "ERROR", started_at,
                                error_code="API_EXECUTION_ERROR", error=str(exc),
                                recovery_hint="Inspect the traceback and verify the selected host context.",
                                artifacts=[traceback.format_exc()])


def execute_batch(calls: list[Mapping[str, Any]], *,
                  context: Mapping[str, Any] | None = None,
                  atomic: bool = True, catalog_snapshot=None) -> dict[str, Any]:
    """Execute several literal API calls in one DCC boundary.

    ``atomic`` is an abort policy: the first failed receipt stops later calls.
    Maya adapters may additionally provide ``cmds_module`` and undo the whole
    chunk; callers must inspect ``rolled_back`` rather than assuming rollback.
    """
    started_at = time.perf_counter()
    values = list(calls or [])
    if not values:
        return {'status': 'ERROR', 'error_code': 'BATCH_EMPTY',
                'error': 'batch 至少需要一个 API 调用', 'results': []}
    ctx = dict(context or {})
    selected_snapshot = get_catalog_snapshot() if catalog_snapshot is None else catalog_snapshot
    expected = ctx.get('expected_catalog_version')
    stale = expected is not None and expected != selected_snapshot[1]
    if ctx.get('session_ref') and ctx['session_ref'].get('pid') != os.getpid():
        return {'status': 'BLOCKED', 'error_code': 'SESSION_UNAVAILABLE',
                'error': 'Receiving DCC identity changed', 'results': []}
    cmds = ctx.get('cmds_module')
    undo_open = False
    rolled_back = False
    owned_chunk = 'cgi_execute_batch_' + uuid.uuid4().hex
    needs_undo = False
    if atomic and cmds is not None and not stale:
        for call in values:
            if not isinstance(call, Mapping):
                break
            spec = selected_snapshot[0].get(str(call.get('api_id', '')))
            if spec is None:
                break
            try:
                parameters = validate_params(spec, call.get('params') or call.get('api_params') or {})
                mode = resolve_mode(spec, parameters)
            except ApiContractError:
                break
            if mode == 'apply' and set(spec['effects']) & {
                    'scene_write', 'host_state_write', 'code_execute', 'unknown'}:
                needs_undo = True
                break
    if needs_undo:
        try:
            if cmds.undoInfo(query=True, state=True) is False:
                raise RuntimeError('Native undo must be enabled for an atomic Maya batch')
            cmds.undoInfo(openChunk=True, chunkName=owned_chunk)
            undo_open = True
        except Exception as exc:
            first_id = str(values[0].get('api_id', '')) if isinstance(values[0], Mapping) else ''
            spec = selected_snapshot[0].get(first_id, {})
            failure = make_api_receipt(first_id, spec.get('version', ''), 'ERROR', started_at,
                                       error_code='BATCH_UNDO_UNAVAILABLE', error=str(exc),
                                       recovery_hint='Enable native undo before retrying; no handler was executed.')
            return {'status': 'ERROR', 'results': [failure], 'completed': 1,
                    'requested': len(values), 'atomic': True, 'rolled_back': False,
                    'elapsed_sec': round(time.perf_counter() - started_at, 6)}
    results: list[dict[str, Any]] = []
    interrupted = False
    try:
        for call in values:
            if not isinstance(call, Mapping) or not call.get('api_id'):
                result = {'status': 'ERROR', 'error_code': 'BATCH_CALL_INVALID',
                          'error': '每个 batch 项必须包含 api_id'}
            else:
                call_context = dict(ctx)
                if call.get('task_id'):
                    call_context['task_id'] = str(call['task_id'])
                result = execute_api(str(call['api_id']), call.get('params') or
                                     call.get('api_params') or {}, call_context,
                                     catalog_snapshot=selected_snapshot)
            results.append(result)
            if (not atomic and ctx.get('retire_failed_native_test')
                    and result.get('api_id') == 'maya.asset.exec_code' and result.get('status') == 'ERROR'):
                for remaining in values[len(results):]:
                    results.append(make_api_receipt(
                        str(remaining.get('api_id', '')) if isinstance(remaining, Mapping) else '',
                        '', 'BLOCKED', started_at,
                        error_code='HOST_RETIRED', error='Not dispatched after a failed native Maya call.'))
                break
            if atomic and result.get('status') != 'SUCCESS':
                break
    except BaseException:
        interrupted = True
        raise
    finally:
        if undo_open:
            try:
                cmds.undoInfo(closeChunk=True)
                if interrupted or any(r.get('status') != 'SUCCESS' for r in results):
                    empty = cmds.undoInfo(query=True, undoQueueEmpty=True)
                    top = cmds.undoInfo(query=True, undoName=True)
                    if empty is not True and (top == owned_chunk or top is None):
                        cmds.undo()
                        rolled_back = True
            except Exception:
                rolled_back = False
    status = 'SUCCESS' if all(r.get('status') == 'SUCCESS' for r in results) and len(results) == len(values) else 'ERROR'
    return {
        'status': status, 'results': results,
        'completed': len(results), 'requested': len(values),
        'atomic': bool(atomic), 'rolled_back': rolled_back,
        'elapsed_sec': round(time.perf_counter() - started_at, 6),
    }
