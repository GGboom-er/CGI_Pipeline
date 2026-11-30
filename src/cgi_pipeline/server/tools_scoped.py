"""Scope-specific tools delegate to the existing submission, lifecycle and receipt owners."""
from __future__ import annotations

import sqlite3
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field

from cgi_pipeline.catalog import snapshot
from cgi_pipeline.contracts import ApiContractError
from cgi_pipeline.core.task_display import save_title
from cgi_pipeline.hosts.maya.output_log import MayaMessageType
from cgi_pipeline.server.http_lifecycle import lifecycle
from cgi_pipeline.server.host_context import shared_selection
from cgi_pipeline.server.models import ExecuteApiInput, ExecuteBatchInput, ExecuteWorkflowInput, MAX_BATCH_CALLS
from cgi_pipeline.server.operation_display import with_display
from cgi_pipeline.server.public_surface import SCOPED_TOOLS, TOOL_TITLES
from cgi_pipeline.server.receipt_view import project_result
from cgi_pipeline.server.scope_routes import require_scope
from cgi_pipeline.server.shared_profile import MAYA_READ_APIS, blocked_tool
from cgi_pipeline.server import session_targets
from cgi_pipeline.server.receipt_contract import (
    KEY_HELP, KEY_PATTERN, OPERATION_RECEIPT_SCHEMA, expose_unknown, key_identity, validated_receipt, wrong_key_service,
)
from cgi_pipeline.server.tools_operations import execute_api_tool, execute_batch_tool, execute_workflow_tool

Host = Literal['maya', 'blender', 'ue']


class Call(BaseModel):
    model_config = ConfigDict(extra='forbid')
    api_id: str = Field(description='Exact CGI catalog API ID from list_apis or api_help, e.g. maya.asset.save_scene.')
    params: dict = Field(default_factory=dict, description='Use the parameters of the selected api_help scoped_calls branch.')


class Workspace(BaseModel):
    model_config = ConfigDict(extra='forbid')
    project: str = 'default'
    workspace_project: str | None = None
    workspace_id: str | None = None
    business_task_id: str | None = None
    asset_name: str = 'untitled'


class RuntimeOwner(BaseModel):
    model_config = ConfigDict(extra='forbid')
    project: str
    workspace_id: str
    runtime_id: str
    generation: str


def blocked(message, code='TOOL_SCOPE_MISMATCH'):
    return {'status': 'BLOCKED', 'error_code': code, 'error': str(message), 'dispatched': False}


async def selected(session_id, host=None, *, stopping=False, observing=False):
    return await lifecycle.run_sync(session_targets.resolve, session_id, host, stopping=stopping,
                                    observing=observing, require_binding=not observing)


class WorkspaceConflict(ApiContractError):
    code = "SESSION_TARGET_CONFLICT"


def workspace_fields(binding, row):
    fields = binding.model_dump() if binding else {}
    if row and row.get('project'):
        if binding and (binding.workspace_id not in (None, row['workspace_id']) or
                        binding.workspace_project not in (None, row['project']) or
                        binding.business_task_id not in (None, row['workspace_id'])):
            raise WorkspaceConflict('请求的工作区与宿主选定的会话不一致。')
        fields.update(workspace_project=row['project'], workspace_id=row['workspace_id'])
        shared, trusted = shared_selection()
        if shared and trusted:
            if binding and 'project' in binding.model_fields_set and binding.project != trusted.project:
                raise WorkspaceConflict('请求项目与宿主选定的项目不一致。')
            fields['project'] = trusted.project
        elif not binding:
            fields['project'] = row['project']
    return fields


async def submit(api_id, values, *, binding=None, row=None, version=None, detail=True, operation_key=None):
    try:
        fields = workspace_fields(binding, row)
    except WorkspaceConflict as exc:
        return blocked(exc, exc.code)
    foreground = row and (row['kind'] != 'resident' or row['host'] == 'ue')
    if foreground and not row.get('port'):
        return blocked('This session has no verified live bridge', 'SESSION_UNAVAILABLE')
    model = ExecuteApiInput(api_id=api_id, params=values, expected_catalog_version=version,
                            execution_mode='foreground' if foreground else 'background',
                            foreground_port=row['port'] if foreground else None, detail=detail, operation_key=operation_key, **fields)
    model._session_ref = row
    return await execute_api_tool(model)


def checked(tool, call, expected):
    specs, version = snapshot()
    if expected is not None and expected != version:
        raise ApiContractError('CATALOG_VERSION_STALE')
    spec = specs.get(call.api_id)
    if not spec:
        raise UnregisteredApi(f'Unregistered API {call.api_id}')
    return spec, require_scope(spec, call.params, tool), version


class UnregisteredApi(ApiContractError):
    code = "API_NOT_FOUND"


def rejected(exc, api_id=None, *, fallback="TOOL_SCOPE_MISMATCH"):
    default = "SESSION_UNAVAILABLE" if isinstance(exc, OSError) else fallback
    code = "CATALOG_VERSION_STALE" if str(exc) == "CATALOG_VERSION_STALE" else getattr(exc, "code", default)
    result = blocked(exc, code)
    if isinstance(exc, session_targets.SessionBindingError):
        result['selection'] = exc.selection
    if api_id and code in {"CATALOG_VERSION_STALE", "TOOL_SCOPE_MISMATCH", "API_NOT_FOUND", "API_PARAMS_INVALID"}:
        result.update(api_id=api_id, next_call={"tool": "api_help", "arguments": {"api_id": api_id}})
    return result


def scoped_session_call(tool):
    async def execute(session_id: str, call: Call, expected_catalog_version: str | None = None,
                      detail: bool = False, workspace: Workspace | None = None, operation_key: str | None = None) -> dict:
        if shared_selection()[0] and call.api_id not in MAYA_READ_APIS:
            return blocked_tool()
        try:
            spec, values, version = checked(tool, call, expected_catalog_version)
            row = await selected(session_id, spec['executor'])
        except (ApiContractError, OSError) as exc:
            return rejected(exc, call.api_id)
        if call.api_id == 'maya.asset.save_scene' and values.get('action') == 'finish':
            if operation_key is not None:
                return blocked('Operation keys cover saves only. The Maya finish action has its own verification.',
                               'OPERATION_NOT_SUPPORTED')
            if workspace and row.get('project') and (
                    workspace.workspace_project not in (None, row['project'])
                    or workspace.workspace_id not in (None, row['workspace_id'])
                    or workspace.business_task_id not in (None, row['workspace_id'])):
                return blocked('Workspace differs from the selected session', 'SESSION_TARGET_CONFLICT')
            return await finish_maya_delivery(row, values['save_path'], values['verified_sha256'])
        return await submit(call.api_id, values, row=row, version=version, binding=workspace,
                            detail=detail, operation_key=operation_key)

    if tool == 'save_scene':
        async def save(session_id: str, call: Call, expected_catalog_version: str | None = None,
                       detail: bool = False, workspace: Workspace | None = None,
                       operation_key: Annotated[str | None, Field(pattern=KEY_PATTERN, description=KEY_HELP)] = None) -> dict:
            if wrong_service := wrong_key_service(operation_key):
                return wrong_service
            result = await execute(session_id, call, expected_catalog_version, True, workspace, operation_key)
            if operation_key is not None:
                result = {**result, **key_identity(operation_key)}
            heading = save_title(call.api_id, call.params) if call.api_id in {
                'maya.asset.save_scene', 'blender.asset.save_scene'} else TOOL_TITLES['save_scene']
            return validated_receipt(project_result(with_display(validated_receipt(expose_unknown(result)), fallback=heading), detail))
        return save

    async def unkeyed(session_id: str, call: Call, expected_catalog_version: str | None = None,
                      detail: bool = False, workspace: Workspace | None = None) -> dict:
        return await execute(session_id, call, expected_catalog_version, detail, workspace)

    return unkeyed


def scoped_pipeline_call(tool, fixed_id=None):
    async def execute(call: Call, workspace: Workspace | None = None,
                      expected_catalog_version: str | None = None, detail: bool = False) -> dict:
        try:
            _, values, version = checked(tool, call, expected_catalog_version)
        except ApiContractError as exc:
            return rejected(exc, call.api_id)
        return await submit(call.api_id, values, binding=workspace, version=version, detail=detail)

    async def fixed(params: dict, workspace: Workspace | None = None,
                    expected_catalog_version: str | None = None, detail: bool = False) -> dict:
        if fixed_id == 'pipeline.workspace.relocate':
            mode = {'preview_relocation': 'preview', 'relocate_workspace': 'apply', 'recover_relocation': 'reconcile'}[tool]
            if 'mode' in params and params['mode'] != mode:
                return blocked(f'{tool} requires relocation mode {mode}')
            params = dict(params, mode=mode)
        return await execute(Call(api_id=fixed_id, params=params), workspace, expected_catalog_version, detail)
    return fixed if fixed_id else execute


async def inspect_current_scene() -> dict:
    try:
        selection = await lifecycle.run_sync(session_targets.current_maya_selection)
    except (ApiContractError, OSError) as exc:
        return rejected(exc)
    return await scoped_session_call('inspect_scene')(
        selection['session_id'], Call(api_id='maya.asset.maya_get_scene_info'), detail=True)


async def list_sessions(host: Literal['all', 'maya', 'blender', 'ue'] = 'all') -> dict:
    if shared_selection()[0]:
        if host not in ('all', 'maya'):
            return blocked_tool()
        host = 'maya'
    sessions = await lifecycle.run_sync(session_targets.inventory, host)
    visible = session_targets.visible_sessions(sessions)
    options = [row for row in visible if row.get('state') in {'LIVE', 'PORT_LISTENING'}]
    result = {'status': 'SUCCESS', 'sessions': visible}
    if host == 'maya' or any(row['host'] == 'maya' for row in options) or (host == 'all' and shared_selection()[0]):
        result['selection'] = session_targets.maya_selection(sessions)
    elif len(options) > 1:
        result['selection'] = {
            'status': 'MULTIPLE_LIVE_SESSIONS',
            'summary': '发现多个可用会话。按用户明确的工单或工作区匹配唯一会话；仍有多个同等候选时先核对，勿按顺序猜。',
            'binding_fields': ['host', 'project', 'workspace_id', 'session_id'],
        }
    return result


async def get_session(session_id: str) -> dict:
    try:
        row = await selected(session_id, observing=True)
    except (ApiContractError, OSError) as exc:
        return blocked(exc, 'SESSION_UNAVAILABLE')
    return {'status': 'ERROR' if row.get('exit_status') == 'ERROR' else 'SUCCESS', 'session': row}


async def read_maya_output(session_id: str = Field(min_length=1, max_length=256),
                           severity: Literal['all', 'warning', 'error'] = 'all',
                           since_minutes: int = Field(60, ge=1, le=10080),
                           limit: int = Field(20, ge=1, le=50),
                           message_type: MayaMessageType = 'all') -> dict:
    from cgi_pipeline.hosts.maya.output_log import OutputLog
    from cgi_pipeline.server.maya_output_monitor import LOG_PATH
    try:
        if shared_selection()[0]:
            await selected(session_id, 'maya', observing=True)
        return await lifecycle.run_sync(OutputLog(LOG_PATH).read, session_id,
                                        severity=severity, message_type=message_type,
                                        since_minutes=since_minutes, limit=limit)
    except ApiContractError as exc:
        return rejected(exc)
    except (sqlite3.Error, OSError):
        return {'status': 'ERROR', 'error_code': 'MAYA_OUTPUT_UNAVAILABLE',
                'error': 'The local Maya output log could not be read.'}


async def inspect_runtime(project: str = '', workspace_id: str = '') -> dict:
    from cgi_pipeline.core.runtime_control import RuntimeControl
    data = await lifecycle.run_sync(RuntimeControl().status, {'project': project, 'workspace_id': workspace_id},
                                    maintenance=False)
    return {'status': 'SUCCESS', **data}


async def start_session(host: Host, workspace: Workspace, kind: Literal['resident', 'gui'] = 'resident',
                        uproject: str = '', approved_packages: list[str] | None = None) -> dict:
    if kind == 'gui' and (host != 'maya' or uproject):
        return blocked('The isolated GUI launcher supports Maya')
    if kind == 'resident' and (approved_packages or (uproject and host != 'ue')):
        return blocked('approved_packages targets GUI Maya; uproject targets UE')
    api_id = 'pipeline.gui_session.manage' if kind == 'gui' else 'pipeline.runtime.start'
    values = ({'action': 'start', 'approved_packages': approved_packages or []} if kind == 'gui'
              else {'host': host, 'uproject': uproject})
    result = await submit(api_id, values, binding=workspace)
    out = result.get('output') or (result.get('receipt') or {}).get('output') or {}
    if result.get('status') == 'SUCCESS':
        project = workspace.workspace_project or workspace.project
        if kind == 'gui' and out.get('session_id'):
            result['session_id'] = session_targets.gui_id(project, result['workspace_id'], out['session_id'])
            result['session_state'] = out['state']  # GUI creation and port readiness are distinct.
        elif out.get('worker_id'):
            result['session_id'] = session_targets.resident_id(out, out['worker_id'])
            result['session_state'] = 'LIVE'
    return result


async def finish_maya_delivery(row, path, digest):
    from cgi_pipeline.core.maya_delivery import verify_file
    try:
        proof = await lifecycle.run_sync(verify_file, path, digest)
    except (ValueError, OSError) as exc:
        return blocked(exc, 'DELIVERY_NOT_VERIFIED')
    if row['kind'] == 'external':
        return {'status': 'SUCCESS', 'session_disposition': 'external_preserved', **proof}
    return await stop_owned(row, False, {'delivery_path': path, 'verified_sha256': digest})


async def stop_session(session_id: str, discard: bool = False) -> dict:
    try:
        row = await selected(session_id, stopping=True)
    except (ApiContractError, OSError) as exc:
        return rejected(exc, fallback='SESSION_UNAVAILABLE')
    if row['kind'] == 'external':
        return blocked('The selected foreground process is not owned by CGI', 'SESSION_NOT_OWNED')
    return await stop_owned(row, discard, {})


async def stop_owned(row, discard, delivery):
    if row['kind'] == 'gui':
        return await submit('pipeline.gui_session.manage', {'action': 'stop', 'discard': discard, **delivery,
                            'session_id': row['gui_session_id']},
                            binding=Workspace(workspace_project=row['project'], workspace_id=row['workspace_id']))
    values = {key: row[key] for key in ('project', 'workspace_id', 'runtime_id', 'generation', 'host', 'worker_id')}
    return await submit('pipeline.runtime.stop', dict(values, discard=discard, **delivery))


async def release_workspace(owner: RuntimeOwner, discard: bool = False) -> dict:
    return await submit('pipeline.runtime.release', dict(owner.model_dump(), discard=discard))


async def maintain_runtime(project: str = '', workspace_id: str = '') -> dict:
    return await submit('pipeline.runtime.status', {'project': project, 'workspace_id': workspace_id})


async def reconcile_session(session_id: str) -> dict:
    try:
        row = await selected(session_id, stopping=True)
    except (ApiContractError, OSError) as exc:
        return rejected(exc, fallback='SESSION_UNAVAILABLE')
    if row['kind'] != 'gui':
        return blocked('Reconciliation here requires a managed GUI session')
    return await submit('pipeline.gui_session.manage', {'action': 'reconcile', 'session_id': row['gui_session_id']},
                        binding=Workspace(workspace_id=row['workspace_id'], workspace_project=row['project']))


async def edit_scene(session_id: str, calls: list[Call] = Field(min_length=1, max_length=MAX_BATCH_CALLS),
                     stop_on_error: bool = True, expected_catalog_version: str | None = None,
                     detail: bool = False, workspace: Workspace | None = None) -> dict:
    try:
        validated = [checked('edit_scene', call, expected_catalog_version) for call in calls]
        host = validated[0][0]['executor']
        if any(spec['executor'] != host for spec, _, _ in validated):
            raise ApiContractError('All edits must target the same DCC')
        row = await selected(session_id, host)
    except (ApiContractError, OSError) as exc:
        return rejected(exc)
    version = validated[0][2]
    if len(calls) == 1:
        return await submit(calls[0].api_id, validated[0][1], row=row, binding=workspace,
                            version=version, detail=detail)
    try:
        fields = workspace_fields(workspace, row)
    except WorkspaceConflict as exc:
        return rejected(exc)
    foreground = row['kind'] != 'resident' or host == 'ue'
    if foreground and host != 'maya':
        return blocked('Native foreground batches are currently supported only by Maya', 'BATCH_FOREGROUND_UNSUPPORTED')
    model = ExecuteBatchInput(calls=[{'api_id': spec['api_id'], 'params': values} for spec, values, _ in validated],
                              execution_mode='foreground' if foreground else 'background',
                              foreground_port=row.get('port') if foreground else None, atomic=stop_on_error,
                              expected_catalog_version=version, detail=detail, **fields)
    model._session_ref = row
    return await execute_batch_tool(model)


async def run_script(session_id: str, code: str, description: str = '', detail: bool = False,
                     timeout_seconds: float | None = None, expected_catalog_version: str | None = None,
                     workspace: Workspace | None = None) -> dict:
    try:
        row = await selected(session_id)
        api_id = {'maya': 'maya.asset.exec_code', 'blender': 'blender.asset.blender_exec_code',
                  'ue': 'ue.editor.python.execute'}[row['host']]
        values = {'code': code, 'description': description}
        if timeout_seconds is not None:
            if row['host'] != 'ue':
                raise ApiContractError('timeout_seconds is supported by the UE bridge')
            values['timeout_seconds'] = timeout_seconds
        _, values, version = checked('run_script', Call(api_id=api_id, params=values), expected_catalog_version)
    except (ApiContractError, OSError) as exc:
        return rejected(exc)
    result = await submit(api_id, values, row=row, binding=workspace, version=version, detail=detail)
    receipt = result.get('detail') or result.get('receipt') or result
    output = receipt.get('output', {}) if isinstance(receipt, dict) else {}
    accepted = output.get('result')
    if (row['host'] == 'maya' and result.get('status') == 'SUCCESS' and isinstance(accepted, dict)
            and accepted.get('cgi_finish_task') is True and accepted.get('status') == 'REOPEN_VERIFIED'
            and accepted.get('failures') == {}):
        finish = await finish_maya_delivery(row, accepted.get('file', ''), accepted.get('file_sha256', ''))
        result['session_finish'] = finish
        if finish.get('status') != 'SUCCESS':
            result.update(status=finish.get('status', 'ERROR'), error=finish.get('error', ''),
                          error_code=finish.get('error_code', ''), acceptance_task_id=result.get('task_id'),
                          task_id=finish.get('task_id') or result.get('task_id'))
    return result


async def invoke_editor(session_id: str, method: str, arguments: dict | None = None,
                        timeout_seconds: float = 120, detail: bool = False,
                        expected_catalog_version: str | None = None) -> dict:
    try:
        row = await selected(session_id, 'ue')
        call = Call(api_id='ue.editor.action.invoke', params={'method': method, 'arguments': arguments or {},
                                                              'timeout_seconds': timeout_seconds})
        _, values, version = checked('invoke_editor', call, expected_catalog_version)
    except (ApiContractError, OSError) as exc:
        return rejected(exc)
    return await submit(call.api_id, values, row=row, version=version, detail=detail)


def register_scoped_tools(mcp):
    functions = dict(list_sessions=list_sessions, get_session=get_session, read_maya_output=read_maya_output,
                     inspect_runtime=inspect_runtime, inspect_current_scene=inspect_current_scene,
                     start_session=start_session, stop_session=stop_session,
                     release_workspace=release_workspace, maintain_runtime=maintain_runtime,
                     reconcile_session=reconcile_session, edit_scene=edit_scene, run_script=run_script,
                     invoke_editor=invoke_editor, run_workflow=execute_workflow_tool)
    for tool in ('inspect_scene', 'import_asset', 'export_asset', 'build_asset', 'open_scene', 'save_scene', 'capture_view'):
        functions[tool] = scoped_session_call(tool)
    for tool, api_id in [('compare_data', None), ('inspect_files', None), ('write_files', None), ('capture_window', 'pipeline.window.capture'),
                         ('list_windows', 'pipeline.window.discover'), ('adopt_workspace', 'pipeline.workspace.adopt'),
                         ('preview_relocation', 'pipeline.workspace.relocate'), ('recover_relocation', 'pipeline.workspace.relocate'),
                         ('relocate_workspace', 'pipeline.workspace.relocate')]:
        functions[tool] = scoped_pipeline_call(tool, api_id)
    for name, function in functions.items():
        read = name in ('list_sessions', 'get_session', 'read_maya_output', 'inspect_runtime',
                        'inspect_current_scene', 'inspect_scene', 'inspect_files', 'compare_data', 'list_windows')
        output = {"output_schema": OPERATION_RECEIPT_SCHEMA} if name in ("save_scene", "run_workflow") else {}
        mcp.tool(name=name, title=TOOL_TITLES[name], description=SCOPED_TOOLS[name][1],
                 annotations={'title': TOOL_TITLES[name], 'readOnlyHint': read, 'destructiveHint': not read,
                              'idempotentHint': read, 'openWorldHint': not read}, **output)(function)
