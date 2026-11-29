"""Copy or mirror Maya skin weights with full-mesh native array readback validation."""

from __future__ import annotations

from typing import Any

import numpy as np

from cgi_pipeline.capabilities.maya.rig.rig_ops_common import (
    cmds_from,
    leaf_name,
    long_path,
    mesh as _mesh,
    receipt,
    started,
    undo_mutation,
)

from .tools import SkinClusterTools, resolve_skin as _skin


_SURFACE_ASSOCIATIONS = {"closestPoint", "rayCast", "closestComponent"}
_INFLUENCE_ASSOCIATIONS = {"closestJoint", "closestBone", "oneToOne", "label", "name"}
_MIRROR_MODES = {"XY", "YZ", "XZ"}


def copy_operation(params: dict, cmds) -> dict:
    if params.get("binding_policy", "copy_weights") == "inherit_source":
        from .inherit_binding import run
        return run(params, cmds)
    source, source_shape = _mesh(cmds, params["source_mesh"])
    target, target_shape = _mesh(cmds, params["target_mesh"])
    if source == target:
        raise ValueError("source_mesh and target_mesh must be different")
    source_skin = _skin(cmds, source_shape, params.get("source_skin_cluster") or "")
    target_skin = _skin(
        cmds, target_shape, params.get("target_skin_cluster") or "", required=False
    )
    create_missing = params.get("create_missing_target_skin_cluster", False)
    mirror = params.get("mirror", False)
    normalize = params.get("normalize", True)
    if not all(isinstance(value, bool) for value in (create_missing, mirror, normalize)):
        raise ValueError("create_missing_target_skin_cluster, mirror, and normalize must be boolean")
    if not target_skin and not create_missing:
        raise ValueError("Target mesh has no skinCluster; enable create_missing_target_skin_cluster")
    surface = params.get("surface_association", "closestPoint")
    if surface not in _SURFACE_ASSOCIATIONS:
        raise ValueError("surface_association must be closestPoint, rayCast, or closestComponent")
    associations = params.get("influence_association") or ["closestJoint", "oneToOne", "name"]
    if not isinstance(associations, list) or not 1 <= len(associations) <= 3:
        raise ValueError("influence_association must contain 1 to 3 strategies")
    if len(set(associations)) != len(associations) or not set(associations) <= _INFLUENCE_ASSOCIATIONS:
        raise ValueError("influence_association contains duplicate or unsupported strategies")
    mirror_mode = params.get("mirror_mode", "YZ")
    if mirror_mode not in _MIRROR_MODES:
        raise ValueError("mirror_mode must be XY, YZ, or XZ")
    source_influences = [
        long_path(cmds, node)
        for node in (cmds.skinCluster(source_skin, query=True, influence=True) or [])
    ]
    if not source_influences:
        raise ValueError("Source skinCluster has no influences")
    target_name = params.get("target_skin_name") or ""
    if target_name:
        target_name = leaf_name(target_name, "target_skin_name")

    state: dict[str, Any] = {"target_skin": target_skin, "created": False}

    def mutate():
        if not state["target_skin"]:
            binding = SkinClusterTools.create(cmds, target, source_influences,
                                              name=target_name, transaction=False)
            state["target_skin"] = binding["skin_cluster"]
            state["created"] = True
        copy_options = {
            "sourceSkin": source_skin,
            "destinationSkin": state["target_skin"],
            "noMirror": not mirror,
            "surfaceAssociation": surface,
            "influenceAssociation": list(associations),
            "normalize": normalize,
        }
        if mirror:
            copy_options["mirrorMode"] = mirror_mode
        cmds.copySkinWeights(**copy_options)
        return state["target_skin"]

    readback: dict[str, Any] = {}

    def verify(node):
        actual = _skin(cmds, target_shape, node)
        native = SkinClusterTools(cmds, target_shape, actual)
        if not native.influences:
            raise RuntimeError("Target skinCluster has no influences after copy")
        if native.vertex_count < 1:
            raise RuntimeError("Target mesh has no vertices")
        weights, _ = native.read(list(range(native.vertex_count)))
        if not np.isfinite(weights).all() or np.any(weights < 0):
            raise RuntimeError("Copied skin weights contain negative or non-finite values")
        totals = weights.sum(axis=1)
        error = float(np.max(np.abs(totals - 1.0)))
        if normalize and error > 1e-5:
            worst = int(np.argmax(np.abs(totals - 1.0)))
            raise RuntimeError(
                f"Copied weights are not normalized on vertex {worst}: {float(totals[worst])}")
        readback.update(vertex_count=native.vertex_count,
                        influence_count=len(native.influences),
                        max_normalization_error=error,
                        backend="MFnSkinCluster.getWeights")

    target_skin = undo_mutation(cmds, "maya.rig.skin.copy_weights", mutate, verify)
    return {"source_mesh": source, "target_mesh": target,
            "source_skin_cluster": source_skin, "target_skin_cluster": target_skin,
            "created_target_skin_cluster": state["created"],
            "surface_association": surface, "influence_association": list(associations),
            "mirror": mirror, "mirror_mode": mirror_mode, "normalize": normalize,
            "verification": readback}



def copy_weights(params: dict, context) -> dict:
    began = started()
    cmds = cmds_from(context)

    def run():
        if params.get("binding_policy", "copy_weights") == "inherit_source":
            return copy_operation(params, cmds)
        skin = SkinClusterTools.from_mesh(cmds, params["source_mesh"],
                                          params.get("source_skin_cluster") or "")
        options = {k: v for k, v in params.items()
                   if k not in {"source_mesh", "source_skin_cluster", "target_mesh"}}
        return skin.copy_weights_to(params["target_mesh"], **options)

    return receipt(context, "maya.rig.skin.copy_weights", began, params,
        "MAYA_RIG_SKIN_COPY_WEIGHTS_FAILED",
        "Use two valid meshes, an explicit source skinCluster, and supported association strategies.", run)
