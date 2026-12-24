# P6 单机执行与租约

2026-12-17 · 实现前决策。参见 [P6 设计](plan/P6_DESIGN.md)、[版本表](SOURCE_MAP.md) 和 [工具契约](plan/P5_DESIGN.md)。

## 路径与取舍

- DeerFlow 3b088970（MIT）社区 aio_sandbox_provider.py 的 acquire_instance_async → _acquire_internal_async → 空池回收或受锁创建 → _check_reusable_instance → _drop_unhealthy_sandbox → release_instance。沿用实例身份复核、状态不明时隔离、旧回调失效和最早空闲实例优先回收。固定缓存里没有独立的 warm_pool_lifecycle.py。空闲淘汰依据同版 _evict_oldest_warm 和下述 Power 的实现。
- DeerFlow Power 8730ad80（MIT）同路径的 _reconcile_orphans → acquire → _acquire_internal → _create_sandbox → release、_idle_checker_loop、_evict_oldest_warm。参考启动对账、加锁成功才释放的测试和锁外 I/O。上游可再次分配同一会话的容器，且活动容器可超出软上限。这里所有准备、执行、等待销毁的实例共用硬上限，只有空白容器能进入预热池，每次执行后销毁。
- 直接使用 docker-py 7.2.0 的 Linux 容器和 exec 协议，portalocker 4.5.0 实施本机互斥，SQLite 记录状态。SDK 调用在线程中执行，状态迁移由同一事件循环串行处理。保留分块传入和数组参数，禁止宿主挂载、宿主执行回退和容器跨调用共享。上游源码仅用于研究。

## 单次 Shell 的设计决定

使用场景是一次调用中对指定清单排序、筛选并重定向，下一次只带入明确选择的产物。沿[收尾规划的固定源码](plan/PROTOTYPE_COMPLETION.md#1--sandbox-增加单次-shell)核对了三个 MIT 快照。DeerFlow 3b088970 从 _select_tool_configs 到 bash_tool 和 execute_command_in_scope，按环境筛选工具、隔离分支并在清理后归还容量。Deep Agents b932f779 的 _create_execute_tool 在调用 aexecute 前再查执行能力，保留退出码和截断标识。DeerFlow Power 8730ad80 的 bash_tool 和 execute_command 分离工具与执行器。这里每个操作独占一次性容器，无需持久会话、重连重发或宿主回退。

P1 只对获准且镜像支持 sh 的角色装配 `run_shell(command, inputs=None, outputs=None)`。P6 在调用时复查能力，传入和导出文件分别需要 read_file 和 write_file。命令按 UTF-8 脚本分块传入，禁止空命令和 NUL。固定调用容器内 `/bin/sh /tmp/.job.sh`，标准输入关闭，允许单次脚本内使用管道、重定向、变量和 cd。不能假设 Bash、pipefail 或额外命令存在。文件名和运行配置均不拼接到命令里。工具许可只控制入口，获得任意 Python 执行权的角色也能启动容器内的程序。

Pool.run 和 Provider.execute 增加仅由宿主指定的 interpreter，取值 python（默认）或 sh。技能的镜像依赖与解释器分别确定，技能代码始终交给 Python。sandbox_jobs.manifest 在原镜像 ID 和脚本摘要旁记录 interpreter，旧清单对应 Python，无需迁移。未知结果保留无回执记录，交 P1 核对。非零退出不导出文件，已暂存结果恢复时只继续发布。三种入口沿用同一队列、租约、限额和回收流程。

## 边界

工具层校验执行权、固定字节版本、持有操作回执并负责发布。Pool.run 接收文件字节、入口脚本、参数、输出名、镜像要求和操作 ID。一次真实执行绑定独立租约。JobResult 分开报告退出码、受限诊断与截断、整批校验后的字节、导出错误和回收状态。这里不写用户工作区。租约记录只存标识和摘要。恢复时只对账容器，不能据此重跑作业或推断文件已发布。

## 实现交接

工具层的 sandbox_jobs、sandbox_exports 通过操作 ID 与 runs.sqlite 中的 sandbox_leases 关联。后者每次预占写一行，代次由自增主键分配。状态沿 creating → starting → idle → checking → running → destroying → released 迁移，冷启动可跳过空闲状态。执行前总是探活。销毁失败进入 quarantined，维护器定期复查，确认删除且 SDK 工作线程结束后才归还容量。创建结果不明且没有容器 ID 时进入 unknown，保留槽位直到重启盘点。关闭前不再接收新请求，撤销排队和执行中的任务，等创建与回收完成后关闭 Provider 并解锁。

同一 POOL_ID 依赖共享的本机临时目录锁和同一运行库。独立主机或不同容器环境要分配不同的池名。启动清理要求库中容器 ID、池、持有者、租约 ID 和代次与 Docker 当前记录一致。旧标签、未知容器和失去 ID 的实例保留并记录警告，占用本次启动的容量，需由管理员确认归属后处理。Service 传入运行库文件，未指定 db 的测试 Pool 使用内存库。

DockerProvider 固定已拉取的 Linux 镜像 ID，拒绝镜像声明的卷。启动时探测 Python、duckdb 和 openpyxl，并以固定脚本实际试运行 /bin/sh。后者缺失、超时或失败只会关闭 sh 能力。容器无宿主挂载、禁网、只读根目录、非特权用户、丢弃全部 capabilities。默认 0.5 CPU、192 MiB 内存、32 个进程、32 MiB 的 /tmp。工作目录是 /tmp，保留 .job.py 和 .job.sh 两个入口。工具每次合计最多声明 32 个单层文件，每个最多 2 MB，输入和输出各最多 8 MB。文件名忽略大小写不得重名。技能参数按 argv 传递。标准输出和错误输出共享 64 KiB 捕获预算，超出设置 truncated。默认排队 20 秒，作业含传输限时 16 秒，容器内脚本还有 12 秒上限。取消和超时后的回收等待不计入作业限时。

脚本在独立进程组运行。终止同组进程后，新进程检查 PID 命名空间，仍有其他进程时拒绝导出。只按声明顺序传回有长度前缀的普通文件，拒绝链接、目录、设备、缺失文件和不完整帧。未声明文件随容器销毁。运行入口为 [sandbox.py](../harness/sandbox.py) 与 [sandbox_docker.py](../harness/sandbox_docker.py)，离线回归见 [test_sandbox.py](../tests/test_sandbox.py)。

真实环境核验需要已运行的 Linux Docker 和本地镜像，默认使用 python:3.12-slim。在项目根目录将 PYTHONPATH 设为当前目录后执行 `python tests/docker_smoke.py`。该脚本单独启用，检查 CSV、二进制输出、进程清理、限制和特殊文件拒绝。Shell 部分用 sort 和 uniq 验证管道及重定向，检查非零退出不导出、跨次无残留和正在运行时取消后容器回收。真实 Docker 与受控执行器分开记录，结果见[验证记录](VERIFICATION.md)。
