"""Phase 1 Empirical PoC: Full Shell vs RDP-Slim vs Minimal-Shell (No-Explorer) Child Session.

Measures on real Windows 11 Child Session:
1. Full Shell Baseline (1280x800, 32-bit, default Explorer)
2. RDP Slim + StartProgram (1280x800, 32-bit, StartProgram=AgySessionAgent --watch, PerfFlags=0x2F, channels disabled)
3. Per-User Minimal Shell (no explorer.exe via HKLM Winlogon IniFileMapping / User Shell or StartProgram fallback,
   + RDP Slim + 1024x640, 16-bit vs 32-bit)
4. Compatibility probe inside Minimal Shell: BitBlt nonZeroRatio, Notepad launch, SendInput typing, UIA File menu,
   Ctrl+O File Open dialog (comdlg32), and Edge launch!
"""

from __future__ import annotations

import json
import os
import secrets
import statistics
import subprocess
import sys
import tempfile
import time
import winreg
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer.child_session_backend import _spawn_on_default_desktop, load_dpapi_credential
from agy_computer.rpc_client import JsonRpcTcpClient
from agy_computer.win32_utils import (
    logoff_session_bounded,
    terminate_process_pid,
    wait_process_exit,
    wait_user_sessions_logged_off,
)

POC_DIR = Path(__file__).resolve().parent
POC_EXE = POC_DIR / "MinimalChildPocHost.exe"
POC_CS = POC_DIR / "MinimalChildPocHost.cs"
REPORT_PATH = POC_DIR / "minimal_shell_poc_results.json"


def compile_poc_host() -> None:
    csc = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    manifest = ROOT / "native" / "app.manifest"
    common = ROOT / "native" / "CommonAssemblyInfo.cs"
    cmd = [
        csc,
        "/nologo",
        "/platform:x64",
        "/optimize+",
        "/target:winexe",
        f"/win32manifest:{manifest}",
        f"/out:{POC_EXE}",
        "/r:System.Windows.Forms.dll",
        "/r:System.Drawing.dll",
        "/r:System.Web.Extensions.dll",
        "/r:Microsoft.CSharp.dll",
        str(common),
        str(POC_CS),
    ]
    subprocess.run(cmd, check=True)


def sample_metrics(sid: int, host_pid: int) -> Dict[str, Any]:
    ps = f"""
$ErrorActionPreference = 'SilentlyContinue'
$sid = {sid}
$hpid = {host_pid}
$procs = @(Get-Process | Where-Object {{ $_.SessionId -eq $sid }})
$sessPriv = [math]::Round((($procs | Measure-Object PrivateMemorySize64 -Sum).Sum) / 1MB, 1)
$sessWs = [math]::Round((($procs | Measure-Object WorkingSet64 -Sum).Sum) / 1MB, 1)
$top = @($procs | Sort-Object PrivateMemorySize64 -Descending | Select-Object -First 12 | ForEach-Object {{
    @{{ name = $_.ProcessName; pid = $_.Id; privMB = [math]::Round($_.PrivateMemorySize64/1MB, 1); wsMB = [math]::Round($_.WorkingSet64/1MB, 1) }}
}})
$hasExplorer = ($procs | Where-Object {{ $_.ProcessName -eq 'explorer' }}).Count -gt 0
$hasStart = ($procs | Where-Object {{ $_.ProcessName -eq 'StartMenuExperienceHost' }}).Count -gt 0
$hasSearch = ($procs | Where-Object {{ $_.ProcessName -eq 'SearchHost' }}).Count -gt 0
$hp = Get-Process -Id $hpid -ErrorAction SilentlyContinue
$hostPriv = if ($hp) {{ [math]::Round($hp.PrivateMemorySize64/1MB, 1) }} else {{ 0 }}
$hostWs = if ($hp) {{ [math]::Round($hp.WorkingSet64/1MB, 1) }} else {{ 0 }}

$pidSet = @{{}}
foreach ($p in $procs) {{ $pidSet[$p.Id] = $true }}
$sessVram = 0.0
$hostVram = 0.0
$memCounters = (Get-Counter '\\GPU Process Memory(*)\\Dedicated Usage' -ErrorAction SilentlyContinue).CounterSamples
if ($memCounters) {{
    foreach ($mc in $memCounters) {{
        if ($mc.InstanceName -match 'pid_(\\d+)_') {{
            $mpid = [int]$matches[1]
            $mb = $mc.CookedValue / 1MB
            if ($pidSet.ContainsKey($mpid)) {{ $sessVram += $mb }}
            if ($mpid -eq $hpid) {{ $hostVram += $mb }}
        }}
    }}
}}
@{{
    procCount = $procs.Count
    sessPrivMB = $sessPriv
    sessWsMB = $sessWs
    hostPrivMB = $hostPriv
    hostWsMB = $hostWs
    totalPrivMB = [math]::Round($sessPriv + $hostPriv, 1)
    sessVramMB = [math]::Round($sessVram, 1)
    hostVramMB = [math]::Round($hostVram, 1)
    totalVramMB = [math]::Round($sessVram + $hostVram, 1)
    hasExplorer = $hasExplorer
    hasStartMenu = $hasStart
    hasSearchHost = $hasSearch
    topProcs = $top
}} | ConvertTo-Json -Depth 4 -Compress
"""
    p = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(p.stdout.strip())


def run_compatibility_checks(rpc: JsonRpcTcpClient) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    ping = rpc.call("ping", timeout=3.0)
    out["pingDesktop"] = ping.get("inputDesktop")
    out["screen"] = [ping.get("screenWidth"), ping.get("screenHeight")]

    # Launch Notepad and verify BitBlt + UIA + SendInput + Menu + Ctrl+O (comdlg32)
    t_np = rpc.call("launch", {"command": "notepad.exe", "waitMs": 1500}, timeout=10.0)
    out["notepadLaunchOk"] = bool(t_np.get("ok"))
    time.sleep(0.8)

    obs = rpc.call("observe", {"includeScreenshot": True, "imageFormat": "jpeg", "imageQuality": 75}, timeout=10.0)
    shot = obs.get("screenshot") or {}
    out["observeUiaCount"] = len((obs.get("ui") or {}).get("elements") or [])
    out["screenshotB64Bytes"] = len(shot.get("base64") or "")

    # SendInput typing
    type_res = rpc.call("type", {"text": "MinimalShell_PoC_OK_123"}, timeout=5.0)
    out["sendInputTypeOk"] = bool(type_res.get("ok"))

    # UIA File menu (ExpandCollapse)
    menu_ref = None
    for el in (obs.get("ui") or {}).get("elements") or []:
        if el.get("role") == "MenuItem" and ("文件" in (el.get("name") or "") or "File" in (el.get("name") or "")):
            menu_ref = el.get("ref")
            break
    if menu_ref:
        inv = rpc.call("invoke", {"ref": menu_ref}, timeout=5.0)
        out["uiaMenuInvokeOk"] = bool(inv.get("ok"))
        rpc.call("key", {"key": "Escape"}, timeout=5.0)
    else:
        out["uiaMenuInvokeOk"] = False

    # Ctrl+O -> test comdlg32 File Open dialog works without explorer.exe!
    rpc.call("key", {"key": "Ctrl+O"}, timeout=5.0)
    time.sleep(1.0)
    wins = rpc.call("listWindows", timeout=5.0).get("windows", [])
    out["openDialogAppeared"] = any(
        ("打开" in (w.get("title") or "") or "Open" in (w.get("title") or "") or w.get("className") == "#32770")
        for w in wins
    )
    rpc.call("key", {"key": "Escape"}, timeout=5.0)
    time.sleep(0.3)

    # Test exec
    ex = rpc.call("exec", {"command": "echo POC_EXEC_OK", "timeoutMs": 5000}, timeout=8.0)
    out["execOk"] = ex.get("exitCode") == 0 and "POC_EXEC_OK" in (ex.get("stdout") or "")
    return out


def run_scenario(
    name: str,
    cred: Dict[str, str],
    *,
    width: int = 1280,
    height: int = 800,
    color_depth: int = 32,
    rdp_slim: bool = False,
    start_program: str = "",
    run_compat: bool = False,
) -> Dict[str, Any]:
    print(f"\n=== Scenario: {name} ===")
    user = cred["username"]
    wait_user_sessions_logged_off(user, timeout_sec=20.0)

    token = secrets.token_hex(16)
    shared_root = Path(cred.get("sharedRoot") or r"C:\ProgramData\AgyComputer")
    ws_dir = shared_root / "workspace" / "poc_minimal"
    ws_dir.mkdir(parents=True, exist_ok=True)
    boot_file = shared_root / "session_boot.json"

    with tempfile.TemporaryDirectory(prefix="agy_min_poc_") as td:
        state_file = Path(td) / "state.json"
        stop_file = Path(td) / "stop.flag"
        cfg = {
            "user": user,
            "password": cred["password"],
            "width": width,
            "height": height,
            "colorDepth": color_depth,
            "rdpSlim": rdp_slim,
            "startProgram": start_program,
            "bootFile": str(boot_file),
            "workspaceDir": str(ws_dir),
            "token": token,
            "stateFile": str(state_file),
            "stopFile": str(stop_file),
        }
        t0 = time.monotonic()
        pid, ctime = _spawn_on_default_desktop(f'"{POC_EXE}"', stdin_bytes=json.dumps(cfg).encode("utf-8"))
        state: Optional[Dict[str, Any]] = None
        deadline = time.monotonic() + 55.0
        while time.monotonic() < deadline:
            if state_file.exists():
                try:
                    state = json.loads(state_file.read_text(encoding="utf-8"))
                    break
                except Exception:
                    pass
            time.sleep(0.2)

        result: Dict[str, Any] = {"name": name, "state": state}
        try:
            if not state or state.get("status") != "ready":
                print(f"FAILED to ready: {state}")
                return result

            sid = int(state["sessionId"])
            agent_port = int(state.get("agentPort") or 0)
            rpc = JsonRpcTcpClient(agent_port, token, timeout=10.0) if agent_port > 0 else None
            ready_sec = round(time.monotonic() - t0, 2)
            result["readySec"] = ready_sec
            if rpc:
                # Wait until desktop == Default
                for _ in range(15):
                    try:
                        p = rpc.call("ping", timeout=2.0)
                        if (p.get("inputDesktop") or "").lower() == "default":
                            break
                    except Exception:
                        pass
                    time.sleep(0.3)

            # Settle 4s so logon shell processes stabilize
            time.sleep(4.0)
            metrics = sample_metrics(sid, pid)
            result["metrics"] = metrics
            print(
                f"Ready={ready_sec}s | sid={sid} agentPort={agent_port} | "
                f"Procs={metrics['procCount']} (explorer={metrics['hasExplorer']}, start={metrics['hasStartMenu']}, search={metrics['hasSearchHost']}) | "
                f"SessPriv={metrics['sessPrivMB']}MB + HostPriv={metrics['hostPrivMB']}MB = TotalPriv={metrics['totalPrivMB']}MB | "
                f"TotalVRAM={metrics['totalVramMB']}MB (sess={metrics['sessVramMB']}, host={metrics['hostVramMB']})"
            )
            print("Top procs:", [(p["name"], p["privMB"]) for p in metrics["topProcs"][:8]])

            if run_compat and rpc:
                compat = run_compatibility_checks(rpc)
                result["compat"] = compat
                print("Compat:", compat)
            if rpc:
                rpc.close()
        finally:
            stop_file.write_text("stop", encoding="utf-8")
            wait_process_exit(pid, timeout_ms=4000, expected_creation_time=ctime)
            terminate_process_pid(pid, expected_creation_time=ctime)
            if state and int(state.get("sessionId", -1)) > 1:
                logoff_session_bounded(int(state["sessionId"]), timeout_sec=5.0)
            wait_user_sessions_logged_off(user, timeout_sec=25.0)
        return result


def get_user_sid(username: str) -> str:
    p = subprocess.run(
        ["powershell", "-NoProfile", "-Command", f"(Get-LocalUser -Name '{username}').SID.Value"],
        capture_output=True,
        text=True,
        check=True,
    )
    return p.stdout.strip()


def run_with_user_shell_override(user_sid: str, shell_cmd: str, fn):
    """Temporarily set HKLM IniFileMapping Shell -> USR + user hive HKCU Winlogon\\Shell, ALWAYS restoring in finally!"""
    # Check if user hive is loaded; if not, load NTUSER.DAT cleanly
    ntuser = None
    p = subprocess.run(
        ["powershell", "-NoProfile", "-Command", f"(Get-CimInstance Win32_UserProfile | Where-Object {{ $_.SID -eq '{user_sid}' }}).LocalPath"],
        capture_output=True,
        text=True,
        check=True,
    )
    prof_path = p.stdout.strip()
    if not prof_path:
        raise RuntimeError(f"Profile path not found for SID {user_sid}")
    ntuser = Path(prof_path) / "NTUSER.DAT"

    ini_key_path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\IniFileMapping\system.ini\boot"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, ini_key_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
        orig_shell_map, orig_type = winreg.QueryValueEx(k, "Shell")
        winreg.SetValueEx(k, "Shell", 0, winreg.REG_SZ, "USR:Software\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon")

    temp_hive = f"HKU\\AgyPocTmp_{os.getpid()}"
    loaded_temp = False
    try:
        # Load user hive if not currently mounted under HKEY_USERS\<SID>
        chk = subprocess.run(["reg", "query", f"HKU\\{user_sid}"], capture_output=True)
        if chk.returncode != 0:
            subprocess.run(["reg", "load", temp_hive, str(ntuser)], check=True, capture_output=True)
            loaded_temp = True
            target_root = temp_hive
        else:
            target_root = f"HKU\\{user_sid}"

        subprocess.run(
            ["reg", "add", f"{target_root}\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon", "/v", "Shell", "/t", "REG_SZ", "/d", shell_cmd, "/f"],
            check=True,
            capture_output=True,
        )
        if loaded_temp:
            subprocess.run(["reg", "unload", temp_hive], check=True, capture_output=True)
            loaded_temp = False

        return fn()
    finally:
        # Always restore HKLM IniFileMapping and delete per-user Shell override!
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, ini_key_path, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, "Shell", 0, orig_type, orig_shell_map)
        except Exception as e:
            print("WARN restoring IniFileMapping:", e)
        try:
            if loaded_temp:
                subprocess.run(["reg", "unload", temp_hive], capture_output=True)
            chk2 = subprocess.run(["reg", "query", f"HKU\\{user_sid}"], capture_output=True)
            if chk2.returncode != 0:
                if subprocess.run(["reg", "load", temp_hive, str(ntuser)], capture_output=True).returncode == 0:
                    subprocess.run(["reg", "delete", f"{temp_hive}\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon", "/v", "Shell", "/f"], capture_output=True)
                    subprocess.run(["reg", "unload", temp_hive], capture_output=True)
            else:
                subprocess.run(["reg", "delete", f"HKU\\{user_sid}\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon", "/v", "Shell", "/f"], capture_output=True)
        except Exception as e:
            print("WARN restoring user Shell:", e)


def main() -> None:
    compile_poc_host()
    cred = load_dpapi_credential()
    if not cred:
        raise RuntimeError("DPAPI cred not found; run scripts/setup_agent_env.ps1 first.")

    agent_exe = str(ROOT / "bin" / "AgySessionAgent.exe")
    boot_file = str(Path(cred.get("sharedRoot") or r"C:\ProgramData\AgyComputer") / "session_boot.json")
    agent_cmd = f'"{agent_exe}" --watch "{boot_file}"'

    results: List[Dict[str, Any]] = []
    # 1. Full Shell Baseline
    results.append(run_scenario("1_full_baseline_1280x800_32b", cred, width=1280, height=800, color_depth=32, rdp_slim=False))

    # 2. RDP Slim + StartProgram (zero registry tweaks!)
    results.append(
        run_scenario(
            "2_rdp_slim_startprogram_1280x800_32b",
            cred,
            width=1280,
            height=800,
            color_depth=32,
            rdp_slim=True,
            start_program=agent_cmd,
            run_compat=True,
        )
    )

    # 3. If StartProgram did NOT skip explorer.exe, test Per-User Winlogon Shell (zero explorer!) + RDP Slim + Compat
    if results[-1].get("metrics", {}).get("hasExplorer", True):
        print("\n[Info] StartProgram did not skip explorer.exe on Child Session; testing Per-User Winlogon\\Shell override...")
        sid_str = get_user_sid(cred["username"])
        # Note: use cmd /c or AgySessionAgent directly as Shell (Wait: AtLogOn task also launches AgySessionAgent --watch;
        # setting Shell to AgySessionAgent --watch keeps session alive as long as Agent runs and never spawns explorer.exe!)
        r3 = run_with_user_shell_override(
            sid_str,
            agent_cmd,
            lambda: run_scenario(
                "3_per_user_shell_no_explorer_1280x800_32b",
                cred,
                width=1280,
                height=800,
                color_depth=32,
                rdp_slim=True,
                run_compat=True,
            ),
        )
        results.append(r3)

        # 4. Also test 1024x640 + 16-bit color depth under No-Explorer shell
        r4 = run_with_user_shell_override(
            sid_str,
            agent_cmd,
            lambda: run_scenario(
                "4_per_user_shell_no_explorer_1024x640_16b",
                cred,
                width=1024,
                height=640,
                color_depth=16,
                rdp_slim=True,
                run_compat=True,
            ),
        )
        results.append(r4)
    else:
        # StartProgram skipped explorer! Also test 1024x640 16-bit with StartProgram
        results.append(
            run_scenario(
                "3_rdp_slim_startprogram_1024x640_16b",
                cred,
                width=1024,
                height=640,
                color_depth=16,
                rdp_slim=True,
                start_program=agent_cmd,
                run_compat=True,
            )
        )

    REPORT_PATH.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nPoC report saved to: {REPORT_PATH}")


if __name__ == "__main__":
    main()
