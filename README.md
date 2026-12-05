<div align="center">

# hybrid-computer-use

**Give your AI agent its own Windows computer — without stealing your mouse, keyboard or focus.**

English | [简体中文](README_CN.md)

![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4?logo=windows&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![MCP Server](https://img.shields.io/badge/MCP-Server-8A2BE2)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)
![Release](https://img.shields.io/badge/release-v0.5.0-blue)
[![M8ven Score](https://m8ven.ai/badge/mcp/hlenu-hybrid-computer-use-dfgecv?v=60ea0ff6b1d5024d98cf55093f9833c5)](https://m8ven.ai/mcp/hlenu-hybrid-computer-use-dfgecv?s=readme)

</div>

Originally built for **[Antigravity](https://antigravity.google) (`agy`)**, and usable from any MCP client (Claude Desktop, Cursor, Codex, …) as a standard **MCP Server** (JSON-RPC over stdio, zero Python dependencies, 25 tools) and as an **Agent Skill** ([`SKILL.md`](SKILL.md)).

## Why this project

| | Typical approach | hybrid-computer-use |
| :--- | :--- | :--- |
| Host input | Drives your real desktop; you can't work meanwhile | Separate Windows session / desktop / AppContainer; host cursor and focus untouched (verified: foreground handle unchanged) |
| Footprint | Always-on VM or container (GBs of RAM) | Child Session reclaimed when idle or on low host memory; sandbox idles at **0 MB** |
| Fit for a 16 GB host | VM + browser + IDE competes for RAM | Auto-reclaim frees ~1.2–1.4 GB when memory is low |
| Untrusted code | Runs with your user rights | AppContainer + JobObject: no network by default, hard memory/process caps, sealed workspace |
| Setup | Hypervisor, images, licences | Build ~5 small helpers from source with the in-box `csc.exe` |

Isolation layers, chosen explicitly or automatically via `backend="auto"` in `computer_create` (`task_hint`, `requires_gui`, `untrusted`, `needs_preview`, `needs_full_gui`; `untrusted=true` never falls back to `hidden_desktop`):

- **`child_session`** — a full second Windows session for a dedicated least-privilege user: real `SendInput`, UI Automation, menus, drag, GPU/Chromium, live preview, quiesced human "Take Control".
- **`sandbox`** — headless AppContainer + JobObject for untrusted CLI/scripts/archives. No restart, no Child Session, many instances in parallel.
- **`hidden_desktop`** — instant `CreateDesktopW` desktop for cheap GUI probes (PostMessage/UIA only).

## Architecture

```mermaid
flowchart TD
    C["MCP Client / Agent<br/>(Antigravity, Claude Desktop, Cursor, Codex)"] -->|"JSON-RPC over stdio"| S["mcp_server.py<br/>25 tools"]
    S --> M["ComputerManager<br/>computer_id registry, idle / low-memory reclaim, orphan GC"]
    M -->|"max 1 active"| CS["Child Session backend<br/>separate Windows session<br/>standard user, zero SYSTEM"]
    M -->|"N instances, no session slot"| SB["Sandbox backend<br/>AppContainer + JobObject<br/>headless"]
    M -.->|"optional"| HD["Hidden Desktop backend"]
    CS --> H["AgyChildSessionHost / AgySessionAgent<br/>GUI, UIA, SendInput, screenshot"]
    SB --> R["AgySandboxRunner<br/>provision / exec / cleanup / gc"]
    subgraph B1["Isolation boundary 1: Windows session + ACL workspace"]
      H
    end
    subgraph B2["Isolation boundary 2: AppContainer SID + job limits + sealed DACL"]
      R
    end
```

## Measured performance

All numbers are real-machine results from [`docs/`](docs) (Windows 11 IoT Enterprise LTSC, Ryzen 7 7800X3D, 16 GB RAM with only ~2 GB free during tests, 360 Security + Defender online).

| Area | Result | Source |
| :--- | :--- | :--- |
| Child Session hot reconnect | **9–27 ms** (24 ms in latest v0.4.0 run), state and open apps preserved (Phase 0 baseline: 49 ms) | M1 / M2 / v0.4.0 |
| Child Session cold start | 15.7–18.9 s with reused profile (43.5 s for a brand-new profile) | Phase 0 / M1 / M2 / v0.4.0 |
| `ping` RTT (persistent TCP pool) | Child Session P50 **0.09–0.12 ms** (P95 0.16–0.18 ms; v0.3.0: 2.46 ms, Phase 0: 31.4 ms); `hidden_desktop` P50 **0.09 ms** (P95 0.17 ms) | v0.4.0 |
| `inspectUI` (27 elements, `CacheRequest`) | P50 **5.6–12.0 ms** | v0.4.0 |
| `screenshot` (Child Session 1280×800 base64) | PNG P50 **63.8 ms** (556 KB b64) → **JPEG Q75 P50 31.6 ms** (95 KB b64, -83% payload, 2× faster); `scale=0.75` JPEG Q75 **59 KB b64** (-89%) | v0.4.0 |
| `observe` (Child Session windows + UIA + base64) | PNG P50 **64.0 ms** → **JPEG Q75 P50 30.7 ms** (2.1× faster); `hidden_desktop` P50 **45.3 ms** | v0.4.0 |
| Child Session RAM | ~1.53–1.64 GB private commit + ~287 MB VRAM while alive | Phase 0 §2.1 |
| Low-memory auto-reclaim | Triggered at 1536 MB threshold; logoff in 7.0 s; free RAM **1353.5 → 2598.1 MB** (+1.22 GB) | M1 §2.3 |
| Sandbox create / exec / destroy | **203 ms** / 55 ms / 213 ms (AppContainer profile 20 ms) | M2 §2.2 |
| Sandbox memory | Idle **0 MB**, peak **7.61 MB** | M2 §2.2 |
| Escape tests | **9/9 blocked**: host profile and secrets, sibling sandboxes, writes to `ProgramData`/`Windows\Temp`, internet, loopback; junction/symlink attacks 10/10 blocked | M2 §2.2 |
| Resource bombs | Memory bomb killed in 105 ms, fork bomb in 359 ms, timeout kill in 1.84 s; 0 leftover processes/profiles/dirs | M2 §2.2 |
| Host disturbance | Foreground window handle unchanged during GUI automation | M1 / M2 |

Raw result JSON is not published (it contains host snapshots); the test suites in `tests/` regenerate it.

## Quick start

Requirements: Windows 10/11 x64 (**Pro / Enterprise / LTSC** for `child_session`). Developed and verified on Windows 11 IoT Enterprise LTSC.

### Option A: One-Click GUI Installer (Zero Prerequisites)

1. Download `HybridComputerUse-v0.5.0-win-x64.zip` from [GitHub Releases](https://github.com/HLenu/hybrid-computer-use/releases), extract it, and double-click **`Install.cmd`**.
   - **Zero Git / Python / pip prerequisites:** bundles official Python Software Foundation Authenticode-signed Python 3.12.10 Embeddable + pure-stdlib Python source, and compiles the 5 native x64 C# helpers locally (~3 s) via Windows' built-in signed `csc.exe`.
   - **Auto-configures MCP clients & Skill:** detects and updates Antigravity (`~/.gemini/config/mcp_config.json`), Claude Desktop, Cursor, Codex CLI (`~/.codex/config.toml`), and Claude Code (`~/.claude.json`), plus installs [`SKILL.md`](SKILL.md). Creates automatic `.bak.*` backups and preserves existing MCP servers, TOML comments/formatting, and Windows DACLs via `ReplaceFileW`.
   - **Built-in Doctor & Clean Uninstall:** runs an automatic end-to-end `Doctor` check (5 binaries + MCP 25-tool stdio handshake + live AppContainer sandbox smoke + optional Child Session ACL check). Uninstall cleanly via **`Uninstall.cmd`** or Windows *Apps & Features* using `install_manifest.json` (removes only owned files, preserves unrelated user files, and removes `agy-windows-computer` from client configs).

### Option B: PowerShell One-Liner (SHA-256 Verified)

```powershell
irm https://github.com/HLenu/hybrid-computer-use/releases/latest/download/install.ps1 | iex
```

Verifies the bundle's SHA-256 checksum against `SHA256SUMS.txt` before extraction, then launches the installer.

### Option C: Developer Setup (from source / `pip`)

Requires Python 3.10+ and Git:

```powershell
git clone https://github.com/HLenu/hybrid-computer-use.git
cd hybrid-computer-use
.\native\build.ps1        # 1. compile bin\*.exe from source (uses the .NET Framework csc.exe shipped with Windows)
pip install .             # 2. standard install (or `pip install --user .`, or `pip install -e .` for dev)
```

- **Why build locally?** The helpers are small unsigned .NET executables. Distributing unsigned binaries triggers SmartScreen / antivirus false positives and asks you to trust an opaque blob. Source only: compile in seconds and audit `native\*.cs`.
- **Packaging:** `pip install .` (including `--user`) installs `bin\*.exe` into `share/agy_computer/bin` and resolves them via distribution metadata (`resolve_bin_dir()`), so `agy-computer-mcp` works outside the repository root just like `pip install -e .`. Optional override: `AGY_COMPUTER_BIN_DIR`.
- **CLI installer utility:** `python -m agy_computer.installer_cli {detect|configure|unconfigure|doctor}` can inspect, configure, unconfigure, or verify MCP clients and binaries from the command line.
- 3. Register the server in your MCP client (below). `sandbox` works immediately; for `child_session` run **once** from an elevated PowerShell: `.\scripts\setup_agent_env.ps1` (creates a standard, non-admin `AgyDesktopAgent` user; revert with `.\scripts\cleanup_agent_env.ps1`).
  - **Admin-protected elevation & Alternate-Admin UAC:** `setup_agent_env.ps1` stages `setup_agent_env.ps1`, `cleanup_agent_env.ps1`, and `AgySessionAgent.exe` into sibling Admin-only writable `C:\ProgramData\AgyComputerAdmin\` (with ancestor ACL verification) and supports `-HostUserSid` so standard users elevating with an alternate admin account still get host ACLs and `CurrentUser` DPAPI credentials bound to their own account.
- **Upgrading from v0.3.0:** re-run elevated `.\scripts\setup_agent_env.ps1` once so `sessions\` and `sandbox\` are ACL-sealed from `AgyDesktopAgent` (enforced before persisting `controlToken`).

### Lightweight Child Session (v0.5.0)

- **`rdpSlim` enabled by default** in `AgyChildSessionHost.exe` (opt-out via `AGY_CHILD_RDP_SLIM=0`; optional color depth via `AGY_CHILD_COLOR_DEPTH=16|24|32`, default `32`): disables wallpaper, themes, animations, and unused RDP device/audio/bitmap redirection channels. Empirically cuts Host Private RAM by **-79%** (265.6 MB → 55.3 MB), Host VRAM by **-100%** (121 MB → 0 MB), and cold-start Ready time by ~8 s with zero compatibility loss.
- **Optional `-MinimalShell` (No-Explorer Child Session):** pass `-MinimalShell` to `scripts\setup_agent_env.ps1` (or tick the *Minimal Shell* checkbox in the GUI installer) to set a per-user `HKCU\...\Winlogon\Shell` for `AgyDesktopAgent` and switch machine-wide `IniFileMapping\system.ini\boot\Shell` to `USR:`. Standard Windows accounts without a custom system shell or per-user `Winlogon\Shell` continue using Explorer (accounts with custom system/per-user shell overrides may be affected until `cleanup_agent_env.ps1` restores the original `IniFileMapping`). Empirically reduces total Child Session RAM by **-54% to -60%** (to ~599–683 MB) and total VRAM by **-80% to -84%** (to ~45–50 MB). See [`docs/minimal_shell_poc_report.md`](docs/minimal_shell_poc_report.md).

## Connect your client

**Antigravity** — add the server in *Manage MCP Servers* (raw config) using the JSON below.

**Generic MCP client JSON** (Claude Desktop `claude_desktop_config.json`, Cursor `mcp.json`, …):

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

If `agy-computer-mcp` is not on `PATH`, use `"command": "C:\\path\\to\\python.exe", "args": ["-m", "agy_computer.mcp_server"]`.

**Codex** (`~/.codex/config.toml`):

```toml
[mcp_servers.agy-windows-computer]
command = "agy-computer-mcp"
```

**Agent Skill** — copy [`SKILL.md`](SKILL.md) into your agent's skills folder (e.g. `<skills-dir>/hybrid-computer-use/SKILL.md`). It tells the agent which backend to pick and how to call every tool.

Tuning env vars: `AGY_COMPUTER_BACKEND` (`child_session` | `sandbox` | `hidden_desktop` | `auto`), `AGY_COMPUTER_BIN_DIR`, `AGY_CHILD_RDP_SLIM` (`1` default, `0` to opt out), `AGY_CHILD_COLOR_DEPTH` (`16|24|32`, default `32`), `AGY_IDLE_TIMEOUT_SEC` (300), `AGY_WARM_IDLE_TIMEOUT_SEC`, `AGY_LOW_MEMORY_MB` (1536), `AGY_LOW_MEMORY_IDLE_SEC` (15), `AGY_MIN_SESSION_AGE_SEC` (15), `AGY_LOGOFF_TIMEOUT_SEC` (20), `AGY_REAPER_INTERVAL_SEC` (5), `AGY_MCP_PRETTY_JSON` (`1` for indented tool JSON; compact by default).

## The 25 tools

All accept an optional `computer_id` (default `"default"`) except the two pool tools.

| Group | Tools |
| :--- | :--- |
| Lifecycle | `computer_create`, `computer_destroy`, `computer_status` |
| Pool | `computer_list`, `computer_reclaim` |
| Perception | `computer_observe`, `computer_screenshot`, `computer_list_windows`, `computer_inspect_ui` |
| Semantic actions | `computer_invoke`, `computer_set_value` |
| Coordinate input | `computer_click`, `computer_double_click`, `computer_move`, `computer_drag`, `computer_scroll`, `computer_type`, `computer_key` |
| Processes & files | `computer_launch`, `computer_exec`, `computer_upload_file`, `computer_download_file` |
| Control | `computer_pause`, `computer_resume`, `computer_preview` |

`sandbox` supports `exec`, upload/download, status, pause/resume and pool tools; every GUI tool fails fast with an error. Key v0.4.0 capabilities:

- **Routing & artifact handoff:** `computer_create` supports `backend="auto"` (`task_hint`, `requires_gui`, `untrusted`, `needs_preview`, `needs_full_gui`) and `source_computer_id` + `copy_files` to transfer verified regular files between transfer-capable backends (`sandbox` ↔ `child_session`).
- **Fast perception & generation-tagged refs:** `computer_observe` and `computer_screenshot` accept `image_format` (`"jpeg"` default in MCP, `"png"` optional), `image_quality` (10–100, default 75), and `image_scale` (0.25–1.0, default 1.0); non-annotated `computer_observe` runs screenshot capture and UIA tree walk in parallel with `CacheRequest` prefetch. `computer_observe` / `computer_inspect_ui` emit `e1@N..eK@N` refs tagged with `uiGeneration`; `computer_invoke` / `computer_set_value` accept optional `ui_generation` and reject stale or bare refs fail-fast.
- **Bounded exec:** `computer_exec` accepts `max_output_bytes` (default 2 MB per stream; returns `stdoutTruncated`/`stderrTruncated`); native GUI agents isolate child trees with `CreateProcessW(CREATE_SUSPENDED)` + `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` + `JobObject(KILL_ON_JOB_CLOSE)`.

See [`SKILL.md`](SKILL.md).

## Security & concurrency model

- Runtime needs no SYSTEM, no scheduled-task creation and no admin rights; the agent user is a standard user, never in `Administrators`. Credentials are DPAPI-protected.
- **RPC & ACL hardening:** zero-TOCTOU `:0` port `agentReady` handshake (nonce-pinned), split `ControlToken` (host-only) vs `AgentToken` (session-scoped) with constant-time comparison, bounded RPC frames and connection caps. `setup_agent_env.ps1` seals `sessions\` and `sandbox\` (SYSTEM/Admins/host only), keeps `SharedRoot` RX-only non-inherited for `AgyDesktopAgent`, and grants Modify only on `workspace\`.
- **Quiesced Human Take Control & Reaper guards:** host acquires an agent takeover lease and waits for active GUI input (including abortable drags) to quiesce before opening interactive input; Reaper and `evict_idle` protect `human_take_control`, `preview_paused`, `active_input`, and `active_background_exec`.
- **TOCTOU-safe transfers & MCP concurrency:** workspace transfers anchor against workspace-root junctions/reparse points, pin directory handles on upload, and check hardlinks. The MCP server uses forced binary UTF-8 stdio, concurrent control/work thread pools, per-`computer_id` FIFO lanes with generation binding, and JSON-RPC 2.0 `notifications/cancelled`.
- Sandbox: per-instance AppContainer SID, protected DACL (no inherited ACEs), process token verified before resume, JobObject memory/process limits, sanitized environment, TOCTOU-safe file transfer, crash-orphan GC.
- Antivirus (360 / Huorong / Defender) notes and threat table: [`SECURITY_AND_AV_MITIGATION.md`](SECURITY_AND_AV_MITIGATION.md). Design details: [`ARCHITECTURE.md`](ARCHITECTURE.md).

## Known limits & roadmap

- Only **one** active Child Session at a time; it needs ~1.5 GB RAM while alive.
- `sandbox` is headless, shares the host kernel (not a VM), and cannot run **.NET Framework 4.x** programs (reported as `runtimeIncompatible`, status `0x8007045A`).
- **CI & tests:** [`.github/workflows/ci.yml`](.github/workflows/ci.yml) on `windows-latest` builds all 5 binaries, verifies non-editable + `--user` install outside the repo, and runs `test_router.py` + `test_ci_*.py`; `tests/` also holds real-machine E2E regression suites.
- **M3+ (planned):** lightweight concurrent Playwright web backend and multi-monitor / per-monitor DPI handling.

## License

[MIT](LICENSE) © HLenu
