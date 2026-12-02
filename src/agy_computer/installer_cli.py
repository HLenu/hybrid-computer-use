"""Zero-dependency installer and diagnostics CLI for agy-windows-computer.

Executable via ``python -m agy_computer.installer_cli <subcommand>``.
Designed to run with pure Python 3.10+ standard library (including Python 3.12 Embeddable).
"""

from __future__ import annotations

import argparse
import copy
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
try:
    import tomllib
except ImportError:
    tomllib = None  # type: ignore[assignment]
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SERVER_KEY = "agy-windows-computer"
CLIENT_IDS: Tuple[str, ...] = (
    "antigravity",
    "claude_desktop",
    "cursor",
    "codex",
    "claude_code",
)
VALID_BACKENDS: Tuple[str, ...] = (
    "auto",
    "child_session",
    "sandbox",
    "hidden_desktop",
)
REQUIRED_BINARIES: Tuple[str, ...] = (
    "AgyChildSessionHost.exe",
    "AgySessionAgent.exe",
    "AgyHiddenDesktopAgent.exe",
    "AgySandboxRunner.exe",
    "AgySessionLauncher.exe",
)
EXPECTED_MCP_TOOL_COUNT = 25


@dataclass(frozen=True)
class ClientSpec:
    client_id: str
    config_format: str  # "json" or "toml"
    config_path: Path
    installed_paths: Tuple[Path, ...]
    skill_path: Optional[Path] = None


def get_package_version() -> str:
    """Read package __version__ without importing Windows-only submodules."""
    init_path = Path(__file__).resolve().with_name("__init__.py")
    try:
        text = init_path.read_text(encoding="utf-8")
        match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
        if match:
            return match.group(1)
    except OSError:
        pass
    try:
        from . import __version__

        return str(__version__)
    except Exception:
        return "0.5.0"


def resolve_bin_dir(bin_dir: Optional[str | Path] = None) -> Path:
    """Resolve the native binary directory, delegating to win32_utils when available."""
    if bin_dir:
        return Path(bin_dir)
    try:
        from .win32_utils import resolve_bin_dir as _win32_resolve_bin_dir

        return _win32_resolve_bin_dir(None)
    except Exception:
        env_bin = os.environ.get("AGY_COMPUTER_BIN_DIR", "").strip()
        if env_bin:
            return Path(env_bin)
        pkg_bin = Path(__file__).resolve().parent / "bin"
        if pkg_bin.is_dir():
            return pkg_bin
        return Path(__file__).resolve().parents[2] / "bin"


def resolve_default_skill_src() -> Optional[Path]:
    """Locate bundled SKILL.md beside package, at repo root, or in installed wheel data-files."""
    pkg_dir = Path(__file__).resolve().parent
    candidates: List[Path] = [
        pkg_dir / "SKILL.md",
        pkg_dir.parent.parent / "SKILL.md",
        Path(sys.prefix) / "share" / "agy_computer" / "SKILL.md",
        Path(sys.base_prefix) / "share" / "agy_computer" / "SKILL.md",
    ]
    try:
        import site

        user_base = getattr(site, "USER_BASE", None)
        if user_base:
            candidates.append(Path(user_base) / "share" / "agy_computer" / "SKILL.md")
    except Exception:
        pass
    try:
        import importlib.metadata

        dist = importlib.metadata.distribution("agy-computer")
        for rel in dist.files or ():
            rel_posix = str(rel).replace("\\", "/")
            if rel_posix.endswith("share/agy_computer/SKILL.md"):
                candidates.append(Path(dist.locate_file(rel)))
    except Exception:
        pass
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _resolve_base_dirs(
    home_dir: Optional[str | Path] = None,
    appdata_dir: Optional[str | Path] = None,
    localappdata_dir: Optional[str | Path] = None,
) -> Tuple[Path, Path, Path]:
    home = Path(home_dir) if home_dir is not None else Path.home()
    if appdata_dir is not None:
        appdata = Path(appdata_dir)
    else:
        env_appdata = os.environ.get("APPDATA", "").strip()
        appdata = Path(env_appdata) if env_appdata else home / "AppData" / "Roaming"
    if localappdata_dir is not None:
        localappdata = Path(localappdata_dir)
    else:
        env_local = os.environ.get("LOCALAPPDATA", "").strip()
        localappdata = Path(env_local) if env_local else home / "AppData" / "Local"
    return home, appdata, localappdata


def get_client_catalog(
    home_dir: Optional[str | Path] = None,
    appdata_dir: Optional[str | Path] = None,
    localappdata_dir: Optional[str | Path] = None,
) -> Dict[str, ClientSpec]:
    """Build client path catalog with optional directory overrides."""
    home, appdata, _ = _resolve_base_dirs(home_dir, appdata_dir, localappdata_dir)
    return {
        "antigravity": ClientSpec(
            client_id="antigravity",
            config_format="json",
            config_path=home / ".gemini" / "config" / "mcp_config.json",
            installed_paths=(home / ".gemini",),
            skill_path=home / ".gemini" / "config" / "skills" / "hybrid-computer-use" / "SKILL.md",
        ),
        "claude_desktop": ClientSpec(
            client_id="claude_desktop",
            config_format="json",
            config_path=appdata / "Claude" / "claude_desktop_config.json",
            installed_paths=(appdata / "Claude",),
            skill_path=None,
        ),
        "cursor": ClientSpec(
            client_id="cursor",
            config_format="json",
            config_path=home / ".cursor" / "mcp.json",
            installed_paths=(home / ".cursor",),
            skill_path=None,
        ),
        "codex": ClientSpec(
            client_id="codex",
            config_format="toml",
            config_path=home / ".codex" / "config.toml",
            installed_paths=(home / ".codex",),
            skill_path=home / ".codex" / "skills" / "hybrid-computer-use" / "SKILL.md",
        ),
        "claude_code": ClientSpec(
            client_id="claude_code",
            config_format="json",
            config_path=home / ".claude.json",
            installed_paths=(home / ".claude.json", home / ".claude"),
            skill_path=home / ".claude" / "skills" / "hybrid-computer-use" / "SKILL.md",
        ),
    }


def _is_client_installed(spec: ClientSpec) -> bool:
    return any(p.exists() for p in spec.installed_paths)


def _allocate_backup_path(config_path: Path) -> Optional[Path]:
    """Compute a unique <config>.bak.<YYYYMMDD_HHMMSS> path if config_path already exists."""
    if not config_path.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = Path(f"{config_path}.bak.{stamp}")
    counter = 1
    while backup_path.exists():
        backup_path = Path(f"{config_path}.bak.{stamp}_{counter}")
        counter += 1
    return backup_path


def _create_backup(config_path: Path) -> Optional[Path]:
    """Create <config>.bak.<YYYYMMDD_HHMMSS> backup if config_path already exists."""
    backup_path = _allocate_backup_path(config_path)
    if backup_path is None:
        return None
    shutil.copy2(config_path, backup_path)
    return backup_path


def _atomic_write_text(
    target_path: Path,
    content: str,
    backup_path: Optional[Path] = None,
) -> None:
    """Atomically write UTF-8 (no BOM, LF newlines), preserving Windows DACLs when replacing."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

        if sys.platform == "win32" and target_path.exists():
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.ReplaceFileW.argtypes = [
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.LPVOID,
            ]
            kernel32.ReplaceFileW.restype = wintypes.BOOL
            replace_flags = 0x00000000
            ok = kernel32.ReplaceFileW(
                str(target_path),
                str(tmp_path),
                str(backup_path) if backup_path else None,
                replace_flags,
                None,
                None,
            )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            if backup_path is not None and target_path.exists():
                shutil.copy2(target_path, backup_path)
            os.replace(tmp_path, target_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _build_mcp_payload(
    python_exe: str,
    bin_dir: str,
    backend: str,
    pythonpath: Optional[str] = None,
) -> Dict[str, Any]:
    env_block: Dict[str, str] = {
        "AGY_COMPUTER_BACKEND": str(backend),
        "AGY_COMPUTER_BIN_DIR": str(bin_dir),
    }
    if pythonpath:
        env_block["PYTHONPATH"] = str(pythonpath)
    return {
        "command": str(python_exe),
        "args": ["-m", "agy_computer.mcp_server"],
        "env": env_block,
    }


def _load_json_config(config_path: Path) -> Dict[str, Any]:
    raw = config_path.read_text(encoding="utf-8-sig")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Expected top-level JSON object in {config_path}, got {type(data).__name__}.")
    if "mcpServers" in data and not isinstance(data["mcpServers"], dict):
        raise ValueError(f"Expected 'mcpServers' to be a JSON object in {config_path}.")
    return data


def _merge_json_config(
    config_path: Path,
    payload: Dict[str, Any],
) -> Tuple[Optional[Path], bool]:
    """Merge agy-windows-computer into JSON config. Returns (backup_path, changed)."""
    if config_path.exists():
        data = _load_json_config(config_path)
    else:
        data = {}

    servers = data.setdefault("mcpServers", {})
    if servers.get(SERVER_KEY) == payload:
        return None, False

    backup_path = _allocate_backup_path(config_path)
    servers[SERVER_KEY] = payload
    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    _atomic_write_text(config_path, rendered, backup_path=backup_path)
    return backup_path, True


def _unconfigure_json_config(config_path: Path) -> Tuple[Optional[Path], bool]:
    """Remove agy-windows-computer from JSON config. Returns (backup_path, removed)."""
    if not config_path.exists():
        return None, False
    data = _load_json_config(config_path)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or SERVER_KEY not in servers:
        return None, False

    backup_path = _allocate_backup_path(config_path)
    del servers[SERVER_KEY]
    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    _atomic_write_text(config_path, rendered, backup_path=backup_path)
    return backup_path, True


def _require_tomllib() -> Any:
    if tomllib is None:
        raise RuntimeError("Python 3.11+ is required for Codex TOML config editing.")
    return tomllib


def _extract_single_table_path(obj: Any) -> Optional[List[str]]:
    path: List[str] = []
    curr = obj
    while True:
        if isinstance(curr, dict):
            if len(curr) == 0:
                return path if path else None
            if len(curr) != 1:
                return None
            key, nxt = next(iter(curr.items()))
            path.append(key)
            curr = nxt
        elif isinstance(curr, list):
            if len(curr) != 1 or not isinstance(curr[0], dict):
                return None
            curr = curr[0]
            if len(curr) == 0:
                return path if path else None
        else:
            return None


def _parse_toml_table_header(line: str) -> Optional[List[str]]:
    """Parse a TOML [table] or [[array_table]] header line into key segments, or None."""
    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    toml_mod = _require_tomllib()
    try:
        parsed = toml_mod.loads(f"{stripped}\n")
    except toml_mod.TOMLDecodeError:
        return None
    return _extract_single_table_path(parsed)


def _is_managed_toml_table(parts: Optional[List[str]]) -> bool:
    return bool(parts and len(parts) >= 2 and parts[0] == "mcp_servers" and parts[1] == SERVER_KEY)


def _advance_toml_multiline_state(line: str, state: Optional[str]) -> Optional[str]:
    """Advance TOML 1.0 multiline string state ('\"\"\"', \"'''\", or None) across one line."""
    i = 0
    n = len(line)
    while i < n:
        if state == '"""':
            ch = line[i]
            if ch == "\\":
                i += 2
                continue
            if line.startswith('"""', i):
                run = 3
                while i + run < n and line[i + run] == '"':
                    run += 1
                i += min(run, 5)
                state = None
                continue
            i += 1
        elif state == "'''":
            if line.startswith("'''", i):
                run = 3
                while i + run < n and line[i + run] == "'":
                    run += 1
                i += min(run, 5)
                state = None
                continue
            i += 1
        else:
            ch = line[i]
            if ch == "#":
                break
            if line.startswith('"""', i):
                state = '"""'
                i += 3
                continue
            if line.startswith("'''", i):
                state = "'''"
                i += 3
                continue
            if ch == '"':
                i += 1
                while i < n:
                    if line[i] == "\\":
                        i += 2
                    elif line[i] == '"':
                        i += 1
                        break
                    else:
                        i += 1
                continue
            if ch == "'":
                i += 1
                while i < n:
                    if line[i] == "'":
                        i += 1
                        break
                    i += 1
                continue
            i += 1
    return state


def _strip_managed_toml_blocks(toml_text: str) -> Tuple[str, bool]:
    """Remove [mcp_servers.agy-windows-computer] and its sub-tables, preserving unrelated bytes verbatim."""
    lines = toml_text.splitlines(keepends=True)
    kept: List[str] = []
    pending_comments: List[str] = []
    skipping = False
    removed_any = False
    ml_state: Optional[str] = None

    for line in lines:
        in_multiline = ml_state is not None
        parts = None if in_multiline else _parse_toml_table_header(line)
        ml_state = _advance_toml_multiline_state(line, ml_state)
        if parts is not None:
            if _is_managed_toml_table(parts):
                if not skipping:
                    while kept and not kept[-1].strip():
                        kept.pop()
                pending_comments.clear()
                skipping = True
                removed_any = True
                continue
            if skipping:
                has_comment = any(l.strip().startswith("#") for l in pending_comments)
                if has_comment:
                    while pending_comments and not pending_comments[0].strip():
                        pending_comments.pop(0)
                    if kept:
                        kept.append("\n")
                    kept.extend(pending_comments)
                elif kept:
                    kept.append("\n")
                pending_comments.clear()
            skipping = False
            kept.append(line)
            continue

        if skipping:
            stripped = line.strip()
            if not in_multiline and (not stripped or stripped.startswith("#")):
                pending_comments.append(line)
            else:
                pending_comments.clear()
        else:
            kept.append(line)

    if not removed_any:
        return toml_text, False

    return "".join(kept), True


def _toml_basic_string(value: str) -> str:
    """Encode a Python str as a TOML 1.0 basic string, emitting non-BMP scalar chars directly."""
    out: List[str] = ['"']
    escapes = {
        "\\": "\\\\",
        '"': '\\"',
        "\b": "\\b",
        "\t": "\\t",
        "\n": "\\n",
        "\f": "\\f",
        "\r": "\\r",
    }
    for ch in value:
        if ch in escapes:
            out.append(escapes[ch])
        else:
            code = ord(ch)
            if code < 0x20 or code == 0x7F:
                out.append(f"\\u{code:04X}")
            else:
                out.append(ch)
    out.append('"')
    return "".join(out)


def _render_managed_toml_block(
    python_exe: str,
    bin_dir: str,
    backend: str,
    pythonpath: Optional[str] = None,
) -> str:
    lines = [
        f"[mcp_servers.{SERVER_KEY}]",
        f"command = {_toml_basic_string(str(python_exe))}",
        'args = ["-m", "agy_computer.mcp_server"]',
        "",
        f"[mcp_servers.{SERVER_KEY}.env]",
        f"AGY_COMPUTER_BACKEND = {_toml_basic_string(str(backend))}",
        f"AGY_COMPUTER_BIN_DIR = {_toml_basic_string(str(bin_dir))}",
    ]
    if pythonpath:
        lines.append(f"PYTHONPATH = {_toml_basic_string(str(pythonpath))}")
    return "\n".join(lines) + "\n"


def _strip_server_key_from_doc(doc: Dict[str, Any]) -> Dict[str, Any]:
    cleaned = copy.deepcopy(doc)
    mcp_servers = cleaned.get("mcp_servers")
    if isinstance(mcp_servers, dict):
        mcp_servers.pop(SERVER_KEY, None)
        if not mcp_servers:
            del cleaned["mcp_servers"]
    return cleaned


def _merge_toml_config(
    config_path: Path,
    python_exe: str,
    bin_dir: str,
    backend: str,
    pythonpath: Optional[str] = None,
) -> Tuple[Optional[Path], bool]:
    """Upsert managed TOML tables into config.toml, validating with tomllib.loads() before write."""
    toml_mod = _require_tomllib()
    if config_path.exists():
        existing = config_path.read_text(encoding="utf-8-sig")
        try:
            before_doc = toml_mod.loads(existing) if existing.strip() else {}
        except toml_mod.TOMLDecodeError as exc:
            raise ValueError(f"Malformed TOML in {config_path}: {exc}") from exc
    else:
        existing = ""
        before_doc = {}

    stripped, _ = _strip_managed_toml_blocks(existing)
    block = _render_managed_toml_block(python_exe, bin_dir, backend, pythonpath=pythonpath)
    if stripped.strip():
        new_content = stripped.rstrip("\r\n") + "\n\n" + block
    else:
        new_content = block

    try:
        after_doc = toml_mod.loads(new_content)
    except toml_mod.TOMLDecodeError as exc:
        raise ValueError(f"Generated invalid TOML for {config_path}: {exc}") from exc

    if _strip_server_key_from_doc(before_doc) != _strip_server_key_from_doc(after_doc):
        raise ValueError(f"TOML merge would alter unrelated keys in {config_path}.")

    normalized_existing = existing.replace("\r\n", "\n")
    if config_path.exists() and normalized_existing == new_content:
        return None, False

    backup_path = _allocate_backup_path(config_path)
    _atomic_write_text(config_path, new_content, backup_path=backup_path)
    return backup_path, True


def _unconfigure_toml_config(config_path: Path) -> Tuple[Optional[Path], bool]:
    """Remove managed TOML tables from config.toml, validating with tomllib.loads() before write."""
    toml_mod = _require_tomllib()
    if not config_path.exists():
        return None, False

    existing = config_path.read_text(encoding="utf-8-sig")
    try:
        before_doc = toml_mod.loads(existing) if existing.strip() else {}
    except toml_mod.TOMLDecodeError as exc:
        raise ValueError(f"Malformed TOML in {config_path}: {exc}") from exc

    updated, removed = _strip_managed_toml_blocks(existing)
    if not removed:
        mcp_servers = before_doc.get("mcp_servers")
        if isinstance(mcp_servers, dict) and SERVER_KEY in mcp_servers:
            raise ValueError(
                f"Cannot automatically unconfigure inline 'mcp_servers.{SERVER_KEY}' in {config_path}; remove it manually."
            )
        return None, False

    try:
        after_doc = toml_mod.loads(updated) if updated.strip() else {}
    except toml_mod.TOMLDecodeError as exc:
        raise ValueError(f"Resulting TOML after unconfigure is invalid for {config_path}: {exc}") from exc

    if _strip_server_key_from_doc(before_doc) != _strip_server_key_from_doc(after_doc):
        raise ValueError(f"TOML unconfigure would alter unrelated keys in {config_path}.")

    backup_path = _allocate_backup_path(config_path)
    _atomic_write_text(config_path, updated, backup_path=backup_path)
    return backup_path, True


def _is_client_configured(spec: ClientSpec) -> bool:
    if not spec.config_path.is_file():
        return False
    try:
        if spec.config_format == "json":
            data = _load_json_config(spec.config_path)
            servers = data.get("mcpServers")
            return isinstance(servers, dict) and SERVER_KEY in servers
        if tomllib is None:
            return False
        parsed = tomllib.loads(spec.config_path.read_text(encoding="utf-8-sig"))
        mcp_servers = parsed.get("mcp_servers")
        return isinstance(mcp_servers, dict) and SERVER_KEY in mcp_servers
    except Exception:
        return False


def is_child_session_supported_edition(edition_id: Optional[str]) -> bool:
    """Return True for Windows Pro/Enterprise/Education/LTSC/IoT editions, False for Home/Core."""
    if not edition_id:
        return False
    normalized = str(edition_id).strip().lower()
    if not normalized:
        return False
    return not normalized.startswith("core")


def _detect_windows_edition() -> Dict[str, Optional[str]]:
    if sys.platform != "win32":
        return {"editionId": None, "productName": platform.system(), "currentBuild": None}
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
        ) as key:
            def _read_str(name: str) -> Optional[str]:
                try:
                    val, _ = winreg.QueryValueEx(key, name)
                    return str(val) if val is not None else None
                except OSError:
                    return None

            return {
                "editionId": _read_str("EditionID"),
                "productName": _read_str("ProductName"),
                "currentBuild": _read_str("CurrentBuild"),
            }
    except Exception:
        return {"editionId": None, "productName": None, "currentBuild": None}


def _detect_host_ram() -> Optional[Dict[str, float]]:
    if sys.platform != "win32":
        return None
    try:
        from .win32_utils import get_memory_status

        return get_memory_status()
    except Exception:
        return None


def _detect_is_admin() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def detect(
    *,
    home_dir: Optional[str | Path] = None,
    appdata_dir: Optional[str | Path] = None,
    localappdata_dir: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Detect host environment, Windows edition, RAM, admin status, and installed MCP clients."""
    catalog = get_client_catalog(home_dir, appdata_dir, localappdata_dir)
    edition = _detect_windows_edition()
    edition_id = edition.get("editionId")
    child_supported = is_child_session_supported_edition(edition_id) if sys.platform == "win32" else False

    clients_info: Dict[str, Dict[str, Any]] = {}
    for cid in CLIENT_IDS:
        spec = catalog[cid]
        clients_info[cid] = {
            "installed": _is_client_installed(spec),
            "configPath": str(spec.config_path),
            "configExists": spec.config_path.is_file(),
            "alreadyConfigured": _is_client_configured(spec),
            "skillPath": str(spec.skill_path) if spec.skill_path else None,
            "skillInstalled": bool(spec.skill_path and spec.skill_path.is_file()),
        }

    return {
        "ok": True,
        "version": get_package_version(),
        "platform": sys.platform,
        "windowsEdition": edition,
        "childSessionSupported": child_supported,
        "hostRam": _detect_host_ram(),
        "isAdmin": _detect_is_admin(),
        "clients": clients_info,
    }


def _resolve_target_clients(
    clients_arg: Optional[str],
    catalog: Dict[str, ClientSpec],
) -> List[ClientSpec]:
    if clients_arg is None:
        raw = "auto"
    else:
        raw = clients_arg.strip()
    lower = raw.lower()
    if lower in ("", "none"):
        return []
    if lower == "all":
        return [catalog[cid] for cid in CLIENT_IDS]
    if lower == "auto":
        return [catalog[cid] for cid in CLIENT_IDS if _is_client_installed(catalog[cid])]

    selected: List[ClientSpec] = []
    seen = set()
    for token in raw.split(","):
        cid = token.strip().lower()
        if not cid:
            continue
        if cid not in catalog:
            raise ValueError(f"Unknown client '{cid}'. Valid clients: {', '.join(CLIENT_IDS)}.")
        if cid not in seen:
            seen.add(cid)
            selected.append(catalog[cid])
    return selected


def _install_skill_file(skill_src: Optional[str | Path], skill_dest: Path) -> bool:
    src_path = Path(skill_src) if skill_src else resolve_default_skill_src()
    if src_path is None or not src_path.is_file():
        raise FileNotFoundError(
            f"SKILL.md source not found ({src_path or 'auto-detect'}). Pass --skill-src explicitly."
        )
    content = src_path.read_text(encoding="utf-8")
    if skill_dest.is_file():
        try:
            if skill_dest.read_text(encoding="utf-8") == content:
                return False
        except OSError:
            pass
    _atomic_write_text(skill_dest, content)
    return True


def _remove_skill_file(skill_dest: Path) -> bool:
    if not skill_dest.is_file():
        return False
    skill_dest.unlink()
    parent = skill_dest.parent
    try:
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass
    return True


def configure(
    *,
    python_exe: Optional[str] = None,
    bin_dir: Optional[str | Path] = None,
    pythonpath: Optional[str] = None,
    clients: str = "auto",
    backend: str = "auto",
    install_skill: bool = True,
    skill_src: Optional[str | Path] = None,
    home_dir: Optional[str | Path] = None,
    appdata_dir: Optional[str | Path] = None,
    localappdata_dir: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Configure selected MCP clients (and optionally install SKILL.md)."""
    if backend not in VALID_BACKENDS:
        raise ValueError(f"Invalid backend '{backend}'. Choices: {', '.join(VALID_BACKENDS)}.")

    eff_python = str(python_exe or sys.executable)
    eff_bin_dir = str(resolve_bin_dir(bin_dir))
    eff_pythonpath = str(pythonpath) if pythonpath else None
    catalog = get_client_catalog(home_dir, appdata_dir, localappdata_dir)
    targets = _resolve_target_clients(clients, catalog)

    if not targets:
        return {
            "ok": True,
            "configured": [],
            "backend": backend,
            "pythonExe": eff_python,
            "binDir": eff_bin_dir,
            "hint": "No installed MCP clients detected. Pass --clients all or --clients <name> to configure explicitly.",
        }

    resolved_skill_src: Optional[Path] = None
    if install_skill and any(spec.skill_path is not None for spec in targets):
        resolved_skill_src = Path(skill_src) if skill_src else resolve_default_skill_src()
        if resolved_skill_src is None or not resolved_skill_src.is_file():
            raise FileNotFoundError(
                f"SKILL.md source not found ({resolved_skill_src or 'auto-detect'}). Pass --skill-src explicitly."
            )

    configured_entries: List[Dict[str, Any]] = []
    payload = _build_mcp_payload(eff_python, eff_bin_dir, backend, pythonpath=eff_pythonpath)

    for spec in targets:
        if spec.config_format == "json":
            backup_path, changed = _merge_json_config(spec.config_path, payload)
        else:
            backup_path, changed = _merge_toml_config(
                spec.config_path,
                eff_python,
                eff_bin_dir,
                backend,
                pythonpath=eff_pythonpath,
            )

        skill_installed = False
        if install_skill and spec.skill_path is not None:
            _install_skill_file(resolved_skill_src, spec.skill_path)
            skill_installed = True

        configured_entries.append(
            {
                "client": spec.client_id,
                "configPath": str(spec.config_path),
                "changed": changed,
                "backupPath": str(backup_path) if backup_path else None,
                "skillPath": str(spec.skill_path) if spec.skill_path else None,
                "skillInstalled": skill_installed,
            }
        )

    return {
        "ok": True,
        "configured": configured_entries,
        "backend": backend,
        "pythonExe": eff_python,
        "binDir": eff_bin_dir,
    }


def unconfigure(
    *,
    clients: str = "all",
    remove_skill: bool = True,
    home_dir: Optional[str | Path] = None,
    appdata_dir: Optional[str | Path] = None,
    localappdata_dir: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Remove agy-windows-computer from selected MCP client configs (and optionally SKILL.md)."""
    catalog = get_client_catalog(home_dir, appdata_dir, localappdata_dir)
    targets = _resolve_target_clients(clients, catalog)

    unconfigured_entries: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    for spec in targets:
        try:
            if spec.config_format == "json":
                backup_path, removed = _unconfigure_json_config(spec.config_path)
            else:
                backup_path, removed = _unconfigure_toml_config(spec.config_path)

            skill_removed = False
            if remove_skill and spec.skill_path is not None:
                skill_removed = _remove_skill_file(spec.skill_path)

            unconfigured_entries.append(
                {
                    "client": spec.client_id,
                    "configPath": str(spec.config_path),
                    "removed": removed,
                    "backupPath": str(backup_path) if backup_path else None,
                    "skillPath": str(spec.skill_path) if spec.skill_path else None,
                    "skillRemoved": skill_removed,
                }
            )
        except Exception as exc:
            errors.append(
                {
                    "client": spec.client_id,
                    "configPath": str(spec.config_path),
                    "error": str(exc),
                }
            )

    return {
        "ok": len(errors) == 0,
        "unconfigured": unconfigured_entries,
        "errors": errors,
    }


def _check_binaries(bin_dir: Path) -> Dict[str, Any]:
    missing = [name for name in REQUIRED_BINARIES if not (bin_dir / name).is_file()]
    return {
        "ok": len(missing) == 0,
        "binDir": str(bin_dir),
        "required": list(REQUIRED_BINARIES),
        "missing": missing,
    }


def _build_mcp_subprocess_env(
    bin_dir: Path,
    pythonpath: Optional[str] = None,
) -> Dict[str, str]:
    env = os.environ.copy()
    env["AGY_COMPUTER_BIN_DIR"] = str(bin_dir)
    if pythonpath:
        existing_pp = env.get("PYTHONPATH", "")
        parts = [p for p in existing_pp.split(os.pathsep) if p] if existing_pp else []
        pp_str = str(pythonpath)
        if pp_str not in parts:
            env["PYTHONPATH"] = os.pathsep.join([pp_str, *parts]) if parts else pp_str
    return env


def _check_mcp_stdio(
    python_exe: str,
    bin_dir: Path,
    expected_version: str,
    pythonpath: Optional[str] = None,
) -> Dict[str, Any]:
    cmd = [python_exe, "-m", "agy_computer.mcp_server"]
    env = _build_mcp_subprocess_env(bin_dir, pythonpath=pythonpath)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    try:
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "agy-doctor", "version": expected_version}},
        }
        list_req = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {},
        }
        payload = json.dumps(init_req) + "\n" + json.dumps(list_req) + "\n"
        try:
            stdout_data, stderr_data = proc.communicate(input=payload, timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return {"ok": False, "error": "MCP stdio handshake timed out after 15s."}

        if proc.returncode != 0:
            return {
                "ok": False,
                "returncode": proc.returncode,
                "error": f"MCP subprocess exited with code {proc.returncode}. stderr={(stderr_data or '').strip()}",
            }

        lines = [line for line in (stdout_data or "").splitlines() if line.strip()]
        if len(lines) < 2:
            return {
                "ok": False,
                "error": f"Incomplete MCP stdio response (lines={len(lines)}). stderr={(stderr_data or '').strip()}",
            }

        init_resp = json.loads(lines[0])
        list_resp = json.loads(lines[1])
        server_version = ((init_resp.get("result") or {}).get("serverInfo") or {}).get("version")
        tools = (list_resp.get("result") or {}).get("tools") or []
        tool_count = len(tools)

        ok = (server_version == expected_version) and (tool_count == EXPECTED_MCP_TOOL_COUNT)
        result: Dict[str, Any] = {
            "ok": ok,
            "serverVersion": server_version,
            "expectedVersion": expected_version,
            "toolCount": tool_count,
            "expectedToolCount": EXPECTED_MCP_TOOL_COUNT,
        }
        if not ok:
            result["error"] = (
                f"MCP handshake mismatch: version={server_version!r} (expected {expected_version!r}), "
                f"tools={tool_count} (expected {EXPECTED_MCP_TOOL_COUNT})"
            )
        return result
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass


def _check_sandbox(bin_dir: Path) -> Dict[str, Any]:
    backend = None
    result: Dict[str, Any] = {"ok": False}
    try:
        from .sandbox_backend import IsolatedSandboxBackend

        backend = IsolatedSandboxBackend(computer_id="doctor_smoke", bin_dir=str(bin_dir))
        backend.create()
        res = backend.exec("echo DOCTOR_SANDBOX_OK")
        stdout = str(res.get("stdout", ""))
        ok = bool(res.get("ok")) and ("DOCTOR_SANDBOX_OK" in stdout)
        result = {"ok": ok, "stdout": stdout.strip()}
    except Exception as exc:
        result = {"ok": False, "error": str(exc)}
    finally:
        if backend is not None:
            teardown_error: Optional[str] = None
            try:
                destroy_res = backend.destroy()
                if isinstance(destroy_res, dict) and not destroy_res.get("ok", True):
                    teardown_error = str(destroy_res.get("error") or destroy_res)
            except Exception as exc:
                teardown_error = str(exc)
            if teardown_error is not None:
                result["ok"] = False
                result["teardownError"] = teardown_error
    return result


def _check_child_session() -> Dict[str, Any]:
    try:
        from .child_session_backend import load_dpapi_credential
        from .router import is_child_session_environment_ready
        from .win32_utils import assert_control_dir_sealed_from_user

        file_ready = bool(is_child_session_environment_ready())
        cred_ok = False
        cred_error: Optional[str] = None
        if file_ready:
            try:
                cred = load_dpapi_credential()
                if (
                    isinstance(cred, dict)
                    and bool(str(cred.get("username") or "").strip())
                    and bool(str(cred.get("password") or ""))
                ):
                    cred_ok = True
                else:
                    cred_error = "DPAPI credential payload is missing username or password."
            except Exception as exc:
                cred_error = f"Failed to decrypt DPAPI credential: {exc}"
        else:
            cred_error = "Child Session DPAPI credential file is missing."

        sessions_dir = Path(r"C:\ProgramData\AgyComputer\sessions")
        if not sessions_dir.is_dir():
            return {
                "ok": False,
                "credentialsReady": cred_ok,
                "controlDirSealed": False,
                "error": "Missing C:\\ProgramData\\AgyComputer\\sessions",
            }
        assert_control_dir_sealed_from_user(sessions_dir, "AgyDesktopAgent")
        result: Dict[str, Any] = {
            "ok": cred_ok,
            "credentialsReady": cred_ok,
            "controlDirSealed": True,
        }
        if cred_error:
            result["error"] = cred_error
        return result
    except Exception as exc:
        return {"ok": False, "credentialsReady": False, "error": str(exc)}


def doctor(
    *,
    python_exe: Optional[str] = None,
    bin_dir: Optional[str | Path] = None,
    pythonpath: Optional[str] = None,
    check_sandbox: bool = False,
    check_child_session: bool = False,
) -> Dict[str, Any]:
    """Run installation and runtime health checks."""
    eff_python = str(python_exe or sys.executable)
    eff_bin_dir = resolve_bin_dir(bin_dir)
    expected_version = get_package_version()

    checks: Dict[str, Dict[str, Any]] = {
        "binaries": _check_binaries(eff_bin_dir),
        "mcp_stdio": _check_mcp_stdio(eff_python, eff_bin_dir, expected_version, pythonpath=pythonpath),
    }
    if check_sandbox:
        checks["sandbox"] = _check_sandbox(eff_bin_dir)
    if check_child_session:
        checks["child_session"] = _check_child_session()

    all_ok = all(bool(c.get("ok")) for c in checks.values())
    return {
        "ok": all_ok,
        "version": expected_version,
        "pythonExe": eff_python,
        "binDir": str(eff_bin_dir),
        "checks": checks,
    }


def _add_path_override_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--home", dest="home_dir", default=None, help="Override user home directory.")
    parser.add_argument("--appdata", dest="appdata_dir", default=None, help="Override APPDATA directory.")
    parser.add_argument("--localappdata", dest="localappdata_dir", default=None, help="Override LOCALAPPDATA directory.")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agy_computer.installer_cli",
        description="Installer and diagnostics CLI for agy-windows-computer.",
    )
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")

    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_detect = subparsers.add_parser("detect", help="Detect host capabilities and installed MCP clients.")
    _add_path_override_args(p_detect)
    p_detect.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")

    p_config = subparsers.add_parser("configure", help="Configure MCP clients and install SKILL.md.")
    p_config.add_argument("--python-exe", default=None, help="Python executable path for MCP server.")
    p_config.add_argument("--bin-dir", default=None, help="Directory containing native AgyComputer EXEs.")
    p_config.add_argument("--pythonpath", default=None, help="Optional PYTHONPATH to persist in MCP client env.")
    p_config.add_argument("--clients", default="auto", help="Target clients: auto, all, none, or comma-separated IDs.")
    p_config.add_argument("--backend", default="auto", choices=VALID_BACKENDS, help="Default AGY_COMPUTER_BACKEND.")
    p_config.add_argument("--install-skill", dest="install_skill", action="store_true", default=True, help="Install SKILL.md (default).")
    p_config.add_argument("--no-install-skill", dest="install_skill", action="store_false", help="Skip SKILL.md installation.")
    p_config.add_argument("--skill-src", default=None, help="Explicit path to SKILL.md source.")
    _add_path_override_args(p_config)
    p_config.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")

    p_unconfig = subparsers.add_parser("unconfigure", help="Remove agy-windows-computer from MCP client configs.")
    p_unconfig.add_argument("--clients", default="all", help="Target clients: all, auto, none, or comma-separated IDs.")
    p_unconfig.add_argument("--remove-skill", dest="remove_skill", action="store_true", default=True, help="Remove SKILL.md (default).")
    p_unconfig.add_argument("--no-remove-skill", dest="remove_skill", action="store_false", help="Keep SKILL.md.")
    _add_path_override_args(p_unconfig)
    p_unconfig.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")

    p_doctor = subparsers.add_parser("doctor", help="Verify binaries, MCP stdio handshake, and optional backends.")
    p_doctor.add_argument("--python-exe", default=None, help="Python executable to test.")
    p_doctor.add_argument("--bin-dir", default=None, help="Directory containing native AgyComputer EXEs.")
    p_doctor.add_argument("--pythonpath", default=None, help="Optional PYTHONPATH for the MCP server subprocess.")
    p_doctor.add_argument("--check-sandbox", action="store_true", default=False, help="Run live sandbox smoke check.")
    p_doctor.add_argument("--check-child-session", action="store_true", default=False, help="Check child session readiness and ACLs.")
    p_doctor.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")

    return parser


def _print_human(subcommand: str, result: Dict[str, Any]) -> None:
    if subcommand == "detect":
        edition = result.get("windowsEdition") or {}
        print(f"agy-windows-computer v{result.get('version')} ({result.get('platform')})")
        print(f"Edition: {edition.get('productName')} ({edition.get('editionId')}) | childSessionSupported={result.get('childSessionSupported')} | isAdmin={result.get('isAdmin')}")
        for cid, info in (result.get("clients") or {}).items():
            print(f"  - {cid}: installed={info['installed']} configured={info['alreadyConfigured']} config={info['configPath']}")
        return

    if subcommand == "configure":
        configured = result.get("configured") or []
        if not configured:
            print(result.get("hint") or "No clients configured.")
            return
        for entry in configured:
            print(f"Configured {entry['client']}: {entry['configPath']} (changed={entry['changed']}, skill={entry['skillInstalled']})")
        return

    if subcommand == "unconfigure":
        for entry in result.get("unconfigured") or []:
            print(f"Unconfigured {entry['client']}: {entry['configPath']} (removed={entry['removed']}, skillRemoved={entry['skillRemoved']})")
        for err in result.get("errors") or []:
            print(f"Error unconfiguring {err['client']} ({err['configPath']}): {err['error']}", file=sys.stderr)
        return

    if subcommand == "doctor":
        print(f"Doctor overall ok={result.get('ok')} (v{result.get('version')})")
        for name, check in (result.get("checks") or {}).items():
            status = "PASS" if check.get("ok") else "FAIL"
            detail = f" - {check['error']}" if check.get("error") else ""
            print(f"  [{status}] {name}{detail}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))

    try:
        if args.subcommand == "detect":
            result = detect(
                home_dir=args.home_dir,
                appdata_dir=args.appdata_dir,
                localappdata_dir=args.localappdata_dir,
            )
        elif args.subcommand == "configure":
            result = configure(
                python_exe=args.python_exe,
                bin_dir=args.bin_dir,
                pythonpath=args.pythonpath,
                clients=args.clients,
                backend=args.backend,
                install_skill=args.install_skill,
                skill_src=args.skill_src,
                home_dir=args.home_dir,
                appdata_dir=args.appdata_dir,
                localappdata_dir=args.localappdata_dir,
            )
        elif args.subcommand == "unconfigure":
            result = unconfigure(
                clients=args.clients,
                remove_skill=args.remove_skill,
                home_dir=args.home_dir,
                appdata_dir=args.appdata_dir,
                localappdata_dir=args.localappdata_dir,
            )
        elif args.subcommand == "doctor":
            result = doctor(
                python_exe=args.python_exe,
                bin_dir=args.bin_dir,
                pythonpath=args.pythonpath,
                check_sandbox=args.check_sandbox,
                check_child_session=args.check_child_session,
            )
        else:
            parser.error(f"Unknown subcommand: {args.subcommand}")
            return 2
        exit_code = 1 if result.get("ok") is False else 0
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(result, indent=2))
    else:
        _print_human(args.subcommand, result)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
