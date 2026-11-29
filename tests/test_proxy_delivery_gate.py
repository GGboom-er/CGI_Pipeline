import json
from pathlib import Path
import pytest
from cgi_pipeline.capabilities.maya.asset.proxy_rig import delivery_gate as gate


def put(path,data):
    path.write_text(json.dumps(data),encoding='utf-8')
    return path


@pytest.fixture
def artifacts(tmp_path,monkeypatch):
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import safety
    monkeypatch.setattr(safety,'managed',lambda path,**kw:Path(path))
    scene=tmp_path/'char_proxyRig_v002.ma';scene.write_text('// scene',encoding='utf-8')
    build=put(tmp_path/'build.json',{'character':'char','source_master':{'path':'master.ma'},'source_scene':'input.ma',
        'output_path':str(scene),'before':{'faces':100},'after':{'faces':20},'outputs':[{'result_uuid':'new'}],'binding_inputs':[]})
    inventory=put(tmp_path/'inventory.json',{'scene_path':'input.ma','cache_root':'|cache','meshes':[{'uuid':'source'}],'scene_fingerprint':'abc'})
    preparation=put(tmp_path/'prepare.json',{'api_id':'maya.asset.proxy_rig','status':'SUCCESS','input':{'params':{'mode':'prepare'}}})
    plan=put(tmp_path/'plan.json',{'scene_fingerprint':'abc','review_parts':[{'id':'body'}],'reduce_entries':[{'source_uuid':'source'}]})
    review=put(tmp_path/'review.json',{'schema_version':1,'reviewed_views':['front'],'checks':{key:{'status':'pass'} for key in ('shape','density','consistency','visibility','expression')},'part_decisions':[{'part':'body','decision':'accept'}]})
    validation=put(tmp_path/'validation.json',{'passed':True})
    audit=put(tmp_path/'reopen.json',{'api_id':'maya.asset.maya_open_scene','status':'SUCCESS','output':{'scene':str(scene)}})
    steps=tmp_path/'steps.json';proof=tmp_path/'validation.gate.json'
    native={'schema_version':1,'producer':'proxy_rig.delivery_gate.collect','scene':str(scene),'scene_sha256':gate.sha(scene),
            'build_path':str(build),'build_sha256':gate.sha(build),'validation_path':str(validation),'validation_sha256':gate.sha(validation),
            'steps_path':str(steps),'checks':{k:True for k in gate.CHECKS},'native_scene_modified':False,
            'remaining_sources':[],'remaining_groups':[],'visibility_controls':[{'value':False,'expected':False,'classified':True}],
            'reopen':{'path':str(audit),'sha256':gate.sha(audit)}}
    put(proof,native)
    evidence=[build,inventory,preparation,inventory,plan,build,review,proof]
    return locals()


def complete(a):
    for stage,path in zip(gate.STAGES,a['evidence']):gate.record_step(a['steps'],stage,[path])


def test_cannot_skip_first_or_middle_step(artifacts):
    a=artifacts
    with pytest.raises(ValueError,match='scope'):gate.record_step(a['steps'],'build',[a['build']])
    gate.record_step(a['steps'],'scope',[a['build']])
    with pytest.raises(ValueError,match='raw_inventory'):gate.record_step(a['steps'],'analysis',[a['inventory']])


def test_empty_or_wrong_evidence_is_not_completion(artifacts):
    a=artifacts
    with pytest.raises(ValueError,match='real evidence'):gate.record_step(a['steps'],'scope',[])
    with pytest.raises(ValueError,match='scope evidence'):gate.record_step(a['steps'],'scope',[a['review']])
    copy=put(a['tmp_path']/'copy.json',{'api_id':'pipeline.pipeline.copy_files','status':'SUCCESS'})
    with pytest.raises(ValueError,match='Preparation'):gate._evidence('preparation',copy)


def test_changed_previous_evidence_blocks_next_step(artifacts):
    a=artifacts;gate.record_step(a['steps'],'scope',[a['build']])
    a['build'].write_text('{}',encoding='utf-8')
    with pytest.raises(ValueError):gate.record_step(a['steps'],'raw_inventory',[a['inventory']])


def test_missing_phases_cannot_inherit_native_success(artifacts):
    a=artifacts
    assert not gate.assess(a['build'],a['proof'])['passed']
    assert gate.assess(a['build'],a['proof'])['missing']


def test_complete_evidence_allows_delivery(artifacts):
    a=artifacts;complete(a)
    assert gate.assess(a['build'],a['proof'])['passed']


@pytest.mark.parametrize('failed',['old_sources_removed','no_retained_old_inputs','proxy_controls_saved_off','registered_reopen','scene_clean'])
def test_actual_failure_cannot_be_marked_complete(artifacts,failed):
    a=artifacts;data=a['native'];data['checks'][failed]=False;put(a['proof'],data)
    for stage,path in zip(gate.STAGES[:-1],a['evidence'][:-1]):gate.record_step(a['steps'],stage,[path])
    with pytest.raises(ValueError,match='delivery evidence'):gate.record_step(a['steps'],'delivery',[a['proof']])
    assert failed in gate.assess(a['build'],a['proof'])['violations']


def test_file_change_invalidates_all_prior_proof(artifacts):
    a=artifacts;complete(a);a['scene'].write_text('// changed',encoding='utf-8')
    result=gate.assess(a['build'],a['proof'])
    assert not result['passed'] and any('stale' in item for item in result['violations'])


def test_partial_native_checklist_is_rejected(artifacts):
    a=artifacts;data=a['native'];data['checks'].pop('old_sources_removed');put(a['proof'],data)
    assert not gate.assess(a['build'],a['proof'])['passed']


def test_self_declared_checks_cannot_hide_retained_input_or_wrong_value(artifacts):
    a=artifacts;data=a['native'];data['visibility_controls'][0]['value']=True;put(a['proof'],data)
    assert not gate.assess(a['build'],a['proof'])['passed']


def test_skill_change_requires_revalidation(artifacts,monkeypatch):
    a=artifacts;complete(a)
    changed=a['tmp_path']/'SKILL.md';changed.write_text('changed skill',encoding='utf-8');monkeypatch.setattr(gate,'SKILL',changed)
    assert not gate.assess(a['build'],a['proof'])['passed']


@pytest.mark.parametrize('status',['pending','fail'])
def test_unfinished_visual_review_cannot_advance_to_delivery(artifacts,status):
    a=artifacts;data=gate.read(a['review']);data['checks']['shape']['status']=status;put(a['review'],data)
    for stage,path in zip(gate.STAGES[:6],a['evidence'][:6]):gate.record_step(a['steps'],stage,[path])
    with pytest.raises(ValueError,match='review evidence'):gate.record_step(a['steps'],'review',[a['review']])


def _mock_reopened_scene(artifacts, monkeypatch):
    from types import ModuleType, SimpleNamespace
    import sys

    maya = ModuleType("maya")
    maya.cmds = SimpleNamespace(
        file=lambda **kwargs: False if kwargs.get("modified") else str(artifacts["scene"]),
        ls=lambda *args, **kwargs: [],
        listRelatives=lambda *args, **kwargs: [],
    )
    monkeypatch.setitem(sys.modules, "maya", maya)
    monkeypatch.setitem(sys.modules, "maya.cmds", maya.cmds)
    monkeypatch.setattr(gate, "_open_receipt", lambda directory, scene: artifacts["native"]["reopen"])


def test_bound_build_collects_full_native_validation_once(artifacts, monkeypatch):
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import recovery_verify, verify_delivery

    a = artifacts
    _mock_reopened_scene(a, monkeypatch)
    build = gate.read(a["build"])
    build["plan"] = gate.read(a["plan"])
    build["source_inventory"] = {"path": str(a["inventory"]), "sha256": gate.sha(a["inventory"])}
    put(a["build"], build)
    calls = []

    def full_verify(build_path, source_path, output_path):
        calls.append((Path(build_path), Path(source_path), Path(output_path)))
        result = {"passed": True, "scene": str(a["scene"])}
        put(Path(output_path), result)
        return result

    def fail_legacy(*args):
        pytest.fail("A build with its source inventory must use only the full validator")

    monkeypatch.setattr(verify_delivery, "verify", full_verify)
    monkeypatch.setattr(recovery_verify, "verify", fail_legacy)
    proof = gate.collect(a["build"], a["proof"], run_dir=a["tmp_path"], steps_path=a["steps"])

    assert calls == [(a["build"], a["inventory"], a["validation"])]
    assert proof["validation_path"] == str(a["validation"])
    assert proof["validation_sha256"] == gate.sha(a["validation"])
    complete(a)
    assert gate.assess(a["build"], a["proof"])["passed"]


def test_bound_inventory_change_is_rejected_before_native_verification(artifacts, monkeypatch):
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import verify_delivery

    a = artifacts
    _mock_reopened_scene(a, monkeypatch)
    build = gate.read(a["build"])
    build["source_inventory"] = {"path": str(a["inventory"]), "sha256": gate.sha(a["inventory"])}
    put(a["build"], build)
    put(a["inventory"], {"changed": True})

    def fail_verify(*args):
        pytest.fail("Changed inventory must fail before scanning Maya")

    monkeypatch.setattr(verify_delivery, "verify", fail_verify)
    with pytest.raises(ValueError, match="Build source inventory changed"):
        gate.collect(a["build"], a["proof"], run_dir=a["tmp_path"], steps_path=a["steps"])


def test_legacy_build_keeps_its_existing_native_check(artifacts, monkeypatch):
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import recovery_verify

    a = artifacts
    _mock_reopened_scene(a, monkeypatch)
    build = gate.read(a["build"])
    build["plan"] = gate.read(a["plan"])
    put(a["build"], build)
    calls = []

    def legacy_verify(build_path, output_path):
        calls.append((Path(build_path), Path(output_path)))
        result = {"passed": True}
        put(Path(output_path), result)
        return result

    monkeypatch.setattr(recovery_verify, "verify", legacy_verify)
    proof = gate.collect(a["build"], a["proof"], run_dir=a["tmp_path"], steps_path=a["steps"])
    assert calls == [(a["build"], a["proof"].with_suffix(".validation.json"))]
    assert proof["checks"]["native_validation"]
