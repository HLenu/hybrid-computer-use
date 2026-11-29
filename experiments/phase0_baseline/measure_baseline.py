"""Phase 0 Reusable Baseline Measurement Script for Antigravity Windows Computer Use (v2).

Measures empirical host & Child Session metrics across:
  0. Host Idle (no Child Session)
  1. Single Child Session — Preview OFF (static + dynamic updates + per-op latency breakdown)
  2. Single Child Session — Preview ON (Watch-Only 960x600, static + dynamic updates)
  3. Single Child Session — Preview Hidden Again (static + dynamic updates, testing Opacity=0.01 overhead)
  4. Warm Keep-Alive (`destroy(logoff=False)`) + 3x Warm Attach Latency
  5. Existing-Profile Cold Re-Login Latency (`destroy(logoff=True)` -> `create()`)

Outputs:
  - experiments/phase0_baseline/baseline_report.json
  - Concise summary table on stdout
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer import ChildSessionBackend

OUT_DIR = Path(__file__).resolve().parent
REPORT_JSON = OUT_DIR / "baseline_report.json"


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def get_memory_status() -> Dict[str, float]:
    st = _MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        raise OSError("GlobalMemoryStatusEx failed")
    gb = 1024.0 ** 3
    used_phys = st.ullTotalPhys - st.ullAvailPhys
    commit_used = st.ullTotalPageFile - st.ullAvailPageFile
    return {
        "ramTotalGB": round(st.ullTotalPhys / gb, 2),
        "ramUsedGB": round(used_phys / gb, 2),
        "ramAvailGB": round(st.ullAvailPhys / gb, 2),
        "ramLoadPct": float(st.dwMemoryLoad),
        "commitUsedGB": round(commit_used / gb, 2),
    }


def sample_nvidia_gpu(samples: int = 5, interval_s: float = 0.5) -> Dict[str, Any]:
    rows = []
    for i in range(samples):
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.free,utilization.gpu,utilization.encoder,utilization.decoder",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parts = [p.strip() for p in proc.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 5:
                rows.append([float(x) for x in parts[:5]])
        if i + 1 < samples:
            time.sleep(interval_s)
    if not rows:
        return {"available": False}
    return {
        "available": True,
        "vramUsedMiB": round(statistics.mean(r[0] for r in rows), 1),
        "vramUsedMaxMiB": round(max(r[0] for r in rows), 1),
        "vramFreeMiB": round(statistics.mean(r[1] for r in rows), 1),
        "gpuUtilMeanPct": round(statistics.mean(r[2] for r in rows), 1),
        "gpuUtilMaxPct": round(max(r[2] for r in rows), 1),
        "gpuEncMeanPct": round(statistics.mean(r[3] for r in rows), 1),
        "gpuEncMaxPct": round(max(r[3] for r in rows), 1),
        "gpuDecMeanPct": round(statistics.mean(r[4] for r in rows), 1),
        "gpuDecMaxPct": round(max(r[4] for r in rows), 1),
    }


def sample_host_and_session_metrics(
    session_id: Optional[int] = None,
    host_pid: Optional[int] = None,
    sample_sec: float = 2.5,
) -> Dict[str, Any]:
    """Sample host CPU %, RAM, GPU (nvidia-smi + Windows GPU perf counters), and exact Session-N process RAM/VRAM."""
    sid_arg = -1 if session_id is None else int(session_id)
    hpid_arg = -1 if host_pid is None else int(host_pid)
    ps_script = f"""
$ErrorActionPreference = 'SilentlyContinue'
$sid = {sid_arg}
$hpid = {hpid_arg}

# 1. Host CPU % over 3 samples (0.8s apart)
$cpuSamples = (Get-Counter '\\Processor(_Total)\\% Processor Time' -SampleInterval 1 -MaxSamples 3).CounterSamples | ForEach-Object {{ $_.CookedValue }}
$cpuMean = if ($cpuSamples) {{ [math]::Round(($cpuSamples | Measure-Object -Average).Average, 2) }} else {{ -1 }}
$cpuMax = if ($cpuSamples) {{ [math]::Round(($cpuSamples | Measure-Object -Maximum).Maximum, 2) }} else {{ -1 }}

# 2. Session-N process tree footprint
$sessProcs = @()
if ($sid -gt 1) {{
    $sessProcs = Get-Process | Where-Object {{ $_.SessionId -eq $sid }}
}}
$sessWsMB = [math]::Round((($sessProcs | Measure-Object WorkingSet64 -Sum).Sum) / 1MB, 1)
$sessPrivMB = [math]::Round((($sessProcs | Measure-Object PrivateMemorySize64 -Sum).Sum) / 1MB, 1)
$sessTop = @($sessProcs | Sort-Object WorkingSet64 -Descending | Select-Object -First 8 | ForEach-Object {{
    @{{ name = $_.ProcessName; pid = $_.Id; wsMB = [math]::Round($_.WorkingSet64/1MB, 1); privMB = [math]::Round($_.PrivateMemorySize64/1MB, 1) }}
}})

# 3. Host bridge process (AgyChildSessionHost) footprint
$hostProcInfo = $null
if ($hpid -gt 0) {{
    $hp = Get-Process -Id $hpid -ErrorAction SilentlyContinue
    if ($hp) {{
        $hostProcInfo = @{{ pid = $hp.Id; name = $hp.ProcessName; wsMB = [math]::Round($hp.WorkingSet64/1MB, 1); privMB = [math]::Round($hp.PrivateMemorySize64/1MB, 1); cpuSec = [math]::Round($hp.CPU, 2) }}
    }}
}}

# 4. Windows GPU Engine VideoEncode & 3D counters + per-process Dedicated VRAM
$gpuEncWin = 0.0
$gpu3dWin = 0.0
$engCounters = (Get-Counter '\\GPU Engine(*)\\Utilization Percentage' -ErrorAction SilentlyContinue).CounterSamples
if ($engCounters) {{
    $gpuEncWin = [math]::Round((($engCounters | Where-Object {{ $_.InstanceName -match 'engtype_VideoEncode' }} | Measure-Object CookedValue -Sum).Sum), 2)
    $gpu3dWin = [math]::Round((($engCounters | Where-Object {{ $_.InstanceName -match 'engtype_3D' }} | Measure-Object CookedValue -Sum).Sum), 2)
}}

$sessVramMB = 0.0
$hostVramMB = 0.0
$pidSet = @{{}}
foreach ($p in $sessProcs) {{ $pidSet[$p.Id] = $true }}
$memCounters = (Get-Counter '\\GPU Process Memory(*)\\Dedicated Usage' -ErrorAction SilentlyContinue).CounterSamples
if ($memCounters) {{
    foreach ($mc in $memCounters) {{
        if ($mc.InstanceName -match 'pid_(\\d+)_') {{
            $mpid = [int]$matches[1]
            $mb = $mc.CookedValue / 1MB
            if ($pidSet.ContainsKey($mpid)) {{ $sessVramMB += $mb }}
            if ($hpid -gt 0 -and $mpid -eq $hpid) {{ $hostVramMB += $mb }}
        }}
    }}
}}

@{{
    hostCpuMeanPct = $cpuMean
    hostCpuMaxPct = $cpuMax
    sessionProcCount = $sessProcs.Count
    sessionWsMB = $sessWsMB
    sessionPrivMB = $sessPrivMB
    sessionVramMB = [math]::Round($sessVramMB, 1)
    sessionTopProcs = $sessTop
    hostBridge = $hostProcInfo
    hostBridgeVramMB = [math]::Round($hostVramMB, 1)
    winGpu3dPct = $gpu3dWin
    winGpuVideoEncodePct = $gpuEncWin
}} | ConvertTo-Json -Depth 4 -Compress
"""
    # Run PS counter collection in parallel with nvidia-smi sampling
    ps_proc = subprocess.Popen(
        ["powershell", "-NoProfile", "-Command", ps_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    nv = sample_nvidia_gpu(samples=5, interval_s=max(0.3, sample_sec / 5.0))
    stdout, stderr = ps_proc.communicate(timeout=30)
    ps_data = json.loads(stdout.strip()) if stdout.strip() else {"error": stderr.strip()}
    mem = get_memory_status()
    return {
        "memory": mem,
        "nvidia": nv,
        "windows": ps_data,
    }


def summarize_latencies(samples_ms: List[float]) -> Dict[str, float]:
    s = sorted(samples_ms)
    n = len(s)
    p50 = s[n // 2] if n else 0.0
    p95 = s[min(n - 1, int(n * 0.95))] if n else 0.0
    return {
        "n": n,
        "minMs": round(s[0], 2) if n else 0.0,
        "p50Ms": round(p50, 2),
        "p95Ms": round(p95, 2),
        "meanMs": round(statistics.mean(s), 2) if n else 0.0,
        "maxMs": round(s[-1], 2) if n else 0.0,
    }


def bench_op(fn, n: int = 10) -> Dict[str, float]:
    vals = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        vals.append((time.perf_counter() - t0) * 1000.0)
    return summarize_latencies(vals)


def start_in_session_repaint_activity(b: ChildSessionBackend) -> None:
    """Trigger continuous UI updates inside Child Session (Notepad typing/scrolling burst) for dynamic GPU encode test."""
    # Spawn a lightweight PowerShell animation window inside the Child Session for 6s
    cmd = (
        "powershell -NoProfile -WindowStyle Normal -Command \""
        "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
        "$f=New-Object Windows.Forms.Form; $f.Width=800; $f.Height=500; $f.Text='AGY_BENCH_ANIM'; "
        "$i=0; $t=New-Object Windows.Forms.Timer; $t.Interval=33; "
        "$t.Add_Tick({ $script:i++; $f.BackColor=[Drawing.Color]::FromArgb(($i*17)%255,($i*31)%255,($i*53)%255); $f.Text='Frame '+$i; if($i -gt 180){$t.Stop();$f.Close()} }); "
        "$f.Add_Shown({$t.Start()}); [void]$f.ShowDialog()\""
    )
    b.launch("cmd.exe", args=f"/c {cmd}", wait_ms=800)


def run_ps_script(script_path: Path) -> str:
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def main() -> None:
    report: Dict[str, Any] = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}

    print("=== [0/5] Measuring Host Idle Baseline (No Child Session) ===")
    report["state0_host_idle"] = sample_host_and_session_metrics()
    print(json.dumps(report["state0_host_idle"], indent=2))

    print("\n=== Provisioning v2 Environment (setup_agent_env.ps1) ===")
    print(run_ps_script(ROOT / "scripts" / "setup_agent_env.ps1").strip())

    b = ChildSessionBackend(width=1280, height=800, launch_mode="auto", keep_session_alive=True)
    try:
        print("\n=== [1/5] Cold Create (Fresh User) + Single Child Session (Preview OFF) ===")
        t0 = time.perf_counter()
        info = b.create()
        cold_fresh_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        sid = int(info["sessionId"])
        hpid = int(b._host_pid)
        print(f"Cold create (fresh user): {cold_fresh_ms} ms | sessionId={sid} | hostPid={hpid}")

        # Open Notepad so UIA + screenshot work on a realistic desktop
        b.launch("notepad.exe", wait_ms=2500)
        time.sleep(1.0)
        b.type("Phase 0 Baseline Measurement — Antigravity Windows Computer Use v2")
        time.sleep(0.5)

        report["state1_child_preview_off_static"] = sample_host_and_session_metrics(session_id=sid, host_pid=hpid)
        print("State 1 (Preview OFF, static):", json.dumps(report["state1_child_preview_off_static"]["windows"]))

        print("\n=== Per-Operation Latencies (N=10, Preview OFF) ===")
        tmp_png = str(OUT_DIR / "_tmp_bench_shot.png")
        latencies = {
            "coldCreateFreshUserMs": cold_fresh_ms,
            "ping": bench_op(lambda: b._require_rpc().call("ping"), n=10),
            "screenshotNoBase64NoSave": bench_op(lambda: b.screenshot(include_base64=False), n=10),
            "screenshotBase64Only": bench_op(lambda: b.screenshot(include_base64=True), n=10),
            "screenshotSaveAndBase64": bench_op(lambda: b.screenshot(save_path=tmp_png, include_base64=True), n=10),
            "inspectUI": bench_op(lambda: b.inspectUI(), n=10),
            "observePlain": bench_op(lambda: b.observe(include_screenshot=True, annotate=False), n=10),
            "observeAnnotatedSoM": bench_op(lambda: b.observe(include_screenshot=True, annotate=True), n=10),
            "click": bench_op(lambda: b.click(400, 300), n=5),
        }
        if Path(tmp_png).exists():
            Path(tmp_png).unlink()
        report["latencies"] = latencies
        print(json.dumps(latencies, indent=2))

        print("\n=== [2/5] Preview ON (960x600 Watch-Only, Static & Dynamic 30fps Repaint) ===")
        b.setPreview(visible=True, interactive=False, width=960, height=600)
        time.sleep(1.0)
        report["state2_child_preview_on_static"] = sample_host_and_session_metrics(session_id=sid, host_pid=hpid)
        start_in_session_repaint_activity(b)
        time.sleep(0.5)
        report["state2b_child_preview_on_dynamic"] = sample_host_and_session_metrics(session_id=sid, host_pid=hpid)
        time.sleep(4.5)  # wait for animation form to auto-close

        print("\n=== [3/5] Preview Hidden Again (Opacity=0.01, Static & Dynamic 30fps Repaint) ===")
        b.setPreview(visible=False)
        time.sleep(1.0)
        report["state3_child_preview_hidden_static"] = sample_host_and_session_metrics(session_id=sid, host_pid=hpid)
        start_in_session_repaint_activity(b)
        time.sleep(0.5)
        report["state3b_child_preview_hidden_dynamic"] = sample_host_and_session_metrics(session_id=sid, host_pid=hpid)
        time.sleep(4.5)

        print("\n=== [4/5] Warm Keep-Alive & 3x Warm Attach Latency ===")
        b.destroy(logoff=False)
        time.sleep(0.5)
        report["state4_warm_keepalive_detached"] = sample_host_and_session_metrics(session_id=sid, host_pid=hpid)

        warm_attach_ms = []
        for i in range(3):
            bw = ChildSessionBackend(width=1280, height=800, launch_mode="auto", keep_session_alive=True)
            tw0 = time.perf_counter()
            w_info = bw.create()
            dt = (time.perf_counter() - tw0) * 1000.0
            assert w_info.get("reconnected") is True, w_info
            warm_attach_ms.append(dt)
            bw.destroy(logoff=False)
        report["latencies"]["warmAttach"] = summarize_latencies(warm_attach_ms)
        print("Warm attach (3x):", report["latencies"]["warmAttach"])

        print("\n=== [5/5] Logoff + Existing-Profile Cold Re-Login Latency ===")
        b_fin = ChildSessionBackend(width=1280, height=800, launch_mode="auto", keep_session_alive=False)
        b_fin.create()
        b_fin.destroy(logoff=True)
        time.sleep(2.5)
        report["state5_after_logoff"] = sample_host_and_session_metrics()

        # Re-login with existing user profile (NOT deleted!)
        b_relogin = ChildSessionBackend(width=1280, height=800, launch_mode="auto", keep_session_alive=False)
        try:
            tr0 = time.perf_counter()
            re_info = b_relogin.create()
            cold_existing_ms = round((time.perf_counter() - tr0) * 1000.0, 1)
            report["latencies"]["coldCreateExistingProfileMs"] = cold_existing_ms
            print(f"Cold create (existing profile): {cold_existing_ms} ms | sessionId={re_info['sessionId']}")
        finally:
            b_relogin.destroy(logoff=True)
    except Exception:
        b.destroy(logoff=True)
        raise

    REPORT_JSON.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved full baseline report -> {REPORT_JSON}")


if __name__ == "__main__":
    main()
