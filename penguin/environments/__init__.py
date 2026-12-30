"""Durable, reviewable execution environments for local Penguin runs."""

from penguin.environments.manager import EnvironmentManager, active_environment
from penguin.environments.models import (
    EnvironmentConflict,
    EnvironmentFailure,
    EnvironmentMissing,
    EnvironmentStatus,
    ExecutionEnvironment,
)
from penguin.environments.run import run_in_environment

__all__ = [
    "EnvironmentConflict",
    "EnvironmentFailure",
    "EnvironmentManager",
    "EnvironmentMissing",
    "EnvironmentStatus",
    "ExecutionEnvironment",
    "active_environment",
    "run_in_environment",
]
