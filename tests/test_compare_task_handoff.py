import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from cgi_pipeline.capabilities.maya.asset.mark_nonrig_meshes import handler as marker
from cgi_pipeline.capabilities.pipeline.asset.write_compare_result import handler as writer

COMPARE_API = 'maya.asset.maya_compare_asset_in_scene'
SHAPE = '|Group|cache|mesh|meshShape'


def context(tmp_path, api, workspace_id='rig-update'):
    return SimpleNamespace(
        run_dir=str(tmp_path / 'workspace'),
        extras={'workspace_id': workspace_id, '_api_id': api, '_api_version': '1.1.0'},
    )


@pytest.fixture
def comparison(tmp_path, monkeypatch):
    monkeypatch.setattr(writer.cfg, 'PROJECT_ROOT', str(tmp_path))
    ctx = context(tmp_path, 'pipeline.asset.write_compare_result')
    root = tmp_path / 'workspace'
    root.mkdir()
    scene = root / 'original.ma'
    audit = tmp_path / 'audit'
    audit.mkdir()
    paired = [{'actionability': 'IDENTICAL', 'dag_a': '|Group|' + 'a' * 100}] * 1000
    document = {
        'schema_version': 'compare_result.v1', 'inputs': {'input_target': str(scene)},
        'compare': {'paired': paired, 'only_a': [], 'only_b': []},
    }
    output = {'compare_result': document, 'nonrig_meshes': [SHAPE]}
    rows = [
        {'status': 'TASK_RUNNING'},
        {'api_id': COMPARE_API, 'status': 'STEP_SUCCESS', 'detail': json.dumps({'output': output})},
        {'status': 'SUCCESS', 'scope': 'task', 'workspace_id': 'rig-update', 'run_dir': str(root)},
    ]
    (audit / 'api-compare.json').write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    return ctx, root, scene, document


def test_comparison_is_forwarded_without_inlining_large_mesh_data(tmp_path, comparison, monkeypatch):
    ctx, root, scene, document = comparison
    report = root / 'pre_compare.json'
    receipt = writer.execute({'compare_task_id': 'api-compare', 'output_path': str(report)}, ctx)
    assert receipt['output']['metrics']['paired'] == 1000
    assert report.stat().st_size > 65536
    assert json.loads(report.read_text(encoding='utf-8')) == dict(document, nonrig_meshes=[SHAPE])

    added = []
    cmds = SimpleNamespace(
        file=lambda **kwargs: str(scene), ls=lambda path, **kwargs: [path],
        objExists=lambda name: False, createDisplayLayer=lambda **kwargs: None,
        editDisplayLayerMembers=lambda layer, *paths, **kwargs: added.extend(paths),
    )
    monkeypatch.setitem(sys.modules, 'maya', SimpleNamespace(cmds=cmds))
    monkeypatch.setitem(sys.modules, 'maya.cmds', cmds)
    marker_context = context(tmp_path, 'maya.asset.mark_nonrig_meshes')
    assert marker.execute({'compare_result_path': str(report)}, marker_context)['output']['marked'] == 1
    assert added == [SHAPE]
    cmds.file = lambda **kwargs: str(root / 'other.ma')
    with pytest.raises(ValueError, match='different scene'):
        marker.execute({'compare_result_path': str(report)}, marker_context)


def test_comparison_task_cannot_write_outside_or_read_another_workspace(tmp_path, comparison):
    ctx, root, _, document = comparison
    with pytest.raises(ValueError, match='inside the current workspace'):
        writer.execute({'compare_task_id': 'api-compare', 'output_path': str(tmp_path / 'out.json')}, ctx)
    foreign = context(tmp_path, 'pipeline.asset.write_compare_result', workspace_id='other')
    with pytest.raises(ValueError, match='in the current workspace'):
        writer.execute({'compare_task_id': 'api-compare', 'output_path': str(root / 'out.json')}, foreign)
    path = root / 'legacy.json'
    result = writer.execute({'compare_result': document, 'output_path': str(path)}, ctx)
    assert result['output'] == {'output_path': str(path)}


def test_sync_adapter_uses_current_scene_only_when_path_was_not_supplied(tmp_path, monkeypatch):
    from cgi_pipeline.contracts import ApiContext

    current_scene = str(tmp_path / 'staged.ma')
    cmds = SimpleNamespace(file=lambda **kwargs: current_scene)
    monkeypatch.setitem(sys.modules, 'maya', SimpleNamespace(cmds=cmds))
    monkeypatch.setitem(sys.modules, 'maya.cmds', cmds)
    prefix = 'cgi_pipeline.capabilities.maya.rig.maya_sync_rig_incremental'
    monkeypatch.setitem(sys.modules, prefix + '.maya_sync_rig_incremental', SimpleNamespace(execute=None))
    path = Path(writer.__file__).parents[3] / 'maya/rig/maya_sync_rig_incremental/adapter.py'
    spec = importlib.util.spec_from_file_location('sync_adapter_under_test', path)
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    monkeypatch.setattr(adapter, 'execute_operation', lambda _implementation, _params, ctx: ctx.source_path)
    assert adapter.execute({}, ApiContext(executor='maya')) == current_scene
    assert adapter.execute({}, ApiContext(executor='maya', source_path='staged-for-workflow.ma')) == 'staged-for-workflow.ma'
