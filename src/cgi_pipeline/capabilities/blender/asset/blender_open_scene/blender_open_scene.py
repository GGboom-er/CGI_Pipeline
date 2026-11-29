"""Open a native Blender input through the existing workspace staging path."""

from pathlib import Path
import time

from cgi_pipeline.core.receipt import make_receipt
from cgi_pipeline.core.scene_open import open_blender_scene


def _bpy():
    import bpy

    return bpy


def execute(payload: dict, *, startup_scene: bool = False) -> dict:
    started_at = time.time()
    file_path = Path(payload["parameters"]["file_path"])
    if not file_path.is_absolute() or file_path.suffix.lower() != ".blend":
        return make_receipt("blender_open_scene", "ERROR", started_at,
                            error="file_path 必须是 .blend 文件的绝对路径。")

    staged = payload.get("source_path")
    if not payload.get("workspace_id") or not payload.get("run_dir") or not staged:
        return make_receipt("blender_open_scene", "BLOCKED", started_at,
                            error="打开 Blender 场景需要 CGI 工作区内已暂存的输入。")

    run_dir = Path(payload["run_dir"]).resolve()
    target = Path(staged).resolve()
    if not target.is_relative_to(run_dir) or target.suffix.lower() != ".blend" or not target.is_file():
        return make_receipt("blender_open_scene", "BLOCKED", started_at,
                            error="Blender 场景副本不在当前 CGI 工作区或不是有效的 .blend 文件。")

    bpy = _bpy()
    if bpy.data.is_dirty and (not startup_scene or bpy.data.filepath):
        return make_receipt("blender_open_scene", "BLOCKED", started_at,
                            error="无法确认 Blender 当前场景干净，请继续原会话或使用新会话打开。",
                            output={"scene": bpy.data.filepath, "native_dirty": True, "clean_state": "UNKNOWN"})

    actual = open_blender_scene(bpy, str(target))
    native_dirty = bool(bpy.data.is_dirty)
    return make_receipt(
        "blender_open_scene", "SUCCESS", started_at,
        summary_input=file_path.name,
        summary_action="已打开 Blender 工作区场景",
        output={"scene": actual, "source": {"origin": str(file_path.resolve())},
                "native_dirty": native_dirty, "clean_state": "UNKNOWN" if native_dirty else "CLEAN"},
    )
