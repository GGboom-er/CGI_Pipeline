"""Read ordered intersections on one named mesh for viewport landmark fitting."""

from __future__ import annotations

import time

from cgi_pipeline.contracts import make_api_receipt
from . import scene_observation as observation
from .scene_observation_view import clipped_ray, native_view, view_state

_API_ID = "maya.scene.viewport.mesh_ray"


def _mesh(cmds, path):
    identity = observation.node_identity(cmds, path)
    if identity["type"] == "transform":
        shapes = cmds.listRelatives(path, shapes=True, noIntermediate=True,
                                    fullPath=True, type="mesh") or []
        if len(shapes) != 1:
            raise ValueError("Expected exactly one non-intermediate mesh below the transform")
        path = shapes[0]
        identity = observation.node_identity(cmds, path)
    if identity["type"] != "mesh" or cmds.getAttr(path + ".intermediateObject"):
        raise ValueError("Expected an exact non-intermediate polygon mesh path")
    return path, identity


def _isolated_faces(cmds, panel, shape):
    """None means the whole instance; an explicit subset contains mesh polygon IDs."""
    import maya.api.OpenMaya as om

    if not cmds.isolateSelect(panel, query=True, state=True):
        return None, None
    set_name = cmds.isolateSelect(panel, query=True, viewObjects=True)
    selection = om.MSelectionList()
    selection.add(set_name)
    members = om.MFnSet(selection.getDependNode(0)).getMembers(True)
    faces = set()
    for index in range(members.length()):
        try:
            dag, component = members.getComponent(index)
        except TypeError:  # The set can also contain a non-DAG dependency node.
            continue
        member = dag.fullPathName()
        if component.isNull():
            if shape == member or shape.startswith(member + "|"):
                return set_name, None
        elif member == shape and component.hasFn(om.MFn.kMeshPolygonComponent):
            fc = om.MFnSingleIndexedComponent(component)
            if fc.isComplete:
                return set_name, None
            faces.update(fc.getElements())
    if not faces:
        raise ValueError("Target mesh instance has no polygon surfaces in this panel's isolate set")
    return set_name, frozenset(faces)


def _ray_hits(mesh, origin, direction, length, faces=None):
    import maya.api.OpenMaya as om

    subset = {"faceIds": sorted(faces), "idsSorted": True} if faces is not None else {}
    hit = mesh.allIntersections(om.MFloatPoint(origin), om.MFloatVector(direction),
                                om.MSpace.kWorld, length, False, sortHits=True, **subset)
    if hit is None:
        return []
    if len(hit[0]) > 32:
        raise ValueError("More than 32 crossings at one pixel; choose a less ambiguous region")
    rows = []
    for point, distance, face in zip(hit[0], hit[1], hit[2]):
        if rows and abs(distance - rows[-1]["distance"]) <= 0.00001:
            continue
        rows.append({"position": [float(point.x), float(point.y), float(point.z)],
                     "distance": float(distance), "face": int(face)})
    return rows


def mesh_ray(params, context):
    started = time.perf_counter()
    api_id = str(context.extras.get("_api_id") or _API_ID)
    version = str(context.extras.get("_api_version") or "1.1.0")
    try:
        import maya.api.OpenMaya as om

        cmds = context.extras["cmds_module"]
        panel = params["panel"]
        before = observation._native_state(cmds, panel)
        current = before["observation"]
        expected = params.get("expected_view")
        if expected is not None and (not isinstance(expected, dict) or any(
                expected.get(key) != value for key, value in current.items())):
            raise ValueError("Current view differs from expected_view; capture it again")
        pixels = observation._pixels(params["pixels"], current["width"], current["height"])
        path, identity = _mesh(cmds, params["mesh"])
        selection = om.MSelectionList()
        selection.add(path)
        mesh = om.MFnMesh(selection.getDagPath(0))
        view = native_view(cmds, panel)
        isolate_set, faces = _isolated_faces(cmds, panel, path)
        camera = view_state(cmds, panel, view, observation.node_identity, isolate_mesh=True)
        items = []
        for x, y in pixels:
            origin, direction, length = clipped_ray(view, x, current["height"] - 1 - y, camera)
            hits = _ray_hits(mesh, origin, direction, length, faces)
            midpoint = None
            if len(hits) == 2:
                midpoint = [(front + back) / 2 for front, back in
                            zip(hits[0]["position"], hits[1]["position"])]
            items.append({"image_xy_top_left": [x, y], "hits": hits,
                          "two_crossing_midpoint": midpoint})
        if (observation._native_state(cmds, panel) != before or
                _isolated_faces(cmds, panel, path) != (isolate_set, faces)):
            raise RuntimeError("The view or scene context changed during sampling")
        return make_api_receipt(api_id, version, "SUCCESS", started, input_data=dict(params),
                                output={"mesh": identity, "items": items, "count": len(items),
                                        "observation": current, "isolate_set": isolate_set})
    except Exception as exc:
        return make_api_receipt(api_id, version, "ERROR", started, input_data=dict(params),
                                error_code="MAYA_VIEWPORT_MESH_RAY_FAILED", error=str(exc),
                                recovery_hint="Capture a fresh viewport and verify the explicit mesh path.")
