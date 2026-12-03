# 长期运行稳定性与资源生命周期审计

基线为 `97155a01b7f955d8f8f63145feb5d288583626a9`。代码审计找到会使服务堆积请求、阻塞控制操作或延迟释放资源的路径。现有证据不足以把这些路径与 Windows 整机无响应建立因果关系。

## 可复现问题与修复

| 路径 | 基线行为 | 修复 |
| --- | --- | --- |
| MCP 工作与控制线程池 | 工作线程数固定，但并行工具和不同 ID 的串行队列可以持续接收请求。阻塞一个工作批次后，新增请求仍进入内存。 | 分别限制工作和控制请求为 128 和 32，包含排队与执行中请求。超限立即返回错误。保留每 ID 的 FIFO 和原有排队上限。 |
| 管理器注册表与锁 | 每个使用过的 ID 永久保留一把锁。自动回收后还会保留完整的停止记录。 | ID 锁随持有者和等待者释放，保留最近 128 条停止记录。回归测试覆盖同 ID 生命周期串行及其他 ID 在启动阻塞时的响应。 |
| RPC 连接池 | `close()` 只关闭空闲连接。已借出的 socket 会继续等到响应或调用超时。 | 同时关闭空闲和使用中的 socket，并拒绝在关闭期间完成的新连接。已提交到原生进程的工作可能继续执行。 |
| WTS 低内存回收 | 一次 WTS 探测超过超时以后，其线程仍可运行。后续轮询继续创建线程，持续阻塞时没有上限。 | WTS 查询和注销各允许一个在途调用，控制两类调用独立等待。容量等待计入原有总超时。通用超时助手最多 16 个在途调用。Win32 调用自行返回后才归还名额。 |
| Sandbox 孤儿回收 | 已有 Sandbox 的 runner 缺失时，销毁会返回成功并删除 GC 依赖的元数据。 | 缺失 runner 时报告失败，并保留已有元数据供后续回收。 |

Linux 基线复现中，500 次创建后销毁仍留下 501 把 ID 锁（包括一个持续运行的 ID）。模拟 WTS 调用停滞时，101 次探测分别启动线程，修复后只有 1 次进入模拟 API。工作与控制洪泛测试分别提交超限的 50 个请求，基线全部接受，修复后立即返回容量错误。TCP 测试用 8 个在途连接复现了关闭后继续等待的问题。测试使用假后端和本地 TCP，WTS 测试模拟 API 停滞，低内存测试注入可用内存读数。

## Windows 原生路径

| 路径 | 代码审计与变更 | 仍需观测 |
| --- | --- | --- |
| Child Session 后台 Host、Agent 和退出 | Host 由 Python 按 PID 与创建时间识别，正常退出先停止 Host，再调用 WTS 注销，待注销状态占用 Child Session 槽。修复启动异常路径的进程和线程句柄释放。旧版计划任务启动的命令移除了可互相阻塞的 stdout/stderr 同步读取，使超时能覆盖等待进程退出。 | 强制结束 MCP、启动期间中断、WTS 或安全软件停滞。热脱离会按设计保留 Host 与会话。控制面卡住或状态文件丢失时，不能仅凭 TCP 不通判定清理完毕。 |
| 原生 RPC 线程池与连接轮换 | 三个监听器各有 32 个连接槽。Agent 在轮换时主动关闭旧代 socket，缩短空闲客户端持有槽位的时间。运行中的原生处理器到退出时才归还槽位。 | 同步读取、原生操作、UIA 和 `observe` 内的截图任务共享 .NET ThreadPool 调度资源。高并发下控制 RPC 可能排队。代码审计未证明循环等待或整机死锁。 |
| 截图与 UI Automation | 修复两种 GUI 后端缩放 Bitmap 在绘制异常时的释放，以及 Hidden Desktop 的 HDC 异常释放。Hidden Desktop 请求完成信号改用无需销毁的 Task。UIA 引用表按扫描代更新，截图由资源作用域管理。 | 仍需在交互式 Windows 上区分稳定的 GDI/USER 句柄计数、正常的内存峰值，以及持续单调增长。同步 UIA 提供者和 `PrintWindow` 都能阻塞 GUI 工作线程，客户端超时不会打断这些调用。调用者指定很大的 UIA 深度或元素数仍会放大遍历开销。 |
| 后台应用、JobObject 与孤儿 | Hidden Desktop 的 `launch` 在创建进程时绑定到由 Agent 持有的 kill-on-close JobObject，正常退出及 Agent 进程退出都覆盖已加入 Job 的后代。移除旧的历史 PID 列表。Python 在强制结束 Agent 后等待退出并关闭管道。Sandbox runner 修复 Job 完成通知与释放之间的竞争，并显式处理 Win32 等待失败。 | Child Session 的 GUI 应用跟随 WTS 注销，热脱离时会继续存在。三个 `exec` 路径仍通过“挂起创建、加入 Job、恢复”管理执行树，进程创建与加入 Job 之间存在极窄的强制终止窗口。Sandbox GC 检查元数据与排他锁。 |
| 自动回收与 MCP 退出 | 自动回收检查冷却时间、空闲时长和人工接管状态。MCP 正常 EOF 时先排空已接收工作，再关闭管理器。 | 控制探测超时可能保护会话而延迟回收。队列有界仍不能缩短已运行的长任务。进程被强杀时 Python 的 `finally` 无法执行。 |

## 验证方法

跨平台回归测试覆盖请求洪泛、同 ID 串行与跨 ID 并发、停止记录和锁回收、TCP 在途连接关闭、WTS 探测停滞和 Sandbox 元数据保留。

```text
python -m unittest discover -s tests -p "test_ci_lifecycle_stress.py" -v
```

现有 Windows CI 在编译后的 `AgySessionAgent.exe` 上额外运行 12 轮原生 TCP 监听器轮换，并验证强制结束 Hidden Desktop Agent 时，JobObject 终止测试进程及其后代。轮换测试直接启动 Agent，无需创建 RDP Child Session。交互式 Child Session、真实内存压力及 Windows 整机响应由独立的主机测试观测。

在已完成项目配置的专用交互式 Windows 主机运行：

```powershell
.\native\build.ps1
python tests/stress_windows_lifecycle.py child --cycles 8 --iterations 2000 --warm-reconnects 30 --out child-lifecycle.jsonl
python tests/stress_windows_lifecycle.py hidden --cycles 8 --iterations 2000 --out hidden-lifecycle.jsonl
python tests/stress_windows_lifecycle.py sandbox --cycles 8 --iterations 200 --out sandbox-lifecycle.jsonl
```

Child Session 测试交替检查正常管理器退出和注入低可用内存读数后的自动注销。它会拒绝占用已有测试账户会话的主机。Hidden Desktop 测试交替正常停止和强制结束测试 Agent，并按原始身份检查测试进程树退出。Sandbox 测试重复验证超时后的活动 Job 进程数归零、Profile 和目录清理。报告按周期提供句柄、线程、GDI/USER 对象、工作集、私有内存、系统可用内存以及截图/UIA 延迟。跨账户指标无法读取时应记录为缺失。外部 Windows 响应和真实内存压力需要在同一时段另行采集。

Linux 可以运行 Python 回归。交互式 Windows soak 只接受原生 Windows Python。
