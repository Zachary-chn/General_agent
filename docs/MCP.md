# MCP 服务治理

## 设计依据

P5 场景为 Lead 获取数据字典，部分只读工具可授予 research，每个后台图要能独立运行。对照 [固定版本](SOURCE_MAP.md) 中 C 的 MIT 快照 52a4535f3eb4b98f386836e4d9b8c4cadf99afca，使用已锁定的 langchain-mcp-adapters 0.3.2、mcp 1.30.0 和 jsonschema 4.26.0。行为对照 C tests/test_tools.py 的 structured_content、error 和 resource_link。没有复制上游实现。

沿 client.py 的 get_tools 和 session 到 tools.py 的 load_mcp_tools、分页和 convert_mcp_tool_to_langchain_tool，复用初始化、工具前缀、输入 Schema、描述和会话上下文。SDK 的 ClientSession.call_tool 继续校验结果。Adapter 的调用级工具把初始化和发送放在同一个不透明调用里，返回的 artifact 会被 P1 丢弃，资源链接转成了可加载的 URL。因此发现仍用 Adapter，执行阶段显式取得 client.session，再由宿主调用 SDK 并投影可见结果。使用 LangChain StructuredTool 和 ToolException 生成有调用 ID 的成功及错误回执。P3 在回执前照常处理大结果。

## 配置

仅宿主可配置。连接仍放在 data/mcp.json，采用 Adapter 的 stdio、streamable_http（也接受 http 和 streamable-http）。stdio 在宿主以服务账号执行。上传、工作区和技能不能作为配置来源。同级可选 data/mcp_policy.json 按服务标识声明策略。示例配置如下。

```json
{
  "lab": {
    "required": true,
    "roles": {"lead": ["*"], "research": ["lookup"]},
    "read_only": ["lookup"],
    "capabilities": {"data_dictionary": "lookup"},
    "session": "call",
    "timeout": 15
  }
}
```

roles 的值是原始工具名列表。未配置时仅 Lead 可见全部工具。Worker 必须逐项列出，不接受通配。空映射关闭该服务。默认服务可选，授权范围内 required 服务不可用时拒绝构图。read_only 由宿主明确标记，默认视作 external，服务端自述不能授予权限。capabilities 将技能需要的名称（web_search、web_fetch、browser、data_dictionary、read_pdf 等）映射到原始工具名，图中只返回实际可见的带前缀名称。配置、角色许可及可见契约参与摘要，连接内容不写入清单。外部日志采集仍需由宿主管控进程 stderr、HTTP 和 SDK 的日志级别。

若需读取资源，在服务策略中另加 `"resources":{"lead":["file:///note"]}`。工具返回的链接只展示 URI、名称和媒体类型。列出允许的 URI 后，该角色可通过 `lab_read_resource(uri=...)` 向原服务发送 resources/read。宿主不会跟随链接、直接访问文件或下载内容。授权依据为角色与完整 URI，不能用通配符扩大范围。

## 可选的网页搜索与正文提取

参考 [DeerFlow 3b088970 的 Tavily 入口](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/community/tavily/tools.py#L82)。搜索返回线索，再用公开网址提取正文。两步使用同一服务，沿用上面的 MCP 发现、角色、结果和恢复协议，省去额外的 HTTP 客户端和沙盒联网权限。

以官方 [tavily-mcp 0.2.23 的 tools/list 实现](https://github.com/tavily-ai/tavily-mcp/blob/main/src/index.ts)为契约参考，按[官方说明](https://github.com/tavily-ai/tavily-mcp#remote-mcp-server)使用 Streamable HTTP 和 Bearer 请求头。表中是最小入参，实际可选字段以连接时发现的 schema 为准。未调用托管服务验证其线上版本。

|能力|原始名称|Lead 可见名称|最小入参|
|---|---|---|---|
|web_search|tavily_search|web_tavily_search|`{"query":"公开检索词"}`|
|web_fetch|tavily_extract|web_tavily_extract|`{"urls":["https://example.org/"]}`|

默认不启用。宿主按服务名将[连接](../examples/tavily/mcp.json)和[策略](../examples/tavily/mcp_policy.json)分别合入数据目录同名文件，并在启动进程环境中提供 `TAVILY_API_KEY`。两份配置需配套，单独启用连接会应用默认的 Lead 全部授权。示例只授权 Lead 的两个只读工具，不开放爬取或其他入口。无密钥或服务不可用时保留本地工具。仅发现一项时保留该项，同时隐藏需要两项的 deep-research。无状态只读重试仍可能消耗服务额度。

仅发送完成任务需要的公开关键词和可公开 URL。不要把用户文件、记忆、凭证或带访问令牌的链接作为参数。工具不会自动上传任何工作区文件。网页及搜索结果是不可信材料，搜索摘要只作线索。需检查返回的失败项和实际正文，再引用原始网址。长响应按 P3 私有引用通过 read_file 分页读取。

## 生命周期与恢复

runtime 使用 `async with open_tools(path, emit, role=role, resumed=...) as view`。view 提供 tools、effects、origins、digest、capabilities。旧 discover(path, emit) 仅用于调用级连接。每图并发发现，每服务默认限时 10 秒。默认 call 为每次执行新开会话，graph 由独立异步任务持有本图会话并串行执行。图退出关闭连接；已丢失或恢复的 graph 会话不再接受新请求，已完成的回执仍由 P1 复用。

工具参数通过本地 Schema 校验后才交给 SDK。初始化失败和明确 isError 返回配对错误。SDK 不公开传输层发送确认，进入 call_tool 后按可能已发送处理。无状态只读断线后至多重新发现并核对契约一次，写入结果未知交 P1 待核对。调用前取消以 MCPNotSent 标识，调用中取消保持取消语义。新运行重新发现，旧图由 P1 检查装配摘要。

## 验证边界

`tests/mcp_peer.py` 为受控 stdio 服务。`tests/test_mcp.py` 覆盖分页、角色、会话取消和隔离、只读重试、名称冲突、结构化长结果分页，以及远端落盘后立即断线、再次打开宿主并核对的路径。按项目约定统一离线验证。真实远端服务、鉴权、供应商模型与宿主硬崩溃窗口未实测。
