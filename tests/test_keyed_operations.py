"""Exercise the public schema and first-ack loss with fake dispatch, no DCC process."""
import asyncio
import json
import shutil

import fastmcp
from fastmcp import Client
from jsonschema import Draft202012Validator
import pytest

from cgi_pipeline.client import call
from cgi_pipeline.core import runtime_version, service_manager
from cgi_pipeline.core.runtime_pool import RuntimePoolError
from cgi_pipeline.server import operation_keys, tools_operations, tools_readonly, tools_scoped
from cgi_pipeline.server.receipt_view import SUMMARY_LIMIT_BYTES
from cgi_pipeline.server.server import PipelineMCP


def make_server():
    mcp = PipelineMCP("CGI keyed isolation")
    tools_scoped.register_scoped_tools(mcp)
    tools_readonly.register_readonly_tools(mcp)
    return mcp


def test_public_key_recovers_save_and_workflow(monkeypatch, tmp_path):
    monkeypatch.setattr(operation_keys, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(service_manager, "schedule_audit_cleanup", lambda: None)
    monkeypatch.setattr(tools_scoped, "selected", fake_session)
    calls, states = [], {}

    def save(api_id, payload):
        task_id = payload["task_id"]
        calls.append(("save", task_id))
        return {"status": "SUCCESS", "task_id": task_id, "api_id": api_id, "output": {"saved": True}}

    def workflow(payload):
        task_id = payload["task_id"]
        calls.append(("workflow", task_id))
        return {"status": "SUBMITTED", "task_id": task_id}

    def query(task_id):
        return states.get(task_id, {"status": "NOT_FOUND", "task_id": task_id})

    monkeypatch.setattr(tools_operations, "_submit_api_to_celery", save)
    monkeypatch.setattr(tools_operations, "_submit_workflow", workflow)
    monkeypatch.setattr(tools_operations, "get_task_result", query)
    monkeypatch.setattr(tools_readonly, "get_task_result", query)
    mcp = make_server()

    async def verify():
        save_request = dict(session_id="resident:probe", call={"api_id": "maya.asset.save_scene",
                            "params": {"save_path": "shot.ma"}}, operation_key="cgi-save-0000001")
        workflow_request = {"params": {"workflow_id": "test-workflow", "wait": False,
                                       "operation_key": "flow-0000001"}}

        async with Client(mcp) as first:
            tools = {tool.name: tool for tool in await first.list_tools()}
            assert "operation_key" in tools["save_scene"].inputSchema["properties"]
            assert "operation_key" not in tools["inspect_scene"].inputSchema["properties"]
            for name in ("save_scene", "run_workflow", "get_task_result"):
                schema = tools[name].outputSchema
                Draft202012Validator.check_schema(schema)
                assert schema["properties"]["service"]["const"] == "cgi"
                assert not Draft202012Validator(schema).is_valid({"status": "SUCCESS", "operation_key": "cgi-key-0001"})
            await first.call_tool("save_scene", save_request)
            await first.call_tool("run_workflow", workflow_request)

        async with Client(mcp) as second:
            async def invoke(name, args, *, error=False):
                result = await second.call_tool(name, args, raise_on_error=False)
                assert result.is_error is error
                Draft202012Validator(tools[name].outputSchema).validate(result.structured_content)
                return result.structured_content

            def recovery(key):
                return {"params": {"operation_key": key, "wait_sec": 0}}

            saved = await invoke("get_task_result", recovery("cgi-save-0000001"))
            assert saved["task_id"] == calls[0][1] and saved["business_status"] == "SUCCESS", saved
            assert saved["service"] == "cgi" and saved["operation_key"] == "cgi-save-0000001"
            repeated = await invoke("save_scene", {**save_request, "detail": True})
            assert repeated["task_id"] == saved["task_id"]
            other = {**save_request, "call": {**save_request["call"], "params": {"save_path": "other.ma"}}}
            conflict = await invoke("save_scene", other, error=True)
            assert conflict["error_code"] == "OPERATION_KEY_CONFLICT" and "task_id" not in conflict
            assert conflict["service"] == "cgi" and conflict["operation_key"] == saved["operation_key"]
            unknown = await invoke("get_task_result", recovery("flow-0000001"))
            assert unknown["status"] == "OUTCOME_UNKNOWN" and unknown["task_id"] == calls[1][1]
            assert unknown["next_call"]["arguments"]["params"]["operation_key"] == "flow-0000001"
            identity = unknown["task_id"]
            states[identity] = {"task_id": "wrong-job-100", "status": "SUCCESS"}
            mismatched = await invoke("get_task_result", recovery("flow-0000001"))
            assert mismatched["status"] == "OUTCOME_UNKNOWN" and mismatched["task_id"] == identity
            assert mismatched["error_code"] == "OPERATION_RECEIPT_IDENTITY_MISMATCH"
            states[identity] = {"task_id": identity, "status": "SUCCESS", "business_status": "wrong-type", "dispatched": "maybe"}
            malformed = await invoke("get_task_result", recovery("flow-0000001"))
            assert malformed["status"] == "OUTCOME_UNKNOWN" and malformed["task_id"] == identity
            assert malformed["error_code"] == "RECEIPT_CONTRACT_INVALID"
            assert malformed["next_call"] == unknown["next_call"]
            states[identity] = {
                "task_id": identity, "status": "PARTIAL", "result_saved": True, "dispatched": True,
                "audit_path": "sandbox/audit.jsonl",
                "receipt": {"status": "PARTIAL", "output": {
                    "output_path": "sandbox/result.ma", "large_field": "x" * 10000,
                }},
            }
            finished = await invoke("get_task_result", recovery("flow-0000001"))
            assert finished["business_status"] == "PARTIAL" and finished["result_saved"]
            assert finished["service"] == "cgi" and finished["operation_key"] == "flow-0000001"
            assert finished["dispatched"] is True and finished["audit_path"] == "sandbox/audit.jsonl"
            assert finished["receipt"]["output"]["output_path"] == "sandbox/result.ma"
            assert finished["receipt_ref"]["task_id"] == identity
            assert len(json.dumps(finished, ensure_ascii=False).encode("utf-8")) <= SUMMARY_LIMIT_BYTES
            detail = await invoke("get_task_result", {"params": {**recovery("flow-0000001")["params"], "detail": True}})
            assert detail["receipt"]["output"]["large_field"] == "x" * 10000
            changed_wait = {"params": {**workflow_request["params"], "wait": True}}
            assert (await invoke("run_workflow", changed_wait))["task_id"] == identity

            missing = await invoke("get_task_result", recovery("cgi-missing-0001"), error=True)
            assert missing["status"] == "ERROR" and missing["error_code"] == "OPERATION_NOT_FOUND"
            assert missing["service"] == "cgi" and "task_id" not in missing
            assert len(calls) == 2

        # The project's Python wrapper still returns a dict for existing callers.
        monkeypatch.setattr(fastmcp, "Client", lambda endpoint: Client(mcp))
        assert await call("get_task_result", recovery("cgi-save-0000001")) == saved

    asyncio.run(verify())



def test_foreign_key_and_ambiguous_query_stop_before_lookup_or_dispatch(monkeypatch, tmp_path):
    monkeypatch.setattr(operation_keys, "REPOSITORY_ROOT", tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("Rejected identity reached the operation registry or dispatch")

    monkeypatch.setattr(operation_keys, "_lookup", forbidden)
    monkeypatch.setattr(operation_keys, "_claim", forbidden)
    monkeypatch.setattr(tools_scoped, "selected", forbidden)
    monkeypatch.setattr(tools_operations, "_submit_workflow", forbidden)
    monkeypatch.setattr(tools_readonly, "get_task_result", forbidden)

    async def verify():
        async with Client(make_server()) as client:
            key = "brain-approval-771"
            cases = (
                ("save_scene", {"session_id": "resident:probe", "operation_key": key,
                                "call": {"api_id": "maya.asset.save_scene", "params": {"save_path": "shot.ma"}}}),
                ("run_workflow", {"params": {"workflow_id": "must-not-run", "operation_key": key}}),
                ("get_task_result", {"params": {"operation_key": key}}),
            )
            for tool, arguments in cases:
                result = await client.call_tool(tool, arguments, raise_on_error=False)
                assert result.is_error
                assert result.structured_content == {
                    "status": "ERROR", "error_code": "OPERATION_KEY_SERVICE_MISMATCH",
                    "error": "This key belongs to Brain. Query its original Brain MCP service.",
                    "operation_service": "brain", "dispatched": False, "service": "cgi",
                    "operation_key": key,
                }

            query = next(tool for tool in await client.list_tools() if tool.name == "get_task_result")
            validator = Draft202012Validator(query.inputSchema)
            valid = {"params": {"task_id": None, "operation_key": "cgi-existing-0001"}}
            assert validator.is_valid(valid)
            for params in ({}, {"operation_key": "cgi-existing-0001", "task_id": "api-123"}):
                assert not validator.is_valid({"params": params})
                rejected = await client.call_tool("get_task_result", {"params": params}, raise_on_error=False)
                assert rejected.is_error

    asyncio.run(verify())
    assert not (tmp_path / "mcp-operations.sqlite3").exists()


async def fake_session(session_id, host):
    return {"session_id": session_id, "kind": "resident", "host": host, "project": "default",
            "workspace_id": "probe", "runtime_id": "probe-runtime", "generation": "g1"}


def test_frontend_display_changes_keep_execution_identity(monkeypatch, tmp_path):
    package = tmp_path / "src/cgi_pipeline"
    source = runtime_version.PACKAGE_ROOT
    for folder in ("core", "server", "hosts", "capabilities", "data"):
        if folder == "data":
            (package / folder).mkdir(parents=True)
            shutil.copy(source / folder / "capabilities.json", package / folder)
        else:
            shutil.copytree(source / folder, package / folder)
    for file in source.glob("*.py"):
        shutil.copy(file, package)
    for folder in ("config", "workflows", "deploy"):
        shutil.copytree(runtime_version.DEPLOYMENT_ROOT / folder, tmp_path / folder)

    monkeypatch.setattr(runtime_version, "PACKAGE_ROOT", package)
    monkeypatch.setattr(runtime_version, "DEPLOYMENT_ROOT", tmp_path)
    full = runtime_version.installed_version()
    execution = runtime_version.installed_execution_version()
    target = package / "server/receipt_view.py"
    with target.open("a", encoding="utf8") as stream:
        stream.write("\n# Candidate only changes response display.\n")
    changed = runtime_version.installed_version()
    assert full != changed
    assert execution == runtime_version.installed_execution_version()
    monkeypatch.setattr(runtime_version, "LOADED_EXECUTION_VERSION", execution)
    worker = {"pid": 42, "version": full}
    monkeypatch.setattr(runtime_version, "worker_version", lambda lease: worker)
    with pytest.raises(RuntimePoolError):
        runtime_version.execution_delivery_version(changed)
    worker["execution_version"] = execution
    assert runtime_version.execution_delivery_version(changed) == full
    with pytest.raises(RuntimePoolError):
        runtime_version.check_worker(changed)
    dispatch_target = package / "core/tasks.py"
    with dispatch_target.open("a", encoding="utf8") as stream:
        stream.write("\n# Worker implementation change.\n")
    assert runtime_version.installed_execution_version() != execution
    with pytest.raises(RuntimePoolError):
        runtime_version.execution_delivery_version(changed)


def test_cached_receipt_still_preserves_partial_inside_success():
    result = {"status": "SUCCESS", "receipt": {"api_id": "maya.asset.save_scene", "status": "PARTIAL"}}
    assert operation_keys._view("partial0001", "api-0123", result)["business_status"] == "PARTIAL"
