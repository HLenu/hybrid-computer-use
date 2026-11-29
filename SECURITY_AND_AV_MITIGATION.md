# 安全工具 / 杀软 / EDR 拦截风险审计与工程解决方案

本文基于在当前 Windows 11 宿主环境（实测运行 **360安全卫士 / `ZhuDongFangYu.exe` 主动防御 / `360EntMsgCenter.exe` 企业安全云**，并覆盖 **火绒 HIPS、Windows Defender ASR / SmartScreen、企业 EDR**）上的真实实验证据编写，逐项记录当前虚拟桌面 Computer Use 链路中会被安全工具拦截的行为、底层原因，以及已在 v2 中落地的合规工程解法。

---

## 一、 宿主环境实证观测（真实发生的拦截）

在本次研发实验中，当前宿主活跃安全组件如下（`Get-CimInstance SecurityCenter2` + `Get-Process` 实测）：
- **360安全卫士 + 主动防御 + 360企业安全云**：`360tray.exe`、`ZhuDongFangYu.exe`、`360EntMsgCenter.exe`、`360LogCenter.exe`
- **实测触发记录**：使用 `csc.exe` 现场编译 12.8 KB 无签名、无 `AssemblyInfo`、无 `app.manifest` 的极小 PE 文件（`ProbeStdChild.exe`）后立即调用 `CreateProcessW`，触发 360 文件过滤驱动（`360FsFlt` / 云查杀 QVM）实时扫描锁与拦截，返回 `Win32 Error 5 (ERROR_ACCESS_DENIED)`，持续约 1–3 秒；而补充完整元数据与预编译后从常规目录启动可正常放行。

---

## 二、 风险行为全景审计表（v1 原型 -> v2 治理状态）

| 风险排名 | v1 原型中的高危行为 | 涉及文件 / API / CLI | MITRE ATT&CK | 360 / 火绒 / Defender / EDR 判定逻辑 | 拦截概率 | v2 工程改造状态 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **1 (Critical)** | **运行时动态创建用户并加入 `Administrators`** | `child_session_backend.py`: `powershell New-LocalUser` + `Add-LocalGroupMember Administrators` | `T1136.001` 本地后门账户<br>`T1098` 账户提权 | 360 主动防御、火绒 HIPS 强拦截 SAM/NetAPI 提权操作，直接弹窗或阻断 | **95%–100%** | **已根除**：改为一次性安装脚本创建**最小权限标准用户**（仅 `Users` + `Remote Desktop Users`，**严禁** `Administrators`），运行时零账号操作 |
| **2 (Critical)** | **运行时 `schtasks /Create /RU SYSTEM` + 跨会话 Token 复制** | `AgyChildSessionHost.cs` + `AgySessionLauncher.cs`: `schtasks /RU SYSTEM` -> `WTSQueryUserToken` -> `DuplicateTokenEx` -> `CreateProcessAsUser` | `T1053.005` 计划任务持久化<br>`T1134.001/002` 令牌窃取与跨会话注入 | 360 拦截运行时创建 `SYSTEM` 计划任务；Defender ASR / 企业 EDR 将 `WTSQueryUserToken + CreateProcessAsUser` 标记为高危提权/会话劫持 | **90%+** | **已根除**：改为安装期一次性注册**非 SYSTEM** `AtLogOn` 任务（主体为 `AgyDesktopAgent` 本人，`RunLevel=Limited`），登录时自动拉起 `--watch` 常驻监听，**运行时零 `schtasks`、零 `SYSTEM`、零 Token 复制** |
| **3 (High)** | **隐藏桌面 `CreateDesktopW` + `PrintWindow` + `PostMessage`（HVNC 指纹）** | `AgyHiddenDesktopAgent.cs`: `CreateDesktopW` + `SetThreadDesktop` + `PrintWindow` + `PostMessageW` | `T1113` 屏幕窃取<br>`T1056.002` GUI 输入捕获 | 典型 **HVNC (Hidden VNC)** 恶意远控行为特征组合；360 QVM 与火绒对后台无界面桌面创建及离屏窗口抓取高度敏感 | **70%–80%** | **架构规避**：生产默认路线收敛至 `ChildSessionBackend`（标准 Windows RDP 会话）；`HiddenDesktopBackend` 仅作为轻量开发/受限 PoC 备用，企业严格环境提供 Sandbox/VM 降级 |
| **4 (High)** | **极小（<50KB）无签名、无元数据的 `csc.exe` 裸 PE** | `native\build.ps1` 输出的 `bin\*.exe` | `T1027` / `T1218` 代理编译执行 | 360 QVM 机器学习引擎极易将“体积小 + 无签名 + 无版本资源 + 无 Manifest”的 .NET PE 误报为 `HEUR/QVM.Malware.Gen`；SmartScreen 拦截未知发布者 | **60%–70%** | **部分已落 + 发布期根治**：v2 已统一增加 `CommonAssemblyInfo.cs`（完整 Win32 版本元数据）、`app.manifest`（`asInvoker` + Win10/11 GUID + DPI）、`/platform:x64`；商业发布需配合 EV 代码签名 + 360 开放平台认证 |
| **5 (Medium)** | **`SendInput` + `AttachThreadInput` + `BitBlt` + 本机 TCP 监听** | `AgySessionAgent.cs`: `SendInput`, `AttachThreadInput`, `BitBlt`, `TcpListener(127.0.0.1)` | `T1056.001` 键鼠注入<br>`T1113` 截屏 | 常规标准权限应用通常放行；受 UIPI 保护的高权限/网银/杀软窗口天然拦截 `SendInput`（符合最小权限安全预期）；未绑 `Loopback` 端口会弹防火墙提示 | **20%–30%** | **已加固**：严格绑定 `127.0.0.1` + 每次连接 128-bit 随机 Bearer Token；Agent 自身以标准用户 `Medium` 完整性运行，天然不具备越权操控杀软/高权限窗口能力；商业版可进一步升级为 **RDP DVC** 彻底取消 TCP 端口 |
| **6 (Low/Audit)** | **明文密码落盘在 `%TEMP%\agy_child_cfg_*.json`** | v1 `child_session_backend.py` 临时 JSON 配置文件 | `T1552.001` 文件明文凭据 | 不触发实时阻断，但属于安全红线，会被 EDR 凭据扫描或合规审计标红 | **审计必报** | **已根除**：安装期使用 **Windows DPAPI (`ProtectedData`, `CurrentUser`)** 加密存入 `%LOCALAPPDATA%\AgyComputer\agent_cred.dpapi`，运行时 Python 调用 `CryptUnprotectData` 解密后经**匿名 `stdin` 管道**传给 `AgyChildSessionHost.exe`，密码全程不落盘 |

---

## 三、 核心机制对比：为什么选“非 SYSTEM `AtLogOn` + DPAPI + `stdin`”？

针对最核心的“如何在隔离 Session 内启动 `AgySessionAgent.exe`”问题，对比 4 种合法机制：

| 方案 | 运行时是否调用 `schtasks` | 是否需要 `SYSTEM` / Token 复制 | 360 / 火绒 / EDR 摩擦度 | 适用阶段 |
| :--- | :--- | :--- | :--- | :--- |
| v1 临时 `schtasks /RU SYSTEM` + `WTSQueryUserToken` | 是（每次启动） | 是 | **极高（必报/弹窗）** | 已淘汰（仅保留 `launch_mode="legacy"` 兼容） |
| 写入 `HKCU\Run` / `Startup` 文件夹 | 否 | 否 | **较高**（360/火绒强监控自启动目录与 Run 键，且启动晚于 Explorer 初始化） | 不推荐 |
| **v2 一次性非 SYSTEM `AtLogOn` 任务（`RunLevel=Limited`）+ `--watch` 热重连** | **否（零调用）** | **否（零 SYSTEM）** | **极低**（安装期执行一次，运行时纯标准用户态进程，实测 Session 25 2s 进入 `WinSta0\Default` + `BitBlt=True`，热重连 ~1s） | **开源 / 开发 / 个人版首选（v2 已落地）** |
| 签名 Windows Service + **RDP DVC（Dynamic Virtual Channel）** | 否 | 需 Service（或配合 `AtLogOn` 启动会话端，DVC 承载通信） | **企业最规范**（类似 UiPath Robot / Power Automate，零本机 TCP 端口、零防火墙提示） | **商业正式发行版终态** |

> [!NOTE]
> 关于 **RDP DVC (`WTSVirtualChannelOpenEx`)** 的常见误区：DVC 解决的是**通信传输通道**（替代 `127.0.0.1` TCP Socket，免除防火墙/端口扫描暴露），但它仍然需要会话内有一个合法启动的进程调用 `WTSVirtualChannelOpenEx`。因此商业版最佳实践是 **“签名安装器注册标准用户 + `AtLogOn`/签名服务启动会话内进程 + DVC 通道通信”**。

---

## 四、 v1 vs v2 运行时系统调用对比（显著降低安全面）

| 运行时行为（每次 `computer_create`） | v1 原型 | v2（当前实现） |
| :--- | :--- | :--- |
| 启动 `powershell.exe` | 是（查/建用户、加管理员） | **否（0 次）** |
| 启动 `schtasks.exe /Create /RU SYSTEM` | 是 | **否（0 次）** |
| 调用 `WTSQueryUserToken` / `DuplicateTokenEx` / `CreateProcessAsUser` | 是 | **否（0 次）** |
| Agent 账户属于 `Administrators` | 是（高风险） | **否（仅 `Users` + `Remote Desktop Users`，`Medium` 完整性）** |
| 密码以明文写入 `%TEMP%\*.json` | 是 | **否（DPAPI 静态加密 + 匿名 `stdin` 管道内存传递）** |
| 运行时需管理员提权（UAC） | 是 | **否（`fDenyChildConnections=0` 在安装期持久化，运行时纯标准用户可直连）** |
| PE 版本信息与 Win32 Manifest | 无 | **完整 `AssemblyInfo` + `app.manifest` (`asInvoker`, Win11 GUID, DPI)** |

---

## 五、 杀软 / 企业 EDR 落地合规指引

### 1. 360 安全卫士 / 360 企业安全云 / 火绒
- **开发与 PoC 阶段（本机）**：
  - 先一次性运行 `scripts\setup_agent_env.ps1`（如 360 弹窗提示创建标准用户或计划任务，点“允许”一次，此后日常运行不再触发）。
  - 在 360 安全卫士“木马查杀 -> 信任区”或火绒“安全设置 -> 信任区”添加项目 `bin\` 目录，可避免重新编译 `csc.exe` 后的 1–3 秒 `360FsFlt` 扫描锁（`err=5`）与 QVM 启发式误杀。
- **正式商业发布阶段**：
  - 使用 **EV / OV 代码签名证书**（如 Azure Trusted Signing）对所有 `.exe`/`.dll` 及安装器进行 SHA-256 双时间戳签名，建立 SmartScreen 与杀软白名单信誉。
  - 通过 **360 开放平台软件安全认证** 与 **火绒开发者误报申诉通道** 提交已签名发布包，提前入库云白名单。

### 2. 企业 EDR（Defender for Endpoint / CrowdStrike / 奇安信天擎）基线
- **固定受控安装路径**：正式版安装到 `%ProgramFiles%\Antigravity\ComputerUse\`（ACL 仅 `SYSTEM`/`Administrators` 可写，防止 DLL 劫持告警）。
- **清晰进程树**：所有子进程由固定的已签名宿主进程拉起，运行时零 `powershell.exe` / `cmd.exe` 跳板（仅当模型显式调用 `computer_exec` 时才在隔离标准用户会话内执行命令）。
- **基于证书主体加白**：指导企业 IT/SOC 按代码签名证书 Subject + 公钥指纹配置 AppLocker / WDAC / EDR 规则，而非易变的文件哈希。

### 3. 强管控企业环境的架构降级策略
以下环境若策略禁止 Child Session（如域控 GPO 强制禁用所有本地账号创建、禁止本地回环 RDP，或涉密金融网禁止任何虚拟通道）：
- 通过上层统一的 `ComputerBackend` 抽象，无缝切换至 **Windows Sandbox** / **Hyper-V VM** 后端（长期等待微软公开支持 GUI 的原生 **`Windows.AI.IsolationSession`** 后接入为同一 `ComputerBackend` 实现）。

### 4. 严禁触碰的反模式（Anti-Patterns）
| 反模式 | 后果 |
| :--- | :--- |
| **加壳 / 强混淆（UPX / VMP / Themida）** | 高熵值直接触发 QVM/EDR 恶意装载器（Dropper/Packer）拦截，适得其反 |
| **修改 / Patch `termsrv.dll`（RDP Wrapper 类）** | 破坏系统文件完整性（SFC/WRP），直接触发 Defender/EDR 篡改系统核心二进制高危告警 |
| **运行时释放 `.exe` 到 `%TEMP%` / `%APPDATA%`** | 典型木马 Dropper 特征，EDR 行为监控会直接隔离拦截 |
| **试图修改/关闭杀软服务或 Tamper Protection** | 触发防篡改最高级告警，企业网直接断网隔离 |
| **将 Agent 账号加入 `Administrators`** | 违背最小权限原则，一旦模型误操作将对宿主系统造成不可逆破坏 |
