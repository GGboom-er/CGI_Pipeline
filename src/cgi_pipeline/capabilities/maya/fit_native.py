"""Explicit native control poses with checked restoration."""
from __future__ import annotations
import math

def sample_poses(cases, readback, cmds=None):
    """No chosen angles, controls or anatomy. readback must be read-only."""
    if cmds is None:
        import maya.cmds as cmds
    plugs={p for case in cases.values() for p in case}
    if not plugs:raise ValueError('Explicit control plugs required')
    for case in cases.values():
        if any(not isinstance(v,(int,float,bool)) or not math.isfinite(v) for v in case.values()):
            raise ValueError('Scalar finite control values required')
    if any(not cmds.objExists(p) or not cmds.getAttr(p,settable=True) for p in plugs):
        raise ValueError('Missing, connected or locked control plug; no pose applied')
    original={p:cmds.getAttr(p) for p in plugs}
    if any(not isinstance(v,(int,float,bool)) or not math.isfinite(v) for v in original.values()):
        raise ValueError('Original control values must be finite scalars; no pose applied')
    frame=cmds.currentTime(q=True);selection=cmds.ls(sl=True,long=True) or []
    output={};restore_errors=[]
    try:
        for pose,values in cases.items():
            for plug,value in original.items():cmds.setAttr(plug,value)
            for plug,value in values.items():cmds.setAttr(plug,value)
            cmds.refresh(force=True)
            output[pose]={'controls':dict(values),'readback':readback()}
    finally:
        for plug,value in original.items():
            try:cmds.setAttr(plug,value)
            except Exception as exc:restore_errors.append(plug+':'+str(exc))
        try:
            cmds.currentTime(frame)
            cmds.select(selection,replace=True) if selection else cmds.select(clear=True)
            cmds.refresh(force=True)
            if cmds.currentTime(q=True)!=frame or (cmds.ls(sl=True,long=True) or [])!=selection:
                restore_errors.append('frame_or_selection_readback_mismatch')
        except Exception as exc:restore_errors.append('frame_or_selection:'+str(exc))
        for plug,value in original.items():
            try:
                if cmds.getAttr(plug)!=value:restore_errors.append(plug+':readback_mismatch')
            except Exception as exc:restore_errors.append(plug+':'+str(exc))
        if restore_errors:raise RuntimeError('POSE_RESTORE_FAILED: '+';'.join(restore_errors))
    return {'cases':output,'original_controls':original,'restored':True,'frame':frame,'selection':selection}
