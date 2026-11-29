"""Continue failed delivery inside the same job; never publish a failed attempt."""
from __future__ import annotations
import copy
import time
import uuid
from pathlib import Path
from . import delivery_gate as gate


def continuation(result,build_path,proof_path):
    base={'status':'CONTINUE','publish':False,'keep_workspace':True,'ask_user':False,
          'reuse_live_scene':True,'restart_maya':False,'reopen_for_repair':False,
          'build_path':str(build_path),'proof_path':str(proof_path)}
    if result['passed']:
        return {**base,'status':'CHECKS_PASSED','action':'finish_review_then_publish_once'}
    checks=result.get('checks',{})
    if any(checks.get(k) is False for k in ('old_sources_removed','no_retained_old_inputs','temporary_groups_removed')):
        return {**base,'action':'migrate_remaining_uses_and_cleanup','resume_stage':'build',
                'instruction':'沿现有迁移入口承接旧用途，清掉无用旧源；缺实现时由 Agent 修 owner，继续本任务。不要重做已通过的减面，不向用户交付候选。'}
    if checks.get('proxy_controls_classified') is False:
        return {**base,'action':'classify_visibility_and_repair','resume_stage':'review'}
    if checks.get('proxy_controls_saved_off') is False:
        return {**base,'action':'repair_visibility','resume_stage':'build'}
    if checks.get('native_validation') is False:
        return {**base,'action':'repair_failed_native_check','resume_stage':'build'}
    if checks.get('scene_clean') is False:
        return {**base,'action':'continue_repairs_in_current_scene','resume_stage':'review'}
    if checks.get('registered_reopen') is False:
        return {**base,'action':'finalize_save_and_reopen_once','resume_stage':'delivery'}
    return {**base,'action':'refresh_missing_or_changed_evidence','resume_stage':'first_unverified'}


def rewind_steps(path,stage,reason):
    """Invalidate the affected tail, retaining an audit trail and verified prefix."""
    state=gate.read(path)
    index=gate.STAGES.index(stage)
    previous=copy.deepcopy(state.get('stages',[]))
    state['stages']=previous[:min(index,len(previous))]
    state['skill_sha256']=gate.sha(gate.SKILL)
    problems=gate.check_steps(state,complete=False)
    if problems:raise ValueError('Earlier evidence must be revalidated: '+'; '.join(problems))
    state.setdefault('repair_history',[]).append({'at':time.time(),'resume_stage':stage,'reason':reason,
                                                 'invalidated':previous[index:]})
    gate.write(path,state)
    return state


def release_allowed(build_path,proof_path,report_path):
    """Publication is a separate final step, after repair and review both pass."""
    checked=gate.assess(build_path,proof_path)
    if not checked['passed']:return False
    report=gate.read(report_path)
    if report.get('review',{}).get('decision')!='ready_for_user':return False
    if not report.get('delivery_gate',{}).get('passed'):return False
    if Path(report.get('artifacts',{}).get('build','')).resolve()!=Path(build_path).resolve():return False
    return Path(report.get('output_path','')).resolve()==Path(gate.read(build_path)['output_path']).resolve()


def repair_visibility(context,build_path,proof_path,steps_path,*,finalize=False):
    """Repair a classified editable control in the current live scene.

    Called through registered CGI exec_code in the verified owned Maya session.
    The default never saves, reopens a file, or starts another Maya. Only the
    explicit finalization branch performs saved-file/reopen verification.
    """
    import maya.cmds as cmds
    from . import finalize as finalizer,safety,scene_prep
    proof=gate.read(proof_path);build=gate.read(build_path)
    if Path(cmds.file(q=True,sn=True)).resolve()!=Path(proof['scene']).resolve():raise ValueError('Scene changed since inspection')
    if gate.sha(proof['scene'])!=proof['scene_sha256'] or gate.sha(build_path)!=proof['build_sha256']:raise ValueError('Repair evidence is stale')
    # Unsaved work is normal during repair. Check the exact current control and
    # keep the existing scene; a final saved/reopened proof is required later.
    unsafe=[k for k,v in proof['checks'].items() if not v and k not in ('proxy_controls_saved_off','registered_reopen','scene_clean')]
    if unsafe:raise ValueError('Other repairs must run first: '+', '.join(unsafe))
    changes={}
    for row in proof['visibility_controls']:
        if row['value']==row['expected']:continue
        node=safety.resolve(cmds,row['node_uuid']);attr=row['plug'].rsplit('.',1)[1]
        if row['expected'] is None or not row['classified']:raise ValueError('Unknown proxy control needs classification')
        if bool(cmds.getAttr(node+'.'+attr))!=row['value']:raise ValueError('Proxy control changed since live inspection')
        changes[node+'.'+attr]=row['expected']
    if not changes:raise ValueError('No classified visibility defect remains')
    paths=[safety.resolve(cmds,r['result_uuid']) for r in build['outputs']]
    paths += [safety.resolve(cmds,r['uuid']) for r in build['kept']+build['protected']]
    geometry=finalizer._geometry(cmds,paths);connections=finalizer._connections(cmds,paths)
    status,prepared=scene_prep.run({'parameters':{'preparation':{'visibility_values':changes}}})
    if status!='SUCCESS':raise RuntimeError('Visibility repair failed')
    if finalizer._geometry(cmds,paths)!=geometry or finalizer._connections(cmds,paths)!=connections:
        if cmds.undoInfo(q=True,undoName=True)=='ProxyScenePreparation':cmds.undo()
        raise RuntimeError('Visibility repair changed geometry or native deformation inputs')
    run_dir=safety.managed(context['run_dir'])
    if not finalize:
        import os
        updated=copy.deepcopy(build)
        updated['live_delivery_repair']={'previous_build':str(build_path),'visibility_repaired':changes,
                                         'geometry_unchanged':True,'needs_final_save_and_reopen':True,'published':False}
        new_build=run_dir/'.info/proxy_rig'/('live_repair_build_'+uuid.uuid4().hex[:12]+'.json')
        gate.write(new_build,updated)
        rewind_steps(steps_path,'build','在当前工作场景修正代理显隐；保留之前证据，后续审查及最终保存验证待完成。')
        gate.record_step(steps_path,'build',[new_build],reuse_reason='同一 Maya、同一内存场景直接修复，几何与原生输入守卫通过。')
        result={'status':'CONTINUE','action':'review_in_current_scene','publish':False,'ask_user':False,
                'same_workspace':context.get('workspace_id'),'maya_pid':os.getpid(),'session_reused':True,
                'scene_action':'continue','scene_path':cmds.file(q=True,sn=True),'scene_saved':False,'scene_reopened':False,
                'build_path':str(new_build),'steps_path':str(steps_path),'changed_visibility':changes,
                'geometry_unchanged':True,'needs_final_save_and_reopen':True,
                'instruction':'继续当前场景审查/修复；禁止为本次返修新开 Maya 或重开文件。修复全部完成后才统一保存并做最终复开验证。'}
        gate.write(run_dir/'.info/proxy_rig'/('live_repair_'+uuid.uuid4().hex[:12]+'.json'),result)
        return result
    from ..save_scene.save_scene import execute as save_scene
    from ..maya_open_scene.maya_open_scene import execute as open_scene
    attempt=safety.managed(run_dir/'work/delivery_attempts'/uuid.uuid4().hex[:12])
    attempt.mkdir(parents=True,exist_ok=False)
    # The same requested Proxy version may be used in different internal attempts.
    # No user-facing directory or next public version is created here.
    target=attempt/Path(build['output_path']).name
    saved=save_scene({'parameters':{'save_path':str(target)}})
    if saved['status']!='SUCCESS':raise RuntimeError('Internal candidate save failed: '+saved.get('error',''))
    current=saved['output']['output_path']
    opened=open_scene({'parameters':{'file_path':current,'force':False}})
    if opened['status']!='SUCCESS':raise RuntimeError('Internal candidate reopen failed: '+opened.get('error',''))
    gate.write(run_dir/'.info/proxy_rig'/('delivery_reopen_'+uuid.uuid4().hex[:12]+'.json'),
               {'producer':'proxy_rig.delivery_resume.native_reopen','completed_at':time.time(),'receipt':opened})
    updated=copy.deepcopy(build);updated['output_path']=current
    updated['internal_delivery_attempt']={'previous_build':str(build_path),'failed_proof':str(proof_path),
                                         'visibility_repaired':changes,'geometry_unchanged':True,'published':False}
    new_build=attempt/'build.json';gate.write(new_build,updated)
    rewind_steps(steps_path,'build','代理显隐内部返修；保留来源、分析和减面决定，失效构建、审查及交付尾部。')
    gate.record_step(steps_path,'build',[new_build],reuse_reason='同一任务内部候选；几何与原生输入连接守卫通过，不重做减面。')
    new_proof=attempt/'validation.gate.json'
    native=gate.collect(str(new_build),str(new_proof),run_dir=str(run_dir),steps_path=str(steps_path))
    validation_path=attempt/'validation.json'
    gate.write(validation_path,gate.read(native['validation_path']))
    result={'status':'CONTINUE','action':'review_changed_visibility','publish':False,'ask_user':False,
            'same_workspace':context.get('workspace_id'),'build_path':str(new_build),'proof_path':str(new_proof),
            'validation_path':str(validation_path),'steps_path':str(steps_path),'candidate_path':current,'native_checks_passed':native['passed'],
            'changed_visibility':changes,'geometry_unchanged':True,'repair':prepared,
            'instruction':'Agent 核对受影响显隐视图；可证明与已阅参考状态相同时复用证据。然后记录 review/delivery，重新 assess；全通过才发布一次。'}
    gate.write(attempt/'continuation.json',result)
    return result
