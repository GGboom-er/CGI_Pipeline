"""Select workflow workspaces before any keyed write or queue admission."""

import json
from pathlib import Path

from cgi_pipeline.core.workspace import WorkspaceError, read_existing_work_order
from cgi_pipeline.server.host_context import authenticated_connection, shared_selection, work_order_context
from cgi_pipeline.server.http_lifecycle import lifecycle
from cgi_pipeline.server.receipt_contract import key_identity


def _action_needed(code, summary):
    return {'status': 'SELECTION_REQUIRED', 'error_code': code, 'summary': summary}


async def current_work_order():
    """The read-only workflow lookup and write guard use the same evidence."""
    strict, selected = work_order_context()
    if not strict:
        return None
    if selected is None:
        return _action_needed(
            'WORK_ORDER_CONFIRMATION_REQUIRED',
            '这次对话还没有选定工单。请在宿主中选择项目和已登记的工单，再执行工作流。',
        )
    try:
        record = await lifecycle.run_sync(read_existing_work_order, selected.workspace_id,
                                          selected.workspace_project, selected.business_task_id or '')
    except (WorkspaceError, OSError, ValueError):
        return _action_needed(
            'WORK_ORDER_BINDING_UNAVAILABLE',
            '先前选定的工单已不可用。请在宿主重新选择项目和已登记的工单。',
        )
    arguments = {key: getattr(selected, key) for key in ('project', 'workspace_project', 'workspace_id')}
    arguments['business_task_id'] = record['business_task_id']
    return {
        'status': 'BOUND',
        'label': f"{record['business_task_id']}《{record['asset_name']}》",
        'summary': '已从宿主核到本次工单。执行时使用本次查到的工单参数。',
        'arguments': arguments,
        **({'asset_name': record['asset_name']} if shared_selection()[0] else {}),
    }


async def bind_workflow(params):
    order = await current_work_order()
    if order is None:
        return params, None
    if order['status'] == 'BOUND':
        verified = {**order['arguments']}
        if 'asset_name' in order:
            verified['asset_name'] = order['asset_name']
        if all(getattr(params, key) == value for key, value in verified.items() if key in params.model_fields_set):
            connection = authenticated_connection()
            if connection is None:
                return params.model_copy(update=verified), None
            grant = connection.workflow(params.workflow_id)
            if not grant:
                order = _action_needed('WORKFLOW_NOT_AUTHORIZED', '当前共享连接尚未获准执行这项工作流。')
            elif not _matches_input(grant, params):
                order = _action_needed(
                    'WORKFLOW_INPUT_NOT_AUTHORIZED',
                    '原件、选项或场景动作超出本次工作流授权。请按宿主确认的输入重新核对。',
                )
            else:
                return params.model_copy(update=verified), None
        else:
            order = _action_needed(
                'WORK_ORDER_BINDING_CONFLICT',
                '请求中的工单、项目或资产与宿主选定的工单不一致。请核对当前工单后重新确认。',
            )
    return params, {
        'status': 'BLOCKED', 'business_status': 'BLOCKED', 'terminal': True,
        'workflow_id': params.workflow_id, 'dispatched': False,
        'error_code': order['error_code'], 'error': order['summary'],
        **(key_identity(params.operation_key) if params.operation_key is not None else {}),
    }


def _matches_input(grant, params):
    if (params.scene_action != 'continue' or bool(grant.source_path) != bool(params.source_path)
            or grant.source_path and Path(grant.source_path) != Path(params.source_path)):
        return False
    try:
        return json.dumps(grant.extra_params, sort_keys=True, allow_nan=False) == json.dumps(
            params.extra_params or {}, sort_keys=True, allow_nan=False,
        )
    except (TypeError, ValueError):
        return False
