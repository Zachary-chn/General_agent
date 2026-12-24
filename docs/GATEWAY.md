# LiteLLM 模型接入

## 实现依据和边界

按 [P1](plan/P1_DESIGN.md) 和 [原型收尾第 3 节](plan/PROTOTYPE_COMPLETION.md) 的约定，应用通过 langchain-openai 1.8.9、OpenAI 3.68.0 与 HTTPX 0.29.0 调用 OpenAI 兼容的 `/v1/chat/completions`。保持客户端零重试。代理独立运行，负责部署选择、冷却、有界重试与回退。P4 提取与嵌入继续使用 Mem0 的独立配置。

[固定参考](SOURCE_MAP.md) 的 [Router](https://github.com/BerriAI/litellm/blob/54a35000e666f70f64a7d9167afd6189ebbe079e/litellm/router.py#L280) 用于定位入口。实际行为依据本机开源 Proxy 1.113.4 安装包。从 `proxy/proxy_server.py::chat_completion` 经 `proxy/common_request_processing.py`、`proxy/route_llm_request.py::route_request` 到 `Router.acompletion`，核心由 `router_core.py::make_core` 创建。应用不依赖代理私有实现。模型组和回退组的能力来自宿主的可信声明，各部署取保守交集，P1 固定实际使用的契约，P3 分别保护图调用和摘要窗口。

`common_request_processing.py::resolve_litellm_call_id` 接受客户端传来的随机请求 ID。该文件的 `get_custom_headers` 和 `litellm_core_utils/add_retry_fallback_headers.py` 提供可选的部署、重试和回退信息。响应正文的 model 可能已被代理还原成逻辑别名，不能证明实际部署。只采集许可字段，避免完整响应头、故障详情或密钥进入检查点。一次客户端请求只占一条预算记录，缺少的用量和代理明细保持未知。

## 宿主如何选模型

[open_models](../harness/gateway.py) 在 `open_service` 生命周期内创建客户端，服务退出并排空运行后关闭它自己创建的 HTTPX 连接池。选择顺序如下。

1. 显式传给 `open_service(model=...)` 的模型由调用方管理。注入对象时跳过网关环境配置，可继续配合手工创建的 Registry 使用。
2. 宿主设置 `GATEWAY_CONFIG` 时，读取指向的可信 JSON 文件。参考 [模型配置](../gateway/models.example.json)，可将变量设为该文件的绝对路径。地址取 `GATEWAY`，默认 `http://127.0.0.1:4000/v1`，代理访问令牌取 `GATEWAY_KEY`。代理自己的供应商凭证只在代理侧配置。不要将 JSON 放在模型能写的任务工作区。
3. 未指定配置文件时沿用单别名 `MODEL` 和 `CONTEXT_TOKENS`。缺省 `MODEL=offline`，无需代理或密钥。旧窗口仍解释为独立输入限制，默认 32000。

模型配置的 `lead` 和可选 `summary` 引用 `groups`。摘要缺省沿用当前图的模型，Worker 也遵循该规则。Worker 由现有 `DATA/roles.json` 的 `model` 字段绑定，可参照 [角色示例](../gateway/roles.example.json) 将 research 指向 reserve。省略该字段或填 `default` 就沿用 Lead。该示例是一整份角色清单，已有自定义角色时只需编辑对应字段。显式未知别名、回退环、格式不兼容或不支持工具的 Lead 在装配阶段报错。Worker 有工具时同样要求所选组支持工具。

每组 `deployments` 与 `fallbacks` 应和 [代理配置](../gateway/config.yaml) 同步维护。宿主不请求代理管理接口，也无法自动核实远端模型真实能力。示例中的数值是人为设置的应用上限。声明的协议必须为 `chat/completions`。共享窗口、独立输入限制和输出上限分别取当前组与各级回退组中的最小值，工具调用要求所有可达部署均支持。示例里 Lead 最终共享窗口为 32000，独立输入上限为 30000，输出上限为 2048。P3 还会计入安全余量和运行策略。历史压缩的触发阈值按图模型决定，生成摘要时另按摘要模型核算格式化请求与输出。

## 恢复和排查

装配清单的 `gateway` 字段记录图模型、摘要模型的别名和能力。窗口、绑定或实际可用能力改变会导致已有分支恢复时出现 `configuration_changed`。同契约内切换部署不修改清单。旧版清单没有这一字段，恢复旧分支时也会检测到指纹变化。原有 `model_calls` 表启动时增加可空的 `alias` 和 `detail`，历史行不回填猜测值。重启时未结算的预留继续标成 `unknown`。

使用 `service.usage(rid)` 看根运行总量，使用 `service.model_calls(rid)` 看单次记录。每条记录可按 `request_id` 对应代理的 `x-litellm-call-id`，本地保留原运行、分支、尝试号、用途、预算估计、用量、耗时和请求失败类别。代理只接收随机请求 ID 作为额外关联信息。部署模型从 `x-litellm-model-name` 读取，部署 ID 从 `x-litellm-model-id` 读取。重试和回退次数只反映返回头，无法由此推算所有供应商尝试与账单。严格预算下未知用量继续阻止后续调用。

客户端不重试。代理的 `retry_policy` 对鉴权错误、无效请求等配置零重试，对限流、超时和临时服务错误允许一次重试。跨组回退另由代理控制。P3 已有的一次超窗压缩恢复会产生新请求 ID 和新预留。

## 复核路径

- `python -m pytest tests/test_gateway_contract.py tests/test_protocol.py` 使用应用环境和假 HTTP 响应，覆盖图与 Worker 的请求关联、独立摘要窗口、错误与工具配对。
- 在仓库根目录用装有 `litellm[proxy]==1.113.4` 的独立 Python 执行 `tests/gateway_smoke.py`。脚本先直接调用 Router，再启动本机临时 Proxy 和假部署验证鉴权、503、429、工具回执和客户端结算。应用解释器默认取项目的 `.venv`，可用 `HARNESS_PYTHON` 指定其他绝对路径。

本页记录接口和检查方法，运行结果见[验证记录](VERIFICATION.md)。真实供应商能力、真实计费、并发负载均衡和模型效果仍待验证。
