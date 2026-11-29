"""Single source of truth for the approved public MCP facade."""

from __future__ import annotations


PUBLIC_TOOL_ROUTES = {
    "list_apis": "enumerate atomic APIs",
    "api_help": "read one manifest-backed API contract",
    "get_task_result": "recover one submitted API or workflow task",
    "list_workflows": "find registered CGI workflows by their displayed business names and exact input templates",
}

PUBLIC_TOOL_ROLES = {
    "list_apis": "catalog",
    "api_help": "catalog",
    "get_task_result": "task",
    "list_workflows": "workflow",
}

# Shared by registration, discovery and server instructions.
SCOPED_TOOLS = {
    'get_session': ('session', 'Read exact session metadata and recorded GUI exit. This does not select a Maya operation target.'),
    'read_maya_output': ('diagnostics', 'read and filter recent Script Editor output from one Maya session, including user actions'),
    'inspect_runtime': ('runtime', 'read capacity, ownership and versions without maintenance'),
    'list_sessions': ('session', 'Find already-open DCC sessions. For Maya, use selection.session_id when selection.status is BOUND. If several Maya sessions are unbound, stop and ask for a host selection.'),
    'start_session': ('session', 'start or reuse one owned DCC'),
    'stop_session': ('session', 'close one exact owned DCC and verify exit'),
    'release_workspace': ('runtime', 'release the entire workspace runtime'),
    'maintain_runtime': ('runtime', 'reconcile stale runtime ownership and ensure idle cleanup'),
    'reconcile_session': ('runtime', 'record the outcome of a missing managed GUI'),
    'inspect_current_scene': (
        'scene',
        'First call for the current open Maya scene, including the live path (scene.path), unsaved changes '
        '(scene.modified), and mesh and joint counts (statistics.meshes and statistics.joints). Takes no arguments. '
        'Requires one live Maya session or a trusted host selection.',
    ),
    'inspect_scene': ('scene', 'query one existing scene'),
    'edit_scene': ('scene', 'edit one existing scene; one call or an ordered batch'),
    'open_scene': ('scene', 'open a scene in an existing Maya or Blender session'),
    'save_scene': ('scene file', 'save the current scene or a supported snapshot'),
    'import_asset': ('asset', 'read asset data into the selected scene'),
    'export_asset': ('asset', 'write scene data, evidence or reports to files'),
    'build_asset': ('asset', 'execute a registered asset operation with scene and file effects'),
    'compare_data': ('data', 'compare supplied structured data in memory without a DCC or input files'),
    'inspect_files': ('files', 'look up asset files without opening a scene'),
    'write_files': ('files', 'copy, package or write pipeline files without a DCC'),
    'list_windows': ('capture', 'enumerate windows and monitors'),
    'capture_window': ('capture', 'capture one selected window or monitor'),
    'capture_view': ('capture', 'capture a selected DCC view to an image'),
    'adopt_workspace': ('workspace', 'adopt sealed workspace inventory'),
    'preview_relocation': ('workspace', 'inspect a sealed workspace move before commit'),
    'recover_relocation': ('workspace', 'recover one interrupted relocation by its original task_id'),
    'relocate_workspace': ('workspace', 'relocate a sealed idle workspace'),
    'run_script': ('script', 'execute supplied Python in one selected session'),
    'invoke_editor': ('editor bridge', 'invoke a native method on a selected UE bridge'),
    'run_workflow': ('workflow', 'Run a registered CGI workflow using the list_workflows input template for its displayed name. If work_order requires host selection, report the requested information before calling this write tool.'),
}
PUBLIC_TOOL_ROUTES.update({name: item[1] for name, item in SCOPED_TOOLS.items()})
PUBLIC_TOOL_ROLES.update({name: item[0] for name, item in SCOPED_TOOLS.items()})
EXPOSED_TOOLS = frozenset(PUBLIC_TOOL_ROUTES)

TOOL_TITLES = {
    'list_apis': '查找 CGI 操作', 'api_help': '查看 CGI 操作参数',
    'get_task_result': '查回 CGI 操作结果', 'list_workflows': '查找已登记工作流',
    'get_session': '查看指定 DCC 会话', 'read_maya_output': '读取 Maya 输出',
    'inspect_runtime': '查看 CGI 运行状态', 'list_sessions': '查找可用 DCC 会话',
    'start_session': '启动 DCC 会话', 'stop_session': '关闭指定 DCC 会话',
    'release_workspace': '释放工作区运行环境', 'maintain_runtime': '维护 CGI 运行环境',
    'reconcile_session': '核查已丢失的会话', 'inspect_current_scene': '查看当前 Maya 场景总览',
    'inspect_scene': '检查当前场景',
    'edit_scene': '编辑当前场景', 'open_scene': '打开场景文件',
    'save_scene': '保存场景或快照', 'import_asset': '导入资产',
    'export_asset': '导出资产或检查结果', 'build_asset': '执行资产制作操作',
    'compare_data': '对比结构化数据', 'inspect_files': '查找资产文件',
    'write_files': '写入或打包文件', 'list_windows': '查找窗口与显示器',
    'capture_window': '截取指定窗口或显示器', 'capture_view': '截取 DCC 视口',
    'adopt_workspace': '接管已验收工作区', 'preview_relocation': '检查工作区迁移方案',
    'recover_relocation': '查回工作区迁移结果', 'relocate_workspace': '迁移工作区',
    'run_script': '在指定 DCC 会话运行脚本', 'invoke_editor': '调用 Unreal 编辑器功能',
    'run_workflow': '执行已登记工作流',
}


def render_public_tool_routes() -> str:
    return ("Scoped tools: " + ", ".join(SCOPED_TOOLS) + ". Discover via list_apis/api_help or list_workflows; "
            "recover with get_task_result.")
