# Antigravity Windows Hybrid Computer Use — M1 交付与实测报告

> **完成时间**：2026-11-29  
> **Git 分支**：`feat/m1-computer-manager`（基线 `main` / `bccd656`）  
> **范围边界**：严格限定于 **M1（`ComputerManager` 多实例注册表/有界会话池与 v2 P0/P1 缺陷清零）**，未涉及 M2（AppContainer / Windows Sandbox）或 M3（Playwright / 自动路由 / JPEG 缩放重构）。

---

## 一、 M1 核心交付清单

### 1. `ComputerManager` 多实例注册表与有界会话池（`src/agy_computer/manager.py`）
- **多实例管理与可扩展架构**：按 `computer_id` 管理异构后端生命周期（默认 `"default"`，支持 `register_backend_type(...)` 干净挂载 M2/M3 后端）。
- **硬互斥约束 `max_active_child_sessions = 1`**：尊重 Windows 11 Build 26300 `discReason=516` 与 16GB 宿主机边界；非法传入 `>1` 直接 `ValueError`（Fail-Fast）；已有活跃或 `warm_detached` Child Session 时申请第二个，默认 `conflict_policy="error"` 在 <1ms 内抛出 `SessionLimitError`，支持显式 `conflict_policy="evict_idle"` / `"evict"`，且同时检测宿主机上未纳管的同名外部 WTS 会话，避免触发底层竞态。
- **自动资源回收与持久化 Profile 复用**：
  - 后台 reaper 线程支持**空闲超时自动 `logoff`**（默认 `idle_timeout_sec=300`）与**宿主机低物理内存压力回收**（通过 `GlobalMemoryStatusEx` 零子进程探测，默认 `low_memory_threshold_mb=1536` MB + `low_memory_idle_sec=15`s，且通过 `inFlight` 计数保护执行中的任务不被误杀）。
  - 复用持久化标准用户与 Profile（不删号重建），注销等待兼容 `360tray.exe` 导致的 10–15s 异步注销延迟，并在 Host 已正常调用 `WTSLogoffSession` 时避免二次重复注销引发 `WUDFHostProblem2` 卸载超时。

### 2. 状态与并发解耦
- **按 `computer_id` 隔离状态与工作区**：废弃全局 `active_session.json`，改为 `C:\ProgramData\AgyComputer\sessions\<computer_id>.json`（同目录临时文件 + `fsync` + `os.replace` 原子替换）与 `C:\ProgramData\AgyComputer\workspace\<computer_id>`；`destroy`（无论 `logoff=True/False`）与 `_start_once` 结束后均彻底清理 `%TEMP%\agy_child_state_*`。
- **原生端竞态与端口 TOCTOU 清零**：
  - `AgyChildSessionHost.cs`：`WriteState` 与 `WriteBootRendezvous` 均改为唯一临时名 + Win32 `MoveFileExW(MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)` 原子替换；`ctrlListener.Start()` 提前至 `WriteState` 之前并支持端口冲突回退 ephemeral port；支持 `updateAgent` 控制指令，配合 `ChildSessionBackend` 消除 `find_free_port` TOCTOU 死锁。
  - `AgySessionAgent.cs`：`RunWatchLoop` 改为先成功绑定并启动新 `TcpListener` 再更新 `activeNonce`、递增 `_generation`、停止旧 listener、在 `SyncLock` 内原子切换 `_token`/`_workspaceDir`/`RefMap`，彻底消除旧线程踩静态字段与 `RefMap` 竞态及 port 冲突永久卡死 nonce 问题。

### 3. Phase 0 查出 P0/P1 安全与稳定性 Bug 清零
- **安全边界**：
  - `ChildSessionBackend.downloadFile` / `uploadFile`：强制解析后路径严格位于当前 `workspace/<computer_id>` 边界内，阻断绝对路径、`..` 穿越、跨 `computer_id` 越权、UNC 网络路径、NTFS ADS (`:stream`)、符号链接（symlink）逃逸，以及向 `%SystemRoot%` / `%LOCALAPPDATA%\AgyComputer` / `sessions` 目录写入。
  - `HiddenDesktopBackend` + `AgyHiddenDesktopAgent.cs`：鉴权 `_token` 改为 `--stdin` 管道 JSON 传递，彻底移出命令行；修复无参启动数组越界进 WER（现明确返回退出码 `2`）；修复无目录 `savePath` 崩 `CreateDirectory`。
  - `ChildSessionBackend` legacy 用户管理路径取消 PowerShell 字符串插值，改用环境变量传参并做用户名正则校验。
- **`DoExec` 修复（`AgySessionAgent.cs` & `AgyHiddenDesktopAgent.cs`）**：
  - 使用 `cmd.exe /d /s /c "<command>"`，修复含空格加引号路径被剥引号截断问题。
  - 双线程并发读取 `StandardOutput.BaseStream` / `StandardError.BaseStream` 原始字节，消除 4KB 管道缓冲区死锁。
  - 绑定 Win32 JobObject，先 `WaitForExit(timeoutMs)`，超时调用 `TerminateJobObject` 精确终止整棵进程树。
  - 按行识别 UTF-8 与中文 Windows OEM 代码页（CP936/GBK），消除中文 stdout/stderr 乱码。
- **通信与锁解耦（`AgySessionAgent.cs`）**：
  - 移除 `ServeListener` 的 `Thread.Sleep(25)` 阻塞轮询（改为阻塞 `AcceptTcpClient` + `ThreadPool` 并发处理连接 + `NoDelay` + 30s `ReceiveTimeout`/`SendTimeout`）。
  - 将 `ping`/`pause`/`resume`/`setCursorOverlay`/`shutdown` 与长耗时 `exec` 移出 `SyncLock`，长任务期间不再阻塞 Host 人工接管或控制指令。
  - `DoScreenshot` 的 `GetDC`/`ReleaseDC` 纳入 `try/finally` 并消除 `savePath + includeBase64` 双重 PNG 编码；`DoInspectUI` 保护 `AutomationElement.FromHandle`；`DoLaunch` 使用 `using` 释放 `Process` 句柄。
- **Host / MCP Server / 脚本修复**：
  - `AgyChildSessionHost.cs`：修复 `GWL_EXSTYLE` 在 `RecreateHandle()` 前读取及 `wasInteractive` 隐藏恢复逻辑，跨线程状态改为 `HostSharedState` `volatile` 字段，断开 RDP 后等待 `sink.Disconnected` 再执行 `WTSLogoffSession`；Python 侧启动超时/强杀 Host 时通过 `wtsapi32.dll` 兜底调用 `WTSLogoffSession` 防止孤儿会话。
  - `mcp_server.py`：保留 `SERVER_VERSION = "0.2.0"` 与全部 23 个既有工具 100% 向后兼容（可选 `computer_id` 默认 `"default"`），新增 `computer_list` 与 `computer_reclaim` 池管理工具；容错处理畸形 JSON（`-32700`）与非对象 JSON（`-32600`），不崩进程；创建失败不残留脏引用。
  - `scripts/cleanup_agent_env.ps1`：`qwinsta` 改为精确用户名列匹配（防前缀误杀），等待会话注销与配置单元卸载后仅清理 `Loaded=$false` 的 `Win32_UserProfile`，同时清理 `%TEMP%\agy_child_state_*`。
  - `scripts/setup_agent_env.ps1`：顺手修复复用已有用户时 `Set-LocalUser` 误用 `-UserMayNotChangePassword` 的参数错误（改为 `-UserMayChangePassword $false`）。

---

## 二、 编译、360 放行与真机实测数据

### 2.1 编译与 360 安全卫士验证
- 执行 `powershell -NoProfile -ExecutionPolicy Bypass -File native\build.ps1`：4 个 native x64 二进制（`AgySessionLauncher.exe`、`AgySessionAgent.exe`、`AgyChildSessionHost.exe`、`AgyHiddenDesktopAgent.exe`）全部 0 警告编译通过，在 360 安全卫士实时防护在线状态下 **4/4 直接放行、0 拦截、0 隔离**。

### 2.2 v2 向后兼容全量 E2E 回归（`tests/test_v2_production_e2e.py`）
- **结果**：**全部通过（exit 0）**，未改动测试脚本本身：
  - 零 SYSTEM 非管理员标准用户 `AgyDesktopAgent`（`isAdmin=False`、`bootMode=auto_watch`、`inputDesktop=Default`）
  - 复用持久化 Profile 冷启：**17.77 s**；热重连：**9–27 ms**（Phase 0 基线 49 ms，状态与 Notepad 完整保留）
  - ACL 隔离工作区 `C:\ProgramData\AgyComputer\workspace\default` 双向文件传输、SoM 标注、实时预览、人工接管自动暂停、宿主机焦点零干扰（`0x30ACA -> 0x30ACA`）全部通过
  - MCP v0.2.0 全部 23 个既有工具 + 2 个池管理工具 stdio 冒烟通过
  - 回滚阶段 `cleanup_agent_env.ps1` 成功卸载并删除 `Win32_UserProfile`（`C:\Users\AgyDesktopAgent.<HOSTNAME>.005`），0 孤儿 Profile 新增。

### 2.3 M1 专项测试实测结果（`tests/test_m1_manager_and_fixes.py`）
完整原始 JSON 已落盘至 `tests/out_m1/m1_verification_results.json`，7/7 项全部通过（exit 0）：

| 验证项 | 实测结果 | 关键证据 / 数据 |
| :--- | :---: | :--- |
| **1. HiddenDesktop 安全与 `DoExec`** | **PASS** | 无参退出码 `2`（无 WER）；`CommandLine` 仅含 `--stdin`（0 token 泄露）；无目录 `savePath` 通过；中文输出 `隐藏桌面中文测试_木输出` 无乱码；1000ms 超时 `1.03s` 强杀 |
| **2. MCP 畸形 JSON 容错与多 ID** | **PASS** | `{not valid json!!!` 返回 `-32700`，`[1,2,3]` 返回 `-32600`，进程存活继续服务；多 ID `["default", "worker_b"]` 路由与 `computer_list` 正常；创建失败无脏引用 |
| **3. `ComputerManager` 多 ID 与互斥 (`max=1`)** | **PASS** | 拒绝 `max_active_child_sessions=2`；`c1`（`child_session`）与 `h1`（`hidden_desktop`）并存；申请第二个 `child_session` `c2` 在 **`0.00 ms`** 抛出 `SessionLimitError`（零 `discReason=516` 竞态）；独立状态文件 `sessions\c1.json`、工作区 `workspace\c1`，无旧全局 `active_session.json` |
| **4. `downloadFile` / `uploadFile` 路径穿越拦截** | **PASS** | **8/8 攻击向量全部拦截**：`C:\Windows\System32\drivers\etc\hosts`、`..\..\session_boot.json`、`..\other_computer\secret.txt`、UNC 路径、NTFS ADS (`:hidden_stream`)、symlink 逃逸、受保护目标 `C:\Windows\Temp\...` 与 `%LOCALAPPDATA%\AgyComputer\...`，及 `uploadFile` `..` 穿越 |
| **5. `DoExec` 全面修复** | **PASS** | 含空格引号路径 `"...\dir with spaces\echo tool.cmd" "arg with spaces"` 正常执行；**82,240 B stderr + 82,240 B stdout**（20× 4KB 管道缓冲）在 **`0.44 s`** 完成无死锁；`timeoutMs=1500` 在 **`1.53 s`** 终止进程树且 `Session 66` 残留 `ping.exe = 0`；GBK stdout/stderr 与 UTF-8 `type` 中文均 0 乱码 |
| **6. 锁解耦与忙会话保护** | **PASS** | `5.09 s` 长 `exec` 运行期间，`ping=31.0 ms`、`pause=0.0 ms`、`resume=0.0 ms`（零阻塞）；`reclaim_idle(force_low_memory=True)` 正确跳过执行中的忙会话 |
| **7. 空闲/低内存自动登出 + Profile 复用** | **PASS** | `conflict_policy='evict_idle'` 切换 `c1 -> c2` 耗时 `26.00 s`；空闲超时自动登出 `6.00 s`（含 `360tray` 注销等待，`remainingSessions=[]`）；命中真实 `1536 MB` 低内存阈值（`1353.5 MB < 1536.0 MB`），**`7.02 s`** 自动登出后宿主机可用物理内存 **`1353.5 MB -> 2598.1 MB`（+1.22 GB）**，Commit 余量 **`44,895.8 MB -> 46,779.5 MB`（+1.84 GB）**；两次复用同一 Profile 冷启分别为 **`17.17 s` / `17.03 s`**；`Profiles: 19 -> 19`（0 新增孤儿 Profile），`%TEMP%\agy_child_state_*` 残留 `0` |

### 2.4 延迟对比 Phase 0 基线（移除 `Thread.Sleep(25)` + `TCP_NODELAY`）

| 指标 | Phase 0 基线 (P50 / Mean) | M1 实测 (Min / P50 / Mean) | 降幅 |
| :--- | :---: | :---: | :---: |
| **`ping` RTT (N=20)** | 31.4 ms / 30.8 ms | **1.88 ms / 2.46 ms / 7.64 ms**（另两轮均值 3.41–6.11 ms） | **P50 -92.2%（12.8×）** |
| **`screenshot(base64=False)` (N=10)** | 62.4 ms / 61.2 ms | **20.32 ms / 26.89–42.67 ms / 29.15–43.21 ms** | **P50 -31.6% ~ -56.9%** |
| **热重连 `warmAttach`** | 49–62.3 ms | **9–27 ms** | **2.3×–5.4× 提速** |

> 注：`screenshot(base64=True)` 的 GDI+ 软件 PNG 编码耗时（~95ms）按计划留待 M3 可选 JPEG Q85 / 缩放重构处理，本轮严格未越界修改。

---

## 三、 Review 复核补齐：硬总超时保护、`logoff_pending` 与登录后冷却窗口

针对 `task-129` 中 `logging_off` 超过 `logoff_timeout_sec=20.0` 的疑点，经本地静态审计及 WSL2 2 号工人（Gemini 4）与 WSL2 Codex 独立交叉复核，定位并一次性清零全部未受总预算约束的阻塞路径：

### 3.1 静态审计定位的阻塞点与状态机缺口
1. **无超时 Win32 WTS ALPC/RPC**：`win32_utils.py` 的 `WTSEnumerateSessionsW`、`WTSQuerySessionInformationW`、`WTSLogoffSession` 均无应用层超时，遇 Win11 `WUDFHostProblem2` 可阻塞 60–90s；`wait_user_sessions_logged_off` 仅在查询返回后判 deadline，且枚举失败误返回 `[]`。
2. **串行预算叠加超限**：`_stop_host_only()` 各阶段独立计时累计可达 `2 + 5 + 7 + 10 + 20 = 44s`（`stop_warm_session` 更达 `51s` 且丢失 `host_stop_acked` 导致二次注销）；`rpc_client.py` 仅按单次 `recv` 计时；`delete_user_on_destroy` 子进程无 `timeout`。
3. **Host 退出路径与双提交者歧义**：`AgyChildSessionHost.cs` 的 `stop` 先置位后写 ACK，退出阶段 `rdp.Disconnect()` / `form.Close()` 无看门狗，且 Host 与 Python 两侧均可能发起 `WTSLogoffSession`。
4. **锁区间、过早释放槽位与缺少冷却期**：`manager.py` 跨慢速 `destroy` 持有 `_child_lifecycle_lock`；`sessionCleared=False` 时误置 `stopped` 释放槽位；跨后端替换同 ID 绕过 Child 生命周期锁；缺少登录后冷却期，刚就绪即触发回收易撞 `WUDFHost` 初始化期。

### 3.2 最小化加固方案与回归实测（`task-219`）
- **硬总超时 + 单一注销提交者**：
  - [win32_utils.py](../src/agy_computer/win32_utils.py)：新增守护线程 `run_with_timeout`、`find_user_sessions_bounded`、`logoff_session_bounded` 与 Win32 `terminate_process_pid`（替代无界 `taskkill`）；`wait_user_sessions_logged_off` 严格按剩余 deadline 裁剪探测与休眠。
  - [rpc_client.py](../src/agy_computer/rpc_client.py)：`JsonRpcTcpClient.call` 强制单一墙钟 deadline。
  - [AgyChildSessionHost.cs](../native/AgyChildSessionHost.cs)：`stop` 先写 ACK 再置位，退出路径增加 5s 硬看门狗；受控停机时 Python 传 `stop({"logoff": false})` 并作为 `WTSLogoffSession` 单一提交者，消除双向误判。
  - [child_session_backend.py](../src/agy_computer/child_session_backend.py)：`destroy(logoff=True)` 与 `stop_warm_session()` 共享单一 `deadline = now + logoff_timeout_sec`，`delete_user_on_destroy` 增加 `timeout=10.0`。
- **`logging_off -> stopped / logoff_pending` 状态机与登录后冷却期**：
  - [manager.py](../src/agy_computer/manager.py)：对 `destroy(logoff=True)` 施加外层硬超时（`logoff_timeout_sec + 3.0`），超时或 `sessionCleared=False` 时立即收敛到 `logoff_pending` 并释放 `_child_lifecycle_lock`（杜绝卡死 reaper 或残留脏 `logging_off`），同时继续占槽阻断新 `create()` 撞 `discReason=516`，由 `_refresh_pending_logoffs` 探测排空后自动转 `stopped`；补齐跨后端同 ID 替换锁；新增 `min_session_age_sec = 15.0`（从就绪发布时刻起算，[mcp_server.py](../src/agy_computer/mcp_server.py) 支持 `AGY_MIN_SESSION_AGE_SEC`）。
- **最终串联回归实测结果（`tests/test_m1_manager_and_fixes.py` + `tests/test_v2_production_e2e.py` 双全过，exit 0）**：
  - `[2b/7]` 专项断言通过：10s 阻塞调用 `0.344s` 截断；12s 卡死后端在 **`4.00s`** 硬超时转入 `logoff_pending` 并拦截新 `create()`，排空后自动收敛为 `stopped`；冷却期内 `reclaim_idle(force_low_memory=True)` 跳过新会话。
  - 真实 15s 冷却期下全部 5 个 Child Session（`sid 76–80`）**0 次触发 `WUDFHostProblem2`**，`maxObservedLoggingOffSec = 6.50s`；空闲回收 `20.01s`（15s 冷却 + 5s 注销）、低内存回收 `22.51s`（`886.8 MB -> 1768.7 MB` 可用物理内存，`+1.39 GB` Commit 余量）、复用 Profile 冷启 `15.53s / 16.11s`、`Profiles: 19 -> 19`。
  - `test_v2_production_e2e.py` 全量回归 PASS（冷启 `17.71s`、热重连 `10 ms`、回滚清理 `Win32_UserProfile` 0 残留）。

