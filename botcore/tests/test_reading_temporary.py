"""原帖临时摘要只能由同一人新取得的本篇奖励更新。"""

from datetime import timedelta
from itertools import count
from unittest.mock import Mock, patch

from django.db import transaction
from django.test import TestCase

from botcore.bot.transport import EphemeralReceipt, TelegramReplyRejected, TelegramTransport
from botcore.bot.updates import handle_update
from botcore.models import TelegramBotGroup, TelegramGroup, TelegramReadingArticle, TelegramReadingReward
from botcore.reading.temporary import _previews
from botcore.tests.test_reading_points import PointsFixture


class PrivateReadingTests(PointsFixture, TestCase):
    def setUp(self):
        super().setUp()
        _previews.clear()
        self.addCleanup(_previews.clear)
        self.ids = count(10)
        self.channel = TelegramGroup.objects.create(telegram_id=-1007111, group_type="channel")
        TelegramBotGroup.objects.create(bot=self.bot, group=self.channel, group_type="channel")
        self.article = TelegramReadingArticle.objects.create(
            bot=self.bot, channel=self.channel, tier="share", title="标题", summary="摘要", body="只发给本人",
            published_at=self.now, publication_via_inline=True, channel_message_id=6,
        )
        self.transport = Mock(spec=TelegramTransport, telegram_bot_id=self.bot.telegram_id)
        self.transport.is_channel_member.return_value = True
        self.transport.send_ephemeral_placeholder.return_value = 72
        self.transport.send_ephemeral_message.return_value = EphemeralReceipt(-1003937063115, 101, 71)
        self.edit = self.transport.edit_ephemeral_text

    def update(self, **event):
        return handle_update({"update_id": next(self.ids), **event}, self.transport, bot=self.bot)

    def tap(self, *, kind="lo", user=101):
        self.update(callback_query={
            "id": str(next(self.ids)), "data": f"{kind}:{self.article.pk}", "from": {"id": user},
            "chat_instance": "test", "inline_message_id": "original",
        })
        return self.transport.send_ephemeral_message.call_args.kwargs

    def share(self, user=101, card="share"):
        self.update(chosen_inline_result={
            "from": {"id": user}, "result_id": f"article:{self.article.pk}:supergroup", "inline_message_id": card,
        })

    def tearDown(self):
        self.transport.send_message.assert_not_called()
        self.transport.edit_message_text.assert_not_called()
        self.assertFalse(self.bot.update_receipts.exclude(pending_replies=[]).exists())
        super().tearDown()

    def test_tap_then_share_edits_only_verified_private_preview_after_commit(self):
        preview = self.tap()
        self.assertNotIn(self.article.body, preview["text"])
        self.assertFalse(preview["replace_original"])
        with self.captureOnCommitCallbacks(execute=True):
            self.share()
            self.edit.assert_not_called()
        self.edit.assert_called_once_with(-1003937063115, 101, 71, "标题\n\n只发给本人")
        self.transport.send_ephemeral_placeholder.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            self.share()
            self.share(card="repeat")
        self.edit.assert_called_once()
        self.assertEqual(TelegramReadingReward.objects.get().article_expires_at, self.now + timedelta(hours=6))
        self.assertTrue(self.tap()["replace_original"])
        self.assertNotIn(self.article.body, self.tap(user=202)["text"])

    def test_direct_share_checks_private_placeholder_before_body(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.share()
        self.transport.send_ephemeral_placeholder.assert_called_once_with(self.channel.telegram_id, 101, 6)
        self.edit.assert_called_once_with(self.channel.telegram_id, 101, 72, "标题\n\n只发给本人")

    def test_direct_rejection_preserves_reward_and_fallback(self):
        self.transport.send_ephemeral_placeholder.side_effect = TelegramReplyRejected(400)
        with self.captureOnCommitCallbacks(execute=True):
            self.share()
        self.edit.assert_not_called()
        self.assertIn(self.article.body, self.tap()["text"])

    def test_older_preview_wrong_recipient_and_forwarded_card_cannot_supply_receipt(self):
        self.tap(kind="lr")
        self.transport.send_ephemeral_message.return_value = EphemeralReceipt(self.channel.telegram_id, 202, 90)
        self.tap()
        with self.captureOnCommitCallbacks(execute=True):
            self.share()
        self.edit.assert_called_once_with(self.channel.telegram_id, 101, 72, "标题\n\n只发给本人")

    def test_unrelated_channel_receipt_for_same_reader_cannot_be_edited(self):
        self.transport.send_ephemeral_message.return_value = EphemeralReceipt(-1007007, 101, 94)
        self.tap()
        self.transport.send_ephemeral_placeholder.side_effect = TelegramReplyRejected(400)
        with self.captureOnCommitCallbacks(execute=True):
            self.share()
        self.edit.assert_not_called()
        self.assertIn(self.article.body, self.tap()["text"])

    def test_ordinary_post_requires_exact_channel_not_inline_callback_alias(self):
        for user, chat_id in ((101, -1003937063115), (202, self.channel.telegram_id)):
            self.transport.send_ephemeral_message.return_value = EphemeralReceipt(chat_id, user, 95)
            self.update(callback_query={
                "id": str(next(self.ids)), "data": f"lr:{self.article.pk}", "from": {"id": user},
                "chat_instance": "channel", "message": {
                    "message_id": 6, "chat": {"id": self.channel.telegram_id, "type": "channel"},
                },
            })
            self.transport.send_ephemeral_placeholder.side_effect = TelegramReplyRejected(400)
            with self.captureOnCommitCallbacks(execute=True):
                self.share(user, str(user))
        self.edit.assert_called_once_with(self.channel.telegram_id, 202, 95, "标题\n\n只发给本人")

    def test_expired_preview_cannot_be_reused(self):
        with patch("time.time", return_value=100):
            self.tap()
        with patch("time.time", return_value=281), self.captureOnCommitCallbacks(execute=True):
            self.share()
        self.edit.assert_called_once_with(self.channel.telegram_id, 101, 72, "标题\n\n只发给本人")

    def test_rollback_does_not_attempt_delivery(self):
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            self.share()
            transaction.set_rollback(True)
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.transport.is_channel_member.assert_not_called()
        self.edit.assert_not_called()

    def test_member_check_and_revalidation_after_network_wait(self):
        self.tap()
        self.transport.is_channel_member.return_value = False
        with self.captureOnCommitCallbacks(execute=True):
            self.share()
        self.transport.send_ephemeral_placeholder.assert_not_called()
        self.transport.is_channel_member.return_value = True

        def disable(*args):
            TelegramReadingArticle.objects.filter(pk=self.article.pk).update(enabled=False)
            return 73

        self.transport.send_ephemeral_placeholder.side_effect = disable
        with self.captureOnCommitCallbacks(execute=True):
            self.share(202, "second")
        self.transport.send_ephemeral_placeholder.assert_called_once()
        self.edit.assert_not_called()

    def test_long_body_rechecks_before_each_additional_page(self):
        self.article.body = "文" * 4096
        self.article.save()
        self.tap()
        self.edit.side_effect = lambda *args: TelegramReadingReward.objects.filter(
            scope_article_id=self.article.pk,
        ).update(article_expires_at=self.now)
        with self.captureOnCommitCallbacks(execute=True):
            self.share()
        self.edit.assert_called_once()
        self.assertEqual(len(self.edit.call_args.args[-1]), 4096)
        self.transport.send_ephemeral_placeholder.assert_not_called()
