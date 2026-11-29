import asyncio
from threading import Event
from types import SimpleNamespace

from cgi_pipeline.core import progress, service_manager
from cgi_pipeline.server import internals, tools_operations
from cgi_pipeline.server.tools_readonly import register_readonly_tools


def test_foreground_id_can_be_read_before_the_dcc_starts(monkeypatch, tmp_path):
    monkeypatch.setattr(internals, "AUDIT_DIR", tmp_path)
    monkeypatch.setattr(progress, "get_latest_state", lambda _task_id: None)
    monkeypatch.setattr(service_manager, "get_celery_app", lambda: SimpleNamespace(
        AsyncResult=lambda _task_id: SimpleNamespace(state="PENDING", info=None)))
    monkeypatch.setattr(tools_operations, "max_wait_sec", lambda: 0.03)
    release = Event()
    calls = []

    def dispatch():
        calls.append("one")
        assert release.wait(3)
        return {"status": "BLOCKED", "error_code": "SESSION_TEST_REFUSED", "error": "test preflight"}

    async def check():
        try:
            progress_result = await tools_operations._foreground_within_cap(
                dispatch, "api-p045-probe", None, api_id="maya.asset.exec_code")
            assert progress_result["status"] == "PROGRESS"
            assert internals.get_task_result(progress_result["task_id"])["status"] == "DISPATCHING"
        finally:
            release.set()
        for _ in range(60):
            result = internals.get_task_result(progress_result["task_id"])
            if result["terminal"]:
                break
            await asyncio.sleep(0.02)
        assert result["status"] == "BLOCKED"
        assert result["error_code"] == "SESSION_TEST_REFUSED"
        assert calls == ["one"]

    asyncio.run(check())


def test_missing_api_recovery_uses_registered_maya_tool():
    registered = {}

    class Registry:
        def tool(self, *, name, **kwargs):
            def register(callback):
                registered[name] = callback
                return callback
            return register

    register_readonly_tools(Registry())

    async def check():
        error = await registered["api_help"]("maya.scene.run_script")
        assert error["error_code"] == "API_NOT_FOUND"
        assert error["next_call"] == {"tool": "api_help", "arguments": {"api_id": "maya.asset.exec_code"}}
        contract = await registered["api_help"](**error["next_call"]["arguments"])
        assert contract["api_id"] == "maya.asset.exec_code"
        assert any(row["tool"] == "run_script" for row in contract["scoped_calls"])
        unknown = await registered["api_help"]("maya.scene.no_such_api_123")
        assert unknown["next_call"]["tool"] == "list_apis"
        assert unknown["next_call"]["arguments"]["executor"] == "maya"

    asyncio.run(check())




def test_scoped_refusal_supplies_help_without_accessing_a_session(monkeypatch):
    from cgi_pipeline.server import tools_scoped

    async def selected(*_args):
        raise AssertionError("wrong tool must not touch a live DCC")

    monkeypatch.setattr(tools_scoped, "selected", selected)
    run_script = tools_scoped.scoped_session_call("run_script")

    async def check():
        missing = await run_script("unreachable", tools_scoped.Call(api_id="maya.scene.run_script"))
        assert missing["error_code"] == "API_NOT_FOUND"
        assert missing["dispatched"] is False
        assert missing["next_call"]["arguments"] == {"api_id": "maya.scene.run_script"}
        mismatch = await run_script("unreachable", tools_scoped.Call(api_id="maya.scene.selection.get"))
        assert mismatch["error_code"] == "TOOL_SCOPE_MISMATCH"
        assert mismatch["dispatched"] is False
        assert mismatch["next_call"]["arguments"] == {"api_id": "maya.scene.selection.get"}

        invalid = await tools_scoped.scoped_session_call("inspect_scene")(
            "unreachable", tools_scoped.Call(api_id="maya.scene.selection.get", params={"max_items": "two"}))
        assert invalid["error_code"] == "API_PARAMS_INVALID"
        assert invalid["dispatched"] is False
        assert invalid["next_call"]["arguments"] == {"api_id": "maya.scene.selection.get"}

    asyncio.run(check())
