import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest

from bot.handlers import group
from bot.services.join_verification import BanEnforcementResult
from bot.services.moderation import ModerationVerdict
from bot.services.update_completion import (
    UpdateCompletionReceipt,
    bind_update_completion,
    reset_update_completion,
)


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        super_admin_id=1,
        bot=SimpleNamespace(
            main_model="",
            decision_model="",
            compress_model="",
            moderation_model="",
            vision_model="",
            embed_model="",
            max_context_tokens=0,
            auto_delete_seconds=0,
        ),
        moderation=SimpleNamespace(enabled=True, warn_threshold=3),
        skill_sticker_file_ids="",
    )


def _message() -> SimpleNamespace:
    return SimpleNamespace(
        message_id=777,
        chat=SimpleNamespace(
            id=-10001,
            type="supergroup",
            title="test",
            ban=AsyncMock(),
        ),
        from_user=SimpleNamespace(
            id=42,
            is_bot=False,
            username="member",
            full_name="Member",
        ),
        sender_chat=None,
        text="ambiguous message",
        delete=AsyncMock(),
        bot=SimpleNamespace(
            me=AsyncMock(
                return_value=SimpleNamespace(username="selfbot", id=1)
            ),
            ban_chat_member=AsyncMock(return_value=True),
            get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member")),
        ),
    )


class GroupModerationConfidenceTests(unittest.IsolatedAsyncioTestCase):
    async def _run(
        self,
        moderation_service: SimpleNamespace,
        *,
        message: SimpleNamespace | None = None,
        msg_type: str = "text",
        settings: SimpleNamespace | None = None,
        **extra_patches,
    ):
        message = message or _message()
        session = SimpleNamespace(
            flush=AsyncMock(),
            commit=AsyncMock(),
            rollback=AsyncMock(),
            delete=AsyncMock(),
            execute=AsyncMock(return_value=SimpleNamespace(rowcount=1)),
        )
        message._test_session = session
        group_row = SimpleNamespace(settings={"mute_all_replies": True})

        async def enforce_ban(bot, group_id, user_id, *_args, **_kwargs):
            enforced = bool(await group.ban_member(bot, group_id, user_id))
            return BanEnforcementResult(
                final_banned=True if enforced else None,
                retryable=not enforced,
            )

        patches = [
            patch(
                "bot.handlers.group.ensure_group_authorized",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "bot.handlers.group._fresh_group_authorized_for_moderation",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "bot.handlers.group._claim_current_moderation_verdict",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "bot.handlers.group.lease_join_verification_for_unban",
                new=AsyncMock(
                    return_value=SimpleNamespace(
                        verification_id=9001,
                        lease_until=object(),
                    )
                ),
            ),
            patch(
                "bot.handlers.group.complete_leased_join_verification",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "bot.handlers.group.enforce_ban_with_policy_reconciliation_result",
                new=AsyncMock(side_effect=enforce_ban),
            ),
            patch(
                "bot.handlers.group._record_group_activity_cas",
                new=AsyncMock(return_value=group_row.settings),
            ),
            patch(
                "bot.handlers.group.extract_message_text",
                return_value=("ambiguous message", msg_type),
            ),
            patch(
                "bot.handlers.group._append_image_context",
                new=AsyncMock(return_value=("ambiguous message", "")),
            ),
            patch(
                "bot.handlers.group._build_reply_context_for_llm",
                new=AsyncMock(return_value=""),
            ),
            patch("bot.handlers.group._best_effort_commit", new=AsyncMock()),
            patch(
                "bot.handlers.group._is_user_admin_cached",
                new=AsyncMock(return_value=False),
            ),
            patch("bot.handlers.group.LLMService", return_value=object()),
            patch(
                "bot.handlers.group.ModerationService",
                return_value=moderation_service,
            ),
            # Default: no Mini App challenge is available, so a ban-rule hit
            # falls back to the counted-warning path.  Challenge tests override
            # this by patching the same target through extra_patches.
            patch(
                "bot.handlers.group.moderation_challenge_ready",
                return_value=False,
            ),
        ]
        patches.extend(extra_patches.values())
        with ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            await group.on_group_message(
                message,
                session=session,
                settings=settings or _settings(),
            )
        return message

    async def test_low_confidence_ban_rule_deletes_and_issues_challenge(self) -> None:
        rule = SimpleNamespace(
            id=15,
            action="ban",
            rule_type="llm",
            pattern="禁止广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="语义存在歧义",
            rule=rule,
            conclusive=True,
            confidence=0.7,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: False,
            record_violation=AsyncMock(
                return_value=SimpleNamespace(id=320, notice_sent_at=None)
            ),
        )
        begin = AsyncMock(return_value=True)

        message = await self._run(
            moderation,
            ready=patch("bot.handlers.group.moderation_challenge_ready", return_value=True),
            begin=patch("bot.handlers.group.begin_moderation_challenge", new=begin),
        )

        message.delete.assert_awaited_once()
        begin.assert_awaited_once()
        self.assertEqual(begin.await_args.kwargs["user_id"], 42)
        self.assertEqual(begin.await_args.kwargs["reason"], "语义存在歧义")
        self.assertEqual(begin.await_args.kwargs["rule_action"], "ban")
        self.assertEqual(begin.await_args.kwargs["violation_id"], 320)
        moderation.record_violation.assert_awaited_once()
        self.assertEqual(moderation.record_violation.await_args.args[4], "challenge")
        self.assertEqual(
            moderation.record_violation.await_args.kwargs["source_message_id"],
            777,
        )

    async def test_high_confidence_ban_rule_also_deletes_and_challenges(self) -> None:
        """A confident ad hit must mute+challenge on the first message.

        Confidence only decides whether the verdict is usable; it must not turn
        a first-offence advertisement into a silent warning.
        """
        rule = SimpleNamespace(
            id=17,
            action="ban",
            rule_type="llm",
            pattern="禁止广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="发布广告",
            rule=rule,
            conclusive=True,
            confidence=0.97,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: True,
            record_violation=AsyncMock(
                return_value=SimpleNamespace(id=330, notice_sent_at=None)
            ),
        )
        msg = _message()

        async def exempt_after_delete(**_kwargs):
            msg.delete.assert_awaited_once()
            moderation.record_violation.return_value.action_taken = "points_exempt"
            return True

        begin = AsyncMock(side_effect=exempt_after_delete)
        evidence = AsyncMock()

        message = await self._run(
            moderation,
            message=msg,
            ready=patch("bot.handlers.group.moderation_challenge_ready", return_value=True),
            begin=patch("bot.handlers.group.begin_moderation_challenge", new=begin),
            evidence=patch("bot.handlers.group._deliver_moderation_evidence", new=evidence),
        )

        message.delete.assert_awaited_once()
        begin.assert_awaited_once()
        self.assertEqual(begin.await_args.kwargs["user_id"], 42)
        self.assertEqual(begin.await_args.kwargs["rule_action"], "ban")
        self.assertEqual(begin.await_args.kwargs["violation_id"], 330)
        self.assertIn("已自动扣积分免质询", evidence.await_args.kwargs["evidence"].executed)
        moderation.record_violation.assert_awaited_once()
        self.assertEqual(moderation.record_violation.await_args.args[4], "challenge")

    async def test_marginal_verdict_not_confirmed_leaves_message_alone(self) -> None:
        """A flaky low-confidence hit must not cost the sender their rights.

        The same payload can score violated=0.70 once and pass on the next read
        (measured on a client-screenshot description), so a marginal ban-rule hit
        is re-read once and acted on only when the second verdict agrees.
        """
        rule = SimpleNamespace(id=18, action="ban", rule_type="llm", pattern="禁止广告")
        marginal = ModerationVerdict(
            violated=True,
            reason="疑似推广",
            rule=rule,
            conclusive=True,
            confidence=0.7,
        )
        clean = ModerationVerdict(
            violated=False,
            reason="",
            rule=None,
            conclusive=True,
            confidence=0.0,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(side_effect=[marginal, clean]),
            is_high_confidence=lambda _verdict: False,
            record_violation=AsyncMock(
                return_value=SimpleNamespace(id=340, notice_sent_at=None)
            ),
        )
        begin = AsyncMock(return_value=True)
        message = await self._run(
            moderation,
            ready=patch("bot.handlers.group.moderation_challenge_ready", return_value=True),
            begin=patch("bot.handlers.group.begin_moderation_challenge", new=begin),
        )
        self.assertEqual(moderation.evaluate.await_count, 2)
        message.delete.assert_not_awaited()
        begin.assert_not_awaited()
        moderation.record_violation.assert_not_awaited()

    async def test_marginal_verdict_confirmed_twice_still_challenges(self) -> None:
        """Two agreeing verdicts are conclusive enough to act on."""
        rule = SimpleNamespace(id=19, action="ban", rule_type="llm", pattern="禁止广告")
        marginal = ModerationVerdict(
            violated=True,
            reason="疑似推广",
            rule=rule,
            conclusive=True,
            confidence=0.7,
        )
        confirmed = ModerationVerdict(
            violated=True,
            reason="确认推销",
            rule=rule,
            conclusive=True,
            confidence=0.88,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(side_effect=[marginal, confirmed]),
            is_high_confidence=lambda _verdict: False,
            record_violation=AsyncMock(
                return_value=SimpleNamespace(id=341, notice_sent_at=None)
            ),
        )
        begin = AsyncMock(return_value=True)
        message = await self._run(
            moderation,
            ready=patch("bot.handlers.group.moderation_challenge_ready", return_value=True),
            begin=patch("bot.handlers.group.begin_moderation_challenge", new=begin),
        )
        self.assertEqual(moderation.evaluate.await_count, 2)
        message.delete.assert_awaited_once()
        begin.assert_awaited_once()

    async def test_high_confidence_hit_is_not_re_read(self) -> None:
        """Only marginal verdicts pay for the confirmation call."""
        rule = SimpleNamespace(id=20, action="ban", rule_type="regex", pattern="禁止广告")
        verdict = ModerationVerdict(
            violated=True,
            reason="命中正则规则",
            rule=rule,
            conclusive=True,
            confidence=1.0,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: True,
            record_violation=AsyncMock(
                return_value=SimpleNamespace(id=342, notice_sent_at=None)
            ),
        )
        begin = AsyncMock(return_value=True)
        await self._run(
            moderation,
            ready=patch("bot.handlers.group.moderation_challenge_ready", return_value=True),
            begin=patch("bot.handlers.group.begin_moderation_challenge", new=begin),
        )
        self.assertEqual(moderation.evaluate.await_count, 1)
        begin.assert_awaited_once()

    async def test_failed_challenge_releases_source_key_for_ban_fallback(self) -> None:
        rule = SimpleNamespace(
            id=16,
            action="ban",
            rule_type="llm",
            pattern="禁止广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="语义存在歧义",
            rule=rule,
            conclusive=True,
            confidence=0.7,
        )
        provisional = SimpleNamespace(id=325, notice_sent_at=None)
        final = SimpleNamespace(id=326, notice_sent_at=None)
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: False,
            add_warning=AsyncMock(return_value=(2, False)),
            record_violation=AsyncMock(side_effect=[provisional, final]),
        )
        begin = AsyncMock(return_value=False)
        answer = AsyncMock()

        message = await self._run(
            moderation,
            ready=patch(
                "bot.handlers.group.moderation_challenge_ready",
                return_value=True,
            ),
            begin=patch(
                "bot.handlers.group.begin_moderation_challenge",
                new=begin,
            ),
            answer=patch(
                "bot.handlers.group.answer_with_auto_delete",
                new=answer,
            ),
        )

        self.assertEqual(
            [call.args[4] for call in moderation.record_violation.await_args_list],
            ["challenge", "ban_warning"],
        )
        message._test_session.delete.assert_awaited_once_with(provisional)
        answer.assert_awaited_once()

    async def test_low_confidence_delete_rule_never_starts_challenge_or_ban(self) -> None:
        rule = SimpleNamespace(
            id=17,
            action="delete",
            rule_type="llm",
            pattern="禁止广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="疑似广告",
            rule=rule,
            conclusive=True,
            confidence=0.7,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: False,
            record_violation=AsyncMock(
                return_value=SimpleNamespace(id=327, notice_sent_at=None)
            ),
        )
        begin = AsyncMock(return_value=True)
        answer = AsyncMock()

        message = await self._run(
            moderation,
            ready=patch(
                "bot.handlers.group.moderation_challenge_ready",
                return_value=True,
            ),
            begin=patch(
                "bot.handlers.group.begin_moderation_challenge",
                new=begin,
            ),
            answer=patch(
                "bot.handlers.group.answer_with_auto_delete",
                new=answer,
            ),
        )

        begin.assert_not_awaited()
        message.delete.assert_awaited_once()
        message.bot.ban_chat_member.assert_not_awaited()
        message.chat.ban.assert_not_awaited()
        self.assertEqual(moderation.record_violation.await_args.args[4], "delete")
        answer.assert_awaited_once()

    async def test_low_confidence_warn_rule_never_starts_challenge_or_ban(self) -> None:
        rule = SimpleNamespace(
            id=18,
            action="warn",
            rule_type="llm",
            pattern="禁止刷屏",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="疑似刷屏",
            rule=rule,
            conclusive=True,
            confidence=0.7,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: False,
            record_violation=AsyncMock(
                return_value=SimpleNamespace(id=328, notice_sent_at=None)
            ),
        )
        begin = AsyncMock(return_value=True)
        answer = AsyncMock()

        message = await self._run(
            moderation,
            ready=patch(
                "bot.handlers.group.moderation_challenge_ready",
                return_value=True,
            ),
            begin=patch(
                "bot.handlers.group.begin_moderation_challenge",
                new=begin,
            ),
            answer=patch(
                "bot.handlers.group.answer_with_auto_delete",
                new=answer,
            ),
        )

        begin.assert_not_awaited()
        message.delete.assert_not_awaited()
        message.bot.ban_chat_member.assert_not_awaited()
        message.chat.ban.assert_not_awaited()
        self.assertEqual(moderation.record_violation.await_args.args[4], "warn")
        answer.assert_awaited_once()

    async def test_deauthorization_during_verdict_suppresses_terminal_action(self) -> None:
        verdict = ModerationVerdict(
            violated=True,
            reason="明确违规",
            rule=None,
            conclusive=True,
            confidence=0.99,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: True,
            record_violation=AsyncMock(),
        )
        fresh = AsyncMock(side_effect=[True, False])
        answer = AsyncMock()

        message = await self._run(
            moderation,
            fresh=patch(
                "bot.handlers.group._fresh_group_authorized_for_moderation",
                new=fresh,
            ),
            answer=patch("bot.handlers.group.answer_with_auto_delete", new=answer),
        )

        self.assertEqual(fresh.await_count, 2)
        moderation.record_violation.assert_not_awaited()
        message.delete.assert_not_awaited()
        message.chat.ban.assert_not_awaited()
        answer.assert_not_awaited()

    async def test_high_confidence_uses_existing_rule_action(self) -> None:
        verdict = ModerationVerdict(
            violated=True,
            reason="明确违规",
            rule=None,
            conclusive=True,
            confidence=0.95,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: True,
            record_violation=AsyncMock(return_value=SimpleNamespace(id=321)),
        )
        begin = AsyncMock(return_value=True)
        answer = AsyncMock()

        message = await self._run(
            moderation,
            begin=patch("bot.handlers.group.begin_moderation_challenge", new=begin),
            answer=patch("bot.handlers.group.answer_with_auto_delete", new=answer),
        )

        message.delete.assert_not_awaited()
        begin.assert_not_awaited()
        moderation.record_violation.assert_awaited_once()
        self.assertEqual(moderation.record_violation.await_args.args[4], "warn")
        answer.assert_awaited_once()
        message._test_session.flush.assert_awaited_once()
        self.assertEqual(message._test_session.commit.await_count, 3)
        self.assertEqual(
            moderation.record_violation.await_args.kwargs["source_message_id"],
            777,
        )
        keyboard = answer.await_args.kwargs["reply_markup"]
        self.assertEqual(
            [button.callback_data for button in keyboard.inline_keyboard[0]],
            ["mact:ban:321", "mact:undo:321", "mact:exempt:321"],
        )

    async def test_warn_retry_reuses_source_event_and_sends_notice_once(self) -> None:
        verdict = ModerationVerdict(
            violated=True,
            reason="明确违规",
            rule=None,
            conclusive=True,
            confidence=0.95,
        )
        violation = SimpleNamespace(id=322, notice_sent_at=None)
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: True,
            record_violation=AsyncMock(return_value=violation),
        )
        answer = AsyncMock()
        message = _message()

        for _ in range(2):
            await self._run(
                moderation,
                message=message,
                answer=patch(
                    "bot.handlers.group.answer_with_auto_delete",
                    new=answer,
                ),
            )

        self.assertEqual(answer.await_count, 1)
        self.assertEqual(moderation.record_violation.await_count, 2)
        for call in moderation.record_violation.await_args_list:
            self.assertEqual(call.kwargs["source_message_id"], 777)
        self.assertIsNotNone(violation.notice_sent_at)

    async def test_delete_action_persists_source_message_id(self) -> None:
        rule = SimpleNamespace(
            id=12,
            action="delete",
            rule_type="llm",
            pattern="禁止广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="广告",
            rule=rule,
            conclusive=True,
            confidence=0.95,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: True,
            record_violation=AsyncMock(
                return_value=SimpleNamespace(id=323, notice_sent_at=None)
            ),
        )
        answer = AsyncMock()

        message = await self._run(
            moderation,
            answer=patch("bot.handlers.group.answer_with_auto_delete", new=answer),
        )

        self.assertEqual(
            moderation.record_violation.await_args.kwargs["source_message_id"],
            777,
        )
        message.delete.assert_awaited_once()
        answer.assert_awaited_once()

    async def test_sender_chat_ban_retry_is_idempotent(self) -> None:
        rule = SimpleNamespace(
            id=13,
            action="ban",
            rule_type="llm",
            pattern="禁止频道广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="频道广告",
            rule=rule,
            conclusive=True,
            confidence=0.7,
        )
        violation = SimpleNamespace(id=324, notice_sent_at=None)
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: False,
            record_violation=AsyncMock(return_value=violation),
        )
        answer = AsyncMock()
        message = _message()
        message.sender_chat = SimpleNamespace(
            id=-1009876543210,
            username="channel",
            title="Channel",
        )
        message.from_user.is_bot = True
        message.chat.ban_sender_chat = AsyncMock(return_value=True)

        for _ in range(2):
            await self._run(
                moderation,
                message=message,
                answer=patch(
                    "bot.handlers.group.answer_with_auto_delete",
                    new=answer,
                ),
            )

        message.chat.ban_sender_chat.assert_awaited_once_with(-1009876543210)
        self.assertEqual(answer.await_count, 1)
        for call in moderation.record_violation.await_args_list:
            self.assertEqual(call.kwargs["source_message_id"], 777)

    async def test_sender_chat_rights_rejection_does_not_retry_update(self) -> None:
        rule = SimpleNamespace(
            id=14,
            action="ban",
            rule_type="llm",
            pattern="禁止频道广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="频道广告",
            rule=rule,
            conclusive=True,
            confidence=0.7,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: False,
            record_violation=AsyncMock(
                return_value=SimpleNamespace(id=325, notice_sent_at=None)
            ),
        )
        message = _message()
        message.sender_chat = SimpleNamespace(
            id=-1009876543211,
            username="channel",
            title="Channel",
        )
        message.from_user.is_bot = True
        message.chat.ban_sender_chat = AsyncMock(
            side_effect=TelegramBadRequest(
                method=SimpleNamespace(),
                message="Bad Request: not enough rights to ban sender chat",
            )
        )
        receipt = UpdateCompletionReceipt()
        token = bind_update_completion(receipt)
        try:
            await self._run(
                moderation,
                message=message,
                answer=patch(
                    "bot.handlers.group.answer_with_auto_delete",
                    new=AsyncMock(),
                ),
            )
        finally:
            reset_update_completion(token)

        message.chat.ban_sender_chat.assert_awaited_once_with(-1009876543211)
        self.assertFalse(receipt.deferred)

    async def test_super_admin_is_automatically_exempt_from_moderation(self) -> None:
        """最高管理员（super admin）完全豁免，D 节也不动他。"""

        message = _message()
        message.from_user.id = 1
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(),
        )

        await self._run(moderation, message=message)

        message.delete.assert_not_awaited()
        moderation.is_user_exempt.assert_not_awaited()
        moderation.evaluate.assert_not_awaited()

    async def test_tg_admin_is_exempt_when_admin_moderation_disabled(self) -> None:
        """关闭 moderation.admin_moderation_enabled 即回到群管理员的整段跳过。"""

        message = _message()
        message.from_user.id = 42
        settings = _settings()
        settings.moderation.admin_moderation_enabled = False
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(),
        )

        await self._run(
            moderation,
            message=message,
            settings=settings,
            admin=patch(
                "bot.handlers.group._is_user_admin_cached",
                new=AsyncMock(return_value=True),
            ),
        )

        moderation.is_user_exempt.assert_not_awaited()
        moderation.evaluate.assert_not_awaited()

    async def test_human_video_caption_is_moderated_before_media_bypass(self) -> None:
        verdict = ModerationVerdict(
            violated=False,
            reason="",
            rule=None,
            conclusive=True,
            confidence=0.0,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
        )

        await self._run(moderation, msg_type="video_caption")

        moderation.is_user_exempt.assert_awaited_once()
        moderation.evaluate.assert_awaited_once()

    async def test_counted_ban_policy_warning_uses_durable_event_state(self) -> None:
        rule = SimpleNamespace(
            id=9,
            action="ban",
            rule_type="llm",
            pattern="禁止广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="广告",
            rule=rule,
            conclusive=True,
            confidence=0.99,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: True,
            add_warning=AsyncMock(return_value=(2, False)),
            record_violation=AsyncMock(return_value=SimpleNamespace(id=654)),
        )
        answer = AsyncMock()

        message = await self._run(
            moderation,
            answer=patch("bot.handlers.group.answer_with_auto_delete", new=answer),
        )

        self.assertEqual(moderation.record_violation.await_args.args[4], "ban_warning")
        self.assertEqual(
            moderation.record_violation.await_args.kwargs["source_message_id"],
            777,
        )
        message.chat.ban.assert_not_awaited()
        keyboard = answer.await_args.kwargs["reply_markup"]
        self.assertEqual(keyboard.inline_keyboard[0][1].callback_data, "mact:undo:654")

    async def test_auto_ban_uses_applied_event_state(self) -> None:
        rule = SimpleNamespace(
            id=10,
            action="ban",
            rule_type="llm",
            pattern="禁止广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="广告",
            rule=rule,
            conclusive=True,
            confidence=0.99,
        )
        violation_event = SimpleNamespace(id=655)
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: True,
            add_warning=AsyncMock(return_value=(3, True)),
            record_violation=AsyncMock(return_value=violation_event),
        )
        answer = AsyncMock()

        message = await self._run(
            moderation,
            answer=patch("bot.handlers.group.answer_with_auto_delete", new=answer),
        )

        self.assertEqual(moderation.record_violation.await_args.args[4], "ban_warning")
        self.assertEqual(violation_event.action_taken, "ban_applied")
        message.bot.ban_chat_member.assert_awaited_once_with(
            -10001,
            42,
            revoke_messages=True,
        )
        self.assertEqual(
            answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
            "mact:ban:655",
        )

    async def test_ambiguous_auto_ban_retains_durable_policy_for_retry(self) -> None:
        rule = SimpleNamespace(
            id=11,
            action="ban",
            rule_type="llm",
            pattern="禁止广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="广告",
            rule=rule,
            conclusive=True,
            confidence=0.99,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: True,
            add_warning=AsyncMock(return_value=(3, True)),
            record_violation=AsyncMock(return_value=SimpleNamespace(id=656)),
        )
        answer = AsyncMock()

        failed_message = _message()
        failed_message.bot.ban_chat_member.return_value = False
        receipt = UpdateCompletionReceipt()
        token = bind_update_completion(receipt)
        try:
            message = await self._run(
                moderation,
                message=failed_message,
                answer=patch(
                    "bot.handlers.group.answer_with_auto_delete",
                    new=answer,
                ),
            )
        finally:
            reset_update_completion(token)

        # 审核现在会为"群内上下文"读一次归档（只读，见 bot/services/moderation_context.py），
        # 再加上每周活跃激励的日累计一次 UPSERT（bot/services/activity.py：这条消息是
        # 合格发言，且本用例没给 session_factory，走的是"直接用当前 session"的兼容分支）。
        # 真正的不变量是下面这条：边缘判定不会多写一次持久化策略。
        self.assertEqual(message._test_session.execute.await_count, 2)
        self.assertEqual(message._test_session.commit.await_count, 4)
        message.bot.ban_chat_member.assert_awaited_once_with(
            -10001,
            42,
            revoke_messages=True,
        )
        self.assertIn("封禁结果未确认", answer.await_args.args[1])
        self.assertTrue(receipt.deferred)
        self.assertFalse(await receipt.wait())

    async def test_newer_release_policy_does_not_retry_old_auto_ban(self) -> None:
        rule = SimpleNamespace(
            id=12,
            action="ban",
            rule_type="llm",
            pattern="禁止广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="广告",
            rule=rule,
            conclusive=True,
            confidence=0.99,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: True,
            add_warning=AsyncMock(return_value=(3, True)),
            record_violation=AsyncMock(return_value=SimpleNamespace(id=657)),
        )
        answer = AsyncMock()
        receipt = UpdateCompletionReceipt()
        token = bind_update_completion(receipt)
        try:
            await self._run(
                moderation,
                answer=patch(
                    "bot.handlers.group.answer_with_auto_delete",
                    new=answer,
                ),
                released=patch(
                    "bot.handlers.group.enforce_ban_with_policy_reconciliation_result",
                    new=AsyncMock(
                        return_value=BanEnforcementResult(final_banned=False)
                    ),
                ),
            )
        finally:
            reset_update_completion(token)

        self.assertFalse(receipt.deferred)
        self.assertNotIn("封禁结果未确认", answer.await_args.args[1])

    async def test_invalid_confidence_never_falls_back_to_direct_action(self) -> None:
        rule = SimpleNamespace(
            id=19,
            action="delete",
            rule_type="llm",
            pattern="禁止广告",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="格式不完整",
            rule=rule,
            conclusive=False,
            confidence=0.0,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: False,
            record_violation=AsyncMock(),
        )
        begin = AsyncMock(return_value=False)

        message = await self._run(
            moderation,
            ready=patch("bot.handlers.group.moderation_challenge_ready", return_value=True),
            begin=patch("bot.handlers.group.begin_moderation_challenge", new=begin),
        )

        message.delete.assert_not_awaited()
        begin.assert_not_awaited()
        moderation.record_violation.assert_not_awaited()

    async def test_llm_verdict_forwards_its_real_confidence_to_the_violation_row(
        self,
    ) -> None:
        """落库的置信度必须是这次判定的值，方便之后评估高置信阈值。

        这里钉住的是"处理器把 verdict.confidence 原样交给 record_violation"，
        不是"某个写死的数字"。
        """

        rule = SimpleNamespace(
            id=21,
            action="warn",
            rule_type="llm",
            pattern="禁止刷屏",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="疑似刷屏",
            rule=rule,
            conclusive=True,
            confidence=0.72,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: False,
            record_violation=AsyncMock(
                return_value=SimpleNamespace(id=350, notice_sent_at=None)
            ),
        )
        answer = AsyncMock()

        await self._run(
            moderation,
            answer=patch(
                "bot.handlers.group.answer_with_auto_delete",
                new=answer,
            ),
        )

        moderation.record_violation.assert_awaited_once()
        self.assertEqual(moderation.record_violation.await_args.args[4], "warn")
        self.assertAlmostEqual(
            moderation.record_violation.await_args.kwargs["confidence"],
            0.72,
        )

    async def test_deterministic_regex_hit_forwards_null_confidence(self) -> None:
        """正则命中没有模型置信度：落库写 NULL，而阈值判定照旧按 1.0 走。

        ``evaluate`` 给本地正则规则填 confidence=1.0（确定性命中），处理器把它
        当高置信使用；但落库值必须是 None——拿 1.0 冒充会把置信度分布拉高。
        """

        rule = SimpleNamespace(
            id=22,
            action="warn",
            rule_type="regex",
            pattern="加我.*白名单",
        )
        verdict = ModerationVerdict(
            violated=True,
            reason="命中正则规则",
            rule=rule,
            conclusive=True,
            confidence=1.0,
            deterministic=True,
        )
        moderation = SimpleNamespace(
            is_user_exempt=AsyncMock(return_value=False),
            evaluate=AsyncMock(return_value=verdict),
            is_high_confidence=lambda _verdict: True,
            record_violation=AsyncMock(
                return_value=SimpleNamespace(id=351, notice_sent_at=None)
            ),
        )
        begin = AsyncMock(return_value=True)
        answer = AsyncMock()

        message = await self._run(
            moderation,
            ready=patch(
                "bot.handlers.group.moderation_challenge_ready",
                return_value=True,
            ),
            begin=patch(
                "bot.handlers.group.begin_moderation_challenge",
                new=begin,
            ),
            answer=patch(
                "bot.handlers.group.answer_with_auto_delete",
                new=answer,
            ),
        )

        moderation.record_violation.assert_awaited_once()
        self.assertEqual(moderation.record_violation.await_args.args[4], "warn")
        self.assertIsNone(moderation.record_violation.await_args.kwargs["confidence"])
        # 决策不变：正则命中的 warn 规则既不质询也不封禁，只发警告。
        begin.assert_not_awaited()
        message.chat.ban.assert_not_awaited()
        message.bot.ban_chat_member.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
