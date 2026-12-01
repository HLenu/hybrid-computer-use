"""HiddenDesktopBackend — ultra-lightweight (<50ms, 0MB overhead, no admin) CreateDesktopW backend."""

from __future__ import annotations

import json
import secrets
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from .backend import ComputerBackend
from .rpc_client import JsonRpcTcpClient, RpcComputerBackendMixin, find_free_port
from .win32_utils import resolve_bin_dir, validate_computer_id


class HiddenDesktopBackend(RpcComputerBackendMixin, ComputerBackend):
    def __init__(
        self,
        width: int = 1280,
        height: int = 800,
        bin_dir: Optional[str] = None,
        computer_id: str = "default",
    ):
        self.computer_id = validate_computer_id(computer_id)
        self.width = width
        self.height = height
        self.bin_dir = resolve_bin_dir(bin_dir)
        self._proc: Optional[subprocess.Popen] = None
        self._rpc: Optional[JsonRpcTcpClient] = None
        self._port: Optional[int] = None
        self._token: Optional[str] = None
        self._init_activity_tracking()

    def get_capabilities(self) -> Dict[str, Any]:
        return {
            "supportsGui": True,
            "headless": False,
            "isolated": False,
            "isolationMechanism": "win32_hidden_desktop",
            "requiresChildSession": False,
            "supportsExec": True,
            "supportsFileTransfer": False,
            "supportsPreview": False,
        }

    def create(self) -> Dict[str, Any]:
        if self._proc is not None:
            return self._require_rpc().call("ping")

        exe = self.bin_dir / "AgyHiddenDesktopAgent.exe"
        if not exe.exists():
            raise FileNotFoundError(f"Native binary missing: {exe}. Run native/build.ps1 first.")

        req_port = self._port or 0
        self._token = secrets.token_hex(16)
        cfg_bytes = json.dumps(
            {
                "port": req_port,
                "token": self._token,
                "width": self.width,
                "height": self.height,
            }
        ).encode("utf-8")

        # Pass token strictly via stdin pipe — NEVER on the process command line!
        self._proc = subprocess.Popen(
            [str(exe), "--stdin"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.write(cfg_bytes)
            self._proc.stdin.close()
        except OSError:
            self.destroy()
            raise

        ready_box: Dict[str, Optional[str]] = {"line": None}
        ready_ev = threading.Event()

        def _read_ready_line() -> None:
            try:
                if self._proc is not None and self._proc.stdout is not None:
                    raw_line = self._proc.stdout.readline()
                    if raw_line:
                        ready_box["line"] = raw_line.decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            finally:
                ready_ev.set()

        threading.Thread(target=_read_ready_line, daemon=True).start()
        ready_ev.wait(timeout=10.0)

        if self._proc.poll() is not None:
            rc = self._proc.returncode
            self.destroy()
            raise RuntimeError(f"AgyHiddenDesktopAgent exited prematurely with code {rc}")

        if ready_box["line"]:
            try:
                ready_info = json.loads(ready_box["line"])
                if isinstance(ready_info, dict) and ready_info.get("port"):
                    self._port = int(ready_info["port"])
            except Exception:
                pass

        if not self._port:
            self._port = find_free_port()

        self._rpc = JsonRpcTcpClient(
            self._port,
            self._token,
            timeout=15.0,
            on_call_start=self._on_activity_start,
            on_call_end=self._on_activity_end,
            pool_size=2,
        )

        deadline = time.time() + 10.0
        last_err = None
        while time.time() < deadline:
            if self._proc.poll() is not None:
                rc = self._proc.returncode
                self.destroy()
                raise RuntimeError(f"AgyHiddenDesktopAgent exited prematurely with code {rc}")
            try:
                info = self._rpc.call("ping", timeout=2.0)
                self.touch_activity()
                return {"backend": "hidden_desktop", "computerId": self.computer_id, **info}
            except Exception as exc:
                last_err = exc
                time.sleep(0.1)
        self.destroy()
        raise TimeoutError(f"HiddenDesktopAgent did not become ready: {last_err}")

    def getStatus(self) -> Dict[str, Any]:
        info = self._require_rpc().call("ping", track_activity=False)
        return {"ok": True, "backend": "hidden_desktop", "computerId": self.computer_id, **info}

    def destroy(self) -> Dict[str, Any]:
        if self._rpc is not None:
            try:
                self._rpc.call("shutdown", timeout=2.0)
            except Exception:
                pass
            try:
                self._rpc.close()
            except Exception:
                pass
        if self._proc is not None:
            try:
                self._proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=3.0)
            for stream in (self._proc.stdin, self._proc.stdout):
                if stream is not None:
                    stream.close()
        self._proc = None
        self._rpc = None
        return {"ok": True, "backend": "hidden_desktop"}
