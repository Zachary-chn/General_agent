# P4 · 早期调研与备选设计（已替换）

本文保留 2026-12-16 的源码笔记和方案比较，便于追溯。当前以 [Mem0 接入设计](P4_DESIGN.md) 为准。下文自建事实库和检索链的建议已撤销。

2026-12-16 · 评审稿 · [联合设计](CORE_DESIGN.md) · [原始分项要求](MODULES.md#p4--long-term-memory)

## 1. 目标与场景

长期记忆保存用户愿意跨会话沿用、能追溯到原始陈述、可以纠正和撤回的事实。建议以 DeerFlow 的 DeerMem 为主线，用 Mem0 补充作用域和向量检索。沿用本地 SQLite，采用后台批处理和请求时召回。这里描述的是拟议设计，尚未改动实现。

|输入|当前请求|对后续会话的影响|
|---|---|---|
|甲说“以后库存报告默认用中文，附异常清单”|遵守两项要求|提取两条独立偏好，分别能更新或撤回|
|乙说“对比两份库存表，这次用英文”|用英文，仍可沿用异常清单偏好|中文默认值保持有效。乙上传的表格和 Worker 的结论都不能修改偏好|
|丙说“纠正一下，以后库存报告改用英文”|按最新指令执行|确认指向同一项后，旧版本退出当前召回。迟到的甲会话写入不能把中文改回来|
|丁说“不要再记住库存报告的语言”|本轮屏蔽该项|撤回语言偏好，异常清单保留。未刷新的旧向量也无法返回语言偏好|

自然语言自动提取需要明确开启并配置模型。首个可交付版本应实现自然语言路径、显式命令和关闭模式三者。在真实误写率未评估前建议保持显式模式为默认值。自动模式中，直接表达且有长期含义的要求可以入库。一条含糊暗示、一次天气查询、一次性任务条件均不够。应用应能向用户说明某项记忆是已记录、待处理还是待确认。

## 2. 参考主链路与迁移判断

沿用[固定版本与许可](../SOURCE_MAP.md)。D 为 DeerFlow 3b088970（MIT），M 为 Mem0 OSS 50d6f443（Apache-2.0）。本稿依据本地固定源码阅读，未运行上游实现或引入源码副本。

|所在环节|已经核对的实现|采用方式|
|---|---|---|
|请求入口|D [Lead 组装](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/lead_agent/agent.py#L664) 区分工具写入与被动收集。[MemoryMiddleware._resolve_add_args](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/middlewares/memory_middleware.py#L196) 排除导入历史，在请求内绑定身份、轨迹并脱敏。异步出口调用管理器。|沿用可信身份和来源过滤。写入时点移至 P1 成功提交根运行的事务，避免图退出回调与业务终态脱节。|
|后台处理|D [DeerMem._prepare_update](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/memory/backends/deermem/deer_mem.py#L281) 筛选消息并检测修正信号。[MemoryUpdateQueue._enqueue_locked](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/memory/backends/deermem/deermem/core/queue.py#L170) 按线程、主体和 Agent 合并，取信号并集，设最迟处理时间。|借用分组、最大等待和处理中再入队的机制。上游普通更新可携带累计历史。本项目只交接增量，必须保留组内所有轮次和来源顺序。用持久化事件替换进程内定时队列。|
|提取与修订|D [MemoryUpdater._do_update_memory_sync_impl](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/memory/backends/deermem/deermem/core/updater.py#L1842) 利用已处理消息位置选择输入。[_apply_updates](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/memory/backends/deermem/deermem/core/updater.py#L2174) 校验适用范围、持久性、权威性，修正项避开普通相似去重。[_finalize_update](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/memory/backends/deermem/deermem/core/updater.py#L1550) 处理存储版本冲突。|采用候选与落库分离。以事件完成记录和事实版本替代整份文档的进度标记。只有 P4 的更新器能写事实。|
|检索与注入|D [DeerMem.get_context 与 search](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/memory/backends/deermem/deer_mem.py#L303) 分开处理上下文格式化与搜索，含词法相关性、FTS5 等路径。[动态上下文中间件](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/middlewares/dynamic_context_middleware.py#L437) 受注入开关控制。|采用有上限的相关召回。P4 返回结构化候选，P3 按真实请求预算完成裁剪和渲染。|
|语义检索与身份|M [_add_to_vector_store](https://github.com/mem0ai/mem0/blob/50d6f4435b39a94fcc410fc25b45e237849d3bc5/mem0/memory/main.py#L881) 包含提取、向量化、批内与已召回事实的哈希去重。[_search_vector_store](https://github.com/mem0ai/mem0/blob/50d6f4435b39a94fcc410fc25b45e237849d3bc5/mem0/memory/main.py#L1642) 结合向量、关键词与可选实体信号。[_update_memory 和 _delete_memory](https://github.com/mem0ai/mem0/blob/50d6f4435b39a94fcc410fc25b45e237849d3bc5/mem0/memory/main.py#L2052) 涉及身份字段保护、索引和变更历史。|采用作用域过滤、哈希和混合召回。相似度只用于找候选，覆盖和删除由来源、语义关系与版本决定。暂缓实体图、远程后端及完整 Mem0 服务。|

整套直接接入 DeerMem 会带入其消息历史、文件存储和队列生命周期。完整接入 Mem0 会增加独立的写入与历史管理路径。两者都无法直接复用本项目现有根运行终态事务。建议保留原型可复用的 SQLite 与异步唤醒方式，使用成熟框架的结构化模型接口及向量计算组件，并在 P4 中适配上述机制。

## 3. 组件分工和数据流

```mermaid
flowchart LR
    U["用户原始消息"] --> R["P1 根运行"]
    R -->|成功时同事务| Q[("记忆收件箱")]
    Q --> B["分组防抖与有界批次"]
    B --> E["提取候选、核验证据"]
    E --> M["判重、冲突调和、版本校验"]
    R -->|已确认的显式纠错或撤回| M
    M --> F[("有效事实和版本记录")]
    F --> I["词法与向量索引"]
    I --> H["候选检索"]
    F -->|复核版本和有效期| H
    H --> C["P3 请求副本"]
    C --> R
```

### 与 P1、P2、P3 的约定

下表为建议的进程内接口，名称用于说明职责。

|调用位置|数据与责任|
|---|---|
|P1 接收原始用户消息|绑定可信 scope、thread_id、root_run_id、source_message_id、首次登记顺序 source_seq。恢复保留原始顺序。单机默认使用本地用户和应用命名空间，可由宿主显式限定项目。thread_id 用于追溯与分组，不限制同主体跨会话查询。|
|P1 提交成功终态|调用 P4 的 `enqueue(tx, intent)`。根运行作为幂等键，包含来源标识、来源顺序、策略版本、准入后的最少文本和已确认的显式变更。事务内只做本地写入，提交后唤醒后台消费者。取消、失败、中断不提交新事件。关闭记忆时不召回、不投递。|
|P3 分配记忆额度|调用 `recall(scope, query, budget)`。query 来自用户需求，包含当轮需避开的键和临时约束。P4 返回有序的 fact_id、version、content、validity、source_ref 和匹配理由。预算为零或召回无关时返回空。|
|P3 每次实际发出请求前|调用 `revalidate(scope, refs)`，失效、越界或版本已变的命中全部剔除。若额度不足，按整条裁剪。当前用户指令优先，召回文本仅作为资料进入请求副本，不写入历史、摘要或 Worker 默认上下文。模型重试需再次复核。|
|P2 前后台委派|不授予 Worker 直接读写长期记忆的权限。若任务确需某一偏好，由 Lead 明确写入有限的任务约束。子图答案、文件、工具消息和后台完成事件均不能独立成为事实来源。|

### 写入与纠错

1. **准入。** 仅处理宿主能追溯到当前用户的真实输入。排除工具返回、导入历史、代码块、示例和引用。识别口令、密钥等内容后先过滤再入队。模型可参考同一会话内有限的用户陈述以消解指代，必须标记每项证据的消息 ID 和文本位置。对于无法区分用户主张与转述的内容，保留待确认或忽略。
2. **显式变更。** 沿用原型的“记住：键=值”“忘记：键”。同一入口处理用户确认过的自然语言修改。只要作用域和目标键明确，P4 在 P1 的终态事务内直接更新当前值或写入撤回标记，并登记异步索引工作。指令优先于同轮自动候选。自然语言目标有歧义时请 Lead 消歧，不能声称已删除。模型自行生成的删除建议不具备执行权限。
3. **防抖与批处理。** 按 scope 和 thread 分组，信号取并集，保留每条来源，截止时间取“最近到达加静默期”和“首次到达加最大等待”的较早者。取到期事件并锁定批次上界，处理中新增的增量留到下一批。批次同时限制事件数和输入 token，显式撤回不等批处理。
4. **提取。** 使用有结构约束的输出，返回类型、主体、规范化键、值、有效时间、证据位置和置信信息。核验来源、时间及引文是否对应原始用户声明。模型不能修改 scope、任意指定目标 ID 或直接下发 SQL。不可解析的响应单独重试，不可当作“没有事实”。已确认的空批次正常结算。
5. **调和。** 对同一作用域先按规范键和内容指纹精确判重，再检索候选对比关系。显式纠正先于近似去重，防止“允许”和“不允许”被近邻检索混同。写入前重新读取当前版本，版本变化则重新核对该项。事实变更、事件完成和索引更新意向在同一事务完成。

|候选关系|处理结果|
|---|---|
|确有长期价值且无冲突|新增，绑定来源和有效期|
|事实相同或同义复述|合并来源，推进已见顺序，避免重复计权|
|单值偏好发生明确修正|旧版本结束有效期，形成新版本。旧批次即便更晚完成也不能覆盖新版本|
|可以共存的偏好或不同时间段|按对象、适用条件和有效期分别保存。历史事实不当作当前默认值|
|证据不足或互相矛盾|未确认项不注入。与受保护的显式事实冲突时保留原值，交给用户纠正|
|撤回|使当前事实立即失效，清理该项可检索文本与向量，保留无正文的版本、顺序及撤回标记。自动提取不能自行恢复已撤回的键，重新记住需要新授权|

**关键竞争情形。** 会话甲的提取仍在排队，会话乙先明确撤回该偏好。即便事实还不存在，也记录该作用域和规范键的撤回顺序。甲的结果落库时要核对首次登记的 source_seq，且不得绕过撤回标记。相似表述无法可靠归一到目标键时，保留待确认。撤回影响记忆层和随后发出的召回，不等于清除用户原始聊天、已提交的模型请求、旧检查点或备份。

## 4. 存储和召回的选择

建议沿用 runs.sqlite 的单写入者与短事务。以下是逻辑数据集合，具体表结构待实现时确定。

|数据集合|保存内容与一致性|
|---|---|
|待处理事件|以 root_run_id 去重，含 scope、来源序号、合格片段、信号、状态、重试与下次处理时间。已完成后清掉不再需要的提取正文，保留幂等记录|
|事实与修订|稳定 fact_id，记录 scope、规范键、取值、类型、版本、状态、有效区间、证据引用和最后变更序号。单值类型限制同一适用条件下只有一个当前值。原始运行与回忆使用同一事实标识|
|撤回与变更记录|保留当前版本和操作来源。遗忘后去掉可恢复旧值的记忆正文和索引内容，变更审计避免复制秘密|
|索引与更新意向|按 scope、fact_id、version 和向量空间标识定位。写入索引前复核权威版本。重建从有效事实读取，过期或撤回项不能仅靠旧索引重新出现|

**检索方案。** 先按可信 scope、有效期和记录状态限制候选。精确键与关键词提供稳定命中。语义向量补充同义表达。两路按名次融合，结合来源可靠性、时间和适用范围排序。去除同一事实的重复命中，低相关查询允许全部丢弃。数字、反义词和时间条件必须保留原始值供核对。当前请求如“这次英文”应屏蔽长期语言项，其他独立偏好仍可注入。

|方案|判断|
|---|---|
|原型字符与词组向量|保留作离线确定性基线和简易关键词回退。不能代表真实语义召回质量|
|SQLite 事实库 + 本地向量计算|首选。现有 requirements.lock 固定 sqlite-vec 0.1.9，本机包可见 load、serialize_float32 和 vec0.dll。先在已过滤的有效范围求相似度。由独立的 embedding 提供方产生稠密向量，sqlite-vec 本身不产生 embedding。词法侧可用 FTS5，中文切分策略需做小样本对照|
|独立向量服务或完整 Mem0 存储|目前不引入。若真实数据规模与延迟表明本地方案不足，保留向量检索替换点，不改变事件和事实的权威来源|

向量空间标识至少含模型、修订版本、维度和归一化方式。切换模型时新旧空间分开重建与查询，不能混算。缺少 embedding、扩展无法加载或索引构建失败时，继续使用授权范围内的词法路径并标记降级。不可把回退结果记为语义检索成功。原型没有确定正式的中文 embedding 模型，本稿也未实测扩展加载、中文分词与阈值。

### 运行和恢复

- 先在数据库中领取事件，释放事务后调用提取模型或 embedding。写入者在原事件循环提交事实，检索或索引中的阻塞操作不能占用根图执行线程。后台开销按来源事件和批次单独结算。
- 处理期间进程退出，启动时重新领取失去执行者的批次。状态已提交的轮次不得重复产生事实。模型故障和索引故障分开处理，重试有上限，连续失败进入可检查状态，不持续堵塞后续会话。
- 普通自然语言写入有短暂延迟。宿主可按 root_run_id 等待处理完成，用于强一致读取和可重复评测。显式变更提交成功即可通过权威事实查询，无需等向量重建。
- 关闭流程停止领取新事件，给在途批次有限收尾时间，未完成项留在库中。以查询到的处理状态为准，队列暂空不能当作记忆已保存。

## 5. 原型迁移与验证

|现状|设计衔接|
|---|---|
|[Service._drive](../../harness/service.py) 在运行前调用 search，成功后用显式正则判断是否交接。[Store.finish](../../harness/store.py#L116) 在同一事务写入 pending，但当前复制全段 prompt|保留终态事务与提交后唤醒。替换整段复制和单纯正则门槛，支持不同模式，按实际内容筛选。旧 pending 按原始来源幂等迁移|
|[Memory.flush、worker、search](../../harness/memory.py) 具备防抖、按键覆盖、删除与全表词组向量比较。旧 facts 只用 key 作全局主键|迁到本地默认主体，保留来源。对无法确认范围的旧事实暂停注入，原稀疏向量不混入新空间。转移前核对已有数据库与待处理记录，禁止重新提取全部历史|
|[Runtime._assembly](../../harness/runtime.py) 在主图系统提示拼接 facts，[Offline](../../harness/models.py) 依赖该文本格式|迁到 P3 的请求级注入，更新离线适配。旧会话消息不因装配变更而被覆盖|

**验收样本。** 参考 [Deep Agents 多轮记忆用例](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/evals/tests/evals/test_memory_multiturn.py#L205) 的隐式、显式和临时信息分组，以及 [LongMemEval 流程](https://github.com/mem0ai/memory-benchmarks/blob/4b61c5d31b9c668a12b4f5e78064248a02c82d2b/benchmarks/longmemeval/run.py#L291) 的按时序导入、召回和回答分测。保留 [现有离线评测](../../evals/run.py) 中的更新、污染和删除场景。

1. 最小机制验证覆盖一次连发纠错、一次处理期间撤回、一次重启重放，检查最终版本和事件状态。对照 D [队列用例](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/tests/test_memory_queue.py#L109) 与 M [身份保护及并发删除用例](https://github.com/mem0ai/mem0/blob/50d6f4435b39a94fcc410fc25b45e237849d3bc5/tests/memory/test_main.py#L1338)。
2. 集成验证使用上面的库存报告故事，加入另一主体的同名偏好和工具返回的伪指令。分开观察落库、召回、请求中实际注入的版本和最终答案。撤回后刻意延迟索引刷新，确认旧内容不进入新请求。
3. 自然语言评测固定输入和模型，分别比较关闭记忆、显式模式和自动模式。隐藏答案保留在评测器中，分别报告应记事实命中率、禁记样本误写率、纠错后旧值注入率、跨主体泄漏数和额外成本。真实模型与向量方案未接入前，只能评价机制行为。

**本轮结论。** 建议把可纠正、可撤回、可追溯的跨会话事实作为交付主体。图谱、长期自主整理、多后端插件体系和独立记忆服务暂缓。尚待实测的关键项是中文隐式偏好误写率、检索增益、后台延迟和本地向量兼容性。
