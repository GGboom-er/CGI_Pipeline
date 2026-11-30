"""Cold deployment and storage relocation through the Brain-root launcher."""
import hashlib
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
import plan_runtime_storage as storage
from plan_runtime_storage import storage_plan, update_storage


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
    brain = deployment.root.parents[2]
    assert deployment.profile == brain / "system/local/cgi_runtime_machine.json"
    legacy = deployment.directory / "machine.json"
    manager.write_json(legacy, {"port": 9080})
    assert deployment.settings()["port"] == 8000
    assert manager.Deployment(brain, legacy).settings()["port"] == 9080
    manager.write_json(deployment.profile, {"port": 9081})
    assert deployment.settings()["port"] == 9081
    with pytest.raises(ValueError, match="本机配置不存在"):
        manager.Deployment(brain, deployment.directory / "missing.json").settings()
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


def test_brain_python_and_service_packages_are_selected_together(deployment):
    deployment.brain_python.parent.mkdir(parents=True)
    deployment.brain_python.touch()
    settings = deployment.settings()
    assert settings['python'] == deployment.brain_python.resolve()
    env = manager.environment(deployment, deployment.releases / 'candidate', settings)
    assert env['CGI_SERVICE_PACKAGE_ROOT'] == str(deployment.service_packages)
    assert env['PYTHONPATH'].split(os.pathsep)[0] == str(deployment.service_packages)

    legacy = deployment.root / 'legacy-python.exe'
    legacy.touch()
    manager.write_json(deployment.profile, {'python': str(legacy)})
    env = manager.environment(deployment, deployment.releases / 'candidate', deployment.settings())
    assert 'CGI_SERVICE_PACKAGE_ROOT' not in env
    assert str(deployment.service_packages) not in env['PYTHONPATH'].split(os.pathsep)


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


@pytest.fixture
def storage_migration(deployment, tmp_path, monkeypatch):
    old, new = tmp_path / "old", deployment.root.parents[2]
    source = old / manager.RUNTIME_LOCATION / "storage_map.json"
    relative = Path("project/dev/ai/P046_task/work/cgi")
    original = {"schema_version": 1, "tasks": {"P046": str(old / relative)}, "projects": {},
                "workspaces": [{"workspace_id": "P046", "project": "default", "path": str(old / relative)}],
                "migrations": [], "audit_roots": [str(old / manager.RUNTIME_LOCATION / "audit")]}
    manager.write_json(source, original)
    # Preserve the exact BOM and CRLF across rollback, including the original formatting.
    source.write_bytes(b"\xef\xbb\xbf" + source.read_bytes().replace(b"\n", b"\r\n"))
    target, state = deployment.root / "storage_map.json", new / relative / ".info/run_state.json"
    manager.write_json(state, {"project": "default", "wf_id": "P046"})
    audit = deployment.root / "audit/original.json"
    audit.parent.mkdir()
    audit.write_bytes(b"{\"business-task\":\"P046\"}\n")
    service = {"status": "STOPPED"}
    monkeypatch.setattr(manager, "service", lambda *args: service)
    return SimpleNamespace(old=old, new=new, source=source, target=target, deployment=deployment,
                           state=state, audit=audit, service=service, case=(old, new, source))


@pytest.mark.parametrize("copied_map", [False, True])
def test_storage_apply_seals_exact_map_and_rollback_restores_original(storage_migration, copied_map):
    case = storage_migration
    before = case.source.read_bytes()
    if copied_map:
        case.target.write_bytes(before)
    plan = storage_plan(*case.case)
    assert plan["status"] == "PLAN_VALIDATED"
    assert plan["source_sha256"] == hashlib.sha256(before).hexdigest()
    assert plan["target_before_sha256"] == (plan["source_sha256"] if copied_map else None)
    outcome = update_storage(*case.case, plan["plan_fingerprint"])
    assert outcome["status"] == "APPLIED" and outcome["target_sha256"] == plan["proposed_sha256"]
    mapping = manager.read_json(case.target)
    assert mapping["workspaces"][0]["workspace_id"] == "P046"
    assert mapping["workspaces"][0]["path"] == str(case.state.parents[1])
    assert Path(outcome["backup"]).read_bytes() == before
    assert {Path(item["source"]) for item in mapping["migrations"]} == {
        case.old / "project", case.old / manager.RUNTIME_LOCATION,
    }
    assert case.source.read_bytes() == before and case.audit.read_bytes() == b"{\"business-task\":\"P046\"}\n"
    restored = update_storage(*case.case, plan["plan_fingerprint"], rollback=True)
    assert restored["status"] == "ROLLED_BACK"
    if copied_map:
        assert case.target.read_bytes() == before
    else:
        assert not case.target.exists()


@pytest.mark.parametrize("reason", ["missing", "identity", "external", "target"])
def test_storage_apply_pending_never_writes(storage_migration, reason):
    case = storage_migration
    if reason == "missing":
        case.state.unlink()
    elif reason == "identity":
        manager.write_json(case.state, {"project": "other", "wf_id": "P046"})
    elif reason == "external":
        mapping = manager.read_json(case.source)
        mapping["audit_roots"] = [str(case.old.parent / "external-audit")]
        manager.write_json(case.source, mapping)
    else:
        case.target.write_bytes(b"{\"local\":true}\n")
    before = case.target.read_bytes() if case.target.exists() else None
    plan = storage_plan(*case.case)
    assert plan["status"] == "PLAN_PENDING"
    assert update_storage(*case.case, plan["plan_fingerprint"]) == plan
    assert not case.deployment.directory.exists()
    assert (case.target.read_bytes() if case.target.exists() else None) == before


def test_storage_apply_refuses_expired_plan_and_busy_deployment(storage_migration, monkeypatch):
    case = storage_migration
    plan = storage_plan(*case.case)
    case.source.write_bytes(case.source.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="计划已变化"):
        update_storage(*case.case, plan["plan_fingerprint"])
    plan = storage_plan(*case.case)
    case.state.write_bytes(case.state.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="计划已变化"):
        update_storage(*case.case, plan["plan_fingerprint"])
    plan = storage_plan(*case.case)
    case.service["status"] = "RUNNING"
    with pytest.raises(RuntimeError, match="仍有 HTTP"):
        update_storage(*case.case, plan["plan_fingerprint"])
    case.service["status"] = "STOPPED"
    marker = case.deployment.root / "projects/default/P046/.info/gui_sessions/active.json"
    manager.write_json(marker, {"session_id": "test"})
    monkeypatch.setattr(storage, "run_json", lambda *args: False)
    with pytest.raises(RuntimeError, match="托管 Maya"):
        update_storage(*case.case, plan["plan_fingerprint"])
    assert not case.target.exists() and not case.deployment.directory.exists()


def test_storage_rollback_refuses_replaced_map_or_backup(storage_migration):
    case = storage_migration
    plan = storage_plan(*case.case)
    outcome = update_storage(*case.case, plan["plan_fingerprint"])
    applied = case.target.read_bytes()
    case.target.write_bytes(applied + b"\n")
    with pytest.raises(ValueError, match="未回退"):
        update_storage(*case.case, plan["plan_fingerprint"], rollback=True)
    assert case.target.read_bytes() == applied + b"\n"
    case.target.write_bytes(applied)
    Path(outcome["backup"]).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="未回退"):
        update_storage(*case.case, plan["plan_fingerprint"], rollback=True)
    assert case.target.read_bytes() == applied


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
    manager.write_json(deployment.profile, {"mayapy": str(deployment.directory / "missing.exe")})
    args = SimpleNamespace(action="start", startup=True, attempts=2, retry_delay=0)
    result = manager.logged_service(deployment, args)
    assert result["status"] == "ERROR" and "mayapy" in result["error"]
    receipt = manager.read_json(deployment.directory / "last_startup_result.json")
    assert all(row["result"]["status"] == "ERROR" for row in receipt["attempts"])
    assert len(receipt["attempts"]) == 2 and not deployment.active.exists()
