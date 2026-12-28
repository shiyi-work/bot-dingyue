import { shallowRef, watch } from 'vue';

import { createRequestId } from '../commerce/commerce-request-id';

interface GrantIntent {
  article: number;
  bot: number;
  channel: number;
  duration: number;
  operator: null | string;
  telegramBotId: string;
  user: number;
}

// 标签页只保存意图摘要和 UUID。用户、操作员和机器人身份不以明文落盘。
async function storageKey(intent: string) {
  const digest = await crypto.subtle.digest(
    'SHA-256',
    new TextEncoder().encode(intent),
  );
  const hex = Array.from(new Uint8Array(digest), (byte) =>
    byte.toString(16).padStart(2, '0'),
  ).join('');
  return `bot:reading:grant:v1:${hex}`;
}

export function useGrantPending(intent: () => GrantIntent | undefined) {
  const pendingGrantId = shallowRef<null | string>(null);
  const checking = shallowRef(false);
  const unavailable = shallowRef(false);
  let scope: undefined | { key: string };

  watch(
    () => JSON.stringify(intent()),
    async (raw, _, cleanup) => {
      let active = true;
      cleanup(() => {
        active = false;
        scope = undefined;
      });
      pendingGrantId.value = null;
      unavailable.value = false;
      checking.value = !!raw;
      if (!raw) return;
      try {
        const current = await storageKey(raw);
        if (!active) return;
        const id = sessionStorage.getItem(current);
        if (
          id !== null &&
          !/^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/iu.test(id)
        ) {
          unavailable.value = true;
          return;
        }
        scope = { key: current };
        pendingGrantId.value = id;
      } catch {
        if (active) unavailable.value = true;
      } finally {
        if (active) checking.value = false;
      }
    },
    { immediate: true, flush: 'sync' },
  );

  function reserve() {
    const current = scope;
    if (!current || unavailable.value) return;
    try {
      const existing = pendingGrantId.value;
      if (sessionStorage.getItem(current.key) === existing) {
        const requestId = existing ?? createRequestId();
        if (!existing) sessionStorage.setItem(current.key, requestId);
        if (sessionStorage.getItem(current.key) === requestId) {
          pendingGrantId.value = requestId;
          return { requestId, confirm: () => confirm(current, requestId) };
        }
      }
    } catch {
      // 写入或回读失败时不发出请求，否则刷新后无法确认授权是否已经生效。
    }
    unavailable.value = true;
  }

  function confirm(current: { key: string }, requestId: string) {
    // 页面已离开或操作员已切换时，保留编号供原操作员重试核对。
    if (current !== scope || pendingGrantId.value !== requestId) return false;
    try {
      if (sessionStorage.getItem(current.key) === requestId) {
        sessionStorage.removeItem(current.key);
        if (sessionStorage.getItem(current.key) === null) {
          pendingGrantId.value = null;
          return true;
        }
      }
    } catch {
      // 原号未能清理时不允许直接追加。
    }
    unavailable.value = true;
    return false;
  }

  return { checking, pendingGrantId, reserve, unavailable };
}
