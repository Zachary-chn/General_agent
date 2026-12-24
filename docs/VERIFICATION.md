# 本机验证

## 2026-12-24 单机原型基础集成

Windows 项目虚拟环境，`MODEL=offline`，未设置 `GATEWAY_CONFIG`、`SANDBOX` 或 `MEM0_CONFIG`。最终 `python -m pytest -q` 全量 **146 项通过**。Ruff 静态检查和格式检查、pip check、五个默认技能的 quick_validate 及 web 的 npm run build 通过。此次检查覆盖[原型收尾设计](plan/PROTOTYPE_COMPLETION.md)中的主流程和常见中断。

|范围|可复核的结果|
|---|---|
|[主图到子图](../tests/test_harness_integration.py)|真实 LangGraph、工作区、SQLite 和检查点，模型与沙盒受控。Lead 按需读技能并定位段落，Worker 只接收指定的两份 CSV，通过 Shell 接口交付差异表，分页读取长回执。Lead 经 read_output 读取独立产物并定点修订报告，外部口径保留未核实。另测命令退出状态不明时暂停，重启后放弃该操作并恢复图，全程只派发一次。|
|[本地工具](../tests/test_default_tools.py)和[恢复](../tests/test_operations.py)|覆盖文件匹配、按行检索、唯一替换、写入前版本复核、父子文件隔离及写入后回执丢失。不会覆盖用户后续修改。|
|[请求](../tests/test_protocol.py)与[能力](../tests/test_mcp.py)|截取客户端请求，检查无沙盒时的实际工具列表和技能加载范围。Tavily 示例用受控服务验证发现、授权和缺失时的行为。|
|[模型装配](../tests/test_gateway_contract.py)|模拟 HTTP 响应，验证回退组窗口、Lead 和 Worker 请求归属、摘要的独立窗口与用量记录。客户端不重复发送已失败的请求。|
|[独立网关](../tests/gateway_smoke.py)|在独立 LiteLLM 1.113.4 环境执行。直接 Router 与真实本地 Proxy 均连接回环假部署。鉴权拒绝符合预期。503 和 429 分别在两次失败后回退成功，429 场景继续完成工具调用、回执配对和客户端结算。|

首轮集成在 Windows 暴露了私有长结果路径问题。临时根目录、会话和 Worker ID 加完整摘要，文件路径达到 275 个字符，产物已发布但长回执无法保存。[Artifacts](../harness/artifacts.py) 改用 Windows 扩展路径，保留原有虚拟引用、摘要核验和链接检查。保留原场景回归通过。

`python -m evals.run` 与 `python -m evals.delegation` 均完成。关闭记忆的更新回忆失败，开启后成功。隔离组无法计算跨任务差值，显式快照组成功。两组差异符合机制对照预期，未评估模型能力。

**范围限制**　沿用前次本机 Docker 引擎不可用的记录，本次未启动 Docker 或运行[真实容器用例](../tests/docker_smoke.py)。容器内管道与清理、远端 MCP 鉴权及真实供应商能力和计费仍未验证。模型装配契约已更新，旧检查点可能以 `configuration_changed` 停止。CI/CD 尚未启用。

## 2026-12-17 Skills、MCP 与单机沙盒

Windows 项目虚拟环境，离线模型。最后一次 `python -m pytest -q` 全量运行 **129 项通过**。Ruff 静态检查、变更文件格式、pip check 和 web 的 npm run build 通过。两组离线流程 `python -m evals.run` 与 `python -m evals.delegation` 符合已有机制对照，关闭记忆的更新回忆失败，隔离组无法得到跨任务差值。没有推断模型质量。

|设计契约|本次验证方式|
|---|---|
|技能版本、访问与按需加载|[技能用例](../tests/test_skills.py)覆盖重名、授权撤回、新旧包版本、丢失快照、非法链接、分页、依赖映射。以临时样本实际调用仓库的两个受信脚本，核对 CSV 表头、跨行字段、空值、分组核算及差异清单。|
|MCP 连接、权限和结果|[受控 stdio 服务](../tests/test_mcp.py)覆盖分页、角色、连接取消、会话丢失、只读重连、长结构化回执和外部写入确认丢失后的恢复。|
|沙盒资源|[受控 Provider](../tests/test_sandbox.py)验证预占、探活、取消、超时、释放、销毁失败后的容量及对账，另测传输帧与诊断限额。|
|跨模块交付|[主图和 Worker](../tests/test_capabilities.py)通过实际图、SQLite 回执和受控执行器验证脚本与文件清单、角色权限、同名文件隔离、输出缺失、目标版本冲突和发布中断后免重跑。|

首轮发现工具框架推断脚本参数时改名、首次装配前取消后误判缺少快照，已分别通过显式参数模型和按装配记录区分恢复修正。另修正误将有效包与非法样本硬链接的夹具及无执行环境时的目录提示。一次回归中原有子任务取消测试等待启动超时，保留原 5 秒和断言，全量重跑通过。

本机 Docker Desktop 启动报错，Linux Engine API 未就绪，未运行 [Docker 冒烟](../tests/docker_smoke.py)。实际镜像的限制、进程清理、字节传输和销毁仍待实机验证。未验证可选 DuckDB / openpyxl 镜像、真实远端 HTTP MCP 鉴权和真实模型选技或评测效果。未安装镜像，未改部署或启用 CI。

## 2026-12-17 上下文与 Mem0

Windows 项目虚拟环境，离线主模型，Docker 关闭。Ruff、pip check、102 项 pytest 和 web 构建通过。两组离线评测符合既有对照预期，关闭记忆时无法回忆更新值，隔离组缺少跨任务证据。常规评测未配置 Mem0，保留原显式命令基线。

Mem0 专项集成使用真实 AsyncMemory 和临时 Qdrant 存储，提取与嵌入模型使用受控替身。一次分页测试将 4012 字符的 JSON 误当成单页，已按 next_offset 续读并验证拼接结果。详情见[上下文](CONTEXT.md)和[记忆](MEMORY.md)。

## 2026-12-16 单机运行时

本轮使用 Windows 项目虚拟环境，MODEL=offline，未启用 Docker。范围见[运行时交接](RUNTIME.md)。

|检查|结果|
|---|---|
|python -m pytest -q|80 项通过，含真实 LangGraph 中断与跨服务恢复、模拟外部发布回执丢失、后台消费归属和取消竞争|
|python -m ruff check harness tests evals skills|通过|
|python -m evals.run|记忆开启时更新可回忆，关闭时此对照失败。文件、聚合、检索、污染与删除场景符合预期|
|python -m evals.delegation|两组均完成且输入保持不变。仅授权快照组得到正确差值，隔离组缺少上游证据|
|web 目录 npm run build|通过|

离线评测验证运行机制。本轮未验证真实模型能力、网关内部重试和 Docker 环境。

## 2026-12-14 原型验证

|验证项|环境与方法|观察结果|
|---|---|---|
|工程回归|Windows，Python 3.12.5，python -m pytest -q|12 项通过。覆盖并行、取消、容量上限、失败恢复、重启、分页、工具卸载、摘要、记忆、SSE、文件边界、MCP、容器替身和模型协议|
|MCP|tests/test_integrations.py 启动 tests/mcp_fixture.py 的 FastMCP stdio 服务|发现带前缀工具，整数参数 7 往返得到 14|
|协议|tests/test_protocol.py，真实 ChatOpenAI 客户端配 HTTP MockTransport|技能索引可见、参考资源未提前注入，工具调用 ID 回传，文件写入，模拟 usage 相加为 10|
|网关|独立环境安装 litellm[proxy]==1.113.4，python tests/gateway_smoke.py|Router 读取 gateway/config.yaml 的部署和路由设置，覆盖为本地测试 URL 和假密钥。主部署 503、重试 503、备用 200。未实测代理鉴权、真实供应商、限流压力或负载均匀性|
|沙箱|WSL Ubuntu-E，Docker Engine 29.1.3，Docker SDK 7.2.0，独立执行 tests/docker_smoke.py|实际预热和执行两次，CSV 结果为 quantity 列 2 行。第二次得到 65534、上一轮文件不存在、仅 lo。回收逻辑完成。死容器与超时使用替身注入|
|部署|docker compose -f compose.yaml -f compose.sandbox.yaml --profile live config --quiet|退出 0。Windows Docker Desktop 初始化 dockerInference 套接字出错，WSL 引擎缺 Compose 插件，未执行全栈 Compose 构建与启动|
|前端|Node 22.19.0，Next 16.5.1，npm run build，python tests/web_smoke.py|生产构建成功。通过本机 3000 端口访问 HTML、转发请求、创建会话、两次运行、事件回放、历史和下载。浏览器自动化内核初始化失败，未验证交互渲染和视觉布局|
|评测|python -m evals.run|本地离线报告的 6 个主任务均通过。关闭记忆的 3 个对照中，更新失败，污染、删除通过。未调用付费模型|
|静态检查|python -m ruff check harness tests evals skills|通过|

## 复现真实容器测试

在具备 Docker SDK 的 Linux 环境、项目根目录执行。镜像来自 Docker Official Images 的 ECR Public 镜像源，测试使用该源是因为 Docker Hub 请求超时。测试仅需 Docker SDK。完整后端另需 Python 3.12 和依赖锁。

```sh
export SANDBOX_IMAGE=public.ecr.aws/docker/library/python:3.12-slim
docker pull "$SANDBOX_IMAGE"
PYTHONPATH=. python tests/docker_smoke.py
```

本次镜像摘要为 `sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`。Docker 的归档写入在只读根文件系统上返回 400。修复后保留只读挂载，按 64 KiB 分块向容器内非特权 Python 进程提供数据，不经 shell 解释。应用仅接收标准输出，不导出容器任意文件树。

## 使用限制

测试证据限于该机上述环境，源码版本见离线报告。上游测试用于行为设计，未整体执行。仅启动了本机离线前后端。若 Windows Git 提示仓库归属不同，本次为查询使用了单次 `git -c safe.directory=E:/General_agent status --short`，未更改全局信任设置。
