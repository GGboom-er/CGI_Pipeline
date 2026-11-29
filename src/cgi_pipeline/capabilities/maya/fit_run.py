"""Fit evidence collection and fail-closed five-stage release, used inside Maya."""

from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path

from . import fit_contract

STAGES = ("analysis", "coarse", "refine", "accept", "build")
CHECKS = ("position", "axis", "motion", "structure")


def _write(path, value):
    path = Path(path)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def fingerprint(snapshot):
    def stable(value):
        if isinstance(value,float):return round(value,9)
        if isinstance(value,list):return [stable(v) for v in value]
        if isinstance(value,dict):return {k:stable(v) for k,v in value.items()}
        return value
    raw = json.dumps(stable(snapshot), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def scene_signature(mesh, snapshot=None):
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
    import numpy as np
    fn=om.MFnMesh(om.MSelectionList().add(mesh).getDagPath(0))
    points=np.asarray([tuple(p) for p in fn.getPoints(om.MSpace.kWorld)],dtype=np.float64)
    counts,ids=fn.getVertices()
    h=hashlib.sha256(points.tobytes())
    h.update(np.asarray(counts,dtype=np.int64).tobytes())
    h.update(np.asarray(ids,dtype=np.int64).tobytes())
    root={a:cmds.getAttr('FitSkeleton.'+a) for a in
          ('fitSkeletonTemplate','preRebuildScript','postRebuildScript')
          if cmds.attributeQuery(a,node='FitSkeleton',exists=True)}
    return fingerprint({'fit':snapshot if snapshot is not None else collect(),'fit_root':root,'mesh_sha256':h.hexdigest()})


def collect():
    import maya.cmds as cmds
    import maya.mel as mel
    joints = cmds.listRelatives("FitSkeleton", allDescendents=True, type="joint", fullPath=True) or []
    result = {}
    for path in joints:
        name = path.rsplit("|", 1)[-1]
        result[name] = {"path": path, "position": cmds.xform(path, q=True, ws=True, t=True),
                        "matrix": cmds.xform(path, q=True, ws=True, matrix=True),
                        "parent": (cmds.listRelatives(path, parent=True) or [None])[0],
                        "rotate": list(cmds.getAttr(path + ".rotate")[0]),
                        "label": mel.eval(f'asLabel "{path}"'),
                        "draw_label": cmds.getAttr(path+'.drawLabel'),
                        "label_type": cmds.getAttr(path+'.type'),
                        "other_type": cmds.getAttr(path+'.otherType'),
                        "inverse_scale": cmds.listConnections(path + ".inverseScale", s=True, d=False, plugs=True) or [],
                        "attrs": {a: cmds.getAttr(path + "." + a) for a in
                                  ("freeOrient", "flipOrient", "primaryAxis", "secondaryAxis",
                                   "worldOrient", "worldOrientUp", "worldOrientForward",
                                   "aimAt", "aimAxis", "aimUpAxis", "segmentScaleCompensate")
                                  if cmds.attributeQuery(a, node=path, exists=True)}}
    return result


def native_ik_contracts(snapshot=None):
    import maya.mel as mel
    result = {}
    for name in (snapshot if snapshot is not None else collect()):
        definition = mel.eval('asFitJointIKInfo "'+name+'"')
        # ADV also answers ancestor IK labels for descendant queries. Its child
        # search starts at the queried node, so querying Toes/ToesEnd can invent
        # a different Leg middle/end than the actual Hip-rooted native solver.
        # Only the definition queried at its own native start is authoritative.
        if definition and len(definition) >= 5 and definition[4] == 'ikRPsolver' and definition[1] == name:
            result[name] = list(definition)
    return result


def frame(target, camera="front", panel="modelPanel4", margin=1.18):
    import maya.cmds as cmds
    import maya.api.OpenMayaUI as omui
    v = omui.M3dView.getM3dViewFromModelPanel(panel)
    bb = cmds.exactWorldBoundingBox(target)
    center = [(bb[i] + bb[i + 3]) / 2 for i in range(3)]
    aspect = v.portWidth() / v.portHeight()
    if camera == "front":
        width = max(bb[3] - bb[0], (bb[4] - bb[1]) * aspect) * margin
        location = (center[0], center[1], bb[5] + 1000)
    elif camera == "side":
        width = max(bb[5] - bb[2], (bb[4] - bb[1]) * aspect) * margin
        location = (bb[3] + 1000, center[1], center[2])
    elif camera == "top":
        width = max(bb[3] - bb[0], (bb[5] - bb[2]) * aspect) * margin
        location = (center[0], bb[4] + 1000, center[2])
    else:
        raise ValueError("Choose front, side or top")
    cmds.modelPanel(panel, e=True, camera=camera)
    cmds.xform(camera, ws=True, t=location)
    cmds.setAttr(camera + "Shape.orthographicWidth", width)
    cmds.setAttr(camera + "Shape.farClipPlane", 100000)
    cmds.refresh(force=True)
    return bb


def export_mesh(mesh, output):
    import maya.api.OpenMaya as om
    import numpy as np
    fn = om.MFnMesh(om.MSelectionList().add(mesh).getDagPath(0))
    points = np.asarray([tuple(p)[:3] for p in fn.getPoints(om.MSpace.kWorld)])
    counts, ids = fn.getVertices()
    _, triangles = fn.getTriangles()
    np.savez_compressed(output, vertices=points, counts=np.asarray(counts),
                        indices=np.asarray(ids), triangles=np.asarray(triangles).reshape(-1, 3))
    return {"vertices": len(points), "bbox": [points.min(axis=0).tolist(), points.max(axis=0).tolist()]}


def release_check(state, current_fingerprint, actual_joints):
    """Pure gate: every actual joint, every check, current scene evidence only."""
    failures = []
    if set(state.get("joints", {})) != set(actual_joints):
        failures.append("joint_inventory_mismatch")
    if state.get("fingerprint") != current_fingerprint:
        failures.append("stale_evidence")
    if state.get("stages", []) != list(STAGES[:4]):
        failures.append("five_stage_order_incomplete")
    for joint in actual_joints:
        row = state.get("joints", {}).get(joint, {})
        for check in CHECKS:
            evidence = row.get(check, {})
            if evidence.get("passed") is not True or not evidence.get("evidence"):
                failures.append(f"{joint}:{check}:missing_or_failed")
    return failures


class FitRun:
    def __init__(self, directory):
        self.path = Path(directory) / "fit_progress.json"

    def begin(self, source, anatomy):
        if self.path.exists():
            raise RuntimeError("Existing Fit run: resume it; do not reset progress")
        _write(self.path, {"source": source, "anatomy": anatomy, "started": time.time(),
                           "stages": [], "events": [], "joints": {}})

    def invalidate(self, reason):
        state=json.loads(self.path.read_text(encoding='utf-8'))
        state['stages']=state['stages'][:3]
        state['joints']={}
        state.pop('fingerprint',None)
        state['delivery_status']='REPAIR_PENDING'
        state.pop('native_review',None)
        for key in ('accepted_artifacts','review_report','measurement_report'):
            state.pop(key,None)
        state['events'].append({'stage':'acceptance_invalidated','at':time.time(),'reason':reason})
        _write(self.path,state)

    def set_review_plan(self, plan):
        """Assign real semantic roles before accepting; never guesses anatomy."""
        state=json.loads(self.path.read_text(encoding='utf-8'))
        failures=fit_contract.plan_failures(plan,collect(),native_ik_contracts())
        if failures:raise RuntimeError('FIT_PLAN_BLOCKED: '+','.join(failures))
        if state.get('review_plan') != plan and len(state['stages']) >= 4:
            self.invalidate('部位/轴向/整组验收计划变更')
            state=json.loads(self.path.read_text(encoding='utf-8'))
        state['review_plan']=plan
        _write(self.path,state)
        return fit_contract.pending(plan,'fit')

    def record_stage(self, stage, evidence, joint_checks=None, measurement_report=None, review_report=None):
        state = json.loads(self.path.read_text(encoding="utf-8"))
        if stage not in STAGES[:4] or len(state['stages']) >= 4 or STAGES[len(state["stages"])] != stage:
            raise RuntimeError("Five-stage sequence violation")
        if not evidence or any(not Path(p).is_file() for p in evidence):
            raise RuntimeError("Stage requires existing evidence artifacts")
        if stage == "accept":
            plan=state.get('review_plan')
            if not plan:raise RuntimeError('FIT_ACCEPT_BLOCKED: missing_review_plan')
            if not review_report:raise RuntimeError('FIT_ACCEPT_BLOCKED: missing_group_review')
            if not measurement_report:raise RuntimeError('FIT_ACCEPT_BLOCKED: missing_current_measurements')
            measured=json.loads(Path(measurement_report).read_text(encoding='utf-8'))
            snapshot=collect()
            live=scene_signature(state['anatomy']['mesh'],snapshot)
            reviewed=json.loads(Path(review_report).read_text(encoding='utf-8'))
            failures=measurement_check(measured,live,snapshot)
            failures+=fit_contract.plan_failures(plan,snapshot,native_ik_contracts(snapshot))
            failures+=fit_contract.review_failures(plan,reviewed,'fit',live)
            for name in snapshot:
                for kind in CHECKS:
                    row=(joint_checks or {}).get(name,{}).get(kind,{})
                    if not row.get('reason','').strip():failures.append(name+':'+kind+':missing_reason')
            if failures:raise RuntimeError('FIT_ACCEPT_BLOCKED: '+','.join(failures))
            state["joints"] = joint_checks or {}
            state["fingerprint"] = live
            state['measurement_report']=str(measurement_report)
            state['ik_contracts']=native_ik_contracts(snapshot)
            state['review_report']=str(review_report)
            paths={str(Path(p).resolve()) for rows in state['joints'].values() for row in rows.values() for p in row.get('evidence',[])}
            paths.update([str(Path(measurement_report).resolve()),str(Path(review_report).resolve())])
            paths.update(a['path'] for a in reviewed['artifacts'].values())
            if any(not Path(p).is_file() for p in paths):raise RuntimeError('FIT_ACCEPT_BLOCKED: missing_evidence_artifact')
            state['accepted_artifacts']={p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths}
        state["stages"].append(stage)
        state["events"].append({"stage": stage, "at": time.time(), "evidence": evidence})
        if stage == 'accept':
            failures=release_check(state,state['fingerprint'],collect())
            if failures:raise RuntimeError('FIT_ACCEPT_BLOCKED: '+','.join(failures[:12]))
        _write(self.path, state)
        return state["stages"]

    def build(self, fit_checkpoint):
        import maya.cmds as cmds
        import maya.mel as mel
        state = json.loads(self.path.read_text(encoding="utf-8"))
        snapshot = collect()
        live=scene_signature(state['anatomy']['mesh'],snapshot)
        actual_ik=native_ik_contracts(snapshot)
        failures = release_check(state, live, snapshot)
        if not state.get('review_plan') or not state.get('review_report') or not state.get('accepted_artifacts'):
            failures.append('legacy_review_requires_current_plan_and_group_checks')
        else:
            failures+=fit_contract.plan_failures(state['review_plan'],snapshot,actual_ik)
            try:
                review=json.loads(Path(state['review_report']).read_text(encoding='utf-8'))
                failures+=fit_contract.review_failures(state['review_plan'],review,'fit',live)
            except (OSError,ValueError):failures.append('unreadable_group_review')
            for path,expected in state['accepted_artifacts'].items():
                if not Path(path).is_file() or hashlib.sha256(Path(path).read_bytes()).hexdigest()!=expected:
                    failures.append('changed_or_missing_accepted_artifact:'+path)
        if (not Path(fit_checkpoint).is_file() or cmds.file(q=True, modified=True)
                or Path(cmds.file(q=True,sceneName=True)).resolve()!=Path(fit_checkpoint).resolve()):
            failures.append("save_current_accepted_fit_first")
        for row in state.get('joints',{}).values():
            for check in CHECKS:
                if any(not Path(p).is_file() for p in row.get(check,{}).get('evidence',[])):
                    failures.append('missing_evidence_artifact')
        if cmds.objExists("Group"):
            failures.append("already_built_refuse_replay")
        if mel.eval("asGetScriptVersionAsString") != "6.580" or mel.eval("asGetOpm") != 1:
            failures.append("pinned_ADV_or_OPM_mismatch")
        for joint,expected in state.get('ik_contracts',{}).items():
            if not expected or actual_ik.get(joint)!=expected:
                failures.append(joint+':native_IK_definition_changed')
        if failures:
            _write(self.path.parent / "fit_blocked.json", failures)
            raise RuntimeError("FIT_RELEASE_BLOCKED: " + ", ".join(failures[:12]))
        # Preserve in-progress state before the irreversible file-independent call.
        state["events"].append({"stage": "build_started", "at": time.time()})
        state['fit_checkpoint']=str(Path(fit_checkpoint).resolve())
        state['fit_checkpoint_sha256']=hashlib.sha256(Path(fit_checkpoint).read_bytes()).hexdigest()
        state['delivery_status']='NATIVE_VERIFICATION_PENDING'
        _write(self.path, state)
        mel.eval("asReBuildAdvancedSkeleton;")
        if not (cmds.objExists("DeformationSystem") and cmds.objExists("MotionSystem")):
            raise RuntimeError("Native generation did not produce both systems")
        for joint,definition in state.get('ik_contracts',{}).items():
            for side in ['_L','_R']:
                if not cmds.objExists('IK'+definition[0]+side):
                    raise RuntimeError('Native generation missing IK control: IK'+definition[0]+side)
        state["stages"].append("build")
        state["events"].append({"stage": "build", "at": time.time()})
        _write(self.path, state)
        return state["stages"]

    def finalize(self, native_report):
        """Stage five ends only after actual control review, restoration and save."""
        import maya.cmds as cmds
        state=json.loads(self.path.read_text(encoding='utf-8'))
        if state.get('stages') != list(STAGES):raise RuntimeError('FIT_FINAL_BLOCKED: build_incomplete')
        plan=state.get('review_plan')
        if not plan:raise RuntimeError('FIT_FINAL_BLOCKED: missing_review_plan')
        review=json.loads(Path(native_report).read_text(encoding='utf-8'))
        snapshot=collect()
        signature=scene_signature(state['anatomy']['mesh'],snapshot)
        failures=fit_contract.review_failures(plan,review,'native',signature)
        failures+=fit_contract.plan_failures(plan,snapshot,native_ik_contracts(snapshot))
        if cmds.file(q=True,modified=True):failures.append('save_final_scene_first')
        artifacts=review.get('artifacts',{})
        saved=artifacts.get(review.get('saved_scene'),{})
        checkpoint=artifacts.get(review.get('fit_recovery'),{})
        if Path(saved.get('path','')).resolve()!=Path(cmds.file(q=True,sceneName=True)).resolve():
            failures.append('saved_scene_is_not_live_scene')
        if checkpoint.get('path')!=state.get('fit_checkpoint') or checkpoint.get('sha256')!=state.get('fit_checkpoint_sha256'):
            failures.append('fit_checkpoint_changed')
        if failures:raise RuntimeError('FIT_FINAL_BLOCKED: '+','.join(failures))
        state['native_review']=str(native_report)
        state['delivery_status']='VERIFIED_FIT_AND_NATIVE_CONTROLS'
        state['events'].append({'stage':'final_verification','at':time.time(),'evidence':[str(native_report)]})
        _write(self.path,state)
        return {'status':state['delivery_status'],'scope':'Fit and native control skeleton; skinning and full animation require separate evidence'}


def measurement_check(report, live_signature, actual_joints):
    failures=[]
    if report.get('scene_signature')!=live_signature:failures.append('stale_measurement_report')
    if set(report.get('measures',{}))!=set(actual_joints):failures.append('measurement_coverage_mismatch')
    if report.get('failures') is None or report['failures']:failures.append('measurement_failed')
    for name,row in report.get('measures',{}).items():
        for check in ['position','axis','structure']:
            if row.get(check,{}).get('passed') is not True:failures.append(name+':'+check)
    if not report.get('ik'):failures.append('missing_IK_contracts')
    return failures
