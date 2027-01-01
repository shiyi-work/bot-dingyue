"""用本地 Telethon 类型和假客户端验证管理员内联发布。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from django.test import SimpleTestCase
from telethon import types

from botcore.bot.transport import TelegramNetworkDisabled
from botcore.models import TelegramBot, TelegramGroup, TelegramLoginAccount, TelegramReadingArticle
from botcore.reading import inline_publisher
from botcore.reading.inline_publisher import InlinePublishError, send_inline_article
from botcore.reading.services import PublicationConflict, PublicationUnknown
from botcore.services import telegram_accounts


QUERY = "publish:82:" + "a" * 32


def _buttons():
    return types.ReplyInlineMarkup([types.KeyboardButtonRow([
        types.KeyboardButtonCallback("查看全文", b"lo:82"),
        types.KeyboardButtonSwitchInline("分享解锁", "82", peer_types=[
            types.InlineQueryPeerTypeChat(), types.InlineQueryPeerTypeMegagroup(),
            types.InlineQueryPeerTypeBroadcast(),
        ]),
    ])])


class InlinePublisherTests(SimpleTestCase):
    def setUp(self):
        self.account = TelegramLoginAccount(telegram_id=9_000_001_101, status=TelegramLoginAccount.Status.LOGGED_IN)
        self.article = TelegramReadingArticle(
            pk=82, tier=TelegramReadingArticle.Tier.SHARE, title="标题", summary="公开摘要", body="受限正文",
            bot=TelegramBot(telegram_id=9_000_001_102, username="example_read_bot", enabled=True),
            channel=TelegramGroup(telegram_id=-1_000_000_000_123, group_type=TelegramGroup.GroupType.CHANNEL),
        )
        self.me = types.User(id=self.account.telegram_id, bot=False)
        self.channel = types.Channel(
            id=123, title="测试频道", photo=types.ChatPhotoEmpty(), date=None,
            broadcast=True, admin_rights=types.ChatAdminRights(post_messages=True),
        )
        self.bot = types.User(
            id=self.article.bot.telegram_id, bot=True, username="Example_Read_Bot", bot_inline_placeholder="文章",
        )
        self.preview = types.BotInlineMessageText("标题\n\n公开摘要", no_webpage=True, reply_markup=_buttons())
        self.result = types.BotInlineResult(
            QUERY, "article", self.preview, title="标题", description="限时阅读文章",
        )
        self.sent = types.Message(
            id=91, peer_id=types.PeerChannel(123), via_bot_id=self.bot.id,
            message="标题\n\n公开摘要", reply_markup=_buttons(),
        )
        self.item = SimpleNamespace(result=self.result, click=AsyncMock(return_value=self.sent))
        self.telegram = AsyncMock()
        self.telegram.get_me.return_value = self.me
        self.telegram.get_entity.side_effect = {
            self.article.channel.telegram_id: self.channel, "@example_read_bot": self.bot,
        }.__getitem__
        self.telegram.inline_query.return_value = [self.item]
        self.prepare = self.enterContext(
            patch.object(telegram_accounts, "prepare_logged_in_client", return_value=self.telegram)
        )

    def publish(self, query=QUERY, check=lambda: None):
        return send_inline_article(self.article, self.account, query=query, check_permitted=check)

    def test_admin_publishes_once_with_dedicated_query(self):
        self.assertEqual(self.publish(), self.sent.id)
        self.prepare.assert_called_once_with(self.account, request_retries=0)
        self.assertEqual(self.telegram.get_entity.await_args_list, [
            call(self.article.channel.telegram_id), call("@example_read_bot"),
        ])
        self.telegram.inline_query.assert_awaited_once_with(self.bot, QUERY, entity=self.channel)
        self.item.click.assert_awaited_once_with(entity=self.channel)
        self.telegram.get_messages.assert_awaited_once_with(self.channel, limit=0)
        self.telegram.disconnect.assert_awaited_once()

    def test_admin_with_no_history_access_is_stopped_before_sending(self):
        self.telegram.get_messages.side_effect = PermissionError("private-detail")
        with self.assertRaisesMessage(InlinePublishError, "无法读取目标频道历史"):
            self.publish()
        self.telegram.inline_query.assert_not_awaited()
        self.item.click.assert_not_awaited()

    def test_creator_can_publish_and_incomplete_receipt_is_read_back_by_id(self):
        self.channel.creator = True
        self.channel.admin_rights = None
        self.item.click.return_value = SimpleNamespace(id=self.sent.id)
        self.telegram.get_messages.return_value = self.sent
        self.assertEqual(self.publish(), self.sent.id)
        self.assertEqual(self.telegram.get_messages.await_args_list, [
            call(self.channel, limit=0), call(self.channel, ids=self.sent.id),
        ])
        self.item.click.assert_awaited_once()

    def test_empty_style_and_automatic_public_link_entities_are_plain_text(self):
        self.article.summary = "https://example.org"
        for message in (self.preview, self.sent):
            message.message = "标题\n\nhttps://example.org"
            message.entities = [types.MessageEntityUrl(4, len(self.article.summary))]
            for button in message.reply_markup.rows[0].buttons:
                button.style = types.KeyboardButtonStyle()
        self.assertEqual(self.publish(), self.sent.id)
        self.item.click.assert_awaited_once()

    def test_rejects_reader_and_other_article_queries_before_preparing_session(self):
        for query in ("82", "article:82:channel", QUERY.replace(":82:", ":83:"), QUERY[:-1]):
            with self.subTest(query=query), self.assertRaises(PublicationConflict):
                self.publish(query)
        self.prepare.assert_not_called()

    def test_disabled_expired_and_invalid_session_errors_are_sanitized(self):
        for error, expected in (
            (telegram_accounts.TelegramAccountError("private-detail", code="network_disabled"), TelegramNetworkDisabled),
            (telegram_accounts.TelegramAccountError("private-detail", code="session_invalid"), PublicationConflict),
            (ValueError("private-detail"), InlinePublishError),
        ):
            self.prepare.side_effect = error
            with self.subTest(expected=expected), self.assertRaises(expected) as caught:
                self.publish()
            self.assertNotIn("private-detail", str(caught.exception))
        self.telegram.connect.assert_not_awaited()

    def test_rejects_wrong_identity_channel_or_missing_permission_before_query(self):
        for obj, attribute, value in (
            (self.telegram, "get_me", AsyncMock(return_value=None)), (self.me, "bot", True), (self.me, "id", 1),
            (self.channel, "id", 124), (self.channel, "broadcast", False), (self.channel, "left", True),
            (self.channel.admin_rights, "post_messages", False), (self.channel, "admin_rights", None),
            (self.bot, "id", 1), (self.bot, "bot", False), (self.bot, "username", "other_bot"),
        ):
            with self.subTest(attribute=attribute), patch.object(obj, attribute, value):
                with self.assertRaises(PublicationConflict):
                    self.publish()
        self.telegram.inline_query.assert_not_awaited()
        self.item.click.assert_not_awaited()

    def test_rejects_missing_ambiguous_or_unsafe_cards_without_sending(self):
        read, share = self.preview.reply_markup.rows[0].buttons
        for obj, attribute, value in (
            (self.bot, "bot_inline_placeholder", None),
            (self.telegram, "inline_query", AsyncMock(return_value=[])),
            (self.telegram, "inline_query", AsyncMock(return_value=[self.item, self.item])),
            (self.result, "id", "article:82:channel"), (self.result, "title", "其他文章"),
            (self.result, "description", self.article.body), (self.result, "url", "https://example.org"),
            (self.preview, "message", self.article.body), (self.preview, "no_webpage", False),
            (self.preview, "entities", [types.MessageEntityTextUrl(0, 1, "https://example.org")]),
            (self.preview.reply_markup.rows[0], "buttons", [read, share, read]),
            (read, "style", types.KeyboardButtonStyle(icon=12)),
            (read, "text", self.article.body), (read, "data", b"lo:83"), (share, "query", "83"),
            (share, "same_peer", True), (share, "peer_types", [types.InlineQueryPeerTypePM()]),
        ):
            with self.subTest(attribute=attribute), patch.object(obj, attribute, value):
                with self.assertRaises(InlinePublishError):
                    self.publish()
        self.item.click.assert_not_awaited()

    def test_reader_callback_in_preview_stops_publication(self):
        self.preview.reply_markup.rows[0].buttons[0].data = b"lr:82"
        with self.assertRaises(InlinePublishError):
            self.publish()
        self.item.click.assert_not_awaited()

    def test_reader_callback_in_receipt_is_unknown_without_retry(self):
        self.sent.reply_markup.rows[0].buttons[0].data = b"lr:82"
        with self.assertRaises(PublicationUnknown):
            self.publish()
        self.item.click.assert_awaited_once()

    def test_permission_revoked_during_query_stops_before_send_and_disconnects(self):
        def check():
            if self.telegram.inline_query.await_count:
                raise TelegramNetworkDisabled

        with self.assertRaises(TelegramNetworkDisabled):
            self.publish(check=check)
        self.item.click.assert_not_awaited()
        self.telegram.disconnect.assert_awaited_once()

    def test_preflight_failure_is_sanitized_and_disconnects(self):
        self.telegram.connect.side_effect = OSError("private-detail")
        with self.assertRaises(InlinePublishError) as caught:
            self.publish()
        self.assertNotIn("private-detail", str(caught.exception))
        self.item.click.assert_not_awaited()
        self.telegram.disconnect.assert_awaited_once()

    def test_preflight_timeout_does_not_count_as_attempted_send(self):
        async def pending():
            await asyncio.Event().wait()

        self.telegram.connect.side_effect = pending
        with patch.object(inline_publisher, "PUBLISH_TIMEOUT_SECONDS", 0.05), self.assertRaises(InlinePublishError):
            self.publish()
        self.item.click.assert_not_awaited()
        self.telegram.disconnect.assert_awaited_once()

    def test_timeout_after_click_is_unknown_without_retry(self):
        async def pending(**kwargs):
            await asyncio.Event().wait()

        self.item.click.side_effect = pending
        with patch.object(inline_publisher, "PUBLISH_TIMEOUT_SECONDS", 0.2), self.assertRaises(PublicationUnknown):
            self.publish()
        self.item.click.assert_awaited_once()
        self.telegram.disconnect.assert_awaited_once()

    def test_bad_receipt_or_send_failure_is_unknown_without_retry(self):
        for obj, attribute, value in (
            (self.item, "click", AsyncMock(side_effect=OSError("private-detail"))),
            (self.item, "click", AsyncMock(return_value=None)),
            (self.sent, "id", 0), (self.sent, "peer_id", types.PeerChannel(124)),
            (self.sent, "via_bot_id", 2), (self.sent, "message", self.article.body),
            (self.sent.reply_markup.rows[0].buttons[1], "query", "83"),
        ):
            with self.subTest(attribute=attribute), patch.object(obj, attribute, value):
                self.item.click.reset_mock()
                with self.assertRaises(PublicationUnknown) as caught:
                    self.publish()
                self.assertNotIn("private-detail", str(caught.exception))
                self.item.click.assert_awaited_once()

    def test_cannot_confirm_with_another_message_on_readback(self):
        self.item.click.return_value = SimpleNamespace(id=self.sent.id + 1)
        self.telegram.get_messages.return_value = self.sent
        with self.assertRaises(PublicationUnknown):
            self.publish()
        self.item.click.assert_awaited_once()
        self.telegram.disconnect.assert_awaited_once()

    def test_permission_revoked_after_click_prevents_readback_and_keeps_result_unknown(self):
        def check():
            if self.item.click.await_count:
                raise PublicationConflict

        self.item.click.return_value = SimpleNamespace(id=self.sent.id)
        with self.assertRaises(PublicationUnknown):
            self.publish(check=check)
        self.item.click.assert_awaited_once()
        self.telegram.get_messages.assert_awaited_once_with(self.channel, limit=0)
        self.telegram.disconnect.assert_awaited_once()
