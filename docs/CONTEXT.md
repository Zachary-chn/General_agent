# P3 · 上下文工程交接

2026-12-17 ｜ [设计依据和源码对照](plan/P3_DESIGN.md) · [P1 运行时](RUNTIME.md) · [P4 长期记忆](MEMORY.md)

## 每次模型请求

```mermaid
flowchart TD
    A[P1 检查执行权] --> B[技能说明与 P2 当前调度状态]
    B --> C[P3 检查目标和工具配对，分配窗口]
    C --> D[Deep Agents 滚动摘要和隔离归档]
    D --> E[加入必要警告和 P4 有效候选]
    E --> F[P3 最终窗口检查]
    F --> G[P1 预留和结算模型消费]
    G --> H[执行工具]
    H --> I[按批次分配预览或保存私有原文]
    I --> A
```

主图和本地 Worker 在 [Runtime](../harness/runtime.py) 中分别装配。Worker 有独立的窗口和私有目录，不自动获得长期记忆。P2 的任务状态来自 Ledger，回执经原有 read_output 取回，委派结果不复制到普通工具存储。

## 请求与持久化的边界

[ContextWindow](../harness/context.py) 在请求副本上维护目标和工具配对。复用 Deep Agents 0.7.49 的 SummarizationMiddleware、摘要事件、边界定位与一次超窗恢复，适配归档身份和窗口策略。模型窗口与所有工具定义在最终调用前一起核算。裁剪后的请求不覆盖检查点原始消息。较早轮次的 memory_search 正文不会继续送入模型，进入摘要和归档时也移除该工具正文。用户原话和历史回答仍保存在原会话中。

- `RuntimePolicy(context_tokens=...)` 可指定输入输出共享上限。模型 profile 中的 max_input_tokens 表示独立输入上限，max_context_tokens 表示共享窗口。共享窗口先预留输出，分别扣除安全余量，再取更严格的输入上限。安全余量取窗口的 5% 向上取整与 safety_tokens 的较大值。没有可用上限时报 unknown_context_window。
- SDK 在有效输入额度约 90% 处触发摘要，目标保留最近约 10%。摘要请求按实际模板和 XML 内容另行计量。历史过长时保留首尾，产生 summary_trimmed 事件。当前用户要求在发送时校验，必要时恢复原文。归档失败没有回读链接。
- [ModelControl](../harness/control.py) 只在主图按当前任务召回候选，在每次调用前按版本复核。按整条选入，最多占用 memory_tokens（默认 1024），不足时跳过。P1 对摘要、正常请求、超窗重发分别记账。
- 查看 context_window 事件可区分系统提示、工具与消息的估算占用。只有更小且符合预算的请求允许重发一次。必要输入超限时返回 context_overflow。分词估算可能与供应商有差异。

## 长结果和回读

[Artifacts](../harness/artifacts.py) 的存储目录为 `history/<thread>/<lead 或 task>/`，模型通过虚拟引用读取。普通工具按同批调用数分享默认 6000 字符的预览额度。大结果原子落盘后返回引用。结果名称关联运行、派发、工具调用与正文摘要。P1 恢复操作回执时同时核对原件。用户工作区和 Worker 交付清单都不包含内部文件。

|入口|用途|
|---|---|
|`read_file(name="/large_tool_results/…", offset=0, length=4000)`|结果原文，保留文本、JSON 与可序列化内容块|
|`read_file(name="/conversation_history/…", offset=0, length=4000)`|读取所属图的归档|
|`read_output(task_id=…, name=…)`|P2 负责的子任务回答或文件|

虚拟文件页返回 content、offset、next_offset 和 eof，偏移按字符计算，每页最多 8000 字符。历史后端按来源消息和内容去重。普通结果超过 2 MB、无法写入或没有回读权限时返回明确错误。已经执行过的工具不能因正文不可用而自动重发。回收由宿主在已知完整引用集合时离线调用 `Artifacts.collect`，默认保留。

## 验证边界

[窗口与摘要](../tests/test_context.py)、[私有存储与重放](../tests/test_artifacts.py)、[主图集成](../tests/test_integrations.py) 和 [记忆接入](../tests/test_mem0_runtime.py) 覆盖窗口限制、工具批次、摘要归档、分页、恢复和跨会话调用。SDK 的摘要扩展点依赖锁定版本。真实供应商超窗检测、长任务摘要保真度和模型自主回读策略尚未实测。
