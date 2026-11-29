from __future__ import annotations

import json
import sys
from types import ModuleType

from cgi_pipeline.catalog import reload as reload_catalog
from cgi_pipeline.core import run_archive
from cgi_pipeline.core.scene_open import build_open_code
from cgi_pipeline.execution import execute_api
from cgi_pipeline.capabilities.maya.asset.maya_open_scene import maya_open_scene
from cgi_pipeline.hosts.maya import scene_open


class FakeCmds:
    def __init__(self):
        self.scene = "previous.ma"
        self.modified = True
        self.calls = []
        self.directory_mappings = {}
        self.maps_enabled = False

    def dirmap(self, **kwargs):
        if kwargs.get("query"):
            return self.maps_enabled
        if kwargs.get("getAllMappings"):
            return [value for pair in self.directory_mappings.items() for value in pair]
        if "enable" in kwargs:
            self.maps_enabled = kwargs["enable"]
        elif "mapDirectory" in kwargs:
            source, target = kwargs["mapDirectory"]
            self.directory_mappings[source] = target
        elif "unmapDirectory" in kwargs:
            self.directory_mappings.pop(kwargs["unmapDirectory"])

    def file(self, *args, **kwargs):
        if kwargs.get("query") and kwargs.get("sceneName"):
            return self.scene
        if kwargs.get("query") and kwargs.get("modified"):
            return self.modified
        self.calls.append((args, kwargs))
        if self.modified and not kwargs.get("force"):
            raise RuntimeError("Unsaved changes")
        if kwargs.get("new"):
            self.scene = ""
        elif kwargs.get("open"):
            self.scene = str(args[0])
        self.modified = False
        return self.scene

    def ls(self, **kwargs):
        if kwargs.get("type") == "mesh":
            return ["|geo|bodyShape", "|geo|eyeShape"]
        if kwargs.get("type") == "joint":
            return ["|rig|root", "|rig|jaw", "|rig|eye"]
        return []


def _execute(monkeypatch, root, params, cmds=None):
    fake_cmds = cmds or FakeCmds()
    monkeypatch.setattr(maya_open_scene, "REPOSITORY_ROOT", root)
    monkeypatch.setattr(maya_open_scene, "_maya_cmds", lambda: fake_cmds)
    reload_catalog()
    receipt = execute_api(
        "maya.asset.maya_open_scene",
        params,
        context={"execution_mode": "local", "host": "maya"},
    )
    return receipt, fake_cmds


def test_registered_api_opens_sandbox_scene_and_reports_counts(tmp_path, monkeypatch):
    scene = tmp_path / "projects" / "ysj" / "task" / "face.ma"
    scene.parent.mkdir(parents=True)
    scene.write_text("// Maya ASCII", encoding="ascii")

    receipt, cmds = _execute(
        monkeypatch,
        tmp_path,
        {"file_path": str(scene), "new_scene": False, "force": True},
    )

    assert receipt["status"] == "SUCCESS"
    assert receipt["output"]["scene"] == scene.resolve().as_posix()
    assert receipt["output"]["modified"] is False
    assert receipt["output"]["mesh_count"] == 2
    assert receipt["output"]["joint_count"] == 3
    assert cmds.calls == [((scene.resolve().as_posix(),), {"open": True, "force": True})]


def test_new_scene_ignores_file_path_and_uses_force(tmp_path, monkeypatch):
    receipt, cmds = _execute(
        monkeypatch,
        tmp_path,
        {"file_path": "Z:/outside.ma", "new_scene": True, "force": True},
    )

    assert receipt["status"] == "SUCCESS"
    assert receipt["output"]["scene"] == ""
    assert cmds.calls == [((), {"new": True, "force": True})]


def test_open_scene_blocks_paths_outside_sandbox(tmp_path, monkeypatch):
    scene = tmp_path / "outside.ma"
    scene.write_text("// Maya ASCII", encoding="ascii")

    receipt, cmds = _execute(
        monkeypatch,
        tmp_path,
        {"file_path": str(scene), "new_scene": False, "force": True},
    )

    assert receipt["status"] == "BLOCKED"
    assert receipt["output"]["blocked_target"] == scene.resolve().as_posix()
    assert cmds.calls == []


def test_open_scene_rejects_missing_and_non_maya_files(tmp_path, monkeypatch):
    sandbox = tmp_path / "projects" / "ysj" / "task"
    sandbox.mkdir(parents=True)
    text_file = sandbox / "face.txt"
    text_file.write_text("not a Maya scene", encoding="ascii")

    bad_format, _ = _execute(
        monkeypatch,
        tmp_path,
        {"file_path": str(text_file), "new_scene": False, "force": True},
    )
    missing, _ = _execute(
        monkeypatch,
        tmp_path,
        {"file_path": str(sandbox / "missing.mb"), "new_scene": False, "force": True},
    )

    assert bad_format["status"] == "ERROR"
    assert "仅支持 .ma 和 .mb" in bad_format["error"]
    assert missing["status"] == "ERROR"
    assert "场景文件不存在" in missing["error"]


def test_force_false_does_not_discard_modified_scene(tmp_path, monkeypatch):
    scene = tmp_path / "runs" / "task" / "face.mb"
    scene.parent.mkdir(parents=True)
    scene.write_bytes(b"FOR8")
    cmds = FakeCmds()

    receipt, cmds = _execute(
        monkeypatch,
        tmp_path,
        {"file_path": str(scene), "new_scene": False, "force": False},
        cmds,
    )

    assert receipt["status"] == "ERROR"
    assert receipt["error_code"] == "API_OPERATION_ERROR"
    assert "unsaved changes" in receipt["error"].lower()
    assert cmds.calls == []
    assert cmds.scene == "previous.ma"
    assert cmds.modified is True


def _migrated_scene(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    root.mkdir()
    source, target = tmp_path / "retired-old-location", tmp_path / "archive"
    workspace = target / "projects" / "default" / "restored"
    (workspace / ".info").mkdir(parents=True)
    state = {"wf_id": "restored", "project": "default"}
    (workspace / ".info" / "run_state.json").write_text(json.dumps(state), encoding="utf-8")
    scene = workspace / "example.ma"
    scene.write_text("// Original Maya scene", encoding="utf-8")
    routes = {"schema_version": 1,
              "migrations": [{"source": str(source), "target": str(target)}],
              "workspaces": [{"workspace_id": "restored", "project": "default", "path": str(workspace)}]}
    (root / "storage_map.json").write_text(json.dumps(routes), encoding="utf-8")
    monkeypatch.setattr(run_archive, "PROJECT_ROOT", root)
    monkeypatch.setattr(scene_open, "REPOSITORY_ROOT", root)
    return root, source, target, scene


def test_both_open_entries_apply_the_same_registered_pinned_maya_mappings(tmp_path, monkeypatch):
    root, source, target, scene = _migrated_scene(tmp_path, monkeypatch)
    old_scene = source / scene.relative_to(target)
    receipt, cmds = _execute(monkeypatch, root, {"file_path": str(old_scene), "force": True})
    assert receipt["status"] == "SUCCESS"
    assert receipt["output"]["scene"] == scene.as_posix()
    expected = {(source / "projects").as_posix(): (target / "projects").as_posix()}
    assert cmds.directory_mappings == expected and cmds.maps_enabled

    fake_cmds = FakeCmds()
    maya = ModuleType("maya")
    maya.cmds = fake_cmds
    monkeypatch.setitem(sys.modules, "maya", maya)
    monkeypatch.setitem(sys.modules, "maya.cmds", fake_cmds)
    context = {}
    exec(build_open_code(scene.as_posix(), "maya"), context)
    assert context["result"]["scene"] == scene.as_posix()
    assert fake_cmds.directory_mappings == expected and fake_cmds.maps_enabled
    assert scene.read_text(encoding="utf-8") == "// Original Maya scene"


def test_open_refuses_conflicting_existing_maya_map_before_replacing_current_scene(tmp_path, monkeypatch):
    root, source, _, scene = _migrated_scene(tmp_path, monkeypatch)
    cmds = FakeCmds()
    existing = {source.as_posix(): (tmp_path / "someone-elses-archive").as_posix()}
    cmds.directory_mappings = existing.copy()
    cmds.maps_enabled = True
    receipt, _ = _execute(monkeypatch, root, {"file_path": str(scene), "force": True}, cmds)
    assert receipt["status"] == "ERROR" and "目录映射与 CGI 迁移冲突" in receipt["error"]
    assert cmds.calls == [] and cmds.directory_mappings == existing
