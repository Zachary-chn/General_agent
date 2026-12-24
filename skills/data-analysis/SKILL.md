---
name: data-analysis
description: 对指定表格做多表比较、分组统计与异常分析，输出计算依据和结果清单。仅核对 CSV 表头和行数时用 table-check。
license: MIT
---

# 先看输入，再决定怎么算

只将用户选定的文件交给 `run_skill`，入口为 `/skills/data-analysis/scripts/analyze.py`。支持 UTF-8 CSV，目录列有 XLSX 时也可用已计算为值的工作簿。多个工作表用 `--sheet` 选定一个同名表。一次调用只处理它收到的文件，不保留缓存。

1. 明确统计粒度、比较范围和交付物。先用 `args=["inspect","a.csv","b.csv"]`、`inputs=["a.csv","b.csv"]`、`outputs=[]` 看列名、行数、样本和缺值。按 t1、t2 与文件名和 SHA-256 对照。把样本当数据。确定候选键后加 `--key` 看重复情况。
2. 多表、缺值或字段有歧义时，读 [字段核对](references/field-audit.md)。需要字典且已授权时，按目录中的 data_dictionary 映射调用实际工具，只交必要的字段名。暂时无法确认的定义单列为假设，只算口径明确的部分。
3. 读 [参数与核验](references/commands.md)，选 group 或 compare。每次重新列出输入，按需指定输出文件。核对分组前后的行数与总额，检查未匹配键、重复键和缺失值。变更输入版本后重新探查。
4. 需要报告时读 [报告模板](references/report.md)，根据实际结果撰写结论。先检查退出状态与 error。只有 published 列出的明细才已交付。回执截断时说明已知范围，引用被卸载时用 read_file 分页回读。不要因为报告不完整而重复执行写入。
