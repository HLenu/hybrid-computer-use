"""Phase 0 Isolation PoC Runner:
1. Builds AppContainerPoc.exe (with CommonAssemblyInfo + app.manifest to test 360 compatibility too!).
2. Runs AppContainer + JobObject (Zero-Network, Host-FS-Blocked, 512MB Cap, Kill-on-Close) on:
   - Host Session 1 (CLI + GUI notepad probe)
   - INSIDE Child Session N (proving AppContainer inside Child Session + AgySessionAgent UIA/screenshot visibility!)
3. Measures WSL2 Micro-VM (already enabled via VirtualMachinePlatform) startup/exec latency, RAM (`vmmemWSL`), and isolation boundary.
4. Saves full JSON to experiments/phase0_isolation_poc/isolation_report.json.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer import ChildSessionBackend

OUT_DIR = Path(__file__).resolve().parent
POC_CS = OUT_DIR / "AppContainerPoc.cs"
POC_EXE = OUT_DIR / "AppContainerPoc.exe"
REPORT_JSON = OUT_DIR / "isolation_report.json"


def compile_poc() -> dict:
    csc = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    common = str(ROOT / "native" / "CommonAssemblyInfo.cs")
    manifest = str(ROOT / "native" / "app.manifest")
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            csc,
            "/nologo",
            "/platform:x64",
            "/optimize+",
            f"/win32manifest:{manifest}",
            f"/out:{POC_EXE}",
            "/r:System.Web.Extensions.dll",
            common,
            str(POC_CS),
        ],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
    )
    dt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    if proc.returncode != 0:
        raise RuntimeError(f"csc failed ({proc.returncode}): {proc.stdout}\n{proc.stderr}")
    # Grant AgyDesktopAgent RX on OUT_DIR so Child Session can execute it
    subprocess.run(
        ["icacls", str(OUT_DIR), "/grant", "AgyDesktopAgent:(OI)(CI)RX", "/Q"],
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return {"compiled": True, "compileMs": dt_ms, "exeBytes": POC_EXE.stat().st_size}


def bench_wsl2() -> dict:
    res = {}
    t0 = time.perf_counter()
    p1 = subprocess.run(
        ["wsl", "-d", "<WSL_DISTRO>", "--", "sh", "-c", "uname -r && id && ls -d /mnt/c /mnt/d 2>/dev/null | tr '\\n' ' '"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    res["warmExecMs"] = round((time.perf_counter() - t0) * 1000.0, 1)
    res["stdout"] = p1.stdout.strip()

    # Check if host /mnt/c is exposed by default and whether unshare/network isolation works
    p2 = subprocess.run(
        ["wsl", "-d", "<WSL_DISTRO>", "--", "sh", "-c", "cat /etc/wsl.conf 2>/dev/null || echo NO_WSL_CONF"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    res["wslConf"] = p2.stdout.strip()

    # Check vmmemWSL memory footprint right now
    pm = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            "$p=Get-Process vmmemWSL -ErrorAction SilentlyContinue; if($p){ @{wsMB=[math]::Round($p.WorkingSet64/1MB,1); privMB=[math]::Round($p.PrivateMemorySize64/1MB,1)} | ConvertTo-Json -Compress } else { '{}' }",
        ],
        capture_output=True,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    res["vmmemWSL"] = json.loads(pm.stdout.strip() or "{}")
    return res


def main() -> None:
    report = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}

    print("=== [1/3] Compiling AppContainerPoc.exe ===")
    report["build"] = compile_poc()
    print(report["build"])

    secret_file = ROOT / "ARCHITECTURE.md"

    # Test 1: Run on Host Session 1 (CLI probe only, no GUI popup on host desktop!)
    print("\n=== [2/3] AppContainer + JobObject PoC (Host Session 1, CLI probe) ===")
    sb_host = OUT_DIR / "_tmp_sb_host"
    out_host = OUT_DIR / "ac_host_result.json"
    if sb_host.exists():
        shutil.rmtree(sb_host, ignore_errors=True)
    p_host = subprocess.run(
        [str(POC_EXE), "--run", str(sb_host), str(secret_file), str(out_host)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    report["appContainerHost"] = json.loads(out_host.read_text(encoding="utf-8")) if out_host.exists() else {"err": p_host.stdout + p_host.stderr}
    shutil.rmtree(sb_host, ignore_errors=True)
    print(json.dumps(report["appContainerHost"], indent=2))

    # Test 2: Run INSIDE Child Session N (as non-Admin AgyDesktopAgent, WITH GUI notepad test!)
    print("\n=== [3/3] AppContainer + JobObject PoC INSIDE Child Session N (CLI + GUI) ===")
    b = ChildSessionBackend(width=1280, height=800, launch_mode="auto", keep_session_alive=False)
    try:
        info = b.create()
        print(f"Child Session ready: sid={info['sessionId']} user={info['user']} isAdmin={info['isAdmin']}")
        up = b.uploadFile(str(POC_EXE), "AppContainerPoc.exe")
        ws_exe = up["agentPath"]
        sb_child = str(b.workspace_dir / "_tmp_sb_child")
        out_child = str(b.workspace_dir / "ac_child_result.json")
        if Path(out_child).exists():
            Path(out_child).unlink()
        # Use a host secret file without spaces or safely quoted inside cmd
        host_secret = r"C:\Windows\win.ini"
        # Also create a real Administrator-only secret file under %LOCALAPPDATA%\AgyComputer\agent_cred.dpapi
        dpapi_secret = str(Path(os.environ["LOCALAPPDATA"]) / "AgyComputer" / "agent_cred.dpapi")
        ex = b.exec(f"{ws_exe} --run {sb_child} {dpapi_secret} {out_child} --gui-test", timeout_ms=30000)
        print("In-session exec exitCode:", ex["exitCode"])
        if Path(out_child).exists():
            report["appContainerChildSession"] = json.loads(Path(out_child).read_text(encoding="utf-8"))
        else:
            report["appContainerChildSession"] = {"exitCode": ex["exitCode"], "stdout": ex["stdout"], "stderr": ex["stderr"]}
        shutil.rmtree(sb_child, ignore_errors=True)
    finally:
        b.destroy(logoff=True)

    print("\n=== WSL2 Micro-VM Baseline ===")
    report["wsl2"] = bench_wsl2()
    print(json.dumps(report["wsl2"], indent=2))

    REPORT_JSON.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved isolation PoC report -> {REPORT_JSON}")


if __name__ == "__main__":
    main()
