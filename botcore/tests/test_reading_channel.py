"""本地模拟两位读者从频道选择目标、发送卡片和阅读的完整 Bot API 请求。"""

import json
from datetime import timedelta
from itertools import count
from unittest.mock import patch

from django.test import TestCase

from botcore.bot.transport import TelegramBotAPITransport, TelegramReplyRejected
from botcore.bot.updates import handle_update
from botcore.models import (
    TelegramBotGroup, TelegramGroup, TelegramReadingArticle, TelegramReadingReward,
    TelegramReadingShareCard,
)
from botcore.reading.services import article_reply_markup
from botcore.tests.test_reading_points import PointsFixture
from botcore.tron.telegram_message import telegram_text_length


class ChannelReadingTests(PointsFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.ids = count(1)
        channel = TelegramGroup.objects.create(telegram_id=-1007101, group_type="channel")
        TelegramBotGroup.objects.create(bot=self.bot, group=channel, group_type="channel")
        self.article = TelegramReadingArticle.objects.create(
            bot=self.bot, channel=channel, tier="share", title="频道文章", summary="公开摘要", body="仅分享者可见",
        )
        self.transport = TelegramBotAPITransport("7001:synthetic")
        self.api = self.enterContext(patch.object(self.transport, "_request"))
        [[share, read]] = article_reply_markup(self.article, channel_post=True)["inline_keyboard"]
        self.share = share["callback_data"]
        self.read = read["callback_data"]

    def _update(self, **incoming):
        self.api.reset_mock()
        handle_update({"update_id": next(self.ids), **incoming}, self.transport, bot=self.bot)
        return [item.args for item in self.api.call_args_list]

    def _tap(self, data, user=101, *, rejected=False):
        query_id = str(next(self.ids))
        outgoing = self._update(callback_query={
            "id": query_id, "data": data, "from": {"id": user}, "chat_instance": "channel",
            "message": {"message_id": 4, "chat": {"id": self.article.channel.telegram_id, "type": "channel"}},
        })
        self.assertEqual([method for method, _ in outgoing], ["sendMessage", "answerCallbackQuery"])
        payload = outgoing[0][1]
        self.assertNotIn("chat_id", payload)
        parameters = {"callback_query_id": query_id}
        if data == self.read and self.article.body in payload["text"]:
            parameters["replace_callback_query_message"] = True
        self.assertEqual(json.loads(payload["ephemeral_message_parameters"]), parameters)
        expected = {"callback_query_id": query_id}
        if rejected:
            expected["text"] = "如未显示临时消息，请回到原帖重新点击。"
        self.assertEqual(outgoing[1][1], expected)
        return payload["text"], json.loads(payload.get("reply_markup", "{}")).get("inline_keyboard", [])

    def _choose(self):
        text, [[button]] = self._tap(self.share)
        self.assertNotIn(self.article.body, text)
        chooser = button["switch_inline_query_chosen_chat"]
        [(method, result)] = self._update(inline_query={
            "id": "preview", "from": {"id": 101}, "chat_type": "supergroup", "query": chooser["query"],
        })
        self.assertEqual(method, "answerInlineQuery")
        [card] = json.loads(result["results"])
        self.assertNotIn(self.article.body, str(card))
        return card["id"]

    def _send(self, result, user=101):
        self.assertEqual(self._update(chosen_inline_result={
            "from": {"id": user}, "result_id": result, "inline_message_id": f"sent-card-{user}",
        }), [])

    def test_cancel_then_send_unlocks_only_sender_without_start_or_card_click(self):
        self._choose()
        self.assertFalse(TelegramReadingShareCard.objects.exists())
        for reader in (101, 202):
            self.assertNotIn(self.article.body, self._tap(self.read, reader)[0])
        self.assertFalse(TelegramReadingReward.objects.exists())
        self._send(self._choose())
        self.assertEqual(TelegramReadingReward.objects.get().article_expires_at, self.now + timedelta(hours=6))
        self.assertIn(self.article.body, self._tap(self.read)[0])
        self.assertNotIn(self.article.body, self._tap(self.read, 202)[0])
        self.assertFalse(self.bot.update_receipts.exclude(pending_replies=[]).exists())

    def test_removing_source_after_preview_blocks_send_read_and_new_preview(self):
        result = self._choose()
        TelegramBotGroup.objects.filter(bot=self.bot, group=self.article.channel).delete()
        self._send(result)
        self.assertFalse(TelegramReadingShareCard.objects.exists())
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.assertNotIn(self.article.body, self._tap(self.read)[0])
        [(method, payload)] = self._update(inline_query={
            "id": "unbound", "from": {"id": 101}, "chat_type": "group", "query": str(self.article.pk),
        })
        self.assertEqual(method, "answerInlineQuery")
        self.assertEqual(json.loads(payload["results"]), [])

    def test_bot_account_cannot_preview_or_claim_a_card(self):
        sender = {"id": 303, "is_bot": True}
        [(_, payload)] = self._update(inline_query={
            "id": "robot", "from": sender, "chat_type": "group", "query": str(self.article.pk),
        })
        self.assertEqual(json.loads(payload["results"]), [])
        self._update(chosen_inline_result={
            "from": sender, "result_id": self._choose(), "inline_message_id": "robot-card",
        })
        self.assertFalse(TelegramReadingShareCard.objects.exists())
        self.assertFalse(TelegramReadingReward.objects.exists())

    def test_long_article_rechecks_reader_expiry_and_version_for_each_page(self):
        self.article.body = "🌊" * 4096
        self.article.save(update_fields=["body"])
        self._send(self._choose())
        first, [[button]] = self._tap(self.read)
        second, [[last]] = self._tap(button["callback_data"])
        third, buttons = self._tap(last["callback_data"])
        self.assertFalse(buttons)
        self.assertEqual(first + second + third, f"{self.article.title}\n\n{self.article.body}")
        for text in [first, second, third]:
            self.assertLessEqual(telegram_text_length(text), 4096)
        data = button["callback_data"]
        self.assertLessEqual(len(data.encode()), 64)
        self.assertNotIn("🌊", self._tap(data, 202)[0])
        self.clock.return_value += timedelta(hours=6)
        self.assertNotIn("🌊", self._tap(data)[0])
        self.clock.return_value = self.now + timedelta(seconds=1)
        self.article.save(update_fields=["updated_at"])
        self.assertIn("已变更", self._tap(data)[0])

    def test_next_page_is_bound_to_reader_and_page_even_when_both_have_access(self):
        self.article.body = "🌊" * 4096
        self.article.save(update_fields=["body"])
        result = self._choose()
        self._send(result)
        self._send(result, 202)
        self.assertEqual(TelegramReadingReward.objects.count(), 2)
        self.assertNotIn("🌊", self._tap(f"lp:{self.article.pk}:1:" + "0" * 32)[0])
        _, [[button]] = self._tap(self.read)
        data = button["callback_data"]
        self.assertNotIn("🌊", self._tap(f"lp:{self.article.pk}:2:{data.rsplit(':', 1)[1]}", 101)[0])
        self.assertNotIn("🌊", self._tap(data, 202)[0])
        self.assertIn("🌊", self._tap(data, 101)[0])
        _, [[own]] = self._tap(self.read, 202)
        self.assertIn("🌊", self._tap(own["callback_data"], 202)[0])

    def test_rejected_ephemeral_acknowledges_callback_without_private_or_public_fallback(self):
        self._send(self._choose())
        self.api.side_effect = [TelegramReplyRejected(400), True]
        with self.assertLogs("botcore.services.telegram", level="ERROR"):
            self._tap(self.read, rejected=True)
        self.assertFalse(self.bot.update_receipts.exclude(pending_replies=[]).exists())

    def test_timed_out_read_stops_retrying_at_window_end_and_fresh_tap_works(self):
        self._send(self._choose())
        update = {"update_id": next(self.ids), "callback_query": {
            "id": "old", "data": self.read, "from": {"id": 101}, "chat_instance": "channel",
            "message": {"message_id": 4, "chat": {"id": self.article.channel.telegram_id, "type": "channel"}},
        }}
        self.api.side_effect = [TimeoutError(), True]
        with self.assertRaises(TimeoutError):
            handle_update(update, self.transport, bot=self.bot)
        self.assertIn("重新点击", self.api.call_args.args[1]["text"])
        self.api.reset_mock(side_effect=True)
        self.clock.return_value += timedelta(seconds=15)
        self.assertEqual(handle_update(update, self.transport, bot=self.bot).replies_sent, 0)
        self.api.assert_called_once()
        method, answer = self.api.call_args.args
        self.assertEqual(method, "answerCallbackQuery")
        self.assertEqual(answer["callback_query_id"], "old")
        self.assertNotIn(self.article.body, str(answer))
        self.assertFalse(self.bot.update_receipts.exclude(pending_replies=[]).exists())
        self.assertIn(self.article.body, self._tap(self.read)[0])
        self.assertEqual(TelegramReadingReward.objects.count(), 1)

    def test_upgrade_keeps_pending_body_version_and_never_retries_in_private(self):
        self._send(self._choose())
        update_id = next(self.ids)
        self.bot.update_receipts.create(telegram_bot_id=7001, update_id=update_id, pending_replies=[{
            "chat_id": 101, "text": "", "reply_markup": None, "reading_part": {
                "article": self.article.pk, "channel": self.article.channel_id,
                "tier": "share", "version": self.article.updated_at.isoformat(), "index": 0,
            },
        }])
        self.clock.return_value += timedelta(seconds=1)
        self.article.save(update_fields=["updated_at"])
        self.api.reset_mock()
        handle_update({"update_id": update_id, "callback_query": {
            "id": "original", "data": self.read, "from": {"id": 101}, "chat_instance": "channel",
            "message": {"message_id": 4, "chat": {"id": self.article.channel.telegram_id, "type": "channel"}},
        }}, self.transport, bot=self.bot)
        [sent, answered] = self.api.call_args_list
        self.assertEqual(answered.args[0], "answerCallbackQuery")
        payload = sent.args[1]
        self.assertNotIn("chat_id", payload)
        self.assertIn("已变更", payload["text"])
        self.assertEqual(json.loads(payload["ephemeral_message_parameters"]), {"callback_query_id": "original"})
