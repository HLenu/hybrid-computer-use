"""End-to-end v1 verification for Antigravity Windows Computer Use.

Verifies:
1. MCP stdio protocol (initialize -> tools/list -> tools/call on hidden_desktop)
2. Unified ComputerBackend model loop on HiddenDesktopBackend (<50ms PoC)
3. Unified ComputerBackend model loop on ChildSessionBackend (Full isolated Windows Session):
   create -> launch Notepad -> observe (UIA + screenshot) -> find input area -> setValue + type
   -> find & invoke File menu -> exec shell -> pause/resume guard -> screenshot -> destroy
   while verifying Host WinSta0\\Default foreground window is NEVER stolen!
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer import ChildSessionBackend, ComputerBackend, HiddenDesktopBackend


def probe_host_default_foreground() -> tuple[int, str]:
    """Read Host WinSta0\\Default foreground HWND & title safely from a helper thread."""
    result = [0, ""]

    def _run():
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        h_desk = user32.OpenDesktopW("Default", 0, False, 0x01FF)
        if not h_desk:
            return
        try:
            user32.SetThreadDesktop(h_desk)
            fg = user32.GetForegroundWindow()
            buf = ctypes.create_unicode_buffer(256)
            if fg:
                user32.GetWindowTextW(fg, buf, 256)
            result[0] = int(fg)
            result[1] = buf.value
        finally:
            user32.CloseDesktop(h_desk)

    t = threading.Thread(target=_run)
    t.start()
    t.join(3.0)
    return result[0], result[1]


def run_notepad_loop(backend: ComputerBackend, tag: str, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    host_before = probe_host_default_foreground()
    print(f"\n==================== [{tag}] START ====================")
    print(f"[{tag}] Host Default BEFORE: fg=0x{host_before[0]:X} ('{host_before[1]}')")

    t0 = time.time()
    try:
        info = backend.create()
        print(f"[{tag}] create() in {time.time() - t0:.2f}s -> {json.dumps(info, ensure_ascii=False)}")
        # 1. Shell exec inside isolated environment
        ex = backend.exec("whoami && echo AGY_SESSION_OK")
        print(f"[{tag}] exec() -> exit={ex['exitCode']} stdout={ex['stdout'].strip()!r}")
        assert ex["exitCode"] == 0 and "AGY_SESSION_OK" in ex["stdout"]

        # 2. Launch Notepad
        launched = backend.launch("notepad.exe", wait_ms=2000)
        print(f"[{tag}] launch(notepad.exe) -> {launched}")
        time.sleep(0.6)

        # 3. Observe (UIA semantic tree + screenshot) — target foreground/launched Notepad
        shot_before = str(out_dir / f"{tag}_step1_observe.png")
        obs = backend.observe(include_screenshot=True, save_path=shot_before, hwnd=launched.get("hwnd") or None)
        ui = obs["ui"]
        elements = ui["elements"]
        print(f"[{tag}] observe() -> windows={len(obs['windows'])} target='{ui['title']}' ui_elements={len(elements)}")
        assert "记事本" in ui["title"] or "Notepad" in ui["title"], f"Unexpected window title: {ui['title']}"

        # 4. Find text input element via UIA (prefer UIA over blind coordinates!)
        edit_el = next((e for e in elements if e["role"] in ("Document", "Edit")), None)
        assert edit_el is not None, f"Could not find Notepad text editor in UIA tree: {elements}"
        print(f"[{tag}] Found input area via UIA: ref={edit_el['ref']} role={edit_el['role']} rect={edit_el['rect']}")

        # 5. Set text + type extra line
        sv = backend.setValue(edit_el["ref"], f"[{tag}] Hello Antigravity Virtual Desktop!", replace=True)
        print(f"[{tag}] setValue({edit_el['ref']}) -> {sv}")
        time.sleep(0.2)
        tp = backend.type("\nLine 2: 中文输入 + UIA-first loop verified!")
        print(f"[{tag}] type() -> {tp}")
        time.sleep(0.3)

        # 6. Verify pause/resume blocks actions cleanly
        backend.pause()
        blocked = False
        try:
            backend.type("SHOULD_BE_BLOCKED")
        except RuntimeError as err:
            blocked = "paused" in str(err).lower()
        assert blocked, "pause() did not block type()!"
        backend.resume()
        print(f"[{tag}] pause()/resume() gate verified OK")

        # 7. Find & invoke a menu item via UIA
        menu_el = next(
            (e for e in elements if e["role"] == "MenuItem" and ("文件" in e["name"] or "File" in e["name"])),
            None,
        )
        assert menu_el is not None, f"Could not find File MenuItem in UIA tree: {[e['name'] for e in elements]}"
        print(f"[{tag}] Found File MenuItem via UIA: ref={menu_el['ref']} name='{menu_el['name']}' patterns={menu_el['patterns']}")

        if tag == "child_session":
            inv = backend.invoke(menu_el["ref"])
            print(f"[{tag}] invoke({menu_el['ref']}) -> {inv}")
            time.sleep(0.4)
            # Re-observe after expanding menu to confirm dropdown appeared!
            shot_after = str(out_dir / f"{tag}_step2_after_menu.png")
            obs2 = backend.observe(include_screenshot=True, save_path=shot_after)
            print(f"[{tag}] observe() after menu expand -> saved {shot_after} (elements={len(obs2['ui']['elements'])})")
            # Close menu with Escape so text is cleanly visible too, and test screenshot()
            backend.key("Escape")
            time.sleep(0.2)
            shot_final = str(out_dir / f"{tag}_step3_final.png")
            backend.screenshot(save_path=shot_final, include_base64=False)
            print(f"[{tag}] screenshot() final -> {shot_final}")
        else:
            # On hidden_desktop, test clicking Notepad's "安装" button or saving screenshot after typing
            shot_after = str(out_dir / f"{tag}_step2_after_type.png")
            obs2 = backend.observe(include_screenshot=True, save_path=shot_after)
            edit_after = next((e for e in obs2["ui"]["elements"] if e["role"] in ("Document", "Edit")), None)
            print(f"[{tag}] UIA Text readback: {edit_after['value']!r}" if edit_after else "no edit readback")
            print(f"[{tag}] saved {shot_after}")

        # 8. Host non-interference assertion!
        host_after = probe_host_default_foreground()
        print(f"[{tag}] Host Default AFTER : fg=0x{host_after[0]:X} ('{host_after[1]}')")
        assert host_before[0] == host_after[0], f"HOST FOCUS STOLEN! before={host_before} after={host_after}"
        print(f"[{tag}] PASS: Host foreground window 100% undisturbed!")
    finally:
        backend.destroy()
        print(f"[{tag}] destroy() completed cleanly.")


def test_mcp_stdio_smoke() -> None:
    print("\n==================== [mcp_stdio_smoke] START ====================")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    proc = subprocess.Popen(
        [sys.executable, "-m", "agy_computer.mcp_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    assert proc.stdin and proc.stdout
    try:
        def rpc(req):
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        r1 = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert r1["result"]["serverInfo"]["name"] == "agy-windows-computer"

        r2 = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = [t["name"] for t in r2["result"]["tools"]]
        print(f"[mcp_stdio_smoke] Exposed {len(tool_names)} MCP tools: {tool_names}")
        for required in ["computer_create", "computer_observe", "computer_invoke", "computer_set_value", "computer_click", "computer_type", "computer_launch", "computer_exec", "computer_pause", "computer_resume", "computer_preview"]:
            assert required in tool_names

        # Live tool call through MCP stdio using fast hidden_desktop backend!
        r3 = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "computer_create", "arguments": {"backend": "hidden_desktop"}}})
        assert not r3["result"].get("isError"), r3
        r4 = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "computer_launch", "arguments": {"command": "notepad.exe"}}})
        assert not r4["result"].get("isError"), r4
        r5 = rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "computer_observe", "arguments": {"include_screenshot": True}}})
        content_types = [c["type"] for c in r5["result"]["content"]]
        print(f"[mcp_stdio_smoke] computer_observe returned MCP content types: {content_types}")
        assert content_types == ["text", "image"], f"Expected text+image, got {content_types}"
        r6 = rpc({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "computer_destroy", "arguments": {}}})
        assert not r6["result"].get("isError"), r6
        print("[mcp_stdio_smoke] PASS: MCP JSON-RPC stdio + multimodal image return verified!")
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    out = ROOT / "tests" / "out"
    test_mcp_stdio_smoke()
    run_notepad_loop(HiddenDesktopBackend(width=1280, height=800), "hidden_desktop", out)
    run_notepad_loop(
        ChildSessionBackend(
            username="AgyV1Test",
            width=1280,
            height=800,
            auto_provision_user=True,
            delete_user_on_destroy=True,
        ),
        "child_session",
        out,
    )
    print("\nALL V1 E2E VERIFICATION SUITES PASSED!")
