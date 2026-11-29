"""Independent world-space reference frames from marked opposing skin surfaces."""
import numpy as np


def unit(value):
    length = np.linalg.norm(value)
    if not np.isfinite(length) or length < 1e-8:
        raise ValueError("Landmarks do not define a direction")
    return value / length


def centroid(vertices, indices):
    if not isinstance(indices, (list, tuple)) or not indices or len(indices) != len(set(indices)):
        raise ValueError("Provide distinct vertex indices for each surface")
    if any(type(i) is not int or i < 0 or i >= len(vertices) for i in indices):
        raise ValueError("Vertex indices are outside the selected mesh")
    values = np.asarray([vertices[i] for i in indices], dtype=float)
    if values.shape != (len(indices), 3) or not np.isfinite(values).all():
        raise ValueError("Landmark coordinates must be finite world XYZ values")
    return values.mean(axis=0)


def build_block(vertices, marks, centers=None):
    """The six selections belong to this mesh. Proximal/distal are pivot-center sections."""
    def center(end):
        if centers and end in centers:
            return np.asarray(centers[end],dtype=float)
        return centroid(vertices,marks[end])
    start = center("proximal")
    end = center("distal")
    x = unit(end - start)
    def span(key):
        negative, positive = marks[key]
        if set(negative) & set(positive):
            raise ValueError("Opposing "+key+" selections overlap")
        return centroid(vertices, positive) - centroid(vertices, negative)
    depth = span("depth")
    width = span("width")
    y = unit(depth - x * np.dot(x, depth))
    z = unit(np.cross(x, y))
    dims = [np.linalg.norm(end - start), np.dot(y, depth), abs(np.dot(z, width))]
    if min(dims) <= 1e-6:
        raise ValueError("Degenerate block width, depth or length")
    return {"block_center": ((start + end) / 2).tolist(), "axes": [x.tolist(), y.tolist(), z.tolist()],
            "dimensions": list(map(float, dims)), "proximal": start.tolist(), "distal": end.tolist()}


def angle(a, b):
    return float(np.degrees(np.arctan2(np.linalg.norm(np.cross(a, b)), np.dot(a, b))))


def match_block(block, matrix, child_position=None):
    matrix = np.asarray(matrix, dtype=float).reshape(4,4)
    if not np.isfinite(matrix).all():
        raise ValueError("Nonfinite joint world matrix")
    actual = np.array([unit(axis) for axis in matrix[:3,:3]])
    pair_dots = [np.dot(actual[i], actual[j]) for i,j in ((0,1),(0,2),(1,2))]
    if np.dot(actual[0],np.cross(actual[1],actual[2])) <= 0 or max(map(abs,pair_dots)) > 1e-5:
        raise ValueError("Reflected or sheared joint basis; verify the native axis convention")
    x, y, z = np.asarray(block["axes"])
    pivot = matrix[3,:3]
    diff = pivot - block["proximal"]
    projected = actual[1] - x * np.dot(x, actual[1])
    roll = None if np.linalg.norm(projected) < 1e-8 else float(np.degrees(np.arctan2(projected@z,projected@y)))
    result = {"pivot_delta_world_cm": diff.tolist(), "pivot_distance_cm": float(np.linalg.norm(diff)),
              "axis_errors_deg": [angle(a,b) for a,b in zip(actual,(x,y,z))],
              "roll_about_reference_x_deg": roll}
    if child_position is not None:
        child = np.asarray(child_position, dtype=float)
        direction = unit(child-pivot)
        result.update(x_to_child_deg=angle(actual[0],direction),
                      child_to_distal_cm=float(np.linalg.norm(child-block["distal"])))
    return result
