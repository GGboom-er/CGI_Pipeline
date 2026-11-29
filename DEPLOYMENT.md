# CGI Pipeline 新机器部署

## Brain 工作区的固定部署

把本独立仓检出到 `<Brain>/tools/pipeline/cgi/cgiPipeline`。本机运行数据使用 `<Brain>/system/runtime/cgi`。仓内的 `bin/manage_brain_runtime.py` 管理该位置下 `deployment/releases`、`deployment/active.json` 和登录启动回执。服务使用现有受管 HTTP 启停和 PID 身份校验。

1. 准备本机 CGI Python 3.11 环境、PowerShell 7、Maya 2025 和能使用的 Redis。在 `<Brain>/system/runtime/cgi/dependencies` 放置经原生预检的补充依赖，包含当前已验的 `beartype` 与 `filelock 3.29.0`。普通服务 Python 与 Maya 自带 Python 的依赖分别核对。需要 Blender 或 Unreal 时，在本机安装程序和对应桥接或插件。
2. 按 `bin/runtime-machine.example.json` 在该部署目录建立本机 `machine.json`。可给已安装解释器、Redis 二进制及配置和 DCC 程序的绝对路径。留空的 Python 使用当前 3.11 解释器，PowerShell 和 Maya 使用发现结果。Redis 凭据由本机进程环境提供。若连接已有 Redis，使用目标机自己的服务和数据库。
3. 用本机 CGI Python 从本仓执行以下入口。标准检出位置可省略 `--brain-root`，也可显式传入。每个动作输出 JSON 回执。

   ```text
   <python.exe> -B bin/manage_brain_runtime.py preview
   <python.exe> -B bin/manage_brain_runtime.py prepare
   <python.exe> -B bin/manage_brain_runtime.py preflight --release <prepare返回的version>
   <python.exe> -B bin/manage_brain_runtime.py activate --release <prepare返回的version>
   <python.exe> -B bin/manage_brain_runtime.py start
   <python.exe> -B bin/manage_brain_runtime.py status
   ```

   `prepare` 只生成封存包，省略本机 `.env`。同一数据根和依赖根仍有运行进程时保留现场，等按既有方式排空再切换。启用前须收到原生 `maya_native.status=PASS`。解释器缺失、依赖不在本机发布声明中或冻结包被改动时，预检失败。
4. 在 Codex 注册 `cgi_pipeline`，地址使用 `activate` 回执的 loopback URL。将 CGI 的 `cgi-pipeline-operator` 和 `proxy-rig` 两个技能入口链接到本仓 `.agents/skills`。换机时重新建立本机链接和 Codex 连接。登录启动用已验证的 CGI Python 执行本仓脚本的绝对路径，参数 `start --startup --quiet --attempts 4 --retry-delay 60`。计划任务归目标机的当前用户。默认启动没有登录重试。

更新和回退都沿当前部署的端口及数据根。先用 `stop` 排空并停止受管 HTTP。若共享 Worker 或驻留工作区仍有所有权，沿其原入口完成排空及现场核查。确认冷状态后才可 `activate` 新版或执行 `rollback` 回前一版，再用 `start` 和新的 Codex 连接核对。旧控制凭据、PID 文件、驻留进程和 IPC 属于原机器。已登记的写入应沿原操作键或任务号查回。

搬迁存量时，用 `bin/plan_runtime_storage.py <旧Brain绝对根> <新Brain绝对根> --source-map <保全的旧storage_map.json>` 预览。该命令保留工作区与项目/工单编号，并核对新盘上的工作区状态。回执中待复制、身份不符或需单独核准的外部路径处理完，再由部署方确认应用。历史迁移别名和审计原件保留，现用渠道按新盘目标重建。

## 现有 Notes 源码部署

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
