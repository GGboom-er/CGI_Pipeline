"""Conservative local triangle filtering; no persistent Maya geometry cache."""

from __future__ import annotations

import numpy as np


class SegmentSampler:
    """Reuse one evaluated mesh and segment projection within a single request.

    Candidate filtering only removes triangles which cannot cross the section
    inside its square. The existing exact contour/radius test remains authoritative.
    Geometry is re-read on every API call, so deformation, time, transforms and
    file replacement cannot reuse an obsolete cross-call snapshot.
    """

    def __init__(self, vertices, triangles):
        self.vertices = np.asarray([tuple(p) for p in vertices], dtype=np.float64)
        self.triangles = np.asarray(triangles, dtype=np.int64)
        self.projected = None
        self.key = None
        self.projection_count = 0
        self.candidate_count = 0

    def section(self, a, b, basis, radius, fraction):
        key = (tuple(a), tuple(b), tuple(tuple(v) for v in basis))
        if key != self.key:
            matrix = np.asarray([tuple(v) for v in basis], dtype=np.float64)
            self.projected = (self.vertices - np.asarray(tuple(a))) @ matrix.T
            self.key = key
            self.projection_count += 1
        coords = self.projected.copy()
        coords[:, 0] -= float((b - a).length()) * fraction
        tri = coords[self.triangles]
        lo, hi = tri.min(axis=1), tri.max(axis=1)
        eps = max(radius * 1e-6, 1e-8)
        keep = ((lo[:, 0] <= 0) & (hi[:, 0] >= 0)
                & (lo[:, 1] <= radius + eps) & (hi[:, 1] >= -radius - eps)
                & (lo[:, 2] <= radius + eps) & (hi[:, 2] >= -radius - eps))
        candidates = self.triangles[keep]
        self.candidate_count += len(candidates)
        return coords, candidates
