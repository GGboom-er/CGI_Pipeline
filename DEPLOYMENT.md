# CGI Pipeline 新机器部署

## Brain 工作区的固定部署

把本独立仓检出到 `<Brain>/tools/pipeline/cgi/cgiPipeline`。本机运行数据使用 `<Brain>/system/runtime/cgi`。仓内的 `bin/manage_brain_runtime.py` 管理该位置下 `deployment/releases`、`deployment/active.json` 和登录启动回执。服务使用现有受管 HTTP 启停和 PID 身份校验。

1. 使用 Brain 随附的 `<Brain>/system/runtime/python312/python.exe`，并准备 PowerShell 7、Maya 2025 和 Redis。用同一解释器按 [Windows 3.12 依赖锁](bin/service-requirements-win-py312.txt) 安装到 `<Brain>/system/runtime/cgi/service_packages`，例如：

   ```text
   <Brain>/system/runtime/python312/python.exe -I -B -m pip install --require-hashes --only-binary=:all: --target <Brain>/system/runtime/cgi/service_packages -r bin/service-requirements-win-py312.txt
   ```

   该目录供 CGI 服务、Worker 和数值求解进程使用。使用 `<Brain>/system/runtime/cgi/dependencies` 存放 Maya 自带 Python 的补充依赖，包含当前已验的 `beartype` 与 `filelock 3.29.0`。需要 Blender 或 Unreal 时，在本机安装程序和对应桥接或插件。
2. 参考 [本机配置样例](bin/runtime-machine.example.json)，在目标机创建 `<Brain>/system/local/cgi_runtime_machine.json`。配置已安装的解释器、Redis 二进制及配置和 DCC 程序的绝对路径。留空的 Python 使用本 Brain 附带的 3.12 解释器，PowerShell 和 Maya 使用发现结果。Redis 凭据由本机进程环境提供。若连接已有 Redis，使用目标机自己的服务和数据库。使用旧配置或隔离配置时，可显式传 `--machine-config <配置文件绝对路径>`，也可用 `--profile`。
3. 用 Brain Python 从本仓执行以下入口。标准检出位置可省略 `--brain-root`，也可显式传入。每个动作输出 JSON 回执。

   ```text
   <python.exe> -B bin/manage_brain_runtime.py preview
   <python.exe> -B bin/manage_brain_runtime.py prepare
   <python.exe> -B bin/manage_brain_runtime.py preflight --release <prepare返回的version>
   <python.exe> -B bin/manage_brain_runtime.py activate --release <prepare返回的version>
   <python.exe> -B bin/manage_brain_runtime.py start
   <python.exe> -B bin/manage_brain_runtime.py status
   ```

   `prepare` 只生成封存包，省略本机 `.env`。同一数据根和依赖根仍有运行进程时保留现场，等按既有方式排空再切换。启用前须收到原生 `maya_native.status=PASS`。解释器缺失、依赖不在本机发布声明中或冻结包被改动时，预检失败。
4. 在 Codex 注册 `cgi_pipeline`，地址使用 `activate` 回执的 loopback URL。将 CGI 的 `cgi-pipeline-operator` 和 `proxy-rig` 两个技能入口链接到本仓 `.agents/skills`。换机时重新建立本机链接和 Codex 连接。登录启动用 Brain 的 `pythonw.exe` 执行本仓脚本的绝对路径，参数 `start --startup --quiet --attempts 4 --retry-delay 60`。计划任务归目标机的当前用户。默认启动没有登录重试。

更新和回退都沿当前部署的端口及数据根。先用 `stop` 排空并停止受管 HTTP。若共享 Worker 或驻留工作区仍有所有权，沿其原入口完成排空及现场核查。确认冷状态后才可 `activate` 新版或执行 `rollback` 回前一版，再用 `start` 和新的 Codex 连接核对。旧控制凭据、PID 文件、驻留进程和 IPC 属于原机器。已登记的写入应沿原操作键或任务号查回。

搬迁存量时，先用以下命令预览。该命令保留工作区、项目与工单编号，并核对新盘上的工作区状态。处理完待复制、身份不符或需单独核准的外部路径，再由部署方确认应用。保留历史迁移别名和审计原件。

```text
<python.exe> -B bin/plan_runtime_storage.py <旧Brain绝对根> <新Brain绝对根> --source-map <保全的旧storage_map.json>
```

## Maya 宿主 SDK

在目标机的 Maya 中需要加载 CGI SDK 时，运行用户级 module 安装器。让 Maya 和诊断进程从新的登录环境取得安装器登记的 `MAYA_MODULE_PATH`，再用 Maya 自带解释器执行诊断。诊断应返回 `status=PASS`。

```text
pwsh -NoProfile -File deploy/maya/install.ps1 Install
<mayapy.exe> -B deploy/maya/doctor.py
```

使用前台 Maya 时，按用户的 Maya 启动配置加载 [userSetup.py](deploy/userSetup.py)。Maya 从 CGI 的本机扫描范围选择可用端口，默认 7000–8000。定制范围用 `MAYA_FOREGROUND_PORT_START` 和 `MAYA_FOREGROUND_PORT_END`，额外端口用 `MAYA_FOREGROUND_PORTS`。

## 检查

- 从新的 Codex 连接调用 `list_apis`，核对实际 API 目录。
- 使用 `pipeline.runtime.status` 核对服务、驻留通道和进程状态。

## 历史部署兼容

旧 Notes 源码部署说明保留在 Git 提交 `0341caddf23c6f981deb4c3f42f4c2e1132f4390` 的 `DEPLOYMENT.md`。接手仍在运行的旧部署时，先沿所属管理器排空并核对现场，完成冷切换后使用本页的 Brain 入口。
