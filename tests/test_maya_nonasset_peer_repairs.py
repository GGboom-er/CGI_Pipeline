"""Regression coverage for source-confirmed peer API defects; no native pass claim."""
from copy import deepcopy
import importlib
import sys
import types

import numpy as np
import pytest

from test_maya_rigging_contracts import _maya_modules


def test_reference_mapping_does_not_require_an_asset_label():
    from cgi_pipeline.capabilities.maya.rig.reference import engine
    from cgi_pipeline.capabilities.maya.rig.reference.update.handler import _resolver_from_target_map
    from test_maya_reference_api import FakeCmds
    cmds = FakeCmds({"rigRN": {"path": "C:/old.ma", "namespace": ":rig", "loaded": True}})
    resolver = _resolver_from_target_map([{"old_path": "C:/old.ma", "new_path": "C:/new.ma"}])
    rows = engine.build_update_plan(resolver, cmds)
    assert rows[0]["status"] == "UPDATE"
    result = engine.apply_updates(resolver, cmds)
    assert result[0]["status"] == "UPDATED"
    assert cmds.references["rigRN"]["path"] == "C:/new.ma"


def test_display_rgb_child_values_and_drivers_are_inherited():
    from cgi_pipeline.capabilities.maya.display_inheritance import display_state, apply_state

    class Display:
        def __init__(self):
            attrs = {"overrideRGBColors": True, "overrideColorR": 1., "overrideColorG": 0., "overrideColorB": .25}
            self.values = {"|source."+k:v for k,v in attrs.items()}
            self.values.update({"|target."+k:0 for k in attrs})
            self.inputs = {"|source.overrideColorG": ["|driver.output"]}
        def objExists(self, plug): return plug in self.values
        def getAttr(self, plug, **kw): return False if kw.get("lock") else self.values[plug]
        def listConnections(self, plug, **kw): return self.inputs.get(plug, [])
        def setAttr(self, plug, value): self.values[plug] = value
        def connectAttr(self, source, target):
            self.inputs[target] = [source]
            self.values[target] = self.values["|source."+target.split(".")[1]]

    cmds = Display()
    state = display_state(cmds, "|source")
    assert set(state) == {"overrideRGBColors", "overrideColorR", "overrideColorG", "overrideColorB"}
    apply_state(cmds, state, "|target")
    assert display_state(cmds, "|target") == state


class ShapeCmds:
    def __init__(self):
        self.nodes = {"|grp": "transform", "|grp|body": "transform",
                      "|grp|body|oldVisible": "mesh", "|grp|body|oldOrig": "mesh",
                      "|grp|body|otherOrig": "mesh", "|other": "transform",
                      "|other|bodyShape": "mesh"}
        self.ids = {n:"uuid:"+n for n in self.nodes}
        self.renames, self.mutations = [], []
        self.undo_top = "user-operation"
    def ls(self, value=None, **kw):
        if value is None:
            return [n for n,t in self.nodes.items() if t==kw.get("type")]
        if kw.get("uuid"):
            return [self.ids[value]] if value in self.ids else []
        if kw.get("dag"):
            return [n for n,t in self.nodes.items() if n.startswith(value+"|") and t==kw.get("type")]
        return [value] if value in self.nodes else []
    def objExists(self, node): return node in self.nodes
    def objectType(self, node, **kw): return self.nodes[node]=="transform"
    def nodeType(self, node): return self.nodes[node]
    def listRelatives(self, node, **kw):
        if kw.get("parent"): return [node.rsplit("|",1)[0]]
        return []
    def referenceQuery(self, *a, **kw): return False
    def getAttr(self, plug, **kw): return not plug.startswith("|grp|body|oldVisible.")
    def lockNode(self, *a, **kw): return [False]
    def undoInfo(self, **kw):
        if kw.get("state"): return True
        if kw.get("undoName"): return self.undo_top
        if kw.get("openChunk"):
            self.backup = deepcopy((self.nodes,self.ids))
            self.chunk = kw["chunkName"]
        if kw.get("closeChunk") and self.renames: self.undo_top = self.chunk
    def undo(self):
        self.nodes,self.ids = self.backup
    def rename(self, node, name):
        target = node.rsplit("|",1)[0]+"|"+name
        self.renames.append((node,target))
        self.nodes[target] = self.nodes.pop(node)
        self.ids[target] = self.ids.pop(node)
        return name
    def file(self, **kw):
        self.mutations.append(("file",kw))
        raise AssertionError("Shape naming must not open or rename the scene")
    def delete(self, *a, **kw): raise AssertionError("Naming must not delete geometry")
    def connectAttr(self, *a, **kw): raise AssertionError("Naming must not change connections")
    def disconnectAttr(self, *a, **kw): raise AssertionError("Naming must not change connections")


def shape_module(monkeypatch, cmds):
    monkeypatch.setitem(sys.modules,"maya",_maya_modules(cmds)["maya"])
    monkeypatch.setitem(sys.modules,"maya.cmds",cmds)
    module = importlib.import_module("cgi_pipeline.capabilities.maya.rig.maya_fix_shape_names.maya_fix_shape_names")
    monkeypatch.setattr(module,"cmds",cmds)
    collector = types.ModuleType("cgi_pipeline.hosts.maya.asset_info_collector")
    collector.get_shape_orig = lambda *_: "|grp|body|oldOrig"
    monkeypatch.setitem(sys.modules,collector.__name__,collector)
    return module


def test_shape_scope_typo_fails_without_opening_or_renaming_scene(monkeypatch):
    cmds = ShapeCmds(); module = shape_module(monkeypatch,cmds)
    result = module.execute({"parameters":{"target_group":"|typo"},"source_path":"C:/source.ma"})
    assert result["status"] == "ERROR"
    assert not cmds.renames and not cmds.mutations


def test_shape_names_preserve_geometry_connections_and_outside_nodes(monkeypatch):
    cmds = ShapeCmds(); module = shape_module(monkeypatch,cmds)
    result = module.execute({"parameters":{"target_group":"|grp"}})
    assert result["status"] == "SUCCESS",result
    assert result["output"]["renamed_count"] == 2
    assert result["output"]["deleted_dead_shape_count"] == 0
    assert "|grp|body|otherOrig" in cmds.nodes and "|other|bodyShape" in cmds.nodes
    assert len(cmds.nodes) == 7
    assert {after for _,after in cmds.renames} == {"|grp|body|bodyShape","|grp|body|bodyShapeOrig"}


def test_shape_destination_conflict_rejects_whole_batch(monkeypatch):
    cmds = ShapeCmds();cmds.nodes["|grp|body|bodyShape"]="mesh";cmds.ids["|grp|body|bodyShape"]="occupied"
    module=shape_module(monkeypatch,cmds)
    result=module.execute({"parameters":{"target_group":"|grp"}})
    assert result["status"] == "ERROR" and "occupied" in result["error"]
    assert not cmds.renames


def test_orig_validation_cannot_turn_an_empty_cache_into_success(monkeypatch):
    class Cmds:
        def file(self,**kw):return ""
        def objExists(self,node):return node=="|Group|Geometry|cache"
        def ls(self,*a,**kw):return []
        def listRelatives(self,*a,**kw):return []
    cmds=Cmds()
    for key,value in _maya_modules(cmds).items():monkeypatch.setitem(sys.modules,key,value)
    module=importlib.import_module("cgi_pipeline.capabilities.maya.rig.maya_check_asset_hierarchy.maya_check_asset_hierarchy")
    monkeypatch.setattr(module,"cmds",cmds)
    monkeypatch.setattr(module,"_required_root_from_config",lambda *_:("|Group|Geometry|cache",[]))
    result=module.execute({"parameters":{"check_orig_meshes":True}})
    assert result["status"] == "AUDIT_FAILED"
    assert result["output"]["passed"] is False


def test_skin_inheritance_writer_preserves_native_column_order_and_blend(monkeypatch):
    from cgi_pipeline.capabilities.maya.rig.maya_deformation_inherit_skin import scene_ops
    from cgi_pipeline.capabilities.maya.rig.skin import native
    observed={}
    class Skin:
        def __init__(self,*a):
            self.vertex_count=2;self.influences=["|jointB","|jointA"]
            self.weights=np.array([[.5,.5],[.25,.75]])
            self.blend=np.array([.2,.9])
        def read(self,vertices):return self.weights.copy(),self.blend.copy()
        def write(self,vertices,before,after,before_blend,after_blend):
            observed.update(vertices=vertices,before=before.copy(),after=after.copy(),blend=after_blend.copy())
            self.weights=after.copy();self.blend=after_blend.copy()
    monkeypatch.setattr(native,"Skin",Skin)
    for key,value in _maya_modules(object()).items():
        monkeypatch.setitem(sys.modules,key,value)
    scene_ops.set_skin_weights("skin","|body|shape",[.8,.2,.1,.9])
    assert observed["vertices"] == [0,1]
    np.testing.assert_array_equal(observed["after"],[[.8,.2],[.1,.9]])
    np.testing.assert_array_equal(observed["blend"],[.2,.9])


def test_proxy_mapping_reorders_physical_columns_and_cleans_on_error(monkeypatch):
    from cgi_pipeline.capabilities.maya.rig.maya_deformation_inherit_skin import scene_ops
    class Cmds:
        def __init__(self):self.deleted=[]
        def duplicate(self,*a,**kw):return ["proxy"]
        def listRelatives(self,node,**kw):return [] if kw.get("parent") else ["proxyShape"]
        def delete(self,node,**kw):self.deleted.append((node,kw))
        def skinCluster(self,*a,**kw):return ["proxySkin"]
        def objExists(self,node):return True
    cmds=Cmds();captured=[]
    monkeypatch.setattr(scene_ops,"skin_weights",lambda skin,shape:(["srcA","srcB"],[.2,.8],1) if skin=="sourceSkin" else (["localB","localA"],[0,0],1))
    monkeypatch.setattr(scene_ops,"long_path",lambda c,n:n)
    monkeypatch.setattr(scene_ops,"set_skin_weights",lambda skin,shape,values:captured.append(values))
    scene_ops.make_proxy(cmds,{"skin":"sourceSkin","shape":"sourceShape","transform":"source"},["localA","localB"],"prefix")
    assert captured == [[.8,.2]]
    monkeypatch.setattr(scene_ops,"set_skin_weights",lambda *a:(_ for _ in ()).throw(RuntimeError("write failed")))
    with pytest.raises(RuntimeError,match="write failed"):
        scene_ops.make_proxy(cmds,{"skin":"sourceSkin","shape":"sourceShape","transform":"source"},["localA","localB"],"prefix")
    assert cmds.deleted[-1] == ("proxy",{})
    with pytest.raises(ValueError,match="every source column"):
        scene_ops.make_proxy(cmds,{"skin":"sourceSkin","shape":"sourceShape","transform":"source"},["localA","localA"],"prefix")


def test_inheritance_rollback_verifies_semantic_influence_alignment(monkeypatch):
    from cgi_pipeline.capabilities.maya.rig.maya_deformation_inherit_skin import scene_ops
    old={"shape":{"shape":"shape","skin":"skin","uuid":"skinId","influences":["a","b"],
                  "influence_uuids":["idA","idB"],"weights":np.array([[.2,.8]]),"blend":np.array([.5])}}
    now=deepcopy(old);now["shape"]["influence_uuids"]=["idB","idA"];now["shape"]["weights"]=np.array([[.8,.2]])
    monkeypatch.setattr(scene_ops,"target_state",lambda *_:now)
    scene_ops.verify_target_state(object(),old)
    now["shape"]["weights"]=np.array([[.7,.3]])
    with pytest.raises(RuntimeError,match="complete target weight"):
        scene_ops.verify_target_state(object(),old)


def test_inheritance_undo_disabled_rejects_before_referencing(monkeypatch):
    from cgi_pipeline.capabilities.maya.rig.maya_deformation_inherit_skin import core
    from cgi_pipeline.contracts import ApiContext
    class Cmds:
        def undoInfo(self,**kw):return False
        def file(self,**kw):raise AssertionError("Must reject before opening any reference")
    context=ApiContext.from_mapping({"cmds_module":Cmds()},"maya")
    with pytest.raises(ValueError,match="Native undo"):
        core.inherit_skin({},context)
