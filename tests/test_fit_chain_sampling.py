import numpy as np

from cgi_pipeline.capabilities.maya.fit_chain_sampling import SegmentSampler


class V:
    def __init__(self, *xyz):
        self.xyz = np.array(xyz, dtype=float)

    def __iter__(self):
        return iter(self.xyz)

    def __sub__(self, other):
        return V(*(self.xyz - other.xyz))

    def length(self):
        return np.linalg.norm(self.xyz)


def test_conservative_filter_and_projection_reuse():
    vertices = [V(-1, -1, 0), V(1, -1, 0), V(0, 1, 0),
                V(-1, -1, 20), V(1, -1, 20), V(0, 1, 20)]
    sampler = SegmentSampler(vertices, [(0, 1, 2), (3, 4, 5)])
    basis = (V(0, 0, 1), V(1, 0, 0), V(0, 1, 0))
    a, b = V(0, 0, -2), V(0, 0, 2)
    _, candidates = sampler.section(a, b, basis, 2, .5)
    assert candidates.tolist() == [[0, 1, 2]]
    sampler.section(a, b, basis, 2, .25)
    assert sampler.projection_count == 1
    sampler.section(a, V(0, 0, 3), basis, 2, .5)
    assert sampler.projection_count == 2


def test_large_crossing_triangle_not_rejected_by_vertex_distance():
    vertices = [V(-20, 0, -1), V(20, 0, -1), V(0, 20, 1)]
    sampler = SegmentSampler(vertices, [(0, 1, 2)])
    basis = (V(0, 0, 1), V(1, 0, 0), V(0, 1, 0))
    _, candidates = sampler.section(V(0, 0, -1), V(0, 0, 1), basis, 2, .5)
    assert len(candidates) == 1  # no vertex in radius; edges can still cross it
