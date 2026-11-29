"""IsolatedSandboxBackend — M2 Option A (Windows AppContainer + JobObject headless isolated backend).

Zero Child Session overhead (~0 MB idle RAM, millisecond provision/destroy, no host window interference).
Runs untrusted CLI/script/file-analysis workloads strictly inside a per-instance Windows AppContainer
with JobObject memory/process/timeout hard limits and sanitized environment variables.

Security invariants:
- Never silently downgrades to non-isolated host execution (Fail-Fast on setup or runtime incompatibility).
- Network and loopback are disabled by default (zero AppContainer capabilities).
- Strict NTFS ACL isolates sandboxDir to this specific AppContainer SID only.
- Metadata and exclusive kernel lock files live OUTSIDE sandboxDir so untrusted code cannot tamper with them.
- uploadFile / downloadFile enforce TOCTOU-safe reparse-point, hard-link, and path-boundary guards.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

from .backend import ComputerBackend
from .win32_utils import (
    acquire_exclusive_lock_file,
    assert_no_reparse_segments,
    atomic_write_json,
    is_path_within,
    is_reparse_point,
    open_verified_regular_file_for_read,
    reject_unsafe_path_syntax,
    release_exclusive_lock_file,
    validate_sandbox_computer_id,
)

DEFAULT_SANDBOX_MEMORY_MB = 512
DEFAULT_SANDBOX_MAX_PROCESSES = 32
DEFAULT_MAX_OUTPUT_BYTES = 2 * 1024 * 1024


class SandboxRuntimeIncompatibilityError(RuntimeError):
    """Raised when a workload fails DLL/runtime init inside AppContainer (e.g. .NET Framework 4.x CLR)."""

    def __init__(self, message: str, *, result: Dict[str, Any]):
        super().__init__(message)
        self.result = result


def _make_profile_name(computer_id: str, nonce: str) -> str:
    # Windows CreateAppContainerProfile limits profile names to 64 chars and normalizes Moniker to lowercase.
    safe_prefix = "".join(c if (c.isalnum() or c in "._-") else "_" for c in computer_id)[:24].lower()
    return f"agy.sandbox.{safe_prefix}.{nonce.lower()}"


class IsolatedSandboxBackend(ComputerBackend):
    """Lightweight Windows AppContainer + JobObject headless execution backend (M2 Option A)."""

    supports_gui: bool = False

    def __init__(
        self,
        computer_id: str = "default",
        shared_root: str = r"C:\ProgramData\AgyComputer",
        bin_dir: Optional[str] = None,
        memory_limit_mb: int = DEFAULT_SANDBOX_MEMORY_MB,
        max_processes: int = DEFAULT_SANDBOX_MAX_PROCESSES,
        allow_network: bool = False,
        allow_loopback: bool = False,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        allowed_download_roots: Optional[List[str]] = None,
    ):
        self.computer_id = validate_sandbox_computer_id(computer_id)
        if not isinstance(memory_limit_mb, int) or isinstance(memory_limit_mb, bool) or not (32 <= memory_limit_mb <= 8192):
            raise ValueError(f"memory_limit_mb must be an integer between 32 and 8192, got {memory_limit_mb!r}.")
        if not isinstance(max_processes, int) or isinstance(max_processes, bool) or not (2 <= max_processes <= 256):
            raise ValueError(f"max_processes must be an integer between 2 and 256, got {max_processes!r}.")
        if not isinstance(max_output_bytes, int) or isinstance(max_output_bytes, bool) or max_output_bytes < 4096:
            raise ValueError(f"max_output_bytes must be an integer >= 4096, got {max_output_bytes!r}.")

        self.shared_root = Path(shared_root)
        self.sandbox_root = self.shared_root / "sandbox"
        self.sessions_dir = self.shared_root / "sessions"
        self.bin_dir = Path(bin_dir) if bin_dir else Path(__file__).resolve().parents[2] / "bin"
        self.runner_exe = self.bin_dir / "AgySandboxRunner.exe"

        self.memory_limit_mb = int(memory_limit_mb)
        self.max_processes = int(max_processes)
        self.allow_network = bool(allow_network)
        self.allow_loopback = bool(allow_loopback)
        self.max_output_bytes = int(max_output_bytes)
        self.allowed_download_roots = [Path(r).resolve() for r in allowed_download_roots] if allowed_download_roots else None

        self._gen_nonce = secrets.token_hex(6)
        self.profile_name = _make_profile_name(self.computer_id, self._gen_nonce)
        # Collision-safe per-generation directory (avoids NTFS case/recreation collisions).
        self.sandbox_dir = self.sandbox_root / f"{self.computer_id}-{self._gen_nonce}"
        self.workspace_dir = self.sandbox_dir / "workspace"
        # Trusted metadata & kernel lock live OUTSIDE sandbox_dir so AppContainer cannot read or tamper.
        self.meta_file = self.sandbox_root / f".agy_sandbox_{self.profile_name}.meta.json"
        self.lock_file = self.sandbox_root / f".agy_sandbox_{self.profile_name}.lock"

        self.app_container_sid: Optional[str] = None
        self.profile_create_ms: Optional[float] = None
        self._lock_handle: Optional[int] = None
        self._created = False
        self._paused = False
        self._destroyed = False
        self._fully_cleaned = False

        self._activity_lock = threading.Lock()
        self._in_flight = 0
        self._last_activity = time.monotonic()
        self._exec_lock = threading.Lock()
        self._runner_procs_lock = threading.Lock()
        self._active_runner_procs: Set[subprocess.Popen] = set()

    def get_capabilities(self) -> Dict[str, Any]:
        return {
            "supportsGui": False,
            "headless": True,
            "isolated": True,
            "isolationMechanism": "windows_appcontainer_jobobject",
            "requiresChildSession": False,
            "supportsExec": True,
            "supportsFileTransfer": True,
            "supportsNetworkPolicy": True,
            "allowNetwork": self.allow_network,
            "allowLoopback": self.allow_loopback,
            "memoryLimitMb": self.memory_limit_mb,
            "maxProcesses": self.max_processes,
        }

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

    def _require_created(self) -> None:
        if not self._created or self._destroyed:
            raise RuntimeError(
                f"IsolatedSandboxBackend '{self.computer_id}' is not active. Call create() first."
            )

    def _run_runner(self, subcommand: str, payload: Dict[str, Any], *, timeout_sec: float) -> Dict[str, Any]:
        if not self.runner_exe.exists():
            raise FileNotFoundError(
                f"Native binary missing: {self.runner_exe}. Run native/build.ps1 first."
            )
        raw_in = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # For exec, check _destroyed + spawn + register atomically under _runner_procs_lock so destroy() never misses it.
        if subcommand == "exec":
            with self._runner_procs_lock:
                if self._destroyed:
                    raise RuntimeError(
                        f"IsolatedSandboxBackend '{self.computer_id}' was destroyed before exec could start."
                    )
                proc = subprocess.Popen(
                    [str(self.runner_exe), subcommand, "--stdin"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=str(self.bin_dir),
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                self._active_runner_procs.add(proc)
        else:
            proc = subprocess.Popen(
                [str(self.runner_exe), subcommand, "--stdin"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self.bin_dir),
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        try:
            try:
                stdout_b, stderr_b = proc.communicate(input=raw_in, timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                # Killing AgySandboxRunner.exe closes its JobObject handle -> KILL_ON_JOB_CLOSE terminates all children.
                proc.kill()
                proc.communicate()
                raise TimeoutError(
                    f"AgySandboxRunner '{subcommand}' exceeded hard timeout ({timeout_sec:.1f}s); killed runner and job."
                )
        finally:
            if subcommand == "exec":
                with self._runner_procs_lock:
                    self._active_runner_procs.discard(proc)

        text_out = stdout_b.decode("utf-8", errors="replace").strip()
        text_err = stderr_b.decode("utf-8", errors="replace").strip()
        if not text_out:
            raise RuntimeError(
                f"AgySandboxRunner '{subcommand}' produced no output (rc={proc.returncode}, stderr={text_err!r})."
            )
        try:
            data = json.loads(text_out.splitlines()[-1])
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"AgySandboxRunner '{subcommand}' returned invalid JSON (rc={proc.returncode}): {text_out!r}"
            ) from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"AgySandboxRunner '{subcommand}' returned non-object JSON: {data!r}")
        return data

    def create(self) -> Dict[str, Any]:
        if self._created and not self._destroyed:
            return self.getStatus()
        if self._destroyed:
            raise RuntimeError(
                f"IsolatedSandboxBackend '{self.computer_id}' was already destroyed; construct a new instance."
            )

        t0 = time.monotonic()
        self.sandbox_root.mkdir(parents=True, exist_ok=True)
        # Hold exclusive cross-process kernel lease BEFORE provisioning so concurrent GC never races us.
        self._lock_handle = acquire_exclusive_lock_file(self.lock_file)
        try:
            atomic_write_json(
                self.meta_file,
                {
                    "computerId": self.computer_id,
                    "profileName": self.profile_name,
                    "sandboxDir": str(self.sandbox_dir),
                    "workspaceDir": str(self.workspace_dir),
                    "ownerPid": os.getpid(),
                    "allowNetwork": self.allow_network,
                    "allowLoopback": self.allow_loopback,
                    "memoryLimitMb": self.memory_limit_mb,
                    "maxProcesses": self.max_processes,
                    "createdAt": time.time(),
                },
            )
            res = self._run_runner(
                "provision",
                {
                    "profileName": self.profile_name,
                    "sandboxDir": str(self.sandbox_dir),
                    "displayName": f"AGY Sandbox ({self.computer_id})",
                    "allowNetwork": self.allow_network,
                    "allowLoopback": self.allow_loopback,
                },
                timeout_sec=15.0,
            )
            if not res.get("ok"):
                raise RuntimeError(f"Sandbox provision failed: {res.get('error', res)}")

            self.app_container_sid = str(res["appContainerSid"])
            self.profile_create_ms = float(res.get("profileCreateMs", 0.0))
            self._created = True
            self.touch_activity()
            return {
                "ok": True,
                "backend": "sandbox",
                "computerId": self.computer_id,
                "profileName": self.profile_name,
                "appContainerSid": self.app_container_sid,
                "sandboxDir": str(self.sandbox_dir),
                "workspaceDir": str(self.workspace_dir),
                "profileCreateMs": self.profile_create_ms,
                "createElapsedMs": round((time.monotonic() - t0) * 1000.0, 2),
                "capabilities": self.get_capabilities(),
            }
        except Exception:
            # Fail-Fast rollback: clean profile/dir, release lease, and retain metadata for GC retry if cleanup failed.
            rollback_ok = False
            try:
                rb_res = self._run_runner(
                    "cleanup",
                    {
                        "profileName": self.profile_name,
                        "sandboxDir": str(self.sandbox_dir),
                        "removeLoopbackExemption": self.allow_loopback,
                    },
                    timeout_sec=15.0,
                )
                rollback_ok = bool(rb_res.get("profileDeleted", False)) and bool(
                    rb_res.get("sandboxDirRemoved", False)
                )
            except Exception:
                rollback_ok = False
            release_exclusive_lock_file(self._lock_handle, self.lock_file, unlink=rollback_ok)
            self._lock_handle = None
            if rollback_ok:
                try:
                    if self.meta_file.exists():
                        self.meta_file.unlink()
                except OSError:
                    pass
            raise

    def exec(
        self,
        command: str,
        working_dir: str = "",
        timeout_ms: int = 15000,
        *,
        executable: str = "",
        arguments: str = "",
        extra_env: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        self._require_created()
        if self._paused:
            raise RuntimeError(
                f"IsolatedSandboxBackend '{self.computer_id}' is paused. Call resume() before exec()."
            )
        if not executable and (not isinstance(command, str) or not command.strip()):
            raise ValueError("command must be a non-empty string.")
        eff_timeout_ms = max(50, int(timeout_ms))

        ws_root = self.workspace_dir.resolve()
        if working_dir:
            reject_unsafe_path_syntax(working_dir, "working_dir", allow_absolute=True)
            raw_wd = Path(working_dir)
            cand_wd = raw_wd if raw_wd.is_absolute() else (ws_root / raw_wd)
            assert_no_reparse_segments(ws_root, cand_wd, allow_missing_tail=False)
            resolved_wd = cand_wd.resolve()
            if not is_path_within(resolved_wd, ws_root, allow_equal=True):
                raise ValueError(
                    f"Path traversal blocked: working_dir {working_dir!r} escapes sandbox workspace {ws_root}"
                )
            eff_work_dir = str(resolved_wd)
        else:
            eff_work_dir = str(ws_root)

        self._on_activity_start()
        try:
            # Serialize exec per sandbox so concurrent calls cannot multiply memory/process budgets.
            with self._exec_lock:
                self._require_created()
                if self._paused:
                    raise RuntimeError(
                        f"IsolatedSandboxBackend '{self.computer_id}' is paused. Call resume() before exec()."
                    )
                payload: Dict[str, Any] = {
                    "profileName": self.profile_name,
                    "sandboxDir": str(self.sandbox_dir),
                    "command": command,
                    "executable": executable,
                    "arguments": arguments,
                    "workingDir": eff_work_dir,
                    "timeoutMs": eff_timeout_ms,
                    "memoryLimitMb": self.memory_limit_mb,
                    "maxProcesses": self.max_processes,
                    "maxOutputBytes": self.max_output_bytes,
                    "allowNetwork": self.allow_network,
                }
                if extra_env:
                    payload["extraEnv"] = dict(extra_env)

                res = self._run_runner(
                    "exec",
                    payload,
                    timeout_sec=(eff_timeout_ms / 1000.0) + 12.0,
                )
        finally:
            self._on_activity_end()

        if not res.get("ok"):
            raise RuntimeError(
                f"Isolated sandbox execution failed (no host downgrade): {res.get('error', res)}"
            )
        if res.get("runtimeIncompatible"):
            raise SandboxRuntimeIncompatibilityError(
                str(res.get("runtimeIncompatibleReason") or "Incompatible runtime inside AppContainer."),
                result=res,
            )
        return res

    def uploadFile(self, host_path: str, dest_name: str = "") -> Dict[str, Any]:
        """Inject a host file into this sandbox's isolated workspace (blocks traversal & symlink targets)."""
        self._require_created()
        reject_unsafe_path_syntax(host_path, "host_path", allow_absolute=True)
        src = Path(host_path).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Host file not found: {src}")

        self._on_activity_start()
        try:
            # Serialize file upload against exec() so sandboxed processes cannot swap directories mid-copy.
            with self._exec_lock:
                self._require_created()
                ws_root = self.workspace_dir.resolve()
                if dest_name:
                    reject_unsafe_path_syntax(dest_name, "dest_name", allow_absolute=False)
                    rel = Path(dest_name)
                    if rel.is_absolute() or ".." in rel.parts:
                        raise ValueError(f"Path traversal blocked in dest_name: {dest_name!r}")
                    raw_dst = ws_root / rel
                else:
                    raw_dst = ws_root / src.name

                # Block symlinks/junctions anywhere along the destination path (including existing leaf symlink).
                assert_no_reparse_segments(ws_root, raw_dst, allow_missing_tail=True)
                dst = raw_dst.resolve()
                if not is_path_within(dst, ws_root):
                    raise ValueError(
                        f"Path traversal blocked: upload destination {dst} escapes sandbox workspace {ws_root}"
                    )
                if is_reparse_point(dst):
                    raise ValueError(f"Refusing to overwrite symlink/reparse point in sandbox: {dst}")

                dst.parent.mkdir(parents=True, exist_ok=True)
                assert_no_reparse_segments(ws_root, dst.parent, allow_missing_tail=False)

                # Copy via unique temp file then atomic replace so an untrusted symlink can never be truncated.
                tmp_dst = dst.parent / f".agy_up_{os.getpid()}_{secrets.token_hex(4)}.tmp"
                try:
                    shutil.copy2(src, tmp_dst)
                    os.replace(tmp_dst, dst)
                except Exception:
                    try:
                        if tmp_dst.exists():
                            tmp_dst.unlink()
                    except OSError:
                        pass
                    raise
                return {
                    "ok": True,
                    "hostPath": str(src),
                    "agentPath": str(dst),
                    "bytes": dst.stat().st_size,
                }
        finally:
            self._on_activity_end()

    def downloadFile(self, agent_path: str, host_dest: str) -> Dict[str, Any]:
        """Export a regular file strictly from this sandbox's workspace to host_dest (TOCTOU-safe)."""
        self._require_created()
        reject_unsafe_path_syntax(agent_path, "agent_path", allow_absolute=True)
        reject_unsafe_path_syntax(host_dest, "host_dest", allow_absolute=True)

        self._on_activity_start()
        try:
            # Serialize file download against exec() to prevent concurrent workspace mutations during export.
            with self._exec_lock:
                self._require_created()
                ws_root = self.workspace_dir.resolve()
                raw_agent = Path(agent_path)
                candidate = raw_agent if raw_agent.is_absolute() else (ws_root / raw_agent)

                # Pre-check containment before opening so callers cannot probe outside workspace.
                resolved_pre = candidate.resolve()
                if not is_path_within(resolved_pre, ws_root):
                    raise ValueError(
                        f"Path traversal blocked: agent_path {agent_path!r} resolves to {resolved_pre}, "
                        f"outside sandbox workspace {ws_root}"
                    )

                dst = Path(host_dest).resolve()
                if self.allowed_download_roots is not None:
                    if not any(is_path_within(dst, root) for root in self.allowed_download_roots):
                        raise ValueError(f"Download destination {dst} is outside allowed host roots.")

                protected_dirs = [
                    Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve(),
                    (Path(os.environ.get("LOCALAPPDATA", "")) / "AgyComputer").resolve(),
                    self.sessions_dir.resolve(),
                    self.sandbox_root.resolve(),
                ]
                for pdir in protected_dirs:
                    if is_path_within(dst, pdir, allow_equal=True):
                        raise ValueError(f"Refusing to overwrite protected host path: {dst}")

                dst.parent.mkdir(parents=True, exist_ok=True)
                # Open with FILE_FLAG_OPEN_REPARSE_POINT + verify handle attributes, link count, and final path.
                fd, final_src, expected_size = open_verified_regular_file_for_read(ws_root, candidate)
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
        finally:
            self._on_activity_end()

    def pause(self) -> Dict[str, Any]:
        self._require_created()
        self._paused = True
        self.touch_activity()
        return {"ok": True, "paused": True, "backend": "sandbox", "computerId": self.computer_id}

    def resume(self) -> Dict[str, Any]:
        self._require_created()
        self._paused = False
        self.touch_activity()
        return {"ok": True, "paused": False, "backend": "sandbox", "computerId": self.computer_id}

    def getStatus(self) -> Dict[str, Any]:
        snap = self.get_activity_snapshot()
        return {
            "ok": True,
            "backend": "sandbox",
            "computerId": self.computer_id,
            "active": self._created and not self._destroyed,
            "paused": self._paused,
            "profileName": self.profile_name,
            "appContainerSid": self.app_container_sid,
            "sandboxDir": str(self.sandbox_dir),
            "workspaceDir": str(self.workspace_dir),
            "capabilities": self.get_capabilities(),
            "inFlight": snap["inFlight"],
            "idleSeconds": snap["idleSeconds"],
        }

    def destroy(self) -> Dict[str, Any]:
        if self._fully_cleaned:
            return {
                "ok": True,
                "backend": "sandbox",
                "computerId": self.computer_id,
                "note": "already destroyed",
            }
        t0 = time.monotonic()

        # Atomically mark destroyed and snapshot active exec runners under _runner_procs_lock.
        with self._runner_procs_lock:
            self._destroyed = True
            self._created = False
            procs = list(self._active_runner_procs)
        for p in procs:
            try:
                p.kill()
            except OSError:
                pass
        for p in procs:
            try:
                p.wait(timeout=3.0)
            except Exception:
                pass

        cleanup_res: Dict[str, Any] = {
            "ok": True,
            "profileDeleted": True,
            "sandboxDirRemoved": True,
        }
        fully_cleaned = False
        try:
            if self.runner_exe.exists():
                cleanup_res = self._run_runner(
                    "cleanup",
                    {
                        "profileName": self.profile_name,
                        "sandboxDir": str(self.sandbox_dir),
                        "removeLoopbackExemption": self.allow_loopback,
                    },
                    timeout_sec=15.0,
                )
            fully_cleaned = bool(cleanup_res.get("profileDeleted", False)) and bool(
                cleanup_res.get("sandboxDirRemoved", False)
            )
            self._fully_cleaned = fully_cleaned
        finally:
            # ALWAYS release exclusive lock handle even if cleanup raised; keep .meta.json when not fully cleaned so GC retries.
            release_exclusive_lock_file(self._lock_handle, self.lock_file, unlink=fully_cleaned)
            self._lock_handle = None
            if fully_cleaned:
                try:
                    if self.meta_file.exists():
                        self.meta_file.unlink()
                except OSError:
                    pass

        return {
            "ok": fully_cleaned,
            "backend": "sandbox",
            "computerId": self.computer_id,
            "profileName": self.profile_name,
            "appContainerSid": self.app_container_sid,
            "profileDeleted": cleanup_res.get("profileDeleted", False),
            "sandboxDirRemoved": cleanup_res.get("sandboxDirRemoved", False),
            "deleteProfileHr": cleanup_res.get("deleteProfileHr"),
            "dirError": cleanup_res.get("dirError", ""),
            "teardownMs": round((time.monotonic() - t0) * 1000.0, 2),
        }

    @classmethod
    def cleanup_orphans(
        cls,
        *,
        shared_root: str = r"C:\ProgramData\AgyComputer",
        bin_dir: Optional[str] = None,
        active_profile_names: Iterable[str] = (),
        active_sandbox_dirs: Iterable[str] = (),
        timeout_sec: float = 20.0,
    ) -> Dict[str, Any]:
        """Sweep orphan Agy.Sandbox.* AppContainer profiles and dead sandbox directories."""
        bdir = Path(bin_dir) if bin_dir else Path(__file__).resolve().parents[2] / "bin"
        exe = bdir / "AgySandboxRunner.exe"
        sandbox_root = Path(shared_root) / "sandbox"
        if not exe.exists():
            return {"ok": True, "skipped": True, "reason": "AgySandboxRunner.exe not built"}
        payload = {
            "sandboxRoot": str(sandbox_root),
            "activeProfileNames": list(active_profile_names),
            "activeSandboxDirs": [str(d) for d in active_sandbox_dirs],
        }
        proc = subprocess.run(
            [str(exe), "gc", "--stdin"],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            cwd=str(bdir),
            timeout=timeout_sec,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        text = proc.stdout.decode("utf-8", errors="replace").strip()
        if not text:
            raise RuntimeError(f"AgySandboxRunner gc returned no output (rc={proc.returncode})")
        return json.loads(text.splitlines()[-1])

    # --- Headless boundary: GUI operations fail fast with explicit capability message ---

    def _unsupported_gui(self, op: str) -> Any:
        raise NotImplementedError(
            f"IsolatedSandboxBackend is a headless CLI isolation backend (supports_gui=False); "
            f"GUI operation '{op}' is not supported. Use backend='child_session' for Windows GUI tasks."
        )

    def observe(
        self,
        include_screenshot: bool = True,
        save_path: Optional[str] = None,
        hwnd: Optional[str] = None,
        max_depth: int = 5,
        max_elements: int = 120,
        annotate: bool = False,
    ) -> Dict[str, Any]:
        return self._unsupported_gui("observe")

    def screenshot(self, save_path: Optional[str] = None, include_base64: bool = True) -> Dict[str, Any]:
        return self._unsupported_gui("screenshot")

    def listWindows(self) -> List[Dict[str, Any]]:
        return self._unsupported_gui("listWindows")

    def inspectUI(
        self,
        hwnd: Optional[str] = None,
        max_depth: int = 5,
        max_elements: int = 120,
    ) -> Dict[str, Any]:
        return self._unsupported_gui("inspectUI")

    def click(self, x: int, y: int, button: str = "left") -> Dict[str, Any]:
        return self._unsupported_gui("click")

    def doubleClick(self, x: int, y: int) -> Dict[str, Any]:
        return self._unsupported_gui("doubleClick")

    def move(self, x: int, y: int) -> Dict[str, Any]:
        return self._unsupported_gui("move")

    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> Dict[str, Any]:
        return self._unsupported_gui("drag")

    def scroll(self, x: int, y: int, delta_y: int = -120, delta_x: int = 0) -> Dict[str, Any]:
        return self._unsupported_gui("scroll")

    def type(self, text: str) -> Dict[str, Any]:
        return self._unsupported_gui("type")

    def key(self, key: str) -> Dict[str, Any]:
        return self._unsupported_gui("key")

    def invoke(self, ref: str) -> Dict[str, Any]:
        return self._unsupported_gui("invoke")

    def setValue(self, ref: str, value: str, replace: bool = True) -> Dict[str, Any]:
        return self._unsupported_gui("setValue")

    def launch(
        self,
        command: str,
        args: str = "",
        working_dir: str = "",
        wait_ms: int = 1500,
    ) -> Dict[str, Any]:
        return self._unsupported_gui("launch")
