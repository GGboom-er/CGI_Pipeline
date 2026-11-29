import math
import numpy as np
from cgi_pipeline.capabilities.maya.fit_motion import simulate, rotation


def node(position):
    m=np.eye(4);m[3,:3]=position
    return {'position':position,'matrix':m.ravel().tolist()}


def test_local_rotation_moves_descendants_and_preserves_lengths():
    snap={'a':node([0,0,0]),'b':node([2,0,0]),'c':node([4,0,0])}
    p,_=simulate(snap,['a','b','c'],[(0,2,90),(1,2,90)])
    np.testing.assert_allclose(p,[[0,0,0],[0,2,0],[-2,2,0]],atol=1e-12)
    np.testing.assert_allclose(np.linalg.norm(np.diff(p,axis=0),axis=1),[2,2])
    assert snap['c']['position']==[4,0,0]


def test_oblique_world_axis_rotation_is_proper_and_reversible():
    r=rotation([1,2,3],47)
    np.testing.assert_allclose(r@r.T,np.eye(3),atol=1e-12)
    np.testing.assert_allclose(rotation([1,2,3],-47)@r,np.eye(3),atol=1e-12)
    assert abs(np.linalg.det(r)-1)<1e-12
