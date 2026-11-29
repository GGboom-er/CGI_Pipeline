"""Local user decisions for the isolated Codex App Server client."""
from dataclasses import dataclass
from hashlib import sha256
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from queue import Queue
from secrets import token_urlsafe
from threading import Lock, Thread
from urllib.parse import parse_qs

from turn_adapter import native_tool_target, target_digest


@dataclass(frozen=True)
class WorkspaceChoice:
    label: str
    binding: dict
    session_id: str
    generation: str


def verified_workspace_choice(label, binding, session_receipt, workflow_receipt):
    """Confirm an issuer-authorized option through that option's authenticated MCP connection."""
    selection = session_receipt.get("selection") or {}
    candidates = session_receipt.get("sessions") or []
    work_order = workflow_receipt.get("work_order") or {}
    if (session_receipt.get("status") != "SUCCESS" or selection.get("source") != "authenticated_host"
            or selection.get("status") != "BOUND" or selection.get("workspace_id") != binding["workspace_id"]
            or selection.get("project") != binding["workspace_project"] or work_order.get("status") != "BOUND"
            or work_order.get("arguments") != binding):
        raise ValueError("The workspace option was not verified by CGI.")
    matching = [row for row in candidates if row.get("session_id") == selection.get("session_id")
                and row.get("workspace_id") == binding["workspace_id"]
                and row.get("project") == binding["workspace_project"]
                and row.get("state") == "LIVE" and row.get("host") == "maya" and row.get("generation")]
    if len(matching) != 1:
        raise ValueError("The selected workspace is missing its exact live Maya generation.")
    row = matching[0]
    return WorkspaceChoice(str(label), dict(binding), row["session_id"], row["generation"])


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return {}


def _rows(path):
    try:
        with path.open(encoding="utf-8") as file:
            for line in file:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except FileNotFoundError:
        pass


def _active_request(run_dir):
    if not run_dir or (run_dir / "turn.json").exists() or (run_dir / "approval.json").exists():
        return None
    pending = _read(run_dir / "pending_approval.json")
    view = _read(run_dir / "approval_presentation.json")
    if not pending.get("verified") or not view.get("decision_required"):
        return None
    if (not {"method", "host_parameters", "server_name", "thread", "turn_id", "target", "request_id"} <= pending.keys()
            or not isinstance(pending["request_id"], int)
            or (run_dir / f'approval_response_{pending["request_id"]}.json').exists()):
        return None
    native = native_tool_target(pending["method"], pending["host_parameters"], server=pending["server_name"],
                                thread_id=pending["thread"], turn_id=pending["turn_id"])
    if not native or native != pending["target"]:
        return None
    digest = target_digest(native["tool"], native["arguments"])
    if digest != view.get("target_sha256") or pending["request_id"] != view.get("request_id"):
        return None
    identity = {key: pending[key] for key in ("request_id", "thread", "turn_id", "server_name")}
    identity["target_sha256"] = digest
    return identity, view, native["arguments"]


def _fingerprint(identity):
    return sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _review_status(run_dir):
    """Use the read-side gate to describe an unsubmitted workflow; retain raw text for audit."""
    if not run_dir:
        return "等候开始", "", ""
    tool_rows = list(_rows(run_dir / "tool_results.jsonl"))
    final_text = ""
    if (run_dir / "turn.json").exists():
        for row in _rows(run_dir / "events.jsonl"):
            item = row.get("params", {}).get("item", {})
            if row.get("method") == "item/completed" and item.get("type") == "agentMessage":
                final_text = item.get("text", "")
    cgi_rows = [(row.get("tool"), (row.get("result") or {}).get("structuredContent") or {})
                for row in tool_rows if row.get("server") in {"cgi_pipeline", "cgibench"}]
    gates = [receipt.get("work_order") for tool, receipt in cgi_rows if tool == "list_workflows"]
    writes = [receipt for tool, receipt in cgi_rows if tool == "run_workflow"]
    blocked = _read(run_dir / "approval_presentation.json")
    if blocked.get("decision_required") is False and blocked.get("message") and not any(
            receipt.get("dispatched") for receipt in writes):
        return "本次执行请求已拦截", blocked["message"], final_text
    if gates and (gates[-1] or {}).get("status") == "SELECTION_REQUIRED" and not writes:
        return "工单待确认 · 未提交执行", gates[-1]["summary"], final_text
    decision = _read(run_dir / "approval.json")
    if decision.get("decision") == "decline":
        return "本次操作已拒绝", "本次审批未授权执行。", final_text
    if writes:
        result = next((result for tool, result in reversed(cgi_rows)
                       if tool == "get_task_result" and writes[-1].get("operation_key")
                       and result.get("operation_key") == writes[-1]["operation_key"]), writes[-1])
        return (*_workflow_status(result), final_text)
    if not (run_dir / "turn.json").exists():
        stage = "等候原生审批结果" if decision else "正在核对流程和工单"
        return stage, "", ""
    return "本轮已结束", final_text, ""


def _workflow_status(receipt):
    status = receipt.get("status")
    if status in {"SUCCESS", "WORKFLOW_SUCCESS"} and receipt.get("terminal") is True:
        files = "\n".join(receipt.get("saved_results") or [])
        return "已收到流程完成回执", f"回执中的保存文件\n{files}" if files else "流程回执未列出保存文件。"
    if status == "PARTIAL" or receipt.get("business_status") == "PARTIAL":
        return "流程部分完成", "仍有未完成步骤，详见操作记录。"
    if receipt.get("dispatched") is False:
        return "流程未派发", "本次未提交给执行队列。"
    if receipt.get("terminal") is True:
        return "流程未完成", "执行已结束，详见操作记录。"
    if receipt.get("dispatched") is True:
        return "流程已提交", "等待终态回执。"
    return "流程结果待核", "待从本次操作查回原回执。"


class DecisionPanel:
    """Render one isolated host run and relay only a current, explicit browser decision."""

    def __init__(self, run_dir=None, *, choices=(), is_active=None):
        self.run_dir = Path(run_dir) if run_dir else None
        self._is_active = is_active
        self._choices = {token_urlsafe(16): choice for choice in choices}
        self._selection = Queue()
        self._chosen = None
        self._lock = Lock()
        self._route = "/" + token_urlsafe(32)
        self._server = None

    def set_run(self, run_dir, *, is_active=None):
        with self._lock:
            self.run_dir = Path(run_dir)
            self._is_active = is_active

    def wait_for_selection(self, timeout=None):
        return self._selection.get(timeout=timeout)

    def __enter__(self):
        panel = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                pass

            def _allowed(self):
                return self.path == panel._route and self.headers.get("Host") == panel._authority

            def _send_page(self, page, code=200):
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "same-origin")
                self.send_header("Content-Security-Policy", "default-src 'none'; form-action 'self'; frame-ancestors 'none'")
                try:
                    self.end_headers()
                    self.wfile.write(page.encode())
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def do_GET(self):
                if not self._allowed():
                    self.send_error(404)
                    return
                with panel._lock:
                    self._send_page(panel._page())

            def do_POST(self):
                if (not self._allowed() or self.headers.get("Origin") != "http://" + panel._authority
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    self.send_error(403)
                    return
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 1024:
                        raise ValueError
                    values = parse_qs(self.rfile.read(size).decode(), strict_parsing=True, max_num_fields=4)
                except (UnicodeError, ValueError):
                    self.send_error(400)
                    return
                with panel._lock:
                    if not panel._decide(values):
                        self._send_page(panel._page("本次选择已失效，请核对当前页面。"), 409)
                        return
                self.send_response(303)
                self.send_header("Location", panel._route)
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._authority = f"127.0.0.1:{self._server.server_port}"
        self.url = "http://" + self._authority + self._route
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def _live_request(self):
        return _active_request(self.run_dir) if self._is_active and self._is_active() else None

    def _decide(self, values):
        chosen = values.get("choice", [])
        if len(chosen) == 1 and len(values) == 1 and self._chosen is None and chosen[0] in self._choices:
            self._chosen = self._choices[chosen[0]]
            self._selection.put(self._chosen)
            return True
        active = self._live_request()
        choice = values.get("decision", [])
        if (not active or len(values) != 2 or values.get("request") != [_fingerprint(active[0])]
                or choice not in (["approve_once"], ["decline"])):
            return False
        payload = {**active[0], "decision": choice[0], "source": "isolation_browser_user"}
        staged = self.run_dir / "approval.panel.tmp"
        staged.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(staged, self.run_dir / "approval.json")
        return True

    def _page(self, notice=""):
        active = self._live_request()
        safe = escape
        if active:
            identity, display, arguments = active
            title, message = display["title"], display["message"]
            fields = (("对象", display.get("subject")), ("工单", display.get("work_order")),
                      (display.get("path_label"), display.get("path")), ("预计交付位置", display.get("expected_output")))
            metadata = "".join(f"<dt>{safe(label)}</dt><dd>{safe(value)}</dd>" for label, value in fields if value)
            body = (f"<dl>{metadata}</dl><form method='post'><input type='hidden' name='request' "
                    f"value='{_fingerprint(identity)}'><button name='decision' value='approve_once'>允许本次执行</button> "
                    "<button name='decision' value='decline'>拒绝本次执行</button></form>")
            audit = json.dumps({"approval": identity, "arguments": arguments}, ensure_ascii=False, indent=2)
            body += f"<details><summary>原生请求与参数</summary><pre>{safe(audit)}</pre></details>"
        elif self._choices and self._chosen is None:
            title, message = "选择 Maya 工单", "请选择本次操作对应的项目和工单。"
            options = "".join(f"<button name='choice' value='{key}'>{safe(choice.label)}</button> "
                              for key, choice in self._choices.items())
            body = f"<form method='post'>{options}</form>"
        else:
            title, message, technical = _review_status(self.run_dir)
            selection = f"<p>已选工单 {safe(self._chosen.label)}</p>" if self._chosen else ""
            body = selection + (f"<details><summary>模型原始答复</summary><pre>{safe(technical)}</pre></details>"
                                if technical else "")
            if not self.run_dir or not (self.run_dir / "turn.json").exists():
                body += '<meta http-equiv="refresh" content="2">'
        return ("<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
                f"<title>{safe(title)}</title><main><h1>{safe(title)}</h1>"
                f"<p>{safe(notice)}</p><pre>{safe(message)}</pre>{body}</main></html>")
