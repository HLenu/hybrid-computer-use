"""Portable concurrency regressions and a Windows-only native listener smoke test."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import queue
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer.manager import ComputerManager, _MAX_STOPPED_RECORDS
from agy_computer.mcp_server import McpComputerServer, _MAX_CONTROL_REQUESTS, _MAX_WORK_REQUESTS
from agy_computer.rpc_client import JsonRpcTcpClient, find_free_port
from agy_computer.sandbox_backend import IsolatedSandboxBackend
from agy_computer import win32_utils


class FakeBackend:
    def __init__(self, computer_id, start=None):
        self.computer_id = computer_id
        self.start = start

    def create(self):
        if self.start:
            self.start()
        return {"sessionId": 123}

    def destroy(self):
        return {"sessionCleared": True}

    def get_capabilities(self):
        return {}


def make_manager(**kwargs):
    manager = ComputerManager(
        cleanup_orphan_sandboxes=False, reaper_interval_sec=0,
        memory_provider=lambda: {"availPhysMb": 256}, **kwargs,
    )
    manager.register_backend_type("fake", FakeBackend, reclaim_on_idle=True)
    return manager


class TestManagerLifecycle(unittest.TestCase):
    def test_unique_ids_and_reclaimed_history_stay_bounded(self):
        with make_manager(idle_timeout_sec=10) as manager:
            manager.create("live", backend="fake")
            for i in range(500):
                cid = f"destroy-{i}"
                manager.create(cid, backend="fake")
                manager.destroy(cid)
            self.assertEqual(len(manager._id_locks), 0)

            for i in range(_MAX_STOPPED_RECORDS + 50):
                cid = f"reclaim-{i}"
                manager.create(cid, backend="fake")
                manager._records[cid].last_activity_monotonic -= 20
            manager.touch("live")
            reclaimed = manager.reclaim_idle()["reclaimed"]
            self.assertEqual(len(reclaimed), _MAX_STOPPED_RECORDS + 50)
            records = manager.list_computers()["computers"]
            self.assertEqual(sum(record["state"] == "stopped" for record in records), _MAX_STOPPED_RECORDS)
            self.assertEqual(next(r for r in records if r["computerId"] == "live")["state"], "running")
            self.assertEqual(len(manager._id_locks), 0)

    def test_blocked_create_leaves_other_ids_and_status_responsive(self):
        entered = threading.Event()
        release = threading.Event()

        def start():
            entered.set()
            if not release.wait(10):
                raise TimeoutError("test did not release create")

        with make_manager() as manager, ThreadPoolExecutor(max_workers=4) as pool:
            manager.register_backend_type("stall", lambda **kw: FakeBackend(**kw, start=start))
            slow = pool.submit(manager.create, "slow", backend="stall")
            try:
                self.assertTrue(entered.wait(3))
                status = pool.submit(manager.list_computers).result(timeout=2)
                self.assertEqual(status["computers"][0]["state"], "creating")
                self.assertEqual(pool.submit(manager.create, "fast", backend="fake").result(timeout=2)["computerId"], "fast")
                same_id = pool.submit(manager.create, "slow", backend="fake")
                self.assertFalse(same_id.done())
            finally:
                release.set()
            self.assertEqual(slow.result(timeout=3)["computerId"], "slow")
            self.assertEqual(same_id.result(timeout=3)["computerId"], "slow")

    def test_low_memory_reclaim_releases_single_child_slot(self):
        with make_manager(idle_timeout_sec=None, low_memory_idle_sec=1, min_session_age_sec=0) as manager:
            manager.register_backend_type("fake_child", FakeBackend, consumes_child_session_slot=True)
            for i in range(100):
                cid = f"child-{i}"
                manager.create(cid, backend="fake_child")
                manager._records[cid].last_activity_monotonic -= 2
                reclaimed = manager.reclaim_idle()["reclaimed"]
                self.assertEqual([(r["computerId"], r["reason"]) for r in reclaimed], [(cid, "low_memory")])
                self.assertEqual(manager.list_computers()["activeChildSessions"], 0)

    def test_missing_sandbox_runner_preserves_orphan_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            sandbox = IsolatedSandboxBackend(computer_id="missing-runner", shared_root=temp, bin_dir=temp)
            sandbox.sandbox_dir.mkdir(parents=True)
            sandbox.meta_file.write_text("{}", encoding="utf-8")
            with self.assertRaises(FileNotFoundError):
                sandbox.destroy()
            self.assertTrue(sandbox.meta_file.exists())
            self.assertTrue(sandbox.sandbox_dir.exists())

            new_sandbox = IsolatedSandboxBackend(computer_id="never-created", shared_root=temp, bin_dir=temp)
            with self.assertRaises(FileNotFoundError):
                new_sandbox.create()
            self.assertFalse(new_sandbox.meta_file.exists())


class TestRpcLifecycle(unittest.TestCase):
    def test_close_interrupts_checked_out_connections(self):
        received = queue.Queue()
        disconnected = queue.Queue()

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                if self.rfile.readline():
                    received.put(True)
                    if not self.rfile.read(1):
                        disconnected.put(True)

        class Server(socketserver.ThreadingTCPServer):
            request_queue_size = 16

        with Server(("127.0.0.1", 0), Handler) as server:
            serving = threading.Thread(target=server.serve_forever)
            serving.start()
            try:
                with ThreadPoolExecutor(max_workers=8) as pool:
                    client = JsonRpcTcpClient(server.server_address[1], "test", timeout=4)
                    try:
                        calls = [pool.submit(client.call, "ping") for _ in range(8)]
                        for _ in calls:
                            received.get(timeout=3)
                        client.close()
                        for call in calls:
                            with self.assertRaises((RuntimeError, OSError)) as raised:
                                call.result(timeout=1)
                            self.assertNotIsInstance(raised.exception, TimeoutError)
                            disconnected.get(timeout=2)
                        with self.assertRaisesRegex(RuntimeError, "closed"):
                            client.call("ping")
                    finally:
                        client.close()
            finally:
                server.shutdown()
                serving.join(timeout=3)

    def test_stalled_wts_probe_does_not_spawn_more_workers_or_block_logoff(self):
        entered = threading.Event()
        release = threading.Event()
        exited = threading.Event()

        def blocked(*args, **kwargs):
            entered.set()
            try:
                release.wait(10)
                return True, []
            finally:
                exited.set()

        with patch.object(win32_utils, "find_user_sessions_checked", side_effect=blocked) as probe:
            try:
                self.assertEqual(win32_utils.find_user_sessions_bounded("test", 0.1), (False, []))
                self.assertTrue(entered.is_set())
                for i in range(100):
                    self.assertEqual(win32_utils.find_user_sessions_bounded(f"test-{i}", 0.002), (False, []))
                self.assertEqual(probe.call_count, 1)
                with patch.object(win32_utils, "logoff_session", return_value=True):
                    self.assertEqual(win32_utils.logoff_session_bounded(123), (True, True))
            finally:
                release.set()
                self.assertTrue(exited.wait(3))
        with patch.object(win32_utils, "find_user_sessions_checked", return_value=(True, [])):
            self.assertEqual(win32_utils.find_user_sessions_bounded("test"), (True, []))


def tool_call(request_id, tool):
    return json.dumps({
        "jsonrpc": "2.0", "method": "tools/call", "id": request_id,
        "params": {"name": tool, "arguments": {"computer_id": f"id-{request_id}"}},
    })


class TestMcpCapacity(unittest.TestCase):
    def test_work_capacity_covers_distinct_ids_and_parallel_calls(self):
        self.run_flood(_MAX_WORK_REQUESTS, ("computer_observe", "computer_exec"), "computer_list")

    def test_control_capacity_preserves_work_pool(self):
        self.run_flood(_MAX_CONTROL_REQUESTS, ("computer_list",), "computer_observe")

    def run_flood(self, capacity, flooded_tools, independent_tool):
        release = threading.Event()
        responded = threading.Event()
        response_sink = io.StringIO()

        def execute(req_id, name, *_args, **_kwargs):
            if name == independent_tool:
                responded.set()
            elif not release.wait(10):
                raise TimeoutError("test did not release workers")
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        count = capacity + 50

        def input_lines():
            try:
                for i in range(count):
                    yield tool_call(i, flooded_tools[i % len(flooded_tools)])
                yield tool_call(count, independent_tool)
                self.assertTrue(responded.wait(3))
            finally:
                release.set()

        with make_manager() as manager:
            server = McpComputerServer(manager=manager)
            with patch.object(server, "_execute_tool_response", side_effect=execute):
                with patch.object(sys, "stdin", input_lines()), patch.object(sys, "stdout", response_sink):
                    server.run_stdio()
            responses = {r["id"]: r["result"] for r in map(json.loads, response_sink.getvalue().splitlines())}
            self.assertEqual(len(responses), count + 1)
            self.assertEqual({i for i, r in responses.items() if r.get("isError")}, set(range(capacity, count)))
            self.assertEqual(responses[count], {})
            self.assertFalse(server._active_requests)
            self.assertFalse(server._lanes)


@unittest.skipUnless(os.name == "nt", "requires a Windows native binary")
class TestNativeAgentLifecycle(unittest.TestCase):
    def test_idle_connections_are_closed_on_listener_rotation(self):
        exe = ROOT / "bin" / "AgySessionAgent.exe"
        if not exe.is_file():
            self.skipTest("run native/build.ps1 to build AgySessionAgent.exe")
        with tempfile.TemporaryDirectory() as temp:
            boot = Path(temp) / "boot.json"
            process = subprocess.Popen([str(exe), "--watch", str(boot)])
            old_sockets = []
            previous_port = 0
            try:
                for i in range(12):
                    port = find_free_port(exclude={previous_port})
                    previous_port = port
                    token = f"test-token-{i}"
                    win32_utils.atomic_write_json(boot, {"nonce": str(i), "agentPort": port, "token": token})
                    client = JsonRpcTcpClient(port, token, timeout=0.5, pool_size=0)
                    deadline = time.monotonic() + 8
                    while True:
                        try:
                            ping = client.call("ping")
                            break
                        except (OSError, RuntimeError):
                            if process.poll() is not None or time.monotonic() >= deadline:
                                raise
                            time.sleep(0.08)
                    self.assertEqual(ping["pid"], process.pid)
                    for sock in old_sockets:
                        with sock:
                            try:
                                self.assertEqual(sock.recv(1), b"")
                            except ConnectionResetError:
                                pass
                    old_sockets.clear()
                    # Multiple authentic, idle sockets must retire with the listener.
                    for _ in range(4):
                        sock = socket.create_connection(("127.0.0.1", port), timeout=2)
                        old_sockets.append(sock)
                        sock.sendall(json.dumps({"token": token, "method": "ping"}).encode() + b"\n")
                        with sock.makefile("rb") as stream:
                            self.assertTrue(json.loads(stream.readline())["ok"])
            finally:
                for sock in old_sockets:
                    sock.close()
                process.kill()
                process.wait(timeout=5)

    def test_hidden_launch_job_is_reaped_when_agent_terminates(self):
        from agy_computer.hidden_desktop_backend import HiddenDesktopBackend
        from stress_windows_lifecycle import child_processes

        bin_dir = ROOT / "bin"
        if not (bin_dir / "AgyHiddenDesktopAgent.exe").is_file():
            self.skipTest("run native/build.ps1 to build AgyHiddenDesktopAgent.exe")
        backend = HiddenDesktopBackend(bin_dir=str(bin_dir))
        identities = []
        try:
            backend.create()
            command = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
            launch = backend.launch(f'"{command}"', args="/d /c ping.exe -t 127.0.0.1 >nul", wait_ms=100)
            root_pid = launch["pid"]
            identities.append((root_pid, win32_utils.get_process_creation_time(root_pid)))
            descendants = child_processes(root_pid)
            self.assertTrue(descendants, "child command did not start a descendant")
            identities.extend((pid, win32_utils.get_process_creation_time(pid)) for pid in descendants)
            self.assertTrue(all(created for _, created in identities))
            agent = backend._proc
            agent.kill()
            agent.wait(timeout=5)
            for pid, created in identities:
                self.assertTrue(win32_utils.wait_process_exit(pid, timeout_ms=5000, expected_creation_time=created), pid)
        finally:
            backend.destroy()
            for pid, created in identities:
                if created:
                    win32_utils.terminate_process_pid(pid, expected_creation_time=created)


if __name__ == "__main__":
    unittest.main()
