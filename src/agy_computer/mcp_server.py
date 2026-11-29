"""Standard MCP (Model Context Protocol, JSON-RPC 2.0 over stdio) server for Antigravity Computer Use.

Zero external pip dependencies — pure Python stdlib.
Exposes the unified ComputerBackend tools to Antigravity without leaking underlying session mechanics.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional

from .backend import ComputerBackend
from .child_session_backend import ChildSessionBackend
from .hidden_desktop_backend import HiddenDesktopBackend
from .manager import ComputerManager
from .sandbox_backend import IsolatedSandboxBackend

SERVER_NAME = "agy-windows-computer"
SERVER_VERSION = "0.2.0"
PROTOCOL_VERSION = "2024-11-05"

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
        "description": "Create and start an isolated Windows virtual desktop for Computer Use (does not disturb host mouse/keyboard/focus).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "backend": {
                    "type": "string",
                    "enum": ["child_session", "hidden_desktop", "sandbox"],
                    "default": "child_session",
                    "description": "child_session = full isolated Windows Session (SendInput/UIA/Menus/GPU, zero-SYSTEM); hidden_desktop = instant <50ms CreateDesktopW; sandbox = zero-Child-Session headless Windows AppContainer + JobObject lightweight isolation.",
                },
                "width": {"type": "integer", "default": 1280},
                "height": {"type": "integer", "default": 800},
                "keep_session_alive": {
                    "type": "boolean",
                    "default": False,
                    "description": "Keep Child Session alive on destroy for ~1s warm reconnect across tasks.",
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
        "description": "Observe current desktop state: open windows + UI Automation semantic tree (with short refs e1..eN) + screenshot image. Set annotate=true for Set-of-Mark numbered bounding boxes matching UIA refs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_screenshot": {"type": "boolean", "default": True},
                "annotate": {"type": "boolean", "default": False, "description": "Overlay numbered Set-of-Mark UIA ref boxes (e1..eN) onto the screenshot."},
                "hwnd": {"type": "string", "description": "Optional window handle hex (e.g. '0x1234'); defaults to foreground window."},
                "max_depth": {"type": "integer", "default": 5},
                "max_elements": {"type": "integer", "default": 120},
            },
        },
    },
    {
        "name": "computer_screenshot",
        "description": "Capture a screenshot of the isolated desktop.",
        "inputSchema": {
            "type": "object",
            "properties": {"save_path": {"type": "string"}},
        },
    },
    {
        "name": "computer_list_windows",
        "description": "List visible windows inside the isolated desktop.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "computer_inspect_ui",
        "description": "Inspect the UI Automation semantic tree for the foreground or specified window, returning ref IDs (e1..eN).",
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
        "description": "Invoke a UI element by its ref ID from observe/inspectUI (uses UIA Invoke/ExpandCollapse/Toggle/Select first, coordinate click fallback).",
        "inputSchema": {
            "type": "object",
            "properties": {"ref": {"type": "string"}},
            "required": ["ref"],
        },
    },
    {
        "name": "computer_set_value",
        "description": "Set text on a UI element by ref ID (uses UIA ValuePattern first, focus+type fallback).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "value": {"type": "string"},
                "replace": {"type": "boolean", "default": True},
            },
            "required": ["ref", "value"],
        },
    },
    {
        "name": "computer_click",
        "description": "Click at screen coordinates (x, y) inside the isolated desktop.",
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
        "inputSchema": {
            "type": "object",
            "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}},
            "required": ["x", "y"],
        },
    },
    {
        "name": "computer_move",
        "description": "Move mouse cursor to (x, y) inside the isolated desktop.",
        "inputSchema": {
            "type": "object",
            "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}},
            "required": ["x", "y"],
        },
    },
    {
        "name": "computer_drag",
        "description": "Drag mouse from (x1, y1) to (x2, y2).",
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
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "computer_key",
        "description": "Send a key or hotkey combo (e.g. 'Enter', 'Tab', 'Escape', 'Ctrl+S', 'Alt+F4').",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
    {
        "name": "computer_launch",
        "description": "Launch a GUI application inside the isolated desktop (e.g. 'notepad.exe').",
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
        "description": "Run a shell command inside the isolated desktop and return exitCode, stdout, stderr.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "working_dir": {"type": "string", "default": ""},
                "timeout_ms": {"type": "integer", "default": 15000},
            },
            "required": ["command"],
        },
    },
    {
        "name": "computer_pause",
        "description": "Pause agent input actions on the isolated desktop.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "computer_resume",
        "description": "Resume agent input actions on the isolated desktop.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "computer_preview",
        "description": "Show/hide live preview window with control bar (Pause/Resume, Take Control/Return to AGY, Hide) for ChildSessionBackend.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "visible": {"type": "boolean"},
                "interactive": {"type": "boolean", "default": False, "description": "true = Human Take Control (auto-pauses agent); false = Watch-Only."},
                "width": {"type": "integer", "default": 960},
                "height": {"type": "integer", "default": 600},
            },
            "required": ["visible"],
        },
    },
    {
        "name": "computer_status",
        "description": "Query live session, preview window, human Take Control, and agent pause status.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "computer_upload_file",
        "description": "Copy a file from host into the isolated desktop's ACL-scoped shared workspace.",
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
        "description": "Copy a file from the isolated desktop workspace back to host_dest.",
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
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "computer_reclaim",
        "description": "Trigger idle/low-memory Child Session reclamation (logs off idle sessions to free ~1.5 GB RAM while preserving user Profile).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "force_low_memory": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, immediately reclaim any idle Child Session regardless of threshold.",
                }
            },
        },
    },
]


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


class McpComputerServer:
    def __init__(self, manager: Optional[ComputerManager] = None):
        self.manager = manager or ComputerManager(
            max_active_child_sessions=1,
            idle_timeout_sec=_env_float("AGY_IDLE_TIMEOUT_SEC", 300.0),
            low_memory_threshold_mb=_env_float("AGY_LOW_MEMORY_MB", 1536.0),
            low_memory_idle_sec=_env_float("AGY_LOW_MEMORY_IDLE_SEC", 15.0),
            min_session_age_sec=_env_float("AGY_MIN_SESSION_AGE_SEC", 15.0),
            logoff_timeout_sec=_env_float("AGY_LOGOFF_TIMEOUT_SEC", 20.0),
            reaper_interval_sec=_env_float("AGY_REAPER_INTERVAL_SEC", 5.0),
        )

    @property
    def backend(self) -> Optional[ComputerBackend]:
        """Backward-compatible accessor for the default computer instance."""
        try:
            return self.manager.get("default")
        except RuntimeError:
            return None

    def _require(self, computer_id: str = "default") -> ComputerBackend:
        return self.manager.get(computer_id)

    def _call_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "computer_list":
            res = self.manager.list_computers()
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]}

        if name == "computer_reclaim":
            res = self.manager.reclaim_idle(force_low_memory=bool(args.get("force_low_memory", False)))
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]}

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
            if "memory_limit_mb" in args and args["memory_limit_mb"] is not None:
                create_kwargs["memory_limit_mb"] = int(args["memory_limit_mb"])
            if "max_processes" in args and args["max_processes"] is not None:
                create_kwargs["max_processes"] = int(args["max_processes"])
            if "allow_network" in args and args["allow_network"] is not None:
                create_kwargs["allow_network"] = bool(args["allow_network"])
            if "allow_loopback" in args and args["allow_loopback"] is not None:
                create_kwargs["allow_loopback"] = bool(args["allow_loopback"])
            res = self.manager.create(
                computer_id=computer_id,
                backend=kind,
                conflict_policy=conflict_policy,
                **create_kwargs,
            )
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]}

        if name == "computer_destroy":
            logoff = bool(args["logoff"]) if "logoff" in args and args["logoff"] is not None else None
            res = self.manager.destroy(computer_id=computer_id, logoff=logoff)
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

        b = self._require(computer_id)

        if name == "computer_observe":
            obs = b.observe(
                include_screenshot=bool(args.get("include_screenshot", True)),
                hwnd=args.get("hwnd"),
                max_depth=int(args.get("max_depth", 5)),
                max_elements=int(args.get("max_elements", 120)),
                annotate=bool(args.get("annotate", False)),
            )
            shot = obs.pop("screenshot", None)
            content: List[Dict[str, Any]] = [
                {"type": "text", "text": json.dumps(obs, ensure_ascii=False, indent=2)}
            ]
            if shot and shot.get("base64"):
                content.append({"type": "image", "data": shot["base64"], "mimeType": "image/png"})
            return {"content": content}

        if name == "computer_screenshot":
            shot = b.screenshot(save_path=args.get("save_path"), include_base64=True)
            b64 = shot.pop("base64", None)
            content = [{"type": "text", "text": json.dumps(shot, ensure_ascii=False)}]
            if b64:
                content.append({"type": "image", "data": b64, "mimeType": "image/png"})
            return {"content": content}

        dispatch = {
            "computer_list_windows": lambda: b.listWindows(),
            "computer_inspect_ui": lambda: b.inspectUI(args.get("hwnd"), int(args.get("max_depth", 5)), int(args.get("max_elements", 120))),
            "computer_invoke": lambda: b.invoke(args["ref"]),
            "computer_set_value": lambda: b.setValue(args["ref"], args["value"], bool(args.get("replace", True))),
            "computer_click": lambda: b.click(int(args["x"]), int(args["y"]), args.get("button", "left")),
            "computer_double_click": lambda: b.doubleClick(int(args["x"]), int(args["y"])),
            "computer_move": lambda: b.move(int(args["x"]), int(args["y"])),
            "computer_drag": lambda: b.drag(int(args["x1"]), int(args["y1"]), int(args["x2"]), int(args["y2"]), int(args.get("steps", 12))),
            "computer_scroll": lambda: b.scroll(int(args["x"]), int(args["y"]), int(args.get("delta_y", -120)), int(args.get("delta_x", 0))),
            "computer_type": lambda: b.type(args["text"]),
            "computer_key": lambda: b.key(args["key"]),
            "computer_launch": lambda: b.launch(args["command"], args.get("args", ""), args.get("working_dir", ""), int(args.get("wait_ms", 1500))),
            "computer_exec": lambda: b.exec(args["command"], args.get("working_dir", ""), int(args.get("timeout_ms", 15000))),
            "computer_pause": lambda: b.pause(),
            "computer_resume": lambda: b.resume(),
        }
        if name in dispatch:
            res = dispatch[name]()
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]}

        if name == "computer_preview":
            if not isinstance(b, ChildSessionBackend):
                raise RuntimeError("computer_preview is only supported on child_session backend.")
            res = b.setPreview(
                visible=bool(args["visible"]),
                interactive=bool(args.get("interactive", False)),
                width=int(args.get("width", 960)),
                height=int(args.get("height", 600)),
            )
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

        if name == "computer_status":
            if isinstance(b, (ChildSessionBackend, IsolatedSandboxBackend)):
                res = b.getStatus()
            else:
                res = b._require_rpc().call("ping")
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

        if name == "computer_upload_file":
            if not isinstance(b, (ChildSessionBackend, IsolatedSandboxBackend)):
                raise RuntimeError("computer_upload_file is only supported on child_session and sandbox backends.")
            res = b.uploadFile(args["host_path"], args.get("dest_name", ""))
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

        if name == "computer_download_file":
            if not isinstance(b, (ChildSessionBackend, IsolatedSandboxBackend)):
                raise RuntimeError("computer_download_file is only supported on child_session and sandbox backends.")
            res = b.downloadFile(args["agent_path"], args["host_dest"])
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

        raise ValueError(f"Unknown tool: {name}")

    def handle_message(self, msg: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(msg, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected JSON object."}}
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "notifications/initialized":
            return None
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
                params = msg.get("params")
                if not isinstance(params, dict) or not isinstance(params.get("name"), str) or not params["name"].strip():
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "Invalid params: 'name' string is required."},
                    }
                tool_args = params.get("arguments")
                if tool_args is None:
                    tool_args = {}
                elif not isinstance(tool_args, dict):
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "Invalid params: 'arguments' must be a JSON object."},
                    }
                result = self._call_tool(params["name"], tool_args)
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            if method == "tools/call":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": f"Error: {exc}"}]},
                }
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}

    def run_stdio(self) -> None:
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    err_resp = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                    sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                    sys.stdout.flush()
                    continue
                resp = self.handle_message(msg)
                if resp is not None:
                    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                    sys.stdout.flush()
        finally:
            self.manager.close(logoff_all=True)


def main() -> None:
    McpComputerServer().run_stdio()


if __name__ == "__main__":
    main()
