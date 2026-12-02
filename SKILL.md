---
name: hybrid-computer-use
description: Operate an isolated Windows computer (separate Child Session desktop, or a headless AppContainer sandbox) via the agy-windows-computer MCP server (25 tools). Use for GUI automation that must not disturb the user's mouse/keyboard/focus, or to run untrusted CLI/scripts/archives under hard memory/process/network limits.
---

# hybrid-computer-use (v0.5.0, MCP server `agy-windows-computer`, 25 tools)

Server command: `agy-computer-mcp` (or `python -m agy_computer.mcp_server`). Windows only. Install via the zero-prerequisite one-click bundle (`Install.cmd` or `irm https://github.com/HLenu/hybrid-computer-use/releases/latest/download/install.ps1 | iex`), or from source (`native\build.ps1` + `pip install .` / `--user` / `-e .`; resolves binaries via `resolve_bin_dir()` or `AGY_COMPUTER_BIN_DIR`). Verify setup/clients/binaries anytime with `python -m agy_computer.installer_cli doctor`. Upgrading from v0.3.0: re-run elevated `scripts\setup_agent_env.ps1` once so `sessions\` and `sandbox\` are ACL-sealed.

## 1. Pick a backend (explicit or `backend="auto"`)

`computer_create` accepts an explicit `backend` or `backend="auto"` with structured hints: `task_hint`, `requires_gui`, `untrusted`, `needs_preview`, `needs_full_gui`. Security invariant: `untrusted=true` **never** falls back to non-isolated `hidden_desktop`.

| Need | `backend` | Why |
| :--- | :--- | :--- |
| Real GUI apps, menus, drag, SendInput, UIA, GPU/Chromium, human take-over | `child_session` (default) | Full separate Windows session as a least-privilege local user. Cold start ~15.7–18.9 s (reused profile), ~1.5 GB RAM resident, only **1 active at a time**. Hot reconnect ~9–27 ms with `keep_session_alive=true`. |
| Run untrusted CLI / script / unzip / analyze files, no GUI | `sandbox` | AppContainer + JobObject, zero restart. Create ~0.2 s, exec ~55 ms, idle RAM 0 MB, many instances in parallel, does not use the Child Session slot. |
| Very cheap, short GUI probe where SendInput/real menus are not needed | `hidden_desktop` | `CreateDesktopW`, <50 ms, ~0 MB. PostMessage/UIA only; no SendInput, classic Win32 menus and mouse-capture drags may fail. |

Rule of thumb: GUI needed -> `child_session`. Pure command/file work, or anything untrusted -> `sandbox` (or `backend="auto"` with `untrusted=true`). Never use `sandbox` for GUI. Use `source_computer_id` + `copy_files` in `computer_create` to hand off verified regular files between transfer-capable backends (`sandbox` <-> `child_session`, excluding `hidden_desktop`).

### `sandbox` capability boundary
- Works: `computer_exec`, `computer_upload_file`, `computer_download_file`, `computer_status`, `computer_pause/resume`, `computer_list`, `computer_reclaim`, `computer_destroy`.
- Fail-fast `NotImplementedError` (isError): every GUI tool (`observe`, `screenshot`, `list_windows`, `inspect_ui`, `invoke`, `set_value`, `click`, `double_click`, `move`, `drag`, `scroll`, `type`, `key`, `launch`) and `computer_preview`.
- Defaults: no network, no loopback, 512 MB job memory cap, 32 processes. Override at create time with `memory_limit_mb` (32-8192), `max_processes` (2-256), `allow_network`, `allow_loopback`.
- Files only via upload/download into the instance workspace; host env vars and user profile are not visible; TEMP/USERPROFILE/APPDATA point inside the sandbox.
- .NET Framework 4.x programs cannot start in AppContainer: the result is `isError=true` / `runtimeIncompatible` (status `0x8007045A`). Use native Win32/C++/Python/Chromium-class tools, or switch to `child_session`.
- Shares the host kernel (not a VM). Do not treat it as protection against kernel exploits.

### `child_session` capability boundary
- Needs one-time elevated `scripts\setup_agent_env.ps1` (creates standard, non-admin `AgyDesktopAgent`, enables Child Sessions; supports `-HostUserSid` for alternate-admin UAC, and optional `-MinimalShell` for no-Explorer Child Session reducing total RAM to ~599–683 MB). Windows Pro/Enterprise/LTSC.
- `rdpSlim` is enabled by default in `AgyChildSessionHost.exe` (opt-out via `AGY_CHILD_RDP_SLIM=0`; color depth via `AGY_CHILD_COLOR_DEPTH=16|24|32`), cutting Host Private RAM by 79% and Host VRAM by 100%.
- Pool limit is 1. A second `computer_id` gets an error unless `conflict_policy` is `evict_idle` (evict only if idle) or `evict` (force).
- Idle sessions are auto-reclaimed (idle timeout / low host memory); the next use cold-starts again unless it was kept alive.

## 2. Tools (all accept optional `computer_id`, default `"default"`, except the two pool tools)

Lifecycle: `computer_create` (supports `backend="auto"` + hints, `source_computer_id` + `copy_files` handoff), `computer_destroy`, `computer_status`
Pool: `computer_list` (instances, capabilities, pool usage, memory), `computer_reclaim` (`force_low_memory`)
Perception: `computer_observe` (windows + UIA tree with generation-tagged refs `e1@N..eK@N` + screenshot; `annotate=true` for numbered boxes; non-annotated runs screenshot + UIA `CacheRequest` in parallel), `computer_screenshot`, `computer_list_windows`, `computer_inspect_ui`. Both `observe` and `screenshot` accept `image_format` (`"jpeg"` default in MCP, `"png"` optional), `image_quality` (10–100, default 75), `image_scale` (0.25–1.0, default 1.0).
Semantic actions (prefer these): `computer_invoke` (by ref `eK@N`), `computer_set_value` (by ref `eK@N`). Both accept optional `ui_generation` and reject stale or bare refs fail-fast.
Coordinate input: `computer_click`, `computer_double_click`, `computer_move`, `computer_drag`, `computer_scroll`, `computer_type`, `computer_key`
Process/files: `computer_launch` (GUI app), `computer_exec` (shell command -> exitCode/stdout/stderr; optional `max_output_bytes`, default 2 MB/stream, returns `stdoutTruncated`/`stderrTruncated`), `computer_upload_file`, `computer_download_file`
Control: `computer_pause`, `computer_resume`, `computer_preview` (child_session only: live preview window; `interactive=true` = quiesced human Take Control, acquires takeover lease and protects session from Reaper/`evict_idle`)

## 3. Workflows

GUI (child_session):
1. `computer_create {backend:"child_session", keep_session_alive:true}`
2. `computer_launch {command:"notepad.exe"}`
3. `computer_observe {annotate:true}` -> read generation-tagged refs (`e1@N..eK@N`).
4. Act with `computer_invoke` / `computer_set_value` by `eK@N` ref; fall back to `computer_click` + `computer_type`/`computer_key` only if no ref works. Re-observe after each state change; stale or bare refs fail fast.
5. Move data with `computer_upload_file` / `computer_download_file` (TOCTOU-safe, ACL-scoped shared workspace), or hand off files from a `sandbox` via `source_computer_id` + `copy_files` in `computer_create`.
6. `computer_destroy` when the task ends. Keep `keep_session_alive=true` across back-to-back tasks to get ~9–27 ms reconnects; destroy with `logoff:true` to free ~1.5 GB RAM.

Untrusted/CLI (sandbox):
1. `computer_create {backend:"sandbox", computer_id:"job1", memory_limit_mb:256}`
2. `computer_upload_file {host_path, dest_name}`
3. `computer_exec {command:"tar.exe -xf data.zip", timeout_ms:15000}`; inspect `exitCode`, `timedOut`, stdout/stderr.
4. `computer_download_file {agent_path, host_dest}`
5. `computer_destroy` (always; removes the AppContainer profile and the directory).

## 4. Rules for agents
- Pass an explicit `backend` OR `backend="auto"` with structured hints (`untrusted`, `requires_gui`, `needs_preview`, `needs_full_gui`, `task_hint`); always pass `untrusted=true` or `backend="sandbox"` for untrusted workloads.
- Use distinct `computer_id`s for parallel sandboxes. Only one `child_session` can exist.
- Use `computer_list` before creating if unsure about pool state.
- Treat `isError` results as final for that approach (e.g. runtime incompatibility); do not retry the same call.
- Never request `allow_network`/`allow_loopback` unless the task requires it.
- Always `computer_destroy` what you created.

Env tuning (set in the MCP client config): `AGY_COMPUTER_BACKEND` (`child_session` | `sandbox` | `hidden_desktop` | `auto`), `AGY_COMPUTER_BIN_DIR`, `AGY_CHILD_RDP_SLIM` (`1` default, `0` to opt out), `AGY_CHILD_COLOR_DEPTH` (`16|24|32`, default `32`), `AGY_IDLE_TIMEOUT_SEC` (300), `AGY_WARM_IDLE_TIMEOUT_SEC`, `AGY_LOW_MEMORY_MB` (1536), `AGY_LOW_MEMORY_IDLE_SEC` (15), `AGY_MIN_SESSION_AGE_SEC` (15), `AGY_LOGOFF_TIMEOUT_SEC` (20), `AGY_REAPER_INTERVAL_SEC` (5), `AGY_MCP_PRETTY_JSON` (`1` for indented output; compact by default).
