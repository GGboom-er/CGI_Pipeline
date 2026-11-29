"""Read-only Fit forward kinematics and signed trajectory measurements."""
from __future__ import annotations
import math
import numpy as np


def unit(v):
    v=np.asarray(v,dtype=float)
    if np.linalg.norm(v)<1e-10:raise ValueError('Undefined direction')
    return v/np.linalg.norm(v)


def rotation(axis,degrees):
    a=unit(axis);x,y,z=a;angle=math.radians(degrees);c=math.cos(angle);s=math.sin(angle)
    cross=np.array([[0,-z,y],[z,0,-x],[-y,x,0]])
    return c*np.eye(3)+(1-c)*np.outer(a,a)+s*cross


def simulate(snapshot, chain, rotations):
    positions=np.array([snapshot[n]['position'] for n in chain],dtype=float)
    axes=np.array([np.array(snapshot[n]['matrix']).reshape(4,4)[:3,:3] for n in chain])
    axes/=np.linalg.norm(axes,axis=2,keepdims=True)
    for index,axis,degrees in rotations:
        r=rotation(axes[index,axis],degrees)
        pivot=positions[index].copy()
        positions[index+1:]=(positions[index+1:]-pivot)@r.T+pivot
        axes[index:]=axes[index:]@r.T
    return positions,axes


def single(snapshot,pivot,target,axis,degrees,direction):
    positions,_=simulate(snapshot,[pivot,target],[(0,axis,degrees)])
    displacement=positions[1]-snapshot[target]['position']
    return {'pivot':pivot,'target':target,'axis':axis,'degrees':degrees,
            'displacement':displacement.tolist(),'signed_progress':float(displacement@unit(direction)),
            'arc_length':float(np.linalg.norm(displacement))}


def group(snapshot,chains,degrees):
    result=[]
    for chain in chains:
        p,a=simulate(snapshot,chain,[(i,2,degrees) for i in range(len(chain)-1)])
        result.append({'chain':chain,'points':p.tolist(),'segment_directions':[unit(v).tolist() for v in np.diff(p,axis=0)]})
    angles=[]
    for i in range(min(len(r['segment_directions']) for r in result)):
        dirs=[r['segment_directions'][i] for r in result]
        angles.append(max(math.degrees(math.acos(float(np.clip(np.dot(a,b),-1,1))))
                          for a in dirs for b in dirs))
    return {'chains':result,'corresponding_max_angles_deg':angles}
