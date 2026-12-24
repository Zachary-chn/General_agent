# P3 · 上下文工程设计

2026-12-17 ｜ [实现与验证](../CONTEXT.md) · [核心模块总览](CORE_DESIGN.md) · [规划入口](README.md) · [版本与许可](../SOURCE_MAP.md) ｜ 下文保留开发前的调研与方案对照。

## 一次请求要解决什么问题

用户要求对比两份库存表，保留原件并明确列出缺值。主 Agent 已经委派两个读取任务，其中一个返回几万字，另一个仍在后台运行。下一次模型请求必须看得到原始要求、前一个任务的可用性和回读方法、另一个任务的 ID 与状态，还要给实际工具定义和回答留出空间。几轮后用户纠正了单位，旧摘要和历史中的单位不能覆盖新要求。

**设计选择**　主链路采用 Deep Agents 的滚动摘要机制。保留 LangGraph 的消息和摘要事件，扩展本地窗口估算、工具制品和请求投影。以 DeerFlow 补充最后一次发出前的窗口保护。每个主图和 Worker 图独立计算请求窗口。P1 负责所有物理调用的消费与副作用记录，P2 继续维护任务身份，P4 决定哪些长期事实仍然有效。

## 源码依据和现状

主参考 Deep Agents b932f779，辅助参考 DeerFlow 3b088970，均为 MIT。核对了本机 deepagents 0.7.49、langchain 1.6.0 和 langgraph 1.3.3 的锁定版本。其中 `deepagents/middleware/summarization.py` 在安装包与参考快照的 SHA-256 一致，其他文件按下表标注的来源判断。

|入口|观察及采用方式|
|---|---|
|[Deep Agents 构图](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/graph.py#L804) 与 [摘要工厂](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/summarization.py#L1958)|主图、声明式子图分别装配摘要中间件。直接复用公开工厂，传入本项目 token_counter、受 P1 计量的 summarizer 和按图隔离的 backend。SDK 在有模型窗口时默认于 85% 触发，目标保留最近 10%，无 profile 时回退到 170000 tokens。小窗口必须先解析真实上限。|
|[awrap_model_call](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/summarization.py#L1808) 和 [cutoff 解析](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/summarization.py#L577)|依次计算有效历史、估算系统消息和工具、缩短旧调用参数、选择摘要边界、并行归档与生成摘要、返回状态更新。复用原生事件、会话 ID 和消息 ID 定位。本机 LangChain 的 `_find_safe_cutoff_point` 会向前查找匹配的 AI 调用批次，保留配对工具消息。|
|[Deep Agents 预算与恢复](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/summarization.py#L1567) 和 [DeerFlow 最终检查](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/middlewares/context_budget_middleware.py#L74)|SDK 已保留 5% 余量、考虑配置输出并支持一次更小请求恢复。DeerFlow 的 `_bounded_request` 演示了仅修改请求副本，但在不可缩减时可原样放行，且此处没有统计工具 schema。沿用副本原则，最终请求必须连工具一起通过检查。|
|[尾部溢出处理](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/_overflow_clip.py#L176) 与 [工具消息替换](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/_message_eviction.py#L199)|按本机 0.7.49 源码，尾部并行 ToolMessage 可并发卸载并按原 ID 写回，`_aoffload_tool_message_content` 支持使用 backend 实际返回的路径。采用该接口映射私有引用。保留本地授权工具，避免整套 FilesystemMiddleware 重复注册文件工具或扩大权限。|

**当前的四处衔接问题**

1. [Runtime._assembly](../../harness/runtime.py#L193) 先添加摘要，随后才追加 Skills 和 Coordinator。已核实 LangChain 1.6.0 的 `_chain_async_model_call_handlers` 将首项放在外层，摘要预估可能漏掉后续动态注入和工具集变化。
2. [Trace.awrap_tool_call](../../harness/runtime.py#L44) 以 6000 字符触发普通文本卸载，写入工作区并预览 512 字符。Worker 的 [TaskSpace.write](../../harness/subagents/workspace.py) 会把该文件登记为产物，内部回读数据混入正式交付。
3. 原型的 `read_file` 单独识别 `/conversation_history/`，其他绝对路径走技能分支。SDK 还会生成 `/large_tool_results/`，并按 `file_path` 识别文件回读，项目参数为 `name`。现状下写出路径并不代表模型能取回。
4. [Service._drive](../../harness/service.py#L95) 在运行开始取一次 facts 并拼进系统提示。应改成 P4 召回候选、P3 每次发送前按版本验证和投影。P2 已有独立的任务账、分页和后台跨轮读取，不另建一套。

## 请求如何组装

```mermaid
flowchart TD
    A[P1 角色、模型、授权工具与当前任务] --> B[注入技能目录和 P2 调度概览]
    B --> C[P3 核算固定成本与可选额度]
    C --> D[P4 返回有序记忆候选]
    D --> E[在请求副本注入允许的条目]
    E --> F[Deep Agents 有效历史与滚动摘要]
    F --> G[P3 复核版本、配对和实际请求大小]
    G --> H[P1 预留、模型调用与结算]
    H --> I[工具调用]
    I --> J[P3 保存大结果或生成有界投影]
    J --> K[P1 提交工具结果与检查点]
    K --> B
```

图中顺序是模型请求进入时的顺序。P1 在入口检查取消、权限与运行剩余额度。P3 最后检查之后不得再增加提示或工具。P1 负责返回结果与停止。P4 召回可跳过，Worker 默认跳过。摘要模型使用单独的受限调用路径，无工具、无召回、无递归摘要。

### 每次请求的窗口

- **解析上限**　从模型 profile、角色和部署配置取适用的最小正值。区分独立输入上限和输入输出共享窗口。若仅有一个上下文总量，按共享窗口处理。无法解析时要求显式提供上限，禁止套用超大默认值。
- **生成 WindowPlan**　记录实际模型、窗口来源、输出上限、估算余量、估算方法和分项成本。可用输入取独立输入上限与“共享上限减输出预留”的较小者，再扣余量，缺项忽略。与 SDK 的限制取更严者，不能对同一限制重复扣减。对同一模型的每次重发重新核算。
- **一个算例**　共享窗口 32000，输出预留 4000，估算余量 1600，可用输入 26400。系统和工具 5400，当前任务 1200，活动工具批次 6800，剩余 13000 由历史、摘要、动态说明和记忆竞争。这些数值只说明计算方法。
- **统一计量**　估算器必须接受 tools，覆盖系统指令、角色、工具及输出 schema、技能、调度概览、任务、历史、记忆、摘要和工具结果。分项用于解释，最终判定按完整序列估算，避免重复计算。优先模型匹配的计数器，退回近似时要标记。物理调用返回后由 P1 提供实际 usage 或未知标志，观察误差。
- **取舍顺序**　保留权限、当前用户要求及最新纠正、必需工具和未闭合的完整调用组。先减可选记忆和重复提示，再缩减大返回预览，交给 SDK 处理旧参数与历史。保留最新任务要求的短视图，来源为 P1 的当前请求及明确约束。已经出现在有效历史时避免重复，若摘要覆盖了当前要求则在最终投影时补回并重新计量。无法安全放入时报告超窗与主要占用项。
- **溢出与成本**　SDK 处理已识别的供应商超窗，只有严格变小且重新通过检查的请求能再发一次。P1 不叠加同类重试。P1 对主模型、Worker、摘要及重发分别预留、结算，P3 不使用 P2 的累计 tokens 当作本次窗口余量。若 SDK 无法缩减或当前任务本身过长，停止本次请求，保留可恢复状态。

### 三类数据的保存与取回

|类别|写入与读取|责任|
|---|---|---|
|普通工具的大结果|主图按 thread、Worker 按 thread 和 task 划分私有目录。以运行、派发、工具调用和结果摘要建立幂等映射，对外返回不透明 ID。保留 `read_file` 分页入口并识别 `/large_tool_results/`。|P3 保存正文和引用，P1 记录调用身份及副作用。内部文件不进入 workspace.names 或 TaskSpace.outputs。|
|历史归档|按图独立保存 `/conversation_history/` 及摘要会话 ID，允许有回读权限的所属图分页读取。|SDK 管理历史与摘要边界。P3 管理本地路径、读权限、可用性和诊断。|
|委派回执、文件与后台结果|继续走 [P2 的委派回执与 read_output](../../harness/subagents/delegation.py)。保留 task、status、stop_reason、acceptance、usable_as_evidence 和产物引用，仅缩短正文。|P2 为权威来源。P3 只调整入模视图，禁止重复落盘或把整段 JSON 截成无效片段。|

**普通工具投影。** 在工具结果进入消息历史前，按内容类型、单次请求余量和同批调用数量给每项分配预览额度。并行任务共享一次分配，不能各自占满整个余量。短文本直传。长文本或可序列化结构先完整落盘，返回简要说明、首尾样本和 ArtifactRef。保留消息 ID、调用 ID、工具名和状态。结构化内容给合法的引用对象，二进制仅给类型、大小与受权句柄。第一版不承诺任意多模态内容无损回放。

**ArtifactRef。** 内部记录 ID、图作用域、来源调用、内容类型、字节数、文本字符长度、摘要校验值和保留状态。模型只看到必要的虚拟引用、预览、长度与读取方式。文件通过临时写入、校验、原子替换后发布引用。以字符 offset 分页，每页按请求余量限制，返回下一偏移和结束标记。现有单文件 2 MB 和单页 8000 字符可作为初始上界。扩大限制需结合实际负载。

**SDK 兜底路径。** 后端适配器将 `/large_tool_results/` 写入带图作用域的唯一地址，返回实际虚拟路径，防止不同轮次复用调用 ID 互相覆盖。对分页、已卸载引用、委派和后台回执在主链路做专用投影。SDK 紧急压缩尾批时也不得将这类消息变成通用文本提示。可在请求局部根据尾批工具调用映射拒绝相应后端写入，利用 SDK 保留原消息的行为。仍然无法满足窗口则停止。即使是受限图，也要在生成可回读引用前确认其拥有对应读取能力，不能藉此提升权限。

**生命周期。** 可恢复检查点仍引用的数据继续保留。结束且无活动读者、无保留引用后才能按策略回收，已有归档设置独立保留期。失效引用返回不可用状态。落盘失败且原结果仍可安全放入时保留原文，否则明确报告结果不可用，不能诱导重复执行已发生的写入。P1 的副作用记录与 P3 的结果可用性分开判定。

### 滚动摘要和回放

1. 保留 SDK 的 `_summarization_event` 与 `_summarization_session_id`。先定位上一次 cutoff 对应的消息，再处理新增历史。摘要不得拆开一条含多个 tool_calls 的 AIMessage 和配套的 ToolMessage。检测到缺失回执交给 P1 做协议恢复。
2. 摘要需要保留用户目标、明确约束、已有结论及来源、未完成事项、可回读引用和不确定性。P2 的最新状态始终来自 Ledger。旧摘要中关于任务进度的陈述不能覆盖当前事实。P4 的可选召回只进入临时请求，不作为原始历史送入摘要。
3. SDK 的归档和摘要并发执行。归档失败仍可能生成无路径的摘要，必须记为降级，不展示成功链接。新事件只随成功的模型状态更新提交。摘要失败不推进 cutoff，保留上个可用检查点。若原请求仍满足窗口且 P1 允许，可跳过本次摘要发送一次，否则带原因停止。
4. 临时删减只作用于请求副本。SDK 在尾批卸载时可能按消息 ID 提交替代消息，这是一项持久化操作，必须先确保完整内容可回读。归档写入和检查点没有跨存储事务，需按归档段来源消息范围和摘要校验去重，并识别孤立文件。

### 与相邻模块的契约

|模块|交给 P3|P3 交回|
|---|---|---|
|P1 Runtime|角色、模型配置、真实工具集、图作用域、请求标识、当前要求、物理调用和制品提交接口|WindowPlan、可发送请求或明确停止原因、ArtifactRef 与摘要事件。P1 持有消费账并负责工具调用副作用对账。|
|P2 Scheduler|限制后的调度概览、可引用任务、独立子图命名空间、文件版本与有效快照|按目标 Worker 窗口裁剪证据，保留来源、是否截断及回读方式。跨轮仅使用 P2 已授权的后台任务，默认不复制父图历史与内部制品。|
|P4 Memory|按可信 scope 与 query 返回排序候选，含 fact_id、version、content、validity、source_ref，提供版本复核|P3 给出召回 token 上限，按整条事实装入可选区域，发出前复核版本。过期或撤销则删除该条，重发也要复核。旧历史内容不会被当作新确认的事实，不声称从历史文本中彻底擦除了旧值。|

## 交付判断与待核实项

先交付一次请求的完整组装、计量与窗口检查，再接通私有制品、滚动摘要和跨轮回读。最后联调 P2 快照与 P4 的记忆选择。P4 尚未就绪时用固定候选验证接口。暂缓独立向量服务、模型专属大规模适配和跨机器制品存储。

|代表场景|通过依据|
|---|---|
|小窗口、真实工具 schema、技能与记忆叠加|实际发出的请求有明确分项估算，必保部分超限时不发出，识别超窗后至多重发一次更小请求。|
|同批多个长结果和一个后台回执|各自回读内容完整，委派 JSON 可解析，私有文件不出现在交付目录，兄弟图无法读取。|
|连续两次摘要后服务重启|能找到初始约束、最新修正、尚未结束的任务与早期文件原文。归档失败不产生无效链接。|
|记忆撤销与旧结果重放|撤销事实不会再次由 P4 注入，既有工具副作用无需重做。|

上游断言参考 [摘要事件和历史写回](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/tests/unit_tests/middleware/test_summarization_middleware.py#L1077)、[工具定义计量](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/tests/unit_tests/middleware/test_summarization_middleware.py#L1385) 和 [超窗恢复](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/tests/unit_tests/middleware/test_summarization_middleware.py#L3000)。此次只核查源码与设计。仍需验证自定义 backend 在并发尾批中的路径映射与拒写语义、实际模型分词偏差、摘要调用成本与质量，以及重复归档故障后的收敛。
