"""Blocking and asynchronous convenience methods over PenguinCore and Engine."""

import asyncio
import contextvars
from collections.abc import AsyncGenerator, Generator
from contextlib import aclosing
from types import TracebackType
from typing import Any, Self

from penguin.agent._embedding import BlockingRunner
from penguin.agent.base import BaseAgent
from penguin.agent.basic_agent import BasicPenguinAgent
from penguin.agent.container_executor import ContainerExecutor
from penguin.agent.launcher import AgentLauncher
from penguin.agent.manager import AgentManager, get_agent_profile, get_agent_roster
from penguin.agent.schema import AgentConfig
from penguin.core import PenguinCore
from penguin.core_runtime.client_runtime import close_owned_core

__all__ = [
    "AgentConfig",
    "AgentLauncher",
    "AgentManager",
    "BaseAgent",
    "BasicPenguinAgent",
    "ContainerExecutor",
    "PenguinAgent",
    "PenguinAgentAsync",
    "get_agent_profile",
    "get_agent_roster",
]


class PenguinAgent:
    """Blocking client for one thread. Use as a context manager or call close()."""

    def __init__(
        self,
        model: str | None = None,
        provider: str | None = None,
        workspace: str | None = None,
    ) -> None:
        self._runner = BlockingRunner()
        try:
            self._agent = self._runner.call(
                PenguinAgentAsync.create, model, provider, workspace
            )
        except BaseException:
            self._runner.close()
            raise
        self._core = self._agent._core
        self._streams: dict[AsyncGenerator[str, None], contextvars.Context] = {}

    def __enter__(self) -> Self:
        self._agent._require_open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Release this agent's workers, conversation stores, and event loop."""
        try:
            for stream, context in tuple(self._streams.items()):
                self._runner.in_context(context, stream.aclose)
        finally:
            self._streams.clear()
            self._runner.close(self._agent.close)

    def stream(self, message: str) -> Generator[str, None, None]:
        """Yield text in order. Close the generator when ending a stream early."""
        stream = self._agent.stream(message)
        context = contextvars.copy_context()
        self._streams[stream] = context
        try:
            while True:
                try:
                    chunk = self._runner.in_context(context, anext, stream)
                except StopAsyncIteration:
                    return
                yield chunk
        finally:
            if self._streams.pop(stream, None) is not None:
                self._runner.in_context(context, stream.aclose)

    def chat(
        self, message: str, *, streaming: bool = False, tools_enabled: bool = True
    ) -> str:
        """Return the complete assistant text from one turn."""
        return self._runner.call(
            self._agent.chat, message, streaming=streaming, tools_enabled=tools_enabled
        )

    def run_task(
        self, prompt: str, *, max_iterations: int | None = None
    ) -> dict[str, Any]:
        """Run a free-form prompt through the multistep engine."""
        return self._runner.call(
            self._agent.run_task, prompt, max_iterations=max_iterations
        )

    def checkpoint(
        self, name: str | None = None, description: str | None = None
    ) -> str:
        """Create a checkpoint for the active conversation."""
        return (
            self._runner.call(
                self._agent.checkpoint, name=name, description=description
            )
            or ""
        )

    def new_conversation(self) -> str:
        """Start a new conversation and return its ID."""
        return self._runner.call(self._agent.new_conversation)

    def list_conversations(
        self, *, limit: int = 20, offset: int = 0
    ) -> list[dict[str, Any]]:
        """List saved conversation summaries."""
        return self._runner.call(
            self._agent.list_conversations, limit=limit, offset=offset
        )

    def load_conversation(self, conversation_id: str) -> bool:
        """Activate an existing conversation. Missing sessions are never created."""
        return self._runner.call(self._agent.load_conversation, conversation_id)

    def delete_conversation(self, conversation_id: str) -> bool:
        """Delete one saved conversation."""
        return self._runner.call(self._agent.delete_conversation, conversation_id)

    def conversation_stats(self) -> dict[str, Any]:
        """Return conversation statistics."""
        return self._runner.call(self._agent.conversation_stats)

    def list_checkpoints(
        self, session_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """List available checkpoints for a session."""
        return self._runner.call(
            self._agent.list_checkpoints, session_id=session_id, limit=limit
        )

    def rollback(self, checkpoint_id: str) -> bool:
        """Restore an existing checkpoint."""
        return self._runner.call(self._agent.rollback, checkpoint_id)

    def branch(
        self,
        checkpoint_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> str | None:
        """Create a conversation from a checkpoint."""
        return self._runner.call(
            self._agent.branch, checkpoint_id, name=name, description=description
        )

    def list_models(self) -> list[dict[str, Any]]:
        """List configured models."""
        return self._runner.call(self._agent.list_models)

    def switch_model(self, model_id: str) -> bool:
        """Switch the active model."""
        return self._runner.call(self._agent.switch_model, model_id)

    def current_model(self) -> dict[str, Any] | None:
        """Return the active model and output limit without endpoint credentials."""
        return self._runner.call(self._agent.current_model)

    def list_tools(self) -> list[str]:
        """List schema names visible to the calling execution context."""
        return self._runner.call(self._agent.list_tools)

    def run_tool(
        self, tool_name: str, tool_input: dict[str, Any]
    ) -> str | dict[str, Any]:
        """Dispatch through the tool manager with the current permissions."""
        return self._runner.call(self._agent.run_tool, tool_name, tool_input)

    def list_context_files(self) -> list[dict[str, Any]]:
        """List available context files."""
        return self._runner.call(self._agent.list_context_files)

    def attach_context_file(self, file_path: str) -> bool:
        """Attach an existing context file."""
        return self._runner.call(self._agent.attach_context_file, file_path)

    def token_usage(self) -> dict[str, Any]:
        """Return token usage for the current conversation."""
        return self._runner.call(self._agent.token_usage)


class PenguinAgentAsync:
    """Use create() to own a core, or pass an existing core to borrow it."""

    def __init__(self, core: PenguinCore) -> None:
        self._core = core
        self._owned = False
        self._closed = False
        self._streams: set[AsyncGenerator[str, None]] = set()

    @classmethod
    async def create(
        cls,
        model: str | None = None,
        provider: str | None = None,
        workspace: str | None = None,
    ) -> Self:
        """Create an independent agent with CLI side effects disabled."""
        core = await PenguinCore.create(
            model=model,
            provider=provider,
            workspace_path=workspace,
            enable_cli=False,
        )
        agent = cls(core)
        agent._owned = True
        return agent

    def _require_open(self) -> PenguinCore:
        if self._closed:
            raise RuntimeError("PenguinAgentAsync is closed")
        return self._core

    async def __aenter__(self) -> Self:
        self._require_open()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close open streams and release resources only for an owned core."""
        if self._closed:
            return
        self._closed = True
        try:
            for stream in tuple(self._streams):
                await stream.aclose()
        finally:
            if self._owned:
                await close_owned_core(self._core)

    async def stream(self, message: str) -> AsyncGenerator[str, None]:
        """Yield text chunks and close the producer on cancellation or aclose()."""
        stream = self._require_open().engine.stream(prompt=message)
        self._streams.add(stream)
        try:
            async with aclosing(stream):
                async for chunk in stream:
                    yield chunk
        finally:
            self._streams.discard(stream)

    async def chat(
        self, message: str, *, streaming: bool = False, tools_enabled: bool = True
    ) -> str:
        """Return the complete assistant text from one turn."""
        response = await self._require_open().engine.run_single_turn(
            prompt=message,
            streaming=streaming,
            tools_enabled=tools_enabled,
        )
        return response.get("assistant_response") or ""

    async def run_task(
        self, prompt: str, *, max_iterations: int | None = None
    ) -> dict[str, Any]:
        """Run a free-form prompt through the multistep engine."""
        return await self._require_open().engine.run_task(
            prompt, max_iterations=max_iterations
        )

    async def checkpoint(
        self, name: str | None = None, description: str | None = None
    ) -> str | None:
        """Create a checkpoint for the active conversation."""
        return await self._require_open().create_checkpoint(
            name=name, description=description
        )

    async def new_conversation(self) -> str:
        """Start a new conversation and return its ID."""
        return await asyncio.to_thread(self._require_open().create_conversation)

    async def list_conversations(
        self, *, limit: int = 20, offset: int = 0
    ) -> list[dict[str, Any]]:
        """List saved conversation summaries."""
        return await asyncio.to_thread(
            self._require_open().list_conversations, limit=limit, offset=offset
        )

    async def load_conversation(self, conversation_id: str) -> bool:
        """Activate an existing conversation. Missing sessions are never created."""
        return await asyncio.to_thread(
            self._require_open().conversation_manager.load,
            conversation_id,
            require_existing_session=True,
        )

    async def delete_conversation(self, conversation_id: str) -> bool:
        """Delete one saved conversation."""
        return await asyncio.to_thread(
            self._require_open().delete_conversation, conversation_id
        )

    async def conversation_stats(self) -> dict[str, Any]:
        """Return conversation statistics."""
        return await asyncio.to_thread(self._require_open().get_conversation_stats)

    async def list_checkpoints(
        self, session_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """List available checkpoints for a session."""
        return await asyncio.to_thread(
            self._require_open().list_checkpoints, session_id=session_id, limit=limit
        )

    async def rollback(self, checkpoint_id: str) -> bool:
        """Restore an existing checkpoint."""
        return await self._require_open().rollback_to_checkpoint(checkpoint_id)

    async def branch(
        self,
        checkpoint_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> str | None:
        """Create a conversation from a checkpoint."""
        return await self._require_open().branch_from_checkpoint(
            checkpoint_id, name=name, description=description
        )

    async def list_models(self) -> list[dict[str, Any]]:
        """List configured models."""
        return await asyncio.to_thread(self._require_open().list_available_models)

    async def switch_model(self, model_id: str) -> bool:
        """Switch the active model."""
        return await self._require_open().load_model(model_id)

    async def current_model(self) -> dict[str, Any] | None:
        """Return the active model and output limit without endpoint credentials."""
        model = self._require_open().get_current_model()
        if not model:
            return None
        return {
            "model": model.get("model"),
            "provider": model.get("provider"),
            "client_preference": model.get("client_preference"),
            "max_output_tokens": model.get("max_output_tokens"),
            "max_tokens": model.get("max_output_tokens"),
        }

    async def list_tools(self) -> list[str]:
        """List schema names visible to the calling execution context."""
        schemas = await asyncio.to_thread(self._require_open().tool_manager.get_tools)
        return [
            tool["name"]
            for tool in schemas
            if isinstance(tool, dict)
            and isinstance(tool.get("name"), str)
            and tool["name"]
        ]

    async def run_tool(
        self, tool_name: str, tool_input: dict[str, Any]
    ) -> str | dict[str, Any]:
        """Dispatch through the tool manager with the current permissions."""
        return await self._require_open().tool_manager.execute_tool_async(
            tool_name, tool_input
        )

    async def list_context_files(self) -> list[dict[str, Any]]:
        """List available context files."""
        return await asyncio.to_thread(self._require_open().list_context_files)

    async def attach_context_file(self, file_path: str) -> bool:
        """Attach an existing context file."""
        return await asyncio.to_thread(
            self._require_open().conversation_manager.load_context_file, file_path
        )

    async def token_usage(self) -> dict[str, Any]:
        """Return token usage for the current conversation."""
        return self._require_open().get_token_usage()
