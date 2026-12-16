"""Preserve native OpenAI Responses media after message conversion.

The OpenAI adapter's generic input-item builder understands text and images. It
serializes unfamiliar content dictionaries as text, which would discard native
Astra audio and video semantics. ``preserve_media`` repairs those input items
from the original messages while keeping the builder's message/tool structure.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .reasoning_variants import is_openai_astra_63

__all__ = ["preserve_media"]

_AUDIO_TYPES = {"audio", "audio_url", "input_audio"}
_VIDEO_TYPES = {"input_video", "input_video_reference", "video", "video_url"}
_MEDIA_TYPES = _AUDIO_TYPES | _VIDEO_TYPES
_AUDIO_FORMAT_MEDIA_TYPES = {
    "m4a": "audio/mp4",
    "mp3": "audio/mpeg",
    "mpeg": "audio/mpeg",
    "ogg": "audio/ogg",
    "pcm": "audio/pcm",
    "wav": "audio/wav",
    "webm": "audio/webm",
}


def preserve_media(
    model: str,
    messages: list[dict[str, Any]],
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Restore supported audio and video parts from original chat messages.

    Args:
        model: OpenAI model ID used for the Responses request.
        messages: Original, unprocessed chat messages. Media must be read from
            these messages because generic processing may stringify its parts.
        items: Structured output from
            ``OpenAIAdapter._build_codex_input_items(processed_messages)``.

    Returns:
        A deep-copied Responses input-item list. Valid user media is restored
        only for models that support native Responses audio/video input.
        Stringified media artifacts and invalid/unsupported media are removed.
    """

    result = deepcopy(items)
    supported = is_openai_astra_63(model)
    user_message_items = _message_items_for_role(result, "user")
    user_index = 0

    for message in messages:
        role = str(message.get("role") or "user").strip().lower()
        content = message.get("content")
        media_parts = _media_parts(content)
        if not media_parts:
            if role == "user":
                _, user_index = _matching_user_item(
                    message, user_message_items, user_index
                )
            continue

        fallback_item = None
        if role == "user":
            fallback_item, user_index = _matching_user_item(
                message, user_message_items, user_index
            )

        for original_part in media_parts:
            normalized = (
                _normalize_media_part(original_part)
                if supported and role == "user"
                else None
            )
            if normalized is None:
                _remove_structured_part(result, original_part)
            target = _replace_stringified_part(result, original_part, normalized)
            if target is not None or normalized is None or fallback_item is None:
                continue

            target_content = fallback_item.get("content")
            if not isinstance(target_content, list):
                continue
            if normalized not in target_content:
                target_content.append(normalized)

    _drop_empty_messages(result)
    return result


def _message_items_for_role(
    items: list[dict[str, Any]], role: str
) -> list[dict[str, Any]]:
    return [
        item
        for item in items
        if item.get("type") == "message"
        and str(item.get("role") or "").strip().lower() == role
        and isinstance(item.get("content"), list)
    ]


def _media_parts(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, list):
        return []
    return [
        part
        for part in content
        if isinstance(part, dict)
        and str(part.get("type") or "").strip().lower() in _MEDIA_TYPES
    ]


def _matching_user_item(
    message: dict[str, Any],
    candidates: list[dict[str, Any]],
    start: int,
) -> tuple[dict[str, Any] | None, int]:
    if start >= len(candidates):
        return None, start

    expected_text = _message_text_parts(message.get("content"))
    if expected_text:
        for index in range(start, len(candidates)):
            if _message_text_parts(candidates[index].get("content")) == expected_text:
                return candidates[index], index + 1
    return candidates[start], start + 1


def _message_text_parts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content.strip()] if content.strip() else []
    if not isinstance(content, list):
        return []

    parts: list[str] = []
    for part in content:
        if isinstance(part, str) and part.strip():
            parts.append(part.strip())
            continue
        if not isinstance(part, dict):
            continue
        value = part.get("text")
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    return parts


def _replace_stringified_part(
    items: list[dict[str, Any]],
    original_part: dict[str, Any],
    replacement: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Replace the builder's textual rendering and return its message item."""

    rendered = str(original_part)
    for item in items:
        if item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue

        if replacement is not None and replacement in content:
            return item

        for index, part in enumerate(content):
            if not isinstance(part, dict):
                continue
            if part.get("type") not in {"input_text", "output_text"}:
                continue
            if part.get("text") != rendered:
                continue

            if replacement is None:
                del content[index]
            else:
                content[index] = replacement
            return item
    return None


def _remove_structured_part(
    items: list[dict[str, Any]], original_part: dict[str, Any]
) -> None:
    for item in items:
        if item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue
        content[:] = [part for part in content if part != original_part]


def _normalize_media_part(part: dict[str, Any]) -> dict[str, Any] | None:
    part_type = str(part.get("type") or "").strip().lower()
    if part_type in _AUDIO_TYPES:
        return _normalize_audio_part(part)
    if part_type in _VIDEO_TYPES:
        return _normalize_video_part(part)
    return None


def _nested_payload(part: dict[str, Any], *keys: str) -> dict[str, Any]:
    for key in keys:
        value = part.get(key)
        if isinstance(value, dict):
            return {**part, **value}
    return part


def _normalize_audio_part(part: dict[str, Any]) -> dict[str, Any] | None:
    payload = _nested_payload(part, "input_audio", "audio")
    audio_url = payload.get("audio_url")
    file_id = payload.get("file_id")

    if not audio_url and isinstance(payload.get("data"), str):
        audio_url = _audio_data_url(payload["data"], payload.get("format"))

    valid_audio_url = (
        audio_url.strip()
        if isinstance(audio_url, str)
        and audio_url.strip().lower().startswith("data:audio/")
        else None
    )
    valid_file_id = (
        file_id.strip() if isinstance(file_id, str) and file_id.strip() else None
    )
    if bool(valid_audio_url) == bool(valid_file_id):
        return None

    normalized: dict[str, Any] = {"type": "input_audio"}
    if valid_audio_url:
        normalized["audio_url"] = valid_audio_url
    else:
        normalized["file_id"] = valid_file_id

    audio_format = payload.get("format")
    if isinstance(audio_format, dict):
        normalized["format"] = deepcopy(audio_format)
    cache_breakpoint = payload.get("prompt_cache_breakpoint")
    if isinstance(cache_breakpoint, dict):
        normalized["prompt_cache_breakpoint"] = deepcopy(cache_breakpoint)
    return normalized


def _audio_data_url(data: str, audio_format: Any) -> str | None:
    encoded = data.strip()
    if not encoded:
        return None
    if encoded.lower().startswith("data:audio/"):
        return encoded

    format_name = ""
    if isinstance(audio_format, str):
        format_name = audio_format.strip().lower()
    elif isinstance(audio_format, dict):
        format_name = str(audio_format.get("type") or "").strip().lower()
    media_type = _AUDIO_FORMAT_MEDIA_TYPES.get(format_name, format_name)
    if not media_type.startswith("audio/"):
        return None
    return f"data:{media_type};base64,{encoded}"


def _normalize_video_part(part: dict[str, Any]) -> dict[str, Any] | None:
    payload = _nested_payload(part, "input_video_reference", "video")
    file_id = payload.get("file_id")
    video_id = payload.get("video_id")
    valid_file_id = (
        file_id.strip() if isinstance(file_id, str) and file_id.strip() else None
    )
    valid_video_id = (
        video_id.strip() if isinstance(video_id, str) and video_id.strip() else None
    )
    if bool(valid_file_id) == bool(valid_video_id):
        return None

    inferred_execution = "server" if valid_file_id else "client"
    execution = str(payload.get("execution") or inferred_execution).strip().lower()
    if execution != inferred_execution:
        return None

    normalized: dict[str, Any] = {
        "type": "input_video_reference",
        "execution": execution,
    }
    if valid_file_id:
        normalized["file_id"] = valid_file_id
    else:
        normalized["video_id"] = valid_video_id

    cache_breakpoint = payload.get("prompt_cache_breakpoint")
    if isinstance(cache_breakpoint, dict):
        normalized["prompt_cache_breakpoint"] = deepcopy(cache_breakpoint)
    return normalized


def _drop_empty_messages(items: list[dict[str, Any]]) -> None:
    items[:] = [
        item
        for item in items
        if item.get("type") != "message"
        or not isinstance(item.get("content"), list)
        or bool(item["content"])
    ]
