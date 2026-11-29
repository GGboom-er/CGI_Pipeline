"""API adapter for the migrated operation implementation."""

from dataclasses import replace

from cgi_pipeline.capabilities.maya.rig.maya_sync_rig_incremental.maya_sync_rig_incremental import execute as _implementation
from cgi_pipeline.capabilities.runtime import execute_operation

def execute(params, context):
    if not context.source_path:
        import maya.cmds as cmds
        scene_path = cmds.file(query=True, sceneName=True)
        if scene_path:
            context = replace(context, source_path=scene_path)
    return execute_operation(_implementation, params, context)
