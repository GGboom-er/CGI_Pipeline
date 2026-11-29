"""Cold deployment and storage relocation through the Brain-root launcher."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
import manage_brain_runtime as manager
from plan_runtime_storage import storage_plan


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    source = tmp_path / "checkout"
    (source / "src/cgi_pipeline").mkdir(parents=True)
    (source / "src/cgi_pipeline/__init__.py").write_text("version = 1\n")
    (source / ".mcp.json").write_text('{"mcpServers": {}}')
    monkeypatch.setattr(manager, "SOURCE", source)
    brain = tmp_path / "brain"
    brain.mkdir()
    result = manager.Deployment(brain)
    result.dependencies.mkdir(parents=True)
    return result


def test_preview_and_seal_omit_local_environment_and_runtime(deployment):
    (manager.SOURCE / ".env").write_text("PRIVATE=config")
    (manager.SOURCE / "src/cgi_pipeline/.env.local").write_text("PRIVATE=another")
    (manager.SOURCE / "runtime").mkdir()
    (manager.SOURCE / "runtime/mcp_http_8000.control.json").write_text("{}")
    preview = deployment.build(preview=True)
    assert preview["status"] == "PREVIEW" and not deployment.directory.exists()

    receipt = deployment.build(preview=False)
    release, manifest = deployment.manifest(receipt["version"])
    assert receipt["version"] == preview["version"]
    assert not deployment.active.exists()
    assert manifest["files"].keys() == {".mcp.json", "src/cgi_pipeline/__init__.py"}
    assert not (release / ".env").exists() and not (release / "runtime").exists()
    assert (manager.SOURCE / ".env").read_text() == "PRIVATE=config"

    # A modified package and a rewritten manifest still cannot use the original version name.
    (release / "src/cgi_pipeline/__init__.py").write_text("unexpected")
    manifest["files"] = manager.files(release)
    manager.write_json(release / "release_manifest.json", manifest)
    with pytest.raises(ValueError, match="版本摘要"):
        deployment.manifest(receipt["version"])


def test_machine_identity_and_strict_native_preflight(deployment, monkeypatch):
    with pytest.raises(ValueError, match="本机配置不存在"):
        manager.Deployment(deployment.root.parents[2], deployment.directory / "missing.json").settings()
    with pytest.raises(ValueError, match="不含凭据"):
        manager.checked_redis_url("redis://user:secret@127.0.0.1/0", "redis_url")
    with pytest.raises(ValueError, match="mayapy"):
        manager.optional_file(str(deployment.directory / "mayapy.exe"), "mayapy")

    name = deployment.build(preview=False)["version"]
    release, manifest = deployment.manifest(name)
    settings = deployment.settings()
    settings["mayapy"] = None
    with pytest.raises(ValueError, match="未找到 Maya 原生 mayapy"):
        manager.preflight(deployment, release, manifest, settings)
    assert not deployment.active.exists()

    # The installed Python must be Maya's interpreter rather than an ordinary Python
    # that could import the pure-Python handlers.
    wrong_python = subprocess.run([sys.executable, "-I", "-B", str(BIN / "verify_maya_native_preflight.py"),
                                   str(release)], capture_output=True, text=True, encoding="utf-8")
    assert wrong_python.returncode != 0 and "Maya 原生 mayapy" in wrong_python.stderr

    settings.update(python=Path(sys.executable), powershell=Path(sys.executable), mayapy=Path(sys.executable))
    positive = {"status": "PASS", "release": str(release), "data_root": str(deployment.root),
                "dependency_root": str(deployment.dependencies)}
    outputs = iter(([3, 11], {**positive, "dependency_root": str(release)}, [3, 11], positive))
    monkeypatch.setattr(manager, "run_json", lambda *args, **kwargs: next(outputs))
    with pytest.raises(RuntimeError, match="未回报本次冻结包"):
        manager.preflight(deployment, release, manifest, settings)
    assert manager.preflight(deployment, release, manifest, settings)["status"] == "PREFLIGHT_OK"


def test_activate_and_rollback_refuse_unresolved_process_ownership(deployment, monkeypatch):
    first = deployment.build(preview=False)["version"]
    (manager.SOURCE / "src/cgi_pipeline/__init__.py").write_text("version = 2\n")
    second = deployment.build(preview=False)["version"]
    settings = deployment.settings()
    state = {"status": "STOPPED"}
    monkeypatch.setattr(manager, "service", lambda *args: state)
    monkeypatch.setattr(manager, "preflight", lambda *args: {"release": args[1].name})
    assert manager.select(deployment, first, settings)["status"] == "ACTIVE"
    assert manager.select(deployment, second, settings)["previous"] == first
    before = deployment.active.read_bytes()
    state["status"] = "RUNNING"
    with pytest.raises(RuntimeError, match="仍有 HTTP"):
        manager.select(deployment, None, settings, rollback=True)
    state["status"] = "STOPPED"
    worker = deployment.root / "runtime/worker_cgi.pid"
    worker.parent.mkdir()
    worker.write_text("123")
    with pytest.raises(RuntimeError, match="仍有 HTTP"):
        manager.select(deployment, None, settings, rollback=True)
    assert deployment.active.read_bytes() == before and worker.read_text() == "123"
    worker.unlink()
    pool = deployment.root / "runtime/slots/runtime_pool.json"
    manager.write_json(pool, {"version": 1, "slots": {"slot": {}}, "lost": {}})
    with pytest.raises(RuntimeError, match="仍有 HTTP"):
        manager.select(deployment, None, settings, rollback=True)
    manager.write_json(pool, {"version": 1, "slots": {}, "lost": {}})
    assert manager.select(deployment, None, settings, rollback=True)["release"] == first
    assert deployment.current() == {"release": first, "previous": second, "port": settings["port"]}


def test_storage_preview_preserves_work_order_and_legacy_alias(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    source = tmp_path / "original.json"
    rel = Path("project/dev/ai/P046_sample/work/cgi")
    original = {"schema_version": 1, "tasks": {"P046": str(old / rel)}, "projects": {},
                "workspaces": [{"workspace_id": "P046", "project": "default", "path": str(old / rel)}],
                "migrations": [{"source": str(tmp_path / "legacy"), "target": str(old / "project/archive")}],
                "audit_roots": [str(old / "project/archive/audit")]}
    manager.write_json(source, original)
    before = source.read_bytes()
    missing = storage_plan(old, new, source)
    assert missing["status"] == "PLAN_PENDING" and missing["missing_workspace_metadata"] == [("default", "P046")]
    assert not new.exists()
    state = new / rel / ".info/run_state.json"
    manager.write_json(state, {"project": "other", "wf_id": "P046"})
    assert storage_plan(old, new, source)["workspace_identity_mismatches"] == [("default", "P046")]
    manager.write_json(state, {"project": "default", "wf_id": "P046"})
    checked = storage_plan(old, new, source)
    assert checked["status"] == "PLAN_VALIDATED"
    assert checked["proposed_map"]["tasks"] == {"P046": str(new / rel)}
    assert checked["proposed_map"]["migrations"][0]["source"] == original["migrations"][0]["source"]
    assert source.read_bytes() == before and not (new / manager.RUNTIME_LOCATION / "storage_map.json").exists()


def test_protected_and_redirected_destinations_are_read_only(deployment, tmp_path):
    target = tmp_path / "other-machine-logs"
    target.mkdir()
    marker = target / "marker.txt"
    marker.write_text("untouched")
    if os.name == "nt":
        for raw in ("X:/protected/cgi", "P:/protected/cgi", "//server/share/cgi",
                    "//192.168.10.9/pipelinetoolkit/cgi"):
            with pytest.raises(ValueError, match="受保护"):
                manager.local_destination(Path(raw))
        shell = shutil.which("pwsh.exe")
        if not shell:
            pytest.skip("PowerShell unavailable for a Windows directory junction")
        env = {**os.environ, "P046_TEST_JUNCTION": str(deployment.logs), "P046_TEST_TARGET": str(target)}
        subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command",
                        "New-Item -ItemType Junction -Path $env:P046_TEST_JUNCTION -Target $env:P046_TEST_TARGET"],
                       env=env, capture_output=True, check=True)
    else:
        deployment.logs.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="不能重定向"):
        manager.write_json(deployment.logs / "attempt.json", {"action": "start"})
    assert marker.read_text() == "untouched" and not (target / "attempt.json").exists()


def test_login_receipt_keeps_configuration_failure(deployment):
    deployment.profile = deployment.directory / "machine.json"
    manager.write_json(deployment.profile, {"mayapy": str(deployment.directory / "missing.exe")})
    args = SimpleNamespace(action="start", startup=True, attempts=2, retry_delay=0)
    result = manager.logged_service(deployment, args)
    assert result["status"] == "ERROR" and "mayapy" in result["error"]
    receipt = manager.read_json(deployment.directory / "last_startup_result.json")
    assert all(row["result"]["status"] == "ERROR" for row in receipt["attempts"])
    assert len(receipt["attempts"]) == 2 and not deployment.active.exists()
