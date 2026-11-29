import pytest
from cgi_pipeline.capabilities.maya.asset.proxy_rig import scene_prep, target_scope, finalize, outside, safety


pytestmark = pytest.mark.skipif(
    not hasattr(scene_prep, 'inspect_old_proxies'),
    reason='Pending old Proxy Rig contract: dedicated old-shape preparation source is missing.',
)


class Host:
    def ls(self, node, **kwargs):return [node]
    def referenceQuery(self, *args, **kwargs):return False
    def nodeType(self, node, **kwargs):
        if kwargs.get('inherited'):return ['node','dagNode','transform'] if node=='rigHelper' else ['node']
        return 'mesh' if 'Shape' in node else 'transform'
    def listRelatives(self,node,**kwargs):
        if kwargs.get('parent'):return ['|Group|Geometry|cache']
        if kwargs.get('shapes') and node=='|old':return ['|old|aShape','|old|bShape']
        return []
    def listConnections(self,node,**kwargs):
        if node=='|old' and kwargs.get('connections'):
            return ['|old.translateX','rigHelper.translateX']
        return []
    def getAttr(self,plug,**kwargs):return False


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(safety,'resolve',lambda c,x:x)
    monkeypatch.setattr(safety,'identity',lambda c,x:x)
    monkeypatch.setattr(target_scope,'resolve',lambda *a:('|Group|Geometry|cache',[],[]))
    monkeypatch.setattr(finalize,'delivered_nodes',lambda *a:set())
    monkeypatch.setattr(finalize,'source_dependencies',lambda *a:[])
    monkeypatch.setattr(outside,'script_sources',lambda c:[])
    return Host(),{'project':'ysj'}


def test_old_proxy_requires_evidence_for_every_shape(setup):
    host,payload=setup
    first=scene_prep.inspect_old_proxies(host,payload,['|old'],[])
    assert first['unresolved'][0]['reason']=='shape_scope_required'
    assert {row['uuid'] for row in first['unresolved'][0]['shapes']}=={'|old|aShape','|old|bShape'}
    incomplete={'|old':[{'uuid':'|old|aShape','evidence':'Checked shape.'}]}
    with pytest.raises(ValueError,match='cover every current shape'):
        scene_prep.inspect_old_proxies(host,payload,['|old'],[],incomplete)
    complete={'|old':[{'uuid':name,'evidence':'Confirmed old proxy mesh.'} for name in ('|old|aShape','|old|bShape')]}
    assert scene_prep.inspect_old_proxies(host,payload,['|old'],[],complete)['delete'][0]['uuid']=='|old'


def test_direct_connection_to_unowned_rig_node_is_protected(setup):
    host,_=setup
    with pytest.raises(ValueError,match='protected rig consumer'):
        scene_prep._guard_direct_consumers(host,{'|old'})


def test_component_path_protects_only_connected_channel(setup):
    host,_=setup
    host.nodeType=lambda node,**kw: (['node','dagNode','transform'] if node=='rigHelper' else ['node']) if kw.get('inherited') else ('multiplyDivide' if node=='math' else 'transform')
    def connections(node,**kw):
        return {'|old':['|old.translateX','math.input1Z'],
                'math.outputX':['math.outputX','rigHelper.translateX'],
                'math.outputZ':[]}.get(node,[])
    host.listConnections=connections
    scene_prep._guard_direct_consumers(host,{'|old'})
    def connected(node,**kw):
        return {'|old':['|old.translateX','math.input1Z'],
                'math.outputZ':['math.outputZ','rigHelper.translateX']}.get(node,[])
    host.listConnections=connected
    with pytest.raises(ValueError,match='protected rig consumer'):
        scene_prep._guard_direct_consumers(host,{'|old'})


def test_shape_only_requires_evidence_and_keeps_parent_out_of_owned_scope(setup, monkeypatch):
    from cgi_pipeline.capabilities.maya.asset.proxy_rig import dependency
    host,payload=setup
    host.listRelatives=lambda node,**kw: ['|old'] if kw.get('allParents') else []
    host.getAttr=lambda *args,**kw: False
    seen=[]
    monkeypatch.setattr(scene_prep,'_guard_direct_consumers',lambda c,owned: seen.append(owned))
    monkeypatch.setattr(dependency,'graph_signature',lambda *args:'current')
    with pytest.raises(ValueError,match='shape UUIDs and evidence'):
        scene_prep.inspect_old_shapes(host,payload,[{'uuid':'|old|aShape','evidence':''}])
    rows=scene_prep.inspect_old_shapes(host,payload,[{'uuid':'|old|aShape','evidence':'Confirmed unused.'}])
    assert rows[0]['parent_uuid']=='|old'
    assert seen==[{'|old|aShape'}]
    with pytest.raises(ValueError,match='preview graph_signature'):
        scene_prep.inspect_old_shapes(host,payload,[{'uuid':'|old|aShape','evidence':'Checked.'}],require_signature=True)
    with pytest.raises(ValueError,match='does not match'):
        scene_prep.inspect_old_shapes(host,payload,[{'uuid':'|old|aShape','evidence':'Checked.','graph_signature':'old'}],require_signature=True)
    rows=scene_prep.inspect_old_shapes(host,payload,[{'uuid':'|old|aShape','evidence':'Checked.','graph_signature':'current'}],require_signature=True)
    assert rows[0]['graph_signature']=='current'


def test_shape_only_refuses_cache_and_instances(setup):
    host,payload=setup
    host.listRelatives=lambda node,**kw: ['|Group|Geometry|cache'] if kw.get('allParents') else []
    with pytest.raises(ValueError,match='outside configured cache'):
        scene_prep.inspect_old_shapes(host,payload,[{'uuid':'shapeShape','evidence':'Checked.'}])
    host.listRelatives=lambda node,**kw: ['|one','|two'] if kw.get('allParents') else []
    with pytest.raises(ValueError,match='instanced'):
        scene_prep.inspect_old_shapes(host,payload,[{'uuid':'shapeShape','evidence':'Checked.'}])
