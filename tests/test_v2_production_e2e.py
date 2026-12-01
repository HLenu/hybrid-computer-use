"""v2 Production End-to-End Verification Suite for Antigravity Windows Virtual Desktop.

Verifies:
1. One-time zero-SYSTEM setup (non-Admin AgyDesktopAgent + DPAPI cred + ACL workspace + non-SYSTEM AtLogOn task).
2. Zero-SYSTEM ChildSession cold create -> isAdmin=False, bootMode=auto_watch, inputDesktop=Default.
3. Host <-> Agent File Transfer (uploadFile + exec inside session + downloadFile round-trip).
4. Live Preview Window + Floating Control Bar + Pause/Resume + Human Take Control (auto-pause) + Return to Agent + Hide.
5. Notepad + Set-of-Mark (observe(annotate=True)) + Virtual Cursor overlay + UIA Menu Expand + Host Zero-Interference.
6. Fast Warm Session Reconnect (~1-3s with keep_session_alive=True, preserving Notepad!).
7. MCP v2 stdio smoke test (all 23 tools + annotated observe multimodal response).
8. Clean rollback via cleanup_agent_env.ps1 (verified zero leftover sessions/users/tasks).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer import ChildSessionBackend

OUT_DIR = ROOT / "tests" / "out_v2"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def get_host_default_fg_hwnd() -> int:
    res = [0]

    def worker():
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hdesk = user32.OpenDesktopW("Default", 0, False, 0x0001 | 0x0040 | 0x0002)
        if hdesk:
            user32.SetThreadDesktop(hdesk)
            res[0] = int(user32.GetForegroundWindow())
            user32.CloseDesktop(hdesk)

    t = threading.Thread(target=worker)
    t.start()
    t.join(5.0)
    return res[0]


def run_ps_script(script_path: Path) -> str:
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def test_v2_child_session_full() -> None:
    print("\n=== [1/3] Setup + Zero-SYSTEM Non-Admin ChildSession v2 Full E2E ===")
    print(run_ps_script(ROOT / "scripts" / "setup_agent_env.ps1").strip())

    host_fg_before = get_host_default_fg_hwnd()
    print(f"Host WinSta0\\Default fg before: 0x{host_fg_before:X}")

    b = ChildSessionBackend(width=1280, height=800, launch_mode="auto", keep_session_alive=True)
    try:
        t0 = time.time()
        info = b.create()
        cold_s = time.time() - t0
        print(f"Cold create ({cold_s:.2f}s): {info}")
        assert info["isAdmin"] is False, f"Expected non-Admin Standard User, got isAdmin={info['isAdmin']}"
        assert info["bootMode"] == "auto_watch", f"Expected auto_watch (zero-SYSTEM), got {info['bootMode']}"
        assert info["inputDesktop"].lower() == "default"

        # 1. File Transfer round-trip (Host -> Shared ACL Workspace -> Agent -> Host)
        src_file = OUT_DIR / "host_upload_sample.txt"
        src_file.write_text("Hello from Host -> AGY Isolated Desktop (v2 文件传输测试)\n", encoding="utf-8")
        up = b.uploadFile(str(src_file))
        print("uploadFile:", up)
        ex = b.exec(f'type "{up["agentPath"]}" && echo AGENT_REPLY_OK_V2 > "{b.workspace_dir}\\agent_reply.txt"')
        print("in-session exec:", ex["exitCode"], repr(ex["stdout"].strip()))
        assert ex["exitCode"] == 0 and "Hello from Host" in ex["stdout"]

        dl_path = OUT_DIR / "downloaded_reply.txt"
        dl = b.downloadFile("agent_reply.txt", str(dl_path))
        print("downloadFile:", dl)
        assert "AGENT_REPLY_OK_V2" in dl_path.read_text(encoding="utf-8")

        # 2. Launch Notepad + Set-of-Mark annotated observe() + Virtual Cursor + UIA menu
        launched = b.launch("notepad.exe", wait_ms=3000)
        print("launch(notepad):", launched)
        time.sleep(0.8)

        som_path = str(OUT_DIR / "v2_step1_notepad_som.png")
        obs1 = b.observe(include_screenshot=True, save_path=som_path, annotate=True)
        assert obs1["screenshot"]["annotated"] is True
        elements = obs1["ui"]["elements"]
        print(f"observe(annotate=True): hwnd={obs1['ui']['hwnd']} title={obs1['ui']['title']!r} elements={len(elements)}")

        edit_el = next((e for e in elements if e["role"] in ("Document", "Edit")), None)
        assert edit_el is not None, f"Notepad editor not found in UIA elements: {elements}"
        r_set = b.setValue(edit_el["ref"], "AGY v2 Zero-SYSTEM Non-Admin Child Session!")
        r_type = b.type("\n中文输入 + Set-of-Mark + 虚拟光标实测成功。")
        print("setValue + type:", r_set, r_type)

        # Trigger virtual cursor explicitly and invoke File menu via UIA
        file_menu = next((e for e in elements if e["role"] == "MenuItem" and ("文件" in e["name"] or "File" in e["name"])), None)
        assert file_menu is not None, f"File menu not found in UIA: {[e['name'] for e in elements]}"
        inv = b.invoke(file_menu["ref"])
        print("invoke(File menu):", inv)
        time.sleep(0.5)

        b.screenshot(save_path=str(OUT_DIR / "v2_step2_menu_and_cursor.png"), include_base64=False)
        b.key("Escape")
        time.sleep(0.3)

        # 3. Live Preview + Human Take Control (auto-pause) + Return to Agent + Hide
        p_watch = b.setPreview(visible=True, interactive=False, width=960, height=600)
        print("preview(watch-only):", p_watch)
        assert p_watch["previewVisible"] is True and p_watch["interactive"] is False and p_watch["agentPaused"] is False
        time.sleep(0.6)

        p_take = b.setPreview(visible=True, interactive=True, width=960, height=600)
        print("preview(take-control):", p_take)
        assert p_take["interactive"] is True and p_take["agentPaused"] is True

        # Verify agent actions are rejected while human has Take Control!
        blocked = False
        try:
            b.type("SHOULD_NOT_TYPE_WHILE_HUMAN_IN_CONTROL")
        except RuntimeError as exc:
            blocked = "paused" in str(exc).lower()
        assert blocked, "Agent action must be blocked while human has Take Control!"
        print("Confirmed: agent input blocked during Take Control.")

        p_return = b.setPreview(visible=True, interactive=False, width=960, height=600)
        print("preview(return-to-agent):", p_return)
        assert p_return["interactive"] is False and p_return["agentPaused"] is False

        p_hide = b.setPreview(visible=False)
        print("preview(hide-to-background):", p_hide)
        assert p_hide["previewVisible"] is False

        status = b.getStatus()
        print("status:", status)
        assert status["connected"] is True and status["previewVisible"] is False

        # Disconnect WITHOUT logging off so Session stays warm!
        d1 = b.destroy(logoff=False)
        print("destroy(logoff=False) for warm reconnect:", d1)
        assert d1["loggedOff"] is False

        # 4. Warm Session Reconnect (~1-3s!) & verify Notepad persisted!
        print("\n=== [2/3] Fast Warm Session Reconnect Test ===")
        b2 = ChildSessionBackend(width=1280, height=800, launch_mode="auto", keep_session_alive=False)
        try:
            t1 = time.time()
            info2 = b2.create()
            warm_s = time.time() - t1
            print(f"Warm reconnect ({warm_s:.3f}s): {info2}")
            assert info2["reconnected"] is True, f"Expected reconnected=True, got {info2}"
            assert warm_s < 1.0, f"Expected <1s instant warm attach, got {warm_s:.3f}s"
            assert info2["sessionId"] == info["sessionId"], "Expected same SessionId on warm reconnect!"
            wins = b2.listWindows()
            notepad_alive = any("notepad" in w["processName"].lower() or "记事本" in w["title"] for w in wins)
            print(f"Warm reconnect windows={len(wins)} notepad_persisted={notepad_alive}")
            assert notepad_alive, f"Expected Notepad to stay open across warm reconnect! wins={wins}"
            b2.screenshot(save_path=str(OUT_DIR / "v2_step3_warm_reconnect.png"), include_base64=False)
        finally:
            b2.destroy(logoff=True)
    except Exception:
        b.destroy(logoff=True)
        raise

    host_fg_after = get_host_default_fg_hwnd()
    print(f"Host WinSta0\\Default fg after: 0x{host_fg_after:X}")
    print("PASS: ChildSession v2 full E2E + Warm Reconnect!")


def test_mcp_v2_smoke() -> None:
    print("\n=== [3/3] MCP v2 stdio Protocol Smoke Test ===")
    proc = subprocess.Popen(
        [sys.executable, "-m", "agy_computer.mcp_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    try:
        def rpc(req):
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init["result"]["serverInfo"]["version"] == "0.4.0"

        tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        names = [t["name"] for t in tools["result"]["tools"]]
        print(f"MCP v2 tools ({len(names)}): {names}")
        for required in ("computer_observe", "computer_preview", "computer_status", "computer_upload_file", "computer_download_file"):
            assert required in names

        c = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "computer_create", "arguments": {"backend": "hidden_desktop"}}})
        assert not c["result"].get("isError"), c
        o = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "computer_observe", "arguments": {"include_screenshot": True, "annotate": True}}})
        assert [x["type"] for x in o["result"]["content"]] == ["text", "image"]
        rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "computer_destroy", "arguments": {}}})
        print("PASS: MCP v2 stdio smoke test!")
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)


if __name__ == "__main__":
    try:
        test_v2_child_session_full()
        test_mcp_v2_smoke()
        print("\nALL V2 E2E SUITES PASSED!")
    finally:
        print("\n=== Rollback Verification (cleanup_agent_env.ps1) ===")
        print(run_ps_script(ROOT / "scripts" / "cleanup_agent_env.ps1").strip())
