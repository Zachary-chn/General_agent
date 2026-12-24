# Relay 的开发与交付约定

## 决策与依据

采用 [P8 规划](../plan/MODULES.md#p8) 的短分支流程。仓库公开，直接在 GitHub Issues 提出需求。使用 [GitHub Actions](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax) 与 [pre-commit](https://pre-commit.com/)。不要求人工审批，保留自动检查。以一次 Issue 到 Release 的[操作记录](walkthroughs/001-first-issue.md)作为教学入口。

|触发条件|执行内容|决定|
|---|---|---|
|本地提交|只查暂存文件的格式、常见敏感信息、冲突标记、配置语法和体积|先拦截能快速定位的错误|
|PR 到 main、main 推送|全量静态检查、Python 3.12 离线测试、机制对照、Node 22 构建|用一个稳定名称的 required check 汇总，跳过或取消都不算通过|
|手动选择 main 和版本|重跑同一套 CI，打包该提交，验证解包后的应用，再创建 Release|公开源码包、提交号、依赖锁与 SHA-256，保留回退依据|

Python 依赖取 requirements.lock。工具环境单独安装 pre-commit 4.7.0 和 actionlint-py 1.7.12.25。工作流固定官方 Actions 的提交号。保持 PR 只读，不向来自分支的代码注入密钥，不使用 pull_request_target 执行 PR 代码。发布权限只给独立的发布作业。CI 上传统计摘要，完整轨迹留在运行环境中。

本次不部署服务，不要求真模型、Docker、远端 MCP 或负载测试。默认 CI 不应触发付费调用。环境实测与模型评测沿用 [验证记录](../VERIFICATION.md) 和 [P7](../plan/REVIEW.md) 的单独约定。

## 复现 CI

从[贡献指南](../../CONTRIBUTING.md)安装依赖，在项目根目录的干净检出中执行。确保 MODEL 为 offline，留空 GATEWAY_CONFIG、SANDBOX 和 MEM0_CONFIG。线上分别在 Ubuntu 与 Windows 执行后端检查。

```text
pre-commit run --all-files
actionlint
python -m pip check
python -m pytest -q --junitxml=reports/local.xml
python -m evals.run
python -m evals.delegation
python scripts/report.py
npm --prefix web ci
npm --prefix web run build
```

本地 XML 和 evals 下的完整报告不提交。CI 仅上传 reports/summary.json，保存 14 天。对照必须完整，关闭记忆时更新回忆应失败，隔离组不能答对跨任务差值，其他必要断言仍须通过。任何检查失败都应回原分支修复，再次推送。

## 发布与回退

合入 main 后确认该提交的 [CI](../../.github/workflows/ci.yml) 通过。维护者更新 CHANGELOG.md，在 Actions 中手动选择 [Release](../../.github/workflows/release.yml)，选择 main 和未使用的 vX.Y.Z。原型期间新增兼容能力增加次版本号，兼容修复增加补丁号。发布作业在最新 main 上重新验证，解包源码并运行跨模块用例，校验 COMMIT 与 SHA256SUMS，再生成 GitHub Release。不得移动已发布标签。

下载后在制品目录运行 `sha256sum -c SHA256SUMS`。Windows 可用 `Get-FileHash relay-v0.1.0.zip -Algorithm SHA256` 与 SHA256SUMS 核对。按 COMMIT 核对源提交。回退时从 main 建立 fix 分支，对有问题的 squash 提交运行 `git revert <提交号>`，通过 PR 重新验证并发布补丁。需要临时恢复旧版本时先核对存储兼容性，在独立数据目录验证旧制品。
