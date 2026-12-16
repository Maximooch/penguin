from __future__ import annotations

from penguin.llm.openai_media import preserve_media


def _built_items(text: str = "Describe the media.") -> list[dict[str, object]]:
    return [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        }
    ]


def test_preserve_media_adds_astra_audio_url_to_original_message() -> None:
    audio = "data:audio/wav;base64,YXVkaW8="
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe the media."},
                {"type": "input_audio", "audio_url": audio},
            ],
        }
    ]

    result = preserve_media("gpt-6.3-astra", messages, _built_items())

    assert result == [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Describe the media."},
                {"type": "input_audio", "audio_url": audio},
            ],
        }
    ]


def test_preserve_media_normalizes_astra_audio_file_id() -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Transcribe this."},
                {"type": "audio", "file_id": "file_audio_123"},
            ],
        }
    ]

    result = preserve_media(
        "openai/gpt-6.3-astra", messages, _built_items("Transcribe this.")
    )

    assert result[0]["content"][-1] == {
        "type": "input_audio",
        "file_id": "file_audio_123",
    }


def test_preserve_media_adds_astra_video_reference() -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Summarize this clip."},
                {
                    "type": "video",
                    "video_id": "vid_client_123",
                },
            ],
        }
    ]

    result = preserve_media(
        "gpt-6.3-astra-2026-12-01",
        messages,
        _built_items("Summarize this clip."),
    )

    assert result[0]["content"][-1] == {
        "type": "input_video_reference",
        "video_id": "vid_client_123",
        "execution": "client",
    }


def test_preserve_media_gates_audio_and_video_for_non_astra_models() -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe the media."},
                {"type": "input_audio", "audio_url": "data:audio/wav;base64,YQ=="},
                {"type": "input_video_reference", "file_id": "file_video_123"},
            ],
        }
    ]
    items = _built_items()

    result = preserve_media("gpt-5.4", messages, items)

    assert result == items
    assert result is not items


def test_preserve_media_uses_original_media_instead_of_stringified_parts() -> None:
    audio = "data:audio/mpeg;base64,YXVkaW8="
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Listen."},
                {"type": "input_audio", "audio_url": audio},
            ],
        }
    ]
    items = [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Listen."},
                {
                    "type": "input_text",
                    "text": str({"type": "input_audio", "audio_url": audio}),
                },
            ],
        }
    ]

    result = preserve_media("gpt-6.3-astra", messages, items)

    assert result == [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Listen."},
                {"type": "input_audio", "audio_url": audio},
            ],
        }
    ]


def test_preserve_media_only_attaches_user_media_to_matching_message() -> None:
    messages = [
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Earlier reply."},
                {"type": "input_audio", "audio_url": "https://example.com/no.wav"},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Now inspect this."},
                {"type": "input_video_reference", "file_id": "file_video_456"},
            ],
        },
    ]
    items = [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Earlier reply."}],
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Now inspect this."}],
        },
    ]

    result = preserve_media("gpt-6.3-astra", messages, items)

    assert result[0] == items[0]
    assert result[1]["content"][-1] == {
        "type": "input_video_reference",
        "file_id": "file_video_456",
        "execution": "server",
    }


def test_preserve_media_does_not_duplicate_existing_structured_media() -> None:
    audio = "data:audio/wav;base64,YQ=="
    messages = [
        {
            "role": "user",
            "content": [{"type": "input_audio", "audio_url": audio}],
        }
    ]
    items = [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_audio", "audio_url": audio}],
        }
    ]

    result = preserve_media("gpt-6.3-astra", messages, items)

    assert result == items


def test_preserve_media_removes_stringified_media_for_unsupported_model() -> None:
    audio_part = {
        "type": "input_audio",
        "audio_url": "data:audio/wav;base64,YQ==",
    }
    messages = [{"role": "user", "content": [audio_part]}]
    items = [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": str(audio_part)}],
        }
    ]

    result = preserve_media("gpt-6.2-sol", messages, items)

    assert result == []


def test_preserve_media_drops_invalid_remote_audio_url() -> None:
    audio_part = {
        "type": "input_audio",
        "audio_url": "https://example.com/audio.wav",
    }
    messages = [{"role": "user", "content": [audio_part]}]
    items = [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": str(audio_part)}],
        }
    ]

    result = preserve_media("gpt-6.3-astra", messages, items)

    assert result == []


def test_preserve_media_removes_existing_media_for_unsupported_model() -> None:
    audio = {"type": "input_audio", "file_id": "file_audio_123"}
    video = {
        "type": "input_video_reference",
        "execution": "server",
        "file_id": "file_video_123",
    }
    messages = [{"role": "user", "content": [audio, video]}]
    items = [
        {
            "type": "message",
            "role": "user",
            "content": [audio, video, {"type": "input_text", "text": "Keep me."}],
        }
    ]

    result = preserve_media("gpt-6.2-astra", messages, items)

    assert result == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Keep me."}],
        }
    ]


def test_preserve_media_matches_original_user_after_late_system_note() -> None:
    video = {"type": "input_video_reference", "file_id": "file_video_789"}
    messages = [
        {"role": "user", "content": "First question."},
        {"role": "system", "content": "Late instruction."},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Inspect the clip."},
                video,
            ],
        },
    ]
    items = [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "First question."}],
        },
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "[SYSTEM NOTE]\nLate instruction."}
            ],
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Inspect the clip."}],
        },
    ]

    result = preserve_media("gpt-6.3-astra", messages, items)

    assert result[2]["content"][-1] == {
        "type": "input_video_reference",
        "file_id": "file_video_789",
        "execution": "server",
    }
    assert result[1] == items[1]
