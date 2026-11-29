"""Visual decisions drive bounded construction; numbers do not certify shape."""
from pathlib import Path
from types import SimpleNamespace
import pytest
from cgi_pipeline.capabilities.maya.asset.mesh_reduce import search, mesh_io
from cgi_pipeline.capabilities.maya.asset.proxy_rig import scene_prep, semantic_regions, delivery_review


@pytest.mark.parametrize('exists', [True, False])
def test_master_data_deletes_whole_group_without_dependency_or_value_queries(exists):
    class Host:
        deleted = []
        def objExists(self, node):
            assert node == '|Group|Geometry|data'
            return exists
        def delete(self, node): self.deleted.append(node)
        def listConnections(self, *args, **kwargs): pytest.fail('data has no dependency check')
        def getAttr(self, *args, **kwargs): pytest.fail('data has no value check')
        def listRelatives(self, *args, **kwargs): pytest.fail('delete the whole data group')
    host = Host()
    assert scene_prep.remove_master_data(host) == {'removed': exists, 'path': '|Group|Geometry|data'}
    assert host.deleted == (['|Group|Geometry|data'] if exists else [])


@pytest.mark.parametrize('name,members,consumer,valid', [
    ('textureEditorIsolateSelectSet1',['mesh.f[0:8]'],False,True),
    ('textureEditorIsolateSelectSet1',[],False,True),
    ('RIG_SET',['mesh.f[0:8]'],False,False),
    ('textureEditorIsolateSelectSet1',['mesh.vtx[0]'],False,False),
    ('textureEditorIsolateSelectSet1',['mesh.f[0:8]'],True,False),
])
def test_explicit_uv_editor_selection_preserves_business_sets_and_live_consumers(monkeypatch,name,members,consumer,valid):
    monkeypatch.setattr(scene_prep,'_node',lambda cmds,value:value)
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import outside
    monkeypatch.setattr(outside,'script_sources',lambda cmds:[])
    class Host:
        def nodeType(self,node):return 'objectSet' if node==name else 'skinCluster'
        def sets(self,*a,**k):return members
        def listConnections(self,*a,**k):return [name+'.message','skin.message'] if consumer else []
    if valid:
        assert scene_prep.editor_selections(Host(),[name])==[{'set':name,'members':members}]
    else:
        with pytest.raises(ValueError):scene_prep.editor_selections(Host(),[name])


def test_unprepared_abc_is_an_actionable_preparation_step_not_whole_mesh_protection(monkeypatch):
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import inventory
    monkeypatch.setattr(semantic_regions.geo,'modules',lambda:(SimpleNamespace(getAttr=lambda *a:None),None,None))
    monkeypatch.setattr(semantic_regions.geo,'mesh_fn',lambda shape:(None,None))
    monkeypatch.setattr(semantic_regions.regions,'face_vertices',lambda fn:[[0,1,2]])
    monkeypatch.setattr(semantic_regions,'_abc_live',lambda cmds,node:True)
    row={'uuid':'source','shape':'mesh','skin':{'name':'skin'},'blendshapes':['bs'],'deformers':[]}
    result=inventory.regional_candidates({'meshes':[row]})[0]
    assert result['supported'] is False and result['required_preparation']=={'alembic_targets':True}


def test_abc_detection_uses_actual_node_type_not_type_name_substrings(monkeypatch):
    monkeypatch.setattr(semantic_regions,'_target_nodes',lambda cmds,node:['targetMesh'])
    monkeypatch.setattr(semantic_regions.geometry_chain,'nodes',lambda cmds,shape:['driver'])
    for kind,expected in [('AlembicNode',True),('custom_abcHelper',False)]:
        cmds=SimpleNamespace(listHistory=lambda *a,**kw:['driver'],nodeType=lambda n:kind)
        assert semantic_regions._abc_live(cmds,'bs') is expected


def test_visual_mode_needs_no_similarity_scale_and_never_searches():
    options = search.validate({'mode': 'visual', 'initial_reduction': 82})
    assert options['max_evaluations'] == 1
    assert 'radius' not in options
    with pytest.raises(ValueError):
        search.validate({'mode': 'visual', 'max_evaluations': 5})
    with pytest.raises(ValueError):
        search.validate({'mode': 'visual', 'score_band': [10, 20]})


def test_texture_replacement_checks_directory_once_and_preserves_udim(tmp_path):
    directory = tmp_path / 'texMaster_1k'; directory.mkdir()
    source = tmp_path / 'texMaster'
    values = {'a': str(source / 'skin.<UDIM>.exr'), 'b': str(source / 'coat.exr'),
              'c': str(tmp_path / 'other' / 'texMaster' / 'missing.exr')}
    calls = []
    def is_dir(path):
        calls.append(path); return path == directory
    changes, missing = scene_prep.texture_replacements(values, is_dir=is_dir)
    assert changes == {'a': str(directory / 'skin.<UDIM>.exr').replace('\\', '/'),
                       'b': str(directory / 'coat.exr').replace('\\', '/')}
    assert len(calls) == 2 and len(missing) == 1


def test_normal_capture_does_not_reinterpret_authored_hard_edges():
    fn = SimpleNamespace(getNormals=lambda space: [(0, 0, 1)],
        getNormalIds=lambda: ([3], [0, 0, 0]), getVertices=lambda: ([3], [0, 1, 2]),
        numEdges=3, getEdgeVertices=lambda i: [(0,1),(1,2),(2,0)][i],
        isEdgeSmooth=lambda i: False, isNormalLocked=lambda i: True)
    assert mesh_io.normal_state(fn, 0)['smooth_corners'] == [False] * 3


def test_expression_mask_requires_live_skinned_target_not_static_deltas(monkeypatch):
    data = {'targets': [{'items': [
        {'ids': [0], 'geometry': []},
        {'ids': [1], 'geometry': ['static.outMesh']},
        {'ids': [2], 'geometry': ['live.outMesh']}]}]}
    cmds = SimpleNamespace(listHistory=lambda n, **kw: ['skin'] if n == 'live' else [],
                           nodeType=lambda n: 'skinCluster',objectType=lambda n,**kw:n=='skin',
                           polyEvaluate=lambda n,**kw:3)
    monkeypatch.setattr(semantic_regions.geometry_chain, 'deformers',
                        lambda cmds, shape: ['skin'] if shape == 'live' else [])
    ids = semantic_regions.live_skin_vertices(cmds, data)
    assert ids == {0,1,2}


def test_visual_review_cannot_call_continue_reducing_ready():
    labels = ['front','side','back','body']
    data = {'schema_version': 1, 'checks': {k:{'status':'pass'} for k in delivery_review.CHECKS},
            'reviewed_views': labels, 'required_views': [], 'issues': [],
            'part_decisions': [{'part':'body', 'decision':'reduce_more', 'focus':'abdomen silhouette',
                                'observation':'flat patches remain dense', 'views':['body']}]}
    result = delivery_review.normalize(data, labels, ['body'], True)
    assert result['decision'] == 'needs_revision'
    data['part_decisions'][0]['decision'] = 'accept'
    assert delivery_review.normalize(data, labels, ['body'], True)['decision'] == 'ready_for_user'


def test_visual_review_rejects_missing_observation_or_unseen_evidence():
    data = {'schema_version':1,'part_decisions':[{'part':'body','decision':'accept',
             'focus':'silhouette','observation':'looks good','views':['body']}]}
    with pytest.raises(ValueError, match='reviewed'):
        delivery_review.normalize(data, ['body'], ['body'], True)


def test_explicit_face_groups_cover_sparse_region_ids_without_numeric_search(monkeypatch):
    from cgi_pipeline.capabilities.maya.asset.mesh_reduce import adaptive
    monkeypatch.setattr(adaptive.numeric,'run',lambda *a:pytest.fail('Explicit regions need no clustering'))
    groups=[{'name':'dense','faces':[3,7],'reduction':90,'reason':'flat dense patch'},
            {'name':'rim','faces':[9],'reduction':50,'reason':'silhouette bend'}]
    options=search.validate({'mode':'visual','work_groups':groups})
    result=adaptive.plan_groups({'polygon_ids':[3,3,7,9]},options,None)
    assert len(result['groups'])==2
    with pytest.raises(ValueError,match='cover'):
        adaptive.plan_groups({'polygon_ids':[3,7,9,10]},options,None)
    with pytest.raises(ValueError,match='overlap'):
        search.validate({'mode':'visual','work_groups':[groups[0],{**groups[1],'faces':[7,9]}]})


def test_no_live_skin_means_no_automatic_head_or_finger_protection(monkeypatch):
    geo=semantic_regions.geo
    mesh=SimpleNamespace(numPolygons=2,numVertices=4,getVertices=lambda:([3,3],[0,1,2,0,2,3]))
    monkeypatch.setattr(geo,'modules',lambda:(None,None,None))
    monkeypatch.setattr(geo,'mesh_fn',lambda shape:(None,mesh))
    rows=semantic_regions.expression_body({'shape':'shape','blendshapes':[]},'anyCharacter')
    assert len(rows)==1 and rows[0]['faces']==[0,1] and rows[0]['keep_face_ratio']==.2


def test_work_groups_distinguish_artificial_cuts_from_whole_shell_borders():
    from cgi_pipeline.capabilities.maya.asset.mesh_reduce import adaptive
    groups=[{'name':'first','faces':[3],'reduction':80,'reason':'first role'},
            {'name':'second','faces':[7],'reduction':60,'reason':'second role'}]
    # Two triangles of each quad: shared internal diagonals are not group cuts.
    arrays={'triangles':[[0,1,2],[0,2,3],[4,5,6],[4,6,7]],'polygon_ids':[3,3,7,7]}
    result=adaptive.plan_groups(arrays,{'work_groups':groups},None)
    assert [g['preserve_border'] for g in result['groups']]==[False,False]
    # The same groups now divide one continuous surface across edge (1,2).
    arrays['triangles']=[[0,1,2],[0,2,3],[1,4,5],[1,5,2]]
    result=adaptive.plan_groups(arrays,{'work_groups':groups},None)
    assert [g['preserve_border'] for g in result['groups']]==[True,True]
    assert [g['cut_vertices'] for g in result['groups']]==[[1,2],[1,2]]


def test_vertex_only_contact_does_not_create_a_stitching_border():
    from cgi_pipeline.capabilities.maya.asset.mesh_reduce import adaptive
    groups=[{'faces':[0]},{'faces':[1]}]
    assert adaptive._explicit_cut_groups({'triangles':[[0,1,2],[2,3,4]],'polygon_ids':[0,1]},groups)==set()


def test_cut_vertices_cannot_silently_disappear_during_native_reduce():
    from cgi_pipeline.capabilities.maya.asset.mesh_reduce import cached_reduce
    cached_reduce._check_cut_identity({'cut_vertices':[1,2]},[0,1,2,7])
    with pytest.raises(RuntimeError,match='stitching vertices'):
        cached_reduce._check_cut_identity({'cut_vertices':[1,2]},[0,2,7])


def test_fit_skeleton_discovery_does_not_depend_on_hierarchy(monkeypatch):
    cmds=SimpleNamespace(ls=lambda *a,**kw:['|Group|FitSkeleton','|else|rig:FitSkeleton','|FitSkeletonExtra'],
                         objExists=lambda n:True)
    monkeypatch.setattr(scene_prep,'_node',lambda cmds,n:n)
    assert set(scene_prep.fit_skeletons(cmds))=={'|Group|FitSkeleton','|else|rig:FitSkeleton'}


def test_visual_mode_requires_a_decision_for_every_part():
    labels=['front','side','back','body']
    data={'schema_version':1,'checks':{k:{'status':'pass'} for k in delivery_review.CHECKS},
          'reviewed_views':labels,'required_views':[],'issues':[]}
    assert delivery_review.normalize(data,labels,['body'],True,
        visual_decisions_required=True)['decision']=='pending_review'
    data['part_decisions']=[{'part':'body','decision':'accept','focus':'main volume',
                            'observation':'volume retained','views':['body']}]
    assert delivery_review.normalize(data,labels,['body'],True,
        visual_decisions_required=True)['decision']=='pending_review'
    data['part_decisions'][0].update(structure='curved mass with waist transition',
                                    adjustment='keep the current body surface')
    assert delivery_review.normalize(data,labels,['body'],True,
        visual_decisions_required=True)['decision']=='ready_for_user'
