"""限时阅读文章、机器人参数和分享奖励的后台接口。"""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import F
from django.db.models.deletion import ProtectedError
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import generics, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from botcore.api.module_middleware import request_disabled_modules
from botcore.api.operator_access import backoffice_request_capabilities
from botcore.api.telegram_ids import TelegramIdField
from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER, TelegramNetworkDisabled, TelegramReplyRejected
from botcore.db_retry import retry_sqlite_write
from botcore.models import (
    ReadingPointEntry,
    ShopProduct,
    TelegramBot,
    TelegramBotGroup,
    TelegramGroup,
    TelegramLoginAccount,
    TelegramReadingArticle,
    TelegramReadingReward,
    TelegramReadingSettings,
    TelegramUser,
)
from botcore.reading.grants import GrantConflict, grant_article_access
from botcore.reading.inline_publisher import InlinePublishError
from botcore.reading.services import (
    MAX_CARD_HOURS,
    PublicationConflict,
    PublicationUnknown,
    next_article_version,
    public_summary,
    publication_busy,
    publish_article,
    reading_settings,
)
from botcore.tron.persistence import reserve_sqlite_write


def _reading_bot(request, *, lock: bool = False) -> TelegramBot:
    params = request.query_params.getlist("bot")
    payload = request.data if request.method == "PATCH" else {}
    if not isinstance(payload, dict):
        raise serializers.ValidationError({"detail": "请提交有效的阅读设置。"})
    if len(params) > 1 or (params and "bot" in payload and params[0] != str(payload["bot"])):
        raise serializers.ValidationError({"bot": "请指定唯一的机器人编号。"})
    raw = params[0] if params else str(payload.get("bot", ""))
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 19 or not 0 < int(raw) <= MAX_TELEGRAM_IDENTIFIER:
        raise serializers.ValidationError({"bot": "请指定有效的机器人编号。"})
    bots = TelegramBot.objects.filter(pk=int(raw))
    if lock:
        # 先锁机器人，再校验商品，避免旧客户端并发保存其他参数时覆盖已有绑定。
        reserve_sqlite_write(bots, "enabled")
        bots = bots.select_for_update()
    return generics.get_object_or_404(bots)


class ReadingArticleConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "文章已变更，请刷新后重新核对。"


_VERSION_FORMATS = ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z")


class ReadingArticleVersionSerializer(serializers.Serializer):
    # 独立校验，PATCH 的 partial=True 不能豁免版本字段。
    expected_updated_at = serializers.DateTimeField(input_formats=_VERSION_FORMATS)

    def validate_expected_updated_at(self, value):
        if value != self.instance.updated_at:
            raise ReadingArticleConflict()
        return value


class ReadingPublicationSerializer(ReadingArticleVersionSerializer):
    expected_telegram_bot_id = TelegramIdField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER)
    expected_channel_telegram_id = TelegramIdField(min_value=-MAX_TELEGRAM_IDENTIFIER, max_value=-1)

    def validate_expected_telegram_bot_id(self, value):
        if value != self.instance.bot.telegram_id:
            raise ReadingArticleConflict("机器人身份已变更，请刷新后重新核对。")
        return value

    def validate_expected_channel_telegram_id(self, value):
        if value != self.instance.channel.telegram_id:
            raise ReadingArticleConflict("目标频道已变更，请刷新后重新核对。")
        return value


class ReadingPublisherSerializer(serializers.Serializer):
    publisher_account = serializers.IntegerField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER)
    expected_publisher_telegram_id = TelegramIdField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER)
    expected_publisher_updated_at = serializers.DateTimeField(input_formats=_VERSION_FORMATS)


def _selected_publisher(request, article: TelegramReadingArticle) -> TelegramLoginAccount | None:
    if article.publication_via_inline:
        raise ReadingArticleConflict("已发布的内联卡片不能重复发布。")
    selection = ReadingPublisherSerializer(data=request.data)
    # 只有完全省略账号确认字段时才走原有 Bot API。缺项或空值均不能改变发送方式。
    if not selection.fields.keys() & request.data.keys():
        return None
    if "accounts.manage" not in backoffice_request_capabilities(request._request):
        raise PermissionDenied("使用频道管理员发布需要 Telegram 账号管理权限。")
    if "accounts" in request_disabled_modules(request._request):
        raise PermissionDenied("Telegram 账号模块已关闭。")
    selection.is_valid(raise_exception=True)
    if (
        article.tier != TelegramReadingArticle.Tier.SHARE
        or article.channel_message_id is not None or article.published_at is not None
    ):
        raise ReadingArticleConflict("仅未发布的「分享或付费」文章可以使用频道管理员发布。")
    data = selection.validated_data
    account = TelegramLoginAccount.objects.filter(pk=data["publisher_account"]).first()
    if (
        not account or account.status != TelegramLoginAccount.Status.LOGGED_IN
        or account.telegram_id != data["expected_publisher_telegram_id"]
        or account.updated_at != data["expected_publisher_updated_at"]
        or not account.session_string_plain.strip()
    ):
        raise ReadingArticleConflict("发布账号已变更或会话不可用，请刷新后重新核对。")
    return account


class ReadingArticleSerializer(serializers.ModelSerializer):
    bot_name = serializers.CharField(source="bot.name", read_only=True)
    public_summary = serializers.SerializerMethodField()
    channel_title = serializers.CharField(source="channel.title", read_only=True)
    channel_telegram_id = TelegramIdField(source="channel.telegram_id", read_only=True)

    class Meta:
        model = TelegramReadingArticle
        fields = [
            "id", "public_id", "bot", "bot_name", "channel", "channel_title", "channel_telegram_id",
            "channel_message_id", "title", "summary", "public_summary", "body", "tier", "enabled", "published_at",
            "publication_via_inline", "created_at", "updated_at",
        ]
        read_only_fields = [
            "public_id", "channel_message_id", "published_at", "publication_via_inline", "created_at", "updated_at",
        ]

    def get_public_summary(self, obj):
        return public_summary(obj)

    def validate_channel(self, value):
        if value.group_type != TelegramGroup.GroupType.CHANNEL:
            raise serializers.ValidationError("只能选择频道作为文章来源。")
        return value

    def validate_tier(self, value):
        if self.instance and self.instance.publication_via_inline and value != self.instance.tier:
            raise serializers.ValidationError("已发布的内联卡片不能更改阅读权限。")
        return value

    def validate(self, attrs):
        # 创建和 PUT 的必填关系由 DRF 先校验。PATCH 省略的字段沿用原归属。
        if self.instance is None:
            bot_id, channel_id = attrs["bot"].pk, attrs["channel"].pk
        else:
            bot_id, channel_id = self.instance.bot_id, self.instance.channel_id
            if "bot" in attrs and attrs["bot"].pk != bot_id:
                raise serializers.ValidationError({"bot": "已有文章不能更换机器人，请新建文章。"})
            if "channel" in attrs and attrs["channel"].pk != channel_id:
                raise serializers.ValidationError({"channel": "已有文章不能更换来源频道，请新建文章。"})
        if not TelegramGroup.objects.filter(pk=channel_id, group_type=TelegramGroup.GroupType.CHANNEL).exists():
            raise serializers.ValidationError({"channel": "只能选择频道作为文章来源。"})
        if not TelegramBotGroup.objects.filter(
            bot_id=bot_id, group_id=channel_id, group_type=TelegramGroup.GroupType.CHANNEL,
        ).exists():
            raise serializers.ValidationError({"channel": "该频道尚未被当前机器人记录，不能发布限时阅读文章。"})
        return attrs

    def update(self, instance, validated_data):
        # 编辑只写客户端声明的字段，保留发布状态、频道消息编号和旧客户端未提交的层级。
        if not TelegramReadingArticle.objects.filter(pk=instance.pk, updated_at=instance.updated_at).update(
            **validated_data, updated_at=next_article_version(instance),
        ):
            raise ReadingArticleConflict()
        instance.refresh_from_db()
        return instance


class ReadingSettingsSerializer(serializers.ModelSerializer):
    bot = serializers.PrimaryKeyRelatedField(queryset=TelegramBot.objects.all())
    paid_product = serializers.IntegerField(
        source="paid_product_id", min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER, allow_null=True, required=False,
    )

    class Meta:
        model = TelegramReadingSettings
        fields = [
            "bot", "rewards_enabled", "reward_minutes", "card_valid_hours", "daily_reward_limit",
            "cumulative_access_limit_minutes", "paid_product", "updated_at",
        ]
        read_only_fields = ["updated_at"]

    def validate_paid_product(self, value):
        if value is None:
            return None
        # 下架只阻止新绑定，允许原套餐的已购读者继续使用剩余有效期。
        products = ShopProduct.objects.select_for_update().filter(
            pk=value, bot_id=self.instance.bot_id, subscription_days__gt=0, service__isnull=True,
        )
        if value != self.instance.paid_product_id:
            products = products.filter(enabled=True)
        if not products.exists():
            raise serializers.ValidationError("请选择当前机器人已上架且未绑定其他服务的订阅商品。")
        return value

    def validate_card_valid_hours(self, value):
        if not 1 <= value <= MAX_CARD_HOURS:
            raise serializers.ValidationError(f"分享卡片有效期须为 1 至 {MAX_CARD_HOURS} 小时。")
        return value

    def validate(self, attrs):
        if attrs.get("reward_minutes", 1) <= 0:
            raise serializers.ValidationError({"reward_minutes": "必须为正整数。"})
        if attrs.get("daily_reward_limit", 1) != 1:
            raise serializers.ValidationError({"daily_reward_limit": "同一分享者在同一目标每天限领一次，北京时间 04:00 重置。"})
        if attrs.get("cumulative_access_limit_minutes", 1) == 0:
            raise serializers.ValidationError({"cumulative_access_limit_minutes": "请输入正整数或留空。"})
        return attrs


class ReadingRewardSerializer(serializers.ModelSerializer):
    bot_name = serializers.CharField(source="bot.name", read_only=True)
    channel_title = serializers.CharField(source="channel.title", read_only=True)
    sharer_telegram_id = TelegramIdField(source="sharer.telegram_id", read_only=True)
    clicker_present = serializers.SerializerMethodField()
    target_chat_instance = serializers.SerializerMethodField()

    class Meta:
        model = TelegramReadingReward
        fields = [
            "id", "bot", "bot_name", "channel", "channel_title", "sharer", "sharer_telegram_id",
            "clicker_present", "card", "target_chat_instance", "reward_date", "minutes", "created_at",
        ]
        read_only_fields = fields

    def get_clicker_present(self, obj):
        return bool(obj.clicker_id)

    def get_target_chat_instance(self, obj):
        # Telegram 的发送回执没有目标会话。保持旧接口的字符串类型。
        return obj.target_chat_instance or ""


class ReadingGrantSerializer(serializers.Serializer):
    expected_telegram_bot_id = TelegramIdField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER)
    request_id = serializers.UUIDField()
    user = serializers.IntegerField(min_value=1, max_value=MAX_TELEGRAM_IDENTIFIER)
    duration_minutes = serializers.IntegerField(min_value=1, max_value=525600)

    def validate_request_id(self, value):
        if not isinstance(self.initial_data["request_id"], str):
            raise serializers.ValidationError("请提交 UUID 格式的授权请求编号。")
        return value


class TelegramReadingArticleViewSet(viewsets.ModelViewSet):
    queryset = TelegramReadingArticle.objects.select_related("bot", "channel").order_by("-updated_at", "-id")
    serializer_class = ReadingArticleSerializer
    filterset_fields = ["bot", "channel", "tier", "enabled"]
    search_fields = ["title", "summary", "body", "channel__title", "channel__username"]
    ordering_fields = ["created_at", "updated_at", "published_at", "title"]
    backoffice_permissions = {
        "list": "reading.read", "retrieve": "reading.read", "create": "reading.manage",
        "update": "reading.manage", "partial_update": "reading.manage", "destroy": "reading.manage",
        "publish": "reading.manage", "grant": "reading.manage",
    }

    def _locked_article(self):
        # SQLite 要在读取发布标记之前保留写锁，MySQL 仅锁文章行。
        articles = self.filter_queryset(self.get_queryset()).select_related(None)
        reserve_sqlite_write(TelegramReadingArticle.objects.filter(pk__isnull=True), "enabled")
        article = generics.get_object_or_404(articles.select_for_update(), pk=self.kwargs["pk"])
        self.check_object_permissions(self.request, article)
        if publication_busy(article):
            raise ReadingArticleConflict("文章正在发布，请稍后再试。")
        return article

    @retry_sqlite_write
    @transaction.atomic
    def update(self, request, *args, **kwargs):
        article = self._locked_article()
        ReadingArticleVersionSerializer(article, data=request.data).is_valid(raise_exception=True)
        serializer = self.get_serializer(article, data=request.data, partial=kwargs.get("partial", False))
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response(serializer.data)

    @retry_sqlite_write
    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        try:
            self.perform_destroy(self._locked_article())
        except ProtectedError:
            return Response({"detail": "已有分享奖励，请改为停用。"}, status=status.HTTP_409_CONFLICT)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def publish(self, request, pk=None):
        article = self.get_object()
        ReadingPublicationSerializer(article, data=request.data).is_valid(raise_exception=True)
        publisher = _selected_publisher(request, article)
        try:
            article = publish_article(article, publisher=publisher) if publisher else publish_article(article)
        except PublicationConflict as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except PublicationUnknown:
            return Response(
                {"detail": "无法确认发布结果，请先核对频道消息。确认未发出后，至少等待 5 分钟再试。"},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except TelegramNetworkDisabled as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except TelegramReplyRejected as exc:
            return Response({"detail": f"Telegram 拒绝发布，状态码 {exc.status_code}。"}, status=status.HTTP_502_BAD_GATEWAY)
        except InlinePublishError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        except (OSError, RuntimeError, ValueError) as exc:
            return Response({"detail": f"发布失败：{type(exc).__name__}。"}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(self.get_serializer(article).data)

    @action(detail=True, methods=["post"])
    def grant(self, request, pk=None):
        article = self.get_object()
        serializer = ReadingGrantSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            receipt, replayed = grant_article_access(
                article,
                expected_telegram_bot_id=data["expected_telegram_bot_id"],
                request_id=data["request_id"],
                user=data["user"],
                duration_minutes=data["duration_minutes"],
            )
        except (TelegramBot.DoesNotExist, TelegramReadingArticle.DoesNotExist, TelegramUser.DoesNotExist):
            raise NotFound("机器人、文章或用户不存在。") from None
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"detail": exc.messages[0]}) from exc
        except GrantConflict as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response({
            "request_id": str(receipt.pk), "replayed": replayed, "user": receipt.user_id,
            "channel": receipt.channel_id, "expires_at": receipt.expires_at,
        })


class TelegramReadingRewardViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = TelegramReadingReward.objects.filter(
        telegram_bot_id__gt=0, telegram_bot_id=F("bot__telegram_id"),
    ).select_related("bot", "channel", "sharer", "clicker", "card")
    serializer_class = ReadingRewardSerializer
    filterset_fields = ["bot", "channel", "reward_date"]
    ordering_fields = ["created_at", "reward_date", "minutes"]
    backoffice_permissions = "reading.read"


class ReadingPointEntrySerializer(serializers.ModelSerializer):
    bot = serializers.IntegerField(source="account.bot_id", read_only=True)
    user = serializers.IntegerField(source="account.user_id", read_only=True)
    telegram_user_id = TelegramIdField(source="account.user.telegram_id", read_only=True)

    class Meta:
        model = ReadingPointEntry
        fields = (
            "id", "bot", "user", "telegram_user_id", "kind", "delta", "balance_after",
            "checkin_date", "expires_at", "created_at",
        )
        read_only_fields = fields


@method_decorator(never_cache, name="dispatch")
class ReadingPointEntryList(generics.ListAPIView):
    backoffice_permissions = "reading.read"
    serializer_class = ReadingPointEntrySerializer
    filter_backends = ()

    def get_queryset(self):
        bot = _reading_bot(self.request)
        # 同一后台机器人换绑 Telegram 账号后不显示旧身份的积分流水。
        return ReadingPointEntry.objects.filter(
            account__bot=bot, account__telegram_bot_id=F("account__bot__telegram_id"),
        ).select_related("account__user").order_by("-created_at", "-pk")


class TelegramReadingSettingsView(APIView):
    backoffice_permissions = {"get": "reading.read", "patch": "reading.manage"}

    def get(self, request):
        settings = reading_settings(_reading_bot(request))
        return Response(ReadingSettingsSerializer(settings).data)

    @retry_sqlite_write
    @transaction.atomic
    def patch(self, request):
        if isinstance(request.data, dict) and "paid_product" in request.data:
            if "commerce.products.manage" not in backoffice_request_capabilities(request._request):
                raise PermissionDenied("绑定付费阅读订阅需要商品管理权限。")
        bot = _reading_bot(request, lock=True)
        settings = reading_settings(bot)
        serializer = ReadingSettingsSerializer(settings, data={**request.data, "bot": bot.pk}, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)
