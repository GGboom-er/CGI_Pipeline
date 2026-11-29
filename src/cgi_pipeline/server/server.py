# cgi_pipeline/server/server.py
# ── CGI Pipeline MCP Server ──
# 基于 Anthropic mcp-builder 官方规范
#
# 架构拆分：
#   models.py          — Pydantic Input Models
#   internals.py       — Celery 提交、审计读取、Worker 管理
#   tools_readonly.py  — 只读 Tools（查询类）
#   tools_operations.py — 操作 Tools（修改场景/执行任务）
#   server.py          — FastMCP 初始化 + 注册入口（本文件）
#
# 命名规范：cgi_pipeline_mcp（snake_case + _mcp 后缀）
# Tool 前缀：maya_（预留 blender_/houdini_ 扩展）
# 输入校验：Pydantic BaseModel + ConfigDict
# 注解标准：readOnlyHint / destructiveHint / idempotentHint / openWorldHint

import os
import json
import sys
from pathlib import Path
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.server.lifespan import lifespan
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError
from cgi_pipeline.paths import REPOSITORY_ROOT

load_dotenv(REPOSITORY_ROOT / '.env')

# ── 常量 ──
PROJECT_ROOT = REPOSITORY_ROOT

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cgi_pipeline.catalog import list_capabilities
from cgi_pipeline.core.path_guard import describe_protected_roots
from cgi_pipeline.core.task_status import is_failure
from cgi_pipeline.server.host_context import configured_http_verifier, shared_selection
from cgi_pipeline.server.mcp_audit import build_mcp_audit
from cgi_pipeline.server.public_surface import render_public_tool_routes
from cgi_pipeline.server.shared_profile import TOOLS, blocked_tool
from cgi_pipeline.server.models import TaskQueryInput
from cgi_pipeline.server.receipt_contract import recovery_call


def _misplaced_query_options(arguments):
    """Describe the exact read-only retry for a known request-envelope mistake."""
    options = arguments.keys() - {'params'}
    params = arguments.get('params')
    if not isinstance(params, dict) or not options or not options <= {'detail', 'wait_sec'} or options & params.keys():
        return None
    try:
        query = TaskQueryInput.model_validate({**params, **{key: arguments[key] for key in options}})
    except ValidationError:
        return None
    return {'status': 'ERROR', 'error_code': 'TASK_QUERY_OPTIONS_NESTING', 'dispatched': False,
            'error': 'Put detail and wait_sec inside params with the original task_id or operation_key.',
            'next_call': recovery_call(**query.model_dump(exclude_unset=True, exclude_none=True))}


class PipelineMCP(FastMCP):
    """Preserve business receipts while marking terminal failures at transport exit.

    FastMCP 3.2 converts dict returns to content/structuredContent without an
    error flag. Keep this SDK-specific adaptation here, outside business owners
    and audit middleware; real Client tests guard its serialization contract.
    """

    async def list_tools(self, *, run_middleware=True):
        tools = await super().list_tools(run_middleware=run_middleware)
        return [tool for tool in tools if tool.name in TOOLS] if shared_selection()[0] else tools

    async def _call_tool_mcp(self, key, arguments):
        if shared_selection()[0] and key not in TOOLS:
            rejection = blocked_tool()
            return CallToolResult(isError=True, structuredContent=rejection,
                                  content=[TextContent(type='text', text=json.dumps(rejection, ensure_ascii=False))])
        try:
            result = await super()._call_tool_mcp(key, arguments)
        except ValidationError:
            if key != 'get_task_result' or not (correction := _misplaced_query_options(arguments)):
                raise
            return CallToolResult(isError=True, structuredContent=correction,
                                  content=[TextContent(type='text', text=json.dumps(correction))])
        if isinstance(result, tuple):
            result = CallToolResult(content=result[0], structuredContent=result[1])
        if isinstance(result, CallToolResult):
            receipt = result.structuredContent
            # Explicit terminal failures only: PARTIAL, attention and running
            # states retain their own meaning; nested step errors are not the
            # overall operation status.
            status = receipt.get("status") if isinstance(receipt, dict) else None
            if is_failure(status):
                result = result.model_copy(update={"isError": True})
        return result


# ══════════════════════════════════════════════════
# Instructions 动态生成（英文路由决策树优先）
# ══════════════════════════════════════════════════

def _build_instructions() -> str:
    """Shared routing/safety contract; tool descriptions supply only their own delta."""
    # Claude Code reads only the first 4096 characters: the safety boundary
    # leads and the total stays within 3500. Moved details live in README
    # 「快速使用」 or the owning API's api_help.
    protected_roots = ', '.join(describe_protected_roots())

    return (
        "CGI Pipeline for Maya, Blender and Unreal Editor. Safety boundary: "
        f"protected roots {protected_roots} (backslash forms included); protected paths remain read-only in every mode. "
        "Never save over, rename, move or delete production assets there; stage copies into registered "
        "workspaces. Use only this registered transport; never bypass it with client-side raw "
        "socket, subprocess or commandPort connections. Path guards are cooperative checks, not "
        "operating-system isolation for arbitrary Python.\n\n"
        "Maya current scene overview: call CGI inspect_current_scene with no arguments. "
        "For other open scene actions, start with CGI list_sessions to bind the exact session. "
        "If multiple Maya sessions are unbound, ask for host selection. "
        "For a named CGI workflow, use list_workflows. If work_order needs selection, present its summary before requesting a write. "
        "A cgi- key goes straight to CGI get_task_result with params.operation_key. Never submit it again. "
        "cgi-pipeline-operator is an optional host skill. "
        "Find APIs by DCC/action via list_apis; use api_help for a known ID's scoped contract.\n"
        f"{render_public_tool_routes()}\n\n"
        "Calls wait by default, capped below the client tool timeout. PROGRESS keeps the task_id: call get_task_result, "
        "which waits server-side; do not poll in a loop, and do not resubmit after a client timeout. Results over 4 KiB "
        "return a summary with receipt_ref. Use display for the user-facing title, outcome and evidence; "
        "keep machine IDs available for recovery. PARTIAL means some work is incomplete. "
        "HTTP_DRAINING with submitted=false was not accepted; retry after the frontend resumes.\n"
        "Independent sessions and outputs may share the same workspace concurrently. "
        "Foreground calls operate the selected session's existing scene; workspace_id links receipts. "
        "Use the scoped template with the exact session_id and expected_catalog_version.\n"
        "Background initialization stages explicit source inputs. Inspect/preview needs an existing or explicitly opened scene. "
        "scene_action=continue keeps the resident unsaved scene; if its owner is lost, open a saved source (APIs are "
        "never replayed). Saving is a separate API (save_scene api_help).\n"
        "Temporary workflows can run concurrently in the same workspace; resident calls share one scene "
        "and run serially per runtime. Duplicate operation delivery is fenced separately. "
        "Retain runtime_id/generation. pipeline.runtime.status/release need no free lane; see api_help.\n"
        "project selects business rules; workspace_project selects storage, defaulting to project. Reuse the recorded "
        "workspace_project; new classified asset tasks use project/flow (for example ysj/proxyRig), unclassified tasks "
        "use default. Retain workspace_id. For ysj/rig_update asset workspaces, start with stage_scene api_help. "
        "Sandbox creation rules and status codes: README 快速使用.\n"
        "The MCP surface is registry-controlled; use API/workflow metadata for operation details."
    )


# ══════════════════════════════════════════════════
# 初始化 MCP Server
# ══════════════════════════════════════════════════

@lifespan
async def _server_lifespan(_server):
    # MCP connections are lightweight frontends. Runtime startup is lazy at the
    # first execution request; closing any frontend must not stop shared work.
    from cgi_pipeline.core.service_manager import share_worker_runtime
    await __import__('asyncio').to_thread(share_worker_runtime)
    yield {}

mcp = PipelineMCP(
    name="cgi_pipeline_mcp",
    instructions=_build_instructions(),
    lifespan=_server_lifespan,
    auth=configured_http_verifier(),
)
mcp.add_middleware(build_mcp_audit(PROJECT_ROOT))


# ══════════════════════════════════════════════════
# 注册所有 Tools
# ══════════════════════════════════════════════════

from cgi_pipeline.server.tools_readonly import register_readonly_tools
from cgi_pipeline.server.tools_scoped import register_scoped_tools

register_readonly_tools(mcp)
register_scoped_tools(mcp)

# ── AI 工具面精简(2026-07-11):只暴露控制/派发/查询/调试按钮 ──
# 白名单单一真相源在 tools_operations.EXPOSED_TOOLS;startup 与 reload 共用同一 prune。
import asyncio as _asyncio
from cgi_pipeline.server.tools_operations import prune_tools_to_whitelist as _prune

try:
    _asyncio.run(_prune(mcp))
except RuntimeError:
    _loop = _asyncio.new_event_loop()
    _loop.run_until_complete(_prune(mcp))
    _loop.close()
except Exception as _e:
    import logging as _logging
    _logging.getLogger(__name__).warning("工具面剪枝失败(不影响功能): %s", _e)


# ══════════════════════════════════════════════════
# 启动入口
# ══════════════════════════════════════════════════

if __name__ == '__main__':
    if '--http' in sys.argv:
        # HTTP is optional; both transports share the same independently managed runtime.
        host = os.getenv('MCP_HOST', '127.0.0.1')
        port = int(os.getenv('MCP_PORT', '8000'))
        print(f'[cgi_pipeline_mcp] Streamable HTTP on http://{host}:{port}/mcp')
        print(f'[cgi_pipeline_mcp] {len(list_capabilities())} APIs registered')
        from cgi_pipeline.server.http_runtime import run_http
        run_http(mcp, host=host, port=port)
    else:
        # stdio 可能由 mcporter 以“一次调用、一个短进程”启动；后台 worker
        # 是跨 MCP 调用复用的独立服务，不能在本次 MCP 进程退出时被误杀。
        mcp.run(transport='stdio')
