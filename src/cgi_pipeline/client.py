"""Lazy network client for CGI's MCP service."""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

from .core.task_status import is_failure


DEFAULT_ENDPOINT = "http://127.0.0.1:8000/mcp"


async def call(tool: str, arguments: Mapping[str, Any] | None = None, *, endpoint: str = DEFAULT_ENDPOINT) -> Any:
    """Call the advertised scoped MCP tool with the arguments from its live schema."""
    from fastmcp import Client
    from fastmcp.exceptions import ToolError
    from mcp.types import TextContent

    async with Client(endpoint) as remote:
        result = await remote.call_tool(tool, dict(arguments or {}), raise_on_error=False)
    if result.is_error:
        receipt = result.structured_content
        # PipelineMCP marks business failures as MCP errors while retaining receipts.
        if isinstance(receipt, dict) and is_failure(receipt.get("status")):
            return receipt
        if result.content and isinstance(result.content[0], TextContent):
            raise ToolError(result.content[0].text)
        raise ToolError(f"Tool {tool!r} returned an error")
    if tool in {"save_scene", "run_workflow", "get_task_result"} and result.structured_content is not None:
        # These tools publish a field schema. FastMCP's .data may be a generated model,
        # while callers of the CGI wrapper have always received the receipt dict.
        return result.structured_content
    if result.data is not None:
        return result.data
    return result.structured_content


def call_sync(*args, **kwargs) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(call(*args, **kwargs))
    raise RuntimeError("call_sync cannot run inside an active event loop; await client.call instead")
