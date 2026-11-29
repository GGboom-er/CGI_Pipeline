from pathlib import Path
import runpy
import pytest

PATHS=Path(__file__).resolve().parents[1]/'src/cgi_pipeline/paths.py'

def test_default_paths_preserve_existing_repository(monkeypatch):
    monkeypatch.delenv('CGI_DATA_ROOT',raising=False)
    p=runpy.run_path(str(PATHS))
    assert p['REPOSITORY_ROOT']==p['DEPLOYMENT_ROOT']

def test_frozen_code_and_existing_data_remain_separate(monkeypatch,tmp_path):
    monkeypatch.setenv('CGI_DATA_ROOT',str(tmp_path))
    p=runpy.run_path(str(PATHS))
    assert p['REPOSITORY_ROOT']==tmp_path.resolve()
    assert p['CONFIG_ROOT']==p['DEPLOYMENT_ROOT']/'config'
    assert p['WORKFLOWS_ROOT']==p['DEPLOYMENT_ROOT']/'workflows'
    assert p['SOURCE_ROOT']==PATHS.parents[1]

@pytest.mark.parametrize('value',['relative/missing','missing'])
def test_relative_data_root_is_refused(monkeypatch,value):
    monkeypatch.setenv('CGI_DATA_ROOT',value)
    with pytest.raises(ValueError,match='absolute existing'):runpy.run_path(str(PATHS))

def test_missing_absolute_data_root_is_refused(monkeypatch,tmp_path):
    monkeypatch.setenv('CGI_DATA_ROOT',str(tmp_path/'missing'))
    with pytest.raises(ValueError,match='absolute existing'):runpy.run_path(str(PATHS))
