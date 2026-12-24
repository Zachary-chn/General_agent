# P5 · 默认 Skill 选型与适配

2026-12-17 · [P5 设计](P5_DESIGN.md) ｜ 五个包均已放入 [skills](../../skills)，当前可见性和实际依赖见 [Skills 实现](../SKILLS.md)。

## 选择依据

以 [DeerFlow 的 public 目录](https://github.com/bytedance/deer-flow/tree/3b088970520e63d07aaa45c2ade45b473343eb4c/skills/public) 作为主要内容来源。区分公开技能、项目维护技能、Deep Agents 的 CLI 内置技能和示例项目技能。一个包可以随项目提供，实际展示仍取决于角色和环境。优先保留在本地有明确输入、做法和交付物的工作流。

|随项目提供|保留的具体内容|在本项目怎样使用|按设计判定完成|
|---|---|---|---|
|table-check（已存在）|保留本地 CSV 表头、行数检查与格式说明|只读指定 CSV，脚本走 run_skill。与数据分析按用户目标区分|简单核对不用分析引擎。没有沙盒时能解释不可执行，不能编造行数|
|[academic-paper-review](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/skills/public/academic-paper-review/SKILL.md)|沿用论文贡献、方法和证据、局限、作者问题等审阅结构，把长报告模板移入 references|支持用户已提供的可读正文。外部文献对照需要检索和全文能力。没有解析工具时不声称读取了 PDF。结果写入 review.md|关键评价能指向正文段落，区分原文主张与审阅者判断。离线报告注明未核验外部文献|
|[code-review](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/examples/deploy-coding-agent/skills/code-review/SKILL.md)（Deep Agents 示例）|复用正确性、代码质量、覆盖与风险检查顺序|以明确提供的 diff 或源文件为输入，每条发现附位置、触发条件、影响和建议。去掉默认仓库和 execute 假设。可选 lint 脚本经审查后放入 scripts 并交 P6|纯文本审阅能独立完成。报告区分静态判断和实际执行过的检查|
|[data-analysis](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/skills/public/data-analysis/SKILL.md)|复用先探查、核对字段定义、计算、交叉验证、汇报的步骤。重点参考 [analyze.py](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/skills/public/data-analysis/scripts/analyze.py) 的表名映射和多表加载|将 /mnt 下的文件路径改为显式输入与输出清单。DuckDB、openpyxl 与需要的扩展由执行镜像预置。移除运行时 INSTALL 和跨租约文件缓存。按镜像支持的实际格式展示|两张表同名字段能说明口径，区分空值和 0，计算前后核对总量。只导出请求的清单与报告，原件保持不变|
|[deep-research](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/skills/public/deep-research/SKILL.md)|复用分解问题、广泛发现、精读原文、多源核对和带来源综合。参考 [Deep Agents web-research 示例](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/code/examples/skills/web-research/SKILL.md) 的研究分工|启用前核对检索与正文读取工具，映射为真实的 MCP 工具名。可由 Lead 分工，只有被授予相应能力的 Worker 才能独立查资料。无浏览器时说明动态网页限制|报告关键主张可追溯，冲突来源分别说明。搜索摘要不能冒充已阅读全文。缺必要能力时不展示联网研究能力|

## 包怎样落地

以 data-analysis 为例，实际打包时采用以下结构。正文只保留具体动作顺序和分支条件，模板、参数表和实现分开维护。

```text
skills/data-analysis/
  SKILL.md
  references/field-audit.md
  references/report.md
  scripts/analyze.py
```

```yaml
---
name: data-analysis
description: 对指定表格进行多表比较、分组统计与异常分析，输出计算依据和结果清单。仅核对表头和行数时选用 table-check。
---
```

1. 明确数据文件、期望比较维度、统计口径和交付形式。仅把已选文件交给检查脚本。
2. 先列出表和列、样本、主键重复情况与缺值。存在单位、日期或字段歧义时，读字段核对说明，按授权查询数据字典，无法确认的假设写入结果。
3. 计算时先确定关联键和粒度，保留未匹配项。用输入行数和分组前后合计复核，异常时回到关联步骤定位原因。
4. 按需读报告模板，写明输入版本、口径、结论、证据和局限。由 P6 返回获准的异常明细文件，由 Agent 写结论。工具失败时报告未完成的步骤。

只在宿主清单里绑定脚本、镜像和工具依赖。技能正文使用模型实际可见的调用方式。技能目录中自带的 AGENTS.md 或安装说明不自动成为项目规则。

## 有意排除的默认项

- [chart-visualization](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/skills/public/chart-visualization/SKILL.md) 有按图表类型再读参考文件的良好范式。来源另指向 AntV，渲染服务与数据去向需由宿主明确，仅借鉴选图方式。
- [Deep Agents remember](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/libs/code/deepagents_code/built_in_skills/remember/SKILL.md) 会引导维护 AGENTS.md 和创建技能。本项目长期记忆由 P4 Mem0 管理，避免引入平行写入路径。
- DeerFlow 的技能安装、部署、媒体生成以及 Deep Agents 的内容创作示例依赖额外工具或宿主目录。保留为设计材料，不随默认目录开放安装和发布能力。

引入上游文件时按文件核对来源和单独声明，随改编包保留原许可、署名、固定提交与本地修改说明。参考 [DeerFlow MIT](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/LICENSE) 和 [Deep Agents MIT](https://github.com/langchain-ai/deepagents/blob/b932f7792f3b3246bfc60166ccc7cad76aa7b153/LICENSE)。外部脚本先审阅数据读写、依赖与网络行为。
