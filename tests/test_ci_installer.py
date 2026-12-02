"""Unit tests for src/agy_computer/installer_cli.py (Windows CI + Linux)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import tomllib
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

try:
    from agy_computer import installer_cli  # noqa: E402
except ModuleNotFoundError as exc:
    if exc.name != "msvcrt":
        raise
    _cli_path = SRC / "agy_computer" / "installer_cli.py"
    _spec = importlib.util.spec_from_file_location("agy_computer_installer_cli", _cli_path)
    assert _spec is not None and _spec.loader is not None
    installer_cli = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = installer_cli
    _spec.loader.exec_module(installer_cli)


class _FakeWinregKey:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def __enter__(self) -> "_FakeWinregKey":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class TestDetect(unittest.TestCase):
    def test_detect_identifies_installed_vs_absent_clients(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            appdata = root / "appdata"
            localappdata = root / "localappdata"

            # Mark antigravity, codex, and claude_desktop as installed; leave cursor and claude_code absent.
            (home / ".gemini").mkdir(parents=True)
            (home / ".codex").mkdir(parents=True)
            (appdata / "Claude").mkdir(parents=True)

            info = installer_cli.detect(
                home_dir=home,
                appdata_dir=appdata,
                localappdata_dir=localappdata,
            )
            self.assertTrue(info["ok"])
            clients = info["clients"]
            self.assertTrue(clients["antigravity"]["installed"])
            self.assertTrue(clients["codex"]["installed"])
            self.assertTrue(clients["claude_desktop"]["installed"])
            self.assertFalse(clients["cursor"]["installed"])
            self.assertFalse(clients["claude_code"]["installed"])
            self.assertFalse(clients["antigravity"]["alreadyConfigured"])
            self.assertFalse(clients["antigravity"]["skillInstalled"])

    def test_windows_edition_classification(self) -> None:
        for edition in ("Core", "CoreSingleLanguage", "CoreN"):
            self.assertFalse(
                installer_cli.is_child_session_supported_edition(edition),
                msg=f"Expected {edition} to have childSessionSupported=False",
            )
        for edition in ("Professional", "Enterprise", "IoTEnterpriseS", "Education"):
            self.assertTrue(
                installer_cli.is_child_session_supported_edition(edition),
                msg=f"Expected {edition} to have childSessionSupported=True",
            )
        self.assertFalse(installer_cli.is_child_session_supported_edition(None))
        self.assertFalse(installer_cli.is_child_session_supported_edition(""))

    def test_detect_uses_winreg_edition_when_on_win32(self) -> None:
        fake_winreg = types.SimpleNamespace(
            HKEY_LOCAL_MACHINE=0x80000002,
            OpenKey=lambda hkey, subkey: _FakeWinregKey(
                {"EditionID": "CoreSingleLanguage", "ProductName": "Windows 11 Home", "CurrentBuild": "22631"}
            ),
            QueryValueEx=lambda key, name: (key._values[name], 1),
        )
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(installer_cli.sys, "platform", "win32"),
                patch.dict(sys.modules, {"winreg": fake_winreg}),
                patch.object(installer_cli, "_detect_host_ram", return_value={"totalPhysMb": 16384.0}),
                patch.object(installer_cli, "_detect_is_admin", return_value=False),
            ):
                info_home = installer_cli.detect(home_dir=tmp, appdata_dir=tmp, localappdata_dir=tmp)
                self.assertFalse(info_home["childSessionSupported"])
                self.assertEqual(info_home["windowsEdition"]["editionId"], "CoreSingleLanguage")

            fake_winreg_pro = types.SimpleNamespace(
                HKEY_LOCAL_MACHINE=0x80000002,
                OpenKey=lambda hkey, subkey: _FakeWinregKey(
                    {"EditionID": "IoTEnterpriseS", "ProductName": "Windows 11 IoT Enterprise LTSC", "CurrentBuild": "26100"}
                ),
                QueryValueEx=lambda key, name: (key._values[name], 1),
            )
            with (
                patch.object(installer_cli.sys, "platform", "win32"),
                patch.dict(sys.modules, {"winreg": fake_winreg_pro}),
                patch.object(installer_cli, "_detect_host_ram", return_value={"totalPhysMb": 16384.0}),
                patch.object(installer_cli, "_detect_is_admin", return_value=True),
            ):
                info_pro = installer_cli.detect(home_dir=tmp, appdata_dir=tmp, localappdata_dir=tmp)
                self.assertTrue(info_pro["childSessionSupported"])
                self.assertTrue(info_pro["isAdmin"])


class TestConfigureAndUnconfigure(unittest.TestCase):
    def test_configure_auto_with_no_clients_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            res = installer_cli.configure(
                clients="auto",
                home_dir=root / "home",
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["configured"], [])
            self.assertIn("hint", res)

    def test_configure_creates_merges_backups_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            appdata = root / "appdata"
            localappdata = root / "localappdata"

            # Pre-populate antigravity JSON and codex TOML with unrelated entries and comments.
            ag_cfg = home / ".gemini" / "config" / "mcp_config.json"
            ag_cfg.parent.mkdir(parents=True)
            ag_cfg.write_text(
                json.dumps(
                    {
                        "theme": "dark",
                        "mcpServers": {
                            "other-server": {"command": "node", "args": ["server.js"]},
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            codex_cfg.write_text(
                "# Top-level user comment\n"
                'model = "gpt-5"\n\n'
                "# Keep this other MCP server intact\n"
                "[mcp_servers.other_tool]\n"
                'command = "uvx"\n'
                'args = ["other-tool"]\n',
                encoding="utf-8",
            )

            # Also mark cursor as installed (new config file creation).
            (home / ".cursor").mkdir(parents=True)

            skill_src = root / "SKILL.md"
            skill_src.write_text("# Hybrid Computer Use Skill\n", encoding="utf-8")

            win_py = r"C:\Program Files\Python312\python.exe"
            win_bin = r"C:\AgyComputer\bin"

            first = installer_cli.configure(
                python_exe=win_py,
                bin_dir=win_bin,
                clients="auto",
                backend="auto",
                install_skill=True,
                skill_src=skill_src,
                home_dir=home,
                appdata_dir=appdata,
                localappdata_dir=localappdata,
            )
            self.assertTrue(first["ok"])
            configured_ids = {item["client"] for item in first["configured"]}
            self.assertEqual(configured_ids, {"antigravity", "cursor", "codex"})

            # Verify backups created for pre-existing files, none for newly created cursor config.
            self.assertEqual(len(list(ag_cfg.parent.glob("mcp_config.json.bak.*"))), 1)
            self.assertEqual(len(list(codex_cfg.parent.glob("config.toml.bak.*"))), 1)
            self.assertEqual(len(list((home / ".cursor").glob("mcp.json.bak.*"))), 0)

            # Verify JSON merge preserved unrelated keys & servers.
            ag_data = json.loads(ag_cfg.read_text(encoding="utf-8"))
            self.assertEqual(ag_data["theme"], "dark")
            self.assertIn("other-server", ag_data["mcpServers"])
            self.assertEqual(
                ag_data["mcpServers"]["agy-windows-computer"],
                {
                    "command": win_py,
                    "args": ["-m", "agy_computer.mcp_server"],
                    "env": {
                        "AGY_COMPUTER_BACKEND": "auto",
                        "AGY_COMPUTER_BIN_DIR": win_bin,
                    },
                },
            )

            # Verify TOML merge preserved comments, unrelated tables, and properly escaped Windows backslashes.
            codex_text = codex_cfg.read_text(encoding="utf-8")
            self.assertIn("# Top-level user comment", codex_text)
            self.assertIn("# Keep this other MCP server intact", codex_text)
            parsed_toml = tomllib.loads(codex_text)
            self.assertEqual(parsed_toml["model"], "gpt-5")
            self.assertEqual(parsed_toml["mcp_servers"]["other_tool"]["command"], "uvx")
            self.assertEqual(parsed_toml["mcp_servers"]["agy-windows-computer"]["command"], win_py)
            self.assertEqual(
                parsed_toml["mcp_servers"]["agy-windows-computer"]["env"]["AGY_COMPUTER_BIN_DIR"],
                win_bin,
            )

            # Verify SKILL.md installed for antigravity & codex.
            ag_skill = home / ".gemini" / "config" / "skills" / "hybrid-computer-use" / "SKILL.md"
            codex_skill = home / ".codex" / "skills" / "hybrid-computer-use" / "SKILL.md"
            self.assertTrue(ag_skill.is_file())
            self.assertTrue(codex_skill.is_file())

            # Second run must be idempotent (changed=False, no extra backups).
            second = installer_cli.configure(
                python_exe=win_py,
                bin_dir=win_bin,
                clients="auto",
                backend="auto",
                install_skill=True,
                skill_src=skill_src,
                home_dir=home,
                appdata_dir=appdata,
                localappdata_dir=localappdata,
            )
            self.assertTrue(all(not item["changed"] for item in second["configured"]))
            self.assertEqual(len(list(ag_cfg.parent.glob("mcp_config.json.bak.*"))), 1)
            self.assertEqual(len(list(codex_cfg.parent.glob("config.toml.bak.*"))), 1)

    def test_configure_refuses_malformed_json_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            ag_cfg = home / ".gemini" / "config" / "mcp_config.json"
            ag_cfg.parent.mkdir(parents=True)
            corrupted = '{ "mcpServers": { "broken": '
            ag_cfg.write_text(corrupted, encoding="utf-8")

            with self.assertRaises(ValueError):
                installer_cli.configure(
                    clients="antigravity",
                    install_skill=False,
                    home_dir=home,
                    appdata_dir=root / "appdata",
                    localappdata_dir=root / "localappdata",
                )
            self.assertEqual(ag_cfg.read_text(encoding="utf-8"), corrupted)
            self.assertEqual(list(ag_cfg.parent.glob("mcp_config.json.bak.*")), [])

    def test_unconfigure_removes_only_managed_entries_and_skill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            appdata = root / "appdata"
            localappdata = root / "localappdata"

            # Seed Codex TOML with quoted key form + another table after it.
            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            codex_cfg.write_text(
                "# Header comment\n"
                "[mcp_servers.alpha]\n"
                'command = "alpha"\n\n'
                '[mcp_servers."agy-windows-computer"]\n'
                'command = "old-python"\n'
                'args = ["-m", "agy_computer.mcp_server"]\n\n'
                '[mcp_servers."agy-windows-computer".env]\n'
                'AGY_COMPUTER_BACKEND = "sandbox"\n\n'
                "# Trailing server comment\n"
                "[mcp_servers.omega]\n"
                'command = "omega"\n',
                encoding="utf-8",
            )

            ag_cfg = home / ".gemini" / "config" / "mcp_config.json"
            ag_cfg.parent.mkdir(parents=True)
            ag_cfg.write_text(
                json.dumps({"mcpServers": {"keep-me": {"command": "echo"}}}, indent=2) + "\n",
                encoding="utf-8",
            )

            skill_src = root / "SKILL.md"
            skill_src.write_text("# Skill\n", encoding="utf-8")

            installer_cli.configure(
                python_exe=sys.executable,
                bin_dir=str(root / "bin"),
                clients="antigravity,codex",
                install_skill=True,
                skill_src=skill_src,
                home_dir=home,
                appdata_dir=appdata,
                localappdata_dir=localappdata,
            )

            ag_skill = home / ".gemini" / "config" / "skills" / "hybrid-computer-use" / "SKILL.md"
            codex_skill = home / ".codex" / "skills" / "hybrid-computer-use" / "SKILL.md"
            self.assertTrue(ag_skill.is_file())
            self.assertTrue(codex_skill.is_file())

            unconf = installer_cli.unconfigure(
                clients="all",
                remove_skill=True,
                home_dir=home,
                appdata_dir=appdata,
                localappdata_dir=localappdata,
            )
            self.assertTrue(unconf["ok"])
            self.assertFalse(ag_skill.exists())
            self.assertFalse(ag_skill.parent.exists())
            self.assertFalse(codex_skill.exists())
            self.assertFalse(codex_skill.parent.exists())

            ag_data = json.loads(ag_cfg.read_text(encoding="utf-8"))
            self.assertIn("keep-me", ag_data["mcpServers"])
            self.assertNotIn("agy-windows-computer", ag_data["mcpServers"])

            codex_text = codex_cfg.read_text(encoding="utf-8")
            self.assertIn("# Header comment", codex_text)
            self.assertIn("# Trailing server comment", codex_text)
            parsed = tomllib.loads(codex_text)
            self.assertIn("alpha", parsed["mcp_servers"])
            self.assertIn("omega", parsed["mcp_servers"])
            self.assertNotIn("agy-windows-computer", parsed["mcp_servers"])

    def test_toml_preserves_multiline_string_with_triple_newlines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            original = (
                'prompt = """\n'
                "line1\n"
                "\n"
                "\n"
                "line2\n"
                '"""\n'
                "\n"
                "[mcp_servers.other]\n"
                'command = "uvx"\n'
            )
            codex_cfg.write_text(original, encoding="utf-8")

            installer_cli.configure(
                python_exe="python3",
                bin_dir=str(root / "bin"),
                clients="codex",
                install_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertIn('line1\n\n\nline2', codex_cfg.read_text(encoding="utf-8"))

            res = installer_cli.unconfigure(
                clients="codex",
                remove_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(codex_cfg.read_text(encoding="utf-8"), original)

    def test_toml_non_bmp_unicode_path_is_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / ".codex").mkdir(parents=True)
            emoji_bin = str(root / "bin_😀_dir")
            emoji_py = str(root / "py_😀" / "python.exe")

            res = installer_cli.configure(
                python_exe=emoji_py,
                bin_dir=emoji_bin,
                clients="codex",
                install_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertTrue(res["ok"])
            codex_text = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
            parsed = tomllib.loads(codex_text)
            srv = parsed["mcp_servers"]["agy-windows-computer"]
            self.assertEqual(srv["command"], emoji_py)
            self.assertEqual(srv["env"]["AGY_COMPUTER_BIN_DIR"], emoji_bin)

    def test_toml_quoted_unicode_escape_header_replaced_and_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            codex_cfg.write_text(
                '[mcp_servers."agy-\\u0077indows-computer"]\n'
                'command = "old-py"\n\n'
                '[mcp_servers."agy-\\u0077indows-computer".env]\n'
                'AGY_COMPUTER_BACKEND = "sandbox"\n\n'
                "[mcp_servers.keep]\n"
                'command = "keep"\n',
                encoding="utf-8",
            )

            installer_cli.configure(
                python_exe="new-py",
                bin_dir=str(root / "bin"),
                clients="codex",
                install_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            text_after_cfg = codex_cfg.read_text(encoding="utf-8")
            self.assertNotIn("old-py", text_after_cfg)
            parsed = tomllib.loads(text_after_cfg)
            self.assertEqual(parsed["mcp_servers"]["agy-windows-computer"]["command"], "new-py")
            self.assertIn("keep", parsed["mcp_servers"])

            unconf = installer_cli.unconfigure(
                clients="codex",
                remove_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertTrue(unconf["ok"])
            self.assertTrue(unconf["unconfigured"][0]["removed"])
            parsed_after = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("agy-windows-computer", parsed_after["mcp_servers"])
            self.assertIn("keep", parsed_after["mcp_servers"])

    def test_toml_inline_mcp_servers_conflict_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            inline_toml = 'mcp_servers = { "agy-windows-computer" = { command = "x" } }\n'
            codex_cfg.write_text(inline_toml, encoding="utf-8")

            with self.assertRaises(ValueError):
                installer_cli.configure(
                    python_exe="py",
                    bin_dir=str(root / "bin"),
                    clients="codex",
                    install_skill=False,
                    home_dir=home,
                    appdata_dir=root / "appdata",
                    localappdata_dir=root / "localappdata",
                )
            self.assertEqual(codex_cfg.read_text(encoding="utf-8"), inline_toml)

            unconf = installer_cli.unconfigure(
                clients="codex",
                remove_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertFalse(unconf["ok"])
            self.assertEqual(len(unconf["errors"]), 1)
            self.assertEqual(unconf["errors"][0]["client"], "codex")
            self.assertEqual(codex_cfg.read_text(encoding="utf-8"), inline_toml)

    def test_configure_clients_none_configures_zero_clients(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / ".gemini").mkdir(parents=True)
            (home / ".codex").mkdir(parents=True)

            res = installer_cli.configure(
                clients="none",
                install_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["configured"], [])
            self.assertFalse((home / ".gemini" / "config" / "mcp_config.json").exists())
            self.assertFalse((home / ".codex" / "config.toml").exists())

    def test_configure_persists_pythonpath_in_json_and_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / ".gemini").mkdir(parents=True)
            (home / ".codex").mkdir(parents=True)
            pp = str(root / "custom_src")

            res = installer_cli.configure(
                python_exe="py",
                bin_dir=str(root / "bin"),
                pythonpath=pp,
                clients="antigravity,codex",
                install_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertTrue(res["ok"])

            ag_data = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(ag_data["mcpServers"]["agy-windows-computer"]["env"]["PYTHONPATH"], pp)

            codex_data = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(codex_data["mcp_servers"]["agy-windows-computer"]["env"]["PYTHONPATH"], pp)

    def test_toml_empty_mcp_servers_parent_configure_and_unconfigure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            codex_cfg.write_text("[mcp_servers]\n", encoding="utf-8")

            res = installer_cli.configure(
                python_exe="python3",
                bin_dir=str(root / "bin"),
                clients="codex",
                install_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertTrue(res["ok"])
            parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertIn("agy-windows-computer", parsed["mcp_servers"])

            unconf = installer_cli.unconfigure(
                clients="codex",
                remove_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertTrue(unconf["ok"])
            parsed_after = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertEqual(parsed_after, {"mcp_servers": {}})

    def test_toml_multiline_string_containing_managed_header_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            original = (
                'instructions = """\n'
                "[mcp_servers.agy-windows-computer]\n"
                'command = "example"\n'
                '"""\n'
                "literal_note = '''\n"
                "[mcp_servers.agy-windows-computer]\n"
                "'''\n"
            )
            codex_cfg.write_text(original, encoding="utf-8")

            res = installer_cli.configure(
                python_exe="real-py",
                bin_dir=str(root / "bin"),
                clients="codex",
                install_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertTrue(res["ok"])
            parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertIn("[mcp_servers.agy-windows-computer]", parsed["instructions"])
            self.assertIn("[mcp_servers.agy-windows-computer]", parsed["literal_note"])
            self.assertEqual(parsed["mcp_servers"]["agy-windows-computer"]["command"], "real-py")

            unconf = installer_cli.unconfigure(
                clients="codex",
                remove_skill=False,
                home_dir=home,
                appdata_dir=root / "appdata",
                localappdata_dir=root / "localappdata",
            )
            self.assertTrue(unconf["ok"])
            self.assertEqual(codex_cfg.read_text(encoding="utf-8"), original)

    def test_configure_missing_skill_fails_before_mutating_client_configs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            ag_cfg = home / ".gemini" / "config" / "mcp_config.json"
            ag_cfg.parent.mkdir(parents=True)
            original = json.dumps({"mcpServers": {"keep": {"command": "node"}}}) + "\n"
            ag_cfg.write_text(original, encoding="utf-8")

            with (
                patch.object(installer_cli, "resolve_default_skill_src", return_value=None),
                self.assertRaises(FileNotFoundError),
            ):
                installer_cli.configure(
                    python_exe="py",
                    bin_dir=str(root / "bin"),
                    clients="antigravity",
                    install_skill=True,
                    home_dir=home,
                    appdata_dir=root / "appdata",
                    localappdata_dir=root / "localappdata",
                )
            self.assertEqual(ag_cfg.read_text(encoding="utf-8"), original)
            self.assertEqual(list(ag_cfg.parent.glob("mcp_config.json.bak.*")), [])

    def test_unconfigure_partial_failure_cleans_valid_clients_and_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            appdata = root / "appdata"
            localappdata = root / "localappdata"

            # Malformed JSON for antigravity
            ag_cfg = home / ".gemini" / "config" / "mcp_config.json"
            ag_cfg.parent.mkdir(parents=True)
            ag_cfg.write_text("{broken json", encoding="utf-8")

            # Valid cursor config with managed entry
            cursor_cfg = home / ".cursor" / "mcp.json"
            cursor_cfg.parent.mkdir(parents=True)
            cursor_cfg.write_text(
                json.dumps({"mcpServers": {"agy-windows-computer": {"command": "py"}, "other": {"command": "node"}}}) + "\n",
                encoding="utf-8",
            )

            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                code = installer_cli.main(
                    [
                        "unconfigure",
                        "--clients",
                        "antigravity,cursor",
                        "--no-remove-skill",
                        "--home",
                        str(home),
                        "--appdata",
                        str(appdata),
                        "--localappdata",
                        str(localappdata),
                        "--json",
                    ]
                )
            self.assertEqual(code, 1)
            payload = json.loads(stdout_buf.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(len(payload["errors"]), 1)
            self.assertEqual(payload["errors"][0]["client"], "antigravity")
            self.assertEqual(len(payload["unconfigured"]), 1)
            self.assertEqual(payload["unconfigured"][0]["client"], "cursor")
            self.assertTrue(payload["unconfigured"][0]["removed"])

            cursor_data = json.loads(cursor_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("agy-windows-computer", cursor_data["mcpServers"])
            self.assertIn("other", cursor_data["mcpServers"])


class TestDoctor(unittest.TestCase):
    def _create_fake_bin_dir(self, bin_dir: Path) -> None:
        bin_dir.mkdir(parents=True, exist_ok=True)
        for name in installer_cli.REQUIRED_BINARIES:
            (bin_dir / name).write_bytes(b"MZ")

    def test_doctor_verifies_binaries_and_mcp_stdio_handshake(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            self._create_fake_bin_dir(bin_dir)

            if sys.platform == "win32":
                res = installer_cli.doctor(
                    python_exe=sys.executable,
                    bin_dir=bin_dir,
                    pythonpath=str(SRC),
                )
                self.assertTrue(res["ok"], msg=f"doctor failed: {res}")
                self.assertEqual(res["checks"]["mcp_stdio"]["toolCount"], 25)
                self.assertEqual(res["checks"]["mcp_stdio"]["serverVersion"], installer_cli.get_package_version())
                return

            # On Linux, agy_computer/__init__.py imports win32_utils (msvcrt).
            # Stand up a minimal agy_computer.mcp_server in a temp PYTHONPATH so doctor
            # exercises the real subprocess JSON-RPC initialize + tools/list handshake.
            fake_src = root / "fake_src"
            pkg_dir = fake_src / "agy_computer"
            pkg_dir.mkdir(parents=True)
            version = installer_cli.get_package_version()
            (pkg_dir / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
            (pkg_dir / "mcp_server.py").write_text(
                "import json, sys\n"
                f'VERSION = "{version}"\n'
                "for line in sys.stdin:\n"
                "    msg = json.loads(line)\n"
                "    req_id = msg.get('id')\n"
                "    method = msg.get('method')\n"
                "    if method == 'initialize':\n"
                "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'serverInfo': {'name': 'agy', 'version': VERSION}}}\n"
                "    elif method == 'tools/list':\n"
                "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': [{'name': f't{i}'} for i in range(25)]}}\n"
                "    else:\n"
                "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {}}\n"
                "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )

            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                code = installer_cli.main(
                    [
                        "doctor",
                        "--python-exe",
                        sys.executable,
                        "--bin-dir",
                        str(bin_dir),
                        "--pythonpath",
                        str(fake_src),
                        "--json",
                    ]
                )
            self.assertEqual(code, 0, msg=stdout_buf.getvalue())
            payload = json.loads(stdout_buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["checks"]["binaries"]["ok"])
            self.assertTrue(payload["checks"]["mcp_stdio"]["ok"])
            self.assertEqual(payload["checks"]["mcp_stdio"]["toolCount"], 25)
            self.assertEqual(payload["checks"]["mcp_stdio"]["serverVersion"], version)

    def test_doctor_fails_on_mcp_nonzero_exit_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            self._create_fake_bin_dir(bin_dir)

            # Non-zero exit subprocess
            fake_proc_err = types.SimpleNamespace(
                communicate=lambda input=None, timeout=None: ("", "boom stderr"),
                returncode=2,
                kill=lambda: None,
                poll=lambda: 2,
                wait=lambda timeout=None: 2,
            )
            with patch.object(installer_cli.subprocess, "Popen", return_value=fake_proc_err):
                res = installer_cli.doctor(python_exe=sys.executable, bin_dir=bin_dir)
                self.assertFalse(res["ok"])
                self.assertFalse(res["checks"]["mcp_stdio"]["ok"])
                self.assertEqual(res["checks"]["mcp_stdio"]["returncode"], 2)
                self.assertIn("boom stderr", res["checks"]["mcp_stdio"]["error"])

            # TimeoutExpired subprocess
            killed = {"flag": False}

            def _timeout_communicate(input=None, timeout=None):
                if not killed["flag"]:
                    raise installer_cli.subprocess.TimeoutExpired(cmd=["py"], timeout=15)
                return ("", "")

            def _kill():
                killed["flag"] = True

            fake_proc_timeout = types.SimpleNamespace(
                communicate=_timeout_communicate,
                returncode=None,
                kill=_kill,
                poll=lambda: 0 if killed["flag"] else None,
                wait=lambda timeout=None: 0,
            )
            with patch.object(installer_cli.subprocess, "Popen", return_value=fake_proc_timeout):
                res = installer_cli.doctor(python_exe=sys.executable, bin_dir=bin_dir)
                self.assertFalse(res["ok"])
                self.assertFalse(res["checks"]["mcp_stdio"]["ok"])
                self.assertTrue(killed["flag"])
                self.assertIn("timed out", res["checks"]["mcp_stdio"]["error"].lower())

    def test_doctor_child_session_fails_when_sessions_dir_missing(self) -> None:
        fake_pkg = types.ModuleType("agy_computer")
        fake_router = types.SimpleNamespace(is_child_session_environment_ready=lambda: True)
        fake_child = types.SimpleNamespace(load_dpapi_credential=lambda: {"username": "AgyDesktopAgent", "password": "secret"})
        fake_win32 = types.SimpleNamespace(assert_control_dir_sealed_from_user=lambda p, u: None)
        with (
            patch.object(installer_cli, "__package__", "agy_computer"),
            patch.dict(
                sys.modules,
                {
                    "agy_computer": fake_pkg,
                    "agy_computer.router": fake_router,
                    "agy_computer.child_session_backend": fake_child,
                    "agy_computer.win32_utils": fake_win32,
                },
            ),
            patch.object(Path, "is_dir", return_value=False),
        ):
            res = installer_cli._check_child_session()
            self.assertFalse(res["ok"])
            self.assertFalse(res["controlDirSealed"])
            self.assertIn("sessions", res["error"])

    def test_doctor_child_session_fails_when_dpapi_unreadable_or_empty(self) -> None:
        fake_pkg = types.ModuleType("agy_computer")
        fake_router = types.SimpleNamespace(is_child_session_environment_ready=lambda: True)
        fake_win32 = types.SimpleNamespace(assert_control_dir_sealed_from_user=lambda p, u: None)

        def _boom():
            raise RuntimeError("CryptUnprotectData failed")

        for fake_child in (
            types.SimpleNamespace(load_dpapi_credential=_boom),
            types.SimpleNamespace(load_dpapi_credential=lambda: {"username": "", "password": ""}),
            types.SimpleNamespace(load_dpapi_credential=lambda: None),
        ):
            with (
                patch.object(installer_cli, "__package__", "agy_computer"),
                patch.dict(
                    sys.modules,
                    {
                        "agy_computer": fake_pkg,
                        "agy_computer.router": fake_router,
                        "agy_computer.child_session_backend": fake_child,
                        "agy_computer.win32_utils": fake_win32,
                    },
                ),
                patch.object(Path, "is_dir", return_value=True),
            ):
                res = installer_cli._check_child_session()
                self.assertFalse(res["ok"])
                self.assertFalse(res["credentialsReady"])
                self.assertTrue(res["controlDirSealed"])
                self.assertTrue(res.get("error"))

    def test_doctor_returns_nonzero_when_binaries_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_bin = Path(tmp) / "empty_bin"
            empty_bin.mkdir()
            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                code = installer_cli.main(
                    ["doctor", "--python-exe", sys.executable, "--bin-dir", str(empty_bin), "--json"]
                )
            self.assertEqual(code, 1)
            payload = json.loads(stdout_buf.getvalue())
            self.assertFalse(payload["ok"])
            self.assertFalse(payload["checks"]["binaries"]["ok"])
            self.assertEqual(len(payload["checks"]["binaries"]["missing"]), 5)


if __name__ == "__main__":
    unittest.main()
