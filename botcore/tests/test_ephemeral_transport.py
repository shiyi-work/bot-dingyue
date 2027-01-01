"""离线核验频道按钮临时回复的接收范围和失败语义。"""

import json
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs

from django.test import SimpleTestCase

from botcore.bot.transport import (
    TelegramBotAPITransport, TelegramNetworkDisabled, TelegramRateLimited, TelegramReplyRejected,
)


class EphemeralTransportTests(SimpleTestCase):
    def setUp(self):
        self.network = self.enterContext(patch("botcore.network.network_enabled", return_value=True))
        self.enterContext(patch("botcore.bot.transport.check_telegram_runtime"))
        self.open = self.enterContext(patch("botcore.bot.transport.urllib.request.urlopen"))
        self.transport = TelegramBotAPITransport("synthetic-ephemeral-token", send_timeout=8)

    def test_only_callback_identifies_receiver_with_or_without_buttons(self):
        markup = {"inline_keyboard": [[{"text": "查看全文", "callback_data": "lr:1"}]]}
        for keyboard in (None, markup):
            with self.subTest(keyboard=keyboard):
                self.open.reset_mock()
                self.open.return_value = BytesIO(b'{"ok":true,"result":{"ephemeral_message_id":17}}')
                self.transport.send_ephemeral_message(
                    callback_query_id="9123456789012345678", text="仅当前读者可见", reply_markup=keyboard,
                )
                self.open.assert_called_once()
                request = self.open.call_args
                self.assertEqual(request.args, (f"{self.transport.base_url}/sendMessage",))
                self.assertEqual(request.kwargs["timeout"], 8)
                form = parse_qs(request.kwargs["data"].decode(), keep_blank_values=True)
                self.assertEqual(form["text"], ["仅当前读者可见"])
                self.assertNotIn("chat_id", form)
                self.assertEqual(json.loads(form["ephemeral_message_parameters"][0]), {
                    "callback_query_id": "9123456789012345678",
                })
                if keyboard:
                    self.assertEqual(json.loads(form["reply_markup"][0]), keyboard)
                else:
                    self.assertNotIn("reply_markup", form)

    def test_ephemeral_timeout_preserves_shorter_limits_and_normal_message_timeout(self):
        for limit in (60, 3):
            transport = TelegramBotAPITransport("synthetic", send_timeout=limit)
            self.open.side_effect = [BytesIO(b'{"ok":true}'), BytesIO(b'{"ok":true}')]
            transport.send_ephemeral_message(callback_query_id="17", text="临时回复")
            self.assertEqual(self.open.call_args.kwargs["timeout"], min(limit, 8))
            transport.send_message(101, "普通消息")
            self.assertEqual(self.open.call_args.kwargs["timeout"], limit)

    def test_missing_callback_or_disallowed_network_never_sends(self):
        for invalid in (None, 10, "", "  "):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.transport.send_ephemeral_message(callback_query_id=invalid, text="受限正文")
        self.network.return_value = False
        with self.assertRaises(TelegramNetworkDisabled):
            self.transport.send_ephemeral_message(callback_query_id="17", text="受限正文")
        self.open.assert_not_called()

    def test_failure_never_falls_back_to_ordinary_delivery(self):
        for failure, error in (
            (HTTPError("", 400, "expired", None, BytesIO()), TelegramReplyRejected),
            (HTTPError("", 403, "forbidden", None, BytesIO()), TelegramReplyRejected),
            (HTTPError("", 429, "limited", None, BytesIO()), TelegramRateLimited),
            (TimeoutError(), TimeoutError),
        ):
            with self.subTest(error=error):
                self.open.reset_mock()
                self.open.side_effect = failure
                with self.assertRaises(error):
                    self.transport.send_ephemeral_message(callback_query_id="17", text="受限正文")
                self.open.assert_called_once()
                self.assertNotIn("chat_id", parse_qs(self.open.call_args.kwargs["data"].decode()))
