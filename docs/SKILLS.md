# P5 技能模块交接

## 实现前的取舍

以两份销售 CSV 为例，Lead 需要先知道哪些技能能用，按需读取字段口径，只将两份文件交给离线脚本。延迟启动的 Worker 和恢复中的图仍需看到原件版本。新 run 重新发现，旧 run 的文字和脚本都不能漂移。

按 [S 83021e2](SOURCE_MAP.md) 的目录和渐进披露规范、[A b932f779](SOURCE_MAP.md) 的 `libs/deepagents/deepagents/middleware/skills.py` 走查发现、下载、解析、`abefore_agent`、`modify_request`、按工具结果识别已读技能。依赖锁定 Deep Agents 0.7.49，直接使用 SDK 的 frontmatter 解析、名称规则、状态 schema 与目录注入。该版本对名称不匹配只警告，多来源后写覆盖，读取识别匹配 `file_path`，有缓存时跳过扫描。本项目按快照枚举资源，拒绝错名及未指定来源的冲突，识别成功的 `read_file(name=...)`，工具统一由 P1 注册。禁用 SDK 自动附加工具和 pin 正文，避免从元数据扩权或把正文当用户输入。

按 [默认技能清单](plan/DEFAULT_SKILLS.md) 走查 D 3b088970 三个 public 技能、分析脚本多表加载与导出、A 两个示例。保留调查、复核与报告结构，适配扁平文件和实际 MCP 工具名。D 的脚本有持久化缓存和 Excel 扩展安装，默认沙盒仅预置 Python，因此脚本独立实现，CSV 可离线运行，扩展按镜像能力启用。出处与 MIT 声明见 [技能许可](../skills/NOTICE.md)。

## 接口与状态

- 宿主对根 run 调用 `pin_skills(root, builtin, run_id, resume=...)`，在数据根的独立 SQLite 中按 SHA-256 共享不可变文件内容。新运行只扫描内置和明确启用的目录，工作区不参与发现。恢复或后台分支按根 run 取版本，缺失、损坏或宿主策略改变时停止。旧原型检查点没有对应版本，不能从当前目录补造。
- 同一次装配每个分支各用 `snapshot.view(role=..., enabled=..., tools=..., images=..., capabilities=...)`。P1 登记 `view.digest`，事件记录 `view.diagnostics`，P3 计算目录预算。文件和脚本只允许在同一视图内按精确路径查询。只读路径兼容旧式 `/<技能>/SKILL.md`。完整目录用 `read_file(name="/skills/index", offset=0, length=4000)` 分页，单位为字符。
- `view.script(path)` 返回经授权的快照入口、镜像能力和内容摘要。P6 负责隔离执行及输入输出审查，模型只能给入口、参数数组和显式文件清单。脚本不在宿主上运行。

## 宿主配置

未提供 `<数据根>/skills.json` 时仅扫描内置目录。项目目录需指定绝对路径，位于运行数据目录之外。下面的示例允许项目覆盖同名 audit 技能，并只授权 Lead 使用该包的指定入口。

```json
{
  "sources": {"project": "E:/trusted-project/skills"},
  "overrides": {"audit": "project"},
  "bindings": {
    "audit": {
      "source": "project",
      "roles": ["lead"],
      "required": ["read_file"],
      "optional": ["data_dictionary"],
      "scripts": {"scripts/check.py": "python"},
      "execution_required": true
    }
  }
}
```

每个名字的绑定整体替换默认绑定。覆盖正文不会继承其他来源的脚本执行权。没有绑定的技能只提供文字流程。显式空角色列表禁用该技能，省略则使用角色的 Skills 开关。模型能读取目录的前提是有 read_file。required 和 optional 可以是实际工具名，或由受信 MCP 配置映射到实际工具名的能力名。映射后检查当前角色真实可用的名称，再与声明的 allowed-tools 取交集。普通工具在 P1 独立授权；技能内的工具提示不改变其注册和权限。

按目录名称排序，单个包接收 SKILL.md、references、assets 和 scripts 下的普通文件，拒绝链接，脚本只收 UTF-8 Python。单文件最多 2 MB，每包最多 256 个文件、8 MB，目录最多 12 层。二进制资源参与版本校验，模型只可按页读取正文、引用和文本资源。镜像缺少脚本环境时 table-check 仍能解释 CSV 格式，data-analysis 不可见。deep-research 需要同时映射 web_search 和 web_fetch。格式、调用参数和导出条件见 [计算说明](../skills/data-analysis/references/commands.md)。

## 维护和验证边界

数据根的 `skills.sqlite` 存储根运行清单和按内容共享的对象。当前保守保留，只有宿主确认主图、所有子任务和后台分支都不再可恢复后，才可调用 `release_skills(root, run_id)` 删除该根引用及无引用对象。对进行中的图，授权在装配时确定；权限变化在下次装配时检查。源目录内容变化只影响新运行。

[模块测试](../tests/test_skills.py) 覆盖前置元数据、发现隔离、分页提示、跨分支固定版本、授权撤销、脚本白名单及 CSV 实际计算。统一验证由主流程执行。脚本回归使用临时目录和本地 Python，不能证明 Docker 隔离效果。可选预装 DuckDB、openpyxl 环境与真实模型选技质量需独立验证。
