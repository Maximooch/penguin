import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

# ---------------------------------------------------------------------------
# Ensure embedded sub-package path ('penguin/penguin') is importable BEFORE
# any sub-modules are imported (e.g., penguin.core -> system_prompt -> prompt_workflow)
# ---------------------------------------------------------------------------
_subpkg_path = Path(__file__).resolve().parent / "penguin"
if _subpkg_path.exists() and str(_subpkg_path) not in sys.path:
    sys.path.insert(0, str(_subpkg_path))

# ---------------------------------------------------------------------------
# Re-export public convenience classes (imports below rely on path tweak above)
# ---------------------------------------------------------------------------

from penguin.agent import PenguinAgent, PenguinAgentAsync  # noqa: E402

# Handle Core import for both mono-package and nested package layouts
try:
    from penguin.core import PenguinCore  # type: ignore
except ImportError:  # fallback for repo layout with nested penguin/core.py
    from penguin.penguin.core import PenguinCore  # type: ignore

# Handle Engine import for both mono-package and nested package layouts
try:
    from penguin.engine import Engine  # type: ignore
except ImportError:  # fallback for repo layout with nested penguin/engine.py
    from penguin.penguin.engine import Engine  # type: ignore

from penguin.tools import ToolManager  # noqa: E402

# Re-export all classes from the inner penguin package
try:
    from penguin.penguin import (
        EngineSettings,
        ProjectManager,
        Project,
        Task,
        config,
        __author__,
        __email__,
        __license__,
    )

    _inner_exports = [
        "EngineSettings",
        "ProjectManager",
        "Project",
        "Task",
        "config",
        "__author__",
        "__email__",
        "__license__",
    ]
except ImportError:
    _inner_exports = []

# Re-export conditional classes from inner package
try:
    from penguin.penguin import (
        CheckpointManager,
        CheckpointConfig,
        CheckpointType,
        CheckpointMetadata,
        ModelConfig,
        ConversationManager,
        Session,
        Message,
        MessageCategory,
        PenguinClient,
        ChatOptions,
        TaskOptions,
        CheckpointInfo,
        ModelInfo,
        create_client,
    )

    _conditional_exports = [
        "CheckpointManager",
        "CheckpointConfig",
        "CheckpointType",
        "CheckpointMetadata",
        "ModelConfig",
        "ConversationManager",
        "Session",
        "Message",
        "MessageCategory",
        "PenguinClient",
        "ChatOptions",
        "TaskOptions",
        "CheckpointInfo",
        "ModelInfo",
        "create_client",
    ]
except ImportError:
    _conditional_exports = []

# Version helper - prefer explicit module, then installed dist metadata
try:
    # Prefer local version module when working from source
    from penguin._version import __version__  # type: ignore
except Exception:
    # Fallback to installed package version metadata
    try:
        __version__ = version("penguin-ai")
    except PackageNotFoundError:  # Local dev mode without installed dist
        __version__ = "0.6.2.2"

# The web app reads penguin.__version__ during import. Resolve it first,
# and keep CLI availability independent of the optional web exports.
try:
    from penguin.penguin import PenguinAPI, PenguinWeb, create_app

    _web_exports = ["create_app", "PenguinAPI", "PenguinWeb"]
except ImportError:
    _web_exports = []

try:
    from penguin.penguin import PenguinCLI, get_cli_app

    _cli_exports = ["PenguinCLI", "get_cli_app"]
except ImportError:
    _cli_exports = []

__all__ = [
    "Engine",
    "PenguinAgent",
    "PenguinAgentAsync",
    "PenguinCore",
    "ToolManager",
    "__version__",
]

# Add all successfully imported classes to __all__
__all__.extend(_inner_exports)
__all__.extend(_conditional_exports)
__all__.extend(_web_exports)
__all__.extend(_cli_exports)
