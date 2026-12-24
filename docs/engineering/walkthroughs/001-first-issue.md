# 实践日志 001 · 从公开仓库到首个 Issue

## 基线准备

|操作|看到的结果|工程含义|
|---|---|---|
|核对 Git 与 GitHub 授权|本地 master 尚无提交，远端没有同名仓库|初始分支改成 main，创建[公开仓库](https://github.com/Zachary-chn/General_agent)并启用原生 Issues|
|检查提交范围|本地 evals 的两份 JSON 含运行轨迹|保留生成脚本，将报告、.refs、环境和数据目录排除|
|安装钩子并运行 pre-commit run --all-files|空值跨行匹配和本地网关测试凭证被误报，Ruff 报告正则别名|限制匹配范围，核对固定的假凭证，修正后检查通过|

在独立目录用 `git checkout-index` 导出暂存文件，沿用本机项目虚拟环境。146 项测试通过，两个离线对照符合预期。web 全新 npm ci 后构建成功。新增工作流通过 actionlint，最终提交前再由钩子检查暂存文件。

## 首次需求记录

用户通过 Feature 表单提交了 [Issue #2](https://github.com/Zachary-chn/General_agent/issues/2)。这次从 v0.1.0（394b0ba）开始，目标是让 Agent 搜索日志和文档时一次拿到命中位置及其附近内容。

|步骤|实际操作与证据|
|---|---|
|领取|用 `gh issue list --json number,title,body,author,url` 读取 8 条验收条件。先核对正文匹配、上下文与原格式的兼容要求。|
|分支|在干净的 main 执行 `git pull --ff-only origin main`，随后 `git switch -c feat/2-grep-context`。|
|设计与开发|对照 Deep Agents 的片段截取策略，先记录[参数与边界](../../TOOLS.md)，再修改 grep_lines 和工具入口。每个文件单独维护前文队列。原命中上限继续有效。|
|本地验证|Ruff 检查通过。执行 `python -m pytest -q tests/test_default_tools.py tests/test_harness_integration.py tests/test_protocol.py`，9 项通过。包含大小写、字面量、重叠、行数上限、原接口以及真实图中的报告修订。|

## 沿提交继续追踪

1. 使用 `git add` 只暂存相关文件，核对 `git diff --cached`。本地 `git commit` 会触发公开文件检查、Ruff 和格式检查。提交后 `git push -u origin HEAD`。
2. 用 `gh pr create` 向 main 提交 PR，正文写 `Closes #2`。从 [Issue 时间线](https://github.com/Zachary-chn/General_agent/issues/2) 进入关联 PR，查看 Files changed 与 Checks。提交检查在本机运行，GitHub 的独立检查从仓库重新安装依赖。
3. 用 `gh pr checks --required` 查看 Harness gate。只有通过后才允许 squash 合并。主分支会产生新的提交号并重新触发 [CI](https://github.com/Zachary-chn/General_agent/actions/workflows/ci.yml)。
4. 主分支通过后，以 `gh workflow run release.yml --ref main -f version=v0.2.0` 请求发布。使用 [Release](https://github.com/Zachary-chn/General_agent/releases/tag/v0.2.0) 上的 COMMIT、SHA256SUMS 和源码 ZIP 核对交付物，具体步骤见[工程规范](../DEVELOPMENT.md)。
