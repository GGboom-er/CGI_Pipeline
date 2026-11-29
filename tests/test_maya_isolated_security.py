import importlib.util
from pathlib import Path

import pytest


SOURCE = Path(__file__).resolve().parents[1] / 'deploy/maya/isolated_security.py'
spec = importlib.util.spec_from_file_location('cgi_isolated_security', SOURCE)
security = importlib.util.module_from_spec(spec)
spec.loader.exec_module(security)


@pytest.fixture
def managed(tmp_path, monkeypatch):
    notes = tmp_path / 'Notes'
    repo = notes / 'Tools/_managed/cgi_pipeline'
    source = notes / 'DCC/maya/environment/scripts/notes_maya.py'
    source.parent.mkdir(parents=True)
    source.write_text('def approved_plugin_dirs(ids, version):\n'
                      '    if ids != ["allowed"] or version != "2025":\n'
                      '        raise ValueError("not approved")\n'
                      '    return ["Y:/specific/plugin"]\n', encoding='utf8')
    plugin = repo / 'src/cgi_pipeline/capabilities/maya/rig/maya_clean_skinweights/undoable_weights.py'
    plugin.parent.mkdir(parents=True)
    plugin.write_text('# owned plugin\n', encoding='utf8')
    monkeypatch.setattr(security, 'REPO', repo)
    return repo


def test_only_explicit_plugin_is_written_to_fresh_managed_profile(managed):
    profile = managed / 'projects/default/task/work/profile'
    result = security.prepare(profile, ['allowed'])
    text = Path(result['preferences']).read_text(encoding='utf8')
    assert 'optionVar -version 3;' in text
    assert 'Y:/specific/plugin' in text
    assert 'SafeModeLogging' in text
    assert result['trusted_plugin_dirs'][0] == 'Y:/specific/plugin'
    assert Path(result['trusted_plugin_dirs'][1]) == managed / 'src/cgi_pipeline/capabilities/maya/rig/maya_clean_skinweights'


def test_own_plugin_is_trusted_without_optional_packages(managed):
    result = security.prepare(managed / 'projects/default/task/work/own-profile', [])
    assert len(result['trusted_plugin_dirs']) == 1
    assert Path(result['trusted_plugin_dirs'][0]) == managed / 'src/cgi_pipeline/capabilities/maya/rig/maya_clean_skinweights'


def test_existing_profile_and_outside_path_are_not_modified(managed, tmp_path):
    profile = managed / 'projects/default/task/work/profile'
    security.prepare(profile, ['allowed'])
    prefs = profile / '2025/prefs/userPrefs.mel'
    before = prefs.read_bytes()
    assert security.prepare(profile, ['allowed'])['status'] == 'existing'
    assert prefs.read_bytes() == before
    prefs.write_bytes(before.replace(b'optionVar -version 3;\n', b''))
    with pytest.raises(FileExistsError):
        security.prepare(profile, ['allowed'])
    prefs.write_text('// existing user preferences\n', encoding='utf8')
    with pytest.raises(FileExistsError):
        security.prepare(profile, ['allowed'])
    assert prefs.read_text(encoding='utf8') == '// existing user preferences\n'
    with pytest.raises(ValueError, match='managed task workspace'):
        security.prepare(tmp_path / 'user-maya', ['allowed'])
    with pytest.raises(ValueError, match='not approved'):
        security.prepare(managed / 'projects/default/task/work/other', ['unknown'])
