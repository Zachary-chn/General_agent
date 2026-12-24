# P6 · 单机沙盒设计

2026-12-17 · 设计稿 ｜ [P5 调用方](P5_DESIGN.md) · [运行时](../RUNTIME.md) · [调度](../MULTI_AGENT.md) · [原型](../../harness/sandbox.py)

## 目标与取舍

一个 Worker 对两份指定 CSV 执行统计，写出异常明细并交给主图。即使执行期间用户取消、Docker 调用暂未返回、另一个 Worker 在排队，也应能判断文件是否交付、实例由谁持有以及什么时候能再次分配容量。

|主链路参考|采纳与调整|
|---|---|
|主参考 [DeerFlow 实例获取](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/community/aio_sandbox/aio_sandbox_provider.py#L2544)、[探活](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/community/aio_sandbox/aio_sandbox_provider.py#L2231) 和 [按引用释放](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/community/aio_sandbox/aio_sandbox_provider.py#L3074)|沿用实例引用、健康检查、身份复核与状态不明时的隔离处理。仅用逻辑沙盒名无法区分重建前后的实例。|
|[DeerFlow 预热池](https://github.com/bytedance/deer-flow/blob/3b088970520e63d07aaa45c2ade45b473343eb4c/backend/packages/harness/deerflow/community/warm_pool_lifecycle.py) 与 [DeerFlow Power](https://github.com/luoxianzi/deer-flow-power/blob/8730ad80cdb6c811cbb9a055fdf72168f86d3ecc/backend/packages/harness/deerflow/community/aio_sandbox/aio_sandbox_provider.py#L259)|借用空闲淘汰、预热补位、启动对账。Power 的 release 将用过的容器留给同一线程。这里保留单次租约，只预热空实例。跨调用需要的状态走已发布文件，便于 P2 分支隔离和 P1 恢复。|
|现有 DockerProvider 与 Pool，docker 7.2.0|沿用本地 SDK、空实例队列、后台维护与同步调用移出事件循环。无需 AIO HTTP 桥、集群调度或用户工作区挂载。|

## 从调用到交付

```mermaid
flowchart LR
 A[P1 确认执行权和操作 ID] --> B[核对脚本和文件清单]
 B --> C[申请 P6 容量]
 C --> D[空实例探活和绑定]
 D --> E[传入快照并执行]
 E --> F[停止写入并校验导出]
 F --> G[登记输出并交回执]
 D --> H[回收]
 E --> H
 F --> H
 H --> I{确认销毁和线程退出}
 I -->|是| J[释放容量并补位]
 I -->|否| K[隔离和对账]
```

**工具契约。** 保留 run_python(code) 与 run_skill(path, args) 入口，扩充 inputs 和 outputs 两个单层文件名列表。新调用默认空清单，已有 table-check 按登记的 CSV 参数映射输入。同步更新工具说明和离线命令，明确兼容变化。参数不能指定宿主目录、Docker 参数或任意镜像。工具由主图与 Worker 的实际权限分别装配。脚本通过 P5 确认入口和包摘要。运行前检查所需镜像能力，依赖缺失明确返回原因。

**身份与状态。** 一次执行记录原始 run、分支、attempt、P1 操作 ID、镜像标识、脚本摘要、输入版本、允许导出项、超时。租约另有唯一 ID、池持有者、代次和实际容器 ID。操作 ID 跨恢复不变。租约随每次实际执行更新。P1 持有操作状态，P6 在运行库记录租约、导出清单和销毁进度，P2 只持有任务状态及正式产物。

**输入。** 现有 [file_tools](../../harness/runtime.py) 会遍历整个工作区。改为只解析清单，检查归属、名称、大小和内容摘要。排队前固定版本，执行使用同一份字节。Worker 只能选取自己获准的输入副本和已有产物。脚本与必要资源在执行区单独建立，禁止覆盖入口。上传通过有限大小的字节流或现有分块方式，不拼接 shell 命令。

**执行。** 保留非特权用户、禁网、只读根文件系统、临时可写区和 CPU、内存、进程、运行时长与输出上限。容器内不提供宿主凭证、Docker socket 或 P3 私有目录。P5 的 stdio MCP 是另行授权的宿主连接，不能因沙盒存在而放松其命令来源。没有可用执行环境时返回不可用，不在主机运行用户脚本。

**输出。** 现有执行器只回传合并的 stdout 与 stderr。设计返回退出状态、截断标记、诊断、已发布文件名和摘要。导出前停止脚本及残留写入进程，无法确认静止就终止导出。只接收声明的普通文件，按单文件和总字节数限额流式读取。拒绝目录、越界路径、软硬链接、设备与同名冲突。先在不可见区域校验整批，再逐件以原子替换发布。发布前复查执行权和目标版本，不能覆盖等待期间用户的新修改。Worker 通过 TaskSpace 的输出登记接口交给 P2。长诊断走 P3。未声明文件随实例销毁。

**恢复。** 单个文件替换与数据库提交之间可能发生中断。发布前记录目标的原始和预期摘要，恢复逐件核对。已经匹配的补记，仍为原版本且暂存可用的继续发布，其余暂停核对。多个文件可能只完成一部分，回执应列出实际已发布项。无可靠执行结果时不自动重跑脚本。执行失败、输出是否完整、容器是否释放分开报告。

## 租约生命周期

|场景|设计决定|
|---|---|
|启动|替换原型按 relay.pool 标签全量销毁的行为。对同一池获取单机独占权，按池、持有者和容器 ID 匹配本地记录。只清理确认归属且已失去有效持有者的实例。归属不明时保留并报告。|
|创建与分配|创建前登记并预占槽位。创建中、预热、持有中、销毁中、待核对均计入上限。预热与前台共用同一计数。池锁只保护状态迁移，Docker I/O 在锁外。探活失败的实例退出候选，确认回收后再补位。|
|取消与超时|排队取消不占用新实例。创建时取消仍接收迟到的容器 ID 并销毁。执行时取消先撤销发布权，再按实例引用终止、等待 SDK 执行线程退出并确认销毁。P2 取消或服务关闭都走同一收尾逻辑。|
|重复释放与故障|释放操作同时核对租约、代次和容器 ID。旧回调不能操作替代实例。销毁失败进入待核对状态，保持占用槽位。维护器限速对账，确认实例消失且调用已结束后归还容量。|
|关闭|关停新申请，停止补位，取消或等待在途任务，清理空实例。仍未确认的资源留下可恢复记录，最后关闭 Provider。|

## 按设计验收

1. **正常执行**　从 P5 的 table-check 和 data-analysis 触发，核对脚本入口、指定输入、诊断与导出清单。两个 Worker 使用同名文件时只有各自内容可见。
2. **权限与文件**　未授权输入、改变的目标、无权导出项和不可用镜像均有明确结果。检查实际输出目录及 P2 记录是否一致。
3. **资源状态**　用可控 Provider 覆盖创建失败、死实例、执行超时、取消和迟到释放。检查持有者、代次、容量和补位，不以调用者已返回作为释放证据。
4. **本地集成**　Docker 可用时用受控脚本验证输入传递、文件取回、资源约束与清理。没有真实环境时单独记录未验证项。无需部署编排或真实模型。

实现细节及实际环境见 [沙盒](../SANDBOX.md)、[交付与恢复](../CAPABILITIES.md) 和 [验证记录](../VERIFICATION.md)。
