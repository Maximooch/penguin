"""Run two potentially billable child tasks using configured research settings.

Load a team from the recommended models guide, then run
`uv run scripts/phaseD_live_sub_agent_demo.py --live`. Existing configurations
with a research persona and a named model remain supported. An explicit
PENGUIN_MODEL_ID must be a key in the user's model_configs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import uuid
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from penguin.api_client import PenguinClient

__all__ = ["main", "run_scenario"]

SCENARIOS = [
    {
        "label": "micro_saas",
        "prompt": (
            "You are a fast, pragmatic researcher. Task: Generate three micro-SaaS"
            " product ideas suitable for a solo developer to ship in 6-8 weeks."
            " For each idea provide: (1) one-sentence value proposition,"
            " (2) target user + urgent pain, (3) key MVP features (max 5),"
            " (4) GTM plan (channels + first two experiments),"
            " (5) pricing hypothesis. Constraints: B2B, $20-$200 MRR, ROI inside"
            " 30 days. Output concise bullet points."
        ),
    },
    {
        "label": "process_improvements",
        "prompt": (
            "You are a pragmatic strategy researcher. Propose three high-leverage"
            " engineering process improvements for a five-person B2B SaaS team."
            " For each include: (1) problem, (2) expected impact with metric +"
            " estimate, (3) effort (S/M/L), (4) first experiment to validate,"
            " (5) main risk. Keep output tight, bullets only."
        ),
    },
]


def _selection(config: Any, requested: str | None) -> tuple[str, str | None]:
    personas = config.agent_personas
    choices = config.model_configs
    persona = "research" if "research" in personas else "researcher"
    if persona not in personas:
        raise ValueError("Configure a researcher persona before running the demo")
    if requested and requested not in choices:
        raise ValueError("PENGUIN_MODEL_ID must be a configured model ID")
    if not requested:
        settings = personas[persona].model
        if settings is None or not (settings.id or settings.model):
            # Older demos configured a separate named route without a persona model.
            legacy = "moonshotai/kimi-k2-0905"
            if persona == "research" and legacy in choices:
                return persona, legacy
            raise ValueError("Choose a persona model or set PENGUIN_MODEL_ID")
        if settings.id and settings.id not in choices:
            raise ValueError("The research persona references an unknown model")
    return persona, requested


async def run_scenario(
    client: PenguinClient,
    label: str,
    persona: str,
    prompt: str,
    *,
    model_id: str | None,
    context_limit: int,
) -> dict[str, Any]:
    """Run a bounded prompt and return only this child's visible text dialogue."""
    core = client.core
    child_id = f"{label}_{uuid.uuid4().hex[:6]}"
    client.create_sub_agent(
        child_id,
        parent_agent_id="default",
        share_session=False,
        share_context_window=False,
        context_policy="task",
        persona=persona,
        model_config_id=model_id,
        shared_context_window_max_tokens=context_limit,
    )
    print(f"Spawned {child_id} using {persona}")
    response = await core.engine.run_response(
        prompt,
        agent_id=child_id,
        max_iterations=3,
        streaming=False,
    )
    if response.get("error") or response.get("status") != "completed":
        raise RuntimeError("Research scenario did not complete")
    assistant_text = response.get("assistant_response", "")
    if not isinstance(assistant_text, str) or not assistant_text.strip():
        raise RuntimeError("Research scenario returned no answer")
    manager = core.conversation_manager
    conversation = manager.get_agent_conversation(child_id, create_if_missing=False)
    session = conversation.session
    history = [
        {"role": row["role"], "content": row["content"]}
        for row in manager.history_for_session(session, include_system=False)
        if row["category"] == "DIALOG"
        and row["role"] in {"user", "assistant"}
        and isinstance(row["content"], str)
    ]
    print(assistant_text)
    print(f"Session {session.id} contains {len(history)} dialogue messages")
    return {
        "agent_id": child_id,
        "session_id": session.id,
        "assistant_response": assistant_text,
        "history": history,
    }


async def main(argv: list[str] | None = None) -> int:
    """Require opt-in before opening a client or dispatching any task."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--live",
        action="store_true",
        required=True,
        help="Run both prompts using real provider credentials and billing.",
    )
    parser.parse_args(argv)

    model_id = os.environ.get("PENGUIN_MODEL_ID", "").strip() or None
    try:
        context_limit = int(os.environ.get("PENGUIN_SHARED_CW_MAX", "250000"))
    except ValueError:
        parser.error("PENGUIN_SHARED_CW_MAX must be an integer")
    if context_limit <= 0:
        parser.error("PENGUIN_SHARED_CW_MAX must be positive")
    dump_path = os.getenv("PENGUIN_PHASED_DUMP")

    from penguin.api_client import PenguinClient

    results = []
    async with PenguinClient() as client:
        persona, model_id = _selection(client.core.config, model_id)
        for scenario in SCENARIOS:
            results.append(
                await run_scenario(
                    client,
                    scenario["label"],
                    persona,
                    scenario["prompt"],
                    model_id=model_id,
                    context_limit=context_limit,
                )
            )
    if dump_path:
        with open(dump_path, "w", encoding="utf-8") as fh:
            json.dump(results, fh, ensure_ascii=False, indent=2)
        print(f"Saved conversation data to {dump_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
