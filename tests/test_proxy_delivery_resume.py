import copy
import json
from pathlib import Path
import pytest
from cgi_pipeline.capabilities.maya.asset.proxy_rig import delivery_gate as gate,delivery_resume as resume


@pytest.mark.parametrize('checks,action',[
    ({'old_sources_removed':False},'migrate_remaining_uses_and_cleanup'),
    ({'proxy_controls_classified':False},'classify_visibility_and_repair'),
    ({'proxy_controls_saved_off':False},'repair_visibility'),
    ({'registered_reopen':False},'finalize_save_and_reopen_once'),
    ({'scene_clean':False},'continue_repairs_in_current_scene'),
    ({'native_validation':False},'repair_failed_native_check'),
    ({},'refresh_missing_or_changed_evidence')])
def test_failure_is_internal_continuation_not_user_handoff(checks,action):
    result=resume.continuation({'passed':False,'checks':checks},'build','proof')
    assert result['status']=='CONTINUE' and result['action']==action
    assert result['publish'] is False and result['ask_user'] is False and result['keep_workspace']
    assert result['reuse_live_scene'] and not result['restart_maya'] and not result['reopen_for_repair']


def test_rewind_preserves_verified_prefix_and_failure_history(tmp_path,monkeypatch):
    steps=tmp_path/'steps.json'
    original={'schema_version':1,'skill_sha256':'old','stages':[{'id':s,'evidence':[{'path':s}]} for s in gate.STAGES]}
    steps.write_text(json.dumps(original),encoding='utf-8')
    monkeypatch.setattr(gate,'write',lambda path,data:Path(path).write_text(json.dumps(data),encoding='utf-8'))
    monkeypatch.setattr(gate,'check_steps',lambda state,**kw:[])
    result=resume.rewind_steps(steps,'build','visibility repair')
    assert result['stages']==original['stages'][:5]
    assert result['repair_history'][0]['invalidated']==original['stages'][5:]
    assert result['repair_history'][0]['reason']=='visibility repair'


def test_invalid_prefix_is_not_reset_away(tmp_path,monkeypatch):
    path=tmp_path/'steps.json';path.write_text(json.dumps({'stages':[]}),encoding='utf-8')
    monkeypatch.setattr(gate,'check_steps',lambda *a,**kw:['source changed'])
    with pytest.raises(ValueError,match='Earlier evidence'):resume.rewind_steps(path,'build','repair')
    assert json.loads(path.read_text())=={'stages':[]}


def test_cannot_release_failed_gate_even_if_report_claims_ready(monkeypatch):
    monkeypatch.setattr(gate,'assess',lambda *a:{'passed':False})
    assert resume.release_allowed('build','proof','report') is False


def test_native_pass_still_needs_actual_review_and_matching_build(tmp_path,monkeypatch):
    build=tmp_path/'build.json';scene=tmp_path/'char_proxyRig_v001.ma';report=tmp_path/'report.json'
    build.write_text(json.dumps({'output_path':str(scene)}),encoding='utf-8')
    value={'review':{'decision':'pending_review'},'delivery_gate':{'passed':True},'artifacts':{'build':str(build)},'output_path':str(scene)}
    report.write_text(json.dumps(value),encoding='utf-8')
    monkeypatch.setattr(gate,'assess',lambda *a:{'passed':True})
    assert not resume.release_allowed(build,'proof',report)
    value['review']['decision']='ready_for_user';report.write_text(json.dumps(value),encoding='utf-8')
    assert resume.release_allowed(build,'proof',report)
    value['artifacts']['build']='wrong-build';report.write_text(json.dumps(value),encoding='utf-8')
    assert not resume.release_allowed(build,'proof',report)


def test_default_visibility_repair_stays_in_unsaved_live_scene(tmp_path,monkeypatch):
    import sys,types
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import safety,finalize,scene_prep
    scene=tmp_path/'candidate_proxyRig_v001.ma';scene.write_text('// original saved scene',encoding='utf-8')
    build=tmp_path/'build.json';build.write_text(json.dumps({'output_path':str(scene),'outputs':[{'result_uuid':'output'}],'kept':[],'protected':[]}),encoding='utf-8')
    proof=tmp_path/'proof.json';proof.write_text(json.dumps({'scene':str(scene),'scene_sha256':gate.sha(scene),'build_sha256':gate.sha(build),
        'checks':{'native_validation':True,'scene_clean':False,'registered_reopen':False,'proxy_controls_saved_off':False},
        'visibility_controls':[{'node_uuid':'control','plug':'control.proxy_mesh_vis','value':True,'expected':False,'classified':True}]}),encoding='utf-8')
    value={'on':True};calls=[]
    def file(**kw):
        calls.append(kw)
        if kw.get('q') and kw.get('sn'):return str(scene)
        if kw.get('q') and kw.get('modified'):return True
        raise AssertionError('A live repair must not save, open or create a scene')
    cmds=types.SimpleNamespace(file=file,getAttr=lambda *a,**kw:value['on'])
    maya=types.ModuleType('maya');maya.cmds=cmds
    monkeypatch.setitem(sys.modules,'maya',maya);monkeypatch.setitem(sys.modules,'maya.cmds',cmds)
    monkeypatch.setattr(safety,'managed',lambda path,**kw:Path(path))
    monkeypatch.setattr(safety,'resolve',lambda cmds,uid:uid)
    monkeypatch.setattr(finalize,'_geometry',lambda *a:{'surface':'unchanged'})
    monkeypatch.setattr(finalize,'_connections',lambda *a:{'inputs':'unchanged'})
    def prepare(payload):
        value['on']=payload['parameters']['preparation']['visibility_values']['control.proxy_mesh_vis']
        return 'SUCCESS',{}
    monkeypatch.setattr(scene_prep,'run',prepare)
    monkeypatch.setattr(resume,'rewind_steps',lambda *a:None)
    monkeypatch.setattr(gate,'record_step',lambda *a,**kw:None)
    original=scene.read_bytes()
    result=resume.repair_visibility({'run_dir':str(tmp_path),'workspace_id':'same-job'},build,proof,tmp_path/'steps.json')
    assert not value['on'] and result['session_reused']
    assert result['scene_path']==str(scene) and result['scene_action']=='continue'
    assert not result['scene_saved'] and not result['scene_reopened'] and result['needs_final_save_and_reopen']
    assert scene.read_bytes()==original and not (tmp_path/'work/delivery_attempts').exists()
    assert all(call.get('q') for call in calls)
