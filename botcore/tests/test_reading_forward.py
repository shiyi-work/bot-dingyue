"""指定群原生转发只解锁发送者转发的频道原帖，所有回复均经假传输。"""

from datetime import timedelta
from itertools import count
from unittest.mock import patch

from django.test import TestCase

from botcore.models import (
    ModuleSwitch,
    TelegramBot,
    TelegramBotGroup,
    TelegramGroup,
    TelegramReadingAccess,
    TelegramReadingArticle,
    TelegramReadingReward,
    TelegramReadingSettings,
    TelegramReadingShareCard,
)
from botcore.reading.services import PublicationConflict, article_reply_markup, inline_results, publish_article
from botcore.tests.test_reading_points import PointsFixture


class ReadingForwardTests(PointsFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.ids = count(1)
        self.channel = self._chat(-1007101, "channel")
        self.group = self._chat(-7102, "group")
        self.article = self._article(30, self.group)
        TelegramReadingSettings.objects.create(bot=self.bot)

    def _chat(self, chat_id, kind):
        chat = TelegramGroup.objects.create(telegram_id=chat_id, group_type=kind, title=f"测试{kind}")
        TelegramBotGroup.objects.create(bot=self.bot, group=chat, group_type=kind)
        return chat

    def _article(self, post, group):
        return TelegramReadingArticle.objects.create(
            bot=self.bot, channel=self.channel, tier="share", forward_group=group,
            channel_message_id=post, published_at=self.now, published_bot_id=self.bot.telegram_id,
            title=f"文章 {post}", summary="公开摘要", body=f"受限正文 {post}",
        )

    def _forward(self, *, post=30, user=101, group=None):
        group = group or self.group
        number = next(self.ids)
        return {"update_id": number, "message": {
            "message_id": number + 100, "date": int(self.clock.return_value.timestamp()),
            "from": {"id": user, "is_bot": False, "first_name": "读者"},
            "chat": {"id": group.telegram_id, "type": group.group_type, "title": group.title},
            "text": f"文章 {post}\n\n公开摘要",
            "forward_origin": {
                "type": "channel", "date": int(self.now.timestamp()), "message_id": post,
                "chat": {"id": self.channel.telegram_id, "type": "channel"},
            },
        }}

    def _view(self, article, *, allowed, user=101):
        number = next(self.ids)
        [(recipient, text, markup)] = self.submit({"update_id": number, "callback_query": {
            "id": f"read-{number}", "from": {"id": user}, "data": f"lr:{article.pk}",
            "chat_instance": "source", "message": {
                "message_id": article.channel_message_id,
                "chat": {"id": self.channel.telegram_id, "type": "channel"},
            },
        }})
        self.assertEqual(recipient, user)
        self.assertNotIn("受限正文", str(markup))
        if allowed:
            self.assertIn(article.body, text)
        else:
            self.assertNotIn("受限正文", text)
        return text

    def _reject(self, update):
        self.assertEqual(self.submit(update), [])
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())

    def test_native_forward_silently_unlocks_only_this_post_for_this_sender_for_six_hours(self):
        other = self._article(31, self.group)
        self._view(self.article, allowed=False)
        update = self._forward()
        self.assertEqual(self.submit(update), [])
        self._view(self.article, allowed=True)
        self._view(self.article, user=202, allowed=False)
        self._view(other, allowed=False)
        self.clock.return_value += timedelta(hours=1)
        self.assertEqual(self.submit(update), [])
        self.assertEqual(self.submit(self._forward()), [])
        reward = TelegramReadingReward.objects.get()
        self.assertEqual((reward.sharer.telegram_id, reward.scope_article_id), (101, self.article.pk))
        self.assertEqual(reward.article_expires_at, self.now + timedelta(hours=6))
        self.assertFalse(TelegramReadingAccess.objects.exists())
        self.clock.return_value = reward.article_expires_at - timedelta(seconds=1)
        self._view(self.article, allowed=True)
        self.clock.return_value = reward.article_expires_at
        self._view(self.article, allowed=False)

    def test_two_different_posts_can_be_forwarded_to_the_same_supergroup(self):
        group = self._chat(-1007103, "supergroup")
        for post in (31, 32):
            article = self._article(post, group)
            self._view(article, allowed=False)
            self.assertEqual(self.submit(self._forward(post=post, group=group)), [])
            self._view(article, allowed=True)
        self.assertEqual(TelegramReadingReward.objects.count(), 2)
        self._view(self.article, allowed=False)

    def test_copied_text_wrong_post_wrong_source_and_unrelated_group_do_not_qualify(self):
        copied = self._forward()
        del copied["message"]["forward_origin"]
        self._reject(copied)
        self._reject(self._forward(group=self._chat(-7104, "group")))
        for changed in (
            {"type": "chat"}, {"message_id": 99}, {"message_id": "30"},
            {"chat": {"type": "channel", "id": -1007105}},
            {"chat": {"type": "supergroup", "id": self.channel.telegram_id}},
        ):
            with self.subTest(origin=changed):
                update = self._forward()
                update["message"]["forward_origin"].update(changed)
                self._reject(update)
        self._view(self.article, allowed=False)

    def test_automated_anonymous_bot_and_invalid_messages_are_not_readers(self):
        for changed in (
            {"is_automatic_forward": True},
            {"sender_chat": {"id": self.group.telegram_id, "type": "group"}},
            {"from": {"id": 202, "is_bot": True}},
            {"from": None}, {"message_id": 0},
        ):
            with self.subTest(message=changed):
                update = self._forward()
                update["message"].update(changed)
                self._reject(update)

    def test_disabled_or_unpublished_article_cannot_award_a_forward(self):
        article = TelegramReadingArticle.objects.filter(pk=self.article.pk)
        article.update(enabled=False)
        self._reject(self._forward())
        article.update(enabled=True, published_at=None)
        self._reject(self._forward())
        article.update(published_at=self.now, channel_message_id=None)
        self._reject(self._forward())

    def test_publication_verifies_the_group_and_records_the_bot_without_inline_buttons(self):
        self.article.channel_message_id = None
        self.article.published_at = self.article.published_bot_id = None
        self.article.save()
        with patch.object(TelegramBot, "resolve_token", return_value="7001:synthetic-token"), \
             patch("botcore.reading.services.TelegramBotAPITransport") as transport:
            send = transport.return_value.send_message_with_id
            send.return_value = 30
            groups = TelegramGroup.objects.filter(pk=self.group.pk)
            groups.update(telegram_id=-7171)
            with self.assertRaises(PublicationConflict):
                publish_article(self.article)
            send.assert_not_called()
            groups.update(telegram_id=self.group.telegram_id)
            publish_article(self.article)
            send.assert_called_once()
            target, text, markup = send.call_args.args
            self.assertEqual((target, text), (self.channel.telegram_id, "文章 30\n\n公开摘要"))
            self.assertNotIn("switch_inline_query", str(markup))
        self.article.refresh_from_db()
        self.assertEqual(self.article.published_bot_id, self.bot.telegram_id)
        self.assertEqual(self.submit(self._forward()), [])
        self._view(self.article, allowed=True)

    def test_delayed_forward_starts_at_message_time_even_if_delivery_crosses_the_daily_boundary(self):
        self.clock.return_value += timedelta(hours=4)
        update = self._forward()
        self.clock.return_value += timedelta(minutes=10)
        self.assertEqual(self.submit(update), [])
        first = TelegramReadingReward.objects.get()
        self.assertEqual(first.article_expires_at, self.now + timedelta(hours=10))
        self.assertEqual(self.submit(self._forward()), [])
        self.assertEqual(TelegramReadingReward.objects.count(), 2)
        self._view(self.article, allowed=True)

    def test_forward_before_publication_receipt_counts_and_daily_limit_hint_resets(self):
        self.clock.return_value += timedelta(hours=5)
        update = self._forward()
        self.clock.return_value += timedelta(seconds=2)
        self.article.published_at = self.clock.return_value
        self.article.save(update_fields=["published_at"])
        self.assertEqual(self.submit(update), [])
        self._view(self.article, allowed=True)
        self.clock.return_value += timedelta(hours=6)
        self.assertIn("04:00", self._view(self.article, allowed=False))
        expiry = TelegramReadingReward.objects.get().article_expires_at
        self.assertEqual(self.submit(self._forward()), [])
        self.assertEqual(TelegramReadingReward.objects.get().article_expires_at, expiry)
        self.assertEqual(TelegramReadingShareCard.objects.count(), 1)
        self.assertIn("04:00", self._view(self.article, allowed=False))
        self.clock.return_value += timedelta(days=1)
        self.assertIn(self.group.title, self._view(self.article, allowed=False))
        self.assertEqual(self.submit(self._forward()), [])
        self._view(self.article, allowed=True)
        self.assertCountEqual(
            TelegramReadingReward.objects.values_list("article_expires_at", flat=True),
            [expiry, self.clock.return_value + timedelta(hours=6)],
        )

    def test_paused_rewards_or_reading_module_block_native_forward(self):
        TelegramReadingSettings.objects.filter(bot=self.bot).update(rewards_enabled=False)
        self._reject(self._forward())
        TelegramReadingSettings.objects.filter(bot=self.bot).update(rewards_enabled=True)
        ModuleSwitch.objects.filter(key="reading").update(enabled=False)
        self._reject(self._forward())

    def test_rebound_bot_cannot_award_a_forward_of_the_previous_identity_post(self):
        self.bot.telegram_id = 7002
        self.bot.save(update_fields=["telegram_id"])
        self._reject(self._forward())

    def test_native_forward_and_inline_modes_do_not_substitute_for_each_other(self):
        ordinary = self._article(31, None)
        self._reject(self._forward(post=31))
        self.assertTrue(inline_results(self.bot, str(ordinary.pk), "group"))
        self.assertEqual(inline_results(self.bot, str(self.article.pk), "group"), [])
        self.assertNotIn("switch_inline_query", str(article_reply_markup(self.article)))
        self._reject({"update_id": next(self.ids), "chosen_inline_result": {
            "result_id": f"article:{self.article.pk}:group", "inline_message_id": "old-card",
            "from": {"id": 101},
        }})
        [(recipient, text, _)] = self.submit({"update_id": next(self.ids), "callback_query": {
            "id": "old-click", "from": {"id": 101}, "data": f"lr:{self.article.pk}",
            "inline_message_id": "old-card", "chat_instance": "target",
        }})
        self.assertEqual(recipient, 101)
        self.assertNotIn(self.article.body, text)
        self.assertFalse(TelegramReadingReward.objects.exists())
