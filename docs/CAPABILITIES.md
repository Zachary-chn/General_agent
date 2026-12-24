# P5 与 P6 的运行时接线

[设计入口](plan/README.md) · [P5](plan/P5_DESIGN.md) · [P6](plan/P6_DESIGN.md) · [依赖版本](SOURCE_MAP.md)

## 接入决定

```mermaid
flowchart TD
  Root[根运行] --> Pin[固定技能包版本]
  Pin --> Lead[Lead]
  Pin --> Worker[前台或后台 Worker]
  Lead --> Bind[各自装配角色、工具和图级连接]
  Worker --> Bind
  Bind --> Loop[P1 模型循环和 P3 请求窗口]
  Loop --> Read[读技能或参考资料]
  Loop --> Remote[MCP 调用]
  Loop --> Job[按清单申请一次性沙盒]
  Job --> Receipt[暂存执行回执和输出]
  Receipt --> Publish[核对版本并发布到当前工作区]
  Publish --> P2[Worker 产物登记和验收]
  Read --> Result[P1 操作记录和 P3 长结果回读]
  Remote --> Result
  Publish --> Result
  Result --> Loop
```

采用 Deep Agents b932f779 的目录元数据刷新语义，langchain-mcp-adapters 52a4535f 的调用级与显式 session 两种连接方式，以及 DeerFlow 3b088970 按实例引用释放的语义。执行依赖采用本项目锁定的 SDK。按一次根运行固定技能内容，按一次图执行打开和关闭连接，按一次操作申请一次性容器。三者不能共享同一个退出时机，后台 Worker 在 Lead 结束后仍能工作。宿主配置决定工具可见范围。SDK 的工具 schema、影响分类、策略摘要和技能版本共同进入 P1 装配校验。P3 接收整理过的可见内容，继续统一处理长结果。

## 角色、工具与提示词

[Runtime](../harness/runtime.py) 先确定角色权限、可用解释器和 MCP 连接，再用同一份工具清单筛选技能、装配图和生成[系统提示](../harness/prompts.py)。静态内容包括任务职责、输入可信度、证据和交付要求。Worker 只看到自己能用的工具，Lead 还看到可委派角色和结果采纳规则。工具权限由运行时检查。修改提示词无法获得额外权限。

技能目录按请求注入。正文、参考资料与长回执通过 read_file 分页读取。记忆、任务验收条件和实时调度状态分别由对应模块提供。主模型、Worker 模型和摘要模型的能力约束见[网关说明](GATEWAY.md)。静态装配变更后，旧检查点可能返回 `configuration_changed`。

默认 general 可查找、读取、写入和局部编辑，research 和 verify 只读。默认 Worker 关闭技能和命令执行。[可选角色配置](../gateway/roles.example.json)包含一个具备脚本与 Shell 权限的 operator 和使用 reserve 别名的 research，需与[模型配置](../gateway/models.example.json)配套使用。无 sh 时不会向 Lead 推荐 operator。受控环境下的完整流程见[两份清单和一份报告](../tests/test_harness_integration.py)。

## 文件和恢复协议

工具 `run_shell(command, inputs, outputs)`、`run_python(code, inputs, outputs)` 与 `run_skill(path, args, inputs, outputs)` 的文件参数均可省略，默认空清单。唯一兼容映射是已有的 table-check 单 CSV 参数。每次调用最多声明 32 个单层文件名，输入和输出不能重名。每个文件最大 2 MB，输入与输出各最多 8 MB。Worker 传入需要 read_file，导出需要 write_file。旧的 /python 与 /skill 仍可使用。以下离线命令仅在可用沙盒内执行。

```text
/shell-json {"command":"wc -l < a.txt > count.txt","inputs":["a.txt"],"outputs":["count.txt"]}
/python-json {"code":"from pathlib import Path; Path('result.txt').write_text(Path('a.txt').read_text().upper())","inputs":["a.txt"],"outputs":["result.txt"]}
/skill-json {"path":"/skills/data-analysis/scripts/analyze.py","args":["compare","a.csv","b.csv","--key","id","--value","amount","--output","differences.csv"],"inputs":["a.csv","b.csv"],"outputs":["differences.csv"]}
```

没有沙盒时不装配执行工具。没有授权脚本的角色不能通过提供路径获得执行权。新装配契约与旧原型检查点不兼容。已固定版本的运行恢复时仍要核对当前宿主策略。

单机、单服务进程下，P1 的操作 ID 已含运行、分支、模型派发和工具调用。图的每次工具调用将此标识传入执行层，模型不能指定。复用现有 SQLite 记录输入版本、目标旧版本和执行回执，暂存已验证的输出字节，避免额外的宿主路径协议。单次调用有文件数量与总字节上限。输出经 Workspace.write 原子替换，Worker 使用 TaskSpace.write 登记产物。检查执行权、比较版本和实际替换之间没有异步让出点。外部进程直接修改工作目录不属于服务内写入协议。

- 已派发且无可信结果的作业进入 P1 待核对。只有宿主明确判定未执行才允许重发。
- 有可信回执时只对账输出。目标等于期望值就补记，等于原值才允许发布，其他情况保留实际交付清单并请求核对。逐件发布不保证多文件同时可见。
- 已完成回执可重放。P1 终态释放暂存字节，保留版本和发布清单。图检查点、租约、P2 的任务状态分别由原持有者管理。
