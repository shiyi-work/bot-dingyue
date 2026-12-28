import { effectScope, shallowRef } from 'vue';

import { afterEach, expect, it, vi } from 'vitest';

import { useGrantPending } from './grant-pending';

const intent = {
  article: 51,
  bot: 12,
  channel: 91,
  duration: 75,
  operator: 'synthetic-operator',
  telegramBotId: '9007199254740993',
  user: 1234567,
};
const scopes: ReturnType<typeof effectScope>[] = [];

function required<T>(value: null | T | undefined): T {
  if (value === null || value === undefined)
    throw new Error('未获得预期的授权记录');
  return value;
}

async function mount(source = intent) {
  const scope = effectScope();
  scopes.push(scope);
  const state = required(scope.run(() => useGrantPending(() => source)));
  await vi.waitFor(() => expect(state.checking.value).toBe(false));
  return { ...state, stop: () => scope.stop() };
}

afterEach(() => {
  for (const scope of scopes.splice(0)) scope.stop();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

it('只保存授权摘要和请求号，按操作员、机器人身份和意图区分未决请求', async () => {
  const first = await mount();
  const id = required(first.reserve()).requestId;
  first.stop();
  expect(sessionStorage.length).toBe(1);
  const key = required(sessionStorage.key(0));
  expect(key).toMatch(/^bot:reading:grant:v1:[a-f0-9]{64}$/u);
  expect(sessionStorage.getItem(key)).toBe(id);
  for (const changed of [
    { operator: 'another' },
    { telegramBotId: '9007199254740992' },
    { bot: 19 },
    { channel: 92 },
    { article: 52 },
    { user: 1234568 },
    { duration: 100 },
  ]) {
    const other = await mount({ ...intent, ...changed });
    expect(other.pendingGrantId.value).toBeNull();
    expect(required(other.reserve()).requestId).not.toBe(id);
  }
  const restored = await mount();
  expect(restored.pendingGrantId.value).toBe(id);
  const retry = required(restored.reserve());
  expect(retry.requestId).toBe(id);
  expect(retry.confirm()).toBe(true);
  expect(sessionStorage.getItem(key)).toBeNull();
  expect(required(restored.reserve()).requestId).not.toBe(id);
});

it('旧窗口的迟到确认不清除当前未决记录', async () => {
  const first = await mount();
  const old = required(first.reserve());
  first.stop();
  const second = await mount();
  expect(old.confirm()).toBe(false);
  const retry = required(second.reserve());
  expect(retry.requestId).toBe(old.requestId);
  expect(retry.confirm()).toBe(true);
  const additional = required(second.reserve());
  expect(old.confirm()).toBe(false);
  expect((await mount()).pendingGrantId.value).toBe(additional.requestId);
});

it('标签页无法保存或记录损坏时禁止发送授权', async () => {
  const initial = await mount();
  vi.stubGlobal('sessionStorage', {
    getItem: () => null,
    setItem() {
      throw new Error('storage unavailable');
    },
  });
  expect(initial.reserve()).toBeUndefined();
  expect(initial.unavailable.value).toBe(true);
  vi.unstubAllGlobals();
  const next = await mount();
  next.reserve();
  sessionStorage.setItem(required(sessionStorage.key(0)), 'broken');
  const invalid = await mount();
  expect(invalid.unavailable.value).toBe(true);
  expect(invalid.reserve()).toBeUndefined();
});

it('切换操作员和频道时不沿用上次查询的状态', async () => {
  const current = shallowRef<typeof intent>();
  const scope = effectScope();
  scopes.push(scope);
  const state = required(scope.run(() => useGrantPending(() => current.value)));
  current.value = intent;
  await vi.waitFor(() => expect(state.checking.value).toBe(false));
  const previous = required(state.reserve());
  current.value = { ...intent, operator: 'another' };
  expect(state.reserve()).toBeUndefined();
  current.value = { ...intent, channel: 92 };
  await vi.waitFor(() => expect(state.checking.value).toBe(false));
  expect(state.pendingGrantId.value).toBeNull();
  expect(previous.confirm()).toBe(false);
  current.value = intent;
  await vi.waitFor(() =>
    expect(state.pendingGrantId.value).toBe(previous.requestId),
  );
  expect(previous.confirm()).toBe(false);
  expect(state.pendingGrantId.value).toBe(previous.requestId);
});
