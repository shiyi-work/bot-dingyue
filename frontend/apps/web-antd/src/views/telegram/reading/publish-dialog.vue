<script setup lang="ts">
import type {
  TelegramReadingArticle,
  TelegramReadingPublisher,
} from '#/api/telegram-reading';

import { computed, shallowRef, watch } from 'vue';

import {
  Alert,
  Button,
  Modal,
  Pagination,
  Radio,
  Select,
} from 'ant-design-vue';

import { BotApiError } from '#/api/bot-api-error';
import { getTelegramLoginAccountsApi } from '#/api/telegram-accounts';

import { useLatestList } from '../use-latest-list';

const props = defineProps<{
  article: TelegramReadingArticle;
  botIdentity: string;
  canUseAccounts: boolean;
  publishing: boolean;
  shareNotice: string;
  tierName: string;
}>();
const emit = defineEmits<{
  cancel: [];
  publish: [publisher?: TelegramReadingPublisher];
}>();

const isShare = props.article.tier === 'share';
const firstShare =
  isShare &&
  props.article.publication_via_inline === false &&
  props.article.channel_message_id === null &&
  props.article.published_at === null;
const inline = shallowRef(firstShare && props.canUseAccounts);
const accountId = shallowRef<number>();
const { failure, items, loading, load, pagination, clear } = useLatestList(
  async (params) => {
    const page = await getTelegramLoginAccountsApi(params);
    return {
      ...page,
      results: page.results
        .filter(
          (row) =>
            row.status === 'logged_in' &&
            row.has_session === true &&
            row.updated_at &&
            (typeof row.telegram_id === 'string' ||
              Number.isSafeInteger(row.telegram_id)) &&
            /^[1-9]\d*$/u.test(String(row.telegram_id)),
        )
        .map((row) => ({
          label: `${row.username ? `@${row.username}` : `账号 #${row.id}`} · Telegram ID ${row.telegram_id}`,
          value: row.id,
          publisher: {
            expected_publisher_telegram_id: String(row.telegram_id),
            expected_publisher_updated_at: row.updated_at,
            publisher_account: row.id,
          },
        })),
    };
  },
  {
    isInvalidPage: (error) =>
      error instanceof BotApiError && error.status === 404,
  },
);
const selected = computed(
  () => items.value.find((row) => row.value === accountId.value)?.publisher,
);
const blocked = computed(
  () =>
    props.publishing ||
    (inline.value &&
      (!props.canUseAccounts || loading.value || !selected.value)),
);

function changePage(page: number) {
  accountId.value = undefined;
  pagination.page = page;
  void load();
}

watch(
  inline,
  (enabled) => {
    clear();
    accountId.value = undefined;
    if (enabled && props.canUseAccounts) changePage(1);
  },
  { immediate: true },
);

function submit() {
  if (blocked.value) return;
  emit('publish', inline.value ? selected.value : undefined);
}
</script>

<template>
  <Modal
    open
    :title="article.published_at ? '重新发布文章摘要？' : '发布文章摘要？'"
    :ok-text="inline ? '发布内联卡片' : '发布'"
    cancel-text="取消"
    :confirm-loading="publishing"
    :ok-button-props="{ disabled: blocked }"
    :mask-closable="false"
    :closable="!publishing"
    :keyboard="!publishing"
    :cancel-button-props="{ disabled: publishing }"
    @cancel="emit('cancel')"
    @ok="submit"
  >
    <p class="break-words">
      {{ article.bot_name }} · {{ botIdentity }} → {{ article.channel_title }} ·
      {{ article.channel_telegram_id }}
    </p>
    <p>阅读权限 · {{ tierName }}</p>
    <p v-if="isShare">{{ shareNotice }}</p>
    <div
      class="my-3 max-h-[25vh] overflow-auto whitespace-pre-wrap break-words rounded bg-muted p-3"
    >
      {{ article.public_summary }}
    </div>
    <template v-if="isShare">
      <Radio.Group
        v-if="firstShare && canUseAccounts"
        v-model:value="inline"
        class="mb-3"
        aria-label="发布方式"
        :disabled="publishing"
      >
        <Radio :value="true">管理员内联卡片（推荐）</Radio>
        <Radio :value="false">机器人普通发帖</Radio>
      </Radio.Group>
      <template v-if="inline">
        <p>请核对账号和目标频道。发布时将核验管理员的发帖权限。</p>
        <Alert
          v-if="failure && !loading"
          type="error"
          message="无法读取 Telegram 账号。"
        >
          <template #action>
            <Button size="small" @click="load">重试</Button>
          </template>
        </Alert>
        <Select
          v-else
          v-model:value="accountId"
          class="w-full"
          aria-label="选择频道管理员账号"
          placeholder="选择频道管理员账号"
          :loading="loading"
          :disabled="loading || publishing || items.length === 0"
          :options="items"
        />
        <p v-if="!failure && !loading && items.length === 0" class="mt-1">
          本页没有可用的已登录账号，请换页或在「Telegram 账号」检查登录状态。
        </p>
        <Pagination
          v-if="pagination.total > pagination.pageSize"
          class="mt-2"
          simple
          :current="pagination.page"
          :page-size="pagination.pageSize"
          :total="pagination.total"
          :disabled="publishing"
          @change="changePage"
        />
        <p v-if="selected" class="mt-1 break-all">
          用账号 #{{ selected.publisher_account }}（Telegram ID
          {{ selected.expected_publisher_telegram_id }}）发布到
          {{ article.channel_title }}。
        </p>
        <p class="mt-3">
          卡片包含「分享解锁」和「查看全文」。开启分享奖励后，直接分享成功即解锁本篇，无需他人点击，也无需私聊机器人。
        </p>
        <p>
          若先点「查看全文」收到临时摘要，再在 3
          分钟内分享成功，摘要可能自动展开为全文。若未展开，回到原帖点「查看全文」。在支持的客户端，正文仅本人临时可见。
        </p>
        <p>内联卡片只能首发一次，后续修改标题或摘要不会同步到频道。</p>
      </template>
      <Alert
        v-else
        type="warning"
        show-icon
        message="普通帖无法直接选群分享。发布后不能再改用管理员内联卡片。"
        :description="
          firstShare && !canUseAccounts
            ? '使用内联卡片需要启用账号模块并具备账号管理权限。'
            : '需要在频道内直接分享解锁时，请用新文章首发内联卡片。'
        "
      />
    </template>
    <p v-else>
      频道只会收到标题、摘要和「查看文章」按钮。读者可在机器人私聊中点「分享文章」。
    </p>
    <p class="mt-2 text-muted-foreground">
      若网络结果不明确，请先核对频道，避免重复发布。
    </p>
  </Modal>
</template>
