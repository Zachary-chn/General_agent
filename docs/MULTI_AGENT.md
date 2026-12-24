# 本地多 Agent 委派

范围为 [P2](plan/MODULES.md)，只接入原型已具备的模型循环、运行入口、SQLite 和 Trace。其余 P1、P3 至 P7 不随本次交付宣告完成。固定版本、协议和测试入口见 [源码地图](SOURCE_MAP.md) 与 [S1、S2](plan/SOURCES.md)。

## 阶段交付清单

2026-12-16 · 按 V1.1 的单机 Multi-Agent Scheduler 范围评估，单机版已完成阶段交付。这里只判断调度模块，其他 Harness 模块仍以各自的交付状态为准。

|能力|当前实现|边界与验证依据|
|---|---|---|
|角色和动态委派|已实现。主 Agent 可直接完成任务、选择一个专用角色或同时委派多个独立任务。支持角色文件、不同模型绑定、工具范围和受信 Runnable。|脚本化模型验证选择和调用，真实模型的分工质量待验证。|
|并发调度|已实现。每批和每次运行有派发额度，跨运行共享并发槽与有界等待队列，排队与执行分别计时。|单进程事件循环。超出并行数时排队，超出等待上限时明确拒绝。|
|多轮协作|已实现。同批并发、按调用 ID 汇合。后续批次显式引用前批任务，主图能看到近期批次和剩余额度。|集成场景覆盖两项独立读取、一次依赖核对和父图写报告。前台按批汇合，后台可按任务 ID 等待单个前置结果。|
|上下文和文件|已实现。独立子图、输入快照和私有输出。主图可按需分页读取产物和答案。|同名产物不自动覆盖，主图显式合并。未实现递归委派和任意历史继承。|
|后台委派|已实现。显式派发、跨轮查询、等待单项、取回结果、取消和中断后显式恢复。|仅原会话的主 Agent 可以跨轮访问，不自动向空闲会话发起新请求。|
|状态和控制|已实现。批次查询、事件、用量、单任务取消、父任务回收前台分支和服务退出时统一清理。|外部操作和不透明执行器仍依赖协作取消，未提供强制终止任意 Python 线程的保证。|
|中断与恢复|有限支持。终态结果可重放，文件型子图按检查点恢复，配置变化或不确定的外部副作用会阻断自动重跑。|本机 SQLite，单写入进程。没有跨机器恢复和外部操作恰好执行一次的承诺。|
|结果聚合|已实现。返回各分支状态、答案、用量和产物，区分执行结果与可选文件验收，允许保留部分产物。|主 Agent 负责最终内容判断。结构检查不证明答案正确。|

**查看一次调度。** Service.schedule(run_id) 返回按模型回复分组的 batches、任务状态计数 counts、已占用和剩余额度 used 与 remaining、下一批上限 next_batch_limit。每项的 depends_on 记录显式引用的前置任务。capacity 是整个服务的瞬时容量，其他字段限于该运行。Service.children(run_id) 查看持久化明细，Service.child_usage(run_id) 查看记录到的用量。

**交付边界。** 已满足本地委派、并发执行、生命周期管理与结果汇合的基础需求。实际接入模型后的自主分工、串行与并行的耗时对比以及负载参数校准尚未验证。独立 DAG 编排、分布式调度和对外协议接入本轮暂缓。

## 调度框架图

```mermaid
flowchart TD
    U["用户请求 · 同一会话可多轮"] --> L["Lead Agent · 根据目标决定分工"]
    C["Coordinator · 角色、额度、近期状态"] --> L
    L -->|直接执行| T["本地工具"]
    L -->|delegate| D["Delegator · 角色校验、登记、固定输入"]
    D --> F["前台 · 归本次运行"]
    D --> B["后台 · 归服务"]
    B -.立即返回任务 ID.-> L
    F --> S["Scheduler · 共享并发槽和等待队列"]
    B --> S
    S --> W["Worker · 私有上下文、文件、检查点"]
    W --> V["汇总结果 · 独立检查交付物"]
    V --> R[("Ledger · 状态、结果、产物引用、用量")]
    R --> C
    R -->|前台按批汇合| L
    R -->|后台按 ID 查询和等待| L
    T --> L
    L --> A["合并成果或继续派发"]
```

### 一次不必等齐的协作

让 A 和 B 在前台分别读两份清单，C 在后台生成一份耗时的附录。C 返回任务 ID，主图收齐 A、B 后就能比较差异。附录准备好时，主图可以按 ID 取回。如果本轮先结束，下轮仍能找到 C。所有分支共享准入和限时。这里的分工由主 Agent 决定，调度器不会自动推断依赖。

### 后台操作与恢复

- 模型通过 `delegate(background=true)` 显式提交。前台默认等待结果。后台返回的 queued 表示已登记，后续仍可能因队列已满而被拒绝。输入副本在交回 ID 前完成，避免排队期间读到另一轮改写的数据。
- `background_task` 支持 list、status、wait、cancel 和 resume。wait 一次最多等待 30 秒，超时只返回当前状态。等待者退出不会取消后台任务。使用 `read_output` 分页读取原会话的后台结果和产物。终态写入原始运行的 child 事件，Coordinator 在模型请求前列出至多八个后台任务的 ID 和状态。空闲会话不自动调用模型。
- 宿主使用 `Service.background_tasks(tid)` 查找任务，使用原始 run_id 调用 `wait_child`、`cancel_child`、`read_output`。父运行结束或取消不影响已交给服务的后台工作。需要停止后台工作时按任务 ID 取消。服务退出时先收回所有 Worker，再关闭检查点与数据库。
- 重启后，`Service.resume_background(tid, task_id)` 可单独接续 interrupted 的本地任务，沿用原始任务 ID、输入、检查点和用量。角色配置变化或已开始的不透明执行器、外部脚本任务会阻断自动重放。不会为恢复子任务重跑已经结束的主图。
- [新增集成场景](../tests/test_background.py) 通过事件控制任务停留在指定位置，覆盖后台跨轮、排队时修改输入、长正文分页、会话隔离、取消与服务重启。恢复场景检查已写出的文件只写一次。上游选择见 [调研记录](plan/SOURCES.md)。

## Multi-Agent Scheduler 的整体设计

主参考选用 DeerFlow 3b088970（MIT）。从 [Lead 的路由规则](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/lead_agent/prompt.py#L556) 走到 [每轮与整次运行限额](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/middlewares/subagent_limit_middleware.py#L104)、执行器、[回到模型的委派记录](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/middlewares/delegation_ledger.py#L204)。Deep Agents 的角色规格和 LangChain 的原生多工具调用负责衔接本地模型循环。以一次 run 计派发额度，后台任务的可见范围为所属会话。

|职责|决策与实现|
|---|---|
|分工|主 Agent 根据角色能力、任务依赖和实际预算选择直接执行、单个专用 Worker 或多个独立 Worker。Coordinator 每轮从 Ledger 读取最新调度状态，注入有长度上限的任务概览。额度耗尽时撤下 delegate，读取已有成果和直接执行仍可用。|
|并发|一条模型消息中的委派组成一批。Coordinator 在进入工具节点之前分配批次身份并固定输入。框架扇出工具调用，Ledger 按原始顺序检查批次与运行限额。相对上游直接截去过量调用，本地保留配对的拒绝消息。Scheduler 的共享槽位限制实际并行数，其余调用进入有界队列。|
|依赖和汇合|同批任务独立执行。LangGraph 收齐工具反馈后主图才继续。需要前置结果的任务放在后续批次，通过 snapshot 和先前的 task_id 交接。已声明的引用在调度视图中显示为依赖，模型自行从文本推断的关系不会被冒充为已声明依赖。主图决定最终合并和部分失败处理。|
|生命周期|Service 提供按 run 的批次、任务、可用额度和全局容量视图。取消单个任务保留其他分支，父任务结束时收回未完成的前台分支，服务负责后台分支。持久化的派发记录负责去重，检查点负责续跑。恢复的同一批次不再次消耗额度。|

调度视图按需派生，沿用 SQLite 记录和当前进程的容量计数，不维护第二份可变任务表。主模型接收当前运行的调度概览和同一会话的近期后台任务状态，不把文件正文或子图轨迹拼进系统提示。根据下一轮输入动态决定后续工作，保留 LangGraph 的汇合点。后台分支只需在派发时交回任务 ID，后续工作由主图按需选择。

## 设计判断

以“分别读取两份库存清单，核对差异，交付报告”为例。主 Agent 决定哪些工作可以并行，两个读取者分别获得指定输入。核对者只拿主 Agent 选出的成功结果。若把报告交给能写文件的角色生成，主 Agent 可以要求交付 report.json，收到引用后检查内容，再决定是否采纳。读取者无须知道兄弟任务，调度器无须理解库存差异。

### 三个项目如何组织这条链路

|参考设计|可以沿用的部分|本地边界|
|---|---|---|
|[Deep Agents 构图](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/graph.py#L765) 先区分本地声明、已编译对象和后台任务。[task 工具](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/subagents.py#L741) 从角色规格生成说明，准备输入，调用子图，过滤状态并配对响应。|采用它的角色注册和工具委派方式。让模型在一次回复里表达并行意图，复用 LangChain 的工具分发和汇合，省去另一个规划器。|本地需在调用前登记任务、固定输入、分配私有输出目录，恢复时须识别同一次派发。因此保留 delegate 入口，使用显式字段白名单。没有让两个中间件同时接管委派。|
|[DeerFlow 任务入口](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/tools/builtins/task_tool.py#L1062) 先检查权限与上下文模式，再按需取快照，交给执行器。返回时把[运行状态与验收结论](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/tools/builtins/task_tool.py#L1449)分别传给主图。|沿用执行器独立管理资源的分工。父任务决定采纳哪些产物，子图不能自行宣告父任务完成。独立验收结论适合区分已完成、未达标和无法验证。|本地前后台复用同一个 Ledger 和容量池，等待完成信号无需轮询。|
|[DeerFlow Power 角色解析](https://github.com/luoxianzi/deer-flow-power/blob/8730ad80cdb6c811cbb9a055fdf72168f86d3ecc/backend/packages/harness/deerflow/subagents/registry.py#L107) 支持内置和自定义角色。[执行器](https://github.com/luoxianzi/deer-flow-power/blob/8730ad80cdb6c811cbb9a055fdf72168f86d3ecc/backend/packages/harness/deerflow/subagents/executor.py#L42) 为自定义角色提供递增回合预算，耗尽后可提取带警告的部分回答。|保留可用的部分成果并清楚标识中断原因。本地已有独立输出目录和截断文本，无需额外模型调用。|本地回合上限是明确约束。自动扩大预算会改变调用方预期，带外部副作用的重复执行还可能重复写入。不自动加预算，不把中间推理当成交付。|

### 谁持有什么

主图持有任务目标和最终答复。Registry 决定可选角色，Delegator 固定这次委派的指令、文件和证据。Ledger 持有派发身份和可重放的结果，Scheduler 持有进程内的活动句柄和槽位。子图检查点保存执行进度，TaskSpace 保存输入和已提交的文件。重启时先查 Ledger，已结束的任务直接复用，只有可安全恢复的中断任务才读取子图检查点。这个分工能覆盖本地并行、隔离、恢复和汇合。

### P2 交付契约 · 2026-12-16

主参考为 DeerFlow 3b088970（MIT）。沿用 [task_tool 的回传路径](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/tools/builtins/task_tool.py#L1449) 和 [acceptance_checks 的逐项检查与汇总](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/subagents/acceptance_checks.py#L2297)，参考同文件 693 行对完整 JSON 和解析限制的处理。Deep Agents b932f779（MIT）补充父子图的结果投影与私有字段边界。DeerFlow Power 8730ad80（MIT）补充部分产物保留的思路。使用本地类型化参数和私有目录，省去上游自然语言规则解析、沙箱探测和模型评分。

以生成差异报告为例，主 Agent 预先声明 report.json 应含 changes。子任务拿到相同要求。它可以正常返回一段总结，但只写了空对象。这时执行成功，JSON 结构验收失败。主 Agent 可查阅文件并决定如何补救，下一次快照不能将这段总结作为成功证据。即使通过结构检查，差异数值是否正确仍要由主 Agent 或独立评测判断。

1. 委派入口把检查要求和输入一起固定在派发记录。已有 required_outputs 继续表达存在性。新增 output_checks，支持非空、UTF-8 JSON 和可选的顶层必需键。两种参数共享八个输出文件的限额。只读或不透明角色不接受文件交付约定。
2. 子图负责执行，返回状态、停止原因、答案和已生成的文件清单。只有执行成功且声明了要求时才检查本任务的输出。检查器只读文件，不采信模型自行填写的验收结论。检查与执行共享本次委派的时间和容量预算。
3. Ledger 在同一事务中保存执行终态、验收明细和事件。执行正常但漏交文件不再写成执行失败。重放复用已保存结论，旧终态保留原始状态，旧存在性要求可从当时的产物清单还原。
4. 父图的工具回执和证据快照共享一个采纳条件。执行成功且所有声明项通过，或执行成功且没有声明项，才允许作为后续证据。失败和无法验证都保留明细供主图处理。原有末批工具错误仍按执行失败处理。
5. 参考 Deep Agents 的可见回答与私有 checkpoint 分离方式，保留可解析的委派回执。通用大结果卸载会截断整段 JSON，因此只对答案正文分页，由 Ledger 提供完整文本，不向父工作区复制子任务文件。

## 实现依据

|来源与定位|取舍|本地要复现的行为|
|---|---|---|
|LangChain 1.6.0 agents/factory.py _pending_tool_call_sends|直接复用按调用分发及 ToolMessage 汇合|同一响应能并发，结果回到对应的调用。运行时不再做第二次批量派发|
|Deep Agents K/middleware/subagents.py 841–1018，U/test_subagents.py 440、523、1577、1842、2089|适配角色选择、状态投影、结构化输出、非空尾消息及检查点定位。去掉递归 fork|子图独立输入与文件，只返回结果及交付物引用|
|DeerFlow H/agents/thread_state.py 233–359，H/agents/middlewares/subagent_limit_middleware.py 91–122，T/test_subagent_limit_middleware.py 205、261、276|适配派发键、终态保护和两层次数上限。拒绝保留可配对的工具响应|调用 ID 跨回复复用不混淆，重播不占新名额|
|D H/subagents/capacity.py 72–164，executor.py 105–171、2357–2442，T/test_subagent_executor.py 2381、3306、3947、4114|使用单事件循环的 asyncio 准入原语，区分等待与执行时间。保留清理完成之前的容量所有权，去掉远端执行和独立后台循环|取消竞争、饱和、部分失败、服务中断与恢复|

以上为行为适配和框架依赖，不整段复制上游代码。新增行为包括按任务隔离的文件快照、持久化派发记录及不透明处理器的保守恢复策略。

## P2 收尾和验收的取舍

下表沿用 D（3b088970，MIT）和 A（b932f779，MIT）的版本。前台和后台共用这些执行约束。

|参考实现和失败测试|本地决定与验收|
|---|---|
|D H/utils/file_io.py 82 的 await_drained，H/subagents/executor.py 2181–2205、2399–2456，T/test_subagent_executor.py 2381、3306、6506、7360|借用等待实际退出再释放资源的原则。LangChain Core 的默认 ainvoke 和同步 RunnableLambda 将同步工作移到执行器。取消等待者后仍须等工作返回。用户取消、执行超时优先于退出错误。暂不引入上游后台监管器，收尾时间可能超过执行预算。|
|D H/agents/middlewares/tool_receipt.py 108–155 和 H/subagents/executor.py 471，A K/middleware/subagents.py 852–884|继续从子图投影答案，同时核对最后一批工具返回的真实状态。末批有错误时禁止作为成功证据，后续整批成功允许恢复。这是本项目的保守判据，上游的回执本身不判定任务成败。复用现有工具事件和检查点，不重复保存参数和内容。|
|D H/subagents/acceptance_checks.py 307、693、877，T/test_acceptance_checks.py 118、151、162、251|仅覆盖私有文件的存在性、非空与 JSON 结构。暂不加入命令分析、其他文件格式或验收表达式。|
|A K/middleware/rubric.py 1–10、491，U/middleware/test_rubric_middleware.py 335、464、490|独立评分 Agent 可以反馈并限制返工次数。当前三类故障都有确定性判据，增加模型调用无助于判断线程是否退出或文件是否交付，暂缓引入。|

### 调用约定及限制

- delegate 的 required_outputs 使用单层文件名，空文件满足存在性要求。旧字段 missing_outputs 仍列出该列表中未交的文件。output_checks 每个文件只声明一条，若同时出现在两处，采用更强的检查。只读角色与没有 TaskSpace 写入接口的预编译角色在准入前返回 outputs_not_supported。
- 例如 `{"instruction":"生成差异报告","output_checks":[{"name":"report.json","kind":"json","keys":["changes"]},{"name":"notes.txt","kind":"non_empty"}]}`。kind 也可取 exists。non_empty 按字节判定，json 检查完整 UTF-8 文本和可选的顶层键，不验证字段值。单文件沿用 2 MB 上限。
- Service.children 与主图收到的 JSON 都含 acceptance 和 usable_as_evidence。acceptance.verdict 可为 not_requested、not_run、passed、failed 或 unverified。未要求检查时为 not_requested，声明过但执行未成功时为 not_run。逐项明细见 acceptance.checks。缺文件的原因 missing_required_output 现在记录在对应检查项。只要有明确未通过项，汇总结论即为 failed，其余项目仍逐项保留。无法检查的项目单独记录 unverified。
- 升级时 SQLite 增加可空的 acceptance 列，既有记录不改写。新调用者须读取 usable_as_evidence 决定是否引用，单看 status 无法判断是否达标。不可采纳时 delegate 工具状态为 error，主图仍能读取已提交的产物。正文超过 4000 字符时 result_truncated 为真，按 result_length 和字符偏移调用 read_output，省略 name 读取正文，提供 name 读取文件。检查点定位只保存在工具的私有 artifact 中。
- 对可见消息中的最后一批 ToolMessage，任何 error 都会阻止正常答案成为成功证据，原因是 unresolved_tool_error。判断不依赖报错文案。新一批全部成功可以恢复，但不证明解决了先前的错误。探索性调用失败也可能使判定偏保守。无法观察不透明执行器未返回的内部消息。
- 对使用 Runnable 默认 ainvoke、同步 RunnableLambda 及其直接透传的 RunnableBinding，取消后等工作线程返回才释放名额。原生异步调用直接传播取消。任意自定义异步实现内部另开的线程仍由实现方负责。线程永久阻塞时，取消和服务退出也可能等待。截止时间触发后，清理异常只记录类型，不覆盖 execution_timeout。

## 调用链与所有权

1. [service.py](../harness/service.py) 在服务启动时持有一个 Registry、Ledger 和 Scheduler。open_service 接受 registry 和 limits。默认有 general、research、verify 三个角色。可在数据目录放 roles.json，格式为 [Role](../harness/subagents/specs.py) 的 JSON 数组。模型别名通过 Registry 的 models 显式绑定，未知模型或重复角色使启动失败。
2. [runtime.py](../harness/runtime.py) 按角色构建工具视图。只有主图持有 delegate、background_task 和 read_output。Worker 需通过宿主策略逐项授权 MCP 工具，连接随子图独立开关。技能内容沿用根运行版本，读写和脚本授权按角色计算。沙盒产物进入该 Worker 的 TaskSpace，沿用原有交付检查。主图一次响应内每个待执行调用由框架分发，调用 ID 负责协议配对，派发 ID 在写入主图检查点之前生成，防止同一运行多轮复用调用 ID。重放同一派发时沿用该 ID。
3. [delegation.py](../harness/subagents/delegation.py) 处理角色、输入范围和投影。isolated 仅传指令和指定文件。snapshot 另附当前用户请求前 3000 字符和至多四个可采纳的任务摘要（本次运行或同一会话内的后台任务），每个最多 1500 字符，带来源与是否截断。禁止任意打开父图历史、同批兄弟结果或跨会话产物。快照不自动选择语义相关历史。
4. [ledger.py](../harness/subagents/ledger.py) 在 runs.sqlite 增加 delegations 表。同一 run、派发消息和调用 ID 只有一个持久化任务。每次迁移校验旧状态和 attempt，并与 child 事件同事务提交。每次响应按工具出现次序决定限额，不按协程竞争次序。完整任务可通过 Service.children(run_id) 查询。Service.child_usage 汇总已记录的工具图模型用量，未上报用量单列；不包含摘要模型等独立请求。
5. [scheduler.py](../harness/scheduler.py) 只在本机单事件循环内管理容量。默认并行 3、等待 9、单次响应 4、单个 run 10。排队上限 12 秒，执行上限默认 75 秒，角色可覆盖。上述均为实现默认参数，未经线上负载校准。Service.cancel_child(run_id, task_id) 单独取消，主任务退出会清理未结束的前台分支。持有槽位直至协程退出，重复取消不重复清理。依赖执行器协作响应取消，无法强制终止外部系统的操作。
6. [workspace.py](../harness/subagents/workspace.py) 在委派时记录输入摘要，执行前校验后复制，发生变化时拒绝静默替换。文件位于 workers/任务ID/inputs 和 outputs。输出优先覆盖本任务的读视图，写入后记录名称。主图按引用读取，明确决定如何合并。调用方可用 Service.read_output(run_id, task_id, name) 读取指定任务的产物。失败和超时允许取回已经写成的文件，不能将其当作完整交付。

## 恢复边界

框架子图使用独立的 worker 线程标识和同步提交的检查点。开始新尝试时复用已结束的结果，普通文件型子图若中断则检查原有输入和检查点。角色指纹变化、已启动的不透明 Runnable 或带脚本执行权限的任务都会阻断自动重放。人工取消的子任务不会自动复活。运行结束只代表主图返回，仍需检查子任务结果和最终交付物。

Registry.compiled 接受受信的预编译 Runnable，按 messages 输入并返回 messages 或 structured_response。其内部权限、回合预算和清理必须由调用方保证。它不自动获得工作目录或内置工具。此类任务仍受宿主并发和执行超时控制。原生角色可配置 max_turns 与 token_limit，按模型响应回填检查额度，不能提前预知单次调用的真实 token 开销。中断的外部操作没有恰好一次保证。

## 验收入口

- [调度故障用例](../tests/test_scheduler.py) 通过事件屏障控制名额移交、排队、重复取消及收尾竞争。测试重放和旧尝试写入。
- [图集成用例](../tests/test_delegation.py) 包括同名文件冲突、混合角色、部分失败和跨服务重启的子图续跑。[边界用例](../tests/test_delegation_edges.py) 覆盖输入变化、不透明任务重放、父取消、预算及截断。
- 从仓库根目录执行 `python -m pytest -q`、`python -m evals.run`、`python -m evals.delegation`。后者固定读取和核验角色，唯一改变核验阶段能否获得先前返回的证据。两组均须正常结束并产出合法 JSON，只有快照组应答对差值。读本地 `evals/delegation-offline.json` 时分开看执行状态和隐藏判据。
- 离线实验使用脚本化模型，验证真实工具、隔离、汇合与证据交接。没有验证真实模型能自主选择正确分工。真实模型配置后运行 `python -m evals.delegation --live`，只给自然语言任务，允许合理的串行或并行路径。此模式会向配置的模型发送评测输入并可能产生费用。
