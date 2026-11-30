"""Run a sealed CGI deployment from one selected Brain installation."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4

from publish_runtime_release import files, publish, release_version


SOURCE = Path(__file__).resolve().parents[1]
SOURCE_LOCATION = Path("tools/pipeline/cgi/cgiPipeline")
RUNTIME_LOCATION = Path("system/runtime/cgi")
MACHINE_PROFILE_LOCATION = Path("system/local/cgi_runtime_machine.json")
BRAIN_PYTHON_LOCATION = Path("system/runtime/python312/python.exe")
PATH_FIELDS = ("python", "powershell", "mayapy", "blender", "ue_editor", "redis_server", "redis_config")
SETTINGS = {*PATH_FIELDS, "redis_url", "redis_result_url", "port", "default_project"}
SERVICE_ACTIONS = ("start", "status", "stop", "restart")


def local_destination(path):
    def protected(value):
        return (value.drive.upper() in {"P:", "X:"} or value.as_posix().startswith("//"))

    if protected(path):
        raise ValueError(f"运行位置为受保护路径：{path}")
    absolute = path.resolve()
    if protected(absolute) or absolute != path:
        raise ValueError(f"运行位置不能重定向到其他目录：{path}")
    return absolute


def read_json(path):
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"配置须为 JSON 对象：{path}")
    return value


def write_json(path, value):
    local_destination(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def brain_directory(value):
    if value is None:
        if len(SOURCE.parents) < len(SOURCE_LOCATION.parts):
            raise ValueError("CGI 仓位于非标准位置，请指定 --brain-root。")
        candidate = SOURCE.parents[len(SOURCE_LOCATION.parts) - 1]
        if candidate / SOURCE_LOCATION != SOURCE:
            raise ValueError("CGI 仓位于非标准位置，请指定 --brain-root。")
    else:
        candidate = value
    root = Path(os.path.abspath(candidate))
    local_destination(root)
    if not root.is_dir():
        raise ValueError("Brain 根必须位于可管理的本机目录。")
    return root


def optional_file(value, name):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} 须为文件的本机绝对路径。")
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise ValueError(f"{name} 须指向存在的本机绝对文件路径。")
    return path.resolve(strict=True)


def find_powershell():
    program_files = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
    installed = shutil.which("pwsh.exe") or shutil.which("pwsh")
    ordinary = program_files / "PowerShell/7/pwsh.exe"
    if installed:
        return Path(installed).resolve(strict=True)
    if ordinary.is_file():
        return ordinary
    candidates = list(program_files.joinpath("WindowsApps").glob(
        "OpenAI.CodexPrimaryRuntime*/dependencies/native/powershell/pwsh.exe"))
    return max((path for path in candidates if path.is_file()), key=lambda path: path.stat().st_mtime_ns,
               default=None)


def checked_redis_url(value, key):
    if not isinstance(value, str):
        raise ValueError(f"{key} 须为 Redis 地址。")
    parsed = urlsplit(value)
    database = parsed.path.removeprefix("/")
    if (parsed.scheme not in ("redis", "rediss") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or (database and not (database.isascii() and database.isdecimal()))
            or (parsed.port is not None and parsed.port < 1)):
        raise ValueError(f"{key} 须为不含凭据的 Redis 地址及可选数据库编号。")
    return value


class Deployment:
    def __init__(self, brain, profile=None):
        self.brain_python = brain / BRAIN_PYTHON_LOCATION
        self.root = brain / RUNTIME_LOCATION
        self.directory = self.root / "deployment"
        self.releases = self.directory / "releases"
        self.active = self.directory / "active.json"
        self.dependencies = self.root / "dependencies"
        self.service_packages = self.root / "service_packages"
        self.explicit_profile = profile is not None
        self.profile = profile or brain / MACHINE_PROFILE_LOCATION
        self.runtime = self.root / "runtime"
        self.logs = self.root / "logs"
        for path in (self.root, self.directory, self.releases, self.dependencies, self.service_packages, self.runtime,
                     self.runtime / "slots", self.logs, self.logs / "service_commands"):
            local_destination(path)

    def settings(self):
        if self.explicit_profile and not self.profile.is_file():
            raise ValueError("显式指定的本机配置不存在。")
        profile = read_json(self.profile) if self.profile.is_file() else {}
        if not profile.keys() <= SETTINGS:
            raise ValueError("CGI 本机配置包含未知字段。")
        result = {field: optional_file(profile.get(field), field) for field in PATH_FIELDS}
        if result["python"] is None and self.brain_python.is_file():
            result["python"] = self.brain_python.resolve()
        result["powershell"] = result["powershell"] or find_powershell()
        if result["mayapy"] is None:
            installed = Path(os.environ.get("ProgramFiles") or r"C:\Program Files") / "Autodesk/Maya2025/bin/mayapy.exe"
            if installed.is_file():
                result["mayapy"] = installed.resolve(strict=True)
        for field in ("redis_url", "redis_result_url"):
            value = profile.get(field)
            result[field] = None if value is None else checked_redis_url(value, field)
        port = profile.get("port", 8000)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("port 须为 1–65535 的整数。")
        result["port"] = port
        project = profile.get("default_project", "ysj")
        if not isinstance(project, str) or not project or not project.replace("_", "").isalnum():
            raise ValueError("default_project 须为已登记项目名。")
        result["default_project"] = project
        return result

    def build(self, *, preview):
        return publish(SOURCE, self.releases, data_root=self.root, dependency_root=self.dependencies,
                       preview=preview, omit_local_env=True)

    def manifest(self, name):
        if not isinstance(name, str) or len(name) != 20 or any(c not in "0123456789abcdef" for c in name):
            raise ValueError("须提供当前部署目录内的发布版本号。")
        release = self.releases / name
        local_destination(release)
        manifest = read_json(release / "release_manifest.json")
        expected = (name, str(self.root), str(self.dependencies))
        if tuple(manifest.get(key) for key in ("version", "data_root", "dependency_root")) != expected:
            raise ValueError("发布清单与本机数据根、依赖根或版本不一致。")
        contents = manifest.get("files")
        if (not isinstance(contents, dict) or files(release) != contents
                or release_version(contents, self.root, self.dependencies) != name
                or any(Path(path).name.startswith(".env") and not Path(path).name.endswith(".example")
                       for path in contents)):
            raise ValueError("冻结包文件、版本摘要与清单不一致，或包含本机 .env。")
        return release, manifest

    def current(self):
        if self.active.is_symlink():
            raise ValueError("活动指针不能重定向。")
        state = read_json(self.active)
        if set(state) != {"release", "previous", "port"} or not state["release"]:
            raise ValueError("活动指针结构有误，请核对原记录。")
        return state


def run_json(command, env, timeout=300):
    result = subprocess.run(command, env=env, capture_output=True, encoding="utf-8", errors="replace",
                            timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(f"{Path(command[0]).name} 失败：{detail[-1] if detail else result.returncode}")
    return json.loads(result.stdout.strip().splitlines()[-1])


def environment(deployment, release, settings):
    env = dict(os.environ)
    env.pop("PSModulePath", None)
    env.pop("PYTHONHOME", None)
    env.pop("CGI_SERVICE_PACKAGE_ROOT", None)
    python_paths = [deployment.dependencies, release / "src"]
    if settings["python"] == deployment.brain_python.resolve():
        env["CGI_SERVICE_PACKAGE_ROOT"] = str(deployment.service_packages)
        python_paths.insert(0, deployment.service_packages)
    env.update(CGI_DATA_ROOT=str(deployment.root), PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
               PYTHONUTF8="1", PYTHONIOENCODING="utf-8", DEFAULT_PROJECT=settings["default_project"],
               CGI_RUNTIME_POOL_ROOT=str(deployment.root / "runtime/slots"),
               PYTHONPATH=os.pathsep.join(map(str, python_paths)))
    for field, key in (("mayapy", "MAYAPY_PATH"), ("blender", "BLENDER_PATH"), ("ue_editor", "UE_EDITOR_PATH"),
                       ("redis_server", "REDIS_SERVER_PATH"), ("redis_config", "REDIS_CONFIG_PATH"),
                       ("redis_url", "REDIS_URL"), ("redis_result_url", "REDIS_RESULT_URL")):
        if settings[field] is not None:
            env[key] = str(settings[field])
    if settings["mayapy"]:
        env["MAYA_BIN_DIR"] = str(settings["mayapy"].parent)
    return env


def preflight(deployment, release, manifest, settings):
    if not settings["mayapy"]:
        raise ValueError("未找到 Maya 原生 mayapy，冷启动预检未通过。")
    if not settings["python"] or not settings["powershell"]:
        raise ValueError("须配置 Brain Python 和 PowerShell 7。")
    env = environment(deployment, release, settings)
    # Match the HTTP interpreter's declared dependencies while excluding the caller's cwd.
    host = run_json([str(settings["python"]), "-P", "-s", "-B", "-c",
                     "import json,sys,celery,fastmcp,redis; print(json.dumps(list(sys.version_info[:2])))"], env)
    if host not in ([3, 11], [3, 12]):
        raise ValueError("CGI 服务解释器须为 Brain Python 3.12 或回退用 Python 3.11。")
    solver = None
    if env.get("CGI_SERVICE_PACKAGE_ROOT"):
        if host != [3, 12] or not deployment.service_packages.is_dir():
            raise ValueError("Brain Python 3.12 的 CGI 服务依赖尚未就绪。")
        worker = release / "src/cgi_pipeline/capabilities/maya/rig/maya_clean_skinweights/dair_worker.py"
        solver = run_json([str(settings["python"]), "-I", "-B", str(worker), "--packages",
                           str(deployment.service_packages), "--probe"], env)
        if Path(solver["python_executable"]).resolve() != settings["python"]:
            raise RuntimeError("蒙皮求解器预检使用了其他 Python。")
    native = run_json([str(settings["mayapy"]), "-I", "-B", str(release / "bin/verify_maya_native_preflight.py"),
                       str(release)], env)
    if (not isinstance(native, dict) or native.get("status") != "PASS" or native.get("release") != str(release)
            or native.get("data_root") != str(deployment.root) or native.get("dependency_root") != str(deployment.dependencies)):
        raise RuntimeError("Maya 原生预检未回报本次冻结包的 PASS。")
    result = {"status": "PREFLIGHT_OK", "release": release.name, "file_count": len(manifest["files"]), "maya_native": native}
    if solver is not None:
        result["numeric_solver"] = solver
    return result


def service(deployment, release, settings, action):
    if not settings["python"] or not settings["powershell"]:
        raise ValueError("须配置 Brain Python 和 PowerShell 7。")
    for path in (deployment.runtime, deployment.runtime / "slots", deployment.logs):
        local_destination(path)
    port = settings["port"]
    for parent, patterns in ((deployment.runtime, ("pid", "control.json")),
                             (deployment.logs, ("stdout.log", "stderr.log"))):
        for kind in patterns:
            local_destination(parent / f"mcp_http_{port}.{kind}")
    result = run_json([str(settings["powershell"]), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                       "-File", str(release / "bin/manage_mcp_http.ps1"), "-Action", action,
                       "-Port", str(settings["port"]), "-PythonPath", str(settings["python"])],
                      environment(deployment, release, settings))
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        raise RuntimeError("HTTP 管理器返回的回执无状态。")
    return result


@contextmanager
def deployment_lock(deployment):
    import msvcrt
    path = deployment.directory / "launcher.lock"
    local_destination(path)
    deployment.directory.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as stream:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        yield


def check_cold(deployment, release, settings):
    state = service(deployment, release, settings, "status")
    runtime = deployment.root / "runtime"
    ownership = (list(runtime.glob("worker_*.pid")) + list(runtime.glob("mcp_http_*.pid"))
                 + list(runtime.glob("mcp_http_*.control.json")) + list(runtime.glob("worker_*.owner.json")))
    pool = runtime / "slots/runtime_pool.json"
    has_slots = pool.is_file() and read_json(pool).get("slots") != {}
    if state.get("status") != "STOPPED" or ownership or has_slots:
        raise RuntimeError("部署仍有 HTTP 监听或进程身份记录，请先沿所属运行入口排空并核验。")


def select(deployment, name, settings, *, rollback=False):
    if deployment.active.is_symlink():
        raise ValueError("活动指针不能重定向。")
    state = deployment.current() if deployment.active.is_file() else None
    if state is not None and state["port"] != settings["port"]:
        raise ValueError("切换须沿活动运行端口。改端口前须用原配置停止现有入口。")
    if rollback:
        if not state or not state["previous"]:
            raise ValueError("没有已登记的前一发布版本。")
        name = state["previous"]
    release, manifest = deployment.manifest(name)
    check_cold(deployment, release, settings)
    verified = preflight(deployment, release, manifest, settings)
    prior = state["release"] if state else None
    if prior != name:
        write_json(deployment.active, {"release": name, "previous": prior, "port": settings["port"]})
    return {**verified, "status": "ROLLED_BACK" if rollback else "ACTIVE",
            "previous": prior, "endpoint": f'http://127.0.0.1:{settings["port"]}/mcp'}


def service_command(deployment, settings, action):
    state = deployment.current()
    if state["port"] != settings["port"]:
        raise ValueError("活动指针与本机端口不匹配，请核对本机配置。")
    release, manifest = deployment.manifest(state["release"])
    if action in ("start", "restart"):
        preflight(deployment, release, manifest, settings)
    if action == "restart":
        health = service(deployment, release, settings, "status")
        if health.get("status") == "RUNNING" and not (health.get("managed") and health.get("server_match")):
            raise RuntimeError("监听进程与本次部署不符，未请求重启。")
    result = service(deployment, release, settings, action)
    if action in ("start", "restart") and not (result.get("status") in ("RUNNING", "ALREADY_RUNNING")
                                              and result.get("managed") and result.get("server_match")):
        raise RuntimeError("未确认启动后的准确服务身份。")
    return result


def logged_service(deployment, args):
    if (args.startup and args.action != "start" or not 1 <= args.attempts <= 4
            or not math.isfinite(args.retry_delay) or not 0 <= args.retry_delay <= 60
            or not args.startup and (args.attempts != 1 or args.retry_delay)):
        raise ValueError("只有登录启动可以做有界重试。")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    receipt = deployment.logs / "service_commands" / f"{stamp}_{uuid4().hex}.json"
    attempts = []
    for attempt in range(1, args.attempts + 1):
        try:
            settings = deployment.settings()
            result = service_command(deployment, settings, args.action)
            if args.startup:
                health = service_command(deployment, settings, "status")
                if (health.get("status") != "RUNNING" or not health.get("managed") or not health.get("server_match")
                        or health.get("pid") != result.get("pid")):
                    raise RuntimeError("登录启动后未读回同一进程。")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            result = {"status": "ERROR", "error": str(exc)}
        attempts.append({"number": attempt, "result": result})
        record = {"action": args.action, "startup": args.startup, "attempts": attempts}
        write_json(receipt, record)
        if result["status"] != "ERROR" or attempt == args.attempts:
            break
        time.sleep(args.retry_delay)
    if args.startup:
        write_json(deployment.directory / "last_startup_result.json", record)
    return {**result, "record_path": str(receipt)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preview", "prepare", "preflight", "activate", "rollback", *SERVICE_ACTIONS))
    parser.add_argument("--brain-root", type=Path)
    parser.add_argument("--machine-config", "--profile", type=Path,
                        help="覆盖本机默认配置 system/local/cgi_runtime_machine.json")
    parser.add_argument("--release", help="本机发布版本号，用于预检或激活")
    parser.add_argument("--startup", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--attempts", type=int, default=1)
    parser.add_argument("--retry-delay", type=float, default=0)
    args = parser.parse_args()
    if args.release and args.action not in ("preflight", "activate"):
        parser.error("--release is only accepted by preflight and activate")
    if args.action not in SERVICE_ACTIONS and (args.startup or args.attempts != 1 or args.retry_delay):
        parser.error("startup retries are only accepted by start")
    try:
        deployment = Deployment(brain_directory(args.brain_root), args.machine_config)
        if args.action in ("preview", "prepare"):
            result = deployment.build(preview=args.action == "preview")
        elif args.action == "preflight":
            release, manifest = deployment.manifest(args.release or deployment.current()["release"])
            result = preflight(deployment, release, manifest, deployment.settings())
        else:
            with deployment_lock(deployment):
                if args.action in ("activate", "rollback"):
                    result = select(deployment, args.release, deployment.settings(), rollback=args.action == "rollback")
                else:
                    result = logged_service(deployment, args)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        result = {"status": "ERROR", "error": str(exc)}
    if not args.quiet:
        print(json.dumps(result, ensure_ascii=True))
    return int(result.get("status") == "ERROR")


if __name__ == "__main__":
    raise SystemExit(main())
