import json
from pathlib import Path

import pytest

from cgi_pipeline.catalog import snapshot
from cgi_pipeline.execution import execute_api
from cgi_pipeline.server.scoped_templates import scoped_templates

API = "pipeline.workspace.stage_scene"


@pytest.mark.parametrize("extension", [".blend", ".ma", ".mb"])
def test_stages_native_scene_in_bound_workspace_and_reuses_exact_copy(tmp_path, extension):
    source = tmp_path / ("scene" + extension)
    source.write_bytes(b"first source")
    run = tmp_path / "workspace"
    run.mkdir()
    context = {"workspace_id": "stage-test", "run_dir": str(run)}

    first = execute_api(API, {"source_path": str(source)}, context)
    repeat = execute_api(API, {"source_path": str(source)}, context)
    assert first["status"] == repeat["status"] == "SUCCESS"
    original = Path(first["output"]["staged_path"])
    assert original.parent == run and original.read_bytes() == source.read_bytes()
    assert first["output"]["copied"] and not repeat["output"]["copied"]
    origins = json.loads((run / ".info/staged_origins.json").read_text(encoding="utf-8"))
    assert Path(origins[original.name]) == source.parent

    source.write_bytes(b"second source")
    changed = execute_api(API, {"source_path": str(source)}, context)
    assert changed["status"] == "SUCCESS"
    revised = Path(changed["output"]["staged_path"])
    assert revised != original and revised.parent == run
    assert original.read_bytes() == b"first source"
    assert revised.read_bytes() == source.read_bytes() == b"second source"


def test_missing_source_and_unbound_workspace_fail(tmp_path):
    source = tmp_path / "missing.blend"
    run = tmp_path / "workspace"
    run.mkdir()
    unbound = execute_api(API, {"source_path": str(source)}, {})
    missing = execute_api(API, {"source_path": str(source)},
                          {"workspace_id": "stage-test", "run_dir": str(run)})
    assert unbound["status"] == "BLOCKED"
    assert missing["status"] == "ERROR" and missing["error_code"] == "WORKSPACE_SOURCE_MISSING"
    assert not list(run.iterdir())


def test_scene_stage_uses_scoped_files_tool():
    specs, version = snapshot()
    template, = scoped_templates(specs[API], version)
    assert template["tool"] == "write_files"
    assert {tuple(item["path"]) for item in template["requires_binding"]} == {
        ("call", "params", "source_path"),
    }

_LEGACY_OCIO = "//192.0.2.10/film_asset/launcher/rez_library/plug-ins/ocio/aces_1.2/config.ocio"
_PROJECT_OCIO = "<MAYA_RESOURCES>/OCIO-configs/Maya2022-default/config.ocio"


def _scene_bytes(config_path, newline=b"\n"):
    return newline.join((
        b'//Maya ASCII 2025 scene',
        b'createNode transform -n "cache";',
        b'\tsetAttr ".v" yes;',
        b'select -ne :defaultColorMgtGlobals;',
        b'\tsetAttr ".cfe" yes;',
        f'\tsetAttr ".cfp" -type "string" "{config_path}";'.encode(),
        b'\tsetAttr ".wsn" -type "string" "ACES - ACEScg";',
        b'\tsetAttr ".vn" -type "string" "sRGB";',
        b'select -ne :hardwareRenderGlobals;',
        b'\tsetAttr ".ctrs" 256;',
        b'',
    ))


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_prepares_approved_maya_ocio_copy_preserving_source_and_other_commands(tmp_path, monkeypatch, newline):
    from cgi_pipeline.capabilities.pipeline.workspace.stage_scene import maya_ocio

    monkeypatch.setattr(maya_ocio, "_probe_config",
                        lambda value: "available" if value == _PROJECT_OCIO else "timeout")
    source_dir = tmp_path / "published"
    source_dir.mkdir()
    source = source_dir / "prop.ma"
    data = _scene_bytes(_LEGACY_OCIO, newline)
    source.write_bytes(data)
    run = tmp_path / "workspace"
    run.mkdir()
    context = {"project": "ysj", "workspace_id": "ocio", "run_dir": str(run)}
    params = {"source_path": str(source), "prepare_maya_ocio": True}
    first = execute_api(API, params, context)
    again = execute_api(API, params, context)
    assert first["status"] == again["status"] == "SUCCESS"
    output = first["output"]
    staged, to_open = Path(output["staged_path"]), Path(output["open_path"])
    assert output["ocio"] == {"status": "project_fallback", "source_config": _LEGACY_OCIO,
                               "target_config": _PROJECT_OCIO, "source_config_status": "timeout"}
    assert source.read_bytes() == staged.read_bytes() == data
    assert to_open.parent == run and to_open != staged
    assert again["output"]["open_path"] == str(to_open)
    assert not again["output"]["copied"]
    result = to_open.read_bytes()
    assert _PROJECT_OCIO.encode() in result and b'"ACEScg"' in result
    assert _LEGACY_OCIO.encode() not in result
    before = b"select -ne :defaultColorMgtGlobals;"
    after = b"select -ne :hardwareRenderGlobals;"
    assert result.split(before)[0] == data.split(before)[0]
    assert result.split(after)[1] == data.split(after)[1]
    if newline == b"\r\n":
        assert b"\n" not in result.replace(b"\r\n", b"")
    origins = json.loads((run / ".info/staged_origins.json").read_text(encoding="utf-8"))
    assert Path(origins[to_open.name]) == source_dir


def test_keeps_readable_maya_ocio_and_blocks_unapproved_file(tmp_path):
    local_ocio = tmp_path / "reference.ocio"
    local_ocio.write_text("ocio_profile_version: 2", encoding="utf-8")
    source = tmp_path / "rig.ma"
    run = tmp_path / "workspace"
    run.mkdir()
    params = {"source_path": str(source), "prepare_maya_ocio": True}
    context = {"project": "ysj", "workspace_id": "ocio", "run_dir": str(run)}
    source.write_bytes(_scene_bytes(local_ocio.as_posix()))
    result = execute_api(API, params, context)
    assert result["status"] == "SUCCESS"
    assert result["output"]["open_path"] == result["output"]["staged_path"]
    assert result["output"]["ocio"]["status"] == "verified"

    local_ocio.unlink()
    result = execute_api(API, params, context)
    assert result["status"] == "BLOCKED"
    assert result["error_code"] == "WORKSPACE_OCIO_CONFIG_UNRESOLVED"
    assert str(local_ocio.as_posix()) in result["error"]
    assert "open_path" not in result["output"]


def test_blocks_multiple_maya_ocio_settings_and_binary_input(tmp_path):
    source = tmp_path / "rig.ma"
    source.write_bytes(_scene_bytes(_LEGACY_OCIO) * 2)
    run = tmp_path / "workspace"
    run.mkdir()
    context = {"project": "ysj", "workspace_id": "ocio", "run_dir": str(run)}
    result = execute_api(API, {"source_path": str(source), "prepare_maya_ocio": True}, context)
    assert result["status"] == "BLOCKED"
    assert result["error_code"] == "WORKSPACE_OCIO_SCENE_UNRECOGNIZED"
    assert "open_path" not in result["output"]

    binary = tmp_path / "rig.mb"
    binary.write_bytes(b"maya binary fixture")
    result = execute_api(API, {"source_path": str(binary), "prepare_maya_ocio": True}, context)
    assert result["status"] == "BLOCKED"
    assert result["error_code"] == "WORKSPACE_OCIO_FORMAT_UNSUPPORTED"
    assert not (run / binary.name).exists()


def test_default_staging_does_not_prepare_maya_ocio(tmp_path):
    source = tmp_path / "external.ma"
    source.write_bytes(_scene_bytes(_LEGACY_OCIO))
    run = tmp_path / "workspace"
    run.mkdir()
    context = {"project": "ysj", "workspace_id": "ocio", "run_dir": str(run)}
    result = execute_api(API, {"source_path": str(source)}, context)
    assert result["status"] == "SUCCESS"
    assert "open_path" not in result["output"]
    assert Path(result["output"]["staged_path"]).read_bytes() == source.read_bytes()
