# Antigravity Windows Hybrid Computer Use — Phase 0 实测报告与演进基线

> **生成时间**：2026-11-29  
> **目标**：为后续新会话直接承接 **M1–M4** 提供完整的实测数据基线、已验证的 v2 缺陷清单、关键技术 PoC 实测结论（Go / No-Go）与用户确认后的修正演进路线。  
> **状态**：Phase 0 全部完成；主干代码（`src/`、`native/`、`scripts/`、`tests/`）保持通过 v2 E2E 的干净状态；所有实验代码与原始 JSON 均隔离在 `experiments/phase0_*`。

---

## 一、 宿主机环境与现状体检

### 1.1 实测硬件与系统规格
- **OS**：Microsoft Windows 11 IoT 企业版 LTSC（Version `10.0.26300`, Build `26300.9974`）
- **CPU**：AMD Ryzen 7 7800X3D（8 核 / 16 逻辑处理器）
- **内存**：物理可用 **15.38 GB**（日常宿主机已占 ~13.34 GB，空闲仅 **1.5–2.0 GB**；其中 `vmmemWSL` 常驻 ~1.18–1.45 GB；虚拟提交上限 63.38 GB）
- **GPU**：NVIDIA GeForce RTX 4060（8188 MiB VRAM，Driver `32.0.16.2114`，日常空闲已占 ~2044 MiB）+ `MuMu Virtual Display Adapter`
- **安全环境**：`360安全卫士`（`360tray.exe` + `ZhuDongFangYu.exe` + `360EntMsgCenter.exe`）与 Windows Defender 注册在线
- **虚拟化可选功能现状（未修改）**：
  - `VirtualMachinePlatform`：**Enabled**（`HvHost`、`vmcompute`、`WslService` 均 Running）
  - `Containers-DisposableClientVM`（Windows Sandbox）：**Disabled**（`Restart Required: Possible`，WinSxS 离线包 `10.0.26100.9818` 完整存在）
  - `Microsoft-Hyper-V-All` / `HypervisorPlatform` / `Containers`：**Disabled**
- **远程/会话注册表现状**：`fDenyTSConnections=1`、`fDenyChildConnections=0`

### 1.2 v2 回归验证结果
运行 `python tests/test_v2_production_e2e.py`：**全部通过（exit 0）**：
- 零 SYSTEM 非管理员标准用户 `AgyDesktopAgent`（`isAdmin=False`、`bootMode=auto_watch`、`inputDesktop=Default`）
- ACL 共享目录双向文件传输（`uploadFile` / `exec` / `downloadFile`）通过
- Notepad UIA + Set-of-Mark（`observe(annotate=True)`）+ 虚拟光标 + 实时预览 + 人工接管自动暂停 + 宿主机焦点零干扰（`0x30ACA -> 0x30ACA`）通过
- 热重连耗时 **49 ms**（状态与 Notepad 完整保留）；MCP v0.2.0 全部 **23 个工具** stdio 协议冒烟通过

---

## 二、 实测性能与资源基线

- **可复用测量脚本**：`experiments/phase0_baseline/measure_baseline.py`
- **原始测量数据**：`experiments/phase0_baseline/baseline_report.json`（含宿主机快照，公开仓库未收录，可运行上述脚本重新生成）

### 2.1 宿主机与单 Child Session 资源基线

| 状态 | 宿主机 CPU Mean / Max | 宿主机物理 RAM Used / Free (Commit) | Session-N 进程数 / Priv / WS | `AgyChildSessionHost` Priv / WS | RTX 4060 总 VRAM (Session+Host 专属 VRAM) | GPU 3D / NVENC 编码 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **0. 宿主机空闲（无 Child）** | 7.9% / 10.0% | 13.34 / 2.04 GB (17.01 GB) | 0 / 0 MB / 0 MB | — | 2044 MiB (0 MB) | 32.2% / **0.0%** |
| **1. 单 Child（预览关，静态）** | 15.8% / 20.3% | 13.40 / 1.98 GB (17.41 GB) | 55 / **1356 MB** / 2496 MB | **268.7 MB** / 152.4 MB | 2244 MiB (**277 MB**: 156+121) | 10.8% / **0.0%** |
| **2a. 预览开 960×600（静态）** | 5.7% / 10.2% | 13.35 / 2.03 GB (17.48 GB) | 43 / **1265 MB** / 2361 MB | **273.5 MB** / 152.6 MB | 2272 MiB (**286 MB**: 165+121) | 29.8% / **0.0%** |
| **2b. 预览开 960×600（30fps 动态）** | 5.2% / 11.0% | 13.45 / 1.93 GB (17.45 GB) | 47 / **1371 MB** / 2523 MB | **264.5 MB** / 159.5 MB | 2174 MiB (**292 MB**: 175+117) | 34.4% / **0.0%** |
| **3a. 预览隐藏 `Opacity=0.01`（静态）** | 3.1% / 4.4% | 13.38 / 2.00 GB (17.54 GB) | 44 / **1277 MB** / 2398 MB | **273.3 MB** / 161.6 MB | 2141 MiB (**292 MB**: 167+126) | 29.2% / **0.0%** |
| **3b. 预览隐藏（30fps 动态）** | 3.7% / 5.4% | 13.48 / 1.90 GB (17.63 GB) | 47 / **1371 MB** / 2539 MB | **268.3 MB** / 162.1 MB | 2144 MiB (**296 MB**: 175+121) | 37.4% / **0.0%** |
| **4. `destroy(logoff=False)` 后台保活** | 3.5% / 5.6% | 13.48 / 1.90 GB (17.61 GB) | 43 / **1258 MB** / 2387 MB | **268.2 MB** / 162.2 MB | 2143 MiB (**287 MB**: 166+121) | 34.4% / **0.0%** |
| **5. `destroy(logoff=True)` 登出后** | 4.5% / 9.3% | **12.76 / 2.62 GB (16.23 GB)** | **0 / 0 MB / 0 MB** | **已退出 (0 MB)** | **2027 MiB (0 MB)** | 18.2% / **0.0%** |

**核心内存归因**：
- 单 Child Session 真实常驻占用约 **1.53–1.64 GB Private Commit + ~287 MB 专属 VRAM**。主要子进程：`NVDisplay.Container`（141 MB）、`360tray`（135 MB）、`explorer`（130 MB）、`StartMenuExperienceHost`（113 MB）、`dwm`（98 MB）、`SearchHost`（82 MB）、`msedgewebview2`×2（88 MB）以及宿主机桥接 `AgyChildSessionHost.exe`（268 MB）。
- 隐藏预览（`Opacity=0.01`）与 `keep_session_alive=True` 均**不释放任何 RAM/VRAM**；仅 `logoff=True` 可完整回收 **~1.38 GB Commit + ~287 MB VRAM**。
- 本地 Child Session 走同卡 WDDM 共享合成路径，**NVENC 硬件视频编码占用全程 `0.0%`**。

### 2.2 连接与操作延迟基线（N=10，单位 ms）

| 指标 | Min | P50 | P95 | Mean | 实测归因 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| 冷启（全新账号建 Profile） | — | — | — | **43,541 ms**（E2E 46,050 ms） | 首次 Profile 初始化 + Win11 Welcome |
| 冷启（复用持久化 Profile） | — | — | — | **16,781 ms** | 保留 Profile 比删号重建快 **2.6×** |
| 热连接 `warmAttach` (N=3) | 44.4 | **62.3** | 63.0 | 56.6（E2E 49 ms） | 复用活跃 Host + Agent |
| `ping` RTT | 27.2 | **31.4** | 32.0 | 30.8 | `AgySessionAgent.cs:1055` `Thread.Sleep(25)` 轮询空等 |
| `screenshot(base64=False)` | 50.5 | **62.4** | 62.9 | 61.2 | `Sleep(25)` (~30ms) + `BitBlt` (~31ms) |
| `screenshot(base64=True)` | 89.8 | **93.1** | 96.0 | 93.2 | 再加软件 PNG 编码 (~28.4ms, 1.09MB) + Base64 (~0.9ms) |
| `screenshot(save+base64)` | 91.5 | **97.3** | 135.2 | 101.4 | 同一位图**重复 PNG 编码两次** |
| `inspectUI` (Notepad) | 31.4 | **45.6** | 83.9 | 44.1 | `Sleep(25)` (~30ms) + 非缓存 UIA 遍历 (~15ms) |
| `observe(annotate=False / True)` | 74.9 / 88.9 | **93.8 / 93.5** | 120.8 / 102.4 | 95.1 / 93.7 | SoM 叠加绘制 < 2ms |
| `click` | 124.2 | **124.5** | 127.1 | 125.0 | `Sleep(25)` + 固定按下/抬起等待 55ms |

---

## 三、 现有 v2 缺陷与并发风险清单（代码实证）

### P0 — 并发状态冲突、安全边界与资源泄漏（M1 必须清零）

1. **OS 单父会话 Child Session 硬上限（实测证据）**：
   - `experiments/phase0_multi_child_poc/test_multi_child_session.py` → `multi_child_result.json` 实测：在 Session 1 已有活跃 Child Session 45（`AgyDesktopAgent`）时，即便用独立标准用户 `AgyAgentP0B` 并发发起第二个 `ConnectToChildSession=true`，TermService 在 17.86s 后以 **`discReason=516`** 硬拒绝，不创建新会话（首个会话不受影响）。
2. **`active_session.json` 单文件覆盖与误删**：
   - `src/agy_computer/child_session_backend.py:207, 382-420, 537, 546-547`：全局单一路径、非原子 `write_text`；`destroy(logoff=True)` 直接 `unlink` 全局文件。
3. **`session_boot.json` 与 `--watch` 并发竞态 / 端口 TOCTOU 卡死**：
   - `native/AgyChildSessionHost.cs:218-235`：固定临时名 `bootFile + ".tmp"` + `File.Copy` 非原子替换。
   - `native/AgySessionAgent.cs:1083-1139`：`RunWatchLoop` 仅 `serveThread.Join(500)` 即覆盖静态 `_token`/`_paused`/`_workspaceDir` 并起新线程，旧线程卡在 `SyncLock` 时并发踩静态 `RefMap`；且在 `listener.Start()` 之前就赋值 `activeNonce = nonce`（1119 行），若命中 `find_free_port()` TOCTOU（`rpc_client.py:10-13`）导致 `SocketException`，`catch {}` 吞错并永久卡死该 nonce。
4. **共享工作目录与单 DPAPI 文件**：
   - `child_session_backend.py:205, 510-526`：所有任务共享单一 `C:\ProgramData\AgyComputer\workspace`，无 per-computer/per-task 子目录隔离。
5. **路径穿越与凭据暴露**：
   - `child_session_backend.py:516-526` & `mcp_server.py:333, 382, 388`：`downloadFile` 允许绝对路径与 `..` 越权读取任意宿主机/会话文件并写任意 `host_dest`。
   - `hidden_desktop_backend.py:42`：`_token` 通过命令行参数明文传递。
   - `child_session_backend.py:222, 235-238, 253-256, 560`：legacy 路径存在未转义 PowerShell 字符串插值注入风险。
   - `child_session_backend.py:530-542`：`destroy(logoff=False)` 提前返回不清理 `%TEMP%\agy_child_state_*.json`。
6. **`DoExec` 管道死锁 + 空格路径截断 + 编码乱码（Phase 0 实测复现）**：
   - `native/AgySessionAgent.cs:981-996`：`cmd.exe /c <command>` 在首尾带引号且含空格路径时会被 `cmd` 剥引号报错（`'<REPO_ROOT>' 不是内部或外部命令`）；同步先 `StandardOutput.ReadToEnd()` 再 `StandardError.ReadToEnd()` 再 `WaitForExit(timeoutMs)` 会导致 stderr 满 4KB 死锁且 `timeoutMs` 失效；中文系统 `cmd` 输出 GBK 按 UTF-8 解码乱码。（`AgyHiddenDesktopAgent.cs:440-454` 同病且超时不 Kill。）
7. **Windows Profile 孤儿泄漏**：
   - `scripts/cleanup_agent_env.ps1:18-29, 36-39`：仅 `Remove-LocalUser` 不清理 `Win32_UserProfile`，历史测试已导致 `C:\Users\` 堆积 19 个 `Agy*` Profile（870.1 MB，其中 15 个注册表配置单元仍挂载）；且 `qwinsta | Select-String $Username` 为子串匹配，会误杀同名后缀用户会话。

### P1 — 延迟、稳定性与 DPI 缺陷（M1/M3 分批修复）

8. **`ServeListener` 每请求空等 30ms + 单连接阻塞**：`AgySessionAgent.cs:1051-1081` 的 `if (!listener.Pending()) Thread.Sleep(25)` 给所有短 RPC 带来 ~30ms 固定空等；无 `ReadTimeout` 且长 `exec` 锁死 `SyncLock` 会阻塞 `AgyChildSessionHost` 的 `pause/resume` 控制请求（2s 超时）。
9. **截图双次 PNG 编码 & DC 句柄泄漏风险**：`AgySessionAgent.cs:411-435` 在同时指定 `savePath` 与 `includeBase64=true` 时对同一 `Bitmap` 编码两次 PNG；`ReleaseDC` 未放入 `try/finally`。
10. **DPI 锁定 System-DPI**：`native/app.manifest:18` 的 `<dpiAware>true</dpiAware>` 导致进程启动时锁死 System-DPI，运行时 `SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)` 被系统忽略。
11. **`AgyChildSessionHost` 竞态与退出漏登出**：`AgyChildSessionHost.cs:418-430` 在 `FormBorderStyle`/`ShowInTaskbar` 触发 `RecreateHandle()` 前读 `GWL_EXSTYLE`；跨线程共享布尔字段无 `volatile`/锁；`child_session_backend.py:308-311` 启动超时直接 `taskkill /F` 未调用 `WTSLogoffSession` 导致孤儿会话；`state_file` 非原子写入与 Python 轮询 `read_text()` 存在撕裂读风险。
12. **其他边界 Bug**：`mcp_server.py:430` 畸形 JSON 未捕获导致进程崩溃、`mcp_server.py:290-301` `create()` 失败残留脏引用、`AgySessionAgent.cs:570` `AutomationElement.FromHandle` 无异常保护、`AgySessionAgent.cs:949` `Process.Start` 未 `using`、`AgyHiddenDesktopAgent.cs:195` 无目录 `savePath` 崩 `CreateDirectory`、`AgyHiddenDesktopAgent.cs:514` 缺参数检查进 WER。

---

## 四、 关键技术 PoC 实测结论（Go / No-Go）

### 4.1 隔离环境可行性验证（`experiments/phase0_isolation_poc/isolation_report.json`）

| 方案 | 本机状态 | 启动 / 销毁耗时 | 内存开销 | 实测隔离效果与边界 | 决策 |
| :--- | :--- | :---: | :---: | :--- | :---: |
| **AppContainer + JobObject**（[AppContainerPoc.cs](../experiments/phase0_isolation_poc/AppContainerPoc.cs)） | **零重启即用**（宿主机 & Child Session 49 均实测通过） | 建 Profile **17–25 ms**；GUI `notepad.exe` **143 ms**；Job 关闭瞬杀 **282 ms** | CLI **7.4 MB Priv**；GUI **3.2 MB Priv**（硬限 512 MB） | **100% 阻断**：读宿主机秘钥、列 `C:\Users\<USER>`、写 `C:\ProgramData`、外网 `1.1.1.1`、回环 `127.0.0.1` RPC；仅授权沙盒目录可写。边界：共享宿主机内核；**.NET Framework 4.x CLR 报 `0x8007045A` 不兼容**（仅原生 Win32/C++/Python/Chromium 等适用）。 | **GO（M2 方案 A 优先落地）** |
| **Windows Sandbox** (`Containers-DisposableClientVM`) | **Disabled**（重启要求 `Possible`；WinSxS 离线包完整存在） | 需先启功能 + 重启宿主机（Phase 0 遵守边界约束未开启） | 典型 0.8–1.5 GB（当前宿主机仅剩 1.5–2.0 GB 空闲） | 硬件虚拟化内核隔离 + `.wsb` 共享目录/断网/`LogonCommand`。16GB 下不可与活跃 Child Session 并行。 | **Conditional Go（M2 方案 B 暂缓，后续按需开启并与 Child Session 互斥）** |
| **WSL2 Micro-VM** | 已运行（`<WSL_DISTRO>`） | 热执行 **2,917 ms** | `vmmemWSL` 空载 **1,180–1,210 MB Priv** | 默认挂 `/mnt/c /mnt/d`；不支持原生 Windows GUI `.exe`。 | **No-Go 作为 Windows GUI 隔离后端** |

> Windows Sandbox 后续开启与回退命令备忘：  
> 开启：`Enable-WindowsOptionalFeature -Online -FeatureName Containers-DisposableClientVM -All`（需重启）  
> 回退：`Disable-WindowsOptionalFeature -Online -FeatureName Containers-DisposableClientVM`（需重启）

### 4.2 图形捕获验证：BitBlt vs DXGI Desktop Duplication（`experiments/phase0_dxgi_poc/dxgi_report.json`）

在真实 Child Session 48（RTX 4060 `\\.\DISPLAY1`, 1280×800, 30 帧动态 + 10 帧静态）实测：

| 维度 | BitBlt (GDI) | DXGI Desktop Duplication |
| :--- | :---: | :---: |
| Child Session 支持度 & 像素校验 | 可用（`nonZeroRatio=0.9973`） | 可用（`HR=0x00000000`, `D3D11.1`, `nonZeroRatio=0.9974`） |
| 冷初始化 / **额外常驻私有内存** | ~0 ms / **~4 MB 临时位图** | 215–223 ms / **+101–105 MB Priv RAM**（16.6 → 121.3 MB） |
| 原始抓帧耗时（预览关，动态） | P50 **31.2 ms**（min 27.5） | P50 **18.8 ms**（min 0.81, mean 16.8） |
| 原始抓帧耗时（预览开，动态） | P50 **31.2 ms**（mean 31.5） | P50 **31.3 ms**（mean 29.6） |
| 静态跳过 | 每次全拷贝 | 9/10 次 `DXGI_ERROR_WAIT_TIMEOUT` |
| **编码阶段实测（真正瓶颈）** | GDI+ PNG：**28.4 ms / 1,089 KB** | GDI+ JPEG Q85：**2.3 ms / 122 KB**（快 12×，小 9×）；Base64 仅 0.87 ms |

- **结论：NO-GO 替换 BitBlt 为 DXGI**（+105 MB 私有内存与复杂度换不来按需截图的端到端收益）。
- **结论：GO 轻量优化**（去 `Thread.Sleep(25)` + 消除双 PNG 编码 + 可选 JPEG Q85/缩放 + `PerMonitorV2` DPI，0 MB 额外内存即可将单次截图从 93–101 ms 压至 ~35 ms）。

---

## 五、 360 安全卫士实测复核

- **重新编译并立即执行全部 4 个 `bin/*.exe` + 2 个 PoC `.exe`**：**6/6 放行，0 拦截、0 隔离、0 `ERROR_ACCESS_DENIED (err=5)`**（101–388 ms 启动）。
- **分类定性**：
  1. **真实安全问题（M1 必须修）**：`downloadFile` 路径穿越、`HiddenDesktop` CLI 暴露 token、legacy PS 注入、清理残留 v1 明文密码临时文件。
  2. **信誉不足（分发期处理）**：`bin/*.exe` 均 `Authenticode=NotSigned`；因已具备 `CommonAssemblyInfo` + `app.manifest`，本机不再触发 QVM 拦截。
  3. **360 运行时真实副作用（工程必须适配）**：`360tray.exe` 会在每个 Child Session 自动拉起副本（占 **122–136 MB Priv RAM**），且 Windows System Event Log 实测 `winsrvext` 告警证实其**拖慢 Child Session 登出 `10,016 ms`**；M1 会话回收逻辑必须容忍 10–15s 异步登出延迟。

---

## 六、 用户已确认的修正演进路线（M1–M4）

### M1：多 Computer 管理器、有界会话池与 v2 P0 缺陷清零（下一阶段启动目标）
1. **严格向后兼容 MCP v0.2.0 全部 23 个工具**：引入 `ComputerManager` 注册表，按 `computer_id` 管理多实例（默认 `"default"`），新增可选 `computer_id` 参数及池管理/列表工具。
2. **尊重 16GB 与 OS `discReason=516` 硬约束的有界池**：
   - `max_active_child_sessions = 1`；保留持久化 `AgyDesktopAgent` 用户与 Profile，不常驻空桌面。
   - 实现**空闲超时自动 `logoff`** 与**宿主机可用物理内存 < 1.5 GB 自动压力回收**，兼容 `360tray` 的 **10–15s 登出延迟**与异常断联恢复。
   - **不在 `HiddenDesktop` 上过度投入**（保持现有兼容即可，轻量并行网页任务留到 M3 引入 Playwright）。
3. **状态与文件彻底解耦**：消除全局 `active_session.json` / `session_boot.json` 单实例覆盖（按实例 ID 隔离 + 原子 rename + per-computer 工作区子目录）；移除 `AgySessionAgent` `Thread.Sleep(25)` 轮询并修好 `--watch` 线程切换与端口重试。
4. **清零全部 Phase 0 P0 Bug**：`downloadFile` 目录沙盒校验、`DoExec` 引号/异步读写防死锁/编码与真实超时强杀、`HiddenDesktop` token 改 stdin、`AgyChildSessionHost` `RecreateHandle` 顺序与超时必登出、`mcp_server` 畸形 JSON 容错、`cleanup_agent_env.ps1` 精准匹配用户名并清理 `Win32_UserProfile` 与 `%TEMP%`。

### M2：隔离 Computer 后端（A + B 分步推进）
- **优先落地 方案 A（AppContainer + JobObject）**：作为零重启、~10 MB 开销的轻量隔离执行器，嵌套运行于 Child Session 内，支持零网络、独立任务沙盒目录注入与导出、硬内存上限、任务结束瞬杀进程并销毁 Profile。
- **方案 B（Windows Sandbox）暂不开启**：预留同一 `ComputerBackend` 扩展点；后续若需启用内核级恶意样本隔离，设计为与活跃 Child Session 互斥（拉起 Sandbox 前自动 `logoff` 释放 ~1.5 GB RAM）。

### M3：任务级路由与捕获/预览轻量落地
- **任务级自动/手动路由**（首期不做任务中途热迁移）：
  - 轻量并行网页任务 → 引入 **Playwright** 轻量通道
  - 完整 Windows 原生桌面任务 → `ChildSessionBackend`
  - 不可信程序/脚本 → M2 隔离执行器
- **图形捕获与预览优化**：保留 `BitBlt`（不引入 DXGI），合入去 `Thread.Sleep(25)` + 消除双重 PNG 编码 + 可选 JPEG Q85/缩放 + `PerMonitorV2` DPI，并优化预览静默状态管理。

### M4：联调与回归
- 补齐多 `computer_id` 管理、空闲与低内存回收、`360tray` 延迟登出、AppContainer 隔离销毁与 360 兼容回归测试，使用 `experiments/phase0_baseline/measure_baseline.py` 刷新最终性能对比表。

---

## 七、 Phase 0 前置收尾与宿主机残留清单

- **已清理**：
  - `%TEMP%\agy_*` 共 9 个残留文件已删除（含 v1 明文密码 `agy_child_cfg_34ebf890eaf0.json` 与 7 个 `agy_child_state_*.json` + 1 个 `.launcher.log`）。
  - `experiments/exp1_hidden_desktop/edge_profile*`（`edge_profile`、`edge_profile_b`、`edge_profile_c`）冗余缓存已全部删除（共 1,891 项，60.06 MB）。
- **已保留（现役持久化账号 Profile）**：
  - `C:\Users\AgyDesktopAgent.<HOSTNAME>.005`（`SID=S-1-5-21-<SID>`，对应当前活跃标准用户 `AgyDesktopAgent`，`Loaded=False`），供 M1 直接复用。
- **待宿主机下次重启后安全回收的 18 个 `Loaded=True` 孤儿 Profile（均已无对应本地用户，当前因注册表配置单元仍在挂载中未强删）**：
  - `C:\Users\AgyDesktopAgent` ~ `.<HOSTNAME>.004`（共 7 个）
  - `C:\Users\AgyStdProbe`（1 个）
  - `C:\Users\AgyV1Test` ~ `.<HOSTNAME>.000`（共 3 个）
  - `C:\Users\AgyTempTest` ~ `.<HOSTNAME>.004`（共 7 个）
  - 重启后一键安全回收命令（仅删除无对应本地用户且 `Loaded=False` 的孤儿 Profile）：
    ```powershell
    $active = @(Get-LocalUser | ForEach-Object { $_.SID.Value })
    Get-CimInstance Win32_UserProfile | Where-Object { $_.LocalPath -match '\\Agy' -and -not $_.Loaded -and ($active -notcontains $_.SID) } | Remove-CimInstance
    ```
