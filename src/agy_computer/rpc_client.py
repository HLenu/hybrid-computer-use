"""Lightweight newline-delimited JSON-RPC client over localhost TCP."""

from __future__ import annotations

import json
import socket
import threading
import time
from typing import Any, Callable, Dict, Optional, Set


def find_free_port(exclude: Optional[Set[int]] = None) -> int:
    excluded = exclude or set()
    for _ in range(16):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        if port not in excluded:
            return port
    raise RuntimeError(f"Unable to allocate free port outside {excluded}")


class JsonRpcTcpClient:
    def __init__(
        self,
        port: int,
        token: str,
        timeout: float = 20.0,
        on_call_start: Optional[Callable[[], None]] = None,
        on_call_end: Optional[Callable[[], None]] = None,
    ):
        self.port = port
        self.token = token
        self.timeout = timeout
        self._on_call_start = on_call_start
        self._on_call_end = on_call_end

    def call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        track_activity: bool = True,
    ) -> Dict[str, Any]:
        eff_timeout = self.timeout if timeout is None else max(0.05, float(timeout))
        deadline = time.monotonic() + eff_timeout
        payload = json.dumps(
            {"token": self.token, "method": method, "params": params or {}},
            ensure_ascii=False,
        ) + "\n"
        if track_activity and self._on_call_start is not None:
            self._on_call_start()
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=eff_timeout) as sock:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    raise TimeoutError(f"RPC '{method}' exceeded total deadline ({eff_timeout:.2f}s) during connect")
                sock.settimeout(rem)
                sock.sendall(payload.encode("utf-8"))
                chunks = []
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        raise TimeoutError(f"RPC '{method}' exceeded total deadline ({eff_timeout:.2f}s)")
                    sock.settimeout(rem)
                    buf = sock.recv(65536)
                    if not buf:
                        break
                    chunks.append(buf)
                    if b"\n" in buf:
                        break
            raw = b"".join(chunks).decode("utf-8").strip()
            if not raw:
                raise RuntimeError(f"Empty response from agent for method '{method}'")
            resp = json.loads(raw)
            if not resp.get("ok"):
                raise RuntimeError(f"Agent error in '{method}': {resp.get('error')}")
            return resp["result"]
        finally:
            if track_activity and self._on_call_end is not None:
                self._on_call_end()


class RpcComputerBackendMixin:
    """Shared RPC delegation for any backend speaking the AgySessionAgent JSON-RPC protocol."""

    _rpc: Optional[JsonRpcTcpClient]
    _activity_lock: threading.Lock
    _in_flight: int
    _last_activity: float

    def _init_activity_tracking(self) -> None:
        self._activity_lock = threading.Lock()
        self._in_flight = 0
        self._last_activity = time.monotonic()

    def _on_activity_start(self) -> None:
        with self._activity_lock:
            self._in_flight += 1
            self._last_activity = time.monotonic()

    def _on_activity_end(self) -> None:
        with self._activity_lock:
            self._in_flight = max(0, self._in_flight - 1)
            self._last_activity = time.monotonic()

    def touch_activity(self) -> None:
        with self._activity_lock:
            self._last_activity = time.monotonic()

    def get_activity_snapshot(self) -> Dict[str, Any]:
        with self._activity_lock:
            now = time.monotonic()
            return {
                "inFlight": self._in_flight,
                "idleSeconds": round(max(0.0, now - self._last_activity), 3),
                "lastActivityMonotonic": self._last_activity,
            }

    def _require_rpc(self) -> JsonRpcTcpClient:
        if self._rpc is None:
            raise RuntimeError("Computer backend not created yet. Call create() first.")
        return self._rpc

    def observe(
        self,
        include_screenshot: bool = True,
        save_path: Optional[str] = None,
        hwnd: Optional[str] = None,
        max_depth: int = 5,
        max_elements: int = 120,
        annotate: bool = False,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "includeScreenshot": include_screenshot,
            "includeBase64": include_screenshot,
            "maxDepth": max_depth,
            "maxElements": max_elements,
            "annotate": annotate,
        }
        if save_path:
            params["savePath"] = save_path
        if hwnd:
            params["hwnd"] = hwnd
        return self._require_rpc().call("observe", params)

    def screenshot(self, save_path: Optional[str] = None, include_base64: bool = True) -> Dict[str, Any]:
        params: Dict[str, Any] = {"includeBase64": include_base64}
        if save_path:
            params["savePath"] = save_path
        return self._require_rpc().call("screenshot", params)

    def listWindows(self) -> list:
        return self._require_rpc().call("listWindows")["windows"]

    def inspectUI(self, hwnd: Optional[str] = None, max_depth: int = 5, max_elements: int = 120) -> Dict[str, Any]:
        params: Dict[str, Any] = {"maxDepth": max_depth, "maxElements": max_elements}
        if hwnd:
            params["hwnd"] = hwnd
        return self._require_rpc().call("inspectUI", params)

    def click(self, x: int, y: int, button: str = "left") -> Dict[str, Any]:
        return self._require_rpc().call("click", {"x": int(x), "y": int(y), "button": button})

    def doubleClick(self, x: int, y: int) -> Dict[str, Any]:
        return self._require_rpc().call("doubleClick", {"x": int(x), "y": int(y)})

    def move(self, x: int, y: int) -> Dict[str, Any]:
        return self._require_rpc().call("move", {"x": int(x), "y": int(y)})

    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> Dict[str, Any]:
        return self._require_rpc().call("drag", {"x1": int(x1), "y1": int(y1), "x2": int(x2), "y2": int(y2), "steps": int(steps)})

    def scroll(self, x: int, y: int, delta_y: int = -120, delta_x: int = 0) -> Dict[str, Any]:
        return self._require_rpc().call("scroll", {"x": int(x), "y": int(y), "deltaY": int(delta_y), "deltaX": int(delta_x)})

    def type(self, text: str) -> Dict[str, Any]:
        return self._require_rpc().call("type", {"text": text})

    def key(self, key: str) -> Dict[str, Any]:
        return self._require_rpc().call("key", {"key": key})

    def invoke(self, ref: str) -> Dict[str, Any]:
        return self._require_rpc().call("invoke", {"ref": ref})

    def setValue(self, ref: str, value: str, replace: bool = True) -> Dict[str, Any]:
        return self._require_rpc().call("setValue", {"ref": ref, "value": value, "replace": replace})

    def launch(self, command: str, args: str = "", working_dir: str = "", wait_ms: int = 1500) -> Dict[str, Any]:
        return self._require_rpc().call("launch", {"command": command, "args": args, "workingDir": working_dir, "waitMs": int(wait_ms)})

    def exec(self, command: str, working_dir: str = "", timeout_ms: int = 15000) -> Dict[str, Any]:
        return self._require_rpc().call("exec", {"command": command, "workingDir": working_dir, "timeoutMs": int(timeout_ms)}, timeout=max(20.0, timeout_ms / 1000.0 + 5.0))

    def pause(self) -> Dict[str, Any]:
        return self._require_rpc().call("pause")

    def resume(self) -> Dict[str, Any]:
        return self._require_rpc().call("resume")
