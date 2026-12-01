"""Zero-subprocess Win32 helpers (WTS sessions, GlobalMemoryStatusEx, atomic JSON I/O, validation)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import importlib.metadata
import json
import os
import re
import secrets
import shutil
import site
import sys
import sysconfig
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, TypeVar

_T = TypeVar("_T")
_leaked_timeout_lock = threading.Lock()
_leaked_timeout_threads = 0
_timeout_worker_slots = threading.BoundedSemaphore(16)
_wts_probe_slots = threading.BoundedSemaphore(1)
_wts_logoff_slots = threading.BoundedSemaphore(1)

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
_FILE_LIST_DIRECTORY = 0x00000001
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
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


def _expand_short_names_no_follow(path: Path) -> Path:
    """Expand Windows 8.3 short names (e.g. RUNNER~1) without resolving symlinks or junctions."""
    abs_p = Path(os.path.abspath(str(path)))
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetLongPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetLongPathNameW.restype = wintypes.DWORD

    # Walk up until we find an existing prefix so GetLongPathNameW can expand 8.3 components even if tail is missing.
    tail: List[str] = []
    cur = abs_p
    while True:
        if get_win32_file_attributes(cur) is not None:
            buf = ctypes.create_unicode_buffer(1024)
            n = int(kernel32.GetLongPathNameW(str(cur), buf, len(buf)))
            if n >= len(buf):
                buf = ctypes.create_unicode_buffer(n + 4)
                n = int(kernel32.GetLongPathNameW(str(cur), buf, len(buf)))
            expanded = Path(buf.value) if n > 0 else cur
            for part in reversed(tail):
                expanded = expanded / part
            return expanded
        parent = cur.parent
        if parent == cur:
            return abs_p
        tail.append(cur.name)
        cur = parent


def assert_no_reparse_segments(root: Path, target: Path, *, allow_missing_tail: bool = False) -> None:
    """Verify neither root nor any path segment between root and target is a symlink/junction."""
    r = _expand_short_names_no_follow(root)
    t = _expand_short_names_no_follow(target)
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


def resolve_verified_workspace_root(
    workspace_root: Path,
    *,
    trusted_parent: Optional[Path] = None,
    create: bool = False,
) -> Path:
    """Verify workspace_root (and segments from trusted_parent) contain NO reparse points BEFORE resolving."""
    raw_ws = _expand_short_names_no_follow(workspace_root)
    if trusted_parent is not None:
        raw_anchor = _expand_short_names_no_follow(trusted_parent)
        if is_reparse_point(raw_anchor):
            raise ValueError(f"Symlink/reparse point blocked at trusted anchor: {raw_anchor}")
        if create:
            raw_anchor.mkdir(parents=True, exist_ok=True)
            raw_anchor = _expand_short_names_no_follow(raw_anchor)
            raw_ws = _expand_short_names_no_follow(workspace_root)
        anchor_canon = raw_anchor.resolve()
        if not is_path_within(raw_ws, raw_anchor, allow_equal=True):
            raise ValueError(
                f"Workspace {raw_ws} is outside trusted parent anchor {raw_anchor}"
            )
        assert_no_reparse_segments(raw_anchor, raw_ws, allow_missing_tail=create)
        if create:
            rel_parts = raw_ws.relative_to(raw_anchor).parts
            cur = raw_anchor
            for part in rel_parts:
                cur = cur / part
                if is_reparse_point(cur):
                    raise ValueError(f"Symlink/reparse point blocked at workspace root: {cur}")
                cur.mkdir(exist_ok=True)
                if is_reparse_point(cur):
                    raise ValueError(f"Symlink/reparse point blocked at workspace root: {cur}")
    else:
        parent = raw_ws.parent
        if is_reparse_point(parent):
            raise ValueError(f"Symlink/reparse point blocked at workspace parent: {parent}")
        if is_reparse_point(raw_ws):
            raise ValueError(f"Symlink/reparse point blocked at workspace root: {raw_ws}")
        if create:
            raw_ws.mkdir(parents=True, exist_ok=True)
            if is_reparse_point(raw_ws):
                raise ValueError(f"Symlink/reparse point blocked at workspace root: {raw_ws}")
        anchor_canon = parent.resolve()

    # Open workspace_root itself without following reparse points and confirm canonical handle path.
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

    h_ws = kernel32.CreateFileW(
        str(raw_ws),
        _FILE_LIST_DIRECTORY,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if not h_ws or h_ws == _INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        if err in (2, 3):
            raise FileNotFoundError(f"Workspace directory not found: {raw_ws}")
        raise OSError(err, f"Unable to open workspace directory: {raw_ws}")
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not kernel32.GetFileInformationByHandle(h_ws, ctypes.byref(info)):
            raise OSError(ctypes.get_last_error(), "GetFileInformationByHandle failed on workspace")
        if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Symlink/reparse point blocked at workspace root: {raw_ws}")
        if not (info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY):
            raise ValueError(f"Workspace root is not a directory: {raw_ws}")
        ws_canon = get_final_path_by_handle(h_ws)
        if not is_path_within(ws_canon, anchor_canon, allow_equal=True):
            raise ValueError(
                f"Workspace escape blocked: {raw_ws} resolves to {ws_canon}, outside anchor {anchor_canon}"
            )
        return ws_canon
    finally:
        kernel32.CloseHandle(h_ws)


def _open_pinned_directory_handle(ws_canon: Path, dir_path: Path) -> Tuple[int, Path]:
    """Open dir_path WITHOUT FILE_SHARE_DELETE so NTFS blocks concurrent rename/deletion of dir_path or ancestors."""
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

    h_dir = kernel32.CreateFileW(
        str(dir_path),
        _FILE_LIST_DIRECTORY,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,  # Intentionally omit FILE_SHARE_DELETE to pin directory against rename!
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if not h_dir or h_dir == _INVALID_HANDLE_VALUE:
        raise OSError(ctypes.get_last_error(), f"Unable to pin upload destination directory: {dir_path}")
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not kernel32.GetFileInformationByHandle(h_dir, ctypes.byref(info)):
            raise OSError(ctypes.get_last_error(), "GetFileInformationByHandle failed on upload directory")
        if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Symlink/reparse point escape blocked at upload directory: {dir_path}")
        if not (info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY):
            raise ValueError(f"Upload parent path is not a directory: {dir_path}")
        final_dir = get_final_path_by_handle(h_dir)
        if not is_path_within(final_dir, ws_canon, allow_equal=True):
            raise ValueError(
                f"Upload directory escape blocked: {final_dir} is outside workspace {ws_canon}"
            )
        return int(h_dir), final_dir
    except Exception:
        kernel32.CloseHandle(h_dir)
        raise


def open_verified_regular_file_for_read(
    workspace_root: Path,
    candidate: Path,
    *,
    trusted_parent: Optional[Path] = None,
) -> Tuple[int, Path, int]:
    """TOCTOU-safe open of a regular, non-reparse, single-link file strictly inside workspace_root.

    Returns (os_fd, canonical_path, byte_size). Caller owns and must close os_fd.
    """
    import msvcrt

    ws_canon = resolve_verified_workspace_root(
        workspace_root,
        trusted_parent=trusted_parent,
        create=False,
    )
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


_NATIVE_HELPER_EXES = frozenset(
    {
        "agyhiddendesktopagent.exe",
        "agychildsessionhost.exe",
        "agysandboxrunner.exe",
        "agysessionagent.exe",
    }
)


def _has_native_exes(path: Path) -> bool:
    if not path.is_dir():
        return False
    return any((path / name).is_file() for name in (
        "AgyHiddenDesktopAgent.exe",
        "AgyChildSessionHost.exe",
        "AgySandboxRunner.exe",
        "AgySessionAgent.exe",
    ))


def _resolve_dist_bin_dir() -> Optional[Path]:
    """Locate native Agy*.exe helpers recorded in the installed distribution matching this module."""
    this_init = (Path(__file__).resolve().parent / "__init__.py")
    try:
        dist = importlib.metadata.distribution("agy-computer")
    except importlib.metadata.PackageNotFoundError:
        return None
    files = dist.files
    if not files:
        return None
    try:
        dist_init = Path(str(dist.locate_file("agy_computer/__init__.py"))).resolve()
    except Exception:
        dist_init = None
    if dist_init is None or os.path.normcase(str(dist_init)) != os.path.normcase(str(this_init)):
        return None
    for f in files:
        parts = tuple(p.lower() for p in f.parts)
        if parts and parts[-1] in _NATIVE_HELPER_EXES:
            try:
                candidate_dir = Path(str(dist.locate_file(f))).resolve().parent
            except Exception:
                continue
            if _has_native_exes(candidate_dir):
                return candidate_dir
    return None


def resolve_bin_dir(bin_dir: Optional[str | Path] = None) -> Path:
    """Resolve the native binary directory using explicit arg, env var, package/dist records, schemes, or repo root."""
    if bin_dir:
        return Path(bin_dir)
    env_bin = os.environ.get("AGY_COMPUTER_BIN_DIR", "").strip()
    if env_bin:
        return Path(env_bin)
    pkg_bin = Path(__file__).resolve().parent / "bin"
    if _has_native_exes(pkg_bin):
        return pkg_bin
    dist_bin = _resolve_dist_bin_dir()
    if dist_bin is not None:
        return dist_bin

    # Check scheme data directories (sysconfig data, sys.prefix, and --user base) when installed outside checkout.
    repo_bin = Path(__file__).resolve().parents[2] / "bin"
    in_site_packages = any(
        p.lower() in ("site-packages", "dist-packages")
        for p in Path(__file__).resolve().parts
    )
    if not in_site_packages and _has_native_exes(repo_bin):
        return repo_bin

    candidates: List[Path] = []
    try:
        data_path = sysconfig.get_path("data")
        if data_path:
            candidates.append(Path(data_path) / "share" / "agy_computer" / "bin")
    except Exception:
        pass
    candidates.append(Path(sys.prefix) / "share" / "agy_computer" / "bin")
    try:
        user_base = site.getuserbase()
        if user_base:
            candidates.append(Path(user_base) / "share" / "agy_computer" / "bin")
    except Exception:
        pass
    for cand in candidates:
        if _has_native_exes(cand):
            return cand
    return repo_bin


def _verify_existing_upload_target_safe(target: Path) -> None:
    """If upload target already exists, confirm it is a regular single-link non-reparse file."""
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

    h_dst = kernel32.CreateFileW(
        str(target),
        _GENERIC_READ,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if not h_dst or h_dst == _INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        if err in (2, 3):
            return
        if is_reparse_point(target):
            raise ValueError(f"Refusing to overwrite symlink/reparse point in workspace: {target}")
        return
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if kernel32.GetFileInformationByHandle(h_dst, ctypes.byref(info)):
            if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError(f"Refusing to overwrite symlink/reparse point in workspace: {target}")
            if info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
                raise ValueError(f"Refusing to overwrite directory in workspace: {target}")
            if info.nNumberOfLinks > 1:
                raise ValueError(
                    f"Refusing to overwrite hard-linked file in workspace (links={info.nNumberOfLinks}): {target}"
                )
    finally:
        kernel32.CloseHandle(h_dst)


def safe_upload_file_to_workspace(
    workspace_root: Path,
    host_path: str,
    dest_name: str = "",
    *,
    trusted_parent: Optional[Path] = None,
) -> Dict[str, Any]:
    """TOCTOU-safe upload of a host file into an isolated workspace directory."""
    reject_unsafe_path_syntax(host_path, "host_path", allow_absolute=True)
    src = Path(host_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Host file not found: {src}")

    ws_root = resolve_verified_workspace_root(
        workspace_root,
        trusted_parent=trusted_parent,
        create=True,
    )
    if dest_name:
        reject_unsafe_path_syntax(dest_name, "dest_name", allow_absolute=False)
        rel = Path(dest_name)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"Path traversal blocked in dest_name: {dest_name!r}")
        raw_dst = ws_root / rel
    else:
        raw_dst = ws_root / src.name

    assert_no_reparse_segments(ws_root, raw_dst, allow_missing_tail=True)
    dst = raw_dst.resolve()
    if not is_path_within(dst, ws_root):
        raise ValueError(
            f"Path traversal blocked: upload destination {dst} escapes workspace {ws_root}"
        )
    if is_reparse_point(dst):
        raise ValueError(f"Refusing to overwrite symlink/reparse point in workspace: {dst}")

    # Create intermediate subdirectories one segment at a time while verifying no reparse points appear.
    rel_parent_parts = dst.parent.relative_to(ws_root).parts
    cur_dir = ws_root
    for part in rel_parent_parts:
        cur_dir = cur_dir / part
        if is_reparse_point(cur_dir):
            raise ValueError(f"Symlink/reparse point escape blocked: {cur_dir}")
        cur_dir.mkdir(exist_ok=True)
        if is_reparse_point(cur_dir):
            raise ValueError(f"Symlink/reparse point escape blocked: {cur_dir}")

    # Pin the verified destination directory handle (NO FILE_SHARE_DELETE) across temp creation and replace!
    h_dir, pinned_dir = _open_pinned_directory_handle(ws_root, dst.parent)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    final_dst = pinned_dir / dst.name
    tmp_dst = pinned_dir / f".agy_up_{os.getpid()}_{secrets.token_hex(4)}.tmp"
    written = 0
    try:
        fd_tmp = os.open(
            str(tmp_dst),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_BINARY,
            0o600,
        )
        with os.fdopen(fd_tmp, "wb") as dst_fh:
            with open(src, "rb") as src_fh:
                while True:
                    chunk = src_fh.read(65536)
                    if not chunk:
                        break
                    dst_fh.write(chunk)
                    written += len(chunk)
        _verify_existing_upload_target_safe(final_dst)
        os.replace(tmp_dst, final_dst)
    except Exception:
        try:
            if tmp_dst.exists():
                tmp_dst.unlink()
        except OSError:
            pass
        raise
    finally:
        kernel32.CloseHandle(h_dir)

    return {
        "ok": True,
        "hostPath": str(src),
        "agentPath": str(final_dst),
        "bytes": written,
    }


def safe_download_file_from_workspace(
    workspace_root: Path,
    agent_path: str,
    host_dest: str,
    *,
    protected_dirs: Sequence[Path],
    allowed_download_roots: Optional[Sequence[Path]] = None,
    trusted_parent: Optional[Path] = None,
) -> Dict[str, Any]:
    """TOCTOU-safe export of a regular file strictly from workspace_root to host_dest."""
    reject_unsafe_path_syntax(agent_path, "agent_path", allow_absolute=True)
    reject_unsafe_path_syntax(host_dest, "host_dest", allow_absolute=True)

    ws_root = resolve_verified_workspace_root(
        workspace_root,
        trusted_parent=trusted_parent,
        create=False,
    )
    raw_agent = Path(agent_path)
    candidate = raw_agent if raw_agent.is_absolute() else (ws_root / raw_agent)

    resolved_pre = candidate.resolve()
    if not is_path_within(resolved_pre, ws_root):
        raise ValueError(
            f"Path traversal blocked: agent_path {agent_path!r} resolves to {resolved_pre}, "
            f"outside workspace {ws_root}"
        )

    dst = Path(host_dest).resolve()
    if allowed_download_roots is not None:
        if not any(is_path_within(dst, Path(root).resolve()) for root in allowed_download_roots):
            raise ValueError(f"Download destination {dst} is outside allowed host roots.")

    for pdir in protected_dirs:
        if is_path_within(dst, Path(pdir).resolve(), allow_equal=True):
            raise ValueError(f"Refusing to overwrite protected host path: {dst}")

    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, final_src, expected_size = open_verified_regular_file_for_read(
        ws_root,
        candidate,
        trusted_parent=trusted_parent,
    )
    tmp_host = dst.parent / f".agy_dl_{os.getpid()}_{secrets.token_hex(4)}.tmp"
    written = 0
    fd_wrapped = False
    try:
        with os.fdopen(fd, "rb") as src_fh:
            fd_wrapped = True
            with open(tmp_host, "wb") as dst_fh:
                while True:
                    chunk = src_fh.read(65536)
                    if not chunk:
                        break
                    dst_fh.write(chunk)
                    written += len(chunk)
        os.replace(tmp_host, dst)
    except Exception:
        if not fd_wrapped:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if tmp_host.exists():
                tmp_host.unlink()
        except OSError:
            pass
        raise

    return {
        "ok": True,
        "agentPath": str(final_src),
        "hostPath": str(dst),
        "bytes": written if written else expected_size,
    }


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


def get_leaked_timeout_thread_count() -> int:
    """Return the cumulative count of timeout workers that outlived their caller's deadline."""
    with _leaked_timeout_lock:
        return _leaked_timeout_threads


def run_with_timeout(
    fn: Callable[[], _T],
    timeout_sec: float,
    *,
    worker_slots: threading.BoundedSemaphore = _timeout_worker_slots,
) -> Tuple[bool, Any]:
    """Run a potentially blocking Win32 call on a daemon thread with a hard wall-clock timeout.

    Returns (completed, result_or_exception). Never blocks caller past timeout_sec even if the
    underlying Win32 ALPC/RPC call stalls inside TermService/WUDFHost.
    An occupied worker slot lasts until the underlying call exits. Waiting for a slot
    uses the same deadline as waiting for the call.
    """
    global _leaked_timeout_threads
    done = threading.Event()
    box: Dict[str, Any] = {"ok": False, "val": None, "err": None}
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    if not worker_slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
        return False, None
    if deadline <= time.monotonic():
        worker_slots.release()
        return False, None

    def _worker() -> None:
        try:
            box["val"] = fn()
            box["ok"] = True
        except Exception as exc:
            box["err"] = exc
        finally:
            worker_slots.release()
            done.set()

    t = threading.Thread(target=_worker, daemon=True)
    try:
        t.start()
    except BaseException:
        worker_slots.release()
        raise
    if not done.wait(timeout=max(0.0, deadline - time.monotonic())):
        with _leaked_timeout_lock:
            _leaked_timeout_threads += 1
            leaked_count = _leaked_timeout_threads
        print(
            f"[agy_computer] Warning: run_with_timeout({timeout_sec:.2f}s) timed out; "
            f"worker still running (observed timeouts={leaked_count}).",
            file=sys.stderr,
        )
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
            worker_slots=_wts_probe_slots,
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
        completed, ok = run_with_timeout(
            lambda: logoff_session(sid, wait=False), timeout_sec=timeout_sec,
            worker_slots=_wts_logoff_slots,
        )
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


def _get_handle_creation_time(kernel32: Any, hproc: int) -> Optional[int]:
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    creation = _FILETIME()
    exit_t = _FILETIME()
    kernel_t = _FILETIME()
    user_t = _FILETIME()
    if not kernel32.GetProcessTimes(
        hproc,
        ctypes.byref(creation),
        ctypes.byref(exit_t),
        ctypes.byref(kernel_t),
        ctypes.byref(user_t),
    ):
        return None
    return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)


def get_handle_creation_time(hproc: int) -> Optional[int]:
    """Return 64-bit Win32 ftCreationTime directly from an open process handle (zero PID-reuse window)."""
    if not hproc:
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    return _get_handle_creation_time(kernel32, hproc)


def get_process_creation_time(pid: int) -> Optional[int]:
    """Return 64-bit Win32 ftCreationTime for pid, or None if unavailable."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    hproc = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not hproc:
        return None
    try:
        return _get_handle_creation_time(kernel32, hproc)
    finally:
        kernel32.CloseHandle(hproc)


def terminate_process_pid(pid: int, *, expected_creation_time: Optional[int] = None) -> bool:
    """Force-terminate a Win32 process via OpenProcess + TerminateProcess (<1ms, zero subprocesses)."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    access = 0x0001 | (0x1000 if expected_creation_time is not None else 0)  # PROCESS_TERMINATE [| PROCESS_QUERY_LIMITED_INFORMATION]
    hproc = kernel32.OpenProcess(access, False, int(pid))
    if not hproc:
        return True
    try:
        if expected_creation_time is not None:
            actual = _get_handle_creation_time(kernel32, hproc)
            if actual != expected_creation_time:
                return True
        return bool(kernel32.TerminateProcess(hproc, 1))
    finally:
        kernel32.CloseHandle(hproc)


def wait_process_exit(pid: int, timeout_ms: int = 6000, *, expected_creation_time: Optional[int] = None) -> bool:
    """Wait up to timeout_ms for a Win32 process PID to terminate."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    access = 0x00100000 | (0x1000 if expected_creation_time is not None else 0)  # SYNCHRONIZE [| PROCESS_QUERY_LIMITED_INFORMATION]
    hproc = kernel32.OpenProcess(access, False, int(pid))
    if not hproc:
        return True
    try:
        if expected_creation_time is not None:
            actual = _get_handle_creation_time(kernel32, hproc)
            if actual != expected_creation_time:
                return True
        return kernel32.WaitForSingleObject(hproc, int(timeout_ms)) == 0
    finally:
        kernel32.CloseHandle(hproc)


class _ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("AceCount", wintypes.DWORD),
        ("AclBytesInUse", wintypes.DWORD),
        ("AclBytesFree", wintypes.DWORD),
    ]


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [
        ("AceType", ctypes.c_ubyte),
        ("AceFlags", ctypes.c_ubyte),
        ("AceSize", wintypes.WORD),
    ]


def assert_control_dir_sealed_from_user(control_dir: Path, username: str) -> None:
    """Verify control_dir DACL grants NO access to the agent user, Users, Authenticated Users, or Everyone.

    Prevents upgrading from v0.3.0 (where SharedRoot granted inheritable Modify to AgyDesktopAgent)
    without re-running scripts\\setup_agent_env.ps1 to seal sessions\\ before storing controlToken.
    """
    if not control_dir.exists():
        return
    if is_reparse_point(control_dir):
        raise PermissionError(f"Control directory must not be a symlink/reparse point: {control_dir}")

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.LookupAccountNameW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.LookupAccountNameW.restype = wintypes.BOOL
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi32.EqualSid.restype = wintypes.BOOL
    advapi32.IsWellKnownSid.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    advapi32.IsWellKnownSid.restype = wintypes.BOOL

    # Look up agent user SID if the local account exists (skip exact user SID if account is absent).
    user_sid_buf = None
    if username:
        cb_sid = wintypes.DWORD(0)
        cch_dom = wintypes.DWORD(0)
        sid_use = wintypes.DWORD(0)
        advapi32.LookupAccountNameW(None, username, None, ctypes.byref(cb_sid), None, ctypes.byref(cch_dom), ctypes.byref(sid_use))
        if cb_sid.value > 0:
            sid_buf = ctypes.create_string_buffer(cb_sid.value)
            dom_buf = ctypes.create_unicode_buffer(max(1, cch_dom.value))
            if advapi32.LookupAccountNameW(
                None,
                username,
                sid_buf,
                ctypes.byref(cb_sid),
                dom_buf,
                ctypes.byref(cch_dom),
                ctypes.byref(sid_use),
            ):
                user_sid_buf = sid_buf

    p_dacl = ctypes.c_void_p()
    p_sd = ctypes.c_void_p()
    status = int(
        advapi32.GetNamedSecurityInfoW(
            str(control_dir),
            1,  # SE_FILE_OBJECT
            4,  # DACL_SECURITY_INFORMATION
            None,
            None,
            ctypes.byref(p_dacl),
            None,
            ctypes.byref(p_sd),
        )
    )
    if status != 0:
        raise OSError(status, f"GetNamedSecurityInfoW failed for control directory: {control_dir}")

    try:
        if not p_dacl.value:
            raise PermissionError(
                f"Control directory {control_dir} has a NULL DACL (world-accessible). "
                "Re-run scripts\\setup_agent_env.ps1 to seal control-plane directories."
            )
        acl_info = _ACL_SIZE_INFORMATION()
        if not advapi32.GetAclInformation(
            p_dacl,
            ctypes.byref(acl_info),
            ctypes.sizeof(_ACL_SIZE_INFORMATION),
            2,  # AclSizeInformation
        ):
            raise OSError(ctypes.get_last_error(), f"GetAclInformation failed for {control_dir}")

        for idx in range(int(acl_info.AceCount)):
            p_ace = ctypes.c_void_p()
            if not advapi32.GetAce(p_dacl, idx, ctypes.byref(p_ace)) or not p_ace.value:
                continue
            hdr = _ACE_HEADER.from_address(p_ace.value)
            # ACCESS_ALLOWED_ACE_TYPE == 0; SidStart sits immediately after ACE_HEADER (4 bytes) + ACCESS_MASK (4 bytes).
            if hdr.AceType != 0:
                continue
            p_sid = ctypes.c_void_p(p_ace.value + 8)
            exposed = False
            if user_sid_buf is not None and advapi32.EqualSid(p_sid, ctypes.cast(user_sid_buf, ctypes.c_void_p)):
                exposed = True
            elif (
                advapi32.IsWellKnownSid(p_sid, 27)  # WinBuiltinUsersSid (S-1-5-32-545)
                or advapi32.IsWellKnownSid(p_sid, 17)  # WinAuthenticatedUserSid (S-1-5-11)
                or advapi32.IsWellKnownSid(p_sid, 1)  # WinWorldSid / Everyone (S-1-1-0)
            ):
                exposed = True
            if exposed:
                raise PermissionError(
                    f"Control directory {control_dir} grants access to agent user '{username}' or broad user group "
                    "(legacy v0.3.0 inheritable ACL detected). Re-run scripts\\setup_agent_env.ps1 to seal "
                    "control-plane directories before running v0.4.0."
                )
    finally:
        if p_sd.value:
            kernel32.LocalFree(p_sd)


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
