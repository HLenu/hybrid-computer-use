"""CI-safe comprehensive regression suite for hybrid-computer-use v0.4.0 fixes.

Verifies (without requiring Child Session provisioning or elevated rights):
1. MCP UTF-8 Chinese/emoji stdio framing, compact JSON vs AGY_MCP_PRETTY_JSON=1, SERVER_VERSION=0.4.0, _env_float resilience.
2. JSON-RPC 2.0 notification compliance (no reply) & notifications/cancelled skipping queued work.
3. MCP concurrency: slow computer_exec does not block computer_list/computer_status/computer_pause or other computer_ids;
   same-instance GUI ops preserve strict FIFO arrival order & generation pinning.
4. Reaper & evict_idle protection during human_take_control, preview_paused, active_background_exec, recent human input,
   passive computer_status (touch=False), and separate warm_idle_timeout_sec.
5. ChildSessionBackend TOCTOU-safe uploadFile / downloadFile (reparse points, junctions, hard links, ADS, protected dirs).
6. JsonRpcTcpClient persistent TCP connection reuse, idempotent-only stale-socket retry, non-idempotent no-retry, close().
7. ComputerManager backend='auto' routing + workspace artifact handoff (source_computer_id + copy_files).
8. PID creation-time guard and resolve_bin_dir() lookup order.
"""

from __future__ import annotations

import csv
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import agy_computer
from agy_computer import (
    ChildSessionBackend,
    ComputerBackend,
    ComputerManager,
    IsolatedSandboxBackend,
    SessionLimitError,
)
from agy_computer.mcp_server import McpComputerServer, SERVER_VERSION, TOOLS, _env_float
from agy_computer.rpc_client import JsonRpcTcpClient
from agy_computer.win32_utils import (
    assert_control_dir_sealed_from_user,
    get_process_creation_time,
    resolve_bin_dir,
    safe_download_file_from_workspace,
    safe_upload_file_to_workspace,
    terminate_process_pid,
    wait_process_exit,
)


def seal_control_fixture(directory: Path) -> None:
    """Install the protected allowlist without depending on the runner's inherited ACL."""
    account = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], text=True)
    _, sid = next(csv.reader(account.splitlines()))
    descriptor = ctypes.c_void_p()
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
    ]
    advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    sddl = f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{sid})"
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not advapi.SetFileSecurityW(str(directory), 0x80000004, descriptor):  # protected DACL
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        local_free = ctypes.windll.kernel32.LocalFree
        local_free.argtypes = [ctypes.c_void_p]
        local_free.restype = ctypes.c_void_p
        local_free(descriptor)


class _FakeGuiBackend(ComputerBackend):
    """Thread-safe fake backend recording call ordering and simulating slow exec/GUI ops."""

    def __init__(self, computer_id: str = "default", workspace_dir: Optional[Path] = None, **kwargs: Any):
        self.computer_id = computer_id
        self.workspace_dir = workspace_dir or (Path(tempfile.gettempdir()) / f"agy_fake_ws_{computer_id}")
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.events: List[str] = []
        self._lock = threading.Lock()
        self._paused = False
        self._in_flight = 0
        self._last_activity = time.monotonic()
        self.guard_override: Dict[str, Any] = {
            "protected": False,
            "reason": None,
            "connected": True,
            "interactive": False,
            "previewVisible": False,
            "agentPaused": False,
            "activeExecCount": 0,
            "activeInputs": 0,
            "lastInputIdleSec": None,
        }
        self.keep_session_alive = bool(kwargs.get("keep_session_alive", False))

    def get_activity_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            return {
                "inFlight": self._in_flight,
                "idleSeconds": round(max(0.0, now - self._last_activity), 3),
                "lastActivityMonotonic": self._last_activity,
            }

    def touch_activity(self) -> None:
        with self._lock:
            self._last_activity = time.monotonic()

    def get_reclaim_guard(self) -> Dict[str, Any]:
        return dict(self.guard_override)

    def create(self) -> Dict[str, Any]:
        self.touch_activity()
        return {"ok": True, "backend": "fake", "computerId": self.computer_id, "sessionId": 42}

    def destroy(self, logoff: Optional[bool] = None) -> Dict[str, Any]:
        if logoff is False or (logoff is None and self.keep_session_alive):
            return {"ok": True, "backend": "fake", "loggedOff": False, "keptAlive": True}
        return {"ok": True, "backend": "fake", "loggedOff": True, "keptAlive": False, "sessionCleared": True}

    def getStatus(self) -> Dict[str, Any]:
        return {"ok": True, "computerId": self.computer_id, "paused": self._paused}

    def observe(self, include_screenshot=True, save_path=None, hwnd=None, max_depth=5, max_elements=120, annotate=False, image_format="png", image_quality=75, image_scale=1.0) -> Dict[str, Any]:
        return {
            "title": "中文窗口标题_测试🚀",
            "uiGeneration": 7,
            "ui": {"uiGeneration": 7, "elements": [{"ref": "e1@7", "name": "确定"}]},
            "screenshot": {"format": image_format, "mimeType": "image/jpeg" if image_format == "jpeg" else "image/png", "base64": "AAAA"} if include_screenshot else None,
        }

    def screenshot(self, save_path=None, include_base64=True, image_format="png", image_quality=75, image_scale=1.0) -> Dict[str, Any]:
        return {"width": 640, "height": 400, "format": image_format, "mimeType": "image/jpeg" if image_format == "jpeg" else "image/png", "base64": "BBBB"}

    def listWindows(self) -> List[Dict[str, Any]]:
        return [{"title": "中文窗口"}]

    def inspectUI(self, hwnd=None, max_depth=5, max_elements=120) -> Dict[str, Any]:
        return {"uiGeneration": 7, "elements": []}

    def click(self, x: int, y: int, button: str = "left") -> Dict[str, Any]:
        time.sleep(0.06)
        with self._lock:
            self.events.append(f"click:{x},{y}")
        return {"ok": True, "x": x, "y": y}

    def doubleClick(self, x: int, y: int) -> Dict[str, Any]:
        return {"ok": True}

    def move(self, x: int, y: int) -> Dict[str, Any]:
        return {"ok": True}

    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> Dict[str, Any]:
        return {"ok": True}

    def scroll(self, x: int, y: int, delta_y: int = -120, delta_x: int = 0) -> Dict[str, Any]:
        return {"ok": True}

    def type(self, text: str) -> Dict[str, Any]:
        with self._lock:
            self.events.append(f"type:{text}")
        return {"ok": True, "text": text}

    def key(self, key: str) -> Dict[str, Any]:
        return {"ok": True}

    def invoke(self, ref: str, ui_generation: Optional[int] = None) -> Dict[str, Any]:
        return {"ok": True, "ref": ref, "uiGeneration": ui_generation}

    def setValue(self, ref: str, value: str, replace: bool = True, ui_generation: Optional[int] = None) -> Dict[str, Any]:
        return {"ok": True, "ref": ref, "value": value}

    def launch(self, command: str, args: str = "", working_dir: str = "", wait_ms: int = 1500) -> Dict[str, Any]:
        return {"ok": True}

    def exec(self, command: str, working_dir: str = "", timeout_ms: int = 15000, max_output_bytes: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            self._in_flight += 1
        try:
            if command.startswith("sleep:"):
                time.sleep(float(command.split(":", 1)[1]))
            return {"exitCode": 0, "stdout": f"ok:{command}:中文", "stderr": "", "timedOut": False}
        finally:
            with self._lock:
                self._in_flight = max(0, self._in_flight - 1)
                self._last_activity = time.monotonic()

    def pause(self) -> Dict[str, Any]:
        self._paused = True
        return {"paused": True, "inputQuiesced": True}

    def resume(self) -> Dict[str, Any]:
        self._paused = False
        return {"paused": False}

    def uploadFile(self, host_path: str, dest_name: str = "") -> Dict[str, Any]:
        dst = self.workspace_dir / (dest_name or Path(host_path).name)
        dst.parent.mkdir(parents=True, exist_ok=True)
        data = Path(host_path).read_bytes()
        dst.write_bytes(data)
        return {"ok": True, "agentPath": str(dst), "bytes": len(data)}


class TestMcpProtocolAndConcurrency(unittest.TestCase):
    def test_version_sync_tool_count_and_env_float(self) -> None:
        self.assertEqual(agy_computer.__version__, "0.4.0")
        self.assertEqual(SERVER_VERSION, "0.4.0")
        self.assertEqual(len(TOOLS), 25)
        os.environ["AGY_TEST_BAD_FLOAT"] = "not-a-number"
        try:
            self.assertEqual(_env_float("AGY_TEST_BAD_FLOAT", 42.5), 42.5)
        finally:
            os.environ.pop("AGY_TEST_BAD_FLOAT", None)

    def test_notifications_and_compact_json(self) -> None:
        mgr = ComputerManager(reaper_interval_sec=0.0, cleanup_orphan_sandboxes=False)
        try:
            srv = McpComputerServer(manager=mgr)
            # Standard notifications (absent id) must produce None (no reply)
            self.assertIsNone(srv.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
            self.assertIsNone(
                srv.handle_message(
                    {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}}
                )
            )
            self.assertIsNone(srv.handle_message({"jsonrpc": "2.0", "method": "notifications/progress"}))
            # Invalid notification carrying a non-null id returns -32600
            bad_notif = srv.handle_message({"jsonrpc": "2.0", "id": 77, "method": "notifications/cancelled"})
            self.assertIsNotNone(bad_notif)
            assert bad_notif is not None
            self.assertEqual(bad_notif["error"]["code"], -32600)

            # Compact JSON default vs AGY_MCP_PRETTY_JSON=1
            os.environ.pop("AGY_MCP_PRETTY_JSON", None)
            r_compact = srv.handle_message(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "computer_list", "arguments": {}}}
            )
            assert r_compact is not None
            txt_compact = r_compact["result"]["content"][0]["text"]
            self.assertNotIn("\n", txt_compact)

            os.environ["AGY_MCP_PRETTY_JSON"] = "1"
            try:
                r_pretty = srv.handle_message(
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "computer_list", "arguments": {}}}
                )
                assert r_pretty is not None
                txt_pretty = r_pretty["result"]["content"][0]["text"]
                self.assertIn("\n  ", txt_pretty)
            finally:
                os.environ.pop("AGY_MCP_PRETTY_JSON", None)
        finally:
            mgr.close(logoff_all=True)

    def test_stdio_utf8_concurrency_fifo_and_cancel(self) -> None:
        # Spawn a tiny subprocess running McpComputerServer with a fake backend to test real binary UTF-8 pipes!
        helper_code = (
            "import sys, time; sys.path.insert(0, %r); "
            "from tests.test_ci_v4_hardening import _FakeGuiBackend; "
            "from agy_computer.manager import ComputerManager; "
            "from agy_computer.mcp_server import McpComputerServer; "
            "mgr = ComputerManager(reaper_interval_sec=0.0, cleanup_orphan_sandboxes=False); "
            "mgr.register_backend_type('fake', lambda **kw: _FakeGuiBackend(**kw), consumes_child_session_slot=False); "
            "McpComputerServer(manager=mgr).run_stdio()"
        ) % str(ROOT)
        proc = subprocess.Popen(
            [sys.executable, "-c", helper_code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": str(SRC)},
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None

            def send(obj: Dict[str, Any]) -> None:
                proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
                proc.stdin.flush()

            def recv_one() -> Dict[str, Any]:
                raw = proc.stdout.readline()
                self.assertTrue(raw, "Server exited unexpectedly")
                return json.loads(raw.decode("utf-8"))

            # 1. Create two fake instances
            send({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "computer_create", "arguments": {"computer_id": "a", "backend": "fake"}}})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "computer_create", "arguments": {"computer_id": "b", "backend": "fake"}}})
            r1, r2 = recv_one(), recv_one()
            self.assertEqual({r1["id"], r2["id"]}, {1, 2})

            # 2. Chinese + Emoji UTF-8 round-trip (observe returns JPEG mimeType by default!)
            send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "computer_observe", "arguments": {"computer_id": "a"}}})
            r3 = recv_one()
            obs_text = json.loads(r3["result"]["content"][0]["text"])
            self.assertEqual(obs_text["title"], "中文窗口标题_测试🚀")
            self.assertEqual(r3["result"]["content"][1]["mimeType"], "image/jpeg")

            # 3. Concurrency: fire a 1.0s computer_exec on 'a', IMMEDIATELY followed by computer_status on 'a' and computer_exec on 'b'!
            t0 = time.monotonic()
            send({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "computer_exec", "arguments": {"computer_id": "a", "command": "sleep:1.0"}}})
            send({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "computer_status", "arguments": {"computer_id": "a"}}})
            send({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "computer_exec", "arguments": {"computer_id": "b", "command": "fast_b"}}})
            first = recv_one()
            second = recv_one()
            dt_fast = time.monotonic() - t0
            third = recv_one()
            self.assertIn(first["id"], (11, 12))
            self.assertIn(second["id"], (11, 12))
            self.assertEqual(third["id"], 10)
            self.assertLess(dt_fast, 0.7, f"Slow exec on 'a' blocked fast status/other-instance ops! dt={dt_fast:.2f}s")

            # 4. FIFO ordering + notifications/cancelled on same-instance GUI lane:
            #    Queue 3 clicks on 'a', immediately cancel id=21 before click #2 starts!
            send({"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": "computer_click", "arguments": {"computer_id": "a", "x": 1, "y": 1}}})
            send({"jsonrpc": "2.0", "id": 21, "method": "tools/call", "params": {"name": "computer_click", "arguments": {"computer_id": "a", "x": 2, "y": 2}}})
            send({"jsonrpc": "2.0", "id": 22, "method": "tools/call", "params": {"name": "computer_click", "arguments": {"computer_id": "a", "x": 3, "y": 3}}})
            send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 21}})
            c_first = recv_one()
            c_second = recv_one()
            self.assertEqual(c_first["id"], 20)
            self.assertEqual(c_second["id"], 22)  # 21 was cancelled & suppressed; 20 finished strictly before 22!
        finally:
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            proc.wait(timeout=10)


class TestReaperProtectionAndWarmSessions(unittest.TestCase):
    def test_reaper_and_evict_idle_respect_human_take_control_and_warm_timeout(self) -> None:
        fake_holder: Dict[str, _FakeGuiBackend] = {}

        def _factory(**kw: Any) -> _FakeGuiBackend:
            b = _FakeGuiBackend(**kw)
            fake_holder[kw["computer_id"]] = b
            return b

        mgr = ComputerManager(
            max_active_child_sessions=1,
            idle_timeout_sec=0.1,
            warm_idle_timeout_sec=30.0,
            low_memory_threshold_mb=1536.0,
            low_memory_idle_sec=0.1,
            min_session_age_sec=0.0,
            reaper_interval_sec=0.0,
            memory_provider=lambda: {"availPhysMb": 512.0, "totalPhysMb": 16384.0},
            cleanup_orphan_sandboxes=False,
        )
        mgr.register_backend_type("child_session", _factory, consumes_child_session_slot=True, reclaim_on_idle=True)
        try:
            mgr.create("c1", backend="child_session", keep_session_alive=True)
            b1 = fake_holder["c1"]
            time.sleep(0.15)

            # 1. Human Take Control MUST protect against idle_timeout, low_memory, force_low_memory, AND evict_idle!
            b1.guard_override["protected"] = True
            b1.guard_override["interactive"] = True
            b1.guard_override["previewVisible"] = True
            b1.guard_override["reason"] = "human_take_control"

            rec1 = mgr.reclaim_idle(force_low_memory=True)
            self.assertEqual(rec1["reclaimed"], [])
            self.assertEqual(rec1["skipped"], [{"computerId": "c1", "reason": "human_take_control"}])

            with self.assertRaises(SessionLimitError):
                mgr.create("c2", backend="child_session", conflict_policy="evict_idle")

            # 2. Preview-paused also protects
            b1.guard_override["interactive"] = False
            b1.guard_override["agentPaused"] = True
            b1.guard_override["reason"] = "preview_paused"
            rec2 = mgr.reclaim_idle()
            self.assertEqual(rec2["reclaimed"], [])
            self.assertEqual(rec2["skipped"], [{"computerId": "c1", "reason": "preview_paused"}])

            # 3. Preview visible + recent human input resets effective idle below idle_timeout_sec
            b1.guard_override["protected"] = False
            b1.guard_override["reason"] = None
            b1.guard_override["agentPaused"] = False
            b1.guard_override["lastInputIdleSec"] = 0.01
            rec3 = mgr.reclaim_idle()
            self.assertEqual(rec3["reclaimed"], [])

            # 4. Passive get(touch=False) does NOT reset idle timer
            rec_before = mgr.list_computers()["computers"][0]["idleSeconds"]
            time.sleep(0.05)
            mgr.get("c1", touch=False)
            rec_after = mgr.list_computers()["computers"][0]["idleSeconds"]
            self.assertGreaterEqual(rec_after, rec_before)

            # 5. Warm detach respects warm_idle_timeout_sec (30s) when host memory is healthy!
            mgr._memory_provider = lambda: {"availPhysMb": 8192.0, "totalPhysMb": 16384.0}
            b1.guard_override["previewVisible"] = False
            b1.guard_override["lastInputIdleSec"] = None
            d = mgr.destroy("c1", logoff=False)
            self.assertTrue(d["keptAlive"])
            time.sleep(0.15)  # Exceeds idle_timeout_sec=0.1, but NOT warm_idle_timeout_sec=30.0!
            rec_warm_ok = mgr.reclaim_idle()
            self.assertEqual(rec_warm_ok["reclaimed"], [], "warm_detached was prematurely reaped before warm_idle_timeout_sec!")

            # Low memory DOES reclaim idle warm_detached!
            mgr._memory_provider = lambda: {"availPhysMb": 512.0, "totalPhysMb": 16384.0}
            rec_warm_lowmem = mgr.reclaim_idle()
            self.assertEqual(len(rec_warm_lowmem["reclaimed"]), 1)
            self.assertEqual(rec_warm_lowmem["reclaimed"][0]["reason"], "low_memory")
        finally:
            mgr.close(logoff_all=True)


class TestChildSessionFileTransferToctou(unittest.TestCase):
    def test_reparse_hardlink_and_traversal_blocked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy_cs_sec_") as tmp:
            root = Path(tmp)
            shared = root / "shared"
            outside = root / "outside"
            outside.mkdir()
            secret = outside / "secret.txt"
            secret.write_text("TOP_SECRET", encoding="utf-8")

            b = ChildSessionBackend(
                username="AgyTestUser",
                password="Dummy!Password#9",
                launch_mode="legacy",
                shared_root=str(shared),
                computer_id="sec_cid",
            )
            b.workspace_dir.mkdir(parents=True, exist_ok=True)

            # Valid upload + download
            src_ok = outside / "good.txt"
            src_ok.write_text("hello_world_中文", encoding="utf-8")
            up = b.uploadFile(str(src_ok), dest_name="sub/good.txt")
            self.assertTrue(up["ok"])
            dl_dest = outside / "out.txt"
            dl = b.downloadFile("sub/good.txt", str(dl_dest))
            self.assertTrue(dl["ok"])
            self.assertEqual(dl_dest.read_text(encoding="utf-8"), "hello_world_中文")

            # Hard link inside workspace pointing to outside secret -> MUST be blocked on download!
            hl = b.workspace_dir / "hardlink_secret.txt"
            os.link(str(secret), str(hl))
            with self.assertRaises(ValueError):
                b.downloadFile("hardlink_secret.txt", str(outside / "stolen_hl.txt"))

            # Directory junction inside workspace pointing to outside -> MUST be blocked on BOTH upload & download!
            junc = b.workspace_dir / "evil_junction"
            proc = subprocess.run(
                ["cmd.exe", "/d", "/c", f'mklink /J "{junc}" "{outside}"'],
                capture_output=True,
                text=True,
            )
            if proc.returncode == 0:
                with self.assertRaises(ValueError):
                    b.downloadFile("evil_junction/secret.txt", str(outside / "stolen_junc.txt"))
                with self.assertRaises(ValueError):
                    b.uploadFile(str(src_ok), dest_name="evil_junction/pwned.txt")

            # NTFS ADS, UNC, and protected sandbox root blocked
            with self.assertRaises(ValueError):
                b.downloadFile("sub/good.txt:ads", str(outside / "ads.txt"))
            with self.assertRaises(ValueError):
                b.downloadFile("sub/good.txt", str(shared / "sandbox" / "overwrite.txt"))


class TestRpcConnectionPool(unittest.TestCase):
    def test_persistent_reuse_and_idempotent_only_retry(self) -> None:
        accept_count = 0
        req_count = 0
        drop_next = False
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        port = srv_sock.getsockname()[1]
        srv_sock.listen(8)
        stop = threading.Event()

        def _serve() -> None:
            nonlocal accept_count, req_count, drop_next
            srv_sock.settimeout(0.2)
            while not stop.is_set():
                try:
                    conn, _ = srv_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                accept_count += 1
                with conn:
                    conn.settimeout(2.0)
                    with conn.makefile("rwb") as f:
                        while not stop.is_set():
                            line = f.readline()
                            if not line:
                                break
                            if drop_next:
                                drop_next = False
                                break  # Abruptly close socket mid-request without replying!
                            req_count += 1
                            req = json.loads(line.decode("utf-8"))
                            resp = {"ok": True, "result": {"echo": req["method"], "n": req_count}}
                            f.write((json.dumps(resp) + "\n").encode("utf-8"))
                            f.flush()

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        client = JsonRpcTcpClient(port, "tok", timeout=3.0, pool_size=2)
        try:
            # 5 sequential calls should reuse 1 TCP connection!
            for _ in range(5):
                res = client.call("ping")
                self.assertEqual(res["echo"], "ping")
            self.assertEqual(accept_count, 1, f"Expected 1 reused TCP connection, got {accept_count}")

            # Simulate server abruptly closing the idle pooled socket on next call:
            # Idempotent 'ping' MUST transparently reconnect and succeed!
            drop_next = True
            res_retry = client.call("ping")
            self.assertEqual(res_retry["echo"], "ping")
            self.assertEqual(accept_count, 2)

            # Non-idempotent 'click' MUST NOT silently retry if server drops mid-request!
            drop_next = True
            with self.assertRaises((RuntimeError, OSError)):
                client.call("click", {"x": 10, "y": 10})
            self.assertEqual(accept_count, 2)

            # Side-effecting methods (inspectUI, observe, screenshot with savePath) MUST NOT silently retry!
            for method_name, method_params in (
                ("inspectUI", {}),
                ("observe", {"includeScreenshot": False}),
                ("screenshot", {"savePath": "C:\\Temp\\shot.png"}),
            ):
                # Re-establish a pooled connection first
                client.call("ping")
                before_accepts = accept_count
                drop_next = True
                with self.assertRaises((RuntimeError, OSError)):
                    client.call(method_name, method_params)
                self.assertEqual(
                    accept_count,
                    before_accepts,
                    f"{method_name}({method_params}) must not auto-retry on pooled EOF!",
                )

            # Side-effect-free screenshot WITHOUT savePath MAY retry once on stale pooled EOF.
            client.call("ping")
            before_accepts = accept_count
            drop_next = True
            res_shot = client.call("screenshot", {"includeBase64": True})
            self.assertEqual(res_shot["echo"], "screenshot")
            self.assertEqual(accept_count, before_accepts + 1)
        finally:
            client.close()
            stop.set()
            srv_sock.close()
            t.join(timeout=2.0)


class TestAutoRoutingAndHandoffAndHelpers(unittest.TestCase):
    def test_auto_routing_and_workspace_artifact_handoff(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy_handoff_test_") as tmp:
            root = Path(tmp)
            mgr = ComputerManager(
                reaper_interval_sec=0.0,
                cleanup_orphan_sandboxes=False,
                memory_provider=lambda: {"availPhysMb": 8192.0, "totalPhysMb": 16384.0},
            )
            created_hidden = 0
            destroyed_targets: List[str] = []

            class _TrackDestroyBackend(_FakeGuiBackend):
                def destroy(self) -> Dict[str, Any]:
                    destroyed_targets.append(self.computer_id)
                    return super().destroy()

            def _make_hidden(**kw: Any) -> ComputerBackend:
                nonlocal created_hidden
                created_hidden += 1
                return _TrackDestroyBackend(workspace_dir=root / f"ws_{kw['computer_id']}", **kw)

            mgr.register_backend_type(
                "sandbox",
                lambda **kw: _TrackDestroyBackend(workspace_dir=root / f"ws_{kw['computer_id']}", **kw),
                consumes_child_session_slot=False,
                supports_file_transfer=True,
            )
            mgr.register_backend_type(
                "child_session",
                lambda **kw: _TrackDestroyBackend(workspace_dir=root / f"ws_{kw['computer_id']}", **kw),
                consumes_child_session_slot=True,
                supports_file_transfer=True,
            )
            mgr.register_backend_type(
                "hidden_desktop",
                _make_hidden,
                consumes_child_session_slot=False,
                supports_file_transfer=False,
            )
            try:
                r_sb = mgr.create("src_sb", backend="auto", task_hint="run untrusted python script")
                self.assertEqual(r_sb["routing"]["backend"], "sandbox")

                # Write an artifact inside src_sb workspace
                src_ws = root / "ws_src_sb"
                (src_ws / "report.txt").write_text("HANDOFF_PAYLOAD_OK", encoding="utf-8")

                # Explicit handoff into hidden_desktop MUST fail BEFORE starting hidden_desktop!
                with self.assertRaises(RuntimeError):
                    mgr.create(
                        "bad_hd",
                        backend="hidden_desktop",
                        source_computer_id="src_sb",
                        copy_files=["report.txt"],
                    )
                self.assertEqual(created_hidden, 0, "hidden_desktop must not be started when file transfer unsupported")

                # Upgrade to GUI child_session with artifact handoff!
                with mock.patch("agy_computer.manager.is_child_session_environment_ready", return_value=True):
                    r_gui = mgr.create(
                        "dst_gui",
                        backend="auto",
                        task_hint="open notepad and inspect report",
                        source_computer_id="src_sb",
                        copy_files=["report.txt"],
                    )
                self.assertEqual(r_gui["routing"]["backend"], "child_session")
                self.assertEqual(len(r_gui["transferredFiles"]), 1)
                self.assertEqual((root / "ws_dst_gui" / "report.txt").read_text(encoding="utf-8"), "HANDOFF_PAYLOAD_OK")

                # Failed transfer (missing source file) MUST tear down newly created target generation!
                destroyed_targets.clear()
                with self.assertRaises(FileNotFoundError):
                    mgr.create(
                        "dst_fail_sb",
                        backend="sandbox",
                        source_computer_id="src_sb",
                        copy_files=["does_not_exist.txt"],
                    )
                self.assertIn("dst_fail_sb", destroyed_targets)
                with self.assertRaises(RuntimeError):
                    mgr.get("dst_fail_sb", touch=False)
            finally:
                mgr.close(logoff_all=True)

    def test_workspace_root_junction_and_control_acl_and_sandbox_cap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy_ws_anchor_") as tmp:
            root = Path(tmp)
            outside = root / "outside_secret"
            outside.mkdir()
            (outside / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")
            host_file = root / "upload.txt"
            host_file.write_text("HELLO", encoding="utf-8")

            ws_parent = root / "workspace"
            ws_parent.mkdir()
            ws_junction = ws_parent / "c_junc"
            res_mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(ws_junction), str(outside)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_mk.returncode, 0, res_mk.stderr)
            try:
                # Junction AT workspace_root itself MUST be blocked on BOTH upload AND download!
                with self.assertRaises(ValueError):
                    safe_upload_file_to_workspace(ws_junction, str(host_file), "pwn.txt", trusted_parent=ws_parent)
                with self.assertRaises(ValueError):
                    safe_download_file_from_workspace(
                        ws_junction,
                        "secret.txt",
                        str(root / "stolen.txt"),
                        protected_dirs=[],
                        trusted_parent=ws_parent,
                    )
                self.assertFalse((outside / "pwn.txt").exists())
                self.assertFalse((root / "stolen.txt").exists())
            finally:
                subprocess.run(["cmd", "/c", "rmdir", str(ws_junction)], capture_output=True)

            # Mixed Windows 8.3 short path trusted_parent + long workspace_root MUST work cleanly (CI RUNNER~1 case)!
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetShortPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
            k32.GetShortPathNameW.restype = wintypes.DWORD
            real_ws = ws_parent / "long_computer_workspace"
            real_ws.mkdir()
            sbuf = ctypes.create_unicode_buffer(512)
            slen = k32.GetShortPathNameW(str(ws_parent), sbuf, len(sbuf))
            short_parent = Path(sbuf.value) if slen > 0 else ws_parent
            up_short = safe_upload_file_to_workspace(real_ws.resolve(), str(host_file), "short_ok.txt", trusted_parent=short_parent)
            self.assertTrue(up_short["ok"])
            dl_short_dest = root / "short_dl.txt"
            dl_short = safe_download_file_from_workspace(
                real_ws.resolve(),
                "short_ok.txt",
                str(dl_short_dest),
                protected_dirs=[],
                trusted_parent=short_parent,
            )
            self.assertTrue(dl_short["ok"])
            self.assertEqual(dl_short_dest.read_text(encoding="utf-8"), "HELLO")

            # Control dir ACL validator rejects world/Users-accessible dir and accepts sealed dir!
            ctrl_dir = root / "sessions"
            ctrl_dir.mkdir()
            seal_control_fixture(ctrl_dir)
            assert_control_dir_sealed_from_user(ctrl_dir, "AgyDesktopAgent")
            subprocess.run(
                ["icacls", str(ctrl_dir), "/grant", "BUILTIN\\Users:(OI)(CI)RX"],
                capture_output=True,
                check=True,
            )
            with self.assertRaises(PermissionError):
                assert_control_dir_sealed_from_user(ctrl_dir, "AgyDesktopAgent")

        # SandboxBackend.exec accepts per-call max_output_bytes clamped to configured cap (no TypeError!).
        sb = IsolatedSandboxBackend(computer_id="cap_check", max_output_bytes=16384)
        sb._created = True
        sb._destroyed = False
        with tempfile.TemporaryDirectory(prefix="agy_sb_cap_") as tmp:
            sb.sandbox_dir = Path(tmp) / "sb"
            sb.workspace_dir = sb.sandbox_dir / "workspace"
            sb.workspace_dir.mkdir(parents=True)
            captured_payload: Dict[str, Any] = {}

            def _fake_runner(action: str, payload: Dict[str, Any], timeout_sec: float = 15.0) -> Dict[str, Any]:
                captured_payload.update(payload)
                return {"ok": True, "exitCode": 0, "stdout": "", "stderr": "", "timedOut": False}

            sb._run_runner = _fake_runner  # type: ignore[method-assign]
            sb.exec("echo hi", max_output_bytes=8192)
            self.assertEqual(captured_payload["maxOutputBytes"], 8192)
            sb.exec("echo hi", max_output_bytes=9999999)
            self.assertEqual(captured_payload["maxOutputBytes"], 16384)

    def test_child_session_guard_paused_preview_legacy_warm_and_preview_sync(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy_cs_unit_") as tmp:
            root = Path(tmp)
            sessions = root / "sessions"
            sessions.mkdir()
            seal_control_fixture(sessions)
            cs = ChildSessionBackend(computer_id="unit_cs", shared_root=str(root), password="dummy", launch_mode="auto")

            # Interactive preview MUST require sync_agent=True!
            cs._ctrl_rpc = mock.MagicMock()
            with self.assertRaises(ValueError):
                cs.setPreview(visible=True, interactive=True, sync_agent=False)

            # Stale host agentPaused=False MUST still protect visible preview when agent ping reports paused=True!
            cs._ctrl_rpc.call.return_value = {
                "connected": True,
                "interactive": False,
                "previewVisible": True,
                "agentPaused": False,
                "transitionInProgress": False,
            }
            cs._rpc = mock.MagicMock()
            cs._rpc.call.return_value = {
                "paused": True,
                "manualPaused": True,
                "takeoverActive": False,
                "activeExecCount": 0,
                "activeInputs": 0,
                "lastInputIdleMs": 60000,
            }
            guard = cs.get_reclaim_guard()
            self.assertTrue(guard["protected"])
            self.assertEqual(guard["reason"], "preview_paused")
            self.assertTrue(guard["agentPaused"])

            # Legacy single-token warm record (controlToken missing or == token) MUST be invalidated!
            cs._rpc = None
            cs._ctrl_rpc = None
            cs.active_session_file.write_text(
                json.dumps({"computerId": "unit_cs", "username": cs.username, "token": "same_tok", "agentPort": 12345, "controlPort": 12346, "hostPid": 999999, "sessionId": 2}),
                encoding="utf-8",
            )
            self.assertIsNone(cs._try_attach_warm_session())
            self.assertFalse(cs.active_session_file.exists())

    def test_mcp_malformed_ids_lane_cleanup_and_generation_binding(self) -> None:
        mgr = ComputerManager(reaper_interval_sec=0.0, cleanup_orphan_sandboxes=False)
        mgr.register_backend_type("sandbox", lambda **kw: _FakeGuiBackend(**kw), consumes_child_session_slot=False)
        srv = McpComputerServer(manager=mgr)
        try:
            # Malformed unhashable IDs and bool IDs MUST return -32600 without crashing run_stdio()!
            for bad_id in ([1, 2], {"x": 1}, True):
                resp = srv.handle_message({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
                assert resp is not None
                self.assertEqual(resp["error"]["code"], -32600)
                self.assertIsNone(resp["id"])

            # Malformed notifications/cancelled requestId MUST be discarded cleanly!
            self.assertIsNone(
                srv.handle_message(
                    {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": [1, 2]}}
                )
            )

            # Empty lanes MUST be removed after draining in run_stdio() (no leak on nonexistent IDs)!
            in_lines = "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": [1], "method": "tools/call", "params": {"name": "computer_list", "arguments": {}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "computer_click", "arguments": {"computer_id": "ghost_id", "x": 1, "y": 1}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 11, "method": "ping"}),
                ]
            ) + "\n"
            import io
            fake_in = io.TextIOWrapper(io.BytesIO(in_lines.encode("utf-8")), encoding="utf-8")
            fake_out_buf = io.BytesIO()
            fake_out = io.TextIOWrapper(fake_out_buf, encoding="utf-8")
            with mock.patch.object(sys, "stdin", fake_in), mock.patch.object(sys, "stdout", fake_out):
                srv.run_stdio()
            fake_out.flush()
            out_msgs = [json.loads(line) for line in fake_out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
            self.assertEqual(len(out_msgs), 3)
            self.assertEqual(out_msgs[0]["error"]["code"], -32600)
            self.assertTrue(out_msgs[1]["result"]["isError"])
            self.assertEqual(out_msgs[2]["id"], 11)
            self.assertEqual(len(srv._lanes), 0, f"Expected empty _lanes after drain, got {srv._lanes}")
        finally:
            mgr.close(logoff_all=True)

    def test_pid_creation_time_guard_and_bin_dir_resolver(self) -> None:
        my_pid = os.getpid()
        ct = get_process_creation_time(my_pid)
        self.assertIsNotNone(ct)
        assert ct is not None
        # Wrong creation time must treat PID as already replaced -> wait returns True immediately & terminate does NOT kill self!
        self.assertTrue(wait_process_exit(my_pid, timeout_ms=5000, expected_creation_time=ct + 1))
        self.assertTrue(terminate_process_pid(my_pid, expected_creation_time=ct + 1))

        # resolve_bin_dir finds repo bin or AGY_COMPUTER_BIN_DIR
        resolved = resolve_bin_dir()
        self.assertTrue((resolved / "AgyHiddenDesktopAgent.exe").is_file(), f"Missing exe in {resolved}")

        # _resolve_dist_bin_dir MUST skip console script Scripts/agy-computer-mcp.exe and find share/agy_computer/bin!
        with tempfile.TemporaryDirectory(prefix="agy_dist_rec_") as tmp:
            root = Path(tmp)
            scripts_dir = root / "Scripts"
            scripts_dir.mkdir()
            (scripts_dir / "agy-computer-mcp.exe").write_bytes(b"stub")
            native_dir = root / "share" / "agy_computer" / "bin"
            native_dir.mkdir(parents=True)
            (native_dir / "AgyHiddenDesktopAgent.exe").write_bytes(b"stub")

            this_init = Path(agy_computer.__file__).resolve()
            fake_dist = mock.MagicMock()
            fake_dist.files = [
                Path("../../Scripts/agy-computer-mcp.exe"),
                Path("../../share/agy_computer/bin/AgyHiddenDesktopAgent.exe"),
            ]
            mapping = {
                "agy_computer/__init__.py": this_init,
                Path("../../Scripts/agy-computer-mcp.exe"): scripts_dir / "agy-computer-mcp.exe",
                Path("../../share/agy_computer/bin/AgyHiddenDesktopAgent.exe"): native_dir / "AgyHiddenDesktopAgent.exe",
            }
            fake_dist.locate_file.side_effect = lambda p: mapping[p]
            with mock.patch("importlib.metadata.distribution", return_value=fake_dist):
                dist_bin = resolve_bin_dir()
                self.assertEqual(dist_bin.resolve(), native_dir.resolve())


if __name__ == "__main__":
    unittest.main(verbosity=2)
