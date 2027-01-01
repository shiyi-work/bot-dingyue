import type { DrfPaginatedResponse, PaginatedQuery } from './pagination';

import { requestBotApi } from './bot-api-error';

export type TelegramReadingTier = 'free' | 'paid' | 'points' | 'share';

export interface TelegramReadingArticle {
  body: string;
  bot: number;
  bot_name: string;
  channel: number;
  channel_message_id: null | number;
  channel_telegram_id: number | string;
  channel_title: string;
  created_at: string;
  enabled: boolean;
  id: number;
  readonly publication_via_inline: boolean;
  published_at: null | string;
  public_id: string;
  public_summary: string;
  summary: string;
  tier: TelegramReadingTier;
  title: string;
  updated_at: string;
}

export interface TelegramReadingPublisher {
  expected_publisher_telegram_id: string;
  expected_publisher_updated_at: string;
  publisher_account: number;
}

export interface TelegramReadingArticlePayload {
  body: string;
  bot: number;
  channel: number;
  enabled: boolean;
  summary: string;
  tier: TelegramReadingTier;
  title: string;
}

export interface TelegramReadingSettings {
  bot: number;
  card_valid_hours: number;
  cumulative_access_limit_minutes: null | number;
  daily_reward_limit: number;
  paid_product: null | number;
  reward_minutes: number;
  rewards_enabled: boolean;
  updated_at: string;
}

export interface TelegramReadingSettingsPayload {
  bot: number;
  card_valid_hours?: number;
  cumulative_access_limit_minutes?: null | number;
  daily_reward_limit?: number;
  paid_product?: null | number;
  reward_minutes?: number;
  rewards_enabled?: boolean;
}

export interface TelegramReadingReward {
  bot: number;
  bot_name: string;
  card: number;
  channel: number;
  channel_title: string;
  clicker_present: boolean;
  created_at: string;
  id: number;
  minutes: number;
  reward_date: string;
  sharer: number;
  sharer_telegram_id: number | string;
  target_chat_instance: string;
}

export interface TelegramReadingPointEntry {
  balance_after: number;
  bot: number;
  checkin_date: null | string;
  created_at: string;
  delta: number;
  expires_at: null | string;
  id: number;
  kind: 'checkin' | 'redeem';
  telegram_user_id: number | string;
  user: number;
}

export interface TelegramReadingGrantPayload {
  duration_minutes: number;
  expected_telegram_bot_id: string;
  request_id: string;
  user: number;
}

export interface TelegramReadingGrantResult {
  channel: number;
  expires_at: string;
  replayed: boolean;
  request_id: string;
  user: number;
}

const articlePath = '/reading/articles/';
const rewardPath = '/reading/rewards/';
const articleFields = [
  'bot',
  'channel',
  'expected_updated_at',
  'tier',
  'title',
  'summary',
  'body',
  'enabled',
  'non_field_errors',
];

export function getTelegramReadingArticlesApi(
  params: PaginatedQuery & { bot: number; channel?: number; enabled?: boolean },
  signal?: AbortSignal,
) {
  return requestBotApi<DrfPaginatedResponse<TelegramReadingArticle>>(
    articlePath,
    { params, signal },
    ['bot', 'channel', 'enabled', 'search', 'non_field_errors'],
  );
}

export function createTelegramReadingArticleApi(
  payload: TelegramReadingArticlePayload,
) {
  return requestBotApi<TelegramReadingArticle>(
    articlePath,
    { data: payload, method: 'POST' },
    articleFields,
  );
}

export function updateTelegramReadingArticleApi(
  id: number,
  payload: Partial<Omit<TelegramReadingArticlePayload, 'channel'>> & {
    bot: number;
    expected_updated_at: string;
  },
) {
  return requestBotApi<TelegramReadingArticle>(
    `${articlePath}${id}/`,
    { data: payload, method: 'PATCH' },
    articleFields,
  );
}

export function deleteTelegramReadingArticleApi(id: number) {
  return requestBotApi<undefined>(`${articlePath}${id}/`, { method: 'DELETE' });
}

export function publishTelegramReadingArticleApi(
  id: number,
  expectedUpdatedAt: string,
  expectedTelegramBotId: string,
  expectedChannelTelegramId: string,
  publisher?: TelegramReadingPublisher,
) {
  return requestBotApi<TelegramReadingArticle>(
    `${articlePath}${id}/publish/`,
    {
      data: {
        ...(publisher && {
          publisher_account: publisher.publisher_account,
          expected_publisher_telegram_id:
            publisher.expected_publisher_telegram_id,
          expected_publisher_updated_at:
            publisher.expected_publisher_updated_at,
        }),
        expected_channel_telegram_id: expectedChannelTelegramId,
        expected_telegram_bot_id: expectedTelegramBotId,
        expected_updated_at: expectedUpdatedAt,
      },
      method: 'POST',
      ...(publisher && { timeout: 45_000 }),
    },
    [
      'expected_updated_at',
      'expected_telegram_bot_id',
      'expected_channel_telegram_id',
      'publisher_account',
      'expected_publisher_telegram_id',
      'expected_publisher_updated_at',
      'non_field_errors',
    ],
  );
}

export function grantTelegramReadingArticleApi(
  id: number,
  payload: TelegramReadingGrantPayload,
) {
  return requestBotApi<TelegramReadingGrantResult>(
    `${articlePath}${id}/grant/`,
    { data: payload, method: 'POST' },
    [
      'user',
      'duration_minutes',
      'request_id',
      'expected_telegram_bot_id',
      'non_field_errors',
    ],
  );
}

export function getTelegramReadingSettingsApi(
  bot: number,
  signal?: AbortSignal,
) {
  return requestBotApi<TelegramReadingSettings>('/reading/settings/', {
    params: { bot },
    signal,
  });
}

export function updateTelegramReadingSettingsApi(
  payload: TelegramReadingSettingsPayload,
) {
  return requestBotApi<TelegramReadingSettings>(
    '/reading/settings/',
    { data: payload, method: 'PATCH' },
    [
      'bot',
      'paid_product',
      'reward_minutes',
      'card_valid_hours',
      'daily_reward_limit',
      'cumulative_access_limit_minutes',
      'non_field_errors',
    ],
  );
}

export function getTelegramReadingRewardsApi(
  params: PaginatedQuery & { bot: number; channel?: number },
  signal?: AbortSignal,
) {
  return requestBotApi<DrfPaginatedResponse<TelegramReadingReward>>(
    rewardPath,
    { params, signal },
    ['bot', 'channel', 'reward_date', 'non_field_errors'],
  );
}

export function getTelegramReadingPointsApi(
  params: PaginatedQuery & { bot: number },
  signal?: AbortSignal,
) {
  return requestBotApi<DrfPaginatedResponse<TelegramReadingPointEntry>>(
    '/reading/points/',
    { params, signal },
    ['bot', 'page', 'page_size', 'non_field_errors'],
  );
}
