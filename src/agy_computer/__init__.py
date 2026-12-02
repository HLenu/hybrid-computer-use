__version__ = "0.5.0"

from .backend import ComputerBackend
from .child_session_backend import ChildSessionBackend
from .hidden_desktop_backend import HiddenDesktopBackend
from .manager import ComputerManager, SessionLimitError
from .router import RoutingDecision, is_child_session_environment_ready, select_backend
from .sandbox_backend import IsolatedSandboxBackend, SandboxRuntimeIncompatibilityError

__all__ = [
    "__version__",
    "ComputerBackend",
    "ChildSessionBackend",
    "HiddenDesktopBackend",
    "IsolatedSandboxBackend",
    "SandboxRuntimeIncompatibilityError",
    "ComputerManager",
    "SessionLimitError",
    "RoutingDecision",
    "select_backend",
    "is_child_session_environment_ready",
]
