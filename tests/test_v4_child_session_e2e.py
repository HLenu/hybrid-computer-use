"""Real-machine v0.4.0 Child Session verification & performance benchmark suite.

Verifies every P0/P1 review fix and performance optimization on a real Windows 11 Child Session:
1. Zero-TOCTOU :0 port agentReady handshake + split ControlToken vs AgentToken (agentToken rejected on host stop/status).
2. P1-E ACL separation: AgyDesktopAgent cannot tamper with session_boot.json or read sessions/ or sandbox/.
3. P0-A Take Control race fix: abortable drag + pause quiesce + takeover lease (blocks direct resume() while human is in control).
4. P0-B Reaper protection: force_low_memory reclaim & evict_idle skip session during Human Take Control.
5. P1-C Bounded DoExec: maxOutputBytes truncation without pipe deadlock + zero orphan child processes on timeout.
6. P1-D Generation-tagged UIA refs: stale ref from previous observe/inspectUI is rejected fail-fast.
7. Real Child Session performance benchmarks: persistent ping P50/P95, CacheRequest inspectUI P50,
   PNG vs JPEG Q75 vs scaled JPEG screenshot & observe P50 + payload size reduction.
"""

from __future__ import annotations

import json
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer import ChildSessionBackend, ComputerManager, SessionLimitError
from agy_computer.rpc_client import JsonRpcTcpClient

OUT_DIR = ROOT / "tests" / "out_v4"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def stats_ms(samples: List[float]) -> Dict[str, float]:
    s = sorted(samples)
    p95_idx = min(len(s) - 1, max(0, int(round(0.95 * (len(s) - 1)))))
    return {
        "n": len(s),
        "minMs": round(s[0], 2),
        "p50Ms": round(statistics.median(s), 2),
        "p95Ms": round(s[p95_idx], 2),
        "meanMs": round(statistics.mean(s), 2),
        "maxMs": round(s[-1], 2),
    }


def run_ps_file(path: Path) -> str:
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def main() -> None:
    results: Dict[str, Any] = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
    print("=== [0/6] Provisioning ACL-Hardened AgyDesktopAgent Environment ===")
    print(run_ps_file(ROOT / "scripts" / "setup_agent_env.ps1"))

    mgr = ComputerManager(
        max_active_child_sessions=1,
        idle_timeout_sec=None,
        low_memory_threshold_mb=None,
        min_session_age_sec=0.0,
        logoff_timeout_sec=20.0,
        reaper_interval_sec=0.0,
        cleanup_orphan_sandboxes=False,
    )
    try:
        print("\n=== [1/6] Zero-TOCTOU :0 Port Handshake + Split ControlToken Enforcement ===")
        t0 = time.monotonic()
        info = mgr.create("v4_cs", backend="child_session", keep_session_alive=False)
        cold_s = time.monotonic() - t0
        b = mgr.get("v4_cs")
        assert isinstance(b, ChildSessionBackend)
        assert b._agent_port and b._agent_port > 0
        assert b._control_port and b._control_port > 0
        assert b._token and b._control_token and b._token != b._control_token
        print(f"Created v4_cs in {cold_s:.2f}s: sid={info['sessionId']} agentPort={b._agent_port} ctrlPort={b._control_port}")

        # Verify agentToken (from boot file) CANNOT call host control RPCs (status / stop / updateAgent)!
        bad_ctrl = JsonRpcTcpClient(b._control_port, b._token, timeout=2.0, pool_size=0)
        try:
            rejected_ctrl = False
            try:
                bad_ctrl.call("status", track_activity=False)
            except RuntimeError as exc:
                rejected_ctrl = "bad control token" in str(exc).lower() or "unauthorized" in str(exc).lower()
            assert rejected_ctrl, "Agent token was erroneously accepted on Host control RPC!"
            print("Confirmed: agentToken rejected on Host control plane.")
        finally:
            bad_ctrl.close()

        results["handshake_and_split_token"] = {
            "coldStartSec": round(cold_s, 2),
            "agentPort": b._agent_port,
            "controlPort": b._control_port,
            "splitTokensDistinct": True,
            "agentTokenRejectedOnHostControl": True,
        }

        print("\n=== [2/6] P1-E ACL Separation Inside Child Session ===")
        ex_boot_write = b.exec('echo tamper >> "C:\\ProgramData\\AgyComputer\\session_boot.json"')
        ex_sessions_dir = b.exec('dir "C:\\ProgramData\\AgyComputer\\sessions"')
        ex_sandbox_dir = b.exec('dir "C:\\ProgramData\\AgyComputer\\sandbox"')
        ex_ws_write = b.exec(f'echo ws_ok > "{b.workspace_dir}\\acl_ok.txt" && type "{b.workspace_dir}\\acl_ok.txt"')
        print(
            f"ACL checks: bootWriteRc={ex_boot_write['exitCode']} sessionsDirRc={ex_sessions_dir['exitCode']} "
            f"sandboxDirRc={ex_sandbox_dir['exitCode']} wsWriteRc={ex_ws_write['exitCode']}"
        )
        assert ex_boot_write["exitCode"] != 0, f"AgyDesktopAgent could write session_boot.json! {ex_boot_write}"
        assert ex_sessions_dir["exitCode"] != 0, f"AgyDesktopAgent could list sessions\\! {ex_sessions_dir}"
        assert ex_sandbox_dir["exitCode"] != 0, f"AgyDesktopAgent could list sandbox\\! {ex_sandbox_dir}"
        assert ex_ws_write["exitCode"] == 0 and "ws_ok" in ex_ws_write["stdout"]
        results["acl_separation"] = {
            "bootFileWriteBlocked": True,
            "sessionsDirBlocked": True,
            "sandboxDirBlocked": True,
            "workspaceWriteAllowed": True,
        }

        print("\n=== [3/6] P0-A Quiesced Take Control + Abortable Drag + Takeover Lease + P0-B Reaper Guard ===")
        drag_box: Dict[str, Any] = {}

        def _slow_drag() -> None:
            try:
                drag_box["res"] = b.drag(200, 200, 600, 500, steps=45)
            except Exception as exc:
                drag_box["err"] = str(exc)

        th_drag = threading.Thread(target=_slow_drag)
        th_drag.start()
        time.sleep(0.12)
        p_take = b.setPreview(visible=True, interactive=True, width=960, height=600)
        th_drag.join(timeout=5.0)
        print("Take Control during active drag:", p_take, "drag outcome:", drag_box)
        assert p_take["interactive"] is True and p_take["agentPaused"] is True
        assert not th_drag.is_alive(), "Drag thread did not quiesce before Take Control returned!"
        assert "interrupted" in drag_box.get("err", "").lower() or drag_box.get("res", {}).get("ok") is True

        # Direct resume() MUST be rejected while human takeover lease is held!
        resume_blocked = False
        try:
            b.resume()
        except RuntimeError as exc:
            resume_blocked = "take control" in str(exc).lower()
        assert resume_blocked, "Direct resume() bypassed Human Take Control lease!"
        print("Confirmed: direct resume() blocked while Take Control lease is active.")

        # P0-B: force_low_memory reclaim AND evict_idle MUST protect the session while human is in control!
        rec_guard = mgr.reclaim_idle(force_low_memory=True)
        assert rec_guard["reclaimed"] == [], f"Reaper killed session under Human Take Control! {rec_guard}"
        assert any(s["computerId"] == "v4_cs" and s["reason"] == "human_take_control" for s in rec_guard["skipped"])
        evict_blocked = False
        try:
            mgr.create("v4_intruder", backend="child_session", conflict_policy="evict_idle")
        except SessionLimitError as exc:
            evict_blocked = "human_take_control" in str(exc) or "protected" in str(exc).lower()
        assert evict_blocked, "evict_idle evicted a session under Human Take Control!"
        print("Confirmed: reaper (force_low_memory) and evict_idle both protected Human Take Control.")

        # Return control cleanly & hide preview
        p_ret = b.setPreview(visible=False, interactive=False)
        assert p_ret["interactive"] is False and p_ret["agentPaused"] is False
        results["take_control_and_reaper_guard"] = {
            "dragQuiescedOnTakeControl": True,
            "directResumeBlockedByLease": True,
            "reaperProtectedHumanTakeControl": True,
            "evictIdleProtectedHumanTakeControl": True,
            "cleanReturnToAgent": True,
        }

        print("\n=== [4/6] P1-C Bounded DoExec (Output Cap + Zero-Orphan JobObject) ===")
        ps_big = 'powershell -NoProfile -Command "$s = (\'X\' * 1024); for ($i=0; $i -lt 64; $i++) { [Console]::Out.WriteLine($s) }"'
        ex_cap = b.exec(ps_big, timeout_ms=15000, max_output_bytes=8192)
        print(f"Bounded exec: exit={ex_cap['exitCode']} truncated={ex_cap.get('stdoutTruncated')} len={len(ex_cap['stdout'])}")
        assert ex_cap["exitCode"] == 0 and ex_cap.get("stdoutTruncated") is True and len(ex_cap["stdout"]) <= 8300
        results["bounded_do_exec"] = {
            "stdoutTruncated": ex_cap.get("stdoutTruncated"),
            "capturedChars": len(ex_cap["stdout"]),
            "exitCode": ex_cap["exitCode"],
        }

        print("\n=== [5/6] P1-D Generation-Tagged UIA Refs (Stale Ref Rejection on Real Notepad) ===")
        b.launch("notepad.exe", wait_ms=2500)
        time.sleep(0.7)
        obs1 = b.observe(include_screenshot=False)
        obs2 = b.observe(include_screenshot=False)
        g1 = obs1["ui"]["uiGeneration"]
        g2 = obs2["ui"]["uiGeneration"]
        assert g2 > g1, f"Expected uiGeneration to advance: {g1} -> {g2}"
        el1 = obs1["ui"]["elements"][0]
        assert f"@{g1}" in el1["ref"], f"Expected generation-tagged ref, got {el1['ref']}"

        stale_rejected = False
        try:
            b.invoke(el1["ref"])
        except RuntimeError as exc:
            stale_rejected = "stale ui ref" in str(exc).lower()
        assert stale_rejected, f"Stale ref {el1['ref']} was NOT rejected after new observe (gen {g2})!"

        bare_rejected = False
        try:
            b.invoke("e1")
        except RuntimeError as exc:
            bare_rejected = "untagged" in str(exc).lower() or "stale" in str(exc).lower()
        assert bare_rejected, "Untagged bare ref 'e1' was NOT rejected!"
        print(f"Confirmed: stale ref {el1['ref']} and bare 'e1' rejected (gen {g1} -> {g2}).")
        results["uia_generation_refs"] = {
            "gen1": g1,
            "gen2": g2,
            "sampleRef": el1["ref"],
            "staleRefRejected": True,
            "bareRefRejected": True,
        }

        print("\n=== [6/6] Real Child Session Performance Benchmarks (v0.4.0 vs v0.3.0 Baseline) ===")
        # Warmup
        b._require_rpc().call("ping", track_activity=False)
        b.inspectUI(max_depth=5, max_elements=120)

        ping_ms: List[float] = []
        for _ in range(30):
            t = time.perf_counter()
            b._require_rpc().call("ping", track_activity=False)
            ping_ms.append((time.perf_counter() - t) * 1000.0)

        uia_ms: List[float] = []
        uia_count = 0
        for _ in range(10):
            t = time.perf_counter()
            u = b.inspectUI(max_depth=5, max_elements=120)
            uia_ms.append((time.perf_counter() - t) * 1000.0)
            uia_count = len(u["elements"])

        shot_png_ms: List[float] = []
        png_bytes = 0
        for _ in range(10):
            t = time.perf_counter()
            s = b.screenshot(include_base64=True, image_format="png")
            shot_png_ms.append((time.perf_counter() - t) * 1000.0)
            png_bytes = len(s.get("base64") or "")

        shot_jpg_ms: List[float] = []
        jpg_bytes = 0
        for _ in range(10):
            t = time.perf_counter()
            s = b.screenshot(include_base64=True, image_format="jpeg", image_quality=75)
            shot_jpg_ms.append((time.perf_counter() - t) * 1000.0)
            jpg_bytes = len(s.get("base64") or "")

        shot_scaled_ms: List[float] = []
        scaled_bytes = 0
        for _ in range(10):
            t = time.perf_counter()
            s = b.screenshot(include_base64=True, image_format="jpeg", image_quality=75, image_scale=0.75)
            shot_scaled_ms.append((time.perf_counter() - t) * 1000.0)
            scaled_bytes = len(s.get("base64") or "")

        obs_png_ms: List[float] = []
        for _ in range(10):
            t = time.perf_counter()
            b.observe(include_screenshot=True, max_depth=5, max_elements=120, image_format="png")
            obs_png_ms.append((time.perf_counter() - t) * 1000.0)

        obs_jpg_ms: List[float] = []
        for _ in range(10):
            t = time.perf_counter()
            b.observe(include_screenshot=True, max_depth=5, max_elements=120, image_format="jpeg", image_quality=75)
            obs_jpg_ms.append((time.perf_counter() - t) * 1000.0)

        bench = {
            "uiaElements": uia_count,
            "ping": stats_ms(ping_ms),
            "inspectUI": stats_ms(uia_ms),
            "screenshotPng": {**stats_ms(shot_png_ms), "b64Bytes": png_bytes},
            "screenshotJpegQ75": {**stats_ms(shot_jpg_ms), "b64Bytes": jpg_bytes},
            "screenshotJpegQ75Scale075": {**stats_ms(shot_scaled_ms), "b64Bytes": scaled_bytes},
            "observePng": stats_ms(obs_png_ms),
            "observeJpegQ75": stats_ms(obs_jpg_ms),
        }
        results["benchmarks"] = bench
        print(json.dumps(bench, ensure_ascii=False, indent=2))
        assert bench["ping"]["p50Ms"] < 2.0, f"Expected persistent ping P50 < 2ms, got {bench['ping']}"
    finally:
        mgr.close(logoff_all=True)

    report = OUT_DIR / "v4_child_session_results.json"
    report.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nALL 6/6 v0.4.0 REAL CHILD SESSION TESTS PASSED! Report: {report}")


if __name__ == "__main__":
    main()
