"""旧奖励保留原有计次范围，单篇奖励不能按旧的唯一约束回退。"""

from datetime import timedelta

from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone


class ReadingShareMigrationTests(TransactionTestCase):
    previous = [("botcore", "0073_reading_identity_and_grant_receipts")]
    current = [("botcore", "0074_reading_share_access")]

    def assert_rollback_blocked(self, reason):
        with CaptureQueriesContext(connection) as queries, self.assertRaisesRegex(IrreversibleError, reason):
            MigrationExecutor(connection).migrate(self.previous)
        for query in queries:
            self.assertNotRegex(query["sql"], r"(?i)^\s*(ALTER|DROP|CREATE|RENAME)\b")

    def test_preserves_mixed_grants_and_rejects_unsafe_rollback_before_schema_changes(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        old = executor.migrate(self.previous).apps
        bot = old.get_model("botcore", "TelegramBot").objects.create(name="阅读", telegram_id=7001)
        channel = old.get_model("botcore", "TelegramGroup").objects.create(telegram_id=-100123, group_type="channel")
        reader = old.get_model("botcore", "TelegramUser").objects.create(telegram_id=101)
        end = timezone.now() + timedelta(days=2)
        old.get_model("botcore", "TelegramReadingAccess").objects.create(
            bot=bot, telegram_bot_id=7001, channel=channel, user=reader, source="share_reward", expires_at=end,
        )
        article = old.get_model("botcore", "TelegramReadingArticle").objects.create(
            bot=bot, channel=channel, tier="points",
        )
        card = old.get_model("botcore", "TelegramReadingShareCard").objects.create(
            bot=bot, telegram_bot_id=7001, article=article, sharer=reader, inline_message_id="legacy",
        )
        old.get_model("botcore", "TelegramReadingReward").objects.create(
            bot=bot, telegram_bot_id=7001, channel=channel, sharer=reader, clicker=reader,
            card=card, target_chat_instance="shared", reward_date=end.date(), minutes=360,
        )
        upgraded = MigrationExecutor(connection).migrate(self.current).apps
        articles = upgraded.get_model("botcore", "TelegramReadingArticle").objects
        rewards = upgraded.get_model("botcore", "TelegramReadingReward").objects
        self.assertEqual(articles.get().tier, "points")
        self.assertEqual((rewards.get().scope_article_id, rewards.get().article_expires_at), (0, None))
        articles.update(tier="share", enabled=False)
        self.assert_rollback_blocked("分享或付费")
        articles.update(tier="points")
        restored = MigrationExecutor(connection).migrate(self.previous).apps
        self.assertEqual(restored.get_model("botcore", "TelegramReadingAccess").objects.get().expires_at, end)
        self.assertEqual(restored.get_model("botcore", "TelegramReadingReward").objects.get().card_id, card.pk)
        current = MigrationExecutor(connection).migrate(self.current).apps
        second = current.get_model("botcore", "TelegramReadingShareCard").objects.create(
            bot_id=bot.pk, telegram_bot_id=7001, article_id=article.pk, sharer_id=reader.pk, inline_message_id="new",
        )
        current.get_model("botcore", "TelegramReadingReward").objects.create(
            bot_id=bot.pk, telegram_bot_id=7001, channel_id=channel.pk, sharer_id=reader.pk, clicker_id=reader.pk,
            card=second, target_chat_instance="shared", reward_date=end.date(), minutes=360,
            scope_article_id=article.pk, article_expires_at=timezone.now() - timedelta(minutes=1),
        )
        self.assert_rollback_blocked("单篇分享奖励")
