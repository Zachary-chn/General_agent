# P1 · 单机运行时交接

2026-12-16 ｜ [设计与上游依据](plan/P1_DESIGN.md) · [联合设计](plan/CORE_DESIGN.md) · [P2 调度](MULTI_AGENT.md)

## 一次运行

```mermaid
flowchart TD
    A[Service.submit] --> B[Store 锁定线程、run 和 attempt]
    B --> C[核对角色、工具、状态与配置指纹]
    C --> D{LangGraph 检查点}
    D -->|新输入或继续节点| E[执行权、技能和调度信息]
    D -->|显式中断| I[核对中断 ID 后恢复]
    I --> E
    E --> F[Deep Agents 摘要与请求整理]
    F --> G[模型预留、调用和结算]
    G --> H{校验回复与停止条件}
    H -->|工具| T[核对权限和派发身份]
    T --> L[本地读写或外部工具回执]
    T --> W[P2 委派与后台控制]
    L --> E
    W --> E
    H -->|最终回答| V[核对当前输入与工具配对]
    D -->|图已结束| V
    V --> S[同一事务提交结果、事件与记忆意向]
    W -.独立 Worker 图.-> C
    G -.原始 run.-> U[(主图、摘要与子图消费)]
```

DeerFlow 提供运行生命周期和中间件分工的主参考。主图与本地 Worker 共用 LangChain 的 `create_agent`，按角色传入不同的模型、工作区和工具。Deep Agents 负责技能发现、摘要范围与历史留存。P2 继续负责委派、并发、取消和交付验收。固定源码和依赖版本见[来源表](SOURCE_MAP.md)。

## 可使用的接口

使用 `open_service(..., policy=RuntimePolicy(...))` 配置策略。策略从 `harness.control` 导入。以下是本地 Python Service 接口，调用方负责访问控制。

|操作|行为|
|---|---|
|`submit(tid, prompt)`、`wait(rid)`、`cancel(rid)`|每个线程仅一个活跃前台任务。已登记取消时，迟到成功不能提交。服务关闭导致的中断可恢复。|
|`inspect(rid)`|读取当前状态、原因、详情和按顺序排列的 attempts。|
|`submit(tid, resume=rid)`|只允许该线程最后一次未成功运行。普通重试继续未完成节点。图已完成时复用当前回答，仍需通过终态校验。|
|`submit(tid, resume=rid, resume_values=answers)`|当原因为 `awaiting_input`，answers 的键须与 `details.interrupt_ids` 一致。显式中断会重入节点，工具应先收集输入，再执行副作用。|
|`pending_operations(rid)`、`resolve_operation(rid, operation_id, decision, result=None)`|可信调用方核对外部动作。已完成用 `completed` 和字符串回执，确认未执行用 `not_executed`，放弃用 `abandon`。登记决定后再恢复。|
|`usage(rid)`|已知 tokens、预留 reserved、未知次数 unknown_usage、在途 in_flight、摘要次数 summaries、超额 overrun 和未结束后台任务数 background_pending。P2 的 child_usage 是分支视图，避免与总数相加。|

## 运行规则与取舍

- **装配**　静态提示、模型身份、窗口、角色版本、工具来源和输入 schema、中间件顺序、状态字段及策略参与指纹计算。拒绝隐式工具、重名、Worker 越权与状态冲突。每个运行和分支首次绑定后固定。动态输入、对话事实和客户端对象不写入装配清单。MCP 按角色和必需性发现，技能版本、工具影响分类与沙盒镜像一起参与校验。首次装配前取消的任务允许重新开始，已绑定的图恢复时必须能找到原技能版本。见[能力装配与恢复](CAPABILITIES.md)。
- **消费**　默认只记录用量，主图最多 24 轮，每次输出上限 2048，输入估算包含系统提示和工具，另留 128 tokens。设置 `token_limit` 后在短事务内检查原始运行和适用的分支额度。已发送但结果不明的请求记为未知，严格模式暂停，不能靠重启重置额度。不透明 Worker 在严格模式下拒绝派发。普通模式下只能记录它返回的 AI 消息所报告的合计。P2 单独配置的角色限制保留按实际用量判断的行为。
- **停止**　拒答、截断、无效工具调用、同轮重复 ID 和空回答均不进入成功提交。主图最后一轮不能再派发工具。连续相同调用与结果默认第三批警告、第五批停止。比较忽略调用 ID 和批内顺序，卸载文件比较内容摘要。工具返回文本中混入随机追踪号时仍可能漏判。
- **工具**　派发身份由 run、分支、模型派发 ID 和调用 ID 组成，恢复沿用原身份。普通文件写入按目标串行，丢失回执时核对原版本和预期版本。外部动作没有已登记的远端幂等协议，响应丢失后等待核对。大结果复用前检查所属工作区、文件长度和摘要。历史文件中断后缺少可核实版本时保守暂停。P2 工具继续使用已有任务账本。
- **持久化**　`runs.sqlite` 新增 run_attempts、assembly_plans、model_budgets、model_calls、tool_operations。旧数据只能补齐最后一次已知尝试，无法推断历史消费、旧指纹或缺失的操作回执。`graph.sqlite` 仍由 LangGraph 管理。业务提交与检查点分开，依靠身份关联和恢复核对。仅支持同一数据目录由单个服务进程持有。
- **交接边界**　[P3](CONTEXT.md) 管理请求窗口、超窗处理和私有结果。摘要调用单独计量。[P4](MEMORY.md) 启用 Mem0 后，被动增量与主动提议随前台成功事务入队。用户明确要求的主动记忆操作独立确认。

## 验收

日常回归使用 `python -m pytest -q`、`python -m evals.run`、`python -m evals.delegation`。测试入口为 test_assembly、test_run_control、test_model_control、test_operations、test_background 和 test_integrations。

重点场景包括并行 Worker 消费只计一次、前台结束后后台继续结算、业务提交失败后重开服务复用答案、图中断匹配答复、模拟外部发布超时后跨重启补交回执、取消竞争和预算拒绝。记忆关闭和隔离上下文作为对照。离线结果只验证运行机制。真实模型和网关的计费、内部重试、真实外部系统的核对协议及 Docker 环境尚未验证。
