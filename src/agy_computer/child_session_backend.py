"""ChildSessionBackend (v2 — AV/EDR-hardened zero-SYSTEM runtime + DPAPI + stdin + warm reconnect + workspace)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from .backend import ComputerBackend
from .rpc_client import JsonRpcTcpClient, RpcComputerBackendMixin, find_free_port
from .win32_utils import (
    atomic_write_json,
    find_user_sessions_bounded,
    logoff_session_bounded,
    terminate_process_pid,
    validate_computer_id,
    validate_username,
    wait_process_exit,
    wait_user_sessions_logged_off,
)


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", wintypes.LPVOID),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_unprotect(data: bytes) -> bytes:
    """Decrypt CurrentUser-scoped DPAPI blob purely via Win32 crypt32.dll (zero subprocesses)."""
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = _DATA_BLOB(len(data), buf)
    out_blob = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData failed for agent_cred.dpapi")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def load_dpapi_credential(cred_path: Optional[Path] = None) -> Optional[Dict[str, str]]:
    """Load one-time provisioned credential from %LOCALAPPDATA%\\AgyComputer\\agent_cred.dpapi."""
    path = cred_path or (Path(os.environ.get("LOCALAPPDATA", "")) / "AgyComputer" / "agent_cred.dpapi")
    if not path.exists():
        return None
    raw = _dpapi_unprotect(path.read_bytes())
    return json.loads(raw.decode("utf-8"))


def _spawn_on_default_desktop(cmd_line: str, stdin_bytes: Optional[bytes] = None) -> int:
    """Spawn AgyChildSessionHost.exe explicitly on Host WinSta0\\Default, optionally piping stdin (zero password on disk)."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
    ]
    kernel32.CreatePipe.restype = wintypes.BOOL
    kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    kernel32.SetHandleInformation.restype = wintypes.BOOL
    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_char_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    kernel32.WriteFile.restype = wintypes.BOOL
    kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel32.GetStdHandle.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    h_read = wintypes.HANDLE()
    h_write = wintypes.HANDLE()
    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(_STARTUPINFOW)
    si.lpDesktop = "WinSta0\\Default"
    inherit = False

    if stdin_bytes is not None:
        sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
        if not kernel32.CreatePipe(ctypes.byref(h_read), ctypes.byref(h_write), ctypes.byref(sa), 0):
            raise OSError(ctypes.get_last_error(), "CreatePipe failed")
        kernel32.SetHandleInformation(h_write, 1, 0)  # HANDLE_FLAG_INHERIT = 1
        si.dwFlags = 0x00000100  # STARTF_USESTDHANDLES
        si.hStdInput = h_read
        si.hStdOutput = kernel32.GetStdHandle(0xFFFFFFF5)  # STD_OUTPUT_HANDLE (-11)
        si.hStdError = kernel32.GetStdHandle(0xFFFFFFF4)  # STD_ERROR_HANDLE (-12)
        inherit = True

    pi = _PROCESS_INFORMATION()
    try:
        ok = kernel32.CreateProcessW(
            None,
            ctypes.create_unicode_buffer(cmd_line),
            None,
            None,
            inherit,
            0,
            None,
            None,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), f"CreateProcessW on WinSta0\\Default failed for: {cmd_line}")
        if stdin_bytes is not None:
            kernel32.CloseHandle(h_read)
            h_read = wintypes.HANDLE()
            written = wintypes.DWORD(0)
            kernel32.WriteFile(h_write, stdin_bytes, len(stdin_bytes), ctypes.byref(written), None)
            kernel32.CloseHandle(h_write)
            h_write = wintypes.HANDLE()
        pid = int(pi.dwProcessId)
        kernel32.CloseHandle(pi.hThread)
        kernel32.CloseHandle(pi.hProcess)
        return pid
    finally:
        if h_read.value:
            kernel32.CloseHandle(h_read)
        if h_write.value:
            kernel32.CloseHandle(h_write)


def _is_path_within(child: Path, root: Path, allow_equal: bool = False) -> bool:
    """Case-insensitive NTFS path containment check after resolution."""
    c_norm = os.path.normcase(str(child))
    r_norm = os.path.normcase(str(root))
    try:
        common = os.path.commonpath([r_norm, c_norm])
    except ValueError:
        return False
    if common != r_norm:
        return False
    return allow_equal or (c_norm != r_norm)


def _reject_unsafe_path_syntax(raw_path: str, label: str, allow_absolute: bool) -> None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError(f"{label} must be a non-empty path.")
    if "\x00" in raw_path:
        raise ValueError(f"{label} contains illegal NUL byte.")
    if raw_path.startswith("\\\\") or raw_path.startswith("//"):
        raise ValueError(f"{label} must not be a UNC/network path: {raw_path!r}")
    # Block NTFS Alternate Data Streams (e.g. 'file.txt:stream' or 'C:\dir\file.txt:ads')
    if allow_absolute and len(raw_path) >= 2 and raw_path[1] == ":" and raw_path[0].isalpha():
        if ":" in raw_path[2:]:
            raise ValueError(f"{label} contains illegal colon / alternate data stream: {raw_path!r}")
    else:
        if ":" in raw_path:
            raise ValueError(f"{label} contains illegal drive/colon syntax: {raw_path!r}")


class ChildSessionBackend(RpcComputerBackendMixin, ComputerBackend):
    def __init__(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
        width: int = 1280,
        height: int = 800,
        launch_mode: str = "auto",
        keep_session_alive: bool = False,
        shared_root: str = r"C:\ProgramData\AgyComputer",
        auto_provision_user: bool = False,
        delete_user_on_destroy: bool = False,
        bin_dir: Optional[str] = None,
        computer_id: str = "default",
        logoff_timeout_sec: float = 20.0,
        allowed_download_roots: Optional[Sequence[str | Path]] = None,
    ):
        self.computer_id = validate_computer_id(computer_id)
        self.width = width
        self.height = height
        self.launch_mode = launch_mode
        self.keep_session_alive = keep_session_alive
        self.auto_provision_user = auto_provision_user
        self.delete_user_on_destroy = delete_user_on_destroy
        self.logoff_timeout_sec = max(1.0, float(logoff_timeout_sec))
        self.allowed_download_roots = (
            [Path(r).resolve() for r in allowed_download_roots] if allowed_download_roots else None
        )
        self.bin_dir = Path(bin_dir) if bin_dir else Path(__file__).resolve().parents[2] / "bin"

        dpapi = load_dpapi_credential() if (password is None and launch_mode == "auto") else None
        if dpapi and (username is None or username.lower() == dpapi["username"].lower()):
            self.username = validate_username(dpapi["username"])
            self.password = dpapi["password"]
            self.shared_root = Path(dpapi.get("sharedRoot") or shared_root)
            self._dpapi_loaded = True
        else:
            self.username = validate_username(username or "AgyDesktopAgent")
            self.password = password or f"Agy!{secrets.token_hex(8)}#9"
            self.shared_root = Path(shared_root)
            self._dpapi_loaded = False

        # Per-computer isolated workspace and per-computer atomic session state file (no global active_session.json!)
        self.workspace_dir = self.shared_root / "workspace" / self.computer_id
        self.boot_file = self.shared_root / "session_boot.json"
        self.sessions_dir = self.shared_root / "sessions"
        self.active_session_file = self.sessions_dir / f"{self.computer_id}.json"

        self._rpc: Optional[JsonRpcTcpClient] = None
        self._ctrl_rpc: Optional[JsonRpcTcpClient] = None
        self._host_pid: Optional[int] = None
        self._session_id: Optional[int] = None
        self._agent_port: Optional[int] = None
        self._control_port: Optional[int] = None
        self._token: Optional[str] = None
        self._temp_files: list[Path] = []
        self._created_user: bool = False
        self._last_logoff_info: Optional[Dict[str, Any]] = None
        self._init_activity_tracking()

    def _cleanup_temp_files(self) -> None:
        for f in self._temp_files:
            try:
                if f.exists():
                    f.unlink()
            except OSError:
                pass
        self._temp_files.clear()

    def _make_rpc_clients(self, agent_port: int, control_port: int, token: str) -> None:
        self._rpc = JsonRpcTcpClient(
            agent_port,
            token,
            timeout=20.0,
            on_call_start=self._on_activity_start,
            on_call_end=self._on_activity_end,
        )
        self._ctrl_rpc = JsonRpcTcpClient(
            control_port,
            token,
            timeout=10.0,
            on_call_start=self._on_activity_start,
            on_call_end=self._on_activity_end,
        )

    def _ensure_legacy_user(self) -> bool:
        """Legacy ad-hoc user provisioning (only used when launch_mode='legacy' & auto_provision_user=True)."""
        ps_env = {**os.environ, "AGY_TARGET_USER": self.username, "AGY_TARGET_PASS": self.password}
        check = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-LocalUser -Name $env:AGY_TARGET_USER -ErrorAction SilentlyContinue) -ne $null",
            ],
            capture_output=True,
            text=True,
            env=ps_env,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        exists = check.stdout.strip().lower() == "true"
        if exists:
            subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "$ErrorActionPreference='Stop'; "
                    "$u = $env:AGY_TARGET_USER; "
                    "$s = ConvertTo-SecureString $env:AGY_TARGET_PASS -AsPlainText -Force; "
                    "Set-LocalUser -Name $u -Password $s; "
                    "try { Add-LocalGroupMember -Group 'Users' -Member $u -ErrorAction Stop } catch {}; "
                    "try { Add-LocalGroupMember -Group 'Remote Desktop Users' -Member $u -ErrorAction Stop } catch {}; exit 0",
                ],
                check=True,
                capture_output=True,
                text=True,
                env=ps_env,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return False

        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "$ErrorActionPreference='Stop'; "
                "$u = $env:AGY_TARGET_USER; "
                "$s = ConvertTo-SecureString $env:AGY_TARGET_PASS -AsPlainText -Force; "
                "New-LocalUser -Name $u -Password $s -PasswordNeverExpires -UserMayNotChangePassword | Out-Null; "
                "try { Add-LocalGroupMember -Group 'Users' -Member $u -ErrorAction Stop } catch {}; "
                "try { Add-LocalGroupMember -Group 'Remote Desktop Users' -Member $u -ErrorAction Stop } catch {}; exit 0",
            ],
            check=True,
            capture_output=True,
            text=True,
            env=ps_env,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self._created_user = True
        return True

    def _start_once(self) -> Dict[str, Any]:
        host_exe = self.bin_dir / "AgyChildSessionHost.exe"
        if not host_exe.exists():
            raise FileNotFoundError(f"Native binary missing: {host_exe}. Run native/build.ps1 first.")

        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        agent_port = find_free_port()
        control_port = find_free_port(exclude={agent_port})
        token = secrets.token_hex(16)

        run_id = secrets.token_hex(6)
        state_file = Path(tempfile.gettempdir()) / f"agy_child_state_{self.computer_id}_{run_id}.json"
        self._temp_files.extend([state_file, Path(str(state_file) + ".launcher.log")])

        cfg = {
            "computerId": self.computer_id,
            "user": self.username,
            "password": self.password,
            "width": self.width,
            "height": self.height,
            "agentPort": agent_port,
            "controlPort": control_port,
            "token": token,
            "stateFile": str(state_file),
            "binDir": str(self.bin_dir),
            "launchMode": self.launch_mode,
            "bootFile": str(self.boot_file),
            "workspaceDir": str(self.workspace_dir),
            "logoffOnExit": not self.keep_session_alive,
        }
        # Pass config + password strictly over anonymous stdin pipe — ZERO password on disk!
        stdin_payload = json.dumps(cfg).encode("utf-8")
        self._host_pid = _spawn_on_default_desktop(f'"{host_exe}" --stdin', stdin_bytes=stdin_payload)

        deadline = time.time() + 50.0
        state: Optional[Dict[str, Any]] = None
        try:
            while time.time() < deadline:
                if state_file.exists():
                    try:
                        txt = state_file.read_text(encoding="utf-8").strip()
                        if txt:
                            state = json.loads(txt)
                            break
                    except (OSError, json.JSONDecodeError):
                        pass
                time.sleep(0.15)
        finally:
            self._cleanup_temp_files()

        if not state or state.get("status") != "ready":
            if state and "sessionId" in state:
                self._session_id = int(state["sessionId"])
            err = state.get("error") if state else "Timed out waiting for AgyChildSessionHost ready state."
            self._stop_host_only(logoff=True)
            raise RuntimeError(f"ChildSession host failed: {err}")

        self._session_id = int(state["sessionId"])
        self._agent_port = int(state.get("agentPort", agent_port))
        self._control_port = int(state.get("controlPort", control_port))
        self._token = token
        self._make_rpc_clients(self._agent_port, self._control_port, self._token)

        ping_deadline = time.time() + 20.0
        rebind_at = time.time() + 6.0
        rebound = False
        ping_info: Optional[Dict[str, Any]] = None
        while time.time() < ping_deadline:
            try:
                ping_info = self._rpc.call("ping", timeout=2.0, track_activity=False)
                break
            except Exception:
                # Self-heal if find_free_port() TOCTOU caused agentPort to be occupied during cold logon
                if not rebound and self.launch_mode == "auto" and time.time() >= rebind_at and self._ctrl_rpc is not None:
                    try:
                        st = self._ctrl_rpc.call("status", timeout=1.5, track_activity=False)
                        if st.get("connected"):
                            new_port = find_free_port(exclude={self._control_port or 0, self._agent_port or 0})
                            self._ctrl_rpc.call(
                                "updateAgent",
                                {
                                    "agentPort": new_port,
                                    "token": self._token,
                                    "workspaceDir": str(self.workspace_dir),
                                },
                                timeout=2.0,
                                track_activity=False,
                            )
                            self._agent_port = new_port
                            self._make_rpc_clients(self._agent_port, self._control_port, self._token)
                            rebound = True
                    except Exception:
                        pass
                time.sleep(0.2)

        if ping_info is None:
            self._stop_host_only(logoff=True)
            raise TimeoutError(f"In-session agent did not answer ping. launchMode={self.launch_mode}, launcher={state.get('launcher')}")

        self.touch_activity()
        return {
            "backend": "child_session",
            "computerId": self.computer_id,
            "launchMode": self.launch_mode,
            "reconnected": bool(state.get("reconnected", False)),
            **ping_info,
        }

    def _stop_host_only(
        self,
        logoff: Optional[bool] = None,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Stop host + optionally log off session under a single shared wall-clock deadline.

        Design: Python is the SOLE submitter of WTSLogoffSession during controlled shutdown
        (Host receives stop(logoff=False) -> cleanly disconnects RDP & exits -> Python invokes
        logoff_session_bounded ONCE). This eliminates dual-owner races & duplicate WTSLogoffSession.
        """
        do_logoff = (not self.keep_session_alive) if logoff is None else logoff
        t_start = time.monotonic()
        eff_deadline = deadline if deadline is not None else (t_start + self.logoff_timeout_sec)

        def rem() -> float:
            return max(0.0, eff_deadline - time.monotonic())

        known_sid = self._session_id
        host_pid = self._host_pid
        rpc = self._rpc
        ctrl_rpc = self._ctrl_rpc
        self._rpc = None
        self._ctrl_rpc = None
        self._host_pid = None
        self._session_id = None

        if rpc is not None and rem() > 0.2:
            try:
                rpc.call("shutdown", timeout=min(1.5, rem()), track_activity=False)
            except Exception:
                pass
        if ctrl_rpc is not None and rem() > 0.2:
            try:
                # Always pass logoff=False to Host so Python owns the single WTSLogoffSession call cleanly.
                ctrl_rpc.call("stop", {"logoff": False}, timeout=min(2.5, rem()), track_activity=False)
            except Exception:
                pass
        if host_pid is not None:
            wait_ms = min(4000, int(rem() * 1000))
            exited = wait_process_exit(host_pid, timeout_ms=wait_ms) if wait_ms > 0 else False
            if not exited:
                terminate_process_pid(host_pid)
                if rem() > 0.2:
                    wait_process_exit(host_pid, timeout_ms=min(1000, int(rem() * 1000)))

        logoff_info: Dict[str, Any] = {
            "cleared": True,
            "timedOut": False,
            "probeStalled": False,
            "elapsedSec": 0.0,
            "remainingSessions": [],
        }
        if do_logoff:
            logged_sids: set[int] = set()
            if known_sid is not None and known_sid > 1 and rem() > 0.1:
                completed, api_ok = logoff_session_bounded(known_sid, timeout_sec=min(3.0, rem()))
                if completed and api_ok:
                    logged_sids.add(known_sid)
            if not logged_sids and rem() > 0.1:
                probe_ok, sessions = find_user_sessions_bounded(self.username, timeout_sec=min(2.0, rem()))
                if probe_ok:
                    for sess in sessions:
                        sid = int(sess["sessionId"])
                        if sid not in logged_sids and sess["state"] not in (7, 8, 9) and rem() > 0.1:
                            completed, api_ok = logoff_session_bounded(sid, timeout_sec=min(2.5, rem()))
                            if completed and api_ok:
                                logged_sids.add(sid)

            # Wait within the SAME total deadline (tolerating 360tray 10-15s delay without exceeding budget!)
            logoff_info = wait_user_sessions_logged_off(self.username, timeout_sec=rem())
            logoff_info["totalElapsedSec"] = round(time.monotonic() - t_start, 3)
            self._last_logoff_info = logoff_info
        return logoff_info

    def stop_warm_session(self, deadline: Optional[float] = None) -> Dict[str, Any]:
        """Log off a previously warm-detached session saved in this computer_id's state file."""
        eff_deadline = deadline if deadline is not None else (time.monotonic() + self.logoff_timeout_sec)
        rec: Optional[Dict[str, Any]] = None
        if self.active_session_file.exists():
            try:
                rec = json.loads(self.active_session_file.read_text(encoding="utf-8"))
            except Exception:
                rec = None
        if rec is not None:
            tok = rec.get("token", "")
            if self._rpc is None and rec.get("agentPort") and tok:
                self._rpc = JsonRpcTcpClient(int(rec["agentPort"]), tok, timeout=2.0)
            if self._ctrl_rpc is None and rec.get("controlPort") and tok:
                self._ctrl_rpc = JsonRpcTcpClient(int(rec["controlPort"]), tok, timeout=3.0)
            if self._host_pid is None and rec.get("hostPid"):
                self._host_pid = int(rec["hostPid"])
            if self._session_id is None and rec.get("sessionId"):
                self._session_id = int(rec["sessionId"])

        logoff_info = self._stop_host_only(logoff=True, deadline=eff_deadline)
        try:
            if self.active_session_file.exists():
                self.active_session_file.unlink()
        except OSError:
            pass
        self._cleanup_temp_files()
        return {
            "ok": True,
            "backend": "child_session",
            "computerId": self.computer_id,
            "loggedOff": True,
            "keptAlive": False,
            "sessionCleared": logoff_info["cleared"],
            "timedOut": logoff_info.get("timedOut", False),
            "probeStalled": logoff_info.get("probeStalled", False),
            "logoffElapsedSec": logoff_info.get("totalElapsedSec", logoff_info["elapsedSec"]),
        }

    def _try_attach_warm_session(self) -> Optional[Dict[str, Any]]:
        """Attach in ~20-50ms to an already-running background ChildSession host for this computer_id."""
        if self.launch_mode != "auto" or not self.active_session_file.exists():
            return None
        try:
            rec = json.loads(self.active_session_file.read_text(encoding="utf-8"))
            if rec.get("username", "").lower() != self.username.lower():
                return None
            if rec.get("computerId", "default") != self.computer_id:
                return None
            rpc = JsonRpcTcpClient(
                int(rec["agentPort"]),
                rec["token"],
                timeout=20.0,
                on_call_start=self._on_activity_start,
                on_call_end=self._on_activity_end,
            )
            ctrl = JsonRpcTcpClient(
                int(rec["controlPort"]),
                rec["token"],
                timeout=10.0,
                on_call_start=self._on_activity_start,
                on_call_end=self._on_activity_end,
            )
            st = ctrl.call("status", timeout=1.5, track_activity=False)
            if not st.get("connected"):
                return None
            ping = rpc.call("ping", timeout=1.5, track_activity=False)
            if ping.get("inputDesktop", "").lower() != "default":
                return None
            self._rpc = rpc
            self._ctrl_rpc = ctrl
            self._host_pid = int(rec["hostPid"])
            self._session_id = int(rec["sessionId"])
            self._agent_port = int(rec["agentPort"])
            self._control_port = int(rec["controlPort"])
            self._token = rec["token"]
            self.touch_activity()
            return {
                "backend": "child_session",
                "computerId": self.computer_id,
                "launchMode": "auto",
                "reconnected": True,
                **ping,
            }
        except Exception:
            try:
                if self.active_session_file.exists():
                    self.active_session_file.unlink()
            except OSError:
                pass
            return None

    def _save_active_session(self) -> None:
        if self.launch_mode != "auto" or self._host_pid is None or self._agent_port is None:
            return
        rec = {
            "computerId": self.computer_id,
            "username": self.username,
            "hostPid": self._host_pid,
            "sessionId": self._session_id,
            "agentPort": self._agent_port,
            "controlPort": self._control_port,
            "token": self._token,
            "workspaceDir": str(self.workspace_dir),
            "savedAtUnix": time.time(),
        }
        atomic_write_json(self.active_session_file, rec)

    def create(self) -> Dict[str, Any]:
        if self._rpc is not None:
            return {"backend": "child_session", "computerId": self.computer_id, **self._rpc.call("ping")}

        warm = self._try_attach_warm_session()
        if warm is not None:
            return warm

        newly_created = False
        if self.launch_mode == "auto":
            if not self._dpapi_loaded:
                raise RuntimeError(
                    f"DPAPI credential not found for '{self.username}'. "
                    "Run scripts\\setup_agent_env.ps1 once to provision the least-privilege zero-SYSTEM agent environment."
                )
        elif self.auto_provision_user:
            newly_created = self._ensure_legacy_user()

        # If a previous logoff for this user is still draining (e.g. 360tray delay), wait cleanly within budget.
        probe_ok, existing = find_user_sessions_bounded(self.username, timeout_sec=2.0)
        if probe_ok and existing and all(s["state"] in (4, 7, 8, 9) for s in existing):
            wait_res = wait_user_sessions_logged_off(self.username, timeout_sec=self.logoff_timeout_sec)
            if not wait_res["cleared"]:
                raise RuntimeError(
                    f"Previous Child Session for '{self.username}' is still draining OS logoff "
                    f"(remaining={wait_res['remainingSessions']}); refusing to launch concurrent Child Session."
                )

        info = self._start_once()

        # Poll briefly until inputDesktop == "Default" (usually 0-2.5s on warm profile; one reconnect if brand-new Win11 Welcome screen)
        wait_secs = 4.0 if newly_created else 10.0
        deadline = time.time() + wait_secs
        while info.get("inputDesktop", "").lower() != "default" and time.time() < deadline:
            time.sleep(0.4)
            info = {
                "backend": "child_session",
                "computerId": self.computer_id,
                "launchMode": self.launch_mode,
                "reconnected": info.get("reconnected", False),
                **self._rpc.call("ping", track_activity=False),
            }

        if info.get("inputDesktop", "").lower() != "default":
            self._stop_host_only(logoff=True)
            time.sleep(1.0)
            info = self._start_once()
            deadline2 = time.time() + 12.0
            while info.get("inputDesktop", "").lower() != "default" and time.time() < deadline2:
                time.sleep(0.4)
                info = {
                    "backend": "child_session",
                    "computerId": self.computer_id,
                    "launchMode": self.launch_mode,
                    "reconnected": info.get("reconnected", False),
                    **self._rpc.call("ping", track_activity=False),
                }

        if info.get("inputDesktop", "").lower() != "default":
            self.destroy(logoff=True)
            raise RuntimeError(f"Child Session input desktop did not reach 'Default' (got '{info.get('inputDesktop')}').")

        # On a fresh Windows 11 logon, Explorer may auto-pop the Start/Search menu over the desktop; light-dismiss cleanly once.
        if not info.get("reconnected"):
            time.sleep(1.5)
            ui_fg = self.inspectUI(max_depth=1, max_elements=5)
            if ui_fg.get("title") in ("搜索", "开始", "Search", "Start"):
                self.click(8, 8)
                time.sleep(0.3)

        self._save_active_session()
        self.touch_activity()
        return info

    def get_capabilities(self) -> Dict[str, Any]:
        return {
            "supportsGui": True,
            "headless": False,
            "isolated": True,
            "isolationMechanism": "windows_child_session",
            "requiresChildSession": True,
            "supportsExec": True,
            "supportsFileTransfer": True,
            "supportsPreview": True,
        }

    def is_alive(self) -> bool:
        """Non-intrusive health probe that does NOT reset idle activity timer."""
        if self._rpc is None or self._ctrl_rpc is None:
            return False
        try:
            st = self._ctrl_rpc.call("status", timeout=1.5, track_activity=False)
            return bool(st.get("connected"))
        except Exception:
            return False

    def setPreview(
        self,
        visible: bool,
        interactive: bool = False,
        width: int = 960,
        height: int = 600,
        sync_agent: bool = True,
    ) -> Dict[str, Any]:
        """Show/hide live 60fps preview window with control bar and toggle human Take Control (interactive=True)."""
        if self._ctrl_rpc is None:
            raise RuntimeError("ChildSessionBackend not created.")
        return self._ctrl_rpc.call(
            "preview",
            {
                "visible": visible,
                "interactive": interactive,
                "width": width,
                "height": height,
                "syncAgent": sync_agent,
            },
        )

    def getStatus(self) -> Dict[str, Any]:
        """Return live preview, Take Control, and agent pause state."""
        if self._ctrl_rpc is None:
            raise RuntimeError("ChildSessionBackend not created.")
        return self._ctrl_rpc.call("status")

    def setCursorOverlay(self, enabled: bool) -> Dict[str, Any]:
        """Toggle the in-session AGY virtual cursor ring overlay."""
        return self._require_rpc().call("setCursorOverlay", {"enabled": bool(enabled)})

    def uploadFile(self, host_path: str, dest_name: str = "") -> Dict[str, Any]:
        """Copy a file from host into the ACL-scoped per-computer shared workspace."""
        _reject_unsafe_path_syntax(host_path, "host_path", allow_absolute=True)
        src = Path(host_path).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Host file not found: {src}")
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        workspace_root = self.workspace_dir.resolve()
        if dest_name:
            _reject_unsafe_path_syntax(dest_name, "dest_name", allow_absolute=False)
            rel = Path(dest_name)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"Path traversal blocked in dest_name: {dest_name!r}")
            dst = (workspace_root / rel).resolve()
        else:
            dst = (workspace_root / src.name).resolve()
        if not _is_path_within(dst, workspace_root):
            raise ValueError(f"Path traversal blocked: upload destination {dst} escapes workspace {workspace_root}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        self.touch_activity()
        return {"ok": True, "hostPath": str(src), "agentPath": str(dst), "bytes": dst.stat().st_size}

    def downloadFile(self, agent_path: str, host_dest: str) -> Dict[str, Any]:
        """Copy a file strictly from this computer's isolated workspace to host_dest (blocks path traversal)."""
        _reject_unsafe_path_syntax(agent_path, "agent_path", allow_absolute=True)
        _reject_unsafe_path_syntax(host_dest, "host_dest", allow_absolute=True)

        workspace_root = self.workspace_dir.resolve()
        raw_agent = Path(agent_path)
        candidate = raw_agent if raw_agent.is_absolute() else (workspace_root / raw_agent)
        resolved_src = candidate.resolve()

        # Fail-Fast BEFORE stat/is_file so callers cannot probe existence of files outside workspace!
        if not _is_path_within(resolved_src, workspace_root):
            raise ValueError(
                f"Path traversal blocked: agent_path {agent_path!r} resolves to {resolved_src}, "
                f"outside workspace {workspace_root}"
            )
        if not resolved_src.is_file():
            raise FileNotFoundError(f"Agent file not found in workspace: {resolved_src}")

        dst = Path(host_dest).resolve()
        if self.allowed_download_roots is not None:
            if not any(_is_path_within(dst, root) for root in self.allowed_download_roots):
                raise ValueError(f"Download destination {dst} is outside allowed host roots.")

        # Always protect OS system directory and DPAPI/session-control metadata directories
        protected_dirs = [
            Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve(),
            (Path(os.environ.get("LOCALAPPDATA", "")) / "AgyComputer").resolve(),
            self.sessions_dir.resolve(),
        ]
        for pdir in protected_dirs:
            if _is_path_within(dst, pdir, allow_equal=True):
                raise ValueError(f"Refusing to overwrite protected host path: {dst}")

        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(resolved_src, dst)
        self.touch_activity()
        return {"ok": True, "agentPath": str(resolved_src), "hostPath": str(dst), "bytes": dst.stat().st_size}

    def destroy(self, logoff: Optional[bool] = None) -> Dict[str, Any]:
        do_logoff = (not self.keep_session_alive) if logoff is None else logoff
        if not do_logoff:
            # Keep background ChildSession host continuously connected on WinSta0\Default for ~50ms warm attach
            if self._ctrl_rpc is not None:
                try:
                    self._ctrl_rpc.call("preview", {"visible": False, "interactive": False}, timeout=2.0, track_activity=False)
                except Exception:
                    pass
            self._save_active_session()
            self._cleanup_temp_files()
            self._rpc = None
            self._ctrl_rpc = None
            self._host_pid = None
            self._session_id = None
            return {
                "ok": True,
                "backend": "child_session",
                "computerId": self.computer_id,
                "loggedOff": False,
                "keptAlive": True,
            }

        deadline = time.monotonic() + self.logoff_timeout_sec
        if self._host_pid is None and self._ctrl_rpc is None and self.active_session_file.exists():
            res = self.stop_warm_session(deadline=deadline)
        else:
            logoff_info = self._stop_host_only(logoff=True, deadline=deadline)
            try:
                if self.active_session_file.exists():
                    self.active_session_file.unlink()
            except OSError:
                pass
            self._cleanup_temp_files()
            res = {
                "ok": True,
                "backend": "child_session",
                "computerId": self.computer_id,
                "loggedOff": True,
                "keptAlive": False,
                "sessionCleared": logoff_info["cleared"],
                "timedOut": logoff_info.get("timedOut", False),
                "probeStalled": logoff_info.get("probeStalled", False),
                "logoffElapsedSec": logoff_info.get("totalElapsedSec", logoff_info["elapsedSec"]),
            }

        if self.delete_user_on_destroy and res.get("sessionCleared", True):
            ps_env = {**os.environ, "AGY_TARGET_USER": self.username}
            try:
                subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        "Remove-LocalUser -Name $env:AGY_TARGET_USER -ErrorAction SilentlyContinue; exit 0",
                    ],
                    capture_output=True,
                    timeout=10.0,
                    env=ps_env,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except subprocess.TimeoutExpired:
                pass
            self._created_user = False

        return res
