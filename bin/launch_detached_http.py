"""Launch the existing HTTP frontend outside the calling client's Windows Job.

The actual server PID is returned. No Worker or DCC is started or stopped here.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import sys

_ENTRY = """import runpy,sys
server,out,err=sys.argv[1:4]
sys.stdout=open(out,'a',encoding='utf-8',buffering=1)
sys.stderr=open(err,'a',encoding='utf-8',buffering=1)
sys.argv=[server]+sys.argv[4:]
runpy.run_path(server,run_name='__main__')
"""

def launch(server, stdout, stderr, *, spawn=None):
    root=Path(__file__).resolve().parents[1]
    expected=root/'src/cgi_pipeline/server/server.py'
    server=Path(server).resolve()
    if server!=expected.resolve():
        raise ValueError('HTTP entry must belong to this deployment')
    logs=(Path(os.environ.get('CGI_DATA_ROOT',str(root)))/'logs').resolve()
    outputs=[Path(p).resolve() for p in (stdout,stderr)]
    if any(p.parent!=logs or p.suffix!='.log' for p in outputs):
        raise ValueError('HTTP logs must belong to the deployment logs directory')
    if spawn is None:
        from cgi_pipeline.core.service_manager import _spawn_shared_process
        spawn=_spawn_shared_process
    command=[sys.executable,'-B','-s','-c',_ENTRY,str(server),*[str(p) for p in outputs],'--http']
    process=spawn(command,cwd=root,env=dict(os.environ))
    return {'pid':process.pid}

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--server',required=True)
    parser.add_argument('--stdout',required=True)
    parser.add_argument('--stderr',required=True)
    args=parser.parse_args()
    print(json.dumps(launch(args.server,args.stdout,args.stderr),separators=(',',':')))
