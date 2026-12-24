# 单机架构与契约

一个 Uvicorn worker 持有任务表、调度器和沙箱池。Next.js 通过同源 /api 转发至 FastAPI，浏览器只持有 thread 和 run 标识。POST /threads → POST /threads/{id}/runs → GET /runs/{id}/events。SSE id 为 SQLite 自增序号，断线按 Last-Event-ID 补发，连接断开不终止任务。事件兼作结构化轨迹，child id 区分并发分支。

线程仅允许一个运行。queued → running → succeeded / failed / cancelled / interrupted。请求取消和服务关闭都等待任务退出。启动清理遗留活动状态。仅末次非成功运行可恢复，复用 run id 及确定的 HumanMessage id。先查图状态，有未完成节点时用 None 继续，无对应输入才首次提交。外部副作用仍为至少一次语义，调用非幂等 MCP 前须自行约束。SQLite 业务记录、图 checkpoint 和工作区文件分开保存，不承诺跨介质原子提交。

Lead 通过 create_agent 执行，工具可并行请求 delegate。子图只接收显式指令，共享该线程文件，独立消息和预算，禁止嵌套委托。受信技能目录与用户文件物理分离。文件名为单层，工具结果引用支持分页读回。所有任意代码仅进入无网络 Docker；默认关闭，失败不能降级到主机。

单用户记忆从显式指令提取，按键覆盖，向量查询结果作为数据传入。只在成功后提交。评测器持有预期状态，模型只能看到公开指令和用例文件。一次开发迭代顺序为持久化与工具、调度和恢复、外部适配、界面、对照实验。
