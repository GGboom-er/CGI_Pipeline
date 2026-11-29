"""Deployment regression: the frontend must use the existing independent launcher."""
from pathlib import Path
import importlib.util
from types import SimpleNamespace
import pytest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('detached_http',ROOT/'bin/launch_detached_http.py')
module=importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

def test_launch_returns_real_server_pid_and_uses_detached_boundary():
    calls=[]
    def spawn(command,**kw):
        calls.append((command,kw));return SimpleNamespace(pid=1234)
    result=module.launch(ROOT/'src/cgi_pipeline/server/server.py',ROOT/'logs/a.log',ROOT/'logs/b.log',spawn=spawn)
    command,kw=calls[0]
    assert result=={'pid':1234}
    assert command[-1]=='--http'
    assert str((ROOT/'src/cgi_pipeline/server/server.py').resolve()) in command
    assert kw['cwd']==ROOT
    assert isinstance(kw['env'],dict)

def test_foreign_entry_is_refused_before_spawning(tmp_path):
    with pytest.raises(ValueError,match='this deployment'):
        module.launch(tmp_path/'foreign.py',ROOT/'logs/a.log',ROOT/'logs/b.log',spawn=lambda *a,**kw:pytest.fail('spawned'))

def test_foreign_log_directory_is_refused_before_spawning(tmp_path):
    with pytest.raises(ValueError,match='logs directory'):
        module.launch(ROOT/'src/cgi_pipeline/server/server.py',tmp_path/'out.log',ROOT/'logs/b.log',spawn=lambda *a,**kw:pytest.fail('spawned'))

def test_manager_resolves_canonical_python_from_registration_and_detaches():
    source=(ROOT/'bin/manage_mcp_http.ps1').read_text(encoding='utf8')
    assert '$McpRegistration.mcpServers.cgi_pipeline.command' in source
    assert 'launch_detached_http.py' in source
    assert 'Start-Process -FilePath $python' not in source
