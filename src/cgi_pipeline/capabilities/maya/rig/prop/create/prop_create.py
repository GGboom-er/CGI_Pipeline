"""Build the studio's standard Maya prop framework through the Rig API."""
from __future__ import annotations

from cgi_pipeline.capabilities.maya.rig.rig_control_ops import _create_rig_control
from cgi_pipeline.capabilities.maya.rig.rig_ops_common import (
    cmds_from,
    long_path,
    receipt,
    started,
    undo_mutation,
)

_API = "maya.rig.prop.create"
_ROOT = "|Group"
_GEOMETRY = _ROOT + "|Geometry"
_CACHE = _GEOMETRY + "|cache"
_MAIN = _ROOT + "|MainOft|MainExt|Main"
_PROP = _MAIN + "|PropOft|PropExt|Prop"
_JOINT = _PROP + "|PropJnt"
_RESERVED = "MainOft MainExt Main PropOft PropExt Prop PropJnt modelsSelectAbleRV".split()


def _source_cache(cmds):
    if cmds.ls("Group", long=True) != [_ROOT] or cmds.nodeType(_ROOT) != "transform":
        raise ValueError("Expected a unique |Group transform")
    caches = cmds.ls("cache", long=True) or []
    if len(caches) != 1 or caches[0] not in (f"{_ROOT}|cache", _CACHE):
        raise ValueError("Expected one cache under Group or Group|Geometry")
    cache = caches[0]
    if cmds.nodeType(cache) != "transform":
        raise ValueError("cache must be a transform")
    geometry = cmds.ls("Geometry", long=True) or []
    if geometry and (geometry != [_GEOMETRY] or cmds.nodeType(_GEOMETRY) != "transform"):
        raise ValueError("Geometry is already used outside the expected hierarchy")
    for name in _RESERVED:
        if cmds.ls(name, long=True):
            raise ValueError(f"Prop framework name already in use: {name}")
    return cache


def _visible_meshes(cmds, cache):
    return sorted(
        shape[len(cache):]
        for shape in (cmds.listRelatives(cache, allDescendents=True, fullPath=True, type="mesh") or [])
        if not cmds.getAttr(f"{shape}.intermediateObject")
    )


def _controller(cmds, name, parent, color, size, scale=None):
    created = _create_rig_control(cmds, {
        "name": name, "shape": "cube", "parent": parent, "size": size,
        "offset_groups": 2, "color_index": color, "lock_attrs": ["v"],
    })
    ext, oft = created["offset_groups"]
    cmds.rename(ext, name + "Ext")
    cmds.rename(oft, name + "Oft")
    control = long_path(cmds, name)
    if scale:
        cmds.scale(*scale, f"{control}.cv[*]", relative=True, objectSpace=True, pivot=(0, 0, 0))
    return control


def _display_switches(cmds, prop, joint):
    for name in ("deformSysVis", "modelSelectAble"):
        cmds.addAttr(prop, longName=name, attributeType="bool", defaultValue=False)
        cmds.setAttr(f"{prop}.{name}", e=True, keyable=False, channelBox=True)
    reverse = cmds.createNode("reverse", name="modelsSelectAbleRV")
    cmds.setAttr(f"{_GEOMETRY}.overrideDisplayType", 2)
    cmds.connectAttr(f"{prop}.modelSelectAble", f"{reverse}.inputX")
    cmds.connectAttr(f"{reverse}.outputX", f"{_GEOMETRY}.overrideEnabled")
    cmds.connectAttr(f"{prop}.deformSysVis", f"{joint}.visibility")


def create_prop(params: dict, context) -> dict:
    began = started()
    cmds = cmds_from(context)

    def run():
        cache = _source_cache(cmds)
        meshes = _visible_meshes(cmds, cache)
        if not meshes:
            raise ValueError("cache contains no non-intermediate mesh")

        def create():
            if not cmds.objExists(_GEOMETRY):
                cmds.createNode("transform", name="Geometry", parent=_ROOT, skipSelect=True)
            if cache != _CACHE:
                moved, = cmds.parent(cache, _GEOMETRY, absolute=True)
                if long_path(cmds, moved) != _CACHE:
                    raise RuntimeError("Expected original cache directly under Geometry")
            main = _controller(cmds, "Main", _ROOT, 17, 1.0, (3.0, .5, 3.0))
            prop = _controller(cmds, "Prop", main, 13, .8)
            joint = long_path(cmds, cmds.createNode("joint", name="PropJnt", parent=prop, skipSelect=True))
            if (main, prop, joint) != (_MAIN, _PROP, _JOINT):
                raise RuntimeError("Unexpected prop framework hierarchy")
            _display_switches(cmds, prop, joint)
            return {
                "cache": _CACHE,
                "controls": [main, prop],
                "joint": joint,
                "meshes": [_CACHE + item for item in meshes],
                "mesh_count": len(meshes),
            }

        return undo_mutation(cmds, _API, create)

    return receipt(context, _API, began, params, "MAYA_PROP_CREATE_FAILED",
                   "Check source cache, reserved names and native undo in the selected Maya session.", run)
