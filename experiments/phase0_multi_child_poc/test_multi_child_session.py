"""Phase 0 Empirical Test: Can Windows 11 Build 26300 host 2 CONCURRENT Child Sessions from Session 1?

Tests:
1. Reuse already-provisioned `AgyDesktopAgent` for Host #1 (Session A).
2. Temporarily provision a 2nd standard user `AgyDesktopAgentP0B` (Users + Remote Desktop Users ONLY),
   launch Host #2 (`AgyChildSessionHost.exe` with ConnectToChildSession=true) WHILE Host #1 is actively connected!
3. Record exact result:
   - Did Host #2 succeed simultaneously with Host #1 (keeping BOTH sessions Active in `qwinsta`)?
   - OR did Host #2 fail (record exact `discReason` / error) OR kick Host #1 (`disconnected=True`)?
4. Clean up Host #1, Host #2, log off both sessions, delete temporary user `AgyDesktopAgentP0B` AND its Windows User Profile (`Win32_UserProfile`) so ZERO profile leaks!
"""

from __future__ import annotations

import json
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer.child_session_backend import ChildSessionBackend, _spawn_on_default_desktop
from agy_computer.rpc_client import JsonRpcTcpClient, find_free_port

OUT_DIR = Path(__file__).resolve().parent
OUT_JSON = OUT_DIR / "multi_child_result.json"

TEMP_USER = "AgyAgentP0B"


def run_ps(cmd: str) -> str:
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", cmd],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()


def qwinsta() -> str:
    proc = subprocess.run(
        ["qwinsta"],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return (proc.stdout or "").strip()


def main() -> None:
    result = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
    temp_pass = f"Agy!{secrets.token_hex(8)}#9"
    host2_pid = None
    state2_file = Path(tempfile.gettempdir()) / f"agy_p0_multi_state_{secrets.token_hex(4)}.json"
    boot2_file = Path(r"C:\ProgramData\AgyComputer\session_boot_p0b.json")

    b1 = ChildSessionBackend(width=1280, height=800, launch_mode="auto", keep_session_alive=False)
    try:
        print("=== Step 1: Create temporary 2nd standard user ===")
        out_u = run_ps(
            f"$ErrorActionPreference='Stop'; "
            f"$s=ConvertTo-SecureString '{temp_pass}' -AsPlainText -Force; "
            f"if (Get-LocalUser -Name '{TEMP_USER}' -ErrorAction SilentlyContinue) {{ Set-LocalUser -Name '{TEMP_USER}' -Password $s }} "
            f"else {{ New-LocalUser -Name '{TEMP_USER}' -Password $s -PasswordNeverExpires -UserMayNotChangePassword | Out-Null }}; "
            f"try {{ Add-LocalGroupMember -Group 'Users' -Member '{TEMP_USER}' -ErrorAction Stop }} catch {{}}; "
            f"try {{ Add-LocalGroupMember -Group 'Remote Desktop Users' -Member '{TEMP_USER}' -ErrorAction Stop }} catch {{}}; "
            f"Write-Output 'USER_READY'"
        )
        print(out_u)
        assert "USER_READY" in out_u, out_u

        print("\n=== Step 2: Start Child Session #1 (AgyDesktopAgent) ===")
        t0 = time.perf_counter()
        info1 = b1.create()
        result["host1_create_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        result["host1_info"] = info1
        result["qwinsta_after_host1"] = qwinsta()
        print("Host #1 ready:", info1["sessionId"], f"({result['host1_create_ms']} ms)")

        print("\n=== Step 3: Launch Child Session #2 (AgyAgentP0B) CONCURRENTLY while Host #1 is active ===")
        host_exe = ROOT / "bin" / "AgyChildSessionHost.exe"
        agent2_port = find_free_port()
        ctrl2_port = find_free_port()
        tok2 = secrets.token_hex(16)
        cfg2 = {
            "user": TEMP_USER,
            "password": temp_pass,
            "width": 1024,
            "height": 640,
            "agentPort": agent2_port,
            "controlPort": ctrl2_port,
            "token": tok2,
            "stateFile": str(state2_file),
            "binDir": str(ROOT / "bin"),
            "launchMode": "auto",  # We only test RDP Child Session connection itself (no AtLogOn needed to see SessionId/DiscReason!)
            "bootFile": str(boot2_file),
            "workspaceDir": r"C:\ProgramData\AgyComputer\workspace",
            "logoffOnExit": True,
        }
        t1 = time.perf_counter()
        host2_pid = _spawn_on_default_desktop(f'"{host_exe}" --stdin', stdin_bytes=json.dumps(cfg2).encode("utf-8"))
        print(f"Spawned Host #2 pid={host2_pid}, waiting for stateFile...")

        state2 = None
        deadline = time.time() + 45.0
        while time.time() < deadline:
            if state2_file.exists():
                txt = state2_file.read_text(encoding="utf-8").strip()
                if txt:
                    state2 = json.loads(txt)
                    break
            time.sleep(0.2)

        result["host2_elapsed_ms"] = round((time.perf_counter() - t1) * 1000.0, 1)
        result["host2_state"] = state2
        time.sleep(1.5)
        result["qwinsta_after_host2"] = qwinsta()

        # Check whether Host #1 is STILL connected and responsive!
        try:
            st1 = b1.getStatus()
            ping1 = b1._require_rpc().call("ping", timeout=3.0)
            result["host1_status_after_host2"] = st1
            result["host1_ping_after_host2"] = ping1
        except Exception as exc:
            result["host1_error_after_host2"] = str(exc)

        # If Host #2 reported ready, check its status too!
        if state2 and state2.get("status") == "ready":
            try:
                ctrl2 = JsonRpcTcpClient(ctrl2_port, tok2, timeout=5.0)
                result["host2_status"] = ctrl2.call("status", timeout=3.0)
                # Measure RAM of BOTH sessions if concurrent!
                sid1 = int(info1["sessionId"])
                sid2 = int(state2["sessionId"])
                mem_json = run_ps(
                    f"$s1=(Get-Process|Where-Object SessionId -eq {sid1}); "
                    f"$s2=(Get-Process|Where-Object SessionId -eq {sid2}); "
                    f"@{{sid1={sid1}; sid1Count=$s1.Count; sid1PrivMB=[math]::Round((($s1|Measure PrivateMemorySize64 -Sum).Sum)/1MB,1); "
                    f"sid2={sid2}; sid2Count=$s2.Count; sid2PrivMB=[math]::Round((($s2|Measure PrivateMemorySize64 -Sum).Sum)/1MB,1)}} | ConvertTo-Json -Compress"
                )
                result["concurrent_sessions_mem"] = json.loads(mem_json)
            except Exception as exc:
                result["host2_status_error"] = str(exc)

        print("\n=== Empirical Multi-Child-Session Result ===")
        print(json.dumps(result, indent=2, ensure_ascii=False))
    finally:
        print("\n=== Cleanup ===")
        if host2_pid is not None:
            try:
                if state2 and state2.get("status") == "ready":
                    JsonRpcTcpClient(ctrl2_port, tok2, timeout=3.0).call("stop", {"logoff": True}, timeout=4.0)
                    time.sleep(1.5)
            except Exception:
                pass
            subprocess.run(["taskkill", "/F", "/PID", str(host2_pid)], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            b1.destroy(logoff=True)
        except Exception:
            pass
        time.sleep(1.5)
        # Log off any remaining TEMP_USER session, delete TEMP_USER AND its profile cleanly!
        clean_out = run_ps(
            f"$lines = qwinsta 2>$null | Select-String -Pattern '\\b{TEMP_USER}\\b'; "
            f"foreach ($l in $lines) {{ if ($l -match '\\s+(\\d+)\\s+(Active|Disc)') {{ logoff $matches[1]; Start-Sleep 2 }} }}; "
            f"$u = Get-LocalUser -Name '{TEMP_USER}' -ErrorAction SilentlyContinue; "
            f"if ($u) {{ $sid = $u.SID.Value; Remove-LocalUser -Name '{TEMP_USER}'; "
            f"Start-Sleep 1; "
            f"$prof = Get-CimInstance Win32_UserProfile | Where-Object {{ $_.SID -eq $sid }}; "
            f"if ($prof) {{ Remove-CimInstance -InputObject $prof -ErrorAction SilentlyContinue }} }}; "
            f"Write-Output 'TEMP_USER_CLEANED'"
        )
        print(clean_out)
        for p in (state2_file, boot2_file):
            try:
                if p.exists():
                    p.unlink()
            except Exception:
                pass

    OUT_JSON.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
