"""频道管理员的发布查询仅供本次发帖，不可作为读者分享的凭据。"""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from botcore.bot.transport import TelegramNetworkDisabled
from botcore.models import (
    ModuleSwitch,
    NetworkSwitch,
    TelegramBot,
    TelegramBotGroup,
    TelegramGroup,
    TelegramLoginAccount,
    TelegramReadingArticle,
    TelegramReadingReward,
    TelegramReadingShareCard,
)
from botcore.reading.inline_publisher import InlinePublishError
from botcore.reading.services import (
    PublicationConflict,
    PublicationUnknown,
    publish_article,
    record_chosen_inline_result,
    record_inline_query,
)


class InlinePublicationServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ModuleSwitch.objects.create(key="reading", enabled=True)
        for key in ("telegram", "telegram_account"):
            NetworkSwitch.objects.create(key=key, enabled=True)
        cls.bot = TelegramBot.objects.create(
            name="内联测试", username="example_read_bot", telegram_id=7701,
            enabled=True, token_env_var="INLINE_TEST_TOKEN",
        )
        channel = TelegramGroup.objects.create(telegram_id=-1000000000123, group_type="channel")
        TelegramBotGroup.objects.create(bot=cls.bot, group=channel, group_type="channel")
        cls.article = TelegramReadingArticle.objects.create(
            bot=cls.bot, channel=channel, title="测试标题", summary="公开摘要", body="受限正文", tier="share",
        )
        cls.account = TelegramLoginAccount.objects.create(
            label="发布者", phone="synthetic-phone", telegram_id=7702,
            status=TelegramLoginAccount.Status.LOGGED_IN, session_string="synthetic-session",
        )

    def setUp(self):
        self.enterContext(patch.dict("os.environ", INLINE_TEST_TOKEN="7701:synthetic-token"))
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("不可回退到 Bot API")))
        self.sender = self.enterContext(patch("botcore.reading.inline_publisher.send_inline_article"))

    def results(self, query, *, user=7702, chat_type="channel"):
        update = {"inline_query": {
            "from": {"id": user}, "query": query, "chat_type": chat_type, "id": "inline-test",
        }}
        return record_inline_query(update, self.bot)[1]

    def test_one_time_public_summary_is_bound_to_publisher_and_is_not_a_share(self):
        def send(article, account, *, query, check_permitted):
            self.assertEqual((article, account), (self.article, self.account))
            self.assertRegex(query, rf"^publish:{article.pk}:[0-9a-f]{{32}}$")
            check_permitted()
            [result] = self.results(query)
            self.assertEqual(result["id"], query)
            [[read, share]] = result["reply_markup"]["inline_keyboard"]
            self.assertEqual(read["callback_data"], f"lo:{article.pk}")
            self.assertEqual(share["switch_inline_query_chosen_chat"]["query"], str(article.pk))
            [shared] = self.results(str(article.pk), chat_type="group")
            self.assertEqual(shared["reply_markup"]["inline_keyboard"][0][0]["callback_data"], f"lr:{article.pk}")
            self.assertEqual(result["input_message_content"], {
                "message_text": "测试标题\n\n公开摘要", "link_preview_options": {"is_disabled": True},
            })
            self.assertNotIn(article.body, str(result))
            self.assertEqual(self.results(query, user=7703), [])
            self.assertEqual(self.results(query, chat_type="group"), [])
            with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(minutes=6)):
                self.assertEqual(self.results(query), [])
            return 19

        self.sender.side_effect = send
        publish_article(self.article, publisher=self.account)
        self.article.refresh_from_db()
        self.assertEqual(self.article.channel_message_id, 19)
        self.assertTrue(self.article.publication_via_inline)
        self.assertIsNone(self.article.publication_started_at)
        query = self.sender.call_args.kwargs["query"]
        self.assertEqual(self.results(query), [])
        chosen = {"chosen_inline_result": {
            "from": {"id": self.account.telegram_id}, "result_id": query, "inline_message_id": "published-card",
        }}
        self.assertIsNone(record_chosen_inline_result(chosen, self.bot, self.bot.telegram_id))
        self.assertFalse(TelegramReadingShareCard.objects.exists())
        self.assertFalse(TelegramReadingReward.objects.exists())
        for options in ({}, {"publisher": self.account}):
            with self.assertRaises(PublicationConflict):
                publish_article(self.article, **options)
        self.sender.assert_called_once()

    def test_changed_draft_revokes_query_and_send_permission(self):
        def change_draft(article, account, *, query, check_permitted):
            TelegramReadingArticle.objects.filter(pk=article.pk).update(
                title="另一个版本", updated_at=article.updated_at + timedelta(seconds=1),
            )
            self.assertEqual(self.results(query), [])
            check_permitted()
            self.fail("不能发布变更后的草稿")

        self.sender.side_effect = change_draft
        with self.assertRaises(PublicationConflict):
            publish_article(self.article, publisher=self.account)
        self.sender.assert_called_once()

    def test_expired_session_or_existing_bot_post_prevents_calling_adapter(self):
        accounts = TelegramLoginAccount.objects.filter(pk=self.account.pk)
        accounts.update(status="session_expired")
        with self.assertRaises(PublicationConflict):
            publish_article(self.article, publisher=self.account)
        accounts.update(status="logged_in")
        self.article.channel_message_id = 23
        self.article.save(update_fields=["channel_message_id"])
        with self.assertRaises(PublicationConflict):
            publish_article(self.article, publisher=self.account)
        self.sender.assert_not_called()

    def test_disabling_either_network_during_lookup_blocks_the_send(self):
        def revoke(article, account, *, query, check_permitted):
            NetworkSwitch.objects.filter(pk=key).update(enabled=False, version=2)
            check_permitted()
            self.fail("关闭网络后不能继续发帖")

        self.sender.side_effect = revoke
        for key in ("telegram", "telegram_account"):
            with self.subTest(key=key), self.assertRaises(TelegramNetworkDisabled):
                publish_article(self.article, publisher=self.account)
            self.article.refresh_from_db()
            self.assertIsNone(self.article.publication_started_at)
            NetworkSwitch.objects.filter(pk=key).update(enabled=True, version=3)
        self.assertEqual(self.sender.call_count, 2)

    def test_only_unknown_result_retains_the_claim_and_blocks_immediate_retry(self):
        self.sender.side_effect = [InlinePublishError("未取得匹配的内联卡片。"), PublicationUnknown()]
        with self.assertRaises(InlinePublishError):
            publish_article(self.article, publisher=self.account)
        self.article.refresh_from_db()
        self.assertIsNone(self.article.publication_started_at)
        with self.assertRaises(PublicationUnknown):
            publish_article(self.article, publisher=self.account)
        self.article.refresh_from_db()
        self.assertIsNotNone(self.article.publication_started_at)
        self.assertIsNone(self.article.channel_message_id)
        self.assertFalse(self.article.publication_via_inline)
        with self.assertRaises(PublicationConflict):
            publish_article(self.article, publisher=self.account)
        self.assertEqual(self.sender.call_count, 2)
