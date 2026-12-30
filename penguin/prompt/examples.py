"""Small examples that follow the selected task intent."""

from __future__ import annotations

from .profiles import WorkMode, normalize_work_mode

__all__ = ["work_example"]

_EXAMPLES = {
    WorkMode.BUILD: (
        "For a retry bug, reproduce the failed request, fix its owner and verify "
        "that an accepted write runs once."
    ),
    WorkMode.PLAN: (
        "For a data migration, order the compatibility changes, the backfill, "
        "the verification query and the rollback decision."
    ),
    WorkMode.REVIEW: (
        "A useful finding names the affected line and shows how a second writer "
        "could silently overwrite a newer change."
    ),
    WorkMode.RESEARCH: (
        "For an API migration, compare the installed version with the official "
        "contract and call out behavior that still needs testing."
    ),
    WorkMode.CHAT: (
        "When asked why a check exists, explain the failure it prevents using "
        "the conversation's evidence."
    ),
    WorkMode.TEST: (
        "For cancellation, pause a fake provider, cancel the turn and assert "
        "that the next request can acquire the slot."
    ),
}


def work_example(mode: str | WorkMode) -> str:
    """Return a concrete practice without advertising a new runtime capability."""
    return _EXAMPLES[WorkMode(normalize_work_mode(mode))]
