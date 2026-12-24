# 可复核的离线计算

统一用 `run_skill(path="/skills/data-analysis/scripts/analyze.py", args=..., inputs=..., outputs=...)`。参数逐项传入，所有文件使用单层文件名。只接受十进制定点数，最多 24 位整数、12 位小数，不含货币符号、分隔符或百分号。文本键按原样比较，包括前导零和空格。

## 分组

```json
{"args":["group","sales.csv","--key","region","--value","amount"],"inputs":["sales.csv"],"outputs":[]}
```

每组给出行数、缺值个数和非空数值之和。所有值为空时和为 null。空键单独成组。只有目录注明 DuckDB 时才可追加 `["--engine","duckdb"]`，用内存中的固定聚合语句复核小计。默认以 Python Decimal 计算和复核。

## 两表比较

```json
{"args":["compare","a.csv","b.csv","--key","id","--value","amount","--right-key","order_id","--right-value","net","--output","differences.csv"],"inputs":["a.csv","b.csv"],"outputs":["differences.csv"]}
```

同名列省略两个 right 参数。先按键分组再做全量对照，未匹配、重复、数值缺失、合计不同的键都列入异常。一个键可同时触发多项，按键计异常数。空关联键需先确认处理方法，避免错误合并。若重复代表正常明细，说明为什么可按键汇总，勿把重复直接判为业务错误。

核对每张表的 rows 与 grouped_rows、total 与 grouped_total。预览最多十行，需完整结果时声明新的 CSV 文件名并同步传入 --output 和 outputs。导出为了避免表格程序执行公式，会为疑似公式的键加单引号。没有导出需求时省略 --output、传空 outputs。
