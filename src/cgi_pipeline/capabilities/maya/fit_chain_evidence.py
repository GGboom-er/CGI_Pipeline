"""Read geometry around a batch of explicitly named Fit chains."""

from __future__ import annotations

import math
import time
import uuid
from pathlib import Path

from cgi_pipeline.contracts import make_api_receipt
from .fit_chain_projection import write_projection
from .scene_observation import node_identity
from .scene_observation_ray import _mesh
from .fit_chain_sampling import SegmentSampler


_API_ID = "maya.scene.geometry.fit_chain_evidence"


def _basis(tangent, outward):
    if tangent.length() < 1e-8:
        raise ValueError("Coincident joints do not define a chain direction")
    x = tangent.normal()
    y = outward - x * (outward * x)
    if y.length() < 1e-8:
        raise ValueError("Outward reference is parallel to the chain")
    y.normalize()
    return x, y, (x ^ y).normal()


def _cut_edges(projected, triangles, radius):
    # Coordinates are (distance to plane, outward, lateral).
    eps = max(radius * 1e-6, 1e-8)
    coordinates = {}
    edges = set()
    for tri in triangles:
        if not min(projected[i][0] for i in tri) <= 0 <= max(projected[i][0] for i in tri):
            continue
        pts = [projected[i] for i in tri]
        crossings = set()
        for a, b in zip(pts, pts[1:] + pts[:1]):
            if abs(a[0]) <= eps:
                crossings.add(tuple(round(v / eps) for v in a[1:]))
            if abs(a[0]) > eps and abs(b[0]) > eps and a[0] * b[0] < 0:
                t = a[0] / (a[0] - b[0])
                crossings.add(tuple(round((u + t * (v - u)) / eps)
                                    for u, v in zip(a[1:], b[1:])))
        if len(crossings) != 2:
            continue
        a, b = sorted(crossings)
        if all(math.hypot(*key) * eps <= radius for key in (a, b)):
            edges.add((a, b))
            for key in (a, b):
                coordinates[key] = tuple(v * eps for v in key)
    return coordinates, edges


def _closed_loops(coordinates, edges):
    graph = {}
    for a, b in edges:
        graph.setdefault(a, set()).add(b)
        graph.setdefault(b, set()).add(a)
    pending = set(graph)
    while pending:
        start = min(pending)
        todo, visited = [start], set()
        while todo:
            key = todo.pop()
            if key in visited:
                continue
            visited.add(key)
            todo.extend(graph[key] - visited)
        pending.difference_update(visited)
        if len(visited) < 3 or any(len(graph[k]) != 2 for k in visited):
            continue
        loop, previous, node = [start], start, min(graph[start])
        while node != start:
            loop.append(node)
            previous, node = node, next(iter(graph[node] - {previous}))
        yield [coordinates[k] for k in loop]


def _contains_origin(loop):
    return sum((v[1] > 0) != (w[1] > 0) and
               (v[0] + (w[0] - v[0]) * (-v[1]) / (w[1] - v[1])) > 0
               for v, w in zip(loop, loop[1:] + loop[:1])) % 2


def _centroid(loop):
    edges = list(zip(loop, loop[1:] + loop[:1]))
    cross = [a[0] * b[1] - b[0] * a[1] for a, b in edges]
    signed = sum(cross)
    if abs(signed) < 1e-10:
        return None
    return [sum((a[i] + b[i]) * c for (a, b), c in zip(edges, cross)) / (3 * signed)
            for i in range(2)]


def _section(om, mesh, vertices, triangles, a, b, outward, radius, fraction, sampler=None):
    origin = a + (b - a) * fraction
    basis = _basis(b - a, outward)
    sampler = sampler or SegmentSampler(vertices, triangles)
    coords, triangles = sampler.section(a, b, basis, radius, fraction)
    points, edges = _cut_edges(coords, triangles, radius)
    choices = [loop for loop in _closed_loops(points, edges) if _contains_origin(loop)]
    sample = {"station": list(origin), "fraction": fraction}
    center = _centroid(choices[0]) if len(choices) == 1 else None
    if center is None:
        return {**sample, "state": "unresolved_contour", "center": None, "normal": None}
    world = origin + basis[1] * center[0] + basis[2] * center[1]
    hit = mesh.closestIntersection(om.MFloatPoint(*world), om.MFloatVector(*basis[1]),
                                   om.MSpace.kWorld, radius, False)
    normal = mesh.getPolygonNormal(hit[2], om.MSpace.kWorld).normal() if hit else None
    if normal is None or normal * basis[1] <= 0:
        return {**sample, "state": "unresolved_normal", "center": list(world), "normal": None}
    return {**sample, "state": "sampled", "center": list(world), "normal": list(normal),
            "face": int(hit[2])}


def _chain(om, cmds, request, meshes):
    mesh_path, identity = _mesh(cmds, request["mesh"])
    if mesh_path not in meshes:
        selection = om.MSelectionList().add(mesh_path)
        mesh = om.MFnMesh(selection.getDagPath(0))
        vertices = [om.MVector(p) for p in mesh.getPoints(om.MSpace.kWorld)]
        _, indices = mesh.getTriangles()
        counts, vertex_ids = mesh.getVertices()
        faces, start = [], 0
        for count in counts:
            faces.append(tuple(vertex_ids[start:start + count]))
            start += count
        triangles = list(zip(indices[0::3], indices[1::3], indices[2::3]))
        meshes[mesh_path] = mesh, vertices, triangles, faces, SegmentSampler(vertices, triangles)
    mesh, vertices, triangles, faces, sampler = meshes[mesh_path]
    names = request["joints"]
    if not isinstance(names, list) or not 2 <= len(names) <= 16 or len(set(names)) != len(names):
        raise ValueError("Each chain requires 2..16 distinct ordered joints")
    if any(node_identity(cmds, n)["type"] != "joint" for n in names):
        raise ValueError("Every chain item must be a joint")
    joints = [om.MVector(*cmds.xform(n, query=True, worldSpace=True, translation=True)) for n in names]
    raw = request["outward"]
    radius = float(request["radius"])
    if len(raw) != 3 or not all(math.isfinite(v) for v in raw) or not math.isfinite(radius) or radius <= 0:
        raise ValueError("Expected finite outward XYZ and positive radius")
    outward = om.MVector(*raw)
    basis = _basis(joints[-1] - joints[0], outward)
    samples = []
    for i, (a, b) in enumerate(zip(joints, joints[1:])):
        for fraction in request.get("fractions", [.5]):
            sample = _section(om, mesh, vertices, triangles, a, b, outward, radius, fraction, sampler)
            samples.append({"between": names[i:i + 2], **sample})
    item = {"id": request["id"], "mesh": identity, "joints": names, "samples": samples,
            "frame": {"origin": list(joints[0]), "longitudinal": list(basis[0]),
                      "outward": list(basis[1]), "lateral": list(basis[2])}}
    return item, (vertices, faces, joints, basis, radius)


def fit_chain_evidence(params, context):
    started = time.perf_counter()
    version = str(context.extras.get("_api_version") or "1.0.0")
    try:
        import maya.api.OpenMaya as om

        requests = params["chains"]
        if not isinstance(requests, list) or not 1 <= len(requests) <= 16:
            raise ValueError("Expected 1..16 chains")
        if any(not isinstance(r, dict) or not isinstance(r.get("id"), str) or not r["id"]
               for r in requests):
            raise ValueError("Each chain requires an ID")
        if len({r["id"] for r in requests}) != len(requests):
            raise ValueError("Chain IDs must be unique")
        sample_count = 0
        for request in requests:
            fractions = request.get("fractions", [.5])
            if (not isinstance(fractions, list) or not 1 <= len(fractions) <= 5 or
                    any(type(v) not in (int, float) or not 0 <= v <= 1 for v in fractions)):
                raise ValueError("Expected 1..5 finite section fractions in [0, 1]")
            sample_count += (len(request["joints"]) - 1) * len(fractions)
        if sample_count > 64:
            raise ValueError("Split requests above 64 section samples into smaller batches")
        cmds, meshes = context.extras["cmds_module"], {}
        items, views, artifacts = [], [], []
        for request in requests:
            item, geometry = _chain(om, cmds, request, meshes)
            items.append(item)
            views.append((item["id"], *geometry))
        if params.get("write_views", True):
            if not context.run_dir:
                raise ValueError("Orthographic output requires a managed run directory")
            target = Path(context.run_dir) / f"fit_chain_evidence_{uuid.uuid4().hex[:10]}.svg"
            write_projection(target, views)
            artifacts.append(target.as_posix())
        partial = any(s["state"] != "sampled" for item in items for s in item["samples"])
        return make_api_receipt(_API_ID, version, "PARTIAL" if partial else "SUCCESS", started,
                                input_data=dict(params), output={"items": items, "count": len(items)},
                                artifacts=artifacts)
    except Exception as exc:
        return make_api_receipt(_API_ID, version, "ERROR", started, input_data=dict(params),
                                error_code="MAYA_FIT_CHAIN_EVIDENCE_FAILED", error=str(exc))
