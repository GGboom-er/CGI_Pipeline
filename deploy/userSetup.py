# userSetup.py
# CGI Pipeline Auto-Discovery Port Setup
import maya.cmds as cmds
import maya.utils as mu
import sys

def start_cgi_pipeline_ports():
    """
    在 CGI 登记的本机端口范围内开启 commandPort。
    完美解决双开 Maya 导致的端口冲突问题。
    """
    from cgi_pipeline.server.ports import maya_scan_ports
    if cmds.about(batch=True):
        return
    previous = getattr(sys, "_cgi_maya_command_port", None)
    if previous and cmds.commandPort(previous, query=True):
        return
    for port in maya_scan_ports():
        address = f"127.0.0.1:{port}"
        try:
            # Maya can re-enter the output callback while reporting a startup error.
            cmds.commandPort(name=address, sourceType="python", echoOutput=False)
        except RuntimeError:
            continue
        if cmds.commandPort(address, query=True):
            sys._cgi_maya_command_port = address
            print(f"[CGI Pipeline] Foreground port bound to {address}.")
            return
    cmds.warning("[CGI] No available local port in the configured Maya scan range.")

# 使用 executeDeferred 确保在 Maya UI 初始化完成后启动端口
mu.executeDeferred(start_cgi_pipeline_ports)
