"""Micro-benchmark for observe (UIA walk), screenshot (PNG vs JPEG), and ping RTT.

Run before and after performance optimizations to capture real-machine P50/P95 numbers.
Supports both hidden_desktop (default, zero-setup) and child_session (--backend child_session).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer import ChildSessionBackend, HiddenDesktopBackend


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


def run_benchmark(backend_name: str, iterations: int, jpeg: bool, keep_alive: bool) -> Dict[str, Any]:
    if backend_name == "child_session":
        b: Any = ChildSessionBackend(computer_id="bench", keep_session_alive=keep_alive)
    else:
        b = HiddenDesktopBackend(computer_id="bench")

    t_create = time.perf_counter()
    info = b.create()
    create_ms = (time.perf_counter() - t_create) * 1000.0
    try:
        # Launch Notepad so UIA has a realistic non-trivial window & control hierarchy.
        b.launch("notepad.exe", wait_ms=1500)
        time.sleep(0.5)

        # Warmup
        b._require_rpc().call("ping", track_activity=False)
        warm_ui = b.inspectUI(max_depth=5, max_elements=120)
        el_count = len(warm_ui.get("elements", []))

        # 1. Ping RTT
        ping_ms: List[float] = []
        for _ in range(max(iterations * 2, 20)):
            t0 = time.perf_counter()
            b._require_rpc().call("ping", track_activity=False)
            ping_ms.append((time.perf_counter() - t0) * 1000.0)

        # 2. UIA inspectUI only
        uia_ms: List[float] = []
        for _ in range(iterations):
            t0 = time.perf_counter()
            res = b.inspectUI(max_depth=5, max_elements=120)
            uia_ms.append((time.perf_counter() - t0) * 1000.0)
            el_count = len(res.get("elements", []))

        # 3. Screenshot PNG (base64=True)
        shot_png_ms: List[float] = []
        png_b64_len = 0
        for _ in range(iterations):
            t0 = time.perf_counter()
            s = b.screenshot(include_base64=True)
            shot_png_ms.append((time.perf_counter() - t0) * 1000.0)
            png_b64_len = len(s.get("base64") or "")

        # 4. Observe (PNG)
        obs_png_ms: List[float] = []
        for _ in range(iterations):
            t0 = time.perf_counter()
            b.observe(include_screenshot=True, max_depth=5, max_elements=120)
            obs_png_ms.append((time.perf_counter() - t0) * 1000.0)

        result: Dict[str, Any] = {
            "backend": backend_name,
            "createMs": round(create_ms, 2),
            "uiaElements": el_count,
            "ping": stats_ms(ping_ms),
            "inspectUI": stats_ms(uia_ms),
            "screenshotPng": {**stats_ms(shot_png_ms), "b64Bytes": png_b64_len},
            "observePng": stats_ms(obs_png_ms),
            "info": {k: info.get(k) for k in ("backend", "sessionId", "screenWidth", "screenHeight")},
        }

        # 5. Optional JPEG + scaled screenshot & observe (available in v0.4.0+)
        if jpeg:
            shot_jpg_ms: List[float] = []
            jpg_b64_len = 0
            for _ in range(iterations):
                t0 = time.perf_counter()
                s = b.screenshot(include_base64=True, image_format="jpeg", image_quality=75)
                shot_jpg_ms.append((time.perf_counter() - t0) * 1000.0)
                jpg_b64_len = len(s.get("base64") or "")

            obs_jpg_ms: List[float] = []
            for _ in range(iterations):
                t0 = time.perf_counter()
                b.observe(include_screenshot=True, max_depth=5, max_elements=120, image_format="jpeg", image_quality=75)
                obs_jpg_ms.append((time.perf_counter() - t0) * 1000.0)

            result["screenshotJpegQ75"] = {**stats_ms(shot_jpg_ms), "b64Bytes": jpg_b64_len}
            result["observeJpegQ75"] = stats_ms(obs_jpg_ms)

        return result
    finally:
        if backend_name == "child_session":
            b.destroy(logoff=not keep_alive)
        else:
            b.destroy()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", choices=["hidden_desktop", "child_session"], default="hidden_desktop")
    ap.add_argument("--iterations", type=int, default=10)
    ap.add_argument("--jpeg", action="store_true")
    ap.add_argument("--keep-alive", action="store_true")
    args = ap.parse_args()
    res = run_benchmark(args.backend, args.iterations, args.jpeg, args.keep_alive)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
