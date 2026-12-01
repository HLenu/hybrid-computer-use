"""Lightweight newline-delimited JSON-RPC client over localhost TCP."""

from __future__ import annotations

import json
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
        self._active: Set[socket.socket] = set()
        self._closed = False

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
                self._active.add(sock)
                return sock, True

        sock = socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._pool_lock:
                if self._closed:
                    raise RuntimeError("JsonRpcTcpClient is closed")
                self._active.add(sock)
        except BaseException:
            sock.close()
            raise
        return sock, False

    def _release_sock(self, sock: socket.socket, healthy: bool) -> None:
        with self._pool_lock:
            self._active.discard(sock)
            if healthy and not self._closed and len(self._pool) < self._pool_size:
                self._pool.append(sock)
                return
        try:
            sock.close()
        except OSError:
            pass

    def close(self) -> None:
        with self._pool_lock:
            self._closed = True
            socks = [*self._pool, *self._active]
            self._pool = []
            self._active.clear()
        for sock in socks:
            # Stop an in-progress recv/send as well as releasing the owned socket.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _call_once(self, method: str, payload_bytes: bytes, deadline: float, eff_timeout: float) -> Tuple[Dict[str, Any], bool]:
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise TimeoutError(f"RPC '{method}' exceeded total deadline ({eff_timeout:.2f}s) before acquire")
        sock, reused_from_pool = self._acquire_sock(rem)
        healthy = False
        try:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                raise TimeoutError(f"RPC '{method}' exceeded total deadline ({eff_timeout:.2f}s) during connect")
            sock.settimeout(rem)
            sock.sendall(payload_bytes)

            chunks: List[bytes] = []
            total_bytes = 0
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    raise TimeoutError(f"RPC '{method}' exceeded total deadline ({eff_timeout:.2f}s)")
                sock.settimeout(rem)
                try:
                    buf = sock.recv(65536)
                except socket.timeout as exc:
                    raise TimeoutError(f"RPC '{method}' exceeded total deadline ({eff_timeout:.2f}s)") from exc
                if not buf:
                    break
                total_bytes += len(buf)
                if total_bytes > self._max_line_bytes:
                    raise ValueError(
                        f"RPC '{method}' response exceeded max_line_bytes ({self._max_line_bytes})"
                    )
                chunks.append(buf)
                if b"\n" in buf:
                    break

            raw_bytes = b"".join(chunks)
            if not raw_bytes:
                raise _EmptyResponseError(f"Empty response from agent for method '{method}'")

            lf_idx = raw_bytes.find(b"\n")
            if lf_idx == -1:
                raise _EmptyResponseError(f"Incomplete response (missing newline) from agent for method '{method}'")
            if lf_idx != len(raw_bytes) - 1:
                raise RuntimeError(f"Protocol desync in '{method}': trailing bytes after first LF")

            raw = raw_bytes[:lf_idx].decode("utf-8").strip()
            if not raw:
                raise _EmptyResponseError(f"Empty response from agent for method '{method}'")

            resp = json.loads(raw)
            healthy = True
            return resp, reused_from_pool
        except Exception as exc:
            # Attach whether this socket was reused so caller can decide on idempotent retry.
            setattr(exc, "_agi_reused_from_pool", reused_from_pool)
            raise
        finally:
            self._release_sock(sock, healthy)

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
                    resp, _ = self._call_once(method, payload_bytes, deadline, eff_timeout)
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
