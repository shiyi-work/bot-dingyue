"""用不同连接验证手工授权冲突、过期快照与重放。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import connections
from django.test import TransactionTestCase
from django.utils import timezone

from botcore.models import (
    ReadingGrantReceipt, TelegramBot, TelegramGroup, TelegramReadingAccess, TelegramReadingArticle, TelegramUser,
)
from botcore.reading.grants import GrantConflict, grant_article_access


class ReadingGrantConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.bot = TelegramBot.objects.create(name="授权测试", telegram_id=7001, enabled=True)
        self.channel = TelegramGroup.objects.create(telegram_id=-1007001, group_type="channel")
        self.article = TelegramReadingArticle.objects.create(bot=self.bot, channel=self.channel)
        self.reader = TelegramUser.objects.create(telegram_id=101)

    def grant(self, article, request_id):
        return grant_article_access(
            article, request_id=request_id, user=self.reader.pk, duration_minutes=10,
            expected_telegram_bot_id=article.bot.telegram_id,
        )

    def race(self, first, second):
        gate = Barrier(2, timeout=15)

        def submit(request_id):
            try:
                article = TelegramReadingArticle.objects.select_related("bot").get(pk=self.article.pk)
                gate.wait()
                return self.grant(article, request_id)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(submit, (first, second)))

    def test_parallel_retry_and_distinct_grants(self):
        now = timezone.now()
        key = uuid4()
        with patch("django.utils.timezone.now", return_value=now):
            result = self.race(key, key)
            self.assertCountEqual([replayed for _, replayed in result], [True, False])
            self.assertEqual(ReadingGrantReceipt.objects.get().expires_at, now + timedelta(minutes=10))
            self.assertEqual(TelegramReadingAccess.objects.get().expires_at, now + timedelta(minutes=10))
            result = self.race(uuid4(), uuid4())
            self.assertFalse(any(replayed for _, replayed in result))
            self.assertEqual(ReadingGrantReceipt.objects.count(), 3)
            self.assertEqual(TelegramReadingAccess.objects.get().expires_at, now + timedelta(minutes=30))

    def test_tier_change_between_view_lookup_and_locked_read_prevents_grant(self):
        ready, resume = Event(), Event()

        def grant_from_first_snapshot():
            try:
                article = TelegramReadingArticle.objects.select_related("bot").get(pk=self.article.pk)
                ready.set()
                self.assertTrue(resume.wait(15))
                return self.grant(article, uuid4())
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(grant_from_first_snapshot)
            try:
                self.assertTrue(ready.wait(15))
                TelegramReadingArticle.objects.filter(pk=self.article.pk).update(tier="paid")
            finally:
                resume.set()
            with self.assertRaises(ValidationError):
                pending.result(timeout=15)
        self.assertFalse(ReadingGrantReceipt.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())

    def test_rebound_bot_does_not_inherit_a_pending_grant(self):
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=7002)
        with self.assertRaises(GrantConflict):
            self.grant(self.article, uuid4())
        self.assertFalse(ReadingGrantReceipt.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())

    def test_new_identity_manual_grant_does_not_extend_the_previous_identity_expiry(self):
        now = timezone.now()
        old_end = now + timedelta(days=90)
        TelegramReadingAccess.objects.create(
            bot=self.bot, telegram_bot_id=7001, user=self.reader, channel=self.channel,
            source=TelegramReadingAccess.Source.SHARE_REWARD, expires_at=old_end,
        )
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=7002)
        key = uuid4()
        with patch("django.utils.timezone.now", return_value=now):
            result = self.race(key, key)
        self.assertCountEqual([replayed for _, replayed in result], [True, False])
        new_end = now + timedelta(minutes=10)
        receipt = ReadingGrantReceipt.objects.get()
        self.assertEqual((receipt.telegram_bot_id, receipt.expires_at), (7002, new_end))
        access = TelegramReadingAccess.objects.filter(bot=self.bot, channel=self.channel, user=self.reader)
        self.assertCountEqual(
            access.values_list("telegram_bot_id", "expires_at", "source"),
            [(7001, old_end, "share_reward"), (7002, new_end, "admin")],
        )

    def test_storage_failure_after_extension_rolls_back_receipt_and_access(self):
        key = uuid4()
        save = ReadingGrantReceipt.save

        def interrupted(receipt, *args, **kwargs):
            if not receipt._state.adding:
                raise RuntimeError("模拟授权回执存储中断")
            return save(receipt, *args, **kwargs)

        with patch.object(ReadingGrantReceipt, "save", interrupted), self.assertRaises(RuntimeError):
            self.grant(self.article, key)
        self.assertFalse(ReadingGrantReceipt.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())
        receipt, replayed = self.grant(self.article, key)
        self.assertFalse(replayed)
        self.assertEqual(self.grant(self.article, key), (receipt, True))
        self.assertEqual(TelegramReadingAccess.objects.get().expires_at, receipt.expires_at)
