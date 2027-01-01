import { createApp, h, nextTick, shallowRef } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';

import { message, Modal } from 'ant-design-vue';
import { afterEach, expect, it, vi } from 'vitest';

import {
  button,
  choose,
  click,
  input,
} from '../commerce/commerce-test-helpers';
import { pendingResponse } from '../lightsail/pending-response';
import ReadingPage from './index.vue';

const request = vi.hoisted(() => vi.fn());
const canEditProducts = shallowRef(true);
const accountAccess = shallowRef<'allowed' | 'disabled' | 'forbidden'>(
  'allowed',
);
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (permission: string) =>
      (permission !== 'commerce.products.manage' || canEditProducts.value) &&
      (permission !== 'accounts.manage' || accountAccess.value !== 'forbidden'),
    moduleEnabled: (name: string) =>
      name !== 'accounts' || accountAccess.value !== 'disabled',
    session: { user: { id: 'operator' } },
  }),
}));

function settings(bot: number, paidProduct: null | number = null) {
  return {
    bot,
    card_valid_hours: 48,
    cumulative_access_limit_minutes: null,
    daily_reward_limit: 1,
    paid_product: paidProduct,
    reward_minutes: bot === 2 ? 360 : 60,
    rewards_enabled: bot === 2,
  };
}

function product(id: number, bot = 1) {
  return {
    bot,
    currency: 'USDT',
    enabled: true,
    id,
    name: `订阅商品${id}`,
    price: '5.00',
    service: null,
    subscription_days: 30,
  };
}

function rewards(bot: number) {
  return {
    count: 2,
    results: [false, true].map((present, id) => ({
      bot,
      channel_title: `频道-${bot}`,
      clicker_present: present,
      id: id + 1,
      minutes: 60,
      reward_date: '2026-12-27',
    })),
  };
}

const administrator = {
  id: 7,
  username: 'editor',
  updated_at: '2026-12-29T11:22:33.121234+08:00',
  telegram_id: '9007199254740993',
  phone: 'hidden-phone',
  has_session: true,
  status: 'logged_in',
};
const accountsPath = '/telegram-accounts/';
const sharePublishPath = '/reading/articles/4/publish/';
const accountSelect = '选择频道管理员账号';
const accountOption = '@editor · Telegram ID 9007199254740993';
let unmount: () => void;

async function mount(
  beforeFirstBotRead?: (url: string) => Promise<void>,
  {
    bound = false,
    articles = false,
    paged = false,
    keyed = false,
    published = false,
    missingMessageId = false,
    inline = false,
  } = {},
) {
  request.mockImplementation(async ({ data, method, params, url }) => {
    if (url === '/bots/1/' || url === '/bots/2/') {
      const id = Number(url.split('/')[2]);
      return {
        data: { id, name: '阅读机器人', telegram_id: String(id + 7000) },
      };
    }
    if (url === '/reading/settings/' && method === 'PATCH') {
      return { data: { ...settings(data.bot), ...data } };
    }
    if (url === '/commerce/products/7/') {
      await beforeFirstBotRead?.(url);
      return { data: { ...product(7), enabled: false } };
    }
    if (url === '/commerce/products/') {
      return {
        data: {
          count: 5,
          results: [
            product(8),
            { ...product(9), enabled: false },
            { ...product(10), subscription_days: 0 },
            { ...product(11), service: 1 },
            product(12, 2),
          ],
        },
      };
    }
    if (url === '/reading/articles/1/' && method === 'PATCH')
      return { data: { tier: 'points', ...data, channel: 3, id: 1 } };
    if (url === '/reading/articles/' && method === 'POST')
      return { data: { ...data, id: 5 } };
    if (url.endsWith('/grant/') && method === 'POST') {
      return {
        data: {
          ...data,
          channel: 3,
          expires_at: '2027-01-01T20:00:00Z',
          replayed: true,
        },
      };
    }
    if (url === accountsPath) {
      const results = [
        administrator,
        {
          ...administrator,
          id: 8,
          username: 'expired',
          status: 'session_expired',
        },
        { ...administrator, id: 9, username: 'unknown', telegram_id: null },
        { ...administrator, id: 10, username: 'missing', has_session: false },
      ];
      return { data: { count: results.length, results } };
    }
    if (url === sharePublishPath && method === 'POST') {
      published = true;
      inline = Boolean(data.publisher_account);
      return {
        data: {
          bot: 1,
          channel: 3,
          id: 4,
          channel_message_id: 5,
          publication_via_inline: inline,
        },
      };
    }
    if (url === '/groups/345/') {
      throw Object.assign(new Error('频道不存在'), {
        isAxiosError: true,
        response: { status: 404 },
      });
    }
    if (url === '/groups/3/')
      return {
        data: { id: 3, title: '文章频道', bot: 1, group_type: 'channel' },
      };
    if (url === '/groups/7/')
      return {
        data: { id: 7, title: '新来源频道', bot: 1, group_type: 'channel' },
      };
    if (url === '/groups/') {
      return {
        data: {
          count: 1,
          results: [
            { id: 7, title: '新来源频道', bot: 1, group_type: 'channel' },
          ],
        },
      };
    }
    if (url === '/reading/points/') return { data: { count: 0, results: [] } };
    const bot = params.bot;
    if (bot === 1) await beforeFirstBotRead?.(url);
    if (url === '/reading/settings/')
      return { data: settings(bot, bot === 1 && bound ? 7 : null) };
    if (paged && ['/reading/articles/', '/reading/rewards/'].includes(url)) {
      const row = {
        bot,
        channel: params.channel ?? 3,
        id: params.page,
        channel_title: `奖励-${bot}-第${params.page}页`,
        title: `文章-${bot}-第${params.page}页`,
        tier: 'points',
        enabled: true,
      };
      return { data: { count: 83, results: [row] } };
    }
    if (url === '/reading/rewards/') return { data: rewards(bot) };
    if (url === '/reading/articles/') {
      const results = articles
        ? ['points', 'free', 'paid', 'share'].map((tier, i) => ({
            body: '受限内容',
            bot,
            bot_name: '阅读机器人',
            channel: 3,
            channel_telegram_id: '-9007199254740993',
            channel_title: '文章频道',
            channel_message_id:
              tier === 'share' && published && !missingMessageId ? 5 : null,
            publication_via_inline: tier === 'share' && inline,
            published_at:
              tier === 'share' && published ? '2026-12-30T12:34:56Z' : null,
            enabled: true,
            id: i + 1,
            summary: '公开摘要第一行\n确认用的第二行，超长部分',
            public_summary: `文章${i + 1}\n\n公开摘要第一行\n确认用的第二行…`,
            tier,
            title: `文章${i + 1}`,
            updated_at: '2026-12-26T12:34:56.123456+08:00',
          }))
        : [];
      return { data: { count: results.length, results } };
    }
    throw new Error(`未模拟的请求 ${url}`);
  });
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      {
        component: ReadingPage,
        name: 'TelegramReading',
        path: '/admin/reading',
      },
    ],
  });
  await router.push('/admin/reading?bot=1');
  const host = document.createElement('div');
  document.body.append(host);
  // 与 Vben 默认按完整路径挂载的行为一致，变更筛选时销毁原阅读页。
  const app = createApp({
    render: () =>
      h(ReadingPage, { key: keyed ? router.currentRoute.value.fullPath : 1 }),
  }).use(router);
  app.mount(host);
  unmount = () => app.unmount();
  return router;
}

async function openTab(label: string) {
  const tab = await vi.waitFor(() => {
    const match = [
      ...document.querySelectorAll<HTMLElement>('[role="tab"]'),
    ].find((node) => node.textContent?.trim().startsWith(label));
    if (!match) throw new Error(`找不到标签 ${label}`);
    return match;
  });
  tab.click();
  await nextTick();
}

const pane = () => document.querySelector('.ant-tabs-tabpane-active');
const checked = () =>
  pane()?.querySelector('[role="switch"]')?.getAttribute('aria-checked');

afterEach(() => {
  unmount?.();
  Modal.destroyAll();
  message.destroy();
  document.body.replaceChildren();
  request.mockReset();
  vi.restoreAllMocks();
  sessionStorage.clear();
  canEditProducts.value = true;
  accountAccess.value = 'allowed';
});

it('提示目标会话的奖励重置时间，保存时保留已关闭的开关和卡片时限', async () => {
  await mount();
  await openTab('阅读设置');
  await vi.waitFor(() => expect(checked()).toBe('false'));
  expect(
    pane()
      ?.querySelector('[aria-label="分享卡片有效小时数"]')
      ?.getAttribute('aria-valuemax'),
  ).toBe('8760');
  for (const word of ['查看文章', '北京时间', '04:00', '同一目标']) {
    expect(document.body.textContent).toContain(word);
  }
  await click('保存设置');
  const writes = request.mock.calls.filter(
    ([config]) => config.method === 'PATCH',
  );
  expect(writes).toHaveLength(1);
  expect(writes[0]?.[0].data).toEqual({
    bot: 1,
    card_valid_hours: 48,
    cumulative_access_limit_minutes: null,
    daily_reward_limit: 1,
    reward_minutes: 60,
    rewards_enabled: false,
  });
});

it('切换机器人后忽略迟到设置和奖励，区分分享即解锁与点击获奖', async () => {
  const first = pendingResponse();
  const router = await mount(async () => {
    await first.promise;
  });
  await vi.waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      expect.objectContaining({ url: '/reading/rewards/' }),
    ),
  );
  await router.replace('/admin/reading?bot=2');
  await openTab('阅读设置');
  await vi.waitFor(() => expect(checked()).toBe('true'));
  first.resolve(null);
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(checked()).toBe('true');
  await openTab('奖励记录');
  await vi.waitFor(() => expect(pane()?.textContent).toContain('频道-2'));
  expect(pane()?.textContent).not.toContain('频道-1');
  expect(pane()?.textContent).toContain('获奖方式');
  expect(pane()?.querySelector('tr[data-row-key="1"]')?.textContent).toContain(
    '分享成功',
  );
  expect(pane()?.querySelector('tr[data-row-key="2"]')?.textContent).toContain(
    '卡片点击',
  );
});

it('读取失败时不允许把默认设置写回，重试后显示原来的关闭状态', async () => {
  const read = vi.fn().mockRejectedValueOnce(new Error('读取失败'));
  await mount(async (url) => {
    if (url === '/reading/settings/') await read();
  });
  await openTab('阅读设置');
  await vi.waitFor(() => expect(pane()?.textContent).toContain('重新加载'));
  expect(pane()?.textContent).not.toContain('保存设置');
  await click('重新加载');
  await vi.waitFor(() => expect(checked()).toBe('false'));
  expect(read).toHaveBeenCalledTimes(2);
});

it('四种阅读条件分别显示，仅积分文章允许手工授权，编辑时保留原选项', async () => {
  await mount(undefined, { articles: true });
  await vi.waitFor(() => expect(pane()?.textContent).toContain('文章3'));
  for (const [id, tier] of [
    [1, '积分订阅'],
    [2, '免费订阅'],
    [3, '付费订阅'],
    [4, '分享或付费'],
  ] as const) {
    const row = pane()?.querySelector(`tr[data-row-key="${id}"]`);
    expect(row?.textContent).toContain(tier);
    expect(row?.textContent?.includes('授权')).toBe(id === 1);
  }
  await click('编辑');
  await vi.waitFor(() => {
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog?.textContent).toContain('阅读机器人 · #1');
    expect(dialog?.textContent).toContain('文章频道 · -9007199254740993');
    expect(dialog?.querySelector('[aria-label="选择频道"]')).toBeNull();
    expect(dialog?.querySelector('[aria-label="选择机器人"]')).toBeNull();
    expect(
      dialog?.querySelector<HTMLInputElement>('input[value="points"]')?.checked,
    ).toBe(true);
  });
  const option = await vi.waitFor(() => {
    const radio = document.querySelector<HTMLInputElement>(
      'input[type="radio"][value="paid"]',
    );
    if (!radio) throw new Error('未加载付费选项');
    return radio;
  });
  option.click();
  await nextTick();
  expect(document.body.textContent).toContain('无法解锁这篇付费文章');
  await click('保存');
  await vi.waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      expect.objectContaining({
        data: {
          bot: 1,
          expected_updated_at: '2026-12-26T12:34:56.123456+08:00',
          tier: 'paid',
        },
        method: 'PATCH',
        url: '/reading/articles/1/',
      }),
    ),
  );
  expect(
    request.mock.calls.find(([c]) => c.method === 'PATCH')?.[0].data,
  ).not.toHaveProperty('channel');
});

it('只改标题只提交差异和原始版本，冲突后保留输入且不自动重试', async () => {
  await mount(undefined, { articles: true });
  await click('编辑');
  await vi.waitFor(() =>
    expect(document.querySelector('input[aria-label="标题"]')).toBeTruthy(),
  );
  await input('标题', '待保留的修改');
  const error = vi.spyOn(message, 'error');
  request.mockRejectedValueOnce({
    isAxiosError: true,
    response: { status: 409, data: { detail: '文章已变更，请刷新。' } },
  });
  await click('保存');
  await vi.waitFor(() =>
    expect(error).toHaveBeenCalledWith('文章已变更，请刷新。'),
  );
  expect(callsTo('/reading/articles/1/').map((c) => c.data)).toEqual([
    {
      bot: 1,
      expected_updated_at: '2026-12-26T12:34:56.123456+08:00',
      title: '待保留的修改',
    },
  ]);
  expect(
    document.querySelector<HTMLInputElement>('input[aria-label="标题"]')?.value,
  ).toBe('待保留的修改');
});

async function selectTier(tier: string) {
  const option = await vi.waitFor(() => {
    const radio = document.querySelector<HTMLInputElement>(
      `[role="dialog"] input[type="radio"][value="${tier}"]`,
    );
    if (!radio) throw new Error(`未加载阅读条件 ${tier}`);
    return radio;
  });
  option.click();
  await nextTick();
  expect(option.checked).toBe(true);
}

it('分享或付费需逐篇选择，取消后新建仍默认积分订阅', async () => {
  await mount();
  const pointsSelected = () =>
    document.querySelector<HTMLInputElement>(
      '[role="dialog"] input[value="points"]',
    )?.checked;
  await click('新建文章');
  await vi.waitFor(() => expect(pointsSelected()).toBe(true));
  await selectTier('share');
  expect(document.body.textContent).toContain('分享奖励已关闭');
  expect(document.body.textContent).toContain('只解锁所分享的这一篇');
  expect(document.body.textContent).toContain('有效付费订阅者可直接阅读');
  await click('取消');
  await click('新建文章');
  await vi.waitFor(() => expect(pointsSelected()).toBe(true));
  expect(document.body.textContent).not.toContain('分享奖励已关闭');
  expect(request.mock.calls.some(([c]) => c.method === 'POST')).toBe(false);
});

it('选择分享或付费时提醒未配置解锁方式，切换机器人后按已保存的奖励时长说明', async () => {
  const router = await mount();
  await click('新建文章');
  await selectTier('share');
  const dialog = () => document.querySelector('[role="dialog"]');
  await vi.waitFor(() =>
    expect(dialog()?.textContent).toContain('分享奖励已关闭，且未绑定订阅商品'),
  );
  await click('取消');
  await router.replace('/admin/reading?bot=2');
  await vi.waitFor(() =>
    expect(callsTo('/reading/settings/').at(-1).params.bot).toBe(2),
  );
  await click('新建文章');
  await selectTier('share');
  await vi.waitFor(() =>
    expect(dialog()?.textContent).toContain('本篇可读 6 小时'),
  );
  expect(dialog()?.textContent).toContain('Telegram 确认发送后');
  expect(dialog()?.textContent).toContain('重复分享不会延长有效期');
  expect(dialog()?.textContent).toContain('到期后可重新分享');
  expect(dialog()?.textContent).toContain('目前只能通过分享解锁');
  expect(dialog()?.textContent).not.toContain('分享奖励已关闭');
});

it('单篇分享的时长采用已保存的较短上限', async () => {
  const router = await mount();
  await router.replace('/admin/reading?bot=2');
  await openTab('阅读设置');
  await vi.waitFor(() => expect(checked()).toBe('true'));
  await input('累计阅读时长上限（分钟）', '90');
  await click('保存设置');
  await click('新建文章');
  await selectTier('share');
  await vi.waitFor(() =>
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain(
      '本篇可读 90 分钟',
    ),
  );
});

it.each(['points', 'share', 'free'])(
  '新建文章提交来源频道和阅读条件 %s',
  async (tier) => {
    await mount();
    await click('新建文章');
    await vi.waitFor(() =>
      expect(document.querySelector('[aria-label="选择频道"]')).toBeTruthy(),
    );
    await choose('选择频道', '新来源频道');
    if (tier !== 'points') await selectTier(tier);
    await input('标题', '新文章');
    for (const label of ['公开摘要', '受限全文']) {
      const area = document.querySelector<HTMLTextAreaElement>(
        `textarea[aria-label="${label}"]`,
      );
      if (!area) throw new Error(`未找到${label}输入框`);
      area.value = label;
      area.dispatchEvent(new Event('input', { bubbles: true }));
    }
    await nextTick();
    await click('保存');
    await vi.waitFor(() =>
      expect(request).toHaveBeenCalledWith(
        expect.objectContaining({
          url: '/reading/articles/',
          method: 'POST',
          data: expect.objectContaining({
            bot: 1,
            channel: 7,
            tier,
            title: '新文章',
            body: '受限全文',
            summary: '公开摘要',
          }),
        }),
      ),
    );
  },
);

async function shareAction(label: string) {
  return vi.waitFor(() => {
    const actions = pane()?.querySelectorAll<HTMLButtonElement>(
      'tr[data-row-key="4"] button',
    );
    const action = [...(actions ?? [])].find(
      (node) => node.textContent?.replaceAll(/\s+/gu, '') === label,
    );
    if (!action) throw new Error('未找到文章操作按钮');
    return action;
  });
}

async function selectAdministrator() {
  await vi.waitFor(() => {
    const selector = document
      .querySelector(`[aria-label="${accountSelect}"]`)
      ?.closest('.ant-select');
    expect(selector?.classList.contains('ant-select-disabled')).toBe(false);
  });
  await choose(accountSelect, accountOption);
}

async function openSharePublishPreview() {
  const open = await shareAction('发布摘要');
  open.click();
  await nextTick();
}

it('分享或付费的发布确认只预览公开摘要并提示解锁条件', async () => {
  await mount(undefined, { articles: true });
  await openSharePublishPreview();
  await vi.waitFor(() => {
    const text = document.querySelector('.ant-modal-body')?.textContent;
    expect(text).toContain('分享或付费');
    expect(text).toContain('分享奖励已关闭，且未绑定订阅商品');
    expect(text).toContain('「分享解锁」和「查看全文」');
    expect(text).toContain('正文仅本人临时可见');
    expect(text).toContain('开启分享奖励后，直接分享成功即解锁本篇');
    expect(text).toContain('无需他人点击，也无需私聊机器人');
    expect(text).toContain('公开摘要第一行');
    expect(text).not.toContain('受限内容');
  });
});

it('分享奖励启用时在发布预览显示实际时长和频道内阅读方式', async () => {
  const router = await mount(undefined, { articles: true });
  await router.replace('/admin/reading?bot=2');
  await vi.waitFor(() =>
    expect(callsTo('/reading/settings/').at(-1).params.bot).toBe(2),
  );
  await openSharePublishPreview();
  await vi.waitFor(() => {
    const preview = document.querySelector('.ant-modal-body');
    expect(preview?.textContent).toContain(
      'Telegram 确认发送后，本篇可读 6 小时',
    );
    expect(preview?.textContent).toContain('先点「查看全文」收到临时摘要');
    expect(preview?.textContent).toContain(
      '3 分钟内分享成功，摘要可能自动展开为全文',
    );
    expect(preview?.textContent).toContain('回到原帖点「查看全文」');
    expect(preview?.textContent).toContain('在支持的客户端');
    expect(preview?.textContent).not.toContain('受限内容');
  });
});

it('内联首发须明确选择已登录管理员，防止重复请求且只提交身份和版本', async () => {
  await mount(undefined, { articles: true });
  await openSharePublishPreview();
  await vi.waitFor(() => expect(button('发布内联卡片')?.disabled).toBe(true));
  expect(callsTo(accountsPath)[0]?.params).toEqual({ page: 1, page_size: 20 });
  await selectAdministrator();
  for (const hidden of ['hidden-phone', '@missing', '@expired', '@unknown'])
    expect(document.body.textContent).not.toContain(hidden);
  const confirm = button('发布内联卡片');
  if (!confirm) throw new Error('未找到内联发布按钮');
  expect(confirm.disabled).toBe(false);
  confirm.click();
  confirm.click();
  await vi.waitFor(() => expect(callsTo(sharePublishPath)).toHaveLength(1));
  expect(callsTo(sharePublishPath)[0]).toMatchObject({
    method: 'POST',
    timeout: 45_000,
  });
  expect(callsTo(sharePublishPath)[0].data).toEqual({
    expected_channel_telegram_id: '-9007199254740993',
    expected_telegram_bot_id: '7001',
    expected_updated_at: '2026-12-26T12:34:56.123456+08:00',
    publisher_account: 7,
    expected_publisher_telegram_id: administrator.telegram_id,
    expected_publisher_updated_at: administrator.updated_at,
  });
  await vi.waitFor(() => expect(pane()?.textContent).toContain('内联卡片'));
  const action = await shareAction('发布摘要');
  expect(action.disabled).toBe(true);
});

it('内联卡片不能换层或重新发布，正文更新只提交修改字段', async () => {
  await mount(undefined, { articles: true, published: true, inline: true });
  const action = await shareAction('发布摘要');
  expect(action.disabled).toBe(true);
  const edit = await shareAction('编辑');
  edit.click();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('修改标题或摘要不会同步'),
  );
  expect(
    document.querySelector<HTMLInputElement>('input[value="points"]')?.disabled,
  ).toBe(true);
  const field = document.querySelector<HTMLTextAreaElement>(
    'textarea[aria-label="受限全文"]',
  );
  if (!field) throw new Error('未找到受限全文输入框');
  field.value = '更新后的正文';
  field.dispatchEvent(new Event('input', { bubbles: true }));
  await nextTick();
  request.mockResolvedValueOnce({
    data: { id: 4, tier: 'share', bot: 1, channel: 3 },
  });
  await click('保存');
  await vi.waitFor(() =>
    expect(callsTo('/reading/articles/4/')[0]?.data).toEqual({
      expected_updated_at: '2026-12-26T12:34:56.123456+08:00',
      bot: 1,
      body: '更新后的正文',
    }),
  );
});

it.each(['forbidden', 'disabled', 'published', 'legacy'] as const)(
  '权限、模块或已发帖限制为 %s 时不查询账号，普通发布不带会话信息',
  async (reason) => {
    if (reason === 'forbidden' || reason === 'disabled')
      accountAccess.value = reason;
    await mount(undefined, {
      articles: true,
      published: reason === 'published' || reason === 'legacy',
      missingMessageId: reason === 'legacy',
    });
    await openSharePublishPreview();
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('普通帖无法直接选群分享'),
    );
    expect(button('发布内联卡片')).toBeUndefined();
    expect(callsTo(accountsPath)).toHaveLength(0);
    await click('发布');
    expect(callsTo(sharePublishPath)[0]?.data).toEqual({
      expected_channel_telegram_id: '-9007199254740993',
      expected_telegram_bot_id: '7001',
      expected_updated_at: '2026-12-26T12:34:56.123456+08:00',
    });
  },
);

it('选定账号后显式切回普通发布，不带上次的管理员身份', async () => {
  await mount(undefined, { articles: true });
  await openSharePublishPreview();
  await selectAdministrator();
  const standard = document.querySelectorAll<HTMLInputElement>(
    '[role="dialog"] input[type="radio"]',
  )[1];
  if (!standard) throw new Error('未找到普通发布选项');
  standard.click();
  await nextTick();
  expect(document.body.textContent).toContain('普通帖无法直接选群分享');
  await click('发布');
  expect(callsTo(sharePublishPath)[0].data).not.toHaveProperty(
    'publisher_account',
  );
});

it('读取账号失败可重试，空页可翻到下一页，账号变更不自动重发或降级', async () => {
  await mount(undefined, { articles: true });
  const open = await shareAction('发布摘要');
  request.mockRejectedValueOnce(new Error('模拟超时'));
  open.click();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('无法读取 Telegram 账号'),
  );
  expect(button('发布内联卡片')?.disabled).toBe(true);
  request.mockResolvedValueOnce({ data: { count: 21, results: [] } });
  await click('重试');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('本页没有可用的已登录账号'),
  );
  document
    .querySelector<HTMLElement>('[role="dialog"] .ant-pagination-next')
    ?.click();
  await vi.waitFor(() =>
    expect(callsTo(accountsPath).at(-1)?.params.page).toBe(2),
  );
  await selectAdministrator();
  const error = vi.spyOn(message, 'error');
  const detail = '管理员账号已变更，请重新选择。';
  request.mockRejectedValueOnce({
    isAxiosError: true,
    response: { status: 409, data: { detail } },
  });
  await click('发布内联卡片');
  await vi.waitFor(() => expect(error).toHaveBeenCalledWith(detail));
  expect(callsTo(sharePublishPath)).toHaveLength(1);
  expect(callsTo('/reading/articles/')).toHaveLength(2);
});

it('切换机器人后迟到的账号列表不能重新启用发布，账号权限撤销时关闭弹窗', async () => {
  const router = await mount(undefined, { articles: true });
  const open = await shareAction('发布摘要');
  const oldAccounts = pendingResponse();
  request.mockReturnValueOnce(oldAccounts.promise);
  open.click();
  await vi.waitFor(() => expect(callsTo(accountsPath)).toHaveLength(1));
  await router.replace('/admin/reading?bot=2');
  oldAccounts.resolve({ data: { count: 1, results: [administrator] } });
  await vi.waitFor(() =>
    expect(callsTo('/reading/articles/').at(-1)?.params.bot).toBe(2),
  );
  expect(button('发布内联卡片')).toBeUndefined();
  await openSharePublishPreview();
  await selectAdministrator();
  accountAccess.value = 'forbidden';
  await nextTick();
  expect(button('发布内联卡片')).toBeUndefined();
  expect(callsTo(sharePublishPath)).toHaveLength(0);
});

it('服务器未确认内联卡片时提示先核对频道，不自动重试', async () => {
  await mount(undefined, { articles: true });
  await openSharePublishPreview();
  await selectAdministrator();
  const warning = vi.spyOn(message, 'warning');
  const success = vi.spyOn(message, 'success');
  request.mockResolvedValueOnce({
    data: { bot: 1, channel: 3, id: 4, publication_via_inline: false },
  });
  await click('发布内联卡片');
  await vi.waitFor(() =>
    expect(warning).toHaveBeenCalledWith(
      '未能确认发布结果，请先核对频道，避免重复发布。',
    ),
  );
  expect(success).not.toHaveBeenCalled();
  expect(callsTo(sharePublishPath)).toHaveLength(1);
});

it('积分文章可以改为分享或付费，只提交新条件和版本信息', async () => {
  await mount(undefined, { articles: true, bound: true });
  await click('编辑');
  await selectTier('share');
  expect(document.querySelector('[role="dialog"]')?.textContent).toContain(
    '有效付费订阅者仍可直接阅读',
  );
  await click('保存');
  await vi.waitFor(() =>
    expect(callsTo('/reading/articles/1/').map((c) => c.data)).toEqual([
      {
        bot: 1,
        expected_updated_at: '2026-12-26T12:34:56.123456+08:00',
        tier: 'share',
      },
    ]),
  );
});

it('分享文章改为积分时，服务端返回旧权限则保留表单并提示核对', async () => {
  await mount(undefined, { articles: true });
  const edit = await shareAction('编辑');
  edit.click();
  await selectTier('points');
  const warning = vi.spyOn(message, 'warning');
  request.mockResolvedValueOnce({
    data: { bot: 1, channel: 3, id: 4, tier: 'share' },
  });
  await click('保存');
  await vi.waitFor(() =>
    expect(warning).toHaveBeenCalledWith(
      '未能确认文章的阅读权限，请刷新核对后再操作。',
    ),
  );
  expect(callsTo('/reading/articles/4/')[0]?.data.tier).toBe('points');
  expect(
    document.querySelector<HTMLInputElement>(
      '[role="dialog"] input[value="points"]',
    )?.checked,
  ).toBe(true);
});

it.each(['发布摘要', '删除'])(
  '%s 发生 409 时显示后端的具体错误',
  async (action) => {
    await mount(undefined, { articles: true });
    await vi.waitFor(() => expect(pane()?.textContent).toContain('文章1'));
    const detail = `${action}冲突，已存在分享记录`;
    const error = vi.spyOn(message, 'error');
    await click(action);
    const confirm = await vi.waitFor(() => {
      const label = action === '发布摘要' ? '发布' : '删除';
      const button = [
        ...document.querySelectorAll<HTMLButtonElement>(
          '[role="dialog"] button',
        ),
      ].find((node) => node.textContent?.replaceAll(/\s+/gu, '') === label);
      if (!button) throw new Error('等待二次确认');
      return button;
    });
    if (action === '发布摘要') {
      const preview = document.querySelector('.ant-modal-body');
      expect(preview?.textContent).toContain('文章频道');
      expect(preview?.textContent).toContain('-9007199254740993');
      expect(preview?.textContent).toContain('文章1');
      expect(preview?.textContent).toContain('确认用的第二行');
      expect(preview?.textContent).toContain('「查看文章」');
      expect(preview?.textContent).toContain('机器人私聊');
      expect(preview?.textContent).not.toContain('「分享解锁」');
      expect(preview?.textContent).not.toContain('超长部分');
      expect(preview?.textContent).not.toContain('受限内容');
    }
    request.mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 409, data: { detail } },
    });
    confirm.click();
    await vi.waitFor(() => expect(error).toHaveBeenCalledWith(detail));
    expect(request.mock.calls.filter(([c]) => c.method)).toHaveLength(1);
    if (action === '发布摘要') {
      expect(callsTo('/reading/articles/1/publish/')[0].data).toEqual({
        expected_channel_telegram_id: '-9007199254740993',
        expected_telegram_bot_id: '7001',
        expected_updated_at: '2026-12-26T12:34:56.123456+08:00',
      });
    }
  },
);

it('订阅说明与签到规则可见，商品选择限定同机器人、在售、未绑定服务的订阅商品', async () => {
  await mount();
  await openTab('阅读设置');
  await vi.waitFor(() => expect(pane()?.textContent).toContain('/checkin'));
  for (const copy of [
    '100 积分',
    '10 天',
    '/redeem',
    '/subscribe',
    '/points',
    '1–5',
    '分享或付费',
    '只解锁所分享的这一篇',
    '不增加积分文章的阅读时长',
    '确认发送后即解锁本篇，无需他人点击，也无需私聊机器人',
    '直接分享后，回到原帖点「查看全文」',
    '3 分钟内分享成功，摘要可能自动展开为全文',
    '广播频道可能不允许机器人主动发送临时消息',
    '取消分享、普通转发或未收到发送回执均不解锁',
    '到期后可重新分享',
    '其他类型的文章共用同一目标每天一次的额度',
    '内联模式',
    '100%',
  ])
    expect(pane()?.textContent).toContain(copy);
  expect(pane()?.textContent).not.toContain('每篇每天可获奖一次');
  await choose('选择付费订阅商品', '订阅商品8 · #8 · 5.00 USDT / 30 天');
  expect(request).toHaveBeenCalledWith(
    expect.objectContaining({
      params: expect.objectContaining({
        bot: 1,
        enabled: true,
        kind: 'subscription',
        page: 1,
        page_size: 20,
      }),
      url: '/commerce/products/',
    }),
  );
  for (const id of [9, 10, 11, 12])
    expect(document.body.textContent).not.toContain(`订阅商品${id}`);
  await click('保存设置');
  const config = request.mock.calls.find(([c]) => c.method === 'PATCH')?.[0];
  expect(config.data).toMatchObject({ bot: 1, paid_product: 8 });
});

it('加载已下架商品并保留其信息，显式解绑时只提交 null', async () => {
  await mount(undefined, { bound: true });
  await openTab('阅读设置');
  await vi.waitFor(() => expect(pane()?.textContent).toContain('已下架'));
  const clear = pane()?.querySelector('.ant-select-clear');
  expect(clear).toBeTruthy();
  if (!clear) throw new Error('未找到清空商品按钮');
  clear.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
  await nextTick();
  expect(pane()?.textContent).toContain('原商品的有效订阅');
  await click('保存设置');
  expect(
    request.mock.calls.find(([c]) => c.method === 'PATCH')?.[0].data
      .paid_product,
  ).toBeNull();
});

it('无商品管理权限时不读取或覆盖付费商品', async () => {
  canEditProducts.value = false;
  await mount(undefined, { bound: true });
  await openTab('阅读设置');
  await vi.waitFor(() =>
    expect(pane()?.textContent).toContain('已绑定商品 #7'),
  );
  expect(document.querySelector('[aria-label="选择付费订阅商品"]')).toBeNull();
  await click('保存设置');
  expect(
    request.mock.calls.some(([c]) => c.url.startsWith('/commerce/products/')),
  ).toBe(false);
  expect(
    request.mock.calls.find(([c]) => c.method === 'PATCH')?.[0].data,
  ).not.toHaveProperty('paid_product');
});

it('切换机器人时迟到的已绑定商品详情不得覆盖新选择或保存到新机器人', async () => {
  const pending = pendingResponse();
  const router = await mount(
    async (url) => {
      if (url === '/commerce/products/7/') await pending.promise;
    },
    { bound: true },
  );
  await openTab('阅读设置');
  await vi.waitFor(() =>
    expect(
      request.mock.calls.some(([c]) => c.url === '/commerce/products/7/'),
    ).toBe(true),
  );
  await router.replace('/admin/reading?bot=2');
  await vi.waitFor(() => expect(checked()).toBe('true'));
  pending.resolve(null);
  await nextTick();
  expect(pane()?.textContent).not.toContain('订阅商品7');
  await click('保存设置');
  const config = request.mock.calls.find(([c]) => c.method === 'PATCH')?.[0];
  expect(config.data.bot).toBe(2);
  expect(config.data).not.toHaveProperty('paid_product');
});

it('仅进入积分流水后查询，使用当前机器人且不带频道过滤', async () => {
  await mount();
  await vi.waitFor(() =>
    expect(
      request.mock.calls.some(([c]) => c.url === '/reading/articles/'),
    ).toBe(true),
  );
  expect(request.mock.calls.some(([c]) => c.url === '/reading/points/')).toBe(
    false,
  );
  await openTab('积分流水');
  await vi.waitFor(() => expect(pane()?.textContent).toContain('暂无积分流水'));
  const calls = request.mock.calls.filter(
    ([c]) => c.url === '/reading/points/',
  );
  expect(calls).toHaveLength(1);
  expect(calls[0]?.[0].params).toEqual({ bot: 1, page: 1, page_size: 20 });
});

async function goTo(page: number) {
  const item = await vi.waitFor(() => {
    const node = pane()?.querySelector<HTMLElement>(
      `.ant-pagination-item-${page}`,
    );
    if (!node) throw new Error('等待分页器');
    return node;
  });
  item.click();
  await nextTick();
}

function callsTo(url: string) {
  return request.mock.calls
    .filter(([call]) => call.url === url)
    .map(([call]) => call);
}

it.each(['1&channel=345', '1&channel=abc', '2&channel=7'])(
  '无效频道链接 bot=%s 不会回退到其他频道，明确选择全部后才取消筛选',
  async (query) => {
    const router = await mount(undefined, { articles: true });
    await vi.waitFor(() => expect(pane()?.textContent).toContain('文章1'));
    request.mockClear();
    await router.replace(`/admin/reading?bot=${query}`);
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('指定的频道无效'),
    );
    expect(callsTo('/reading/articles/')).toHaveLength(0);
    expect(callsTo('/reading/rewards/')).toHaveLength(0);
    expect(document.body.textContent).not.toContain('文章1');
    for (const label of ['编辑', '发布摘要', '删除', '新建文章']) {
      expect(button(label)).toBeUndefined();
    }
    await click('查看全部频道');
    await vi.waitFor(() => expect(pane()?.textContent).toContain('文章1'));
    expect(router.currentRoute.value.query.channel).toBeUndefined();
    for (const url of ['/reading/articles/', '/reading/rewards/']) {
      expect(callsTo(url)).toHaveLength(1);
      expect(callsTo(url)[0].params).not.toHaveProperty('channel');
    }
  },
);

it('频道详情暂时不可用时保留筛选，重试成功后只查询指定频道', async () => {
  const router = await mount(undefined, { paged: true });
  await vi.waitFor(() => expect(pane()?.textContent).toContain('文章-1-第1页'));
  request.mockClear();
  request
    .mockResolvedValueOnce({ data: { id: 1, name: '阅读机器人' } })
    .mockRejectedValueOnce({ isAxiosError: true, response: { status: 503 } });
  await router.replace('/admin/reading?bot=1&channel=7');
  await click('重新核对频道');
  await vi.waitFor(() => expect(pane()?.textContent).toContain('文章-1-第1页'));
  for (const url of ['/reading/articles/', '/reading/rewards/']) {
    expect(callsTo(url).map((call) => call.params.channel)).toEqual([7]);
  }
});

it(
  '文章和奖励记录独立向服务端翻页，切换机器人和频道后都从第一页显示',
  { timeout: 20_000 },
  async () => {
    const router = await mount(undefined, { paged: true });
    await goTo(3);
    await vi.waitFor(() =>
      expect(pane()?.textContent).toContain('文章-1-第3页'),
    );
    expect(callsTo('/reading/articles/').at(-1).params).toEqual({
      bot: 1,
      page: 3,
      page_size: 20,
    });
    expect(callsTo('/reading/rewards/')).toHaveLength(1);
    await openTab('奖励记录');
    await goTo(2);
    await vi.waitFor(() =>
      expect(pane()?.textContent).toContain('奖励-1-第2页'),
    );
    expect(callsTo('/reading/rewards/').at(-1).params).toEqual({
      bot: 1,
      page: 2,
      page_size: 20,
    });
    expect(callsTo('/reading/articles/')).toHaveLength(2);
    await openTab('文章管理');
    expect(pane()?.textContent).toContain('文章-1-第3页');
    await router.replace('/admin/reading?bot=1&channel=7');
    await vi.waitFor(() =>
      expect(pane()?.textContent).toContain('文章-1-第1页'),
    );
    for (const path of ['/reading/articles/', '/reading/rewards/']) {
      expect(callsTo(path).at(-1).params).toEqual({
        bot: 1,
        channel: 7,
        page: 1,
        page_size: 20,
      });
    }
    await goTo(2);
    await vi.waitFor(() =>
      expect(callsTo('/reading/articles/').at(-1).params).toEqual({
        bot: 1,
        channel: 7,
        page: 2,
        page_size: 20,
      }),
    );
    await router.replace('/admin/reading?bot=2');
    await vi.waitFor(() =>
      expect(pane()?.textContent).toContain('文章-2-第1页'),
    );
    for (const path of ['/reading/articles/', '/reading/rewards/']) {
      expect(callsTo(path).at(-1).params).toEqual({
        bot: 2,
        page: 1,
        page_size: 20,
      });
    }
  },
);

it.each(['文章管理', '奖励记录'])(
  '%s 忽略逆序返回的旧页内容及总数',
  { timeout: 15_000 },
  async (tab) => {
    await mount(undefined, { paged: true });
    await openTab(tab);
    const old = pendingResponse();
    request.mockReturnValueOnce(old.promise);
    await goTo(2);
    await goTo(3);
    await vi.waitFor(() => expect(pane()?.textContent).toContain('第3页'));
    old.resolve({
      data: {
        count: 1,
        results: [
          { bot: 1, channel: 3, id: 500, title: '过期', channel_title: '过期' },
        ],
      },
    });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(pane()?.textContent).not.toContain('过期');
    expect(pane()?.textContent).toContain('第3页');
    expect(
      pane()?.querySelector('.ant-pagination-item-active')?.textContent,
    ).toBe('3');
  },
);

it(
  '删除导致末页失效时仅重读一次第一页，奖励列表不被重置',
  { timeout: 15_000 },
  async () => {
    await mount(undefined, { paged: true });
    await vi.waitFor(() =>
      expect(pane()?.textContent).toContain('文章-1-第1页'),
    );
    request.mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 404, data: {} },
    });
    await goTo(5);
    await vi.waitFor(() =>
      expect(
        callsTo('/reading/articles/').map(({ params }) => params.page),
      ).toEqual([1, 5, 1]),
    );
    expect(callsTo('/reading/rewards/')).toHaveLength(1);
    await vi.waitFor(() =>
      expect(
        pane()?.querySelector('.ant-pagination-item-active')?.textContent,
      ).toBe('1'),
    );
  },
);

async function openGrant() {
  await click('授权');
  await vi.waitFor(() =>
    expect(
      document.querySelector('[aria-label="后台 Telegram 用户记录 ID"]'),
    ).toBeTruthy(),
  );
  await input('后台 Telegram 用户记录 ID', '23');
  await input('增加分钟数', '75');
}

it(
  '授予期间防双击，超时或错误回执重试复用编号，已确认后再申请使用新编号',
  { timeout: 20_000 },
  async () => {
    await mount(undefined, { articles: true });
    await openGrant();
    const url = '/reading/articles/1/grant/';
    const pending = pendingResponse();
    const toast = vi.spyOn(message, 'success');
    request.mockReturnValueOnce(pending.promise);
    await vi.waitFor(() => expect(button('授予')?.disabled).toBe(false));
    const submit = button('授予');
    if (!submit) throw new Error('未找到授予按钮');
    submit.click();
    submit.click();
    await nextTick();
    const first = callsTo(url)[0].data;
    expect(first).toEqual({
      expected_telegram_bot_id: '7001',
      user: 23,
      duration_minutes: 75,
      request_id: expect.stringMatching(/^[\da-f-]{36}$/u),
    });
    expect(callsTo(url)).toHaveLength(1);
    pending.reject(new Error('timeout'));
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain(first.request_id),
    );
    request.mockResolvedValueOnce({
      data: {
        user: 23,
        channel: 3,
        request_id: 'wrong',
        replayed: true,
        expires_at: '2026-12-29T23:00:00Z',
      },
    });
    await click('重试原授权');
    await vi.waitFor(() => expect(callsTo(url)).toHaveLength(2));
    expect(toast).not.toHaveBeenCalled();
    await click('重试原授权');
    await vi.waitFor(() =>
      expect(toast).toHaveBeenCalledWith(expect.stringContaining('未重复增加')),
    );
    expect(callsTo(url).map(({ data }) => data)).toEqual([first, first, first]);
    await openGrant();
    await click('授予');
    expect(callsTo(url)[3].data.request_id).not.toBe(first.request_id);
  },
);

it(
  '未确认授权按用户、时长、文章和机器人分别保留编号',
  { timeout: 25_000 },
  async () => {
    const router = await mount(undefined, { paged: true });
    const firstURL = '/reading/articles/1/grant/';
    async function failGrant(url: string) {
      request.mockRejectedValueOnce(new Error('timeout'));
      await click('授予');
      const payload = callsTo(url).at(-1).data;
      await vi.waitFor(() =>
        expect(document.body.textContent).toContain(payload.request_id),
      );
      return payload.request_id;
    }
    await openGrant();
    const ids = [await failGrant(firstURL)];
    await input('后台 Telegram 用户记录 ID', '24');
    ids.push(await failGrant(firstURL));
    await input('增加分钟数', '90');
    ids.push(await failGrant(firstURL));
    await click('取消');
    await goTo(2);
    await vi.waitFor(() =>
      expect(pane()?.textContent).toContain('文章-1-第2页'),
    );
    await openGrant();
    ids.push(await failGrant('/reading/articles/2/grant/'));
    await router.replace('/admin/reading?bot=2');
    await vi.waitFor(() =>
      expect(pane()?.textContent).toContain('文章-2-第1页'),
    );
    await openGrant();
    ids.push(await failGrant(firstURL));
    expect(new Set(ids).size).toBe(5);
  },
);

it(
  '授权超时后改选原频道、重挂载页面均复用原编号，核对后才允许追加',
  { timeout: 25_000 },
  async () => {
    const router = await mount(undefined, { articles: true, keyed: true });
    const url = '/reading/articles/1/grant/';
    await openGrant();
    request.mockRejectedValueOnce(new Error('timeout'));
    await click('授予');
    const first = callsTo(url)[0].data;
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain(first.request_id),
    );
    await click('取消');
    await router.replace('/admin/reading?bot=1&channel=3');
    await openGrant();
    await vi.waitFor(() => expect(button('重试原授权')).toBeTruthy());
    // 模拟刷新后只有浏览器标签页存储仍在。
    unmount();
    document.body.replaceChildren();
    await mount(undefined, { articles: true, keyed: true });
    await openGrant();
    await click('重试原授权');
    expect(callsTo(url)[1].data).toEqual(first);
    await openGrant();
    await click('授予');
    expect(callsTo(url)[2].data.request_id).not.toBe(first.request_id);
  },
);
