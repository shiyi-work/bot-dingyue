"""用独立连接并发处理分享和阅读，外发仅进入假传输。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier, Event
from unittest.mock import patch

from django.db import connection, connections
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from botcore.bot.updates import TelegramReplyInProgress, handle_update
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
from botcore.tests.test_reading import ReadingTransport
from botcore.reading.services import PublicationConflict, publish_article, record_chosen_inline_result


class ReadingConcurrencyTests(TransactionTestCase):
    def setUp(self):
        ModuleSwitch.objects.create(key="reading", enabled=True)
        self.bot = TelegramBot.objects.create(
            name="并发阅读", telegram_id=ReadingTransport.telegram_bot_id, enabled=True,
        )
        self.channel = self._channel(-1007001)
        self.article = self._article(self.channel)
        TelegramReadingSettings.objects.create(bot=self.bot, rewards_enabled=True, reward_minutes=60)
        # 东八区 6 月 2 日 03:59:59，仍属于 6 月 1 日业务日。
        self.start = datetime(2026, 6, 1, 19, 59, 59, tzinfo=UTC)
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=self.start))

    def _channel(self, channel_id):
        channel = TelegramGroup.objects.create(telegram_id=channel_id, group_type="channel")
        TelegramBotGroup.objects.create(bot=self.bot, group=channel, group_type="channel")
        return channel

    def _article(self, channel):
        return TelegramReadingArticle.objects.create(
            bot=self.bot, channel=channel, title="文章", summary="公开摘要", body="仅授权读者可见",
        )

    def test_concurrent_edits_only_save_one_request_for_the_same_version(self):
        ready = Barrier(2, timeout=10)

        def edit(title):
            try:
                ready.wait()
                response = APIClient().patch(f"/api/reading/articles/{self.article.pk}/", {
                    "title": title, "expected_updated_at": self.article.updated_at.isoformat(),
                }, format="json")
                return response.status_code, title
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(edit, ["甲", "乙"]))
        self.assertCountEqual([status for status, _ in results], [200, 409])
        self.article.refresh_from_db()
        self.assertIn((200, self.article.title), results)

    def test_first_publication_excludes_competitors_without_holding_a_write_transaction(self):
        started, finish = Event(), Event()

        def send(*args):
            self.assertFalse(connection.in_atomic_block)
            started.set()
            self.assertTrue(finish.wait(15))
            return 73

        def publish():
            try:
                return publish_article(TelegramReadingArticle.objects.get(pk=self.article.pk))
            finally:
                connections.close_all()

        with patch.object(TelegramBot, "resolve_token", return_value="7001:synthetic-token"), \
             patch("botcore.reading.services.TelegramBotAPITransport") as transport, \
             ThreadPoolExecutor(max_workers=1) as pool:
            transport.return_value.send_message_with_id.side_effect = send
            first = pool.submit(publish)
            try:
                self.assertTrue(started.wait(15))
                current = TelegramReadingArticle.objects.get(pk=self.article.pk)
                with self.assertRaises(PublicationConflict):
                    publish_article(current)
            finally:
                finish.set()
            self.assertEqual(first.result().channel_message_id, 73)
            with self.assertRaises(PublicationConflict):
                publish_article(self.article)
            transport.return_value.send_message_with_id.assert_called_once()
        self.article.refresh_from_db()
        self.assertIsNone(self.article.publication_started_at)
        self.assertEqual(self.article.channel_message_id, 73)

    def _share(self, update_id=1, card="first", article=None, sharer=101):
        return {"update_id": update_id, "chosen_inline_result": {
            "result_id": f"article:{(article or self.article).pk}:group", "inline_message_id": card,
            "from": {"id": sharer},
        }}

    def _click(self, update_id, user=101, card="first", target="group-a", article=None):
        return {"update_id": update_id, "callback_query": {
            "id": f"click-{update_id}", "from": {"id": user}, "inline_message_id": card,
            "chat_instance": target, "data": f"lr:{(article or self.article).pk}",
        }}

    def _assert_grants(self, *grants):
        rewards = TelegramReadingReward.objects.values_list("sharer__telegram_id", "target_chat_instance")
        self.assertCountEqual(rewards, grants)
        for receipt in self.bot.update_receipts.all():
            self.assertEqual(receipt.pending_replies, [])
            self.assertIsNone(receipt.send_lease_id)

    def _expiry(self, sharer=101):
        return TelegramReadingAccess.objects.get(bot=self.bot, user__telegram_id=sharer).expires_at

    def _submit(self, update, bot):
        transport = ReadingTransport()
        result = handle_update(update, transport, bot)
        if "chosen_inline_result" in update:
            self.assertEqual(result.replies_sent, 0)
            self.assertFalse(transport.messages)
            return
        self.assertEqual(result.replies_sent, 1)
        query = update["callback_query"]
        article_id = query["data"].split(":")[1]
        single = TelegramReadingArticle.objects.filter(pk=article_id, tier="share").exists()
        self.assertEqual([m[0] for m in transport.messages], [query["id"] if single else query["from"]["id"]])
        return transport.messages[0][1]

    def _race(self, first, second):
        ready = Barrier(2, timeout=10)

        def submit(update):
            try:
                bot = TelegramBot.objects.get(pk=self.bot.pk)
                ready.wait()
                return self._submit(update, bot)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(submit, [first, second]))

    def test_chosen_replay_with_same_or_distinct_update_id_only_records_one_card(self):
        self._race(self._share(), self._share())
        self.assertEqual(self.bot.update_receipts.count(), 1)
        self.clock.return_value += timedelta(seconds=1)
        self._race(self._share(2), self._share(3))
        self.assertEqual(self.bot.update_receipts.count(), 3)
        self.assertEqual(TelegramReadingShareCard.objects.get().selected_at, self.start)
        self.assertFalse(TelegramReadingAccess.objects.exists())
        self._assert_grants()

    def test_concurrent_clicks_on_reused_inline_id_only_reward_current_sharer(self):
        self._submit(self._share(sharer=101), self.bot)
        self.bot.telegram_id = 7002
        self.bot.save(update_fields=["telegram_id"])
        with patch.object(ReadingTransport, "telegram_bot_id", 7002):
            self._submit(self._share(sharer=202), self.bot)
            previous, current = self._race(self._click(10, user=101), self._click(11, user=202))
        self.assertNotIn(self.article.body, previous)
        self.assertIn(self.article.body, current)
        self._assert_grants((202, "group-a"))
        self.assertEqual(TelegramReadingAccess.objects.get().telegram_bot_id, 7002)
        self.assertIsNone(TelegramReadingShareCard.objects.get(telegram_bot_id=7001).clicked_at)
        self.assertEqual(TelegramReadingReward.objects.get().telegram_bot_id, 7002)

    def test_queued_old_callback_cannot_grant_after_rebinding_and_fresh_share_starts_at_now(self):
        self._submit(self._share(), self.bot)
        old_card = TelegramReadingShareCard.objects.get()
        old_end = self.start + timedelta(days=90)
        TelegramReadingAccess.objects.create(
            bot=self.bot, telegram_bot_id=7001, channel=self.channel, user=old_card.sharer,
            expires_at=old_end, source=TelegramReadingAccess.Source.ADMIN,
        )
        queued, resume = Event(), Event()

        def worker():
            try:
                stale = TelegramBot.objects.get(pk=self.bot.pk)
                transport = ReadingTransport()
                callback = self._click(10)
                queued.set()
                self.assertTrue(resume.wait(15))
                handle_update(callback, transport, stale)
                return transport.messages
            finally:
                connections.close_all()

        # 工作线程已拿到旧机器人与回调，另一个连接先完成换绑，然后才处理队列中的点击。
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(worker)
            try:
                self.assertTrue(queued.wait(15))
                self.bot.telegram_id = 7002
                self.bot.save(update_fields=["telegram_id"])
            finally:
                resume.set()
            self.assertNotIn(self.article.body, str(pending.result(timeout=15)))
        self._assert_grants()
        old_card.refresh_from_db()
        self.assertIsNone(old_card.clicked_at)
        self.assertEqual(TelegramReadingAccess.objects.get().expires_at, old_end)

        # 同一读者在同一频道重新分享，当前身份的首笔奖励从现在起算。
        with patch.object(ReadingTransport, "telegram_bot_id", 7002):
            self._submit(self._share(), self.bot)
            texts = self._race(self._click(10), self._click(11))
        self.assertTrue(all(self.article.body in text for text in texts))
        self._assert_grants((101, "group-a"))
        self.assertEqual(TelegramReadingReward.objects.get().telegram_bot_id, 7002)
        access = TelegramReadingAccess.objects.filter(bot=self.bot, channel=self.channel, user=old_card.sharer)
        self.assertCountEqual(
            access.values_list("telegram_bot_id", "expires_at", "source"),
            [(7001, old_end, "admin"), (7002, self.start + timedelta(hours=1), "share_reward")],
        )

    def test_sharer_and_other_reader_get_separate_private_replies_on_same_card(self):
        self._submit(self._share(), self.bot)
        sharer, other = self._race(self._click(10), self._click(11, 202))
        self.assertIn(self.article.body, sharer)
        self.assertIn(self.article.summary, other)
        self.assertNotIn(self.article.body, other)
        self._assert_grants((101, "group-a"))
        self.assertEqual(self._expiry(), self.start + timedelta(hours=1))
        self.assertEqual(TelegramReadingAccess.objects.count(), 1)

    def test_concurrent_sends_to_different_targets_only_start_one_article_window(self):
        self.article.tier = "share"
        self.article.save(update_fields=["tier"])
        self._race(self._share(), self._share(2, "second"))
        self._race(self._share(3), self._share(4, "second"))
        self.assertEqual(TelegramReadingShareCard.objects.count(), 2)
        self._assert_grants((101, None))
        self.assertEqual(TelegramReadingReward.objects.get().article_expires_at, self.start + timedelta(hours=1))
        self.assertFalse(TelegramReadingAccess.objects.exists())

    def test_direct_concurrent_confirmations_serialize_without_polling_receipt_lock(self):
        self.article.tier = "share"
        self.article.save(update_fields=["tier"])
        ready = Barrier(2, timeout=10)

        def confirm(update):
            try:
                ready.wait()
                card = record_chosen_inline_result(update, self.bot, self.bot.telegram_id)
                return card.reward_failure
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(confirm, [self._share(), self._share(2, "other")]))
        self.assertCountEqual(outcomes, ["", "article_already_unlocked"])
        self.assertEqual(TelegramReadingShareCard.objects.count(), 2)
        self.assertEqual(TelegramReadingReward.objects.get().article_expires_at, self.start + timedelta(hours=1))
        self.assertFalse(self.bot.update_receipts.exists())

    def test_single_article_concurrent_clicks_only_read_the_existing_reward(self):
        self.article.tier = "share"
        self.article.save(update_fields=["tier"])
        self._submit(self._share(), self.bot)
        self._assert_grants((101, None))
        sharer, other = self._race(self._click(10), self._click(11, user=202))
        self.assertIn(self.article.body, sharer)
        self.assertNotIn(self.article.body, other)
        self._assert_grants((101, None))
        grant = TelegramReadingReward.objects.get()
        self.assertEqual(
            (grant.scope_article_id, grant.article_expires_at), (self.article.pk, self.start + timedelta(hours=1)),
        )
        self.assertFalse(TelegramReadingAccess.objects.exists())

    def test_same_reader_can_share_two_independent_articles_to_the_same_target(self):
        second = self._article(self.channel)
        second.body = "另一篇的受限正文"
        second.save(update_fields=["body"])
        TelegramReadingArticle.objects.filter(pk__in=[self.article.pk, second.pk]).update(tier="share")
        self._submit(self._share(), self.bot)
        self._submit(self._share(2, "second", second), self.bot)
        replies = self._race(self._click(10), self._click(11, card="second", article=second))
        self.assertEqual(replies, [f"{item.title}\n\n{item.body}" for item in (self.article, second)])
        self._assert_grants((101, None), (101, None))
        self.assertCountEqual(
            TelegramReadingReward.objects.values_list("scope_article_id", flat=True), [self.article.pk, second.pk],
        )
        self.assertFalse(TelegramReadingAccess.objects.exists())

    def test_different_source_channels_share_one_target_limit(self):
        second = self._article(self._channel(-1007002))
        self._submit(self._share(), self.bot)
        self._submit(self._share(2, "second", second), self.bot)
        replies = self._race(self._click(10), self._click(11, card="second", article=second))
        self._assert_grants((101, "group-a"))
        winner = TelegramReadingReward.objects.get().channel_id
        self.assertEqual(TelegramReadingAccess.objects.get().channel_id, winner)
        for text, channel_id in zip(replies, (self.channel.pk, second.channel_id), strict=True):
            self.assertEqual(self.article.body in text, channel_id == winner)

    def test_same_target_rewards_each_sharer_independently(self):
        self._submit(self._share(), self.bot)
        self._submit(self._share(2, "second", sharer=202), self.bot)
        replies = self._race(self._click(10), self._click(11, 202, "second"))
        for text in replies:
            self.assertIn(self.article.body, text)
        self._assert_grants((101, "group-a"), (202, "group-a"))
        for sharer in (101, 202):
            self.assertEqual(self._expiry(sharer), self.start + timedelta(hours=1))

    def test_distinct_targets_stack_access_even_when_others_click_first(self):
        self._submit(self._share(), self.bot)
        self._submit(self._share(2, "second"), self.bot)
        replies = self._race(self._click(10, 202), self._click(11, 303, "second", "group-b"))
        for text in replies:
            self.assertIn(self.article.summary, text)
            self.assertNotIn(self.article.body, text)
        self._assert_grants((101, "group-a"), (101, "group-b"))
        self.assertEqual(self._expiry(), self.start + timedelta(hours=2))
        self.assertEqual(TelegramReadingAccess.objects.count(), 1)

    def test_four_am_boundary_uses_original_selection_time_and_preserves_first_click(self):
        self._submit(self._share(), self.bot)
        self._submit(self._share(2, "late-click"), self.bot)
        self._submit(self._click(10, 202), self.bot)
        self.clock.return_value += timedelta(seconds=1)
        self._race(self._click(11), self._click(12, 303, "late-click"))
        self._assert_grants((101, "group-a"))
        first = TelegramReadingShareCard.objects.get(inline_message_id="first")
        self.assertEqual(first.clicker.telegram_id, 202)
        self.assertEqual(first.clicked_at, self.start)
        self.assertEqual(first.rewarded_at, self.start)
        self.assertEqual(first.reward_failure, "")
        self._submit(self._share(3, "new-day"), self.bot)
        self._race(self._click(13), self._click(14, card="new-day"))
        self._assert_grants((101, "group-a"), (101, "group-a"))
        rewards = TelegramReadingReward.objects.values_list("card__inline_message_id", "reward_date")
        self.assertCountEqual(rewards, [("first", date(2026, 6, 1)), ("new-day", date(2026, 6, 2))])
        self.assertEqual(self._expiry(), self.start + timedelta(hours=2))

    def test_replay_while_first_send_is_in_flight_cannot_send_again(self):
        handle_update(self._share(), ReadingTransport(), self.bot)
        sending, release = Event(), Event()
        click = self._click(101)
        first, replay = ReadingTransport(), ReadingTransport()
        send = first.send_message

        def blocked_send(*args, **kwargs):
            sending.set()
            self.assertTrue(release.wait(timeout=10))
            send(*args, **kwargs)

        def deliver():
            try:
                return handle_update(click, first, TelegramBot.objects.get(pk=self.bot.pk))
            finally:
                connections.close_all()

        first.send_message = blocked_send
        with ThreadPoolExecutor(max_workers=1) as pool:
            submitted = pool.submit(deliver)
            try:
                self.assertTrue(sending.wait(timeout=10))
                try:
                    self.assertEqual(handle_update(click, replay, self.bot).replies_sent, 0)
                except TelegramReplyInProgress:
                    pass
            finally:
                release.set()
            self.assertEqual(submitted.result().replies_sent, 1)
        self.assertEqual(handle_update(click, replay, self.bot).replies_sent, 0)
        self.assertEqual(replay.messages, [])
        self.assertEqual([m[0] for m in first.messages], [101])
        self.assertIn(self.article.body, first.messages[0][1])
        self._assert_grants((101, "group-a"))
