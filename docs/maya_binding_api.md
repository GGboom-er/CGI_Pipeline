# Maya绑定的API操作与复用

PL342，2026-11-04。参数真相源是capability.yaml及api_help；本文说明操作分层、数组协议与验证方法，不复制完整接口目录。

PL221 将同类审查扩展到全部 Maya 能力与共用层，逐项源码、当前限制和代表性实测见任务工作区 `outputs/peer_api_audit/maya_api_audit.md`；源码审查、合同测试和原生 Maya 通过分别记录。

## 什么算真正的API操作

调用已有、登记且可复用的能力，传明确的结构化参数，由能力负责目标解析、输入校验、宿主操作、失败恢复和结果回读。例如skin.set_weights收到mesh与数组文件，完成一次完整权重替换；调用者无需知道其内部如何执行MFnSkinCluster。它可以处理整个模型，不应被切成每个顶点一个业务调用。

MCP是传输入口，execute_api是派发器；它们传了一段脚本，不等于脚本里的节点、蒙皮和查询已经使用各自的能力API。把整段龙灯脚本换名字再注册，也没有形成通用原子能力的复用。

Maya 内的 `api.execute_local` 与服务的 `execute_api` 是同一批已登记能力的两种入口；两者都按合同验证结构化参数并返回该能力的回执。集成测试可以通过通用代码入口启动测试设施，只有测试设施中实际经过公开 SDK、留有各项原始回执的业务动作计作能力复用。直接的 `cmds` 夹具、故障注入和独立测量不计入。

能力内部调用maya.cmds或OpenMaya都属于正常实现。原生数组写入使用API 2.0并复用已有MPxCommand，记录写前/写后数据，支持真正的Maya Undo/Redo；仅在Python里调用setWeights不会自动获得原生撤销。

龙的分组顺序、硬软区含义、缝口归属、控制布局和权重曲线属于项目计算。它们在Maya外生成数值和API调用计划；宿主场景读写逐项走公开能力，注册工作流可以组合这些能力。PL342的项目计划器没有maya导入，没有通过exec_code运行绑定业务。

## 本次修正的操作链

1. 场景盘点：maya.asset.maya_get_scene_info区分输出shape和intermediate Orig，不把蒙皮前后几何重复计数；nodes.resolve/inspect_many和maya_get_hierarchy负责身份及层级。
2. 几何取数：maya.scene.geometry.inspect完整读取点、网格面索引、边界边或NURBS CV/结点矢量；拓扑分析与缝口计算在项目层完成。
3. 精确几何：maya.scene.geometry.create创建网格或开放NURBS；controls.create处理预设控制器与零层，joints.manage处理骨骼，nodes.create与hierarchy.edit_many处理DG节点和显式父子关系。
4. 驱动：attributes.schema添加属性及范围，attributes.set_many设置数值、矩阵与通道元数据，connections.edit_many接线；transforms.get/set_many操作明确坐标空间。
5. 蒙皮：skin.bind建立绑定姿态和skinCluster，skin.set_weights批量写权重与DQ混合权重，skin.query_weights全量回读。
6. 属性迁移：先用attributes.inspect/get_many和connections.inspect_many读取旧声明、值与连接，再组合schema/set_many/connections.edit_many；核对新入口驱动后隐藏旧操作入口。原项目默认值迁移到Prop的结果另有现场证据，不推断已处理任意动画曲线迁移。
7. 验证：完整几何、权重和矩阵回读独立验算，图快照有截断时不得判图相同；save_scene后用maya_open_scene重开，再读全模型。

保留未保存现场使用save_scene的action=snapshot和明确管理根目标；它导出整个内存场景，回读确认原场景文件名、dirty状态、选择和帧不变，目标存在仍升版本。普通save仍要求当前与目标处于管理根，失败恢复已命名源会话，磁盘上的部分输出须按返回attempted_path检查。

初版十五控使用的局部CV cluster也有登记入口：deformers.manage的components接受同一NURBS曲面的精确二维CV范围。当前五红九绿方案使用矩阵驱动CV，不必重建已经弃用的隐藏cluster网络。

## 权重数组

set_weights三种输入只选一种：完整替换行vertices、稠密weight_data对象、或管理工作区中的data_path NPZ。NPZ字段为vertex_indices、influences、weights，可附blend_weights；矩阵形状是顶点数×所提供影响骨数，未提供的其他影响骨列清零。行和须在normalization_tolerance内接近1；不是相对增减权重。

query_weights默认只观察50点，并明确标truncated；完整导出必须all_vertices=true。显式vertices超过max_vertices会报错，不能截断后成功。大模型使用data_format=npz及新的绝对output_path，不返回成千上万次重复的骨路径。

原4096顶点、256影响骨和65536权重值限制已移除。实测覆盖10万点×8影响及5000点×300影响；这说明通过了这些规模，不承诺无限内存。数组、前后快照、原生命令及回读都会占内存，文件传输减少JSON膨胀，并不使Maya内存消耗消失。

原生写入按MFnSkinCluster.influenceObjects的物理顺序组织数组；indexForInfluenceObject的逻辑槽位用于matrix/bindPreMatrix，不能混用。节点与影响骨的UUID用于原生命令执行及撤销时核身份。锁定影响骨不允许被暗中改权重；多个skinCluster要求明确目标。

输入/输出数组仅限CGI projects或runs管理根，NPZ禁用pickle，输出独占创建，不覆盖已有数组证据。文件导出不属于Maya原生撤销范围。

权重写入和几何创建只解压该操作用到的 NPZ 字段，先核对数组头、实际字节和目标维度。文件格式与目标数量不匹配时在写入前拒绝；不会因为归档里附带一个无关数组而把它载入 Maya。

## 场景操作语义

- 写入接口超过显式max_items预算时整项报错，不写前半项再返回成功；读取接口保留观察预算和truncated。预算属于一次请求，不能解释成Maya节点或顶点的原生数量上限。
- typed matrix/vector/array按原生签名写入；float/float3回读允许原生32位浮点舍入，double和矩阵保留相应精度校验。
- transforms的world/object指Maya坐标空间。object使用旋转后的物体基，不等于Channel Box的父级局部TRS；后者使用attributes.set_many。组合TRS通过一次xform提交，避免三次设置改变物体基后使位移漂移。
- Maya可能为double到angle接线插入unitConversion；连接验证沿转换节点判断，断开时移除真实目标边，不删除可能有其他消费者的转换节点。
- 先接uvPin.deformedGeometry，再设置coordinate；Maya在首次连接时会初始化coordinate[0]。跨能力编排要核最后结果，单项写后正确不能证明后续节点初始化没有改值。
- 新节点、控制器和关节的显式重名会拒绝。写操作使用独有undo chunk，失败只恢复自己的操作；首项失败不能撤掉前一个用户操作。嵌套atomic批次另核外层回滚，磁盘副作用不作回滚承诺。
- maya_open_scene默认force=false；有未保存修改即明确拒绝，不弹窗口等用户。只在明确属于本任务的已保存副本上使用force=true。
- `execute_batch` 的只读调用无需开启 Undo；会写场景的 Maya 批次按已解析模式和声明效果建立撤销边界。`atomic=true` 约定首错停止，具体是否撤销看 `rolled_back`。磁盘写入、引用切换和宿主设置需要各接口自己的恢复说明。
- 已派发但未收到可信回执时保留原任务编号并返回 `NEEDS_ATTENTION`，先查实际场景和产物。审计写盘失败单独披露；已有成功回执不能因日志失败被改成“没有派发”。这两类情况都不能自动重发。

NURBS数据使用Maya结点矢量约定，数量为CV数+阶数-1；曲面CV按U排、V最快。读写保留有理CV的w；创建目前只支持open形式，读取closed/periodic会保存形式声明，重新创建时明确拒绝，不能悄悄改成开放曲面。geometry.inspect不导出材质、UV或构建历史；曲线arc_length明确为object空间。

## 换载与验收

能力源码修改后更新对应manifest并重建catalog；常驻能力按版本受控刷新。框架及原生插件类修改后在自己拥有的隔离实例重启，并以PID、源码指纹及新版独有行为确认换载。cmds里能拿到一个同名函数，不证明插件命令已注册；以pluginInfo的loaded与command登记及实际数组往返确认。

隔离GUI的端口监听不代表启动完成。启动过程若仍停在modal插件提示中，会把后续操作合入启动命令的撤销记录。先处理自己实例的已知启动提示并等待启动后的空闲事件，再做业务和原生撤销测试；不处理别人的Maya提示。

独立会话的 Notes 启动只会自动加载本次显式批准的插件。新版 Maya 前台桥接只监听本机；已经存在的旧宿主桥接要在该宿主正常重启后才换载。

PL342使用exec_code的剩余场合是测试设施：运行时身份诊断、隔离启动提示处理、故障夹具及独立原生Undo/Redo事件。它们没有计为控制、建图、绑定或权重等业务API调用。

实测记录、逐接口映射、异常用例与边界见项目工作区outputs/binding_api_audit.md；可复用计划器在Notes的Projects/YSJ/scripts/dragon_ribbon_api_plan.py，图描述与独立验算另分文件。它是本龙布局的项目配方，迁到别的模型须准备该模型的几何语义与参数。

原生依据：[MFnSkinCluster](https://help.autodesk.com/cloudhelp/2025/ENU/MAYA-API-REF/py_ref/class_open_maya_anim_1_1_m_fn_skin_cluster.html)、[MFnNurbsSurface](https://help.autodesk.com/cloudhelp/2025/ENU/MAYA-API-REF/py_ref/class_open_maya_1_1_m_fn_nurbs_surface.html)、[isConnected](https://help.autodesk.com/cloudhelp/2025/ENU/Maya-Tech-Docs/CommandsPython/isConnected.html)、[xform](https://help.autodesk.com/cloudhelp/2025/ENU/Maya-Tech-Docs/CommandsPython/xform.html)。
