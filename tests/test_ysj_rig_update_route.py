from pathlib import Path

import pytest

from cgi_pipeline.core import run_archive, scene_files, workspace, workspace_storage
from cgi_pipeline.execution import execute_api
from test_workspace import root

STAGE = "pipeline.workspace.stage_scene"
ROUTE = "ysj/rig_update"


@pytest.fixture
def route(root, monkeypatch):
    path = root / "brain/project/ysj/rig_update"
    monkeypatch.setattr(workspace_storage, "RIG_UPDATE_ROOT", path)
    return path


def start(route, task, name, category=None, **fields):
    payload = {
        "task_id": task, "project": "ysj", "workspace_project": ROUTE,
        "business_task_id": f"{category}-{name}" if category else "prp-nmwHammer", "asset_name": name,
        "api_id": STAGE, "api_params": {"source_path": str(route.parent / "source.ma")},
    }
    payload.update(fields)
    if category is not None:
        payload["api_params"]["asset_type"] = category
    workspace.start_operation(payload, "api")
    return payload


@pytest.mark.parametrize(("category", "asset"), [("chr", "ttxgD"), ("prp", "nmwHammer")])
def test_native_staging_and_recovery_share_the_asset_workspace(route, category, asset):
    first = start(route, "api-first", asset, category)
    expected = route / category / asset
    assert Path(first["run_dir"]) == expected
    wid = f"{category}-{asset}"
    assert workspace.verify_workspace_identity(expected, wid, ROUTE, wid)
    assert workspace._validate_run_identity(expected, wid, None)[0] == expected
    second = start(route, "api-second", "untitled", workspace_id=first["workspace_id"],
                   business_task_id=None)
    assert second["run_dir"] == first["run_dir"]
    assert second["asset_name"] == asset and second["business_task_id"] == wid
    for payload, extension in ((first, ".ma"), (second, ".blend")):
        source = route.parent / f"source{extension}"
        source.write_bytes(extension.encode())
        result = execute_api(STAGE, {"source_path": str(source)}, payload)
        assert result["status"] == "SUCCESS"
        staged = Path(result["output"]["staged_path"])
        assert staged == expected / source.name
        assert staged.read_bytes() == source.read_bytes()
        assert scene_files.is_managed_path(staged, run_archive.PROJECT_ROOT)


def test_other_workspaces_keep_their_original_paths(route):
    for namespace in ("ysj/RigUpdate", "ysj/proxyRig", "other/rig_update"):
        result = start(route, "api-first", "nmwHammer", workspace_project=namespace)
        assert Path(result["run_dir"]) == run_archive.PROJECT_ROOT / "projects" / namespace / "prp-nmwHammer"
    assert not route.exists()


def test_missing_class_and_conflicting_reuse_are_rejected(route):
    with pytest.raises(workspace.WorkspaceError) as exc:
        start(route, "api-first", "nmwHammer")
    assert exc.value.code == "WORKSPACE_ASSET_TYPE_REQUIRED"
    assert not route.exists()
    start(route, "api-first", "nmwHammer", "prp")
    for asset, category in (("nmwHammer", "chr"), ("xgToken", "prp")):
        with pytest.raises(workspace.WorkspaceError, match="asset or category"):
            start(route, "api-second", asset, category, business_task_id="prp-nmwHammer")
    assert not (route / "chr").exists()
    assert not (route / "prp/xgToken").exists()


def test_other_brain_files_and_unbound_folders_are_outside_scene_guard(route):
    assert not scene_files.is_managed_path(route.parent / "outside.ma", run_archive.PROJECT_ROOT)
    unbound = route / "prp/nmwHammer"
    unbound.mkdir(parents=True)
    assert not scene_files.is_managed_path(unbound / "unbound.ma", run_archive.PROJECT_ROOT)
    with pytest.raises(workspace.WorkspaceError):
        workspace._validate_workspace_location(unbound, "other/rig_update")


def test_same_asset_operations_share_the_directory_with_separate_receipts(route):
    first = start(route, "api-first", "nmwHammer", "prp")
    second = start(route, "api-second", "nmwHammer", "prp")
    assert first["run_dir"] == second["run_dir"] == str(route / "prp/nmwHammer")
    assert first["operation_dir"] != second["operation_dir"]
    with pytest.raises(workspace.WorkspaceError):
        start(route, "api-other", "nmwHammer", "prp", business_task_id="prp-anotherAsset")
    assert not (route / "prp/anotherAsset").exists()
