"""Contract and regression checks for opening a Blender input in its owned workspace."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cgi_pipeline.capabilities.blender.asset.blender_open_scene import blender_open_scene
from cgi_pipeline.catalog import snapshot
from cgi_pipeline.core.scene_open import build_open_code
from cgi_pipeline.core.scene_session import _stage
from cgi_pipeline.server.scoped_templates import scoped_templates


@pytest.fixture
def blender(monkeypatch):
    data = SimpleNamespace(filepath="", is_dirty=False)
    calls = []

    def open_mainfile(*, filepath, load_ui):
        data.filepath = filepath
        calls.append((filepath, load_ui))
        return {"FINISHED"}

    wm = SimpleNamespace(open_mainfile=open_mainfile)
    bpy = SimpleNamespace(data=data, ops=SimpleNamespace(wm=wm))
    monkeypatch.setitem(sys.modules, "bpy", bpy)
    return bpy, calls


def test_stages_native_input_and_retains_its_origin(tmp_path, blender):
    _, calls = blender
    work = tmp_path / "workspace"
    work.mkdir()
    origin = tmp_path / "published"
    origin.mkdir()
    source = origin / "prop.blend"
    source.write_bytes(b"published scene")
    staged, copied = _stage(str(source), work)
    assert copied
    payload = {"parameters": {"file_path": str(source)}, "workspace_id": "delivery",
               "run_dir": str(work), "source_path": staged}

    first = blender_open_scene.execute(payload)
    second = blender_open_scene.execute(payload)

    target = work / source.name
    assert first["status"] == second["status"] == "SUCCESS"
    assert first["output"] == second["output"] == {
        "scene": str(target), "source": {"origin": str(source)}, "native_dirty": False, "clean_state": "CLEAN",
    }
    assert calls == [(str(target), False), (str(target), False)]
    assert target.read_bytes() == source.read_bytes() == b"published scene"
    origins = json.loads((work / ".info" / "staged_origins.json").read_text("utf-8"))
    assert Path(origins[source.name]) == origin


def test_dirty_scene_is_kept_without_staging_or_loading(tmp_path, blender):
    bpy, calls = blender
    bpy.data.is_dirty = True
    bpy.data.filepath = str(tmp_path / "previous.blend")
    source = tmp_path / "second.blend"
    source.write_bytes(b"second scene")
    work = tmp_path / "workspace"
    work.mkdir()

    staged, _ = _stage(str(source), work)
    receipt = blender_open_scene.execute({"parameters": {"file_path": str(source)},
                                         "workspace_id": "delivery", "run_dir": str(work),
                                         "source_path": staged}, startup_scene=True)

    assert receipt["status"] == "BLOCKED"
    assert receipt["output"]["scene"] == bpy.data.filepath
    assert not calls
    assert bpy.data.is_dirty


def test_verified_background_startup_can_open_when_native_flag_is_dirty(tmp_path, blender):
    bpy, calls = blender
    bpy.data.is_dirty = True
    work = tmp_path / "workspace"
    work.mkdir()
    source = tmp_path / "published.blend"
    source.write_bytes(b"native scene")
    staged, _ = _stage(str(source), work)
    payload = {"parameters": {"file_path": str(source)}, "workspace_id": "delivery",
               "run_dir": str(work), "source_path": staged}
    assert blender_open_scene.execute(payload)["status"] == "BLOCKED"

    opened = blender_open_scene.execute(payload, startup_scene=True)
    assert opened["status"] == "SUCCESS"
    assert opened["output"]["clean_state"] == "UNKNOWN"
    assert calls == [(staged, False)]


def test_unstaged_published_path_is_rejected(tmp_path, blender):
    _, calls = blender
    source = tmp_path / "external.blend"
    source.write_bytes(b"external scene")
    work = tmp_path / "workspace"
    work.mkdir()

    receipt = blender_open_scene.execute({"parameters": {"file_path": str(source)},
                                         "workspace_id": "delivery", "run_dir": str(work),
                                         "source_path": str(source)})
    assert receipt["status"] == "BLOCKED"
    assert not calls


def test_workflow_continues_to_use_the_same_blender_loader(tmp_path, blender):
    _, calls = blender
    source = tmp_path / "workflow.blend"
    source.write_bytes(b"workflow scene")
    namespace = {}
    exec(build_open_code(str(source), "blender"), namespace)
    assert namespace["result"]["scene"] == str(source)
    assert calls == [(str(source), False)]


def test_scoped_open_accepts_the_exact_blender_session_and_native_input():
    specs, version = snapshot()
    spec = specs["blender.asset.blender_open_scene"]
    template, = scoped_templates(spec, version)
    assert template["tool"] == "open_scene"
    assert spec["executor"] == "blender"
    assert {tuple(item["path"]) for item in template["requires_binding"]} == {
        ("session_id",), ("call", "params", "file_path"),
    }
