"""Opt-in soak test for a dedicated, interactive Windows test host."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
from ctypes import wintypes

if sys.platform != "win32":
    raise SystemExit("This soak test requires a native Windows Python on an interactive Windows test host.")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer import ChildSessionBackend, ComputerManager, HiddenDesktopBackend, IsolatedSandboxBackend
from agy_computer.win32_utils import find_user_sessions_bounded, get_memory_status, get_process_creation_time, wait_process_exit


def powershell_json(command):
    full_command = (
        "$ErrorActionPreference = 'Stop'; "
        "$rows = @(& { " + command + " }); ConvertTo-Json -InputObject $rows -Compress"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", full_command],
        capture_output=True, check=True, text=True, timeout=20,
    )
    return json.loads(proc.stdout)


def gui_resources(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    user.GetGuiResources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    user.GetGuiResources.restype = wintypes.DWORD
    handle = kernel.OpenProcess(0x0400, False, pid)  # PROCESS_QUERY_INFORMATION
    if not handle:
        return {"gdiObjects": None, "userObjects": None}
    try:
        counts = {}
        for name, flag in (("gdiObjects", 0), ("userObjects", 1)):
            ctypes.set_last_error(0)
            count = user.GetGuiResources(handle, flag)
            counts[name] = None if count == 0 and ctypes.get_last_error() else count
        return counts
    finally:
        kernel.CloseHandle(handle)


def sample(output, phase, pids, **values):
    ids = ",".join(str(int(pid)) for pid in pids if pid)
    processes = powershell_json(
        f"Get-Process -Id {ids} -ErrorAction SilentlyContinue | "
        "Select-Object Id, ProcessName, HandleCount, WorkingSet64, PrivateMemorySize64, "
        "@{n='ThreadCount'; e={$_.Threads.Count}}"
    )
    for process in processes:
        process.update(gui_resources(process["Id"]))
    print(json.dumps({
        "phase": phase, "timeUnix": time.time(), "hostMemory": get_memory_status(),
        "processes": processes, **values,
    }), file=output, flush=True)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def exercise_gui(output, backend, pids, args, cycle):
    for step in range(args.iterations):
        start = time.monotonic()
        result = backend.observe(
            max_depth=5, max_elements=120, annotate=step % 4 == 0,
            image_format="jpeg" if step % 2 else "png",
            image_scale=0.5 if step % 3 else 1,
        )
        require(result.get("screenshot", {}).get("base64"), "observe did not return a screenshot")
        require("elements" in result["ui"], "observe did not return a UIA traversal")
        elapsed_ms = round((time.monotonic() - start) * 1000, 2)
        print(json.dumps({"cycle": cycle, "observe": step, "elapsedMs": elapsed_ms}), file=output, flush=True)
        if step % args.sample_every == 0 or step == args.iterations - 1:
            sample(output, "observe", pids, cycle=cycle, iteration=step)


def checked_sessions(username):
    ok, sessions = find_user_sessions_bounded(username)
    require(ok, f"WTS enumeration failed for {username}")
    return sessions


def child_soak(output, args):
    cid = f"lifecycle-test-{os.getpid()}"
    template = ChildSessionBackend(computer_id=cid)
    require(not checked_sessions(template.username), f"Test requires no existing session for {template.username}")
    synthetic_pressure = False

    def memory_for_reaper():
        memory = get_memory_status()
        if synthetic_pressure:
            memory["availPhysMb"] = 0.0
        return memory

    for cycle in range(args.cycles):
        synthetic_pressure = False
        with ComputerManager(
            cleanup_orphan_sandboxes=False, idle_timeout_sec=None, low_memory_threshold_mb=1,
            low_memory_idle_sec=1, min_session_age_sec=0, reaper_interval_sec=0.5,
            memory_provider=memory_for_reaper,
        ) as manager:
            start = manager.create(cid, keep_session_alive=True)
            backend = manager.get(cid)
            host_pid = backend._host_pid
            host_started = backend._host_creation_time
            agent_pid = start["pid"]
            require(host_pid and host_started, "Missing PID and creation time for Child Session host")
            pids = [os.getpid(), host_pid, agent_pid]
            sample(output, "child_created", pids, cycle=cycle, sessionId=start["sessionId"])

            for _ in range(args.warm_reconnects):
                require(manager.destroy(cid, logoff=False)["keptAlive"], "Warm detach failed")
                warm = manager.create(cid, keep_session_alive=True)
                require(warm.get("reconnected") and warm["sessionId"] == start["sessionId"]
                        and warm["pid"] == agent_pid and backend._host_pid == host_pid,
                        "Warm reconnect did not reuse the original Child Session, host and agent")

            launched = backend.launch("notepad.exe", wait_ms=2000)
            require(launched["ok"], "Could not start the UIA test application")
            exercise_gui(output, backend, pids, args, cycle)

            timeout_result = backend.exec("for /L %k in (1,0,2) do @set x=1", timeout_ms=300)
            require(timeout_result["timedOut"], "Child Session exec did not time out")
            ping = backend._require_rpc().call("ping", track_activity=False)
            require(ping["activeExecCount"] == 0, "Child Session exec is still active")

            # Alternate automatic low-memory reclaim and the manager's normal exit path.
            if cycle % 2 == 0:
                synthetic_pressure = True
                deadline = time.monotonic() + 40
                while True:
                    record = manager.list_computers()["computers"][0]
                    if record["state"] == "stopped":
                        require(record["reclaimedReason"] == "low_memory", "Unexpected reclaim reason")
                        break
                    require(time.monotonic() < deadline, f"Reaper did not finish: {record}")
                    time.sleep(0.25)
        require(wait_process_exit(host_pid, timeout_ms=5000, expected_creation_time=host_started),
                "Original Child Session host is still running")
        require(not checked_sessions(template.username), "Child Session left behind after cleanup")
        sample(output, "child_cleaned", [os.getpid()], cycle=cycle,
               trigger="synthetic_low_availability" if synthetic_pressure else "manager_exit")


def child_processes(pid):
    return powershell_json(
        f'Get-CimInstance -ClassName Win32_Process -Filter "ParentProcessId = {int(pid)}" | '
        "Select-Object -ExpandProperty ProcessId"
    )


def hidden_soak(output, args):
    for cycle in range(args.cycles):
        backend = HiddenDesktopBackend()
        try:
            backend.create()
            agent = backend._proc
            pids = [os.getpid(), agent.pid]
            command = str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe")
            launch = backend.launch(f'"{command}"', args="/d /c ping.exe -t 127.0.0.1 >nul", wait_ms=100)
            root_pid = launch["pid"]
            descendants = child_processes(root_pid)
            require(descendants, "Test command failed to start its child process")
            identities = [(pid, get_process_creation_time(pid)) for pid in [root_pid, *descendants]]
            require(all(created for _, created in identities), "Unable to capture test process identities")
            exercise_gui(output, backend, pids, args, cycle)
            abrupt = cycle % 2 == 0
            if abrupt:
                agent.kill()
                agent.wait(timeout=5)
        finally:
            backend.destroy()
        for pid, created in identities:
            require(wait_process_exit(pid, timeout_ms=5000, expected_creation_time=created),
                    f"Hidden Desktop left a job process running: {pid}")
        sample(output, "hidden_cleaned", [os.getpid()], cycle=cycle, abrupt=abrupt)


def sandbox_soak(output, args):
    for cycle in range(args.cycles):
        backend = IsolatedSandboxBackend(computer_id=f"lifecycle-test-{os.getpid()}-{cycle}")
        try:
            backend.create()
            for _ in range(args.iterations):
                result = backend.exec("for /L %k in (1,0,2) do @set x=1", timeout_ms=300)
                require(result["timedOut"] and result["activeProcessesAfterTerminate"] == 0,
                        f"Unexpected sandbox job termination: {result}")
        finally:
            cleanup = backend.destroy()
        require(cleanup["profileDeleted"] and cleanup["sandboxDirRemoved"] and not backend.meta_file.exists(),
                f"Sandbox cleanup incomplete: {cleanup}")
        sample(output, "sandbox_cleaned", [os.getpid()], cycle=cycle)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backend", choices=["child", "hidden", "sandbox"])
    parser.add_argument("--cycles", type=int, default=2)
    parser.add_argument("--iterations", type=int, default=200)
    parser.add_argument("--sample-every", type=int, default=25)
    parser.add_argument("--warm-reconnects", type=int, default=10)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if min(args.cycles, args.iterations, args.sample_every) < 1 or args.warm_reconnects < 0:
        parser.error("cycles, iterations and sample-every must be positive, warm-reconnects must be nonnegative")
    run = {"child": child_soak, "hidden": hidden_soak, "sandbox": sandbox_soak}[args.backend]
    with args.out.open("x", encoding="utf-8") as output:
        print(json.dumps({"platform": platform.platform(), "backend": args.backend,
                          "pid": os.getpid()}), file=output, flush=True)
        run(output, args)
        print(json.dumps({"phase": "complete"}), file=output, flush=True)


if __name__ == "__main__":
    main()
