<div align="center">

# hybrid-computer-use

**给 AI Agent 一台独立的 Windows 电脑 —— 不抢你的鼠标、键盘和焦点。**

[English](README.md) | 简体中文

![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4?logo=windows&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![MCP Server](https://img.shields.io/badge/MCP-Server-8A2BE2)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)
![Release](https://img.shields.io/badge/release-v0.5.0-blue)

</div>

最初为 **[Antigravity](https://antigravity.google)（`agy`）** 打造；同时是标准 **MCP Server**（stdio JSON-RPC，零 Python 依赖，25 个工具）和 **Agent Skill**（[`SKILL.md`](SKILL.md)），兼容 Claude Desktop、Cursor、Codex 等所有 MCP 客户端。

## 为什么做这个项目

| | 传统方案 | hybrid-computer-use |
| :--- | :--- | :--- |
| 宿主机输入 | 直接操控你的真实桌面，期间无法正常工作 | 独立 Windows 会话 / 桌面 / AppContainer，宿主机光标与焦点不受干扰（实测前台窗口句柄不变） |
| 资源占用 | 常驻虚拟机或容器（数 GB 内存） | Child Session 空闲或低内存时自动回收；沙盒空闲 **0 MB** |
| 适配 16 GB 宿主机 | 虚拟机 + 浏览器 + IDE 争抢内存 | 低内存时自动回收，释放约 1.2–1.4 GB |
| 不可信代码 | 以你的用户权限运行 | AppContainer + JobObject：默认无网络、内存/进程硬限额、独占工作区 |
| 部署 | 需要 Hypervisor、镜像、授权 | 用系统自带 `csc.exe` 从源码编译约 5 个小型辅助程序 |

隔离层支持显式指定，或通过 `computer_create` 的 `backend="auto"` 自动路由（`task_hint`、`requires_gui`、`untrusted`、`needs_preview`、`needs_full_gui`；`untrusted=true` 绝不会回退到 `hidden_desktop`）：

- **`child_session`** —— 为专用最小权限用户开启完整的第二个 Windows 会话：真实 `SendInput`、UI Automation、菜单、拖拽、GPU/Chromium、实时预览、静默让渡式人工“接管”。
- **`sandbox`** —— 无头 AppContainer + JobObject，用于不可信 CLI/脚本/压缩包。无需重启、不占用 Child Session、可多实例并行。
- **`hidden_desktop`** —— 瞬时 `CreateDesktopW` 桌面，用于廉价 GUI 探测（仅 PostMessage/UIA）。

## 架构

```mermaid
flowchart TD
    C["MCP Client / Agent<br/>(Antigravity, Claude Desktop, Cursor, Codex)"] -->|"JSON-RPC over stdio"| S["mcp_server.py<br/>25 个工具"]
    S --> M["ComputerManager<br/>computer_id 注册表、空闲/低内存回收、孤儿清理"]
    M -->|"最多 1 个活跃"| CS["Child Session 后端<br/>独立 Windows 会话<br/>标准用户，零 SYSTEM"]
    M -->|"N 个实例，不占会话槽位"| SB["Sandbox 后端<br/>AppContainer + JobObject<br/>无头"]
    M -.->|"可选"| HD["Hidden Desktop 后端"]
    CS --> H["AgyChildSessionHost / AgySessionAgent<br/>GUI、UIA、SendInput、截图"]
    SB --> R["AgySandboxRunner<br/>provision / exec / cleanup / gc"]
    subgraph B1["隔离边界 1：Windows 会话 + ACL 工作区"]
      H
    end
    subgraph B2["隔离边界 2：AppContainer SID + Job 限额 + 独占 DACL"]
      R
    end
```

## 实测性能

以下均为 [`docs/`](docs) 中的真机实测数据（Windows 11 IoT 企业版 LTSC，Ryzen 7 7800X3D，16 GB 内存且测试期间仅约 2 GB 空闲，360 安全卫士 + Defender 在线）。

| 项目 | 结果 | 来源 |
| :--- | :--- | :--- |
| Child Session 热重连 | **9–27 ms**（v0.4.0 最新实测 24 ms），状态与已开应用完整保留（Phase 0 基线 49 ms） | M1 / M2 / v0.4.0 |
| Child Session 冷启 | 复用 Profile 15.7–18.9 s（全新 Profile 43.5 s） | Phase 0 / M1 / M2 / v0.4.0 |
| `ping` RTT（持久 TCP 连接池） | Child Session P50 **0.09–0.12 ms**（P95 0.16–0.18 ms；v0.3.0: 2.46 ms，Phase 0: 31.4 ms）；`hidden_desktop` P50 **0.09 ms**（P95 0.17 ms） | v0.4.0 |
| `inspectUI`（27 个元素，`CacheRequest`） | P50 **5.6–12.0 ms** | v0.4.0 |
| `screenshot`（Child Session 1280×800 base64） | PNG P50 **63.8 ms**（556 KB b64）→ **JPEG Q75 P50 31.6 ms**（95 KB b64，体积 -83%，提速 2×）；`scale=0.75` JPEG Q75 **59 KB b64**（-89%） | v0.4.0 |
| `observe`（Child Session 窗口 + UIA + base64） | PNG P50 **64.0 ms** → **JPEG Q75 P50 30.7 ms**（提速 2.1×）；`hidden_desktop` P50 **45.3 ms** | v0.4.0 |
| Child Session 内存 | 存活期约 1.53–1.64 GB 私有提交 + ~287 MB VRAM | Phase 0 §2.1 |
| 低内存自动回收 | 命中 1536 MB 阈值，7.0 s 登出；可用内存 **1353.5 → 2598.1 MB**（+1.22 GB） | M1 §2.3 |
| 沙盒 创建 / exec / 销毁 | **203 ms** / 55 ms / 213 ms（AppContainer Profile 20 ms） | M2 §2.2 |
| 沙盒内存 | 空闲 **0 MB**，峰值 **7.61 MB** | M2 §2.2 |
| 逃逸测试 | **9/9 全部阻断**：宿主机用户目录与密文件、兄弟沙盒、写 `ProgramData`/`Windows\Temp`、外网、回环；junction/symlink 攻击 10/10 阻断 | M2 §2.2 |
| 资源炸弹 | 内存炸弹 105 ms 强杀、Fork 炸弹 359 ms、超时 1.84 s 强杀；进程/Profile/目录残留均为 0 | M2 §2.2 |
| 宿主机干扰 | GUI 自动化期间前台窗口句柄保持不变 | M1 / M2 |

原始结果 JSON 含宿主机快照，故未公开；运行 `tests/` 可在本机重新生成。

## 快速开始

要求：Windows 10/11 x64（`child_session` 需 **Pro / Enterprise / LTSC**）。开发与验证环境为 Windows 11 IoT 企业版 LTSC。

### 方式 A：一键 GUI 安装包（零前置依赖，推荐）

1. 从 [GitHub Releases](https://github.com/HLenu/hybrid-computer-use/releases) 下载 `HybridComputerUse-v0.5.0-win-x64.zip`，解压后双击 **`Install.cmd`**。
   - **零 Git / Python / pip 依赖：** 内置 Python Software Foundation 官方 Authenticode 签名的 Python 3.12.10 嵌入式运行时与纯标准库 Python 源码，并调用 Windows 自带签名的 `csc.exe` 在本地编译 5 个原生 x64 C# 辅助程序（约 3 秒）。
   - **自动检测并配置客户端与 Skill：** 自动识别并写入 Antigravity（`~/.gemini/config/mcp_config.json`）、Claude Desktop、Cursor、Codex CLI（`~/.codex/config.toml`）和 Claude Code（`~/.claude.json`），同时安装 [`SKILL.md`](SKILL.md)。写入前自动生成 `.bak.*` 备份，并通过 `ReplaceFileW` 完整保留既有 MCP 服务器配置、TOML 注释/格式及 Windows DACL 权限。
   - **自动端到端 `Doctor` 自检与干净卸载：** 安装后自动执行 `Doctor` 校验（5 个二进制文件 + MCP 25 工具 stdio 握手 + 实时 AppContainer 沙盒冒烟测试 + 可选 Child Session ACL 检查）。可通过 **`Uninstall.cmd`** 或 Windows“应用和功能”基于 `install_manifest.json` 干净卸载（仅删除受管文件、保留用户无关文件，并从客户端配置中移除 `agy-windows-computer`）。

### 方式 B：PowerShell 一行命令（SHA-256 校验）

```powershell
irm https://github.com/HLenu/hybrid-computer-use/releases/latest/download/install.ps1 | iex
```

解压前会自动对照 `SHA256SUMS.txt` 校验 SHA-256 哈希值，随后启动安装器。

### 方式 C：开发者安装（源码 / `pip`）

需要 Python 3.10+ 与 Git：

```powershell
git clone https://github.com/HLenu/hybrid-computer-use.git
cd hybrid-computer-use
.\native\build.ps1        # 1. 用 Windows 自带的 .NET Framework csc.exe 从源码编译 bin\*.exe
pip install .             # 2. 标准安装（也支持 `pip install --user .`，或开发用 `pip install -e .`）
```

- **为什么本地编译？** 辅助程序是体积很小的无签名 .NET 可执行文件，直接分发会触发 SmartScreen / 杀软误报，也要求你信任不透明的二进制。仓库只发布源码：几秒即可编译，并可审计 `native\*.cs`。
- **打包与路径解析：** `pip install .`（含 `--user`）会将 `bin\*.exe` 安装到 `share/agy_computer/bin`，并通过分发元数据（`resolve_bin_dir()`）定位，因此脱离仓库根目录也可运行 `agy-computer-mcp`（与 `pip install -e .` 相同）。可选环境变量覆盖：`AGY_COMPUTER_BIN_DIR`。
- **命令行安装工具：** 可使用 `python -m agy_computer.installer_cli {detect|configure|unconfigure|doctor}` 在命令行下检测、配置、卸载或自检 MCP 客户端与二进制。
- 第 3 步：在 MCP 客户端中注册（见下）。`sandbox` 立即可用；使用 `child_session` 需在**管理员** PowerShell 中**一次性**执行 `.\scripts\setup_agent_env.ps1`（创建标准非管理员用户 `AgyDesktopAgent`，可用 `.\scripts\cleanup_agent_env.ps1` 完整回滚）。
  - **管理员目录保护与异账号 UAC 提权：** `setup_agent_env.ps1` 会将 `setup_agent_env.ps1`、`cleanup_agent_env.ps1` 和 `AgySessionAgent.exe` 暂存至独立的仅管理员可写目录 `C:\ProgramData\AgyComputerAdmin\`（含祖先路径 ACL 校验），并支持 `-HostUserSid` 参数——普通用户使用其他管理员账号通过 UAC 提权时，仍能将宿主机 ACL 与 `CurrentUser` DPAPI 凭据正确绑定到本人账户。
- **从 v0.3.0 升级：** 请在管理员 PowerShell 中重新运行一次 `.\scripts\setup_agent_env.ps1`，使 `sessions\` 与 `sandbox\` 对 `AgyDesktopAgent` 完成 ACL 封闭隔离（持久化 `controlToken` 前会强制校验此项）。

### 轻量级 Child Session（v0.5.0）

- **`AgyChildSessionHost.exe` 默认开启 `rdpSlim`**（可通过 `AGY_CHILD_RDP_SLIM=0` 关闭；支持 `AGY_CHILD_COLOR_DEPTH=16|24|32` 调整色深，默认 `32`）：禁用壁纸、主题、动画及未使用的 RDP 设备/音频/位图重定向通道。实测宿主机 Host 私有内存降低 **-79%**（265.6 MB → 55.3 MB）、Host 显存降低 **-100%**（121 MB → 0 MB）、冷启动 Ready 耗时缩短约 8 秒，且零兼容性损失。
- **可选 `-MinimalShell`（无 Explorer 桌面会话）：** 向 `scripts\setup_agent_env.ps1` 传入 `-MinimalShell`（或在 GUI 安装器中勾选 *Minimal Shell*），即可为 `AgyDesktopAgent` 设置按用户的 `HKCU\...\Winlogon\Shell` 并将系统级 `IniFileMapping\system.ini\boot\Shell` 切换为 `USR:`。未配置自定义系统/用户级 Shell 的普通 Windows 账户仍默认使用 Explorer（若机器上存在自定义系统 Shell 或其他账户自定义 `HKCU\...\Winlogon\Shell` 则可能受影响，运行 `cleanup_agent_env.ps1` 可干净恢复原值）。实测 Child Session 总内存降低 **-54% 至 -60%**（降至约 599–683 MB），总显存降低 **-80% 至 -84%**（降至约 45–50 MB）。详见 [`docs/minimal_shell_poc_report.md`](docs/minimal_shell_poc_report.md)。

## 接入客户端

**Antigravity** —— 在 *Manage MCP Servers*（原始配置）中添加下方 JSON。

**通用 MCP 客户端 JSON**（Claude Desktop `claude_desktop_config.json`、Cursor `mcp.json` 等）：

```json
{
  "mcpServers": {
    "agy-windows-computer": {
      "command": "agy-computer-mcp",
      "env": { "AGY_COMPUTER_BACKEND": "child_session" }
    }
  }
}
```

若 `agy-computer-mcp` 不在 `PATH`，改用 `"command": "C:\\path\\to\\python.exe", "args": ["-m", "agy_computer.mcp_server"]`。

**Codex**（`~/.codex/config.toml`）：

```toml
[mcp_servers.agy-windows-computer]
command = "agy-computer-mcp"
```

**Agent Skill** —— 将 [`SKILL.md`](SKILL.md) 复制到 Agent 的 skills 目录（如 `<skills-dir>/hybrid-computer-use/SKILL.md`），Agent 即可据此选择后端并正确调用全部工具。

调优环境变量：`AGY_COMPUTER_BACKEND`（`child_session` | `sandbox` | `hidden_desktop` | `auto`）、`AGY_COMPUTER_BIN_DIR`、`AGY_CHILD_RDP_SLIM`（默认 `1`，设 `0` 关闭）、`AGY_CHILD_COLOR_DEPTH`（`16|24|32`，默认 `32`）、`AGY_IDLE_TIMEOUT_SEC`（300）、`AGY_WARM_IDLE_TIMEOUT_SEC`、`AGY_LOW_MEMORY_MB`（1536）、`AGY_LOW_MEMORY_IDLE_SEC`（15）、`AGY_MIN_SESSION_AGE_SEC`（15）、`AGY_LOGOFF_TIMEOUT_SEC`（20）、`AGY_REAPER_INTERVAL_SEC`（5）、`AGY_MCP_PRETTY_JSON`（设为 `1` 输出缩进 JSON；默认紧凑输出）。

## 25 个工具速查

除两个池管理工具外，均支持可选 `computer_id`（默认 `"default"`）。

| 分组 | 工具 |
| :--- | :--- |
| 生命周期 | `computer_create`、`computer_destroy`、`computer_status` |
| 池管理 | `computer_list`、`computer_reclaim` |
| 感知 | `computer_observe`、`computer_screenshot`、`computer_list_windows`、`computer_inspect_ui` |
| 语义操作 | `computer_invoke`、`computer_set_value` |
| 坐标输入 | `computer_click`、`computer_double_click`、`computer_move`、`computer_drag`、`computer_scroll`、`computer_type`、`computer_key` |
| 进程与文件 | `computer_launch`、`computer_exec`、`computer_upload_file`、`computer_download_file` |
| 控制 | `computer_pause`、`computer_resume`、`computer_preview` |

`sandbox` 支持 `exec`、上传/下载、状态、暂停/恢复与池工具；所有 GUI 工具会快速报错。v0.4.0 核心能力：

- **自动路由与工作区交接：** `computer_create` 支持 `backend="auto"`（`task_hint`、`requires_gui`、`untrusted`、`needs_preview`、`needs_full_gui`），并支持 `source_computer_id` + `copy_files` 在支持传输的后端之间（`sandbox` ↔ `child_session`）安全传递已校验的常规文件。
- **高速感知与带代数标记的引用：** `computer_observe` 与 `computer_screenshot` 支持 `image_format`（MCP 默认 `"jpeg"`，可选 `"png"`）、`image_quality`（10–100，默认 75）与 `image_scale`（0.25–1.0，默认 1.0）；非标注模式 `computer_observe` 并行执行截图与 `CacheRequest` 批量预取 UIA 树。`computer_observe` / `computer_inspect_ui` 返回带 `uiGeneration` 标记的 `e1@N..eK@N` 引用；`computer_invoke` / `computer_set_value` 支持可选 `ui_generation` 并对过期或无代数标记的引用快速失败。
- **有界 `computer_exec`：** 支持 `max_output_bytes`（每流默认 2 MB；返回 `stdoutTruncated`/`stderrTruncated`）；原生 GUI Agent 通过 `CreateProcessW(CREATE_SUSPENDED)` + `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` + `JobObject(KILL_ON_JOB_CLOSE)` 隔离进程树。

详见 [`SKILL.md`](SKILL.md)。

## 安全与并发模型

- 运行期无需 SYSTEM、无需创建计划任务、无需管理员权限；Agent 用户为标准用户，绝不加入 `Administrators`；凭据由 DPAPI 保护。
- **RPC 与 ACL 加固：** 零 TOCTOU 的 `:0` 端口 `agentReady` 握手（Nonce 绑定）、`ControlToken`（仅宿主机）与 `AgentToken`（会话级）分离及常量时间比对、有界 RPC 帧与连接数上限。`setup_agent_env.ps1` 将 `sessions\` 与 `sandbox\` 封闭为仅 SYSTEM/Admins/宿主机可见，`SharedRoot` 对 `AgyDesktopAgent` 仅授予非继承 RX 权限，仅 `workspace\` 授予 Modify。
- **静默让渡式人工接管与回收保护：** 宿主机先获取接管租约并等待活跃 GUI 输入（含可中止拖拽）静默后再开启交互；Reaper 与 `evict_idle` 保护 `human_take_control`、`preview_paused`、`active_input` 与 `active_background_exec`。
- **TOCTOU 安全传输与 MCP 并发：** 工作区文件传输针对工作区根目录 junction/重解析点锚定校验、上传时锁定目录句柄并检测硬链接。MCP Server 强制二进制 UTF-8 stdio、控制/工作双线程池、带代数绑定的单 `computer_id` FIFO 队列及 JSON-RPC 2.0 `notifications/cancelled`。
- 沙盒：每实例独立 AppContainer SID、保护型 DACL（无继承 ACE）、放行前校验进程 Token、JobObject 内存/进程限额、净化环境变量、TOCTOU 安全的文件传输、崩溃孤儿回收。
- 杀软（360 / 火绒 / Defender）说明与威胁表：[`SECURITY_AND_AV_MITIGATION.md`](SECURITY_AND_AV_MITIGATION.md)；设计细节：[`ARCHITECTURE.md`](ARCHITECTURE.md)。

## 已知边界与路线图

- 同一时刻只能有 **1 个**活跃 Child Session，存活期约占 1.5 GB 内存。
- `sandbox` 为无头模式、与宿主机共享内核（非虚拟机），且无法运行 **.NET Framework 4.x** 程序（返回 `runtimeIncompatible`，状态码 `0x8007045A`）。
- **CI 与测试：** [`.github/workflows/ci.yml`](.github/workflows/ci.yml) 在 `windows-latest` 上编译全部 5 个二进制、验证仓库外的非可编辑与 `--user` 安装，并运行 `test_router.py` 与 `test_ci_*.py`；`tests/` 下另有真机端到端回归套件。
- **M3+（计划）：** 轻量并发 Playwright Web 后端、多显示器与单显示器 DPI 适配。

## 许可证

[MIT](LICENSE) © HLenu
