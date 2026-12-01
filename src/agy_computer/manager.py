"""ComputerManager — multi-instance registry and bounded session pool for Antigravity Computer Use.

Key M1 guarantees:
- Manages heterogeneous ComputerBackend instances keyed by computer_id (default "default"),
  with a clean register_backend_type() extension point for M2/M3 backends.
- Enforces Windows Child Sessions hard limit max_active_child_sessions = 1 (respects Win11 Build 26300
  discReason=516 and 16 GB host memory boundary) with explicit conflict_policy ("error" | "evict_idle" | "evict").
- Preserves persistent user Profile (~16s warm profile reuse, no user delete/recreate) while automatically
  reclaiming idle Child Sessions on idle timeout or low host physical memory (<1.5 GB), tolerating
  360tray.exe's 10-15s asynchronous logoff delay.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from weakref import WeakValueDictionary

from .backend import ComputerBackend
from .child_session_backend import ChildSessionBackend
from .hidden_desktop_backend import HiddenDesktopBackend
from .router import is_child_session_environment_ready, select_backend
from .sandbox_backend import IsolatedSandboxBackend
from .win32_utils import (
    find_user_sessions_bounded,
    get_memory_status,
    logoff_session_bounded,
    open_verified_regular_file_for_read,
    reject_unsafe_path_syntax,
    resolve_verified_workspace_root,
    run_with_timeout,
    validate_computer_id,
    wait_user_sessions_logged_off,
)

BackendFactory = Callable[..., ComputerBackend]
MemoryProvider = Callable[[], Dict[str, float]]

_ACTIVE_CHILD_STATES = ("creating", "running", "warm_detached", "stopping", "logging_off", "logoff_pending")
_VALID_CONFLICT_POLICIES = ("error", "evict_idle", "evict")
_MAX_STOPPED_RECORDS = 128


class SessionLimitError(RuntimeError):
    """Raised when creating another Child Session would exceed max_active_child_sessions=1."""


@dataclass
class _BackendSpec:
    factory: BackendFactory
    consumes_child_session_slot: bool = False
    reclaim_on_idle: bool = False
    supports_file_transfer: bool = True


@dataclass
class ComputerRecord:
    computer_id: str
    backend_type: str
    backend: ComputerBackend
    consumes_child_slot: bool
    reclaim_on_idle: bool = False
    state: str = "creating"  # creating | running | warm_detached | logging_off | logoff_pending | stopped
    created_at: float = field(default_factory=time.time)
    ready_at_monotonic: float = field(default_factory=time.monotonic)
    last_activity_monotonic: float = field(default_factory=time.monotonic)
    session_id: Optional[int] = None
    keep_session_alive: bool = False
    logoff_pending: bool = False
    remove_when_cleared: bool = False
    reclaimed_reason: Optional[str] = None
    reclaimed_at: Optional[float] = None
    reclaim_count: int = 0
    generation: int = 0
    detached_at_monotonic: Optional[float] = None


class ComputerManager:
    """Bounded multi-instance Computer registry & resource reaper."""

    def __init__(
        self,
        *,
        max_active_child_sessions: int = 1,
        idle_timeout_sec: Optional[float] = 300.0,
        warm_idle_timeout_sec: Optional[float] = None,
        low_memory_threshold_mb: Optional[float] = 1536.0,
        low_memory_idle_sec: float = 15.0,
        min_session_age_sec: float = 15.0,
        logoff_timeout_sec: float = 20.0,
        reaper_interval_sec: float = 5.0,
        memory_provider: Optional[MemoryProvider] = None,
        cleanup_orphan_sandboxes: bool = True,
    ):
        if max_active_child_sessions != 1:
            raise ValueError(
                f"max_active_child_sessions must be 1 on Windows (OS hard limit discReason=516), "
                f"got {max_active_child_sessions}."
            )
        self.max_active_child_sessions = 1
        self.idle_timeout_sec = float(idle_timeout_sec) if (idle_timeout_sec is not None and idle_timeout_sec > 0) else None
        if warm_idle_timeout_sec is None:
            self.warm_idle_timeout_sec = (
                max(self.idle_timeout_sec * 3.0, 900.0) if self.idle_timeout_sec is not None else None
            )
        elif warm_idle_timeout_sec > 0:
            self.warm_idle_timeout_sec = float(warm_idle_timeout_sec)
        else:
            self.warm_idle_timeout_sec = None
        self.low_memory_threshold_mb = (
            float(low_memory_threshold_mb) if (low_memory_threshold_mb is not None and low_memory_threshold_mb > 0) else None
        )
        self.low_memory_idle_sec = max(0.0, float(low_memory_idle_sec))
        self.min_session_age_sec = max(0.0, float(min_session_age_sec))
        self.logoff_timeout_sec = max(1.0, float(logoff_timeout_sec))
        self.reaper_interval_sec = max(0.0, float(reaper_interval_sec))
        self._memory_provider: MemoryProvider = memory_provider or get_memory_status

        self._lock = threading.RLock()
        self._child_lifecycle_lock = threading.Lock()
        # Lifecycle callers hold a strong reference even while waiting to acquire the lock.
        self._id_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
        self._records: Dict[str, ComputerRecord] = {}
        self._backend_types: Dict[str, _BackendSpec] = {}
        self._next_generation = 0
        self._closed = False
        self.last_reaper_error: Optional[str] = None
        self.last_orphan_gc_error: Optional[str] = None
        self.last_orphan_gc_result: Optional[Dict[str, Any]] = None

        self.register_backend_type(
            "child_session",
            self._build_child_session_backend,
            consumes_child_session_slot=True,
            reclaim_on_idle=True,
            supports_file_transfer=True,
        )
        self.register_backend_type(
            "hidden_desktop",
            self._build_hidden_desktop_backend,
            consumes_child_session_slot=False,
            reclaim_on_idle=True,
            supports_file_transfer=False,
        )
        self.register_backend_type(
            "sandbox",
            self._build_sandbox_backend,
            consumes_child_session_slot=False,
            reclaim_on_idle=True,
            supports_file_transfer=True,
        )

        if cleanup_orphan_sandboxes:
            try:
                self.last_orphan_gc_result = self.reclaim_orphan_sandboxes()
            except Exception as exc:
                self.last_orphan_gc_error = f"{type(exc).__name__}: {exc}"

        self._stop_event = threading.Event()
        self._reaper_thread: Optional[threading.Thread] = None
        if self.reaper_interval_sec > 0 and (
            self.idle_timeout_sec is not None
            or self.warm_idle_timeout_sec is not None
            or self.low_memory_threshold_mb is not None
        ):
            self._reaper_thread = threading.Thread(
                target=self._reaper_loop,
                name="agy-computer-reaper",
                daemon=True,
            )
            self._reaper_thread.start()

    def _build_child_session_backend(self, **kwargs: Any) -> ChildSessionBackend:
        kwargs.setdefault("logoff_timeout_sec", self.logoff_timeout_sec)
        return ChildSessionBackend(**kwargs)

    def _build_hidden_desktop_backend(self, **kwargs: Any) -> HiddenDesktopBackend:
        allowed = {"width", "height", "bin_dir", "computer_id"}
        filtered = {k: v for k, v in kwargs.items() if k in allowed}
        return HiddenDesktopBackend(**filtered)

    def _build_sandbox_backend(self, **kwargs: Any) -> IsolatedSandboxBackend:
        allowed = {
            "computer_id",
            "shared_root",
            "bin_dir",
            "memory_limit_mb",
            "max_processes",
            "allow_network",
            "allow_loopback",
            "max_output_bytes",
            "allowed_download_roots",
        }
        filtered = {k: v for k, v in kwargs.items() if k in allowed}
        return IsolatedSandboxBackend(**filtered)

    def _get_id_lock(self, cid: str) -> threading.Lock:
        with self._lock:
            lk = self._id_locks.get(cid)
            if lk is None:
                lk = threading.Lock()
                self._id_locks[cid] = lk
            return lk

    def _retain_stopped_record(self, rec: ComputerRecord) -> None:
        """Keep the most recently stopped records for list/status, under self._lock."""
        cid = rec.computer_id
        self._records.pop(cid)
        self._records[cid] = rec
        stopped = [key for key, value in self._records.items() if value.state == "stopped"]
        for old_cid in stopped[:-_MAX_STOPPED_RECORDS]:
            self._records.pop(old_cid)

    def register_backend_type(
        self,
        backend_type: str,
        factory: BackendFactory,
        *,
        consumes_child_session_slot: bool = False,
        reclaim_on_idle: Optional[bool] = None,
        supports_file_transfer: Optional[bool] = None,
    ) -> None:
        """Register a pluggable ComputerBackend factory (extension point for M2/M3 backends)."""
        if not isinstance(backend_type, str) or not backend_type.strip():
            raise ValueError("backend_type must be a non-empty string.")
        eff_reclaim = consumes_child_session_slot if reclaim_on_idle is None else bool(reclaim_on_idle)
        eff_transfer = (backend_type != "hidden_desktop") if supports_file_transfer is None else bool(supports_file_transfer)
        with self._lock:
            self._backend_types[backend_type] = _BackendSpec(
                factory=factory,
                consumes_child_session_slot=consumes_child_session_slot,
                reclaim_on_idle=eff_reclaim,
                supports_file_transfer=eff_transfer,
            )

    def reclaim_orphan_sandboxes(self, shared_root: str = r"C:\ProgramData\AgyComputer") -> Dict[str, Any]:
        """Identify and clean up orphan sandbox directories and AppContainer profiles left after crashes/reboots."""
        active_profiles: List[str] = []
        active_dirs: List[str] = []
        with self._lock:
            for rec in self._records.values():
                if isinstance(rec.backend, IsolatedSandboxBackend) and rec.state in ("creating", "running"):
                    active_profiles.append(rec.backend.profile_name)
                    active_dirs.append(str(rec.backend.sandbox_dir))
        res = IsolatedSandboxBackend.cleanup_orphans(
            shared_root=shared_root,
            active_profile_names=active_profiles,
            active_sandbox_dirs=active_dirs,
        )
        self.last_orphan_gc_result = res
        return res

    def registered_backend_types(self) -> List[str]:
        with self._lock:
            return sorted(self._backend_types.keys())

    def _record_activity_info(self, rec: ComputerRecord) -> Tuple[int, float]:
        if rec.state == "running" and hasattr(rec.backend, "get_activity_snapshot"):
            snap = rec.backend.get_activity_snapshot()
            in_flight = int(snap["inFlight"])
            last_mono = max(rec.last_activity_monotonic, float(snap["lastActivityMonotonic"]))
            return in_flight, max(0.0, time.monotonic() - last_mono)
        return 0, max(0.0, time.monotonic() - rec.last_activity_monotonic)

    def _active_child_records(self, exclude_id: Optional[str] = None) -> List[ComputerRecord]:
        return [
            r
            for cid, r in self._records.items()
            if cid != exclude_id and r.consumes_child_slot and r.state in _ACTIVE_CHILD_STATES
        ]

    def _refresh_pending_logoffs(self, probe_timeout_sec: float = 1.5) -> None:
        """Bounded read-only check to converge any logoff_pending records once OS session clears."""
        with self._lock:
            pending = [
                (cid, rec)
                for cid, rec in self._records.items()
                if rec.state == "logoff_pending" and isinstance(rec.backend, ChildSessionBackend)
            ]
        for cid, rec in pending:
            assert isinstance(rec.backend, ChildSessionBackend)
            probe_ok, sessions = find_user_sessions_bounded(rec.backend.username, timeout_sec=probe_timeout_sec)
            if probe_ok and not sessions:
                with self._lock:
                    cur = self._records.get(cid)
                    if cur is rec and cur.state == "logoff_pending":
                        cur.state = "stopped"
                        cur.session_id = None
                        cur.logoff_pending = False
                        if cur.remove_when_cleared:
                            self._records.pop(cid, None)
                        else:
                            self._retain_stopped_record(cur)

    def _evict_or_reject_child_conflicts(self, target_id: str, conflict_policy: str) -> None:
        self._refresh_pending_logoffs(probe_timeout_sec=1.5)
        with self._lock:
            conflicts = self._active_child_records(exclude_id=target_id)
        if not conflicts:
            return

        for c in conflicts:
            if c.state == "logoff_pending":
                raise SessionLimitError(
                    f"Child Session slot is still draining OS logoff for '{c.computer_id}' (state=logoff_pending). "
                    f"Retry shortly after Windows finishes logoff."
                )

        if conflict_policy == "error":
            c = conflicts[0]
            raise SessionLimitError(
                f"Active child_session limit reached (max_active_child_sessions={self.max_active_child_sessions}): "
                f"computer '{c.computer_id}' is currently {c.state} (sessionId={c.session_id}). "
                f"Destroy '{c.computer_id}' first or pass conflict_policy='evict_idle' / 'evict'."
            )

        for c in conflicts:
            if conflict_policy == "evict_idle":
                in_flight, _ = self._record_activity_info(c)
                if in_flight > 0 or c.state == "creating":
                    raise SessionLimitError(
                        f"Cannot evict busy child_session '{c.computer_id}' (state={c.state}, inFlight={in_flight})."
                    )
                if hasattr(c.backend, "get_reclaim_guard"):
                    guard = c.backend.get_reclaim_guard()
                    if guard.get("protected"):
                        raise SessionLimitError(
                            f"Cannot evict protected child_session '{c.computer_id}' "
                            f"(reason={guard.get('reason')})."
                        )
            prev_state = c.state
            with self._lock:
                cur = self._records.get(c.computer_id)
                if cur is c and conflict_policy == "evict_idle":
                    cur.state = "stopping"
            evict_res = self._destroy_record_locked_lifecycle(
                c.computer_id,
                logoff=True,
                remove_record=False,
                reclaim_reason="evicted",
                abort_if_takeover=(conflict_policy == "evict_idle"),
                restore_state_on_abort=prev_state,
            )
            if evict_res.get("aborted"):
                raise SessionLimitError(
                    f"Cannot evict protected child_session '{c.computer_id}' "
                    f"(reason={evict_res.get('reason') or 'human_take_control'})."
                )
            if not evict_res.get("sessionCleared", True):
                raise SessionLimitError(
                    f"Evicted '{c.computer_id}' timed out while OS session is still logging off "
                    f"(state=logoff_pending); retry shortly."
                )

    def _handle_external_os_child_session(self, backend: ChildSessionBackend, conflict_policy: str) -> None:
        """Prevent OS discReason=516 when an untracked WTS session for the same user already exists."""
        probe_ok, sessions = find_user_sessions_bounded(backend.username, timeout_sec=2.0)
        if not probe_ok:
            raise SessionLimitError(
                f"Unable to verify OS Child Session availability for '{backend.username}' (WTS probe timed out/failed)."
            )
        if not sessions:
            return
        # If this computer_id has its own saved warm state file, let backend.create() warm-attach cleanly.
        if backend.active_session_file.exists():
            return
        # Transitional logoff states (Reset/Down/Init) are just draining; wait cleanly within budget.
        if all(s["state"] in (7, 8, 9) for s in sessions):
            wait_res = wait_user_sessions_logged_off(backend.username, timeout_sec=self.logoff_timeout_sec)
            if not wait_res["cleared"]:
                raise SessionLimitError(
                    f"Existing Windows Child Session for '{backend.username}' is still logging off "
                    f"(remaining={wait_res['remainingSessions']}); retry shortly."
                )
            return

        if conflict_policy == "error":
            sids = [s["sessionId"] for s in sessions]
            raise SessionLimitError(
                f"An untracked Windows Child Session for user '{backend.username}' is already present "
                f"(sessionIds={sids}). Log it off first or pass conflict_policy='evict'."
            )
        deadline = time.monotonic() + self.logoff_timeout_sec
        for s in sessions:
            rem = max(0.0, deadline - time.monotonic())
            if rem > 0.1:
                logoff_session_bounded(s["sessionId"], timeout_sec=min(3.0, rem))
        wait_res = wait_user_sessions_logged_off(backend.username, timeout_sec=max(0.0, deadline - time.monotonic()))
        if not wait_res["cleared"]:
            raise SessionLimitError(
                f"External Child Session for '{backend.username}' did not finish logging off within "
                f"{self.logoff_timeout_sec}s; retry shortly."
            )

    def _trusted_parent_for_backend(self, backend: ComputerBackend) -> Optional[Path]:
        sandbox_dir = getattr(backend, "sandbox_dir", None)
        if sandbox_dir is not None:
            return Path(sandbox_dir)
        shared_root = getattr(backend, "shared_root", None)
        if shared_root is not None:
            return Path(shared_root) / "workspace"
        return None

    def _validate_handoff_preconditions(
        self,
        target_cid: str,
        target_backend_type: str,
        target_spec: _BackendSpec,
        source_computer_id: str,
        copy_files: Sequence[str],
    ) -> None:
        if not target_spec.supports_file_transfer:
            raise RuntimeError(
                f"Backend '{target_backend_type}' does not support workspace file transfer (uploadFile) "
                f"required for copy_files handoff from '{source_computer_id}'."
            )
        src_cid = validate_computer_id(str(source_computer_id))
        if src_cid == target_cid:
            raise ValueError(
                f"source_computer_id '{src_cid}' cannot equal target computer_id '{target_cid}' during handoff."
            )
        src_backend = self.get(src_cid, touch=False)
        src_ws = getattr(src_backend, "workspace_dir", None)
        if src_ws is None:
            raise RuntimeError(
                f"Artifact handoff requires workspace_dir on source '{src_cid}'."
            )
        resolve_verified_workspace_root(
            Path(src_ws),
            trusted_parent=self._trusted_parent_for_backend(src_backend),
            create=False,
        )
        for raw_rel in copy_files:
            rel_str = str(raw_rel)
            reject_unsafe_path_syntax(rel_str, "copy_files[]", allow_absolute=False)
            rel = Path(rel_str)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"Path traversal blocked in copy_files: {rel_str!r}")

    def _transfer_workspace_files(
        self,
        source_computer_id: str,
        target_backend: ComputerBackend,
        copy_files: Sequence[str],
    ) -> List[Dict[str, Any]]:
        src_backend = self.get(source_computer_id, touch=True)
        src_ws = getattr(src_backend, "workspace_dir", None)
        if src_ws is None or not hasattr(target_backend, "uploadFile"):
            raise RuntimeError(
                f"Artifact handoff requires workspace_dir on source '{source_computer_id}' and uploadFile on target."
            )
        src_trusted_parent = self._trusted_parent_for_backend(src_backend)
        src_ws_canon = resolve_verified_workspace_root(
            Path(src_ws),
            trusted_parent=src_trusted_parent,
            create=False,
        )
        transferred: List[Dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix="agy_handoff_") as tmp_dir:
            for raw_rel in copy_files:
                rel_str = str(raw_rel)
                reject_unsafe_path_syntax(rel_str, "copy_files[]", allow_absolute=False)
                rel = Path(rel_str)
                if rel.is_absolute() or ".." in rel.parts:
                    raise ValueError(f"Path traversal blocked in copy_files: {rel_str!r}")
                candidate = src_ws_canon / rel
                fd, final_src, _ = open_verified_regular_file_for_read(
                    src_ws_canon,
                    candidate,
                    trusted_parent=src_trusted_parent,
                )
                tmp_path = Path(tmp_dir) / rel.name
                fd_wrapped = False
                try:
                    with os.fdopen(fd, "rb") as src_fh:
                        fd_wrapped = True
                        with open(tmp_path, "wb") as dst_fh:
                            shutil.copyfileobj(src_fh, dst_fh, length=65536)
                finally:
                    if not fd_wrapped:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                up_res = target_backend.uploadFile(str(tmp_path), dest_name=str(rel))
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass
                transferred.append(
                    {
                        "relativePath": str(rel),
                        "sourcePath": str(final_src),
                        "targetPath": up_res.get("agentPath"),
                        "bytes": up_res.get("bytes"),
                    }
                )
        return transferred

    def create(
        self,
        computer_id: str = "default",
        backend: str = "child_session",
        *,
        conflict_policy: str = "error",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        cid = validate_computer_id(computer_id)
        if conflict_policy not in _VALID_CONFLICT_POLICIES:
            raise ValueError(f"Invalid conflict_policy {conflict_policy!r}; expected one of {_VALID_CONFLICT_POLICIES}.")

        # Pop router-only and artifact-handoff kwargs before forwarding to backend factories.
        task_hint = kwargs.pop("task_hint", "")
        requires_gui = kwargs.pop("requires_gui", None)
        untrusted = bool(kwargs.pop("untrusted", False))
        needs_preview = bool(kwargs.pop("needs_preview", False))
        needs_full_gui = bool(kwargs.pop("needs_full_gui", False))
        source_computer_id = kwargs.pop("source_computer_id", None)
        copy_files = kwargs.pop("copy_files", None)
        wants_handoff = bool(source_computer_id and copy_files)

        routing_decision_dict: Optional[Dict[str, Any]] = None
        if backend == "auto":
            avail_mb: Optional[float] = None
            try:
                mem = self._memory_provider()
                avail_mb = float(mem["availPhysMb"])
            except Exception:
                avail_mb = None
            with self._lock:
                if self._closed:
                    raise RuntimeError("ComputerManager is closed.")
                child_busy = bool(self._active_child_records(exclude_id=cid))
                registered = [
                    name
                    for name, sp in sorted(self._backend_types.items())
                    if (not wants_handoff) or sp.supports_file_transfer
                ]
            decision = select_backend(
                task_hint=str(task_hint or ""),
                requires_gui=requires_gui,
                untrusted=untrusted,
                needs_preview=needs_preview,
                needs_full_gui=needs_full_gui,
                needs_file_transfer=wants_handoff,
                allow_network=bool(kwargs.get("allow_network", False)),
                avail_memory_mb=avail_mb,
                low_memory_threshold_mb=self.low_memory_threshold_mb if self.low_memory_threshold_mb is not None else 1536.0,
                child_session_slot_busy=child_busy,
                child_session_available=is_child_session_environment_ready(),
                registered_backends=registered,
            )
            backend = decision.backend
            routing_decision_dict = decision.to_dict()

        with self._lock:
            if self._closed:
                raise RuntimeError("ComputerManager is closed.")
            spec = self._backend_types.get(backend)
            if spec is None:
                raise ValueError(f"Unknown backend type {backend!r}. Registered: {sorted(self._backend_types.keys())}")
            existing = self._records.get(cid)
            needs_child_lock = spec.consumes_child_session_slot or (
                existing is not None and existing.consumes_child_slot
            )

        # Validate handoff capability & source paths BEFORE destroying any existing session or starting target!
        if wants_handoff:
            self._validate_handoff_preconditions(
                cid,
                backend,
                spec,
                str(source_computer_id),
                list(copy_files),
            )

        id_lock = self._get_id_lock(cid)
        if needs_child_lock:
            with self._child_lifecycle_lock, id_lock:
                res = self._create_inner(cid, backend, spec, conflict_policy, kwargs)
                created_gen = self.get_record_generation(cid)
        else:
            with id_lock:
                # Recheck under per-ID lock in case same ID became a child_session before lock acquisition.
                with self._lock:
                    cur = self._records.get(cid)
                    became_child = cur is not None and cur.consumes_child_slot
                if not became_child:
                    res = self._create_inner(cid, backend, spec, conflict_policy, kwargs)
                    created_gen = self.get_record_generation(cid)
                else:
                    res = None  # type: ignore[assignment]
                    created_gen = None
            if res is None:
                with self._child_lifecycle_lock, id_lock:
                    res = self._create_inner(cid, backend, spec, conflict_policy, kwargs)
                    created_gen = self.get_record_generation(cid)

        if routing_decision_dict is not None:
            res["routing"] = routing_decision_dict
        if wants_handoff:
            try:
                target_backend, cur_gen = self.get_with_generation(cid, touch=True)
                if created_gen is not None and cur_gen != created_gen:
                    raise RuntimeError(
                        f"Target computer '{cid}' generation changed before artifact handoff completed."
                    )
                res["transferredFiles"] = self._transfer_workspace_files(
                    str(source_computer_id),
                    target_backend,
                    list(copy_files),
                )
            except Exception:
                # Tear down the newly created target generation so failed handoff never leaks a live backend!
                self._rollback_created_generation(cid, created_gen, is_child=spec.consumes_child_session_slot)
                raise
        return res

    def _rollback_created_generation(self, cid: str, created_gen: Optional[int], *, is_child: bool) -> None:
        if created_gen is None:
            return
        id_lock = self._get_id_lock(cid)
        try:
            if is_child:
                with self._child_lifecycle_lock, id_lock:
                    with self._lock:
                        rec = self._records.get(cid)
                        if rec is None or rec.generation != created_gen:
                            return
                    self._destroy_record_locked_lifecycle(cid, logoff=True, remove_record=True)
            else:
                with id_lock:
                    with self._lock:
                        rec = self._records.get(cid)
                        if rec is None or rec.generation != created_gen:
                            return
                    self._destroy_record_locked_lifecycle(cid, logoff=True, remove_record=True)
        except Exception:
            pass

    def _create_inner(
        self,
        cid: str,
        backend_type: str,
        spec: _BackendSpec,
        conflict_policy: str,
        kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        # 1. Refresh any pending OS logoffs and handle existing same-ID record cleanly.
        if spec.consumes_child_session_slot:
            self._refresh_pending_logoffs(probe_timeout_sec=1.5)
        with self._lock:
            if self._closed:
                raise RuntimeError("ComputerManager is closed.")
            existing = self._records.get(cid)

        if existing is not None:
            if existing.state == "logoff_pending":
                raise SessionLimitError(
                    f"Computer '{cid}' is still draining OS logoff (state=logoff_pending). Retry shortly."
                )
            if existing.state == "warm_detached" and existing.backend_type == backend_type and isinstance(existing.backend, ChildSessionBackend):
                existing.backend.keep_session_alive = bool(kwargs.get("keep_session_alive", existing.keep_session_alive))
                prev_sid = existing.session_id
                with self._lock:
                    existing.state = "creating"
                try:
                    info = existing.backend.create()
                except Exception:
                    with self._lock:
                        existing.state = "stopped"
                        existing.session_id = None
                        self._retain_stopped_record(existing)
                    raise
                now_mono = time.monotonic()
                with self._lock:
                    self._next_generation += 1
                    existing.generation = self._next_generation
                    existing.state = "running"
                    existing.detached_at_monotonic = None
                    existing.session_id = info.get("sessionId")
                    existing.last_activity_monotonic = now_mono
                    # Preserve original ready_at_monotonic if reattached to the exact same OS session; otherwise reset cooldown.
                    if not info.get("reconnected") or (prev_sid is not None and existing.session_id != prev_sid):
                        existing.ready_at_monotonic = now_mono
                    existing.reclaimed_reason = None
                    existing.logoff_pending = False
                    existing.keep_session_alive = existing.backend.keep_session_alive
                return {"computerId": cid, **info}

            if existing.state in ("running", "warm_detached"):
                need_logoff = True if existing.backend_type != backend_type else None
                prev_res = self._destroy_record_locked_lifecycle(cid, logoff=need_logoff, remove_record=False)
                if existing.consumes_child_slot and prev_res.get("loggedOff") and not prev_res.get("sessionCleared", True):
                    raise SessionLimitError(
                        f"Previous session for '{cid}' is still draining OS logoff (state=logoff_pending); retry shortly."
                    )

        # 2. Enforce max_active_child_sessions = 1 against other computer_ids.
        if spec.consumes_child_session_slot:
            self._evict_or_reject_child_conflicts(target_id=cid, conflict_policy=conflict_policy)

        # 3. Construct backend and verify external OS child session conflicts before spawning.
        instance = spec.factory(computer_id=cid, **kwargs)
        if spec.consumes_child_session_slot and isinstance(instance, ChildSessionBackend):
            self._handle_external_os_child_session(instance, conflict_policy=conflict_policy)

        prev_reclaim_count = existing.reclaim_count if existing is not None else 0
        rec = ComputerRecord(
            computer_id=cid,
            backend_type=backend_type,
            backend=instance,
            consumes_child_slot=spec.consumes_child_session_slot,
            reclaim_on_idle=spec.reclaim_on_idle,
            state="creating",
            keep_session_alive=bool(kwargs.get("keep_session_alive", False)),
            reclaim_count=prev_reclaim_count,
        )
        with self._lock:
            if self._closed:
                raise RuntimeError("ComputerManager is closed.")
            self._next_generation += 1
            rec.generation = self._next_generation
            self._records[cid] = rec

        try:
            info = instance.create()
        except Exception:
            # Fail-Fast with zero dirty reference left in registry!
            try:
                if isinstance(instance, ChildSessionBackend):
                    instance.destroy(logoff=True)
                else:
                    instance.destroy()
            except Exception:
                pass
            with self._lock:
                if self._records.get(cid) is rec:
                    self._records.pop(cid, None)
            raise

        now_mono = time.monotonic()
        with self._lock:
            if self._closed:
                # Manager closed while instance.create() was in flight — tear down immediately.
                self._records.pop(cid, None)
                closed_mid_create = True
            else:
                closed_mid_create = False
                rec.state = "running"
                rec.session_id = info.get("sessionId")
                rec.ready_at_monotonic = now_mono
                rec.last_activity_monotonic = now_mono
                rec.reclaimed_reason = None
                rec.logoff_pending = False
        if closed_mid_create:
            try:
                if isinstance(instance, ChildSessionBackend):
                    instance.destroy(logoff=True)
                else:
                    instance.destroy()
            except Exception:
                pass
            raise RuntimeError("ComputerManager was closed while creating computer.")
        return {"computerId": cid, **info}

    def get_record_generation(self, computer_id: str = "default") -> Optional[int]:
        cid = validate_computer_id(computer_id)
        with self._lock:
            rec = self._records.get(cid)
            return rec.generation if rec is not None else None

    def get_with_generation(self, computer_id: str = "default", *, touch: bool = True) -> Tuple[ComputerBackend, int]:
        cid = validate_computer_id(computer_id)
        with self._lock:
            rec = self._records.get(cid)
            if rec is None:
                raise RuntimeError(f"No active computer session for computer_id='{cid}'. Call computer_create first.")
            if rec.state != "running":
                extra = f" (reclaimed: {rec.reclaimed_reason})" if rec.reclaimed_reason else ""
                raise RuntimeError(
                    f"Computer '{cid}' is not running (state={rec.state}{extra}). Call computer_create to start/reattach it."
                )
            if touch:
                rec.last_activity_monotonic = time.monotonic()
            return rec.backend, rec.generation

    def get(self, computer_id: str = "default", *, touch: bool = True) -> ComputerBackend:
        backend, _ = self.get_with_generation(computer_id, touch=touch)
        return backend

    def touch(self, computer_id: str = "default") -> None:
        cid = validate_computer_id(computer_id)
        with self._lock:
            rec = self._records.get(cid)
            if rec is not None and rec.state == "running":
                rec.last_activity_monotonic = time.monotonic()
                if hasattr(rec.backend, "touch_activity"):
                    rec.backend.touch_activity()

    def _destroy_record_locked_lifecycle(
        self,
        cid: str,
        *,
        logoff: Optional[bool] = None,
        remove_record: bool = True,
        reclaim_reason: Optional[str] = None,
        abort_if_takeover: bool = False,
        restore_state_on_abort: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            rec = self._records.get(cid)
            if rec is None:
                return {"ok": True, "computerId": cid, "note": "already destroyed"}
            if rec.state == "stopped":
                if remove_record:
                    self._records.pop(cid, None)
                return {"ok": True, "computerId": cid, "note": "already stopped"}
            if rec.state == "logoff_pending":
                if remove_record:
                    rec.remove_when_cleared = True
                return {
                    "ok": True,
                    "computerId": cid,
                    "loggedOff": True,
                    "keptAlive": False,
                    "sessionCleared": False,
                    "note": "logoff_pending",
                }
            prev_state = restore_state_on_abort or rec.state
            do_logoff = (not rec.keep_session_alive) if logoff is None else bool(logoff)
            if rec.consumes_child_slot and do_logoff:
                rec.state = "logging_off"

        t_destroy = time.monotonic()
        hard_limit = self.logoff_timeout_sec + 3.0
        try:
            if isinstance(rec.backend, ChildSessionBackend):
                if do_logoff:
                    completed, res = run_with_timeout(
                        lambda: rec.backend.destroy(logoff=logoff, abort_if_takeover=abort_if_takeover),
                        timeout_sec=hard_limit,
                    )
                    if not completed:
                        res = {
                            "ok": True,
                            "backend": "child_session",
                            "computerId": cid,
                            "loggedOff": True,
                            "keptAlive": False,
                            "sessionCleared": False,
                            "timedOut": True,
                            "hardTimeoutHit": True,
                            "logoffElapsedSec": round(time.monotonic() - t_destroy, 3),
                        }
                else:
                    res = rec.backend.destroy(logoff=logoff)
            else:
                res = rec.backend.destroy()
        except Exception:
            with self._lock:
                if rec.consumes_child_slot and do_logoff:
                    rec.state = "logoff_pending"
                    rec.logoff_pending = True
                    rec.remove_when_cleared = remove_record
                else:
                    rec.state = "stopped"
                    rec.session_id = None
                    if remove_record:
                        self._records.pop(cid, None)
                    else:
                        self._retain_stopped_record(rec)
            raise

        if res.get("aborted"):
            with self._lock:
                if self._records.get(cid) is rec:
                    rec.state = prev_state
                    rec.logoff_pending = False
            return {"computerId": cid, **res}

        kept_alive = bool(res.get("keptAlive", False))
        session_cleared = bool(res.get("sessionCleared", True))
        with self._lock:
            if kept_alive:
                now_mono = time.monotonic()
                rec.state = "warm_detached"
                rec.logoff_pending = False
                rec.last_activity_monotonic = now_mono
                rec.detached_at_monotonic = now_mono
            elif rec.consumes_child_slot and do_logoff and not session_cleared:
                # Never leave dirty 'logging_off' and never prematurely free the Child Session slot!
                rec.state = "logoff_pending"
                rec.logoff_pending = True
                rec.remove_when_cleared = remove_record
                if reclaim_reason is not None:
                    rec.reclaimed_reason = reclaim_reason
                    rec.reclaimed_at = time.time()
                    rec.reclaim_count += 1
            else:
                rec.state = "stopped"
                rec.session_id = None
                rec.logoff_pending = False
                if reclaim_reason is not None:
                    rec.reclaimed_reason = reclaim_reason
                    rec.reclaimed_at = time.time()
                    rec.reclaim_count += 1
                if remove_record:
                    self._records.pop(cid, None)
                else:
                    self._retain_stopped_record(rec)
        return {"computerId": cid, **res}

    def destroy(self, computer_id: str = "default", logoff: Optional[bool] = None) -> Dict[str, Any]:
        cid = validate_computer_id(computer_id)
        with self._lock:
            rec = self._records.get(cid)
            if rec is None:
                return {"ok": True, "computerId": cid, "note": "already destroyed"}
            is_child = rec.consumes_child_slot

        id_lock = self._get_id_lock(cid)
        if is_child:
            with self._child_lifecycle_lock, id_lock:
                self._refresh_pending_logoffs(probe_timeout_sec=1.5)
                return self._destroy_record_locked_lifecycle(cid, logoff=logoff, remove_record=True)
        with id_lock:
            with self._lock:
                cur = self._records.get(cid)
                became_child = cur is not None and cur.consumes_child_slot
            if not became_child:
                return self._destroy_record_locked_lifecycle(cid, logoff=logoff, remove_record=True)
        with self._child_lifecycle_lock, id_lock:
            self._refresh_pending_logoffs(probe_timeout_sec=1.5)
            return self._destroy_record_locked_lifecycle(cid, logoff=logoff, remove_record=True)

    def _is_guard_blocking(self, guard: Optional[Dict[str, Any]], *, force_interactive: bool) -> bool:
        if not guard or not guard.get("protected"):
            return False
        if force_interactive and guard.get("reason") in ("human_take_control", "preview_paused"):
            return False
        return True

    def _compute_child_reclaim_reason(
        self,
        rec: ComputerRecord,
        idle_sec: float,
        avail_mb: float,
        now_mono: float,
        *,
        force_low_memory: bool,
        respect_cooldown: bool,
        guard: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[str], float]:
        if rec.state == "warm_detached":
            warm_idle = max(0.0, now_mono - (rec.detached_at_monotonic or rec.last_activity_monotonic))
            if self.warm_idle_timeout_sec is not None and warm_idle >= self.warm_idle_timeout_sec:
                return "warm_idle_timeout", warm_idle
            if force_low_memory:
                return "low_memory", warm_idle
            if (
                self.low_memory_threshold_mb is not None
                and avail_mb < self.low_memory_threshold_mb
                and warm_idle >= self.low_memory_idle_sec
            ):
                return "low_memory", warm_idle
            return None, warm_idle

        if respect_cooldown and rec.state == "running":
            if max(0.0, now_mono - rec.ready_at_monotonic) < self.min_session_age_sec:
                return None, idle_sec

        effective_idle = idle_sec
        if guard and guard.get("previewVisible") and guard.get("lastInputIdleSec") is not None:
            effective_idle = min(idle_sec, float(guard["lastInputIdleSec"]))

        if self.idle_timeout_sec is not None and effective_idle >= self.idle_timeout_sec:
            return "idle_timeout", effective_idle
        if force_low_memory:
            return "low_memory", effective_idle
        if (
            self.low_memory_threshold_mb is not None
            and avail_mb < self.low_memory_threshold_mb
            and effective_idle >= self.low_memory_idle_sec
        ):
            return "low_memory", effective_idle
        return None, effective_idle

    def reclaim_idle(
        self,
        force_low_memory: bool = False,
        *,
        respect_cooldown: bool = True,
        force_interactive: bool = False,
    ) -> Dict[str, Any]:
        """Reclaim idle Child Sessions (idle/low-memory) and idle sandboxes/hidden desktops (idle timeout)."""
        self._refresh_pending_logoffs(probe_timeout_sec=1.5)
        mem_before = self._memory_provider()
        avail_mb = float(mem_before["availPhysMb"])
        now_mono = time.monotonic()

        # 1. Snapshot eligible records under self._lock first (no RPC/I/O while holding self._lock).
        snapshot: List[Tuple[str, float, bool, ComputerRecord]] = []
        with self._lock:
            for cid, rec in self._records.items():
                if not (rec.consumes_child_slot or rec.reclaim_on_idle) or rec.state not in ("running", "warm_detached"):
                    continue
                in_flight, idle_sec = self._record_activity_info(rec)
                if in_flight > 0:
                    continue
                snapshot.append((cid, idle_sec, rec.consumes_child_slot, rec))

        # 2. Evaluate guards OUTSIDE self._lock.
        candidates: List[Tuple[str, str, float, bool, ComputerRecord]] = []
        skipped: List[Dict[str, Any]] = []
        for cid, idle_sec, is_child, rec in snapshot:
            guard: Optional[Dict[str, Any]] = None
            if hasattr(rec.backend, "get_reclaim_guard"):
                guard = rec.backend.get_reclaim_guard()
                if self._is_guard_blocking(guard, force_interactive=force_interactive):
                    skipped.append({"computerId": cid, "reason": guard.get("reason")})
                    continue

            if is_child:
                reason, eff_idle = self._compute_child_reclaim_reason(
                    rec,
                    idle_sec,
                    avail_mb,
                    now_mono,
                    force_low_memory=force_low_memory,
                    respect_cooldown=respect_cooldown,
                    guard=guard,
                )
            else:
                eff_idle = idle_sec
                reason = (
                    "idle_timeout"
                    if (self.idle_timeout_sec is not None and idle_sec >= self.idle_timeout_sec)
                    else None
                )
            if reason is not None:
                candidates.append((cid, reason, eff_idle, is_child, rec))

        reclaimed: List[Dict[str, Any]] = []
        for cid, reason, idle_sec, is_child, orig_rec in candidates:
            id_lock = self._get_id_lock(cid)
            if is_child:
                with self._child_lifecycle_lock, id_lock:
                    with self._lock:
                        rec = self._records.get(cid)
                        if rec is not orig_rec or rec.state not in ("running", "warm_detached"):
                            continue
                        in_flight, cur_idle = self._record_activity_info(rec)
                        if in_flight > 0:
                            continue

                    # Re-check guard OUTSIDE self._lock right before destroying so human Take Control
                    # starting mid-reclaim is never killed.
                    recheck_guard: Optional[Dict[str, Any]] = None
                    if hasattr(orig_rec.backend, "get_reclaim_guard"):
                        recheck_guard = orig_rec.backend.get_reclaim_guard()
                        if self._is_guard_blocking(recheck_guard, force_interactive=force_interactive):
                            skipped.append({"computerId": cid, "reason": recheck_guard.get("reason")})
                            continue

                    with self._lock:
                        rec = self._records.get(cid)
                        if rec is not orig_rec or rec.state not in ("running", "warm_detached"):
                            continue
                        in_flight, cur_idle = self._record_activity_info(rec)
                        if in_flight > 0:
                            continue
                        recheck_reason, _ = self._compute_child_reclaim_reason(
                            rec,
                            cur_idle,
                            avail_mb,
                            time.monotonic(),
                            force_low_memory=force_low_memory,
                            respect_cooldown=respect_cooldown,
                            guard=recheck_guard,
                        )
                        if recheck_reason is None:
                            continue
                        # Mark stopping atomically inside final check so get() cannot admit new work before teardown.
                        prev_state = rec.state
                        rec.state = "stopping"

                    res = self._destroy_record_locked_lifecycle(
                        cid,
                        logoff=True,
                        remove_record=False,
                        reclaim_reason=reason,
                        abort_if_takeover=(not force_interactive),
                        restore_state_on_abort=prev_state,
                    )
                    if res.get("aborted"):
                        skipped.append({"computerId": cid, "reason": res.get("reason") or "human_take_control"})
                        continue
                    reclaimed.append(
                        {
                            "computerId": cid,
                            "backend": orig_rec.backend_type,
                            "reason": reason,
                            "idleSeconds": round(idle_sec, 3),
                            "sessionCleared": res.get("sessionCleared"),
                            "timedOut": res.get("timedOut", False),
                            "logoffElapsedSec": res.get("logoffElapsedSec"),
                        }
                    )
            else:
                with id_lock:
                    with self._lock:
                        rec = self._records.get(cid)
                        if rec is not orig_rec or rec.state != "running":
                            continue
                        in_flight, cur_idle = self._record_activity_info(rec)
                        if in_flight > 0:
                            continue
                        if self.idle_timeout_sec is None or cur_idle < self.idle_timeout_sec:
                            continue
                        # Mark stopping atomically under _lock so get() cannot hand this sandbox to new callers mid-teardown.
                        rec.state = "stopping"
                    res = self._destroy_record_locked_lifecycle(
                        cid,
                        logoff=None,
                        remove_record=False,
                        reclaim_reason=reason,
                    )
                    reclaimed.append(
                        {
                            "computerId": cid,
                            "backend": orig_rec.backend_type,
                            "reason": reason,
                            "idleSeconds": round(idle_sec, 3),
                            "profileDeleted": res.get("profileDeleted"),
                            "sandboxDirRemoved": res.get("sandboxDirRemoved"),
                        }
                    )

        mem_after = self._memory_provider() if reclaimed else mem_before
        return {
            "reclaimed": reclaimed,
            "skipped": skipped,
            "memoryBefore": mem_before,
            "memoryAfter": mem_after,
        }

    def _reaper_loop(self) -> None:
        while not self._stop_event.wait(self.reaper_interval_sec):
            if self._closed:
                break
            try:
                self.reclaim_idle()
            except Exception as exc:
                self.last_reaper_error = f"{type(exc).__name__}: {exc}"

    def list_computers(self) -> Dict[str, Any]:
        mem = self._memory_provider()
        items: List[Dict[str, Any]] = []
        with self._lock:
            active_child_count = len(self._active_child_records())
            for cid, rec in sorted(self._records.items()):
                in_flight, idle_sec = self._record_activity_info(rec)
                entry: Dict[str, Any] = {
                    "computerId": cid,
                    "backend": rec.backend_type,
                    "state": rec.state,
                    "sessionId": rec.session_id,
                    "keepSessionAlive": rec.keep_session_alive,
                    "logoffPending": rec.logoff_pending,
                    "inFlight": in_flight,
                    "idleSeconds": round(idle_sec, 3),
                    "sessionAgeSeconds": round(max(0.0, time.monotonic() - rec.ready_at_monotonic), 3),
                    "reclaimedReason": rec.reclaimed_reason,
                    "reclaimCount": rec.reclaim_count,
                    "capabilities": rec.backend.get_capabilities(),
                }
                if isinstance(rec.backend, ChildSessionBackend):
                    entry["workspaceDir"] = str(rec.backend.workspace_dir)
                    entry["stateFile"] = str(rec.backend.active_session_file)
                elif isinstance(rec.backend, IsolatedSandboxBackend):
                    entry["sandboxDir"] = str(rec.backend.sandbox_dir)
                    entry["workspaceDir"] = str(rec.backend.workspace_dir)
                    entry["profileName"] = rec.backend.profile_name
                    entry["appContainerSid"] = rec.backend.app_container_sid
                items.append(entry)
        return {
            "computers": items,
            "activeChildSessions": active_child_count,
            "maxActiveChildSessions": self.max_active_child_sessions,
            "registeredBackends": self.registered_backend_types(),
            "policy": {
                "idleTimeoutSec": self.idle_timeout_sec,
                "warmIdleTimeoutSec": self.warm_idle_timeout_sec,
                "lowMemoryThresholdMb": self.low_memory_threshold_mb,
                "lowMemoryIdleSec": self.low_memory_idle_sec,
                "minSessionAgeSec": self.min_session_age_sec,
                "logoffTimeoutSec": self.logoff_timeout_sec,
            },
            "hostMemory": mem,
        }

    def close(self, logoff_all: bool = True) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            cids = list(self._records.keys())
        self._stop_event.set()
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            self._reaper_thread.join(timeout=2.0)
        for cid in cids:
            try:
                self.destroy(cid, logoff=True if logoff_all else None)
            except Exception:
                pass

    def __enter__(self) -> "ComputerManager":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close(logoff_all=True)
