# 源码调研与取舍 · 第一轮

此表是正式开发的研究起点。**依据**指已核对的源码片段或测试定义，**建议**指本项目拟做的选择。没有执行上游完整测试，也没有在本轮移植代码。下面的行号只适用于对应快照。未读依赖和迁移风险列在文末。

本页保留初轮证据。补充的源码路径、已解决的问题和拟议方案见 [P1](P1_DESIGN.md)、[P2](../MULTI_AGENT.md)、[P3](P3_DESIGN.md)、[P4](P4_DESIGN.md) 与[跨模块接口](CORE_DESIGN.md)。

## 定位

- D 为 [DeerFlow 3b088970](https://github.com/bytedance/deer-flow/tree/3b088970520e63d07aaa45c2ade45b473343eb4c/backend)，H 为其 backend/packages/harness/deerflow，T 为 backend/tests。中间件路径以 H/agents/middlewares 为根。
- A 为 [Deep Agents b932f779](https://github.com/langchain-ai/deepagents/tree/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents)，K 为 libs/deepagents/deepagents，U 为 libs/deepagents/tests/unit_tests。
- M、C、P、S、B 等的完整提交与许可沿用 [固定版本表](../SOURCE_MAP.md)。本地 .refs/0、1、2、3、4、5 分别为 D、A、P、M、B、C 的部分研究文件。缓存不作为构建依赖。
- L 为本地 langchain 1.6.0 的 langchain/agents，核对的是实际安装包。原型另锁定 langgraph 1.3.3、deepagents 0.7.49。发行包行为需与参考提交分别验证。

## P2 补充 · 后台委派

以 [D background_task_tool.py 28–150](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/tools/builtins/background_task_tool.py#L66) 为主，沿用会话归属、派发幂等、立即返回任务 ID、查询和取消。参考 [A async_subagents.py 1533–1616](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/async_subagents.py#L1598) 保存跨轮任务身份并在模型请求前刷新状态。两者均为固定的 MIT 版本。

本地使用 delegate 的 background 参数在同一调度器中选择生命周期。前台跟随父运行，后台由服务持有并限于原会话访问。登记和固定输入后返回任务 ID。等待单个完成信号可以解除整批等待，等待超时不取消任务。关停统一回收，重启后由调用者显式恢复安全的中断任务。沿用本地 SQLite 事件和请求前注入，省去远程协议、空闲会话自动发起模型调用与独立 DAG 引擎。

## P1 的关键路径

### R1 · 解析与装配

**依据**　D [agent.py](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/lead_agent/agent.py#L172) 172–194、485、921–1049、1550–1557。_resolve_runtime_option 识别来自模式预设的字段，显式配置与角色值有不同优先级。特定追加工具路径遇到撞名会警告并跳过。构图前会对齐状态 schema 并校验工具视图。T/test_lead_agent_model_resolution.py 75、85、100 分别覆盖非法模型、显式选择不能偷偷回退、禁用子任务时的选择限制。

**建议**　裁剪适配解析流程。保留来源和决策解释，省去产品模式预设。对显式冲突采取更严格的构建失败策略。模型别名失效与代理为同一别名切换部署分别处理。

### R2 · 中间件合并与顺序

**依据**　A [graph.py](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/graph.py#L223) 223–290、966–1081。_apply_custom_middleware 将同名替换放在原位置，新增项可插在核心与尾部之间，文件权限冲突会被拒绝。默认必需组件与具体功能耦合。U/test_graph.py 1134、1229、1322、1695、1728 关注末端过滤、实例独立、私有字段、保留顺序、禁止移除支撑组件。

L/factory.py 1163–1165 按名称检查唯一性，1229–1237 先收集中间件 schema，后放显式状态。1866–1901 中 after_model 和 after_agent 倒序连接。D H/agents/lead_agent/agent.py 760–791 把已完成子任务用量回填放在预算中间件之后注册，以便返回路径先计入消费。

**建议**　直接复用框架钩子和图构造；适配顺序校验、替换与冲突处理。只能在功能被启用时保护对应组件。验收需捕获钩子执行顺序与实际模型请求，打印注册列表不足以证明正确性。

### R3 · 状态合并和父子隔离

**依据**　D [thread_state.py](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/thread_state.py#L313) 101、125、168、262–359、440、486、544、634–672。不同字段有专属 reducer。merge_delegations 保留首次出现顺序，保护终态，处理同线程跨运行及同运行跨回复复用调用 ID。T/test_thread_state_reducers.py 58、365、380、394 覆盖冲突和字段实际绑定。A K/graph.py 1050–1054 收集私有字段，K/middleware/subagents.py 903–937 区分普通委派与 fork 继承。

**建议**　保留字段级合并与终态保护，初期复用框架常规消息通道。暂缓 DeltaChannel 的快照优化，等长历史重放有量化瓶颈再评估。父子投影默认显式放行。子图上下文与工具权限单独审查。

### R4 · 预算、中断与循环

|依据|上游断言|拟适配机制|
|---|---|---|
|D token_budget_middleware.py 266–399、437–518|T/test_token_budget_middleware.py 192、245、264、281、412。模型失败后警告不能丢，强停需清理工具请求与内容块，下一轮协议仍合法|区分真实模型调用和图重放。保留预算警告、停止原因和配对修复，先支持选定的消息格式|
|D context_budget_middleware.py 62–121|T/test_context_budget_middleware.py 40、59、106、126。原列表不变，工具对完整，系统提示占预算，裁剪后不能继续引用未裁剪的远程链|最终请求保护与历史压缩分离，模型窗口未知时明确采用何种配置|
|D loop_detection_middleware.py 960–1068|T/test_loop_detection_result_progress.py 52、186、224、257、286。相同读取在修改后可能有进展，易变错误、块 ID 和卸载预览可能误导|比较规范化输入与有效结果指纹。提供警告、停止和每轮清理，单纯重复次数只做后备限额|

### R5 · 运行与恢复

**依据**　D T/test_run_manager.py 342、405 涉及取消持久化和与启动竞争。原型 tests/test_flow.py 的 test_checkpoint_retry 覆盖工具完成且结果已提交后的恢复。这个成功用例没有覆盖外部副作用与结果落盘之间的崩溃窗口。

**建议**　沿用 LangGraph 的检查点与中断语义。自行实现调用身份、幂等分类、外部副作用对账。进入 P1.4 前补读 LangGraph saver 的 pending writes 路径、interrupt 恢复和 D 的运行管理正文，用故障注入明确当前依赖可提供的保证。

## 后续模块的首批证据

|代号与源文件|已核对的风险或测试|下一步取舍|
|---|---|---|
|S1 · D H/subagents/capacity.py 72–164、executor.py 1817、1899、2403，subagent_limit_middleware.py 91–122|取消发生时 waiter 可能已经接管槽位，需归还或转交。T/test_subagent_executor.py 2381、3306、3947、4114 覆盖关闭竞争与持有权。T/test_subagent_limit_middleware.py 205、261、276 区分当前运行总量|保留准入和取消语义，先验证 asyncio 原语已提供哪些保证。单批限制、每 run 总量与全局槽位分层|
|S2 · A K/middleware/subagents.py 841–937|过滤私有与未变化字段，优先结构化输出，拒绝或末尾空回复有后备逻辑。U/test_subagents.py 440、523、1577、1842、2089|适配结果归一与 checkpoint 命名空间。暂缓继承整段对话的 fork|
|C1 · A K/middleware/summarization.py 577、1019、1471、1808|U/middleware/test_summarization_middleware.py 375、590、661 以及 test_summary_has_lc_source_marker、test_summary_includes_file_path_after_second_summarization|优先直接复用公开工厂及其边界处理，先核实二次摘要、工具配对、写入失败与本项目制品契约是否兼容|
|M1 · D H/agents/memory/manager.py；M mem0/memory/main.py 881、1007、1642、2052、2116|D T/test_memory_queue.py 14、109、127 覆盖纠错标志与重入。M tests/memory/test_main.py 439、478、1215 覆盖主体保护与拒写|适配提取、批内判重、检索和更新路径。队列目前主要有测试证据，候选决策与撤回策略为本项目提案|
|K1 · A K/middleware/skills.py 459、691、1239、1363、1414；S docs/specification.mdx|U/middleware/test_skills_middleware.py 158–237。已缓存的技能列表可能使后续轮次跳过扫描|复用解析与披露，补版本刷新、授权与脚本执行。目录变更要在同一会话实测|
|K2 · C langchain_mcp_adapters/client.py 129、166；tools.py 357、539|tests/test_tools.py 122、134、173 验证错误、结构化内容与资源链接|直接复用协议与转换。连接范围、动态刷新和撤销需验证，先不建常驻池|
|X1 · D、P H/community/aio_sandbox/aio_sandbox_provider.py。D 846、2231、2319|P T/test_aio_sandbox_provider.py 109 验证仅成功加锁后解锁。现有证据不覆盖完整容器池|以持有者、代次和健康状态为核心，补查 warm pool mixin、回收和并发测试。舍弃远程集群后端|

## 证据缺口的处理

进入每个模块前追踪目标函数实际调用的辅助函数、配置和对应断言。上表包含部分测试定义和入口定位，不代表完整阅读每个文件。若移植原代码或测试，保留提交、来源路径、版权、许可及改动说明，按目录核实例外。单纯行为参考与直接依赖要分开记录。没有合适上游断言的部分标为本项目新增，禁止把拟议行为归给上游。
