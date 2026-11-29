# Antigravity Windows Virtual Desktop Computer Use — Research & Architecture

## 1. Environment & Empirical Baselines
Tested on: **Windows 11 IoT Enterprise LTSC (Build 26300.9974)**, 16 GB RAM, 16 logical CPUs, NVIDIA GeForce RTX 4060, elevated (admin) privileges, `VirtualMachinePlatform` enabled, Hyper-V & Windows Sandbox disabled, `fDenyTSConnections=1`, `LimitBlankPasswordUse=1`, blank-password host user.

### Key Empirical Discoveries (Phase 1 Micro-Experiments)
1. **Win32 Hidden Desktop (`CreateDesktopW`)** — `experiments/exp1_hidden_desktop/`
   - Startup: **<50 ms**, RAM overhead: **~0 MB**, zero host desktop disturbance (`Default` foreground & cursor unchanged).
   - **Surprise Win**: On Windows 11 Build 26300, `PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT)` renders BOTH Win32 apps (Notepad, Paint) **and GPU-accelerated Chromium (Microsoft Edge)** cleanly in full resolution!
   - **Surprise Win**: After `SetThreadDesktop(hDesk)` on a clean MTA thread, **UI Automation (`InvokePattern`) works across the hidden desktop** even on Edge DOM buttons, and `PostMessage(WM_LBUTTONDOWN/UP/WM_CHAR)` into `Chrome_RenderWidgetHostHWND` successfully focused, typed, and clicked buttons inside Edge!
   - **Hard Limits Proven**:
     - `SendInput` returns `0` (`ERROR_ACCESS_DENIED = 5`) on non-active desktops.
     - `BitBlt(GetDC(0))` returns `False` (requires per-window `PrintWindow` Z-order compositing).
     - Win32 menu modal loops (`ExpandCollapsePattern` on Notepad `文件(F)`) fail (`InvalidOperationException` / `热键已注册`); only `WM_COMMAND` bypass works for classic `HMENU`.
     - Apps relying on `GetAsyncKeyState`/`SetCapture` (e.g., MSPaint canvas drag drawing) ignore `PostMessage` mouse drags.

2. **Dedicated-User Windows Child Session (`WTSEnableChildSessions` + `MsTscAx` `ConnectToChildSession`)** — `experiments/exp2_child_session/`
   - **Hidden Traps Found & Cracked**:
     - Trap 1: The host user has a blank password -> default CredSSP delegation fails with `TsSslEventStartHandshakeFailed (0x80004005)` / `discReason=2055` and blocks on `CredentialUIBroker`.
     - Trap 2: Setting `DisableCredentialsDelegation=true` connects without auth, landing on empty `LogonUI`.
     - **Breakthrough**: Authenticating `ConnectToChildSession=true` with a **dedicated local agent user** (real password via `IMsTscNonScriptable.ClearTextPassword`) passes CredSSP cleanly **without touching host user password, `fDenyTSConnections`, `LimitBlankPasswordUse`, or `termsrv.dll`**, and **never disconnects Host Session 1**!
     - Trap 3: Hosting `MsTscAx` inside a non-active hidden desktop or exiting before the brand-new user's first-time "欢迎" (`Winlogon`) animation completes causes `OpenInputDesktop()` to return `err=5` (`Winlogon` active). Once the profile is initialized (Run 2 warm login, or waiting past first-time Welcome), `OpenInputDesktop()` returns `'Default'` immediately!
   - **Full Proof Achieved (Session 16 concurrent with Host Session 1)**:
     - Hardware GPU AVC RDP pipeline active (`可用 AVC: 1`, `NVDisplay.Container`, RTX 4060 WDDM).
     - `SendInput` click & Unicode typing (`sent=3`, `sent=116/116`) — **100% PASS**.
     - `UIA ExpandCollapsePattern` on Notepad `文件(F)` menu — **100% PASS** (full dropdown rendered).
     - `SendInput` mouse drag stroke in MSPaint — **100% PASS** (diagonal black line drawn on canvas).
     - `BitBlt(GetDC(0))` full 1280x800 desktop capture — **100% PASS** (~10 ms).
     - Host `Default` desktop foreground (`Antigravity`) and live human cursor movement `(1107,670) -> (1045,462)` — **ZERO INTERFERENCE**.
     - Clean teardown via `rdp.Disconnect()` + `WTSLogoffSession(sid, true)`.
     - **Bonus**: `MsTscAx` already exposes `IgnoreClientSideMouseInput` (read-only Live Preview vs interactive Take Control) and `EnableFrameBufferRedirection`!

3. **Windows 11 Build 26300 Native `Windows.AI.IsolationSession` / `winsta.dll` Internals**
   - Binary inspection of `IsoSessionServer.dll`, `winsta.dll`, and `mstscax.dll` revealed Microsoft's own upcoming Agent Workspace stack:
     - `winsta.dll!WinStationCreateHeadlessSession` (`RpcCreateHeadlessFullSession`)
     - `winsta.dll!WinStationCreateAgentSessionTransport` (parallel to `WinStationCreateChildSessionTransport`)
     - `mstscax.dll` ExtendedSetting `ConnectToAgentSession`
     - `Windows.AI.IsolationSession.Preview.IsoSessionOps` (currently feature-flagged off on LTSC, `IsIsoSessionSupported=False`, and public preview WinRT API only exposes ConPTY CLI process execution, not GUI capture/input).
   - **Validation**: Our Dedicated-User Child Session architecture mirrors Microsoft's own Windows 11 Agent Workspace design (dedicated local agent user + TermService local session transport + `MsTscAx`), except it works **today** on standard Windows 10/11 Pro/Enterprise/LTSC using documented Win32/COM APIs!

---

## 2. Phase 2: 12-Dimension Route Comparison Matrix

| Route | Zero Host Input Interference | Concurrent Run | Full Windows GUI Compatibility | Shares Host Apps & Files | No Full VM | Startup Speed | RAM / CPU Overhead | GPU Support | Implementation Complexity | Stability | Long-Term Persistence | Live Preview & Take Control |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1. Dedicated-User Child Session (`WTSEnableChildSessions` + `MsTscAx` + In-Session Agent)** | **Yes (100%)** | **Yes** | **Full** (Win32, UWP, WinUI3, Electron, Menus, Drag, `SendInput`, UIA) | **Yes** (Host apps + NTFS; separate user profile avoids Chrome locks!) | **Yes** | Cold new user: ~30-60s once; Warm login: **~5-12s** (kept-alive session: **<10ms** per task) | ~400-900 MB active session (incl. dwm/explorer/GPU) | **Full Host GPU (WDDM + AVC)** | Medium | **High** (Official Windows WTS/RDP stack) | **Yes** (Persistent user profile & files) | **Native 60 FPS** (Show `MsTscAx` + toggle `IgnoreClientSideMouseInput`) |
| **2. Win32 Hidden Desktop (`CreateDesktopW` + `PrintWindow` + UIA + `PostMessage`)** | **Yes (100%)** | **Yes** | **Partial** (Notepad/Edge UIA & `PostMessage` work; **fails** `SendInput`, Win32 menus, `SetCapture` drags, WinUI3 popups) | **Yes (100%)** (Same user profile; Edge/Chrome need `--user-data-dir`) | **Yes** | **<50 ms** | **~0 MB** (only launched apps) | Partial (DWM renders per-window; no DXGI dup) | Low-Medium | Medium (app-dependent input quirks) | **Yes** (Same host filesystem) | Medium (Z-order `PrintWindow` stream; Take Control via `PostMessage` or `SwitchDesktop`) |
| **3. Windows 11 Native `IsolationSession` / `ConnectToAgentSession` (MXC)** | Yes (planned) | Yes | Headless ConPTY today; GUI gated behind private OS feature flags | Scoped ACL folders + host apps | Yes | ~1-3s | ~200-400 MB | Native WDDM | High (undocumented / feature-gated) | Low today (Preview/Private) | Optional (ephemeral or persistent) | Built into Win11 shell (not public API yet) |
| **4. Loopback Multi-Session RDP (`127.0.0.2` + second user)** | Yes (if allowed) | **No** on Win11 Client (kicks Session 1 unless patching `termsrv.dll`!) | Full | Yes | Yes | ~3-8s | ~400-800 MB | Full Host GPU | Low (if Server/AVD); High risk (if patching `termsrv.dll`) | Low if patched (breaks on Windows Update) | Yes | Native 60 FPS |
| **5. Virtual Display (`IddCx` / MuMu VDD) + Session 1** | **NO** (Shares Session 1 cursor, focus & foreground window!) | **No** (Input fights human) | Full | Yes | Yes | Instant | Negligible | Full Host GPU | Low | High | Yes | Easy, but breaks core isolation requirement |
| **6. WinApp CLI / Pure UIA Patterns on Session 1** | Partial (Patterns only; fails whenever fallback click/key needed) | Partial | **Low** (Canvas, games, custom Electron/Qt/CEF, drag-drop fail) | Yes | Yes | Instant | ~0 MB | N/A | Low | High for supported controls | Yes | N/A (windows clutter host desktop) |
| **7. Windows Sandbox (`Containers-DisposableClientVM` / VAIL)** | **Yes (100%)** | **Yes** | **Full** | Mapped folders only (**no** host installed apps/registry) | Lightweight Micro-VM (needs feature enable + reboot) | ~5-10s | ~800 MB - 1.5 GB | **vGPU (GPU-PV)** | Medium (limited programmatic API) | High | **NO** (Always ephemeral, destroyed on close) | Built-in RDP window |
| **8. HCS Utility VM / Windows Containers (`vmcompute` / `hcsshim`)** | N/A | Yes | **Fails** (Session 0 headless, no interactive DWM GUI stack) | Bind mounts only | Micro-VM / Container | ~2-5s | ~300-800 MB | Compute / GPU-PV | Very High | Low for GUI | Snapshot/VHDX supported | None (no interactive desktop) |
| **9. Hyper-V VM + Enhanced Session (RDP over VMBus)** | **Yes (100%)** | **Yes** | **Full** | **No** (Separate OS; SMB/HvSocket file share only) | **No (Full VM)** | 15-30s cold (2-5s saved state) | **2-4 GB+** | GPU-PV (fragile driver copy) | High (OS image + setup) | **Very High** | **Yes + Snapshots / Rollback!** | Native 60 FPS (`vmconnect` / RDP) |

---

## 3. Convergence Decision

We select **two complementary backends** behind a single unified `ComputerBackend` interface:

1. **Fastest Zero-Setup PoC & Multi-Instance Lightweight Backend**: **`HiddenDesktopBackend` (`CreateDesktopW`)**
   - Zero admin, zero user creation, <50 ms startup, ~0 MB RAM, unlimited concurrent desktops. Great for rapid smoke tests, lightweight Win32/UIA/Edge tasks, or machines where Child Sessions are unavailable (Windows Home).
2. **Primary Production Native Backend ("像豆包一样轻，且真桌面 100% 兼容")**: **`ChildSessionBackend` (Dedicated-User Child Session + `MsTscAx` + In-Session Agent Daemon)**
   - **Why it wins**: No full VM, shares host software & files, native RTX 4060 GPU acceleration, 100% `SendInput` / `BitBlt` / `UIA` / Menu / Drag / Modern-App compatibility, separate user profile (no Chrome/Edge locks), zero host disturbance, and native 60 FPS Live Preview + 1-click Take Control via `MsTscAx` (`IgnoreClientSideMouseInput`).
   - **Known limitation & long-term evolution**: Windows limits a parent session to **1 concurrent Child Session**. For future *Multi-Computer* + *Snapshot/Rollback* + *Untrusted Malware Isolation*, the exact same `ComputerBackend` + JSON-RPC Agent Daemon protocol plugs cleanly into **Hyper-V / VAIL** or Windows 11's future GA **`IsolationSession` (`ConnectToAgentSession`)**.

---

## 4. Phase 3 Unified Architecture (`ComputerBackend` + MCP)

```
Antigravity / LLM Client
        │  MCP (JSON-RPC 2.0 over stdio: observe / screenshot / click / type / invoke / setValue / launch / exec / ...)
        ▼
src/agy_computer/mcp_server.py
        │
        ▼
ComputerBackend (backend.py)  ◄── Backend-agnostic unified interface (19 methods)
   ├── ChildSessionBackend (child_session_backend.py)
   │      ├── AgyChildSessionHost.exe (Host WinSta0\Default, invisible WS_EX_NOACTIVATE|WS_EX_TRANSPARENT or Live Preview window)
   │      │      └── MsTscAx (ConnectToChildSession=true, dedicated AgyAgent user, toggleable IgnoreClientSideMouseInput)
   │      ├── AgySessionLauncher.exe (Transient SYSTEM bridge -> WTSQueryUserToken + CreateProcessAsUser)
   │      └── AgySessionAgent.exe (Runs INSIDE Child Session N -> TCP 127.0.0.1:<port> + bearer token)
   │             ├── UIA Engine (semantic tree with short refs e1..eN, invoke, setValue, expand)
   │             ├── Capture Engine (BitBlt / PrintWindow + optional ref-bbox overlay)
   │             ├── Input Engine (native SendInput: click, doubleClick, move, drag, scroll, type, key)
   │             └── Process Engine (launch, exec with stdout/stderr/exitCode, listWindows)
   └── HiddenDesktopBackend (hidden_desktop_backend.py)
          └── AgyHiddenDesktopAgent.exe (Runs worker thread on CreateDesktopW -> SAME TCP JSON-RPC protocol!)
```
