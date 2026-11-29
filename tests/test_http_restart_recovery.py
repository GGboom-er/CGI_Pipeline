"""One unchanged MCP client must work across independent frontend replacements."""
import asyncio
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import httpx
from fastmcp import Client

def test_same_mcp_client_survives_three_frontend_restarts(tmp_path):
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
    script=tmp_path/'frontend.py'
    script.write_text("""from pathlib import Path
import os,sys
from fastmcp import FastMCP
from cgi_pipeline.server.http_runtime import serve_http
import asyncio
mcp=FastMCP('restart-regression')
@mcp.tool
def ping():return {'pid':os.getpid()}
asyncio.run(serve_http(mcp,host='127.0.0.1',port=int(sys.argv[1]),metadata_path=Path(sys.argv[2])))
""",encoding='utf8')
    processes=[]
    url=f'http://127.0.0.1:{port}/mcp'
    def start():
        p=subprocess.Popen([sys.executable,'-B',str(script),str(port),str(tmp_path/'control.json')],
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        processes.append(p)
        deadline=time.monotonic()+12
        while time.monotonic()<deadline:
            assert p.poll() is None,'fixture frontend exited'
            try:
                httpx.get(url,timeout=.3);return p
            except httpx.TransportError:time.sleep(.05)
        raise AssertionError('fixture did not listen')
    async def run():
        current=start()
        async with Client(url,timeout=5) as client:
            seen=[]
            for iteration in range(4):
                result=await client.call_tool('ping',{})
                assert result.structured_content['pid']==current.pid
                seen.append(current.pid)
                if iteration<3:
                    current.terminate();current.wait(timeout=5)
                    current=await asyncio.to_thread(start)
            assert len(set(seen))==4
    try:asyncio.run(run())
    finally:
        for p in processes:
            if p.poll() is None:p.terminate()
            p.wait(timeout=5)
