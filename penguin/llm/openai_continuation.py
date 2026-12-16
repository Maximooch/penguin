"""Session-local Responses replay. Never serialize this into Penguin history."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from .contracts import stable_payload_hash

__all__ = ["Continuation", "configure_native"]
Item = dict[str, Any]


def configure_native(body: Item) -> str:
    """Return the native transport. Remote persistence requires explicit consent."""
    transport = os.getenv("PENGUIN_OPENAI_TRANSPORT", "http").strip().lower()
    if transport not in {"http", "websocket", "background"}:
        raise ValueError("Unknown PENGUIN_OPENAI_TRANSPORT")
    raw = os.getenv("PENGUIN_OPENAI_COMPACT_THRESHOLD", "").strip()
    if raw:
        if not raw.isdecimal() or int(raw) < 1:
            raise ValueError("PENGUIN_OPENAI_COMPACT_THRESHOLD must be positive")
        body["context_management"] = [
            {"type": "compaction", "compact_threshold": int(raw)}
        ]
    if transport == "background":
        video = any(t.get("type") == "video_read" for t in body.get("tools", []))
        if video and body.get("previous_response_id"):
            raise ValueError(
                "Background video requires replay, not previous_response_id"
            )
        body.update(background=True, store=not video)
        if video:
            body["include"] = list(
                dict.fromkeys([*body.get("include", []), "reasoning.encrypted_content"])
            )
    return transport


@dataclass(repr=False)
class Continuation:
    """One committed provider prefix for one live conversation and agent."""

    scope: str = ""
    prefix: str = ""
    length: int = 0
    replay: list[Item] = field(default_factory=list)
    answer: str = ""
    calls: set[str] = field(default_factory=set)
    response_id: str | None = None
    deadline: Any = None
    version: int = 0

    def prepare(
        self, body: Item, messages: list[Item], owner: str, renew: bool = False
    ) -> Attempt:
        """Stage a new prefix. A changed transcript is never silently shadowed."""
        scope = stable_payload_hash(
            [
                owner,
                body.get("model"),
                body.get("reasoning"),
                body.get("context_management"),
                body.get("instructions"),
                bool(body.get("store")),
            ]
        )
        same = (
            scope == self.scope
            and stable_payload_hash(messages[: self.length]) == self.prefix
        )
        tail = messages[self.length :] if same else []
        results = [m.get("tool_call_id") for m in tail if m.get("role") == "tool"]
        continued = False
        if same and self.calls:
            if set(results) != self.calls or len(results) != len(self.calls):
                raise ValueError("Missing, repeated or unrelated OpenAI tool result")
            delta = []
            for msg in tail:
                role = msg.get("role")
                if role == "tool":
                    delta.append(
                        {
                            "type": "function_call_output",
                            "call_id": msg["tool_call_id"],
                            "output": msg["content"],
                        }
                    )
                elif role in {"user", "developer", "system"} and isinstance(
                    msg.get("content"), str
                ):
                    delta.append(
                        {"type": "message", "role": role, "content": msg["content"]}
                    )
                elif role == "assistant" and msg.get("content") not in (
                    None,
                    "",
                    self.answer,
                ):
                    raise ValueError(
                        "Assistant history changed during OpenAI tool continuation"
                    )
                elif role != "assistant":
                    raise ValueError("Unsupported continuation message")
            continued = True
        elif (
            same
            and not self.calls
            and tail
            and tail[0].get("role") == "assistant"
            and any(m.get("role") == "user" for m in tail[1:])
        ):
            # Only skip an assistant answer if it is exactly the one we returned.
            delta = tail[1:]
            continued = bool(
                self.answer
                and self.answer == tail[0].get("content")
                and all(
                    m.get("role") == "user" and isinstance(m.get("content"), str)
                    for m in delta
                )
            )
        if renew:
            if (
                not continued
                or not self.calls
                or not body.get("reasoning", {}).get("experimental")
            ):
                raise ValueError("Renewal requires a persistent tool continuation")
            delta.append(
                {
                    "type": "configuration_update",
                    "reasoning": {"experimental": body["reasoning"]["experimental"]},
                }
            )
        if continued:
            if body.get("background") and body.get("store") and self.response_id:
                body["previous_response_id"] = self.response_id
                body["input"] = delta
            else:
                body["input"] = [*self.replay, *delta]
        if not body.get("background"):
            body["store"] = False
        if body.get("reasoning") or str(body.get("model", "")).startswith(
            ("gpt-5", "gpt-6", "o1", "o3", "o4")
        ):
            body["include"] = list(
                dict.fromkeys([*body.get("include", []), "reasoning.encrypted_content"])
            )
        return Attempt(
            self,
            self.version,
            scope,
            stable_payload_hash(messages),
            len(messages),
            body,
            self.deadline if continued and self.calls else None,
        )


@dataclass(repr=False)
class Attempt:
    session: Continuation
    version: int
    scope: str
    prefix: str
    length: int
    body: Item
    deadline: Any

    def commit(self, response: Item) -> None:
        """Publish only a complete, still-current response, including opaque items."""
        state = self.session
        output = response.get("output")
        if (
            state.version != self.version
            or response.get("status", "completed") != "completed"
            or not isinstance(output, list)
            or not output
        ):
            return
        if any(
            not isinstance(i, dict)
            or i.get("status") in {"failed", "incomplete", "in_progress"}
            for i in output
        ):
            return
        replay = [*self.body["input"], *output]
        for i in replay:
            if i.get("type") == "reasoning_deadline":
                self.deadline = i.get("deadline", self.deadline)
        if self.body.get("context_management"):
            for idx in reversed(range(len(replay))):
                if replay[idx].get("type") == "compaction":
                    replay = replay[idx:]
                    break
        state.scope, state.prefix, state.length = self.scope, self.prefix, self.length
        state.calls = {
            i["call_id"]
            for i in output
            if i.get("type") == "function_call" and i.get("call_id")
        }
        state.answer = "".join(
            p.get("text", "")
            for item in output
            if item.get("type") == "message" and isinstance(item.get("content"), list)
            for p in item["content"]
            if isinstance(p, dict) and p.get("type") == "output_text"
        )
        state.response_id = response.get("id") if self.body.get("store") else None
        state.deadline = self.deadline
        state.replay = replay
        state.version += 1
