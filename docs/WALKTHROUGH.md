# 源码学习与面试自测

从一个可复现的问题出发，每次只展开下列一条调用链。对照 [源码地图](SOURCE_MAP.md) 看上游原始约束，再用测试证明这里的选择。

1. **写文件后模型超时，恢复会重复写吗？** 从 api.start 到 Service.submit、Store.begin、Runtime.execute、graph.aget_state。运行 test_checkpoint_retry，失败后人为换掉文件内容，再恢复。已落 checkpoint 的写入不会重做。如果外部服务已受理请求但图还未提交，仍有重复风险。为有副作用的外部工具传业务幂等键。
2. **为什么限制并发还要限制等候数？** 在 /parallel 输出里按 call、child 和 branch 关联事件。ToolNode 发起并行调用，Scheduler 控制准入和超时，子图拿不到父消息，文件夹却由同一线程共享。多写者同名文件采用原子替换，最后一个写入生效。看 test_capacity 的拒绝、超时与归还。
3. **过长内容分几层处理？** Trace 在工具回包阶段卸载大文本。Deep Agents 根据模型窗口压缩对话历史。read_file 既能读工作文件，也能分段取回本分支的历史。比较 test_offload、test_context_summary 与 test_openai_protocol_injection_and_accounting。后者还检查首轮只展示技能索引。
4. **记忆落库失败会怎样？** 业务成功和 pending 行同事务提交，worker 在防抖后读批次、按键合并、摘要哈希去重、提交事实和删除对应待处理行。未提交的批次下次可重试。检索采用归一化稀疏词和二元组向量点积，单用户小规模下线性扫描便于解释。对同义表达和跨语言召回较弱。忘记只移除 facts，原始会话和 checkpoint 仍存在。
5. **为什么不把容器直接归还给下一次调用？** 脚本可能留下进程和文件。池只缓存尚未承载输入的实例，每份租约独占一个，先探活，用后销毁。容器内 timeout 和宿主等待上限处理不同故障。SDK 调用在线程中执行，协程取消不会自动停止线程，因此清理可能延迟。测试同时覆盖替身故障与真实容器。
6. **怎样判断一次运行真的成功？** succeeded 只表示图正常结束。模型可能回答错误，也可能在工具报错后自然结束。对照 evals/run.py 的 grade、轨迹和隐藏状态，再用关闭记忆的 update 回归说明原因。
