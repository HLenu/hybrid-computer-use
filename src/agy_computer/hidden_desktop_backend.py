"""HiddenDesktopBackend — ultra-lightweight (<50ms, 0MB overhead, no admin) CreateDesktopW backend."""

from __future__ import annotations

import json
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional

from .backend import ComputerBackend
from .rpc_client import JsonRpcTcpClient, RpcComputerBackendMixin, find_free_port
from .win32_utils import validate_computer_id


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
        self.bin_dir = Path(bin_dir) if bin_dir else Path(__file__).resolve().parents[2] / "bin"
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

        self._port = find_free_port()
        self._token = secrets.token_hex(16)
        cfg_bytes = json.dumps(
            {
                "port": self._port,
                "token": self._token,
                "width": self.width,
                "height": self.height,
            }
        ).encode("utf-8")

        # Pass token strictly via stdin pipe — NEVER on the process command line!
        self._proc = subprocess.Popen(
            [str(exe), "--stdin"],
            stdin=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.write(cfg_bytes)
            self._proc.stdin.close()
        except OSError:
            self.destroy()
            raise

        self._rpc = JsonRpcTcpClient(
            self._port,
            self._token,
            timeout=15.0,
            on_call_start=self._on_activity_start,
            on_call_end=self._on_activity_end,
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

    def destroy(self) -> Dict[str, Any]:
        if self._rpc is not None:
            try:
                self._rpc.call("shutdown", timeout=2.0)
            except Exception:
                pass
        if self._proc is not None:
            try:
                self._proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        self._rpc = None
        return {"ok": True, "backend": "hidden_desktop"}
