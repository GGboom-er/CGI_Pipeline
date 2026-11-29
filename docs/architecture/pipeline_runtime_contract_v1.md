# CGI Pipeline 运行时契约

本文是当前 API/Workflow 运行链的边界说明。单个 API 的参数不在这里重复；未知或版本变化的 API 调用 `api_help(api_id)` 读取对应 manifest。

## 入口与队列

```text
未知合同：list_apis → api_help → execute_api(expected_catalog_version)
已知合同：              execute_api(expected_catalog_version)
多步模板：              pipeline_execute_workflow
后台 MCP/Dashboard/CLI → workspace亲和准入 → Redis → cgi_slot_N → 独立Worker (solo, c=1)
未绑定只读Pipeline/UE及旧客户端 → cgi_queue → legacy cgi@%h
execution_strategy=control → 同一catalog/execution/receipt/audit → 短控制路径
自动workflow → cgi_queue准入控制 → 独立workflow队列/Worker → 成功后关闭自身
```

`project` 选择业务项目配置；可选 `workspace_project` 只选择工作区存储命名空间，省略时沿用 `project`。例如 `project=ysj, workspace_project=default, business_task_id=PL284` 使用 YSJ 规则，过程与结果位于 `projects/default/PL284`。工作区原生绑定、租约、恢复、任务闸均核对存储命名空间；业务项目另存于操作回执，不能借业务项目变化转移工作区。已有工作区不迁移。

注册 workflow 的 `runtime_lifecycle=temporary` 由现有 Pipeline worker 持久化准入和收尾，临时通道不计入三个驻留名额，不抢占或释放驻留场景。每个临时操作先预留 `CGI_WORKFLOW_MEMORY_GB`（默认 4 GiB），保留池的最低可用内存；不足时返回可查询、可取消的 WAITING，自动重试准入。实际内存使用仍取决于资产，并非无限机器资源。根操作锁防止同一操作重复执行，runtime锁串行保护同一场景；独立临时workflow可共享工作区并行。中间ABC/材质JSON由input.info_dir落在各操作自己的artifacts目录，共享源快照及来源登记单独持staging锁，最终场景保存沿用目录版本锁。发送结果未知不重发，执行异常保留其自身场景与诊断；保存成功且文件存在后只释放该操作的 worker/DCC，最终回执包括 `workflow_runtime`。两条自动工作流均保存并使用临时运行时，不再提供驻留不保存分支。

暂存优先保留源文件名和大小写；路径摘要只用于同名冲突副本。交付模板使用运行时校验的 `source_name`，不使用内部暂存别名。Maya 保存仍复用 `save_scene` 的目录锁和末尾版本递增；服务器原文件和已交付的旧文件不会自动改名。

使用驻留策略的后台任务按 `(workspace_project, workspace_id)` 固定运行通道；未提供 `workspace_project` 时沿用 `project`。驻留通道默认最多 3 个，低于 8 GiB 可用内存不新开，每通道预算 6 线程，均可配置。驻留满槽返回 `BLOCKED/RUNTIME_CAPACITY_BUSY/dispatched=false`，不会隐藏排队、抢占未保存场景或自动回收 dirty 后台；临时 workflow 使用上节的独立准入策略。同工作区以 broker 接受顺序串行；跨工作区可并行。Worker 内 Workflow 同步执行 API 子段，继承同一通道与根操作锁，不再次提交 Celery 子任务。前台调用选定的 DCC 会话桥；宿主内 `api.execute_local()` 直接调用统一执行核。这两条入口不进入后台队列，服务不接受 `execution_mode=local`，也不把非法策略静默改为后台。

`RuntimePool` 只保存资源归属，业务状态仍是原 workspace/operation/audit。receipt 回传 `runtime`（ID、generation、queue、root）；客户端不手选通道。每通道独立 PID/owner/锁、IPC、日志、TEMP 与 DCC 用户目录；源码、工具和项目配置保持原来源。非默认 pool 根附加稳定队列命名空间，避免共用 Redis 的验收服务与默认服务串队列。旧场景没有 runtime 归属时，`continue` 返回 `RUNTIME_LEGACY_BOUND`，不能隐式转移或重载；显式 `open` 才在新通道打开已保存源。

`pipeline.runtime.status` 和 `pipeline.runtime.release` 是目录登记的 `execution_strategy=control` 独立 API，仍经过同一个契约、执行核、receipt 和 audit。状态读取不需要空槽；释放在独立控制锁内先置 DRAINING，拒绝 pending/active，经所属通道查询 fresh dirty 后才关闭宿主及其 Worker。保存和释放分开；默认 dirty/UNKNOWN 拒绝，显式 discard 才允许丢弃。RPC 或停止结果未知时保留 DRAINING 占槽。故障恢复只停止 PID、出生时间、命令及 runtime 环境都匹配的进程；宿主 Popen 前意图未完成、身份不明或记录损坏都保留 UNKNOWN，不能从元数据缺失推断已清空。资源确认退出后保留 LOST 工作区，后续须显式 open。`status` 遇到身份确认已死的所属进程，就走同一条 discard 恢复路径直接回收为 LOST（不停活进程、不重放；发布不完整的照旧占槽），并列出各工作区自有的独立桌面 Maya。空闲清扫进程 `cgi_pipeline.core.runtime_reaper` 由驻留后台或独立桌面 Maya 启动时拉起，全机唯一，没有可管对象就退出。它按 `idle_since`（独立桌面 Maya 按最后一次前台调用）判断空闲，超过 `CGI_RUNTIME_IDLE_TIMEOUT_MIN` 后走默认 release 或 `gui_session` `stop`；dirty 或 UNKNOWN 只记 `idle_release_blocked`，新的工作开始前不再重试，从不 discard。

根操作在原 operation state 写入执行尝试，并在原 operation 目录原子存储终态 result。晚确认重投恢复原 receipt；已有 RUNNING 且缺终态结果返回 NEEDS_ATTENTION，不能重做写操作。generation 或所属进程不匹配在 API 副作用前拒绝。该防重放不等于工作流业务回滚，也不自动取消迁移前的旧队列消息。

`list_apis` 和 `api_help` 返回同一个 `catalog_version`。调用端按该版本缓存已读合同；同版本重复调用直接执行。`execute_api` 和 `execute_batch` 在提交前比较 `expected_catalog_version`，版本过期时返回 `CATALOG_VERSION_STALE` 且不启动 DCC。

## 提交数据

公开 MCP 参数以工具 schema 和 `api_help.mcp_call_template` 为准：`execute_api` 的外层 `params` 包含 API ID、项目、工作区和执行策略；其中内层 `params` 才是业务参数。`task_id` 由服务生成。内部队列使用的 `api_params`、chain 节点的 `parameters` 不直接充当公开 MCP 调用示例。

Workflow 节点使用 canonical `api_id`；参数和规范操作模式由 `contracts`、执行由 `execution` 统一校验。`api.execute_local()`、服务入口及宿主 adapter 复用这一契约，业务 handler 接收 `(params, context)`。API ID 和具体参数只由 manifest 拥有，本文不另存一套。

`capability/operation` 描述功能，`stages/targets` 描述环节与对象，`execution_modes/surfaces` 描述执行入口。`access` 是整体读写等级；`effects` 具体声明条件性影响。`modes` 是 inspect/preview/apply 意图，多模式用 typed `mode_binding` 映射已有业务 selector。检查和预览仍可能写报告、临时编辑场景或切换宿主状态，不能用这些标签代替权限或无副作用保证。

### Workflow 组合与失败策略

可复用步骤定义放在 `workflows/fragments/*.json`，不会被 `list_workflows` 当作公开 workflow。公开 workflow 通过 `steps_include.fragment` 引用片段，并可用 `select` 选择步骤、`overrides` 覆盖已有步骤、`insert_after` 插入分支特有步骤。`parameters` 在同一 JSON 定义控制参数的类型、默认与枚举；`steps_include.variants` 及步骤 `when` 只支持这些控制参数的字面键值相等，多个键按 AND 匹配，不执行表达式或 Python。workflow 不能同时声明 `steps` 和 `steps_include`。

唯一纯编译 owner `compile_workflow(raw, extra_params)` 展开确定性分支，递归检查步骤参数、来源及修复参数中的 outputs 引用；生产者必须已经出现且已启用，`__failed__` 仅可出现在修复参数。列举从同一编译 owner 派生默认步骤、参数契约和调用模板；提交在绑定工作区前校验并生成 JSON-safe `_workflow_plan` 快照，执行端只分段消费快照，不重新读文件或编译。源解析、工作区来源恢复与业务输入仍归既有 owner，控制字段严格类型校验，未知字段拒绝。

编译、输入发现和执行共同使用 `core/workflow_templates.py` 的语法和递归求值。完整占位符保留 bool、数值、列表或对象类型；混合文本转为字符串。`outputs` 支持连字符步骤名、数字列表索引和既有带点端口优先，路径过滤及带引号的串联 `replace` 保留 Unicode。缺失输入、配置或输出字段返回 `WORKFLOW_TEMPLATE_INVALID`，链使用已有终态 `CHAIN_ERROR`，不把未解析文本传给 API，也不因此重放已完成调用。

分段准备只允许显式延后同段尚未产生的前驱输出；每步实际派发前仍严格求值。每段只使用首步来源初始化场景一次，后续来源声明会检查模板，不触发逐步重开。原生字面批次的参数和来源都不得含模板；需要前驱输出时由顺序执行路径求值。`iter_workflow_variants` 使用同一编译器枚举有限 bool/enum 控制域，治理检查覆盖所有合法分支及修复 API；只有显式 reject 可以跳过，其他错误和零合法分支都失败。

公开自动执行入口为 `blender_to_maya_full_build(pack_textures=false)` 与 `tex_to_rig_verify_and_sync(mode=check)`，两者均保存Maya结果。完整代理绑定不登记成静态 Workflow，由 AI 按 proxy-rig 技能和 [Proxy 规范](../../src/cgi_pipeline/capabilities/maya/asset/proxy_rig/README.md#稳定判断顺序) 驱动现有 API。

### 业务步骤与通过条件

下列两条为纯 API 工作流。调用方确定输入与已提供的选项后提交一次，等待终态，简短汇报结果、报告路径及实际产物路径即可；不逐步插入 AI 审批、截图判断、人工重组 API 或额外修复。缺少会改变操作的输入时才补问。失败按原 task_id 恢复回执，保留原错误和已完成结果；修复仅走已声明的失败策略，不自动重跑整链。

步骤顺序和分支唯一来自 `workflows/*.json` 及其 fragments，经 `compile_workflow` 编译；以下表格解释其业务含义，不建立另一份可执行步骤表。各 API 的具体校验仍由 capability 契约拥有，步骤数以当前选项编译结果为准。

**Blender → Maya：** 输入为明确的 `.blend` 来源，或项目与资产解析到的来源；写入前完成输入校验、源定位和沙盒隔离。`pack_textures=false` 为 5 步；true 为下表 7 步，跳过第 3、7 步即默认分支。

用户只选择是否打包。第3步是打包内部的贴图准备，第7步是最终封装：必须先复制到输出sourceimages并改写材质JSON，后续赋材才引用复制路径；保存Maya后再写ZIP。两处消费共用texMaster_1k目录优先规则：只检查对应目录存在，不逐文件择优、回退或搜索；已复制的输出路径保持不变。

| 顺序 / step_id | 本步工作 | 通过条件与边界 |
|---|---|---|
| 1 export_abc | 从配置的几何根导出 ABC | 导出 API 成功并返回 ABC 路径，后续只消费该结果；不改正式源 |
| 2 extract_materials | 提取材质与逐面分配数据 | 提取 API 成功并返回材质 JSON；支持范围及近似信息由该 API 如实记录 |
| 3 package_textures（打包内部） | 按1k目录规则选择来源并复制贴图，改写材质 JSON | 后续赋材消费输出贴图路径；不单列用户选项，不由 AI 另找贴图 |
| 4 build_mesh | 从第 1 步 ABC 构建 Maya 几何 | 构建 API 成功，后续在同一工作场景继续；不将 ABC 暂存文件称为最终 Maya |
| 5 apply_materials | 按材质 JSON 建材质并逐面赋予 | API 的匹配、面分配等检查通过；失败返回错误并终止，不用 AI 外观判断代替赋材结果 |
| 6 save | 保存 Maya 结果 | 保存 API 成功，回执提供实际 output_path；文件版本以返回路径为准 |
| 7 package_asset（可选） | 将已保存 Maya 与引用贴图打成单资产 ZIP | 打包 API 成功返回 ZIP；包内只含本资产 Maya 与对应贴图，不加入报告等过程文件 |

完成：默认分支返回已保存 Maya 路径；打包分支还返回单资产 ZIP。以工作流终态和实际产物回执报告执行完成，外观是否满意由用户检查；不追加 AI 质量批准、常规复开或另一台机器测试。包内引用策略和可用范围沿用打包 API，未测试范围不扩大声明。

**贴图资产 → 绑定校验 / 同步：** 输入为项目、资产及可选明确源/目标，唯一控制参数为 `mode`。check为6步，geometry为10步，geometry_materials为12步，均保存，不提供不落盘分支。下表为geometry_materials的完整12步；去掉第3、10步为geometry；check仅执行第1、2、4、5、6、12步。

| 顺序 / step_id | 本步工作 | 通过条件与边界 |
|---|---|---|
| 1 resolve_files | 按参数和项目配置解析贴图源、目标绑定与语义名称 | 解析 API 成功并返回明确文件；不猜另一资产替代缺失输入 |
| 2 export_abc | 从解析出的源导出几何 ABC | 导出 API 成功；目标侧消费该 ABC |
| 3 extract_materials（仅 geometry_materials） | 提取源材质与逐面分配 | 提取 API 成功；仅本模式后续赋材 |
| 4 check_hierarchy_pre | 打开目标沙盒，预检绑定层级 | 预检正常完成并返回问题数据；已声明 block_on_fail=false，发现问题交下一步整理 |
| 5 fix_hierarchy_pre | 按预检结果整理层级 | 整理 API 成功；当前配置允许 delete_extra_top_nodes=true，因此 check 也不是严格只读场景操作；不改正式源 |
| 6 compare_pre | 比较源 ABC 与整理后的目标几何 | 比较 API 成功并返回差异；SUCCESS 表示比较完成，不要求差异为零 |
| 7 sync（仅同步模式） | 依据比较结果执行已有增量同步 | 同步 API 成功；范围和不支持项沿用 API 契约，不由 AI 手动补齐未匹配模型 |
| 8 check_hierarchy_post（仅同步模式） | 记录标准层级是否存在、各模型是否有且仅有一个正确orig | cmds.deformableShape(originalGeometry=True)确认原始几何，不能依据intermediateObject勾选或ShapeOrig名称识别；异常模型与原因写本步报告，block_on_fail=false，不修复、不重试、不回退、不阻断 |
| 9 fix_shapes（仅同步模式） | 规范目标 shape 名称 | API 成功；延续前述目标几何根，不扩展到无关对象 |
| 10 assign_materials（仅 geometry_materials） | 使用第 3 步材质数据赋材 | 赋材 API 成功；匹配或面分配失败按 API 错误终止 |
| 11 verify（仅同步模式） | 再次比较并输出同步后差异 | 比较 API 成功；差异数量如实留在结果中，不设零差异门槛、不要求 AI 决策或自动追加修复 |
| 12 save（全部模式） | 保存当前绑定结果 | 始终执行并返回实际保存路径；检查报告中存在问题也继续保存，不要求AI批准 |

完成：全部模式给出已保存Maya、结果和报告路径。比较差异、层级与orig问题由用户查看，不由AI推导失败或补救策略。

两条工作流共同保留 `effective_parameters / save_requested / result_saved / saved_results`，均请求保存。工作流执行完成不等于所有检查通过或用户接受。正常汇报只需结果、报告路径和已保存产物路径；检查问题留对应步骤，不追加AI判断。文件无法读取或命令本身无法执行的原生异常仍如实记录，不能伪造后续产物。

代理绑定属于另一种分工：AI 按实际结构观察与决定、API施工，数据与视觉分别验证；完整步骤、禁止事项、通过条件、局部返工和报告字段由上述 Proxy owner 维护，本文件不复制其造型标准。用户验收与动作性能测试仍与静态流程完成分开。

### 三条流程如何配合

三条入口按目标选用，不默认全部串跑。绑定同步已内部完成 Blender 几何导出和可选材质提取，不先运行 Blender→Maya 再重复同步；只有需要独立 Maya 模型交付时才运行转换流程。

| 当前目标 | 入口与输入 | 交给下一步的结果 |
|---|---|---|
| 独立 Maya 模型 | Blender→Maya，输入角色与来源 Blend，按需要选择打包 | 实际 `saved_results` 中的 Maya；开启打包再交付 `package_asset.output_path` 的 ZIP |
| 更新已有绑定 | 绑定同步，输入角色、贴图来源与目标绑定，选择 mode | 实际 `saved_results` 中的绑定结果；比较、层级和 orig 问题保留在本次报告 |
| 为绑定生成代理 | `maya.asset.proxy_rig`，输入指定绑定，或按项目定位 Master | 由 Proxy 规范定义的最终已保存文件和固定 HTML 报告 |

需要对同步后的绑定生成代理时，明确把本次回执返回的已保存 Maya 路径交给 Proxy 作为来源，不能重新自动定位正式库而丢失同步结果；未运行同步时仍按原规则定位 Master。角色名、业务 project、workspace_project 各自沿用其原身份，不从暂存文件名猜角色或把存储命名空间当业务项目。各角色独立输出，后续始终消费实际返回路径，不推算版本号。

贴图选择共用 `prefer_1k_textures`：先按对应 1k 目录是否存在选择路径，再让原赋材或复制步骤消费该路径，不因原 texMaster 文件缺失而提前拒绝有效 1k 来源。打包时仅复制一次，赋材消费复制后的材质 JSON，最终 ZIP 从保存回执取场景；未开启打包不额外复制。打包 API 保持只封装既有文件，不改 Maya 内引用，也不声称迁至任意机器后贴图自动解析已验。

自动流程不追加 AI 检查，Proxy 的实际阅图按其规范执行；两者均从原 task_id 恢复执行结果，不把查询结果当重新运行，也不在流程衔接时默认重复打开已在同段使用的场景。

步骤未声明 `failure_policy` 时默认 `abort`。显式策略只有四种：

- `abort`：保持原行为，步骤失败后中止当前链。
- `warn_continue`：记录 warning 并继续，链返回 `SUCCESS_WITH_WARNINGS`，workflow 返回 `WORKFLOW_SUCCESS_WITH_WARNINGS`。
- `needs_attention`：停止执行并返回 `CHAIN_NEEDS_ATTENTION`，workflow 映射为 `WORKFLOW_NEEDS_ATTENTION`。
- `repair_then_retry`：调用 `repair_step` 后只重试原步骤一次；回执保留 `initial_status`、修复状态、重试状态和是否恢复。修复或重试仍失败时按 `on_exhausted` 返回 `abort` 或 `needs_attention`。

`repair_then_retry` 当前固定 `max_attempts=1`，修复步骤必须提供 canonical `api_id`。失败步骤的机器输出可在修复参数中通过 `{{outputs.__failed__.*}}` 引用；自动修复必须是已登记的确定性 API，不能在 workflow 内嵌任意代码。

`failure_policy: null` 按未声明处理；其他非对象值拒绝。修复参数模板错误保留原失败 API 的回执并终止，不派发修复或重试。

## Receipt

每个 API 返回：

```json
{
  "api_id": "...",
  "api_version": "1.0.0",
  "status": "SUCCESS",
  "input": {},
  "output": {},
  "elapsed_sec": 0.0,
  "error_code": "",
  "error": "",
  "recovery_hint": "",
  "artifacts": []
}
```

失败时填写 `error_code`、`error`、`recovery_hint`；Workflow 只从上游 receipt 的 `output` 取机器数据。审计 JSONL 和 `REPORT.md` 是用户验收证据。

Manifest 的 `outputs` 是真实顶层字段到说明的映射，各模式的可选字段取并集；它不是每次必须全部出现的键集合。公共查询返回深拷贝，内部目录内容和版本保持同一快照。输入默认值与显式输入采用相同校验并独立复制；未知类型、非法默认值和类型不符的 choices 被拒绝。Receipt 的错误字段是字符串，`elapsed_sec` 为非 bool 的非负有限数，`artifacts` 为字符串列表；嵌套数据拒绝非 JSON 对象、非有限浮点数、非字符串对象键和循环引用。保留旧 handler 身份/版本向目录权威值归一的兼容行为。

MCP 出口依据共享 `task_status.is_failure` 标记业务失败，同时保留结构化回执。SDK client 返回这些业务失败回执；真正的工具异常和连接异常继续抛出。调用方检查业务 `status`，不能以 HTTP 成功、MCP 未抛错或存在文件替代业务验收。超时或断连后用原 `task_id` 恢复，不自动重提交已派发的操作。

## 工作区与场景

`task_id` 标识一次调用；`workspace_id + project` 恢复同一业务目录；`business_task_id + project` 自动归组到 `projects/{project}/{business_task_id}`。为兼容仍驻留的 Worker，新操作原生保存到 `.info/operations/{task_id}/`，其中 REPORT.md、state/result/manifest.json、报告锁、临时文件及附属报告按任务隔离；共享身份 `run_state.json`、来源登记和工作区／执行锁保持共享。根 `REPORT.md` 原子展示操作列表与最新提交操作的完整详情，操作报告发布后再刷新根视图，避免相反锁顺序。既有平铺 `.info/{task_id}_REPORT.md`、`{task_id}_{state,result,manifest}.json` 与目录布局记录均保留原址读取，不迁移、不双写，旧接管 commit witness 和原始回执无需更新；同一任务 ID 的双布局或身份冲突拒绝恢复，不默默切换来源。全局 audit JSONL、64 KiB 内联预算及 `receipt_ref.entry_index/result_index` 保持原定义。

普通 UE 现有会话、只读 Pipeline API 及其同运行时 batch，没有显式工作区、来源或 `scene_action=open` 时仅保留审计。写文件的 Pipeline API 走工作区分配。分流由服务读取目录契约决定，不能由调用方传跳过标记。

Maya/Blender 后台的 `scene_action=continue` 首次将来源 staging 到工作区并打开；之后复用同一 live owner，保留未保存修改，不再定位、复制、打开或重放 API。完整调用集合均为 Maya/Blender inspect/preview、又未选来源或既有工作区时，返回 `SCENE_TARGET_REQUIRED`；显式 `scene_action=open` 可选择空的隔离场景。apply 和既有 Pipeline→DCC 组合保留初始化路径。这是保守的初始化政策，不能当作精确的场景依赖分析。

owner 被替换、进程退出或初始化失败时，continue 返回 `WORKSPACE_SCENE_UNAVAILABLE`、`RUNTIME_LOST` 或具体 generation 错误。恢复须明确 `scene_action=open`，并指向实际保存文件；空来源意味着新场景。不会自动重放已执行动作，也不提供失败 workflow 的公开断点续跑。每个通道的 Maya/Blender warm pool 各保留一个后台场景，不同工作区拥有不同通道；工作区目录存在不证明内存仍在。

显式 `open` 总是重新读取原生源文件，包括与当前场景同一路径的情况。专用开场景操作同时确认传输、exec 回执、操作身份、宿主及实际场景路径，失败不记为 READY；通用 `exec_code` 的任意嵌套业务状态不被全局提升。空来源或 ABC/FBX 等非原生来源初始化空场景，后续导入仍由相应 API 完成。

前台默认操作选定会话的现有场景；显式 workspace_id 只关联报告，不把后台场景搬到前台。前台不支持 `scene_action=open`；实际开场景由对应 API 执行。前台必须给显式端口并满足该宿主桥契约；`execute_batch` 当前仅支持 Maya 前台批次，不能从单 API 的 foreground 标签推断其他宿主也支持前台 batch。

共享工作区的 `workspace.lock` 只保护元数据短事务，`workspace_report.lock` 保护总报告单写入者。MCP 调用把总报告刷新交给现有受控线程生命周期：操作收据和独立报告仍同步发布，根 `REPORT.md` 按代次合并最终更新；服务排空必须等待此写入者结束。`report_published_generation` 记录已发布代次，异步失败只写 `report_refresh_error` 并保留原操作结果，下次刷新恢复。直接 CLI/Worker 调用保留同步汇总语义。两批角色可在同一工作区内以不同前台端口及独立目录并行；端口内的单调用锁不提供跨多个调用的整批场景独占。后台驻留调用共用一个runtime场景仍串行；独立临时workflow按各自runtime并行，不因同工作区阻塞。旧执行进程不会热更新，已运行任务保留原终态，更新后新启动的worker才采用此边界。

## 保存与写入范围

清理、修改和保存是独立能力。`maya_master_cleanup` 的 check/fix 返回诊断或清理结果，不提供 `save_path` 参数，不自动保存，也不把 Markdown 报告写到场景旁；check 可能改变当前 UV 集。需要持久化时由调用方或 workflow 显式组合保存，并检查前序步骤成功。没有保存步骤的检查或更新仍是合法组合。

Maya/Blender 后台场景处理遵循 staging；前台已授权增量工作可操作用户指定的实际工程。实际写入还受该 API 自身契约限制：例如 `maya.asset.save_scene` 对当前场景和目标检查 managed `projects/`、`runs/` 根及 protected path，并自动选择下一个版本；它当前没有按 `context.run_dir` 实施跨工作区权限隔离，前台调用它也受此限制。

`maya.asset.save_scene` 与 `blender.asset.save_scene` 共用 `core/scene_files.py` 的版本命名与真实 OS `.version_lock`；锁失败或超时拒绝保存，无无锁回退。保存结果以实际 `output.output_path` 为准，当前宿主文件名会随保存改变。Blender 只有在 `FINISHED`、非空文件、当前路径匹配与 `is_saved` 全部成立时报告 `save_completed=true`、`artifact_verified=true`。原始 `native_dirty` 如实保留；后台模式的 `clean_state=UNKNOWN`，保存 `SUCCESS` 只证明保存动作及产物。交互模式确认 dirty 时仍返回 `NEEDS_ATTENTION`。

后台 Blender 的宿主循环不消费窗口管理器的保存完成通知，不能用 `is_dirty` 证明场景可安全关闭。release 的新鲜探针读取实际运行模式；后台或模式未知时默认拒绝释放，只有独立明确的 `discard=true` 请求才可放弃所属驻留状态。即使显式 discard，仍须满足所属代次、进程身份与无 pending/active 操作。保存成功不得自动转换成 discard 授权；不强清原生 dirty、不重开当前场景、不维护另一套场景状态镜像。

`path_guard` 拦截配置的只读盘、发布源和 UNC 保护路径；它是协作检查，不是任意 Python 的操作系统隔离。不能将后台 staging 扩大为所有入口都只写当前工作区，也不能将前台授权扩大为绕过 API 的专有保存限制。

## 公共实现与运行时更新

后台 worker 和 adapter 组合共享 `hosts.file_ipc.FileIpcTransport`，文件在项目根 `ipc/`；部署根沿用 `CGI_PROJECT_ROOT`。该类只拥有本 worker 的原子收发、轮询、结果相关性校验和清理。启动、超时、进程退出与 kill 留在宿主 worker，Maya 前台 RPyC 不使用后台文件 IPC。warm proxy 的普通退出不关闭 resident，真实回收才清理其所属目录。

Maya、Blender 的单次和批次等待均检查所属宿主进程是否退出；宿主死亡会结束等待并保留失败结果。非正 `IPC_TIMEOUT_SEC` 对仍存活的宿主不设置时间上限，正超时继续使用原宿主回收策略。

目录发布变化可自动刷新 manifest 投影，`catalog_version` 不覆盖 MCP schema、核心模块或会话有效期。修改能力实现须提高对应 manifest 版本并生成目录；修改框架须分别刷新前端连接和后台 Worker，旧 STDIO 客户端需要重连。只更新文件、看到新目录版本或服务健康，都不足以证明核心已加载。

服务仍由 `cgi_pipeline.core.service_manager` 管理，共享 Worker 常驻。HTTP manager 只管理其前端；MCP 断开不停止 Worker。Worker restart 会影响后台 warm 场景，须先核 active/reserved/scheduled、broker ready 与已知任务状态，保留无关工作；solo 忙时 inspect 超时表示未知，不能当作空闲。更新后用新进程/连接和代表性实际回执验证，不自动停止整套运行时。
