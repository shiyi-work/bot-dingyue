"""管理员内联发布必须显式确认账号、会话版本和文章，不能静默换用机器人。"""

from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from botcore.models import (
    ModuleSwitch,
    TelegramBot,
    TelegramBotGroup,
    TelegramGroup,
    TelegramLoginAccount,
    TelegramReadingArticle,
)
from botcore.reading.inline_publisher import InlinePublishError


class ReadingPublisherAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ModuleSwitch.objects.create(key="reading", enabled=True)
        bot = TelegramBot.objects.create(name="阅读测试", telegram_id=7001, enabled=True)
        channel = TelegramGroup.objects.create(telegram_id=-1007001, group_type="channel")
        TelegramBotGroup.objects.create(bot=bot, group=channel, group_type="channel")
        cls.article = TelegramReadingArticle.objects.create(
            bot=bot, channel=channel, title="内联首发", summary="公开摘要", body="受限正文", tier="share",
        )
        cls.account = TelegramLoginAccount.objects.create(
            label="测试管理员", phone="synthetic-phone", telegram_id=9007199254740993,
            status=TelegramLoginAccount.Status.LOGGED_IN, session_string="synthetic-session",
        )

    def setUp(self):
        self.client = APIClient()
        self.url = f"/api/reading/articles/{self.article.pk}/"
        self.intent = {
            "expected_updated_at": self.article.updated_at.isoformat(),
            "expected_channel_telegram_id": str(self.article.channel.telegram_id),
            "expected_telegram_bot_id": str(self.article.bot.telegram_id),
        }
        self.publisher = {
            "publisher_account": self.account.pk,
            "expected_publisher_telegram_id": str(self.account.telegram_id),
            "expected_publisher_updated_at": self.account.updated_at.isoformat(),
        }
        self.service = self.enterContext(patch("botcore.api.reading.publish_article", return_value=self.article))

    def publish(self, **fields):
        response = self.client.post(self.url + "publish/", {**self.intent, **fields}, format="json")
        for private in (
            self.account.phone, self.account.session_string, "synthetic-session", str(self.account.telegram_id),
        ):
            self.assertNotIn(private, response.content.decode())
        return response

    def test_explicit_selection_preserves_full_telegram_id_and_omission_uses_bot(self):
        self.assertEqual(self.publish(**self.publisher).status_code, 200)
        self.service.assert_called_once_with(self.article, publisher=self.account)
        self.service.reset_mock()
        ModuleSwitch.objects.create(key="accounts", enabled=False)
        self.assertEqual(self.publish().status_code, 200)
        self.service.assert_called_once_with(self.article)

    def test_partial_or_invalid_selection_never_falls_back_to_bot(self):
        for key in self.publisher:
            with self.subTest(missing=key):
                fields = {k: value for k, value in self.publisher.items() if k != key}
                self.assertEqual(self.publish(**fields).status_code, 400)
            with self.subTest(null=key):
                self.assertEqual(self.publish(**{**self.publisher, key: None}).status_code, 400)
        for invalid in (
            {"publisher_account": 0}, {"publisher_account": True}, {"publisher_account": 2**63},
            {"expected_publisher_telegram_id": "-1"}, {"expected_publisher_telegram_id": str(2**63)},
            {"expected_publisher_updated_at": "2026-01-01T00:00:00"},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.publish(**{**self.publisher, **invalid}).status_code, 400)
        empty_form = self.client.post(self.url + "publish/", {**self.intent, "publisher_account": ""})
        self.assertEqual(empty_form.status_code, 400)
        self.service.assert_not_called()

    def test_missing_permission_or_disabled_module_never_reads_the_account(self):
        with CaptureQueriesContext(connection) as queries:
            with patch("botcore.api.reading.backoffice_request_capabilities", return_value={"reading.manage"}):
                self.assertEqual(self.publish(**self.publisher).status_code, 403)
            ModuleSwitch.objects.create(key="accounts", enabled=False)
            self.assertEqual(self.publish(**self.publisher).status_code, 403)
        self.assertFalse(any(TelegramLoginAccount._meta.db_table in query["sql"] for query in queries))
        self.service.assert_not_called()

    def test_missing_stale_or_unusable_account_never_publishes(self):
        for changes in (
            {"publisher_account": self.account.pk + 1},
            {"expected_publisher_telegram_id": str(self.account.telegram_id - 1)},
            {"expected_publisher_updated_at": (self.account.updated_at - timedelta(microseconds=1)).isoformat()},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.publish(**{**self.publisher, **changes}).status_code, 409)
        for state in ("code_sent", "password_required", "session_expired", "pending", "error"):
            with self.subTest(state=state):
                TelegramLoginAccount.objects.filter(pk=self.account.pk).update(status=state)
                self.assertEqual(self.publish(**self.publisher).status_code, 409)
        for session in ("", "fernet:invalid"):
            TelegramLoginAccount.objects.filter(pk=self.account.pk).update(status="logged_in", session_string=session)
            self.assertEqual(self.publish(**self.publisher).status_code, 409)
        self.service.assert_not_called()

    def test_only_new_share_articles_can_use_a_publisher(self):
        for tier, message_id in (("paid", None), ("points", None), ("free", None), ("share", 15)):
            with self.subTest(tier=tier, message_id=message_id):
                TelegramReadingArticle.objects.filter(pk=self.article.pk).update(
                    tier=tier, channel_message_id=message_id,
                )
                self.assertEqual(self.publish(**self.publisher).status_code, 409)
        TelegramReadingArticle.objects.filter(pk=self.article.pk).update(
            channel_message_id=None, published_at=self.article.updated_at,
        )
        self.assertEqual(self.publish(**self.publisher).status_code, 409)
        self.service.assert_not_called()

    def test_only_adapter_safe_error_is_shown(self):
        self.service.side_effect = InlinePublishError("未取得匹配的公开内联卡片，已取消发布。")
        rejected = self.publish(**self.publisher)
        self.assertEqual(rejected.status_code, 502)
        self.assertEqual(rejected.data["detail"], "未取得匹配的公开内联卡片，已取消发布。")
        self.service.side_effect = RuntimeError("synthetic-session")
        self.assertEqual(self.publish(**self.publisher).status_code, 502)

    def test_inline_post_blocks_republish_and_tier_changes_but_allows_body_and_disable(self):
        TelegramReadingArticle.objects.filter(pk=self.article.pk).update(
            publication_via_inline=True, channel_message_id=17, published_at=self.article.updated_at,
        )
        self.assertEqual(self.publish().status_code, 409)
        self.assertEqual(self.publish(**self.publisher).status_code, 409)
        self.service.assert_not_called()
        version = {"expected_updated_at": self.intent["expected_updated_at"]}
        rejected = self.client.patch(self.url, {**version, "tier": "free"}, format="json")
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("tier", rejected.data)
        edited = self.client.patch(self.url, {
            **version, "tier": "share", "body": "修改后正文", "enabled": False, "publication_via_inline": False,
        }, format="json")
        self.assertEqual(edited.status_code, 200)
        self.assertTrue(edited.data["publication_via_inline"])
        self.assertEqual(edited.data["body"], "修改后正文")
        self.assertFalse(edited.data["enabled"])
