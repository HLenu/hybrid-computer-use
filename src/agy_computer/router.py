"""Automatic hybrid task router for backend='auto' (M3 automatic routing foundation).

Pure Python stdlib, zero external dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "RoutingDecision",
    "select_backend",
    "is_child_session_environment_ready",
]

DEFAULT_BACKENDS: Tuple[str, ...] = ("child_session", "hidden_desktop", "sandbox")

HEADLESS_KEYWORDS: Tuple[str, ...] = (
    "script",
    "cli",
    "shell",
    "cmd",
    "python",
    "node",
    "git",
    "compile",
    "build",
    "test",
    "parse",
    "extract",
    "archive",
    "zip",
    "untrusted",
    "sandbox",
    "csv",
    "json",
    "pdf",
    "grep",
    "curl",
    "bash",
    "脚本",
    "命令",
    "沙箱",
    "代码",
    "解压",
    "解析",
    "编译",
    "测试",
    "转换",
    "批量",
    "处理",
)

LIGHTWEIGHT_PROBE_KEYWORDS: Tuple[str, ...] = (
    "hidden_desktop",
    "hidden desktop",
    "quick gui probe",
    "lightweight probe",
    "background probe",
    "轻量探测",
    "隐藏桌面",
)

RICH_GUI_KEYWORDS: Tuple[str, ...] = (
    "gui",
    "desktop",
    "window",
    "click",
    "drag",
    "menu",
    "browser",
    "chrome",
    "edge",
    "notepad",
    "paint",
    "office",
    "excel",
    "word",
    "preview",
    "screenshot",
    "photoshop",
    "electron",
    "uia",
    "桌面",
    "窗口",
    "点击",
    "拖拽",
    "菜单",
    "浏览器",
    "预览",
    "截图",
    "画图",
    "记事本",
    "界面",
)


@dataclass
class RoutingDecision:
    """Deterministic backend routing outcome with diagnostic signals."""

    backend: str
    reason: str
    fallback_candidates: List[str] = field(default_factory=list)
    signals: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "backend": self.backend,
            "reason": self.reason,
            "fallback_candidates": list(self.fallback_candidates),
            "signals": dict(self.signals),
        }


def _match_keywords(task_hint: str, keywords: Sequence[str]) -> List[str]:
    """Match English (word/boundary-aware) and Chinese (substring) keywords."""
    if not task_hint:
        return []
    hint_lower = task_hint.lower()
    hint_spaced = re.sub(r"[\s_-]+", " ", hint_lower)
    matched: List[str] = []

    for kw in keywords:
        if any(ord(ch) > 127 for ch in kw):
            if kw in hint_lower:
                matched.append(kw)
            continue

        if " " in kw or "_" in kw:
            pattern = rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])"
            haystack = hint_lower if "_" in kw else hint_spaced
            if re.search(pattern, haystack):
                matched.append(kw)
        else:
            # Allow common English inflections (s/es/ed/ing) while preventing substring
            # collisions such as "cli" matching inside "click" or "test" in "latest".
            pattern = rf"(?<![a-z0-9]){re.escape(kw)}(?:s|es|ed|ing)?(?![a-z])"
            if re.search(pattern, hint_lower):
                matched.append(kw)

    return matched


def _validate_registered(chosen: str, registered: set[str], registered_order: List[str]) -> None:
    if chosen not in registered:
        raise ValueError(
            f"Selected backend {chosen!r} is not in registered backends {registered_order!r}."
        )


def _child_session_unavailable_reason(
    registered: set[str],
    child_session_available: bool,
    child_session_slot_busy: bool,
    low_memory: bool,
) -> Optional[str]:
    if "child_session" not in registered:
        return "child_session is not registered"
    if not child_session_available:
        return "child_session is unavailable"
    if child_session_slot_busy:
        return "child_session slot is busy"
    if low_memory:
        return "host memory is below threshold"
    return None


def _build_fallbacks(
    chosen: str,
    registered: set[str],
    *,
    allow_non_isolated_gui: bool,
    allow_child_session: bool,
) -> List[str]:
    candidates: List[str] = []
    if chosen == "child_session":
        if allow_non_isolated_gui and "hidden_desktop" in registered:
            candidates.append("hidden_desktop")
    elif chosen == "hidden_desktop":
        if allow_child_session and "child_session" in registered:
            candidates.append("child_session")
    elif chosen == "sandbox":
        if allow_non_isolated_gui and "hidden_desktop" in registered:
            candidates.append("hidden_desktop")
        if allow_child_session and "child_session" in registered:
            candidates.append("child_session")
    return [c for c in candidates if c != chosen and c in registered]


def select_backend(
    task_hint: str = "",
    requires_gui: Optional[bool] = None,
    untrusted: bool = False,
    needs_preview: bool = False,
    needs_full_gui: bool = False,
    allow_network: bool = False,
    avail_memory_mb: Optional[float] = None,
    low_memory_threshold_mb: float = 1536.0,
    child_session_slot_busy: bool = False,
    child_session_available: bool = True,
    registered_backends: Optional[Sequence[str]] = None,
    needs_file_transfer: bool = False,
) -> RoutingDecision:
    """Select the optimal ComputerBackend for a task deterministically."""
    if registered_backends is None:
        registered_order = list(DEFAULT_BACKENDS)
    else:
        registered_order = [str(b) for b in registered_backends]
    registered = set(registered_order)

    if not registered:
        raise ValueError("No backends are registered; cannot select a backend.")

    hint = (task_hint or "").strip()
    low_memory = (
        avail_memory_mb is not None
        and float(avail_memory_mb) < float(low_memory_threshold_mb)
    )

    matched_category = "default"
    matched_keywords: List[str] = []
    allow_non_isolated_fallback = not untrusted and not needs_file_transfer
    allow_child_fallback = bool(child_session_available)

    if untrusted and requires_gui is not True and not needs_preview and not needs_full_gui:
        chosen = "sandbox"
        reason = "Untrusted workload routed to isolated AppContainer sandbox."
        matched_category = "explicit_untrusted"
        allow_non_isolated_fallback = False
        allow_child_fallback = False
    elif untrusted and (requires_gui is True or needs_preview or needs_full_gui):
        unavail_reason = _child_session_unavailable_reason(
            registered,
            child_session_available,
            child_session_slot_busy,
            low_memory,
        )
        if unavail_reason is not None:
            raise RuntimeError(
                "Untrusted GUI workloads cannot fall back to non-isolated hidden_desktop, "
                f"and {unavail_reason}."
            )
        chosen = "child_session"
        if needs_preview or needs_full_gui:
            matched_category = "explicit_preview_or_full_gui"
            reason = (
                "Live preview / Take Control requires Child Session."
                if needs_preview
                else "Full GUI interaction (SendInput/menus/drag/GPU) requires Child Session."
            )
        else:
            matched_category = "explicit_gui"
            reason = "Untrusted GUI workload routed to isolated Child Session."
        allow_non_isolated_fallback = False
    elif needs_preview or needs_full_gui:
        chosen = "child_session"
        matched_category = "explicit_preview_or_full_gui"
        reason = (
            "Live preview / Take Control requires Child Session."
            if needs_preview
            else "Full GUI interaction (SendInput/menus/drag/GPU) requires Child Session."
        )
        allow_non_isolated_fallback = False
    elif requires_gui is False:
        chosen = "sandbox"
        matched_category = "explicit_no_gui"
        reason = "Explicit requires_gui=False routed to headless AppContainer sandbox."
        allow_non_isolated_fallback = False
        allow_child_fallback = False
    elif requires_gui is True:
        matched_category = "explicit_gui"
        unavail_reason = _child_session_unavailable_reason(
            registered,
            child_session_available,
            child_session_slot_busy,
            low_memory,
        )
        if unavail_reason is None:
            chosen = "child_session"
            reason = "Explicit requires_gui=True routed to full Child Session."
        elif needs_file_transfer:
            raise RuntimeError(
                "No transfer-capable GUI backend available: hidden_desktop does not support "
                f"file transfer, and {unavail_reason}."
            )
        elif "hidden_desktop" in registered:
            chosen = "hidden_desktop"
            if not child_session_available:
                reason = "Explicit requires_gui=True fell back to hidden_desktop (child_session unavailable)."
            elif child_session_slot_busy:
                reason = "Explicit requires_gui=True fell back to hidden_desktop (child_session slot busy)."
            elif low_memory:
                reason = "Explicit requires_gui=True fell back to hidden_desktop (host memory below threshold)."
            else:
                reason = "Explicit requires_gui=True routed to hidden_desktop (child_session not registered)."
        else:
            chosen = "child_session"
            reason = "Explicit requires_gui=True routed to child_session (hidden_desktop not registered)."
    else:
        probe_matches = _match_keywords(hint, LIGHTWEIGHT_PROBE_KEYWORDS)
        rich_gui_matches = _match_keywords(hint, RICH_GUI_KEYWORDS)
        headless_matches = _match_keywords(hint, HEADLESS_KEYWORDS)

        if probe_matches:
            matched_category = "probe_keywords"
            matched_keywords = probe_matches
            if needs_file_transfer:
                unavail_reason = _child_session_unavailable_reason(
                    registered,
                    child_session_available,
                    child_session_slot_busy,
                    low_memory,
                )
                if unavail_reason is None:
                    chosen = "child_session"
                    reason = (
                        f"Lightweight GUI probe keyword(s) {probe_matches} routed to "
                        "child_session because file transfer is required."
                    )
                else:
                    raise RuntimeError(
                        f"No transfer-capable backend available for probe keyword(s) {probe_matches}: "
                        f"hidden_desktop does not support file transfer, and {unavail_reason}."
                    )
            else:
                chosen = "hidden_desktop"
                reason = f"Lightweight GUI probe keyword(s) {probe_matches} matched hidden_desktop."
        elif rich_gui_matches:
            matched_category = "rich_gui_keywords"
            matched_keywords = rich_gui_matches
            unavail_reason = _child_session_unavailable_reason(
                registered,
                child_session_available,
                child_session_slot_busy,
                low_memory,
            )
            if untrusted or needs_file_transfer:
                if unavail_reason is None:
                    chosen = "child_session"
                    reason = f"Rich GUI keyword(s) {rich_gui_matches} matched child_session."
                else:
                    prefix = (
                        "Untrusted GUI workloads cannot fall back to non-isolated hidden_desktop"
                        if untrusted
                        else "No transfer-capable GUI backend available (hidden_desktop does not support file transfer)"
                    )
                    raise RuntimeError(f"{prefix}, and {unavail_reason}.")
            elif not child_session_available:
                chosen = "hidden_desktop"
                reason = (
                    f"Rich GUI keyword(s) {rich_gui_matches} fell back to hidden_desktop "
                    "(child_session unavailable)."
                )
            elif child_session_slot_busy and "hidden_desktop" in registered:
                chosen = "hidden_desktop"
                reason = (
                    f"Rich GUI keyword(s) {rich_gui_matches} fell back to hidden_desktop "
                    "(child_session slot busy)."
                )
            elif low_memory and "hidden_desktop" in registered:
                chosen = "hidden_desktop"
                reason = (
                    f"Rich GUI keyword(s) {rich_gui_matches} fell back to hidden_desktop "
                    "(host memory below threshold)."
                )
            elif "child_session" not in registered and "hidden_desktop" in registered:
                chosen = "hidden_desktop"
                reason = (
                    f"Rich GUI keyword(s) {rich_gui_matches} routed to hidden_desktop "
                    "(child_session not registered)."
                )
            else:
                chosen = "child_session"
                reason = f"Rich GUI keyword(s) {rich_gui_matches} matched child_session."
        elif headless_matches:
            chosen = "sandbox"
            matched_category = "headless_keywords"
            matched_keywords = headless_matches
            reason = f"Headless/CLI keyword(s) {headless_matches} matched AppContainer sandbox."
        else:
            chosen = "sandbox"
            matched_category = "default"
            reason = (
                "Defaulting to AppContainer sandbox (zero idle RAM overhead; "
                "avoids starting 1.5 GB Child Session unnecessarily)."
            )

    _validate_registered(chosen, registered, registered_order)

    fallbacks = _build_fallbacks(
        chosen,
        registered,
        allow_non_isolated_gui=allow_non_isolated_fallback,
        allow_child_session=allow_child_fallback,
    )
    signals: Dict[str, Any] = {
        "task_hint": hint,
        "requires_gui": requires_gui,
        "untrusted": bool(untrusted),
        "needs_preview": bool(needs_preview),
        "needs_full_gui": bool(needs_full_gui),
        "needs_file_transfer": bool(needs_file_transfer),
        "allow_network": bool(allow_network),
        "avail_memory_mb": avail_memory_mb,
        "low_memory_threshold_mb": low_memory_threshold_mb,
        "low_memory": low_memory,
        "child_session_slot_busy": bool(child_session_slot_busy),
        "child_session_available": bool(child_session_available),
        "matched_category": matched_category,
        "matched_keywords": matched_keywords,
        "registered_backends": list(registered_order) if registered_backends is not None else None,
    }
    return RoutingDecision(
        backend=chosen,
        reason=reason,
        fallback_candidates=fallbacks,
        signals=signals,
    )


def is_child_session_environment_ready(shared_root: str = r"C:\ProgramData\AgyComputer") -> bool:
    """Safely check whether Child Session DPAPI credentials exist in LOCALAPPDATA."""
    try:
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if not local_appdata:
            return False
        _ = shared_root
        cred_path = Path(local_appdata) / "AgyComputer" / "agent_cred.dpapi"
        return cred_path.is_file()
    except Exception:
        return False
