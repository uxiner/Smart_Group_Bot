"""Local-only moderation evidence supplied by Telegram for this message."""
from __future__ import annotations

from itertools import islice
from typing import NotRequired, TypedDict


class _MetadataKwargs(TypedDict):
    local_metadata: NotRequired[tuple[str, ...]]


def local_metadata_kwargs(message: object) -> _MetadataKwargs:
    values: dict[str, None] = {}

    def add(value: object) -> None:
        if isinstance(value, str) and value and len(values) < 32:
            values.setdefault(value[:2048], None)

    for field in ("entities", "caption_entities"):
        entities = getattr(message, field, None)
        if isinstance(entities, (list, tuple)):
            for entity in islice(entities, 128):
                if getattr(entity, "type", None) == "text_link":
                    add(getattr(entity, "url", None))

    keyboard = getattr(getattr(message, "reply_markup", None), "inline_keyboard", None)
    if isinstance(keyboard, (list, tuple)):
        buttons = (button for row in islice(keyboard, 32) if isinstance(row, (list, tuple)) for button in row)
        for button in islice(buttons, 32):
            add(getattr(button, "text", None))
            add(getattr(button, "url", None))
            for field, attr in (("login_url", "url"), ("web_app", "url"), ("copy_text", "text")):
                add(getattr(getattr(button, field, None), attr, None))
    return {"local_metadata": tuple(values)} if values else {}