"""CI-safe regression tests for MCP tool annotations, static AST schema, and all 25 tools/call dispatch paths."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import sys
import time
import unittest
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agy_computer import (
    ChildSessionBackend,
    ComputerBackend,
    ComputerManager,
    IsolatedSandboxBackend,
)
from agy_computer.mcp_server import McpComputerServer, TOOLS

ANNOTATION_KEYS = frozenset({"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"})

EXPECTED_ANNOTATIONS: Dict[str, Dict[str, bool]] = {
    "computer_create": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "computer_destroy": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    "computer_observe": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "computer_screenshot": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "computer_list_windows": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "computer_inspect_ui": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "computer_invoke": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "computer_set_value": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "computer_click": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "computer_double_click": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "computer_move": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    "computer_drag": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "computer_scroll": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    "computer_type": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "computer_key": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "computer_launch": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "computer_exec": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "computer_pause": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "computer_resume": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "computer_preview": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "computer_status": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "computer_upload_file": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
    "computer_download_file": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
    "computer_list": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "computer_reclaim": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
}


class _RecordingMixin:
    """Shared recording stub implementing all ComputerBackend + preview/file methods without native Windows calls."""

    def _init_recording(self, computer_id: str = "default", **kwargs: Any) -> None:
        self.computer_id = computer_id
        self.init_kwargs = dict(kwargs)
        self.keep_session_alive = bool(kwargs.get("keep_session_alive", False))
        self.calls: List[Tuple[str, Tuple[Any, ...], Dict[str, Any]]] = []
        self.touch_count = 0
        self._paused = False
        self._last_activity = time.monotonic()
        self.workspace_dir = Path(f"agy_ci_rec_{computer_id}")

    def _record(self, method: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((method, args, kwargs))

    def last_call(self, method: str) -> Tuple[Tuple[Any, ...], Dict[str, Any]]:
        for name, args, kwargs in reversed(self.calls):
            if name == method:
                return args, kwargs
        raise AssertionError(f"Method {method!r} was never called; calls={[c[0] for c in self.calls]}")

    def get_activity_snapshot(self) -> Dict[str, Any]:
        now = time.monotonic()
        return {
            "inFlight": 0,
            "idleSeconds": round(max(0.0, now - self._last_activity), 3),
            "lastActivityMonotonic": self._last_activity,
        }

    def touch_activity(self) -> None:
        self.touch_count += 1
        self._last_activity = time.monotonic()

    def get_reclaim_guard(self) -> Dict[str, Any]:
        return {
            "protected": False,
            "reason": None,
            "connected": True,
            "interactive": False,
            "previewVisible": False,
            "agentPaused": self._paused,
            "activeExecCount": 0,
            "activeInputs": 0,
            "lastInputIdleSec": None,
        }

    def create(self) -> Dict[str, Any]:
        self._record("create")
        self.touch_activity()
        return {"ok": True, "computerId": self.computer_id, "kwargs": self.init_kwargs}

    def destroy(self, logoff: Optional[bool] = None, abort_if_takeover: bool = False) -> Dict[str, Any]:
        self._record("destroy", logoff=logoff, abort_if_takeover=abort_if_takeover)
        return {"ok": True, "computerId": self.computer_id, "logoff": logoff}

    def getStatus(self) -> Dict[str, Any]:
        self._record("getStatus")
        return {"ok": True, "computerId": self.computer_id, "paused": self._paused}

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
        self._record(
            "observe",
            include_screenshot=include_screenshot,
            save_path=save_path,
            hwnd=hwnd,
            max_depth=max_depth,
            max_elements=max_elements,
            annotate=annotate,
            image_format=image_format,
            image_quality=image_quality,
            image_scale=image_scale,
        )
        res: Dict[str, Any] = {"uiGeneration": 9, "windows": [{"title": "Demo"}], "ui": {"elements": []}}
        if include_screenshot:
            mime = "image/jpeg" if image_format in ("jpeg", "jpg") else "image/png"
            res["screenshot"] = {"format": image_format, "mimeType": mime, "base64": "T0JT"}
        return res

    def screenshot(
        self,
        save_path: Optional[str] = None,
        include_base64: bool = True,
        image_format: str = "png",
        image_quality: int = 75,
        image_scale: float = 1.0,
    ) -> Dict[str, Any]:
        self._record(
            "screenshot",
            save_path=save_path,
            include_base64=include_base64,
            image_format=image_format,
            image_quality=image_quality,
            image_scale=image_scale,
        )
        mime = "image/jpeg" if image_format in ("jpeg", "jpg") else "image/png"
        return {
            "width": 1280,
            "height": 800,
            "format": image_format,
            "mimeType": mime,
            "savePath": save_path,
            "base64": "U0hPVA==" if include_base64 else None,
        }

    def listWindows(self) -> List[Dict[str, Any]]:
        self._record("listWindows")
        return [{"hwnd": "0x1001", "title": "Notepad"}]

    def inspectUI(self, hwnd: Optional[str] = None, max_depth: int = 5, max_elements: int = 120) -> Dict[str, Any]:
        self._record("inspectUI", hwnd, max_depth, max_elements)
        return {"uiGeneration": 9, "hwnd": hwnd, "maxDepth": max_depth, "maxElements": max_elements, "elements": []}

    def invoke(self, ref: str, ui_generation: Optional[int] = None) -> Dict[str, Any]:
        self._record("invoke", ref, ui_generation=ui_generation)
        return {"ok": True, "ref": ref, "uiGeneration": ui_generation}

    def setValue(
        self, ref: str, value: str, replace: bool = True, ui_generation: Optional[int] = None
    ) -> Dict[str, Any]:
        self._record("setValue", ref, value, replace, ui_generation=ui_generation)
        return {"ok": True, "ref": ref, "value": value, "replace": replace, "uiGeneration": ui_generation}

    def click(self, x: int, y: int, button: str = "left") -> Dict[str, Any]:
        self._record("click", x, y, button)
        return {"ok": True, "x": x, "y": y, "button": button}

    def doubleClick(self, x: int, y: int) -> Dict[str, Any]:
        self._record("doubleClick", x, y)
        return {"ok": True, "x": x, "y": y}

    def move(self, x: int, y: int) -> Dict[str, Any]:
        self._record("move", x, y)
        return {"ok": True, "x": x, "y": y}

    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> Dict[str, Any]:
        self._record("drag", x1, y1, x2, y2, steps)
        return {"ok": True, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "steps": steps}

    def scroll(self, x: int, y: int, delta_y: int = -120, delta_x: int = 0) -> Dict[str, Any]:
        self._record("scroll", x, y, delta_y, delta_x)
        return {"ok": True, "x": x, "y": y, "deltaY": delta_y, "deltaX": delta_x}

    def type(self, text: str) -> Dict[str, Any]:
        self._record("type", text)
        return {"ok": True, "text": text}

    def key(self, key: str) -> Dict[str, Any]:
        self._record("key", key)
        return {"ok": True, "key": key}

    def launch(self, command: str, args: str = "", working_dir: str = "", wait_ms: int = 1500) -> Dict[str, Any]:
        self._record("launch", command, args, working_dir, wait_ms)
        return {"ok": True, "command": command, "args": args, "workingDir": working_dir, "waitMs": wait_ms}

    def exec(self, command: str, working_dir: str = "", timeout_ms: int = 15000, **kwargs: Any) -> Dict[str, Any]:
        self._record("exec", command, working_dir, timeout_ms, **kwargs)
        return {"exitCode": 0, "stdout": f"ran:{command}", "stderr": "", "timedOut": False}

    def pause(self) -> Dict[str, Any]:
        self._record("pause")
        self._paused = True
        return {"paused": True}

    def resume(self) -> Dict[str, Any]:
        self._record("resume")
        self._paused = False
        return {"paused": False}

    def setPreview(
        self, visible: bool, interactive: bool = False, width: int = 960, height: int = 600
    ) -> Dict[str, Any]:
        self._record("setPreview", visible=visible, interactive=interactive, width=width, height=height)
        return {"ok": True, "visible": visible, "interactive": interactive, "width": width, "height": height}

    def uploadFile(self, host_path: str, dest_name: str = "") -> Dict[str, Any]:
        self._record("uploadFile", host_path, dest_name)
        return {"ok": True, "hostPath": host_path, "destName": dest_name}

    def downloadFile(self, agent_path: str, host_dest: str) -> Dict[str, Any]:
        self._record("downloadFile", agent_path, host_dest)
        return {"ok": True, "agentPath": agent_path, "hostDest": host_dest}


class _RecordingBackend(_RecordingMixin, ComputerBackend):
    def __init__(self, computer_id: str = "default", **kwargs: Any) -> None:
        self._init_recording(computer_id, **kwargs)


class _FakeChildSessionBackend(_RecordingMixin, ChildSessionBackend):
    def __init__(self, computer_id: str = "default", **kwargs: Any) -> None:
        self.username = "agy_ci_fake_user"
        self._init_recording(computer_id, **kwargs)


class _FakeSandboxBackend(_RecordingMixin, IsolatedSandboxBackend):
    def __init__(self, computer_id: str = "default", **kwargs: Any) -> None:
        self._init_recording(computer_id, **kwargs)


def _new_server(holder: Optional[Dict[str, _RecordingMixin]] = None) -> Tuple[ComputerManager, McpComputerServer]:
    mgr = ComputerManager(
        idle_timeout_sec=300.0,
        reaper_interval_sec=0.0,
        memory_provider=lambda: {"availPhysMb": 8192.0, "totalPhysMb": 16384.0},
        cleanup_orphan_sandboxes=False,
    )

    def _make(cls: type) -> Callable[..., Any]:
        def _factory(**kw: Any) -> Any:
            inst = cls(**kw)
            if holder is not None:
                holder[kw["computer_id"]] = inst
            return inst

        return _factory

    mgr.register_backend_type("fake", _make(_RecordingBackend), consumes_child_session_slot=False, reclaim_on_idle=True)
    mgr.register_backend_type(
        "child_session", _make(_FakeChildSessionBackend), consumes_child_session_slot=False, reclaim_on_idle=True
    )
    mgr.register_backend_type(
        "sandbox", _make(_FakeSandboxBackend), consumes_child_session_slot=False, reclaim_on_idle=False
    )
    return mgr, McpComputerServer(manager=mgr)


def _call(srv: McpComputerServer, req_id: int, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    resp = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments if arguments is not None else {}},
        }
    )
    assert resp is not None
    return resp


class TestMcpToolAnnotationsAndSchema(unittest.TestCase):
    def setUp(self) -> None:
        self.mgr, self.srv = _new_server()

    def tearDown(self) -> None:
        self.mgr.close(logoff_all=True)

    def test_tools_list_annotations_and_roundtrip(self) -> None:
        resp = self.srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        self.assertIsNotNone(resp)
        assert resp is not None
        tools = resp["result"]["tools"]
        self.assertEqual(len(tools), 25)

        names = [t["name"] for t in tools]
        self.assertEqual(len(set(names)), 25)
        self.assertEqual(set(names), set(EXPECTED_ANNOTATIONS.keys()))

        for tool in tools:
            name = tool["name"]
            ann = tool.get("annotations")
            self.assertIsInstance(ann, dict, f"{name} missing annotations dict")
            assert isinstance(ann, dict)
            self.assertEqual(set(ann.keys()), ANNOTATION_KEYS, f"{name} annotation keys mismatch")
            for k, v in ann.items():
                self.assertIs(type(v), bool, f"{name}.annotations[{k!r}] must be strict bool, got {type(v)}")
            if ann["readOnlyHint"]:
                self.assertFalse(ann["destructiveHint"], f"{name}: readOnlyHint=True implies destructiveHint=False")
            self.assertEqual(ann, EXPECTED_ANNOTATIONS[name], f"{name} annotations mismatch")

        # JSON serialization round-trip preserves strict booleans
        roundtripped = json.loads(json.dumps(resp))["result"]["tools"]
        for tool in roundtripped:
            for k, v in tool["annotations"].items():
                self.assertIs(type(v), bool)
            self.assertEqual(tool["annotations"], EXPECTED_ANNOTATIONS[tool["name"]])

    def test_computer_id_schema_injection(self) -> None:
        self.assertEqual(len(TOOLS), 25)
        no_id_tools = {"computer_list", "computer_reclaim"}
        for tool in TOOLS:
            name = tool["name"]
            props = tool["inputSchema"]["properties"]
            if name in no_id_tools:
                self.assertNotIn("computer_id", props, f"{name} must not inject computer_id")
            else:
                self.assertIn("computer_id", props, f"{name} must inject computer_id")
                self.assertEqual(props["computer_id"]["default"], "default")


class TestMcpStaticSourceAnnotations(unittest.TestCase):
    def test_ast_all_25_tool_literals_declare_inline_boolean_annotations(self) -> None:
        mcp_path = ROOT / "src" / "agy_computer" / "mcp_server.py"
        tree = ast.parse(mcp_path.read_text(encoding="utf-8"), filename=str(mcp_path))

        base_list: Optional[ast.List] = None
        tools_list: Optional[ast.List] = None
        for node in tree.body:
            target_id: Optional[str] = None
            val: Optional[ast.expr] = None
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                target_id = node.target.id
                val = node.value
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                target_id = node.targets[0].id
                val = node.value
            if target_id == "_BASE_TOOLS" and isinstance(val, ast.List):
                base_list = val
            elif target_id == "TOOLS" and isinstance(val, ast.List):
                tools_list = val

        self.assertIsNotNone(base_list, "_BASE_TOOLS list literal not found in mcp_server.py")
        self.assertIsNotNone(tools_list, "TOOLS list literal not found in mcp_server.py")
        assert base_list is not None and tools_list is not None

        tool_dicts: List[ast.Dict] = [elt for elt in base_list.elts if isinstance(elt, ast.Dict)]
        self.assertEqual(len(tool_dicts), 23, "Expected 23 inline dict literals in _BASE_TOOLS")

        trailing_dicts = [elt for elt in tools_list.elts if isinstance(elt, ast.Dict)]
        self.assertEqual(len(trailing_dicts), 2, "Expected 2 inline dict literals in TOOLS")
        tool_dicts.extend(trailing_dicts)

        seen_names: List[str] = []
        for d in tool_dicts:
            kv: Dict[str, ast.expr] = {}
            for k_node, v_node in zip(d.keys, d.values):
                if isinstance(k_node, ast.Constant) and isinstance(k_node.value, str):
                    kv[k_node.value] = v_node

            name_node = kv.get("name")
            self.assertIsInstance(name_node, ast.Constant)
            assert isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)
            tool_name = name_node.value
            seen_names.append(tool_name)

            ann_node = kv.get("annotations")
            self.assertIsInstance(ann_node, ast.Dict, f"{tool_name} must inline-declare annotations dict")
            assert isinstance(ann_node, ast.Dict)
            ann_parsed: Dict[str, bool] = {}
            for ak, av in zip(ann_node.keys, ann_node.values):
                self.assertIsInstance(ak, ast.Constant)
                self.assertIsInstance(av, ast.Constant)
                assert isinstance(ak, ast.Constant) and isinstance(av, ast.Constant)
                self.assertIsInstance(ak.value, str)
                self.assertIs(type(av.value), bool, f"{tool_name}.{ak.value} must be literal bool")
                ann_parsed[ak.value] = av.value

            self.assertEqual(set(ann_parsed.keys()), ANNOTATION_KEYS)
            self.assertEqual(ann_parsed, EXPECTED_ANNOTATIONS[tool_name])

        self.assertEqual(set(seen_names), set(EXPECTED_ANNOTATIONS.keys()))


class TestMcpAll25ToolsDispatch(unittest.TestCase):
    def setUp(self) -> None:
        self.holder: Dict[str, _RecordingMixin] = {}
        self.mgr, self.srv = _new_server(self.holder)

    def tearDown(self) -> None:
        self.mgr.close(logoff_all=True)

    def _create_fake(self, cid: str = "default", backend: str = "fake") -> _RecordingMixin:
        r = _call(self.srv, 1, "computer_create", {"computer_id": cid, "backend": backend})
        self.assertFalse(r["result"].get("isError"), r)
        return self.holder[cid]

    def test_lifecycle_and_control_tools(self) -> None:
        r_create = _call(
            self.srv,
            1,
            "computer_create",
            {
                "computer_id": "inst1",
                "backend": "fake",
                "width": 1440,
                "height": 900,
                "keep_session_alive": True,
                "conflict_policy": "evict_idle",
            },
        )
        self.assertFalse(r_create["result"].get("isError"), r_create)
        b = self.holder["inst1"]
        self.assertEqual(b.init_kwargs["width"], 1440)
        self.assertEqual(b.init_kwargs["height"], 900)
        self.assertTrue(b.init_kwargs["keep_session_alive"])

        r_list = _call(self.srv, 2, "computer_list")
        list_data = json.loads(r_list["result"]["content"][0]["text"])
        self.assertEqual([c["computerId"] for c in list_data["computers"]], ["inst1"])

        # computer_status must be passive (does NOT bump touch_count or lastActivityMonotonic)
        touches_before = b.touch_count
        act_before = self.mgr._records["inst1"].last_activity_monotonic
        r_status = _call(self.srv, 3, "computer_status", {"computer_id": "inst1"})
        self.assertFalse(r_status["result"].get("isError"))
        b.last_call("getStatus")
        self.assertEqual(
            json.loads(r_status["result"]["content"][0]["text"]),
            {"ok": True, "computerId": "inst1", "paused": False},
        )
        self.assertEqual(b.touch_count, touches_before)
        self.assertEqual(self.mgr._records["inst1"].last_activity_monotonic, act_before)

        r_pause = _call(self.srv, 4, "computer_pause", {"computer_id": "inst1"})
        self.assertTrue(json.loads(r_pause["result"]["content"][0]["text"])["paused"])

        r_resume = _call(self.srv, 5, "computer_resume", {"computer_id": "inst1"})
        self.assertFalse(json.loads(r_resume["result"]["content"][0]["text"])["paused"])

        b_idle = self._create_fake("idle1", "fake")
        self.mgr._records["idle1"].ready_at_monotonic -= 600.0
        self.mgr._records["idle1"].last_activity_monotonic -= 600.0
        b_idle._last_activity -= 600.0
        r_reclaim = _call(self.srv, 6, "computer_reclaim", {"force_low_memory": True})
        self.assertFalse(r_reclaim["result"].get("isError"))
        reclaim_data = json.loads(r_reclaim["result"]["content"][0]["text"])
        self.assertIn("idle1", [r["computerId"] for r in reclaim_data["reclaimed"]])
        b_idle.last_call("destroy")
        r_list_reclaimed = _call(self.srv, 60, "computer_list")
        list_reclaimed = json.loads(r_list_reclaimed["result"]["content"][0]["text"])
        idle_entry = next(c for c in list_reclaimed["computers"] if c["computerId"] == "idle1")
        self.assertEqual(idle_entry["state"], "stopped")
        self.assertEqual(idle_entry["reclaimCount"], 1)

        r_destroy = _call(self.srv, 7, "computer_destroy", {"computer_id": "inst1", "logoff": False})
        self.assertFalse(r_destroy["result"].get("isError"))
        b.last_call("destroy")
        r_list_after = _call(self.srv, 8, "computer_list")
        list_after = json.loads(r_list_after["result"]["content"][0]["text"])
        self.assertNotIn("inst1", [c["computerId"] for c in list_after["computers"]])

        # logoff forwarding only applies to ChildSessionBackend subclasses
        cs1 = self._create_fake("cs_destroy1", "child_session")
        r_cs1 = _call(self.srv, 9, "computer_destroy", {"computer_id": "cs_destroy1", "logoff": False})
        self.assertFalse(r_cs1["result"].get("isError"))
        _, kw = cs1.last_call("destroy")
        self.assertIs(kw["logoff"], False)

        # Idempotent destroy on already-destroyed ID succeeds
        r_cs1_again = _call(self.srv, 10, "computer_destroy", {"computer_id": "cs_destroy1"})
        self.assertFalse(r_cs1_again["result"].get("isError"))
        self.assertIn("already destroyed", r_cs1_again["result"]["content"][0]["text"].lower())

        # Default logoff=None when omitted on ChildSessionBackend
        cs2 = self._create_fake("cs_destroy2", "child_session")
        r_cs2 = _call(self.srv, 11, "computer_destroy", {"computer_id": "cs_destroy2"})
        self.assertFalse(r_cs2["result"].get("isError"))
        _, kw2 = cs2.last_call("destroy")
        self.assertIsNone(kw2["logoff"])

    def test_observation_and_screenshot_tools(self) -> None:
        b = self._create_fake("obs1", "fake")

        # computer_observe: default jpeg returns [text, image]
        r_obs = _call(
            self.srv,
            10,
            "computer_observe",
            {"computer_id": "obs1", "annotate": True, "hwnd": "0x22", "max_depth": 3, "max_elements": 50},
        )
        content = r_obs["result"]["content"]
        self.assertEqual(len(content), 2)
        self.assertEqual(content[1]["type"], "image")
        self.assertEqual(content[1]["mimeType"], "image/jpeg")
        _, obs_kw = b.last_call("observe")
        self.assertTrue(obs_kw["annotate"])
        self.assertEqual(obs_kw["hwnd"], "0x22")
        self.assertEqual(obs_kw["max_depth"], 3)
        self.assertEqual(obs_kw["max_elements"], 50)

        # computer_observe: include_screenshot=False returns [text] only
        r_obs_no_img = _call(self.srv, 11, "computer_observe", {"computer_id": "obs1", "include_screenshot": False})
        self.assertEqual(len(r_obs_no_img["result"]["content"]), 1)

        # computer_screenshot: default -> jpeg + [text, image]
        r_shot_def = _call(self.srv, 12, "computer_screenshot", {"computer_id": "obs1"})
        self.assertEqual(len(r_shot_def["result"]["content"]), 2)
        self.assertEqual(r_shot_def["result"]["content"][1]["mimeType"], "image/jpeg")
        _, skw = b.last_call("screenshot")
        self.assertEqual(skw["image_format"], "jpeg")
        self.assertIsNone(skw["save_path"])

        # computer_screenshot: .PNG save_path auto-detects png when image_format omitted
        r_shot_png = _call(
            self.srv,
            13,
            "computer_screenshot",
            {"computer_id": "obs1", "save_path": "out/shot.PNG", "image_quality": "88", "image_scale": "0.5"},
        )
        self.assertEqual(r_shot_png["result"]["content"][1]["mimeType"], "image/png")
        _, skw_png = b.last_call("screenshot")
        self.assertEqual(skw_png["save_path"], "out/shot.PNG")
        self.assertEqual(skw_png["image_format"], "png")
        self.assertEqual(skw_png["image_quality"], 88)
        self.assertEqual(skw_png["image_scale"], 0.5)

        # computer_screenshot: explicit image_format overrides .png save_path
        r_shot_ovr = _call(
            self.srv,
            14,
            "computer_screenshot",
            {"computer_id": "obs1", "save_path": "out/shot.png", "image_format": "jpeg"},
        )
        self.assertEqual(r_shot_ovr["result"]["content"][1]["mimeType"], "image/jpeg")
        _, skw_ovr = b.last_call("screenshot")
        self.assertEqual(skw_ovr["save_path"], "out/shot.png")
        self.assertEqual(skw_ovr["image_format"], "jpeg")

        # computer_list_windows
        r_wins = _call(self.srv, 15, "computer_list_windows", {"computer_id": "obs1"})
        wins = json.loads(r_wins["result"]["content"][0]["text"])
        self.assertEqual(wins[0]["title"], "Notepad")

        # computer_inspect_ui: defaults & explicit cast
        _call(self.srv, 16, "computer_inspect_ui", {"computer_id": "obs1"})
        args_def, _ = b.last_call("inspectUI")
        self.assertEqual(args_def, (None, 5, 120))

        _call(
            self.srv,
            17,
            "computer_inspect_ui",
            {"computer_id": "obs1", "hwnd": "0x1234", "max_depth": "3", "max_elements": "40"},
        )
        args_exp, _ = b.last_call("inspectUI")
        self.assertEqual(args_exp, ("0x1234", 3, 40))

    def test_uia_and_input_tools(self) -> None:
        b = self._create_fake("gui1", "fake")

        # computer_invoke (omitted vs explicit ui_generation)
        _call(self.srv, 20, "computer_invoke", {"computer_id": "gui1", "ref": "e1@9"})
        args, kw = b.last_call("invoke")
        self.assertEqual(args, ("e1@9",))
        self.assertIsNone(kw["ui_generation"])

        _call(self.srv, 21, "computer_invoke", {"computer_id": "gui1", "ref": "e2@9", "ui_generation": "12"})
        args, kw = b.last_call("invoke")
        self.assertEqual(args, ("e2@9",))
        self.assertEqual(kw["ui_generation"], 12)

        # computer_set_value (default replace=True, explicit replace=False + ui_generation)
        _call(self.srv, 22, "computer_set_value", {"computer_id": "gui1", "ref": "e3@9", "value": "abc"})
        args, kw = b.last_call("setValue")
        self.assertEqual(args, ("e3@9", "abc", True))
        self.assertIsNone(kw["ui_generation"])

        _call(
            self.srv,
            23,
            "computer_set_value",
            {"computer_id": "gui1", "ref": "e3@9", "value": "xyz", "replace": False, "ui_generation": 9},
        )
        args, kw = b.last_call("setValue")
        self.assertEqual(args, ("e3@9", "xyz", False))
        self.assertEqual(kw["ui_generation"], 9)

        # computer_click
        _call(self.srv, 24, "computer_click", {"computer_id": "gui1", "x": "10", "y": "20"})
        self.assertEqual(b.last_call("click")[0], (10, 20, "left"))
        _call(self.srv, 25, "computer_click", {"computer_id": "gui1", "x": 30, "y": 40, "button": "right"})
        self.assertEqual(b.last_call("click")[0], (30, 40, "right"))

        # computer_double_click
        _call(self.srv, 26, "computer_double_click", {"computer_id": "gui1", "x": "15", "y": "25"})
        self.assertEqual(b.last_call("doubleClick")[0], (15, 25))

        # computer_move
        _call(self.srv, 27, "computer_move", {"computer_id": "gui1", "x": "50", "y": "60"})
        self.assertEqual(b.last_call("move")[0], (50, 60))

        # computer_drag (default steps=12 & explicit steps="6")
        _call(self.srv, 28, "computer_drag", {"computer_id": "gui1", "x1": 1, "y1": 2, "x2": 3, "y2": 4})
        self.assertEqual(b.last_call("drag")[0], (1, 2, 3, 4, 12))
        _call(self.srv, 29, "computer_drag", {"computer_id": "gui1", "x1": 5, "y1": 6, "x2": 7, "y2": 8, "steps": "6"})
        self.assertEqual(b.last_call("drag")[0], (5, 6, 7, 8, 6))

        # computer_scroll (defaults & explicit)
        _call(self.srv, 30, "computer_scroll", {"computer_id": "gui1", "x": 100, "y": 200})
        self.assertEqual(b.last_call("scroll")[0], (100, 200, -120, 0))
        _call(
            self.srv,
            31,
            "computer_scroll",
            {"computer_id": "gui1", "x": 100, "y": 200, "delta_y": "240", "delta_x": "-60"},
        )
        self.assertEqual(b.last_call("scroll")[0], (100, 200, 240, -60))

        # computer_type (Unicode)
        _call(self.srv, 32, "computer_type", {"computer_id": "gui1", "text": "你好_Antigravity"})
        self.assertEqual(b.last_call("type")[0], ("你好_Antigravity",))

        # computer_key
        _call(self.srv, 33, "computer_key", {"computer_id": "gui1", "key": "Ctrl+S"})
        self.assertEqual(b.last_call("key")[0], ("Ctrl+S",))

    def test_process_tools(self) -> None:
        b = self._create_fake("proc1", "fake")

        _call(self.srv, 40, "computer_launch", {"computer_id": "proc1", "command": "notepad.exe"})
        self.assertEqual(b.last_call("launch")[0], ("notepad.exe", "", "", 1500))

        _call(
            self.srv,
            41,
            "computer_launch",
            {"computer_id": "proc1", "command": "app.exe", "args": "--flag", "working_dir": "C:\\w", "wait_ms": "2500"},
        )
        self.assertEqual(b.last_call("launch")[0], ("app.exe", "--flag", "C:\\w", 2500))

        # computer_exec without max_output_bytes must NOT pass max_output_bytes kwarg
        _call(self.srv, 42, "computer_exec", {"computer_id": "proc1", "command": "echo hi"})
        args, kw = b.last_call("exec")
        self.assertEqual(args, ("echo hi", "", 15000))
        self.assertNotIn("max_output_bytes", kw)

        # computer_exec with max_output_bytes="4096" forwards int 4096
        _call(
            self.srv,
            43,
            "computer_exec",
            {"computer_id": "proc1", "command": "dir", "working_dir": "C:\\", "timeout_ms": "5000", "max_output_bytes": "4096"},
        )
        args2, kw2 = b.last_call("exec")
        self.assertEqual(args2, ("dir", "C:\\", 5000))
        self.assertEqual(kw2["max_output_bytes"], 4096)

    def test_backend_capability_guards_and_unknown_tool(self) -> None:
        # 1. Generic ComputerBackend rejects preview, upload, download
        self._create_fake("gen1", "fake")
        for req_id, tool_name, tool_args in (
            (50, "computer_preview", {"computer_id": "gen1", "visible": True}),
            (51, "computer_upload_file", {"computer_id": "gen1", "host_path": "a.txt"}),
            (52, "computer_download_file", {"computer_id": "gen1", "agent_path": "a.txt", "host_dest": "b.txt"}),
        ):
            r = _call(self.srv, req_id, tool_name, tool_args)
            self.assertTrue(r["result"].get("isError"), f"{tool_name} should fail on generic backend")
            self.assertIn("only supported on", r["result"]["content"][0]["text"])

        # 2. ChildSessionBackend subclass allows preview, upload, download
        cs = self._create_fake("cs1", "child_session")
        r_prev = _call(
            self.srv,
            53,
            "computer_preview",
            {"computer_id": "cs1", "visible": True, "interactive": True, "width": 1024, "height": 768},
        )
        self.assertFalse(r_prev["result"].get("isError"), r_prev)
        _, pkw = cs.last_call("setPreview")
        self.assertEqual(pkw, {"visible": True, "interactive": True, "width": 1024, "height": 768})

        r_up_cs = _call(
            self.srv, 54, "computer_upload_file", {"computer_id": "cs1", "host_path": "h.txt", "dest_name": "d.txt"}
        )
        self.assertFalse(r_up_cs["result"].get("isError"))
        self.assertEqual(cs.last_call("uploadFile")[0], ("h.txt", "d.txt"))

        r_dl_cs = _call(
            self.srv, 55, "computer_download_file", {"computer_id": "cs1", "agent_path": "a.txt", "host_dest": "out.txt"}
        )
        self.assertFalse(r_dl_cs["result"].get("isError"))
        self.assertEqual(cs.last_call("downloadFile")[0], ("a.txt", "out.txt"))

        # 3. IsolatedSandboxBackend subclass allows upload & download, rejects preview
        sb = self._create_fake("sb1", "sandbox")
        r_up_sb = _call(self.srv, 56, "computer_upload_file", {"computer_id": "sb1", "host_path": "in.bin"})
        self.assertFalse(r_up_sb["result"].get("isError"))
        self.assertEqual(sb.last_call("uploadFile")[0], ("in.bin", ""))

        r_dl_sb = _call(
            self.srv, 57, "computer_download_file", {"computer_id": "sb1", "agent_path": "r.bin", "host_dest": "l.bin"}
        )
        self.assertFalse(r_dl_sb["result"].get("isError"))
        self.assertEqual(sb.last_call("downloadFile")[0], ("r.bin", "l.bin"))

        r_prev_sb = _call(self.srv, 58, "computer_preview", {"computer_id": "sb1", "visible": True})
        self.assertTrue(r_prev_sb["result"].get("isError"))
        self.assertIn("only supported on", r_prev_sb["result"]["content"][0]["text"])

        # 4. Unknown tool
        r_unk = _call(self.srv, 59, "computer_nonexistent", {"computer_id": "gen1"})
        self.assertTrue(r_unk["result"].get("isError"))
        self.assertIn("Unknown tool", r_unk["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
