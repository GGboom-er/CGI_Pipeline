# CGI Pipeline 新机器部署

换机器或重装系统时按下面四步装好；运行和调用细节以 [README](README.md)「快速使用」为准，本文不重复。

## 1. 前置

- CGI 源码仓单独检出。Brain 工作区使用其工具目录登记的维护位置。
- 使用带项目依赖的 Python 3.11。现有 Notes 安装沿 `ai/scripts/brain_env.json` 取共享环境。
- Autodesk Maya 2025（Python 3.11 / PySide6）。
- Redis 不用单独装：服务管理器按需拉起 Notes 受管的 `Tools/_managed/redis`。

## 2. 准备 Python 环境

在仓库根运行 `bin\setup.bat`：按 `environment.yml` 创建或更新上述共享 prefix，并在缺少 `.env` 时从 `.env.example` 复制一份。

## 3. 接入 AI 客户端

仓库根 `.mcp.json` 提供本机 HTTP 的客户端声明。使用独占 STDIO 时，让宿主用已安装 CGI 的 Python 执行 `-m cgi_pipeline.server.server`。冻结部署由自己的宿主声明选择入口与数据目录。

本地源码 HTTP 可用 `bin/manage_mcp_http.ps1 -Action start -Port 8000 -PythonPath <python.exe 的绝对路径>`。地址为 `http://127.0.0.1:8000/mcp`，仅监听本机。管理器只在端口、PID、创建时间、命令行、仓库路径和 Python 全部匹配时接管该进程。

## 4. Maya 宿主 SDK

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File deploy/maya/install.ps1 Install
$env:MAYA_MODULE_PATH = [Environment]::GetEnvironmentVariable('MAYA_MODULE_PATH', 'User')
& 'C:\Program Files\Autodesk\Maya2025\bin\mayapy.exe' deploy/maya/doctor.py
```

安装器只管理用户级 `MAYA_MODULE_PATH` 中的 CGI module 目录，不写全局 `PYTHONPATH`。安装后重启 Maya；doctor 应返回 `status=PASS`。

前台调用（`execution_mode="foreground"`）要 Maya 里开着 commandPort。`deploy/userSetup.py` 在 Maya 启动时从 7001–7010 里挑一个空闲端口打开；安装器不会替你放它，要把它放进 Maya 的 scripts 目录，或在已有的 `userSetup.py` 里调用它。CGI 扫本机 7001–7020 找活着的 Maya，范围用 `MAYA_FOREGROUND_PORT_START`/`MAYA_FOREGROUND_PORT_END` 改，范围外的端口写进 `MAYA_FOREGROUND_PORTS`。

## 检查

- 在 AI 客户端调 `list_apis` 能列出 API 目录，即接入成功；本地也可用共享 Python 运行 `-m cgi_pipeline.cli list-apis`。
- 服务、驻留通道和进程健康用 API `pipeline.runtime.status` 查看。
