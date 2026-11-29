<div align="center">

# hybrid-computer-use

**给 AI Agent 一台独立的 Windows 电脑 —— 不抢你的鼠标、键盘和焦点。**

[English](README.md) | 简体中文

![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4?logo=windows&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![MCP Server](https://img.shields.io/badge/MCP-Server-8A2BE2)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)
![Release](https://img.shields.io/badge/release-v0.3.0-blue)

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

两层隔离，按任务选择（`computer_create` 的 `backend` 参数）：

- **`child_session`** —— 为专用最小权限用户开启完整的第二个 Windows 会话：真实 `SendInput`、UI Automation、菜单、拖拽、GPU/Chromium、实时预览、人工“接管”。
- **`sandbox`** —— 无头 AppContainer + JobObject，用于不可信 CLI/脚本/压缩包。无需重启、不占用 Child Session、可多实例并行。
- `hidden_desktop` —— 瞬时 `CreateDesktopW` 桌面，用于廉价 GUI 探测（仅 PostMessage/UIA）。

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
| Child Session 热重连 | **9–27 ms**（最新一轮 23 ms），状态与已开应用完整保留（Phase 0 基线 49 ms） | M1 / M2 报告 |
| Child Session 冷启 | 复用 Profile 15.7–17.8 s（全新 Profile 43.5 s） | Phase 0 / M1 / M2 |
| `ping` RTT | P50 **2.46 ms**（基线 31.4 ms，-92%） | M1 §2.4 |
| `screenshot(base64=False)` | P50 26.9–42.7 ms（基线 62.4 ms） | M1 §2.4 |
| Child Session 内存 | 存活期约 1.53–1.64 GB 私有提交 + ~287 MB VRAM | Phase 0 §2.1 |
| 低内存自动回收 | 命中 1536 MB 阈值，7.0 s 登出；可用内存 **1353.5 → 2598.1 MB**（+1.22 GB） | M1 §2.3 |
| 沙盒 创建 / exec / 销毁 | **203 ms** / 55 ms / 213 ms（AppContainer Profile 20 ms） | M2 §2.2 |
| 沙盒内存 | 空闲 **0 MB**，峰值 **7.61 MB** | M2 §2.2 |
| 逃逸测试 | **9/9 全部阻断**：宿主机用户目录与密文件、兄弟沙盒、写 `ProgramData`/`Windows\Temp`、外网、回环；junction/symlink 攻击 10/10 阻断 | M2 §2.2 |
| 资源炸弹 | 内存炸弹 105 ms 强杀、Fork 炸弹 359 ms、超时 1.84 s 强杀；进程/Profile/目录残留均为 0 | M2 §2.2 |
| 宿主机干扰 | GUI 自动化期间前台窗口句柄保持不变 | M1 / M2 |

原始结果 JSON 含宿主机快照，故未公开；运行 `tests/` 可在本机重新生成。

## 快速开始

要求：Windows 10/11 x64（`child_session` 需 **Pro / Enterprise / LTSC**），Python 3.10+。开发与验证环境为 Windows 11 IoT 企业版 LTSC。

```powershell
git clone https://github.com/HLenu/hybrid-computer-use.git
cd hybrid-computer-use
.\native\build.ps1        # 1. 用 Windows 自带的 .NET Framework csc.exe 从源码编译 bin\*.exe
pip install -e .          # 2. 必须使用可编辑安装
```

- **为什么本地编译？** 辅助程序是体积很小的无签名 .NET 可执行文件，直接分发会触发 SmartScreen / 杀软误报，也要求你信任不透明的二进制。仓库只发布源码：几秒即可编译，并可审计 `native\*.cs`。
- **为什么必须 `pip install -e .`？** Python 包按仓库相对路径（`<repo>\bin`）查找原生程序；非可编辑安装会把包复制走，导致找不到 `bin\`。
- 第 3 步：在 MCP 客户端中注册（见下）。`sandbox` 立即可用；使用 `child_session` 需在**管理员** PowerShell 中**一次性**执行 `.\scripts\setup_agent_env.ps1`（创建标准非管理员用户 `AgyDesktopAgent`，可用 `.\scripts\cleanup_agent_env.ps1` 完整回滚）。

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

调优环境变量：`AGY_IDLE_TIMEOUT_SEC`（300）、`AGY_LOW_MEMORY_MB`（1536）、`AGY_LOW_MEMORY_IDLE_SEC`（15）、`AGY_MIN_SESSION_AGE_SEC`（15）、`AGY_LOGOFF_TIMEOUT_SEC`（20）、`AGY_REAPER_INTERVAL_SEC`（5）。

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

`sandbox` 支持 `exec`、上传/下载、状态、暂停/恢复与池工具；所有 GUI 工具会快速报错。详见 [`SKILL.md`](SKILL.md)。

## 安全模型

- 运行期无需 SYSTEM、无需创建计划任务、无需管理员权限；Agent 用户为标准用户，绝不加入 `Administrators`；凭据由 DPAPI 保护。
- 沙盒：每实例独立 AppContainer SID、保护型 DACL（无继承 ACE）、放行前校验进程 Token、JobObject 内存/进程限额、净化环境变量、TOCTOU 安全的文件传输、崩溃孤儿回收。
- 杀软（360 / 火绒 / Defender）说明与威胁表：[`SECURITY_AND_AV_MITIGATION.md`](SECURITY_AND_AV_MITIGATION.md)；设计细节：[`ARCHITECTURE.md`](ARCHITECTURE.md)。

## 已知边界与路线图

- 同一时刻只能有 **1 个**活跃 Child Session，存活期约占 1.5 GB 内存。
- `sandbox` 为无头模式、与宿主机共享内核（非虚拟机），且无法运行 **.NET Framework 4.x** 程序（返回 `runtimeIncompatible`，状态码 `0x8007045A`）。
- 后端需手动选择（由 `SKILL.md` 指引）。
- **M3（计划）**：轻量并发 Playwright Web 后端、自动任务路由、JPEG/缩放截图编码（base64 截图的 PNG 编码目前约 95 ms）与 DPI 处理。
- `tests/` 为会创建会话与沙盒的真机回归套件，并非 CI 测试。

## 许可证

[MIT](LICENSE) © HLenu
