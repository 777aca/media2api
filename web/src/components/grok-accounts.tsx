"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Info, RefreshCw, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { httpRequest } from "@/lib/request";
import { formatAccountAge, parseAccountCreatedAt, parseGrokAccounts, type GrokAccount } from "@/lib/account-pool";
import type { AccountStatus } from "@/lib/api";
import { AccountActivityBadge, activityRowClass, activityActionClass, mergeActivity } from "./account-activity";
import { AccountDetails, AccountQuotaMeter } from "./account-pool-display";
import { cn } from "@/lib/utils";

export async function fetchGrokActivity() {
  return parseGrokAccounts(await httpRequest<unknown>("/api/grok/accounts"));
}

export const grokAccountPath = (id: string) => `/api/grok/accounts/${encodeURIComponent(id)}`;
type Mutation = { path: string; method?: string; body?: unknown };

export function useGrokAccounts() {
  const [accounts, setAccounts] = useState<GrokAccount[]>([]);
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const load = useCallback(async () => {
    setAccounts(parseGrokAccounts(await httpRequest<unknown>("/api/grok/accounts")));
  }, []);
  const reload = useCallback(async () => {
    setLoading(true); setError("");
    try { await load(); }
    catch (e) { setError(e instanceof Error ? e.message : "加载 Grok 账号失败"); }
    finally { setLoading(false); }
  }, [load]);
  useEffect(() => { void reload(); }, [reload]);
  const applyActivity = useCallback((snapshot: GrokAccount[]) => {
    if (busyRef.current) return;
    setAccounts(current => current === accounts ? mergeActivity(current, snapshot, item => item.id, "requestInflight") : current);
  }, [accounts]);

  async function mutate(changes: Mutation[]) {
    if (busyRef.current || !changes.length) return false;
    busyRef.current = true; setBusy(true); setError("");
    const failures: string[] = [];
    let succeeded = 0;
    try {
      for (const change of changes) {
        try { await httpRequest<unknown>(change.path, { method: change.method || "POST", body: change.body }); succeeded++; }
        catch (e) { failures.push(e instanceof Error ? e.message : "操作失败"); }
      }
      await load();
      if (failures.length) {
        setError(`Grok：成功 ${succeeded} 项，失败 ${failures.length} 项。${failures[0]}`);
        return false;
      }
      toast.success(`Grok：已完成 ${succeeded} 项操作`);
      return true;
    } catch (e) {
      setError(e instanceof Error ? e.message : "刷新 Grok 列表失败，请重新加载");
      return false;
    } finally {
      // 上游认证失败也可能将账号改为 reauth_required，目录必须随之更新。
      setRevision(value => value + 1);
      busyRef.current = false; setBusy(false);
    }
  }
  return { accounts, loading, busy, error, revision, reload, mutate, applyActivity };
}

export function GrokAccountRow({ account: a, status, now, selected, onSelect, busy, onChange, onDelete }: {
  account: GrokAccount; status: AccountStatus; now: number; selected: boolean; onSelect: (checked: boolean) => void;
  busy: boolean; onChange: (change: Mutation) => void; onDelete: () => void;
}) {
  const active = a.requestInflight > 0;
  const createdAt = parseAccountCreatedAt(a.createdAt);
  const quotas = Object.entries(a.quotas);
  const emailLabel = a.email || a.name;
  return <tr className={cn("group border-b border-border/70 text-sm text-muted-foreground", active ? activityRowClass : "hover:bg-secondary/30")}>
    <td className="px-4 py-3"><Checkbox aria-label={`选择 ${a.name}`} checked={selected} onCheckedChange={value => onSelect(value === true)} /></td>
    <td className="max-w-56 px-4 py-3">
      <p className="truncate font-medium text-foreground" title={emailLabel}>{emailLabel}</p>
      <AccountActivityBadge count={a.requestInflight} kind="request" />
    </td>
    <td className="px-4 py-3"><Select value={a.tier} disabled={busy} onValueChange={tier => onChange({ path: grokAccountPath(a.id), method: "PATCH", body: { tier } })}><SelectTrigger aria-label={`${a.name}账号等级`} className="h-7 w-28 border-0 bg-secondary/50 px-2 text-xs"><SelectValue /></SelectTrigger><SelectContent>{[["auto", "自动 / Basic"], ["basic", "Basic"], ["super", "Super"], ["heavy", "Heavy"]].map(([v,l]) => <SelectItem key={v} value={v}>{l}</SelectItem>)}</SelectContent></Select></td>
    <td className="px-4 py-3"><Badge variant="outline" className="whitespace-nowrap rounded-md">Grok Web</Badge></td>
    <td className="px-3 py-3"><Badge variant={status === "正常" ? "success" : status === "禁用" ? "secondary" : status === "限流" ? "warning" : "danger"} className="whitespace-nowrap rounded-md">{a.enabled && a.status === "reauth_required" ? "需要登录" : status}</Badge></td>
    <td className="px-3 py-3 text-center">—</td><td className="px-3 py-3 text-center">—</td>
    <td className="whitespace-nowrap px-4 py-3 text-xs tabular-nums">{formatAccountAge(createdAt, now)}</td>
    <td className="px-4 py-3">
      {quotas.length ? (
        <div className="grid grid-cols-[auto_1fr] items-center gap-x-2 gap-y-1">
          {quotas.map(([name, quota]) => (
            <div className="contents" key={name}>
              <span className="whitespace-nowrap text-xs">{name}</span>
              <AccountQuotaMeter label={`${name} 额度`} remaining={quota.remaining} total={quota.total} showRemaining={name !== "weekly" || !quota.total} />
            </div>
          ))}
        </div>
      ) : <span className="whitespace-nowrap text-xs">尚未同步</span>}
    </td>
    <td className="px-4 py-3 text-xs">{status === "限流" ? new Date(a.cooldownUntil * 1000).toLocaleString("zh-CN") : "—"}</td>
    <td className="px-3 py-3 tabular-nums" title="当前在途请求数（含对话、图片和视频）">{a.requestInflight}</td><td className="px-3 py-3">—</td><td className="px-3 py-3">—</td>
    <td className={cn("sticky right-0 z-10 px-4 py-3 before:pointer-events-none before:absolute before:inset-y-0 before:left-0 before:w-px before:bg-border", active ? activityActionClass : "bg-card group-hover:bg-secondary")}><div className="flex items-center gap-1">
      <Dialog>
        <DialogTrigger asChild>
          <Button variant="ghost" size="icon" className="size-8" aria-label={`查看 ${a.name} 的账户详情`} title="账户详情">
            <Info className="size-3.5" />
          </Button>
        </DialogTrigger>
        <DialogContent aria-describedby={undefined}>
          <DialogHeader><DialogTitle>{a.name}</DialogTitle></DialogHeader>
          <AccountDetails email={a.email} createdAt={createdAt} />
        </DialogContent>
      </Dialog>
      <Button variant="ghost" size="icon" className="size-8" aria-label={`同步 ${a.name}`} disabled={busy} onClick={() => onChange({ path: `${grokAccountPath(a.id)}/sync` })}><RefreshCw className="size-3.5" /></Button>
      <Button variant="ghost" size="sm" className="h-8 px-2 text-xs" disabled={busy} onClick={() => onChange({ path: grokAccountPath(a.id), method: "PATCH", body: { enabled: !a.enabled } })}>{a.enabled ? "禁用" : "启用"}</Button>
      <Button variant="ghost" size="icon" className="size-8 hover:text-destructive" aria-label={`删除 ${a.name}`} disabled={busy} onClick={onDelete}><Trash2 className="size-3.5" /></Button>
    </div></td>
  </tr>;
}
