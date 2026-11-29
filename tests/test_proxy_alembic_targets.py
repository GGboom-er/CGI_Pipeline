import pytest

from cgi_pipeline.capabilities.maya.asset.proxy_rig import scene_prep


pytestmark = pytest.mark.skipif(
    not hasattr(scene_prep, 'alembic_targets'),
    reason='Pending old Proxy Rig contract: dedicated Alembic target cleanup source is missing.',
)


class Scene:
    def __init__(self, cached=True):
        self.groups={0:[2,7]}
        self.cached=cached
        self.removed=[]
        self.deleted=[]
        self.shared_cache=False

    def listHistory(self, node, **kwargs):
        return {'output':['skin','expression'], 'cachedMesh':['cache'] if self.cached else [],
                'normalMesh':['targetSkin']}.get(node,[])

    def nodeType(self, node):
        return {'expression':'blendShape','cache':'AlembicNode','skin':'skinCluster',
                'targetSkin':'skinCluster','cachedMesh':'mesh','normalMesh':'mesh','cachedTransform':'transform'}[node]

    def objectType(self, node, **kwargs):
        return node in ('expression', 'skin', 'targetSkin')

    def attributeQuery(self, attr, node, **kwargs):
        return False

    def listRelatives(self, node, **kwargs):
        if node == 'cachedMesh' and kwargs.get('parent'):return ['cachedTransform']
        if node == 'cachedTransform' and kwargs.get('shapes'):return ['cachedMesh']
        return []

    def getAttr(self, plug, **kwargs):
        if plug=='expression.inputTarget':return [0]
        if plug.endswith('inputTargetGroup'):return self.groups[0]
        if plug.endswith('inputTargetItem'):return [5500,6000]
        raise AssertionError(plug)

    def aliasAttr(self, plug, **kwargs):
        if kwargs.get('q'):return ['wind','weight[2]','smile','weight[7]']
        self.removed.append(('alias',plug))

    def listConnections(self, plug, **kwargs):
        geometry = {'output.inMesh': 'expression.outputGeometry[0]',
                    'cachedMesh.inMesh': 'cache.outPolyMesh'}
        if plug in geometry:
            return [geometry[plug]] if plug != 'cachedMesh.inMesh' or self.cached else []
        if plug in ('expression.input[0].inputGeometry', 'normalMesh.inMesh'):
            return []
        if plug=='cache' and kwargs.get('destination'):return ['otherMesh'] if self.shared_cache else []
        return [('cachedMesh' if 'Group[2]' in plug else 'normalMesh')+'.outMesh']

    def objExists(self, plug):return True

    def removeMultiInstance(self, plug, **kwargs):
        self.removed.append(('plug',plug))
        if 'inputTargetGroup[' in plug:self.groups[0].remove(2)

    def delete(self, nodes):self.deleted.extend(nodes)


def test_cache_channel_removed_without_losing_normal_expression(monkeypatch):
    scene=Scene()
    monkeypatch.setattr(scene_prep,'_node',lambda cmds,n:n)
    rows=scene_prep.alembic_targets(scene,['output'])
    assert len(rows)==1 and rows[0]['index']==2 and rows[0]['alias']=='wind'
    assert rows[0]['target_models']==['cachedTransform']
    monkeypatch.setattr(scene_prep,'disposable',lambda cmds,node:None)
    result=scene_prep.remove_alembic_targets(scene,rows)
    assert scene.groups[0]==[7] and scene.deleted==['cachedTransform','cache']
    assert result['deleted_target_models']==['cachedTransform']
    assert result['deleted_empty_blendshapes']==[]
    assert all('weight[7]' not in plug for _,plug in scene.removed)


def test_static_or_skinned_target_without_abc_is_untouched(monkeypatch):
    scene=Scene(cached=False)
    monkeypatch.setattr(scene_prep,'_node',lambda cmds,n:n)
    assert scene_prep.alembic_targets(scene,['output'])==[]
    assert scene_prep.remove_alembic_targets(scene,[])['ignored_channels']==[]
    assert scene.removed==scene.deleted==[]


def test_only_empty_blendshape_is_deleted(monkeypatch):
    scene=Scene();scene.groups[0]=[2]
    monkeypatch.setattr(scene_prep,'_node',lambda cmds,n:n)
    monkeypatch.setattr(scene_prep,'disposable',lambda cmds,node:None)
    result=scene_prep.remove_alembic_targets(scene,scene_prep.alembic_targets(scene,['output']))
    assert result['deleted_empty_blendshapes']==['expression']
    assert scene.deleted==['cachedTransform','cache','expression']


def test_shared_alembic_is_not_deleted(monkeypatch):
    scene=Scene();scene.shared_cache=True
    monkeypatch.setattr(scene_prep,'_node',lambda cmds,n:n)
    monkeypatch.setattr(scene_prep,'disposable',lambda cmds,node:None)
    with pytest.raises(ValueError,match='remaining consumers'):
        scene_prep.remove_alembic_targets(scene,scene_prep.alembic_targets(scene,['output']))
    assert 'cache' not in scene.deleted


def test_mixed_targets_on_same_channel_are_not_deleted(monkeypatch):
    scene=Scene()
    original=scene.listConnections
    def connections(plug, **kwargs):
        if 'Group[2]' in plug and '[6000]' in plug:return ['normalMesh.outMesh']
        return original(plug,**kwargs)
    scene.listConnections=connections
    monkeypatch.setattr(scene_prep,'_node',lambda cmds,n:n)
    with pytest.raises(ValueError,match='non-Alembic target'):
        scene_prep.alembic_targets(scene,['output'])
    assert not scene.removed and not scene.deleted


def test_alembic_model_with_unrelated_visible_shape_is_refused(monkeypatch):
    scene=Scene()
    original=scene.listRelatives
    scene.listRelatives=lambda node,**kw: ['cachedMesh','unrelatedShape'] if node=='cachedTransform' and kw.get('shapes') else original(node,**kw)
    original_type=scene.nodeType
    scene.nodeType=lambda node: 'mesh' if node=='unrelatedShape' else original_type(node)
    original_attr=scene.getAttr
    scene.getAttr=lambda plug,**kw: False if plug=='unrelatedShape.intermediateObject' else original_attr(plug,**kw)
    monkeypatch.setattr(scene_prep,'_node',lambda cmds,n:n)
    with pytest.raises(ValueError,match='unrelated shape'):
        scene_prep.alembic_targets(scene,['output'])
    assert not scene.deleted and not scene.removed
