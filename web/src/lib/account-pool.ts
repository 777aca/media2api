import type { Account, AccountStatus } from "./api";
import { items, record } from "./native-media";

export type GrokAccount = {
  id: string;
  name: string;
  email: string;
  enabled: boolean;
  status: string;
  tier: string;
  cooldownUntil: number;
  createdAt: number;
  requestInflight: number;
  quotas: Record<string, { remaining: number | null; total: number | null }>;
};

function quotaValue(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

export function parseGrokAccounts(value: unknown): GrokAccount[] {
  return items(value).flatMap(a => {
    if (typeof a.id !== "string" || !a.id) return [];
    return [{
      id: a.id,
      name: typeof a.name === "string" ? a.name : "Grok 账号",
      email: typeof a.email === "string" ? a.email : "",
      enabled: a.enabled === true,
      status: typeof a.status === "string" ? a.status : "unknown",
      tier: typeof a.tier === "string" ? a.tier : "auto",
      cooldownUntil: typeof a.cooldown_until === "number" ? a.cooldown_until : 0,
      createdAt: typeof a.created_at === "number" ? a.created_at : 0,
      requestInflight: typeof a.request_inflight === "number" && Number.isSafeInteger(a.request_inflight) && a.request_inflight >= 0 ? a.request_inflight : 0,
      quotas: Object.fromEntries(Object.entries(record(a.quotas)).map(([key, value]) => {
        const { remaining, total } = record(value);
        return [key, { remaining: quotaValue(remaining), total: quotaValue(total) }];
      })),
    }];
  });
}

export function parseAccountCreatedAt(value: unknown): Date | null {
  let date: Date;
  if (typeof value === "number" && value > 0) {
    date = new Date(value * 1000);
  } else if (typeof value === "string" && value.trim()) {
    const normalized = value.trim().replace(" ", "T");
    if (/^\d{4}-\d{2}-\d{2}$/.test(normalized)) {
      date = new Date(normalized);
    } else if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(normalized)) {
      // 账号服务以 UTC 存储未标注时区的时间。
      const hasOffset = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(normalized);
      date = new Date(hasOffset ? normalized : `${normalized}Z`);
    } else {
      return null;
    }
  } else {
    return null;
  }
  return Number.isFinite(date.getTime()) ? date : null;
}

export function formatAccountAge(createdAt: Date | null, now: number): string {
  if (!createdAt) return "—";
  const days = Math.max(0, Math.floor((now - createdAt.getTime()) / 86_400_000));
  return `${days} 天`;
}

const FREE_IMAGE_QUOTA = 25;

export function imageQuotaDisplay(account: Pick<Account, "type" | "quota" | "limits_progress">) {
  const limits: unknown = account.limits_progress;
  const imageLimit = Array.isArray(limits) ? limits.find(limit => record(limit).feature_name === "image_gen") : undefined;
  const { remaining, total } = record(imageLimit);
  const capacity = quotaValue(total);
  const syncedRemaining = quotaValue(remaining);
  const count = Math.max(0, account.quota);
  const tier = account.type?.trim().toLowerCase() || "free";
  if (tier === "free" && (count > 0 || syncedRemaining !== null || capacity)) {
    return { remaining: count, total: FREE_IMAGE_QUOTA };
  }
  if (capacity && capacity >= count) {
    return { remaining: count, total: capacity };
  }
  if (syncedRemaining && syncedRemaining >= count) {
    return { remaining: count, total: syncedRemaining, baselineLabel: "上次同步剩余额度" };
  }
  return { remaining: count > 0 || syncedRemaining !== null ? count : null };
}

export type PoolChannel = "chatgpt" | "codex" | "grok";
export const channelLabels: Record<PoolChannel, string> = { chatgpt: "ChatGPT Web", codex: "Codex", grok: "Grok Web" };

export function grokStatus(a: GrokAccount, now: number): AccountStatus {
  if (!a.enabled) return "禁用";
  if (a.status !== "active") return "异常";
  if (a.cooldownUntil * 1000 > now) return "限流";
  return "正常";
}

export function mergeImageAccountActivity(current: Account[], snapshot: unknown): Account[] {
  if (!Array.isArray(snapshot)) return current;

  const updates = new Map<string, Pick<Account, "quota" | "status" | "restore_at" | "image_inflight" | "limits_progress">>();
  for (const value of snapshot) {
    const { access_token, quota, status, restore_at, image_inflight, limits_progress } = record(value);
    if (typeof access_token !== "string" || !access_token) continue;
    if (typeof quota !== "number" || !Number.isSafeInteger(quota) || quota < 0) continue;
    if (typeof image_inflight !== "number" || !Number.isSafeInteger(image_inflight) || image_inflight < 0) continue;
    if (status !== "正常" && status !== "限流" && status !== "异常" && status !== "禁用") continue;
    if (restore_at != null && typeof restore_at !== "string") continue;
    updates.set(access_token, {
      quota, status, restore_at: restore_at ?? null, image_inflight,
      ...(Array.isArray(limits_progress) ? { limits_progress } : {}),
    });
  }

  let changed = false;
  const next = current.map(account => {
    const update = updates.get(account.access_token);
    if (!update) return account;
    const merged = { ...account, ...update };
    const previousQuota = imageQuotaDisplay(account);
    const nextQuota = imageQuotaDisplay(merged);
    if (account.quota === update.quota && account.status === update.status
      && (account.restore_at ?? null) === update.restore_at && account.image_inflight === update.image_inflight
      && previousQuota.remaining === nextQuota.remaining && previousQuota.total === nextQuota.total
      && previousQuota.baselineLabel === nextQuota.baselineLabel) return account;
    changed = true;
    return merged;
  });
  return changed ? next : current;
}

type PoolFields = { key: string; channel: PoolChannel; name: string; tier: string; status: AccountStatus };
export type PoolRow = PoolFields & (
  | { kind: "openai"; account: Account }
  | { kind: "grok"; account: GrokAccount }
);

export type PoolSort = {
  column: "age" | "quota";
  direction: "ascending" | "descending";
};

export function poolRows(accounts: Account[], grok: GrokAccount[], now: number): PoolRow[] {
  return [
    ...accounts.map((a): PoolRow => ({
      key: `openai:${a.access_token}`, kind: "openai", account: a,
      channel: a.source_type?.trim().toLowerCase() === "codex" ? "codex" : "chatgpt",
      name: a.email || "", tier: a.type || "Free", status: a.status,
    })),
    ...grok.map((a): PoolRow => ({
      key: `grok:${a.id}`, kind: "grok", account: a, channel: "grok",
      name: `${a.name} ${a.email}`, tier: a.tier, status: grokStatus(a, now),
    })),
  ];
}

export function filterPoolRows(rows: PoolRow[], query: string, channel: string, tier: string, status: string): PoolRow[] {
  const search = query.trim().toLowerCase();
  return rows.filter(row =>
    (channel === "all" || row.channel === channel) &&
    (tier === "all" || row.tier === tier) &&
    (status === "all" || row.status === status) &&
    `${row.name} ${channelLabels[row.channel]} ${row.tier} ${row.kind === "grok" ? row.account.id : row.account.pool_account_id || ""}`.toLowerCase().includes(search),
  );
}

export function sortPoolRows(rows: PoolRow[], sort: PoolSort | null): PoolRow[] {
  if (!sort) return rows;

  const entries = rows.map(row => {
    if (sort.column === "quota") {
      const remaining = row.kind === "grok"
        ? row.account.quotas.image_pro?.remaining ?? null
        : imageQuotaDisplay(row.account).remaining;
      return { row, value: remaining };
    }

    const createdAt = parseAccountCreatedAt(row.kind === "grok" ? row.account.createdAt : row.account.created_at);
    // 越早创建的账号，存活时间越长。
    return { row, value: createdAt ? -createdAt.getTime() : null };
  });

  return entries.sort((left, right) => {
    if (left.value === right.value) return 0;
    if (left.value === null) return 1;
    if (right.value === null) return -1;
    return sort.direction === "ascending" ? left.value - right.value : right.value - left.value;
  }).map(entry => entry.row);
}

export function partitionPoolRows(rows: PoolRow[]) {
  return {
    tokens: rows.flatMap(row => row.kind === "openai" ? [row.account.access_token] : []),
    grokIds: rows.flatMap(row => row.kind === "grok" ? [row.account.id] : []),
  };
}
