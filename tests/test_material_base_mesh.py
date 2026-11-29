"""Per-face materials must describe the same base mesh as the Alembic export."""
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from cgi_pipeline.capabilities.blender.asset.blender_extract_materials import (
    blender_extract_materials as material_module,
)


class Polygons(list):
    def foreach_get(self, name, target):
        assert name == "material_index"
        target[:] = self


def forbidden_evaluation(*args, **kwargs):
    raise AssertionError("Materials must use the original mesh, without modifier evaluation")


def base_object(monkeypatch, modifier_enabled=True):
    materials = [
        SimpleNamespace(name="object_override", as_pointer=lambda: 1),
        SimpleNamespace(name="second_material", as_pointer=lambda: 2),
    ]
    mesh = SimpleNamespace(polygons=Polygons([0, 1, 0]), materials=["data_slot_only"])
    obj = SimpleNamespace(
        type="MESH", name="hair", parent=SimpleNamespace(name="cache", parent=None),
        data=mesh, material_slots=[SimpleNamespace(material=mat) for mat in materials],
        modifiers=[SimpleNamespace(show_viewport=modifier_enabled, show_render=modifier_enabled)],
        evaluated_get=forbidden_evaluation,
    )
    monkeypatch.setitem(sys.modules, "bpy", SimpleNamespace(
        context=SimpleNamespace(evaluated_depsgraph_get=forbidden_evaluation)))
    monkeypatch.setattr(material_module, "_extract_material_color", lambda mat: {
        "type": "solid", "value": [1.0, 0.0, 0.0] if mat is materials[0] else [0.0, 1.0, 0.0]})
    monkeypatch.setattr(material_module, "_extract_material_alpha", lambda mat: {
        "type": "value", "value": 1.0})
    return obj


@pytest.mark.parametrize("modifier_enabled", [True, False])
def test_face_assignments_use_base_mesh_and_object_material_slots(monkeypatch, modifier_enabled):
    obj = base_object(monkeypatch, modifier_enabled)
    result = material_module.extract_materials([obj])
    assignments = {
        entry["source"]["materials"][0]: entry["faces_by_mesh"]["cache|hair"]
        for entry in result["materials"].values()
    }
    assert assignments == {"object_override": [0, 2], "second_material": [1]}
    assert obj.modifiers[0].show_viewport is modifier_enabled
    assert obj.modifiers[0].show_render is modifier_enabled
    assert result["no_material_meshes"] == []


def test_udim_face_ownership_uses_uvs_from_the_same_base_mesh(monkeypatch):
    obj = base_object(monkeypatch)
    monkeypatch.setattr(material_module, "_extract_material_color", lambda mat: {
        "type": "texture", "path": "color.<UDIM>.png", "is_udim": True,
        "udim_tiles": [1001, 1002]})
    seen = []

    def base_tiles(mesh):
        assert mesh is obj.data
        seen.append(mesh)
        return np.array([1001, 1002, 1002], dtype=np.int32)

    monkeypatch.setattr(material_module, "_mesh_udim_tiles", base_tiles)
    monkeypatch.setattr(material_module, "_output_color", lambda info, tile, missing: {
        "type": "texture", "path": f"color.{tile}.png"})
    result = material_module.extract_materials([obj])
    assignments = {
        entry["source"]["tile"]: sorted(entry["faces_by_mesh"]["cache|hair"])
        for entry in result["materials"].values()
    }
    assert assignments == {1001: [0], 1002: [1, 2]}
    assert seen == [obj.data]


def test_empty_base_mesh_is_not_replaced_with_modifier_generated_faces(monkeypatch):
    obj = base_object(monkeypatch)
    obj.data.polygons = Polygons()
    result = material_module.extract_materials([obj])
    assert result["materials"] == {}
    assert result["empty_meshes"] == ["cache|hair"]


def test_empty_object_material_slot_preserves_base_face_ownership(monkeypatch):
    obj = base_object(monkeypatch)
    obj.material_slots[1].material = None
    result = material_module.extract_materials([obj])
    assert result["no_material_meshes"] == [{
        "mesh": "cache|hair", "face_count": 1, "slot_count": 2, "reason": "empty_slot"}]
    faces = [index for entry in result["materials"].values()
             for index in entry["faces_by_mesh"]["cache|hair"]]
    assert sorted(faces) == [0, 1, 2]
