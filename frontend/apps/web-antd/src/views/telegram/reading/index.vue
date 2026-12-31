<script setup lang="ts">
import type { TableColumnsType, TablePaginationConfig } from 'ant-design-vue';

import type { DrfPaginatedResponse, PaginatedQuery } from '#/api/pagination';
import type { TelegramBot } from '#/api/telegram-bots';
import type { TelegramGroup } from '#/api/telegram-directory';
import type {
  TelegramReadingArticle,
  TelegramReadingArticlePayload,
  TelegramReadingReward,
  TelegramReadingSettings,
  TelegramReadingTier,
} from '#/api/telegram-reading';

import { computed, h, reactive, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';

import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  InputNumber,
  message,
  Modal,
  Radio,
  Switch,
  Table,
  Tabs,
  Tag,
} from 'ant-design-vue';
import dayjs from 'dayjs';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { getTelegramBotApi, getTelegramBotsApi } from '#/api/telegram-bots';
import {
  getTelegramGroupApi,
  getTelegramGroupsApi,
} from '#/api/telegram-directory';
import {
  createTelegramReadingArticleApi,
  deleteTelegramReadingArticleApi,
  getTelegramReadingArticlesApi,
  getTelegramReadingRewardsApi,
  getTelegramReadingSettingsApi,
  grantTelegramReadingArticleApi,
  publishTelegramReadingArticleApi,
  updateTelegramReadingArticleApi,
  updateTelegramReadingSettingsApi,
} from '#/api/telegram-reading';
import { useAuthStore } from '#/store';

import { changedFields } from '../changed-fields';
import ManagementPage from '../components/management-page.vue';
import EntitySelect from '../entity-select.vue';
import { useEntityOptions } from '../use-entity-options';
import { useLatestList } from '../use-latest-list';
import ForwardGroupField from './forward-group-field.vue';
import { useGrantPending } from './grant-pending';
import PaidProductField from './paid-product-field.vue';
import PointsLedger from './points-ledger.vue';

const auth = useAuthStore();
const route = useRoute();
const router = useRouter();

const allowed = computed(
  () => auth.can('reading.read') && auth.moduleEnabled('reading'),
);
const canManage = computed(
  () => auth.can('reading.manage') && auth.moduleEnabled('reading'),
);
const canBindProduct = computed(
  () =>
    canManage.value &&
    auth.can('commerce.products.manage') &&
    auth.moduleEnabled('commerce') &&
    auth.moduleEnabled('products'),
);
const activeTab = shallowRef('articles');
const tiers = {
  free: {
    name: '免费订阅',
    help: '关注来源频道后可读。请先将机器人设为频道管理员，以便核验关注状态。',
    color: 'green',
  },
  points: {
    name: '积分订阅',
    help: '100 积分可兑换 10 天，在本机器人所有频道通用。分享奖励和手工授权只在来源频道有效。',
    color: 'blue',
  },
  paid: {
    name: '付费订阅',
    help: '购买绑定的商城订阅商品后，可阅读此机器人所有频道的付费文章。',
    color: 'gold',
  },
  share: {
    name: '分享或付费',
    help: '分享这篇文章并通过核验后，分享者只能限时阅读这一篇。有效付费订阅者可直接阅读。分享其他文章、关注、积分兑换和手工授权均不能解锁。',
    color: 'purple',
  },
} satisfies Record<
  TelegramReadingTier,
  { color: string; help: string; name: string }
>;

const bots = reactive(
  useEntityOptions({
    find: getTelegramBotApi,
    label: (bot: TelegramBot) => `${bot.name} · #${bot.id}`,
    list: getTelegramBotsApi,
  }),
);
const botId = computed(() => bots.selected?.value);

const channels = reactive(
  useEntityOptions({
    find: async (id: number) => {
      const bot = botId.value;
      if (!bot) return;
      const group = await getTelegramGroupApi(id, bot);
      return group.bot === bot && group.group_type === 'channel'
        ? group
        : undefined;
    },
    label: (group: TelegramGroup) => group.title || String(group.telegram_id),
    list: async (params) => {
      const bot = botId.value;
      if (!bot) return { count: 0, next: null, previous: null, results: [] };
      const result = await getTelegramGroupsApi({
        ...params,
        bot,
        group_type: 'channel',
      });
      return {
        ...result,
        results: result.results.filter(
          (item) => item.bot === bot && item.group_type === 'channel',
        ),
      };
    },
  }),
);
const channelId = computed(() => channels.selected?.value);
// 路由指定了频道时，只有精确核对成功才能显示列表或写入入口。
const channelUnresolved = computed(
  () => route.query.channel !== undefined && !channelId.value,
);

const articles = useReadingList<TelegramReadingArticle>(
  getTelegramReadingArticlesApi,
);
const rewards = useReadingList<TelegramReadingReward>(
  getTelegramReadingRewardsApi,
);
const settingsLoading = shallowRef(false);
const savingSettings = shallowRef(false);
const settings = shallowRef<TelegramReadingSettings>();
const shareNotice = computed(() => {
  const saved = settings.value;
  if (!saved)
    return settingsLoading.value
      ? '正在读取阅读设置…'
      : '无法核对分享奖励和订阅商品，请在「阅读设置」重新加载。';
  if (!saved.rewards_enabled)
    return saved.paid_product
      ? '分享奖励已关闭。有效付费订阅者仍可直接阅读，已有分享时长仍然有效。'
      : '分享奖励已关闭，且未绑定订阅商品。请在「阅读设置」开启至少一种解锁方式，否则新读者无法阅读。';
  const minutes = Math.min(
    saved.reward_minutes,
    saved.cumulative_access_limit_minutes ?? saved.reward_minutes,
  );
  const duration =
    minutes % 60 === 0 ? `${minutes / 60} 小时` : `${minutes} 分钟`;
  const notice = `分享核验通过后，本篇可读 ${duration}。多次奖励不叠加，以最晚到期时间为准。`;
  return saved.paid_product
    ? notice
    : `${notice}未绑定订阅商品，目前只能通过分享解锁。`;
});
const settingsDraft = reactive({
  card_valid_hours: 48,
  cumulative_access_limit_minutes: undefined as number | undefined,
  paid_product: null as null | number,
  reward_minutes: 360,
  rewards_enabled: true,
});
const bindingChanged = computed(
  () =>
    canBindProduct.value &&
    settingsDraft.paid_product !== (settings.value?.paid_product ?? null),
);
watch(canBindProduct, (allowed) => {
  if (!allowed)
    settingsDraft.paid_product = settings.value?.paid_product ?? null;
});
let request = 0;

const editorOpen = shallowRef(false);
const editorSaving = shallowRef(false);
const editingArticle = shallowRef<TelegramReadingArticle>();
const editorDraft = reactive<Required<TelegramReadingArticlePayload>>({
  body: '',
  bot: 0,
  channel: 0,
  enabled: true,
  forward_group: null,
  summary: '',
  tier: 'points',
  title: '',
});

const grantOpen = shallowRef(false);
const grantSaving = shallowRef(false);
const grantArticle = shallowRef<TelegramReadingArticle>();
const grantDraft = reactive({ duration_minutes: 60, user: 0 });
const telegramBotIdentity = shallowRef('');
const {
  checking: checkingGrant,
  pendingGrantId,
  reserve: reserveGrant,
  unavailable: grantUnavailable,
} = useGrantPending(() => {
  const article = grantArticle.value;
  if (
    !grantOpen.value ||
    !article ||
    !telegramBotIdentity.value ||
    !grantDraft.user
  )
    return;
  return {
    article: article.id,
    bot: article.bot,
    channel: article.channel,
    duration: grantDraft.duration_minutes,
    operator: auth.session?.user?.id ?? null,
    telegramBotId: telegramBotIdentity.value,
    user: grantDraft.user,
  };
});

const articleColumns: TableColumnsType<TelegramReadingArticle> = [
  { title: '标题', dataIndex: 'title', key: 'title', width: 240 },
  {
    title: '频道',
    dataIndex: 'channel_title',
    key: 'channel_title',
    width: 180,
  },
  { title: '阅读权限', dataIndex: 'tier', key: 'tier', width: 112 },
  { title: '状态', dataIndex: 'enabled', key: 'enabled', width: 100 },
  {
    title: '发布状态',
    dataIndex: 'published_at',
    key: 'published_at',
    width: 160,
  },
  { title: '更新时间', dataIndex: 'updated_at', key: 'updated_at', width: 160 },
  { title: '操作', key: 'action', fixed: 'right', width: 270 },
];

const rewardColumns = [
  { title: '来源频道', dataIndex: 'channel_title', key: 'channel_title' },
  {
    title: '分享者 Telegram ID',
    dataIndex: 'sharer_telegram_id',
    key: 'sharer_telegram_id',
  },
  { title: '点击者记录', dataIndex: 'clicker_present', key: 'clicker_present' },
  { title: '奖励时长（分钟）', dataIndex: 'minutes', key: 'minutes' },
  { title: '奖励归属日', dataIndex: 'reward_date', key: 'reward_date' },
  { title: '创建时间', dataIndex: 'created_at', key: 'created_at' },
];

function formatDate(value: null | string) {
  return value ? dayjs(value).format('YYYY-MM-DD HH:mm:ss') : '未发布';
}

function formatError(error: unknown, fallback: string) {
  return botApiErrorMessage(error, fallback);
}

function articleRecord(record: unknown) {
  return record as TelegramReadingArticle;
}

function applySettings(data: TelegramReadingSettings) {
  settings.value = data;
  settingsDraft.card_valid_hours = data.card_valid_hours;
  settingsDraft.cumulative_access_limit_minutes =
    data.cumulative_access_limit_minutes ?? undefined;
  settingsDraft.paid_product = data.paid_product ?? null;
  settingsDraft.reward_minutes = data.reward_minutes;
  settingsDraft.rewards_enabled = data.rewards_enabled;
}

async function loadSettings() {
  const bot = botId.value;
  if (!bot || !allowed.value || settingsLoading.value) return;
  const current = request;
  settingsLoading.value = true;
  try {
    const data = await getTelegramReadingSettingsApi(bot);
    if (current === request && data.bot === bot) applySettings(data);
  } catch (error) {
    if (current === request) {
      message.error(formatError(error, '读取限时阅读设置失败。'));
    }
  } finally {
    if (current === request) settingsLoading.value = false;
  }
}

function useReadingList<T extends { bot: number; channel: number }>(
  query: (
    params: PaginatedQuery & { bot: number; channel?: number },
    signal?: AbortSignal,
  ) => Promise<DrfPaginatedResponse<T>>,
) {
  const { clear, failure, items, load, loading, pagination } = useLatestList<T>(
    async (page, signal) => {
      const bot = botId.value;
      const channel = channelId.value;
      if (!bot || !allowed.value || channelUnresolved.value)
        return { count: 0, next: null, previous: null, results: [] };
      const result = await query(
        { ...page, bot, ...(channel ? { channel } : {}) },
        signal,
      );
      if (
        result.results.some(
          (row) => row.bot !== bot || (channel && row.channel !== channel),
        )
      )
        throw new BotApiError(
          undefined,
          '返回数据与当前机器人或频道不一致，请刷新重试。',
        );
      return result;
    },
    {
      isInvalidPage: (error) =>
        error instanceof BotApiError && error.status === 404,
    },
  );
  function changePage(next: TablePaginationConfig) {
    const size = next.pageSize ?? pagination.pageSize;
    pagination.page = size === pagination.pageSize ? (next.current ?? 1) : 1;
    pagination.pageSize = size;
    void load();
  }
  function reset() {
    clear();
    pagination.page = 1;
  }
  return reactive({
    changePage,
    failure,
    items,
    load,
    loading,
    reset,
    pagination: computed(() => ({
      current: pagination.page,
      pageSize: pagination.pageSize,
      pageSizeOptions: ['20', '50', '100'],
      total: pagination.total,
      showSizeChanger: true,
      hideOnSinglePage: pagination.total <= 20,
    })),
  });
}

function resetEditor() {
  editingArticle.value = undefined;
  Object.assign(editorDraft, {
    body: '',
    bot: botId.value ?? 0,
    channel: channelId.value ?? 0,
    enabled: true,
    forward_group: null,
    summary: '',
    tier: 'points',
    title: '',
  });
}

function openCreate() {
  resetEditor();
  editorOpen.value = true;
}

function editableFields(article: TelegramReadingArticlePayload) {
  return {
    body: article.body,
    enabled: article.enabled,
    forward_group: article.forward_group ?? null,
    summary: article.summary,
    tier: article.tier ?? 'points',
    title: article.title,
  };
}

function openEdit(article: TelegramReadingArticle) {
  if (!canManage.value || article.bot !== botId.value) return;
  editingArticle.value = article;
  Object.assign(editorDraft, {
    bot: article.bot,
    channel: article.channel,
    ...editableFields(article),
  });
  editorOpen.value = true;
}

function selectEditorChannel(option: undefined | { value: number }) {
  if (editingArticle.value) return;
  editorDraft.channel = option?.value ?? 0;
}

async function saveArticle() {
  if (editorSaving.value || !canManage.value || editorDraft.bot !== botId.value)
    return;
  if (!editorDraft.bot || !editorDraft.channel || !editorDraft.title.trim()) {
    message.warning('请先选择机器人和频道，并填写标题。');
    return;
  }
  const current = request;
  const payload = {
    ...editorDraft,
    forward_group:
      editorDraft.tier === 'share' ? editorDraft.forward_group : null,
  };
  const editing = editingArticle.value;
  const changes = editing
    ? changedFields(editableFields(editing), editableFields(payload))
    : undefined;
  if (changes && editing?.tier === 'share' && payload.tier !== 'share')
    changes.forward_group = null;
  if (changes && Object.keys(changes).length === 0) {
    editorOpen.value = false;
    return;
  }
  editorSaving.value = true;
  try {
    const saved = editing
      ? await updateTelegramReadingArticleApi(editing.id, {
          bot: editing.bot,
          expected_updated_at: editing.updated_at,
          ...changes,
        })
      : await createTelegramReadingArticleApi(payload);
    if (current !== request) return;
    if (
      saved?.bot !== payload.bot ||
      saved.channel !== payload.channel ||
      saved.tier !== payload.tier ||
      (saved.forward_group ?? null) !== payload.forward_group ||
      (editing && saved.id !== editing.id)
    ) {
      message.warning('未能确认文章的阅读权限，请刷新核对后再操作。');
      return;
    }
    message.success(editing ? '文章已更新。' : '文章已创建。');
    editorOpen.value = false;
    if (!editing) articles.reset();
    await articles.load();
  } catch (error) {
    if (current !== request) return;
    message.error(formatError(error, '保存文章失败。'));
    // 只刷新底层列表，保留当前草稿和原始版本，避免再次保存时覆盖他人修改。
    if (error instanceof BotApiError && error.status === 409)
      await articles.load();
  } finally {
    if (current === request) editorSaving.value = false;
  }
}

function confirmPublish(article: TelegramReadingArticle) {
  const current = request;
  const { id, updated_at: version } = article;
  const identity = telegramBotIdentity.value;
  const channel = String(article.channel_telegram_id);
  const usesGroup = article.tier === 'share' && !!article.forward_group;
  const forwardId = usesGroup
    ? (article.forward_group_telegram_id ?? undefined)
    : undefined;
  if (!/^[1-9]\d*$/u.test(identity)) {
    message.warning('请先同步机器人的 Telegram 身份，再发布摘要。');
    return;
  }
  if (usesGroup && (!forwardId || !/^-[1-9]\d*$/u.test(forwardId))) {
    message.warning('无法核对转发群编号，请刷新文章并确认转发群。');
    return;
  }
  Modal.confirm({
    title: article.published_at ? '重新发布文章摘要？' : '发布文章摘要？',
    content: h('div', [
      h(
        'p',
        `${article.bot_name} · ${identity} → ${article.channel_title} · ${channel}`,
      ),
      h('p', `阅读权限 · ${tiers[article.tier ?? 'points']?.name ?? '未知'}`),
      article.tier === 'share'
        ? h(
            'p',
            { class: 'break-all' },
            usesGroup
              ? `转发到指定群 · ${article.forward_group_title || '未命名群组'} · ${forwardId}`
              : '分享方式 · 内联卡片',
          )
        : null,
      article.tier === 'share' ? h('p', shareNotice.value) : null,
      h(
        'div',
        {
          class:
            'mb-3 max-h-[40vh] overflow-auto whitespace-pre-wrap break-words',
        },
        article.public_summary,
      ),
      h('p', '频道只会收到标题、摘要和按钮。若网络结果不明确，请先核对频道。'),
    ]),
    okText: '发布',
    cancelText: '取消',
    async onOk() {
      if (
        current !== request ||
        !canManage.value ||
        article.bot !== botId.value
      )
        return;
      try {
        await publishTelegramReadingArticleApi(
          id,
          version,
          identity,
          channel,
          forwardId,
        );
        if (current !== request) return;
        message.success('文章摘要已发布。');
        await articles.load();
      } catch (error) {
        if (current !== request) return;
        message.error(
          formatError(error, '发布失败，请核对机器人令牌和频道权限。'),
        );
        if (error instanceof BotApiError && error.status === 409)
          await articles.load();
      }
    },
  });
}

function confirmDelete(article: TelegramReadingArticle) {
  const current = request;
  Modal.confirm({
    title: '删除文章？',
    content: '删除会使该文章的阅读按钮失效，已发出的频道消息不会自动撤回。',
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      if (
        current !== request ||
        !canManage.value ||
        article.bot !== botId.value
      )
        return;
      try {
        await deleteTelegramReadingArticleApi(article.id);
        if (current !== request) return;
        message.success('文章已删除。');
        await articles.load();
      } catch (error) {
        if (current !== request) return;
        message.error(formatError(error, '删除文章失败。'));
      }
    },
  });
}

function openGrant(article: TelegramReadingArticle) {
  if (
    !canManage.value ||
    article.bot !== botId.value ||
    (article.tier ?? 'points') !== 'points'
  )
    return;
  if (!/^[1-9]\d*$/u.test(telegramBotIdentity.value)) {
    message.warning('请先同步机器人的 Telegram 身份，再授予阅读权限。');
    return;
  }
  grantArticle.value = article;
  grantDraft.user = 0;
  grantDraft.duration_minutes = settings.value?.reward_minutes ?? 60;
  grantOpen.value = true;
}

async function grantAccess() {
  const article = grantArticle.value;
  if (
    !grantOpen.value ||
    !canManage.value ||
    grantSaving.value ||
    !article ||
    article.bot !== botId.value
  )
    return;
  if (
    !Number.isSafeInteger(grantDraft.user) ||
    grantDraft.user < 1 ||
    !Number.isInteger(grantDraft.duration_minutes) ||
    grantDraft.duration_minutes < 1 ||
    grantDraft.duration_minutes > 525_600
  ) {
    message.warning('请输入有效的内部用户 ID 和时长。');
    return;
  }
  const current = request;
  const reserved = reserveGrant();
  if (!reserved) return;
  grantSaving.value = true;
  try {
    const payload = {
      duration_minutes: grantDraft.duration_minutes,
      expected_telegram_bot_id: telegramBotIdentity.value,
      request_id: reserved.requestId,
      user: grantDraft.user,
    };
    const result = await grantTelegramReadingArticleApi(article.id, payload);
    if (
      result.request_id !== payload.request_id ||
      result.user !== payload.user ||
      result.channel !== article.channel ||
      typeof result.replayed !== 'boolean' ||
      !Number.isFinite(Date.parse(result.expires_at))
    )
      throw new Error('授权回执不匹配');
    if (current !== request || !reserved.confirm()) return;
    message.success(
      result.replayed
        ? '已核对原授权，未重复增加阅读时长。'
        : '本频道的积分阅读权限已授予。',
    );
    grantOpen.value = false;
  } catch (error) {
    if (current === request)
      message.error(formatError(error, '授权结果未确认，请保留原参数重试。'));
  } finally {
    if (current === request) grantSaving.value = false;
  }
}

async function saveSettings() {
  const bot = botId.value;
  if (
    !bot ||
    !canManage.value ||
    settings.value?.bot !== bot ||
    savingSettings.value
  )
    return;
  const current = request;
  const changed = bindingChanged.value;
  const paidProduct = settingsDraft.paid_product;
  savingSettings.value = true;
  try {
    const data = await updateTelegramReadingSettingsApi({
      bot,
      card_valid_hours: settingsDraft.card_valid_hours,
      cumulative_access_limit_minutes:
        settingsDraft.cumulative_access_limit_minutes ?? null,
      daily_reward_limit: 1,
      ...(changed ? { paid_product: paidProduct } : {}),
      reward_minutes: settingsDraft.reward_minutes,
      rewards_enabled: settingsDraft.rewards_enabled,
    });
    if (current !== request || data.bot !== bot) return;
    if (changed && data.paid_product !== paidProduct) {
      message.warning('未能确认付费商品绑定，请重新读取设置后核对。');
      settings.value = undefined;
      return;
    }
    applySettings(data);
    message.success('限时阅读设置已保存。');
  } catch (error) {
    if (current === request)
      message.error(formatError(error, '保存设置失败。'));
  } finally {
    if (current === request) savingSettings.value = false;
  }
}

function selectBot(option: undefined | { value: number }) {
  if (!option) return;
  router.replace({
    name: 'TelegramReading',
    query: { bot: String(option.value) },
  });
}

function selectChannel(option: undefined | { value: number }) {
  router.replace({
    name: 'TelegramReading',
    query: {
      bot: botId.value ? String(botId.value) : undefined,
      channel: option ? String(option.value) : undefined,
    },
  });
}

async function restore() {
  const current = ++request;
  articles.reset();
  rewards.reset();
  settingsLoading.value = false;
  savingSettings.value = false;
  settings.value = undefined;
  editorOpen.value = false;
  editorSaving.value = false;
  grantOpen.value = false;
  grantSaving.value = false;
  grantArticle.value = undefined;
  bots.reset();
  channels.reset();
  if (!allowed.value || route.name !== 'TelegramReading') return;
  telegramBotIdentity.value = '';
  const resolvedBot = await bots.resolve(route.query.bot);
  if (current !== request || !botId.value) return;
  telegramBotIdentity.value = String(resolvedBot?.telegram_id ?? '');
  await channels.resolve(route.query.channel);
  if (current !== request || channelUnresolved.value) return;
  await Promise.all([loadSettings(), articles.load(), rewards.load()]);
}

watch(
  [
    allowed,
    () => auth.session?.user?.id,
    () => route.name,
    () => route.query.bot,
    () => route.query.channel,
  ],
  restore,
  { immediate: true },
);
</script>

<template>
  <ManagementPage
    title="Telegram 限时阅读"
    description="频道只展示标题、摘要和按钮。读者点击「查看文章」后，机器人按文章的阅读权限核验资格，在私聊中发送全文。"
  >
    <Alert
      v-if="!allowed"
      type="warning"
      show-icon
      message="当前账号无 reading.read 权限或 reading 模块已关闭。"
    />
    <template v-else>
      <Card class="mb-4">
        <div class="management-toolbar-actions">
          <span class="font-medium">机器人</span>
          <EntitySelect
            class="entity-select"
            :value="botId"
            :options="bots.options"
            :loading="bots.selectionLoading || bots.listLoading"
            :has-more="bots.hasMore"
            placeholder="选择机器人"
            @select="selectBot"
            @search="bots.search"
            @load-more="bots.loadMore"
          />
          <template
            v-if="
              activeTab === 'articles' ||
              activeTab === 'rewards' ||
              channelUnresolved
            "
          >
            <span class="font-medium">来源频道</span>
            <EntitySelect
              class="entity-select"
              :value="channelId"
              :options="channels.options"
              :loading="channels.selectionLoading || channels.listLoading"
              :has-more="channels.hasMore"
              :disabled="!botId"
              allow-clear
              :placeholder="channelUnresolved ? '请选择频道' : '全部频道'"
              @select="selectChannel"
              @search="channels.search"
              @load-more="channels.loadMore"
            />
          </template>
          <Button
            v-if="canManage && botId && !channelUnresolved"
            type="primary"
            @click="openCreate"
          >
            新建文章
          </Button>
        </div>
        <p v-if="!botId" class="mt-4 text-sm text-muted-foreground">
          选择机器人后即可管理文章、设置付费商品和查看积分流水。
        </p>
        <Alert
          v-else-if="channelUnresolved && channels.error"
          class="mt-4"
          type="warning"
          show-icon
          :message="
            channels.error === 'invalid'
              ? '指定的频道无效或不属于当前机器人，请重新选择。'
              : '暂时无法核对来源频道，请重试或重新选择。'
          "
        >
          <template #action>
            <Button
              v-if="channels.error === 'unavailable'"
              size="small"
              @click="restore"
            >
              重新核对频道
            </Button>
            <Button size="small" type="link" @click="selectChannel(undefined)">
              查看全部频道
            </Button>
          </template>
        </Alert>
      </Card>

      <template v-if="botId && !channelUnresolved">
        <Tabs v-model:active-key="activeTab">
          <Tabs.TabPane key="articles" tab="文章管理">
            <Card>
              <Alert
                v-if="articles.failure && !articles.loading"
                type="error"
                show-icon
                :message="formatError(articles.failure.cause, '读取文章失败。')"
              >
                <template #action>
                  <Button size="small" @click="articles.load">重新加载</Button>
                </template>
              </Alert>
              <Table
                v-else
                :columns="articleColumns"
                :data-source="articles.items"
                :loading="articles.loading"
                :pagination="articles.pagination"
                :row-key="(record) => record.id"
                :scroll="{ x: 1222 }"
                @change="articles.changePage"
              >
                <template #bodyCell="{ column, record }">
                  <template v-if="column.key === 'tier'">
                    <Tag
                      :color="
                        tiers[articleRecord(record).tier ?? 'points']?.color
                      "
                    >
                      {{
                        tiers[articleRecord(record).tier ?? 'points']?.name ??
                        '未知'
                      }}
                    </Tag>
                    <div
                      v-if="record.tier === 'share'"
                      class="mt-1 break-all text-xs text-muted-foreground"
                    >
                      {{
                        record.forward_group
                          ? `转发至 ${record.forward_group_title || `#${record.forward_group}`}`
                          : '内联卡片'
                      }}
                    </div>
                  </template>
                  <template v-else-if="column.key === 'enabled'">
                    <Tag :color="record.enabled ? 'success' : 'default'">
                      {{ record.enabled ? '启用' : '停用' }}
                    </Tag>
                  </template>
                  <template v-else-if="column.key === 'published_at'">
                    {{ formatDate(record.published_at) }}
                  </template>
                  <template v-else-if="column.key === 'updated_at'">
                    {{ formatDate(record.updated_at) }}
                  </template>
                  <template v-else-if="column.key === 'action'">
                    <Button
                      size="small"
                      type="link"
                      :disabled="!canManage"
                      @click="openEdit(articleRecord(record))"
                    >
                      编辑
                    </Button>
                    <Button
                      size="small"
                      type="link"
                      :disabled="!canManage"
                      @click="confirmPublish(articleRecord(record))"
                    >
                      发布摘要
                    </Button>
                    <Button
                      v-if="(record.tier ?? 'points') === 'points'"
                      size="small"
                      type="link"
                      :disabled="!canManage"
                      @click="openGrant(articleRecord(record))"
                    >
                      授权
                    </Button>
                    <Button
                      size="small"
                      danger
                      type="link"
                      :disabled="!canManage"
                      @click="confirmDelete(articleRecord(record))"
                    >
                      删除
                    </Button>
                  </template>
                </template>
              </Table>
            </Card>
          </Tabs.TabPane>

          <Tabs.TabPane key="settings" tab="阅读设置">
            <Card :loading="settingsLoading">
              <Form v-if="settings" layout="vertical" class="settings-form">
                <h3>订阅与签到</h3>
                <p class="form-help">
                  每篇文章选择一种阅读条件。付费订阅适用于「付费订阅」和「分享或付费」文章。用户在私聊发送
                  <code>/subscribe</code> 可查看订阅。
                </p>
                <dl class="tiers">
                  <template v-for="(tier, key) in tiers" :key="key">
                    <dt>
                      <Tag :color="tier.color">{{ tier.name }}</Tag>
                    </dt>
                    <dd>{{ tier.help }}</dd>
                  </template>
                </dl>
                <p class="mb-4">
                  私聊发送「签到」或
                  <code>/checkin</code> 每天可签到一次，随机获得 1–5
                  积分。北京时间 04:00 重置。发送
                  <code>/points</code> 查询积分，发送
                  <code>/redeem</code> 后点击确认即可兑换。
                </p>
                <Form.Item label="付费订阅商品">
                  <PaidProductField
                    v-if="canBindProduct"
                    v-model="settingsDraft.paid_product"
                    :bot-id="botId"
                    :disabled="savingSettings"
                  />
                  <p v-else>
                    {{
                      settings.paid_product
                        ? `已绑定商品 #${settings.paid_product}`
                        : '未绑定'
                    }}。更改绑定需要启用商品管理并拥有商品管理权限。
                  </p>
                  <p class="form-help">
                    在「商品管理」设置价格与天数，选择本机器人已上架、未关联其他服务的订阅商品。商品下架后，已有订阅在到期前仍可使用。
                  </p>
                  <p class="form-help">
                    在「按钮设置」启用「商城」及其「商品列表」入口，用户才能通过
                    <code>/subscribe</code> 查看套餐并确认购买。
                  </p>
                  <Alert
                    v-if="bindingChanged && settings.paid_product"
                    class="mt-2"
                    type="warning"
                    show-icon
                    message="保存后，原商品的有效订阅将无法再解锁「付费订阅」和「分享或付费」文章。请先核对现有订阅。"
                  />
                </Form.Item>
                <h3>分享奖励</h3>
                <Form.Item label="启用分享奖励">
                  <Switch
                    v-model:checked="settingsDraft.rewards_enabled"
                    aria-label="启用分享奖励"
                    :disabled="!canManage || savingSettings"
                  />
                  <p class="form-help">
                    <strong>转发到指定群</strong>
                    为「分享或付费」文章选择转发群后，读者须保留来源，将频道原帖转发到该群，再回到原帖点击「查看文章」。机器人须能接收群消息。此方式无需开启内联模式，内联卡片不计奖励。
                  </p>
                  <p class="form-help">
                    <strong>内联卡片</strong>
                    未指定转发群时，请在 BotFather
                    开启内联模式（<code>/setinline</code>），并将分享反馈（<code>/setinlinefeedback</code>）设为
                    100%。用「分享文章」把卡片发到群组或频道，再由本人或他人点击卡片上的「查看文章」。此方式下原生转发不计奖励。
                  </p>
                  <p class="form-help">
                    只有分享者获得奖励。「分享或付费」只解锁所分享的这一篇，不增加积分文章的阅读时长。分享其他类型的文章只增加来源频道的积分文章阅读时长。关闭奖励或更换转发群后，已获得的时长仍然有效。
                  </p>
                </Form.Item>
                <Form.Item label="每次奖励时长（分钟）">
                  <InputNumber
                    v-model:value="settingsDraft.reward_minutes"
                    :min="1"
                    :disabled="!canManage || savingSettings"
                  />
                </Form.Item>
                <Form.Item label="分享卡片有效小时数">
                  <InputNumber
                    v-model:value="settingsDraft.card_valid_hours"
                    :min="1"
                    :max="8760"
                    :precision="0"
                    aria-label="分享卡片有效小时数"
                    :disabled="!canManage || savingSettings"
                  />
                  <p class="form-help">
                    可设为 1 至 8760
                    小时。仅适用于内联卡片。卡片须在有效期内点击核验，每张只能获奖一次，跨日再点也不加时。
                  </p>
                </Form.Item>
                <Form.Item label="每日奖励次数">
                  <InputNumber :value="1" disabled />
                  <p class="form-help">
                    每台机器人单独计算。对于同一分享者和同一目标群组或频道，「分享或付费」每篇每天可获奖一次。其他类型的文章共用同一目标每天一次的额度。不同目标分别计奖，不同用户互不占用名额。
                    按分享成功时间确定奖励归属日，每天北京时间 04:00 重置。例如
                    03:59 分享、04:01 点击，奖励仍计入前一天。
                  </p>
                </Form.Item>
                <Form.Item label="累计阅读时长上限（分钟）">
                  <InputNumber
                    v-model:value="
                      settingsDraft.cumulative_access_limit_minutes
                    "
                    :min="1"
                    :disabled="!canManage || savingSettings"
                    aria-label="累计阅读时长上限（分钟）"
                    placeholder="留空表示不限制"
                  />
                  <p class="form-help">
                    「分享或付费」每次从分享核验成功时起算，取每次奖励时长和上限中的较短值。多次奖励不叠加，保留最晚到期时间。积分文章的阅读时长仍可累计至上限。
                  </p>
                </Form.Item>
                <Button
                  v-if="canManage"
                  type="primary"
                  :loading="savingSettings"
                  @click="saveSettings"
                >
                  保存设置
                </Button>
              </Form>
              <Alert
                v-else-if="!settingsLoading"
                type="error"
                message="未能读取该机器人的阅读设置。"
                show-icon
              >
                <template #action>
                  <Button size="small" @click="loadSettings">重新加载</Button>
                </template>
              </Alert>
            </Card>
          </Tabs.TabPane>

          <Tabs.TabPane key="points" tab="积分流水">
            <PointsLedger v-if="activeTab === 'points'" :bot-id="botId" />
          </Tabs.TabPane>

          <Tabs.TabPane
            key="rewards"
            :tab="`奖励记录（${rewards.pagination.total}）`"
          >
            <Card>
              <Alert
                v-if="rewards.failure && !rewards.loading"
                type="error"
                show-icon
                :message="
                  formatError(rewards.failure.cause, '读取奖励记录失败。')
                "
              >
                <template #action>
                  <Button size="small" @click="rewards.load">重新加载</Button>
                </template>
              </Alert>
              <Table
                v-else
                :columns="rewardColumns"
                :data-source="rewards.items"
                :loading="rewards.loading"
                :pagination="rewards.pagination"
                :row-key="(record) => record.id"
                :scroll="{ x: 950 }"
                @change="rewards.changePage"
              >
                <template #bodyCell="{ column, record }">
                  <template v-if="column.key === 'clicker_present'">
                    {{ record.clicker_present ? '已记录' : '无记录' }}
                  </template>
                  <template v-else-if="column.key === 'created_at'">
                    {{ formatDate(record.created_at) }}
                  </template>
                </template>
              </Table>
            </Card>
          </Tabs.TabPane>
        </Tabs>
      </template>
    </template>
  </ManagementPage>

  <Modal
    v-model:open="editorOpen"
    :title="editingArticle ? '编辑文章' : '新建文章'"
    ok-text="保存"
    cancel-text="取消"
    :confirm-loading="editorSaving"
    :mask-closable="false"
    :closable="!editorSaving"
    :keyboard="!editorSaving"
    :cancel-button-props="{ disabled: editorSaving }"
    @ok="saveArticle"
  >
    <Form layout="vertical" :disabled="editorSaving">
      <Form.Item v-if="editingArticle" label="机器人与来源频道">
        <div class="break-all">
          {{ editingArticle.bot_name }} · #{{ editingArticle.bot }} /
          {{ editingArticle.channel_title }} ·
          {{ editingArticle.channel_telegram_id }}
        </div>
        <p class="form-help">
          文章归属不可更改。如需更换机器人或频道，请新建文章。
        </p>
      </Form.Item>
      <Form.Item v-else label="来源频道" required>
        <EntitySelect
          class="w-full"
          :value="editorDraft.channel || undefined"
          :options="channels.options"
          :loading="channels.selectionLoading || channels.listLoading"
          :has-more="channels.hasMore"
          placeholder="选择频道"
          @select="selectEditorChannel"
          @search="channels.search"
          @load-more="channels.loadMore"
        />
      </Form.Item>
      <Form.Item label="阅读权限" required>
        <Radio.Group
          v-model:value="editorDraft.tier"
          class="tier-options"
          aria-label="阅读权限"
        >
          <Radio v-for="(tier, key) in tiers" :key="key" :value="key">
            {{ tier.name }}
          </Radio>
        </Radio.Group>
        <p class="form-help">{{ tiers[editorDraft.tier].help }}</p>
        <Alert
          v-if="editorDraft.tier === 'share'"
          class="mt-2"
          :type="
            settingsLoading || settings?.rewards_enabled ? 'info' : 'warning'
          "
          show-icon
          :message="shareNotice"
        />
        <Alert
          v-if="
            editorDraft.tier === 'paid' && settings && !settings.paid_product
          "
          class="mt-2"
          type="warning"
          show-icon
          message="请在「阅读设置」绑定订阅商品，否则用户无法解锁这篇付费文章。"
        />
      </Form.Item>
      <Form.Item
        v-if="editorOpen && editorDraft.tier === 'share'"
        label="转发到指定群（可选）"
      >
        <ForwardGroupField
          v-model="editorDraft.forward_group"
          :bot-id="editorDraft.bot"
          :disabled="editorSaving"
        />
        <p v-if="editorDraft.forward_group" class="form-help">
          读者须保留来源，将频道原帖转发到指定群，再回到原帖点击「查看文章」。请确保机器人能接收该群消息。旧文章切换到此方式后请重新发布摘要。无需开启内联模式，内联卡片不计奖励。
        </p>
        <p v-else class="form-help">
          留空使用内联卡片，需在 BotFather 开启内联模式及 100%
          分享反馈。选群后改用 Telegram 转发，无需内联模式。
        </p>
      </Form.Item>
      <Form.Item label="标题" required>
        <Input
          v-model:value="editorDraft.title"
          :maxlength="255"
          aria-label="标题"
        />
      </Form.Item>
      <Form.Item label="公开摘要" required>
        <Input.TextArea
          v-model:value="editorDraft.summary"
          aria-label="公开摘要"
          :maxlength="4096"
          :auto-size="{ minRows: 3, maxRows: 8 }"
        />
      </Form.Item>
      <Form.Item label="受限全文" required>
        <Input.TextArea
          v-model:value="editorDraft.body"
          aria-label="受限全文"
          :maxlength="4096"
          :auto-size="{ minRows: 6, maxRows: 14 }"
        />
      </Form.Item>
      <Form.Item label="启用文章">
        <Switch v-model:checked="editorDraft.enabled" />
      </Form.Item>
    </Form>
  </Modal>

  <Modal
    v-model:open="grantOpen"
    title="授予本频道积分阅读权限"
    :ok-text="pendingGrantId && !grantSaving ? '重试原授权' : '授予'"
    cancel-text="取消"
    :confirm-loading="grantSaving"
    :ok-button-props="{ disabled: checkingGrant || grantUnavailable }"
    :mask-closable="false"
    :closable="!grantSaving"
    :keyboard="!grantSaving"
    :cancel-button-props="{ disabled: grantSaving }"
    @ok="grantAccess"
  >
    <p class="mb-4 text-sm text-muted-foreground">
      文章属于
      {{
        grantArticle?.channel_title || '所选频道'
      }}，本次授权只适用于该频道的积分文章，不增加用户积分。
      核对成功后，如需追加时长，请重新打开授权并提交。
    </p>
    <Alert
      v-if="grantUnavailable"
      type="error"
      class="mb-3"
      show-icon
      message="无法核对授权请求编号，已暂停提交。请在原标签页检查会话存储并核实上次授权结果。"
    />
    <Alert
      v-else-if="pendingGrantId && !grantSaving"
      type="warning"
      class="mb-3 break-all"
      show-icon
      message="上次授权尚未确认，原参数重试不会重复增加时长。修改参数将视为新的授权。"
      :description="`请求编号 ${pendingGrantId}`"
    />
    <Form layout="vertical" :disabled="grantSaving">
      <Form.Item label="后台 Telegram 用户记录 ID" required>
        <InputNumber
          v-model:value="grantDraft.user"
          :min="1"
          :precision="0"
          aria-label="后台 Telegram 用户记录 ID"
          class="w-full"
        />
      </Form.Item>
      <Form.Item label="增加分钟数" required>
        <InputNumber
          v-model:value="grantDraft.duration_minutes"
          aria-label="增加分钟数"
          :min="1"
          :max="525600"
          :precision="0"
          class="w-full"
        />
      </Form.Item>
    </Form>
  </Modal>
</template>

<style scoped>
.entity-select {
  width: min(100%, 22rem);
}

.settings-form {
  max-width: 48rem;
}

.settings-form h3 {
  margin-bottom: 12px;
  font-size: 1rem;
  font-weight: 600;
}

.tiers {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 10px 8px;
  align-items: baseline;
  margin-block: 16px;
}

.tiers dd {
  margin: 0;
}

.tier-options {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.form-help {
  margin: 0.5rem 0 0;
  color: var(--bot-muted);
  font-size: 0.8125rem;
}
</style>
