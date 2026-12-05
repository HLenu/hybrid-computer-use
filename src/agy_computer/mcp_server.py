"""Standard MCP (Model Context Protocol, JSON-RPC 2.0 over stdio) server for Antigravity Computer Use.

Zero external pip dependencies — pure Python stdlib.
v0.4.0 upgrades:
- Forced UTF-8 stdio framing (fixes GBK/CP936 mojibake & UnicodeEncodeError on Chinese Windows)
- Concurrent tools/call execution (separate control pool + worker pool + per-computer_id FIFO GUI/lifecycle queues)
- JSON-RPC 2.0 notification compliance & notifications/cancelled support
- Compact JSON tool output by default (AGY_MCP_PRETTY_JSON=1 for pretty indent)
- Automatic hybrid routing (backend="auto") + JPEG/scaled screenshots + generation-tagged UIA refs
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
import sys
import threading
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from . import __version__
from .backend import ComputerBackend
from .child_session_backend import ChildSessionBackend
from .hidden_desktop_backend import HiddenDesktopBackend
from .manager import ComputerManager
from .sandbox_backend import IsolatedSandboxBackend

SERVER_NAME = "agy-windows-computer"
SERVER_VERSION = __version__
PROTOCOL_VERSION = "2024-11-05"

_MAX_QUEUE_PER_ID = 64

_CONTROL_TOOLS = frozenset(
    {
        "computer_list",
        "computer_reclaim",
        "computer_status",
        "computer_pause",
        "computer_resume",
        "computer_preview",
    }
)

_ORDERED_INSTANCE_TOOLS = frozenset(
    {
        "computer_create",
        "computer_destroy",
        "computer_observe",
        "computer_screenshot",
        "computer_list_windows",
        "computer_inspect_ui",
        "computer_invoke",
        "computer_set_value",
        "computer_click",
        "computer_double_click",
        "computer_move",
        "computer_drag",
        "computer_scroll",
        "computer_type",
        "computer_key",
        "computer_launch",
    }
)

_GUI_PINNED_TOOLS = _ORDERED_INSTANCE_TOOLS - {"computer_create", "computer_destroy"}

_GENERATION_PINNED_PARALLEL_TOOLS = frozenset(
    {
        "computer_exec",
        "computer_upload_file",
        "computer_download_file",
    }
)

_COMPUTER_ID_PROP = {
    "type": "string",
    "default": "default",
    "description": "Optional computer instance ID (defaults to 'default').",
}


def _with_computer_id(tool_def: Dict[str, Any]) -> Dict[str, Any]:
    schema = tool_def.get("inputSchema", {})
    props = dict(schema.get("properties", {}))
    props.setdefault("computer_id", _COMPUTER_ID_PROP)
    new_schema = {**schema, "properties": props}
    return {**tool_def, "inputSchema": new_schema}


_BASE_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "computer_create",
        "description": "Create and start an isolated Windows environment for Computer Use (does not disturb host mouse/keyboard/focus). Supports backend='auto' for automatic hybrid task routing.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "backend": {
                    "type": "string",
                    "enum": ["auto", "child_session", "hidden_desktop", "sandbox"],
                    "default": "child_session",
                    "description": "auto = automatic hybrid routing; child_session = full isolated Windows Session (SendInput/UIA/Menus/GPU, zero-SYSTEM); hidden_desktop = instant <50ms CreateDesktopW; sandbox = zero-Child-Session headless Windows AppContainer + JobObject.",
                },
                "task_hint": {
                    "type": "string",
                    "default": "",
                    "description": "Optional natural-language task hint for backend='auto' routing (e.g. 'parse untrusted zip' or 'open notepad and click menu').",
                },
                "requires_gui": {
                    "type": "boolean",
                    "description": "Explicit GUI requirement hint for backend='auto'.",
                },
                "untrusted": {
                    "type": "boolean",
                    "default": False,
                    "description": "Hint for backend='auto': marks workload as untrusted code/files (routes to AppContainer sandbox).",
                },
                "needs_preview": {
                    "type": "boolean",
                    "default": False,
                    "description": "Hint for backend='auto': requires live preview / human Take Control (routes to child_session).",
                },
                "needs_full_gui": {
                    "type": "boolean",
                    "default": False,
                    "description": "Hint for backend='auto': requires full SendInput/menus/drag/GPU (routes to child_session).",
                },
                "source_computer_id": {
                    "type": "string",
                    "description": "Optional existing computer_id to copy verified workspace artifacts from during backend upgrade/handoff.",
                },
                "copy_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of relative workspace file paths to transfer from source_computer_id.",
                },
                "width": {"type": "integer", "default": 1280},
                "height": {"type": "integer", "default": 800},
                "keep_session_alive": {
                    "type": "boolean",
                    "default": False,
                    "description": "Keep Child Session alive on destroy for <100ms warm reconnect across tasks.",
                },
                "conflict_policy": {
                    "type": "string",
                    "enum": ["error", "evict_idle", "evict"],
                    "default": "error",
                    "description": "Behavior when max_active_child_sessions=1 is already occupied by another computer_id.",
                },
                "memory_limit_mb": {
                    "type": "integer",
                    "default": 512,
                    "description": "Sandbox JobObject hard memory cap in MB (backend='sandbox' only, 32-8192).",
                },
                "max_processes": {
                    "type": "integer",
                    "default": 32,
                    "description": "Sandbox JobObject max active processes cap (backend='sandbox' only, 2-256).",
                },
                "allow_network": {
                    "type": "boolean",
                    "default": False,
                    "description": "Allow outbound internet capability in AppContainer sandbox (default false = zero network).",
                },
                "allow_loopback": {
                    "type": "boolean",
                    "default": False,
                    "description": "Allow host 127.0.0.1 loopback access in AppContainer sandbox (default false).",
                },
            },
        },
    },
    {
        "name": "computer_destroy",
        "description": "Destroy the active isolated Windows desktop and clean up its session.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "logoff": {
                    "type": "boolean",
                    "description": "Override whether to log off the Child Session (defaults to !keep_session_alive).",
                }
            },
        },
    },
    {
        "name": "computer_observe",
        "description": "Observe current desktop state: open windows + UI Automation semantic tree (with generation-tagged refs e1@N..eK@N) + optional screenshot image (default JPEG for speed). Set annotate=true for Set-of-Mark boxes.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_screenshot": {"type": "boolean", "default": True},
                "annotate": {"type": "boolean", "default": False, "description": "Overlay numbered Set-of-Mark UIA ref boxes onto the screenshot."},
                "hwnd": {"type": "string", "description": "Optional window handle hex (e.g. '0x1234'); defaults to foreground window."},
                "max_depth": {"type": "integer", "default": 5},
                "max_elements": {"type": "integer", "default": 120},
                "image_format": {"type": "string", "enum": ["jpeg", "png"], "default": "jpeg", "description": "Encoded image format returned to MCP client (jpeg is 4-5x faster and smaller)."},
                "image_quality": {"type": "integer", "default": 75, "description": "JPEG quality (10-100)."},
                "image_scale": {"type": "number", "default": 1.0, "description": "Optional output downscale factor (0.25-1.0)."},
            },
        },
    },
    {
        "name": "computer_screenshot",
        "description": "Capture a screenshot of the isolated desktop (supports JPEG/PNG and downscaling).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "save_path": {"type": "string"},
                "image_format": {"type": "string", "enum": ["jpeg", "png"], "default": "jpeg"},
                "image_quality": {"type": "integer", "default": 75},
                "image_scale": {"type": "number", "default": 1.0},
            },
        },
    },
    {
        "name": "computer_list_windows",
        "description": "List visible windows inside the isolated desktop.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "computer_inspect_ui",
        "description": "Inspect the UI Automation semantic tree for the foreground or specified window, returning generation-tagged ref IDs (e1@N..eK@N).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "hwnd": {"type": "string"},
                "max_depth": {"type": "integer", "default": 5},
                "max_elements": {"type": "integer", "default": 120},
            },
        },
    },
    {
        "name": "computer_invoke",
        "description": "Invoke a UI element by its generation-tagged ref ID from the latest observe/inspectUI (e.g. 'e3@12'; stale refs are rejected).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "ui_generation": {"type": "integer", "description": "Optional explicit UI observation generation check."},
            },
            "required": ["ref"],
        },
    },
    {
        "name": "computer_set_value",
        "description": "Set text on a UI element by its generation-tagged ref ID from the latest observe/inspectUI (uses UIA ValuePattern first, focus+type fallback).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "value": {"type": "string"},
                "replace": {"type": "boolean", "default": True},
                "ui_generation": {"type": "integer", "description": "Optional explicit UI observation generation check."},
            },
            "required": ["ref", "value"],
        },
    },
    {
        "name": "computer_click",
        "description": "Click at screen coordinates (x, y) inside the isolated desktop.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "computer_double_click",
        "description": "Double-click at screen coordinates (x, y).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}},
            "required": ["x", "y"],
        },
    },
    {
        "name": "computer_move",
        "description": "Move mouse cursor to (x, y) inside the isolated desktop.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}},
            "required": ["x", "y"],
        },
    },
    {
        "name": "computer_drag",
        "description": "Drag mouse from (x1, y1) to (x2, y2).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "x1": {"type": "integer"},
                "y1": {"type": "integer"},
                "x2": {"type": "integer"},
                "y2": {"type": "integer"},
                "steps": {"type": "integer", "default": 12},
            },
            "required": ["x1", "y1", "x2", "y2"],
        },
    },
    {
        "name": "computer_scroll",
        "description": "Scroll wheel at (x, y). Negative delta_y scrolls down; positive scrolls up.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "delta_y": {"type": "integer", "default": -120},
                "delta_x": {"type": "integer", "default": 0},
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "computer_type",
        "description": "Type Unicode text into the currently focused control inside the isolated desktop.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "computer_key",
        "description": "Send a key or hotkey combo (e.g. 'Enter', 'Tab', 'Escape', 'Ctrl+S', 'Alt+F4').",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
    {
        "name": "computer_launch",
        "description": "Launch a GUI application inside the isolated desktop (e.g. 'notepad.exe').",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "args": {"type": "string", "default": ""},
                "working_dir": {"type": "string", "default": ""},
                "wait_ms": {"type": "integer", "default": 1500},
            },
            "required": ["command"],
        },
    },
    {
        "name": "computer_exec",
        "description": "Run a shell command inside the isolated environment (JobObject-bounded tree + output cap) and return exitCode, stdout, stderr.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "working_dir": {"type": "string", "default": ""},
                "timeout_ms": {"type": "integer", "default": 15000},
                "max_output_bytes": {"type": "integer", "description": "Optional per-stream stdout/stderr cap in bytes (default 2MB)."},
            },
            "required": ["command"],
        },
    },
    {
        "name": "computer_pause",
        "description": "Pause agent input actions on the isolated desktop (waits for active input to quiesce).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "computer_resume",
        "description": "Resume agent input actions on the isolated desktop.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "computer_preview",
        "description": "Show/hide live preview window with control bar (Pause/Resume, Take Control/Return to AGY, Hide) for ChildSessionBackend.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "visible": {"type": "boolean"},
                "interactive": {"type": "boolean", "default": False, "description": "true = Human Take Control (acquires agent takeover lease and quiesces input first); false = Watch-Only."},
                "width": {"type": "integer", "default": 960},
                "height": {"type": "integer", "default": 600},
            },
            "required": ["visible"],
        },
    },
    {
        "name": "computer_status",
        "description": "Query live session, preview window, human Take Control, and agent pause status (passive, does not reset idle timer).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "computer_upload_file",
        "description": "Copy a file from host into the isolated desktop's ACL-scoped shared workspace (TOCTOU/reparse-safe).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "host_path": {"type": "string"},
                "dest_name": {"type": "string", "default": ""},
            },
            "required": ["host_path"],
        },
    },
    {
        "name": "computer_download_file",
        "description": "Copy a file from the isolated desktop workspace back to host_dest (TOCTOU/reparse/hardlink-safe).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_path": {"type": "string"},
                "host_dest": {"type": "string"},
            },
            "required": ["agent_path", "host_dest"],
        },
    },
]

TOOLS: List[Dict[str, Any]] = [
    *(_with_computer_id(t) for t in _BASE_TOOLS),
    {
        "name": "computer_list",
        "description": "List managed computer instances, active Child Session pool usage, reclamation policy, and host memory status.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "computer_reclaim",
        "description": "Trigger idle/low-memory reclamation (respects active human Take Control, preview-pause, and in-flight work).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "force_low_memory": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, immediately reclaim any unprotected idle Child Session regardless of threshold.",
                }
            },
        },
    },
]


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        print(
            f"[agy_computer] Warning: invalid float for env {name}={raw!r}; falling back to {default}.",
            file=sys.stderr,
        )
        return default


def _dumps_tool_text(obj: Any) -> str:
    """Serialize embedded tool result JSON compactly by default to save LLM context tokens."""
    if os.environ.get("AGY_MCP_PRETTY_JSON", "").strip() == "1":
        return json.dumps(obj, ensure_ascii=False, indent=2)
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _dumps_envelope(obj: Dict[str, Any]) -> str:
    """Always emit single-line compact JSON-RPC 2.0 envelopes on stdio."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _is_valid_jsonrpc_id(val: Any) -> bool:
    """Return True if val is a valid JSON-RPC 2.0 request id (string, int, or None; excluding bool)."""
    return val is None or (isinstance(val, (str, int)) and not isinstance(val, bool))


def _is_valid_cancel_id(val: Any) -> bool:
    """Return True if val is a hashable non-null JSON-RPC 2.0 id suitable for cancellation."""
    return isinstance(val, (str, int)) and not isinstance(val, bool)


class _CreateToken:
    """Tracks the completion, generation, or error of an admitted computer_create call."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.generation: Optional[int] = None
        self.error: Optional[str] = None


class _SerialLane:
    def __init__(self) -> None:
        self.queue: Deque[Callable[[], None]] = deque()
        self.running: bool = False
        self.pending_creates: int = 0
        self.latest_create: Optional[_CreateToken] = None


class McpComputerServer:
    def __init__(self, manager: Optional[ComputerManager] = None):
        warm_raw = _env_float("AGY_WARM_IDLE_TIMEOUT_SEC", 0.0)
        self.manager = manager or ComputerManager(
            max_active_child_sessions=1,
            idle_timeout_sec=_env_float("AGY_IDLE_TIMEOUT_SEC", 300.0),
            warm_idle_timeout_sec=warm_raw if warm_raw > 0 else None,
            low_memory_threshold_mb=_env_float("AGY_LOW_MEMORY_MB", 1536.0),
            low_memory_idle_sec=_env_float("AGY_LOW_MEMORY_IDLE_SEC", 15.0),
            min_session_age_sec=_env_float("AGY_MIN_SESSION_AGE_SEC", 15.0),
            logoff_timeout_sec=_env_float("AGY_LOGOFF_TIMEOUT_SEC", 20.0),
            reaper_interval_sec=_env_float("AGY_REAPER_INTERVAL_SEC", 5.0),
        )
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active_requests: Dict[Any, threading.Event] = {}
        self._lanes: Dict[str, _SerialLane] = {}

    @property
    def backend(self) -> Optional[ComputerBackend]:
        """Backward-compatible accessor for the default computer instance."""
        try:
            return self.manager.get("default", touch=False)
        except RuntimeError:
            return None

    def _require(
        self,
        computer_id: str = "default",
        *,
        touch: bool = True,
        expected_generation: Optional[int] = None,
    ) -> ComputerBackend:
        backend, gen = self.manager.get_with_generation(computer_id, touch=touch)
        if expected_generation is not None and gen != expected_generation:
            raise RuntimeError(
                f"Computer '{computer_id}' session changed while request was queued "
                f"(expected generation={expected_generation}, active={gen}). Re-issue action."
            )
        return backend

    def _call_tool(
        self,
        name: str,
        args: Dict[str, Any],
        *,
        expected_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        if name == "computer_list":
            res = self.manager.list_computers()
            return {"content": [{"type": "text", "text": _dumps_tool_text(res)}]}

        if name == "computer_reclaim":
            res = self.manager.reclaim_idle(force_low_memory=bool(args.get("force_low_memory", False)))
            return {"content": [{"type": "text", "text": _dumps_tool_text(res)}]}

        computer_id = str(args.get("computer_id") or "default")

        if name == "computer_create":
            kind = args.get("backend", os.environ.get("AGY_COMPUTER_BACKEND", "child_session"))
            w = int(args.get("width", 1280))
            h = int(args.get("height", 800))
            keep_alive = bool(args.get("keep_session_alive", False))
            conflict_policy = str(args.get("conflict_policy", "error"))
            create_kwargs: Dict[str, Any] = {
                "width": w,
                "height": h,
                "keep_session_alive": keep_alive,
            }
            for opt_key, caster in (
                ("memory_limit_mb", int),
                ("max_processes", int),
                ("allow_network", bool),
                ("allow_loopback", bool),
                ("task_hint", str),
                ("requires_gui", bool),
                ("untrusted", bool),
                ("needs_preview", bool),
                ("needs_full_gui", bool),
                ("source_computer_id", str),
            ):
                if opt_key in args and args[opt_key] is not None:
                    create_kwargs[opt_key] = caster(args[opt_key])
            if "copy_files" in args and args["copy_files"] is not None:
                create_kwargs["copy_files"] = list(args["copy_files"])

            res = self.manager.create(
                computer_id=computer_id,
                backend=kind,
                conflict_policy=conflict_policy,
                **create_kwargs,
            )
            return {"content": [{"type": "text", "text": _dumps_tool_text(res)}]}

        if name == "computer_destroy":
            logoff = bool(args["logoff"]) if "logoff" in args and args["logoff"] is not None else None
            res = self.manager.destroy(computer_id=computer_id, logoff=logoff)
            return {"content": [{"type": "text", "text": _dumps_tool_text(res)}]}

        if name == "computer_status":
            b = self._require(computer_id, touch=False)
            res = b.getStatus()
            return {"content": [{"type": "text", "text": _dumps_tool_text(res)}]}

        b = self._require(computer_id, touch=True, expected_generation=expected_generation)

        if name == "computer_observe":
            fmt = str(args.get("image_format") or "jpeg").lower()
            quality = int(args.get("image_quality", 75))
            scale = float(args.get("image_scale", 1.0))
            obs = b.observe(
                include_screenshot=bool(args.get("include_screenshot", True)),
                hwnd=args.get("hwnd"),
                max_depth=int(args.get("max_depth", 5)),
                max_elements=int(args.get("max_elements", 120)),
                annotate=bool(args.get("annotate", False)),
                image_format=fmt,
                image_quality=quality,
                image_scale=scale,
            )
            shot = obs.pop("screenshot", None)
            content: List[Dict[str, Any]] = [{"type": "text", "text": _dumps_tool_text(obs)}]
            if shot and shot.get("base64"):
                mime = shot.get("mimeType") or ("image/jpeg" if fmt in ("jpeg", "jpg") else "image/png")
                content.append({"type": "image", "data": shot["base64"], "mimeType": mime})
            return {"content": content}

        if name == "computer_screenshot":
            save_path = args.get("save_path")
            if "image_format" in args and args["image_format"] is not None:
                fmt = str(args["image_format"]).lower()
            elif isinstance(save_path, str) and save_path.lower().endswith(".png"):
                fmt = "png"
            else:
                fmt = "jpeg"
            quality = int(args.get("image_quality", 75))
            scale = float(args.get("image_scale", 1.0))
            shot = b.screenshot(
                save_path=save_path,
                include_base64=True,
                image_format=fmt,
                image_quality=quality,
                image_scale=scale,
            )
            b64 = shot.pop("base64", None)
            content = [{"type": "text", "text": _dumps_tool_text(shot)}]
            if b64:
                mime = shot.get("mimeType") or ("image/jpeg" if fmt in ("jpeg", "jpg") else "image/png")
                content.append({"type": "image", "data": b64, "mimeType": mime})
            return {"content": content}

        ui_gen = int(args["ui_generation"]) if ("ui_generation" in args and args["ui_generation"] is not None) else None
        max_out = (
            int(args["max_output_bytes"])
            if ("max_output_bytes" in args and args["max_output_bytes"] is not None)
            else None
        )

        dispatch = {
            "computer_list_windows": lambda: b.listWindows(),
            "computer_inspect_ui": lambda: b.inspectUI(
                args.get("hwnd"), int(args.get("max_depth", 5)), int(args.get("max_elements", 120))
            ),
            "computer_invoke": lambda: b.invoke(args["ref"], ui_generation=ui_gen),
            "computer_set_value": lambda: b.setValue(
                args["ref"], args["value"], bool(args.get("replace", True)), ui_generation=ui_gen
            ),
            "computer_click": lambda: b.click(int(args["x"]), int(args["y"]), args.get("button", "left")),
            "computer_double_click": lambda: b.doubleClick(int(args["x"]), int(args["y"])),
            "computer_move": lambda: b.move(int(args["x"]), int(args["y"])),
            "computer_drag": lambda: b.drag(
                int(args["x1"]), int(args["y1"]), int(args["x2"]), int(args["y2"]), int(args.get("steps", 12))
            ),
            "computer_scroll": lambda: b.scroll(
                int(args["x"]), int(args["y"]), int(args.get("delta_y", -120)), int(args.get("delta_x", 0))
            ),
            "computer_type": lambda: b.type(args["text"]),
            "computer_key": lambda: b.key(args["key"]),
            "computer_launch": lambda: b.launch(
                args["command"], args.get("args", ""), args.get("working_dir", ""), int(args.get("wait_ms", 1500))
            ),
            "computer_exec": lambda: (
                b.exec(
                    args["command"],
                    args.get("working_dir", ""),
                    int(args.get("timeout_ms", 15000)),
                    max_output_bytes=max_out,
                )
                if max_out is not None
                else b.exec(args["command"], args.get("working_dir", ""), int(args.get("timeout_ms", 15000)))
            ),
            "computer_pause": lambda: b.pause(),
            "computer_resume": lambda: b.resume(),
        }
        if name in dispatch:
            res = dispatch[name]()
            return {"content": [{"type": "text", "text": _dumps_tool_text(res)}]}

        if name == "computer_preview":
            if not isinstance(b, ChildSessionBackend):
                raise RuntimeError("computer_preview is only supported on child_session backend.")
            res = b.setPreview(
                visible=bool(args["visible"]),
                interactive=bool(args.get("interactive", False)),
                width=int(args.get("width", 960)),
                height=int(args.get("height", 600)),
            )
            return {"content": [{"type": "text", "text": _dumps_tool_text(res)}]}

        if name == "computer_upload_file":
            if not isinstance(b, (ChildSessionBackend, IsolatedSandboxBackend)):
                raise RuntimeError("computer_upload_file is only supported on child_session and sandbox backends.")
            res = b.uploadFile(args["host_path"], args.get("dest_name", ""))
            return {"content": [{"type": "text", "text": _dumps_tool_text(res)}]}

        if name == "computer_download_file":
            if not isinstance(b, (ChildSessionBackend, IsolatedSandboxBackend)):
                raise RuntimeError("computer_download_file is only supported on child_session and sandbox backends.")
            res = b.downloadFile(args["agent_path"], args["host_dest"])
            return {"content": [{"type": "text", "text": _dumps_tool_text(res)}]}

        raise ValueError(f"Unknown tool: {name}")

    def _cancel_request(self, request_id: Any) -> None:
        if not _is_valid_cancel_id(request_id):
            return
        with self._state_lock:
            ev = self._active_requests.get(request_id)
            if ev is not None:
                ev.set()

    def _validate_tools_call(self, msg: Dict[str, Any]) -> Tuple[Optional[Tuple[str, Dict[str, Any]]], Optional[Dict[str, Any]]]:
        req_id = msg.get("id")
        params = msg.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str) or not params["name"].strip():
            return None, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: 'name' string is required."},
            }
        tool_args = params.get("arguments")
        if tool_args is None:
            tool_args = {}
        elif not isinstance(tool_args, dict):
            return None, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: 'arguments' must be a JSON object."},
            }
        return (params["name"], tool_args), None

    def _execute_tool_response(
        self,
        req_id: Any,
        tool_name: str,
        tool_args: Dict[str, Any],
        *,
        expected_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        try:
            result = self._call_tool(tool_name, tool_args, expected_generation=expected_generation)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": f"Error: {exc}"}]},
            }

    def handle_message(self, msg: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(msg, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected JSON object."}}
        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")

        if has_id and not _is_valid_jsonrpc_id(req_id):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: 'id' must be a string, integer, or null."},
            }

        # JSON-RPC 2.0 notifications have no 'id' member and MUST NOT receive any response.
        if not has_id:
            if method == "notifications/cancelled":
                params = msg.get("params")
                if isinstance(params, dict):
                    self._cancel_request(params.get("requestId"))
            return None

        if isinstance(method, str) and method.startswith("notifications/"):
            if req_id is None:
                if method == "notifications/cancelled":
                    params = msg.get("params")
                    if isinstance(params, dict):
                        self._cancel_request(params.get("requestId"))
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": f"Invalid Request: notification '{method}' must not include an id."},
            }

        try:
            if method == "initialize":
                result = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                parsed, err = self._validate_tools_call(msg)
                if err is not None:
                    return err
                assert parsed is not None
                tool_name, tool_args = parsed
                return self._execute_tool_response(req_id, tool_name, tool_args)
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}

    def _write_response(self, stdout_raw: Any, is_binary: bool, resp: Dict[str, Any]) -> None:
        line = _dumps_envelope(resp) + "\n"
        with self._write_lock:
            if is_binary:
                stdout_raw.write(line.encode("utf-8"))
            else:
                stdout_raw.write(line)
            stdout_raw.flush()

    def _emit_if_not_cancelled(
        self,
        req_id: Any,
        cancel_ev: threading.Event,
        stdout_raw: Any,
        is_binary: bool,
        resp: Dict[str, Any],
    ) -> None:
        with self._state_lock:
            self._active_requests.pop(req_id, None)
            if cancel_ev.is_set():
                return
        self._write_response(stdout_raw, is_binary, resp)

    def _cleanup_lane_if_idle_locked(self, lane_key: str, lane: _SerialLane) -> None:
        if (
            not lane.queue
            and not lane.running
            and lane.pending_creates == 0
            and lane.latest_create is None
            and self._lanes.get(lane_key) is lane
        ):
            del self._lanes[lane_key]

    def _await_create_token(
        self,
        req_id: Any,
        cancel_ev: threading.Event,
        token: _CreateToken,
        computer_id: str,
    ) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
        """Wait for an admitted computer_create token; return (generation, error_resp) or (None, None) if cancelled."""
        while not token.done.wait(timeout=0.05):
            if cancel_ev.is_set():
                with self._state_lock:
                    self._active_requests.pop(req_id, None)
                return None, None
        if cancel_ev.is_set():
            with self._state_lock:
                self._active_requests.pop(req_id, None)
            return None, None
        if token.error or token.generation is None:
            err_msg = token.error or f"Preceding computer_create for '{computer_id}' failed."
            text = err_msg if err_msg.startswith("Error:") else f"Error: {err_msg}"
            return None, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": text}]},
            }
        return token.generation, None

    def _enqueue_lane_task(
        self,
        lane_key: str,
        work_pool: ThreadPoolExecutor,
        task_fn: Callable[[], None],
        futures: Set[Future],
        *,
        on_admit: Optional[Callable[[_SerialLane], None]] = None,
    ) -> bool:
        with self._state_lock:
            lane = self._lanes.get(lane_key)
            if lane is None:
                lane = _SerialLane()
                self._lanes[lane_key] = lane
            if len(lane.queue) >= _MAX_QUEUE_PER_ID:
                self._cleanup_lane_if_idle_locked(lane_key, lane)
                return False
            if on_admit is not None:
                on_admit(lane)
            lane.queue.append(task_fn)
            should_start = not lane.running
            if should_start:
                lane.running = True

        if should_start:
            def _drain() -> None:
                while True:
                    with self._state_lock:
                        if not lane.queue:
                            lane.running = False
                            self._cleanup_lane_if_idle_locked(lane_key, lane)
                            return
                        fn = lane.queue.popleft()
                    try:
                        fn()
                    except Exception:
                        pass

            fut = work_pool.submit(_drain)
            with self._state_lock:
                futures.add(fut)
            fut.add_done_callback(lambda f: self._discard_future(futures, f))
        return True

    def _discard_future(self, futures: Set[Future], fut: Future) -> None:
        with self._state_lock:
            futures.discard(fut)

    def run_stdio(self) -> None:
        stdin_bin = getattr(sys.stdin, "buffer", None)
        stdout_bin = getattr(sys.stdout, "buffer", None)
        use_binary_in = stdin_bin is not None
        use_binary_out = stdout_bin is not None
        stdin_src = stdin_bin if use_binary_in else sys.stdin
        stdout_dst = stdout_bin if use_binary_out else sys.stdout

        control_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="agy-mcp-ctrl")
        work_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="agy-mcp-work")
        active_futures: Set[Future] = set()

        try:
            for raw_line in stdin_src:
                if use_binary_in:
                    try:
                        line = raw_line.decode("utf-8").strip()
                    except UnicodeDecodeError as exc:
                        self._write_response(
                            stdout_dst,
                            use_binary_out,
                            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"UTF-8 decode error: {exc}"}},
                        )
                        continue
                else:
                    line = str(raw_line).strip()
                if not line:
                    continue

                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    self._write_response(
                        stdout_dst,
                        use_binary_out,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                    )
                    continue

                if not isinstance(msg, dict):
                    self._write_response(
                        stdout_dst,
                        use_binary_out,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected JSON object."}},
                    )
                    continue

                method = msg.get("method")
                has_id = "id" in msg
                req_id = msg.get("id")

                if has_id and not _is_valid_jsonrpc_id(req_id):
                    self._write_response(
                        stdout_dst,
                        use_binary_out,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32600, "message": "Invalid Request: 'id' must be a string, integer, or null."},
                        },
                    )
                    continue

                # Dispatch tools/call concurrently across instances & pools while preserving per-instance GUI/lifecycle FIFO order.
                if has_id and method == "tools/call":
                    parsed, err = self._validate_tools_call(msg)
                    if err is not None:
                        self._write_response(stdout_dst, use_binary_out, err)
                        continue
                    assert parsed is not None
                    tool_name, tool_args = parsed

                    cancel_ev = threading.Event()
                    with self._state_lock:
                        if req_id in self._active_requests:
                            dup_err = {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32600, "message": f"Duplicate in-flight request id: {req_id!r}"},
                            }
                            self._write_response(stdout_dst, use_binary_out, dup_err)
                            continue
                        self._active_requests[req_id] = cancel_ev

                    cid = str(tool_args.get("computer_id") or "default")
                    if tool_name in _ORDERED_INSTANCE_TOOLS:
                        # Bind GUI tools to any queued computer_create token, or pin the active generation at admission.
                        is_create = tool_name == "computer_create"
                        own_create_token: Optional[_CreateToken] = _CreateToken() if is_create else None
                        admit_binding: Dict[str, Any] = {"token": None, "gen": None}

                        def _on_admit_ordered(
                            lane: _SerialLane,
                            _is_create: bool = is_create,
                            _own_token: Optional[_CreateToken] = own_create_token,
                            _name: str = tool_name,
                            _cid: str = cid,
                            _binding: Dict[str, Any] = admit_binding,
                        ) -> None:
                            if _is_create:
                                lane.latest_create = _own_token
                                lane.pending_creates += 1
                            elif _name in _GUI_PINNED_TOOLS:
                                if lane.latest_create is not None:
                                    _binding["token"] = lane.latest_create
                                else:
                                    try:
                                        _binding["gen"] = self.manager.get_record_generation(_cid)
                                    except Exception:
                                        _binding["gen"] = None

                        def _run_ordered(
                            _req_id: Any = req_id,
                            _name: str = tool_name,
                            _args: Dict[str, Any] = tool_args,
                            _ev: threading.Event = cancel_ev,
                            _binding: Dict[str, Any] = admit_binding,
                            _is_create: bool = is_create,
                            _own_token: Optional[_CreateToken] = own_create_token,
                            _cid: str = cid,
                        ) -> None:
                            try:
                                if _ev.is_set():
                                    with self._state_lock:
                                        self._active_requests.pop(_req_id, None)
                                    if _is_create and _own_token is not None:
                                        _own_token.error = f"computer_create for '{_cid}' was cancelled."
                                        _own_token.done.set()
                                    return

                                if _is_create and _own_token is not None:
                                    resp = self._execute_tool_response(_req_id, _name, _args)
                                    result = resp.get("result")
                                    if isinstance(result, dict) and result.get("isError"):
                                        err_text = f"computer_create for '{_cid}' failed."
                                        content = result.get("content")
                                        if isinstance(content, list) and content and isinstance(content[0], dict):
                                            err_text = str(content[0].get("text") or err_text)
                                        _own_token.error = err_text
                                    else:
                                        try:
                                            _own_token.generation = self.manager.get_record_generation(_cid)
                                        except Exception as exc:
                                            _own_token.error = f"Error resolving generation for '{_cid}': {exc}"
                                        if _own_token.generation is None and _own_token.error is None:
                                            _own_token.error = (
                                                f"computer_create for '{_cid}' completed without an active generation."
                                            )
                                    _own_token.done.set()
                                    self._emit_if_not_cancelled(_req_id, _ev, stdout_dst, use_binary_out, resp)
                                    return

                                _gen: Optional[int] = _binding["gen"]
                                _bound_token: Optional[_CreateToken] = _binding["token"]
                                if _bound_token is not None:
                                    _gen, err_resp = self._await_create_token(_req_id, _ev, _bound_token, _cid)
                                    if err_resp is not None:
                                        self._emit_if_not_cancelled(_req_id, _ev, stdout_dst, use_binary_out, err_resp)
                                        return
                                    if _gen is None:
                                        return

                                resp = self._execute_tool_response(_req_id, _name, _args, expected_generation=_gen)
                                self._emit_if_not_cancelled(_req_id, _ev, stdout_dst, use_binary_out, resp)
                            finally:
                                if _is_create:
                                    if _own_token is not None and not _own_token.done.is_set():
                                        _own_token.error = (
                                            _own_token.error or f"computer_create for '{_cid}' did not complete."
                                        )
                                        _own_token.done.set()
                                    with self._state_lock:
                                        ln = self._lanes.get(_cid)
                                        if ln is not None:
                                            if ln.pending_creates > 0:
                                                ln.pending_creates -= 1
                                            if ln.latest_create is _own_token:
                                                ln.latest_create = None
                                            self._cleanup_lane_if_idle_locked(_cid, ln)

                        enqueued = self._enqueue_lane_task(
                            cid,
                            work_pool,
                            _run_ordered,
                            active_futures,
                            on_admit=_on_admit_ordered,
                        )
                        if not enqueued:
                            with self._state_lock:
                                self._active_requests.pop(req_id, None)
                                ln = self._lanes.get(cid)
                                if ln is not None:
                                    self._cleanup_lane_if_idle_locked(cid, ln)
                            self._write_response(
                                stdout_dst,
                                use_binary_out,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "result": {
                                        "isError": True,
                                        "content": [{"type": "text", "text": f"Error: queue full for computer_id='{cid}'"}],
                                    },
                                },
                            )
                    else:
                        pool = control_pool if tool_name in _CONTROL_TOOLS else work_pool
                        parallel_token: Optional[_CreateToken] = None
                        parallel_gen: Optional[int] = None
                        if tool_name in _GENERATION_PINNED_PARALLEL_TOOLS:
                            with self._state_lock:
                                lane_ref = self._lanes.get(cid)
                                if lane_ref is not None and lane_ref.latest_create is not None:
                                    parallel_token = lane_ref.latest_create
                                else:
                                    try:
                                        parallel_gen = self.manager.get_record_generation(cid)
                                    except Exception:
                                        parallel_gen = None

                        def _run_parallel(
                            _req_id: Any = req_id,
                            _name: str = tool_name,
                            _args: Dict[str, Any] = tool_args,
                            _ev: threading.Event = cancel_ev,
                            _token: Optional[_CreateToken] = parallel_token,
                            _gen: Optional[int] = parallel_gen,
                            _cid: str = cid,
                        ) -> None:
                            if _ev.is_set():
                                with self._state_lock:
                                    self._active_requests.pop(_req_id, None)
                                return
                            if _token is not None:
                                _gen, err_resp = self._await_create_token(_req_id, _ev, _token, _cid)
                                if err_resp is not None:
                                    self._emit_if_not_cancelled(_req_id, _ev, stdout_dst, use_binary_out, err_resp)
                                    return
                                if _gen is None:
                                    return
                            resp = self._execute_tool_response(_req_id, _name, _args, expected_generation=_gen)
                            self._emit_if_not_cancelled(_req_id, _ev, stdout_dst, use_binary_out, resp)

                        fut = pool.submit(_run_parallel)
                        with self._state_lock:
                            active_futures.add(fut)
                        fut.add_done_callback(lambda f: self._discard_future(active_futures, f))
                    continue

                resp = self.handle_message(msg)
                if resp is not None:
                    self._write_response(stdout_dst, use_binary_out, resp)
        finally:
            # Wait for admitted requests to finish before shutting down pools and tearing down sessions.
            control_pool.shutdown(wait=True)
            work_pool.shutdown(wait=True)
            self.manager.close(logoff_all=True)


def main() -> None:
    McpComputerServer().run_stdio()


if __name__ == "__main__":
    main()
