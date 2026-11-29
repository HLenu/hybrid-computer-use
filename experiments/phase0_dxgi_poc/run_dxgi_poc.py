"""Phase 0 DXGI Desktop Duplication vs BitBlt Empirical Benchmark Runner.

1. Compiles DxgiVsBitBltBench.cs with CommonAssemblyInfo + app.manifest (x64, zero NuGet deps) and records 360 AV behavior.
2. Runs on Host Session 1 (--frames 20 --animate 0, zero host UI disturbance) to verify DXGI works on physical RTX 4060 output.
3. Runs INSIDE Child Session N (as non-Admin AgyDesktopAgent, --frames 30 --animate 1) to empirically test:
   - What DXGI adapters & outputs exist inside a Child Session (RTX 4060 vs Microsoft Remote Display Adapter / Indirect Display)
   - Whether IDXGIOutput1::DuplicateOutput succeeds or fails (exact HRESULT!) inside a Child Session
   - Head-to-head BitBlt vs DXGI latency (dynamic & static timeout skip), PNG vs JPEG Q85 vs Base64 breakdown, DPI awareness, RAM/VRAM delta, and pixel integrity checksum!
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer import ChildSessionBackend

OUT_DIR = Path(__file__).resolve().parent
BENCH_CS = OUT_DIR / "DxgiVsBitBltBench.cs"
BENCH_EXE = OUT_DIR / "DxgiVsBitBltBench.exe"
REPORT_JSON = OUT_DIR / "dxgi_report.json"


def compile_bench() -> dict:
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
            f"/out:{BENCH_EXE}",
            "/r:System.Windows.Forms.dll",
            "/r:System.Drawing.dll",
            "/r:System.Web.Extensions.dll",
            common,
            str(BENCH_CS),
        ],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
    )
    dt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    if proc.returncode != 0:
        raise RuntimeError(f"csc failed ({proc.returncode}): {proc.stdout}\n{proc.stderr}")
    subprocess.run(
        ["icacls", str(OUT_DIR), "/grant", "AgyDesktopAgent:(OI)(CI)RX", "/Q"],
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return {"compiled": True, "compileMs": dt_ms, "exeBytes": BENCH_EXE.stat().st_size}


def main() -> None:
    report = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}

    print("=== [1/3] Compiling DxgiVsBitBltBench.exe ===")
    report["build"] = compile_bench()
    print(report["build"])

    print("\n=== [2/3] Running DXGI vs BitBlt on Host Session 1 (static, zero disturbance) ===")
    host_out = OUT_DIR / "host_dxgi_result.json"
    p_host = subprocess.run(
        [str(BENCH_EXE), "--frames", "15", "--animate", "0", "--out", str(host_out)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    report["hostSession1"] = json.loads(host_out.read_text(encoding="utf-8")) if host_out.exists() else {"rc": p_host.returncode, "out": p_host.stdout, "err": p_host.stderr}
    print("Host Session 1 DXGI supported:", report["hostSession1"].get("dxgi", {}).get("supported"), "hr:", report["hostSession1"].get("dxgi", {}).get("duplicateOutputHr"))

    print("\n=== [3/3] Running DXGI vs BitBlt INSIDE Child Session N (dynamic + static) ===")
    b = ChildSessionBackend(width=1280, height=800, launch_mode="auto", keep_session_alive=False)
    try:
        info = b.create()
        print(f"Child Session ready: sid={info['sessionId']} user={info['user']}")
        up = b.uploadFile(str(BENCH_EXE), "DxgiVsBitBltBench.exe")
        ws_exe = up["agentPath"]  # C:\ProgramData\AgyComputer\workspace\DxgiVsBitBltBench.exe (no spaces!)
        child_out = b.workspace_dir / "child_dxgi_result.json"
        if child_out.exists():
            child_out.unlink()

        # Run inside Child Session (Preview OFF first, then also test with Preview ON!)
        ex_off = b.exec(f"{ws_exe} --frames 30 --animate 1 --out {child_out}", timeout_ms=45000)
        print("Child Session (Preview OFF) exitCode:", ex_off["exitCode"])
        if child_out.exists():
            report["childSessionPreviewOff"] = json.loads(child_out.read_text(encoding="utf-8"))
        else:
            report["childSessionPreviewOff"] = ex_off

        # Also test with Preview ON (960x600) to see if DXGI output changes when preview window is visible
        child_out_on = b.workspace_dir / "child_dxgi_preview_on.json"
        if child_out_on.exists():
            child_out_on.unlink()
        b.setPreview(visible=True, interactive=False, width=960, height=600)
        time.sleep(0.5)
        ex_on = b.exec(f"{ws_exe} --frames 20 --animate 1 --out {child_out_on}", timeout_ms=45000)
        b.setPreview(visible=False)
        print("Child Session (Preview ON) exitCode:", ex_on["exitCode"])
        if child_out_on.exists():
            report["childSessionPreviewOn"] = json.loads(child_out_on.read_text(encoding="utf-8"))
        else:
            report["childSessionPreviewOn"] = ex_on
    finally:
        b.destroy(logoff=True)

    REPORT_JSON.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved DXGI PoC report -> {REPORT_JSON}")


if __name__ == "__main__":
    main()
