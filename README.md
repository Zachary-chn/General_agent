# Relay · 通用 Agent Harness

> **单机核心 P1–P6** ｜ [运行时](docs/RUNTIME.md) · [委派与调度](docs/MULTI_AGENT.md) · [上下文工程](docs/CONTEXT.md) · [Mem0 记忆与配置](docs/MEMORY.md) · [工具、技能与沙盒](docs/CAPABILITIES.md) · [整体设计](docs/plan/README.md)

单机、单用户的任务执行工作台。Next.js 管理会话、文件和轨迹，FastAPI 驱动 LangChain / LangGraph 主图与子图。服务可使用 LiteLLM 代理连接支持工具调用的模型。默认启用确定性离线命令，便于没有密钥时验证工具、调度和恢复。

建议按 [项目规划](docs/plan/README.md) → [源码地图](docs/SOURCE_MAP.md) → [联合设计](docs/plan/CORE_DESIGN.md) → [评测设计](docs/EVALUATION.md) 阅读。另见 [贡献指南](CONTRIBUTING.md)、[开发与交付](docs/engineering/DEVELOPMENT.md) 和 [验证记录](docs/VERIFICATION.md)。[原型架构](docs/ARCHITECTURE.md) 与 [源码学习与面试自测](docs/WALKTHROUGH.md) 供追溯。

从[跨模块集成用例](tests/test_harness_integration.py)可以沿一条任务跟读主图、子图、执行回执和文件交付。默认本地工具包含模式查找、文本检索和唯一替换，详见[工具说明](docs/TOOLS.md)。Shell 只在支持 sh 的[一次性沙盒](docs/SANDBOX.md)内开放。按用途选择模型时，通过 `GATEWAY_CONFIG` 指定[网关配置](docs/GATEWAY.md)。该配置优先于 `MODEL`，离线试用请留空。

## 快速试用

在 [本机工作台](http://127.0.0.1:3000) 选择「并行任务示例」，点击一轮回复旁的 Relay 查看轨迹。也可以在新会话分两轮发送以下命令。

```text
/write notes.txt Hello Relay
/parallel /list | /read notes.txt
```

第二轮运行两个隔离子图，返回文件清单与正文，文件可从右栏下载。试试单独发送 `记住：语言=中文`，等约一秒后在新会话发送 `/recall 语言`，再用 `忘记：语言` 撤回。其余命令有 `/copy 源 目标`、`/read /skills/table-check/SKILL.md`。离线命令的文件名不能带空格。任意自然语言规划需要真实模型。

### Windows 本地启动

需要 Python 3.12、Node 22。首次在项目根目录安装依赖，已有 .venv 和 web/node_modules 时可跳过。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
npm.cmd --prefix web ci
```

分两个终端运行。只使用一个 API worker，一个数据目录只由一个实例持有。

```powershell
.\.venv\Scripts\python.exe -m uvicorn harness.api:app --host 127.0.0.1 --port 8000
```

```powershell
npm.cmd --prefix web run dev -- --hostname 127.0.0.1
```

[OpenAPI](http://127.0.0.1:8000/docs) 提供接口试用。[运行计数](http://127.0.0.1:8000/metrics) 显示当前模型、任务状态计数和子任务数量。SSE 按事件发送，未实现逐字输出。data/runs.sqlite 存业务状态、记忆和事件，graph.sqlite 存检查点，files/ 与 history/ 按线程分隔。DATA 可改根目录。原始对话、工具输出和本地文件未加密，不要上传凭据。服务没有登录功能，仅供受信本机使用。

### Docker Compose 与真实模型

先停止占用 3000 和 8000 的本地服务，再执行 `docker compose up --build`。默认不挂 Docker socket，也不需要模型密钥。

需要代理时，将 .env.example 复制成 .env，设 MODEL=lead，GATEWAY_KEY 使用独立的 sk- 开头随机密钥，填入 OPENAI_API_KEY 和 SECONDARY_KEY。按自己能调用的模型调整 [路由配置](gateway/config.yaml)，只有一个部署时应删除第二项，核对备用模型的访问权限与费用。执行 `docker compose --profile live up --build`。真实调用会把输入和选用的工作内容发给配置的供应商。

宿主 Python 进程可通过 `--env-file .env` 启动 Uvicorn，默认 GATEWAY 为 http://127.0.0.1:4000/v1。单独启动代理可执行 `docker compose --profile live up --build gateway`。代理负责负载分配、RPM/TPM、冷却和重试回退，客户端关闭额外重试。CONTEXT_TOKENS 为提供给摘要组件的输入窗口，默认 32000，需按模型调整。

### 能力扩展

- [Skills](docs/SKILLS.md) 随项目提供五个包。每次新运行读取受信目录，按角色与可用依赖筛选。Worker 与恢复任务使用同一版本。目录可通过 `/read /skills/index` 查看，正文和参考资料按需读取。额外来源和脚本入口由宿主在 data/skills.json 登记。
- [MCP](docs/MCP.md) 使用 data/mcp.json 连接配置及可选的 data/mcp_policy.json 授权策略。默认仅 Lead 可用。stdio 命令以服务账号在宿主执行，不能由模型或上传文件设置。
- [沙盒](docs/SANDBOX.md) 需要本机 Linux Docker 和已预置的 python:3.12-slim 或指定的 SANDBOX_IMAGE。设置 SANDBOX=docker 启用，每套实例独占一个 POOL_ID。仅在受信机器上给 API 访问 Docker daemon 的权限。上传 sample.csv 后可输入 `/skill /skills/table-check/scripts/check.py sample.csv`。脚本默认看不到工作区文件，按输入输出清单传递，见[工具用法与恢复协议](docs/CAPABILITIES.md)。
- 长期记忆采用显式键值声明、覆盖与删除，稀疏向量在本地计算。短期上下文仍可能包含已撤回内容。摘要依赖模型能力，离线仅验证压缩触发和历史落盘。

## 回归

在已激活的项目环境中执行。最后一个命令需要运行中的离线工作台，且会新增示例会话。

```powershell
python -m pytest -q
python -m evals.run
python -m ruff check harness tests evals skills
npm.cmd --prefix web run build
python tests/web_smoke.py
```

真实模型评测需在当前 shell 设好 MODEL、GATEWAY_KEY 和 GATEWAY，执行 `python -m evals.run --live`。该命令不自动加载 .env。请先确认供应商、数据出境范围和预算。
