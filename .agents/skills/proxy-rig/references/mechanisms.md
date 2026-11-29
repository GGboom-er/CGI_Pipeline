# 机制与当前能力边界

仅在本次链路涉及对应机制时读取。下列为当前 owner 已实现的能力，API 参数、支持范围和拒绝原因仍以当前机器契约及回执为准。正常作业顺序唯一归 [SKILL.md](../SKILL.md)。

## BS、变形器与数据继承

- BS 名字、控制器名、当前零权重都不判定实时。先区分 ABC、无变形器静态目标、实际
  geometryFilter 输入目标（含 skin/FFD），再按实际组件保护作用面。
  FFD 可保留既有输入，不宣称支持任意 FFD 目标重建。
- region_candidates.supported 只代表可提取映射，不替代链顺序与实时点编号验证。
  有实时保护面不代表其余面也保留；确有余面仍整件保留须提供
  retention_evidence={basis: structure|native_dependency|user_accepted, evidence: 具体依据}。
  必要少量支撑可以保留，不能只写“带BS/实时/不支持”；required_preparation 必须先处理。
- world/local origin 按原值继承；inbetween 保留 item 激活权重、相对与绝对模式、插值曲线、
  重复增量和映射后的相对组件及相对位移；即使减面后没有位移也保留中间帧以维持过渡。
  多 geometry、组件/差值数量不符、缺源点对应、切线空间或未支持链各报实际原因，
  不统称“非本地空间不支持”。
- 沿实际 inputGeometry/outputGeometry 读取并保持变形顺序；skin、BS、wrap 按各自机制重建，
  其他 geometryFilter 先尝试复用原节点的几何成员、组件与绘制权重映射，保留原驱动；
  不因为类型名称不在名单中就拒绝。实际无法加入新几何、映射数据或验证结果时，记录具体原因。
  BS → proximityWrap → 输出表示先 BS 后 wrap；Inputs 倒列时 wrap 在上、BS 在下。
- 继续连接原实时目标时，按真实目标点域保护完整编号，不以当前稀疏差值缓存推断长期作用范围。
  拼接后可按来源点排序恢复原索引，
  不补虚点、不放宽对应守卫。缺点、重复点或编号无法恢复时保留实际作用范围并说明限制。
- skin 或 wrap 输出的实时目标只有一个原生 skin，可带一个上游存储差值 BS（无外接目标），
  先核顶点数和面顶点编号；完全相同才核重建链，可按输出保留源点映射一同重建，继承BS差值、遮罩
  和驱动；空差值表仍保留实时通道。内部目标已有全零蒙皮行须原样映射，非零区域沿既有
  清理步骤处理；不填造权重、不把零行当损坏。最终核零行身份及其余行的正常约束。
  仅实际重建的目标解除旧编号限制，其余目标继续保护；
  目标上 skin 后的共享变形器沿原节点增加成员并映射组件和绘制权重；FFD 继承原格子和驱动。
  冻结或绑定原几何的 FFD 需要原始映射，不能直接当成普通共享成员处理。
- proximityWrap 在原输入空间施工，结果加入原节点独立几何成员，继承驱动物、参数与绘制权重，
  不转 skinCluster；其上游原生 skin 目标可沿相同映射重建，继续接 BS，不冻结动态输入。
- BS 创建用 frontOfChain=True、suppressDialog=True 规避已有 wrap 时的交互确认，
  不改全局提示，仍验证真实计算链。

只优化配置 cache 输出；cache 外仅审用途/依赖，discard 要明确 UUID、理由与证据。
控制器、joint、有效约束/表达式和附着保留，不全场 cleanUpScene 或通配清理。
UV 套数不拒绝、不拆组：当前有效 UV、材质、软硬边和法线锁定语义须继承；额外 UV
按现有机制携带，不要求继承其数据，缺失或为空不阻断，不复制或重排当前集。无数据惰性幻影不比集合身份、不用 copy 物化。
清理前按 shape UUID 记录实际当前集和有效数据集；复开只核当前有效 UV，不再读取已删原件。
旧 build 未记录来源当前集时，仅验证当前输出有源声明集合中的有效数据，不虚构旧当前集身份。
点位检查取绝对1e-5与相对2e-7的较大者；大模型已接受的约0.000122单位尾差不阻断。
重建实时目标的惰性BS缓存按稀疏增量等价性及此容差核对，允许数值零项被原生省略；
同时核实时目标实际源点对应、原生绑定与上游BS。存储corrective组件和差值仍按1e-8严格比较。
不新增姿态检查、权重总量预算，LBS/DQ/混合模式统一按原生 skinCluster 继承。

## 固定施工与最终验证

- 静态减面缓存归 `mesh_reduce/reduction_cache.py`，在 regions.construct 和普通 construction._piece 的绑定前使用，按输入与几何实现指纹写压缩 JSON；缓存只含拓扑、点、UV、材质分配、法线及来源点映射。命中后用现有 mesh_io 创建新的静态几何，再走原蒙皮、动态目标、BS中间帧、共享变形器与显隐迁移。首次制作自动积累缓存，后续无需额外打开旧候选；旧方案没有缓存时正常制作生成，不为补缓存复开历史文件。
- 三阶段 job 由 `proxy_rig/job.py` 调用现有 owner，通过 open_scene 打开源副本后，在同一会话调用 prepare_job，build_job 之后仍须实际阅图，deliver_job 之后核最终变化图及自有进程退出。motion_checks 必须是已确认的具体控制插口和值，不按名字猜；抽测读取原值并恢复，失败返回 PARTIAL 并保留会话。close_session 仅用于明确属于本任务的独立 Maya，退出结果仍由 gui_session.status 核实。

- `pipeline.rig.proxy_plan` 在服务侧复用 `proxy_rig.decision_plan` 与原 `plan.validate`，不启动 DCC。`reduction_percent=90` 是减掉90%，0是保留；每个 cache 来源恰好属于一个施工组，另设 merges 表示各自减面后合并。区域和 `search.work_groups` 的 faces 可写 all、protected、reducible、当前面号或 `{ranges:[[起,止]]}`（含两端），只从本次 inventory 展开，不套历史面号；原生四边环等 search 参数仍由现有施工器处理。支持的实时作用面自动保持，余面按指定幅度处理；也可明确分区。`review_parts` 只填 id、label、sources，原面数由接口统计。计划有效不等于原生绑定或视觉通过，apply 仍核现场指纹与绑定，结果仍需看图。错误决策不产计划；缺会话端口明确返回 requires_binding，不猜会话。
- 少量决定直接传 decisions；已有机器生成的大量原生边选择等数据用 decisions_path 指向同结构的托管 JSON，二选一，不经会话重复传输大数组。选择仍须对应当前模型；生成器不将旧方案视为自动认可，也不省略当前计划及现场检查。

- 正常每角色只启动、关闭独立 Maya 各一次，打开 Master 副本和最终成品各一次；临时试调、候选和返修留在同一现场。旧方案缺基线只作参数参考，不为此打开历史文件。
- 项目专用 `|Group|Geometry|data` 是固定删除项，通过 `preparation.master_data=true` 整组删除，不做用途、连接或内容判断，也不单列复核；其他准备按各自流程处理。
- 普通构建用 mesh_reduce.construction，区域用 mapped；来源权重准备一次，内存清理 →
  静态减面与源点映射 → 静态兼容合并 → 每个最终输出绑定一次。不做最近点转移或代理累计减面。
- 原 bindPreMatrix、geomMatrix、skinningMethod、blendWeights、驱动、显隐、集合和材质继承；
  合并关闭历史并恢复原上下文，不额外复制/拷权重。新skin写数组前关闭归一化，写完恢复原
  设置，避免Interactive即使setWeights(False)仍填造全零行。输出 displaySmoothMesh=0，源状态不改。
- 权重沿 dair_inspired 适配，参数以本次 plan/API 为准：微权重比例清理，超限点才局部拟合，
  邻域有限参与，不全模型平均平滑。最终回读实际非负、总和、K与正权重下限，不能以
  maxInfluences 元数据代替扫描。内部批次仅安排读写；移除全零关系不删 joint。
  数值计算沿登记运行时，Maya 采集/写回，不另建环境或将 SciPy 导入 Maya。
- retain_sources=true；原件在原父级隐藏 cgi_proxy_originals 容器，允许原生数字重名后缀，
  清理仍核精确记录路径、父级、UUID与全部子节点，不按名字批删。
- 清理前后核输出表面与连接；共享变形器/combinationShape 驱动和有效原件改归 binding_inputs。
  当前点位不变不能证明动态驱动可删，删除连带损坏时撤销，不关闭守卫凑通过。
- controller_options 按现有 Tag、作者集合及实际曲线用途确认，不全场曲线批打 Tag。
  Tag随文件保存，Parallel/GPU/视口是宿主状态，不嵌 scriptNode 强制用户环境。
- 最终只复开一次，例行核输出身份/面数、UV材质、实际权重、BS驱动/组件和共享边界；
  full 另展开静态 BS 增量和遮罩，用于开发回归。
  表面、变形输入、帧和显隐证据成立才复用已阅候选图，保留原拍摄 scene/time；仅补变化标签。
  复开后确需补拍材质图时，临时使用 Maya 原生即时材质加载，重载贴图并批量拍摄后恢复原加载模式，避免并行加载尚未完成就拍成灰模。
  只复用图或只拍默认灰材质时不刷新贴图，不改材质、贴图路径或保存场景。

日常不逐角做整链 undo/redo 演练、全套单测、独立权重重跑或 A/B 工艺比较。
实现/插件/环境改变或真实异常时做对应回归，单测不代替宿主和视觉验收。


## 局部返修接口选择

现有普通输出用 geometry_search，区域输出用 region_search；source_uuids 可限定普通合并来源。原 keep/protect 补做用 revision.promote.reduce_entries/region_entries，按当前 plan 契约重新核实际拓扑/依赖，保留原件；不重建无关输出或改写旧 build。具体结构只查当前 API/源码，不在本 Skill 复制 payload。

revise 默认只留现场；candidate_saved=false/session_marker 不代表已落盘。deliver 审查通过后保存一次候选检查点，确需中间保存才 save_candidate=true。场景丢失后仅恢复已保存检查点与其后未保存决定；检查点改名后按 capture 签名建立证据归属。verify 要打开对应成品；report 只组合已存 build/views/validation/review，不为改报告逐角开 Maya，也不宣称新验模。

## 当前能力边界与仍需核实

- 已实现：上述几何/变形继承、局部 revise、原生数值检查与 delivery_state 的交付状态记录。
- 仍需 AI 核实：准备项是否适用及已执行、实际阅图、保留理由是否成立、交付目录是否符合用户范围。当前没有覆盖全部准备阶段的强制状态机或统一文件发布后置检查。
- 已知源与替代物的普通/区域/多源替换由 `finalize_preview/finalize` 的迁移 owner 根据施工映射接管原用途，不要求 AI 逐条批准外连。只有回执指出实际用途未接管、对应输出不明或迁移失败时，才诊断该范围；不把连接存在当作保留旧网格的理由。
- 以下 `discard_meshes/discard_shapes` 及 `dependency_resolutions` 描述的是没有明确替代物的额外删除，不是源模型迁移或 `auto_old_proxies` 的必经步骤。该入口追踪有效输出用途；确有歧义时 AI 才提交有证据的 UUID 与 `graph_signature`，有效绑定依赖保留，无法查明则保留该次缺口。旧经验中逐项查连接的做法只用于这一诊断范围。
- 对 cache 外的旧代理，`prepare_preview` 接受 `preparation.discard_meshes` 的明确 UUID，返回可删、保留和未决路径；多 shape 时列出每个 shape，须用 `discard_shape_scopes` 对该 transform 的所有 shape 给出 UUID 和依据。AI 追查后可用同一 `dependency_resolutions` 契约交 `prepare`。接口拒绝过期指纹，按受支持的数学节点组件插口保护下游绑定，未知算子保守拒绝；删除时核其他节点身份和 cache 几何、变形输入及显隐。这不能代替对未知连接实际用途的判断。
- `discard_shapes=[{uuid,evidence}]` 预览明确无用的 cache 外 mesh shape；prepare 同条目须带预览返回的 `graph_signature`，连接或脚本变化后须重新判断。仅删除所选 shape，保留父 transform 和其他 shape；实例、脚本引用、受保护的下游消费者或未知节点拒绝，检查其余节点、同父形态和变形输入及 cache 几何/显隐。Maya 自动删除的独占施工历史须证明无其他有效出口，否则回滚。即使人工有 discard 证据，整件删除的受支持组件链到达 DAG/变形器/约束时守卫仍拒绝，不能承诺解除所有已判断为无效的绑定侧连接；遇到时保留现场与证据，记录缺口，不强行断线或称清理完成。
- `preparation.static_bs_targets` 处理仅向当前 cache 输出 BS 输送几何的本地静态目标；目标具有变形器、缓存、其他用途、多 shape 或本身是 cache 输出时拒绝。`prepare.visibility_switches` 接受显式无输入驱动和预期发生变化的显隐输出；检查所有下游用途，发现未声明的显隐、骨骼等消费者或不支持的中间节点则拒绝，结果检查不通过时回滚，保留锁及原连接。
- 角色成品和减面方案按 `projects/<业务项目>/proxyRig/<角色名>/` 独立管理，过程与回执留在已绑定任务工作区；旧任务绑定不迁移。`trial_session` 保留每组的临时 Reduce 节点供反复调参，预览只用于视觉判断，不等于完成表情和权重继承；结束临时会话后使用正式 plan 施工。源几何、输入或帧变化时须结束并重新试调。
- 遇到不明或矛盾的保留理由，保留候选和连接证据，核对有效数据流并处理当前 owner；不按角色写删除脚本、不带矛盾理由放行。

相关代码由 CGI 仓库的 `src/cgi_pipeline/capabilities/maya/asset/proxy_rig/` 维护；代码、契约与回执分别核实。

### 判断变形顺序

从最终输出 shape 的 `inMesh` 追真实的数据连接，逐层解析对应的 `outputGeometry[index]`、`input[index].inputGeometry`、`groupParts` 等。inventory 的 `deformers` 在 1.11.2 按节点名称排序。实际 `BlendShape.outputGeometry → skinCluster.inputGeometry → shape.inMesh` 归蒙皮前静态分支。若数组里看起来顺序相反，仍以插口为证。将 BS 的特殊目标空间设置与节点在几何链上的顺序分别检查。

同类误判的区域试减及驱动复位证据见 E021《沿网格插口判定静态修形分支并试减》。
