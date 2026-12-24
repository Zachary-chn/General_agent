# P5 · Skills 与 MCP 设计

2026-12-17 · [运行时接线](../CAPABILITIES.md) · [默认技能与适配清单](DEFAULT_SKILLS.md) · [沙盒设计](P6_DESIGN.md) · [固定版本](../SOURCE_MAP.md)。

## 按一次任务确定边界

用户要求“比较两份销售 CSV，按数据字典解释退款口径，输出异常清单和结论”。Lead 从短目录选中 data-analysis，读取 SKILL.md。授权的 MCP 数据字典服务能解释字段时，只提交所需字段名。计算由本地脚本完成，P6 只得到指定文件。脚本生成异常清单，Lead 根据统计结果写结论。没有字典时照常计算可确定的指标，报告中标明未确认的口径。没有执行能力时，不能声称计算已完成。

```mermaid
flowchart TD
  A[P1 角色与可信配置] --> B[筛选本次运行可用能力]
  S[技能目录与版本] --> B
  M[MCP 工具发现] --> B
  D[P6 可用执行环境] --> B
  B --> C[P1 装配指纹与 P3 窗口]
  C --> L[模型选择行动]
  L --> R[按需读 SKILL.md 和参考资料]
  R --> C
  L --> T[调用授权 MCP 工具]
  L --> E[经 run_skill 提交 P6]
  T --> O[P1 操作回执与 P3 结果回读]
  E --> O
  O --> C
```

普通工具可独立调用。Skill 可以只有文字指导。只有确实需要脚本或远端数据的步骤才产生相应调用。保留 LangChain 的一个工具注册入口。

## Skills

主参考 [Deep Agents SkillsMiddleware](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/skills.py#L1239)，采用 [Agent Skills 目录和披露规范](https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/docs/specification.mdx)。[DeerFlow public 技能](https://github.com/bytedance/deer-flow/tree/3b088970520e63d07aaa45c2ade45b473343eb4c/skills/public) 提供默认任务内容。保留 SDK 的元数据解析、发现错误和目录注入，不额外做一套技能检索模型。

|环节|当前代码与设计决定|
|---|---|
|发现与刷新|[Runtime](../../harness/runtime.py) 已在新输入时清空 skills_metadata。上游 abefore_agent 遇到已有列表会跳过扫描。新 run 扫描内置和宿主明确启用的项目目录，按名称稳定排序。装配时核对 frontmatter、目录同名、文件类型、大小和链接边界。错误按技能隔离。重名仅允许受信配置指定覆盖来源，否则禁用冲突项并提示。上传文件不参与发现。|
|运行一致性|目录与读取统一使用同一份只读内容快照，包含正文、引用、脚本和资源的相对路径与摘要。相同摘要共享副本。P1 清单只记录版本摘要。新轮次可见修改，当前图、其延迟启动的 Worker 及恢复使用原快照和各自权限。恢复缺版本或权限已撤销时阻止相应执行。清理遵循可恢复图引用。|
|按需披露|目录先给名称、适用描述和可用条件。沿用 read_file(name="/skills/<name>/SKILL.md")，需要时再读 references 或文本 assets。适配 SDK 提示中的 file_path、limit 和工具读取识别，统一到 name、offset、length。旧路径仅在已授权的技能根内兼容。用 P3 计算目录成本，超过额度时保留简表和可分页目录查询，不静默丢失后半目录。|
|授权与执行|宿主维护每个技能需要的工具、可选能力、脚本入口与镜像要求。allowed-tools 只参与约束和提示，不能为模型授予能力。角色关闭 Skills 时目录、读取和执行一起关闭。已授权的 run_skill 仅解析快照里登记的入口，不接受任意工作区脚本。参数以数组传递，输入输出按 [P6 契约](P6_DESIGN.md) 声明。|
|能力变化|没有可用脚本环境的纯执行技能不进入可用目录，诊断里给出原因。具有独立文本流程的技能保留可执行部分。主图和子图分别按角色重新计算可见范围。|

## MCP

主参考 [langchain-mcp-adapters 客户端](https://github.com/langchain-ai/langchain-mcp-adapters/blob/52a4535f3eb4b98f386836e4d9b8c4cadf99afca/langchain_mcp_adapters/client.py#L129) 和 [工具转换](https://github.com/langchain-ai/langchain-mcp-adapters/blob/52a4535f3eb4b98f386836e4d9b8c4cadf99afca/langchain_mcp_adapters/tools.py#L357)。运行依赖为 Adapter 0.3.2 和 MCP 1.30.0。利用 P1 装配与操作记录、P3 结果存储补齐宿主职责。

**发现。** 保留 [discover](../../harness/mcp.py) 的按服务并发发现、前缀和限时。现有 mcp.json 继续交给 Adapter。另由宿主策略描述必需性、授权角色、工具允许列表、会话类型与影响分类，不向协议客户端透传这些策略字段。支持受信 stdio 和 Streamable HTTP。stdio 命令实际由宿主启动，不能把用户材料或 Skill 指令当启动配置。凭证来自宿主，日志只含服务标识、工具名、错误种类和耗时。

**绑定。** 直接使用 SDK 初始化、分页列举和 schema 转换。按服务和原始工具名维护稳定映射，向模型暴露实际带前缀的名称。先做角色过滤，再核对同名冲突及保留名，交 P1 记录来源、语义、schema 和策略摘要。默认仅 Lead 可见。Worker 需要显式授权的服务与工具，不继承主图连接。服务配置无效时按必需性处理，可选服务失败不影响其他工具。新运行重新发现，恢复时授权或契约变化沿用 P1 配置不匹配处理。

**连接。** 无状态工具默认 get_tools 加调用级会话。仅对需要连续上下文的指定服务，用 client.session 和 load_mcp_tools 绑定本次图的独立会话，发现与执行共用。由同一异步所有者进入和退出连接上下文，后台分支自行持有。断线后无状态只读操作可在重新发现并核对相同契约后有限重试。有状态会话丢失要明确报告，不能假装先前会话已恢复。没有跨任务全局常驻连接池。

**结果。** 处理内容块和 structuredContent。上游把结构化值放入 MCPToolArtifact，而 [P1 回执](../../harness/operations.py) 会排除 artifact。必须在进入 P3 和回执前把可见结构化内容整理成可解析结果，避免只保留一行文字。相同内容不重复传给模型。资源链接默认只返回 URI、名称和类型，按权限经原服务读取，禁止隐式下载。大结果沿用 P3 的私有引用和分页。模型窗口只计本次可见工具和消息。

**错误与恢复。** 明确参数错误、协议 isError、未发出请求分别返回配对错误。外部操作默认具有潜在副作用，只有可信策略能确认只读。超时、取消、断线或结果解码失败时，区分是否已发送、结果是否确定。已发出且结果不明的写操作交 P1 待核对，重连不自动重发。已完成操作复用回执。P1 需要把当前按名称判断影响的逻辑扩展为读取装配后的工具策略。

## 对照设计验收

|设计功能|实现后观察的行为|
|---|---|
|目录刷新与固定版本|同一会话更新技能后，新运行读新版本，旧任务恢复继续读旧版或报告版本缺失。坏元数据、重名和越界资源各有明确诊断。|
|按需加载与授权|首个请求看不到模板正文。按需读取后仅出现选中内容。关闭技能的 Worker 无法通过路径别名或脚本入口绕过限制。|
|默认技能实际适配|按[逐项清单](DEFAULT_SKILLS.md)核对步骤、依赖、交付格式和能力缺失行为，不以能发现目录作为通过依据。|
|发现与会话|本地受控服务覆盖分页、名称冲突、部分不可用。连续有状态调用保留会话，取消后关闭，后台分支与主图独立。|
|回执与恢复|结构化结果经过检查点仍可读，长结果能分页，错误与调用 ID 配对。模拟远端写完断线，恢复不重复写。|

以上为设计契约，机制验证见[验证记录](../VERIFICATION.md)。采用现有 [验收节奏](REVIEW.md)，真实模型选技效果留给 P7。
