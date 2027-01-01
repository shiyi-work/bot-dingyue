"""验证旧点击奖励和直接分享奖励的迁移边界。"""

from datetime import timedelta

from django.db import IntegrityError, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone


class ReadingDirectShareMigrationTests(TransactionTestCase):
    previous = [("botcore", "0074_reading_share_access")]
    current = [("botcore", "0075_reading_direct_share")]

    def setUp(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        old = executor.migrate(self.previous).apps
        bot = old.get_model("botcore", "TelegramBot").objects.create(name="阅读", telegram_id=7001)
        channel = old.get_model("botcore", "TelegramGroup").objects.create(telegram_id=-100123, group_type="channel")
        users = old.get_model("botcore", "TelegramUser").objects
        sharer = users.create(telegram_id=101)
        self.clicker = users.create(telegram_id=202).pk
        self.identity = dict(bot_id=bot.pk, telegram_bot_id=7001, sharer_id=sharer.pk)
        self.now = timezone.now()
        self.award = dict(**self.identity, channel_id=channel.pk, reward_date=self.now.date(), minutes=360)
        articles = old.get_model("botcore", "TelegramReadingArticle").objects
        cards = old.get_model("botcore", "TelegramReadingShareCard").objects
        rewards = old.get_model("botcore", "TelegramReadingReward").objects
        self.points = articles.create(bot=bot, channel=channel, tier="points").pk
        self.article = articles.create(bot=bot, channel=channel, tier="share").pk
        for article, scope in ((self.points, 0), (self.article, self.article)):
            card = cards.create(
                **self.identity, article_id=article, inline_message_id=f"old-{article}", rewarded_at=self.now,
            )
            rewards.create(
                **self.award, card=card, clicker_id=self.clicker, target_chat_instance="legacy",
                scope_article_id=scope, article_expires_at=self.now + timedelta(hours=6) if scope else None,
            )
        cards.create(**self.identity, article_id=self.article, inline_message_id="pending", selected_at=self.now)
        self.history = list(rewards.order_by("pk").values())

    def test_safe_round_trip_preserves_both_reward_scopes_without_backfilling_pending_cards(self):
        for target in (self.current, self.previous, self.current):
            apps = MigrationExecutor(connection).migrate(target).apps
            rewards = apps.get_model("botcore", "TelegramReadingReward").objects
            cards = apps.get_model("botcore", "TelegramReadingShareCard").objects
            self.assertEqual(list(rewards.order_by("pk").values()), self.history)
            self.assertIsNone(cards.get(inline_message_id="pending").rewarded_at)
            self.assertEqual(MigrationExecutor(connection).migration_plan(target), [])

    def test_direct_rewards_are_unique_per_card_and_old_daily_limit_still_applies(self):
        apps = MigrationExecutor(connection).migrate(self.current).apps
        cards = apps.get_model("botcore", "TelegramReadingShareCard").objects
        rewards = apps.get_model("botcore", "TelegramReadingReward").objects
        for number in (1, 2):
            card = cards.create(**self.identity, article_id=self.article, inline_message_id=f"direct-{number}")
            fields = dict(
                **self.award, card=card, scope_article_id=self.article,
                article_expires_at=self.now + timedelta(hours=number * 6),
            )
            rewards.create(**fields, clicker_id=None, target_chat_instance=None)
            with self.assertRaises(IntegrityError), transaction.atomic():
                rewards.create(**fields, clicker_id=None, target_chat_instance=None)
        repeated = cards.create(**self.identity, article_id=self.points, inline_message_id="second-points")
        with self.assertRaises(IntegrityError), transaction.atomic():
            rewards.create(**self.award, card=repeated, clicker_id=self.clicker, target_chat_instance="legacy")
        self.assertEqual(rewards.filter(clicker_id=None, target_chat_instance=None).count(), 2)

    def test_incomplete_click_evidence_and_missing_channel_evidence_are_rejected(self):
        apps = MigrationExecutor(connection).migrate(self.current).apps
        rewards = apps.get_model("botcore", "TelegramReadingReward").objects
        cases = ((self.article, None, "legacy"), (self.article, self.clicker, None), (0, None, None))
        for scope, clicker, target in cases:
            with self.subTest(scope=scope, clicker=clicker, target=target):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    rewards.filter(scope_article_id=scope).update(clicker_id=clicker, target_chat_instance=target)

    def test_even_expired_direct_rewards_block_rollback_before_schema_changes(self):
        apps = MigrationExecutor(connection).migrate(self.current).apps
        cards = apps.get_model("botcore", "TelegramReadingShareCard").objects
        rewards = apps.get_model("botcore", "TelegramReadingReward").objects
        reward = rewards.create(
            **self.award, card=cards.get(inline_message_id="pending"), scope_article_id=self.article,
            article_expires_at=self.now - timedelta(seconds=1), clicker_id=None, target_chat_instance=None,
        )
        with (
            CaptureQueriesContext(connection) as queries,
            self.assertRaisesRegex(IrreversibleError, "直接分享奖励"),
        ):
            MigrationExecutor(connection).migrate(self.previous)
        for query in queries:
            self.assertNotRegex(query["sql"], r"(?i)^\s*(ALTER|DROP|CREATE|RENAME)\b")
        self.assertEqual(MigrationExecutor(connection).migration_plan(self.current), [])
        self.assertTrue(rewards.filter(pk=reward.pk, clicker_id=None, target_chat_instance=None).exists())


class ReadingInlineMigrationTests(TransactionTestCase):
    def test_existing_post_survives_round_trip_and_inline_post_blocks_downgrade(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        previous = [("botcore", "0075_reading_direct_share")]
        current = [("botcore", "0076_reading_inline_publication")]
        old = executor.migrate(previous).apps
        bot = old.get_model("botcore", "TelegramBot").objects.create(name="阅读", telegram_id=7001)
        channel = old.get_model("botcore", "TelegramGroup").objects.create(telegram_id=-100123, group_type="channel")
        article = old.get_model("botcore", "TelegramReadingArticle").objects.create(
            bot=bot, channel=channel, tier="share", channel_message_id=5,
        )
        for target in (current, previous, current):
            apps = MigrationExecutor(connection).migrate(target).apps
            articles = apps.get_model("botcore", "TelegramReadingArticle").objects
            post = articles.get(pk=article.pk)
            self.assertEqual(post.channel_message_id, 5)
            if target == current:
                self.assertFalse(post.publication_via_inline)
        articles.filter(pk=article.pk).update(publication_via_inline=True, enabled=False)
        with self.assertRaisesMessage(IrreversibleError, "已有管理员内联发布记录"):
            MigrationExecutor(connection).migrate(previous)
        self.assertTrue(articles.get(pk=article.pk).publication_via_inline)
