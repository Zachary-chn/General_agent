# 通用 Agent Harness · 核心设计评审

2026-12-17 ｜ 依据需求 V1.1 ｜ [P1 运行时](../RUNTIME.md) · [P2 调度](../MULTI_AGENT.md) · [P3 上下文](../CONTEXT.md) · [P4 记忆](../MEMORY.md)

**先看 [P1–P4 联合设计与框架图](CORE_DESIGN.md)**。能力扩展与执行环境见 [P5 Skills 与 MCP](P5_DESIGN.md)、[默认技能选型](DEFAULT_SKILLS.md) 和 [P6 Sandbox](P6_DESIGN.md)。前端与部署仍暂缓。

## 评审入口

|分册|主要参考|重点判断|
|---|---|---|
|[P1 · Runtime 与 Lead Agent](P1_DESIGN.md)|DeerFlow，辅以 Deep Agents、LangChain 和 LangGraph|统一装配主图和 Worker，明确授权、运行消耗、工具副作用和恢复|
|[P2 · Multi-Agent Scheduler](../MULTI_AGENT.md)|DeerFlow，辅以 Deep Agents 和 DeerFlow Power|前后台调度已交付。此次只核对预算、上下文、记忆的接入边界|
|[P3 · Context Engineering](P3_DESIGN.md)|Deep Agents，辅以 DeerFlow|复用原生摘要，补齐工具制品、动态注入和最终请求窗口保护|
|[P4 · Long-term Memory](P4_DESIGN.md)|直接使用 Mem0 OSS，参考 DeerMem 的调用时机与合并方式|主动与被动读写、异步处理、语义检索、修订与撤回|

## 评审时需要关注的决定

|决定|本稿建议|理由|
|---|---|---|
|模型循环|统一采用 create_agent 与 LangGraph，按需复用 Deep Agents 中间件|在一个入口实施工具授权、计量和恢复，避免重复注册已交付的委派工具|
|状态|图检查点、操作记录、任务账本、长期事实分开管理|图能继续执行、外部动作已完成、任务结果可用、事实仍有效，各自有独立判断依据|
|预算|P1 负责累计消耗，P3 管本次请求窗口。P2 的后台消耗继续归属原始运行|主图返回后仍可能有未结算的模型调用|
|记忆|用户来源可追溯，显式纠错和撤回优先，自动提取与索引异步处理|过滤临时要求和第三方内容，避免旧批次和旧索引覆盖新决定|

P1 至 P6 单机主链路已接通。[能力装配与文件交付](../CAPABILITIES.md)串起 Skills、MCP、Sandbox 与运行时。现有验证范围见[验证记录](../VERIFICATION.md)。

**P1–P6 单机原型已完成基础集成验证。** [收尾设计](PROTOTYPE_COMPLETION.md)覆盖一次性 Shell、默认工具、LiteLLM 与角色提示词及技能。可从[跨模块用例](../../tests/test_harness_integration.py)和[验证记录](../VERIFICATION.md)查看实现范围和环境限制。P8 见[工程规范](../engineering/DEVELOPMENT.md)。暂缓持久化工作环境、前后端与部署。P7 真实模型评测另按约定启动。

## 开发顺序与进度

|阶段|前置|产物|本轮状态|
|---|---|---|---|
|P0 设计|需求与原型审查|本目录，明确裁剪和待证事项|本稿待评审|
|P1 Runtime|确认基座和状态边界|统一装配、执行与恢复|[单机核心已实现，离线验证通过](../RUNTIME.md)|
|P2 Multi-Agent|运行句柄、状态投影和工具契约|前后台委派、并发调度、隔离、聚合和中断恢复|[单机版阶段交付完成](../MULTI_AGENT.md#阶段交付清单)|
|P3 Context|P1 调用链、P2 子任务用量|压缩、卸载、请求窗口、独立图和回读|[已实现，离线回归通过](../CONTEXT.md)|
|P4 Memory|P1 终态、P3 注入接口|Mem0、主动和被动读写、修订和撤回|[真实 SDK 和本地存储已验证，模型质量待测](../MEMORY.md)|
|P5 Skills / MCP|P1 能力目录、P3 预算|按运行固定技能内容、按角色授权、按图管理连接|[设计](P5_DESIGN.md) · [五个默认技能](DEFAULT_SKILLS.md) · [Skills 实现](../SKILLS.md) · [MCP 实现](../MCP.md)|
|P6 Sandbox|P1 工具契约、P2 取消、P5 脚本接口|一次性租约、隔离执行、受控导出与资源恢复|[设计](P6_DESIGN.md) · [沙盒实现](../SANDBOX.md) · [交付与恢复](../CAPABILITIES.md)|
|P7 综合评测|原型完成，用户配置 API Key，共同确认单元与整体测试边界、评测设计和 Benchmark|真实任务样本、对照、失败归因、源码学习笔记|当前仅做[基础工程验证](REVIEW.md#开发节奏)，真实模型效果届时统一评估|
|[P8 Git 与 CI/CD 实践](MODULES.md#p8)|P1–P6 核心原型可运行，基础测试通过|GitHub Issues、短分支、PR、自动检查和源码发布|[实践日志](../engineering/walkthroughs/001-first-issue.md)|

## 其他材料

原始规划保留作追溯，包括[架构草案](ARCHITECTURE.md)、[早期运行时规格](RUNTIME.md)和[模块清单](MODULES.md)。涉及 P1–P4 的取舍以本轮联合设计、各分册及 P2 的实际实现为准。另见[固定版本表](../SOURCE_MAP.md)、[源码调研](SOURCES.md)与[评测和交接](REVIEW.md)。
