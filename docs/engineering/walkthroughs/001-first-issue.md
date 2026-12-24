# 实践日志 001 · 从公开仓库到首个 Issue

## 基线准备

|操作|看到的结果|工程含义|
|---|---|---|
|核对 Git 与 GitHub 授权|本地 master 尚无提交，远端没有同名仓库|初始分支改成 main，创建[公开仓库](https://github.com/Zachary-chn/General_agent)并启用原生 Issues|
|检查提交范围|本地 evals 的两份 JSON 含运行轨迹|保留生成脚本，将报告、.refs、环境和数据目录排除|
|安装钩子并运行 pre-commit run --all-files|空值跨行匹配和本地网关测试凭证被误报，Ruff 报告正则别名|限制匹配范围，核对固定的假凭证，修正后检查通过|

在独立目录用 `git checkout-index` 导出暂存文件，沿用本机项目虚拟环境。146 项测试通过，两个离线对照符合预期。web 全新 npm ci 后构建成功。新增工作流通过 actionlint，最终提交前再由钩子检查暂存文件。

## 首次需求记录

从[需求入口](https://github.com/Zachary-chn/General_agent/issues/new/choose)提交后，以 GitHub 分配的实际编号为准。后续在此记录处理经过，保留公开链接与关键命令。未发生的操作不计入已完成记录。
