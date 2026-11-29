"""Write local orthographic mesh and joint overlays without a Maya viewport."""

from __future__ import annotations

from html import escape


def _projection(mesh_points, faces, joints, basis, radius, column, depth_index, prepared=None):
    origin = joints[0]
    points = prepared[0] if prepared else [tuple((v - origin) * a for a in basis) for v in mesh_points]
    marks = [tuple((v - origin) * a for a in basis) for v in joints]
    length = marks[-1][0]
    screen_index = 3 - depth_index
    scale = min(165 / (2 * radius), 218 / (length + radius))
    cx = 99 + column * 208

    def xy(q):
        return cx + q[screen_index] * scale, 32 + (q[0] + radius * .5) * scale

    valid = None if prepared else [(-radius * .5 <= x <= length + radius * .5 and
              y * y + z * z <= radius * radius)
             for x, y, z in points]
    ordered = sorted(
        prepared[1] if prepared else (face for face in faces if all(valid[k] for k in face)),
        key=lambda face: sum(points[k][depth_index] for k in face) / len(face),
    )
    for face in ordered:
        polygon = " ".join(f"{x:.1f},{y:.1f}" for x, y in (xy(points[k]) for k in face))
        yield f'<polygon points="{polygon}" fill="#dce5ec" stroke="#5d7180" stroke-width=".45"/>'
    marks_xy = [xy(q) for q in marks]
    link = " ".join(f"{x:.1f},{y:.1f}" for x, y in marks_xy)
    yield f'<polyline points="{link}" fill="none" stroke="#087664" stroke-width="2"/>'
    for x, y in marks_xy:
        yield f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" fill="#eb8d24" stroke="white"/>'


def write_projection(path, chains):
    height = 285 * len(chains)
    body = [f'<svg xmlns="http://www.w3.org/2000/svg" width="416" height="{height}" '
            f'viewBox="0 0 416 {height}" role="img" aria-label="Local Fit orthographic evidence">',
            '<rect width="100%" height="100%" fill="#f5f8fb"/>']
    for row, (name, points, faces, joints, basis, radius) in enumerate(chains):
        body.append(f'<g transform="translate(0 {285 * row})">')
        local = [tuple((v - joints[0]) * axis for axis in basis) for v in points]
        length = (joints[-1] - joints[0]) * basis[0]
        valid = [(-radius * .5 <= x <= length + radius * .5 and
                  y * y + z * z <= radius * radius) for x, y, z in local]
        prepared = (local, [face for face in faces if all(valid[k] for k in face)])
        for col, label, depth in ((0, "outward view", 1), (1, "side view", 2)):
            body.append(f'<text x="{8 + col * 208}" y="19" font-family="sans-serif" '
                        f'font-size="12" fill="#203746">{escape(name)} · {label}</text>')
            body.extend(_projection(points, faces, joints, basis, radius, col, depth, prepared))
        body.append("</g>")
    body.append("</svg>")
    path.write_text("\n".join(body), encoding="utf-8")
