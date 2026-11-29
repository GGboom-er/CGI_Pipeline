"""The four read-only public MCP tools for CGI discovery and recovery."""

from __future__ import annotations

from typing import Annotated
from pydantic import Field

from cgi_pipeline.server.http_lifecycle import lifecycle
from cgi_pipeline.server.host_context import authenticated_connection, shared_selection

from cgi_pipeline.contracts import Access, Effect, ExecutionMode, Executor, Mode, Surface
from cgi_pipeline.server.internals import AUDIT_DIR, get_task_result
from cgi_pipeline.server.models import TaskQueryInput
from cgi_pipeline.server.operation_display import with_display
from cgi_pipeline.server.public_surface import SCOPED_TOOLS, TOOL_TITLES
from cgi_pipeline.server.receipt_contract import OPERATION_RECEIPT_SCHEMA, expose_unknown, uncertain_receipt, validated_receipt
from cgi_pipeline.server.receipt_view import project_result
from cgi_pipeline.server.scope_routes import variants
from cgi_pipeline.server.shared_profile import MAYA_READ_APIS, blocked_tool
from cgi_pipeline.server.shared_receipts import receipt_unavailable
from cgi_pipeline.server.scoped_templates import scoped_templates


def _missing_api_next_call(api_id):
    from cgi_pipeline.catalog import list_capabilities

    prefix, _, _ = api_id.partition(".")
    tail = api_id.rsplit(".", 1)[-1]
    filters = {"executor": prefix} if prefix in {"maya", "blender", "ue", "pipeline"} else {}
    if tail in SCOPED_TOOLS:
        candidates = [spec["api_id"] for spec in list_capabilities(**filters)
                      if any(tool == tail for tool, _ in variants(spec))]
        if len(candidates) == 1:
            return {"tool": "api_help", "arguments": {"api_id": candidates[0]}}
        filters["tool"] = tail
    elif tail and len(tail) <= 80:
        filters["search"] = tail
    return {"tool": "list_apis", "arguments": {**filters, "limit": 8}}


def register_readonly_tools(mcp):
    """Register catalog discovery, help, task recovery, and workflow listing."""

    @mcp.tool(
        name="list_apis",
        title=TOOL_TITLES["list_apis"],
        annotations={
            "title": TOOL_TITLES["list_apis"],
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def list_apis_tool(
        tool: Annotated[str | None, Field(description='MCP tool name, for example save_scene.')] = None,
        executor: Executor | None = None,
        capability: str | None = None,
        operation: str | None = None,
        stages: list[str] | None = None,
        targets: list[str] | None = None,
        access: Access | None = None,
        surfaces: list[Surface] | None = None,
        execution_modes: list[ExecutionMode] | None = None,
        modes: list[Mode] | None = None,
        effects: list[Effect] | None = None,
        search: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict:
        """Filter and page the concise API catalog without starting a DCC."""
        from cgi_pipeline.catalog import catalog_version, page_capabilities

        shared, _ = shared_selection()
        if shared and tool not in (None, 'inspect_scene'):
            return blocked_tool()
        try:
            page = page_capabilities(
                tool=tool, executor=executor,
                capability=capability,
                operation=operation,
                stages=stages,
                targets=targets,
                access=access,
                surfaces=surfaces,
                execution_modes=execution_modes,
                modes=modes,
                effects=effects,
                search=search,
                limit=limit,
                cursor=cursor,
                **({'api_ids': MAYA_READ_APIS} if shared else {}),
            )
        except ValueError as exc:
            return {
                "status": "ERROR",
                "error_code": "INVALID_CATALOG_QUERY",
                "error": str(exc),
                "total": 0,
                "catalog_version": catalog_version(),
                "next_cursor": None,
                "apis": [],
                "recovery_hint": "Correct the filters/limit, or restart pagination without cursor.",
            }
        rows = page["apis"]
        return {
            "total": page["total"],
            "catalog_version": page["catalog_version"],
            "next_cursor": page["next_cursor"],
            "apis": [
                {
                    "api_id": row["api_id"],
                    "access": row["access"],
                    "modes": row["modes"],
                    "tools": sorted({name for name, _ in variants(row)}),
                    "summary": row.get("help", {}).get("summary", ""),
                }
                for row in rows
            ],
            "usage": (
                "Rows are a selection index; filter by facets instead of reading them. "
                "For an unknown API, read api_help once for effects, inputs, verification "
                "and scoped_calls. For a known contract, call its scoped tool with "
                "expected_catalog_version."
            ),
        }

    @mcp.tool(
        name="api_help",
        title=TOOL_TITLES["api_help"],
        annotations={
            "title": TOOL_TITLES["api_help"],
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def api_help_tool(api_id: Annotated[str, Field(
        description="Exact catalog API id from list_apis, for example maya.asset.save_scene."
    )]) -> dict:
        """Read one API contract by catalog id. For a tool name such as save_scene, use list_apis(tool=...) first."""
        from cgi_pipeline.catalog import capability_help_with_version

        if shared_selection()[0] and api_id not in MAYA_READ_APIS:
            return blocked_tool()
        try:
            spec, version = capability_help_with_version(api_id)
            scoped = scoped_templates(spec, version)
            return {
                "catalog_version": version,
                **spec,
                "scoped_calls": scoped,
                "mcp_call_template": scoped[0],
            }
        except KeyError as exc:
            return {
                "status": "ERROR",
                "error_code": "API_NOT_FOUND",
                "error": str(exc),
                "next_call": _missing_api_next_call(api_id),
                "recovery_hint": "Follow next_call to find the registered API and confirm its call template.",
            }

    @mcp.tool(
        name="get_task_result",
        title=TOOL_TITLES["get_task_result"],
        output_schema=OPERATION_RECEIPT_SCHEMA,
        annotations={
            "title": TOOL_TITLES["get_task_result"],
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def get_task_result_tool(params: Annotated[TaskQueryInput, Field(
        description='Wrap the original task_id or operation_key and any detail/wait_sec options inside params.'
    )]) -> dict:
        """Read the original CGI Maya/Blender/UE operation or workflow receipt.
        A cgi- key goes directly here as params.operation_key; keep its exact value.
        Put all options inside params, e.g. {"params":{"task_id":"api-…","detail":true}}.
        If a scene save or workflow disconnected and the caller kept an operation
        key, use params.operation_key here, even if they have no task id. New
        CGI keys use cgi-. Legacy keys remain queryable. A brain- key belongs to
        Brain and is rejected before CGI looks up any task.
        This lookup never resubmits. By default it waits for a terminal state
        up to a client-safe cap (wait_sec=0 reads the current state),
        so one call replaces client polling. Results over 4 KiB are summarized
        (status, artifacts, errors, small output fields, receipt_ref); detail=True
        returns the full result. In full results, terminal receipt or step_receipts
        contain complete API data within a shared 64 KiB inline budget; a nested
        receipt_ref gives audit_path and zero-based parsed entry_index for larger
        data; read that original JSONL entry's detail, not the clipped display log.
        For a nested foreground batch, result_index selects detail.results[result_index].
        batch contains completion counts, atomic policy and Maya undo outcome.
        rolled_back does not cover files or other non-undoable side effects. Workflow
        terminals also include steps, outputs, report, and post-compare summary.
        """
        from cgi_pipeline.core.task_status import is_terminal
        from cgi_pipeline.server import operation_keys

        shared, _ = shared_selection()
        connection = authenticated_connection() if shared else None

        async def authorized(task_id):
            return await operation_keys.can_recover_shared(task_id, connection, AUDIT_DIR)

        async def read_result(task_id):
            result = await lifecycle.run_sync(get_task_result, task_id)
            status = result.get("status", "")
            # Unknown ids return immediately. A recorded admission can lack an audit until dispatch.
            if (params.wait_sec != 0 and not is_terminal(status) and status not in ("NOT_FOUND", "UNKNOWN")
                    and not ("dispatched" in result and result["dispatched"] is None)):
                from cgi_pipeline.server.tools_operations import _wait_for_task
                result = await _wait_for_task(task_id, params.wait_sec, 0.5)
            return result

        if params.operation_key is not None:
            result = await operation_keys.recover(params.operation_key, read_result,
                                                   authorized=authorized if shared else None)
        elif shared and not await authorized(params.task_id):
            result = receipt_unavailable()
        else:
            result = await read_result(params.task_id)
            if shared and result['status'] in ('NOT_FOUND', 'UNKNOWN'):
                result = uncertain_receipt('WORKFLOW_RECEIPT_PENDING', '已找到原工作流，当前回执还不能确认终态。',
                                           task_id=params.task_id)
        return validated_receipt(project_result(with_display(validated_receipt(expose_unknown(result))), params.detail))

    @mcp.tool(
        name="list_workflows",
        title=TOOL_TITLES["list_workflows"],
        annotations={
            "title": TOOL_TITLES["list_workflows"],
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def list_workflows_tool() -> dict:
        """Look up a named CGI workflow and its input template without starting a DCC. If work_order requires selection, show its summary and wait for host selection before submitting. For a bound work order, use the returned parameters."""
        from cgi_pipeline.core.workflow_engine import list_workflows
        from cgi_pipeline.server.workflow_admission import current_work_order

        workflows = list_workflows()
        order = await current_work_order()
        if order is None:
            return {"count": len(workflows), "workflows": workflows}
        connection = authenticated_connection()
        if connection:
            workflows = [workflow for workflow in workflows if connection.workflow(workflow['workflow_id'])]
        for workflow in workflows:
            template = workflow['mcp_call_template']
            if order['status'] == 'BOUND':
                args = template['arguments']['params']
                args.update(order['arguments'])
                if connection:
                    grant = connection.workflow(workflow['workflow_id'])
                    args.update(asset_name=order['asset_name'], source_path=grant.source_path,
                                extra_params=grant.extra_params)
                    template['requires_binding'] = []
                    template['binding_rule'] = '仅可使用本次获准的工单、原件和选项。'
            else:
                template.pop('arguments')
                template['binding_rule'] = order['summary']
        return {"count": len(workflows), "workflows": workflows,
                "work_order": {key: value for key, value in order.items() if key != 'error_code'}}
