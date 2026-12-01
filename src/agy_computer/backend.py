"""Abstract ComputerBackend interface — backend-agnostic contract for Antigravity Computer Use."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional


class ComputerBackend(ABC):
    """Unified interface hiding whether the isolated desktop is ChildSession, HiddenDesktop, Sandbox, or VM."""

    supports_gui: bool = True

    def get_capabilities(self) -> Dict[str, Any]:
        """Return structured capability metadata for task routing and inspection."""
        return {
            "supportsGui": bool(self.supports_gui),
            "headless": not bool(self.supports_gui),
        }

    @abstractmethod
    def create(self) -> Dict[str, Any]:
        """Provision and start the isolated desktop environment."""

    @abstractmethod
    def destroy(self) -> Dict[str, Any]:
        """Tear down the isolated desktop environment cleanly."""

    @abstractmethod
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
        """Combined observation: open windows + foreground UIA tree (with short refs e1..eN) + optional screenshot."""

    @abstractmethod
    def screenshot(
        self,
        save_path: Optional[str] = None,
        include_base64: bool = True,
        image_format: str = "png",
        image_quality: int = 75,
        image_scale: float = 1.0,
    ) -> Dict[str, Any]:
        """Capture the isolated desktop screen."""

    @abstractmethod
    def listWindows(self) -> List[Dict[str, Any]]:
        """List visible windows inside the isolated desktop."""

    @abstractmethod
    def inspectUI(
        self,
        hwnd: Optional[str] = None,
        max_depth: int = 5,
        max_elements: int = 120,
    ) -> Dict[str, Any]:
        """Inspect the UI Automation semantic tree for the foreground or specified window."""

    @abstractmethod
    def click(self, x: int, y: int, button: str = "left") -> Dict[str, Any]:
        """Click at screen coordinates (x, y)."""

    @abstractmethod
    def doubleClick(self, x: int, y: int) -> Dict[str, Any]:
        """Double-click at screen coordinates (x, y)."""

    @abstractmethod
    def move(self, x: int, y: int) -> Dict[str, Any]:
        """Move the virtual cursor to (x, y)."""

    @abstractmethod
    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> Dict[str, Any]:
        """Drag from (x1, y1) to (x2, y2)."""

    @abstractmethod
    def scroll(self, x: int, y: int, delta_y: int = -120, delta_x: int = 0) -> Dict[str, Any]:
        """Scroll wheel at (x, y). Negative delta_y scrolls down; positive scrolls up."""

    @abstractmethod
    def type(self, text: str) -> Dict[str, Any]:
        """Type Unicode text into the currently focused control."""

    @abstractmethod
    def key(self, key: str) -> Dict[str, Any]:
        """Send a key or key combination (e.g. 'Enter', 'Ctrl+S', 'Alt+F4')."""

    @abstractmethod
    def invoke(self, ref: str, ui_generation: Optional[int] = None) -> Dict[str, Any]:
        """Invoke a semantic UI element by ref (UIA Invoke/ExpandCollapse/Toggle/Select first, click fallback)."""

    @abstractmethod
    def setValue(
        self,
        ref: str,
        value: str,
        replace: bool = True,
        ui_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Set text value on a semantic UI element by ref (UIA ValuePattern first, focus+type fallback)."""

    @abstractmethod
    def launch(
        self,
        command: str,
        args: str = "",
        working_dir: str = "",
        wait_ms: int = 1500,
    ) -> Dict[str, Any]:
        """Launch a GUI or CLI program inside the isolated desktop."""

    @abstractmethod
    def exec(
        self,
        command: str,
        working_dir: str = "",
        timeout_ms: int = 15000,
        max_output_bytes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Execute a shell command inside the isolated desktop and return exitCode, stdout, stderr."""

    @abstractmethod
    def pause(self) -> Dict[str, Any]:
        """Pause agent actions (e.g. while human inspects or takes control)."""

    @abstractmethod
    def resume(self) -> Dict[str, Any]:
        """Resume agent actions."""

    def getStatus(self) -> Dict[str, Any]:
        """Return backend health and status metadata."""
        raise NotImplementedError("getStatus() is not implemented by this backend.")
