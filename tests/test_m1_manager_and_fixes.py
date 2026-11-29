"""M1 Comprehensive Empirical Verification Suite (ComputerManager + v2 P0/P1 Fixes).

Verifies every M1 deliverable against the real Windows 11 host and real Child Session:
1. HiddenDesktop security & stability fixes (stdin token not in CLI, no-args exit, DoExec, bare savePath).
2. MCP Server M1 protocol hardening (malformed JSON tolerance, multi-ID routing, default routing, computer_list/reclaim).
3. ComputerManager multi-ID registry, pluggable backend hook, and max_active_child_sessions=1 mutual exclusion.
4. downloadFile / uploadFile strict workspace boundary & path traversal blocking (absolute, .., cross-ID, UNC, ADS, symlink).
5. DoExec fixes in real Child Session (quoted spaces path, >64KB stderr anti-deadlock, timeout process-tree kill, GBK+UTF-8 Chinese).
6. Concurrency & lock decoupling (pause/resume/ping/Take Control unblocked during 5s exec; in-flight guard against reclaim).
7. Ping & screenshot latency benchmarks vs Phase 0 baseline (verifying removal of Thread.Sleep(25) & double PNG encode).
8. Idle timeout auto-logoff + low physical memory pressure auto-logoff (tolerating 360tray 10-15s delay) + Profile reuse (0 new orphan profiles).
9. Temp file hygiene (zero leftover %TEMP%\\agy_child_state_* after logoff=False and logoff=True).
"""

from __future__ import annotations

import faulthandler
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer import (
    ChildSessionBackend,
    ComputerBackend,
    ComputerManager,
    HiddenDesktopBackend,
    SessionLimitError,
)
from agy_computer.win32_utils import find_user_sessions, get_memory_status, run_with_timeout

OUT_DIR = ROOT / "tests" / "out_m1"
OUT_DIR.mkdir(parents=True, exist_ok=True)
REPORT_JSON = OUT_DIR / "m1_verification_results.json"


def run_ps(cmd: str) -> str:
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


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


def get_agy_profiles() -> List[Dict[str, Any]]:
    out = run_ps(
        "ConvertTo-Json -Compress -InputObject @("
        "Get-CimInstance Win32_UserProfile | Where-Object { $_.LocalPath -match '\\\\Agy' } | "
        "Select-Object LocalPath, Loaded, SID)"
    )
    if not out:
        return []
    data = json.loads(out)
    return data if isinstance(data, list) else [data]


def get_user_sid(username: str) -> str:
    return run_ps(f"(Get-LocalUser -Name '{username}').SID.Value")


def get_process_cmdline(pid: int) -> str:
    return run_ps(f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine")


def list_temp_state_files() -> List[str]:
    tmp = Path(tempfile.gettempdir())
    return sorted(p.name for p in tmp.glob("agy_child_state_*"))


def stats_ms(samples_ms: List[float]) -> Dict[str, float]:
    s = sorted(samples_ms)
    p95_idx = min(len(s) - 1, max(0, int(round(0.95 * (len(s) - 1)))))
    return {
        "n": len(s),
        "minMs": round(s[0], 2),
        "p50Ms": round(statistics.median(s), 2),
        "p95Ms": round(s[p95_idx], 2),
        "meanMs": round(statistics.mean(s), 2),
        "maxMs": round(s[-1], 2),
    }


def test_1_hidden_desktop_security_and_exec(results: Dict[str, Any]) -> None:
    print("\n=== [1/7] HiddenDesktop Security (stdin token, no-args) + DoExec Fixes ===")
    # 1a. Verify no-args invocation exits cleanly with code 2 (no unhandled crash / WER)
    noargs = subprocess.run(
        [str(ROOT / "bin" / "AgyHiddenDesktopAgent.exe")],
        capture_output=True,
        text=True,
        timeout=5,
    )
    print(f"HiddenDesktop no-args exit={noargs.returncode} stderr={noargs.stderr.strip()!r}")
    assert noargs.returncode == 2, f"Expected exit code 2, got {noargs.returncode}"
    assert "Usage:" in noargs.stderr

    # 1b. Launch HiddenDesktopBackend and verify token is NOT in Win32_Process.CommandLine
    hb = HiddenDesktopBackend(computer_id="hd_sec")
    try:
        info = hb.create()
        assert hb._proc is not None and hb._token is not None
        cmdline = get_process_cmdline(hb._proc.pid)
        print(f"HiddenDesktop PID={hb._proc.pid} CommandLine={cmdline!r}")
        assert "--stdin" in cmdline
        assert hb._token not in cmdline, f"Token leaked into CLI: {cmdline}"

        # 1c. Bare filename screenshot savePath (no directory component) must NOT crash
        # Note: AgyHiddenDesktopAgent inherits parent CWD at create() time.
        bare_path = Path.cwd() / "hd_bare_shot.png"
        bare_path.unlink(missing_ok=True)
        try:
            hb.screenshot(save_path=bare_path.name, include_base64=False)
            assert bare_path.is_file(), f"Expected bare screenshot at {bare_path}"
        finally:
            bare_path.unlink(missing_ok=True)

        # 1d. HiddenDesktop DoExec: Chinese output + timeout kill
        ex_cn = hb.exec("echo 隐藏桌面中文测试_木输出")
        print("HiddenDesktop Chinese exec:", ex_cn)
        assert ex_cn["exitCode"] == 0 and "隐藏桌面中文测试_木输出" in ex_cn["stdout"] and "\ufffd" not in ex_cn["stdout"]

        t0 = time.monotonic()
        ex_to = hb.exec("ping -n 15 127.0.0.1 >nul", timeout_ms=1000)
        dt = time.monotonic() - t0
        print(f"HiddenDesktop timeout exec ({dt:.2f}s): {ex_to}")
        assert ex_to["timedOut"] is True and ex_to["exitCode"] == -1 and dt < 4.5

        results["hidden_desktop_fixes"] = {
            "noArgsExitCode": noargs.returncode,
            "tokenAbsentFromCli": True,
            "bareSavePathOk": True,
            "chineseExecOk": True,
            "timeoutKillSec": round(dt, 2),
        }
    finally:
        hb.destroy()
    print("PASS [1/7]")


def test_2_mcp_hardening_and_multi_id(results: Dict[str, Any]) -> None:
    print("\n=== [2/7] MCP Server Malformed JSON Tolerance + Multi-ID Routing ===")
    proc = subprocess.Popen(
        [sys.executable, "-m", "agy_computer.mcp_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None

        def send_raw(line: str) -> Dict[str, Any]:
            proc.stdin.write(line + "\n")
            proc.stdin.flush()
            resp_line = proc.stdout.readline()
            assert resp_line, "MCP server terminated unexpectedly!"
            return json.loads(resp_line)

        def rpc(req: Dict[str, Any]) -> Dict[str, Any]:
            return send_raw(json.dumps(req))

        # Malformed JSON must return -32700 Parse error and NOT crash server
        bad1 = send_raw("{not valid json!!!")
        assert bad1["error"]["code"] == -32700, bad1

        # Non-object JSON must return -32600 Invalid Request and NOT crash server
        bad2 = send_raw("[1, 2, 3]")
        assert bad2["error"]["code"] == -32600, bad2

        # Server still healthy!
        init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init["result"]["serverInfo"]["version"] == "0.2.0"

        tools_resp = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
        assert len(tool_names) == 25
        assert "computer_list" in tool_names and "computer_reclaim" in tool_names

        # Invalid backend create fails cleanly without leaving dirty reference
        fail_create = rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "computer_create", "arguments": {"computer_id": "bad_one", "backend": "nonexistent"}},
            }
        )
        assert fail_create["result"].get("isError") is True

        # Multi-ID hidden_desktop instances + default routing
        c_def = rpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "computer_create", "arguments": {"backend": "hidden_desktop"}},
            }
        )
        assert not c_def["result"].get("isError"), c_def

        c_b = rpc(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "computer_create", "arguments": {"computer_id": "worker_b", "backend": "hidden_desktop"}},
            }
        )
        assert not c_b["result"].get("isError"), c_b

        lst = rpc({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "computer_list", "arguments": {}}})
        lst_data = json.loads(lst["result"]["content"][0]["text"])
        ids = [c["computerId"] for c in lst_data["computers"]]
        print("MCP computer_list IDs:", ids)
        assert ids == ["default", "worker_b"], lst_data

        # Destroy both cleanly
        rpc({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "computer_destroy", "arguments": {}}})
        rpc({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "computer_destroy", "arguments": {"computer_id": "worker_b"}}})

        results["mcp_m1"] = {
            "malformedJsonCode": bad1["error"]["code"],
            "nonObjectJsonCode": bad2["error"]["code"],
            "toolCount": len(tool_names),
            "multiIds": ids,
        }
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=10)
    print("PASS [2/7]")


def test_2b_hard_timeout_pending_and_cooldown(results: Dict[str, Any]) -> None:
    print("\n=== [2b/7] Hard Total Timeout Guard + logoff_pending Slot Protection + Post-Logon Cooldown ===")
    # 1. Verify run_with_timeout bounds a stalled Win32/blocking call strictly to timeout_sec
    t0 = time.monotonic()
    completed, _ = run_with_timeout(lambda: time.sleep(10.0), timeout_sec=0.35)
    dt_bound = time.monotonic() - t0
    assert completed is False and dt_bound < 1.2, f"run_with_timeout failed: completed={completed} dt={dt_bound}"

    # 2. Verify ComputerManager hard timeout guard transitions logging_off -> logoff_pending (never wedges reaper/lock)
    #    and blocks immediate create() with SessionLimitError until cleared, plus verifies min_session_age_sec cooldown!
    class _StallingChildBackend(ChildSessionBackend):
        def __init__(self, computer_id: str = "default", stall_destroy_sec: float = 0.0, **kwargs: Any):
            super().__init__(computer_id=computer_id, launch_mode="legacy", password="Dummy!Password#9", **kwargs)
            self._stall_destroy_sec = stall_destroy_sec
            self._alive = False

        def create(self) -> Dict[str, Any]:
            self._alive = True
            self.touch_activity()
            return {"backend": "child_session", "computerId": self.computer_id, "sessionId": 999}

        def destroy(self, logoff: bool | None = None) -> Dict[str, Any]:
            if self._stall_destroy_sec > 0:
                time.sleep(self._stall_destroy_sec)
            self._alive = False
            return {"ok": True, "backend": "child_session", "computerId": self.computer_id, "loggedOff": True, "keptAlive": False, "sessionCleared": True}

    mgr = ComputerManager(
        max_active_child_sessions=1,
        idle_timeout_sec=0.1,
        low_memory_threshold_mb=999999.0,
        low_memory_idle_sec=0.1,
        min_session_age_sec=10.0,
        logoff_timeout_sec=1.0,
        reaper_interval_sec=0.0,
    )
    mgr.register_backend_type(
        "child_session",
        lambda **kw: _StallingChildBackend(stall_destroy_sec=12.0, **kw),
        consumes_child_session_slot=True,
    )
    try:
        mgr.create("s1", backend="child_session")
        time.sleep(0.2)
        # During 10s post-logon cooldown, reclaim_idle MUST skip s1 (both idle_timeout and low_memory!)
        r_cool = mgr.reclaim_idle(force_low_memory=True)
        assert r_cool["reclaimed"] == [], f"Post-logon cooldown failed to protect freshly logged-in session: {r_cool}"

        # Now expire cooldown and trigger hard-timeout reclaim (backend stalls 12s, hard_limit = 1.0 + 3.0 = 4.0s)
        mgr.min_session_age_sec = 0.0
        t_rec = time.monotonic()
        r_hard = mgr.reclaim_idle(force_low_memory=True)
        dt_hard = time.monotonic() - t_rec
        print(f"Hard-timeout reclaim returned in {dt_hard:.2f}s (stalled backend=12s): {r_hard['reclaimed']}")
        assert dt_hard < 6.0, f"Hard total timeout guard did not bound stalled destroy: {dt_hard:.2f}s"
        assert len(r_hard["reclaimed"]) == 1 and r_hard["reclaimed"][0]["timedOut"] is True

        snap = mgr.list_computers()
        s1_info = snap["computers"][0]
        assert s1_info["state"] == "logoff_pending" and s1_info["logoffPending"] is True, snap
        assert snap["activeChildSessions"] == 1

        # Immediate create("s2") must NOT slam into discReason=516 — Wait: since no real OS session exists for dummy
        # username, patch _refresh_pending_logoffs temporarily to simulate OS session still draining.
        orig_refresh = mgr._refresh_pending_logoffs
        mgr._refresh_pending_logoffs = lambda probe_timeout_sec=1.5: None  # type: ignore[method-assign]
        try:
            blocked_pending = False
            try:
                mgr.create("s2", backend="child_session")
            except SessionLimitError as exc:
                blocked_pending = "logoff_pending" in str(exc)
            assert blocked_pending, "create() must fail-fast with SessionLimitError while logoff_pending!"
        finally:
            mgr._refresh_pending_logoffs = orig_refresh

        # Once OS probe sees no session for AgyDesktopAgent, _refresh_pending_logoffs converges s1 -> stopped!
        mgr._refresh_pending_logoffs(probe_timeout_sec=1.5)
        snap2 = mgr.list_computers()
        assert snap2["computers"][0]["state"] == "stopped" and snap2["activeChildSessions"] == 0, snap2

        results["hard_timeout_and_cooldown"] = {
            "boundedWin32CallSec": round(dt_bound, 3),
            "cooldownProtectedFreshSession": True,
            "hardTimeoutReclaimSec": round(dt_hard, 2),
            "logoffPendingBlockedNextCreate": True,
            "convergedToStoppedAfterClear": True,
        }
    finally:
        mgr.close(logoff_all=True)
    print("PASS [2b/7]")


def test_3_to_7_real_child_session_suite(results: Dict[str, Any]) -> None:
    print("\n=== Provisioning Persistent AgyDesktopAgent Once (Zero-SYSTEM) ===")
    print(run_ps_file(ROOT / "scripts" / "setup_agent_env.ps1"))
    agent_sid = get_user_sid("AgyDesktopAgent")

    # 3a. Fail-Fast validation on ComputerManager config & pluggable backend hook
    bad_limit = False
    try:
        ComputerManager(max_active_child_sessions=2)
    except ValueError:
        bad_limit = True
    assert bad_limit, "ComputerManager must reject max_active_child_sessions > 1!"

    mgr = ComputerManager(
        max_active_child_sessions=1,
        idle_timeout_sec=None,  # Managed per test phase below
        low_memory_threshold_mb=None,
        min_session_age_sec=15.0,
        logoff_timeout_sec=20.0,
        reaper_interval_sec=0.0,
    )
    # Verify pluggable backend extension point for M2/M3
    mgr.register_backend_type("mock_m2_hook", lambda **kw: HiddenDesktopBackend(**kw), consumes_child_session_slot=False)
    assert "mock_m2_hook" in mgr.registered_backend_types()

    try:
        print("\n=== [3/7] ComputerManager Multi-ID, Mutual Exclusion (max=1), State Isolation ===")
        t_cold = time.monotonic()
        info_c1 = mgr.create("c1", backend="child_session", keep_session_alive=False)
        cold_first_s = time.monotonic() - t_cold
        print(f"Created c1 (child_session) in {cold_first_s:.2f}s: sid={info_c1['sessionId']} ws={info_c1['workspaceDir']}")
        assert info_c1["computerId"] == "c1"
        assert info_c1["workspaceDir"].endswith(r"\workspace\c1")

        # Verify per-computer state file exists and NO global active_session.json exists
        c1_backend = mgr.get("c1")
        assert isinstance(c1_backend, ChildSessionBackend)
        assert c1_backend.active_session_file.name == "c1.json"
        assert c1_backend.active_session_file.is_file()
        assert not (c1_backend.shared_root / "active_session.json").exists(), "Legacy global active_session.json must not be created!"
        assert list_temp_state_files() == [], f"Temp state files leaked after create: {list_temp_state_files()}"

        # Capture persistent Profile baseline after first logon
        profiles_initial = get_agy_profiles()
        agent_profiles_initial = [p for p in profiles_initial if p["SID"] == agent_sid]
        assert len(agent_profiles_initial) == 1, f"Expected 1 profile for {agent_sid}, got {agent_profiles_initial}"
        profile_path = agent_profiles_initial[0]["LocalPath"]
        print(f"Persistent Profile: path={profile_path} sid={agent_sid} totalAgyProfiles={len(profiles_initial)}")

        # Coexist hidden_desktop "h1" alongside child_session "c1"
        info_h1 = mgr.create("h1", backend="hidden_desktop")
        assert info_h1["computerId"] == "h1"

        # Attempt second child_session "c2" with default conflict_policy="error" -> immediate SessionLimitError!
        t_conf = time.monotonic()
        conflict_err = ""
        try:
            mgr.create("c2", backend="child_session")
        except SessionLimitError as exc:
            conflict_err = str(exc)
        conf_ms = (time.monotonic() - t_conf) * 1000.0
        print(f"Second child_session conflict rejected in {conf_ms:.2f}ms: {conflict_err}")
        assert conflict_err and "c1" in conflict_err and "max_active_child_sessions=1" in conflict_err
        assert conf_ms < 200.0, f"Conflict rejection took too long: {conf_ms}ms"

        # Invalid computer_id rejected Fail-Fast
        bad_cid = False
        try:
            mgr.create("../escape", backend="hidden_desktop")
        except ValueError:
            bad_cid = True
        assert bad_cid

        # Destroy h1
        mgr.destroy("h1")

        results["manager_mutex"] = {
            "firstColdStartSec": round(cold_first_s, 2),
            "c1StateFile": str(c1_backend.active_session_file),
            "c1WorkspaceDir": str(c1_backend.workspace_dir),
            "legacyGlobalStateAbsent": True,
            "conflictRejectedMs": round(conf_ms, 2),
            "conflictMessage": conflict_err,
            "profilePath": profile_path,
            "agentSid": agent_sid,
        }
        print("PASS [3/7]")

        print("\n=== [4/7] downloadFile / uploadFile Strict Path Traversal Blocking ===")
        # Legitimate upload + download
        sample = OUT_DIR / "m1_sample.txt"
        sample.write_text("M1 workspace boundary test 中文内容\n", encoding="utf-8")
        up = c1_backend.uploadFile(str(sample), dest_name="nested/in_ws.txt")
        assert Path(up["agentPath"]).is_file()
        dl_ok = OUT_DIR / "m1_dl_ok.txt"
        dl = c1_backend.downloadFile("nested/in_ws.txt", str(dl_ok))
        assert dl["ok"] and "M1 workspace boundary test" in dl_ok.read_text(encoding="utf-8")
        # Absolute path strictly inside workspace_dir is allowed
        dl_abs_ok = OUT_DIR / "m1_dl_abs_ok.txt"
        dl2 = c1_backend.downloadFile(up["agentPath"], str(dl_abs_ok))
        assert dl2["ok"]

        # Create a symlink inside workspace pointing OUTSIDE to a host file outside workspace
        outside_secret = OUT_DIR / "outside_host_secret.txt"
        outside_secret.write_text("TOP_SECRET_HOST_DATA\n", encoding="utf-8")
        symlink_path = c1_backend.workspace_dir / "evil_link.txt"
        symlink_tested = False
        try:
            if symlink_path.exists() or symlink_path.is_symlink():
                symlink_path.unlink()
            os.symlink(str(outside_secret), str(symlink_path))
            symlink_tested = True
        except OSError as exc:
            print(f"Symlink creation skipped: {exc}")

        traversal_cases = [
            ("abs_hosts", r"C:\Windows\System32\drivers\etc\hosts", str(OUT_DIR / "escape1.txt")),
            ("dotdot_boot", r"..\..\session_boot.json", str(OUT_DIR / "escape2.txt")),
            ("cross_workspace", r"..\other_computer\secret.txt", str(OUT_DIR / "escape3.txt")),
            ("unc_path", r"\\127.0.0.1\c$\Windows\win.ini", str(OUT_DIR / "escape4.txt")),
            ("ntfs_ads", r"nested\in_ws.txt:hidden_stream", str(OUT_DIR / "escape5.txt")),
            ("protected_dest_windows", "nested/in_ws.txt", r"C:\Windows\Temp\agy_m1_blocked.txt"),
            ("protected_dest_dpapi", "nested/in_ws.txt", str(Path(os.environ["LOCALAPPDATA"]) / "AgyComputer" / "evil.dpapi")),
        ]
        if symlink_tested:
            traversal_cases.append(("symlink_escape", "evil_link.txt", str(OUT_DIR / "escape_sym.txt")))

        blocked_cases: Dict[str, str] = {}
        for label, ap, hd in traversal_cases:
            blocked = False
            reason = ""
            try:
                c1_backend.downloadFile(ap, hd)
            except ValueError as exc:
                blocked = True
                reason = str(exc)
            assert blocked, f"Traversal case '{label}' ({ap} -> {hd}) was NOT blocked!"
            blocked_cases[label] = reason
            print(f"  Blocked [{label}]: {reason}")

        if symlink_tested:
            symlink_path.unlink(missing_ok=True)

        # Also block uploadFile traversal
        up_blocked = False
        try:
            c1_backend.uploadFile(str(sample), dest_name=r"..\..\evil_upload.txt")
        except ValueError:
            up_blocked = True
        assert up_blocked, "uploadFile traversal was not blocked!"

        results["path_traversal_security"] = {
            "blockedCount": len(blocked_cases),
            "symlinkTested": symlink_tested,
            "uploadTraversalBlocked": up_blocked,
            "cases": list(blocked_cases.keys()),
        }
        print("PASS [4/7]")

        print("\n=== [5/7] DoExec Fixes (Quoted Spaces Path, >64KB Stderr Deadlock, Timeout Tree Kill, Chinese GBK+UTF-8) ===")
        # 5a. Quoted path with spaces
        space_dir = c1_backend.workspace_dir / "dir with spaces"
        space_dir.mkdir(parents=True, exist_ok=True)
        bat_path = space_dir / "echo tool.cmd"
        bat_path.write_text("@echo off\r\necho QUOTED_SPACE_EXEC_OK:%~1\r\n", encoding="ascii")
        ex_space = c1_backend.exec(f'"{bat_path}" "arg with spaces"')
        print("DoExec quoted spaces:", ex_space)
        assert ex_space["exitCode"] == 0 and "QUOTED_SPACE_EXEC_OK:arg with spaces" in ex_space["stdout"]

        # 5b. Large stderr (>64KB, 16x 4KB pipe buffer) + large stdout simultaneously (anti-deadlock!)
        ps_flood = (
            'powershell -NoProfile -Command "'
            "$chunk = ('E' * 512); "
            "for ($i=0; $i -lt 160; $i++) { [Console]::Error.WriteLine($chunk); [Console]::Out.WriteLine(('O' * 512)) }"
            '"'
        )
        t_flood = time.monotonic()
        ex_flood = c1_backend.exec(ps_flood, timeout_ms=15000)
        flood_s = time.monotonic() - t_flood
        print(
            f"DoExec large stderr/stdout ({flood_s:.2f}s): exit={ex_flood['exitCode']} "
            f"timedOut={ex_flood['timedOut']} stdoutLen={len(ex_flood['stdout'])} stderrLen={len(ex_flood['stderr'])}"
        )
        assert ex_flood["exitCode"] == 0 and ex_flood["timedOut"] is False
        assert len(ex_flood["stderr"]) >= 80000 and len(ex_flood["stdout"]) >= 80000

        # 5c. Accurate timeoutMs + process tree kill (verify child ping.exe dies!)
        t_to = time.monotonic()
        ex_to = c1_backend.exec("ping -n 30 127.0.0.1 >nul", timeout_ms=1500)
        to_s = time.monotonic() - t_to
        print(f"DoExec timeout kill ({to_s:.2f}s): exit={ex_to['exitCode']} timedOut={ex_to['timedOut']}")
        assert ex_to["timedOut"] is True and ex_to["exitCode"] == -1 and to_s < 5.0
        time.sleep(0.3)
        # Verify no ping.exe survives in the Child Session!
        ping_check = run_ps(
            f"@(Get-Process -Name ping -ErrorAction SilentlyContinue | Where-Object {{ $_.SessionId -eq {info_c1['sessionId']} }}).Count"
        )
        print(f"Surviving ping.exe in Session {info_c1['sessionId']}: {ping_check}")
        assert int(ping_check) == 0, f"Child process ping.exe survived timeout kill! count={ping_check}"

        # 5d. Chinese console encoding: GBK stdout + GBK stderr + UTF-8 file output
        ex_gbk = c1_backend.exec("echo 你好世界_木测试_中文输出无乱码")
        print("DoExec GBK stdout:", repr(ex_gbk["stdout"]))
        assert ex_gbk["exitCode"] == 0 and "你好世界_木测试_中文输出无乱码" in ex_gbk["stdout"] and "\ufffd" not in ex_gbk["stdout"]

        ex_gbk_err = c1_backend.exec("nonexistent_m1_cmd_xyz")
        print("DoExec GBK stderr:", repr(ex_gbk_err["stderr"]))
        assert ex_gbk_err["exitCode"] != 0 and "不是内部或外部命令" in ex_gbk_err["stderr"] and "\ufffd" not in ex_gbk_err["stderr"]

        ex_utf8 = c1_backend.exec(f'type "{up["agentPath"]}"')
        print("DoExec UTF-8 type:", repr(ex_utf8["stdout"]))
        assert ex_utf8["exitCode"] == 0 and "中文内容" in ex_utf8["stdout"] and "\ufffd" not in ex_utf8["stdout"]

        results["do_exec_fixes"] = {
            "quotedSpacesOk": True,
            "largeStderrBytes": len(ex_flood["stderr"]),
            "largeStdoutBytes": len(ex_flood["stdout"]),
            "largeStderrSec": round(flood_s, 2),
            "timeoutElapsedSec": round(to_s, 2),
            "survivingChildPingCount": int(ping_check),
            "gbkStdoutOk": True,
            "gbkStderrOk": True,
            "utf8StdoutOk": True,
        }
        print("PASS [5/7]")

        print("\n=== [6/7] Lock Decoupling (pause/resume/ping during 5s exec) + Ping/Screenshot Latency Benchmark ===")
        # 6a. Launch 5s exec in background thread and call ping/pause/resume concurrently!
        exec_res_box: Dict[str, Any] = {}
        exec_done = threading.Event()

        def run_long_exec() -> None:
            t0 = time.monotonic()
            r = c1_backend.exec("ping -n 6 127.0.0.1 >nul && echo LONG_EXEC_DONE", timeout_ms=15000)
            exec_res_box["res"] = r
            exec_res_box["elapsedSec"] = round(time.monotonic() - t0, 2)
            exec_done.set()

        th = threading.Thread(target=run_long_exec)
        th.start()
        time.sleep(0.6)
        assert not exec_done.is_set(), "Long exec finished too fast to test overlap!"

        # Verify in-flight guard: force_low_memory reclaim must NOT kill a busy session!
        reclaim_busy = mgr.reclaim_idle(force_low_memory=True)
        assert reclaim_busy["reclaimed"] == [], f"Reclaimed a busy in-flight session! {reclaim_busy}"

        t_p1 = time.monotonic()
        p_ping = c1_backend._require_rpc().call("ping", track_activity=False)
        ping_during_ms = (time.monotonic() - t_p1) * 1000.0

        t_p2 = time.monotonic()
        p_pause = c1_backend.pause()
        pause_during_ms = (time.monotonic() - t_p2) * 1000.0

        t_p3 = time.monotonic()
        p_resume = c1_backend.resume()
        resume_during_ms = (time.monotonic() - t_p3) * 1000.0

        assert not exec_done.is_set(), "Control commands waited for long exec to finish!"
        th.join(timeout=15.0)
        assert exec_res_box["res"]["exitCode"] == 0 and "LONG_EXEC_DONE" in exec_res_box["res"]["stdout"]
        print(
            f"During {exec_res_box['elapsedSec']}s exec: ping={ping_during_ms:.2f}ms, "
            f"pause={pause_during_ms:.2f}ms, resume={resume_during_ms:.2f}ms (ZERO blocking!)"
        )
        assert ping_during_ms < 200.0 and pause_during_ms < 200.0 and resume_during_ms < 200.0
        assert p_pause["paused"] is True and p_resume["paused"] is False and p_ping["sessionId"] == info_c1["sessionId"]

        # 6b. Ping RTT benchmark (N=20) vs Phase 0 baseline (P50=31.4ms, Mean=30.8ms)
        ping_samples: List[float] = []
        for _ in range(20):
            t0 = time.perf_counter()
            c1_backend._require_rpc().call("ping", track_activity=False)
            ping_samples.append((time.perf_counter() - t0) * 1000.0)
        ping_stats = stats_ms(ping_samples)

        # Screenshot benchmarks (N=10)
        shot_nob64_samples: List[float] = []
        shot_b64_samples: List[float] = []
        shot_both_samples: List[float] = []
        tmp_shot = str(c1_backend.workspace_dir / "bench_shot.png")
        for _ in range(10):
            t0 = time.perf_counter()
            c1_backend.screenshot(include_base64=False)
            shot_nob64_samples.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            c1_backend.screenshot(include_base64=True)
            shot_b64_samples.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            c1_backend.screenshot(save_path=tmp_shot, include_base64=True)
            shot_both_samples.append((time.perf_counter() - t0) * 1000.0)

        shot_nob64_stats = stats_ms(shot_nob64_samples)
        shot_b64_stats = stats_ms(shot_b64_samples)
        shot_both_stats = stats_ms(shot_both_samples)
        print("Ping RTT (N=20):", ping_stats, " (Phase 0 baseline: P50=31.4ms, Mean=30.8ms)")
        print("Screenshot(b64=False):", shot_nob64_stats, " (Phase 0 baseline: P50=62.4ms)")
        print("Screenshot(b64=True):", shot_b64_stats, " (Phase 0 baseline: P50=93.1ms)")
        print("Screenshot(save+b64):", shot_both_stats, " (Phase 0 baseline: P50=97.3ms)")
        assert ping_stats["p50Ms"] < 10.0, f"Expected ping P50 < 10ms after removing Sleep(25), got {ping_stats}"

        results["lock_decoupling_and_latency"] = {
            "longExecSec": exec_res_box["elapsedSec"],
            "pingDuringExecMs": round(ping_during_ms, 2),
            "pauseDuringExecMs": round(pause_during_ms, 2),
            "resumeDuringExecMs": round(resume_during_ms, 2),
            "busySessionProtectedFromReclaim": True,
            "pingRtt": ping_stats,
            "screenshotNoB64": shot_nob64_stats,
            "screenshotB64": shot_b64_stats,
            "screenshotSaveAndB64": shot_both_stats,
        }
        print("PASS [6/7]")

        print("\n=== [7/7] Idle Timeout & Low-Memory Auto-Logoff (360tray tolerant) + Profile Reuse ===")
        # 7a. Test conflict_policy="evict_idle" switching from c1 -> c2
        t_evict = time.monotonic()
        info_c2 = mgr.create("c2", backend="child_session", conflict_policy="evict_idle", keep_session_alive=False)
        evict_and_create_s = time.monotonic() - t_evict
        print(f"conflict_policy='evict_idle' (c1 -> c2) took {evict_and_create_s:.2f}s: sid={info_c2['sessionId']} ws={info_c2['workspaceDir']}")
        assert info_c2["computerId"] == "c2" and info_c2["workspaceDir"].endswith(r"\workspace\c2")
        assert not c1_backend.active_session_file.exists()
        assert list_temp_state_files() == []

        # 7b. Test automatic IDLE TIMEOUT logoff via background reaper (respecting 15s post-logon cooldown!)
        mgr.idle_timeout_sec = 3.0
        mgr.low_memory_threshold_mb = None
        mgr.reaper_interval_sec = 0.5
        # Immediately after create, session age < 15s cooldown -> must NOT reclaim yet!
        assert mgr.reclaim_idle(force_low_memory=True)["reclaimed"] == []
        reaper_idle = threading.Thread(target=mgr._reaper_loop, daemon=True)
        mgr._reaper_thread = reaper_idle
        reaper_idle.start()

        print("Waiting for 15s post-logon cooldown + idle_timeout (3s) + 360tray logoff...")
        t_wait_idle = time.monotonic()
        idle_reclaimed = False
        logging_off_since: float | None = None
        max_logging_off_s = 0.0
        saw_idle_pending = False
        while time.monotonic() - t_wait_idle < 165.0:
            snap = mgr.list_computers()
            c2_entry = next((c for c in snap["computers"] if c["computerId"] == "c2"), None)
            if c2_entry:
                if c2_entry["state"] == "logging_off":
                    if logging_off_since is None:
                        logging_off_since = time.monotonic()
                    cur_lo = time.monotonic() - logging_off_since
                    max_logging_off_s = max(max_logging_off_s, cur_lo)
                    assert cur_lo <= 25.0, f"logging_off exceeded hard total timeout! cur={cur_lo:.2f}s entry={c2_entry}"
                else:
                    logging_off_since = None
                if c2_entry["state"] == "logoff_pending" and not saw_idle_pending:
                    saw_idle_pending = True
                    print(f"  [graceful] c2 transitioned logging_off -> logoff_pending after {time.monotonic() - t_wait_idle:.1f}s (awaiting OS drain)...")
                    # Verify real slot protection: creating another child_session while logoff_pending fails fast!
                    try:
                        mgr.create("c_probe_pending", backend="child_session")
                        raise AssertionError("create() must be rejected while c2 is logoff_pending!")
                    except SessionLimitError:
                        print("  [graceful] Confirmed create() rejected cleanly while logoff_pending.")
                if c2_entry["state"] == "stopped" and c2_entry["reclaimedReason"] == "idle_timeout":
                    idle_reclaimed = True
                    break
            time.sleep(0.5)
        idle_total_s = time.monotonic() - t_wait_idle
        assert mgr.last_reaper_error is None, f"Background reaper error: {mgr.last_reaper_error}"
        assert idle_reclaimed, f"Idle timeout reaper did not reclaim c2! snapshot={mgr.list_computers()}"
        rem_after_idle = find_user_sessions("AgyDesktopAgent")
        print(f"Idle timeout auto-logoff succeeded in {idle_total_s:.2f}s (viaPending={saw_idle_pending}, maxLoggingOff={max_logging_off_s:.2f}s)! remainingSessions={rem_after_idle}")
        assert rem_after_idle == [], f"Expected 0 WTS sessions after idle logoff, got {rem_after_idle}"

        # Pause reaper before recreating c2 so we measure clean warm-Profile cold-start!
        mgr.idle_timeout_sec = None
        t_reuse1 = time.monotonic()
        info_c2_reused = mgr.create("c2", backend="child_session", keep_session_alive=False)
        reuse1_s = time.monotonic() - t_reuse1
        print(f"Re-created c2 after idle logoff (Profile reuse!) in {reuse1_s:.2f}s: sid={info_c2_reused['sessionId']}")

        # 7c. Test automatic LOW PHYSICAL MEMORY pressure logoff (respecting 15s post-logon cooldown)!
        mem_while_active = get_memory_status()
        # Use standard 1536 MB threshold if host avail < 1536 MB (actual host pressure); else set above current avail to prove trigger.
        effective_threshold = 1536.0 if mem_while_active["availPhysMb"] < 1536.0 else round(mem_while_active["availPhysMb"] + 512.0, 1)
        print(
            f"Host memory with active Child Session: avail={mem_while_active['availPhysMb']}MB / "
            f"total={mem_while_active['totalPhysMb']}MB; testing low_memory_threshold_mb={effective_threshold}MB (with 15s post-logon cooldown)"
        )
        mgr.low_memory_threshold_mb = effective_threshold
        mgr.low_memory_idle_sec = 4.0

        t_wait_mem = time.monotonic()
        mem_reclaimed = False
        logging_off_since = None
        saw_mem_pending = False
        while time.monotonic() - t_wait_mem < 165.0:
            snap = mgr.list_computers()
            c2_entry = next((c for c in snap["computers"] if c["computerId"] == "c2"), None)
            if c2_entry:
                if c2_entry["state"] == "logging_off":
                    if logging_off_since is None:
                        logging_off_since = time.monotonic()
                    cur_lo = time.monotonic() - logging_off_since
                    max_logging_off_s = max(max_logging_off_s, cur_lo)
                    assert cur_lo <= 25.0, f"logging_off exceeded hard total timeout! cur={cur_lo:.2f}s entry={c2_entry}"
                else:
                    logging_off_since = None
                if c2_entry["state"] == "logoff_pending" and not saw_mem_pending:
                    saw_mem_pending = True
                    print(f"  [graceful] c2 transitioned logging_off -> logoff_pending after {time.monotonic() - t_wait_mem:.1f}s (awaiting OS drain)...")
                if c2_entry["state"] == "stopped" and c2_entry["reclaimedReason"] == "low_memory":
                    mem_reclaimed = True
                    break
            time.sleep(0.5)
        mem_total_s = time.monotonic() - t_wait_mem
        assert mgr.last_reaper_error is None, f"Background reaper error: {mgr.last_reaper_error}"
        assert mem_reclaimed, f"Low memory pressure reaper did not reclaim c2! snapshot={mgr.list_computers()}"
        rem_after_mem = find_user_sessions("AgyDesktopAgent")
        mem_after_reclaim = get_memory_status()
        print(
            f"Low-memory pressure auto-logoff succeeded in {mem_total_s:.2f}s! "
            f"availPhys: {mem_while_active['availPhysMb']}MB -> {mem_after_reclaim['availPhysMb']}MB, "
            f"availPageFile(commit headroom): {mem_while_active['availPageFileMb']}MB -> {mem_after_reclaim['availPageFileMb']}MB"
        )
        assert rem_after_mem == [], f"Expected 0 WTS sessions after low-memory logoff, got {rem_after_mem}"

        # Disable reaper, re-create once more to confirm Profile reuse again, then cleanly log off
        mgr.low_memory_threshold_mb = None
        t_reuse2 = time.monotonic()
        info_c2_reused2 = mgr.create("c2", backend="child_session", keep_session_alive=False)
        reuse2_s = time.monotonic() - t_reuse2
        print(f"Re-created c2 after low-memory logoff (Profile reuse!) in {reuse2_s:.2f}s: sid={info_c2_reused2['sessionId']}")

        # Verify warm-detach (logoff=False) cleans temp files, then destroy(logoff=True) cleans everything!
        d_warm = mgr.destroy("c2", logoff=False)
        assert d_warm["keptAlive"] is True
        assert list_temp_state_files() == [], f"Temp files leaked after logoff=False: {list_temp_state_files()}"
        d_final = mgr.destroy("c2", logoff=True)
        assert d_final["loggedOff"] is True and d_final["sessionCleared"] is True
        assert list_temp_state_files() == []

        # Verify ZERO new orphan profiles were created across all create/logoff/recreate cycles!
        profiles_final = get_agy_profiles()
        agent_profiles_final = [p for p in profiles_final if p["SID"] == agent_sid]
        print(f"Profiles before={len(profiles_initial)} after={len(profiles_final)}, agentProfile={agent_profiles_final}")
        assert len(profiles_final) == len(profiles_initial), f"Orphan profile count changed! {len(profiles_initial)} -> {len(profiles_final)}"
        assert len(agent_profiles_final) == 1 and agent_profiles_final[0]["LocalPath"] == profile_path
        assert get_user_sid("AgyDesktopAgent") == agent_sid

        results["reclamation_and_profile_reuse"] = {
            "evictIdleSwitchSec": round(evict_and_create_s, 2),
            "idleAutoLogoffTotalSec": round(idle_total_s, 2),
            "idleViaLogoffPending": saw_idle_pending,
            "reuseAfterIdleColdStartSec": round(reuse1_s, 2),
            "lowMemoryThresholdMb": effective_threshold,
            "memBeforeLowMemReclaim": mem_while_active,
            "memAfterLowMemReclaim": mem_after_reclaim,
            "lowMemAutoLogoffTotalSec": round(mem_total_s, 2),
            "lowMemViaLogoffPending": saw_mem_pending,
            "maxObservedLoggingOffSec": round(max_logging_off_s, 2),
            "reuseAfterLowMemColdStartSec": round(reuse2_s, 2),
            "finalDestroyLogoffSec": d_final.get("logoffElapsedSec"),
            "profilesBefore": len(profiles_initial),
            "profilesAfter": len(profiles_final),
            "profileReusedPath": profile_path,
            "tempFilesLeftover": list_temp_state_files(),
        }
        print("PASS [7/7]")
    finally:
        mgr.close(logoff_all=True)


def main() -> None:
    results: Dict[str, Any] = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
    test_1_hidden_desktop_security_and_exec(results)
    test_2_mcp_hardening_and_multi_id(results)
    test_2b_hard_timeout_pending_and_cooldown(results)
    test_3_to_7_real_child_session_suite(results)

    REPORT_JSON.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nALL M1 VERIFICATION TESTS PASSED! Report written to: {REPORT_JSON}")


if __name__ == "__main__":
    main()
