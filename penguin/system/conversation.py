import glob
import html
import json
import logging
import os
import uuid
import yaml  # type: ignore
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union


from penguin.system.tool_environment import build_tool_environment
from penguin.config import CONVERSATION_CONFIG
from penguin.system.session_paths import validate_session_id
from penguin.system.state import Message, MessageCategory, Session
from penguin.system.bootstrap import WorkspaceBootstrap
from penguin.system.context_epoch import ContextEpoch
from penguin.utils.diagnostics import diagnostics

try:
    from penguin.system.message_bus import MessageBus, ProtocolMessage
except Exception:  # pragma: no cover - optional import to avoid cycles in minimal envs
    MessageBus = None  # type: ignore
    ProtocolMessage = None  # type: ignore

# Optional - can be replaced with approximation method for multiple providers
try:
    import tiktoken  # type: ignore

    TOKENIZER_AVAILABLE = True
except ImportError:
    TOKENIZER_AVAILABLE = False

logger = logging.getLogger(__name__)


def is_human_visible_message(message: Message) -> bool:
    """Return whether a persisted message may be shown outside model context."""

    category = getattr(message, "category", None)
    category_name = getattr(category, "name", category)
    if category is MessageCategory.INTERNAL or (
        isinstance(category_name, str) and category_name.lower() == "internal"
    ):
        return False

    metadata = getattr(message, "metadata", None)
    visibility = metadata.get("visibility") if isinstance(metadata, dict) else None
    return not (
        isinstance(visibility, str) and visibility.strip().lower() == "internal"
    )


class ConversationSystem:
    """
    Manages conversation state and message preparation.

    Handles message categorization, history management, and API formatting.
    Uses external systems for token budgeting and context management.
    """

    def __init__(
        self,
        context_window_manager=None,
        session_manager=None,
        system_prompt: str = "",
        checkpoint_manager=None,
        bootstrap: WorkspaceBootstrap | None = None,
        agent_id: str = "default",
    ):
        """
        Initialize the conversation system.

        Args:
            context_window_manager: Manager for token budgeting and context trimming
            session_manager: Manager for session persistence and boundaries
            system_prompt: Initial system prompt
            checkpoint_manager: Manager for conversation checkpointing (optional)
        """
        self.context_window = context_window_manager
        self.session_manager = session_manager
        self.checkpoint_manager = checkpoint_manager
        self.bootstrap = bootstrap
        self.bootstrap_agent_id = agent_id
        self.system_prompt = system_prompt
        self.system_prompt_sent = False

        # Create or load initial session
        if session_manager and session_manager.current_session:
            self.session = session_manager.current_session
        else:
            # BUGFIX: Use session_manager.create_session() to ensure the session
            # is added to the sessions cache. Previously, Session() was created
            # directly which bypassed the cache, causing mark_session_modified()
            # to silently fail and preventing auto-save from working.
            if session_manager:
                self.session = session_manager.create_session()
            else:
                # Fallback if no session_manager (testing/isolated usage)
                self.session = Session()

        # Track if save is needed
        self._modified = False

    def set_system_prompt(self, prompt: str) -> None:
        """Set system prompt and mark for sending on next interaction."""
        self.system_prompt = prompt
        self.system_prompt_sent = False

    def add_message(
        self,
        role: str,
        content: Any,
        category: MessageCategory = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        agent_id: Optional[str] = None,
        recipient_id: Optional[str] = None,
        message_type: str = "message",
    ) -> Message:
        """
        Add a message to the current session.

        Args:
            role: Message role (system, user, assistant)
            content: Message content (string, list, or dict)
            category: Message category for token budgeting
            metadata: Optional metadata for the message

        Returns:
            The created Message object
        """
        # Set default category based on role if not specified
        if category is None:
            if role == "system":
                if content == self.system_prompt:
                    category = MessageCategory.SYSTEM
                elif any(
                    marker in str(content).lower()
                    for marker in [
                        "action executed:",
                        "code saved to:",
                        "result:",
                        "status:",
                    ]
                ):
                    category = MessageCategory.SYSTEM_OUTPUT
                else:
                    category = MessageCategory.CONTEXT
            else:
                category = MessageCategory.DIALOG

        # Resolve agent_id default from session metadata if not provided
        if agent_id is None:
            try:
                agent_id = self.session.metadata.get("agent_id")
            except Exception:
                agent_id = None

        # Create the message
        message = Message(
            role=role,
            content=content,
            category=category,
            id=f"msg_{uuid.uuid4().hex[:8]}",
            timestamp=datetime.now().isoformat(),
            metadata=metadata or {},
            tokens=0,
            agent_id=agent_id,
            recipient_id=recipient_id,
            message_type=message_type,
        )

        # Add to current session
        self.session.messages.append(message)
        self._modified = True

        # Sync modified state to SessionManager's cache for auto-save reliability
        if self.session_manager and self.session:
            try:
                if hasattr(self.session_manager, "track_modified_session"):
                    self.session_manager.track_modified_session(self.session)
                else:
                    self.session_manager.mark_session_modified(self.session.id)
            except (KeyError, ValueError, OSError):
                logger.warning(
                    "Failed to mark session modified during message append: session=%s",
                    getattr(self.session, "id", "unknown"),
                    exc_info=True,
                )

        # Phase 3: publish protocol message to MessageBus (best-effort).
        # Internal runtime prompts remain model-visible but are never fanned out
        # to human/UI observers.
        try:
            is_internal_message = (
                message.category is MessageCategory.INTERNAL
                or message.metadata.get("visibility") == "internal"
            )
            if MessageBus and ProtocolMessage and not is_internal_message:
                bus = MessageBus.get_instance()
                pm = ProtocolMessage(
                    sender=message.agent_id,
                    recipient=None,
                    content=message.content,
                    message_type=message.message_type,
                    metadata={
                        **(message.metadata or {}),
                        "category": message.category.name,
                        "role": message.role,
                    },
                    session_id=self.session.id,
                    message_id=message.id,
                )
                # Fire-and-forget, don't block
                import asyncio as _asyncio

                try:
                    loop = _asyncio.get_event_loop()
                    if loop.is_running():
                        _asyncio.create_task(bus.send(pm))
                except RuntimeError:
                    # No running loop; skip bus delivery in sync contexts
                    pass
        except Exception:
            pass

        # Auto-checkpoint: the snapshot is taken now; the file is written
        # off the event loop when one is running.
        if self.checkpoint_manager and self.checkpoint_manager.should_checkpoint(
            message
        ):
            self.checkpoint_manager.checkpoint_in_background(self.session, message)

        # Process session through context window manager if available
        if self.context_window:
            self.context_window.analyze_session(self.session)

        # Check session boundaries and handle transitions automatically
        if self.session_manager and self.session_manager.check_session_boundary(
            self.session
        ):
            logger.info(
                f"Session {self.session.id} reached boundary, creating continuation"
            )

            # Save current session before transitioning
            self.save()

            # Continue under the same id, carrying recent history. If the
            # older history cannot be archived, keep the session as it is.
            try:
                new_session = self.session_manager.create_continuation_session(
                    self.session
                )
            except OSError:
                logger.error(
                    "Could not continue session %s; keeping it as is",
                    self.session.id,
                    exc_info=True,
                )
            else:
                self.session = new_session
                self._modified = True
                logger.info(f"Continued session {new_session.id} with recent history")

        return message

    def prepare_conversation(
        self,
        user_input: str,
        image_paths: Optional[List[str]] = None,
        *,
        category: Optional[MessageCategory] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Prepare conversation with user input and optional images.

        Adds system prompt if needed, then adds the user message.

        Args:
            user_input: User message text
            image_paths: Optional list of paths to image files
            category: Optional category for the inserted user message.
            metadata: Optional metadata for the inserted user message.
        """
        # Send system prompt if not sent yet
        if not self.system_prompt_sent and self.system_prompt:
            self.add_message(
                "system",
                self.system_prompt,
                MessageCategory.SYSTEM,
                {"type": "system_prompt"},
                message_type="status",
            )
            self.system_prompt_sent = True

        # Handle image content if provided
        if image_paths:
            # Create multimodal content with text and images
            content: List[Dict[str, Any]] = [{"type": "text", "text": user_input}]
            for path in image_paths:
                content.append({"type": "image_url", "image_path": path})
            self.add_message("user", content, category=category, metadata=metadata)
        else:
            # Simple text content
            self.add_message(
                "user",
                user_input,
                category=category,
                metadata=metadata,
            )

    def add_assistant_message(self, content: str) -> Message:
        """Add a message from the assistant."""
        return self.add_message("assistant", content)

    def add_action_result(
        self,
        action_type: str,
        result: str,
        status: str = "completed",
        *,
        tool_call_id: Optional[str] = None,
        tool_arguments: Optional[str] = None,
    ) -> Message:
        """
        Add an action result message using the 'tool' role for better
        compatibility with modern LLMs.

        This method finds the last assistant message (which should contain the
        tool call), assigns it a unique tool_call_id if it doesn't have one,
        and then adds a new message with the 'tool' role containing the result,
        linked by the same ID.

        Args:
            action_type: Type of action executed (used in metadata).
            result: Result of the action (becomes the message content).
            status: Status of execution (completed, error, etc.).

        Returns:
            The created Message object for the tool result.
        """
        # Find the last assistant message to attach the tool call ID to
        last_assistant_message = None
        for msg in reversed(self.session.messages):
            if msg.role == "assistant":
                last_assistant_message = msg
                break

        # Generate a unique ID for this tool interaction
        resolved_tool_call_id = tool_call_id or f"call_{uuid.uuid4().hex[:8]}"

        if last_assistant_message:
            # Ensure the assistant message's metadata is a dict
            if not isinstance(last_assistant_message.metadata, dict):
                last_assistant_message.metadata = {}

            # Add tool_calls information to the assistant's message
            if "tool_calls" not in last_assistant_message.metadata:
                last_assistant_message.metadata["tool_calls"] = []

            # This part is a simplification. A real implementation would parse
            # the tool call from the assistant's content. Here, we just log it.
            last_assistant_message.metadata["tool_calls"].append(
                {
                    "id": resolved_tool_call_id,
                    "type": "function",
                    "function": {
                        "name": action_type,
                        "arguments": tool_arguments or "{}",
                    },
                }
            )

        try:
            from penguin.tools.runtime import (
                ToolCall,
                tool_call_record_from_tool_call,
                tool_result_from_action_result,
                tool_result_record_from_tool_result,
            )

            self.session.add_tool_call_record(
                tool_call_record_from_tool_call(
                    ToolCall(
                        id=resolved_tool_call_id,
                        name=action_type,
                        arguments=tool_arguments or "{}",
                        source="internal",
                    )
                )
            )

            tool_result = tool_result_from_action_result(
                {
                    "action": action_type,
                    "result": result,
                    "status": status,
                },
                call_id=resolved_tool_call_id,
                structured_output={"tool_arguments": tool_arguments or "{}"},
            )
            self.session.add_tool_result_record(
                tool_result_record_from_tool_result(
                    tool_result,
                    arguments=tool_arguments or "{}",
                )
            )
        except Exception as exc:
            logger.warning("Failed to persist tool runtime records: %s", exc)

        # Add the tool result message
        return self.add_message(
            role="tool",
            content=str(result),  # Content is just the result string
            category=MessageCategory.SYSTEM_OUTPUT,
            metadata={
                "tool_call_id": resolved_tool_call_id,
                "action_type": action_type,
                "tool_arguments": tool_arguments,
                "status": status,
            },
            message_type="action",
        )

    def add_context(self, content: str, source: Optional[str] = None) -> Message:
        """
        Add context information to the conversation.

        Args:
            content: Context content (documentation, files, etc.)
            source: Optional source identifier

        Returns:
            The created Message object
        """
        return self.add_message(
            "system",
            content,
            MessageCategory.CONTEXT,
            {"source": source} if source else {},
        )

    def add_iteration_marker(self, iteration: int, max_iterations: int) -> Message:
        """
        Add an iteration marker for multi-step processing.

        Args:
            iteration: Current iteration number
            max_iterations: Maximum number of iterations

        Returns:
            The created Message object
        """
        content = f"--- Beginning iteration {iteration}/{max_iterations} ---"
        return self.add_message(
            "system",
            content,
            MessageCategory.SYSTEM_OUTPUT,
            {"type": "iteration_marker", "iteration": iteration},
            message_type="status",
        )

    def get_history(self) -> List[Dict[str, Any]]:
        """
        Get formatted conversation history for API consumption.

        Returns:
            List of messages in API-compatible format
        """
        return self.get_human_history()

    def get_human_history(self) -> List[Dict[str, Any]]:
        """Return API-compatible history without private runtime messages."""

        return [
            {"role": msg.role, "content": msg.content}
            for msg in self.session.messages
            if is_human_visible_message(msg)
        ]

    def get_formatted_messages(
        self, *, epoch: Optional[ContextEpoch] = None
    ) -> List[Dict[str, Any]]:
        """Derive a budgeted model request without changing persisted history."""
        source = self.session
        if self.bootstrap is not None:
            source = self.bootstrap.prepare(source, self.bootstrap_agent_id)
        request_session = (epoch or ContextEpoch()).select(source, self.context_window)
        return self._format_session_messages(request_session)

    def _format_session_messages(self, session: Session) -> List[Dict[str, Any]]:
        """
        Get formatted messages optimized for API consumption.

        Organizes messages by category priority and formats for the AI model.
        Returns:
            List of formatted message dictionaries
        """
        # Group by category
        categorized = {category: [] for category in MessageCategory}

        # Populate categories
        for msg in session.messages:
            categorized[msg.category].append(msg)

        # Create ordered list with proper priority
        messages = []

        # System messages first (highest priority)
        messages.extend(
            [
                {"role": msg.role, "content": msg.content}
                for msg in categorized[MessageCategory.SYSTEM]
            ]
        )

        # Context information next
        messages.extend(
            [
                {
                    "role": msg.role,
                    "content": self._format_context_content_for_model(msg),
                }
                for msg in categorized[MessageCategory.CONTEXT]
            ]
        )

        # Merge dialogue and system output by timestamp
        dialog_and_output = [
            msg for msg in session.messages
            if msg.category not in {MessageCategory.SYSTEM, MessageCategory.CONTEXT}
        ]

        def _tool_records_by_call_id(name: str) -> Dict[str, Dict[str, Any]]:
            records = getattr(session, name, [])
            if not isinstance(records, list):
                return {}
            return {
                str(record.get("call_id") or "").strip(): record
                for record in records
                if isinstance(record, dict)
                and str(record.get("call_id") or "").strip()
            }

        def _render_tool_arguments(arguments: Any) -> str:
            if isinstance(arguments, str):
                return arguments if arguments.strip() else "{}"
            if arguments is None:
                return "{}"
            try:
                return json.dumps(arguments, sort_keys=True)
            except Exception:
                return str(arguments)

        tool_call_records = _tool_records_by_call_id("tool_call_records")
        tool_result_records = _tool_records_by_call_id("tool_result_records")

        # Add merged messages
        for msg in dialog_and_output:
            # --- START MODIFICATION: Handle 'tool' role ---
            if msg.role == "tool":
                tool_call_id = str(msg.metadata.get("tool_call_id", "")).strip()
                call_record = tool_call_records.get(tool_call_id, {})
                result_record = tool_result_records.get(tool_call_id, {})
                action_type = (
                    msg.metadata.get("action_type")
                    or msg.metadata.get("name")
                    or call_record.get("name")
                )
                tool_arguments = msg.metadata.get("tool_arguments")
                if tool_arguments is None:
                    tool_arguments = call_record.get("arguments")
                # For 'tool' role, the API expects 'tool_call_id' and 'content'
                api_msg = {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": msg.content,
                }
                # Optionally add 'name' if the action_type is available
                if action_type:
                    api_msg["name"] = action_type
                if tool_arguments is not None:
                    api_msg["tool_arguments"] = _render_tool_arguments(tool_arguments)
                status = msg.metadata.get("status") or result_record.get("status")
                if status:
                    api_msg["status"] = status
                messages.append(api_msg)
            else:
                # Standard message format
                api_msg = {"role": msg.role, "content": msg.content}
                if msg.role == "assistant" and isinstance(msg.metadata, dict):
                    tool_calls = msg.metadata.get("tool_calls")
                    if isinstance(tool_calls, list) and tool_calls:
                        api_msg["tool_calls"] = tool_calls
                messages.append(api_msg)
            # --- END MODIFICATION ---

        # If no messages, add a default user message to prevent API errors
        if not messages:
            messages.append(
                {"role": "user", "content": "Placeholder message to prevent API errors"}
            )

        # --- Add logging here ---
        # try:
        #     # Use json.dumps for potentially complex content structures
        #     messages_json = json.dumps(messages, indent=2)
        #     logger.debug(f"Formatted messages being sent to LLM:\n{messages_json}")
        # except Exception as e:
        #     logger.error(f"Error logging formatted messages: {e}") # Log formatting errors too
        # --- End logging ---

        return messages

    def _format_context_content_for_model(self, message: Message) -> Any:
        """Format context messages with source metadata visible to the model."""
        if not isinstance(message.content, str):
            return message.content

        metadata = message.metadata if isinstance(message.metadata, dict) else {}
        source = metadata.get("source")
        if not isinstance(source, str) or not source.strip():
            return message.content

        escaped_source = html.escape(source.strip(), quote=True)
        return (
            f'<context source="{escaped_source}">\n'
            f"{message.content}\n"
            "</context>"
        )

    def save(self) -> bool:
        """
        Save the current session through session manager.

        Returns:
            True if successful, False otherwise
        """
        if not self._modified:
            return True

        if self.session_manager:
            success = self.session_manager.save_session(self.session)
            if success:
                self._modified = False
            return success
        return False

    def load(self, session_id: str, *, require_existing_session: bool = False) -> bool:
        """
        Load a session by ID via session manager, or create a new one if it doesn't exist.

        Args:
            session_id: ID of the session to load
            require_existing_session: Refuse to create a missing conversation.

        Returns:
            True if successful (loaded or created), False on error
        """
        if not self.session_manager:
            logger.error("Cannot load: No session manager available")
            return False

        validate_session_id(session_id)
        loaded_session = self.session_manager.load_session(session_id)
        if loaded_session:
            if loaded_session.id != session_id:
                logger.warning("Session %s could not be recovered in place", session_id)
                return False
            self.session = loaded_session
            self._modified = False
            # Update sent status
            self.system_prompt_sent = any(
                msg.category == MessageCategory.SYSTEM for msg in self.session.messages
            )
            logger.debug(f"Loaded existing session: {session_id}")
            return True
        elif require_existing_session:
            return False
        else:
            # Session doesn't exist - create a new one with this ID
            logger.info(f"Session {session_id} not found, creating new session")
            self.session = Session(id=session_id)
            if hasattr(self.session_manager, "track_modified_session"):
                self.session_manager.track_modified_session(self.session)
            self._modified = True  # Mark as modified so it gets saved
            self.system_prompt_sent = False
            return True

    def load_context_file(self, file_path: str) -> bool:
        """Load a context file into the conversation.

        Args:
            file_path: Path to the file to load

        Returns:
            True if successful, False otherwise
        """
        try:
            from penguin.config import WORKSPACE_PATH, config as global_config

            # Try multiple locations
            search_locations = [
                Path(WORKSPACE_PATH) / "context" / file_path,
                Path(file_path),  # Current directory
            ]

            # Try project root if enabled
            context_config = global_config.get("context", {})
            if context_config.get("load_from_project", True):
                try:
                    import subprocess

                    result = subprocess.run(
                        ["git", "rev-parse", "--show-toplevel"],
                        env=build_tool_environment(),
                        capture_output=True,
                        text=True,
                        cwd=".",
                    )
                    if result.returncode == 0:
                        project_root = Path(result.stdout.strip())
                        search_locations.append(project_root / file_path)
                except Exception:
                    pass

            # Try each location
            for full_path in search_locations:
                if full_path.exists() and full_path.is_file():
                    with open(full_path, "r", encoding="utf-8") as f:
                        content = f.read()

                    self.add_context(content, source=file_path)
                    logger.info(f"Loaded context file: {file_path} (from {full_path})")
                    return True

            logger.warning(f"Context file not found in any location: {file_path}")
            return False
        except Exception as e:
            logger.error(f"Error loading context file {file_path}: {str(e)}")
            return False

            with open(full_path, "r", encoding="utf-8") as f:
                content = f.read()

            self.add_context(content, source=file_path)
            logger.info(f"Loaded context file: {file_path}")
            return True
        except Exception as e:
            logger.error(f"Error loading context file {file_path}: {str(e)}")
            return False

    def list_context_files(self) -> List[Dict[str, Any]]:
        """List available context files in workspace and project.

        Returns:
            List of file information dictionaries
        """
        from penguin.config import WORKSPACE_PATH, config as global_config

        context_config = global_config.get("context", {})
        load_from_project = context_config.get("load_from_project", True)

        files = []

        # 1. List files from context/ folder
        context_dir = Path(WORKSPACE_PATH) / "context"
        if context_dir.exists():
            for entry in context_dir.iterdir():
                if entry.is_file() and not entry.name.startswith("."):
                    files.append(
                        {
                            "path": f"context/{entry.name}",
                            "name": entry.name,
                            "location": "workspace_context",
                            "size": entry.stat().st_size,
                            "modified": datetime.fromtimestamp(
                                entry.stat().st_mtime
                            ).isoformat(),
                        }
                    )

        # 2. List files from project root (if enabled)
        if load_from_project:
            try:
                import subprocess

                result = subprocess.run(
                    ["git", "rev-parse", "--show-toplevel"],
                    env=build_tool_environment(),
                    capture_output=True,
                    text=True,
                    cwd=".",
                )
                if result.returncode == 0:
                    project_root = Path(result.stdout.strip())
                    doc_files = [
                        "README.md",
                        "ARCHITECTURE.md",
                        "architecture.md",
                        "AGENTS.md",
                        "PENGUIN.md",
                        "CONTRIBUTING.md",
                    ]
                    for doc_file in doc_files:
                        doc_path = project_root / doc_file
                        if doc_path.exists() and doc_path.is_file():
                            if not any(f["name"] == doc_file for f in files):
                                files.append(
                                    {
                                        "path": doc_file,
                                        "name": doc_file,
                                        "location": "project_root",
                                        "size": doc_path.stat().st_size,
                                        "modified": datetime.fromtimestamp(
                                            doc_path.stat().st_mtime
                                        ).isoformat(),
                                    }
                                )
            except Exception as e:
                logger.debug(f"Could not list project files: {e}")

        files.sort(key=lambda x: x["name"])
        return files

    def reset(self) -> None:
        """Reset the conversation state with a new empty session."""
        self.session = Session()
        self.system_prompt_sent = False
        self._modified = True

        if self.session_manager:
            self.session_manager.current_session = self.session
