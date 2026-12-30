from __future__ import annotations

from collections import deque
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from penguin.engine import Engine, EngineSettings
from penguin.llm.contracts import (
    ErrorCategory,
    FinishReason,
    LLMCallResult,
    LLMError,
    LLMProviderError,
)
from penguin.system.conversation import ConversationSystem
from penguin.system.state import Message, MessageCategory, Session


class _Conversation:
    def __init__(self) -> None:
        self.session = Session()

    def prepare_conversation(
        self,
        user_input: str,
        image_paths: list[str] | None = None,
        *,
        category: MessageCategory | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        del image_paths
        self.add_message(
            "user",
            user_input,
            category=category or MessageCategory.DIALOG,
            metadata=metadata,
        )

    def add_message(
        self,
        role: str,
        content: Any,
        category: MessageCategory = MessageCategory.DIALOG,
        metadata: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> Message:
        message = Message(
            role=role,
            content=content,
            category=category,
            metadata=metadata or {},
        )
        self.session.messages.append(message)
        return message

    def add_assistant_message(self, content: str) -> Message:
        return self.add_message("assistant", content)

    def get_formatted_messages(self) -> list[dict[str, Any]]:
        return [
            {"role": message.role, "content": message.content}
            for message in self.session.messages
        ]


class _ConversationManager:
    def __init__(self) -> None:
        self.conversation = _Conversation()

    def get_current_session(self) -> Session:
        return self.conversation.session

    def save(self) -> bool:
        return True


class _ScriptedTaskEngine(Engine):
    def __init__(
        self,
        turns: list[dict[str, Any]],
        *,
        settings: EngineSettings | None = None,
    ) -> None:
        self.test_conversation_manager = _ConversationManager()
        self.turns = deque(turns)
        self.provider_calls = 0
        self.streaming_flags: list[bool | None] = []
        super().__init__(
            settings=settings or EngineSettings(streaming_default=False),
            conversation_manager=self.test_conversation_manager,
            api_client=object(),
            tool_manager=object(),
            action_executor=object(),
        )

    def _resolve_components(self, agent_id: str | None = None) -> tuple[Any, ...]:
        del agent_id
        return self.test_conversation_manager, object(), object(), object()

    async def _llm_step(self, **kwargs: Any) -> dict[str, Any]:
        self.provider_calls += 1
        self.streaming_flags.append(kwargs.get("streaming"))
        return self.turns.popleft()


class _PersistingLengthEngine(_ScriptedTaskEngine):
    """Script provider turns while retaining Engine's persistence contract."""

    def __init__(self, turns: list[dict[str, Any]]) -> None:
        super().__init__(turns)
        self.request_messages: list[list[dict[str, Any]]] = []

    async def _llm_step(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.provider_calls += 1
        messages = self.test_conversation_manager.conversation.get_formatted_messages()
        self.request_messages.append([dict(message) for message in messages])
        response_data = self.turns.popleft()
        response = response_data.get("assistant_response", "")
        self.test_conversation_manager.conversation.add_assistant_message(response)
        return response_data


def _finish_turn(
    *,
    status: str,
    summary: str,
    action_status: str = "completed",
) -> dict[str, Any]:
    return {
        "assistant_response": "",
        "action_results": [
            {
                "action": "finish_task",
                "status": action_status,
                "result": "Task marked for review.",
                "tool_arguments": (f'{{"status": "{status}", "summary": "{summary}"}}'),
            }
        ],
        "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
    }


@pytest.mark.asyncio
async def test_run_task_without_limits_crosses_legacy_iteration_and_token_thresholds() -> (
    None
):
    progress_turns = [
        {
            "assistant_response": f"Continuing {iteration}",
            "action_results": [
                {
                    "action": "read_file",
                    "status": "completed",
                    "result": f"result {iteration}",
                }
            ],
            "usage": {"total_tokens": 300_001 if iteration == 1 else 1},
        }
        for iteration in range(1, 102)
    ]
    engine = _ScriptedTaskEngine(
        [
            *progress_turns,
            _finish_turn(status="done", summary="Finished without a local cap"),
        ],
        settings=EngineSettings(
            streaming_default=False,
        ),
    )

    result = await engine.run_task(
        task_prompt="Keep going until complete",
        enable_events=False,
    )

    assert result["finish_status"] == "done"
    assert result["iterations"] == 102
    assert result["usage"]["total_tokens"] > 300_000
    assert engine.provider_calls == 102


@pytest.mark.asyncio
async def test_unbounded_task_continues_once_from_persisted_length_partial() -> None:
    final_turn = _finish_turn(status="done", summary="Finished the continuation")
    final_turn["assistant_response"] = "then the rest."
    final_turn["finish_reason"] = FinishReason.STOP
    engine = _PersistingLengthEngine(
        [
            {
                "assistant_response": "The answer starts here, ",
                "action_results": [],
                "usage": {"input_tokens": 5, "output_tokens": 8, "total_tokens": 13},
                "finish_reason": FinishReason.LENGTH,
            },
            final_turn,
        ]
    )

    result = await engine.run_task(
        task_prompt="Give the complete answer",
        enable_events=False,
    )

    assert result["status"] == "pending_review"
    assert result["finish_status"] == "done"
    assert result["iterations"] == 2
    assert engine.provider_calls == 2
    assert engine.request_messages[0] == [
        {"role": "user", "content": "Give the complete answer"}
    ]
    assert engine.request_messages[1] == [
        {"role": "user", "content": "Give the complete answer"},
        {"role": "assistant", "content": "The answer starts here, "},
        {
            "role": "system",
            "content": (
                "The previous assistant output reached a per-call output boundary. "
                "Continue exactly where it stopped without repeating any prior text."
            ),
        },
    ]
    persisted_contents = [
        message.content
        for message in engine.test_conversation_manager.conversation.session.messages
    ]
    assert persisted_contents.count("The answer starts here, ") == 1


@pytest.mark.asyncio
async def test_unbounded_response_continues_from_persisted_length_partial() -> None:
    engine = _PersistingLengthEngine(
        [
            {
                "assistant_response": "The answer starts here, ",
                "action_results": [],
                "usage": {"total_tokens": 13},
                "finish_reason": FinishReason.LENGTH,
            },
            {
                "assistant_response": "then the rest.",
                "action_results": [],
                "usage": {"total_tokens": 8},
                "finish_reason": FinishReason.STOP,
            },
        ]
    )

    result = await engine.run_response(
        "Give the complete answer",
        streaming=False,
    )

    assert result["status"] == "completed"
    assert result["assistant_response"] == "then the rest."
    assert result["iterations"] == 2
    assert engine.request_messages[1] == [
        {"role": "user", "content": "Give the complete answer"},
        {"role": "assistant", "content": "The answer starts here, "},
        {
            "role": "system",
            "content": (
                "The previous assistant output reached a per-call output boundary. "
                "Continue exactly where it stopped without repeating any prior text."
            ),
        },
    ]


@pytest.mark.asyncio
async def test_length_boundary_does_not_complete_a_partial_tool_tag() -> None:
    engine = _PersistingLengthEngine(
        [
            {
                "assistant_response": "<execute_command>",
                "action_results": [],
                "finish_reason": FinishReason.LENGTH,
            },
            {
                "assistant_response": "Complete answer",
                "action_results": [],
                "finish_reason": FinishReason.STOP,
            },
        ]
    )

    result = await engine.run_response("Explain the change", streaming=False)

    assert result["iterations"] == 2
    assert result["assistant_response"] == "Complete answer"
    assert engine.request_messages[1][-1] == {
        "role": "system",
        "content": (
            "The previous assistant output reached a per-call output boundary. "
            "Continue exactly where it stopped without repeating any prior text."
        ),
    }


@pytest.mark.asyncio
async def test_bounded_response_does_not_queue_unusable_continuation() -> None:
    engine = _PersistingLengthEngine(
        [
            {
                "assistant_response": "Partial answer",
                "action_results": [],
                "finish_reason": FinishReason.LENGTH,
            }
        ]
    )

    result = await engine.run_response(
        "Explain the change", max_iterations=1, streaming=False
    )

    assert result["status"] == "max_iterations"
    assert engine.provider_calls == 1
    roles = [
        message.role
        for message in engine.test_conversation_manager.conversation.session.messages
    ]
    assert roles == ["user", "assistant"]


@pytest.mark.asyncio
async def test_length_continuation_respects_explicit_iteration_limit() -> None:
    engine = _PersistingLengthEngine(
        [
            {
                "assistant_response": "Only the bounded partial",
                "action_results": [],
                "usage": {"total_tokens": 13},
                "finish_reason": FinishReason.LENGTH,
            },
            _finish_turn(status="done", summary="Must not execute"),
        ]
    )

    result = await engine.run_task(
        task_prompt="Give the complete answer",
        max_iterations=1,
        enable_events=False,
    )

    assert result["status"] == "iterations_exceeded"
    assert result["iterations"] == 1
    assert engine.provider_calls == 1


@pytest.mark.asyncio
async def test_length_continuation_respects_explicit_token_budget() -> None:
    engine = _PersistingLengthEngine(
        [
            {
                "assistant_response": "Only the budgeted partial",
                "action_results": [],
                "usage": {"total_tokens": 13},
                "finish_reason": FinishReason.LENGTH,
            },
            _finish_turn(status="done", summary="Must not execute"),
        ]
    )

    result = await engine.run_task(
        task_prompt="Give the complete answer",
        token_budget=13,
        enable_events=False,
    )

    assert result["status"] == "budget_limited"
    assert result["iterations"] == 1
    assert engine.provider_calls == 1


@pytest.mark.asyncio
async def test_length_continuation_checks_explicit_stop_before_next_provider_call() -> (
    None
):
    engine = _PersistingLengthEngine(
        [
            {
                "assistant_response": "Partial before stop",
                "action_results": [],
                "usage": {"total_tokens": 13},
                "finish_reason": FinishReason.LENGTH,
            },
            _finish_turn(status="done", summary="Must not execute"),
        ]
    )
    engine._check_stop = AsyncMock(side_effect=[False, True])

    result = await engine.run_task(
        task_prompt="Give the complete answer",
        enable_events=False,
    )

    assert result["status"] == "stopped"
    assert engine.provider_calls == 1
    assert engine._check_stop.await_count == 2


@pytest.mark.asyncio
async def test_run_task_reports_typed_provider_timeout_without_implicit_completion() -> (
    None
):
    engine = _ScriptedTaskEngine([])
    provider_error = LLMError(
        message="OpenRouter SDK stream stalled",
        category=ErrorCategory.TIMEOUT,
        retryable=True,
        provider="openrouter",
        model="z-ai/glm-5.2",
    )
    engine._llm_step = AsyncMock(side_effect=LLMProviderError(provider_error))
    engine._check_wallet_guard_termination = MagicMock()
    messages: list[tuple[str, str]] = []

    async def message_callback(message: str, message_type: str) -> None:
        messages.append((message, message_type))

    result = await engine.run_task(
        task_prompt="Keep working",
        enable_events=False,
        message_callback=message_callback,
    )

    assert result["status"] == "provider_recoverable_error"
    assert result["finish_status"] is None
    assert result["error"]["category"] == "timeout"
    assert result["error"]["retryable"] is True
    assert result["error"]["diagnostic_id"].startswith("llm_")
    assert provider_error.message not in repr(result["error"])
    assert result["recoverable"] is True
    assert messages == [(result["error"]["message"], "error")]
    engine._check_wallet_guard_termination.assert_not_called()


@pytest.mark.asyncio
async def test_run_task_uses_validated_finish_arguments() -> None:
    engine = _ScriptedTaskEngine(
        [_finish_turn(status="done", summary="Implemented the requested change")]
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=3,
        enable_events=False,
    )

    assert result["status"] == "pending_review"
    assert result["finish_status"] == "done"
    assert result["finish_summary"] == "Implemented the requested change"


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_status", ["partial", "blocked"])
async def test_run_task_preserves_nonterminal_finish_statuses(
    finish_status: str,
) -> None:
    engine = _ScriptedTaskEngine(
        [_finish_turn(status=finish_status, summary="Current run summary")]
    )

    result = await engine.run_task(
        task_prompt="Continue the task",
        max_iterations=3,
        enable_events=False,
    )

    assert result["status"] == "pending_review"
    assert result["finish_status"] == finish_status
    assert result["finish_summary"] == "Current run summary"


@pytest.mark.asyncio
async def test_run_task_ignores_failed_finish_action() -> None:
    engine = _ScriptedTaskEngine(
        [
            _finish_turn(
                status="done",
                summary="This result failed",
                action_status="error",
            )
        ]
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=1,
        enable_events=False,
    )

    assert result["status"] == "iterations_exceeded"
    assert result["finish_status"] is None
    assert result["finish_summary"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_arguments",
    [
        None,
        "not-json",
        '{"summary": "No status"}',
        '{"status": "complete"}',
    ],
)
async def test_run_task_never_defaults_invalid_finish_arguments_to_done(
    tool_arguments: str | None,
) -> None:
    result_info: dict[str, Any] = {
        "action": "finish_task",
        "status": "completed",
        "result": "Task marked for review.",
    }
    if tool_arguments is not None:
        result_info["tool_arguments"] = tool_arguments
    engine = _ScriptedTaskEngine(
        [
            {
                "assistant_response": "",
                "action_results": [result_info],
                "usage": {"total_tokens": 1},
            }
        ]
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=1,
        enable_events=False,
    )

    assert result["status"] == "iterations_exceeded"
    assert result["finish_status"] is None


@pytest.mark.asyncio
async def test_run_task_rejects_modern_finish_marker_without_structured_status() -> (
    None
):
    engine = _ScriptedTaskEngine(
        [
            {
                "assistant_response": "",
                "action_results": [
                    {
                        "action": "finish_task",
                        "status": "completed",
                        "result": "Task objective achieved [FINISH_STATUS:done]",
                    }
                ],
                "usage": {"total_tokens": 1},
            }
        ]
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=1,
        enable_events=False,
    )

    assert result["status"] == "iterations_exceeded"
    assert result["finish_status"] is None


@pytest.mark.asyncio
async def test_run_task_plain_completion_phrase_is_not_review_ready() -> None:
    engine = _ScriptedTaskEngine(
        [
            {
                "assistant_response": "Finished. TASK_COMPLETED",
                "action_results": [],
                "usage": {"total_tokens": 1},
            }
        ]
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=2,
        enable_events=False,
    )

    assert result["status"] == "completion_phrase"
    assert result["finish_status"] is None


@pytest.mark.asyncio
async def test_run_task_accepts_explicit_legacy_finish_marker() -> None:
    engine = _ScriptedTaskEngine(
        [
            {
                "assistant_response": "",
                "action_results": [
                    {
                        "action": "task_completed",
                        "status": "completed",
                        "result": "Legacy completion [FINISH_STATUS:blocked]",
                        "tool_arguments": "legacy summary",
                    }
                ],
                "usage": {"total_tokens": 1},
            }
        ]
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=1,
        enable_events=False,
    )

    assert result["status"] == "pending_review"
    assert result["finish_status"] == "blocked"
    assert result["finish_summary"] == "legacy summary"


@pytest.mark.asyncio
async def test_legacy_finish_uses_tool_owned_terminal_status_marker() -> None:
    engine = _ScriptedTaskEngine(
        [
            {
                "assistant_response": "",
                "action_results": [
                    {
                        "action": "task_completed",
                        "status": "completed",
                        "result": (
                            "Summary: work [FINISH_STATUS:blocked] [FINISH_STATUS:done]"
                        ),
                        "tool_arguments": "work [FINISH_STATUS:blocked]",
                    }
                ],
                "usage": {"total_tokens": 1},
            }
        ]
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=1,
        enable_events=False,
    )

    assert result["status"] == "pending_review"
    assert result["finish_status"] == "done"


@pytest.mark.asyncio
async def test_run_task_accumulates_usage_across_provider_turns() -> None:
    finish_turn = _finish_turn(status="done", summary="Finished")
    finish_turn["usage"] = {
        "input_tokens": 7,
        "output_tokens": 3,
        "cache_read_tokens": 2,
        "total_tokens": 10,
        "cost": 0.2,
    }
    engine = _ScriptedTaskEngine(
        [
            {
                "assistant_response": "",
                "action_results": [
                    {
                        "action": "read_file",
                        "status": "completed",
                        "result": "contents",
                    }
                ],
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 2,
                    "cache_read_tokens": 1,
                    "total_tokens": 12,
                    "cost": 0.1,
                },
            },
            finish_turn,
        ]
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=3,
        enable_events=False,
    )

    assert result["usage"] == {
        "input_tokens": 17,
        "output_tokens": 5,
        "cache_read_tokens": 3,
        "total_tokens": 22,
        "cost": pytest.approx(0.3),
    }


@pytest.mark.asyncio
async def test_run_task_accounts_for_every_empty_response_retry_attempt() -> None:
    class _UsageHandler:
        def __init__(self) -> None:
            self.usage: dict[str, Any] = {}

        def get_last_usage(self) -> dict[str, Any]:
            return dict(self.usage)

    class _RetryClient:
        def __init__(self) -> None:
            self.client_handler = _UsageHandler()
            self.usages = deque(
                [
                    {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
                    {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7},
                ]
            )

        async def get_response_result(self, *_args: Any, **_kwargs: Any) -> Any:
            self.client_handler.usage = self.usages.popleft()
            return LLMCallResult(text="")

    engine = _ScriptedTaskEngine([])
    retry_client = _RetryClient()

    async def retrying_step(**_kwargs: Any) -> dict[str, Any]:
        await engine._call_llm_with_retry(
            retry_client,
            [{"role": "user", "content": "continue"}],
            False,
            None,
            {},
        )
        raise AssertionError("empty retries should raise before returning")

    engine._llm_step = AsyncMock(side_effect=retrying_step)

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=1,
        token_budget=100,
        enable_events=False,
    )

    assert result["status"] == "llm_empty_response_error"
    assert result["usage"] == {
        "input_tokens": 7,
        "output_tokens": 5,
        "total_tokens": 12,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("max_iterations", [0, 3])
async def test_run_task_does_not_call_provider_when_budget_is_exhausted(
    max_iterations: int,
) -> None:
    engine = _ScriptedTaskEngine(
        [_finish_turn(status="done", summary="Must not execute")]
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=max_iterations,
        token_budget=0,
        enable_events=False,
    )

    assert result["status"] == "budget_limited"
    assert result["iterations"] == 0
    assert result["usage"] == {}
    assert engine.provider_calls == 0


@pytest.mark.asyncio
async def test_exhausted_budget_short_circuits_before_lite_agent_resolution() -> None:
    engine = _ScriptedTaskEngine([])
    engine._resolve_agent = AsyncMock(
        return_value=(
            "lite-agent",
            {
                "status": "completed",
                "assistant_response": "Lite result",
            },
        )
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        token_budget=0,
        enable_events=False,
    )

    assert result["status"] == "budget_limited"
    engine._resolve_agent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("token_budget", [-1, True, 1.5])
async def test_run_task_rejects_invalid_token_budget(token_budget: Any) -> None:
    engine = _ScriptedTaskEngine(
        [_finish_turn(status="done", summary="Must not execute")]
    )

    with pytest.raises(ValueError, match="token_budget"):
        await engine.run_task(
            task_prompt="Implement the change",
            max_iterations=3,
            token_budget=token_budget,
            enable_events=False,
        )

    assert engine.provider_calls == 0


@pytest.mark.asyncio
async def test_run_task_stops_after_turn_crosses_budget_threshold() -> None:
    first_action = {
        "action": "read_file",
        "status": "completed",
        "result": "contents",
    }
    engine = _ScriptedTaskEngine(
        [
            {
                "assistant_response": "",
                "action_results": [first_action],
                "usage": {
                    "input_tokens": 6,
                    "output_tokens": 2,
                    "reasoning_tokens": 2,
                },
            },
            _finish_turn(status="done", summary="Must not execute"),
        ]
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=3,
        token_budget=9,
        enable_events=False,
    )

    assert result["status"] == "budget_limited"
    assert result["iterations"] == 1
    assert result["action_results"] == [first_action]
    assert result["usage"]["total_tokens"] == 10
    assert result["finish_status"] is None
    assert engine.provider_calls == 1


@pytest.mark.asyncio
async def test_valid_finish_wins_on_turn_that_reaches_budget() -> None:
    engine = _ScriptedTaskEngine(
        [_finish_turn(status="done", summary="Completed at the boundary")]
    )

    result = await engine.run_task(
        task_prompt="Implement the change",
        max_iterations=3,
        token_budget=12,
        enable_events=False,
    )

    assert result["status"] == "pending_review"
    assert result["finish_status"] == "done"
    assert result["finish_summary"] == "Completed at the boundary"
    assert result["usage"]["total_tokens"] == 12
    assert engine.provider_calls == 1


@pytest.mark.asyncio
async def test_run_task_uses_request_scoped_model_streaming_mode() -> None:
    engine = _ScriptedTaskEngine([_finish_turn(status="done", summary="Finished")])
    assert engine.settings.streaming_default is False

    await engine.run_task(
        task_prompt="Implement the change",
        model_config_override=SimpleNamespace(streaming_enabled=True),
        enable_events=False,
    )

    assert engine.streaming_flags == [True]
    assert engine.settings.streaming_default is False


@pytest.mark.asyncio
async def test_run_task_marks_generated_prompt_as_internal_when_requested() -> None:
    engine = _ScriptedTaskEngine([_finish_turn(status="done", summary="Finished")])

    await engine.run_task(
        task_prompt="Internal goal continuation",
        max_iterations=2,
        task_context={"internal_prompt": True},
        enable_events=False,
    )

    task_message = engine.test_conversation_manager.conversation.session.messages[0]
    assert task_message.role == "user"
    assert task_message.content == "Internal goal continuation"
    assert task_message.category is MessageCategory.INTERNAL
    assert task_message.metadata["internal_prompt"] is True
    assert task_message.metadata["visibility"] == "internal"


def test_internal_task_prompt_remains_visible_to_model_context() -> None:
    conversation = ConversationSystem()
    conversation.add_message(
        "user",
        "Internal goal continuation",
        MessageCategory.INTERNAL,
        {"visibility": "internal"},
    )

    assert conversation.get_formatted_messages() == [
        {"role": "user", "content": "Internal goal continuation"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["task", "response"])
async def test_stale_tool_results_get_recovery_before_stopping(mode: str) -> None:
    repeated = {
        "assistant_response": "",
        "action_results": [
            {"action": "read_file", "status": "completed", "result": "same"}
        ],
    }
    final = (
        _finish_turn(status="done", summary="Recovered")
        if mode == "task"
        else {"assistant_response": "Recovered", "action_results": []}
    )
    engine = _PersistingLengthEngine([repeated, repeated, repeated, final])
    result = await (
        engine.run_task(task_prompt="Continue", enable_events=False)
        if mode == "task"
        else engine.run_response("Continue", streaming=False)
    )
    assert engine.provider_calls == 4
    assert result["status"] == ("pending_review" if mode == "task" else "completed")
    note = engine.request_messages[3][-1]
    assert note["role"] == "system"
    assert "Do not ask the user to resume" in note["content"]
    assert len(result["action_results"]) == (4 if mode == "task" else 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["task", "response"])
@pytest.mark.parametrize("state", ["unknown", "conflict", "unavailable", "completed"])
async def test_delivery_problem_can_never_complete_a_task(mode: str, state: str) -> None:
    problem = {
        "assistant_response": "Completed",
        "action_results": [
            {
                "action": "tool_delivery",
                "tool": "finish_task",
                "status": "error",
                "delivery_state": state,
            }
        ],
    }
    engine = _ScriptedTaskEngine([problem, problem])
    result = await (
        engine.run_task(task_prompt="Continue", enable_events=False)
        if mode == "task"
        else engine.run_response("Continue", streaming=False)
    )
    assert result["status"] == f"tool_delivery_{state}"
    assert engine.provider_calls == (2 if state == "completed" else 1)
    assert result["assistant_response"] != "Completed"
    if state == "unknown":
        assert "outcome is unknown" in result["assistant_response"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["task", "response"])
async def test_stale_loop_stops_if_recovery_also_repeats(mode: str) -> None:
    repeated = {
        "assistant_response": "",
        "action_results": [
            {"action": "read_file", "status": "completed", "result": "same"}
        ],
    }
    engine = _ScriptedTaskEngine([repeated] * 4)
    result = await (
        engine.run_task(task_prompt="Continue", enable_events=False)
        if mode == "task"
        else engine.run_response("Continue", streaming=False)
    )
    assert result["status"] == "repeated_empty_tool_only_iterations"
    assert engine.provider_calls == 4
    assert "Automatic recovery" in result["assistant_response"]
    assert "send a new message" not in result["assistant_response"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["task", "response"])
async def test_empty_placeholder_is_not_final_answer(mode: str) -> None:
    final = (
        _finish_turn(status="done", summary="Recovered")
        if mode == "task"
        else {"assistant_response": "Recovered", "action_results": []}
    )
    engine = _ScriptedTaskEngine(
        [
            {"assistant_response": "[Empty response from model]", "action_results": []},
            final,
        ]
    )
    result = await (
        engine.run_task(task_prompt="Continue", enable_events=False)
        if mode == "task"
        else engine.run_response("Continue", streaming=False)
    )
    assert engine.provider_calls == 2
    assert result["status"] == ("pending_review" if mode == "task" else "completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["task", "response"])
async def test_stale_recovery_respects_iteration_limit(mode: str) -> None:
    repeated = {
        "assistant_response": "",
        "action_results": [
            {"action": "read_file", "status": "completed", "result": "same"}
        ],
    }
    engine = _ScriptedTaskEngine([repeated] * 4)
    result = await (
        engine.run_task(task_prompt="Continue", max_iterations=3, enable_events=False)
        if mode == "task"
        else engine.run_response("Continue", max_iterations=3, streaming=False)
    )
    assert engine.provider_calls == 3
    assert result["status"] == (
        "iterations_exceeded" if mode == "task" else "max_iterations"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["task", "response"])
@pytest.mark.parametrize("limit", [1, 3])
async def test_late_steering_precedes_completion_within_budget(mode, limit):
    """A message during the final step gets a turn, without extending budgets."""
    from penguin.system.message_bus import ProtocolMessage

    final = (
        _finish_turn(status="done", summary="Finished")
        if mode == "task"
        else {"assistant_response": "Finished", "action_results": []}
    )
    engine = _ScriptedTaskEngine([final, final])
    original_step = engine._llm_step
    cm = engine.test_conversation_manager

    async def step(**kwargs):
        if engine.provider_calls == 0:
            engine.agent_mailbox.enqueue(
                "default",
                cm.conversation.session.id,
                ProtocolMessage(
                    "parent", "default", "Check one more thing", message_id="steer"
                ),
            )
        else:
            engine.agent_mailbox.deliver("default", cm)
        return await original_step(**kwargs)

    engine._llm_step = step
    await (
        engine.run_task("Work", max_iterations=limit, enable_events=False)
        if mode == "task"
        else engine.run_response("Work", max_iterations=limit, streaming=False)
    )
    assert engine.provider_calls == min(limit, 2)
    assert engine.agent_mailbox.has_pending("default", cm.conversation.session.id) is (
        limit == 1
    )


@pytest.mark.asyncio
async def test_late_steering_does_not_extend_token_budget():
    from penguin.system.message_bus import ProtocolMessage

    engine = _ScriptedTaskEngine([_finish_turn(status="done", summary="Finished")])
    cm = engine.test_conversation_manager
    engine.agent_mailbox.enqueue(
        "default",
        cm.conversation.session.id,
        ProtocolMessage("parent", "default", "Check again", message_id="steer"),
    )
    result = await engine.run_task("Work", token_budget=12, enable_events=False)
    assert engine.provider_calls == 1
    # No turn is left for the steering, so the finish stands (SM-84) and the
    # message stays queued for the next run.
    assert result["status"] == "pending_review"
    assert engine.agent_mailbox.has_pending("default", cm.conversation.session.id)


def _length_turns(count: int) -> list[dict[str, Any]]:
    return [
        {
            "assistant_response": f"partial {index}, ",
            "action_results": [],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            "finish_reason": FinishReason.LENGTH,
        }
        for index in range(count)
    ]


@pytest.mark.asyncio
async def test_unbounded_task_stops_after_repeated_length_boundaries() -> None:
    from penguin.engine import MAX_CONSECUTIVE_OUTPUT_CONTINUATIONS

    engine = _PersistingLengthEngine(_length_turns(40))

    result = await engine.run_task(
        task_prompt="Give the complete answer",
        enable_events=False,
    )

    assert engine.provider_calls == MAX_CONSECUTIVE_OUTPUT_CONTINUATIONS + 1
    assert result["status"] == "iterations_exceeded"


@pytest.mark.asyncio
async def test_unbounded_response_stops_after_repeated_length_boundaries() -> None:
    from penguin.engine import MAX_CONSECUTIVE_OUTPUT_CONTINUATIONS

    engine = _PersistingLengthEngine(_length_turns(40))

    await engine.run_response(prompt="Give the complete answer")

    assert engine.provider_calls == MAX_CONSECUTIVE_OUTPUT_CONTINUATIONS + 1
