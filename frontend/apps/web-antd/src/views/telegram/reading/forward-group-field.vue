<script setup lang="ts">
import type { EntityOption } from '../use-entity-options';

import type { TelegramGroup } from '#/api/telegram-directory';

import { shallowRef, watch } from 'vue';

import { Button } from 'ant-design-vue';

import {
  getTelegramGroupApi,
  getTelegramGroupsApi,
} from '#/api/telegram-directory';

import EntitySelect from '../entity-select.vue';
import { useEntityOptions } from '../use-entity-options';

const props = defineProps<{ botId: number; disabled: boolean }>();
const groupId = defineModel<null | number>({ required: true });
const listFailed = shallowRef(false);
let revision = 0;

const groups = useEntityOptions<TelegramGroup>({
  find: (id) => getTelegramGroupApi(id, props.botId),
  label(group) {
    // 目录的 group_type 只支持单个类型，列表和详情在这里统一核对归属和类型。
    if (
      group.bot !== props.botId ||
      !['group', 'supergroup'].includes(group.group_type)
    )
      return;
    return `${group.title || '未命名群组'} · ${group.telegram_id}`;
  },
  async list(params) {
    const current = ++revision;
    listFailed.value = false;
    try {
      return await getTelegramGroupsApi({ ...params, bot: props.botId });
    } catch (error) {
      if (current === revision) listFailed.value = true;
      throw error;
    }
  },
});
const { error, hasMore, listLoading, options, selected, selectionLoading } =
  groups;

function select(option: EntityOption | undefined) {
  if (props.disabled || selectionLoading.value) return;
  groups.select(option);
  groupId.value = option?.value ?? null;
}

function restore() {
  revision++;
  listFailed.value = false;
  groups.reset();
  if (groupId.value) void groups.resolve(String(groupId.value));
}

watch(() => props.botId, restore, { immediate: true });
watch(groupId, (id) => {
  if (id !== (selected.value?.value ?? null)) restore();
});
</script>

<template>
  <div class="min-w-0">
    <EntitySelect
      class="w-full"
      :value="selected?.value"
      :options="options"
      :has-more="hasMore"
      :loading="selectionLoading || listLoading"
      :disabled="disabled || selectionLoading"
      allow-clear
      placeholder="选择转发群"
      @load-more="groups.loadMore"
      @search="groups.search"
      @select="select"
    />
    <div v-if="error && groupId" class="text-sm text-amber-700" role="alert">
      无法核对转发群 #{{ groupId }}。不修改该项会保留原绑定。
      <Button :disabled="disabled" size="small" type="link" @click="restore">
        重试
      </Button>
      <Button
        :disabled="disabled"
        size="small"
        type="link"
        @click="select(undefined)"
      >
        清除转发群
      </Button>
    </div>
    <div v-if="listFailed" class="text-sm text-destructive" role="alert">
      群组加载失败，请重新搜索或重试加载更多。
    </div>
  </div>
</template>
