"""The context window fits the total budget even when no category is over its own.

Covers SM-55: trimming only touched categories over their own budget. The
default category budgets add up to more than the whole window, so a session
could exceed the window while every category was within budget, and nothing
was trimmed. Trimming keeps the category-priority model: lowest priority
first, oldest first, never SYSTEM.
"""

from __future__ import annotations

import pytest

from penguin.system.context_window import ContextPolicy, ContextWindowManager
from penguin.system.state import Message, MessageCategory, Session


def _message(category: MessageCategory, size: int, role: str = "user") -> Message:
    return Message(role=role, content="x" * size, category=category)


@pytest.mark.parametrize(
    ("strategy", "project_size", "dialog_size", "output_size"),
    [("balanced", 240, 590, 40), ("archival", 290, 390, 190)],
)
def test_a_session_over_the_window_is_trimmed_by_priority(
    strategy: str, project_size: int, dialog_size: int, output_size: int
) -> None:
    cwm = ContextWindowManager(
        token_counter=lambda content: len(str(content)),
        policy=ContextPolicy(strategy=strategy),
    )
    cwm.max_context_window_tokens = 1000
    cwm._initialize_token_budgets()
    session = Session()
    system = _message(MessageCategory.SYSTEM, 90, role="system")
    context = _message(MessageCategory.CONTEXT, project_size)
    dialog = _message(MessageCategory.DIALOG, dialog_size)
    output = _message(MessageCategory.SYSTEM_OUTPUT, output_size, role="tool")
    error = _message(MessageCategory.ERROR, 45, role="system")
    for message in (system, context, dialog, output, error):
        session.add_message(message)
    for category, tokens in cwm.analyze_session(session)["per_category"].items():
        assert tokens <= cwm._budgets[category].max_category_tokens

    trimmed = cwm.process_session(session)

    kept = {message.id for message in trimmed.messages}
    assert cwm.analyze_session(trimmed)["total_tokens"] <= 1000
    assert error.id not in kept  # the lowest-priority category goes first
    assert {system.id, context.id, dialog.id, output.id} <= kept
