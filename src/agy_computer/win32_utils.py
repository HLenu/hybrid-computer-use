"""Zero-subprocess Win32 helpers (WTS sessions, GlobalMemoryStatusEx, atomic JSON I/O, validation)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import msvcrt
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

_T = TypeVar("_T")

COMPUTER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,20}$")
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ = 0x00000001
_OPEN_EXISTING = 3
_OPEN_ALWAYS = 4
_FILE_ATTRIBUTE_NORMAL = 0x80
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_VOLUME_NAME_DOS = 0x0

_WTS_STATE_NAMES = {
    0: "Active",
    1: "Connected",
    2: "ConnectQuery",
    3: "Shadow",
    4: "Disconnected",
    5: "Idle",
    6: "Listen",
    7: "Reset",
    8: "Down",
    9: "Init",
}


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _WTS_SESSION_INFOW(ctypes.Structure):
    _fields_ = [
        ("SessionId", wintypes.DWORD),
        ("pWinStationName", wintypes.LPWSTR),
        ("State", ctypes.c_int),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", _FILETIME),
        ("ftLastAccessTime", _FILETIME),
        ("ftLastWriteTime", _FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    ]


def validate_computer_id(computer_id: str) -> str:
    if not isinstance(computer_id, str) or not COMPUTER_ID_RE.match(computer_id):
        raise ValueError(
            f"Invalid computer_id {computer_id!r}. Must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$."
        )
    if ".." in computer_id:
        raise ValueError(f"Invalid computer_id {computer_id!r}: '..' is not allowed.")
    return computer_id


def validate_sandbox_computer_id(computer_id: str) -> str:
    """Stricter computer_id check rejecting trailing dots and Windows reserved device names."""
    cid = validate_computer_id(computer_id)
    if cid.endswith("."):
        raise ValueError(f"Invalid computer_id {cid!r}: trailing '.' is not allowed on Windows.")
    stem = cid.split(".", 1)[0].upper()
    if stem in _WIN_RESERVED_NAMES:
        raise ValueError(f"Invalid computer_id {cid!r}: Windows reserved device name.")
    return cid


def is_path_within(child: Path, root: Path, allow_equal: bool = False) -> bool:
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


def reject_unsafe_path_syntax(raw_path: str, label: str, allow_absolute: bool) -> None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError(f"{label} must be a non-empty path.")
    if "\x00" in raw_path:
        raise ValueError(f"{label} contains illegal NUL byte.")
    if raw_path.startswith("\\\\") or raw_path.startswith("//"):
        raise ValueError(f"{label} must not be a UNC/network path: {raw_path!r}")
    if allow_absolute and len(raw_path) >= 2 and raw_path[1] == ":" and raw_path[0].isalpha():
        if ":" in raw_path[2:]:
            raise ValueError(f"{label} contains illegal colon / alternate data stream: {raw_path!r}")
    else:
        if ":" in raw_path:
            raise ValueError(f"{label} contains illegal drive/colon syntax: {raw_path!r}")


def _normalize_win32_final_path(path_str: str) -> Path:
    if path_str.startswith("\\\\?\\UNC\\"):
        path_str = "\\\\" + path_str[8:]
    elif path_str.startswith("\\\\?\\"):
        path_str = path_str[4:]
    return Path(path_str.rstrip("\\"))


def get_win32_file_attributes(path: Path) -> Optional[int]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    attrs = int(kernel32.GetFileAttributesW(str(path)))
    if attrs == _INVALID_FILE_ATTRIBUTES:
        return None
    return attrs


def is_reparse_point(path: Path) -> bool:
    attrs = get_win32_file_attributes(path)
    return attrs is not None and bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def assert_no_reparse_segments(root: Path, target: Path, *, allow_missing_tail: bool = False) -> None:
    """Verify neither root nor any path segment between root and target is a symlink/junction."""
    r = Path(os.path.abspath(str(root)))
    t = Path(os.path.abspath(str(target)))
    if is_reparse_point(r):
        raise ValueError(f"Symlink/reparse point blocked at root: {r}")
    if not is_path_within(t, r, allow_equal=True):
        raise ValueError(f"Path traversal blocked: {t} escapes boundary {r}")
    if os.path.normcase(str(t)) == os.path.normcase(str(r)):
        return
    rel_parts = t.relative_to(r).parts
    cur = r
    for part in rel_parts:
        cur = cur / part
        attrs = get_win32_file_attributes(cur)
        if attrs is None:
            if allow_missing_tail:
                continue
            return
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Symlink/reparse point escape blocked: {cur}")


def get_final_path_by_handle(handle: int) -> Path:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    buf = ctypes.create_unicode_buffer(1024)
    n = int(kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), _VOLUME_NAME_DOS))
    if n == 0:
        raise OSError(ctypes.get_last_error(), "GetFinalPathNameByHandleW failed")
    if n >= len(buf):
        buf = ctypes.create_unicode_buffer(n + 4)
        n = int(kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), _VOLUME_NAME_DOS))
        if n == 0:
            raise OSError(ctypes.get_last_error(), "GetFinalPathNameByHandleW retry failed")
    return _normalize_win32_final_path(buf.value)


def open_verified_regular_file_for_read(workspace_root: Path, candidate: Path) -> Tuple[int, Path, int]:
    """TOCTOU-safe open of a regular, non-reparse, single-link file strictly inside workspace_root.

    Returns (os_fd, canonical_path, byte_size). Caller owns and must close os_fd.
    """
    ws_canon = workspace_root.resolve()
    assert_no_reparse_segments(ws_canon, candidate, allow_missing_tail=False)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    h_file = kernel32.CreateFileW(
        str(candidate),
        _GENERIC_READ,
        _FILE_SHARE_READ,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if not h_file or h_file == _INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        if err in (2, 3):  # ERROR_FILE_NOT_FOUND / ERROR_PATH_NOT_FOUND
            raise FileNotFoundError(f"Sandbox file not found: {candidate}")
        raise OSError(err, f"Unable to open sandbox file: {candidate}")

    transferred = False
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not kernel32.GetFileInformationByHandle(h_file, ctypes.byref(info)):
            raise OSError(ctypes.get_last_error(), "GetFileInformationByHandle failed")
        if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Symlink/reparse point download blocked: {candidate}")
        if info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
            raise ValueError(f"Refusing to download directory: {candidate}")
        if info.nNumberOfLinks > 1:
            raise ValueError(f"Hard-linked file download blocked (links={info.nNumberOfLinks}): {candidate}")

        final_path = get_final_path_by_handle(h_file)
        if not is_path_within(final_path, ws_canon):
            raise ValueError(
                f"Path escape blocked: opened handle resolves to {final_path}, outside workspace {ws_canon}"
            )
        byte_size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
        fd = msvcrt.open_osfhandle(h_file, os.O_RDONLY | os.O_BINARY)
        transferred = True
        return fd, final_path, byte_size
    finally:
        if not transferred:
            kernel32.CloseHandle(h_file)


def acquire_exclusive_lock_file(lock_path: Path) -> int:
    """Create/open an exclusive cross-process Win32 lock file (dwShareMode=0). Kernel releases on crash."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    h = kernel32.CreateFileW(
        str(lock_path),
        _GENERIC_READ | _GENERIC_WRITE,
        0,  # Exclusive — gc sees ERROR_SHARING_VIOLATION while owner is alive
        None,
        _OPEN_ALWAYS,
        _FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if not h or h == _INVALID_HANDLE_VALUE:
        raise OSError(ctypes.get_last_error(), f"Failed to acquire exclusive lock file: {lock_path}")
    return int(h)


def release_exclusive_lock_file(handle: Optional[int], lock_path: Optional[Path] = None, *, unlink: bool = True) -> None:
    if handle:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(handle)
    if unlink and lock_path is not None:
        try:
            if lock_path.exists():
                lock_path.unlink()
        except OSError:
            pass


def validate_username(username: str) -> str:
    if not isinstance(username, str) or not USERNAME_RE.match(username):
        raise ValueError(
            f"Invalid Windows username {username!r}. Must match ^[A-Za-z0-9._-]{{1,20}}$."
        )
    return username


def atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    """Write JSON to a unique same-directory temp file, fsync, then atomically replace target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    payload = json.dumps(data, ensure_ascii=False)
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def get_memory_status() -> Dict[str, float]:
    """Query host physical & commit memory via Win32 GlobalMemoryStatusEx (<0.1ms, zero subprocesses)."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
    kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
    stat = _MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        raise OSError(ctypes.get_last_error(), "GlobalMemoryStatusEx failed")
    mb = 1024.0 * 1024.0
    total_phys = stat.ullTotalPhys / mb
    avail_phys = stat.ullAvailPhys / mb
    return {
        "totalPhysMb": round(total_phys, 1),
        "availPhysMb": round(avail_phys, 1),
        "usedPhysMb": round(total_phys - avail_phys, 1),
        "memoryLoadPct": float(stat.dwMemoryLoad),
        "totalPageFileMb": round(stat.ullTotalPageFile / mb, 1),
        "availPageFileMb": round(stat.ullAvailPageFile / mb, 1),
    }


def run_with_timeout(fn: Callable[[], _T], timeout_sec: float) -> Tuple[bool, Any]:
    """Run a potentially blocking Win32 call on a daemon thread with a hard wall-clock timeout.

    Returns (completed, result_or_exception). Never blocks caller past timeout_sec even if the
    underlying Win32 ALPC/RPC call stalls inside TermService/WUDFHost.
    """
    done = threading.Event()
    box: Dict[str, Any] = {"ok": False, "val": None, "err": None}

    def _worker() -> None:
        try:
            box["val"] = fn()
            box["ok"] = True
        except Exception as exc:
            box["err"] = exc
        finally:
            done.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    if not done.wait(timeout=max(0.0, float(timeout_sec))):
        return False, None
    if box["err"] is not None:
        raise box["err"]
    return True, box["val"]


def find_user_sessions_checked(username: str, active_only: bool = False) -> Tuple[bool, List[Dict[str, Any]]]:
    """Enumerate WTS sessions (>1) matching username exactly. Returns (api_ok, matches)."""
    wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
    wts.WTSEnumerateSessionsW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_WTS_SESSION_INFOW)),
        ctypes.POINTER(wintypes.DWORD),
    ]
    wts.WTSEnumerateSessionsW.restype = wintypes.BOOL
    wts.WTSQuerySessionInformationW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    wts.WTSQuerySessionInformationW.restype = wintypes.BOOL
    wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
    wts.WTSFreeMemory.restype = None

    p_info = ctypes.POINTER(_WTS_SESSION_INFOW)()
    count = wintypes.DWORD(0)
    if not wts.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(p_info), ctypes.byref(count)):
        return False, []

    matches: List[Dict[str, Any]] = []
    target_lower = username.lower()
    try:
        for i in range(int(count.value)):
            entry = p_info[i]
            sid = int(entry.SessionId)
            state = int(entry.State)
            if sid <= 1 or sid >= 65000:
                continue
            if active_only and state != 0:
                continue
            buf = ctypes.c_void_p()
            nbytes = wintypes.DWORD(0)
            if wts.WTSQuerySessionInformationW(None, sid, 5, ctypes.byref(buf), ctypes.byref(nbytes)):  # 5 = WTSUserName
                try:
                    user = ctypes.wstring_at(buf.value) if buf.value else ""
                finally:
                    wts.WTSFreeMemory(buf)
                if user.lower() == target_lower:
                    matches.append(
                        {
                            "sessionId": sid,
                            "username": user,
                            "state": state,
                            "stateName": _WTS_STATE_NAMES.get(state, str(state)),
                            "winStation": entry.pWinStationName or "",
                        }
                    )
    finally:
        wts.WTSFreeMemory(p_info)
    return True, matches


def find_user_sessions(username: str, active_only: bool = False) -> List[Dict[str, Any]]:
    """Enumerate WTS sessions (>1) matching username exactly (case-insensitive) via wtsapi32.dll."""
    _, matches = find_user_sessions_checked(username, active_only=active_only)
    return matches


def find_user_sessions_bounded(
    username: str,
    timeout_sec: float = 2.0,
    active_only: bool = False,
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Bounded WTS session enumeration. Returns (ok_in_time, sessions); (False, []) on timeout/API error."""
    if timeout_sec <= 0.0:
        return False, []
    try:
        completed, res = run_with_timeout(
            lambda: find_user_sessions_checked(username, active_only=active_only),
            timeout_sec=timeout_sec,
        )
    except Exception:
        return False, []
    if not completed:
        return False, []
    api_ok, matches = res
    return bool(api_ok), matches


def logoff_session(session_id: int, wait: bool = False) -> bool:
    """Log off a WTS Child Session (>1) directly via WTSLogoffSession."""
    sid = int(session_id)
    if sid <= 1 or sid >= 65000:
        raise ValueError(f"Refusing to log off protected or invalid sessionId={sid}")
    wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
    wts.WTSLogoffSession.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL]
    wts.WTSLogoffSession.restype = wintypes.BOOL
    return bool(wts.WTSLogoffSession(None, sid, bool(wait)))


def logoff_session_bounded(session_id: int, timeout_sec: float = 3.0) -> Tuple[bool, bool]:
    """Bounded async WTSLogoffSession(bWait=False). Returns (completed_in_time, api_ok)."""
    sid = int(session_id)
    if sid <= 1 or sid >= 65000:
        raise ValueError(f"Refusing to log off protected or invalid sessionId={sid}")
    if timeout_sec <= 0.0:
        return False, False
    try:
        completed, ok = run_with_timeout(lambda: logoff_session(sid, wait=False), timeout_sec=timeout_sec)
        return completed, bool(ok) if completed else False
    except Exception:
        return True, False


def wait_user_sessions_logged_off(
    username: str,
    timeout_sec: float = 20.0,
    poll_sec: float = 0.25,
) -> Dict[str, Any]:
    """Wait for all WTS sessions of username to disappear under a strict wall-clock deadline."""
    t0 = time.monotonic()
    deadline = t0 + max(0.0, float(timeout_sec))
    last_sessions: List[Dict[str, Any]] = []
    probe_stalled = False
    while True:
        remaining_budget = deadline - time.monotonic()
        if remaining_budget <= 0.0:
            return {
                "cleared": False,
                "timedOut": True,
                "probeStalled": probe_stalled,
                "elapsedSec": round(time.monotonic() - t0, 3),
                "remainingSessions": last_sessions,
            }
        probe_ok, remaining = find_user_sessions_bounded(username, timeout_sec=min(2.0, remaining_budget))
        if probe_ok:
            probe_stalled = False
            last_sessions = remaining
            if not remaining:
                return {
                    "cleared": True,
                    "timedOut": False,
                    "probeStalled": False,
                    "elapsedSec": round(time.monotonic() - t0, 3),
                    "remainingSessions": [],
                }
        else:
            probe_stalled = True

        sleep_for = min(poll_sec, max(0.0, deadline - time.monotonic()))
        if sleep_for <= 0.0:
            return {
                "cleared": False,
                "timedOut": True,
                "probeStalled": probe_stalled,
                "elapsedSec": round(time.monotonic() - t0, 3),
                "remainingSessions": last_sessions,
            }
        time.sleep(sleep_for)


def terminate_process_pid(pid: int) -> bool:
    """Force-terminate a Win32 process via OpenProcess + TerminateProcess (<1ms, zero subprocesses)."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    hproc = kernel32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
    if not hproc:
        return True
    try:
        return bool(kernel32.TerminateProcess(hproc, 1))
    finally:
        kernel32.CloseHandle(hproc)


def wait_process_exit(pid: int, timeout_ms: int = 6000) -> bool:
    """Wait up to timeout_ms for a Win32 process PID to terminate."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    hproc = kernel32.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
    if not hproc:
        return True
    try:
        return kernel32.WaitForSingleObject(hproc, int(timeout_ms)) == 0
    finally:
        kernel32.CloseHandle(hproc)


def is_process_alive(pid: int) -> bool:
    """Return True if a Windows process with PID is still running."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    hproc = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not hproc:
        return False
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(hproc, ctypes.byref(code)):
            return False
        return int(code.value) == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(hproc)
