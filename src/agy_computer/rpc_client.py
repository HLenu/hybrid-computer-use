"""Lightweight newline-delimited JSON-RPC client over localhost TCP."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import select
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple


_STRICT_IDEMPOTENT_METHODS = frozenset({"ping", "status", "listWindows"})


def _is_safe_to_retry(method: str, params: Optional[Dict[str, Any]]) -> bool:
    """Only allow automatic pooled-EOF replay for strictly side-effect-free operations."""
    if method in _STRICT_IDEMPOTENT_METHODS:
        return True
    if method == "screenshot":
        return not bool((params or {}).get("savePath"))
    return False


class _EmptyResponseError(RuntimeError):
    """Internal marker for empty/EOF RPC response eligible for idempotent pooled retry."""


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
        pool_size: int = 2,
        max_line_bytes: int = 64 * 1024 * 1024,
        authenticate_peer: bool = False,
    ):
        self.port = port
        self.token = token
        self.timeout = timeout
        self._on_call_start = on_call_start
        self._on_call_end = on_call_end
        self._pool_size = max(0, int(pool_size))
        self._max_line_bytes = max(1024, int(max_line_bytes))
        self._pool_lock = threading.Lock()
        self._pool: List[socket.socket] = []
        self._closed = False
        self._authenticate_peer = authenticate_peer

    def _acquire_sock(self, timeout: float) -> Tuple[socket.socket, bool]:
        with self._pool_lock:
            if self._closed:
                raise RuntimeError("JsonRpcTcpClient is closed")
            while self._pool:
                sock = self._pool.pop()
                try:
                    readable, _, _ = select.select([sock], [], [], 0)
                except Exception:
                    readable = [sock]
                if readable:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    continue
                return sock, True

        sock = socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock, False

    def _release_sock(self, sock: socket.socket) -> None:
        with self._pool_lock:
            if self._closed or len(self._pool) >= self._pool_size:
                try:
                    sock.close()
                except OSError:
                    pass
                return
            self._pool.append(sock)

    def close(self) -> None:
        with self._pool_lock:
            self._closed = True
            socks = self._pool
            self._pool = []
        for sock in socks:
            try:
                sock.close()
            except OSError:
                pass

    def _exchange(self, sock: socket.socket, payload: bytes, deadline: float, max_bytes: int) -> Dict[str, Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("RPC exchange exceeded its deadline")
        sock.settimeout(remaining)
        sock.sendall(payload)

        response = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("RPC exchange exceeded its deadline")
            sock.settimeout(remaining)
            chunk = sock.recv(min(65536, max_bytes + 1))
            if not chunk:
                raise _EmptyResponseError("Incomplete RPC response (missing newline)")
            response.extend(chunk)
            if len(response) > max_bytes:
                raise ValueError(f"RPC response exceeded max_line_bytes ({max_bytes})")
            if b"\n" in chunk:
                break
        if response.index(b"\n") != len(response) - 1:
            raise RuntimeError("RPC protocol desync: trailing bytes after first LF")
        raw = response[:-1].decode("utf-8").strip()
        if not raw:
            raise _EmptyResponseError("Empty RPC response")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("RPC response must be a JSON object")
        return parsed

    def _verify_peer(self, sock: socket.socket, deadline: float) -> None:
        nonce = secrets.token_hex(32)
        challenge = {"method": "authenticate", "params": {"nonce": nonce}}
        reply = self._exchange(sock, (json.dumps(challenge) + "\n").encode("ascii"), deadline, 2048)
        result = reply.get("result")
        proof = result.get("proof") if isinstance(result, dict) else None
        message = f"agy-control-v1|{self.port}|{nonce}".encode("ascii")
        expected = hmac.new(self.token.encode("utf-8"), message, hashlib.sha256).hexdigest()
        if reply.get("ok") is not True or not isinstance(proof, str) or not proof.isascii() or not hmac.compare_digest(proof, expected):
            raise PermissionError("Host control listener failed authentication")

    def _call_once(self, payload_bytes: bytes, deadline: float) -> Dict[str, Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("RPC call exceeded its deadline before connecting")
        sock, reused_from_pool = self._acquire_sock(remaining)
        healthy = False
        try:
            if self._authenticate_peer and not reused_from_pool:
                self._verify_peer(sock, deadline)
            response = self._exchange(sock, payload_bytes, deadline, self._max_line_bytes)
            healthy = True
            return response
        except Exception as exc:
            setattr(exc, "_agi_reused_from_pool", reused_from_pool)
            raise
        finally:
            if healthy:
                self._release_sock(sock)
            else:
                sock.close()

    def call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        track_activity: bool = True,
    ) -> Dict[str, Any]:
        eff_timeout = self.timeout if timeout is None else max(0.05, float(timeout))
        deadline = time.monotonic() + eff_timeout
        payload_bytes = (
            json.dumps(
                {"token": self.token, "method": method, "params": params or {}},
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        if track_activity and self._on_call_start is not None:
            self._on_call_start()
        try:
            for attempt in range(2):
                try:
                    resp = self._call_once(payload_bytes, deadline)
                    break
                except TimeoutError:
                    raise
                except (OSError, _EmptyResponseError) as exc:
                    reused = bool(getattr(exc, "_agi_reused_from_pool", False))
                    if attempt == 0 and reused and _is_safe_to_retry(method, params):
                        continue
                    if isinstance(exc, _EmptyResponseError):
                        raise RuntimeError(str(exc)) from exc
                    raise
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
        image_format: str = "png",
        image_quality: int = 75,
        image_scale: float = 1.0,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "includeScreenshot": include_screenshot,
            "includeBase64": include_screenshot,
            "maxDepth": max_depth,
            "maxElements": max_elements,
            "annotate": annotate,
            "imageFormat": image_format,
            "imageQuality": int(image_quality),
            "imageScale": float(image_scale),
        }
        if save_path:
            params["savePath"] = save_path
        if hwnd:
            params["hwnd"] = hwnd
        return self._require_rpc().call("observe", params)

    def screenshot(
        self,
        save_path: Optional[str] = None,
        include_base64: bool = True,
        image_format: str = "png",
        image_quality: int = 75,
        image_scale: float = 1.0,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "includeBase64": include_base64,
            "imageFormat": image_format,
            "imageQuality": int(image_quality),
            "imageScale": float(image_scale),
        }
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

    def invoke(self, ref: str, ui_generation: Optional[int] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {"ref": ref}
        if ui_generation is not None:
            params["uiGeneration"] = int(ui_generation)
        return self._require_rpc().call("invoke", params)

    def setValue(
        self,
        ref: str,
        value: str,
        replace: bool = True,
        ui_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"ref": ref, "value": value, "replace": replace}
        if ui_generation is not None:
            params["uiGeneration"] = int(ui_generation)
        return self._require_rpc().call("setValue", params)

    def launch(self, command: str, args: str = "", working_dir: str = "", wait_ms: int = 1500) -> Dict[str, Any]:
        return self._require_rpc().call("launch", {"command": command, "args": args, "workingDir": working_dir, "waitMs": int(wait_ms)})

    def exec(
        self,
        command: str,
        working_dir: str = "",
        timeout_ms: int = 15000,
        max_output_bytes: Optional[int] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "command": command,
            "workingDir": working_dir,
            "timeoutMs": int(timeout_ms),
        }
        if max_output_bytes is not None:
            params["maxOutputBytes"] = int(max_output_bytes)
        return self._require_rpc().call(
            "exec",
            params,
            timeout=max(20.0, timeout_ms / 1000.0 + 5.0),
        )

    def pause(self) -> Dict[str, Any]:
        return self._require_rpc().call("pause")

    def resume(self) -> Dict[str, Any]:
        return self._require_rpc().call("resume")

    def getStatus(self) -> Dict[str, Any]:
        return self._require_rpc().call("ping", track_activity=False)
