"""Regression tests for the Windows isolation boundaries."""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import types
import threading
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

if os.name == "nt":
    from agy_computer.rpc_client import JsonRpcTcpClient
    from agy_computer.sandbox_backend import IsolatedSandboxBackend
    from agy_computer.win32_utils import (
        assert_control_dir_sealed_from_user,
        open_verified_regular_file_for_read,
        read_sealed_control_json,
        reject_unsafe_path_syntax,
        safe_download_file_from_workspace,
        safe_upload_file_to_workspace,
    )
else:
    spec = importlib.util.spec_from_file_location(
        "agy_test_rpc_client", ROOT / "src" / "agy_computer" / "rpc_client.py"
    )
    assert spec is not None and spec.loader is not None
    rpc_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rpc_module)
    JsonRpcTcpClient = rpc_module.JsonRpcTcpClient
    spec = importlib.util.spec_from_file_location(
        "agy_test_win32_utils", ROOT / "src" / "agy_computer" / "win32_utils.py"
    )
    assert spec is not None and spec.loader is not None
    path_module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"msvcrt": types.ModuleType("msvcrt")}):
        spec.loader.exec_module(path_module)
    reject_unsafe_path_syntax = path_module.reject_unsafe_path_syntax


class TestControlRpcPeer(unittest.TestCase):
    def test_control_secret_sent_only_after_peer_proof(self):
        for valid in (False, True):
            with self.subTest(valid_proof=valid), socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                port = listener.getsockname()[1]
                token = "synthetic-control-token"
                requests = []
                failures = []

                def serve():
                    try:
                        with listener.accept()[0] as peer, peer.makefile("rwb") as stream:
                            peer.settimeout(3)
                            request = json.loads(stream.readline())
                            requests.append(request)
                            message = f"agy-control-v1|{port}|{request['params']['nonce']}".encode("ascii")
                            proof = hmac.new(token.encode(), message, hashlib.sha256).hexdigest() if valid else "0" * 64
                            stream.write(json.dumps({"ok": True, "result": {"proof": proof}}).encode() + b"\n")
                            stream.flush()
                            for _ in range(2):
                                line = stream.readline()
                                if not line:
                                    break
                                requests.append(json.loads(line))
                                stream.write(b'{"ok":true,"result":{"connected":true}}\n')
                                stream.flush()
                    except Exception as exc:
                        failures.append(exc)

                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                client = JsonRpcTcpClient(port, token, timeout=3, authenticate_peer=True)
                try:
                    if valid:
                        self.assertTrue(client.call("status")["connected"])
                        self.assertTrue(client.call("status")["connected"])
                    else:
                        with self.assertRaises(PermissionError):
                            client.call("status")
                finally:
                    client.close()
                    thread.join(4)
                self.assertFalse(thread.is_alive())
                self.assertEqual(failures, [])
                self.assertEqual(requests[0]["method"], "authenticate")
                self.assertNotIn("token", requests[0])
                self.assertEqual([r["token"] for r in requests[1:]], [token, token] if valid else [])


class TestWindowsPathSyntax(unittest.TestCase):
    def test_windows_path_components(self):
        for path in (r"C:relative", r"\rooted", r"/\server\share\file", r"a\..\b",
                     r"a\file:stream", r"a\NUL.txt", r"a\COM¹.log", "a\\name.", "a\\name "):
            with self.subTest(path=path), self.assertRaises(ValueError):
                reject_unsafe_path_syntax(path, "fixture", allow_absolute=True)
        for path in (r"one\two.txt", r"C:\one\RUNNER~1\two.txt"):
            reject_unsafe_path_syntax(path, "fixture", allow_absolute=True)


@unittest.skipUnless(os.name == "nt", "Requires Windows filesystem and ACLs")
class TestWindowsIsolation(unittest.TestCase):
    def test_file_transfers_with_pinned_paths_and_short_names(self):
        with tempfile.TemporaryDirectory(prefix="agy_isolation_") as tmp:
            root = Path(tmp).resolve()
            anchor = root / "workspace_anchor_for_short_name"
            work = anchor / "nested_workspace_with_a_long_name"
            work.mkdir(parents=True)
            source = root / "sample.txt"
            source.write_bytes(b"fixture")
            outside = root / "outside"
            outside.mkdir()
            marker = outside / "marker.txt"
            marker.write_bytes(b"unchanged")

            short_name = ctypes.windll.kernel32.GetShortPathNameW
            short_name.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
            short_name.restype = ctypes.c_uint32
            buffer = ctypes.create_unicode_buffer(1024)
            self.assertGreater(short_name(str(work), buffer, len(buffer)), 0)
            short_work = Path(buffer.value)
            from agy_computer import win32_utils
            write_transfer = win32_utils._write_transfer

            def verify_pins(parent, destination, data):
                with self.assertRaises(PermissionError):
                    work.rename(anchor / "moved")
                return write_transfer(parent, destination, data)

            with mock.patch.object(win32_utils, "_write_transfer", side_effect=verify_pins):
                self.assertTrue(safe_upload_file_to_workspace(work, str(source), "sub/sample.txt",
                                                               trusted_parent=short_work.parent)["ok"])
            fd, final, _ = open_verified_regular_file_for_read(
                work, short_work / "sub" / "sample.txt", trusted_parent=short_work.parent
            )
            with os.fdopen(fd, "rb") as result:
                self.assertEqual(result.read(), b"fixture")
            self.assertEqual(final, work / "sub" / "sample.txt")

            destination = outside / "output.txt"
            self.assertTrue(safe_download_file_from_workspace(
                work, "sub/sample.txt", str(destination), protected_dirs=[],
                allowed_download_roots=[outside],
            )["ok"])
            self.assertEqual(destination.read_bytes(), b"fixture")
            with self.assertRaises(ValueError):
                safe_download_file_from_workspace(
                    work, "sub/sample.txt", str(outside / "missing" / "output.txt"),
                    protected_dirs=[outside],
                )
            self.assertFalse((outside / "missing").exists())

            linked = work / "linked.txt"
            os.link(marker, linked)
            with self.assertRaisesRegex(ValueError, "Hard-linked"):
                safe_upload_file_to_workspace(work, str(source), linked.name, trusted_parent=anchor)
            self.assertEqual(marker.read_bytes(), b"unchanged")

    def test_control_acl_rejects_other_local_groups_and_unsafe_records(self):
        with tempfile.TemporaryDirectory(prefix="agy_isolation_acl_") as tmp:
            sessions = Path(tmp).resolve() / "sessions"
            sessions.mkdir()
            subprocess.run([
                "icacls", str(sessions), "/inheritance:r", "/grant:r",
                "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
                f"{os.environ['USERNAME']}:(OI)(CI)F",
            ], check=True, capture_output=True)
            assert_control_dir_sealed_from_user(sessions, "")
            record = sessions / "record.json"
            record.write_text('{"fixture":true}', encoding="utf-8")
            self.assertTrue(read_sealed_control_json(record, "")["fixture"])

            subprocess.run(["icacls", str(record), "/grant", "*S-1-5-32-555:R"],
                           check=True, capture_output=True)
            with self.assertRaises(PermissionError):
                read_sealed_control_json(record, "")
            subprocess.run(["icacls", str(sessions), "/grant", "*S-1-5-32-555:RX"],
                           check=True, capture_output=True)
            with self.assertRaises(PermissionError):
                assert_control_dir_sealed_from_user(sessions, "")

    def test_native_cleanup_keeps_outside_fixture(self):
        runner = ROOT / "bin" / "AgySandboxRunner.exe"
        if not runner.is_file():
            self.skipTest("Build native helpers first")
        with tempfile.TemporaryDirectory(prefix="agy_isolation_cleanup_") as tmp:
            root = Path(tmp).resolve()
            workspace = root / "sandbox" / "workspace"
            workspace.mkdir(parents=True)
            (workspace / "sample.txt").write_bytes(b"remove")
            outside = root / "outside"
            outside.mkdir()
            (outside / "sample.txt").write_bytes(b"retain")
            junction = workspace / "junction"
            subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                           check=True, capture_output=True)
            try:
                proc = subprocess.run(
                    [str(runner), "cleanup", "--stdin"],
                    input=json.dumps({"sandboxDir": str(workspace.parent)}),
                    capture_output=True, text=True, encoding="utf-8", timeout=15,
                )
                self.assertTrue(json.loads(proc.stdout)["sandboxDirRemoved"], proc.stdout)
                self.assertFalse(workspace.parent.exists())
                self.assertEqual((outside / "sample.txt").read_bytes(), b"retain")
            finally:
                if junction.exists():
                    os.rmdir(junction)

    def test_native_appcontainer_job_lifecycle(self):
        runner = ROOT / "bin" / "AgySandboxRunner.exe"
        if not runner.is_file():
            self.skipTest("Build native helpers first")
        with tempfile.TemporaryDirectory(prefix="agy_isolation_job_") as tmp:
            backend = IsolatedSandboxBackend(computer_id="ci_job", shared_root=tmp, bin_dir=str(runner.parent))
            backend.create()
            try:
                result = backend.exec("echo isolated-job-ok")
                self.assertTrue(result["verifiedAppContainer"])
                self.assertEqual(result["appContainerSid"], backend.app_container_sid)
                self.assertEqual(result["activeProcessesAfterTerminate"], 0)
                self.assertIn("isolated-job-ok", result["stdout"])
            finally:
                self.assertTrue(backend.destroy()["ok"])


if __name__ == "__main__":
    unittest.main()
