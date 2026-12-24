# P4 · Mem0 长期记忆交接

2026-12-17 ｜ [设计蓝图](plan/P4_DESIGN.md) · [早期方案与参考源码](plan/P4_RESEARCH.md) · [P1 执行与恢复](RUNTIME.md)

## 运行路径

主 Agent 有两种使用方式。执行中遇到需要确认的偏好，主动调用 `memory_search`。用户明确要求记住、修订或遗忘时，调用 `memory_write` 并检查回执。用户自然表达的习惯可以在主任务成功后，由后台合并并交给 Mem0 提取。两条路径共用同一份记忆和写入顺序。

```mermaid
flowchart LR
    U[当前用户原话] --> L[Lead 主动操作]
    L -->|明确指令| W[按主体串行写入]
    L -->|普通提议| S[成功提交]
    U -->|被动收集| S
    S --> Q[待处理事件]
    Q -->|防抖与合并| W
    W --> M[(Mem0)]
    M -->|主动搜索| L
    M -->|自动召回| R[发送前复核与整条选择]
    R --> C[当前模型请求]
```

一次输入可以产生多条事件。主图完成时只处理尚未由主动路径覆盖的用户片段，工具消息、Worker 结果与系统提示不作为被动输入。自动召回按运行缓存候选，P3 实际发出请求前用 Mem0 的当前记录复核版本，按剩余窗口整条加入。新形成的记忆可以经主动搜索获取。Worker 默认不获得长期记忆工具或自动召回。

## 配置与入口

|用法|行为|
|---|---|
|`open_service(..., mem0_config=config, memory_scope="app.user.project")`|宿主提供包含提取模型、Embedding 和向量后端的 Mem0 OSS 配置，服务负责创建和关闭实例。也可将宿主私有配置文件路径放入 `MEM0_CONFIG`|
|`open_service(..., mem0=engine, memory_scope=scope)`|注入已初始化的 AsyncMemory 兼容实例，调用方持有其关闭权|
|未配置 Mem0|保留原型的本地显式命令和词组相似度回归路径，不调用提取模型|
|`memory=False`|关闭工具、召回和后台投递|

`memory_scope` 是宿主确定的稳定身份，默认 `local`。同一主体可跨对话读取。同一物理目录只允许一个服务进程持有。不同主体应使用独立会话，记忆范围不能替代宿主的会话访问控制。配置模型和向量后端前，确认允许将筛选后的用户内容发送给这些提供方。配置、数据库和密钥留在仓库外。

|接口|用途|
|---|---|
|`memory_search(query)`|返回事实 ID、键、内容、版本和来源引用。仅供当前主体查阅|
|`memory_write(action, key, evidence, value="", memory_id="")`|action 为 remember、update 或 forget。证据应复制当前用户表达，新增和修订的值要能在证据中找到。修订被动提取的事实时先搜索并提供对应 fact_id|
|`service.memory.receipts(rid)`|查询该次运行的事件身份、批次、目标、状态与错误种类，不返回待提取正文|
|`await service.memory.drain()`|主动消费目前已排队的工作。落库是否成功以回执为准|
|`await service.memory.recall(run)`、`await service.memory.revalidate(refs)`|自动召回与请求前复核。结果失效或服务不可用时不注入旧值|

## 写入、恢复与适用边界

固定设计依据为 [Mem0 50d6f443 的 AsyncMemory](https://github.com/mem0ai/mem0/blob/50d6f4435b39a94fcc410fc25b45e237849d3bc5/mem0/memory/main.py#L2195)。运行接口按 mem0ai 2.2.1 对齐。后台增量调用 `add(infer=True)`，由 Mem0 提取和去重。已经确定的值先按主体和精确键检索，新增走 `add(infer=False)`，已有目标走 `update`，遗忘走 `delete`。同义表达和条件范围由 Lead 结合用户原话判断，向量相似度不直接触发改写。目标不唯一或无法核准时返回 `needs_confirmation`。

[Memory](../harness/memory.py) 的入队钩子与主运行终态共享 SQLite 事务。明确的工具操作独立于业务终态，已确认写入的更正即使随后任务失败也保留。普通主动提议先登记为 `proposed`，对 Agent 返回 `queued`，成功后转为可处理。被动路径参考 [DeerMem 队列](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/memory/backends/deermem/deermem/core/queue.py#L170)，默认延迟 250 毫秒，持续到来的更新最多合并约 2 秒。按主体、会话合并，每批最多 12 个片段。

[Mem0Queue](../harness/mem0_queue.py) 在 `runs.sqlite` 的 `memory_jobs` 中记录来源和提交状态，按原始运行登记顺序处理同键冲突。过期操作记作 `superseded`，已送出但无法确认记作 `uncertain`。重开服务时只根据可核实的目标或批次回执恢复完成状态，不盲目重复外部操作。无法证明确切提交范围的被动批次保留待核对。正常返回且没有新增项记作 `no_additions`。关闭时等待在途 SDK 操作收尾，尚未发送的队列留待重开。

原型 `facts` 表和 Mem0 分开使用，不自动导入历史或在 Mem0 故障时回退到旧事实。过滤代码块、引用、秘密与临时限制使用启发式规则，有误判可能。跨语言、隐式条件和无稳定键的冲突仍依赖模型判断。删除活跃记录不会擦除 Mem0 历史与原始会话。

[模块用例](../tests/test_memory.py) 使用受控异步引擎，覆盖合并、作用域、更新与撤回、取消清理、丢失回执和恢复。[运行时集成](../tests/test_mem0_runtime.py) 使用 mem0ai 2.2.1 与本地 Qdrant 1.20.1 客户端，替换提取模型和嵌入调用，验证主图写入、跨会话召回、重启、修订、撤回和作用域隔离。真实语义提取质量、中文召回增益与提供方成本需独立评估。

如需启用 Mem0，可将以下 JSON 放在仓库外，用环境变量 MEM0_CONFIG 指向该文件。此例由宿主提供 OPENAI_API_KEY。启用后用户输入片段会发往所配置的提供方。未指定向量后端时，[引擎装配](../harness/mem0_engine.py) 使用数据目录下的 mem0/vectors 和 mem0/history.sqlite。未配置时不发送记忆请求。

```json
{
  "llm": {"provider": "openai", "config": {"model": "gpt-4o-mini"}},
  "embedder": {"provider": "openai", "config": {"model": "text-embedding-3-small", "embedding_dims": 1536}}
}
```
