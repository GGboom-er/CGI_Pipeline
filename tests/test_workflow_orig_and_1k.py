"""Original-geometry diagnosis and directory-only 1k selection."""
import importlib
import json

import pytest

from cgi_pipeline.core.material_semantics import prefer_1k_textures
from cgi_pipeline.capabilities.pipeline.pipeline.package_textures.package_textures import execute


def test_1k_selection_checks_each_directory_once_without_filename_checks():
    paths = ('X:/tex/texMaster/color.<UDIM>.png', 'X:/tex/texMaster/missing.png')
    materials = {'m': {'color': {'type': 'texture', 'path': paths[0]},
                       'alpha': {'type': 'texture', 'path': paths[1]}}}
    checked = []
    changes = prefer_1k_textures(materials, is_dir=lambda path: checked.append(path) or True)
    assert checked == ['X:/tex/texMaster_1k']
    assert changes == {p: p.replace('/texMaster/', '/texMaster_1k/') for p in paths}
    assert materials['m']['alpha']['path'].endswith('texMaster_1k/missing.png')


def test_absent_1k_and_already_packaged_paths_are_unchanged():
    paths = ('X:/tex/texMaster/color.png', 'Y:/output/sourceimages/color.png')
    materials = {'m': {'color': {'type': 'texture', 'path': paths[0]},
                       'alpha': {'type': 'texture', 'path': paths[1]}}}
    assert prefer_1k_textures(materials, is_dir=lambda _: False) == {}
    assert tuple(materials['m'][c]['path'] for c in ('color', 'alpha')) == paths


def test_package_copies_1k_bytes_and_assignment_json_uses_output_directory(tmp_path):
    master, small = tmp_path / 'texMaster', tmp_path / 'texMaster_1k'
    master.mkdir()
    small.mkdir()
    (master / 'color.png').write_bytes(b'original')
    (small / 'color.png').write_bytes(b'1k image')
    source = tmp_path / 'materials.json'
    source.write_text(json.dumps({'schema_version': 3, 'materials': {
        'm': {'color': {'type': 'texture', 'path': str(master / 'color.png')},
              'alpha': {'type': 'value', 'value': 1}}}}), encoding='utf-8')
    original_json = source.read_bytes()
    output = tmp_path / 'packed.json'
    result = execute({'run_dir': str(tmp_path), 'parameters': {
        'materials_path': str(source), 'output_path': str(output),
        'texture_dir': str(tmp_path / 'sourceimages')}})
    assert result['status'] == 'SUCCESS', result
    assert (tmp_path / 'sourceimages/color.png').read_bytes() == b'1k image'
    assert json.loads(output.read_text())['materials']['m']['color']['path'] == (
        tmp_path / 'sourceimages/color.png').as_posix()
    assert source.read_bytes() == original_json


@pytest.mark.parametrize('small_file_exists',[True,False])
def test_assignment_selects_1k_before_validating_texture_files(tmp_path,monkeypatch,small_file_exists):
    import sys
    from test_maya_rigging_contracts import _maya_modules
    small=tmp_path/'texMaster_1k';small.mkdir()
    selected=small/'color.png'
    if small_file_exists:selected.write_bytes(b'1k')
    source=tmp_path/'texMaster'/'color.png'
    raw={'schema_version':3,'materials':{'m':{
        'color':{'type':'texture','path':str(source)},
        'faces_by_mesh':{'cache|mesh':[0]}}}}
    with monkeypatch.context() as context:
        for name,module in _maya_modules(object()).items():context.setitem(sys.modules,name,module)
        module=importlib.import_module('cgi_pipeline.capabilities.maya.asset.maya_apply_materials.maya_apply_materials')
        if small_file_exists:
            result=module._flatten_material_contract(raw)
            assert result['m']['color']['path']==selected.as_posix()
        else:
            with pytest.raises(ValueError,match='texMaster_1k'):
                module._flatten_material_contract(raw)


class OrigCommands:
    def __init__(self):
        self.shapes = {'|cache|good': ['|cache|good|display', '|cache|good|input'],
                       '|cache|none': ['|cache|none|display'],
                       '|cache|two': ['|cache|two|a', '|cache|two|b']}
        self.calls = []

    def listRelatives(self, node, **kwargs):
        return list(self.shapes) if kwargs.get('allDescendents') else self.shapes.get(node, [])

    def deformableShape(self, shape, **kwargs):
        assert kwargs == {'originalGeometry': True}
        self.calls.append(shape)
        return {'|cache|good|display': ['|cache|good|input.outMesh'],
                '|cache|two|a': ['|cache|two|orig1.outMesh'],
                '|cache|two|b': ['|cache|two|orig2.outMesh']}.get(shape, [])

    def ls(self, node, **kwargs):
        return [node]

    def getAttr(self, plug):
        raise AssertionError('orig identity must not use intermediateObject')


def test_orig_diagnosis_uses_native_geometry_and_reports_missing_and_multiple(monkeypatch):
    import sys
    from test_maya_rigging_contracts import _maya_modules
    cmds = OrigCommands()
    with monkeypatch.context() as context:
        for name, module in _maya_modules(cmds).items():
            context.setitem(sys.modules, name, module)
        from cgi_pipeline.capabilities.maya.rig.maya_check_asset_hierarchy.orig_meshes import inspect_orig_meshes
        rows = inspect_orig_meshes(cmds, '|cache')
    assert [r['orig_count'] for r in rows] == [1, 0, 2]
    assert [r['passed'] for r in rows] == [True, False, False]
    assert rows[0]['orig_meshes'] == ['|cache|good|input']
    assert len(cmds.calls) == 5


def test_hierarchy_orig_failure_is_success_receipt_with_reported_issues(monkeypatch):
    from test_maya_rigging_contracts import _maya_modules
    import sys
    cmds = OrigCommands()
    cmds.file = lambda **_: 'scene.ma'
    cmds.objExists = lambda _: True
    with monkeypatch.context() as context:
        for name, module in _maya_modules(cmds).items():
            context.setitem(sys.modules, name, module)
        mod = importlib.import_module(
            'cgi_pipeline.capabilities.maya.rig.maya_check_asset_hierarchy.maya_check_asset_hierarchy')
        monkeypatch.setattr(mod, 'cmds', cmds)
        monkeypatch.setattr(mod, '_required_root_from_config', lambda *_: ('|cache', []))
        monkeypatch.setattr(mod, '_valid_meshes_under', lambda _: ['|cache|good|display'])
        monkeypatch.setattr(mod, '_extra_top_nodes', lambda: [])
        monkeypatch.setattr(mod, '_legacy_geo_roots', lambda *_: [])
        monkeypatch.setattr(mod, '_candidate_source_roots', lambda *_: [])
        monkeypatch.setattr(mod, '_expected_rig_root', lambda *_: '|cache')
        result = mod.execute({'parameters': {'check_orig_meshes': True, 'block_on_fail': False}})
    assert result['status'] == 'SUCCESS'
    assert result['output']['passed'] is False
    assert result['output']['invalid_orig_count'] == 2
    assert result['output']['orig_checked_count'] == 3
    assert len(result['output']['orig_models']) == 2
    assert len(result['output']['result']['issues']) == 2
    assert any('orig异常' in str(item) for item in result.get('items', []))
