"""The MCP tool surface exposed by the authenticated shared client."""

TOOLS = frozenset({
    'list_sessions', 'get_session', 'inspect_current_scene', 'inspect_scene',
    'list_apis', 'api_help', 'list_workflows', 'run_workflow', 'get_task_result',
})
MAYA_READ_APIS = frozenset({'maya.asset.maya_get_scene_info', 'maya.scene.selection.get'})


def blocked_tool():
    return {'status': 'BLOCKED', 'dispatched': False, 'error_code': 'SHARED_PROFILE_TOOL_UNAVAILABLE',
            'error': '此共享入口只支持读取选定的 Maya 场景、执行获准工作流和查回该工单的结果。'}
