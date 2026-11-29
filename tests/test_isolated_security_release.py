"""A pinned GUI launch trusts its own plugin directory and keeps data separate."""
import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = Path("src/cgi_pipeline/capabilities/maya/rig/maya_clean_skinweights/undoable_weights.py")


def module(monkeypatch, tmp_path):
    monkeypatch.delenv("CGI_DATA_ROOT", raising=False)
    spec = importlib.util.spec_from_file_location("isolated_security_test", ROOT / "deploy/maya/isolated_security.py")
    result = importlib.util.module_from_spec(spec); spec.loader.exec_module(result)
    result.REPO = tmp_path / "data"
    result.DEPLOYMENT = tmp_path / "release"
    (result.DEPLOYMENT / PLUGIN).parent.mkdir(parents=True)
    (result.DEPLOYMENT / PLUGIN).write_text("# reviewed internal plugin", encoding="utf8")
    return result


def test_frozen_code_and_data_roots_are_separate(monkeypatch, tmp_path):
    security = module(monkeypatch, tmp_path)
    profile = security.REPO / "projects/default/fixture/profile"
    report = security.prepare(profile, [])
    expected = (security.DEPLOYMENT / PLUGIN).parent
    assert report["trusted_plugin_dirs"] == [str(expected)]
    text = Path(report["preferences"]).read_text(encoding="utf8")
    assert expected.as_posix() in text
    assert (security.REPO / PLUGIN).parent.as_posix() not in text
    assert 'SafeModeLogging" 1' in text
    assert 'SafeModeAction' not in text
    assert security.prepare(profile, [])["status"] == "existing"


def test_foreign_profile_refused(monkeypatch, tmp_path):
    security = module(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="managed task workspace"):
        security.prepare(tmp_path / "unrelated/profile", [])


def test_existing_preferences_not_silently_rewritten(monkeypatch, tmp_path):
    security = module(monkeypatch, tmp_path)
    profile = security.REPO / "projects/default/fixture/profile"
    report = security.prepare(profile, [])
    preferences = Path(report["preferences"])
    before = preferences.read_bytes()
    security.DEPLOYMENT = tmp_path / "another_release"
    (security.DEPLOYMENT / PLUGIN).parent.mkdir(parents=True)
    (security.DEPLOYMENT / PLUGIN).write_text("# other fixed plugin", encoding="utf8")
    with pytest.raises(FileExistsError, match="existing Maya preference"):
        security.prepare(profile, [])
    assert preferences.read_bytes() == before


def test_release_module_uses_environment_data_root(monkeypatch, tmp_path):
    release = tmp_path / "release"
    script = release / "deploy/maya/isolated_security.py"
    script.parent.mkdir(parents=True)
    script.write_bytes((ROOT / "deploy/maya/isolated_security.py").read_bytes())
    (release / PLUGIN).parent.mkdir(parents=True)
    (release / PLUGIN).write_text("# fixed plugin", encoding="utf8")
    data = tmp_path / "business_data"
    monkeypatch.setenv("CGI_DATA_ROOT", str(data))
    spec = importlib.util.spec_from_file_location("real_release_security_test", script)
    security = importlib.util.module_from_spec(spec); spec.loader.exec_module(security)
    report = security.prepare(data / "projects/default/fixture/profile", [])
    assert report["trusted_plugin_dirs"] == [str((release / PLUGIN).parent)]
    assert Path(report["preferences"]).is_relative_to(data)
