"""Complete skin weight operations with dense arrays and optional managed NPZ IO."""
from __future__ import annotations

import numpy as np

from .tools import SkinClusterTools
from .core import _cmds, _long, _mesh, _skin_cluster
from ...scene_data import load_arrays, save_arrays


def resolve(params, context):
    cmds = _cmds(context)
    _, shape = _mesh(cmds, params["mesh"])
    cluster = _skin_cluster(cmds, shape, params.get("skin_cluster") or "")
    return cmds, SkinClusterTools(cmds, shape, cluster)


def indices(values, count):
    array = np.asarray(values)
    if array.ndim != 1 or array.dtype.kind not in "iu" or not len(array):
        raise ValueError("vertex_indices must be a nonempty array of integers")
    if np.any(array < 0) or np.any(array >= count) or len(np.unique(array)) != len(array):
        raise ValueError("Vertex indices must be unique and within the target mesh")
    return array.astype(np.int64).tolist()


def numbers(values, label):
    raw = np.asarray(values)
    if raw.dtype.kind not in "iuf" or not np.isfinite(raw).all():
        raise ValueError(f"{label} must contain finite numeric values")
    return raw.astype(np.float64)


def sparse_rows(vertices, influences, weights, minimum):
    return [{"vertex": v, "weights": {name: float(w) for name, w in zip(influences, row)
                                       if w >= minimum}}
            for v, row in zip(vertices, weights)]


def read(params, context):
    cmds, native = resolve(params, context)
    requested = params.get("vertices") or []
    maximum = params.get("max_vertices", 50)
    if type(maximum) is not int or maximum < 1:
        raise ValueError("max_vertices must be a positive sampling budget")
    if params.get("all_vertices", False):
        if requested:
            raise ValueError("all_vertices cannot be combined with explicit vertices")
        vertices = list(range(native.vertex_count))
    elif requested:
        if len(requested) > maximum:
            raise ValueError("Explicit vertices exceed max_vertices; no silent truncation")
        vertices = indices(requested, native.vertex_count)
    else:
        vertices = list(range(min(maximum, native.vertex_count)))
    minimum = params.get("minimum_weight", 0.0001)
    if type(minimum) not in (int, float) or not np.isfinite(minimum) or not 0 <= minimum <= 1:
        raise ValueError("minimum_weight must be in 0..1")
    weights, blend = native.read(vertices)
    names = native.influences
    if params.get("influence"):
        name = _long(cmds, params["influence"])
        if name not in names:
            raise ValueError("Influence does not belong to this skinCluster")
        weights = weights[:, [names.index(name)]]; names = [name]
    result = {"shape": native.shape, "skin_cluster": native.cluster, "influences": names,
              "vertex_count": native.vertex_count, "count": len(vertices),
              "truncated": not requested and len(vertices) < native.vertex_count,
              "backend": "MFnSkinCluster.getWeights"}
    form = params.get("data_format", "rows")
    if form == "npz":
        result["data_path"] = save_arrays(params["output_path"], {
            "vertex_indices": vertices, "influences": names, "weights": weights,
            "blend_weights": blend, "skin_uuid": native.uuid})
    elif form == "arrays":
        result.update(vertex_indices=vertices, weights=weights.tolist(), blend_weights=blend.tolist())
    elif form == "rows":
        result["rows"] = sparse_rows(vertices, names, weights, minimum)
    else:
        raise ValueError("data_format must be rows, arrays, or npz")
    return result


def write(params, context):
    cmds, native = resolve(params, context)
    rows = params.get("vertices") or []
    array = params.get("weight_data") or {}
    file = params.get("data_path") or ""
    if sum(bool(x) for x in (rows, array, file)) != 1:
        raise ValueError("Supply exactly one of vertices, weight_data, or data_path")
    if file:
        array = load_arrays(file)
    if rows:
        vertices = indices([r["vertex"] for r in rows], native.vertex_count)
        values = np.zeros((len(rows), len(native.influences)))
        lookup = {name: i for i, name in enumerate(native.influences)}
        for i, row in enumerate(rows):
            if set(row) != {"vertex", "weights"} or not isinstance(row["weights"], dict):
                raise ValueError("Each vertex row must contain vertex and complete replacement weights")
            seen = set()
            for name, value in row["weights"].items():
                exact = _long(cmds, name)
                if exact in seen:
                    raise ValueError('Duplicate influence aliases in one weight row')
                seen.add(exact)
                if exact not in lookup or type(value) not in (int, float):
                    raise ValueError("Weight influences must belong to the skinCluster and values must be numeric")
                values[i, lookup[exact]] = value
    else:
        vertices = indices(array["vertex_indices"], native.vertex_count)
        names = [_long(cmds, str(name)) for name in array["influences"]]
        if len(set(names)) != len(names) or not set(names) <= set(native.influences):
            raise ValueError("Array influence names must be unique existing skin influences")
        source = numbers(array["weights"], "weights")
        if source.shape != (len(vertices), len(names)):
            raise ValueError("weights dimensions must equal vertex count by influence count")
        values = np.zeros((len(vertices), len(native.influences)))
        values[:, [native.influences.index(name) for name in names]] = source
    tolerance = params.get("normalization_tolerance", 0.0001)
    blend_values = array.get("blend_weights") if not rows else params.get("blend_weights")
    verification = native.set_weights(vertices, values, blend_weights=blend_values, tolerance=tolerance)

    result = {"shape": native.shape, "skin_cluster": native.cluster,
              "influences": native.influences, "count": len(vertices),
              "backend": "MFnSkinCluster.setWeights", "verification": verification}
    if rows:
        result["rows"] = sparse_rows(vertices, native.influences, values, tolerance)
    return result
