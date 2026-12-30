"""Orchestration configuration and backend factory.

Provides configuration for orchestration backends and a factory function
to get the configured backend instance.
"""

import logging
from threading import RLock
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from .backend import OrchestrationBackend

logger = logging.getLogger(__name__)


@dataclass
class TemporalConfig:
    """Configuration for Temporal backend."""
    
    address: str = "localhost:7233"
    namespace: str = "penguin"
    task_queue: str = "penguin-ituv"
    auto_start: bool = True  # Auto-start local Temporal server in dev mode
    
    # Timeouts (seconds)
    workflow_execution_timeout: int = 3600  # 1 hour
    workflow_run_timeout: int = 1800  # 30 minutes
    activity_start_to_close_timeout: int = 600  # 10 minutes
    
    # Retry policy
    max_retries: int = 3
    initial_interval_sec: int = 1
    max_interval_sec: int = 60
    backoff_coefficient: float = 2.0


@dataclass
class OrchestrationConfig:
    """Configuration for orchestration system."""
    
    # Backend selection: "native" or "temporal"
    backend: str = "native"
    
    # Storage path for workflow state
    storage_path: Optional[Path] = None
    
    # Temporal-specific config
    temporal: TemporalConfig = field(default_factory=TemporalConfig)
    
    # ITUV phase timeouts (seconds)
    phase_timeouts: Dict[str, int] = field(default_factory=dict)
    
    # Default retry settings
    default_max_retries: int = 3
    default_retry_delay_sec: int = 5
    
    # Cleanup settings
    cleanup_completed_after_days: int = 30

    def __post_init__(self) -> None:
        """Share phase defaults across native workers and Temporal scheduling."""
        from penguin.project.phase_limits import (
            default_phase_limits,
            validate_phase_limits,
        )

        self.phase_timeouts = {
            **default_phase_limits(),
            **validate_phase_limits(self.phase_timeouts),
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "OrchestrationConfig":
        """Create config from dictionary (e.g., from config.yml)."""
        temporal_data = data.get("temporal", {})
        temporal_config = TemporalConfig(
            address=temporal_data.get("address", "localhost:7233"),
            namespace=temporal_data.get("namespace", "penguin"),
            task_queue=temporal_data.get("task_queue", "penguin-ituv"),
            auto_start=temporal_data.get("auto_start", True),
            workflow_execution_timeout=temporal_data.get("workflow_execution_timeout", 3600),
            workflow_run_timeout=temporal_data.get("workflow_run_timeout", 1800),
            activity_start_to_close_timeout=temporal_data.get("activity_start_to_close_timeout", 600),
            max_retries=temporal_data.get("max_retries", 3),
            initial_interval_sec=temporal_data.get("initial_interval_sec", 1),
            max_interval_sec=temporal_data.get("max_interval_sec", 60),
            backoff_coefficient=temporal_data.get("backoff_coefficient", 2.0),
        )
        
        storage_path = data.get("storage_path")
        if storage_path:
            storage_path = Path(storage_path)
        
        return cls(
            backend=data.get("backend", "native"),
            storage_path=storage_path,
            temporal=temporal_config,
            phase_timeouts=data.get("phase_timeouts", {}),
            default_max_retries=data.get("default_max_retries", 3),
            default_retry_delay_sec=data.get("default_retry_delay_sec", 5),
            cleanup_completed_after_days=data.get("cleanup_completed_after_days", 30),
        )
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return {
            "backend": self.backend,
            "storage_path": str(self.storage_path) if self.storage_path else None,
            "temporal": {
                "address": self.temporal.address,
                "namespace": self.temporal.namespace,
                "task_queue": self.temporal.task_queue,
                "auto_start": self.temporal.auto_start,
                "workflow_execution_timeout": self.temporal.workflow_execution_timeout,
                "workflow_run_timeout": self.temporal.workflow_run_timeout,
                "activity_start_to_close_timeout": self.temporal.activity_start_to_close_timeout,
                "max_retries": self.temporal.max_retries,
                "initial_interval_sec": self.temporal.initial_interval_sec,
                "max_interval_sec": self.temporal.max_interval_sec,
                "backoff_coefficient": self.temporal.backoff_coefficient,
            },
            "phase_timeouts": self.phase_timeouts,
            "default_max_retries": self.default_max_retries,
            "default_retry_delay_sec": self.default_retry_delay_sec,
            "cleanup_completed_after_days": self.cleanup_completed_after_days,
        }


# Global config instance (set by Penguin config system)
_config: Optional[OrchestrationConfig] = None
_backends: dict[Path, "OrchestrationBackend"] = {}
_backend_lock = RLock()


def set_config(config: OrchestrationConfig) -> None:
    """Set the global orchestration config."""
    global _config
    with _backend_lock:
        _config = config
        _backends.clear()
    logger.info(f"Orchestration config set: backend={config.backend}")


def get_config() -> OrchestrationConfig:
    """Get the current orchestration config."""
    global _config
    if _config is None:
        _config = OrchestrationConfig()
        logger.debug("Using default orchestration config")
    return _config


def get_backend(
    config: Optional[OrchestrationConfig] = None,
    workspace_path: Optional[Path] = None,
) -> "OrchestrationBackend":
    """Get or create the orchestration backend.
    
    Args:
        config: Optional config override.
        workspace_path: Optional workspace path for storage.
        
    Returns:
        Configured OrchestrationBackend instance.
    """
    with _backend_lock:
        if config is not None:
            set_config(config)
        cfg = get_config()
        root = Path(workspace_path) if workspace_path else Path.cwd()
        storage_path = Path(cfg.storage_path or root / "workflow_state.db").resolve()
        if storage_path not in _backends:
            _backends[storage_path] = _create_backend(cfg, storage_path)
        return _backends[storage_path]


def _create_backend(
    cfg: OrchestrationConfig, storage_path: Path
) -> "OrchestrationBackend":
    if cfg.backend == "temporal":
        try:
            from .temporal import TemporalBackend

            return TemporalBackend(cfg, storage_path)
        except ImportError:
            logger.warning("Temporal unavailable. Using the native workflow backend.")
    from .native import NativeBackend

    return NativeBackend(cfg, storage_path)


def reset_backend() -> None:
    """Reset the backend cache for tests."""
    with _backend_lock:
        _backends.clear()
