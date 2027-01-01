import json
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from http.client import HTTPException
from time import monotonic
from typing import Any, Protocol
from urllib.error import HTTPError

MAX_TELEGRAM_IDENTIFIER = 2**63 - 1
DEFAULT_RATE_LIMIT_SECONDS = 30
_delivery_deadline: ContextVar[float | None] = ContextVar("delivery_deadline", default=None)


@contextmanager
def temporary_delivery_budget():
    """自动展示涉及多次请求，共用等待预算，避免连续超时拖延同批按钮回调。"""
    token = _delivery_deadline.set(monotonic() + 10)
    try:
        yield
    finally:
        _delivery_deadline.reset(token)


def is_valid_update_id(value: Any) -> bool:
    """Check that the update identifier fits Telegram's positive integer range."""
    return type(value) is int and 0 < value <= MAX_TELEGRAM_IDENTIFIER


def telegram_bot_id_from_token(token: str) -> int:
    """本地解析令牌的公开机器人 ID，无法识别时返回 0。"""
    # 前缀是公开的机器人 ID，更换令牌后仍保持不变。
    prefix, separator, _ = token.partition(":")
    if separator and len(prefix) <= 19 and prefix.isascii() and prefix.isdecimal():
        bot_id = int(prefix)
        if bot_id <= MAX_TELEGRAM_IDENTIFIER:
            return bot_id
    return 0


class TelegramReplyRejected(RuntimeError):
    """Represent a definitive Telegram rejection of an outgoing reply."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"Telegram rejected the reply (HTTP {status_code})")


class TelegramCredentialsRejected(RuntimeError):
    """Telegram 拒绝当前机器人令牌。"""


class TelegramNetworkDisabled(RuntimeError):
    """网络开关已关闭，当前请求尚未发出。"""


def check_telegram_runtime() -> None:
    """检查轮询与投递的实时开关，不能复用处理更新时冻结的菜单快照。"""
    from django.db import DatabaseError

    from botcore.models import ModuleSwitch

    try:
        paused = ModuleSwitch.objects.filter(pk="telegram", enabled=False).exists()
    except DatabaseError:
        raise TelegramNetworkDisabled("暂时无法读取机器人轮询与投递开关，已暂停请求。") from None
    if paused:
        raise TelegramNetworkDisabled("机器人轮询与投递已暂停，请在模块管理检查开关。")


class TelegramRateLimited(HTTPError):
    """携带 Telegram 的重试间隔，省略请求地址和响应原文。"""

    def __init__(self, retry_after: object = None) -> None:
        self.retry_after = (
            min(retry_after, 365 * 86400)
            if type(retry_after) is int and retry_after > 0
            else DEFAULT_RATE_LIMIT_SECONDS
        )
        super().__init__("", 429, "Telegram rate limit exceeded", None, None)

    @classmethod
    def from_body(cls, body: object) -> "TelegramRateLimited":
        parameters = body.get("parameters") if isinstance(body, dict) else None
        return cls(parameters.get("retry_after") if isinstance(parameters, dict) else None)


def _valid_channel_reader(chat_id: Any, receiver_user_id: Any) -> bool:
    return type(chat_id) is int and is_valid_update_id(-chat_id) and is_valid_update_id(receiver_user_id)


def _valid_ephemeral_id(value: Any) -> bool:
    # TDLib 的 EphemeralMessageId 使用正 int32，零表示没有临时编号。
    return type(value) is int and 0 < value < 2**31


@dataclass(frozen=True)
class EphemeralReceipt:
    chat_id: int
    receiver_user_id: int
    ephemeral_message_id: int

    @classmethod
    def from_response(cls, result: Any) -> "EphemeralReceipt | None":
        """只提取可核验的频道临时消息编号，不保留消息内容和用户资料。"""
        if not isinstance(result, dict):
            return None
        chat, receiver = result.get("chat"), result.get("receiver_user")
        ephemeral_id = result.get("ephemeral_message_id")
        # 定时消息也可能返回 message_id=0，须同时核对频道、接收者和临时编号。
        if (
            type(result.get("message_id")) is not int or result["message_id"] != 0
            or not isinstance(chat, dict) or chat.get("type") != "channel"
            or not isinstance(receiver, dict) or receiver.get("is_bot") is not False
            or not _valid_channel_reader(chat.get("id"), receiver.get("id"))
            or not _valid_ephemeral_id(ephemeral_id)
        ):
            return None
        return cls(chat["id"], receiver["id"], ephemeral_id)


class TelegramTransport(Protocol):
    """收取 Telegram 更新、发送回复，以及确认按钮点击。"""

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        *,
        entities: list[dict[str, Any]] | None = None,
    ) -> None: ...

    def send_ephemeral_message(
        self, *, callback_query_id: str, text: str, reply_markup: dict[str, Any] | None = None,
        replace_original: bool = False,
    ) -> EphemeralReceipt | None: ...

    def send_ephemeral_placeholder(self, chat_id: int, receiver_user_id: int, message_id: int) -> int: ...

    def edit_ephemeral_text(
        self, chat_id: int, receiver_user_id: int, ephemeral_message_id: int, text: str,
    ) -> None: ...

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        *,
        entities: list[dict[str, Any]] | None = None,
    ) -> None: ...

    def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]: ...

    def is_channel_member(self, channel_id: int, user_id: int) -> bool: ...

    def answer_callback_query(self, callback_query_id: str, *, text: str = "") -> None: ...

    def answer_inline_query(
        self, inline_query_id: str, results: list[dict[str, Any]], *, cache_time: int = 0,
        is_personal: bool = True,
    ) -> None: ...


@dataclass(frozen=True)
class TelegramBotIdentity:
    """Public bot identity returned by Telegram."""

    telegram_id: int
    name: str
    username: str | None


class TelegramBotAPITransport:
    """Wrap Telegram Bot API operations for a configured token."""

    def __init__(
        self, token: str, api_base: str = "https://api.telegram.org", *, send_timeout: int = 60,
    ) -> None:
        self.base_url = f"{api_base.rstrip('/')}/bot{token}"
        self.send_timeout = send_timeout
        self.telegram_bot_id = telegram_bot_id_from_token(token)
        self.polling_permitted: Callable[[], bool] | None = None

    @staticmethod
    def _unchanged_edit(method: str, status: int, body: object) -> bool:
        # 超时重试或重复点击可能再次提交同一内容，只有编辑原消息时可视为已完成。
        if method != "editMessageText" or status != 400 or not isinstance(body, dict):
            return False
        description = body.get("description")
        if not isinstance(description, str):
            return False
        reason = description.lower().removeprefix("bad request: ").partition(":")[0]
        return reason.strip() == "message is not modified"

    def _request(self, method: str, payload: dict[str, Any]) -> Any:
        from botcore.network import network_enabled

        data = urllib.parse.urlencode(payload).encode()
        # 资料查询和按钮确认共用轮询线程，缩短超时以减少对消息处理的等待。
        timeout = 10 if method in {"getMe", "getChatMember", "answerCallbackQuery", "answerInlineQuery"} else 60
        outbound_message = method in {"sendMessage", "copyMessage", "editMessageText", "editEphemeralMessageText"}
        ephemeral = "ephemeral_message_parameters" in payload or method == "editEphemeralMessageText"
        if outbound_message:
            timeout = self.send_timeout
            if ephemeral:
                # 15 秒投递窗口内还需确认按钮回调，避免一次长等待阻塞后续更新。
                timeout = min(timeout, 8)
        report_rate_limit = outbound_message or method in {"getMe", "getChatMember"}
        # 已建立的传输对象也须遵守刚保存的开关。关网发生在请求前，可安全保留待发状态。
        if not network_enabled("telegram"):
            raise TelegramNetworkDisabled("Telegram 网络访问未启用。")
        check_telegram_runtime()
        if self.polling_permitted is not None and not self.polling_permitted():
            raise TelegramNetworkDisabled(
                "当前轮询已失效。请在机器人管理核对启停和凭证，在模块管理和运行设置核对开关是否变更。"
            )
        deadline = _delivery_deadline.get()
        if deadline is not None:
            timeout = min(timeout, deadline - monotonic())
            if timeout <= 0:
                raise TimeoutError("临时消息投递已超时。")
        try:
            with urllib.request.urlopen(f"{self.base_url}/{method}", data=data, timeout=timeout) as response:
                body = json.load(response)
        except HTTPError as exc:
            edit_error = exc.code == 400 and method == "editMessageText"
            if not (edit_error or (exc.code == 429 and report_rate_limit)):
                if ephemeral:
                    # 上游错误可能回显正文和带令牌的 URL。只保留分流所需的状态码。
                    with exc:
                        raise HTTPError("", exc.code, "Telegram ephemeral request failed", None, None) from None
                raise
            with exc:
                try:
                    body = json.loads(exc.read(16_384))
                except (HTTPException, OSError, ValueError):
                    body = None
            if exc.code == 429:
                raise TelegramRateLimited.from_body(body) from None
            if self._unchanged_edit(method, exc.code, body):
                return None
            raise TelegramReplyRejected(exc.code) from None
        if not isinstance(body, dict):
            raise ValueError("Invalid Telegram API response")
        if body.get("ok") is not True:
            if body.get("error_code") == 401:
                raise TelegramCredentialsRejected(f"Telegram API request failed: {method}")
            if report_rate_limit and body.get("error_code") == 429:
                raise TelegramRateLimited.from_body(body)
            if (outbound_message or method == "answerInlineQuery") and body.get("error_code") in (400, 403):
                if self._unchanged_edit(method, body["error_code"], body):
                    return None
                raise TelegramReplyRejected(body["error_code"])
            raise RuntimeError(f"Telegram API request failed: {method}")
        return body.get("result")

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        *,
        entities: list[dict[str, Any]] | None = None,
    ) -> None:
        self._request_message("sendMessage", self._text_payload(chat_id, text, reply_markup, entities))

    def send_ephemeral_message(
        self, *, callback_query_id: str, text: str, reply_markup: dict[str, Any] | None = None,
        replace_original: bool = False,
    ) -> EphemeralReceipt | None:
        """仅向点按钮的客户端发送临时回复，拒绝或超时均不改发普通消息。"""
        if not isinstance(callback_query_id, str) or not callback_query_id.strip():
            raise ValueError("临时回复需要按钮回调编号。")
        # 省略会话和收件人，即使服务端不支持临时消息，也没有可投递正文的普通目标。
        parameters: dict[str, Any] = {"callback_query_id": callback_query_id}
        if replace_original:
            parameters["replace_callback_query_message"] = True
        payload = {
            "text": text,
            "protect_content": "true",
            "link_preview_options": json.dumps({"is_disabled": True}),
            "ephemeral_message_parameters": json.dumps(parameters),
        }
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        return EphemeralReceipt.from_response(self._request_message("sendMessage", payload))

    def send_ephemeral_placeholder(self, chat_id: int, receiver_user_id: int, message_id: int) -> int:
        """只向原帖回复固定提示。即使服务端忽略临时参数，也不会公开正文。"""
        if not _valid_channel_reader(chat_id, receiver_user_id):
            raise ValueError("无效的频道或用户编号。")
        if not is_valid_update_id(message_id):
            raise ValueError("无效的原帖编号。")
        result = self._request_message("sendMessage", {
            "chat_id": chat_id,
            "text": "已解锁，请点原帖「查看全文」。",
            "protect_content": "true",
            "ephemeral_message_parameters": json.dumps({"receiver_user_id": receiver_user_id}),
            "reply_parameters": json.dumps({"message_id": message_id, "allow_sending_without_reply": False}),
        })
        receipt = EphemeralReceipt.from_response(result)
        if not receipt or receipt.chat_id != chat_id or receipt.receiver_user_id != receiver_user_id:
            raise ValueError("无法确认临时消息接收范围。")
        return receipt.ephemeral_message_id

    def edit_ephemeral_text(
        self, chat_id: int, receiver_user_id: int, ephemeral_message_id: int, text: str,
    ) -> None:
        """正文只能编辑刚确认的本人临时消息，绝不改发普通消息。"""
        if not _valid_channel_reader(chat_id, receiver_user_id):
            raise ValueError("无效的频道或用户编号。")
        if not _valid_ephemeral_id(ephemeral_message_id):
            raise ValueError("无效的临时消息编号。")
        confirmed = self._request_message("editEphemeralMessageText", {
            "chat_id": chat_id,
            "receiver_user_id": receiver_user_id,
            "ephemeral_message_id": ephemeral_message_id,
            "text": text,
            "link_preview_options": json.dumps({"is_disabled": True}),
        })
        if confirmed is not True:
            raise ValueError("无法确认临时消息已更新。")

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        *,
        entities: list[dict[str, Any]] | None = None,
    ) -> None:
        payload = self._text_payload(chat_id, text, reply_markup, entities)
        payload["message_id"] = message_id
        self._request_message("editMessageText", payload)

    def send_message_with_id(
        self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None,
    ) -> int:
        payload = self._text_payload(chat_id, text, reply_markup)
        return self._message_id(self._request_message("sendMessage", payload))

    @staticmethod
    def _text_payload(
        chat_id: int, text: str, reply_markup: dict[str, Any] | None,
        entities: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        if entities:
            payload["entities"] = json.dumps(entities)
            if any(entity.get("type") == "text_link" for entity in entities):
                payload["link_preview_options"] = json.dumps({"is_disabled": True})
        return payload

    def copy_message(
        self, chat_id: int, from_chat_id: int, message_id: int, *, reply_to_message_id: int | None = None,
    ) -> int:
        payload: dict[str, Any] = {"chat_id": chat_id, "from_chat_id": from_chat_id, "message_id": message_id}
        if reply_to_message_id is not None:
            payload["reply_parameters"] = json.dumps({
                "message_id": reply_to_message_id, "allow_sending_without_reply": True,
            })
        return self._message_id(self._request_message("copyMessage", payload))

    def _request_message(self, method: str, payload: dict[str, Any]) -> Any:
        try:
            return self._request(method, payload)
        except HTTPError as exc:
            if exc.code in (400, 403):
                raise TelegramReplyRejected(exc.code) from None
            raise

    @staticmethod
    def _message_id(result: Any) -> int:
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if not is_valid_update_id(message_id):
            raise ValueError("Invalid Telegram message ID")
        return message_id

    def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        from botcore.modules import module_enabled
        from botcore.network import network_enabled

        # 停用推送时仍须处理解除授权事件，避免再次开启后沿用已撤销的连接。
        allowed = ["message", "callback_query", "business_connection"]
        if module_enabled("reading"):
            allowed.extend(["inline_query", "chosen_inline_result", "channel_post"])
        if network_enabled("private_notice") and module_enabled("private_notices"):
            allowed.append("business_message")
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": json.dumps(allowed),
        }
        if offset is not None:
            payload["offset"] = offset
        updates = self._request("getUpdates", payload)
        if not isinstance(updates, list) or any(
            not isinstance(update, dict) or not is_valid_update_id(update.get("update_id"))
            for update in updates
        ):
            raise ValueError("Invalid Telegram update batch")
        return updates

    def is_channel_member(self, channel_id: int, user_id: int) -> bool:
        """实时核验指定频道的读者。无法验证时抛错，由调用方暂停发放全文。"""
        if not _valid_channel_reader(channel_id, user_id):
            raise ValueError("无效的频道或用户编号。")
        result = self._request("getChatMember", {"chat_id": channel_id, "user_id": user_id})
        user = result.get("user") if isinstance(result, dict) else None
        if (
            not isinstance(user, dict) or not is_valid_update_id(user.get("id"))
            or user["id"] != user_id or user.get("is_bot") is not False
        ):
            raise ValueError("无法确认频道成员身份。")
        status = result.get("status")
        if status in ("creator", "administrator", "member"):
            return True
        if status == "restricted" and type(result.get("is_member")) is bool:
            return result["is_member"]
        if status in ("left", "kicked"):
            return False
        raise ValueError("无法确认频道成员状态。")

    def answer_callback_query(self, callback_query_id: str, *, text: str = "") -> None:
        """确认按钮点击，让 Telegram 客户端结束等待动画。"""
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        self._request("answerCallbackQuery", payload)

    def answer_inline_query(
        self, inline_query_id: str, results: list[dict[str, Any]], *, cache_time: int = 0,
        is_personal: bool = True,
    ) -> None:
        """返回只含公开摘要的内联结果。"""
        if not isinstance(inline_query_id, str) or not inline_query_id:
            raise ValueError("Invalid inline query identifier")
        if type(cache_time) is not int or not 0 <= cache_time <= 86400:
            raise ValueError("Invalid inline query cache time")
        if not isinstance(results, list):
            raise ValueError("Invalid inline query results")
        # 已过期的查询会被明确拒绝，不能反复重放而挡住后续阅读回调。
        self._request_message("answerInlineQuery", {
            "inline_query_id": inline_query_id,
            "results": json.dumps(results, ensure_ascii=False, separators=(",", ":")),
            "cache_time": cache_time,
            "is_personal": "true" if is_personal else "false",
        })

    def get_me(self) -> TelegramBotIdentity:
        """查询公开身份，校验成功后将本传输的机器人 ID 更新为 Telegram 返回值。"""
        profile = self._request("getMe", {})
        if not isinstance(profile, dict) or profile.get("is_bot") is not True:
            raise ValueError("Invalid Telegram bot profile")
        telegram_id = profile.get("id")
        first_name = profile.get("first_name")
        last_name = profile.get("last_name") or ""
        username = profile.get("username")
        if (
            type(telegram_id) is not int or not 0 < telegram_id <= MAX_TELEGRAM_IDENTIFIER
            or not isinstance(first_name, str) or not first_name.strip()
            or not isinstance(last_name, str)
            or (username is not None and not isinstance(username, str))
        ):
            raise ValueError("Invalid Telegram bot profile")
        self.telegram_bot_id = telegram_id
        name = f"{first_name} {last_name}".strip()
        return TelegramBotIdentity(telegram_id, name, username or None)
