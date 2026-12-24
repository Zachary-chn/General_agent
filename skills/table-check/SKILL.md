---
name: table-check
description: 核对单个 UTF-8 CSV 的表头与数据记录数，解释计数规则。不适用于多表比较和异常分析。
---

先读 [计数规则](references/format.md)。仅将指定 CSV 交给离线沙盒，例如

```json
{"path":"/skills/table-check/scripts/check.py","args":["orders.csv"],"inputs":["orders.csv"],"outputs":[]}
```

目录显示脚本可用时调用 run_skill。确认 exit_code 为 0 且 error 为空，再从 stdout 解析 columns 和 rows。报告时说明表头不计入记录数。空文件缺少表头，需明确指出。脚本不可用时只解释格式和未执行的步骤，不能声称已核对行数。
