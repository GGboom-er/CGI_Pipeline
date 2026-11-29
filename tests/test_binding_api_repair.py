"""Regression cases for real binding-sized API requests and whole-request semantics."""
from copy import deepcopy

import numpy as np
import pytest

from cgi_pipeline.capabilities.maya import scene_batch, scene_core, scene_geometry_ops
from cgi_pipeline.capabilities.maya.rig.skin import core, weights
from cgi_pipeline.contracts import ApiContext
from skin_array_stub import ArraySkin
from test_maya_p1_apis import SkinCmds
from test_scene_batch_apis import FakeCmds as AttributeCmds
from test_maya_scene_core_apis import FakeCmds as NodeCmds


def context(cmds):
    return ApiContext.from_mapping({"cmds_module": cmds}, "maya")


def skinned(count):
    host = SkinCmds()
    host.nodes["skin"] = "skinCluster"; host.history = ["skin"]
    host.influences = ["|j1", "|j2"]
    host.weights = {i: [1.0, 0.0] for i in range(count)}
    host.polyEvaluate = lambda *_a, **_k: count
    return host


def test_dense_write_above_old_caps_uses_array_backend(monkeypatch):
    monkeypatch.setattr(weights, "SkinClusterTools", ArraySkin)
    host = skinned(40000)
    host.skinPercent = lambda *_a, **_k: pytest.fail("Production facade must use the array backend")
    values = np.tile([0.25, 0.75], (40000, 1))
    result = core.set_weights({"mesh": "|mesh", "weight_data": {
        "vertex_indices": list(range(40000)), "influences": ["|j1", "|j2"],
        "weights": values.tolist(), "blend_weights": [0.5] * 40000}}, context(host))
    assert result["status"] == "SUCCESS", result
    assert result["output"]["count"] == 40000
    assert host.weights[39999] == [0.25, 0.75]


def test_query_rejects_ambiguous_skin_cluster(monkeypatch):
    monkeypatch.setattr(weights, "SkinClusterTools", ArraySkin)
    host = skinned(2)
    host.nodes["otherSkin"] = "skinCluster"; host.history.append("otherSkin")
    with pytest.raises(ValueError, match="exactly one"):
        weights.read({"mesh": "|mesh"}, context(host))
    actual = weights.read({"mesh": "|mesh", "skin_cluster": "skin", "all_vertices": True}, context(host))
    assert actual["count"] == 2


def test_explicit_weight_queries_never_silently_truncate(monkeypatch):
    monkeypatch.setattr(weights, "SkinClusterTools", ArraySkin)
    with pytest.raises(ValueError, match="no silent truncation"):
        weights.read({"mesh": "|mesh", "vertices": [0, 1], "max_vertices": 1}, context(skinned(2)))


def test_array_components_must_be_unique_in_range(monkeypatch):
    monkeypatch.setattr(weights, "SkinClusterTools", ArraySkin)
    host = skinned(2)
    result = core.set_weights({"mesh": "|mesh", "weight_data": {
        "vertex_indices": [0, 0], "influences": ["|j1", "|j2"],
        "weights": [[1, 0], [1, 0]]}}, context(host))
    assert result["status"] == "ERROR"
    assert host.undo_calls == []


def test_attribute_batch_rolls_back_runtime_write_failure():
    class Host(AttributeCmds):
        def setAttr(self, plug, *values, **kwargs):
            if plug == "|root.ty":
                raise RuntimeError("host refuses second write")
            return super().setAttr(plug, *values, **kwargs)
    host = Host(); before = deepcopy(host.values)
    result = scene_batch.set_attributes_many({"items": [
        {"node": "|root", "attribute": "tx", "value": 8},
        {"node": "|root", "attribute": "ty", "value": 7}]}, context(host))
    assert result["status"] == "ERROR"
    assert host.values == before


def test_node_create_rejects_oversize_before_any_scene_change():
    host = NodeCmds(); before = deepcopy(host.nodes)
    result = scene_core.create_nodes({"items": [
        {"node_type": "transform", "name": "a"}, {"node_type": "transform", "name": "b"}],
        "max_items": 1}, context(host))
    assert result["status"] == "ERROR"
    assert host.nodes == before


def test_typed_matrix_and_vector_values_are_expanded():
    host = AttributeCmds()
    host.values["|root.matrix"] = list(range(16))
    result = scene_batch.set_attributes_many({"items": [
        {"node": "|root", "attribute": "matrix", "type": "matrix", "value": list(range(16))}]}, context(host))
    assert result["status"] == "SUCCESS", result


def test_graph_comparison_refuses_incomplete_evidence():
    from cgi_pipeline.capabilities.pipeline.graph.validate_delta.handler import execute
    result = execute({"before": {"truncated": True}, "after": {}}, context(None))
    assert result["status"] == "ERROR"


def test_exact_surface_input_validation_without_host_mutation():
    data = {"points": [[u, v, 0] for u in range(4) for v in range(4)],
            "degree_u": 3, "degree_v": 3, "cv_count_u": 4, "cv_count_v": 4,
            "knots_u": [0, 0, 0, 1, 1, 1], "knots_v": [0, 0, 0, 1, 1, 1]}
    result = scene_geometry_ops.validate_geometry({"kind": "nurbsSurface", "name": "ribbon", "data": data})
    assert len(result["points"]) == 16
    data["knots_u"] = [0, 1]
    with pytest.raises(ValueError, match="knot"):
        scene_geometry_ops.validate_geometry({"kind": "nurbsSurface", "name": "ribbon", "data": data})


def test_float_attributes_accept_native_float32_rounding():
    host = AttributeCmds()
    original_get, original_set = host.getAttr, host.setAttr
    host.getAttr = lambda plug, **kw: 'float' if kw.get('type') else original_get(plug, **kw)
    host.setAttr = lambda plug, value, **kw: original_set(plug, float(np.float32(value)), **kw)
    result = scene_batch.set_attributes_many({'items': [
        {'node': '|root', 'attribute': 'tx', 'value': 22.095681842453295}]}, context(host))
    assert result['status'] == 'SUCCESS', result


def test_surface_npz_scalar_metadata_and_unsupported_form_are_explicit():
    data = {'points': np.array([[u, v, 0] for u in range(4) for v in range(4)]),
            'degree_u': np.array(3), 'degree_v': np.array(3),
            'cv_count_u': np.array(4), 'cv_count_v': np.array(4),
            'knots_u': [0, 0, 0, 1, 1, 1], 'knots_v': [0, 0, 0, 1, 1, 1]}
    assert scene_geometry_ops.validate_geometry({'kind': 'nurbsSurface', 'name': 'a', 'data': data})['cv_count_u'] == 4
    data['form_u'] = np.array('periodic')
    with pytest.raises(ValueError, match='open NURBS'):
        scene_geometry_ops.validate_geometry({'kind': 'nurbsSurface', 'name': 'a', 'data': data})


def test_combined_trs_keeps_maya_native_flag_order():
    host = NodeCmds(); mutate_calls = []
    original = host.xform
    def xform(node, **kw):
        if not kw.get('query'):
            mutate_calls.append(set(kw) & {'translation', 'rotation', 'scale'})
        return original(node, **kw)
    host.xform = xform
    node = next(iter(host.nodes))
    result = scene_core.set_transforms_many({'space': 'object', 'items': [
        {'node': node, 'translation': [1, 2, 3], 'rotation': [5, 7, 9], 'scale': [1.03, .97, 1.02]}]}, context(host))
    assert result['status'] == 'SUCCESS', result
    assert mutate_calls == [{'translation', 'rotation', 'scale'}]
