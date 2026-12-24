# 默认文件工具

## 设计依据和边界

用户要从多个文件中找到差异并修订报告。Lead 只能查本会话，Worker 只能查派发时固定的输入和自己的输出。Worker 修改输入时发布同名输出，保留原输入和父文件。阶段范围见[原型安排](plan/PROTOTYPE_COMPLETION.md)，版本见[固定版本表](SOURCE_MAP.md)。

- [DeerFlow 3b088970 的工具筛选](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/tools/tools.py#L115)按组和环境筛选工具，[文件工具](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/sandbox/tools.py#L3282)从可见根查找并限制结果，替换时在锁内读改写，处理 CRLF。本地沿用 P1 最终工具表、文件写锁、摘要和回执。仅在单层工作区匹配文件名。技能和 P3 私有引用继续由 read_file 分流。
- [Deep Agents b932f779](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/deepagents/deepagents/middleware/filesystem.py#L902)在工具层检查权限、按匹配位置裁剪长行，后端负责实际编辑。采用该职责划分和 old_string、new_string 参数。现有 Workspace 与 TaskSpace 分离了读取视图和发布目标，因此使用本地适配，省去目录树、正则检索和全局替换。两份 MIT 源码只作行为参考。
- 搜索互联网和提取正文由[可选 MCP](MCP.md)提供，文件工具不向第三方发送数据。

## 工具接口

[工具工厂](../harness/file_tools.py)为当前图绑定工作区、结果存储和技能视图。Lead 和默认 general 具有以下五项工具。默认 research、verify 只可列举、检索和读取。

|调用|结果和限制|
|---|---|
|`list_files(pattern="*")`|按文件名排序。模式按大小写匹配，支持 `*`、`?`、`[abc]`。不接受目录。|
|`grep(query, pattern="*", limit=50)`|在文件名匹配的 UTF-8 文本中按大小写查单行字面量。跳过解码失败或含 NUL 的文件。每个命中行返回一次，字段为 name、从 1 开始的 line 和围绕首次匹配的 text（最多 240 字符）。limit 范围为 1 至 100，达到上限时可缩小文件范围再查。|
|`read_file(name, offset=0, length=4000)`|按字符偏移读取，单页最多 8000 字符。只有此入口能按权限读取技能和 P3 私有引用。|
|`write_file(name, content)`|以 UTF-8 创建或整文件替换，返回文件名。|
|`edit_file(name, old_string, new_string)`|单次替换，返回文件名。old_string 必须非空且恰好出现一次，重叠匹配也算多次。new_string 为空表示删除。按 read_file 可见的换行匹配，新换行沿用附近的格式，保留替换范围外的字节。|

两个写入口都通过 Workspace 临时文件和原子替换发布，上限 2,000,000 字节。检索结果过长时走 P3 回读。技能目录、归档和其他分支不在文件列表或检索范围内。

## 恢复与验证

[操作记录](../harness/operations.py)在目标写锁内记录编辑前可见文件和发布目标的版本，以及 prepare_edit 生成的预期字节摘要。Worker 首次编辑时，可见文件来自输入快照，目标仍可能不存在。工具执行时再次核对摘要，无法确认则拒写。恢复时先检查发布目标是否与预期相同，再判断能否重试，避免将同一处替换两次。目标被其他操作改写时转为待核对。完成的回执复用原结果。

基础验证见 [test_default_tools.py](../tests/test_default_tools.py) 与 [test_mcp.py](../tests/test_mcp.py)。用临时目录和受控 MCP 连接验证，真实服务、真实模型和进程硬崩溃不在本轮范围内。
