"""Proxy production resolves Rig Master without requiring a texture source."""
import pytest

from cgi_pipeline.capabilities.pipeline.pipeline.resolve_asset_files import resolve_asset_files as api
from cgi_pipeline.catalog import get_capability
from cgi_pipeline.core import tasks
import json
from pathlib import Path


def _config(root):
    return {
        'project_name': 'ysj', 'server_root': str(root),
        'path_roots': {'assets': 'assets', 'asset_lib': 'lib'},
        'path_pattern_asset': '{category}/{asset}/{stage}/{task}',
        'stages': {'rig': {'primary_task': 'rigMaster'},
                   'lib': {'primary_task': 'libMaster', 'path_root_override': 'asset_lib'},
                   'tex': {'primary_task': 'texMaster'}},
    }


@pytest.mark.skipif(
    'rig_only' not in get_capability('pipeline.pipeline.resolve_asset_files')['inputs'],
    reason='Pending old Proxy Rig contract: resolve_asset_files does not register rig_only.',
)
def test_rig_only_selects_latest_rig_master_without_tex_or_lib(tmp_path, monkeypatch):
    root = tmp_path / 'server'
    rig = root / 'assets' / 'chr' / 'A' / 'rig' / 'rigMaster'
    rig.mkdir(parents=True)
    (rig / 'ysj_chr_A_rig_rigMaster_v001.ma').write_text('one')
    latest = rig / 'ysj_chr_A_rig_rigMaster_v003.ma'
    latest.write_text('three')
    lib = root / 'lib' / 'chr' / 'A' / 'lib' / 'libMaster'
    lib.mkdir(parents=True)
    (lib / 'ysj_chr_A_lib_libMaster_v999.ma').write_text('lib')
    monkeypatch.setattr(api, 'load_project_config', lambda project: _config(root))
    receipt = api.execute({'project': 'ysj', 'parameters': {'asset_name': 'A', 'rig_only': True}})
    assert receipt['status'] == 'SUCCESS'
    assert receipt['output']['result']['rig_path'] == str(latest)
    assert receipt['output']['result']['rig_task'] == 'rigMaster'
    assert [row['role'] for row in receipt['output']['resolved_files']] == ['rig']
    assert [row['role'] for row in receipt['output']['searched_paths']] == ['rig']


def test_default_still_requires_texture_source(tmp_path, monkeypatch):
    rig = tmp_path / 'assets' / 'chr' / 'A' / 'rig' / 'rigMaster'
    rig.mkdir(parents=True)
    (rig / 'ysj_chr_A_rig_rigMaster_v001.ma').write_text('rig')
    monkeypatch.setattr(api, 'load_project_config', lambda project: _config(tmp_path))
    receipt = api.execute({'project': 'ysj', 'parameters': {'asset_name': 'A'}})
    assert receipt['status'] == 'ERROR'
    assert any(row['role'] == 'source' for row in receipt['output']['missing_inputs'])


def test_proxy_workflow_resolves_rig_stage_even_if_library_is_newer(tmp_path):
    rig = tmp_path / 'assets' / 'chr' / 'A' / 'rig' / 'rigMaster'
    rig.mkdir(parents=True)
    expected = rig / 'ysj_chr_A_rig_rigMaster_v003.ma'
    expected.write_text('rig')
    lib = tmp_path / 'lib' / 'chr' / 'A' / 'lib' / 'libMaster'
    lib.mkdir(parents=True)
    (lib / 'ysj_chr_A_lib_libMaster_v999.ma').write_text('lib')
    config = _config(tmp_path)
    config['pipelines'] = {'rig': {'stages': ['lib', 'rig']}}
    workflow = {'workflow_id': 'proxy_rig_source', 'source_resolution': {'stage': 'rig', 'ext_filter': ['.ma', '.mb'], 'required': True}}
    path, details = tasks._resolve_workflow_source_candidate(workflow, config, 'A', {})
    assert Path(path) == expected
    assert details['stage'] == 'rig' and details['task'] == 'rigMaster'
