"""ChildSessionBackend (v2 — AV/EDR-hardened zero-SYSTEM runtime + DPAPI + stdin + warm reconnect + workspace)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import secrets
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

from .backend import ComputerBackend
from .rpc_client import JsonRpcTcpClient, RpcComputerBackendMixin, find_free_port
from .win32_utils import (
    assert_control_dir_sealed_from_user,
    atomic_write_json,
    find_user_sessions_bounded,
    get_handle_creation_time,
    get_process_creation_time,
    is_process_alive,
    logoff_session_bounded,
    resolve_bin_dir,
    resolve_verified_workspace_root,
    safe_download_file_from_workspace,
    safe_upload_file_to_workspace,
    terminate_process_pid,
    validate_computer_id,
    validate_username,
    wait_process_exit,
    wait_user_sessions_logged_off,
)

_SPAWN_LOCK = threading.Lock()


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


def _spawn_on_default_desktop(cmd_line: str, stdin_bytes: Optional[bytes] = None) -> Tuple[int, Optional[int]]:
    """Spawn AgyChildSessionHost.exe explicitly on Host WinSta0\\Default, returning (pid, ftCreationTime)."""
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
    with _SPAWN_LOCK:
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
            # Capture creation time directly from the original process handle BEFORE closing it (zero PID-reuse window).
            return pid, get_handle_creation_time(int(pi.hProcess))
        finally:
            if pi.hThread:
                kernel32.CloseHandle(pi.hThread)
            if pi.hProcess:
                kernel32.CloseHandle(pi.hProcess)
            if h_read.value:
                kernel32.CloseHandle(h_read)
            if h_write.value:
                kernel32.CloseHandle(h_write)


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
        self.bin_dir = resolve_bin_dir(bin_dir)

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
        self._host_creation_time: Optional[int] = None
        self._session_id: Optional[int] = None
        self._agent_port: Optional[int] = None
        self._control_port: Optional[int] = None
        self._token: Optional[str] = None
        self._control_token: Optional[str] = None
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

    def _make_rpc_clients(
        self,
        agent_port: int,
        control_port: int,
        agent_token: str,
        control_token: Optional[str] = None,
    ) -> None:
        if self._rpc is not None:
            try:
                self._rpc.close()
            except Exception:
                pass
            self._rpc = None
        if self._ctrl_rpc is not None:
            try:
                self._ctrl_rpc.close()
            except Exception:
                pass
            self._ctrl_rpc = None

        self._rpc = (
            JsonRpcTcpClient(
                agent_port,
                agent_token,
                timeout=20.0,
                pool_size=2,
                on_call_start=self._on_activity_start,
                on_call_end=self._on_activity_end,
            )
            if agent_port > 0
            else None
        )
        self._ctrl_rpc = JsonRpcTcpClient(
            control_port,
            control_token or agent_token,
            timeout=10.0,
            pool_size=1,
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

        if self.launch_mode == "auto":
            assert_control_dir_sealed_from_user(self.sessions_dir, self.username)
        resolve_verified_workspace_root(
            self.workspace_dir,
            trusted_parent=self.shared_root / "workspace",
            create=True,
        )
        agent_port = 0 if self.launch_mode == "auto" else find_free_port()
        control_port = 0
        agent_token = secrets.token_hex(16)
        control_token = secrets.token_hex(16)

        run_id = secrets.token_hex(6)
        state_file = Path(tempfile.gettempdir()) / f"agy_child_state_{self.computer_id}_{run_id}.json"
        self._temp_files.extend([state_file, Path(str(state_file) + ".launcher.log")])

        rdp_slim_env = os.environ.get("AGY_CHILD_RDP_SLIM", "1").strip().lower()
        rdp_slim = rdp_slim_env not in ("0", "false", "no", "off")
        try:
            color_depth = int(os.environ.get("AGY_CHILD_COLOR_DEPTH", "32").strip())
        except ValueError:
            color_depth = 32
        if color_depth not in (16, 24, 32):
            color_depth = 32

        cfg = {
            "computerId": self.computer_id,
            "user": self.username,
            "password": self.password,
            "width": self.width,
            "height": self.height,
            "agentPort": agent_port,
            "controlPort": control_port,
            "token": agent_token,
            "controlToken": control_token,
            "stateFile": str(state_file),
            "binDir": str(self.bin_dir),
            "launchMode": self.launch_mode,
            "bootFile": str(self.boot_file),
            "workspaceDir": str(self.workspace_dir),
            "logoffOnExit": not self.keep_session_alive,
            "rdpSlim": rdp_slim,
            "colorDepth": color_depth,
        }
        # Pass config + password strictly over anonymous stdin pipe — ZERO password on disk!
        stdin_payload = json.dumps(cfg).encode("utf-8")
        self._host_pid, self._host_creation_time = _spawn_on_default_desktop(
            f'"{host_exe}" --stdin',
            stdin_bytes=stdin_payload,
        )
        if self._host_creation_time is None:
            self._host_creation_time = get_process_creation_time(self._host_pid)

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
        self._token = agent_token
        self._control_token = control_token
        self._make_rpc_clients(self._agent_port, self._control_port, self._token, self._control_token)

        initial_agent_port = self._agent_port
        ping_deadline = time.time() + 20.0
        rebind_at = time.time() + 6.0
        rebound = False
        ping_info: Optional[Dict[str, Any]] = None
        while time.time() < ping_deadline:
            if self._agent_port == 0 or self._rpc is None:
                if self._ctrl_rpc is not None:
                    try:
                        st = self._ctrl_rpc.call("status", timeout=1.5, track_activity=False)
                        reported_port = int(st.get("agentPort") or 0)
                        if st.get("agentReady") and reported_port > 0:
                            self._agent_port = reported_port
                            self._make_rpc_clients(
                                self._agent_port,
                                self._control_port,
                                self._token,
                                self._control_token,
                            )
                    except Exception:
                        pass
            if self._rpc is not None:
                try:
                    ping_info = self._rpc.call("ping", timeout=2.0, track_activity=False)
                    break
                except Exception:
                    # Self-heal if find_free_port() TOCTOU caused nonzero agentPort to be occupied during cold logon
                    if (
                        initial_agent_port > 0
                        and not rebound
                        and self.launch_mode == "auto"
                        and time.time() >= rebind_at
                        and self._ctrl_rpc is not None
                    ):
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
                                self._make_rpc_clients(
                                    self._agent_port,
                                    self._control_port,
                                    self._token,
                                    self._control_token,
                                )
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
        *,
        abort_if_takeover: bool = False,
    ) -> Dict[str, Any]:
        """Stop host + optionally log off session under a single shared wall-clock deadline.

        Design: Python is the SOLE submitter of WTSLogoffSession during controlled shutdown
        (Host receives stop(logoff=False) -> cleanly disconnects RDP & exits -> Python invokes
        logoff_session_bounded ONCE). This eliminates dual-owner races & duplicate WTSLogoffSession.
        When abort_if_takeover=True, Host checks Take Control / preview-pause atomically under
        TransitionLock BEFORE accepting stop, aborting cleanly if human took control mid-reclaim.
        """
        do_logoff = (not self.keep_session_alive) if logoff is None else logoff
        t_start = time.monotonic()
        eff_deadline = deadline if deadline is not None else (t_start + self.logoff_timeout_sec)

        def rem() -> float:
            return max(0.0, eff_deadline - time.monotonic())

        ctrl_stop_sent = False
        if abort_if_takeover and self._ctrl_rpc is not None and rem() > 0.2:
            try:
                stop_res = self._ctrl_rpc.call(
                    "stop",
                    {"logoff": False, "ifNotTakeover": True},
                    timeout=min(2.5, rem()),
                    track_activity=False,
                )
                if isinstance(stop_res, dict) and stop_res.get("aborted"):
                    return {
                        "aborted": True,
                        "reason": stop_res.get("reason") or "human_take_control",
                        "cleared": False,
                        "timedOut": False,
                        "probeStalled": False,
                        "elapsedSec": round(time.monotonic() - t_start, 3),
                        "remainingSessions": [],
                    }
                ctrl_stop_sent = True
            except Exception:
                pass

        known_sid = self._session_id
        host_pid = self._host_pid
        host_creation_time = self._host_creation_time
        rpc = self._rpc
        ctrl_rpc = self._ctrl_rpc
        self._rpc = None
        self._ctrl_rpc = None
        self._host_pid = None
        self._host_creation_time = None
        self._session_id = None

        try:
            if rpc is not None and rem() > 0.2:
                try:
                    rpc.call("shutdown", timeout=min(1.5, rem()), track_activity=False)
                except Exception:
                    pass
            if not ctrl_stop_sent and ctrl_rpc is not None and rem() > 0.2:
                try:
                    # Always pass logoff=False to Host so Python owns the single WTSLogoffSession call cleanly.
                    ctrl_rpc.call("stop", {"logoff": False}, timeout=min(2.5, rem()), track_activity=False)
                except Exception:
                    pass
        finally:
            if rpc is not None:
                try:
                    rpc.close()
                except Exception:
                    pass
            if ctrl_rpc is not None:
                try:
                    ctrl_rpc.close()
                except Exception:
                    pass
        if host_pid is not None and host_creation_time is not None:
            wait_ms = min(4000, int(rem() * 1000))
            exited = (
                wait_process_exit(host_pid, timeout_ms=wait_ms, expected_creation_time=host_creation_time)
                if wait_ms > 0
                else False
            )
            if not exited:
                terminate_process_pid(host_pid, expected_creation_time=host_creation_time)
                if rem() > 0.2:
                    wait_process_exit(
                        host_pid,
                        timeout_ms=min(1000, int(rem() * 1000)),
                        expected_creation_time=host_creation_time,
                    )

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

    def stop_warm_session(
        self,
        deadline: Optional[float] = None,
        *,
        abort_if_takeover: bool = False,
    ) -> Dict[str, Any]:
        """Log off a previously warm-detached session saved in this computer_id's state file."""
        eff_deadline = deadline if deadline is not None else (time.monotonic() + self.logoff_timeout_sec)
        if self.launch_mode == "auto":
            assert_control_dir_sealed_from_user(self.sessions_dir, self.username)
        rec: Optional[Dict[str, Any]] = None
        if self.active_session_file.exists():
            try:
                rec = json.loads(self.active_session_file.read_text(encoding="utf-8"))
            except Exception:
                rec = None
        if rec is not None:
            tok = rec.get("token", "")
            ctrl_tok = rec.get("controlToken") or ""
            if not ctrl_tok or ctrl_tok == tok:
                # Legacy single-token record: do not reuse as trusted controlToken or PID kill target.
                ctrl_tok = ""
            if self._rpc is None and rec.get("agentPort") and tok:
                self._rpc = JsonRpcTcpClient(int(rec["agentPort"]), tok, timeout=2.0)
            if self._ctrl_rpc is None and rec.get("controlPort") and ctrl_tok:
                self._ctrl_rpc = JsonRpcTcpClient(int(rec["controlPort"]), ctrl_tok, timeout=3.0)
            # Only restore hostPid when hostCreationTime is also present to prevent PID-reuse termination.
            if self._host_pid is None and rec.get("hostPid") and rec.get("hostCreationTime") is not None:
                self._host_pid = int(rec["hostPid"])
                self._host_creation_time = int(rec["hostCreationTime"])
            if self._session_id is None and rec.get("sessionId"):
                self._session_id = int(rec["sessionId"])

        logoff_info = self._stop_host_only(
            logoff=True,
            deadline=eff_deadline,
            abort_if_takeover=abort_if_takeover,
        )
        if logoff_info.get("aborted"):
            # Release transient RPC clients opened only for warm stop attempt without deleting warm record.
            if self._rpc is not None:
                try:
                    self._rpc.close()
                except Exception:
                    pass
                self._rpc = None
            if self._ctrl_rpc is not None:
                try:
                    self._ctrl_rpc.close()
                except Exception:
                    pass
                self._ctrl_rpc = None
            self._host_pid = None
            self._host_creation_time = None
            self._session_id = None
            return {
                "ok": False,
                "aborted": True,
                "reason": logoff_info.get("reason"),
                "backend": "child_session",
                "computerId": self.computer_id,
                "loggedOff": False,
                "keptAlive": True,
                "sessionCleared": False,
            }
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
        # Validate control-plane ACL before trusting persisted session state (let PermissionError propagate!).
        assert_control_dir_sealed_from_user(self.sessions_dir, self.username)
        rpc: Optional[JsonRpcTcpClient] = None
        ctrl: Optional[JsonRpcTcpClient] = None
        try:
            rec = json.loads(self.active_session_file.read_text(encoding="utf-8"))
            if rec.get("username", "").lower() != self.username.lower():
                return None
            if rec.get("computerId", "default") != self.computer_id:
                return None
            tok = rec.get("token") or ""
            ctrl_tok = rec.get("controlToken") or ""
            # Invalidate legacy v0.3.0 single-token warm records (missing or equal controlToken).
            if not tok or not ctrl_tok or ctrl_tok == tok:
                try:
                    if self.active_session_file.exists():
                        self.active_session_file.unlink()
                except OSError:
                    pass
                return None
            rpc = JsonRpcTcpClient(
                int(rec["agentPort"]),
                tok,
                timeout=20.0,
                pool_size=2,
                on_call_start=self._on_activity_start,
                on_call_end=self._on_activity_end,
            )
            ctrl = JsonRpcTcpClient(
                int(rec["controlPort"]),
                ctrl_tok,
                timeout=10.0,
                pool_size=1,
                on_call_start=self._on_activity_start,
                on_call_end=self._on_activity_end,
            )
            st = ctrl.call("status", timeout=1.5, track_activity=False)
            if not st.get("connected"):
                rpc.close()
                ctrl.close()
                return None
            ping = rpc.call("ping", timeout=1.5, track_activity=False)
            if ping.get("inputDesktop", "").lower() != "default":
                rpc.close()
                ctrl.close()
                return None
            self._rpc = rpc
            self._ctrl_rpc = ctrl
            if rec.get("hostCreationTime") is not None:
                self._host_pid = int(rec["hostPid"])
                self._host_creation_time = int(rec["hostCreationTime"])
            else:
                self._host_pid = None
                self._host_creation_time = None
            self._session_id = int(rec["sessionId"])
            self._agent_port = int(rec["agentPort"])
            self._control_port = int(rec["controlPort"])
            self._token = tok
            self._control_token = ctrl_tok
            self.touch_activity()
            return {
                "backend": "child_session",
                "computerId": self.computer_id,
                "launchMode": "auto",
                "reconnected": True,
                **ping,
            }
        except Exception:
            if rpc is not None:
                try:
                    rpc.close()
                except Exception:
                    pass
            if ctrl is not None:
                try:
                    ctrl.close()
                except Exception:
                    pass
            try:
                if self.active_session_file.exists():
                    self.active_session_file.unlink()
            except OSError:
                pass
            return None

    def _save_active_session(self) -> None:
        if self.launch_mode != "auto" or self._host_pid is None or self._agent_port is None:
            return
        if not self._control_token or self._control_token == self._token:
            raise RuntimeError("Refusing to persist Child Session record without split controlToken.")
        assert_control_dir_sealed_from_user(self.sessions_dir, self.username)
        rec = {
            "computerId": self.computer_id,
            "username": self.username,
            "hostPid": self._host_pid,
            "hostCreationTime": self._host_creation_time,
            "sessionId": self._session_id,
            "agentPort": self._agent_port,
            "controlPort": self._control_port,
            "token": self._token,
            "controlToken": self._control_token,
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
        if probe_ok and existing and all(s["state"] in (7, 8, 9) for s in existing):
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
        if visible and interactive and not sync_agent:
            raise ValueError("Interactive Take Control requires sync_agent=True to quiesce agent input.")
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
        return self._ctrl_rpc.call("status", track_activity=False)

    def get_reclaim_guard(self, probe_timeout_sec: float = 1.5) -> Dict[str, Any]:
        """Non-intrusively probe whether human Take Control, preview-pause, or active input/exec protects this session."""
        default_guard: Dict[str, Any] = {
            "protected": False,
            "reason": None,
            "connected": False,
            "interactive": False,
            "previewVisible": False,
            "agentPaused": False,
            "activeExecCount": 0,
            "activeInputs": 0,
            "lastInputIdleSec": None,
        }
        try:
            if self._ctrl_rpc is None:
                if not self.active_session_file.exists():
                    return default_guard
                ping_warm: Optional[Dict[str, Any]] = None
                try:
                    rec = json.loads(self.active_session_file.read_text(encoding="utf-8"))
                    ctrl_port = int(rec.get("controlPort") or 0)
                    tok = rec.get("token") or ""
                    ctrl_tok = rec.get("controlToken") or ""
                    if ctrl_port <= 0 or not ctrl_tok or ctrl_tok == tok:
                        return default_guard
                    tmp_ctrl = JsonRpcTcpClient(ctrl_port, ctrl_tok, timeout=probe_timeout_sec, pool_size=0)
                    try:
                        st = tmp_ctrl.call("status", timeout=probe_timeout_sec, track_activity=False)
                    finally:
                        tmp_ctrl.close()
                    agent_port = int(rec.get("agentPort") or 0)
                    if st.get("connected") and agent_port > 0 and tok:
                        tmp_rpc = JsonRpcTcpClient(agent_port, tok, timeout=probe_timeout_sec, pool_size=0)
                        try:
                            ping_warm = tmp_rpc.call("ping", timeout=probe_timeout_sec, track_activity=False)
                        except Exception:
                            ping_warm = None
                        finally:
                            tmp_rpc.close()
                except Exception:
                    return default_guard

                effective_paused = bool(st.get("agentPaused", False)) or bool(
                    ping_warm and (ping_warm.get("paused") or ping_warm.get("manualPaused"))
                )
                takeover_active = bool(st.get("interactive", False)) or bool(
                    ping_warm and ping_warm.get("takeoverActive")
                )
                guard = {
                    **default_guard,
                    "connected": bool(st.get("connected", False)),
                    "interactive": takeover_active,
                    "previewVisible": bool(st.get("previewVisible", False)),
                    "agentPaused": effective_paused,
                }
                if ping_warm is not None:
                    guard["activeExecCount"] = int(ping_warm.get("activeExecCount") or 0)
                    guard["activeInputs"] = int(ping_warm.get("activeInputs") or 0)
                    raw_idle_ms = ping_warm.get("lastInputIdleMs")
                    if raw_idle_ms is not None and int(raw_idle_ms) >= 0:
                        guard["lastInputIdleSec"] = int(raw_idle_ms) / 1000.0
                if takeover_active or st.get("transitionInProgress"):
                    guard["protected"] = True
                    guard["reason"] = "human_take_control"
                elif guard["previewVisible"] and effective_paused:
                    guard["protected"] = True
                    guard["reason"] = "preview_paused"
                elif guard["activeInputs"] > 0:
                    guard["protected"] = True
                    guard["reason"] = "active_input"
                elif guard["activeExecCount"] > 0:
                    guard["protected"] = True
                    guard["reason"] = "active_background_exec"
                return guard

            try:
                st = self._ctrl_rpc.call("status", timeout=probe_timeout_sec, track_activity=False)
            except Exception:
                if self._host_pid and is_process_alive(self._host_pid):
                    return {**default_guard, "protected": True, "reason": "guard_probe_inconclusive"}
                return default_guard

            guard = {
                **default_guard,
                "connected": bool(st.get("connected", False)),
                "interactive": bool(st.get("interactive", False)),
                "previewVisible": bool(st.get("previewVisible", False)),
                "agentPaused": bool(st.get("agentPaused", False)),
            }
            if guard["interactive"] or st.get("transitionInProgress"):
                guard["protected"] = True
                guard["reason"] = "human_take_control"
                return guard

            if self._rpc is not None and guard["connected"]:
                try:
                    ping = self._rpc.call("ping", timeout=probe_timeout_sec, track_activity=False)
                    active_exec = int(ping.get("activeExecCount") or 0)
                    active_inputs = int(ping.get("activeInputs") or 0)
                    raw_idle_ms = ping.get("lastInputIdleMs")
                    last_input_idle_sec = (
                        int(raw_idle_ms) / 1000.0
                        if raw_idle_ms is not None and int(raw_idle_ms) >= 0
                        else None
                    )
                    guard["activeExecCount"] = active_exec
                    guard["activeInputs"] = active_inputs
                    guard["lastInputIdleSec"] = last_input_idle_sec
                    if ping.get("takeoverActive"):
                        guard["interactive"] = True
                        guard["protected"] = True
                        guard["reason"] = "human_take_control"
                        return guard
                    if ping.get("paused") or ping.get("manualPaused"):
                        guard["agentPaused"] = True
                    if guard["previewVisible"] and guard["agentPaused"]:
                        guard["protected"] = True
                        guard["reason"] = "preview_paused"
                        return guard
                    if active_inputs > 0:
                        guard["protected"] = True
                        guard["reason"] = "active_input"
                    elif active_exec > 0:
                        guard["protected"] = True
                        guard["reason"] = "active_background_exec"
                except Exception:
                    if guard["previewVisible"] and guard["agentPaused"]:
                        guard["protected"] = True
                        guard["reason"] = "preview_paused"
            elif guard["previewVisible"] and guard["agentPaused"]:
                guard["protected"] = True
                guard["reason"] = "preview_paused"
            return guard
        except Exception:
            return default_guard

    def setCursorOverlay(self, enabled: bool) -> Dict[str, Any]:
        """Toggle the in-session AGY virtual cursor ring overlay."""
        return self._require_rpc().call("setCursorOverlay", {"enabled": bool(enabled)})

    def uploadFile(self, host_path: str, dest_name: str = "") -> Dict[str, Any]:
        """Copy a file from host into the ACL-scoped per-computer shared workspace."""
        res = safe_upload_file_to_workspace(
            self.workspace_dir,
            host_path,
            dest_name,
            trusted_parent=self.shared_root / "workspace",
        )
        self.touch_activity()
        return res

    def downloadFile(self, agent_path: str, host_dest: str) -> Dict[str, Any]:
        """Copy a file strictly from this computer's isolated workspace to host_dest (blocks path traversal)."""
        protected_dirs = [
            Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve(),
            (Path(os.environ.get("LOCALAPPDATA", "")) / "AgyComputer").resolve(),
            self.sessions_dir.resolve(),
            (self.shared_root / "sandbox").resolve(),
        ]
        res = safe_download_file_from_workspace(
            self.workspace_dir,
            agent_path,
            host_dest,
            protected_dirs=protected_dirs,
            allowed_download_roots=self.allowed_download_roots,
            trusted_parent=self.shared_root / "workspace",
        )
        self.touch_activity()
        return res

    def destroy(self, logoff: Optional[bool] = None, *, abort_if_takeover: bool = False) -> Dict[str, Any]:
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
            if self._rpc is not None:
                try:
                    self._rpc.close()
                except Exception:
                    pass
            if self._ctrl_rpc is not None:
                try:
                    self._ctrl_rpc.close()
                except Exception:
                    pass
            self._rpc = None
            self._ctrl_rpc = None
            self._host_pid = None
            self._host_creation_time = None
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
            res = self.stop_warm_session(deadline=deadline, abort_if_takeover=abort_if_takeover)
            if res.get("aborted"):
                return res
        else:
            logoff_info = self._stop_host_only(
                logoff=True,
                deadline=deadline,
                abort_if_takeover=abort_if_takeover,
            )
            if logoff_info.get("aborted"):
                return {
                    "ok": False,
                    "aborted": True,
                    "reason": logoff_info.get("reason"),
                    "backend": "child_session",
                    "computerId": self.computer_id,
                    "loggedOff": False,
                    "keptAlive": True,
                    "sessionCleared": False,
                }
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
