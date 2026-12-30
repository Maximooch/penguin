"""Prompt and output-style compatibility facade methods for ``PenguinCore``."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from penguin.prompt.controls import (
    PromptOptions,
    PromptSettings,
    PromptUpdate,
    prompt_options,
)
from penguin.prompt.session import current_prompt_key, prompt_sessions
from penguin.system_prompt import (
    get_system_prompt,
    normalize_prompt_mode,
    normalize_work_mode,
)

from . import prompt_settings as core_prompt_settings

if TYPE_CHECKING:
    from penguin.prompt.schema import PromptComposition, RenderedPrompt
    from penguin.prompt.session import PromptSessions

__all__ = ["PromptCoreFacade"]

logger = logging.getLogger("penguin.core")


def _preference(name: str) -> property:
    """Expose immutable settings while supporting uninitialized legacy owners."""

    def read(owner: Any) -> Any:
        sessions = prompt_sessions(owner)
        if sessions is None:
            if name not in owner.__dict__:
                raise AttributeError(name)
            return owner.__dict__[name]
        # New agent clients and switched models must start from deployment defaults.
        if name == "system_prompt":
            return sessions.default.rendered.text
        snapshot = sessions.read(current_prompt_key(owner))
        if name == "prompt_mode":
            return snapshot.mode
        return getattr(snapshot.composition, name)

    def write(owner: Any, value: Any) -> None:
        if prompt_sessions(owner) is not None:
            raise AttributeError(
                f"{name} is read-only. Use the prompt setting methods."
            )
        owner.__dict__[name] = value

    return property(read, write)


class PromptCoreFacade:
    """Compatibility methods for prompt mode and output style settings."""

    prompt_mode = _preference("prompt_mode")
    work_mode = _preference("work_mode")
    output_style = _preference("output_style")
    personality_profile = _preference("personality_profile")
    personality_overlay = _preference("personality_overlay")
    quality_overlays = _preference("quality_overlays")
    git_attribution_prompt = _preference("git_attribution_prompt")
    system_prompt = _preference("system_prompt")

    def _install_prompt_sessions(self, sessions: PromptSessions) -> None:
        """Bind a registry once while initializing this core."""

        sessions.bind(self)
        self._prompt_sessions = sessions

    @property
    def prompt_composition(self) -> PromptComposition:
        """Read the active session's immutable prompt preferences."""
        return self._prompt_sessions.read(current_prompt_key(self)).composition

    def get_rendered_prompt(self) -> RenderedPrompt:
        """Return the current session prompt and section fingerprints."""
        return self._prompt_sessions.read(current_prompt_key(self)).rendered

    @staticmethod
    def get_prompt_options() -> PromptOptions:
        """List the public dimensions supported by this runtime."""
        return prompt_options()

    async def get_prompt_settings(
        self, session_id: str, *, agent_id: str = "default"
    ) -> PromptSettings:
        """Inspect a stored session without activating it."""
        from penguin.prompt.service import get_prompt_settings

        return await get_prompt_settings(self, session_id, agent_id=agent_id)

    async def update_prompt_settings(
        self, session_id: str, update: PromptUpdate, *, agent_id: str = "default"
    ) -> PromptSettings:
        """Apply an explicit selection to the next turn of the named session."""
        from penguin.prompt.service import update_prompt_settings

        return await update_prompt_settings(self, session_id, update, agent_id=agent_id)

    def set_prompt_mode(self, mode: str) -> str:
        """Rebuild and set the system prompt using the prompt builder mode."""
        return core_prompt_settings.set_prompt_mode(
            self,
            mode,
            get_system_prompt=get_system_prompt,
            normalize_prompt_mode=normalize_prompt_mode,
            logger=logger,
        )

    def get_prompt_mode(self) -> str:
        """Return current prompt mode name."""
        return core_prompt_settings.get_prompt_mode(self)

    def set_work_mode(self, mode: str) -> str:
        """Set task intent without changing personality or response style."""

        return core_prompt_settings.set_work_mode(
            self,
            mode,
            get_system_prompt=get_system_prompt,
            normalize_work_mode=normalize_work_mode,
            logger=logger,
        )

    def get_work_mode(self) -> str:
        """Return the current task-intent mode."""

        return core_prompt_settings.get_work_mode(self)

    def set_output_style(self, style: str) -> str:
        """Set output formatting style and rebuild system prompt."""
        from penguin.prompt.builder import set_output_formatting

        return core_prompt_settings.set_output_style(
            self,
            style,
            get_system_prompt=get_system_prompt,
            set_output_formatting=set_output_formatting,
            logger=logger,
        )

    def get_output_style(self) -> str:
        """Return current output formatting style."""
        return core_prompt_settings.get_output_style(self)

    def set_system_prompt(self, prompt: str) -> None:
        """Set a custom prompt for the selected conversation and agent."""
        core_prompt_settings.set_core_system_prompt(self, prompt)
