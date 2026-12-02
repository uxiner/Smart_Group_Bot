"""Track edits at dispatcher ingress, before any database or permission wait."""
from __future__ import annotations

import logging
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from time import monotonic

from aiogram import BaseMiddleware

log = logging.getLogger(__name__)
_MAX_RECENT_EDITS = 4096
_RECENT_TTL = 3600
_Key = tuple[int, int]
_Rank = tuple[bool, float, int]


@dataclass(slots=True)
class _Active:
    latest: _Rank
    users: int = 0


_current: ContextVar[tuple[_Active, _Rank] | None] = ContextVar(
    "moderation_message_revision", default=None,
)


def is_current_message_revision() -> bool:
    scope = _current.get()
    if scope is None or scope[0].latest == scope[1]:
        return True
    log.info("discarded stale group moderation result after a newer edit")
    return False


class ModerationRevisionMiddleware(BaseMiddleware):
    def __init__(self) -> None:
        self.active: dict[_Key, _Active] = {}
        self.recent: OrderedDict[_Key, tuple[_Rank, float]] = OrderedDict()

    async def __call__(self, handler, event, data):
        edit = getattr(event, "edited_message", None)
        message = edit if edit is not None else getattr(event, "message", None)
        chat = getattr(message, "chat", None)
        if message is None or chat is None or chat.type not in ("group", "supergroup") or not message.message_id:
            return await handler(event, data)

        key = (chat.id, message.message_id)
        is_edit = edit is not None
        stamp = message.edit_date if is_edit else message.date
        event_time = stamp.timestamp() if isinstance(stamp, datetime) else float(stamp or 0)
        rank = (is_edit, event_time, event.update_id)
        recent = self.recent.get(key) if self.recent else None
        now = monotonic() if recent is not None or is_edit else 0.0
        active = self.active.get(key)
        if active is None:
            latest = max(rank, recent[0]) if recent is not None and recent[1] > now else rank
            active = self.active[key] = _Active(latest)
        else:
            active.latest = max(active.latest, rank)
        if is_edit:
            self.recent[key] = (active.latest, now + _RECENT_TTL)
            self.recent.move_to_end(key)
            while self.recent and (
                len(self.recent) > _MAX_RECENT_EDITS or next(iter(self.recent.values()))[1] <= now
            ):
                self.recent.popitem(last=False)
        active.users += 1
        token = _current.set((active, rank))
        try:
            return await handler(event, data)
        finally:
            _current.reset(token)
            active.users -= 1
            if not active.users:
                del self.active[key]