"""Bind the Blender open operation to its registered API contract."""

from functools import partial

from cgi_pipeline.capabilities.blender.asset.blender_open_scene.blender_open_scene import (
    execute as _implementation,
)
from cgi_pipeline.capabilities.runtime import execute_operation


def execute(params, context):
    startup_scene = context.extras.get("blender_startup_scene") is True
    return execute_operation(partial(_implementation, startup_scene=startup_scene), params, context)
