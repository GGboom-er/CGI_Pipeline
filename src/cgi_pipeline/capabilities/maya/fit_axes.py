"""Explicit Fit axes; native RP/world/Cup frames are never generic aims."""
from __future__ import annotations


def desired_frames(snapshot, points, contracts):
    import numpy as np
    from .fit_metrics import frame_axes
    if set(points)!=set(contracts) or not set(points).issubset(snapshot):
        raise ValueError('Explicit axis contract required for every selected point')
    result={n:np.array(r['matrix'],dtype=float).reshape(4,4).copy() for n,r in snapshot.items()}
    for name in sorted(snapshot,key=lambda n:snapshot[n]['path'].count('|')):
        if name not in points:continue
        spec=contracts[name];mode=spec.get('mode');position=np.asarray(points[name],dtype=float)
        if position.shape!=(3,) or not np.isfinite(position).all():raise ValueError('Invalid point: '+name)
        attrs=snapshot[name].get('attrs',{})
        if any(a in attrs for a in ['worldOrient','worldOrientUp','worldOrientForward']) and mode!='native_world':
            raise ValueError('Native world axis contract required: '+name)
        if mode in {'aim','virtual'}:
            target=spec.get('target')
            if mode=='aim' and not isinstance(target,str):raise ValueError('Aim requires an explicit joint target: '+name)
            if isinstance(target,str):target=points.get(target,snapshot.get(target,{}).get('position'))
            result[name][:3,:3]=frame_axes(np.asarray(target,dtype=float)-position,spec['outward'])
        elif mode=='inherit':
            parent=snapshot[name]['parent']
            if parent not in result:raise ValueError('Missing inherited frame: '+name)
            result[name][:3,:3]=result[parent][:3,:3]
        elif mode=='explicit':
            axes=np.asarray(spec['axes'],dtype=float)
            if axes.shape!=(3,3) or not np.isfinite(axes).all() or not np.allclose(axes@axes.T,np.eye(3),atol=1e-7) or np.linalg.det(axes)<0:
                raise ValueError('Proper orthonormal axes required: '+name)
            result[name][:3,:3]=axes
        elif mode not in {'native_rp','native_world','native_cup'}:raise ValueError('Unsupported axis contract: '+str(mode))
        result[name][3,:3]=position
    return {name:m.reshape(-1).tolist() for name,m in result.items()}


def orient(points, primary_children=None, outward=None, *, contracts=None, review_plan=None):
    if contracts is None:
        raise ValueError('Explicit axis contracts required; generic automatic freeOrient is unsafe')
    if review_plan is None:raise ValueError('Current review plan required before writing axes')
    import maya.cmds as cmds
    import maya.mel as mel
    from .fit_run import collect, native_ik_contracts
    from .fit_contract import plan_failures
    before=collect()
    failures=plan_failures(review_plan,before,native_ik_contracts(before))
    failures += [name+':axis_mode_disagrees_with_plan' for name,spec in contracts.items()
                 if spec.get('mode')!=review_plan.get('joints',{}).get(name,{}).get('axis',{}).get('mode')]
    if failures:raise ValueError('FIT_AXIS_PLAN_BLOCKED: '+','.join(failures))
    desired=desired_frames(before,points,contracts)
    order=sorted(before,key=lambda n:before[n]['path'].count('|'))
    locks={n+'.r'+a:cmds.getAttr(n+'.r'+a,lock=True) for n in before for a in 'xyz'}
    cmds.undoInfo(openChunk=True,chunkName='fit_explicit_axis_contracts')
    try:
        for plug in locks:cmds.setAttr(plug,lock=False)
        for name in order:
            cmds.xform(name,ws=True,matrix=desired[name])
            cmds.makeIdentity(name,apply=True,translate=False,rotate=True,scale=False)
            if name in contracts and cmds.attributeQuery('freeOrient',node=name,exists=True):
                cmds.setAttr(name+'.freeOrient',contracts[name]['mode'] not in {'native_rp','native_world','native_cup','inherit'})
        for name in order:cmds.xform(name,ws=True,t=desired[name][12:15])
        mel.eval('asFitModeManualUpdate;')
    finally:
        for plug,locked in locks.items():
            if cmds.objExists(plug):cmds.setAttr(plug,lock=locked)
        cmds.undoInfo(closeChunk=True)
    after=collect();errors=[]
    for name,row in after.items():
        if max(abs(a-b) for a,b in zip(row['position'],desired[name][12:15]))>1e-6:errors.append(name+':position_drift')
        if max(abs(v) for v in row['rotate'])>1e-6:errors.append(name+':nonzero_rotate')
        mode=contracts.get(name,{}).get('mode')
        if mode in {'aim','virtual','explicit'} and max(abs(a-b) for a,b in zip(row['matrix'][:12],desired[name][:12]))>1e-6:
            errors.append(name+':native_refresh_changed_requested_frame')
        if mode=='inherit' and row['parent'] in after and max(abs(a-b) for a,b in zip(row['matrix'][:12],after[row['parent']]['matrix'][:12]))>1e-6:
            errors.append(name+':end_not_inherited')
    if errors:raise RuntimeError('FIT_AXIS_READBACK_FAILED: '+','.join(errors))
    return {'before':before,'after':after,'contracts':contracts,
            'note':'Native refreshed frames require role-specific review; no anatomical PASS assigned.'}
