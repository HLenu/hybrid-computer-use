"""Zero-subprocess Win32 helpers (WTS sessions, GlobalMemoryStatusEx, atomic JSON I/O, validation)."""

from __future__ import annotations

from contextlib import ExitStack
import ctypes
from ctypes import wintypes
from functools import lru_cache
import importlib.metadata
import json
import msvcrt
import ntpath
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

COMPUTER_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
USERNAME_RE = re.compile(r"[A-Za-z0-9._-]{1,20}")
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
    | {f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "¹²³"}
)
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_LIST_DIRECTORY = 0x00000001
_FILE_READ_ATTRIBUTES = 0x00000080
_DELETE = 0x00010000
_READ_CONTROL = 0x00020000
_SYNCHRONIZE = 0x00100000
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
    if not isinstance(computer_id, str) or not COMPUTER_ID_RE.fullmatch(computer_id):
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
    separator = '\\'
    drive, tail = ntpath.splitdrive(raw_path.replace("/", separator))
    if drive or tail.startswith(separator):
        if not (allow_absolute and re.fullmatch(r"[A-Za-z]:", drive) and tail.startswith(separator)):
            raise ValueError(f"{label} must be relative or a fully qualified local drive path: {raw_path!r}")
    for part in tail.split(separator):
        if part in ("", "."):
            continue
        stem = part.split(".", 1)[0].rstrip(" ").upper()
        if (part.endswith((".", " ")) or stem in _WIN_RESERVED_NAMES
                or any(c in '<>:"|?*' or ord(c) < 32 for c in part)):
            raise ValueError(f"{label} contains an unsafe Windows path component: {part!r}")


def _normalize_win32_final_path(path_str: str) -> Path:
    prefix = '\\\\?\\'
    if path_str.startswith(prefix):
        path_str = path_str[len(prefix):]
    if not re.match(r"[A-Za-z]:", path_str):
        raise ValueError(f"Expected a local DOS drive path, got {path_str!r}")
    return Path(path_str)


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", wintypes.LPWSTR),
    ]


class _OBJECT_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.ULONG),
        ("RootDirectory", wintypes.HANDLE),
        ("ObjectName", ctypes.POINTER(_UNICODE_STRING)),
        ("Attributes", wintypes.ULONG),
        ("SecurityDescriptor", wintypes.LPVOID),
        ("SecurityQualityOfService", wintypes.LPVOID),
    ]


class _IO_STATUS_BLOCK(ctypes.Structure):
    _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]


class _FILE_RENAME_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("ReplaceIfExists", ctypes.c_ubyte),
        ("RootDirectory", wintypes.HANDLE),
        ("FileNameLength", wintypes.ULONG),
        ("FileName", wintypes.WCHAR * 1),
    ]


@lru_cache(maxsize=1)
def _file_apis():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtCreateFile.argtypes = [
        ctypes.POINTER(wintypes.HANDLE), wintypes.ULONG, ctypes.POINTER(_OBJECT_ATTRIBUTES),
        ctypes.POINTER(_IO_STATUS_BLOCK), wintypes.LPVOID, wintypes.ULONG, wintypes.ULONG,
        wintypes.ULONG, wintypes.ULONG, wintypes.LPVOID, wintypes.ULONG,
    ]
    ntdll.NtCreateFile.restype = wintypes.LONG
    ntdll.NtSetInformationFile.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_IO_STATUS_BLOCK), wintypes.LPVOID,
        wintypes.ULONG, ctypes.c_int,
    ]
    ntdll.NtSetInformationFile.restype = wintypes.LONG
    ntdll.RtlNtStatusToDosError.argtypes = [wintypes.LONG]
    ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG
    return kernel32, ntdll


def _open_relative(parent: int, name: str, access: int, share: int, *, create: bool = False,
                   directory: bool = False) -> int:
    # A single component relative to a directory handle never reparses an ancestor.
    if not name or name in (".", "..") or any(c in name for c in "\\/\x00:"):
        raise ValueError(f"Invalid Windows path component: {name!r}")
    ntdll = _file_apis()[1]
    name_buf = ctypes.create_unicode_buffer(name)
    name_len = len(name.encode("utf-16-le"))
    unicode_name = _UNICODE_STRING(name_len, name_len + 2, ctypes.cast(name_buf, wintypes.LPWSTR))
    attrs = _OBJECT_ATTRIBUTES(
        ctypes.sizeof(_OBJECT_ATTRIBUTES), parent, ctypes.pointer(unicode_name),
        0x40,  # OBJ_CASE_INSENSITIVE
    )
    handle = wintypes.HANDLE()
    options = 0x00200020  # FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT
    if directory and create:
        options |= 0x1  # FILE_DIRECTORY_FILE
    status = ntdll.NtCreateFile(
        ctypes.byref(handle), access | _SYNCHRONIZE, ctypes.byref(attrs),
        ctypes.byref(_IO_STATUS_BLOCK()), None, 0, share,
        2 if create else 1,  # FILE_CREATE / FILE_OPEN
        options, None, 0,
    )
    if status < 0:
        error = ntdll.RtlNtStatusToDosError(status)
        if error in (2, 3):
            raise FileNotFoundError(f"Path component does not exist: {name}")
        raise ctypes.WinError(error)
    return handle.value


def _file_info(handle: int) -> _BY_HANDLE_FILE_INFORMATION:
    kernel32 = _file_apis()[0]
    info = _BY_HANDLE_FILE_INFORMATION()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    return info


def _same_filesystem_subtree(child: Path, root: Path) -> bool:
    # Both names come from filesystem handles. Keep actual component case on
    # volumes with per-directory case sensitivity.
    return child.parts[:len(root.parts)] == root.parts


def _walk_directory(path: Path, pins: ExitStack, *, create: bool = False,
                    before_create: Optional[Callable[[Path], None]] = None) -> Tuple[int, Path]:
    """Walk and pin a local DOS path from the volume root, opening one component at a time."""
    reject_unsafe_path_syntax(str(path), "directory", allow_absolute=True)
    path = Path(os.path.abspath(path))
    kernel32 = _file_apis()[0]
    share = _FILE_SHARE_READ | _FILE_SHARE_WRITE
    access = _FILE_LIST_DIRECTORY | _FILE_READ_ATTRIBUTES | _READ_CONTROL
    handle = kernel32.CreateFileW(
        path.anchor, access, share, None, _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT, None,
    )
    if not handle or handle == _INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    pins.callback(kernel32.CloseHandle, handle)
    parts = path.parts[1:]
    for index, part in enumerate(parts):
        try:
            child = _open_relative(handle, part, access, share)
        except FileNotFoundError:
            if not create:
                raise
            if before_create is not None:
                before_create(get_final_path_by_handle(handle).joinpath(*parts[index:]))
            child = _open_relative(handle, part, access, share,
                                   create=True, directory=True)
        pins.callback(kernel32.CloseHandle, child)
        attrs = _file_info(child).dwFileAttributes
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Symlink/reparse point blocked at directory: {part}")
        if not attrs & _FILE_ATTRIBUTE_DIRECTORY:
            raise ValueError(f"Path component is not a directory: {part}")
        handle = child
    return handle, get_final_path_by_handle(handle)


def _pin_workspace(workspace_root: Path, trusted_parent: Optional[Path], pins: ExitStack,
                   *, create: bool = False) -> Tuple[int, Path]:
    anchor = trusted_parent if trusted_parent is not None else workspace_root.parent
    _, anchor_canon = _walk_directory(anchor, pins, create=create)

    def verify_boundary(candidate: Path) -> None:
        if not _same_filesystem_subtree(candidate, anchor_canon):
            raise ValueError(f"Workspace {candidate} is outside trusted parent anchor {anchor_canon}")

    handle, workspace = _walk_directory(workspace_root, pins, create=create, before_create=verify_boundary)
    verify_boundary(workspace)
    return handle, workspace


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
    if n >= len(buf):
        buf = ctypes.create_unicode_buffer(n + 1)
        n = int(kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), _VOLUME_NAME_DOS))
    if not 0 < n < len(buf):
        raise ctypes.WinError(ctypes.get_last_error())
    return _normalize_win32_final_path(buf.value)


def resolve_verified_workspace_root(
    workspace_root: Path,
    *,
    trusted_parent: Optional[Path] = None,
    create: bool = False,
) -> Path:
    """Return the handle-canonical workspace name for callers that do no I/O through it."""
    with ExitStack() as pins:
        _, workspace = _pin_workspace(workspace_root, trusted_parent, pins, create=create)
        return workspace


def resolve_verified_workspace_directory(workspace: Path, directory: Path) -> Path:
    with ExitStack() as pins:
        _, final_directory = _walk_directory(directory, pins)
        if not _same_filesystem_subtree(final_directory, workspace):
            raise ValueError(f"Path traversal blocked: {directory} escapes workspace {workspace}")
        return final_directory


def open_verified_regular_file_for_read(
    workspace_root: Path,
    candidate: Path,
    *,
    trusted_parent: Optional[Path] = None,
) -> Tuple[int, Path, int]:
    """Open a regular single-link file under pinned directories; the caller owns the returned fd."""
    kernel32 = _file_apis()[0]
    with ExitStack() as pins:
        _, workspace = _pin_workspace(workspace_root, trusted_parent, pins)
        if not candidate.is_absolute():
            candidate = workspace / candidate
        parent, final_parent = _walk_directory(candidate.parent, pins)
        if not _same_filesystem_subtree(final_parent, workspace):
            raise ValueError(f"Path traversal blocked: {candidate} escapes workspace {workspace}")
        handle = _open_relative(parent, candidate.name, _GENERIC_READ, _FILE_SHARE_READ)
        transferred = False
        try:
            info = _file_info(handle)
            _require_regular_single_link(info, candidate)
            final_path = get_final_path_by_handle(handle)
            byte_size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
            transferred = True
            return fd, final_path, byte_size
        finally:
            if not transferred:
                kernel32.CloseHandle(handle)


def _require_regular_single_link(info: _BY_HANDLE_FILE_INFORMATION, path: Path) -> None:
    if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Symlink/reparse point blocked: {path}")
    if info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
        raise ValueError(f"Expected a regular file: {path}")
    if info.nNumberOfLinks != 1:
        raise ValueError(f"Hard-linked file blocked (links={info.nNumberOfLinks}): {path}")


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


def _write_transfer(parent: int, destination: Path, source) -> int:
    """Copy into a new file and install it by handle in the verified directory."""
    kernel32, ntdll = _file_apis()
    try:
        existing = _open_relative(parent, destination.name, _FILE_READ_ATTRIBUTES, _FILE_SHARE_READ | _FILE_SHARE_WRITE)
    except FileNotFoundError:
        pass
    else:
        try:
            _require_regular_single_link(_file_info(existing), destination)
        finally:
            kernel32.CloseHandle(existing)

    handle = _open_relative(parent, f".agy_transfer_{secrets.token_hex(16)}.tmp",
                            _GENERIC_WRITE | _DELETE, 0, create=True)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY | os.O_NOINHERIT)
    except Exception:
        kernel32.CloseHandle(handle)
        raise
    with os.fdopen(fd, "wb") as output:
        try:
            shutil.copyfileobj(source, output, length=65536)
            written = output.tell()
            output.flush()
            # FILE_RENAME_INFORMATION has a variable-length UTF-16 name. The
            # kernel replaces only the destination directory entry, by name.
            name = destination.name.encode("utf-16-le")
            offset = _FILE_RENAME_INFORMATION.FileName.offset
            buf = ctypes.create_string_buffer(max(ctypes.sizeof(_FILE_RENAME_INFORMATION), offset + len(name)))
            rename = _FILE_RENAME_INFORMATION.from_buffer(buf)
            rename.ReplaceIfExists = 1
            rename.RootDirectory = parent
            rename.FileNameLength = len(name)
            ctypes.memmove(ctypes.addressof(buf) + offset, name, len(name))
            status = ntdll.NtSetInformationFile(handle, ctypes.byref(_IO_STATUS_BLOCK()),
                                               buf, len(buf), 10)  # FileRenameInformation
            if status < 0:
                raise ctypes.WinError(ntdll.RtlNtStatusToDosError(status))
            return written
        except BaseException:
            delete = ctypes.c_ubyte(1)
            ntdll.NtSetInformationFile(handle, ctypes.byref(_IO_STATUS_BLOCK()),
                                       ctypes.byref(delete), ctypes.sizeof(delete), 13)  # FileDispositionInformation
            raise


def safe_upload_file_to_workspace(
    workspace_root: Path,
    host_path: str,
    dest_name: str = "",
    *,
    trusted_parent: Optional[Path] = None,
) -> Dict[str, Any]:
    """Copy a host file into the verified workspace."""
    reject_unsafe_path_syntax(host_path, "host_path", allow_absolute=True)
    src = Path(host_path).resolve()
    dest_name = dest_name or src.name
    reject_unsafe_path_syntax(dest_name, "dest_name", allow_absolute=False)
    with ExitStack() as pins, src.open("rb") as source:
        _, workspace = _pin_workspace(workspace_root, trusted_parent, pins, create=True)
        relative = Path(dest_name)
        if not relative.name or dest_name.endswith(("/", "\\")):
            raise ValueError("dest_name must name a file.")

        def verify_destination(candidate: Path) -> None:
            if not _same_filesystem_subtree(candidate, workspace):
                raise ValueError(f"Upload destination escapes workspace: {candidate}")

        parent, directory = _walk_directory(workspace / relative.parent, pins,
                                            create=True, before_create=verify_destination)
        verify_destination(directory)
        destination = directory / relative.name
        written = _write_transfer(parent, destination, source)
    return {"ok": True, "hostPath": str(src), "agentPath": str(destination), "bytes": written}


def safe_download_file_from_workspace(
    workspace_root: Path,
    agent_path: str,
    host_dest: str,
    *,
    protected_dirs: Sequence[Path],
    allowed_download_roots: Optional[Sequence[Path]] = None,
    trusted_parent: Optional[Path] = None,
) -> Dict[str, Any]:
    """Export a verified workspace file to a host directory that meets the download policy."""
    reject_unsafe_path_syntax(agent_path, "agent_path", allow_absolute=True)
    reject_unsafe_path_syntax(host_dest, "host_dest", allow_absolute=True)
    dst = Path(os.path.abspath(host_dest))
    if not dst.name or host_dest.endswith(("/", "\\")):
        raise ValueError("host_dest must name a file.")
    protected = [p.resolve() for p in protected_dirs]
    allowed = None if allowed_download_roots is None else [p.resolve() for p in allowed_download_roots]

    def verify_destination(directory: Path) -> None:
        candidate = directory / dst.name
        if allowed is not None and not any(_same_filesystem_subtree(candidate, root) and
                                           candidate.parts != root.parts for root in allowed):
            raise ValueError(f"Download destination {candidate} is outside allowed host roots.")
        if any(is_path_within(candidate, root, allow_equal=True) for root in protected):
            raise ValueError(f"Refusing to overwrite protected host path: {candidate}")

    fd, final_src, _ = open_verified_regular_file_for_read(
        workspace_root, Path(agent_path), trusted_parent=trusted_parent,
    )
    with os.fdopen(fd, "rb") as source, ExitStack() as pins:
        parent, directory = _walk_directory(dst.parent, pins, create=True,
                                            before_create=verify_destination)
        verify_destination(directory)
        destination = directory / dst.name
        written = _write_transfer(parent, destination, source)
    return {"ok": True, "agentPath": str(final_src), "hostPath": str(destination), "bytes": written}


def validate_username(username: str) -> str:
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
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
    """Return the cumulative count of daemon threads leaked by timed-out run_with_timeout calls."""
    with _leaked_timeout_lock:
        return _leaked_timeout_threads


def run_with_timeout(fn: Callable[[], _T], timeout_sec: float) -> Tuple[bool, Any]:
    """Run a potentially blocking Win32 call on a daemon thread with a hard wall-clock timeout.

    Returns (completed, result_or_exception). Never blocks caller past timeout_sec even if the
    underlying Win32 ALPC/RPC call stalls inside TermService/WUDFHost.
    """
    global _leaked_timeout_threads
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
        with _leaked_timeout_lock:
            _leaked_timeout_threads += 1
            leaked_count = _leaked_timeout_threads
        print(
            f"[agy_computer] Warning: run_with_timeout({timeout_sec:.2f}s) timed out; "
            f"leaked daemon thread (total={leaked_count}).",
            file=sys.stderr,
        )
        return False, None
    if box["err"] is not None:
        raise box["err"]
    return True, box["val"]


def find_user_sessions_checked(username: str, active_only: bool = False) -> Tuple[bool, List[Dict[str, Any]]]:
    """Enumerate WTS sessions (>1) of the named local account. Return (api_ok, matches)."""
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

    def query_text(session_id: int, info_class: int) -> Optional[str]:
        buf = ctypes.c_void_p()
        nbytes = wintypes.DWORD()
        if not wts.WTSQuerySessionInformationW(None, session_id, info_class, ctypes.byref(buf), ctypes.byref(nbytes)):
            return None
        try:
            return ctypes.wstring_at(buf.value) if buf.value else ""
        finally:
            wts.WTSFreeMemory(buf)

    matches: List[Dict[str, Any]] = []
    target = username.casefold()
    machine = os.environ["COMPUTERNAME"].casefold()
    try:
        for i in range(int(count.value)):
            entry = p_info[i]
            sid = int(entry.SessionId)
            state = int(entry.State)
            if sid <= 1 or sid >= 65000 or (active_only and state != 0):
                continue
            user = query_text(sid, 5)  # WTSUserName
            if not user or user.casefold() != target:
                continue
            domain = query_text(sid, 7)  # WTSDomainName
            if domain is None:
                return False, []
            if domain.casefold() == machine:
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


def _verify_control_acl(handle: int, path: Path, username: str, *, agent_read_only: bool = False,
                        require_protected: bool = True) -> None:
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = _file_apis()[0]
    pointer = ctypes.c_void_p
    size_pointer = ctypes.POINTER(wintypes.DWORD)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.LocalFree.argtypes = [pointer]
    kernel32.LocalFree.restype = pointer
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, pointer, wintypes.DWORD, size_pointer]
    advapi32.LookupAccountNameW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, pointer, size_pointer,
        wintypes.LPWSTR, size_pointer, size_pointer,
    ]
    advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(pointer), ctypes.POINTER(pointer), ctypes.POINTER(pointer),
        ctypes.POINTER(pointer), ctypes.POINTER(pointer),
    ]
    advapi32.GetSecurityInfo.restype = wintypes.DWORD
    advapi32.GetSecurityDescriptorControl.argtypes = [pointer, ctypes.POINTER(wintypes.WORD), size_pointer]
    advapi32.GetAclInformation.argtypes = [pointer, pointer, wintypes.DWORD, ctypes.c_int]
    advapi32.GetAce.argtypes = [pointer, wintypes.DWORD, ctypes.POINTER(pointer)]
    advapi32.EqualSid.argtypes = [pointer, pointer]
    advapi32.IsWellKnownSid.argtypes = [pointer, ctypes.c_int]
    advapi32.ConvertSidToStringSidW.argtypes = [pointer, ctypes.POINTER(pointer)]

    # Use the process token's actual account SID, independent of environment variables.
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        count = wintypes.DWORD()
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(count))  # TokenUser
        token_user = ctypes.create_string_buffer(count.value)
        if not advapi32.GetTokenInformation(token, 1, token_user, count, ctypes.byref(count)):
            raise ctypes.WinError(ctypes.get_last_error())
        host_sid = pointer.from_buffer(token_user)
    finally:
        kernel32.CloseHandle(token)

    agent_sid = None
    if username:
        account = os.environ["COMPUTERNAME"] + "\\" + username
        sid_len, domain_len, sid_use = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
        advapi32.LookupAccountNameW(None, account, None, ctypes.byref(sid_len),
                                   None, ctypes.byref(domain_len), ctypes.byref(sid_use))
        if sid_len.value:
            agent_sid = ctypes.create_string_buffer(sid_len.value)
            domain = ctypes.create_unicode_buffer(max(1, domain_len.value))
            if not advapi32.LookupAccountNameW(None, account, agent_sid, ctypes.byref(sid_len),
                                              domain, ctypes.byref(domain_len), ctypes.byref(sid_use)):
                raise ctypes.WinError(ctypes.get_last_error())
            if advapi32.EqualSid(host_sid, agent_sid):
                raise PermissionError("The Child Session account must differ from the host account.")
        elif agent_read_only or ctypes.get_last_error() != 1332:  # ERROR_NONE_MAPPED
            raise ctypes.WinError(ctypes.get_last_error())

    def is_trusted(sid: int) -> bool:
        return bool(sid and (advapi32.EqualSid(sid, host_sid)
                             or advapi32.IsWellKnownSid(sid, 22)  # LocalSystem
                             or advapi32.IsWellKnownSid(sid, 26)))  # Builtin Administrators

    def reject(reason: str) -> None:
        raise PermissionError(
            f"Unsealed owner or ACL on {path}: {reason}. "
            "Re-run scripts\\setup_agent_env.ps1 to seal the control plane."
        )

    owner, dacl, sd = pointer(), pointer(), pointer()
    status = advapi32.GetSecurityInfo(handle, 1, 5, ctypes.byref(owner), None,
                                     ctypes.byref(dacl), None, ctypes.byref(sd))  # File object, owner + DACL
    if status:
        raise ctypes.WinError(status)
    try:
        if not dacl.value:
            reject("missing DACL")
        if not is_trusted(owner.value):
            reject("unexpected owner")
        control, revision = wintypes.WORD(), wintypes.DWORD()
        if not advapi32.GetSecurityDescriptorControl(sd, ctypes.byref(control), ctypes.byref(revision)):
            raise ctypes.WinError(ctypes.get_last_error())
        if require_protected and not control.value & 0x1000:  # SE_DACL_PROTECTED
            reject("DACL inheritance is enabled")
        acl_info = _ACL_SIZE_INFORMATION()
        if not advapi32.GetAclInformation(dacl, ctypes.byref(acl_info), ctypes.sizeof(acl_info), 2):
            raise ctypes.WinError(ctypes.get_last_error())
        for index in range(acl_info.AceCount):
            ace = pointer()
            if not advapi32.GetAce(dacl, index, ctypes.byref(ace)):
                raise ctypes.WinError(ctypes.get_last_error())
            header = _ACE_HEADER.from_address(ace.value)
            if header.AceType == 1:  # ACCESS_DENIED_ACE_TYPE
                continue
            if header.AceType != 0:  # Reject grants that use any other ACE layout.
                reject(f"unsupported ACE type {header.AceType}")
            sid = ace.value + 8
            if is_trusted(sid):
                continue
            mask = wintypes.DWORD.from_address(ace.value + 4).value
            if (agent_read_only and agent_sid is not None and advapi32.EqualSid(sid, agent_sid)
                    and not header.AceFlags & 0x0F and not mask & ~0x001200A9):  # ReadAndExecute + Synchronize
                continue
            sid_text = pointer()
            if advapi32.ConvertSidToStringSidW(sid, ctypes.byref(sid_text)):
                try:
                    reject(f"unexpected allow ACE for {ctypes.wstring_at(sid_text.value)}")
                finally:
                    kernel32.LocalFree(sid_text)
            reject("unexpected allow ACE")
    finally:
        kernel32.LocalFree(sd)


def assert_control_dir_sealed_from_user(control_dir: Path, username: str, *, agent_read_only: bool = False) -> None:
    with ExitStack() as pins:
        try:
            handle, canonical = _walk_directory(control_dir, pins)
        except ValueError as exc:
            raise PermissionError(str(exc)) from exc
        _verify_control_acl(handle, canonical, username, agent_read_only=agent_read_only)


def read_sealed_control_json(path: Path, username: str) -> Dict[str, Any]:
    kernel32 = _file_apis()[0]
    with ExitStack() as pins:
        parent, canonical = _walk_directory(path.parent, pins)
        _verify_control_acl(parent, canonical, username)
        handle = _open_relative(parent, path.name, _GENERIC_READ, _FILE_SHARE_READ)
        try:
            _require_regular_single_link(_file_info(handle), path)
            _verify_control_acl(handle, path, username, require_protected=False)
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
        except BaseException:
            kernel32.CloseHandle(handle)
            raise
        with os.fdopen(fd, encoding="utf-8") as source:
            record = json.load(source)
        if not isinstance(record, dict):
            raise ValueError("Child Session record must be a JSON object.")
        return record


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
