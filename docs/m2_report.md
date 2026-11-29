# Antigravity Windows Hybrid Computer Use — M2 交付与实测报告

> **完成时间**：2026-11-29  
> **Git 分支**：`feat/m2-isolated-backend`（基线 `main` / `1a0bd14`）  
> **范围边界**：严格限定于 **M2 方案 A（AppContainer + JobObject 轻量无头隔离执行后端）** 并接入 `ComputerManager` 与 MCP Server。严格未开启 Windows Sandbox / 未修改系统可选功能 / 未重启宿主机（方案 B 仍通过 `ComputerManager.register_backend_type(...)` + 能力元数据预留扩展点），且未越界涉及 M3（Playwright 后端、自动任务路由引擎、JPEG/缩放编码与 DPI 改造）。

---

## 一、 M2 核心交付清单

### 1. 原生沙盒执行监督器 `AgySandboxRunner`（`native/AgySandboxRunner.cs` → `bin/AgySandboxRunner.exe`）
基于 Phase 0 验证通过的 `AppContainerPoc.cs` 正式工程化并接入 `native/build.ps1`（补齐 `CommonAssemblyInfo.cs` + `app.manifest`）。遵循 Phase 0 `.NET Framework 4.x` 边界结论：`AgySandboxRunner.exe` 运行在 AppContainer 外部作为轻量零常驻宿主机监督器，以 `provision` / `exec` / `cleanup` / `gc` 四个 `--stdin` JSON 子命令驱动隔离生命周期：
- **强边界隔离与 Fail-Fast 不变量**：
  - **独立 AppContainer Profile**：按实例和代次生成小写规范化 Profile（`agy.sandbox.<prefix>.<nonce>`，≤64 字符），默认零能力（不授予 `internetClient` / `privateNetworkClientServer`，默认关闭回环豁免）；支持显式策略控制 `allowNetwork` / `allowLoopback`。
  - **严格保护型 NTFS DACL**：对实例专属沙盒目录（`C:\ProgramData\AgyComputer\sandbox\<computer_id>-<nonce>`）调用 `SetAccessRuleProtection(true, false)` 断开继承并清除所有继承 ACE（零 `BUILTIN\Users`、零 `S-1-15-2-1 ALL APPLICATION PACKAGES`），仅向 `SYSTEM`、`Administrators`、当前宿主机用户授予完全控制，以及**仅向当前实例 AppContainer SID** 授予 `Modify | ReadAndExecute`，确保跨实例工作区与兄弟沙盒 100% 互相不可见。
  - **放行前内核 Token 校验**：以 `CREATE_SUSPENDED` 启动受限子进程后、调用 `ResumeThread` 前，强制通过 `OpenProcessToken` + `GetTokenInformation(TokenIsAppContainer / TokenAppContainerSid)` 核验子进程 Token 严格属于目标 AppContainer SID 并先完成 `AssignProcessToJobObject`，任何异常立即 `TerminateProcess` 退出，杜绝任何静默降级至宿主机非隔离执行的路径。
  - **句柄继承白名单**：通过 `STARTUPINFOEX` 同时配置 `PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES` 与 `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`，仅向子进程透传专属 stdin（立即关闭写端防阻塞）/ stdout / stderr 匿名管道句柄，禁止泄漏宿主机其他可继承句柄。
  - **环境变量净化**：以 `CREATE_UNICODE_ENVIRONMENT` 构造按 `OrdinalIgnoreCase` 排序的白名单最小环境块，彻底剥离宿主机 API Key、用户 Profile 路径等敏感变量，并将 `TEMP` / `TMP` / `USERPROFILE` / `HOME` / `LOCALAPPDATA` / `APPDATA` 全部重定向至沙盒内部子目录。
- **JobObject 硬约束与可控执行/清理**：
  - 绑定 `KILL_ON_JOB_CLOSE | JOB_MEMORY | ACTIVE_PROCESS | DIE_ON_UNHANDLED_EXCEPTION` + `JOBOBJECT_BASIC_UI_RESTRICTIONS` + `SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX)`；同时关联 Windows I/O 完成端口（IOCP）监听 `JOB_OBJECT_MSG_JOB_MEMORY_LIMIT` (10) 与 `JOB_OBJECT_MSG_ACTIVE_PROCESS_LIMIT` (3)，触发限额即刻调用 `TerminateJobObject` 终止整棵进程树，并等待 `JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO` (4) 与 `QueryInformationJobObject` 确认 `ActiveProcesses == 0`。
  - 复用 M1 `DoExec` 最佳实践：`C:\Windows\System32\cmd.exe /d /s /c "<command>"`（同时支持 `executable`/`arguments` 直启模式）、双后台线程有界并发排空 stdout/stderr 防 4KB 管道死锁、按行区分 UTF-8 与中文 Windows OEM CP936/GBK 解码。
  - 识别 `.NET Framework 4.x` 等在 AppContainer 内初始化失败状态码（`0x8007045A` / `0xC0000142`），明确返回 `runtimeIncompatible=true` 与原因，绝不静默降级。
  - `cleanup` 与 `gc` 采用深度优先重解析点安全删除（`SafeDeleteRecursive`：先检 `FILE_ATTRIBUTE_REPARSE_POINT`，对 junction/symlink 仅删链接本身绝不递归进入目标目录），并通过命名互斥锁 `Local\AgyComputerSandboxLifecycle` 与跨进程独占锁文件探测消除并发 `create()` 与 `gc` 竞态。

### 2. `IsolatedSandboxBackend` 与共享 TOCTOU 安全原语（`src/agy_computer/sandbox_backend.py`、`win32_utils.py`）
- **零 Child Session 开销**：无头直接运行于宿主机，空闲时常驻 RAM 为 `0 MB`，执行期峰值约 `7.6 MB`，不唤醒 1.55 GB Child Session、不干扰宿主机窗口与焦点；明确声明能力元数据（`supports_gui=False`、`get_capabilities()` 返回 `supportsGui=False, headless=True, isolated=True, isolationMechanism="windows_appcontainer_jobobject", requiresChildSession=False` 等），全部 GUI 方法以 `NotImplementedError` Fail-Fast 提示边界，为 M3 任务路由提供准确能力元数据。
- **完整受控文件生命周期与防逃逸**：
  - 信任元数据（`.agy_sandbox_<profile>.meta.json`）与跨进程内核独占租约文件（`.agy_sandbox_<profile>.lock`，Win32 `CreateFileW` `dwShareMode=0`，进程异常退出/崩溃后由内核自动释放）存放于沙盒目录之外的 `sandbox_root`，防止沙盒内不可信代码读取或篡改。
  - `uploadFile` / `downloadFile` / `exec` 共享 `_exec_lock` 串行化，避免并发执行时放大内存/进程配额或产生目录替换 TOCTOU 窗口。
  - `downloadFile` 复用 M1 路径穿越校验并叠加 `win32_utils.open_verified_regular_file_for_read`：先逐段校验无重解析点，再以 `FILE_FLAG_OPEN_REPARSE_POINT` 打开句柄，校验非重解析点、非目录、单硬链接（`nNumberOfLinks == 1`）且 `GetFinalPathNameByHandleW` 严格位于 `workspace` 内，最后直接从已校验句柄流式写出至临时文件并原子替换目标。
  - 遇到 AppContainer 不兼容运行时抛出 `SandboxRuntimeIncompatibilityError(RuntimeError)`（携带完整结构化诊断 `result`），在 MCP `tools/call` 中映射为 `isError: true`。

### 3. `ComputerManager` 与 MCP Server 接入（`manager.py`、`mcp_server.py`、`backend.py`、`__init__.py`）
- 通过 `register_backend_type("sandbox", ..., consumes_child_session_slot=False, reclaim_on_idle=True)` 挂载，支持多沙盒实例并发且不占用 `max_active_child_sessions=1` 槽位。
- 引入按 `computer_id` 细粒度生命周期锁（严格遵循 `_child_lifecycle_lock -> _id_locks[cid] -> _lock` 锁序）与非 Child 后端 `stopping` 状态收敛，避免同 ID 并发 `create`/`destroy`/`reclaim_idle` 竞态及 `close()` 漏网在途创建。
- `reclaim_idle()` 支持对空闲沙盒按 `idle_timeout_sec` 自动销毁回收（并受 `inFlight` 计数保护不误杀忙沙盒）；`ComputerManager.__init__`（`cleanup_orphan_sandboxes=True`）及 `reclaim_orphan_sandboxes()` 可在宿主机异常退出重启后自动识别并清理孤儿沙盒目录与 AppContainer Profile，同时通过独占锁跳过其他活跃沙盒。
- `mcp_server.py` **严格保持 25 个工具（既有 23 个 + M1 2 个池工具）100% 向后兼容**：在 `computer_create` 中扩展 `backend="sandbox"` 及可选策略参数（`memory_limit_mb`、`max_processes`、`allow_network`、`allow_loopback`），并打通 `computer_upload_file`、`computer_download_file`、`computer_status` 对 `sandbox` 后端的无缝支持；`computer_list` 输出每个实例的 `capabilities` 元数据。

---

## 二、 编译、360 放行与真机实测数据

### 2.1 编译与 360 安全卫士验证
- 执行 `powershell -NoProfile -ExecutionPolicy Bypass -File native\build.ps1`：全部 5 个原生 x64 二进制（含新增 `AgySandboxRunner.exe`，`40,960 B`）零警告编译通过。
- 在 `360tray.exe`（在线）与 `ZhuDongFangYu.exe`（在线）实时防护环境下，5/5 二进制全部直接放行、**0 拦截、0 隔离、0 `ERROR_ACCESS_DENIED`**。

### 2.2 M2 专项对抗与闭环验证结果（`tests/test_m2_isolated_backend.py`）
完整原始 JSON 已落盘至 `tests/out_m2/m2_verification_results.json`（最终提交前已由 Gemini 4 + Codex 交叉复核并修复全部 9 项 P1 并发/清理细节后重跑），**7/7 项全部通过（exit 0）**：

| 验证项 | 实测结果 | 关键数据与证据 |
| :--- | :---: | :--- |
| **1. 360 放行 + 零 Child Session 耗时与 RAM 基线** | **PASS** | 5/5 二进制 0 拦截；连续 3 轮均值：创建 **`203.0 ms`**（其中 `CreateAppContainerProfile` **`20.19 ms`**）、`exec` **`54.86 ms`**、内核实测峰值内存 **`7.61 MB`**、销毁 **`213.33 ms`**；宿主机空闲可用物理内存 `2555.3 MB → 2604.6 MB`（0 MB 常驻增长）；全程 `ChildSessions = 0`、`AgyChildSessionHost.exe = 0` |
| **2. 环境变量净化 + M1 `DoExec` 复用** | **PASS** | 宿主机注入 `AGY_TEST_HOST_API_KEY_SECRET` 与 `C:\Users\<USER>` 均 0 泄漏，`TEMP`/`TMP`/`USERPROFILE`/`LOCALAPPDATA`/`APPDATA` 全部重定向至当前沙盒目录内部；带空格引号路径正常执行；**89,893 B stdout + 90,893 B stderr**（>22× 4KB 管道缓冲）在 **`298.24 ms`** 完成零死锁；UTF-8 与中文 GBK stdout/stderr 均 0 乱码 |
| **3. 隔离逃逸对抗（文件 / 跨实例 / 网络 / 回环 / Symlink）** | **PASS** | **9/9 OS 级逃逸 100% 阻断**：列 `C:\Users\<USER>`、读宿主机秘密文件、读其他实例 `workspace\other_m2_inst`、读并发兄弟沙盒 `sb_peer`、写 `C:\ProgramData\AgyComputer` / `C:\ProgramData` / `C:\Windows\Temp`、外网 `http://1.1.1.1`、宿主机回环 `127.0.0.1:<port>`（监听端口命中 **`0`** 次）；OS 层亦直接拒绝沙盒内 `mklink /J` 与 `mklink`；纵深防御测试中，工作区内人工植入的 junction 与真实 NTFS 文件 symlink 在 `downloadFile`、`uploadFile`、`working_dir` 及路径穿越/UNC/ADS/受保护目标共 **10/10 攻击向量全部阻断**；销毁含外部目录 junction 的沙盒时宿主机目标哨兵文件完好无损 |
| **4. JobObject 炸弹与超时强杀（0 残留）** | **PASS** | **内存炸弹**（硬限 `64 MB`）：`sort.exe /M 131072` 在 **`104.81 ms`** 触发 `JOB_OBJECT_MSG_JOB_MEMORY_LIMIT` 并被 IOCP 强杀（`0xC0000017`, `peakJobMemoryMb=137.34 MB`, `activeProcessesAfterTerminate=0`）；**Fork 炸弹**（硬限 `max_processes=8`）：并发派生 20 个 `cmd.exe` 循环在 **`358.72 ms`** 触发 `JOB_OBJECT_MSG_ACTIVE_PROCESS_LIMIT` 被强杀（`0xC0000044`, `totalProcesses=9`, `activeProcessesAfterTerminate=0`, 残留子进程 `0`）；**死循环超时**（`timeout_ms=1500`）：父进程 + 后台分离 `cmd.exe` 在 **`1.844 s`** 精确强杀（`timedOut=True`, `activeProcessesAfterTerminate=0`, 残留子进程 `0`） |
| **5. 不兼容运行时 Fail-Fast（零静默降级）** | **PASS** | 沙盒内以 shell 模式与直启模式运行 `.NET Framework 4.x` 二进制均稳定抛出 `SandboxRuntimeIncompatibilityError`（`status=0x8007045A`, `verifiedAppContainer=True`），清晰报错且绝不静默降级至宿主机 |
| **6. 不可信压缩包/脚本全生命周期闭环 + 0 残留** | **PASS** | `uploadFile` 注入 `.zip`（含中文数据）与分析脚本 → 沙盒内 `tar.exe -xf` 解压分析（`185.2 ms`, 峰值 `9.30 MB`）→ `downloadFile` 导出报告逐字节校验一致 → `destroy()`（`188.0 ms`）后实测 HKCU `AppContainer\Mappings` 中 `agy.sandbox.*` Profile **`0 → 0`**、沙盒目录 **0 残留**、`.meta.json` / `.lock` **0 残留** |
| **7. `ComputerManager` 集成 + 崩溃孤儿回收 + MCP 25 工具** | **PASS** | 双沙盒并发运行且 `activeChildSessions=0`；`list_computers()` 返回完整 `capabilities`（`supportsGui=False`）；GUI 方法 `screenshot()` 抛 `NotImplementedError`；运行中忙沙盒免受 `reclaim_idle()` 误杀、空闲超时自动回收且 0 残留；模拟崩溃遗留无锁孤儿 `agy.sandbox.orphan_crash.deadbeef1234` 与目录在新建 `ComputerManager` 启动时 **`19.24 ms`** 内被精准清理，同时并发活跃持锁沙盒 `agy.sandbox.live_peer.*` 完好保留；MCP stdio 25 工具 100% 兼容并走通 `sandbox` 全生命周期及不兼容程序 `isError=True` 报错 |

### 2.3 与 Child Session 资源开销对比（实测）

| 后端 | 创建耗时 | 执行峰值内存 / 常驻开销 | 销毁耗时 | 唤醒 Child Session | 适用场景 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`ChildSessionBackend`**（Phase 0 / M1 基线） | 复用 Profile **15.7–20.7 s**（热重连 **23 ms**） | 常驻 **~1.55 GB Priv + ~287 MB VRAM** | ~5–15 s（含 `360tray` 登出） | 是（硬上限 1） | 完整 Windows 原生 GUI / UIA / 键鼠桌面任务 |
| **`IsolatedSandboxBackend`**（M2 方案 A） | **`172–203 ms`**（Profile **`20.2 ms`**） | 空闲 **`0 MB`** / 执行峰值 **`7.6–9.3 MB`**（硬限可配） | **`188–213 ms`** | **否（0 开销，可多实例并发）** | 不可信 CLI / 脚本 / 压缩包解压与文件分析任务 |

### 2.4 M1 与 v2 全量回归验证（零退化）
在合入全部 M2 变更与双审查修复后，串联执行两套历史全量回归均 **exit 0 全部通过**：
- **`tests/test_m1_manager_and_fixes.py`（7/7 PASS）**：
  - HiddenDesktop `--stdin` 安全与 `DoExec`、MCP 畸形 JSON 容错与 25 工具多 ID 路由、硬总超时 + `logoff_pending` 状态机与 15s 冷却期全部通过；
  - 真实 Child Session 互斥 (`0.00 ms`)、8/8 路径穿越阻断、`DoExec`（82,240 B 双流 `1.06 s`、超时强杀 0 残留、中英文 0 乱码）、锁解耦（`ping P50=3.46 ms`、`screenshot(b64=False) P50=26.51 ms`）、低内存回收（`3036.8 MB → 4254.7 MB`，`30.51 s`）、Profile 复用（`17.05 s / 18.88 s`，`Profiles: 19 → 19`）全部通过。
- **`tests/test_v2_production_e2e.py`（3/3 PASS）**：
  - 零 SYSTEM 非管理员标准用户 `AgyDesktopAgent` 冷启 `15.67 s`、双向文件传输、Notepad UIA + SoM + 实时预览 + 人工接管、宿主机焦点零干扰（`0x6028A → 0x6028A`）、热重连 **`23 ms`**、MCP v0.2.0 25 工具冒烟及 `cleanup_agent_env.ps1` 完整回滚全部通过。

---

## 三、 双代理交叉代码审查与加固记录
在完成首版实现与测试后，委托 WSL2 2 号（Gemini 4）与 WSL2 Codex 进行了独立只读安全/并发审计，并一次性完成全部 9 处 P1 最小化加固后通过最终三套件串联回归：
1. **WSL2 2 号（Gemini 4）定位并修复 3 项**：
   - `AgySandboxRunner.cs`：`DoProvision` 与 `DoGc` 引入命名互斥锁 `Local\AgyComputerSandboxLifecycle`，并在清理目录/注册表前二次复检 `.lock` 独占状态，消除 `gc` 与并发 `create()` 竞态。
   - `sandbox_backend.py`：`uploadFile` 与 `downloadFile` 纳入 `_exec_lock` 串行化，闭合并发 `exec()` 时的重解析点 TOCTOU 窗口；`downloadFile` 先建父目录并保护 `fd` 包装异常路径，消除 `mkdir`/打开失败时的句柄泄漏。
2. **WSL2 Codex 定位并修复 6 项**：
   - `manager.py`：`_create_inner` 在入表前与发布前复检 `_closed` 防止 `close()` 遗漏在途创建；跨后端替换同 ID 时改为检查旧记录 `existing.consumes_child_slot` 防止覆盖未排空的 `logoff_pending` 槽位；非 Child 后端空闲回收在释放 `_lock` 前原子置 `stopping` 状态防新请求闯入。
   - `sandbox_backend.py`：`_run_runner("exec")` 在 `_runner_procs_lock` 内原子校验 `_destroyed` + 拉起登记子进程，消除与 `destroy()` 竞态；`create()` 回滚与 `destroy()` 清理均按实际清理结果决定是否删 `.meta.json` 并在 `finally` 中无条件释放独占锁句柄，确保部分失败时保留元数据供后续 `gc` 重试且不误报已销毁。
