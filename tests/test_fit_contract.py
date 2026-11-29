from copy import deepcopy
import json
import sys
import types
import pytest
from cgi_pipeline.capabilities.maya import fit_contract as C, fit_run as F

def inventory():
    return {n:{'path':'|FitSkeleton|'+n,'attrs':{}} for n in ['a0','a1','a2','b0','b1','b2']}

def plan():
    p=C.draft(inventory())
    p['groups']={'toes':{'kind':'toe','purpose':'flex without unwanted convergence','sides':['R','L'],
                         'chains':[['a0','a1','a2'],['b0','b1','b2']]}}
    for name,row in p['joints'].items():
        row.update(role='toe',group='toes',purpose='actual selected toe fold')
        row['axis']={'mode':'aim','reason':'selected longitudinal centre and outward sign'}
    return p

def reviewed(tmp_path,stage='fit',review_plan=None):
    p=review_plan or plan(); data=tmp_path/'facts.json';data.write_text('{}')
    front=tmp_path/'front.png';front.write_bytes(b'front fixture')
    side=tmp_path/'side.png';side.write_bytes(b'side fixture')
    artifacts={'data':C.artifact(data),'front':C.artifact(front,'image','local_front'),
               'side':C.artifact(side,'image','local_side')}
    pole_side=tmp_path/'pole_side.png';pole_side.write_bytes(b'side pole fixture')
    pole_top=tmp_path/'pole_top.png';pole_top.write_bytes(b'top pole fixture')
    artifacts.update(pole_side=C.artifact(pole_side,'image','pole_side'),pole_top=C.artifact(pole_top,'image','pole_top'))
    checks=C.pending(p,stage)
    for row in checks.values():row.update(status='PASS',observation='synthetic test observation',reason='synthetic test reason',evidence=list(artifacts),cases=row['required_cases'],sides=row['required_sides'])
    result={'plan':p,'scene_signature':'current','checks':checks,'artifacts':artifacts}
    batch=tmp_path/('batch_'+stage+'.json')
    images=[dict(row,id=eid,scene_signature='current') for eid,row in artifacts.items() if row['kind']=='image']
    batch.write_text(json.dumps({'schema':2,'scene_signature':'current','signature_after':'current',
        'source_kind':'maya_native','status':'CAPTURED_NEEDS_AI_REVIEW','view_restored':True,
        'samples':{'restored':True},'images':images,'view_plan':[{} for _ in images]}))
    artifacts['batch']=C.artifact(batch)
    result['evidence_batches']=['batch']
    if stage=='native':
        scene=tmp_path/'final.ma';scene.write_text('saved test scene')
        fit=tmp_path/'fit.ma';fit.write_text('saved test fit')
        artifacts.update(scene=C.artifact(scene,'scene'),fit=C.artifact(fit,'scene'))
        result.update(poses_restored=True,views_restored=True,saved_scene='scene',fit_recovery='fit')
    return result

def test_inventory_requires_explicit_AI_classification():
    assert C.plan_failures(C.draft(inventory()),inventory())
    assert not C.plan_failures(plan(),inventory(),{})
    assert C.plan_failures(plan(),{**inventory(),'new':{'attrs':{}}})

def test_pending_does_not_claim_required_poses_were_executed():
    row=C.pending(plan(),'native')['native.toes.group_motion']
    assert row['cases']==[] and row['sides']==[] and row['status']=='PENDING'
    assert row['required_cases']==['root','intermediate','combined']

def test_special_contracts_cannot_be_generic_aims():
    for role,expected in [('wrist','wrist_requires_palm_target'),('cup','cup_special_contract'),('end','end_inheritance')]:
        p=plan();p['joints']['a0']['role']=role
        assert any(expected in e for e in C.plan_failures(p,inventory()))
    snap=inventory();snap['a0']['attrs']['worldOrient']=3
    assert 'a0:world_axis_contract' in C.plan_failures(plan(),snap)

def test_single_toe_checks_do_not_replace_group_motion(tmp_path):
    r=reviewed(tmp_path)
    assert not C.review_failures(r['plan'],r,'fit','current')
    del r['checks']['fit.toes.group_spacing']
    assert C.review_failures(r['plan'],r,'fit','current')

@pytest.mark.parametrize('field,value',[('status','NA'),('status',True),('observation',''),('reason','')])
def test_AI_decision_cannot_be_empty_or_implicitly_passed(tmp_path,field,value):
    r=reviewed(tmp_path);r['checks']['fit.toes.topology'][field]=value
    assert C.review_failures(r['plan'],r,'fit','current')

def test_two_views_must_be_distinct_images(tmp_path):
    r=reviewed(tmp_path);r['artifacts']['side'].update(path=r['artifacts']['front']['path'],sha256=r['artifacts']['front']['sha256'])
    assert any('reuse_same_image' in e for e in C.review_failures(r['plan'],r,'fit','current'))

def test_modified_evidence_and_old_scene_are_blocked(tmp_path):
    r=reviewed(tmp_path);(tmp_path/'facts.json').write_text('changed')
    assert any('changed_artifact' in e for e in C.review_failures(r['plan'],r,'fit','current'))
    assert 'stale_fit_review' in C.review_failures(r['plan'],r,'fit','other')

def test_native_requires_both_sides_case_families_reset_and_saves(tmp_path):
    r=reviewed(tmp_path,'native');assert not C.review_failures(r['plan'],r,'native','current')
    r['checks']['native.toes.group_motion']['sides']=['R']
    r['checks']['native.toes.group_motion']['cases']=['root']
    r['poses_restored']=False
    failures=C.review_failures(r['plan'],r,'native','current')
    assert any('missing_sides' in e for e in failures)
    assert any('missing_motion_cases' in e for e in failures)
    assert 'native_pose_not_restored' in failures

def test_changed_semantics_invalidates_review(tmp_path):
    r=reviewed(tmp_path);p=deepcopy(r['plan']);p['groups']['toes']['purpose']='opposition'
    assert 'review_plan_changed' in C.review_failures(p,r,'fit','current')

def test_native_IK_inventory_cannot_omit_real_chain():
    assert 'native_IK_inventory_or_definition' in C.plan_failures(plan(),inventory(),{'leg':['Leg','hip','knee','ankle','ikRPsolver']})

def test_FitRun_cannot_accept_legacy_unplanned_review(tmp_path,monkeypatch):
    monkeypatch.setattr(F.fit_signatures,'mesh_inventory',lambda refs: [{'path':'body','uuid':'body-id','purpose':'body','parts':[]}])
    run=F.FitRun(tmp_path);run.begin('source.ma',{'reference_meshes':[{'path':'body','purpose':'body'}]})
    data=tmp_path/'data.json';data.write_text('{}')
    for stage in ['analysis','coarse','refine']:run.record_stage(stage,[str(data)])
    with pytest.raises(RuntimeError,match='missing_review_plan'):
        run.record_stage('accept',[str(data)],measurement_report=str(data))
    assert json.loads(run.path.read_text())['stages']==['analysis','coarse','refine']

def test_build_is_pending_until_actual_verification_and_saved_delivery(tmp_path,monkeypatch):
    snap=inventory();p=plan();definition=['Toe','a0','a1','b0','ikRPsolver','2'];p['native_ik']={'a0':definition}
    monkeypatch.setattr(F,'collect',lambda:snap)
    monkeypatch.setattr(F,'scene_signature',lambda mesh,*args,**kwargs:'current')
    monkeypatch.setattr(F.fit_signatures,'mesh_inventory',lambda refs: [{'path':'body','uuid':'body-id','purpose':'body','parts':[]}])
    monkeypatch.setattr(F,'native_ik_contracts',lambda *args:{'a0':definition})
    r=reviewed(tmp_path,review_plan=p)
    evidence=tmp_path/'review.json';evidence.write_text(json.dumps(r))
    report=tmp_path/'measures.json';report.write_text(json.dumps({'scene_signature':'current','failures':[],
        'measures':{n:{k:{'passed':True} for k in ['position','axis','structure']} for n in snap},'ik':[{'start':'a0'}]}))
    run=F.FitRun(tmp_path);run.begin('source.ma',{'reference_meshes':[{'path':'body','purpose':'body'}]})
    for stage in ['analysis','coarse','refine']:run.record_stage(stage,[str(report)])
    run.set_review_plan(p)
    checks={n:{k:{'passed':True,'reason':'synthetic reviewed reason','evidence':[str(report)]} for k in F.CHECKS} for n in snap}
    run.record_stage('accept',[str(report)],checks,str(report),str(evidence))
    checkpoint=tmp_path/'fit.ma';checkpoint.write_text('fit checkpoint');live={'file':str(checkpoint),'dirty':False,'built':False}
    def file_query(**kw):return live['dirty'] if kw.get('modified') else live['file']
    def mel_eval(expr):
        if expr=='asGetScriptVersionAsString':return '6.580'
        if expr=='asGetOpm':return 1
        if expr=='asReBuildAdvancedSkeleton;':live.update(built=True,dirty=True);return
        if expr.startswith('asFitJointIKInfo'):return definition
        raise AssertionError(expr)
    cmds=types.ModuleType('maya.cmds');cmds.file=file_query
    cmds.objExists=lambda n:False if n in ('Geometry','prefix_Group') else live['built'] if n in ('Group','MotionSystem','DeformationSystem') else True
    cmds.attributeQuery=lambda *a,**kw:False
    mel=types.ModuleType('maya.mel');mel.eval=mel_eval
    maya=types.ModuleType('maya');maya.cmds=cmds;maya.mel=mel
    for name,module in [('maya',maya),('maya.cmds',cmds),('maya.mel',mel)]:monkeypatch.setitem(sys.modules,name,module)
    run.build(checkpoint)
    assert json.loads(run.path.read_text())['delivery_status']=='NATIVE_VERIFICATION_PENDING'
    native=reviewed(tmp_path,'native',review_plan=p)
    # reviewed() created the same fit fixture; bind the original checkpoint hash.
    checkpoint.write_text('fit checkpoint');native['artifacts']['fit']=C.artifact(checkpoint,'scene')
    native_path=tmp_path/'native.json';native_path.write_text(json.dumps(native))
    live['file']=str(tmp_path/'final.ma')
    with pytest.raises(RuntimeError,match='save_final_scene_first'):run.finalize(native_path)
    live['dirty']=False
    assert run.finalize(native_path)['status']=='VERIFIED_FIT_AND_NATIVE_CONTROLS'
    # A later edit to the report itself cannot reuse the finalized state, even
    # when its referenced images/scenes still have the same bytes.
    from cgi_pipeline.capabilities.maya.fit_review import publish
    native['checks'][next(iter(native['checks']))]['reason']='edited after finalization'
    native_path.write_text(json.dumps(native))
    with pytest.raises(ValueError,match='review changed after finalization'):
        publish(tmp_path,{},tmp_path/'untrusted.html','test')
