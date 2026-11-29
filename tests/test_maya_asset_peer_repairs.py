"""Populated and failure-path checks; substitutes do not claim native Maya success."""
import importlib
import json
import shlex
import sys
import types

import pytest


@pytest.fixture
def load(monkeypatch):
    previously_loaded = set(sys.modules)
    maya = types.ModuleType('maya')
    maya.cmds = types.ModuleType('maya.cmds')
    maya.api = types.ModuleType('maya.api')
    maya.api.OpenMaya = types.ModuleType('maya.api.OpenMaya')
    maya.OpenMaya = types.ModuleType('maya.OpenMaya')
    maya.mel = types.ModuleType('maya.mel')
    for name, value in [('maya', maya), ('maya.cmds', maya.cmds), ('maya.api', maya.api),
                        ('maya.api.OpenMaya', maya.api.OpenMaya),
                        ('maya.OpenMaya', maya.OpenMaya), ('maya.mel', maya.mel)]:
        monkeypatch.setitem(sys.modules, name, value)

    def get(name, commands):
        module = importlib.import_module(f'cgi_pipeline.capabilities.maya.asset.{name}.{name}')
        monkeypatch.setattr(module, 'cmds', commands)
        return module
    yield get
    # Existing test modules also install Maya substitutes; do not leave our first
    # import's substitute cached for a later independently installed host surface.
    added = set(sys.modules) - previously_loaded
    for name in sorted(added, key=lambda value: value.count('.'), reverse=True):
        if name.startswith('cgi_pipeline.capabilities.maya.asset.'):
            value = sys.modules.pop(name)
            parent, _, child = name.rpartition('.')
            if getattr(sys.modules.get(parent), child, None) is value:
                delattr(sys.modules[parent], child)


class PlugCommands:
    def __init__(self, failure=None):
        self.locked, self.value, self.failure = True, 1, failure
    def objExists(self, _): return True
    def getAttr(self, _, **kw):
        if kw.get('lock'): return self.locked
        if self.failure == 'readback' and self.value == 2: raise RuntimeError('readback failed')
        return self.value
    def setAttr(self, _, *values, **kw):
        if 'lock' in kw:
            if kw['lock'] and self.failure == 'relock': raise RuntimeError('relock failed')
            self.locked = kw['lock']
        elif self.failure == 'write': raise RuntimeError('bad typed value')
        else: self.value = values[0]


@pytest.mark.parametrize('failure', [None, 'write', 'readback'])
def test_locked_plug_restores_original_lock_on_write_and_readback_errors(load, failure):
    cmds = PlugCommands(failure)
    result = load('maya_set_attribute', cmds).execute({'parameters': {
        'plug': '|mesh.visibility', 'value': 2, 'unlock': True}})
    assert cmds.locked is True
    assert result['status'] == ('SUCCESS' if failure is None else 'ERROR')


def test_relock_failure_cannot_report_success(load):
    result = load('maya_set_attribute', PlugCommands('relock')).execute({'parameters': {
        'plug': '|mesh.visibility', 'value': 2, 'unlock': True}})
    assert result['status'] == 'ERROR' and 'lock restoration failed' in result['error']


class SelectionCommands:
    def __init__(self, count): self.count, self.selected = count, []
    def ls(self, *_, **kw):
        return list(self.selected) if kw.get('selection') else [f'|mesh{i}' for i in range(self.count)]
    def select(self, values=None, **kw): self.selected = [] if kw.get('clear') else list(values)


@pytest.mark.parametrize(('count', 'truncated'), [(0, False), (200, False), (201, True), (5000, True)])
def test_legacy_selection_budget_measures_expanded_unique_matches(load, count, truncated):
    cmds = SelectionCommands(count)
    result = load('maya_select_objects', cmds).execute({'parameters': {'objects': ['*', '*'], 'max_items': 200}})
    if count == 0:
        assert result['status'] == 'ERROR'
    else:
        assert result['status'] == 'SUCCESS'
        assert len(result['output']['resolved']) == min(count, 200)
        assert result['output']['truncated'] is truncated


class MissingGroup:
    def __init__(self, matches=None): self.matches, self.reads = matches or [], []
    def ls(self, node=None, **kw):
        self.reads.append((node, kw))
        if node == 'wanted': return self.matches
        raise AssertionError('must not search another group or entire scene')


@pytest.mark.parametrize('api,key', [('maya_apply_materials', 'target_group'), ('maya_conform_normals', 'geo_group'),
                                  ('check_uvsets', 'cache_group'), ('simplify_uvsets', 'cache_group')])
@pytest.mark.parametrize('matches', [[], ['|a|wanted', '|b|wanted']])
def test_explicit_missing_or_ambiguous_group_never_falls_back_to_another_asset(load, api, key, matches):
    cmds = MissingGroup(matches)
    result = load(api, cmds).execute({'parameters': {key: 'wanted'}})
    assert result['status'] == 'ERROR'
    assert len(cmds.reads) == 1


class UVCommands:
    def __init__(self, fail=False): self.current, self.fail = 'map1', fail
    def polyUVSet(self, _shape, **kw):
        if kw.get('q'): return [self.current]
        self.current = kw['uvSet']
    def polyEvaluate(self, *_a, **_kw):
        if self.fail: raise RuntimeError('UV query failed')
        return 8


@pytest.mark.parametrize('fail', [False, True])
def test_uv_query_restores_current_set_even_when_evaluation_fails(load, fail):
    cmds = UVCommands(fail)
    module = load('check_uvsets', cmds)
    if fail:
        with pytest.raises(RuntimeError, match='UV query failed'): module._has_uv_data('|meshShape', 'detailUV')
    else:
        assert module._has_uv_data('|meshShape', 'detailUV') is True
    assert cmds.current == 'map1'


class UVScene(UVCommands):
    def ls(self, *_a, **_kw): return ['|cache']
    def objExists(self, _): return True
    def listRelatives(self, node, **kw):
        if kw.get('allDescendents'): return ['|cache|mesh|shape']
        if kw.get('parent'): return ['|cache|mesh']
        return ['|cache|mesh|shape']
    def getAttr(self, *_a, **_kw): return False
    def polyUVSet(self, shape, **kw):
        return ['map1', 'detailUV'] if kw.get('allUVSets') else super().polyUVSet(shape, **kw)


def test_uv_inspection_query_failure_is_partial_not_empty_uv_data(load):
    cmds = UVScene(True)
    result = load('check_uvsets', cmds).execute({'parameters': {'cache_group': '|cache'}})
    assert result['status'] == 'PARTIAL'
    assert len(result['output']['result']['query_errors']) == 2
    assert cmds.current == 'map1'


class SimplifyScene:
    def ls(self, *_a, **_kw): return ['|cache']
    def objExists(self, _): return True
    def undoInfo(self, **_kw): pass
    def referenceQuery(self, *_a, **_kw): return False
    def lockNode(self, *_a, **_kw): return [False]
    def polyUVSet(self, *_a, **_kw): return ['map1', 'other']


@pytest.mark.parametrize('failure', ['write', 'reference'])
def test_uv_simplification_reports_failure_and_never_writes_after_unknown_reference_state(load, monkeypatch, failure):
    cmds = SimplifyScene()
    module = load('simplify_uvsets', cmds)
    monkeypatch.setattr(module, '_get_cache_meshes', lambda _: ['|cache|mesh'])
    monkeypatch.setattr(module, '_get_target_shape', lambda _: '|cache|mesh|shape')
    writes = []
    def fail_write(*_):
        writes.append('attempt')
        raise RuntimeError('injection failed')
    monkeypatch.setattr(module, '_process_one_mesh', fail_write)
    if failure == 'reference':
        def fail_reference(*_a, **_kw): raise RuntimeError('reference query failed')
        monkeypatch.setattr(cmds, 'referenceQuery', fail_reference)
    result = module.execute({'parameters': {'cache_group': '|cache'}})
    assert result['status'] == 'PARTIAL'
    assert result['output']['result']['errors'][0]['mesh'] == '|cache|mesh'
    assert writes == ([] if failure == 'reference' else ['attempt'])


class ImportCommands:
    def __init__(self, failure=None):
        self.failure, self.queries, self.frozen, self.scaled, self.new_count = failure, 0, [], [], 0
    def file(self, *_a, **kw):
        if kw.get('new'): self.new_count += 1
        return ''
    def loadPlugin(self, *_a, **_kw):
        if self.failure == 'plugin': raise RuntimeError('plugin unavailable')
    def undoInfo(self, **_): pass
    def ls(self, node=None, **kw):
        if kw.get('assemblies'):
            self.queries += 1
            return None if self.queries == 1 else ['|rootB', '|rootA']
        return [node + '|shape'] if kw.get('type') == 'mesh' else [node]
    def getAttr(self, p): return 1 if '.s' in p else 0
    def setAttr(self, plug, value): self.scaled.append((plug, value))
    def makeIdentity(self, root, **_):
        if root == '|rootB' and self.failure == 'scale': raise RuntimeError('freeze failed')
        self.frozen.append(root)


@pytest.mark.parametrize('factor', [0, 1, 100])
def test_abc_import_processes_all_roots_and_counts_all_meshes(load, tmp_path, factor):
    path = tmp_path / 'fixture.abc'; path.write_bytes(b'fixture')
    cmds = ImportCommands()
    result = load('maya_import_abc', cmds).execute({'parameters': {'abc_path': str(path), 'scale_factor': factor}})
    assert result['status'] == 'SUCCESS'
    assert result['summary']['output_count'] == 2
    assert cmds.frozen == (['|rootA', '|rootB'] if factor == 100 else [])
    assert len(cmds.scaled) == (6 if factor == 100 else 0)


@pytest.mark.parametrize('failure', ['plugin', 'scale'])
def test_import_plugin_failure_preserves_scene_and_scale_failure_is_explicit_partial(load, tmp_path, failure):
    path = tmp_path / 'fixture.abc'; path.write_bytes(b'fixture')
    cmds = ImportCommands(failure)
    result = load('maya_import_abc', cmds).execute({'parameters': {'abc_path': str(path)}})
    assert result['status'] == ('ERROR' if failure == 'plugin' else 'PARTIAL')
    if failure == 'plugin': assert cmds.new_count == 0
    else: assert result['output']['result']['scaled_roots'] == ['|rootA']


def test_abc_export_quotes_spaced_unicode_path_and_root(load, tmp_path, monkeypatch):
    path = tmp_path / 'review outputs 空格' / 'asset.abc'; path.parent.mkdir()
    class ExportCommands:
        def file(self, **_): return 'source.ma'
        def loadPlugin(self, *_a, **_kw): pass
        def AbcExport(self, **kw):
            tokens = shlex.split(kw['j'])
            assert tokens[tokens.index('-file') + 1] == path.as_posix()
            assert tokens[tokens.index('-root') + 1] == '|character|geo'
            path.write_bytes(b'new archive')
    module = load('maya_export_abc', ExportCommands())
    monkeypatch.setattr(module, 'is_protected_path', lambda _: False)
    result = module.execute({'parameters': {'abc_path': str(path), 'root_nodes': '|character|geo'}})
    assert result['status'] == 'SUCCESS'


def test_assignment_creation_failure_reports_retained_partial_changes(load, tmp_path, monkeypatch):
    class Commands:
        def ls(self, *_a, **_kw): return ['|cache']
        def listRelatives(self, _node, **kw): return ['|cache|mesh'] if kw.get('parent') else ['|cache|mesh|shape']
        def getAttr(self, _): return False
        def undoInfo(self, **_): pass
    module = load('maya_apply_materials', Commands())
    path = tmp_path/'materials.json'; path.write_text('{}')
    monkeypatch.setattr(module, '_flatten_material_contract', lambda _: {'a': {}, 'b': {}})
    monkeypatch.setattr(module, '_validate_assignments', lambda *_: [])
    monkeypatch.setattr(module, '_clear_shading_assignments', lambda _: {'oldSG'})
    monkeypatch.setattr(module, '_delete_empty_shading_groups', lambda _: {'removed_sgs': ['oldSG'], 'removed_nodes': [], 'shared_sgs': []})
    monkeypatch.setattr(module, '_build_mesh_lookup', lambda _: ({}, {}))
    def create(name, *_):
        if name == 'b': raise RuntimeError('native shader creation failed')
        return name, name+'SG'
    monkeypatch.setattr(module, '_create_material_and_sg', create)
    result = module.execute({'parameters': {'materials_path': str(path), 'target_group': '|cache'}})
    assert result['status'] == 'PARTIAL'
    assert result['output']['scene_changes_started'] is True
    assert result['output']['rollback_verified'] is False
    assert 'native shader creation failed' in result['error']


@pytest.mark.parametrize('requested', [['absent'], ['body', 'absent']])
def test_build_mesh_refuses_unmatched_filter_before_any_native_write(load, tmp_path, monkeypatch, requested):
    module = load('maya_build_mesh_from_abc', object())
    reader = importlib.import_module('cgi_pipeline.core.abc_reader')
    monkeypatch.setattr(reader, 'read_abc_as_info', lambda _: {'meshes': {'body': {}}})
    path = tmp_path/'fixture.abc'; path.write_bytes(b'fixture')
    result = module.execute({'parameters': {'abc_path': str(path), 'mesh_filter': requested}})
    assert result['status'] == 'ERROR'
    assert result['output']['result']['missing_meshes'] == ['absent']
    assert result['output']['result']['built_meshes'] == []


def test_failed_rename_save_restores_original_filename_and_dirty_state(load, tmp_path, monkeypatch):
    class Commands:
        def __init__(self): self.scene, self.dirty = str(tmp_path/'source_v003.ma'), True
        def file(self, **kw):
            if kw.get('sceneName'): return self.scene
            if kw.get('query') and kw.get('modified'): return self.dirty
            if 'rename' in kw: self.scene = kw['rename']; self.dirty = False
            if 'modified' in kw and not kw.get('query'): self.dirty = kw['modified']
            if kw.get('save'): raise RuntimeError('save failed')
    cmds = Commands(); original = cmds.scene
    module = load('rename_asset', cmds)
    monkeypatch.setattr(module, 'load_project_config', lambda _: {'stages': {'rig': {'primary_task': 'RigMaster'}}})
    monkeypatch.setattr(module, 'is_protected_path', lambda _: False)
    result = module.execute({'parameters': {'project': 'p', 'category': 'chr', 'asset_name': 'hero', 'stage': 'rig'}})
    assert result['status'] == 'ERROR' and 'save failed' in result['error']
    assert (cmds.scene, cmds.dirty) == (original, True)
    assert result['output']['current_scene'] == original


def test_native_cleanup_removes_output_callback_when_mel_raises(load, monkeypatch):
    module = load('maya_master_cleanup', types.SimpleNamespace(optionVar=lambda **_: None))
    removed = []
    om = types.SimpleNamespace(MCommandMessage=types.SimpleNamespace(addCommandOutputCallback=lambda _: 17),
                               MMessage=types.SimpleNamespace(removeCallback=removed.append))
    def evaluate(command):
        if command == 'cleanUpScene 1': raise RuntimeError('native cleanup failed')
    monkeypatch.setattr(module, 'om', om)
    monkeypatch.setattr(module, 'mel', types.SimpleNamespace(eval=evaluate))
    with pytest.raises(RuntimeError, match='native cleanup failed'): module._capture_native_cleanup()
    assert removed == [17]


def test_scene_identity_recovery_attempts_dirty_state_even_if_filename_restore_fails():
    from cgi_pipeline.core.scene_files import restore_scene_identity
    class Commands:
        def __init__(self): self.dirty = False
        def file(self, **kw):
            if kw.get('sceneName'): return 'failed_target.ma'
            if kw.get('query') and kw.get('modified'): return self.dirty
            if 'rename' in kw: raise RuntimeError('filename blocked')
            if 'modified' in kw: self.dirty = kw['modified']
    cmds = Commands()
    with pytest.raises(RuntimeError, match='filename blocked'):
        restore_scene_identity(cmds, 'original.ma', True)
    assert cmds.dirty is True


@pytest.mark.parametrize('bound', [False, True])
def test_uv_target_uses_shared_validated_orig_identity_and_retains_history_free_mesh(load, monkeypatch, bound):
    visible, original = '|cache|body|bodyShape', '|cache|body|inputShape'
    class Commands:
        def listRelatives(self, _node, **_kw): return [visible, original] if bound else [visible]
        def getAttr(self, plug): return plug.startswith(original + '.')
        def ls(self, node, **_kw): return [node] if node in {visible, original} else []
        def objExists(self, node): return node in {visible, original}
        def deformableShape(self, _node, **_kw): return [original + '.outMesh'] if bound else ['']
        def listConnections(self, *_a, **_kw): return []
    cmds = Commands(); module = load('simplify_uvsets', cmds)
    collector = importlib.import_module('cgi_pipeline.hosts.maya.asset_info_collector')
    monkeypatch.setattr(collector, 'cmds', cmds)
    assert module._get_target_shape('|cache|body') == (original if bound else visible)


@pytest.mark.parametrize('failure', [False, True])
@pytest.mark.parametrize('default', ['map1', 'customDefault'])
def test_uv_only_keeps_complete_different_set_and_preserves_offsets_with_owned_rollback(load, monkeypatch, failure, default):
    from copy import deepcopy
    class Commands:
        def __init__(self):
            self.uv = {'current': 'detail', 'sets': {
                default: {'u': [0., 1.], 'v': [0., 1.], 'counts': [3], 'indices': [0, 0, 1]},
                'detail': {'u': [.125, 1.125], 'v': [-.0625, .9375], 'counts': [3], 'indices': [0, 1, 0]}}}
            self.geometry = {'pnts': [(0.125, -.0625, .25)], 'points': [(1., 2., 3.)], 'connections': ['skin.outputGeometry']}
            self.top = 'previous-user-action'; self.undos = 0
        def undoInfo(self, **kw):
            if kw.get('state'): return True
            if kw.get('undoName'): return self.top
            if kw.get('openChunk'): self.saved = deepcopy(self.uv); self.chunk = kw['chunkName']
            if kw.get('closeChunk'): self.top = self.chunk
        def undo(self): self.uv = self.saved; self.undos += 1
        def polyUVSet(self, _shape, **kw):
            name = kw['uvSet']; sets = self.uv['sets']
            if kw.get('copy'): sets[kw['newUVSet']] = deepcopy(sets[name])
            if kw.get('delete'):
                assert name != default
                if failure: raise RuntimeError('controlled delete failure after copy')
                del sets[name]
            if kw.get('rename'): sets[kw['newUVSet']] = sets.pop(name)
            if kw.get('currentUVSet'): self.uv['current'] = name
    cmds = Commands(); before = deepcopy(cmds.uv); geometry = deepcopy(cmds.geometry)
    module = load('simplify_uvsets', cmds)
    monkeypatch.setattr(module, '_uv_state', lambda _: deepcopy(cmds.uv))
    monkeypatch.setattr(module, '_geometry_state', lambda _: deepcopy(cmds.geometry))
    if failure:
        with pytest.raises(module.UVSetError, match='delete failure') as caught:
            module._process_one_mesh('|cache|body', '|cache|body|shape')
        assert caught.value.rollback_verified and cmds.undos == 1 and cmds.uv == before
    else:
        assert module._process_one_mesh('|cache|body', '|cache|body|shape')['changed'] is True
        assert cmds.uv == {'current': 'map1', 'sets': {'map1': before['sets']['detail']}}
    assert cmds.geometry == geometry
