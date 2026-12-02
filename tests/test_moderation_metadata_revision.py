import asyncio
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest
from aiogram.types import Message, Update
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from bot.config import ModerationConfig
from bot.db.engine import init_db
from bot.db.models import ModerationRule
from bot.handlers import group
from bot.middlewares.moderation_revision import (
    ModerationRevisionMiddleware,
    is_current_message_revision,
)
from bot.services.moderation import ModerationService, ModerationVerdict
from bot.services.moderation_metadata import local_metadata_kwargs
from bot.middlewares.logging_mw import UpdateLogContextMiddleware
from bot.utils.logging_setup import get_log_context


def _update(update_id, *, edited=False, chat_id=-10001, **fields):
    now = 1767225600
    message = Message(
        message_id=10, date=now, edit_date=now if edited else None,
        chat={"id": chat_id, "type": "supergroup"}, text="Example", **fields,
    )
    return Update(update_id=update_id, **{"edited_message" if edited else "message": message})


def _rules(pattern, rule_type, scope="message"):
    return [ModerationRule(
        id=1, group_id=-10001, rule_type=rule_type, pattern=pattern,
        action="delete", enabled=True, scan_scope=scope,
    )]


def _session(rules):
    session = NS(execute=AsyncMock(), commit=AsyncMock(), no_autoflush=nullcontext())
    session.execute.return_value = NS(scalars=lambda: NS(all=lambda: rules))
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_type", ["keyword", "regex"])
async def test_hidden_link_and_button_match_only_existing_local_rules(rule_type):
    update = _update(10, entities=[{"type": "text_link", "offset": 0, "length": 7,
                                  "url": "https://example.invalid/flagged"}],
                     reply_markup={"inline_keyboard": [[{"text": "More", "url": "https://example.invalid/offer"}]]})
    message = update.message
    kwargs = local_metadata_kwargs(message)
    service = ModerationService(ModerationConfig())
    for pattern in ("flagged", "offer"):
        verdict = await service.evaluate(_session(_rules(pattern, rule_type)), -10001, message.text, **kwargs)
        assert verdict.violated and verdict.deterministic and verdict.match_source == "own"
    clean = await service.evaluate(_session(_rules("unrelated", rule_type)), -10001, message.text, **kwargs)
    assert not clean.violated and clean.conclusive


@pytest.mark.asyncio
async def test_hidden_only_does_not_trigger_sanctions_or_override_visible_matches():
    service = ModerationService(ModerationConfig())
    hidden = _rules("flagged", "keyword")[0]
    visible = _rules("visible", "keyword")[0]
    visible.id, visible.action = 2, "ban"
    for action in ("warn", "ban"):
        hidden.action = action
        result = await service.evaluate(_session([hidden]), -10001, "Example", local_metadata=("flagged",))
        assert not result.violated
    hidden.action = "delete"
    result = await service.evaluate(_session([hidden, visible]), -10001, "visible", local_metadata=("flagged",))
    assert result.violated and result.rule.id == 2 and result.rule.action == "ban"


def test_extraction_never_follows_quoted_fields_or_opaque_button_payloads():
    quote = _update(10, entities=[{"type": "text_link", "offset": 0, "length": 7,
                                  "url": "https://example.invalid/quoted"}]).message
    msg = _update(11, reply_to_message=quote, reply_markup={"inline_keyboard": [[
        {"text": "More", "callback_data": "opaque-private-value"},
    ]]}).message
    assert local_metadata_kwargs(msg) == {"local_metadata": ("More",)}


@pytest.mark.asyncio
async def test_stale_verdict_cannot_claim_after_waiting_for_db():
    middleware = ModerationRevisionMiddleware()
    entered, proceed = asyncio.Event(), asyncio.Event()
    session = NS(rollback=AsyncMock(), scalar=AsyncMock(return_value=None))

    async def writer(*_args):
        entered.set()
        await asyncio.wait_for(proceed.wait(), 3)

    async def review(_event, _data):
        return await group._claim_current_moderation_verdict(
            session, group_id=-10001, user_id=42,
            verdict=ModerationVerdict(violated=True, reason="test", rule=None, conclusive=True),
        )

    async def current(_event, _data):
        return is_current_message_revision()

    with patch.object(group, "acquire_group_settings_write_intent", writer), \
         patch.object(group, "is_group_authorized", AsyncMock(return_value=True)):
        original = asyncio.create_task(middleware(review, _update(10), {}))
        await asyncio.wait_for(entered.wait(), 3)
        assert await middleware(current, _update(11, edited=True, chat_id=-10002), {})
        assert await middleware(current, _update(12, edited=True), {})
        assert not await middleware(current, _update(11, edited=True), {})
        proceed.set()
        assert not await asyncio.wait_for(original, 3)
        assert session.rollback.await_count == 2
    assert not await middleware(current, _update(10), {})
    assert not middleware.active
    assert is_current_message_revision()


@pytest.mark.asyncio
async def test_edit_hidden_target_deletes_without_model_or_punishment():
    raw = _update(12, edited=True, entities=[{"type": "text_link", "offset": 0,
                  "length": 7, "url": "https://example.invalid/flagged"}]).edited_message
    message = NS(chat=raw.chat, message_id=raw.message_id, entities=raw.entities, delete=AsyncMock())
    assert await group._delete_edited_local_rule_violation(
        message, session=_session(_rules("flagged", "keyword")), text=raw.text,
        settings=NS(moderation=ModerationConfig(enabled=True)),
    )
    message.delete.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_edit_and_original_share_request_id_even_before_routing(caplog):
    from logging import INFO

    before = get_log_context()
    caplog.set_level(INFO, logger="bot.middlewares.logging_mw")

    async def rejected(_event, _data):
        return get_log_context()

    mw = UpdateLogContextMiddleware()
    original = await mw(rejected, _update(10), {})
    edited = await mw(rejected, _update(11, edited=True), {})
    assert edited["req_id"] == original["req_id"] == "-10001:10"
    assert edited["flow_id"] != original["flow_id"] and edited["update_id"] == "11"
    assert "received edited message" in caplog.text and "Example" not in caplog.text
    assert get_log_context() == before


@pytest.mark.asyncio
async def test_sqlalchemy_error_hides_bound_values(tmp_path):
    engine, sessions = await init_db(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    try:
        async with sessions() as session:
            with pytest.raises(DBAPIError) as raised:
                await session.execute(text("SELECT :marker FROM missing_table"), {"marker": "test-bound-value"})
        assert "parameters hidden" in str(raised.value)
        assert "test-bound-value" not in str(raised.value)
    finally:
        await engine.dispose()