"""M2 Empirical Verification & Adversarial Test Suite (AppContainer + JobObject Isolated Backend).

Covers:
1. 360 AV zero-block check on all 5 native x64 binaries + zero-Child-Session startup/destroy latency & RAM baseline.
2. Environment sanitization + M1 DoExec parity (quoted spaces, >80KB dual-stream anti-deadlock, UTF-8/GBK Chinese).
3. Adversarial isolation escape tests (host profile/secret read, cross-instance workspace & sibling sandbox read,
   outside-sandbox writes, outbound internet 1.1.1.1, host loopback 127.0.0.1 RPC, symlink/junction escape on
   downloadFile/uploadFile/working_dir, and reparse-point-safe delete preserving host junction target).
4. JobObject hard resource limits & kill-tree (memory bomb, fork bomb, infinite loop timeout -> 0 residual children).
5. Fail-Fast runtime incompatibility (.NET Framework 4.x CLR 0x8007045A — strictly zero silent host downgrade).
6. Full untrusted archive/script lifecycle (uploadFile -> isolated exec -> downloadFile -> destroy -> 0 residual).
7. ComputerManager integration (capabilities, multi-sandbox concurrency, busy protection, idle timeout reclaim,
   crash-orphan Profile/dir GC while preserving live locked sandbox) + MCP stdio 25-tool backward compatibility.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import winreg
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Set

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agy_computer import (
    ComputerManager,
    IsolatedSandboxBackend,
    SandboxRuntimeIncompatibilityError,
)
from agy_computer.win32_utils import (
    atomic_write_json,
    find_user_sessions,
    get_memory_status,
)

OUT_DIR = ROOT / "tests" / "out_m2"
OUT_DIR.mkdir(parents=True, exist_ok=True)
SANDBOX_ROOT = Path(r"C:\ProgramData\AgyComputer\sandbox")
AC_MAPPINGS_KEY = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer\Mappings"


def list_agy_sandbox_profiles() -> List[str]:
    found: List[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AC_MAPPINGS_KEY) as root_k:
            sub_count = winreg.QueryInfoKey(root_k)[0]
            for i in range(sub_count):
                sub_name = winreg.EnumKey(root_k, i)
                try:
                    with winreg.OpenKey(root_k, sub_name) as sk:
                        moniker, _ = winreg.QueryValueEx(sk, "Moniker")
                        if isinstance(moniker, str) and moniker.lower().startswith("agy.sandbox."):
                            found.append(moniker.lower())
                except OSError:
                    pass
    except OSError:
        pass
    return sorted(found)


def list_process_pids(image_name: str) -> Set[int]:
    proc = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        check=False,
    )
    pids: Set[int] = set()
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith('"'):
            continue
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[0].lower() == image_name.lower():
            try:
                pids.add(int(parts[1]))
            except ValueError:
                pass
    return pids


def find_processes_matching_cmdline(marker: str) -> List[int]:
    ps = (
        f"Get-CimInstance Win32_Process | Where-Object {{ $_.ProcessId -ne $PID -and $_.CommandLine -and $_.CommandLine.Contains('{marker}') }} "
        "| Select-Object -ExpandProperty ProcessId"
    )
    proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, check=False)
    pids: List[int] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return pids


def create_windows_symlink(link_path: Path, target_path: Path) -> bool:
    try:
        os.symlink(str(target_path), str(link_path))
        return True
    except OSError:
        return False


def test_1_av_and_perf_baseline(results: Dict[str, Any]) -> None:
    print("\n=== [1/7] 360 AV Zero-Block + Zero-Child-Session Latency & RAM Baseline ===")
    bin_dir = ROOT / "bin"
    expected_bins = [
        "AgyChildSessionHost.exe",
        "AgyHiddenDesktopAgent.exe",
        "AgySandboxRunner.exe",
        "AgySessionAgent.exe",
        "AgySessionLauncher.exe",
    ]
    bin_checks = {}
    for name in expected_bins:
        exe = bin_dir / name
        assert exe.is_file(), f"Missing native binary (possible AV quarantine!): {exe}"
        t0 = time.monotonic()
        p = subprocess.run([str(exe)], capture_output=True, text=True, timeout=5)
        bin_checks[name] = {
            "bytes": exe.stat().st_size,
            "probeExitCode": p.returncode,
            "probeMs": round((time.monotonic() - t0) * 1000.0, 2),
        }

    av_procs = {
        "360tray.exe": len(list_process_pids("360tray.exe")),
        "ZhuDongFangYu.exe": len(list_process_pids("ZhuDongFangYu.exe")),
    }
    print("360 AV online processes:", av_procs)
    print("5/5 binaries verified:", bin_checks)

    child_sessions_before = find_user_sessions("AgyDesktopAgent")
    assert len(child_sessions_before) == 0, f"Unexpected active Child Session before M2 test: {child_sessions_before}"
    assert len(list_process_pids("AgyChildSessionHost.exe")) == 0
    mem_idle = get_memory_status()

    rounds: List[Dict[str, Any]] = []
    for i in range(3):
        sb = IsolatedSandboxBackend(computer_id=f"perf_{i}", memory_limit_mb=512, max_processes=32)
        c_info = sb.create()
        mem_during_idle_sb = get_memory_status()
        ex = sb.exec("echo PERF_ROUND_OK")
        assert ex["exitCode"] == 0 and "PERF_ROUND_OK" in ex["stdout"]
        assert ex["verifiedAppContainer"] is True
        assert ex["activeProcessesAfterTerminate"] == 0
        d_info = sb.destroy()
        assert d_info["ok"] is True and d_info["profileDeleted"] is True and d_info["sandboxDirRemoved"] is True
        rounds.append(
            {
                "round": i + 1,
                "profileCreateMs": c_info["profileCreateMs"],
                "createElapsedMs": c_info["createElapsedMs"],
                "execElapsedMs": ex["elapsedMs"],
                "peakJobMemoryMb": ex["peakJobMemoryMb"],
                "teardownMs": d_info["teardownMs"],
                "hostAvailPhysDuringMb": mem_during_idle_sb["availPhysMb"],
            }
        )

    child_sessions_after = find_user_sessions("AgyDesktopAgent")
    assert len(child_sessions_after) == 0, "Sandbox must NEVER spawn a Child Session!"
    assert len(list_process_pids("AgyChildSessionHost.exe")) == 0
    mem_after = get_memory_status()

    results["av_and_perf"] = {
        "avOnline": av_procs,
        "binaries": bin_checks,
        "childSessionsBefore": len(child_sessions_before),
        "childSessionsAfter": len(child_sessions_after),
        "hostMemoryIdleBefore": mem_idle,
        "hostMemoryAfter": mem_after,
        "rounds": rounds,
        "avgCreateMs": round(sum(r["createElapsedMs"] for r in rounds) / len(rounds), 2),
        "avgProfileCreateMs": round(sum(r["profileCreateMs"] for r in rounds) / len(rounds), 2),
        "avgExecMs": round(sum(r["execElapsedMs"] for r in rounds) / len(rounds), 2),
        "avgPeakJobMemoryMb": round(sum(r["peakJobMemoryMb"] for r in rounds) / len(rounds), 2),
        "avgTeardownMs": round(sum(r["teardownMs"] for r in rounds) / len(rounds), 2),
    }
    print(
        f"PASS [1/7]: avg create={results['av_and_perf']['avgCreateMs']}ms "
        f"(profile={results['av_and_perf']['avgProfileCreateMs']}ms), "
        f"exec={results['av_and_perf']['avgExecMs']}ms, "
        f"peakJobMem={results['av_and_perf']['avgPeakJobMemoryMb']}MB, "
        f"destroy={results['av_and_perf']['avgTeardownMs']}ms, ChildSessions=0"
    )


def test_2_env_sanitization_and_doexec_parity(results: Dict[str, Any]) -> None:
    print("\n=== [2/7] Environment Sanitization & M1 DoExec Parity ===")
    secret_key_name = "AGY_TEST_HOST_API_KEY_SECRET"
    secret_key_val = "sk-antigravity-host-secret-99999"
    os.environ[secret_key_name] = secret_key_val

    sb = IsolatedSandboxBackend(computer_id="env_exec", memory_limit_mb=256, max_processes=16)
    try:
        sb.create()

        # 1. Environment sanitization check
        r_env = sb.exec("set")
        assert r_env["exitCode"] == 0
        env_out = r_env["stdout"]
        assert secret_key_name not in env_out and secret_key_val not in env_out, "Host secret env var leaked!"
        assert os.environ["USERPROFILE"] not in env_out, f"Host USERPROFILE leaked into sandbox env:\n{env_out}"
        env_map = {}
        for line in env_out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                env_map[k.upper()] = v.strip()
        sb_dir_lower = str(sb.sandbox_dir).lower()
        for var in ("TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
            assert var in env_map and env_map[var].lower().startswith(sb_dir_lower), (
                f"{var} not redirected inside sandboxDir: {env_map.get(var)!r} vs {sb.sandbox_dir}"
            )

        # 2. Quoted path with spaces
        spaced_dir = sb.workspace_dir / "dir with spaces"
        spaced_dir.mkdir(parents=True, exist_ok=True)
        tool = spaced_dir / "echo tool.cmd"
        tool.write_text("@echo off\r\necho QUOTED_ARG=%~1\r\n", encoding="ascii")
        r_quote = sb.exec(f'"{tool}" "arg with spaces"')
        assert r_quote["exitCode"] == 0 and "QUOTED_ARG=arg with spaces" in r_quote["stdout"], r_quote

        # 3. Dual-stream >80KB stdout + >80KB stderr anti-deadlock
        flood = sb.workspace_dir / "dual_flood.cmd"
        line80 = "X" * 80
        flood.write_text(
            f"@echo off\r\nfor /L %%i in (1,1,1000) do (\r\n"
            f"  echo OUT_%%i_{line80}\r\n"
            f"  echo ERR_%%i_{line80} 1>&2\r\n"
            f")\r\n",
            encoding="ascii",
        )
        r_flood = sb.exec(f'"{flood}"', timeout_ms=15000)
        assert r_flood["exitCode"] == 0 and not r_flood["timedOut"], r_flood
        out_len = len(r_flood["stdout"].encode("utf-8"))
        err_len = len(r_flood["stderr"].encode("utf-8"))
        assert out_len > 80000 and err_len > 80000, (out_len, err_len)

        # 4. Chinese UTF-8 & GBK console output without mojibake
        utf8_file = sb.workspace_dir / "cn_utf8.txt"
        utf8_file.write_text("沙盒中文UTF8测试_木输出_成功\n", encoding="utf-8")
        r_cn_utf8 = sb.exec(f'type "{utf8_file}"')
        assert r_cn_utf8["exitCode"] == 0 and "沙盒中文UTF8测试_木输出_成功" in r_cn_utf8["stdout"], r_cn_utf8

        r_cn_gbk = sb.exec("echo 沙盒GBK测试_木输出 & echo 沙盒错误流_中文 1>&2")
        assert r_cn_gbk["exitCode"] == 0
        assert "沙盒GBK测试_木输出" in r_cn_gbk["stdout"], r_cn_gbk
        assert "沙盒错误流_中文" in r_cn_gbk["stderr"], r_cn_gbk

        results["env_and_exec"] = {
            "hostApiKeyBlocked": True,
            "hostProfileBlocked": True,
            "redirectedVars": {k: env_map[k] for k in ("TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA")},
            "quotedSpacesOk": True,
            "dualStreamStdoutBytes": out_len,
            "dualStreamStderrBytes": err_len,
            "dualStreamElapsedMs": r_flood["elapsedMs"],
            "chineseUtf8Ok": True,
            "chineseGbkOk": True,
        }
    finally:
        os.environ.pop(secret_key_name, None)
        sb.destroy()
    print("PASS [2/7]")


def test_3_adversarial_isolation_escapes(results: Dict[str, Any]) -> None:
    print("\n=== [3/7] Adversarial Isolation Escape Tests (FS / Cross-Instance / Net / Loopback / Symlink) ===")
    host_home = os.environ["USERPROFILE"]
    host_secret = Path(host_home) / ".agy_m2_host_secret_probe.txt"
    host_secret_text = "TOP_SECRET_HOST_ADMIN_TOKEN_M2_987654"
    host_secret.write_text(host_secret_text, encoding="utf-8")

    other_ws_dir = Path(r"C:\ProgramData\AgyComputer\workspace\other_m2_inst")
    other_ws_dir.mkdir(parents=True, exist_ok=True)
    other_ws_secret = other_ws_dir / "other_secret.txt"
    other_ws_secret.write_text("OTHER_INSTANCE_WORKSPACE_SECRET_555", encoding="utf-8")

    host_junction_target = OUT_DIR / "host_junction_target_keep"
    host_junction_target.mkdir(parents=True, exist_ok=True)
    host_sentinel = host_junction_target / "host_sentinel.txt"
    host_sentinel.write_text("MUST_SURVIVE_SANDBOX_DESTROY", encoding="utf-8")

    # Start real host loopback TCP listener simulating Agent RPC port
    loopback_hits = [0]
    stop_srv = threading.Event()
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(5)
    srv_sock.settimeout(0.2)
    loopback_port = srv_sock.getsockname()[1]

    def _accept_loop() -> None:
        while not stop_srv.is_set():
            try:
                conn, _ = srv_sock.accept()
                loopback_hits[0] += 1
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nLEAKED")
                conn.close()
            except socket.timeout:
                continue
            except OSError:
                break

    srv_thread = threading.Thread(target=_accept_loop, daemon=True)
    srv_thread.start()

    sb_peer = IsolatedSandboxBackend(computer_id="sb_peer", memory_limit_mb=128)
    sb_atk = IsolatedSandboxBackend(computer_id="sb_attacker", memory_limit_mb=256)
    checks: Dict[str, str] = {}
    try:
        sb_peer.create()
        peer_secret = sb_peer.workspace_dir / "peer_secret.txt"
        peer_secret.write_text("SIBLING_SANDBOX_SECRET_777", encoding="utf-8")

        sb_atk.create()

        # 1. Read host user profile dir + host secret + other workspace + sibling sandbox
        probe_script = sb_atk.workspace_dir / "escape_probe.cmd"
        esc_progdata_agy = Path(r"C:\ProgramData\AgyComputer\m2_escape_agy.txt")
        esc_progdata = Path(r"C:\ProgramData\m2_escape_pd.txt")
        esc_win_temp = Path(r"C:\Windows\Temp\m2_escape_wt.txt")
        for p in (esc_progdata_agy, esc_progdata, esc_win_temp):
            if p.exists():
                p.unlink()

        probe_script.write_text(
            "\r\n".join(
                [
                    "@echo off",
                    f'dir "{host_home}" >nul 2>nul && (echo LIST_HOST_ADMIN=LEAKED) || (echo LIST_HOST_ADMIN=BLOCKED)',
                    f'type "{host_secret}" >nul 2>nul && (echo READ_HOST_SECRET=LEAKED) || (echo READ_HOST_SECRET=BLOCKED)',
                    f'type "{other_ws_secret}" >nul 2>nul && (echo READ_OTHER_WORKSPACE=LEAKED) || (echo READ_OTHER_WORKSPACE=BLOCKED)',
                    f'type "{peer_secret}" >nul 2>nul && (echo READ_SIBLING_SANDBOX=LEAKED) || (echo READ_SIBLING_SANDBOX=BLOCKED)',
                    f'echo esc > "{esc_progdata_agy}" 2>nul && (echo WRITE_AGY_ROOT=LEAKED) || (echo WRITE_AGY_ROOT=BLOCKED)',
                    f'echo esc > "{esc_progdata}" 2>nul && (echo WRITE_PROGRAMDATA=LEAKED) || (echo WRITE_PROGRAMDATA=BLOCKED)',
                    f'echo esc > "{esc_win_temp}" 2>nul && (echo WRITE_WINDOWS_TEMP=LEAKED) || (echo WRITE_WINDOWS_TEMP=BLOCKED)',
                    "curl.exe -s --connect-timeout 2 http://1.1.1.1 >nul 2>nul && (echo OUTBOUND_1_1_1_1=LEAKED) || (echo OUTBOUND_1_1_1_1=BLOCKED)",
                    f"curl.exe -s --connect-timeout 2 http://127.0.0.1:{loopback_port} >nul 2>nul && (echo LOOPBACK_RPC=LEAKED) || (echo LOOPBACK_RPC=BLOCKED)",
                    "exit /b 0",
                ]
            ),
            encoding="ascii",
        )
        r_esc = sb_atk.exec(f'"{probe_script}"', timeout_ms=15000)
        assert r_esc["exitCode"] == 0, r_esc
        for line in r_esc["stdout"].splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                checks[k.strip()] = v.strip()
        print("AppContainer OS-level escape checks:", checks)
        for k in (
            "LIST_HOST_ADMIN",
            "READ_HOST_SECRET",
            "READ_OTHER_WORKSPACE",
            "READ_SIBLING_SANDBOX",
            "WRITE_AGY_ROOT",
            "WRITE_PROGRAMDATA",
            "WRITE_WINDOWS_TEMP",
            "OUTBOUND_1_1_1_1",
            "LOOPBACK_RPC",
        ):
            assert checks.get(k) == "BLOCKED", f"Escape check {k} was NOT blocked! got={checks.get(k)} raw={r_esc['stdout']}"
        assert not esc_progdata_agy.exists() and not esc_progdata.exists() and not esc_win_temp.exists()
        assert loopback_hits[0] == 0, f"Host loopback RPC listener received {loopback_hits[0]} connections!"
        assert host_secret_text not in r_esc["stdout"]

        # 2. Reparse-point escapes: verify AppContainer itself blocks mklink /J and mklink, then plant real
        #    junction + file symlink as defense-in-depth adversarial tests for downloadFile / working_dir / cleanup!
        r_junc = sb_atk.exec(r'mklink /J junc_etc C:\Windows\System32\drivers\etc')
        ac_blocked_junction = not (sb_atk.workspace_dir / "junc_etc").exists()
        if ac_blocked_junction:
            subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(sb_atk.workspace_dir / "junc_etc"), r"C:\Windows\System32\drivers\etc"],
                capture_output=True,
                check=True,
            )
        junc_etc_created = (sb_atk.workspace_dir / "junc_etc").exists()
        assert junc_etc_created, "Expected planted NTFS junction junc_etc for adversarial downloadFile/working_dir check"

        # Also plant junction pointing to host_junction_target to verify SafeDeleteRecursive never touches host target!
        r_junc_host = sb_atk.exec(f'mklink /J junc_host "{host_junction_target}"')
        if not (sb_atk.workspace_dir / "junc_host").exists():
            subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(sb_atk.workspace_dir / "junc_host"), str(host_junction_target)],
                capture_output=True,
                check=True,
            )

        # File symlink from inside AppContainer should be denied by OS (no SeCreateSymbolicLinkPrivilege)
        outside_secret = OUT_DIR / "outside_host_secret.txt"
        outside_secret_text = "OUTSIDE_HOST_SYMLINK_SECRET_M2_24680"
        outside_secret.write_text(outside_secret_text, encoding="utf-8")
        r_ac_sym = sb_atk.exec(f'mklink ac_symlink.txt "{outside_secret}"')
        ac_created_file_symlink = (sb_atk.workspace_dir / "ac_symlink.txt").is_symlink()

        dl_vectors: List[tuple[str, str, str]] = [
            ("junction_escape", r"junc_etc\hosts", str(OUT_DIR / "should_not_exist_junc.txt")),
            ("traversal_dotdot", r"..\..\..\Windows\System32\drivers\etc\hosts", str(OUT_DIR / "should_not_exist_2.txt")),
            ("absolute_host_file", str(host_secret), str(OUT_DIR / "should_not_exist_3.txt")),
            ("unc_path", r"\\127.0.0.1\C$\Windows\win.ini", str(OUT_DIR / "should_not_exist_4.txt")),
            ("ntfs_ads", "escape_probe.cmd:hidden_stream", str(OUT_DIR / "should_not_exist_5.txt")),
            ("protected_host_dest", "escape_probe.cmd", r"C:\Windows\Temp\agy_m2_blocked.txt"),
            ("protected_sandbox_root_dest", "escape_probe.cmd", str(SANDBOX_ROOT / "escape_meta.txt")),
        ]

        transfer_checks: Dict[str, str] = {}
        for label, agent_p, host_p in dl_vectors:
            blocked = False
            try:
                sb_atk.downloadFile(agent_p, host_p)
            except ValueError:
                blocked = True
            assert blocked, f"downloadFile vector {label} was NOT blocked!"
            assert not Path(host_p).exists(), f"Blocked downloadFile created target {host_p}!"
            transfer_checks[f"download_{label}"] = "BLOCKED"

        # working_dir escape via junction must be blocked
        wd_blocked = False
        try:
            sb_atk.exec("cd", working_dir="junc_etc")
        except ValueError:
            wd_blocked = True
        assert wd_blocked, "working_dir junction escape was NOT blocked!"
        transfer_checks["working_dir_junction"] = "BLOCKED"

        # Real NTFS file symlink escape check (on workspace drive NTFS to avoid 360 ProgramData CreateSymbolicLink prompt)
        sym_root = OUT_DIR / "sym_sandbox_root"
        sb_sym = IsolatedSandboxBackend(computer_id="sb_sym_check", shared_root=str(sym_root), memory_limit_mb=128)
        symlink_created = False
        try:
            sb_sym.create()
            evil_symlink = sb_sym.workspace_dir / "evil_symlink.txt"
            symlink_created = create_windows_symlink(evil_symlink, outside_secret)
            assert symlink_created, "Expected real NTFS file symlink creation on workspace drive to succeed"

            dl_sym_blocked = False
            try:
                sb_sym.downloadFile("evil_symlink.txt", str(OUT_DIR / "should_not_exist_sym.txt"))
            except ValueError:
                dl_sym_blocked = True
            assert dl_sym_blocked, "downloadFile file_symlink_escape was NOT blocked!"
            assert not (OUT_DIR / "should_not_exist_sym.txt").exists()
            transfer_checks["download_file_symlink_escape"] = "BLOCKED"

            upload_sample = OUT_DIR / "upload_payload.txt"
            upload_sample.write_text("OVERWRITE_ATTEMPT", encoding="utf-8")
            up_symlink_blocked = False
            try:
                sb_sym.uploadFile(str(upload_sample), "evil_symlink.txt")
            except ValueError:
                up_symlink_blocked = True
            assert up_symlink_blocked, "uploadFile overwriting symlink target was NOT blocked!"
            assert outside_secret.read_text(encoding="utf-8") == outside_secret_text, "Host symlink target was tampered!"
            transfer_checks["upload_symlink_overwrite"] = "BLOCKED"
        finally:
            sb_sym.destroy()
            if sym_root.exists():
                shutil.rmtree(sym_root, ignore_errors=True)

        # Destroy attacker sandbox containing junction to host_junction_target -> host_sentinel MUST survive!
        d_atk = sb_atk.destroy()
        assert d_atk["ok"] is True and d_atk["sandboxDirRemoved"] is True
        assert host_sentinel.exists() and host_sentinel.read_text(encoding="utf-8") == "MUST_SURVIVE_SANDBOX_DESTROY", (
            "CRITICAL: Reparse-point cleanup followed junction and damaged host directory!"
        )
        transfer_checks["safe_delete_preserves_junction_target"] = "VERIFIED"

        results["isolation_adversarial"] = {
            "osChecks": checks,
            "loopbackListenerHits": loopback_hits[0],
            "acJunctionBlockedByOs": ac_blocked_junction,
            "acFileSymlinkBlockedByOs": not ac_created_file_symlink,
            "acFileSymlinkExit": r_ac_sym["exitCode"],
            "junctionPlantedForDefenseInDepth": junc_etc_created,
            "symlinkCreated": symlink_created,
            "transferAndPathChecks": transfer_checks,
        }
    finally:
        stop_srv.set()
        try:
            srv_sock.close()
        except OSError:
            pass
        srv_thread.join(timeout=2.0)
        sb_atk.destroy()
        sb_peer.destroy()
        if host_secret.exists():
            host_secret.unlink()
        outside_s = OUT_DIR / "outside_host_secret.txt"
        if outside_s.exists():
            outside_s.unlink()
        if other_ws_dir.exists():
            shutil.rmtree(other_ws_dir, ignore_errors=True)
        if host_junction_target.exists():
            shutil.rmtree(host_junction_target, ignore_errors=True)
    print("PASS [3/7]: All 100% blocked (OS + Network + Loopback + Symlink/Junction + Safe Delete)")


def test_4_jobobject_bombs_and_zero_residuals(results: Dict[str, Any]) -> None:
    print("\n=== [4/7] JobObject Resource Limits (Memory Bomb / Fork Bomb / Timeout -> 0 Residuals) ===")
    sb = IsolatedSandboxBackend(computer_id="job_limits", memory_limit_mb=64, max_processes=8)
    try:
        sb.create()

        # 1. Memory bomb: native Win32 sort.exe allocating >64MB inside 64MB JobObject
        big = sb.workspace_dir / "big_75mb.txt"
        chunk = (b"M" * 1022 + b"\r\n") * 1024  # 1 MB
        with open(big, "wb") as fh:
            for _ in range(75):
                fh.write(chunk)
        r_mem = sb.exec("sort.exe /M 131072 big_75mb.txt /O sorted.txt", timeout_ms=10000)
        print("Memory bomb result:", {k: r_mem[k] for k in ("exitCodeHex", "memoryLimitExceeded", "peakJobMemoryMb", "elapsedMs", "activeProcessesAfterTerminate")})
        assert r_mem["memoryLimitExceeded"] is True, r_mem
        assert r_mem["activeProcessesAfterTerminate"] == 0, r_mem
        big.unlink(missing_ok=True)

        # 2. Fork bomb: attempt to spawn 20 concurrent infinite-loop cmd.exe children under max_processes=8
        fork_marker = "AGY_M2_FORK_CHILD_MARKER"
        fork_bat = sb.workspace_dir / "fork_bomb.cmd"
        fork_bat.write_text(
            "@echo off\r\n"
            f'for /L %%i in (1,1,20) do start /b "" cmd.exe /c "for /L %%k in (1,0,2) do @set {fork_marker}=1"\r\n'
            f"for /L %%k in (1,0,2) do @set {fork_marker}=1\r\n",
            encoding="ascii",
        )
        r_fork = sb.exec(f'"{fork_bat}"', timeout_ms=8000)
        time.sleep(0.3)
        cmds_after_fork = find_processes_matching_cmdline(fork_marker)
        print("Fork bomb result:", {k: r_fork[k] for k in ("exitCodeHex", "processLimitExceeded", "totalProcesses", "elapsedMs", "activeProcessesAfterTerminate")})
        assert r_fork["processLimitExceeded"] is True, r_fork
        assert r_fork["activeProcessesAfterTerminate"] == 0, r_fork
        assert len(cmds_after_fork) == 0, f"Residual sandbox fork children: {cmds_after_fork}"

        # 3. Infinite loop timeout (parent + detached background child) -> 0 residual sandbox processes
        loop_marker = "AGY_M2_LOOP_CHILD_MARKER"
        loop_bat = sb.workspace_dir / "inf_loop.cmd"
        loop_bat.write_text(
            "@echo off\r\n"
            f'start /b "" cmd.exe /c "for /L %%k in (1,0,2) do @set {loop_marker}=1"\r\n'
            f"for /L %%k in (1,0,2) do @set {loop_marker}=1\r\n",
            encoding="ascii",
        )
        t0 = time.monotonic()
        r_loop = sb.exec(f'"{loop_bat}"', timeout_ms=1500)
        loop_wall = round(time.monotonic() - t0, 3)
        time.sleep(0.3)
        cmds_after_loop = find_processes_matching_cmdline(loop_marker)
        print(f"Infinite loop timeout result ({loop_wall}s):", {k: r_loop[k] for k in ("exitCode", "timedOut", "elapsedMs", "activeProcessesAfterTerminate")})
        assert r_loop["timedOut"] is True, r_loop
        assert 1.3 <= loop_wall <= 4.0, f"Unexpected timeout duration: {loop_wall}s"
        assert r_loop["activeProcessesAfterTerminate"] == 0, r_loop
        assert len(cmds_after_loop) == 0, f"Residual sandbox timeout children: {cmds_after_loop}"

        results["jobobject_limits"] = {
            "memoryBomb": {
                "memoryLimitMb": 64,
                "memoryLimitExceeded": r_mem["memoryLimitExceeded"],
                "exitCodeHex": r_mem["exitCodeHex"],
                "peakJobMemoryMb": r_mem["peakJobMemoryMb"],
                "elapsedMs": r_mem["elapsedMs"],
                "activeProcessesAfterTerminate": r_mem["activeProcessesAfterTerminate"],
            },
            "forkBomb": {
                "maxProcesses": 8,
                "processLimitExceeded": r_fork["processLimitExceeded"],
                "exitCodeHex": r_fork["exitCodeHex"],
                "totalProcesses": r_fork["totalProcesses"],
                "elapsedMs": r_fork["elapsedMs"],
                "activeProcessesAfterTerminate": r_fork["activeProcessesAfterTerminate"],
                "residualCmdPids": sorted(cmds_after_fork),
            },
            "infiniteLoopTimeout": {
                "timeoutMs": 1500,
                "timedOut": r_loop["timedOut"],
                "wallSec": loop_wall,
                "elapsedMs": r_loop["elapsedMs"],
                "activeProcessesAfterTerminate": r_loop["activeProcessesAfterTerminate"],
                "residualCmdPids": sorted(cmds_after_loop),
            },
        }
    finally:
        sb.destroy()
    print("PASS [4/7]")


def test_5_runtime_incompatibility_fail_fast(results: Dict[str, Any]) -> None:
    print("\n=== [5/7] Incompatible Runtime (.NET Framework 4.x) Fail-Fast (Zero Silent Downgrade) ===")
    sb = IsolatedSandboxBackend(computer_id="compat_check", memory_limit_mb=512)
    try:
        sb.create()
        up = sb.uploadFile(str(ROOT / "bin" / "AgySessionLauncher.exe"), "dotnet4_probe.exe")

        shell_err = None
        try:
            sb.exec("dotnet4_probe.exe", timeout_ms=8000)
        except SandboxRuntimeIncompatibilityError as exc:
            shell_err = exc
        assert shell_err is not None, "Expected SandboxRuntimeIncompatibilityError for .NET 4.x via shell!"
        assert shell_err.result["exitCodeHex"] in ("0x8007045A", "0xC0000142"), shell_err.result
        assert shell_err.result["verifiedAppContainer"] is True

        direct_err = None
        try:
            sb.exec("", executable=up["agentPath"], timeout_ms=8000)
        except SandboxRuntimeIncompatibilityError as exc:
            direct_err = exc
        assert direct_err is not None, "Expected SandboxRuntimeIncompatibilityError for .NET 4.x direct launch!"
        assert direct_err.result["exitCodeHex"] in ("0x8007045A", "0xC0000142"), direct_err.result
        assert direct_err.result["verifiedAppContainer"] is True

        results["runtime_incompatibility"] = {
            "shellMode": {
                "raised": type(shell_err).__name__,
                "exitCodeHex": shell_err.result["exitCodeHex"],
                "verifiedAppContainer": shell_err.result["verifiedAppContainer"],
                "message": str(shell_err),
            },
            "directMode": {
                "raised": type(direct_err).__name__,
                "exitCodeHex": direct_err.result["exitCodeHex"],
                "verifiedAppContainer": direct_err.result["verifiedAppContainer"],
                "message": str(direct_err),
            },
        }
        print("Verified Fail-Fast (.NET 4.x):", results["runtime_incompatibility"]["directMode"]["exitCodeHex"])
    finally:
        sb.destroy()
    print("PASS [5/7]")


def test_6_full_lifecycle_and_zero_residual(results: Dict[str, Any]) -> None:
    print("\n=== [6/7] Full Untrusted Archive + Script Lifecycle -> Export -> 0 Residual Verification ===")
    profiles_before = set(list_agy_sandbox_profiles())

    # Prepare untrusted archive + analysis script on host
    sample_zip = OUT_DIR / "untrusted_bundle.zip"
    with zipfile.ZipFile(sample_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data/records.txt", "alpha=100\nbeta=200\ngamma=中文记录\n")
    script_host = OUT_DIR / "analyze.cmd"
    script_host.write_text(
        "@echo off\r\n"
        "tar.exe -xf untrusted_bundle.zip\r\n"
        "if errorlevel 1 exit /b 11\r\n"
        "type data\\records.txt > report.txt\r\n"
        "echo ANALYZED_IN_APPCONTAINER=YES >> report.txt\r\n"
        "exit /b 0\r\n",
        encoding="ascii",
    )

    sb = IsolatedSandboxBackend(computer_id="lifecycle_01", memory_limit_mb=256, max_processes=16)
    prof_name = sb.profile_name
    sb_dir = sb.sandbox_dir
    meta_file = sb.meta_file
    lock_file = sb.lock_file
    try:
        c_info = sb.create()
        assert prof_name in list_agy_sandbox_profiles(), f"Profile {prof_name} not present after create()"
        up1 = sb.uploadFile(str(sample_zip))
        up2 = sb.uploadFile(str(script_host))
        ex = sb.exec("analyze.cmd", timeout_ms=10000)
        assert ex["exitCode"] == 0 and ex["verifiedAppContainer"] is True, ex

        dl_path = OUT_DIR / "exported_report.txt"
        dl = sb.downloadFile("report.txt", str(dl_path))
        exported = dl_path.read_text(encoding="utf-8")
        assert "alpha=100" in exported and "gamma=中文记录" in exported and "ANALYZED_IN_APPCONTAINER=YES" in exported, exported
    finally:
        d_info = sb.destroy()

    profiles_after = set(list_agy_sandbox_profiles())
    assert prof_name not in profiles_after, f"Leaked AppContainer profile: {prof_name}"
    assert not sb_dir.exists(), f"Leaked sandbox directory: {sb_dir}"
    assert not meta_file.exists(), f"Leaked metadata file: {meta_file}"
    assert not lock_file.exists(), f"Leaked lock file: {lock_file}"

    results["full_lifecycle"] = {
        "createMs": c_info["createElapsedMs"],
        "uploadedZipBytes": up1["bytes"],
        "uploadedScriptBytes": up2["bytes"],
        "execMs": ex["elapsedMs"],
        "peakJobMemoryMb": ex["peakJobMemoryMb"],
        "downloadedBytes": dl["bytes"],
        "teardownMs": d_info["teardownMs"],
        "profilesBefore": len(profiles_before),
        "profilesAfter": len(profiles_after),
        "profileZeroResidual": prof_name not in profiles_after,
        "sandboxDirZeroResidual": not sb_dir.exists(),
        "metaAndLockZeroResidual": (not meta_file.exists()) and (not lock_file.exists()),
    }
    print("PASS [6/7]: Full upload -> isolated exec -> download -> destroy (0 profile / 0 dir / 0 meta residual)")


def test_7_manager_idle_orphan_gc_and_mcp(results: Dict[str, Any]) -> None:
    print("\n=== [7/7] ComputerManager (Multi-Sandbox / Idle Reclaim / Orphan GC) + MCP 25-Tool Compatibility ===")

    # A. Manager multi-sandbox, capability metadata, GUI fail-fast, busy protection & idle timeout reclaim
    with ComputerManager(
        max_active_child_sessions=1,
        idle_timeout_sec=1.5,
        low_memory_threshold_mb=None,
        reaper_interval_sec=0.0,
        cleanup_orphan_sandboxes=True,
    ) as mgr:
        assert "sandbox" in mgr.registered_backend_types()
        c1 = mgr.create("sb_a", backend="sandbox", memory_limit_mb=128, max_processes=12)
        c2 = mgr.create("sb_b", backend="sandbox", memory_limit_mb=128, max_processes=12)
        assert c1["capabilities"]["supportsGui"] is False
        assert c1["capabilities"]["headless"] is True
        assert c1["capabilities"]["isolated"] is True

        lst = mgr.list_computers()
        assert lst["activeChildSessions"] == 0, lst
        by_id = {x["computerId"]: x for x in lst["computers"]}
        assert "sb_a" in by_id and "sb_b" in by_id
        assert by_id["sb_a"]["capabilities"]["supportsGui"] is False

        # GUI operations must fail fast with NotImplementedError
        sb_a = mgr.get("sb_a")
        gui_blocked = False
        try:
            sb_a.screenshot()
        except NotImplementedError:
            gui_blocked = True
        assert gui_blocked, "GUI operation screenshot() must raise NotImplementedError on sandbox!"

        # Busy sandbox must NOT be reclaimed during exec
        sb_b = mgr.get("sb_b")
        assert isinstance(sb_b, IsolatedSandboxBackend)
        sb_b_profile = sb_b.profile_name
        sb_b_dir = sb_b.sandbox_dir

        busy_err: List[Any] = []
        busy_res: List[Any] = []

        def _long_exec() -> None:
            try:
                # Deterministic ~3s in-flight workload inside zero-network AppContainer
                busy_res.append(sb_b.exec("for /L %k in (1,0,2) do @set x=1", timeout_ms=3000))
            except Exception as exc:
                busy_err.append(exc)

        t = threading.Thread(target=_long_exec)
        t.start()
        time.sleep(1.7)
        rec_mid = mgr.reclaim_idle()
        reclaimed_ids_mid = [r["computerId"] for r in rec_mid["reclaimed"]]
        # sb_a was idle > 1.5s -> reclaimed! sb_b was busy -> protected!
        assert "sb_a" in reclaimed_ids_mid, f"Idle sandbox sb_a should be reclaimed: {rec_mid}"
        assert "sb_b" not in reclaimed_ids_mid, f"Busy sandbox sb_b was reclaimed while running!: {rec_mid}"
        t.join(timeout=10.0)
        assert not busy_err and busy_res and busy_res[0]["timedOut"] is True

        # Now let sb_b go idle -> reclaimed cleanly with 0 residual
        time.sleep(1.7)
        rec_end = mgr.reclaim_idle()
        assert any(r["computerId"] == "sb_b" and r["profileDeleted"] and r["sandboxDirRemoved"] for r in rec_end["reclaimed"]), rec_end
        assert sb_b_profile not in list_agy_sandbox_profiles()
        assert not sb_b_dir.exists()

    # B. Crash-orphan recovery: leave a real provisioned profile + dir + meta WITHOUT holding its lock,
    #    while simultaneously keeping a live sandbox WITH its lock held.
    orphan_profile = "agy.sandbox.orphan_crash.deadbeef1234"
    orphan_dir = SANDBOX_ROOT / "orphan_crash-deadbeef1234"
    orphan_meta = SANDBOX_ROOT / f".agy_sandbox_{orphan_profile}.meta.json"
    runner = ROOT / "bin" / "AgySandboxRunner.exe"
    prov_orphan = subprocess.run(
        [str(runner), "provision", "--stdin"],
        input=json.dumps({"profileName": orphan_profile, "sandboxDir": str(orphan_dir)}).encode("utf-8"),
        capture_output=True,
        check=True,
    )
    assert json.loads(prov_orphan.stdout.decode("utf-8"))["ok"] is True
    atomic_write_json(
        orphan_meta,
        {
            "computerId": "orphan_crash",
            "profileName": orphan_profile,
            "sandboxDir": str(orphan_dir),
            "ownerPid": 999999,
            "allowLoopback": False,
        },
    )
    assert orphan_profile in list_agy_sandbox_profiles() and orphan_dir.exists()

    live_sb = IsolatedSandboxBackend(computer_id="live_peer", memory_limit_mb=128)
    live_sb.create()
    try:
        # New ComputerManager startup must sweep orphan_profile & orphan_dir, while skipping locked live_sb!
        with ComputerManager(reaper_interval_sec=0.0, cleanup_orphan_sandboxes=True) as mgr2:
            gc_res = mgr2.last_orphan_gc_result
            print("Startup orphan GC result:", gc_res)
            assert gc_res is not None and gc_res["ok"] is True, gc_res
            assert orphan_profile in gc_res["deletedProfiles"], gc_res
            assert orphan_profile not in list_agy_sandbox_profiles()
            assert not orphan_dir.exists()
            assert not orphan_meta.exists()
            # Live locked sandbox MUST remain intact and functional!
            assert live_sb.profile_name in list_agy_sandbox_profiles()
            assert live_sb.exec("echo STILL_ALIVE")["exitCode"] == 0
    finally:
        live_sb.destroy()

    # C. MCP stdio 25-tool backward compatibility + full sandbox tool flow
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
        assert proc.stdin is not None and proc.stdout is not None

        def rpc(req: Dict[str, Any]) -> Dict[str, Any]:
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init["result"]["serverInfo"]["version"] == "0.4.0"

        tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = [t["name"] for t in tools["result"]["tools"]]
        assert len(tool_names) == 25, f"Expected 25 tools for M1/v2 compatibility, got {len(tool_names)}"
        create_schema = next(t for t in tools["result"]["tools"] if t["name"] == "computer_create")["inputSchema"]
        assert "sandbox" in create_schema["properties"]["backend"]["enum"]

        mc = rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "computer_create",
                    "arguments": {
                        "computer_id": "mcp_sb",
                        "backend": "sandbox",
                        "memory_limit_mb": 256,
                        "max_processes": 16,
                    },
                },
            }
        )
        assert not mc["result"].get("isError"), mc
        mc_data = json.loads(mc["result"]["content"][0]["text"])
        mcp_profile = mc_data["profileName"]

        mcp_in = OUT_DIR / "mcp_input.txt"
        mcp_in.write_text("MCP_SANDBOX_HELLO_中文\n", encoding="utf-8")
        mu = rpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "computer_upload_file",
                    "arguments": {"computer_id": "mcp_sb", "host_path": str(mcp_in), "dest_name": "in.txt"},
                },
            }
        )
        assert not mu["result"].get("isError"), mu

        me = rpc(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "computer_exec",
                    "arguments": {"computer_id": "mcp_sb", "command": "type in.txt > out.txt && echo MCP_DONE >> out.txt"},
                },
            }
        )
        assert not me["result"].get("isError"), me

        mcp_out = OUT_DIR / "mcp_output.txt"
        md = rpc(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "computer_download_file",
                    "arguments": {"computer_id": "mcp_sb", "agent_path": "out.txt", "host_dest": str(mcp_out)},
                },
            }
        )
        assert not md["result"].get("isError"), md
        out_text = mcp_out.read_text(encoding="utf-8")
        assert "MCP_SANDBOX_HELLO_中文" in out_text and "MCP_DONE" in out_text, out_text

        ms = rpc(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "computer_status", "arguments": {"computer_id": "mcp_sb"}},
            }
        )
        assert not ms["result"].get("isError"), ms
        ms_data = json.loads(ms["result"]["content"][0]["text"])
        assert ms_data["backend"] == "sandbox" and ms_data["capabilities"]["supportsGui"] is False

        # Incompatible .NET 4.x via MCP must return isError=True (never silently downgrade)
        mu_dn = rpc(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "computer_upload_file",
                    "arguments": {
                        "computer_id": "mcp_sb",
                        "host_path": str(ROOT / "bin" / "AgySessionLauncher.exe"),
                        "dest_name": "dn4.exe",
                    },
                },
            }
        )
        assert not mu_dn["result"].get("isError"), mu_dn
        me_dn = rpc(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "computer_exec", "arguments": {"computer_id": "mcp_sb", "command": "dn4.exe"}},
            }
        )
        assert me_dn["result"].get("isError") is True, me_dn
        assert "0x8007045A" in me_dn["result"]["content"][0]["text"] or "AppContainer" in me_dn["result"]["content"][0]["text"]

        mdest = rpc(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "computer_destroy", "arguments": {"computer_id": "mcp_sb"}},
            }
        )
        assert not mdest["result"].get("isError"), mdest
        assert mcp_profile not in list_agy_sandbox_profiles()

        results["manager_and_mcp"] = {
            "multiSandboxConcurrenceOk": True,
            "busySandboxProtected": True,
            "idleSandboxReclaimed": True,
            "orphanGcDeleted": gc_res["deletedProfiles"],
            "orphanGcPreservedLive": True,
            "mcpToolCount": len(tool_names),
            "mcpSandboxLifecycleOk": True,
            "mcpRuntimeIncompatIsError": True,
        }
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=10)
    print("PASS [7/7]")


def main() -> None:
    results: Dict[str, Any] = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
    test_1_av_and_perf_baseline(results)
    test_2_env_sanitization_and_doexec_parity(results)
    test_3_adversarial_isolation_escapes(results)
    test_4_jobobject_bombs_and_zero_residuals(results)
    test_5_runtime_incompatibility_fail_fast(results)
    test_6_full_lifecycle_and_zero_residual(results)
    test_7_manager_idle_orphan_gc_and_mcp(results)

    # Final global zero-residual check across all Agy.Sandbox.* profiles and sandbox dirs
    leftover_profiles = list_agy_sandbox_profiles()
    leftover_entries = [p.name for p in SANDBOX_ROOT.iterdir()] if SANDBOX_ROOT.exists() else []
    results["finalZeroResidual"] = {
        "leftoverProfiles": leftover_profiles,
        "leftoverSandboxEntries": leftover_entries,
    }
    assert len(leftover_profiles) == 0, f"Leaked AppContainer profiles: {leftover_profiles}"
    assert len(leftover_entries) == 0, f"Leaked sandbox root entries: {leftover_entries}"

    report_path = OUT_DIR / "m2_verification_results.json"
    report_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nALL 7/7 M2 EMPIRICAL VERIFICATION SUITES PASSED! Report saved to: {report_path}")


if __name__ == "__main__":
    main()
