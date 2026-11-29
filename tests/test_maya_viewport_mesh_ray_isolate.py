from types import SimpleNamespace

import pytest

from cgi_pipeline.capabilities.maya import scene_observation_ray as ray
from cgi_pipeline.capabilities.maya import scene_observation_view as view
from test_maya_scene_observation import PanelCmds, install_om


def test_ray_uses_isolate_without_loosening_polygon_grounding_or_custom_filters():
    cmds = PanelCmds()
    cmds.flags.update(viewSelected=True, isFiltered=True)
    cmds.isolateSelect = lambda *args, **kwargs: True
    assert view.display_state(cmds, "panel", isolate_mesh=True)["viewSelected"]
    with pytest.raises(ValueError, match="Isolate select"):
        view.display_state(cmds, "panel")
    cmds.flags["objectFilter"] = "customFilter"
    with pytest.raises(ValueError, match="objectFilter"):
        view.display_state(cmds, "panel", isolate_mesh=True)


def isolated_scene(monkeypatch, members):
    def get_component(i):
        path, elements = members[i]
        dag = SimpleNamespace(fullPathName=lambda: path)
        component = SimpleNamespace(isNull=lambda: elements is None,
                                    hasFn=lambda kind: True, isComplete=False,
                                    getElements=lambda: elements)
        return dag, component

    selection = SimpleNamespace(add=lambda _: None, getDependNode=lambda _: None)
    maya_set = SimpleNamespace(length=lambda: len(members), getComponent=get_component)
    install_om(monkeypatch, MSelectionList=lambda: selection,
               MFnSet=lambda _: SimpleNamespace(getMembers=lambda flatten: maya_set),
               MFn=SimpleNamespace(kMeshPolygonComponent=1), MFnSingleIndexedComponent=lambda comp: comp)
    return SimpleNamespace(isolateSelect=lambda panel, **flags: True if flags.get("state") else "visibleSet")


def test_named_mesh_ancestor_and_distinct_instances(monkeypatch):
    cmds = isolated_scene(monkeypatch, [("|group|body", None)])
    assert ray._isolated_faces(cmds, "panel", "|group|body|shape") == ("visibleSet", None)
    for path in ("|group|bodyB|shape", "|other|body|shape"):
        with pytest.raises(ValueError, match="no polygon surfaces"):
            ray._isolated_faces(cmds, "panel", path)


def test_exact_instance_polygon_membership(monkeypatch):
    cmds = isolated_scene(monkeypatch, [("|body|shape", [3,5]), ("|body|shape", [5,7]),
                                       ("|other|shape", [1,2])])
    assert ray._isolated_faces(cmds, "panel", "|body|shape") == ("visibleSet", {3,5,7})
