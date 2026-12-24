# 源码参考地图 · 2026-12-14

在实现前按 GitHub HEAD 的递归树取 blob，版本固定如下。点击仓库进入对应版本，下面的路径相对相应仓库。下载的研究缓存 .refs/ 不参与构建。参考版本与实际安装包分开记录，发行包以 requirements.lock 和 web/package-lock.json 为准。

|代号|版本|使用边界|
|---|---|---|
|D|[bytedance/deer-flow](https://github.com/bytedance/deer-flow/tree/3b088970520e63d07aaa45c2ade45b473343eb4c)|MIT，研究控制流、状态和验证|
|A|[langchain-ai/deepagents](https://github.com/langchain-ai/deepagents/tree/b932f7792f3b3246bfc60166ccc7cad76aa7b153)|MIT，直接依赖 SDK|
|P|[luoxianzi/deer-flow-power](https://github.com/luoxianzi/deer-flow-power/tree/8730ad80cdb6c811cbb9a055fdf72168f86d3ecc)|MIT，研究资源管理|
|M|[mem0ai/mem0](https://github.com/mem0ai/mem0/tree/50d6f4435b39a94fcc410fc25b45e237849d3bc5)|Apache-2.0，P4 直接接入 mem0ai 2.2.1 AsyncMemory，快照用于设计对照|
|B|[mem0ai/memory-benchmarks](https://github.com/mem0ai/memory-benchmarks/tree/4b61c5d31b9c668a12b4f5e78064248a02c82d2b)|Apache-2.0，研究评测流程|
|C|[langchain-ai/langchain-mcp-adapters](https://github.com/langchain-ai/langchain-mcp-adapters/tree/52a4535f3eb4b98f386836e4d9b8c4cadf99afca)|MIT，直接依赖|
|L|[BerriAI/litellm](https://github.com/BerriAI/litellm/tree/54a35000e666f70f64a7d9167afd6189ebbe079e)|归档头定位，单独运行开源 Proxy，不引入企业模块|
|S|[agentskills/agentskills](https://github.com/agentskills/agentskills/tree/83021e2be457a9b6679148719c1f6074f0ad975e)|docs/specification.mdx|
|W|[openai/skills](https://github.com/openai/skills/tree/49f948faa9258a0c61caceaf225e179651397431)|skills/.curated/gh-fix-ci/SKILL.md，研究失败日志定位与复验|

## 文件、机制、依赖和裁剪决策

D/P 的 H 指 backend/packages/harness/deerflow，T 指 backend/tests。A 的 K 指 libs/deepagents/deepagents，U 指 libs/deepagents/tests/unit_tests。以下测试是上游行为依据，非本地通过声明。项目独立编写适配层，无上游仓库源码整段内嵌或再分发，依赖保留各包版权声明。

|模块|源码入口与依赖|决策和原因|测试与约束|
|---|---|---|---|
|Runtime|D H/agents/lead_agent/agent.py make_lead_agent、build_middlewares、_assemble_lead_agent；A K/graph.py create_deep_agent|裁剪适配装配顺序，直接复用 LangChain create_agent、LangGraph ToolNode 与 SQLite saver。保留线程状态，舍弃多提供商装配分支|A U/test_graph.py 的 spec 优先级、跟踪元数据。D T/test_run_manager.py 的并发拒绝|
|调度|D H/subagents/capacity.py SubagentExecutionCapacity.slot、_remove_abandoned_waiter，executor.py _aexecute_admitted；A K/middleware/subagents.py _build_task_tool、_validate_and_prepare_state|适配为进程共享有界准入、排队超时、取消归还、子图独立消息，保留并行和按项报告。共享文件，禁止递归。无跨进程委托需求，舍弃 ACP 工作区挂载及远端 A2A 调用|D T/test_subagent_executor.py 中 mid_stream 取消、启动超时仍持有资源；A U/test_subagents.py 中 parallel、父状态保护|
|上下文|A K/middleware/summarization.py SummarizationMiddleware、_resolve_cutoff_index，D 最终窗口检查|沿用 SDK 摘要边界、历史归档和超窗恢复，适配最终请求、私有工具结果与分页。[交接](CONTEXT.md)|A U/middleware/test_summarization_middleware.py 的 test_offload_writes_to_backend、上传失败和多次追加|
|记忆|M mem0/memory/main.py AsyncMemory，D H/agents/memory/manager.py 与 DeerMem 队列|Mem0 OSS 管理提取、持久化、检索和更新，Harness 管理主体、来源、异步调度与回执。[交接](MEMORY.md)|D T/test_memory_queue.py 同线程合并、处理中再次入队。M tests/memory/test_main.py 的身份元数据不可覆盖、拒绝项不算新增|
|Skills|S Progressive disclosure；A K/middleware/skills.py _parse_skill_metadata、SkillsMiddleware.abefore_agent、awrap_model_call|直接复用发现与元数据注入，完整保留按需资源访问。仅受信目录，脚本交 Docker，声明不授予主机权限|A U/middleware/test_skills_middleware.py 缺 frontmatter、无效 YAML、描述截断|
|MCP|C langchain_mcp_adapters/client.py MultiServerMCPClient.get_tools/session 和 tools.py load_mcp_tools、convert_mcp_tool_to_langchain_tool|复用连接、分页发现与 schema 转换。默认调用级会话，可按服务指定图级会话。发送和结构化结果适配 P1 回执与 P3 存储，见[实现](MCP.md)|C tests/test_tools.py 的 structured_content、error、resource_link|
|Sandbox|D、P H/community/aio_sandbox/aio_sandbox_provider.py。D _check_reusable_instance、_drop_unhealthy_sandbox；P _reconcile_orphans、_evict_oldest_warm、release|裁剪适配 Docker SDK，预热空容器、租约前探活、失效补位、用后销毁。舍弃 AIO HTTP 桥和宿主目录挂载，避免租户残留|P T/test_aio_sandbox_provider.py 线程路径无效、仅成功加锁才释放。补充死容器和超时测试|
|Gateway|L litellm/router.py Router.acompletion → RouterCore，router_config.py 配置|直接复用 Proxy 的模型别名、部署限流、重试和回退。应用使用 ChatOpenAI 兼容协议，避免再实现路由|上游测试尚未取得，单独验证配置和代理行为，不能用模拟模型推断故障切换成功|
|Backend|D backend/app/gateway/routers/runs.py stateless_stream、_resolve_run；LangGraph AsyncSqliteSaver|保留 thread/run 二级标识、流与持久化取消。适配 SQLite 唯一索引、事件游标与显式恢复，舍弃多副本租约|D T/test_run_manager.py test_try_start_respects_durable_and_racing_cancels、test_cancel_persists_interrupted_status_to_store|
|前端|D frontend/src/components/workspace/chats/use-thread-chat.ts useThreadChat、resetToNewThread|适配 Next.js 会话切换、历史与活动流分离，舍弃分享与归档工作区|D frontend/tests/e2e/thread-history.spec.ts 为定位线索，未取得正文。独立验证切回会话与历史|
|评测|A libs/evals/README.md、datasets/context-retrieval-evals/README.md 的分层与校准；D backend/scripts/benchmark/context_snapshot/{cases,grading}.py score、passed；B benchmarks/longmemeval/run.py sort_sessions_chronologically、ingest_question、process_question_retrieval|保留公开格式与隐藏值分离，先按序写入再跨线程检索。适配本地任务目录，舍弃宿主执行模型代码与大规模评测平台|A libs/evals/tests/unit_tests/test_trajectory.py 可见工具与文字；D 空产物失败、JSON 键与值分验；B 检索与最终回答分计|
