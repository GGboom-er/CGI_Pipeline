"""Delivery gates and character-independent reports; no Maya or visual claims."""
import base64
import copy
import json
from pathlib import Path

import pytest
from cgi_pipeline.capabilities.maya.asset.proxy_rig import delivery_review as review
from cgi_pipeline.capabilities.maya.asset.proxy_rig import report, safety

VIEWS = ['front','side','back','body']

def test_capture_rejects_ignored_angle_before_maya_or_files():
    with pytest.raises(ValueError, match='rotation'):
        report.capture_delivery_views([{'label':'side','angle':90}], 'unused', 'unused.json')

def reviewed():
    return {'schema_version':1,'checks':{k:{'status':'pass'} for k in review.CHECKS},
            'reviewed_views':list(VIEWS),'required_views':[],'issues':[]}

def issue():
    return {'id':'density-1','parts':['body'],'check':'density','problem':'局部仍然偏密',
            'cause':'当前约束保留过多细分','action':'修正源策略后重做该组','views':['body'],'state':'open'}

def part_decision():
    return {'part':'body','decision':'accept','structure':'弯曲体块，保留腰腹体量与关节过渡',
            'focus':'腹部曲率和腰部转折','observation':'前后腰线与腹部体量保留，平直表面细分减少',
            'adjustment':'保留当前身体的腰腹与关节过渡分段','views':['body']}


def test_inline_candidate_review_uses_existing_validation_and_records_only_after_acceptance(monkeypatch, tmp_path):
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import delivery, observe
    build={'output_path':str(tmp_path/'candidate.ma'),'plan':{
        'review_parts':[{'id':'body','sources':['a'],'before_faces':100}],
        'merge_groups':[],'reduce_entries':[]}, 'outputs':[]}
    before=[{'label':label} for label in VIEWS]
    after=[{'label':label,'observation':{'scene':build['output_path']}} for label in VIEWS]
    data=reviewed(); data['part_decisions']=[part_decision()]
    monkeypatch.setattr(observe, 'load', lambda path: after)
    monkeypatch.setattr(safety, 'artifact_root', lambda payload, path: tmp_path)
    monkeypatch.setattr(safety, 'managed', lambda path, **kwargs: Path(path))
    options=delivery._options({'delivery':{'after_views_path':str(tmp_path/'views.json'),'review':data}})
    result=delivery.candidate_review({},build,options,before)
    assert 'review' not in result
    assert json.loads(Path(result['review_path']).read_text(encoding='utf8'))==data
    bad=copy.deepcopy(data);bad['checks']['shape']={'status':'pending'}
    before_files=set(tmp_path.iterdir())
    with pytest.raises(ValueError,match='pending'):
        delivery.candidate_review({},build,{'after_views_path':'views','review':bad},before)
    assert set(tmp_path.iterdir())==before_files
    with pytest.raises(ValueError,match='not both'):
        delivery._options({'delivery':{'review':data,'review_path':'existing.json'}})


def test_visual_review_preserves_structure_change_and_adjustment():
    data=reviewed();data['part_decisions']=[part_decision()]
    result=review.normalize(data,VIEWS,['body'],True,visual_decisions_required=True)
    assert result['decision']=='ready_for_user'
    assert result['part_decisions']==data['part_decisions']
    assert result['incomplete_part_decisions']==[]
    assert review.PART_DECISIONS=={'reduce_more':'还可减','accept':'合适','restore':'过减','need_view':'需补视图'}


@pytest.mark.parametrize('field',['structure','adjustment'])
def test_old_visual_declaration_remains_readable_but_requires_structural_review(field):
    data=reviewed();data['part_decisions']=[part_decision()]
    del data['part_decisions'][0][field]
    legacy=review.normalize(data,VIEWS,['body'],True)
    assert legacy['decision']=='ready_for_user'
    result=review.normalize(data,VIEWS,['body'],True,visual_decisions_required=True)
    assert result['decision']=='pending_review'
    assert result['incomplete_part_decisions']==['body']


@pytest.mark.parametrize('field',['structure','adjustment'])
@pytest.mark.parametrize('value',['',None,'长'*161])
def test_new_structural_declarations_reject_empty_or_unbounded_text(field,value):
    data=reviewed();data['part_decisions']=[part_decision()]
    data['part_decisions'][0][field]=value
    with pytest.raises(ValueError,match='part.'+field):
        review.normalize(data,VIEWS,['body'],True,visual_decisions_required=True)


def test_missing_agent_review_cannot_inherit_structural_success():
    result=review.normalize(None,VIEWS,['body'],True)
    assert result['decision']=='pending_review'
    assert result['checks']['structure']['status']=='pass'
    assert result['checks']['shape']['status']=='pending'

def test_missing_discriminating_view_blocks_ready_even_with_all_pass_declarations():
    result=review.normalize(reviewed(),VIEWS,['body'],True,['braid_back'])
    assert result['missing_views']==['braid_back']
    assert result['decision']=='pending_review'

def test_actual_failure_is_returned_for_revision_and_structural_failure_cannot_pass():
    data=reviewed();data['checks']['density']={'status':'fail'};data['issues']=[issue()]
    assert review.normalize(data,VIEWS,['body'],True)['decision']=='needs_revision'
    assert review.normalize(reviewed(),VIEWS,['body'],False)['decision']=='needs_revision'

def test_unresolved_issue_cannot_be_hidden_behind_passing_check():
    data=reviewed();data['issues']=[issue()]
    with pytest.raises(ValueError,match='conflicts'):
        review.normalize(data,VIEWS,['body'],True)


def test_accepted_minor_intersection_stays_visible_without_blocking_delivery():
    from cgi_pipeline.capabilities.maya.asset.proxy_rig.delivery import validate_candidate_review
    data=reviewed();data['part_decisions']=[part_decision()]
    accepted={**issue(),'check':'shape','state':'accepted','category':'minor_intersection',
              'acceptance':'User workflow permits small local intersections', 'problem':'Small cuff intersection'}
    data['issues']=[accepted]
    normalized=review.normalize(data,VIEWS,['body'],True,visual_decisions_required=True)
    assert normalized['decision']=='ready_for_user' and normalized['issues'][0]['state']=='accepted'
    build={'output_path':'/managed/candidate.ma','plan':{
        'review_parts':[{'id':'body','sources':['a'],'before_faces':100}], 'merge_groups':[], 'reduce_entries':[]},
        'outputs':[]}
    before=[{'label':label} for label in VIEWS]
    after=[{'label':label,'observation':{'scene':build['output_path']}} for label in VIEWS]
    assert validate_candidate_review(build,before,after,data)['decision']=='ready_for_user'
    for changed in ({'category':'binding_damage'}, {'check':'expression'}, {'acceptance':''}):
        data['issues']=[{**accepted,**changed}]
        with pytest.raises(ValueError):review.normalize(data,VIEWS,['body'],True)


def test_part_summary_reports_actual_unreduced_geometry():
    build={'plan':{'review_parts':[{'id':'hair','sources':['a'],'before_faces':200}],
                   'merge_groups':[],'reduce_entries':[]}, 'outputs':[]}
    summary=report.part_summaries(build)[0]
    assert summary['after_faces']==200 and summary['geometry_outcome']=='retained'


def test_report_describes_loop_plan_without_claiming_only_one_visual_attempt():
    searches=[{'mode':'visual','work_groups':[{'method':'source_quad_loops'}]}]
    description=report.reduction_description({'region_entries':[{}]},searches)
    assert '源网格环线删除' in description
    assert '每施工组一次' not in description
    assert report.reduction_description({},[])=='几何保留'

def test_failed_check_requires_a_concrete_issue():
    data=reviewed();data['checks']['shape']={'status':'fail'}
    with pytest.raises(ValueError,match='requires an open issue'):
        review.normalize(data,VIEWS,['body'],True)

@pytest.mark.parametrize('mutation',[
    lambda d:d.update(visual_findings=['长篇自述']),
    lambda d:d.update(schema_version=True),
    lambda d:d['reviewed_views'].append('nonexistent'),
    lambda d:d['checks'].update(structure={'status':'pass'}),
    lambda d:d['issues'].append({**issue(),'problem':'长'*73}),
])
def test_unknown_or_unbounded_review_input_is_rejected(mutation):
    data=reviewed();mutation(data)
    with pytest.raises(ValueError):review.normalize(data,VIEWS,['body'],True)

def test_expression_support_is_not_bypassed_by_na():
    data=reviewed();data['checks']['expression']={'status':'na','reason':'无表情'}
    with pytest.raises(ValueError,match='expression chain'):
        review.normalize(data,VIEWS,['body'],True,expression_required=True)

def test_data_is_deterministic_and_ready_is_only_user_review_handoff():
    a=review.normalize(reviewed(),VIEWS,['body'],True)
    b=review.normalize(copy.deepcopy(reviewed()),VIEWS,['body'],True)
    assert a==b and a['decision']=='ready_for_user'

@pytest.mark.parametrize('character',['pengMoWang','newCharacter'])
@pytest.mark.parametrize('needs_revision',[False,True])
def test_fixed_report_uses_artifacts_and_schema_not_per_run_prose(tmp_path,monkeypatch,character,needs_revision):
    monkeypatch.setattr(safety,'managed',lambda p,**kw:Path(p))
    image=tmp_path/'view.png'
    image.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB9kAAAAASUVORK5CYII='))
    views=[{'label':v,'output_path':str(image),'seconds':.1} for v in VIEWS+['head_detail','custom_detail']]
    output=tmp_path/f'{character}_proxyRig_v001.ma'
    output.write_text('// saved fixture',encoding='utf8')
    build={'character':character,'source_master':{'path':f'{character}_master.ma','version':'v001'},
        'source_scene':'source.ma','output_path':str(output),'before':{'faces':20,'meshes':2},
        'after':{'faces':10,'meshes':1},'plan':{'merge_groups':[],
          'reduce_entries':[{'source_uuid':'a','output_name':character+'_body'}],
          'review_parts':[{'id':'body','label':'身体','sources':['a'],'before_faces':20}],
          'weights':{'neighbor_rings':2}},
        'geometry_rows':[{'source_uuid':'a','before':{'counts':{'faces':20}}}],
        'outputs':[{'result':'|'+character+'_body','faces':10}],
        'weights':{'max_influences':8,'threshold':.001,'neighbor_rings':2},
        'timing_seconds':{'reduce':1.},'timing_totals_seconds':{'api_before_report':2.},
        'outside_cache_decisions':[]}
    def save(name,value):
        path=tmp_path/name;path.write_text(json.dumps(value),encoding='utf8');return str(path)
    build['plan']['geometry_search']={character+'_body':{'mode':'visual'}}
    build['plan']['review_views']=[{'label':'custom_detail','title':'自定义近景','sources':['a']}]
    data=reviewed();data['part_decisions']=[part_decision()]
    data['reviewed_views'] += ['head_detail','custom_detail']
    if needs_revision:
        data['checks']['density']={'status':'fail'};data['issues']=[issue()]
        data['part_decisions'][0]['decision']='reduce_more'
    else:
        data['issues']=[{**issue(),'check':'shape','state':'accepted','category':'minor_intersection',
                         'acceptance':'User permits small local intersections','problem':'轻微袖口穿帮'}]
    args=[save('build.json',build),save('before.json',views),save('after.json',views),
          save('validation.json',{'passed':True,'scene':str(output)}),str(tmp_path/'report.html'),
          save('execution.json',{'visual_findings':['MUST_NOT_RENDER'],'timing_note':'MUST_NOT_RENDER',
                                'search_policy':'MUST_NOT_RENDER'}),save('review.json',data)]
    report.write_delivery(*args)
    first=Path(args[4]).read_bytes();report.write_delivery(*args)
    assert first==Path(args[4]).read_bytes()
    text=first.decode('utf8');model=json.loads(Path(args[4]).with_suffix('.json').read_text(encoding='utf8'))
    assert character in text and 'MUST_NOT_RENDER' not in text
    assert '%%' not in text and text.count('class="compare"')==4
    assert model['review']['decision']=='pending_review' and len(model['steps'])==7
    assert not model['delivery_gate']['passed']
    assert '邻域 2 圈' in model['steps'][2]['input']
    assert 'Un-tone-mapped' not in text and '文件大小和帧率' not in text
    monkeypatch.chdir(tmp_path)
    report.write_delivery(*[Path(p).name for p in args])
    model=json.loads((tmp_path/'report.json').read_text(encoding='utf8'))
    assert all(Path(p).is_absolute() for p in model['artifacts'].values() if p)
    assert first==(tmp_path/'report.html').read_bytes()


def test_geometry_trial_keeps_shared_paired_viewer(tmp_path,monkeypatch):
    monkeypatch.setattr(safety,'managed',lambda p,**kw:Path(p))
    image=tmp_path/'image.png';image.write_bytes(b'trial image')
    data={'steps':[],'groups':[{'shells':[1,2],'faces':100}],
          'reduce_calls':[{'after_faces':20}], 'before_faces':100,'after_faces':20,
          'output_path':str(tmp_path/'trial.ma'),'visual_notes':['局部试验'],
          'timings':{'construction_total':1.},'timing_note':'工具计时'}
    target=tmp_path/'trial.html'
    report.write_geometry_trial(data,{'output_path':str(image)},{'output_path':str(image)},None,target)
    text=target.read_text(encoding='utf8')
    assert '%%' not in text and text.count('class="compare"')==1
    assert 'data-mode="after"' not in text and 'data-mode-button' not in text
    assert '两个施工组' in text and 'viewer-pair' in text

def test_source_uv_requirements_survive_source_deletion():
    from cgi_pipeline.capabilities.maya.asset.proxy_rig.verify_delivery import source_uv_sets
    rows=[{'uuid':'a','shape':'deletedShape','uv_sets':['map1','emptyPhantom']},
          {'uuid':'b','shape':'alsoDeleted','uv_sets':['map1','detail']}]
    assert source_uv_sets({'source_uv_sets_with_data':{'a':['map1'],'b':['map1','detail']}},rows)=={'map1','detail'}
    assert source_uv_sets({'source_uv_sets_with_data':{'a':[]}},rows[:1])==set()
    assert source_uv_sets({},rows)=={'map1','emptyPhantom','detail'}


def test_active_uv_is_required_but_secondary_set_loss_is_not_a_rejection():
    from cgi_pipeline.capabilities.maya.asset.proxy_rig.verify_delivery import uv_requirement
    rows=[{'uuid':'source','uv_sets':['map1','secondary']}]
    build={'source_uv_sets_with_data':{'source':['map1','secondary']},
           'source_current_uv_sets':{'source':'map1'}}
    assert uv_requirement(build,rows,['map1'],'map1')
    assert not uv_requirement(build,rows,['secondary'],'secondary')
    assert not uv_requirement(build,rows,['map1','secondary'],'secondary')
    assert not uv_requirement(build,rows,[],'map1')
    legacy={'source_uv_sets_with_data':build['source_uv_sets_with_data']}
    assert uv_requirement(legacy,rows,['map1'],'map1')
    assert not uv_requirement(legacy,rows,[],'map1')
