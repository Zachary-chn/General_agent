# 版本变更

## v0.2.0

- [#2](https://github.com/Zachary-chn/General_agent/issues/2) 文件工具 grep 支持忽略正文大小写、每侧最多三行上下文和重叠去重。默认返回字段保持不变。升级前建议结束旧任务，工具 schema 变化可能阻止旧检查点恢复。

## v0.1.0

- P1–P6 单机原型覆盖运行时、委派、上下文、记忆、MCP、Skills 和一次性沙盒。
- 接入 GitHub Issues、PR 检查和手动触发的源码发布流程。
- 真实 Docker 环境、远端 MCP 鉴权和模型效果尚未验证。
