import { test } from "node:test";
import assert from "node:assert/strict";
import { filterPoolRows, formatAccountAge, grokStatus, imageQuotaDisplay, mergeImageAccountActivity, parseAccountCreatedAt, parseGrokAccounts, partitionPoolRows, poolRows, sortPoolRows } from "./account-pool";
import type { Account } from "./api";

const openai: Account[] = [
  { access_token: "same-id", type: "Plus", email: "alice@example.test", status: "正常", quota: 4, success: 0, fail: 0 },
  { access_token: "codex-test", type: "Free", source_type: " CODEX ", email: "bob@example.test", status: "异常", quota: 0, success: 0, fail: 0 },
];

test("image activity polling applies quota, status and in-flight count from the same account snapshot", () => {
  const current = [{ ...openai[0], quota: 0, status: "限流" as const, image_inflight: 0 }, openai[1]];
  const fresh = { ...openai[0], image_inflight: 1, email: "stale@example.test", restore_at: null };
  const updated = mergeImageAccountActivity(current, [fresh, { ...fresh, access_token: "deleted-token" }]);
  assert.deepEqual(updated, [{ ...openai[0], image_inflight: 1, restore_at: null }, openai[1]]);
  assert.equal(updated[1], current[1]);

  const completed = { ...fresh, image_inflight: 0, quota: 0, status: "限流", restore_at: "2026-11-26T15:00:00Z" };
  const settled = mergeImageAccountActivity(updated, [completed]);
  assert.deepEqual(settled[0], { ...current[0], restore_at: completed.restore_at });
  assert.equal(mergeImageAccountActivity(settled, [completed]), settled);
  assert.equal(mergeImageAccountActivity(settled, [{ ...completed, image_inflight: -1 }]), settled);
});

test("Grok request counts accept only nonnegative integers and default old responses to zero", () => {
  for (const [value, expected] of [[3, 3], [0, 0], [undefined, 0], [-1, 0], [1.5, 0], ["2", 0], [Infinity, 0]] as const) {
    const [account] = parseGrokAccounts({ items: [{ id: "synthetic", request_inflight: value }] });
    assert.equal(account.requestInflight, expected);
  }
});

test("account age uses UTC or the supplied offset and counts only completed days", () => {
  const createdAt = parseAccountCreatedAt("2026-11-26 02:17:00");
  assert.equal(createdAt?.toISOString(), "2026-11-26T02:17:00.000Z");
  assert.deepEqual(parseAccountCreatedAt("2026-11-26T10:17:00+08:00"), createdAt);
  assert.deepEqual(parseAccountCreatedAt("2026-11-26T02:17:00Z"), createdAt);
  assert.deepEqual(parseAccountCreatedAt(Date.parse("2026-11-26T02:17:00Z") / 1000), createdAt);
  assert.equal(formatAccountAge(createdAt, Date.parse("2026-11-27T02:16:59Z")), "0 天");
  assert.equal(formatAccountAge(createdAt, Date.parse("2026-11-27T02:17:00Z")), "1 天");
  assert.equal(formatAccountAge(createdAt, Date.parse("2026-11-25T02:17:00Z")), "0 天");
  for (const value of [undefined, "", "invalid", 0, Infinity]) {
    assert.equal(formatAccountAge(parseAccountCreatedAt(value), Date.now()), "—");
  }
});

test("Free image quota always uses 25 as the capacity when remaining quota is known", () => {
  const imageLimit = { feature_name: "image_gen" };
  assert.deepEqual(imageQuotaDisplay({ type: " free ", quota: 21, limits_progress: [{ ...imageLimit, remaining: 21 }] }),
    { remaining: 21, total: 25 });
  assert.deepEqual(imageQuotaDisplay({ type: "Free", quota: 24, limits_progress: [{ ...imageLimit, remaining: 24, total: 24 }] }),
    { remaining: 24, total: 25 });
  assert.deepEqual(imageQuotaDisplay({ type: "free", quota: 0, limits_progress: [{ ...imageLimit, remaining: 0 }] }),
    { remaining: 0, total: 25 });
  assert.deepEqual(imageQuotaDisplay({ type: "free", quota: 0 }), { remaining: null });
  assert.deepEqual(imageQuotaDisplay({ type: "free", quota: 27 }), { remaining: 27, total: 25 });
});

test("paid image quota uses a real total or a labelled sync baseline when available", () => {
  const imageLimit = { feature_name: "image_gen", remaining: 16 };
  const type = "Plus";
  assert.deepEqual(imageQuotaDisplay({ type, quota: 13, limits_progress: [{ ...imageLimit, total: 20 }] }),
    { remaining: 13, total: 20 });
  assert.deepEqual(imageQuotaDisplay({ type, quota: 13, limits_progress: [imageLimit] }),
    { remaining: 13, total: 16, baselineLabel: "上次同步剩余额度" });
  assert.deepEqual(imageQuotaDisplay({ type, quota: 0, limits_progress: [imageLimit] }),
    { remaining: 0, total: 16, baselineLabel: "上次同步剩余额度" });
  for (const limits_progress of [undefined, [null], [{ ...imageLimit, remaining: "16" }]]) {
    assert.deepEqual(imageQuotaDisplay({ type, quota: 0, limits_progress }), { remaining: null });
  }
  assert.deepEqual(imageQuotaDisplay({ type, quota: 0, limits_progress: [{ ...imageLimit, remaining: 0 }] }), { remaining: 0 });
  assert.deepEqual(imageQuotaDisplay({ type, quota: 17, limits_progress: [imageLimit] }), { remaining: 17 });
});

test("image polling updates the quota baseline even when remaining quota stays the same", () => {
  const active = { ...openai[0], quota: 13, image_inflight: 0 };
  const limits = (remaining: number) => [{ feature_name: "image_gen", remaining }];
  const current = [{ ...active, limits_progress: limits(16) }];
  const updated = mergeImageAccountActivity(current, [{ ...active, limits_progress: limits(20) }]);
  assert.deepEqual(imageQuotaDisplay(updated[0]), { remaining: 13, total: 20, baselineLabel: "上次同步剩余额度" });
  assert.equal(mergeImageAccountActivity(updated, [{ ...active, limits_progress: limits(20) }]), updated);
});
const grok = parseGrokAccounts({ items: [
  { id: "same-id", name: "Video studio", email: "grok@example.test", tier: "heavy", enabled: true, status: "active", quotas: { video: { remaining: 0 } } },
  { id: "disabled", name: "Paused", enabled: false, status: "reauth_required" },
] });

test("one pool preserves channel identity even when identifiers overlap", () => {
  const rows = poolRows(openai, grok, 0);
  assert.equal(rows.length, 4);
  assert.equal(new Set(rows.map(row => row.key)).size, 4);
  assert.deepEqual(rows.map(row => row.channel), ["chatgpt", "codex", "grok", "grok"]);
  assert.deepEqual(partitionPoolRows([rows[0], rows[2]]), { tokens: ["same-id"], grokIds: ["same-id"] });
  assert.deepEqual(partitionPoolRows([]), { tokens: [], grokIds: [] });
});

test("search, channel, tier and status filters compose across both pools", () => {
  const rows = poolRows(openai, grok, 0);
  assert.equal(filterPoolRows(rows, " GROK@ ", "grok", "heavy", "正常").length, 1);
  assert.equal(filterPoolRows(rows, "studio", "all", "all", "all").length, 1);
  assert.equal(filterPoolRows(rows, "codex", "codex", "Free", "异常").length, 1);
  assert.equal(filterPoolRows(rows, "", "grok", "heavy", "禁用").length, 0);
  assert.equal(filterPoolRows(rows, "absent", "all", "all", "all").length, 0);
  assert.deepEqual(partitionPoolRows(rows.slice(1, 3)), { tokens: ["codex-test"], grokIds: ["same-id"] });
});

test("age sorting compares creation times across channels and leaves unknown dates last", () => {
  const rows = poolRows([
    { ...openai[0], created_at: "2026-11-26 02:17:00" },
    { ...openai[1], created_at: "2026-11-26T11:17:00+08:00" },
  ], [
    { ...grok[0], createdAt: Date.parse("2026-11-26T02:17:00Z") / 1000 },
    grok[1],
  ], 0);
  const [old, recent, sameAge, unknown] = rows;

  assert.equal(sortPoolRows(rows, null), rows);
  assert.deepEqual(sortPoolRows(rows, { column: "age", direction: "descending" }), [old, sameAge, recent, unknown]);
  assert.deepEqual(sortPoolRows(rows, { column: "age", direction: "ascending" }), [recent, old, sameAge, unknown]);
  assert.deepEqual(rows, [old, recent, sameAge, unknown]);
});

test("quota sorting compares remaining image counts and distinguishes zero from unknown", () => {
  const rows = poolRows([
    { ...openai[0], limits_progress: [{ feature_name: "image_gen", remaining: 4, total: 4 }] },
    openai[1],
    { ...openai[1], access_token: "known-empty", limits_progress: [{ feature_name: "image_gen", remaining: 0 }] },
  ], [
    { ...grok[0], quotas: { image_pro: { remaining: 8, total: 80 } } },
    { ...grok[1], quotas: { weekly: { remaining: 9000, total: 10000 } } },
  ], 0);
  const [four, unknown, empty, eight, weeklyOnly] = rows;

  assert.deepEqual(sortPoolRows(rows, { column: "quota", direction: "descending" }), [eight, four, empty, unknown, weeklyOnly]);
  assert.deepEqual(sortPoolRows(rows, { column: "quota", direction: "ascending" }), [empty, four, eight, unknown, weeklyOnly]);
});

test("log account links can search stable IDs without searching access tokens", () => {
  const rows = poolRows([{ ...openai[0], pool_account_id: "pool-stable-id" }], grok, 0);
  assert.equal(filterPoolRows(rows, "pool-stable-id", "all", "all", "all").length, 1);
  assert.equal(filterPoolRows(rows, "same-id", "all", "all", "all").length, 1);
});

test("Grok statuses respect disabled, reauthentication and cooldown boundaries", () => {
  const base = grok[0];
  assert.equal(grokStatus({ ...base, cooldownUntil: 20 }, 19999), "限流");
  assert.equal(grokStatus({ ...base, cooldownUntil: 20 }, 20000), "正常");
  assert.equal(grokStatus({ ...base, status: "reauth_required", cooldownUntil: 20 }, 0), "异常");
  assert.equal(grokStatus({ ...base, status: "unknown" }, 0), "异常");
  assert.equal(grokStatus({ ...base, enabled: false, status: "reauth_required" }, 0), "禁用");
});

test("invalid external rows are skipped and missing quotas stay unknown", () => {
  assert.deepEqual(parseGrokAccounts(null), []);
  assert.deepEqual(parseGrokAccounts({ items: [null, {}, { id: 4 }] }), []);
  const parsed = parseGrokAccounts({ items: [{ id: "valid", enabled: "false", quotas: {
    chat: { remaining: "oops", total: -1 },
    image: { remaining: 0 },
    fast: { remaining: 5, total: 30 },
  } }] })[0];
  assert.equal(parsed.enabled, false);
  assert.equal(parsed.name, "Grok 账号");
  assert.deepEqual(parsed.quotas.chat, { remaining: null, total: null });
  assert.deepEqual(parsed.quotas.image, { remaining: 0, total: null });
  assert.deepEqual(parsed.quotas.fast, { remaining: 5, total: 30 });
});
