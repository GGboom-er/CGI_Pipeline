"""Behavioral tests for class ownership, exact influence mapping and rollback."""
from copy import deepcopy

import numpy as np
import pytest
import yaml

from cgi_pipeline.capabilities.maya.rig.skin.tools import SkinClusterTools
from cgi_pipeline.capabilities.maya.rig.skin import core
from cgi_pipeline.contracts import ApiContext, validate_spec
from pathlib import Path


class MemoryCmds:
    def __init__(self):
        self.names = ['|Root_M', '|arm']
        self.weights = np.array([[1., 0.], [.25, .75], [.5, .5]])
        self.blend = np.array([0., .4, 1.])
        self.locks = set()
        self.cluster = 'bodySC'
        self.chunks, self.history = [], []
        self.corrupt_add = False

    def ls(self, node, **kwargs):
        nodes = ['|Root_M', '|arm', '|twist', '|extra', self.cluster, '|body', '|body|shape']
        if node == 'skin-id':
            return [self.cluster]
        return [n for n in nodes if node == n or node == n.rsplit('|', 1)[-1]]

    def nodeType(self, node):
        return 'skinCluster' if node == self.cluster else 'joint'

    def objExists(self, name):
        return name.endswith('.liw') or bool(self.ls(name.lstrip(':')))

    def getAttr(self, plug, **kwargs):
        return plug[:-4] in self.locks if plug.endswith('.liw') else False

    def listRelatives(self, shape, **kwargs):
        return ['|body']

    def rename(self, node, requested):
        assert node == self.cluster
        self.cluster = requested.lstrip(":")
        return self.cluster

    def snapshot(self):
        return deepcopy((self.names, self.weights, self.blend, self.locks, self.cluster))

    def undoInfo(self, **kwargs):
        if kwargs.get('query'):
            if kwargs.get('state'): return True
            if kwargs.get('undoQueueEmpty'): return not self.history
            if kwargs.get('undoName'): return self.history[-1][0] if self.history else ''
        if kwargs.get('openChunk'):
            self.chunks.append((kwargs['chunkName'], self.snapshot()))
        if kwargs.get('closeChunk'):
            item = self.chunks.pop()
            if not self.chunks:
                self.history.append(item)

    def undo(self):
        _, state = self.history.pop()
        self.names, self.weights, self.blend, self.locks, self.cluster = state

    def skinCluster(self, cluster, **kwargs):
        assert cluster == self.cluster
        if 'addInfluence' in kwargs:
            assert kwargs['weight'] == 0
            # Deliberately reorder physical columns when adding an influence.
            self.names.insert(0, kwargs['addInfluence'])
            self.weights = np.column_stack((np.zeros(len(self.weights)), self.weights))
            if self.corrupt_add:
                self.weights[0] = [.1, .9, 0.]
        elif 'removeInfluence' in kwargs:
            i = self.names.index(kwargs['removeInfluence'])
            self.names.pop(i)
            self.weights = np.delete(self.weights, i, axis=1)
        else:
            raise AssertionError(kwargs)


class MemorySkin(SkinClusterTools):
    def __init__(self, cmds):
        self.cmds, self.shape, self.uuid = cmds, '|body|shape', 'skin-id'
        self.refresh()

    def refresh(self):
        self.cluster = self.cmds.cluster
        self.influences = list(self.cmds.names)
        self.influence_uuids = ['id:' + n for n in self.influences]
        self.vertex_count = len(self.cmds.weights)
        return self

    def read(self, vertices):
        self.refresh()
        return self.cmds.weights[vertices].copy(), self.cmds.blend[vertices].copy()

    def write(self, vertices, before, after, old_blend, blend):
        for i, name in enumerate(self.influences):
            if name in self.cmds.locks and np.any(before[:, i] != after[:, i]):
                raise ValueError('locked influence')
        self.cmds.weights[vertices] = after
        self.cmds.blend[vertices] = blend


def test_root_initialization_preserves_influences_and_blend_and_is_undoable():
    cmds = MemoryCmds(); skin = MemorySkin(cmds); before = cmds.snapshot()
    result = skin.initialize_weights('Root_M')
    assert result['count'] == 3
    np.testing.assert_array_equal(cmds.weights, [[1, 0]] * 3)
    assert cmds.names == before[0]
    np.testing.assert_array_equal(cmds.blend, before[2])
    cmds.undo()
    np.testing.assert_array_equal(cmds.weights, before[1])


def test_zero_add_handles_reordered_physical_columns_without_changing_weights():
    cmds = MemoryCmds(); skin = MemorySkin(cmds); before = cmds.weights.copy()
    skin.add_influences(['twist'])
    assert cmds.names[0] == '|twist'
    np.testing.assert_array_equal(cmds.weights[:, 0], 0)
    np.testing.assert_array_equal(cmds.weights[:, 1:], before)


def test_remove_requires_explicit_weight_destination_then_transfers_exactly():
    cmds = MemoryCmds(); skin = MemorySkin(cmds)
    with pytest.raises(ValueError, match='transfer_to'):
        skin.remove_influences(['arm'])
    assert not cmds.history
    skin.remove_influences(['arm'], transfer_to='Root_M')
    assert cmds.names == ['|Root_M']
    np.testing.assert_array_equal(cmds.weights, np.ones((3, 1)))


def test_replace_merges_weights_and_refreshes_membership():
    cmds = MemoryCmds(); skin = MemorySkin(cmds); before = cmds.weights.copy()
    skin.replace_influence('arm', 'twist')
    assert set(cmds.names) == {'|twist', '|Root_M'}
    np.testing.assert_array_equal(cmds.weights[:, cmds.names.index('|twist')], before[:, 1])
    np.testing.assert_array_equal(cmds.weights[:, cmds.names.index('|Root_M')], before[:, 0])


def test_replace_existing_target_merges_and_undo_restores_both_columns():
    cmds = MemoryCmds(); skin = MemorySkin(cmds); before = cmds.snapshot()
    skin.replace_influence('arm', 'Root_M')
    assert cmds.names == ['|Root_M']
    np.testing.assert_array_equal(cmds.weights, np.ones((3, 1)))
    cmds.undo(); skin.refresh()
    assert cmds.names == before[0]
    np.testing.assert_array_equal(cmds.weights, before[1])


def test_replacement_failure_rolls_back_new_influence_too():
    cmds = MemoryCmds(); cmds.locks.add('|arm'); skin = MemorySkin(cmds)
    before = cmds.snapshot()
    with pytest.raises(ValueError, match='locked'):
        skin.replace_influence('arm', 'twist')
    assert cmds.names == before[0]
    np.testing.assert_array_equal(cmds.weights, before[1])


def test_partial_initialization_preserves_unselected_rows():
    cmds = MemoryCmds(); before = cmds.weights.copy()
    MemorySkin(cmds).initialize_weights('Root_M', [1])
    np.testing.assert_array_equal(cmds.weights[1], [1., 0.])
    np.testing.assert_array_equal(cmds.weights[[0, 2]], before[[0, 2]])


def test_zero_weight_influence_can_be_removed_without_destination():
    cmds = MemoryCmds(); skin = MemorySkin(cmds); before = cmds.weights.copy()
    skin.add_influences(['twist'])
    skin.remove_influences(['twist'])
    assert cmds.names == ['|Root_M', '|arm']
    np.testing.assert_array_equal(cmds.weights, before)


def test_invalid_edit_and_native_redistribution_roll_back():
    cmds = MemoryCmds(); skin = MemorySkin(cmds); before = cmds.snapshot()
    cmds.corrupt_add = True
    with pytest.raises(RuntimeError, match='unrequested'):
        skin.add_influences(['twist'])
    assert cmds.names == before[0]
    np.testing.assert_array_equal(cmds.weights, before[1])


def test_locked_weights_cannot_be_overwritten():
    cmds = MemoryCmds(); cmds.locks.add('|arm'); skin = MemorySkin(cmds)
    before = cmds.weights.copy()
    with pytest.raises(ValueError, match='locked'):
        skin.initialize_weights('Root_M')
    np.testing.assert_array_equal(cmds.weights, before)


@pytest.mark.parametrize('rows', [[[.5, .4]] * 3, [[-1., 2.]] * 3, [[np.nan, 0.]] * 3])
def test_invalid_complete_rows_rejected_before_write(rows):
    cmds = MemoryCmds(); before = cmds.weights.copy()
    with pytest.raises(ValueError):
        MemorySkin(cmds).set_weights([0, 1, 2], rows)
    np.testing.assert_array_equal(cmds.weights, before)
    assert not cmds.history


def test_names_preserve_namespace_and_collision_does_not_mutate():
    assert SkinClusterTools.default_name('|asset|charA:body') == 'charA:bodySC'
    cmds = MemoryCmds(); skin = MemorySkin(cmds)
    with pytest.raises(ValueError, match='already exists'):
        skin.rename('arm')
    assert cmds.cluster == 'bodySC'
    assert skin.rename('bodyFinalSC') == 'bodyFinalSC'
    cmds.undo(); skin.refresh(); assert skin.cluster == 'bodySC'


def test_registered_adapters_use_class_and_return_receipts(monkeypatch):
    cmds = MemoryCmds()
    monkeypatch.setattr(SkinClusterTools, 'from_mesh', classmethod(lambda cls, c, *args: MemorySkin(c)))
    context = ApiContext.from_mapping({'cmds_module': cmds}, 'maya')
    queried = core.influences({'action': 'query', 'mesh': '|body'}, context)
    assert queried['status'] == 'SUCCESS' and queried['output']['count'] == 2
    initialized = core.initialize_weights({'root': 'Root_M', 'mesh': '|body'}, context)
    assert initialized['status'] == 'SUCCESS' and initialized['output']['count'] == 3


@pytest.mark.parametrize('name', ['influences', 'initialize_weights', 'rename'])
def test_new_contracts_are_valid_and_resolve_real_handlers(name):
    root = Path(__file__).resolve().parents[1]
    path = root / 'src/cgi_pipeline/capabilities/maya/rig/skin' / name / 'capability.yaml'
    spec = validate_spec(yaml.safe_load(path.read_text(encoding='utf8')), str(path))
    assert spec['handler'].startswith('cgi_pipeline.capabilities.maya.rig.skin.core:')


def test_unsorted_native_weights_and_blend_keep_the_same_vertex_identity(monkeypatch):
    from types import SimpleNamespace

    from cgi_pipeline.capabilities.maya.rig.maya_clean_skinweights import undoable_weights
    from cgi_pipeline.capabilities.maya.rig.skin import weights

    cmds = MemoryCmds()
    skin = MemorySkin(cmds)
    # Read and write through the real adapter with Maya's ascending component order.
    skin.component = lambda vertices: sorted(vertices)
    skin.path = "|body|shape"
    skin.fn = SimpleNamespace(
        getWeights=lambda path, vertices: (cmds.weights[vertices].ravel(), len(cmds.names)),
        getBlendWeights=lambda path, vertices: cmds.blend[vertices],
    )
    skin.read = SkinClusterTools.read.__get__(skin)
    skin.write = SkinClusterTools.write.__get__(skin)
    monkeypatch.setattr(weights, "resolve", lambda params, context: (cmds, skin))

    sampled = weights.read({"vertices": [2, 0, 1], "data_format": "arrays"}, None)
    assert sampled["vertex_indices"] == [2, 0, 1]
    np.testing.assert_array_equal(sampled["weights"], cmds.weights[[2, 0, 1]])
    np.testing.assert_array_equal(sampled["blend_weights"], cmds.blend[[2, 0, 1]])
    rows = weights.read({"vertices": [2, 0, 1]}, None)["rows"]
    assert rows[1] == {"vertex": 0, "weights": {"|Root_M": 1.}}
    source_weights = cmds.weights.copy()
    source_blend = cmds.blend.copy()

    def native_write(records):
        record, = records
        ids = sorted(record["vertex_indices"])
        np.testing.assert_array_equal(record["before"].reshape(2, 2), source_weights[ids])
        np.testing.assert_array_equal(record["before_blend"], source_blend[ids])
        cmds.weights[ids] = record["after"].reshape(2, 2)
        cmds.blend[ids] = record["after_blend"]

    monkeypatch.setattr(undoable_weights, "write_weights", native_write)
    proof = skin.set_weights([2, 0], [[.4, .6], [.7, .3]], blend_weights=[.8, .2])
    assert proof == {"max_weight_error": 0., "max_blend_error": 0.}
    np.testing.assert_array_equal(cmds.weights, [[.7, .3], [.25, .75], [.4, .6]])
    np.testing.assert_array_equal(cmds.blend, [.2, .4, .8])
