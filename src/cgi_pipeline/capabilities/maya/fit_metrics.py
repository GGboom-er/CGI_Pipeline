"""Geometry and motion facts; no anatomical acceptance thresholds."""
from __future__ import annotations
import numpy as np
from .fit_motion import unit, simulate

def frame_axes(direction, outward):
    if any(np.asarray(v).shape!=(3,) or not np.isfinite(v).all() for v in (direction,outward)):
        raise ValueError('Finite 3D axis references required')
    x=unit(direction);y=np.asarray(outward,dtype=float);y=unit(y-x*(x@y))
    return np.array([x,y,unit(np.cross(x,y))])

def resample_curve(curve, count):
    curve=np.asarray(curve,dtype=float)
    if curve.ndim!=2 or curve.shape[1]!=3 or len(curve)<2 or count<2 or not np.isfinite(curve).all():
        raise ValueError('Finite 3D curve and at least two samples required')
    distances=np.r_[0,np.cumsum(np.linalg.norm(np.diff(curve,axis=0),axis=1))]
    keep=np.r_[True,np.diff(distances)>1e-12];curve=curve[keep];distances=distances[keep]
    if len(curve)<2:raise ValueError('Zero-length curve')
    values=np.linspace(0,distances[-1],count)
    return np.column_stack([np.interp(values,distances,curve[:,i]) for i in range(3)])

def pole_reference(start, middle, end, target=None):
    a,b,c=map(lambda p:np.asarray(p,dtype=float),(start,middle,end));line=unit(c-a)
    foot=a+line*((b-a)@line);reference=b-foot
    result={'projection':foot.tolist(),'reference':reference.tolist(),'magnitude':float(np.linalg.norm(reference)),
            'direction':unit(reference).tolist() if np.linalg.norm(reference)>1e-10 else None}
    if target is not None:
        v=np.asarray(target,dtype=float)-foot;v=v-line*(v@line)
        result['projected_target']=v.tolist()
        result['plane_alignment']=float(unit(v)@unit(reference)) if min(np.linalg.norm(v),np.linalg.norm(reference))>1e-10 else None
    return result

def group_trajectories(snapshot, chains, poses, origin, basis):
    """Basis rows: transverse, longitudinal, outward. Each pose covers all chains."""
    basis=np.asarray(basis,dtype=float);origin=np.asarray(origin,dtype=float)
    if basis.shape!=(3,3) or not np.allclose(basis@basis.T,np.eye(3),atol=1e-7):
        raise ValueError('Use a fixed orthonormal local basis')
    if len(chains)<2:raise ValueError('Group spacing requires at least two chains')
    output={}
    for pose_id,rotations in poses.items():
        if set(rotations)!=set(chains):raise ValueError('Pose must cover all chains')
        rows={};tips=[]
        for name,chain in chains.items():
            p,_=simulate(snapshot,chain,rotations[name]);local=(p-origin)@basis.T
            rest=np.array([snapshot[n]['position'] for n in chain]);lengths=np.linalg.norm(np.diff(rest,axis=0),axis=1)
            rows[name]={'points':p.tolist(),'local_points':local.tolist(),'segment_lengths':lengths.tolist(),
                        'length_retention_error':float(abs(np.linalg.norm(np.diff(p,axis=0),axis=1)-lengths).max())}
            tips.append(local[-1])
        tips=np.asarray(tips)
        output[pose_id]={'chains':rows,'transverse_tip_gaps':np.diff(tips[:,0]).tolist(),
                         'adjacent_tip_distances':np.linalg.norm(np.diff(tips,axis=0),axis=1).tolist()}
    return output
