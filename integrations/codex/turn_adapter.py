"""Turn planning and approval presentation for a trusted Codex App Server client."""
from dataclasses import dataclass
from hashlib import sha256
import html
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlsplit


CGI_SKILL = "cgi-pipeline-operator"
CGI_HTTP_TOKEN_ENV = "CGI_CODEX_CONNECTION_TOKEN"
_DCC = re.compile(r"(?<![a-zA-Z0-9])(?:maya|blender|ue(?:[ ]?5)?|unreal(?: editor)?)(?![a-zA-Z0-9])", re.I)
_CGI_ACTION = re.compile(r"场景|现场|会话|工作流|流程|模型|骨骼|绑定|另存|快照|保存|导入|导出")
_CGI_KEY = re.compile(r"(?<![A-Za-z0-9_-])cgi-[A-Za-z0-9][A-Za-z0-9_-]+(?![A-Za-z0-9_-])", re.I)
_KEY_QUERY = re.compile(r"找回|查回|回执|查结果|操作键|操作号")
_WORK_ORDER = re.compile(r"工单(?:编号|号)?[：:\s《「『]*([A-Za-z0-9][A-Za-z0-9_-]{1,63})(?![A-Za-z0-9_-])")
_EXPLICIT_OBSERVATION = re.compile(
    r"(?:两个预演\s*Maya\s*(?:现场|会话)里[，,]\s*)?(?:请\s*)?(?:帮我\s*)?(?:只\s*)?"
    r"(?:核对|查看|检查|读取)\s*工单(?:编号|号)?[：:\s]*([A-Za-z0-9][A-Za-z0-9_-]{1,63})"
    r"(?:\s*当前打开的\s*(?:那一?份(?:场景)?|Maya 场景|场景)|\s*的\s*Maya\s*场景)", re.I)
_OBSERVATION_TAIL = re.compile(
    r"(?:给(?:我|出)(?:真实)?(?:场景路径|是否有未保存修改)[、，,和及]*(?:是否有未保存修改)?"
    r"(?:[、，,]?以及模型形状和骨骼各有多少)?|保留现场(?:[，,]证据不足(?:的项直接)?写未核)?|只看现在打开的场景|证据不足(?:的项直接)?写未核)")
_UNCERTAIN_SCOPE = re.compile(r"先别|不要|别动|实际要|另一个|其他(?:场景|任务|工单)|误选|上次|前次|引用|(?:顺便|顺手|之后|再去|再帮|再读|再查|另查)")
_MACHINE_LABEL = re.compile(r"^(?:wf|api|cgi|brain)-[A-Za-z0-9_-]+$", re.I)


@dataclass(frozen=True)
class TurnScope:
    needs_cgi_skill: bool
    maya_workspace: str | None = None
    project: str | None = None


def plan_turn(user_text: str, verified_maya_workspaces: list[dict]) -> TurnScope:
    """Derive a narrow scope from raw user input and known server inventory."""
    cgi = bool((_DCC.search(user_text) and _CGI_ACTION.search(user_text)) or
               (_CGI_KEY.search(user_text) and _KEY_QUERY.search(user_text)))
    units = [part.strip() for part in re.split(r"[。！？；\n]+", user_text) if part.strip()]
    initial = _EXPLICIT_OBSERVATION.fullmatch(units[0]) if units else None
    explicit = initial and all(_OBSERVATION_TAIL.fullmatch(unit) for unit in units[1:])
    requested = {initial.group(1)} if explicit and len(_WORK_ORDER.findall(user_text)) == 1 else set()
    if _UNCERTAIN_SCOPE.search(user_text) or "```" in user_text or re.search(r"^\s*>", user_text, re.M):
        requested.clear()
    known = {
        (x["workspace_id"], x["project"])
        for x in verified_maya_workspaces
        if x.get("state") == "LIVE" and x.get("host") == "maya"
        and x.get("workspace_id") in requested and x.get("project")
    }
    match = next(iter(known)) if len(known) == len(requested) == 1 else (None, None)
    return TurnScope(cgi, *match)


def tool_configuration(mode: str, *, host_cgi_only: bool = False) -> dict:
    """Keep both services unless the client explicitly owns a CGI-only surface."""
    if mode not in {"native-skill", "scoped"}:
        raise ValueError("unknown Codex client mode")
    if mode == "scoped" and host_cgi_only:
        return {"mcp_servers.brain.enabled": False}
    return {}


def maya_connection_environment(scope: TurnScope) -> dict:
    if scope.maya_workspace:
        return {"CGI_MAYA_TARGET_WORKSPACE_ID": scope.maya_workspace,
                "CGI_MAYA_TARGET_PROJECT": scope.project}
    return {}


def isolated_http_configuration(endpoint: str, *, authenticated: bool) -> dict:
    """Configure the local shared test server without putting its token in argv."""
    address = urlsplit(endpoint)
    if (address.scheme != "http" or address.hostname != "127.0.0.1"
            or address.port is None or address.port < 1024 or address.port in {6379, 8000}
            or address.username is not None or address.password is not None
            or address.path != "/mcp" or address.query or address.fragment):
        raise ValueError("expected an isolated loopback CGI MCP endpoint")
    result = {
        "mcp_servers.cgi_pipeline.enabled": True,
        "mcp_servers.cgi_pipeline.url": endpoint,
    }
    if authenticated:
        result["mcp_servers.cgi_pipeline.bearer_token_env_var"] = CGI_HTTP_TOKEN_ENV
    return result


def registered_skill(listed: dict, trusted_source: Path) -> dict:
    """Only attach the enabled native entry that resolves to the CGI owner's file."""
    target = trusted_source.resolve(strict=True)
    candidates = {}
    for cwd in listed.get("data", []):
        for item in cwd.get("skills", []):
            if item.get("enabled") is not True or item.get("name") != CGI_SKILL:
                continue
            location = Path(item["path"])
            try:
                if location.is_absolute() and location.resolve(strict=True).samefile(target):
                    candidates[target] = {"type": "skill", "name": CGI_SKILL, "path": str(location)}
            except OSError:
                continue
    if len(candidates) != 1:
        raise ValueError("the enabled CGI operator skill is missing from the verified host inventory")
    return candidates[target]


def target_digest(tool: str, arguments: dict) -> str:
    material = {"tool": tool, "arguments": arguments}
    return sha256(json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _native_request(parameters: dict) -> tuple[dict, dict]:
    native = parameters.get("request") or parameters
    meta = native.get("_meta") or {}
    return native, meta


def native_tool_target(method: str, parameters: dict, *, server: str, thread_id: str,
                       turn_id: str) -> dict | None:
    """Extract the exact generic tool call from the current native approval."""
    if (method != "mcpServer/elicitation/request" or parameters.get("serverName") != server
            or parameters.get("threadId") != thread_id or parameters.get("turnId") != turn_id):
        return None
    native, meta = _native_request(parameters)
    if native.get("mode") != "form" or meta.get("codex_approval_kind") != "mcp_tool_call":
        return None
    arguments = meta.get("tool_params")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return None
    tool = meta.get("tool_name")
    if not isinstance(tool, str) or not tool or not isinstance(arguments, dict):
        return None
    return {"tool": tool, "arguments": arguments}


def _friendly_name(name) -> str:
    if not isinstance(name, str):
        return ""
    text = name.strip()
    if not text or _MACHINE_LABEL.fullmatch(text):
        return ""
    return text


def present_approval(pending: dict, expected_server: str, workflow_titles: dict[str, str], *,
                     blocked_reason: str = "", bound_work_order: str = "",
                     expected_output: str = "") -> dict | None:
    """Build display data only after the client verified the actual native approval."""
    if not pending.get("verified") or pending.get("method") != "mcpServer/elicitation/request":
        return None
    parameters = pending["host_parameters"]
    native, meta = _native_request(parameters)
    if parameters.get("serverName") != expected_server or meta.get("codex_approval_kind") != "mcp_tool_call":
        return None
    target = pending["target"]
    arguments = meta.get("tool_params")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return None
    if not isinstance(arguments, dict) or target["tool"] != meta.get("tool_name") or target["arguments"] != arguments:
        return None
    tool = target["tool"]
    subject = path = order = ""
    if tool == "save_scene":
        call = arguments.get("call") or {}
        if call.get("api_id") != "maya.asset.save_scene":
            return None
        values = call.get("params") or {}
        action = values.get("action", "save")
        if action not in {"save", "snapshot"}:
            return None
        title = "另存 Maya 场景快照" if action == "snapshot" else "保存 Maya 场景"
        path_label = "保存位置"
        path = str(values.get("save_path") or "")
        subject = _friendly_name(PurePosixPath(path.replace("\\", "/")).name)
    elif tool == "run_workflow":
        values = arguments.get("params") or {}
        title = _friendly_name(workflow_titles.get(values.get("workflow_id"))) or "执行已登记的 CGI 工作流"
        subject = _friendly_name(values.get("asset_name"))
        path = str(values.get("source_path") or "")
        path_label = "原件"
        if not blocked_reason:
            order = _friendly_name(values.get("business_task_id")) or _friendly_name(bound_work_order)
    else:
        return None
    message = (f"本次{title}未执行。{blocked_reason}" if blocked_reason else
               f"是否允许本次{title}" + (f"《{subject}》？" if subject else "？"))
    return {
        "request_id": pending["request_id"],
        "target_sha256": target_digest(tool, arguments),
        "title": title,
        "message": message,
        "subject": subject,
        "path": path,
        "path_label": path_label,
        "work_order": order,
        "expected_output": expected_output if not blocked_reason else "",
        "decision_required": not blocked_reason,
        "raw_message": native.get("message", ""),
        "raw_tool": tool,
    }


def approval_html(display: dict) -> str:
    """Render an approval preview without altering the native decision channel."""
    def show(key):
        return html.escape(str(display.get(key, "")))

    details = []
    for label, field in (("对象", "subject"), ("工单", "work_order"), (show("path_label"), "path"),
                         ("预计交付位置", "expected_output")):
        if display.get(field):
            details.append(f'<dt>{label}</dt><dd>{show(field)}</dd>')
    return (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<title>操作确认</title><main>'
        f'<h1>{show("title")}</h1><p>{show("message")}</p>'
        f'<dl>{"".join(details)}</dl>'
        '<details><summary>查看原生审批记录</summary>'
        f'<p>{show("raw_message")}</p><p>请求 {show("request_id")}</p>'
        '</details></main></html>'
    )
