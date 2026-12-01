"""Unit tests for src/agy_computer/router.py."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

try:
    from agy_computer.router import (  # noqa: E402
        RoutingDecision,
        is_child_session_environment_ready,
        select_backend,
    )
except ModuleNotFoundError as exc:
    if exc.name != "msvcrt":
        raise
    _router_path = SRC / "agy_computer" / "router.py"
    _spec = importlib.util.spec_from_file_location("agy_computer_router", _router_path)
    assert _spec is not None and _spec.loader is not None
    _router_mod = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = _router_mod
    _spec.loader.exec_module(_router_mod)
    RoutingDecision = _router_mod.RoutingDecision
    is_child_session_environment_ready = _router_mod.is_child_session_environment_ready
    select_backend = _router_mod.select_backend


class TestRoutingDecision(unittest.TestCase):
    def test_to_dict_returns_expected_structure_and_copies(self) -> None:
        fallbacks = ["hidden_desktop"]
        signals = {"requires_gui": True}
        decision = RoutingDecision(
            backend="child_session",
            reason="Explicit requires_gui=True",
            fallback_candidates=fallbacks,
            signals=signals,
        )
        as_dict = decision.to_dict()
        self.assertEqual(
            as_dict,
            {
                "backend": "child_session",
                "reason": "Explicit requires_gui=True",
                "fallback_candidates": ["hidden_desktop"],
                "signals": {"requires_gui": True},
            },
        )
        as_dict["fallback_candidates"].append("sandbox")
        as_dict["signals"]["extra"] = 1
        self.assertEqual(decision.fallback_candidates, ["hidden_desktop"])
        self.assertEqual(decision.signals, {"requires_gui": True})


class TestSelectBackendExplicitOverrides(unittest.TestCase):
    def test_default_empty_hint_chooses_sandbox(self) -> None:
        decision = select_backend()
        self.assertEqual(decision.backend, "sandbox")
        self.assertEqual(decision.signals["matched_category"], "default")

    def test_unmatched_hint_defaults_to_sandbox(self) -> None:
        decision = select_backend(task_hint="perform routine maintenance work")
        self.assertEqual(decision.backend, "sandbox")
        self.assertEqual(decision.signals["matched_category"], "default")

    def test_untrusted_prefers_sandbox_even_with_gui_hint(self) -> None:
        decision = select_backend(
            task_hint="open untrusted browser window and click",
            untrusted=True,
        )
        self.assertEqual(decision.backend, "sandbox")
        self.assertEqual(decision.fallback_candidates, [])
        self.assertEqual(decision.signals["matched_category"], "explicit_untrusted")

    def test_untrusted_overridden_by_explicit_gui_flags(self) -> None:
        for kw in (
            {"requires_gui": True},
            {"needs_preview": True},
            {"needs_full_gui": True},
        ):
            with self.subTest(kw=kw):
                dec = select_backend(untrusted=True, avail_memory_mb=2048.0, **kw)
                self.assertEqual(dec.backend, "child_session")
                self.assertEqual(dec.fallback_candidates, [])

    def test_untrusted_gui_never_falls_back_to_hidden_desktop(self) -> None:
        failure_cases = [
            {"child_session_slot_busy": True},
            {"child_session_available": False},
            {"avail_memory_mb": 512.0},
            {"registered_backends": ["hidden_desktop", "sandbox"]},
        ]
        gui_flags = [
            {"requires_gui": True},
            {"needs_preview": True},
            {"needs_full_gui": True},
        ]
        for flags in gui_flags:
            for failure in failure_cases:
                with self.subTest(flags=flags, failure=failure):
                    with self.assertRaises(RuntimeError) as ctx:
                        select_backend(untrusted=True, **flags, **failure)
                    self.assertIn("hidden_desktop", str(ctx.exception))

    def test_needs_preview_and_needs_full_gui_require_child_session(self) -> None:
        preview_dec = select_backend(
            needs_preview=True,
            child_session_slot_busy=True,
            avail_memory_mb=512.0,
        )
        self.assertEqual(preview_dec.backend, "child_session")
        self.assertEqual(preview_dec.fallback_candidates, [])

        full_gui_dec = select_backend(needs_full_gui=True)
        self.assertEqual(full_gui_dec.backend, "child_session")
        self.assertEqual(full_gui_dec.fallback_candidates, [])

        with self.assertRaises(ValueError):
            select_backend(
                needs_preview=True,
                registered_backends=["hidden_desktop", "sandbox"],
            )
        with self.assertRaises(ValueError):
            select_backend(
                needs_full_gui=True,
                registered_backends=["hidden_desktop", "sandbox"],
            )

    def test_requires_gui_false_chooses_sandbox(self) -> None:
        decision = select_backend(
            task_hint="open notepad and take screenshot",
            requires_gui=False,
        )
        self.assertEqual(decision.backend, "sandbox")
        self.assertEqual(decision.fallback_candidates, [])
        with self.assertRaises(ValueError):
            select_backend(
                requires_gui=False,
                registered_backends=["child_session", "hidden_desktop"],
            )

    def test_requires_gui_true_prefers_child_session_and_fallbacks(self) -> None:
        ok_dec = select_backend(requires_gui=True, avail_memory_mb=2048.0)
        self.assertEqual(ok_dec.backend, "child_session")
        self.assertEqual(ok_dec.fallback_candidates, ["hidden_desktop"])

        threshold_dec = select_backend(requires_gui=True, avail_memory_mb=1536.0)
        self.assertEqual(threshold_dec.backend, "child_session")

        low_mem_dec = select_backend(requires_gui=True, avail_memory_mb=1535.0)
        self.assertEqual(low_mem_dec.backend, "hidden_desktop")

        busy_dec = select_backend(requires_gui=True, child_session_slot_busy=True)
        self.assertEqual(busy_dec.backend, "hidden_desktop")

        unavail_dec = select_backend(requires_gui=True, child_session_available=False)
        self.assertEqual(unavail_dec.backend, "hidden_desktop")

        no_hd_busy = select_backend(
            requires_gui=True,
            child_session_slot_busy=True,
            registered_backends=["child_session", "sandbox"],
        )
        self.assertEqual(no_hd_busy.backend, "child_session")

        only_hd = select_backend(
            requires_gui=True,
            registered_backends=["hidden_desktop", "sandbox"],
        )
        self.assertEqual(only_hd.backend, "hidden_desktop")

        with self.assertRaises(ValueError):
            select_backend(requires_gui=True, registered_backends=["sandbox"])


class TestSelectBackendKeywordHeuristics(unittest.TestCase):
    def test_english_headless_keywords(self) -> None:
        hints = [
            "Run python script to parse csv and json files",
            "Execute bash curl grep command in shell",
            "Compile, build, and test node cli project",
            "Extract zip archive from untrusted pdf batch",
        ]
        for hint in hints:
            with self.subTest(hint=hint):
                dec = select_backend(task_hint=hint)
                self.assertEqual(dec.backend, "sandbox")
                self.assertEqual(dec.signals["matched_category"], "headless_keywords")

    def test_chinese_headless_keywords(self) -> None:
        hints = [
            "运行脚本批量处理并转换数据",
            "用沙箱命令解压并解析文件",
            "编译和测试代码",
        ]
        for hint in hints:
            with self.subTest(hint=hint):
                dec = select_backend(task_hint=hint)
                self.assertEqual(dec.backend, "sandbox")
                self.assertEqual(dec.signals["matched_category"], "headless_keywords")

    def test_lightweight_probe_keywords(self) -> None:
        hints = [
            "run hidden_desktop check",
            "launch hidden desktop session",
            "quick gui probe on background window",
            "lightweight probe",
            "background probe",
            "执行隐藏桌面轻量探测",
        ]
        for hint in hints:
            with self.subTest(hint=hint):
                dec = select_backend(task_hint=hint)
                self.assertEqual(dec.backend, "hidden_desktop")
                self.assertEqual(dec.signals["matched_category"], "probe_keywords")

    def test_english_rich_gui_keywords(self) -> None:
        hints = [
            "Open notepad and click menu",
            "Launch chrome or edge browser and take screenshot",
            "Drag window inside paint or photoshop",
            "Inspect electron app via uia for office excel word preview",
            "Automate desktop gui interaction",
        ]
        for hint in hints:
            with self.subTest(hint=hint):
                dec = select_backend(task_hint=hint)
                self.assertEqual(dec.backend, "child_session")
                self.assertEqual(dec.signals["matched_category"], "rich_gui_keywords")

    def test_chinese_rich_gui_keywords(self) -> None:
        hints = [
            "打开桌面记事本并点击菜单",
            "在浏览器窗口拖拽并截图预览",
            "使用画图界面操作",
        ]
        for hint in hints:
            with self.subTest(hint=hint):
                dec = select_backend(task_hint=hint)
                self.assertEqual(dec.backend, "child_session")
                self.assertEqual(dec.signals["matched_category"], "rich_gui_keywords")

    def test_keyword_boundaries_and_precedence(self) -> None:
        # "click" must not match "cli" as headless.
        click_dec = select_backend(task_hint="click the submit button")
        self.assertEqual(click_dec.backend, "child_session")

        # "latest" must not falsely match "test".
        latest_dec = select_backend(task_hint="check latest status")
        self.assertEqual(latest_dec.backend, "sandbox")
        self.assertEqual(latest_dec.signals["matched_category"], "default")

        # Mixed headless + rich GUI ("test" + "browser/click") needs GUI -> child_session.
        mixed_dec = select_backend(task_hint="test browser click flow")
        self.assertEqual(mixed_dec.backend, "child_session")

    def test_rich_gui_keyword_resource_fallbacks(self) -> None:
        unavail = select_backend(
            task_hint="open notepad window",
            child_session_available=False,
        )
        self.assertEqual(unavail.backend, "hidden_desktop")

        busy = select_backend(
            task_hint="open notepad window",
            child_session_slot_busy=True,
        )
        self.assertEqual(busy.backend, "hidden_desktop")

        low_mem = select_backend(
            task_hint="open notepad window",
            avail_memory_mb=1024.0,
        )
        self.assertEqual(low_mem.backend, "hidden_desktop")

        busy_no_hd = select_backend(
            task_hint="open notepad window",
            child_session_slot_busy=True,
            registered_backends=["child_session", "sandbox"],
        )
        self.assertEqual(busy_no_hd.backend, "child_session")

        low_mem_no_hd = select_backend(
            task_hint="open notepad window",
            avail_memory_mb=1024.0,
            registered_backends=["child_session", "sandbox"],
        )
        self.assertEqual(low_mem_no_hd.backend, "child_session")

        with self.assertRaises(ValueError):
            select_backend(
                task_hint="open notepad window",
                child_session_available=False,
                registered_backends=["child_session", "sandbox"],
            )


class TestRegisteredBackendValidationAndSignals(unittest.TestCase):
    def test_fail_fast_when_registered_backends_empty_or_incompatible(self) -> None:
        with self.assertRaises(ValueError):
            select_backend(registered_backends=[])
        with self.assertRaises(ValueError):
            select_backend(task_hint="", registered_backends=["child_session"])
        with self.assertRaises(ValueError):
            select_backend(untrusted=True, registered_backends=["child_session"])
        with self.assertRaises(ValueError):
            select_backend(task_hint="quick gui probe", registered_backends=["sandbox"])
        with self.assertRaises(ValueError):
            select_backend(task_hint="open chrome window", registered_backends=["sandbox"])

    def test_allow_network_and_signals_recorded(self) -> None:
        dec = select_backend(
            task_hint="curl json api",
            allow_network=True,
            avail_memory_mb=4096.0,
            low_memory_threshold_mb=1536.0,
        )
        self.assertEqual(dec.backend, "sandbox")
        self.assertTrue(dec.signals["allow_network"])
        self.assertFalse(dec.signals["low_memory"])
        self.assertFalse(dec.signals["needs_file_transfer"])
        self.assertEqual(dec.signals["avail_memory_mb"], 4096.0)


class TestFileTransferRouting(unittest.TestCase):
    def test_needs_file_transfer_excludes_hidden_desktop_on_gui_and_probe(self) -> None:
        # Ready child_session succeeds and never includes hidden_desktop in fallbacks.
        for kwargs in (
            {"requires_gui": True},
            {"task_hint": "quick gui probe"},
            {"task_hint": "run hidden_desktop check"},
            {"task_hint": "open notepad window"},
        ):
            with self.subTest(kwargs=kwargs):
                dec = select_backend(needs_file_transfer=True, avail_memory_mb=2048.0, **kwargs)
                self.assertEqual(dec.backend, "child_session")
                self.assertNotIn("hidden_desktop", dec.fallback_candidates)
                self.assertEqual(dec.fallback_candidates, [])
                self.assertTrue(dec.signals["needs_file_transfer"])

    def test_needs_file_transfer_raises_when_gui_or_probe_cannot_use_child_session(self) -> None:
        failure_cases = [
            {"child_session_slot_busy": True},
            {"child_session_available": False},
            {"avail_memory_mb": 512.0},
            {"registered_backends": ["hidden_desktop", "sandbox"]},
        ]
        workloads = [
            {"requires_gui": True},
            {"task_hint": "quick gui probe"},
            {"task_hint": "open notepad window"},
        ]
        for workload in workloads:
            for failure in failure_cases:
                with self.subTest(workload=workload, failure=failure):
                    with self.assertRaises(RuntimeError) as ctx:
                        select_backend(needs_file_transfer=True, **workload, **failure)
                    self.assertIn("hidden_desktop", str(ctx.exception))

    def test_needs_file_transfer_allows_sandbox_and_excludes_hidden_desktop_fallback(self) -> None:
        for kwargs in (
            {},
            {"task_hint": "run python script"},
            {"requires_gui": False, "task_hint": "quick gui probe"},
        ):
            with self.subTest(kwargs=kwargs):
                dec = select_backend(needs_file_transfer=True, **kwargs)
                self.assertEqual(dec.backend, "sandbox")
                self.assertNotIn("hidden_desktop", dec.fallback_candidates)
                self.assertTrue(dec.signals["needs_file_transfer"])


class TestChildSessionEnvironmentReady(unittest.TestCase):
    def test_missing_localappdata_returns_false(self) -> None:
        with patch.dict(os.environ, {"LOCALAPPDATA": ""}, clear=False):
            self.assertFalse(is_child_session_environment_ready())

    def test_missing_dpapi_file_returns_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"LOCALAPPDATA": tmp}, clear=False):
                self.assertFalse(is_child_session_environment_ready())

    def test_present_dpapi_file_returns_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred = Path(tmp) / "AgyComputer" / "agent_cred.dpapi"
            cred.parent.mkdir(parents=True, exist_ok=True)
            cred.write_bytes(b"dpapi-blob")
            with patch.dict(os.environ, {"LOCALAPPDATA": tmp}, clear=False):
                self.assertTrue(is_child_session_environment_ready())


if __name__ == "__main__":
    unittest.main(verbosity=2)
