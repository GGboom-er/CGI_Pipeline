"""Bounded Maya skin binding and weight mutation operations."""

from __future__ import annotations

import time
from typing import Any, Callable

from cgi_pipeline.contracts import ApiContext, make_api_receipt
from .tools import SkinClusterTools, output_mesh as _mesh, resolve_skin as _skin_cluster
from ..rig_ops_common import long_path as _long



def _cmds(context: ApiContext):
    cmds = context.extras.get("cmds_module")
    if cmds is None:
        raise RuntimeError("Maya execution context is required")
    return cmds


def _receipt(context: ApiContext, fallback: str, started: float,
             params: dict[str, Any], operation: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    api_id = str(context.extras.get("_api_id") or fallback)
    version = str(context.extras.get("_api_version") or "1.0.0")
    try:
        return make_api_receipt(api_id, version, "SUCCESS", started,
                                input_data=dict(params), output=operation())
    except Exception as exc:
        return make_api_receipt(
            api_id, version, "ERROR", started, input_data=dict(params),
            error_code="MAYA_SKIN_OPERATION_FAILED", error=str(exc),
            recovery_hint="Verify the mesh, skinCluster, influences, and bounded vertex rows.",
        )


def bind_skin(params: dict, context: ApiContext) -> dict:
    cmds = _cmds(context)
    def run():
        if params["action"] == "unbind":
            return SkinClusterTools.unbind(cmds, params["mesh"], params.get("skin_cluster") or "")
        if params["action"] != "bind":
            raise ValueError("Unsupported skin binding action")
        return SkinClusterTools.create(cmds, params["mesh"], params.get("joints") or [],
            name=params.get("name") or "", max_influences=params.get("max_influences", 4),
            bind_method=params.get("bind_method", 0), skinning_method=params.get("skinning_method", 0))
    return _receipt(context, "maya.rig.skin.bind", time.perf_counter(), params, run)


def set_weights(params: dict, context: ApiContext) -> dict:
    from .weights import write
    return _receipt(context, "maya.rig.skin.set_weights", time.perf_counter(), params,
                    lambda: write(params, context))


def influences(params: dict, context: ApiContext) -> dict:
    def run():
        skin = SkinClusterTools.from_mesh(_cmds(context), params["mesh"], params.get("skin_cluster") or "")
        action = params["action"]
        if action == "query":
            items = skin.get_influences()
        elif action == "add":
            items = skin.add_influences(params.get("joints") or [])
        elif action == "remove":
            items = skin.remove_influences(params.get("joints") or [], transfer_to=params.get("transfer_to") or "")
        elif action == "replace":
            items = skin.replace_influence(params.get("source") or "", params.get("target") or "")
        else:
            raise ValueError("Unsupported influence action")
        return {"skin_cluster": skin.cluster, "shape": skin.shape, "action": action,
                "influences": items, "count": len(items)}
    return _receipt(context, "maya.rig.skin.influences", time.perf_counter(), params, run)


def initialize_weights(params: dict, context: ApiContext) -> dict:
    def run():
        skin = SkinClusterTools.from_mesh(_cmds(context), params["mesh"], params.get("skin_cluster") or "")
        return skin.initialize_weights(params["root"], params.get("vertices") or None)
    return _receipt(context, "maya.rig.skin.initialize_weights", time.perf_counter(), params, run)


def rename_skin(params: dict, context: ApiContext) -> dict:
    def run():
        skin = SkinClusterTools.from_mesh(_cmds(context), params["mesh"], params.get("skin_cluster") or "")
        old = skin.cluster
        renamed = skin.rename(params.get("name") or "")
        return {"shape": skin.shape, "old_name": old, "skin_cluster": renamed}
    return _receipt(context, "maya.rig.skin.rename", time.perf_counter(), params, run)
