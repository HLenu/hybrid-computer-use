# Minimal-Shell Child Session & RDP Slimming PoC Report

> **Date**: 2026-12-01  
> **Host**: Windows 11 IoT Enterprise LTSC (Build 26300), Ryzen 7 7800X3D, 16 GB RAM, NVIDIA RTX 4060, 360 Security + Defender online  
> **Harness**: [MinimalChildPocHost.cs](../experiments/phase1_minimal_shell_poc/MinimalChildPocHost.cs) + [run_poc.py](../experiments/phase1_minimal_shell_poc/run_poc.py)

## 1. Objective

Validate whether we can significantly reduce the ~1.53–1.64 GB RAM and ~252–287 MB VRAM footprint of a Windows Child Session without sacrificing real `SendInput`, UI Automation, BitBlt capture, or Win32/GUI app compatibility.

Two orthogonal levers were tested empirically:
1. **RDP Client/Channel Slimming (`rdpSlim`)**: `MsTscAx` `AdvancedSettings9.PerformanceFlags = 0x2F` (disable wallpaper, full-window drag, menu animations, theming, cursor shadow), `AudioRedirectionMode = 2` (disable audio), `RedirectDrives/Printers/Ports/SmartCards/POSDevices = false`, `BitmapPeristence = 0`, `DisableRdpdr = 1`.
2. **No-Explorer Minimal Shell**:
   - Candidate 2a: RDP Alternate Shell (`SecuredSettings2.StartProgram`) — zero registry changes.
   - Candidate 2b: Per-user `Winlogon\Shell` (`HKLM\...\IniFileMapping\system.ini\boot\Shell -> USR:` + `AgyDesktopAgent` `HKCU\...\Winlogon\Shell = AgySessionAgent.exe --watch`), launching only `AgySessionAgent.exe` without `explorer.exe`.

## 2. Measured Results

| Scenario | Ready Time | Session Procs | Explorer / Start / Search | Session Priv RAM | Host (`MsTscAx`) Priv RAM | **Total Priv RAM** | **Total Dedicated VRAM** | Transport / UIA Smoke (`Notepad` / `BitBlt` / `UIA` / `SendInput` / `Menu` / `Exec`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Phase 0 / Full Baseline (1280×800, 32-bit, default RDP)** | 18.9–21.2 s | 44–48 | Yes (`explorer`, `StartMenu`, `SearchHost`, `msedgewebview2`×2) | 854–1,202 MB *(settled ~1.2–1.37 GB)* | **265.6 MB** | **1,119–1,640 MB** | **252.3–287 MB** *(host 121 MB)* | Full |
| **2. `rdpSlim` + `StartProgram` (1280×800, 32-bit)** | 13.08 s | 48 | **Yes** (`StartProgram` ignored on Child Session) | 1,202.2 MB | **55.3 MB (-79%)** | 1,257.5 MB | **167.7 MB** *(host VRAM **0 MB**)* | PASS (`UIA=27`, JPEG 92 KB, `type/menu/exec ok`) |
| **3. Per-User No-Explorer Shell + `rdpSlim` (1280×800, 32-bit)** | **12.06 s** | **35** | **No** (`explorer=False, start=False, search=False`) | **627.6 MB** | **55.2 MB** | **682.8 MB (-54%)** | **50.2 MB (-80%)** | PASS (`UIA=27`, JPEG 42 KB, `type/menu/exec ok`) |
| **4. Per-User No-Explorer Shell + `rdpSlim` (1024×640, 16-bit)** | 13.27 s | **29** | **No** (`explorer=False, start=False, search=False`) | **546.7 MB** | **52.2 MB** | **598.9 MB (-60%)** | **44.8 MB (-84%)** | PASS (`UIA=27`, JPEG 31 KB, `type/menu/exec ok`) |

### Top Residual Processes in Minimal-Shell Session (Scenario 4, 29 procs / 546.7 MB)
- `NVDisplay.Container` (137.7 MB), `dwm` (69.4 MB), `TabTip` (57.8 MB), `CrossDeviceResume` (54.3 MB), `ShellHost` (51.0 MB), `AgySessionAgent` (30.5 MB), `nvngx_update`×2 (46.9 MB).
- Completely eliminated: `explorer.exe` (-141 MB), `StartMenuExperienceHost` (-130 MB), `SearchHost` (-82 MB), `msedgewebview2`×2 (-121 MB), plus ~210 MB host `MsTscAx` overhead and ~121 MB host VRAM!

## 3. Go / No-Go Decisions

1. **GO Immediately (Default On, Zero Risk)**: Merge **`rdpSlim`** (`PerformanceFlags = 0x2F`, disable unused RDP channels & audio/bitmap cache) into `AgyChildSessionHost.cs` by default. Zero registry changes, cuts Host RAM by **-210 MB (-79%)** and Host VRAM by **-121 MB (-100%)** even on full Explorer sessions.
2. **GO as Opt-In Mode (`-MinimalShell` in `setup_agent_env.ps1`, cleanly reverted by `cleanup_agent_env.ps1`)**:
   - `SecuredSettings2.StartProgram` is ignored by Windows 11 Child Session TermService.
   - Per-user `Winlogon\Shell` (`IniFileMapping\system.ini\boot\Shell -> USR:` + `AgyDesktopAgent` `HKCU\...\Winlogon\Shell`) cleanly eliminates Explorer/Start/Search/WebView2, cutting total Child Session footprint down to **~600–683 MB RAM** and **~45–50 MB VRAM** with RPC/transport smoke checks (`Notepad` launch, UIA 27 elements + `ExpandCollapse`, non-empty JPEG capture, `SendInput` RPC `ok=True`, `exec`) passing.
   - Because `IniFileMapping` is a machine-level setting (other users with no HKCU `Shell` fall back to `explorer.exe` normally), keep it opt-in during setup (`setup_agent_env.ps1 -MinimalShell`) and always revert cleanly in `cleanup_agent_env.ps1`.
   - Verification scope note: this Phase 1 PoC validated transport/UIA/process footprint metrics (not decoded pixel non-blank assertions or Notepad text readback); `Ctrl+O` dialog check (`openDialogAppeared=False`) was identically false in both Full Explorer (Scenario 2) and Minimal Shell (Scenarios 3/4) due to focus/hotkey timing after menu Escape. Phase C promotion should add pixel variance + Notepad readback + Chrome/Edge file-picker & Office compatibility assertions before exposing `-MinimalShell`.
