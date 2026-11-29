"""Candidate finalization must respect identity and live rig consumers."""
import pytest
from cgi_pipeline.capabilities.maya.asset.proxy_rig import finalize


class Cmds:
    def file(self, **kw): return '/managed/candidate.ma'
    def ls(self, name, **kw): return [name]
    def listRelatives(self, name, **kw):
        if kw.get('parent'): return ['|grp|cgi_proxy_originals']
        if kw.get('shapes'): return [name + '|shape']
        if kw.get('type') == 'transform': return []
        return ['|grp|cgi_proxy_originals|a', '|grp|cgi_proxy_originals|b']
    def referenceQuery(self, *args, **kw): return False
    def listHistory(self, *args, **kw): return ['proxySkin'] if args[0] == '|grp|final' else ['skin']
    def listConnections(self, *args, **kw): return ['|grp|final'] if args[0]=='wrap1' else []
    def nodeType(self, node, **kw): return ['node', 'geometryFilter', 'skinCluster'] if kw.get('inherited') else 'skinCluster'


def setup(monkeypatch):
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import dependency
    monkeypatch.setattr(dependency,'graph_signature',lambda *a:'fingerprint')
    paths = {key: '|grp|cgi_proxy_originals|' + key for key in ('a', 'b')}
    paths['final'] = '|grp|final'
    monkeypatch.setattr(finalize.safety, 'resolve', lambda c, uid: paths[uid])
    monkeypatch.setattr(finalize.safety, 'managed', lambda *a, **kw: None)
    monkeypatch.setattr(finalize.outside, 'script_sources', lambda c: [])
    monkeypatch.setattr(finalize.outside, 'name_users', lambda *a: [])
    monkeypatch.setattr(finalize.deletion_scope, 'inspect', lambda c, n, *a:
                        {'external_consumers': ['wrap1'] if n.endswith('|b') else []})
    build = {'output_path': '/managed/candidate.ma', 'retained_sources':
             [{'uuid': k, 'path': paths[k], 'parent':'|grp'} for k in ('a', 'b')],
             'outputs': [{'result_uuid': 'final'}], 'kept': [], 'protected': []}
    return build


def test_live_original_is_binding_input_not_deleted(monkeypatch):
    result = finalize.inspect(Cmds(), setup(monkeypatch))
    assert [r['uuid'] for r in result['delete']] == ['a']
    assert [r['uuid'] for r in result['unresolved_dependencies']] == ['b']


def test_numbered_promotion_backup_still_requires_recorded_parent_and_children(monkeypatch):
    build=setup(monkeypatch)
    for row in build['retained_sources']:row['path']=row['path'].replace('cgi_proxy_originals','cgi_proxy_originals1')
    paths={r['uuid']:r['path'] for r in build['retained_sources']}|{'final':'|grp|final'}
    monkeypatch.setattr(finalize.safety,'resolve',lambda c,u:paths[u])
    class Numbered(Cmds):
        def listRelatives(self,*args,**kw):
            return [v.replace('cgi_proxy_originals','cgi_proxy_originals1') for v in super().listRelatives(*args,**kw)]
    assert [r['uuid'] for r in finalize.inspect(Numbered(),build)['delete']]==['a']
    build['retained_sources'][0]['parent']='|anotherGroup'
    with pytest.raises(ValueError,match='recorded backup container'):
        finalize.inspect(Numbered(),build)


def test_unrecorded_backup_child_refuses_whole_cleanup(monkeypatch):
    build = setup(monkeypatch); build['retained_sources'].pop()
    with pytest.raises(ValueError, match='Unrecorded children'):
        finalize.inspect(Cmds(), build)


def test_candidate_identity_mismatch_refuses(monkeypatch):
    build = setup(monkeypatch); build['output_path'] = '/managed/other.ma'
    with pytest.raises(ValueError, match='actual recorded candidate'):
        finalize.inspect(Cmds(), build)


def test_source_history_cannot_cascade_into_live_proxy_driver():
    class Host:
        def ls(self, node, **kw): return [node]
        def nodeType(self, node, **kw):
            return ['node'] if kw.get('inherited') else 'combinationShape' if node == 'combo' else 'blendShape'
        def listConnections(self, node, **kw): return ['proxyExpression']
    assert finalize._history_consumers(Host(), 'source', ['sourceShape'], ['combo']) == ['combo -> proxyExpression']


def test_history_consumer_identity_accepts_partial_path_but_not_distinct_node():
    class Host:
        def ls(self, node, **kw):
            aliases = {'|grp|backup|mesh': 'mesh-id', 'backup|mesh': 'mesh-id',
                       '|other|mesh': 'other-id', 'shape': 'shape-id', 'skin': 'skin-id'}
            return [aliases[node]]
        def nodeType(self, node, **kw):
            return ['geometryFilter'] if kw.get('inherited') else 'skinCluster' if node == 'skin' else 'transform'
        def listConnections(self, node, **kw): return ['backup|mesh', '|other|mesh']
    assert finalize._history_consumers(Host(), '|grp|backup|mesh', ['shape'], ['skin']) == ['skin -> |other|mesh']


@pytest.mark.parametrize('plug,expected', [('message', []), ('translateX', ['savedInfo'])])
def test_transform_editor_message_is_ignored_only_for_message(monkeypatch, plug, expected):
    class Host(Cmds):
        def nodeType(self, node, **kw):
            return 'nodeGraphEditorInfo' if node == 'savedInfo' else super().nodeType(node, **kw)
        def listConnections(self, node, **kw):
            if node == '|grp|cgi_proxy_originals|a':
                return [node + '.' + plug, 'savedInfo.info'] if kw.get('connections') else ['savedInfo']
            return []
    build = setup(monkeypatch)
    # Avoid exercising unrelated deformers here; this probes the transform edge.
    result = finalize.inspect(Host(), build)
    unresolved = next((r['dependencies'] for r in result['unresolved_dependencies'] if r['uuid'] == 'a'), [])
    assert [r['path'][-1] for r in unresolved] == expected


def test_verify_rechecks_current_binding_input_reasons(monkeypatch):
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import verify_delivery
    build = {'binding_inputs': [{'uuid': 'live'}, {'uuid': 'stale'}],
             'outputs': [{'result_uuid': 'out'}], 'kept': [], 'protected': []}
    monkeypatch.setattr(finalize.safety, 'resolve', lambda c, node: node)
    monkeypatch.setattr(finalize, 'delivered_nodes', lambda c, paths: {'skin'})
    monkeypatch.setattr(finalize.outside, 'script_sources', lambda c: [])
    monkeypatch.setattr(finalize, 'source_dependencies',
                        lambda c, path, native, scripts: [{'status':'effective'}] if path == 'live' else [])
    assert verify_delivery.binding_input_problems(None, build, finalize.safety, finalize, finalize.outside) == [
        'Retained binding input has no effective consumer: stale']


def test_semantic_dependency_resolution_requires_exact_current_path(monkeypatch):
    class Host(Cmds):
        def nodeType(self,node,**kw):
            if node == 'unknown':return [] if kw.get('inherited') else 'network'
            return super().nodeType(node,**kw)
        def listConnections(self,node,**kw):
            if node=='|grp|cgi_proxy_originals|a':return ['unknown']
            return super().listConnections(node,**kw)
    host=Host();build=setup(monkeypatch)
    preview=finalize.inspect(host,build)
    row=preview['unresolved_dependencies'][0]
    assert row['uuid']=='a' and row['dependencies'][0]['path_uuids']==['unknown']
    decision={'source_uuid':'a','path_uuids':['unknown'],'graph_signature':'fingerprint','decision':'discard','evidence':'The helper has no output or script use.'}
    result=finalize.inspect(host,build,[decision])
    assert 'a' in [r['uuid'] for r in result['delete']]
    assert not any(row['uuid']=='a' for row in result['unresolved_dependencies'])
    decision['decision']='retain'; decision['evidence']='The terminal is an external rig attachment.'
    result=finalize.inspect(host,build,[decision])
    assert next(r for r in result['binding_inputs'] if r['uuid']=='a')['semantic_resolutions']==[decision]
    decision['path_uuids']=['other']
    with pytest.raises(ValueError,match='does not match'):
        finalize.inspect(host,build,[decision])


def test_reopen_semantic_retention_requires_same_dependency_path(monkeypatch):
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import verify_delivery
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import dependency
    monkeypatch.setattr(dependency,'graph_signature',lambda *a:'fingerprint')
    decision={'source_uuid':'live','path_uuids':['first','last'],'graph_signature':'fingerprint','decision':'retain','evidence':'Required external attachment.'}
    build={'binding_inputs':[{'uuid':'live','semantic_resolutions':[decision]}],
           'outputs':[{'result_uuid':'out'}], 'kept':[], 'protected':[]}
    monkeypatch.setattr(finalize.safety,'resolve',lambda c,n:n)
    monkeypatch.setattr(finalize.safety,'identity',lambda c,n:n)
    monkeypatch.setattr(finalize,'delivered_nodes',lambda c,p:set())
    monkeypatch.setattr(finalize.outside,'script_sources',lambda c:[])
    paths=['first','last']
    monkeypatch.setattr(finalize,'source_dependencies',lambda *args:[{'status':'unresolved','path':paths}])
    assert not verify_delivery.binding_input_problems(None,build,finalize.safety,finalize,finalize.outside)
    paths[:]=['first','different']
    assert verify_delivery.binding_input_problems(None,build,finalize.safety,finalize,finalize.outside)==[
        'Retained binding input has unresolved consumers: live']


def test_unconnected_math_utility_does_not_justify_retention(monkeypatch):
    class Host(Cmds):
        def nodeType(self, node, **kw):
            return 'multiplyDivide' if node == 'unused' else super().nodeType(node, **kw)
        def listConnections(self, node, **kw):
            return ['unused'] if node == '|grp|cgi_proxy_originals|a' else []
    result = finalize.inspect(Host(), setup(monkeypatch))
    assert 'a' in [row['uuid'] for row in result['delete']]


def test_shared_combo_in_both_histories_keeps_original_as_binding_input(monkeypatch):
    class Host(Cmds):
        def listHistory(self, name, **kw):
            return ['combo', 'proxySkin'] if name == '|grp|final' else ['combo', 'skin']
        def nodeType(self, node, **kw):
            if node == 'combo':
                return ['node', 'combinationShape'] if kw.get('inherited') else 'combinationShape'
            return super().nodeType(node, **kw)
        def listConnections(self, node, **kw):
            # A cycle through the source BS can put the proxy in source history;
            # sharing the live combo is enough to forbid deletion of its owner.
            return []
    result = finalize.inspect(Host(), setup(monkeypatch))
    assert result['delete'] == []
    assert {r['uuid'] for r in result['binding_inputs']} == {'a', 'b'}
    assert any('delivered_history' in reason for reason in result['binding_inputs'][0]['consumers'])


def test_driven_display_values_can_change_but_connections_cannot():
    from cgi_pipeline.capabilities.maya.asset.proxy_rig.verify_delivery import display_matches, target_driver_matches
    old = {'value': 2, 'inputs': ['vis.displayType']}
    assert display_matches({'value': 0, 'inputs': ['vis.displayType']}, old)
    assert not display_matches({'value': 2, 'inputs': []}, old)
    assert not display_matches({'value': 2, 'inputs': ['wrong.out']}, old)
    assert not display_matches({'value': 0, 'inputs': []}, {'value': 2, 'inputs': []})
    assert target_driver_matches({'driver': [], 'alias': 'smile', 'value': 1e-16}, {'driver': [], 'alias': 'smile', 'value': 0.})
    assert not target_driver_matches({'driver': [], 'alias': 'smile', 'value': 0.}, {'driver': ['combo.out'], 'alias': 'smile', 'value': 0.})


def test_connection_guard_preserves_pairs_and_uses_uuid_across_reparent(monkeypatch):
    class Host:
        parent = 'old'
        swapped = False
        def listHistory(self, *a, **k): return ['bs']
        def nodeType(self, n, **k): return ['geometryFilter'] if k else 'blendShape'
        def listConnections(self, *a, **k):
            sources = ['a', 'b'][:: -1 if self.swapped else 1]
            return ['bs.weight[0]', self.parent+'|'+sources[0]+'.out', 'bs.weight[1]', self.parent+'|'+sources[1]+'.out']
    monkeypatch.setattr(finalize.safety, 'identity', lambda c, n: n.rsplit('|', 1)[-1]+'ID')
    host = Host(); baseline = finalize._connections(host, ['output'])
    host.parent = 'new'
    assert finalize._connections(host, ['output']) == baseline
    host.swapped = True
    assert finalize._connections(host, ['output']) != baseline

def test_source_uv_snapshot_resolves_moved_shapes_by_uuid(monkeypatch):
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import finalize
    marker=object()
    monkeypatch.setattr(finalize.safety,'resolve',lambda cmds,uid: {'shape-id':'|retained|sourceShape'}[uid])
    def uv_data(cmds,path):
        assert cmds is marker and path=='|retained|sourceShape'
        return ['map1']
    monkeypatch.setattr(finalize.safety,'uv_sets_with_data',uv_data)
    assert finalize.source_uv_snapshot(marker,[{'uuid':'source-id','shape_uuid':'shape-id','shape':'|old|sourceShape'}])=={'source-id':['map1']}
def test_replacement_removes_only_declared_shared_geometry_slots():
    from cgi_pipeline.capabilities.maya.asset.proxy_rig.finalize import replacement_connection_problems
    before = {'ffd': [('ffd.input[3].inputGeometry', 'old.output'),
                      ('ffd.originalGeometry[3]', 'old.orig'),
                      ('ffd.envelope', 'ctrl.output'),
                      ('ffd.input[4].inputGeometry', 'other.output')]}
    after = {'ffd': [('ffd.envelope', 'ctrl.output'), ('ffd.input[4].inputGeometry', 'other.output')]}
    assert not replacement_connection_problems(before, after, [{'uuid': 'ffd', 'source_index': 3}])
    assert replacement_connection_problems(before, after, [])
    assert replacement_connection_problems(before, {'ffd': [('ffd.envelope', 'ctrl.output')]},
                                           [{'uuid': 'ffd', 'source_index': 3}])
    assert replacement_connection_problems(before, {'ffd': after['ffd'] + [('ffd.envelope', 'new.output')]},
                                           [{'uuid': 'ffd', 'source_index': 3}])


def test_shared_history_removes_only_proven_edges(monkeypatch):
    monkeypatch.setattr(finalize.safety, 'identity', lambda cmds, node: node)
    covered, shared, outputs = {'soft', 'old_bs'}, {'soft'}, {'out'}
    check = lambda reason: finalize._covered_replacement_reason(None, reason, covered, shared, outputs)
    assert check({'reason': 'soft:delivered_history_dependency'})
    assert check({'reason': 'unproven_plug_dependency', 'source_reason': 'soft -> out'})
    assert not check({'reason': 'unproven_plug_dependency', 'source_reason': 'soft -> other'})
    assert not check({'reason': 'unproven_plug_dependency', 'source_reason': 'old_bs -> out'})
    assert not check({'reason': 'unclassified_terminal:transform', 'source_reason': 'visData'})


def test_replacement_allows_only_recorded_weight_transfer():
    from cgi_pipeline.capabilities.maya.asset.proxy_rig.finalize import replacement_connection_problems
    before = {'old': [('old.weight', 'driver.output')], 'combo': [('combo.input', 'old.weight')]}
    after = {'combo': [('combo.input', 'new.weight')]}
    plan = {'old_bs_uuid': 'old', 'rewires': [{'old_id': 'old.weight', 'new_id': 'new.weight',
                                               'destination_id': 'combo.input'}]}
    assert not replacement_connection_problems(before, after, [], [plan])
    assert replacement_connection_problems(before, {'combo': [('combo.input', 'wrong.weight')]}, [], [plan])
