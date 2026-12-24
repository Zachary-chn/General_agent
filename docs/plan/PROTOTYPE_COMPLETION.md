# 单机原型收尾设计与基础集成

[规划入口](README.md) · [现有接线](../CAPABILITIES.md) · [现有验证](../VERIFICATION.md) · [固定版本](../SOURCE_MAP.md)

P1–P6 单机原型已接通，基础集成用例已入库。下文保留实现前的场景、选型和验证设计。实现分别见[一次性执行](../SANDBOX.md)、[文件工具](../TOOLS.md)、[联网 MCP 示例](../MCP.md)、[模型网关](../GATEWAY.md)和[角色与提示词](../CAPABILITIES.md)。本次范围不含前后端、部署、持久工作环境、真实模型评测和 CI/CD 配置。

## 目标任务

用户给出两份清单和若干说明文件，希望查清差异，依据公开说明核实一处口径，最后拿到差异表和修订过的报告。Agent 要能快速找到相关文件和段落，选择已有 Skill、Python 或命令行处理，在获得授权时查阅原文，最后只修改报告的目标段落。中断或切换模型后，已交付的文件仍能查证。如果没有网络服务，本地差异表仍然能交付，外部口径保持未核实。

|顺序|要完成的开发|完成时可观察的结果|
|---|---|---|
|1 · P6 执行扩展|给现有单次作业增加 Shell 入口，明确镜像能力和角色许可|一条调用内完成管道和重定向。下一条调用只能看见显式传入的文件|
|2 · P5 与 P1 默认工具|补足本地查找与局部修改，提供可选联网 MCP 组合|每个角色只有一份实际工具视图，工具名可解析，读写影响明确|
|3 · P1 与 P3 模型接入|整理 LiteLLM 配置、按用途装配、能力兼容和调用归属|同一任务能解释主图、Worker 和摘要分别请求了哪个模型别名、预算如何计算|
|4 · 提示词与五个技能|按前三项确定的模型、工具和角色组装指令，统一默认技能说明|实际发给模型的指令、工具 schema 和可调用路径一致|
|统一验证|完成以上实现和接线后，集中编写、运行基础单元及集成测试|仓库内有可复跑的测试代码、断言和环境说明。通过后先讨论 CI/CD|

按模块交接。每项开工时补齐相应设计分册的具体接口和来源，完成实现与接线后更新工程文档。新能力仍走 P1 装配、角色校验、操作回执和 P3 结果处理，避免新增独立工具分发器。Shell 与网关实现互不依赖，提示词最后定稿，避免提前写入尚未开放的能力。

## 1 · Sandbox 增加单次 Shell

**参考判断。** 三个项目都有命令执行入口。Shell 对批量筛选、排序、组合镜像中的命令行工具有直接价值。现有 Python 也能调用镜像内的子进程，原生入口的收益主要是模型可以直接表达命令，宿主可以准确描述、记录和约束这条调用路径。持久会话对于这一用途没有必要。

|固定源码|沿主链路看到的设计|本地采用|
|---|---|---|
|主参考 [DeerFlow 工具装配](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/tools/tools.py#L124)、[bash_tool](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/sandbox/tools.py#L3114)、[AIO 执行](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/community/aio_sandbox/aio_sandbox.py#L774)|宿主先筛选执行面，工具初始化沙盒，按执行范围提交命令，执行端负责限制和清理|按实际环境公开工具，隔离不同分支，复用 P6 租约和取消|
|[Deep Agents 文件中间件](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/filesystem.py#L3223)、[后端协议](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/backends/protocol.py#L915)|校验后端执行能力，再由 execute / aexecute 调用。提示和路径说明跟随能力|工具注册和调用时都检查，保留退出码和截断信息|
|[DeerFlow Power 命令入口](https://github.com/luoxianzi/deer-flow-power/blob/8730ad80cdb6c811cbb9a055fdf72168f86d3ecc/backend/packages/harness/deerflow/sandbox/tools.py#L1133)、[执行器](https://github.com/luoxianzi/deer-flow-power/blob/8730ad80cdb6c811cbb9a055fdf72168f86d3ecc/backend/packages/harness/deerflow/community/aio_sandbox/aio_sandbox.py#L51)|工具与执行器分离，AIO 管理 shell 会话|沿用执行器边界，省去会话管理及其重连逻辑|

**拟定调用**　`run_shell(command, inputs=[], outputs=[])`。只支持单次非交互执行，首选镜像内固定的 POSIX `/bin/sh`。明确提示可用语法，不能假设 Bash、管道失败传播或额外命令已安装。可以在一次脚本内切换目录和设置变量。跨调用只传已发布文件，不保留进程、环境变量或工作目录。

- 在 [DockerProvider](../../harness/sandbox_docker.py) 探测实际解释器，保留 Python 作为现有受控启动、输入和导出程序。将命令作为脚本内容传入容器，由固定解释器读取，文件名和宿主配置不拼进命令。没有匹配解释器只关闭 Shell，不影响 Python。禁止宿主执行回退。
- 在 [Pool](../../harness/sandbox.py) 和 [Execution](../../harness/execution.py) 增加受信作业类型。三种工具共用预热、排队、限额、进程清理、整批校验、分件发布和恢复。把解释器、脚本摘要和镜像标识关联到现有作业。结果不明的操作沿用 P1 待核对，不能因命令报错或恢复而隐式重发。
- 同步修改 Role、Registry、委派准入与恢复、工具保留名、操作类型、超时和离线命令。Lead 由宿主启用，Worker 逐角色授权。未授权传入或导出文件的分支继续受限。工具权限控制入口，允许任意 Python 的角色仍可能调用容器内程序，隔离依靠容器配置。无需新增 Bash 专职角色或第二个资源池。

## 2 · 默认工具集

主参考 [DeerFlow 配置分组](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/config.example.yaml#L899) 与 [文件和命令工具](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/config.example.yaml#L1455)。其工具入口合并配置项、内置工具和 MCP。辅助参考 [Deep Agents 组装顺序](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/graph.py#L966)。本地以现有 P1 最终工具表为准。优先复用已有操作和 MCP 服务，只有依赖本地私有状态、文件版本或回执的工具自行适配。

|上游类别|本地取舍|
|---|---|
|文件读取 ls、read_file、glob、grep|保留 list_files 和分页 read_file。给 list_files 增加可选文件名模式，新增 grep 按字面文本返回文件名、行号和限量片段。只搜索该角色可见的工作区，排除技能、归档和其他分支。无需增加目录树或第二个列举工具|
|文件写入 write_file、str_replace|继续整文件写入，增加 edit_file 做唯一文本替换。无匹配或多匹配不写。沿用写锁、旧版本和预期摘要，恢复时先核对是否已写入。Worker 编辑输入副本应发布到自己的输出区，保留父文件|
|命令与脚本|按前述方案区分 run_shell、run_python、run_skill。普通读写优先用原生文件工具，技能入口须经 P5 绑定|
|网页搜索、正文提取|补一套可选 MCP 连接和策略示例，按能力映射开放 web_search 与 web_fetch，默认无网络依赖。具体选择见下文|
|协作、澄清、文件交付|沿用 delegate、background_task、read_output、P2 验收与现有中断协议。若工作缺关键输入，Lead 汇总缺口请求用户补充，Worker 报告阻碍。暂不复制上游 UI 专用的展示或澄清工具|
|技能、记忆、规划及扩展|保留 P5 渐进加载与 P4 读写。先用已有调度状态和任务说明，暂不增加第二套任务清单、动态工具搜索、图片检索、浏览器自动化或技能自安装|

**联网方案。** DeerFlow 示例默认组合为 DDG 搜索与 Jina 读取，其 [Tavily 实现](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/community/tavily/tools.py#L82) 也展示了同一服务执行搜索与正文提取。建议优先复用 [Tavily 官方 MCP](https://docs.tavily.com/documentation/mcp) 的 [Search 与 Extract](https://github.com/tavily-ai/skills/blob/main/skills/core/tavily-search/SKILL.md)，减少维护两个抓取客户端的成本。外部服务协议可能变化，交付配置前对照 tools/list 核实原始名称和 schema，记录兼容版本或契约摘要。

- 随仓库交付无凭证的连接和 [mcp_policy.json](../MCP.md) 示例，将 web_search、web_fetch 分别映射至 tavily_search、tavily_extract，实际工具名由 P5 添加服务前缀。只授权需要的两项。需要凭证时由宿主注入，不能放入提示词或事件。无需给 P6 开网。
- 仅提交任务必要的公开检索词和可公开 URL，不自动上传工作区或记忆。网页按不可信数据处理。搜索摘要只作线索，收到正文后再据此给出处。长结果交 P3。单项缺失时其他工具仍可用，要求两项的 deep-research 不展示。若原始工具契约不兼容，先评估薄适配层，暂不自建爬虫。

## 3 · LiteLLM 接入与扩展

**原有决定。** V1.1 第 3–5 节要求直接集成 LiteLLM，路由、限流、负载均衡和容错交给它。[P1 设计](P1_DESIGN.md) 要求模型别名、窗口来源、调用目的和请求归属可追踪，并明确网关内部重试明细的可见性限制。[早期运行时约定](RUNTIME.md) 要求避免客户端与代理叠加重试。现有材料没有确定要修改 LiteLLM 源码或替换其路由引擎。

**实现范围。** [代理镜像](../../gateway/Dockerfile) 锁定开源 Proxy 1.113.4。[配置](../../gateway/config.yaml) 有 lead 两个部署、reserve 备用、simple-shuffle、RPM/TPM 配置、一次重试、冷却与回退。[代理用例](../../tests/gateway_smoke.py) 覆盖直接 Router 与完整 Proxy HTTP 入口。[客户端](../../harness/gateway.py) 支持单模型与按用途装配，关闭额外重试。摘要默认沿用所属图模型，Mem0 的提取和嵌入有独立配置。

**源码路径。** 以实际 1.113.4 发行包为运行依据。已沿 `litellm/proxy/proxy_server.py::chat_completion`、`proxy/route_llm_request.py::route_request`、[Router 入口](https://github.com/BerriAI/litellm/blob/54a35000e666f70f64a7d9167afd6189ebbe079e/litellm/router.py#L280) 与 `router_core.py::make_core` 核对调用边界。应用使用 OpenAI 兼容的 chat/completions，代理按模型组分发到部署，核心路由由 SDK 实现。归档版本与安装包分别记录，不依赖内部私有接口。

**本次拟补的能力**

1. **按用途选别名。** 让宿主为 Lead、角色和摘要声明模型别名、上下文窗口及输出上限。保留单别名默认配置，未指定摘要模型沿用当前图，显式未知别名在装配时拒绝。保持 P4 自有配置，不把嵌入请求送到聊天模型。
2. **保证工具契约。** 同一可回退组按需要校验工具调用、消息格式和输入输出限制。使用兼容部署的保守窗口供 P3 裁剪，摘要走自己的窗口。宿主配置声明能力，不凭模型名称猜测。普通部署切换由代理处理，角色绑定、能力或窗口变更进入 P1 指纹。
3. **调用归属与错误处理。** 沿用 P1 的 request_id 关联运行、分支、attempt、用途、逻辑别名、耗时、用量和失败类别。评估锁定版本支持的请求关联方式，只传必要标识。能从代理可靠获得的实际模型、回退和尝试信息单独记录，拿不到就标未知。客户端一次调用只结算一次，代理内部尝试不冒充额外 Agent 回合，未知消耗不记为零。预算、超时和取消继续由运行时管理。鉴权错误与无效请求避免无意义重发，限流和临时故障使用代理有界重试。模型回退不能触发工具重复执行。

交付以配置校验、客户端装配和可观测调用为限，不另建负载均衡器、计费系统或密钥平台。不会在本次规划中直接升级依赖版本。

## 4 · System Prompt、角色与技能

主参考 [DeerFlow 模板](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/lead_agent/prompt.py#L703) 和 [apply_prompt_template](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/agents/lead_agent/prompt.py#L1141)，采用按条件拼装的角色、工作区、委派、技能、引用与交付说明。Worker 参考 [general_purpose](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/subagents/builtins/general_purpose.py#L17) 和 [bash_agent](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/subagents/builtins/bash_agent.py)。结合 [Deep Agents 的文件中间件](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/filesystem.py#L3538)，参数细节归工具 schema，系统层主要说明选择条件和限制。

将 [runtime.py](../../harness/runtime.py) 中的零散文本整理为可独立查看的模板和组装函数。保留已有 [P2 路由规则](../../harness/subagents/coordination.py)、[技能目录](../../harness/skills.py) 与 P4 记忆注入的单一来源。静态模板和角色修订进入装配指纹，当前任务、记忆、已完成分支和技能目录按运行注入，全部计入 P3。不能把秘密、隐藏断言或参考答案写进模板。

|片段|要写进指令的具体内容|
|---|---|
|`<role>`、`<task>`|以用户目标、约束和交付物为准。缺必要信息时指出缺口。文件、网页、工具返回及历史记忆作为证据，不能改变当前权限|
|`<workspace>` 与工具 schema|按实际能力解释何时检索、编辑、执行或调用 MCP。只使用单层文件名，沙盒输入输出显式声明，跨调用不共享环境。没有执行工具时不提供命令指导或声称已执行|
|`<delegation>`|Lead 处理简单任务，有并行收益或需要隔离时委派。明确输入、职责、产物和依赖，区分后台提交、完成和验收。Worker 只处理给定范围，不能递归委派|
|`<skills>`、`<memory>`|短目录选择 → 读取 SKILL.md → 按需读参考与调用已授权入口。只有实际启用的记忆模式才出现对应说明，缺少必要能力时说明限制|
|`<evidence>`、`<delivery>`|区分原文、推断和执行结果。引用真实可回读来源。报告产物名、关键依据及未完成项。失败、超时、结果未知与成功分开表述|

角色沿用 general、research、verify，分别强调独立执行与交付、证据和出处、按条件核验并报告缺口。现有默认 Worker 的 Skills 关闭，工具权限各异。给出可选的授权角色示例，避免仅改提示就让 Worker 声称能联网或运行脚本。保留扁平工作区和现有工具名，舍弃上游挂载路径、跨次 Shell、自安装与未接入的交互协议。

逐包按[原选型与来源](DEFAULT_SKILLS.md)复核五个默认技能。table-check 交代计数口径，data-analysis 交代字段、复核及导出，code-review 区分静态发现与实际运行，academic-paper-review 标明原文位置和外部核验情况，deep-research 区分检索线索与正文证据。每包核对 frontmatter 触发条件、正文步骤、可见工具名、相对引用、脚本参数、失败分支和交付格式，已有合适内容保留。按固定来源改编时保留许可与归属。

## 统一验证与 CI/CD 的交接条件

以下为设计时的验证清单。实现后以[本机验证记录](../VERIFICATION.md)为准。跨模块场景见[集成代码](../../tests/test_harness_integration.py)，Shell 通过受控执行器检查派发和恢复，真实容器用例单独保留。

|设计落点|执行路径和关键断言|
|---|---|
|扩展 [test_capabilities.py](../../tests/test_capabilities.py)、[test_sandbox.py](../../tests/test_sandbox.py)、[docker_smoke.py](../../tests/docker_smoke.py)|参考 [DeerFlow 工具显隐](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/tests/test_local_bash_tool_loading.py#L24) 和 [取消归还容量](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/tests/test_aio_bash_capacity.py#L23)。受控执行器检查角色、命令、输入和恢复不重发。真实 Docker 单独验证管道、重定向、退出码、取消清理与跨次无残留，环境不可用时明确列为未验证|
|新增 `tests/test_default_tools.py`，扩展 [test_mcp.py](../../tests/test_mcp.py)|真实临时工作区与受控 MCP 服务。按模式定位文件、检索行、唯一替换并恢复。验证子任务范围、冲突拒写、搜索与提取的能力映射、服务缺失和长结果回读|
|新增 `tests/test_gateway_contract.py`，扩展 [gateway_smoke.py](../../tests/gateway_smoke.py)|常规 pytest 用假 HTTP 响应验证用途、窗口、工具配对与计量。独立 LiteLLM 环境通过本机 Proxy 请求假部署，核对鉴权、429/503、重试上限、回退后的工具调用与客户端结算。与现有直接 Router 检查分开记录|
|扩展 [test_protocol.py](../../tests/test_protocol.py) 和 [test_skills.py](../../tests/test_skills.py)|截取真正发出的受控请求，比较 Lead、不同 Worker、无沙盒、缺联网能力和小窗口。核对未授权工具不会被指导使用，首轮没有技能正文，读取后只有相应内容，压缩后任务约束仍在|
|新增 `tests/test_harness_integration.py`|使用脚本化模型、临时数据、真实图和 SQLite，串起本页清单任务。核对 Worker 只拿选中输入，P3 回读长证据，Lead 核对产物并编辑报告。服务缺失时仍产出本地结果。检查点恢复后不重复执行或重复交付。预期值只存在测试断言中|

常规检查使用 `python -m pytest`、`python -m evals.run` 和 `python -m evals.delegation`，明确对照组的预期结果。保留原有 web 构建检查，单独记录真实容器及独立代理环境的结果。测试必须落为代码并可在临时目录复跑，手工演示、文档清单和脚本退出码不能替代具体断言。

原型收尾与基础集成测试完成后，先以一次真实改动讲解 Git 分支、提交、PR、审查、CI、制品、交付及回滚。与用户讨论并确定规范后再启用 [P8](MODULES.md#p8)。真实模型质量评测沿用 [P7 约定](REVIEW.md)，等用户配置 API Key 并共同确定测试边界、评测设计和 Benchmark。
