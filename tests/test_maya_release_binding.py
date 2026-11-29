"""Release changes must replace stale dispatch imports, preserve native state,
and fail before a handler executes if the deployment does not attest."""
import json
from pathlib import Path
import subprocess,sys
import pytest

BINDER=Path(__file__).resolve().parents[1]/'src/cgi_pipeline/hosts/maya/release_binding.py'

@pytest.mark.parametrize('mismatch',[None,'implementation','catalog'])
def test_live_host_rebind_is_attested_and_failed_bind_rolls_back(tmp_path,mismatch):
    source=tmp_path/'published/src';pkg=source/'cgi_pipeline';(pkg/'core').mkdir(parents=True)
    (pkg/'__init__.py').write_text('')
    (pkg/'core/__init__.py').write_text('')
    (pkg/'paths.py').write_text('from pathlib import Path\nimport os\nSOURCE_ROOT=Path(__file__).resolve().parents[1]\nREPOSITORY_ROOT=Path(os.environ["CGI_DATA_ROOT"])\n')
    (pkg/'catalog.py').write_text('def snapshot():return {},"new-catalog"\n')
    (pkg/'core/runtime_version.py').write_text('LOADED_VERSION="new-implementation"\ndef installed_version():return LOADED_VERSION\n')
    data=tmp_path/'business';data.mkdir()
    code="""import sys,types,importlib.util,json
from pathlib import Path
binder,source,data,mismatch=sys.argv[1:]
old=types.ModuleType('cgi_pipeline');old.__file__=str(Path(source).parents[1]/'old/cgi_pipeline/__init__.py');old.__path__=[]
stale=types.ModuleType('cgi_pipeline.catalog');stale.__file__=str(Path(source).parents[1]/'old/cgi_pipeline/catalog.py')
sys.modules['cgi_pipeline']=old;sys.modules['cgi_pipeline.catalog']=stale
native=types.ModuleType('maya.cmds');native.scene=object();sys.modules['maya.cmds']=native
scene=native.scene;old_path=list(sys.path)
s=importlib.util.spec_from_file_location('binder_probe',binder);m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
try:
 r=m.bind_release(source,data,'wrong' if mismatch=='implementation' else 'new-implementation','wrong' if mismatch=='catalog' else 'new-catalog')
 assert mismatch=='None'
 assert sys.modules['cgi_pipeline'] is not old
 assert sys.modules['cgi_pipeline.catalog'] is not stale
 assert r['rebound'] is True
 again=m.bind_release(source,data,'new-implementation','new-catalog')
 assert again['rebound'] is False
except RuntimeError:
 assert mismatch!='None'
 assert sys.modules['cgi_pipeline'] is old
 assert sys.modules['cgi_pipeline.catalog'] is stale
 assert sys.path==old_path
assert sys.modules['maya.cmds'] is native and native.scene is scene
print(json.dumps({'native_state_preserved':True,'case':mismatch}))
"""
    p=subprocess.run([sys.executable,'-B','-c',code,str(BINDER),str(source),str(data),str(mismatch)],capture_output=True,text=True,timeout=10)
    assert p.returncode==0,p.stderr
    assert json.loads(p.stdout)['native_state_preserved'] is True
