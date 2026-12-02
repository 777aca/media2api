"use client";

import { clearImageCooldown } from "@/lib/generation-runtime";
import { GrokAccountRow, grokAccountPath, useGrokAccounts, fetchGrokActivity } from "@/components/grok-accounts";
import { AccountActivityBadge, activityRowClass, activityActionClass, useActivityPolling } from "@/components/account-activity";
import { channelLabels, filterPoolRows, formatAccountAge, imageQuotaDisplay, mergeImageAccountActivity, parseAccountCreatedAt, partitionPoolRows, poolRows, sortPoolRows, type PoolRow, type PoolSort } from "@/lib/account-pool";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ComponentProps } from "react";
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  Ban,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  CircleAlert,
  CircleOff,
  Copy,
  Download,
  ImageIcon,
  Link2,
  LoaderCircle,
  LogIn,
  Pencil,
  RefreshCw,
  Search,
  Trash2,
  UserRound,
} from "lucide-react";
import { toast } from "sonner";

import { AccountDetails, AccountQuotaMeter } from "@/components/account-pool-display";
import { DeleteConfirmDialog } from "@/components/delete-confirm-dialog";
import { ModelCatalog } from "@/components/model-catalog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  deleteAccounts,
  fetchAccounts,
  fetchRefreshProgress,
  fetchReLoginProgress,
  reLoginAccounts,
  refreshAccounts,
  testProxy,
  updateAccount,
  type Account,
  type AccountRefreshResponse,
  type AccountStatus,
  type RefreshProgressResponse,
} from "@/lib/api";
import { useModelCatalog } from "@/hooks/use-model-catalog";
import {
  DEFAULT_ACCOUNT_PRIORITY,
  DEFAULT_ACCOUNT_WEIGHT,
  MAX_ACCOUNT_PRIORITY,
  MAX_ACCOUNT_WEIGHT,
  parseAccountScheduling,
} from "@/lib/account-scheduling";
import { useAuthGuard } from "@/lib/use-auth-guard";
import { cn } from "@/lib/utils";

import { AccountImportDialog } from "./components/account-import-dialog";

const accountStatusOptions: { label: string; value: AccountStatus | "all" }[] = [
  { label: "全部状态", value: "all" },
  { label: "正常", value: "正常" },
  { label: "限流", value: "限流" },
  { label: "异常", value: "异常" },
  { label: "禁用", value: "禁用" },
];

const sortableColumns = [
  { key: "age", label: "存活天数", width: "w-24", title: "按存活时间排序，每满 24 小时计 1 天" },
  { key: "quota", label: "额度", width: "w-56", title: "按剩余生图次数排序，Grok 使用 image_pro 额度" },
] as const;

const statusMeta: Record<
  AccountStatus,
  {
    icon: typeof CheckCircle2;
    badge: ComponentProps<typeof Badge>["variant"];
  }
> = {
  正常: { icon: CheckCircle2, badge: "success" },
  限流: { icon: CircleAlert, badge: "warning" },
  异常: { icon: CircleOff, badge: "danger" },
  禁用: { icon: Ban, badge: "secondary" },
};

const metricCards = [
  { key: "total", label: "账户总数", color: "text-stone-900", icon: UserRound },
  { key: "active", label: "正常账户", color: "text-emerald-600", icon: CheckCircle2 },
  { key: "limited", label: "限流账户", color: "text-orange-500", icon: CircleAlert },
  { key: "abnormal", label: "异常账户", color: "text-rose-500", icon: CircleOff },
  { key: "disabled", label: "禁用账户", color: "text-stone-500", icon: Ban },
  { key: "quota", label: "ChatGPT / Codex 额度", color: "text-blue-500", icon: RefreshCw },
  { key: "imageGenerationTotal", label: "生图总量", color: "text-violet-600 dark:text-violet-400", icon: ImageIcon },
] as const;

function formatCompact(value: number) {
  if (value >= 1000) {
    return `${(value / 1000).toFixed(1)}k`;
  }
  return String(value);
}

function formatRestoreAt(value?: string | null) {
  if (!value) {
    return { absolute: "—", relative: "" };
  }

  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return { absolute: value, relative: "" };
  }

  const diffMs = Math.max(0, date.getTime() - Date.now());
  const totalHours = Math.ceil(diffMs / (1000 * 60 * 60));
  const days = Math.floor(totalHours / 24);
  const hours = totalHours % 24;
  const relative = diffMs > 0 ? `剩余 ${days}d ${hours}h` : "已到恢复时间";

  const pad = (num: number) => String(num).padStart(2, "0");
  const absolute = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;

  return { absolute, relative };
}

function formatQuotaSummary(accounts: Account[]) {
  const availableAccounts = accounts.filter((account) => account.status === "正常");
  return formatCompact(availableAccounts.reduce((sum, account) => sum + Math.max(0, account.quota), 0));
}

function downloadTokens(accounts: Account[]) {
  const content = `${accounts.map((account) => account.access_token).join("\n")}\n`;
  const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `accounts-${Date.now()}.txt`;
  link.click();
  URL.revokeObjectURL(url);
}

function displayAccountType(account: Account) {
  return account.type || "Free";
}

function AccountsPageContent() {
  const didLoadRef = useRef(false);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [imageGenerationTotal, setImageGenerationTotal] = useState<number | null>(null);
  const grok = useGrokAccounts();
  const [importOpen, setImportOpen] = useState(false);
  const [selectedGrokIds, setSelectedGrokIds] = useState<string[]>([]);
  const [channelFilter, setChannelFilter] = useState("all");
  const [batchBusy, setBatchBusy] = useState(false);
  const [cooldownNow, setCooldownNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setCooldownNow(Date.now()), 15000);
    return () => window.clearInterval(timer);
  }, []);
  const modelCatalog = useModelCatalog();
  const textModelCatalog = useModelCatalog("text");
  const syncingModelsRef = useRef(false);
  const modelsLoading = modelCatalog.loading || textModelCatalog.loading;
  const syncAllModels = async () => {
    if (syncingModelsRef.current || modelsLoading) return;
    syncingModelsRef.current = true;
    try {
      await Promise.allSettled([modelCatalog.sync(), textModelCatalog.sync()]);
    } finally {
      syncingModelsRef.current = false;
    }
  };
  const grokRevisionRef = useRef(grok.revision);
  useEffect(() => {
    if (grokRevisionRef.current !== grok.revision) {
      grokRevisionRef.current = grok.revision;
      void modelCatalog.reload();
      void textModelCatalog.reload();
    }
  }, [grok.revision, modelCatalog, textModelCatalog]);
  const didLoadAccountsRef = useRef(false);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [query, setQuery] = useState("");
  useEffect(() => {
    setQuery(new URLSearchParams(window.location.search).get("q") || "");
  }, []);
  const [typeFilter, setTypeFilter] = useState("all");
  const [statusFilter, setStatusFilter] = useState<AccountStatus | "all">("all");
  const [sort, setSort] = useState<PoolSort | null>(null);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState("10");
  const [editingAccount, setEditingAccount] = useState<Account | null>(null);
  const [editStatus, setEditStatus] = useState<AccountStatus>("正常");
  const [editProxy, setEditProxy] = useState("");
  const [editPriority, setEditPriority] = useState(String(DEFAULT_ACCOUNT_PRIORITY));
  const [editWeight, setEditWeight] = useState(String(DEFAULT_ACCOUNT_WEIGHT));
  const [isTestingProxy, setIsTestingProxy] = useState(false);
  const [isLoading, setIsLoading] = useState(true);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [refreshingTokens, setRefreshingTokens] = useState<Set<string>>(new Set());
  const [isDeleting, setIsDeleting] = useState(false);
  const [deleteRequest, setDeleteRequest] = useState<{ tokens: string[]; grokIds: string[]; title: string; description: string } | null>(null);
  const [isUpdating, setIsUpdating] = useState(false);
  const [isRelogining, setIsRelogining] = useState(false);
  const [isClearingCooldown, setIsClearingCooldown] = useState(false);
  const [progress, setProgress] = useState<{
    visible: boolean;
    current: number;
    total: number;
    message: string;
    email: string;
  }>({
    visible: false,
    current: 0,
    total: 0,
    message: "",
    email: "",
  });
  const progressRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const [refreshSummary, setRefreshSummary] = useState<Record<string, number | string> | null>(null);

  const applyAccountChanges = (items: Account[]) => {
    setAccounts(items);
    void modelCatalog.reload();
    void textModelCatalog.reload();
  };

  const loadAccounts = async (silent = false) => {
    if (!silent) {
      setIsLoading(true);
    }
    try {
      const data = await fetchAccounts();
      setAccounts(data.items);
      setImageGenerationTotal(data.imageGenerationTotal);
      if (didLoadAccountsRef.current) {
        void modelCatalog.reload();
        void textModelCatalog.reload();
      }
      didLoadAccountsRef.current = true;
      setSelectedIds((prev) => prev.filter((id) => data.items.some((item) => item.access_token === id)));
    } catch (error) {
      const message = error instanceof Error ? error.message : "加载账户失败";
      toast.error(message);
    } finally {
      if (!silent) {
        setIsLoading(false);
      }
    }
  };

  useEffect(() => {
    if (didLoadRef.current) {
      return;
    }
    didLoadRef.current = true;
    void loadAccounts();

    // 清理进度条定时器
    return () => {
      if (progressRef.current) clearInterval(progressRef.current);
    };
  }, []);

  // Reuse each channel's operations while sharing one view, selection and pagination.
  const rows = useMemo(() => poolRows(accounts, grok.accounts, cooldownNow), [accounts, grok.accounts, cooldownNow]);
  const filteredAccounts = useMemo(
    () => filterPoolRows(rows, query, channelFilter, typeFilter, statusFilter),
    [rows, query, channelFilter, typeFilter, statusFilter],
  );
  const sortedAccounts = useMemo(() => sortPoolRows(filteredAccounts, sort), [filteredAccounts, sort]);
  const pageCount = Math.max(1, Math.ceil(filteredAccounts.length / Number(pageSize)));
  const safePage = Math.min(page, pageCount);
  const startIndex = (safePage - 1) * Number(pageSize);
  const currentRows = sortedAccounts.slice(startIndex, startIndex + Number(pageSize));
  const isSelected = (row: PoolRow) => row.kind === "grok"
    ? selectedGrokIds.includes(row.account.id) : selectedIds.includes(row.account.access_token);
  const selectedRows = rows.filter(isSelected);
  const selectedGrok = partitionPoolRows(selectedRows).grokIds;
  const allCurrentSelected = currentRows.length > 0 && currentRows.every(isSelected);
  const someCurrentSelected = currentRows.some(isSelected);
  const poolLoading = isLoading || grok.loading;
  const poolBusy = batchBusy || isRefreshing || isDeleting || grok.busy;

  const activityPaused = poolLoading || poolBusy || isUpdating || isRelogining || isClearingCooldown
    || refreshingTokens.size > 0 || importOpen || Boolean(editingAccount);
  const applyImageActivity = useCallback((snapshot: Awaited<ReturnType<typeof fetchAccounts>>) => {
    setAccounts(current => current === accounts
      ? mergeImageAccountActivity(current, snapshot.items) : current);
    setImageGenerationTotal(snapshot.imageGenerationTotal);
  }, [accounts]);
  useActivityPolling({ fetch: fetchAccounts, apply: applyImageActivity, paused: activityPaused });
  useActivityPolling({ fetch: fetchGrokActivity, apply: grok.applyActivity, paused: activityPaused });

  const handleClearImageCooldown = async (accountId: string) => {
    setIsClearingCooldown(true);
    try {
      await clearImageCooldown(accountId);
      await loadAccounts(true);
      toast.success("已解除生图冷却与权限暂停");
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "解除失败");
    } finally {
      setIsClearingCooldown(false);
    }
  };

  const summary = useMemo(() => {
    const total = accounts.length;
    const active = accounts.filter((item) => item.status === "正常").length;
    const limited = accounts.filter((item) => item.status === "限流").length;
    const abnormal = accounts.filter((item) => item.status === "异常").length;
    const disabled = accounts.filter((item) => item.status === "禁用").length;
    const quota = formatQuotaSummary(accounts);

    return { total, active, limited, abnormal, disabled, quota };
  }, [accounts]);

  const accountTypeOptions = useMemo(
    () => [
      { label: "全部等级", value: "all" },
      ...Array.from(new Set(rows.map(row => row.tier))).map((type) => ({ label: type === "auto" ? "自动 / Basic" : type, value: type })),
    ],
    [rows],
  );

  const selectedTokens = useMemo(() => {
    const selectedSet = new Set(selectedIds);
    return accounts.filter((item) => selectedSet.has(item.access_token)).map((item) => item.access_token);
  }, [accounts, selectedIds]);

  const paginationItems = useMemo(() => {
    const items: (number | "...")[] = [];
    const start = Math.max(1, safePage - 1);
    const end = Math.min(pageCount, safePage + 1);

    if (start > 1) items.push(1);
    if (start > 2) items.push("...");
    for (let current = start; current <= end; current += 1) items.push(current);
    if (end < pageCount - 1) items.push("...");
    if (end < pageCount) items.push(pageCount);

    return items;
  }, [pageCount, safePage]);

  const openDeleteConfirm = (tokens: string[], title: string, accountLabel?: string, grokIds: string[] = []) => {
    const count = tokens.length + grokIds.length;
    if (count === 0 || poolBusy) return;
    setDeleteRequest({
      tokens: [...tokens], grokIds: [...grokIds], title,
      description: `确认从号池中删除${accountLabel ? `账户「${accountLabel}」` : `这 ${count} 个账户（ChatGPT / Codex ${tokens.length} 个，Grok ${grokIds.length} 个）`}吗？删除后需要重新导入才能使用。`,
    });
  };

  const handleDeleteTokens = async (tokens: string[]) => {
    if (isDeleting) return false;
    if (tokens.length === 0) {
      toast.error("请先选择要删除的账户");
      return false;
    }

    setIsDeleting(true);
    try {
      const data = await deleteAccounts(tokens);
      applyAccountChanges(data.items);
      setSelectedIds((prev) => prev.filter((id) => data.items.some((item) => item.access_token === id)));
      toast.success(`删除 ${data.removed ?? 0} 个账户`);
      return true;
    } catch (error) {
      const message = error instanceof Error ? error.message : "删除账户失败";
      toast.error(message);
      return false;
    } finally {
      setIsDeleting(false);
    }
  };

  const handleRefreshAccounts = async (accessTokens: string[]) => {
    if (accessTokens.length === 0) {
      toast.error("没有需要刷新的账户");
      return;
    }

    if (accessTokens.length === 1) {
      setRefreshingTokens((prev) => new Set([...prev, accessTokens[0]]));
      try {
        const { progress_id } = await refreshAccounts(accessTokens);
        // 单账号：轮询等待完成
        await pollRefreshProgress(progress_id, (progress) => {
          if (progress.done && progress.result) {
            applyAccountChanges(progress.result.items);
            setSelectedIds((prev) => prev.filter((id) => progress.result!.items.some((item) => item.access_token === id)));
          }
        });
      } catch (error) {
        const message = error instanceof Error ? error.message : "刷新账户失败";
        toast.error(message);
      } finally {
        setRefreshingTokens((prev) => {
          const next = new Set(prev);
          next.delete(accessTokens[0]);
          return next;
        });
      }
      return;
    }

    setIsRefreshing(true);

    // 计算非选中账号的基数（统计卡片联动用）
    const selectedTokenSet = new Set(accessTokens);
    const baseAccountsList = accounts.filter((a) => !selectedTokenSet.has(a.access_token));
    const baseActive = baseAccountsList.filter((a) => a.status === "正常").length;
    const baseLimited = baseAccountsList.filter((a) => a.status === "限流").length;
    const baseAbnormal = baseAccountsList.filter((a) => a.status === "异常").length;
    const baseDisabled = baseAccountsList.filter((a) => a.status === "禁用").length;
    const baseNormalAccounts = baseAccountsList.filter((a) => a.status === "正常");
    const baseQuotaNum = baseNormalAccounts.reduce((s, a) => s + Math.max(0, a.quota), 0);

    // 显示进度条（只显示当前任务，不含分类统计）
    const total = accessTokens.length;
    setProgress({
      visible: true,
      current: 0,
      total,
      message: "正在刷新账号信息...",
      email: "",
    });

    try {
      const { progress_id } = await refreshAccounts(accessTokens);

      // 轮询进度到完成
      const data = await new Promise<AccountRefreshResponse>((resolve, reject) => {
        const pollTimer = setInterval(async () => {
          try {
            const p = await fetchRefreshProgress(progress_id);
            if (p.done) {
              clearInterval(pollTimer);
              if (p.error) {
                reject(new Error(p.error));
                return;
              }
              if (!p.result) {
                reject(new Error("刷新结果为空"));
                return;
              }
              // 更新最终进度显示
              setProgress((prev) => ({
                ...prev,
                current: prev.total,
                message: "刷新完成",
              }));
              // 清除联动统计
              setRefreshSummary(null);
              resolve(p.result);
            } else {
              // 实时更新进度
              setProgress((prev) => ({
                ...prev,
                current: p.processed,
              }));
              // 实时更新统计卡片：基数 + 已刷新的累加结果
              const runningActive = baseActive + ((p.status_counts?.["正常"]) ?? 0);
              const runningLimited = baseLimited + ((p.status_counts?.["限流"]) ?? 0);
              const runningAbnormal = baseAbnormal + ((p.status_counts?.["异常"]) ?? 0);
              const runningDisabled = baseDisabled + ((p.status_counts?.["禁用"]) ?? 0);
              setRefreshSummary({
                total: accounts.length,
                active: runningActive,
                limited: runningLimited,
                abnormal: runningAbnormal,
                disabled: runningDisabled,
                quota: formatCompact(baseQuotaNum + (p.total_quota ?? 0)),
              });
            }
          } catch (err) {
            clearInterval(pollTimer);
            reject(err);
          }
        }, 300);
      });

      // 刷新完成，更新数据
      applyAccountChanges(data.items);
      setSelectedIds((prev) => prev.filter((id) => data.items.some((item) => item.access_token === id)));

      const relogined = data.relogined ?? 0;

      // 显示重新登录进度
      if (relogined > 0) {
        setProgress({
          visible: true,
          current: 0,
          total: relogined,
          message: `正在尝试对 ${relogined} 个账号进行移除异常状态`,
          email: "",
        });
        // 模拟重新登录进度
        let reCount = 0;
        await new Promise<void>((resolve) => {
          const timer = setInterval(() => {
            reCount += 1;
            if (reCount >= relogined) {
              clearInterval(timer);
              setProgress({
                visible: true,
                current: relogined,
                total: relogined,
                message: "移除异常状态完成",
                email: "",
              });
              setTimeout(() => setProgress({ visible: false, current: 0, total: 0, message: "", email: "" }), 800);
              resolve();
            } else {
              setProgress((prev) => ({ ...prev, current: reCount }));
            }
          }, 150);
          setTimeout(resolve, 2000);
        });
      } else {
        setProgress({
          visible: true,
          current: total,
          total,
          message: "刷新完成",
          email: "",
        });
        setTimeout(() => setProgress({ visible: false, current: 0, total: 0, message: "", email: "" }), 800);
      }

      if ((data.errors ?? []).length > 0) {
        const firstError = data.errors?.[0]?.error;
        toast.error(
          `刷新成功 ${data.refreshed} 个，失败 ${(data.errors ?? []).length} 个${firstError ? `，首个错误：${firstError}` : ""}`,
        );
      } else {
        toast.success(`刷新成功 ${data.refreshed} 个账户${relogined > 0 ? `，已触发 ${relogined} 个账号重新登录` : ""}`);
      }
    } catch (error) {
      setProgress({ visible: false, current: 0, total: 0, message: "", email: "" });
      setRefreshSummary(null);
      const message = error instanceof Error ? error.message : "刷新账户失败";
      toast.error(message);
    } finally {
      setIsRefreshing(false);
    }
  };

  const pollRefreshProgress = async (
    progressId: string,
    onUpdate: (p: RefreshProgressResponse) => void,
  ): Promise<void> => {
    return new Promise<void>((resolve, reject) => {
      const timer = setInterval(async () => {
        try {
          const p = await fetchRefreshProgress(progressId);
          if (p.done) {
            clearInterval(timer);
            if (p.error) {
              reject(new Error(p.error));
            } else {
              onUpdate(p);
              resolve();
            }
          }
        } catch (err) {
          clearInterval(timer);
          reject(err);
        }
      }, 500);
    });
  };

  const handleReLogin = async (accessTokens: string[]) => {
    if (accessTokens.length === 0) {
      toast.error("请先选择要恢复的账户");
      return;
    }

    // 只处理异常账号，过滤非异常账号
    const abnormalTokens = accessTokens.filter((token) => {
      const account = accounts.find((a) => a.access_token === token);
      return account?.status === "异常";
    });

    if (abnormalTokens.length === 0) {
      toast.error("选中账号中没有异常账号");
      return;
    }

    if (abnormalTokens.length < accessTokens.length) {
      toast.info(`已过滤 ${accessTokens.length - abnormalTokens.length} 个非异常账号`);
    }

    setIsRelogining(true);

    // 计算非选中账号的基数（统计卡片联动用）
    const selectedTokenSet = new Set(abnormalTokens);
    const baseAccountsList = accounts.filter((a) => !selectedTokenSet.has(a.access_token));
    const baseActive = baseAccountsList.filter((a) => a.status === "正常").length;
    const baseLimited = baseAccountsList.filter((a) => a.status === "限流").length;
    const baseAbnormal = baseAccountsList.filter((a) => a.status === "异常").length;
    const baseDisabled = baseAccountsList.filter((a) => a.status === "禁用").length;

    // 显示进度条（真实进度）
    const total = abnormalTokens.length;
    setProgress({ visible: true, current: 0, total, message: "正在尝试恢复异常账号...", email: "" });

    try {
      const { progress_id } = await reLoginAccounts(abnormalTokens);

      // 轮询进度到完成
      await new Promise<void>((resolve, reject) => {
        const pollTimer = setInterval(async () => {
          try {
            const p = await fetchReLoginProgress(progress_id);
            if (p.done) {
              clearInterval(pollTimer);
              if (p.error) {
                reject(new Error(p.error));
                return;
              }
              setProgress((prev) => ({ ...prev, current: prev.total, message: "恢复流程已完成" }));
              setRefreshSummary(null);
              resolve();
            } else {
              // 实时更新进度
              const results = p.results ?? [];
              // 找到最新一条有错误的结果
              const lastErrorResult = [...results].reverse().find((r) => r.error);
              const emailHint = lastErrorResult
                ? `失败: ${lastErrorResult.token} ${lastErrorResult.error ?? ""}`
                : `已处理 ${p.processed}/${p.total}`;
              setProgress((prev) => ({
                ...prev,
                current: p.processed,
                email: emailHint,
                message: "正在尝试恢复异常账号...",
              }));

              // 实时更新统计卡片：基数 + 已处理的恢复结果
              let runningActive = baseActive;
              let runningAbnormal = baseAbnormal;
              let runningDisabled = baseDisabled;
              for (const r of results) {
                if (r.status === "成功") {
                  runningActive += 1;
                  runningAbnormal -= 1;
                } else if (r.status === "禁用") {
                  runningDisabled += 1;
                  runningAbnormal -= 1;
                }
                // "异常"或"跳过"：保持异常状态不变
              }
              setRefreshSummary({
                total: accounts.length,
                active: runningActive,
                limited: baseLimited,
                abnormal: runningAbnormal,
                disabled: runningDisabled,
                quota: summary.quota,
              });
            }
          } catch (err) {
            clearInterval(pollTimer);
            reject(err);
          }
        }, 300);
      });

      // 等待后台线程完成，再拉取最新数据
      await new Promise<void>((resolve) => setTimeout(resolve, 500));
      try {
        const freshData = await fetchAccounts();
        applyAccountChanges(freshData.items);
        setImageGenerationTotal(freshData.imageGenerationTotal);
        setSelectedIds((prev) => prev.filter((id) => freshData.items.some((item) => item.access_token === id)));
      } catch { /* 静默失败 */ }

      setProgress({
        visible: true,
        current: total,
        total,
        message: "恢复完成",
        email: "",
      });
      setTimeout(() => setProgress({ visible: false, current: 0, total: 0, message: "", email: "" }), 800);

      toast.success(`恢复流程已全部完成`);
    } catch (error) {
      setProgress({ visible: false, current: 0, total: 0, message: "", email: "" });
      setRefreshSummary(null);
      const message = error instanceof Error ? error.message : "重新登录失败";
      toast.error(message);
    } finally {
      setIsRelogining(false);
    }
  };

  const openEditDialog = (account: Account) => {
    setEditingAccount(account);
    setEditStatus(account.status);
    setEditProxy(account.proxy ?? "");
    setEditPriority(String(account.priority ?? DEFAULT_ACCOUNT_PRIORITY));
    setEditWeight(String(account.weight ?? DEFAULT_ACCOUNT_WEIGHT));
  };

  const copyAccountToken = async (token: string) => {
    try {
      await navigator.clipboard.writeText(token);
      toast.success("Token 已复制");
    } catch {
      toast.error("复制 Token 失败");
    }
  };

  const handleTestAccountProxy = async () => {
    const candidate = editProxy.trim();
    if (!candidate) {
      toast.error("请先填写代理地址");
      return;
    }
    setIsTestingProxy(true);
    try {
      const data = await testProxy(candidate);
      data.result.ok
        ? toast.success(`代理可用（${data.result.latency_ms} ms，HTTP ${data.result.status}）`)
        : toast.error(`代理不可用：${data.result.error ?? "未知错误"}`);
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "测试代理失败");
    } finally {
      setIsTestingProxy(false);
    }
  };

  const handleUpdateAccount = async () => {
    if (!editingAccount || isUpdating) {
      return;
    }

    setIsUpdating(true);
    try {
      const scheduling = parseAccountScheduling(editPriority, editWeight);
      const data = await updateAccount(editingAccount.access_token, {
        status: editStatus,
        proxy: editProxy.trim(),
        ...scheduling,
      });
      applyAccountChanges(data.items);
      setSelectedIds((prev) => prev.filter((id) => data.items.some((item) => item.access_token === id)));
      setEditingAccount(null);
      toast.success("账号信息已更新");
    } catch (error) {
      const message = error instanceof Error ? error.message : "更新账号失败";
      toast.error(message);
    } finally {
      setIsUpdating(false);
    }
  };

  const toggleSelectAll = (checked: boolean) => {
    const { tokens, grokIds } = partitionPoolRows(currentRows);
    setSelectedIds(prev => checked ? Array.from(new Set([...prev, ...tokens])) : prev.filter(id => !tokens.includes(id)));
    setSelectedGrokIds(prev => checked ? Array.from(new Set([...prev, ...grokIds])) : prev.filter(id => !grokIds.includes(id)));
  };

  const changeSort = (column: PoolSort["column"]) => {
    setSort(previous => ({
      column,
      direction: previous?.column === column && previous.direction === "descending" ? "ascending" : "descending",
    }));
    setPage(1);
  };

  const refreshRows = async (targetRows: PoolRow[]) => {
    if (poolBusy || !targetRows.length) return;
    const { tokens, grokIds } = partitionPoolRows(targetRows);
    setBatchBusy(true);
    try {
      await Promise.all([
        tokens.length ? handleRefreshAccounts(tokens) : Promise.resolve(),
        grokIds.length ? grok.mutate(grokIds.map(id => ({ path: `${grokAccountPath(id)}/sync` }))) : Promise.resolve(),
      ]);
    } finally { setBatchBusy(false); }
  };

  const deleteRequestedRows = async () => {
    if (!deleteRequest || poolBusy) return false;
    setBatchBusy(true);
    try {
      const openaiOk = !deleteRequest.tokens.length || await handleDeleteTokens(deleteRequest.tokens);
      const grokOk = !deleteRequest.grokIds.length || await grok.mutate(deleteRequest.grokIds.map(id => ({ path: grokAccountPath(id), method: "DELETE" })));
      // Close the old request; a retry uses the refreshed selection instead of already deleted rows.
      setDeleteRequest(null);
      return openaiOk && grokOk;
    } finally { setBatchBusy(false); }
  };

  const grokSummary = {
    total: grok.accounts.length,
    active: rows.filter(row => row.kind === "grok" && row.status === "正常").length,
    limited: rows.filter(row => row.kind === "grok" && row.status === "限流").length,
    abnormal: rows.filter(row => row.kind === "grok" && row.status === "异常").length,
    disabled: rows.filter(row => row.kind === "grok" && row.status === "禁用").length,
  };

  return (
    <>
      <section className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
        <div className="space-y-1">
          <div className="text-xs font-semibold tracking-[0.18em] text-stone-500 uppercase">
            Account Pool
          </div>
          <h1 className="text-2xl font-semibold tracking-tight">号池管理</h1>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            className="h-10 gap-2 rounded-xl border-border bg-card px-4 text-foreground shadow-none hover:bg-accent hover:text-accent-foreground"
            onClick={() => { void loadAccounts(); void grok.reload(); }}
            disabled={poolLoading || poolBusy}
          >
            <RefreshCw className={cn("size-4", poolLoading ? "animate-spin" : "")} />
            刷新
          </Button>
          <Button
            variant="outline"
            className="h-10 gap-2 rounded-xl border-border bg-card px-4 text-foreground shadow-none hover:bg-accent hover:text-accent-foreground"
            onClick={() => void refreshRows(rows)}
            disabled={poolLoading || poolBusy || rows.length === 0}
          >
            <RefreshCw className={cn("size-4", isRefreshing ? "animate-spin" : "")} />
            同步全部额度
          </Button>
          <AccountImportDialog
            grokBusy={grok.busy}
            grokError={grok.error}
            onOpenChange={setImportOpen}
            onGrokImport={async input => {
              const ok = await grok.mutate([{ path: "/api/grok/accounts/import", body: { data: input } }]);
              if (ok) { setPage(1); setQuery(""); setChannelFilter("all"); setTypeFilter("all"); setStatusFilter("all"); }
              return ok;
            }}
            disabled={poolLoading || poolBusy}
            onImported={(items) => {
              applyAccountChanges(items);
              setSelectedIds([]);
              setPage(1);
              setQuery("");
              setChannelFilter("all");
              setTypeFilter("all");
              setStatusFilter("all");
            }}
          />
          <Button
            variant="outline"
            className="h-10 gap-2 rounded-xl border-border bg-card px-4 text-foreground shadow-none hover:bg-accent hover:text-accent-foreground"
            onClick={() => downloadTokens(accounts)}
            disabled={accounts.length === 0}
          >
            <Download className="size-4" />
            导出 ChatGPT Token
          </Button>
        </div>
      </section>

      {grok.error && !importOpen && <div role="alert" className="flex items-center justify-between gap-3 rounded-lg border border-destructive/20 bg-destructive/5 px-4 py-3 text-sm text-destructive"><span>{grok.error}</span><Button variant="outline" size="sm" disabled={grok.loading || grok.busy} onClick={() => void grok.reload()}>重新加载 Grok</Button></div>}

      {/* 进度条 */}
      {progress.visible && (
        <div className="overflow-hidden rounded-2xl border border-stone-200 bg-white/90 shadow-sm">
          <div className="px-4 py-3">
            <div className="flex items-center justify-between text-sm">
              <span className="text-stone-600">
                {progress.message}
                {progress.email && <span className="ml-1 font-medium text-stone-700">{progress.email}</span>}
              </span>
              <span className="font-medium text-stone-700">
                {progress.current}/{progress.total}
              </span>
            </div>
            <div className="mt-2 h-2 w-full overflow-hidden rounded-full bg-stone-100">
              <div
                className="h-full rounded-full bg-gradient-to-r from-amber-400 to-orange-500 transition-all duration-300 ease-out"
                style={{ width: `${progress.total > 0 ? (progress.current / progress.total) * 100 : 0}%` }}
              />
            </div>
          </div>
        </div>
      )}

      <Dialog open={Boolean(editingAccount)} onOpenChange={(open) => { if (!open && !isUpdating) setEditingAccount(null); }}>
        <DialogContent showCloseButton={false} className="max-h-[90dvh] overflow-y-auto rounded-2xl p-6">
          <DialogHeader className="gap-2">
            <DialogTitle>账户详情</DialogTitle>
            <DialogDescription className="text-sm leading-6">
              修改账号状态、调度设置和专属代理。
            </DialogDescription>
          </DialogHeader>
          {editingAccount && (
            <AccountDetails email={editingAccount.email} createdAt={parseAccountCreatedAt(editingAccount.created_at)} />
          )}
          <div className="space-y-4">
            <div className="space-y-2">
              <label className="text-sm font-medium text-stone-700">状态</label>
              <Select value={editStatus} onValueChange={(value) => setEditStatus(value as AccountStatus)} disabled={isUpdating}>
                <SelectTrigger className="h-11 rounded-xl border-stone-200 bg-white">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {accountStatusOptions
                    .filter((option) => option.value !== "all")
                    .map((option) => (
                      <SelectItem key={option.value} value={option.value}>
                        {option.label}
                      </SelectItem>
                    ))}
                </SelectContent>
              </Select>
            </div>
            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <label htmlFor="account-priority" className="text-sm font-medium text-stone-700">优先级</label>
                <Input
                  id="account-priority"
                  type="number"
                  min={0}
                  max={MAX_ACCOUNT_PRIORITY}
                  step={1}
                  value={editPriority}
                  onChange={(event) => setEditPriority(event.target.value)}
                  disabled={isUpdating}
                  aria-describedby="account-priority-help"
                  className="h-11 rounded-xl border-stone-200 bg-white"
                />
                <p id="account-priority-help" className="text-xs leading-5 text-stone-500">0–{MAX_ACCOUNT_PRIORITY}，数值越大越先使用。</p>
              </div>
              <div className="space-y-2">
                <label htmlFor="account-weight" className="text-sm font-medium text-stone-700">权重</label>
                <Input
                  id="account-weight"
                  type="number"
                  min={1}
                  max={MAX_ACCOUNT_WEIGHT}
                  step={1}
                  value={editWeight}
                  onChange={(event) => setEditWeight(event.target.value)}
                  disabled={isUpdating}
                  aria-describedby="account-weight-help"
                  className="h-11 rounded-xl border-stone-200 bg-white"
                />
                <p id="account-weight-help" className="text-xs leading-5 text-stone-500">1–{MAX_ACCOUNT_WEIGHT}，同优先级下按权重比例分配请求。</p>
              </div>
            </div>
            <div className="space-y-2">
              <label className="text-sm font-medium text-stone-700">账号代理</label>
              <div className="flex flex-col gap-2 sm:flex-row">
                <Input
                  value={editProxy}
                  disabled={isUpdating}
                  onChange={(event) => setEditProxy(event.target.value)}
                  placeholder="留空走全局代理，例如 http://127.0.0.1:7890"
                  className="h-11 rounded-xl border-stone-200 bg-white"
                />
                <Button
                  variant="outline"
                  className="h-11 rounded-xl border-stone-200 bg-white px-4 text-stone-700 sm:w-24"
                  onClick={() => void handleTestAccountProxy()}
                  disabled={isTestingProxy || isUpdating}
                >
                  {isTestingProxy ? <LoaderCircle className="size-4 animate-spin" /> : <Link2 className="size-4" />}
                  测试
                </Button>
              </div>
            </div>
          </div>
          <DialogFooter className="pt-2">
            {editingAccount && (
              <Button
                type="button"
                variant="ghost"
                className="sm:mr-auto"
                onClick={() => void copyAccountToken(editingAccount.access_token)}
              >
                <Copy className="size-4" />
                复制 Token
              </Button>
            )}
            <Button
              variant="secondary"
              className="h-10 rounded-xl bg-stone-100 px-5 text-stone-700 hover:bg-stone-200"
              onClick={() => setEditingAccount(null)}
              disabled={isUpdating}
            >
              取消
            </Button>
            <Button
              className="h-10 rounded-xl bg-stone-950 px-5 text-white hover:bg-stone-800"
              onClick={() => void handleUpdateAccount()}
              disabled={isUpdating}
            >
              {isUpdating ? <LoaderCircle className="size-4 animate-spin" /> : null}
              保存修改
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <section className="space-y-3">
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4 2xl:grid-cols-7">
          {metricCards.map((item) => {
            const Icon = item.icon;
            const accountSummary = refreshSummary ?? summary;
            const isImageTotal = item.key === "imageGenerationTotal";
            const value = isImageTotal
              ? imageGenerationTotal === null ? "—" : `${imageGenerationTotal.toLocaleString("zh-CN")} 张`
              : item.key === "quota" ? accountSummary.quota : Number(accountSummary[item.key]) + grokSummary[item.key];
            return (
              <Card key={item.key} className="rounded-2xl border-white/80 bg-white/90 shadow-sm"
                title={isImageTotal ? "生图队列累计成功交付的图片张数" : undefined}>
                <CardContent className="p-4">
                  <div className="mb-4 flex items-start justify-between gap-2">
                    <span className="text-xs font-medium text-stone-400">{item.label}</span>
                    <Icon className="size-4 shrink-0 text-stone-400" />
                  </div>
                  <div className={cn("text-[1.75rem] font-semibold tracking-tight", item.color)}>
                    <span className={typeof value === "number" ? "" : "text-[1.1rem]"}>
                      {typeof value === "number" ? formatCompact(value) : value}
                    </span>
                  </div>
                </CardContent>
              </Card>
            );
          })}
        </div>
        <Card className="rounded-2xl border-white/80 bg-white/90 shadow-sm">
          <CardContent className="relative px-3 py-1">
            <ModelCatalog state={modelCatalog} compact />
            <div className="border-t border-stone-200/60">
              <ModelCatalog state={textModelCatalog} kind="text" compact />
            </div>
            <Button variant="ghost" size="sm" className="absolute right-3 top-2 h-9 gap-1.5 px-2 text-xs text-stone-500"
              aria-label="同步所有模型目录" title="同时同步图片和文本模型目录" disabled={modelsLoading} onClick={() => void syncAllModels()}>
              <RefreshCw aria-hidden="true" className={cn("size-3.5", modelsLoading && "animate-spin")} />
              {modelCatalog.syncing || textModelCatalog.syncing ? "同步中" : "同步"}
            </Button>
          </CardContent>
        </Card>
      </section>

      <section className="space-y-4">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex items-center gap-3">
            <h2 className="text-lg font-semibold tracking-tight">账户列表</h2>
            <Badge variant="secondary" className="rounded-lg bg-stone-200 px-2 py-0.5 text-stone-700">
              {filteredAccounts.length}
            </Badge>
          </div>

          <div className="flex flex-col gap-2 lg:flex-row lg:items-center">
            <div className="relative min-w-[260px]">
              <Search className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-stone-400" />
              <Input
                value={query}
                onChange={(event) => {
                  setQuery(event.target.value);
                  setPage(1);
                }}
                aria-label="搜索账号"
                placeholder="搜索名称、邮箱或渠道"
                className="h-10 rounded-xl border-stone-200 bg-white/85 pl-10"
              />
            </div>
            <Select value={channelFilter} onValueChange={value => { setChannelFilter(value); setPage(1); }}>
              <SelectTrigger aria-label="渠道类型" className="h-10 w-full rounded-xl lg:w-[150px]"><SelectValue /></SelectTrigger>
              <SelectContent><SelectItem value="all">全部渠道</SelectItem>{Object.entries(channelLabels).map(([value, label]) => <SelectItem key={value} value={value}>{label}</SelectItem>)}</SelectContent>
            </Select>
            <Select
              value={typeFilter}
              onValueChange={(value) => {
                setTypeFilter(value);
                setPage(1);
              }}
            >
              <SelectTrigger className="h-10 w-full rounded-xl border-stone-200 bg-white/85 lg:w-[150px]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {accountTypeOptions.map((option) => (
                  <SelectItem key={option.value} value={option.value}>
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <Select
              value={statusFilter}
              onValueChange={(value) => {
                setStatusFilter(value as AccountStatus | "all");
                setPage(1);
              }}
            >
              <SelectTrigger className="h-10 w-full rounded-xl border-stone-200 bg-white/85 lg:w-[150px]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {accountStatusOptions.map((option) => (
                  <SelectItem key={option.value} value={option.value}>
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        </div>

        {poolLoading && rows.length === 0 ? (
          <Card className="rounded-2xl border-white/80 bg-white/90 shadow-sm">
            <CardContent className="flex flex-col items-center justify-center gap-3 px-6 py-14 text-center">
              <div className="rounded-xl bg-stone-100 p-3 text-stone-500">
                <LoaderCircle className="size-5 animate-spin" />
              </div>
              <div className="space-y-1">
                <p className="text-sm font-medium text-stone-700">正在加载账户</p>
                <p className="text-sm text-stone-500">从后端同步账号列表和状态。</p>
              </div>
            </CardContent>
          </Card>
        ) : null}

        <Card
          className={cn(
            "overflow-hidden rounded-2xl border-white/80 bg-white/90 shadow-sm",
            poolLoading && rows.length === 0 ? "hidden" : "",
          )}
        >
          <CardContent className="space-y-0 p-0">
            <div className="flex flex-col gap-3 border-b border-stone-100 px-4 py-3 lg:flex-row lg:items-center lg:justify-between">
              <div className="flex flex-wrap items-center gap-2 text-sm text-stone-500">
                <Button
                  variant="ghost"
                  className="h-8 rounded-lg px-3 text-stone-500 hover:bg-stone-100"
                  onClick={() => void refreshRows(selectedRows)}
                  disabled={selectedRows.length === 0 || poolBusy}
                >
                  {isRefreshing ? <LoaderCircle className="size-4 animate-spin" /> : <RefreshCw className="size-4" />}
                  刷新选中账号信息和额度
                </Button>
                <Button
                  variant="ghost"
                  className="h-8 rounded-lg px-3 text-amber-600 hover:bg-amber-50 hover:text-amber-700"
                  onClick={() => void handleReLogin(selectedTokens)}
                  disabled={selectedTokens.length === 0 || isRelogining || poolBusy}
                  title="尝试密码登录恢复账号"
                >
                  {isRelogining ? <LoaderCircle className="size-4 animate-spin" /> : <LogIn className="size-4" />}
                  恢复 ChatGPT / Codex 异常账号
                </Button>
                <Button
                  variant="ghost"
                  className="h-8 rounded-lg px-3 text-rose-500 hover:bg-rose-50 hover:text-rose-600"
                  onClick={() => {
                    const abnormal = partitionPoolRows(rows.filter(row => row.status === "异常"));
                    openDeleteConfirm(abnormal.tokens, "移除异常账号", undefined, abnormal.grokIds);
                  }}
                  disabled={!rows.some(row => row.status === "异常") || poolBusy}
                >
                  {isDeleting ? <LoaderCircle className="size-4 animate-spin" /> : <Trash2 className="size-4" />}
                  移除异常账号
                </Button>
                <Button
                  variant="ghost"
                  className="h-8 rounded-lg px-3 text-rose-500 hover:bg-rose-50 hover:text-rose-600"
                  onClick={() => openDeleteConfirm(selectedTokens, "删除所选账户", undefined, selectedGrok)}
                  disabled={selectedRows.length === 0 || poolBusy}
                >
                  {isDeleting ? <LoaderCircle className="size-4 animate-spin" /> : <Trash2 className="size-4" />}
                  删除所选
                </Button>
                {selectedRows.length > 0 ? (
                  <span className="flex items-center gap-2 rounded-lg bg-stone-100 px-2.5 py-1 text-xs font-medium text-stone-600">
                    已选择 {selectedRows.length} 项
                    <button type="button" className="underline underline-offset-2" onClick={() => { setSelectedIds([]); setSelectedGrokIds([]); }}>取消选择</button>
                  </span>
                ) : null}
              </div>
            </div>

            <div className="isolate overflow-x-auto">
              <table className="w-full min-w-[1280px] text-left">
                <thead className="whitespace-nowrap border-b border-stone-100 text-[11px] text-stone-400 uppercase tracking-[0.18em]">
                  <tr>
                    <th className="w-12 px-4 py-3">
                      <Checkbox
                        aria-label="选择当前页所有账号"
                        checked={allCurrentSelected ? true : someCurrentSelected ? "indeterminate" : false}
                        onCheckedChange={(checked) => toggleSelectAll(checked === true)}
                      />
                    </th>
                    <th className="w-56 px-4 py-3">账号邮箱</th>
                    <th className="w-28 px-4 py-3">等级</th>
                    <th className="w-24 px-4 py-3">渠道类型</th>
                    <th className="min-w-24 px-3 py-3">状态</th>
                    <th className="w-20 px-3 py-3 text-center" title="数值越大越先使用">优先级</th>
                    <th className="w-20 px-3 py-3 text-center" title="同优先级按权重比例分配请求">权重</th>
                    {sortableColumns.map(({ key, label, width, title }) => {
                      const direction = sort?.column === key ? sort.direction : undefined;
                      const SortIcon = direction === "ascending" ? ArrowUp : direction === "descending" ? ArrowDown : ArrowUpDown;
                      return (
                        <th key={key} scope="col" aria-sort={direction} className={cn(width, "px-4 py-3")}>
                          <button
                            type="button"
                            title={title}
                            onClick={() => changeSort(key)}
                            className={cn(
                              "inline-flex cursor-pointer items-center gap-1 rounded-sm hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring",
                              direction && "text-foreground",
                            )}
                          >
                            {label}
                            <SortIcon className="size-3 shrink-0" aria-hidden="true" />
                          </button>
                        </th>
                      );
                    })}
                    <th className="w-40 px-4 py-3">恢复时间</th>
                    <th className="w-16 px-3 py-3">在途</th>
                    <th className="w-16 px-3 py-3">成功</th>
                    <th className="w-16 px-3 py-3">失败</th>
                    <th className="sticky right-0 z-20 w-24 bg-card px-4 py-3 before:pointer-events-none before:absolute before:inset-y-0 before:left-0 before:w-px before:bg-border">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {currentRows.map((row) => {
                    if (row.kind === "grok") return <GrokAccountRow key={row.key} account={row.account} status={row.status} now={cooldownNow}
                      selected={isSelected(row)} onSelect={checked => setSelectedGrokIds(prev => checked ? Array.from(new Set([...prev, row.account.id])) : prev.filter(id => id !== row.account.id))}
                      busy={poolBusy} onChange={change => { void grok.mutate([change]); }}
                      onDelete={() => openDeleteConfirm([], "删除账户", row.account.name, [row.account.id])} />;
                    const account = row.account;
                    const status = statusMeta[account.status];
                    const StatusIcon = status.icon;
                    const inflight = account.image_inflight ?? 0;
                    const createdAt = parseAccountCreatedAt(account.created_at);

                    return (
                      <tr
                        key={row.key}
                        className={cn("group border-b border-stone-100/80 text-sm text-stone-600 transition-colors", inflight > 0 ? activityRowClass : "hover:bg-stone-50/70")}
                      >
                        <td className="px-4 py-3">
                          <Checkbox
                            aria-label={`选择 ${account.email || "ChatGPT / Codex 账号"}`}
                            checked={selectedIds.includes(account.access_token)}
                            onCheckedChange={(checked) => {
                              setSelectedIds((prev) =>
                                checked
                                  ? Array.from(new Set([...prev, account.access_token]))
                                  : prev.filter((item) => item !== account.access_token),
                              );
                            }}
                          />
                        </td>
                        <td className="max-w-56 px-4 py-3">
                          <p className="truncate font-medium text-foreground" title={account.email || undefined}>
                            {account.email || "—"}
                          </p>
                          <AccountActivityBadge count={inflight} quotaLimited={account.quota <= 0 || account.status === "限流"} />
                        </td>
                        <td className="px-4 py-3">
                          <Badge variant="secondary" className="rounded-md bg-stone-100 text-stone-700">
                            {displayAccountType(account)}
                          </Badge>
                        </td>
                        <td className="px-4 py-3">
                          <Badge variant="outline" className="whitespace-nowrap rounded-md border-stone-200 text-stone-600">
                            {channelLabels[row.channel]}
                          </Badge>
                        </td>
                        <td className="whitespace-nowrap px-3 py-3">
                          <Badge
                            variant={status.badge}
                            className="inline-flex h-7 shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-md px-2 py-0 text-xs leading-none"
                          >
                            <StatusIcon className="size-3.5 shrink-0" />
                            {account.status}
                          </Badge>
                          {Object.entries(account.image_blocks ?? {}).filter(([, block]) => block.until == null || block.until * 1000 > cooldownNow).map(([scope, block]) => (
                            <div key={scope} className="mt-1 text-[11px] leading-5 text-amber-600">
                              <div>{scope} · {({ rate_limited: "上游限流", transient: "临时故障", access_denied: "通道拒绝", model_permission: "缺少模型权限" } as Record<string, string>)[block.reason] || block.reason}</div>
                              <div>{block.until == null ? "等待管理员解除" : `剩余 ${Math.max(1, Math.ceil((block.until * 1000 - cooldownNow) / 60000))} 分钟`}</div>
                            </div>
                          ))}
                          {Object.keys(account.image_blocks ?? {}).length > 0 && account.pool_account_id && <Button size="sm" variant="ghost" className="mt-1 h-6 px-1 text-xs" disabled={isClearingCooldown || poolBusy} onClick={() => void handleClearImageCooldown(account.pool_account_id!)}>解除限制</Button>}
                        </td>
                        <td className="whitespace-nowrap px-3 py-3 text-center font-medium tabular-nums text-stone-700">
                          {account.priority ?? DEFAULT_ACCOUNT_PRIORITY}
                        </td>
                        <td className="whitespace-nowrap px-3 py-3 text-center tabular-nums text-stone-500">
                          {account.weight ?? DEFAULT_ACCOUNT_WEIGHT}
                        </td>
                        <td className="whitespace-nowrap px-4 py-3 text-xs tabular-nums text-stone-500">
                          {formatAccountAge(createdAt, cooldownNow)}
                        </td>
                        <td className="px-4 py-3">
                          <AccountQuotaMeter label="图片额度" unit=" 次" {...imageQuotaDisplay(account)} />
                        </td>
                        <td className="px-4 py-3 text-xs leading-5 text-stone-500">
                          {(() => {
                            const restore = formatRestoreAt(account.restore_at);
                            return (
                              <div className="space-y-0.5 whitespace-nowrap">
                                {restore.relative ? <div className="font-medium text-stone-700">{restore.relative}</div> : null}
                                <div>{restore.absolute}</div>
                              </div>
                            );
                          })()}
                        </td>
                        <td className="px-3 py-3 tabular-nums">
                          {(() => {
                            return (
                              <span
                                className={
                                  inflight > 0
                                    ? "font-semibold text-amber-600"
                                    : "text-stone-400"
                                }
                                title={
                                  inflight > 0
                                    ? "已接手且尚未处理完成的图片数"
                                    : "当前无在途生图任务"
                                }
                              >
                                {inflight}
                              </span>
                            );
                          })()}
                        </td>
                        <td className="px-3 py-3 tabular-nums text-stone-500">{account.success}</td>
                        <td className="px-3 py-3 tabular-nums text-stone-500">{account.fail}</td>
                        <td className={cn("sticky right-0 z-10 px-4 py-3 transition-colors before:pointer-events-none before:absolute before:inset-y-0 before:left-0 before:w-px before:bg-border", inflight > 0 ? activityActionClass : "bg-card group-hover:bg-stone-50 dark:group-hover:bg-stone-800")}>
                          <div className="flex items-center gap-1 text-stone-400">
                            <button
                              type="button"
                              className="rounded-lg p-2 transition hover:bg-stone-100 hover:text-stone-700"
                              onClick={() => openEditDialog(account)}
                              disabled={isUpdating || poolBusy}
                              aria-label="账户详情与编辑"
                              title="账户详情与编辑"
                            >
                              <Pencil className="size-4" />
                            </button>
                            <button
                              type="button"
                              className="rounded-lg p-2 transition hover:bg-stone-100 hover:text-stone-700"
                              onClick={() => void handleRefreshAccounts([account.access_token])}
                              disabled={poolBusy || refreshingTokens.has(account.access_token)}
                            >
                              <RefreshCw className={cn("size-4", (isRefreshing || refreshingTokens.has(account.access_token)) ? "animate-spin" : "")} />
                            </button>
                            <button
                              type="button"
                              className="rounded-lg p-2 transition hover:bg-rose-50 hover:text-rose-500"
                              onClick={() => openDeleteConfirm([account.access_token], "删除账户", account.email || "所选账户")}
                              disabled={poolBusy}
                              aria-label="删除账户"
                            >
                              <Trash2 className="size-4" />
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>

              {!poolLoading && currentRows.length === 0 ? (
                <div className="flex flex-col items-center justify-center gap-3 px-6 py-14 text-center">
                  <div className="rounded-xl bg-stone-100 p-3 text-stone-500">
                    <Search className="size-5" />
                  </div>
                  <div className="space-y-1">
                    <p className="text-sm font-medium text-stone-700">没有匹配的账户</p>
                    <p className="text-sm text-stone-500">调整筛选条件或搜索关键字后重试。</p>
                  </div>
                </div>
              ) : null}
            </div>

            <div className="border-t border-stone-100 px-4 py-4">
              <div className="flex items-center justify-center gap-3 overflow-x-auto whitespace-nowrap">
                <div className="shrink-0 text-sm text-stone-500">
                显示第 {filteredAccounts.length === 0 ? 0 : startIndex + 1} -{" "}
                {Math.min(startIndex + Number(pageSize), filteredAccounts.length)} 条，共{" "}
                {filteredAccounts.length} 条
                </div>

                <span className="shrink-0 text-sm leading-none text-stone-500">
                  {safePage} / {pageCount} 页
                </span>
                <Select
                  value={pageSize}
                  onValueChange={(value) => {
                    setPageSize(value);
                    setPage(1);
                  }}
                >
                  <SelectTrigger className="h-10 w-[108px] shrink-0 rounded-lg border-stone-200 bg-white text-sm leading-none">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="10">10 / 页</SelectItem>
                    <SelectItem value="20">20 / 页</SelectItem>
                    <SelectItem value="50">50 / 页</SelectItem>
                    <SelectItem value="100">100 / 页</SelectItem>
                  </SelectContent>
                </Select>
                <Button
                  variant="outline"
                  size="icon"
                  className="size-10 shrink-0 rounded-lg border-stone-200 bg-white"
                  disabled={safePage <= 1}
                  onClick={() => setPage((prev) => Math.max(1, prev - 1))}
                >
                  <ChevronLeft className="size-4" />
                </Button>
                {paginationItems.map((item, index) =>
                  item === "..." ? (
                    <span key={`ellipsis-${index}`} className="px-1 text-sm text-stone-400">
                      ...
                    </span>
                  ) : (
                    <Button
                      key={item}
                      variant={item === safePage ? "default" : "outline"}
                      className={cn(
                        "h-10 min-w-10 shrink-0 rounded-lg px-3",
                        item === safePage
                          ? "bg-stone-950 text-white hover:bg-stone-800"
                          : "border-stone-200 bg-white text-stone-700",
                      )}
                      onClick={() => setPage(item)}
                    >
                      {item}
                    </Button>
                  ),
                )}
                <Button
                  variant="outline"
                  size="icon"
                  className="size-10 shrink-0 rounded-lg border-stone-200 bg-white"
                  disabled={safePage >= pageCount}
                  onClick={() => setPage((prev) => Math.min(pageCount, prev + 1))}
                >
                  <ChevronRight className="size-4" />
                </Button>
              </div>
            </div>
          </CardContent>
        </Card>
      </section>
      <DeleteConfirmDialog
        open={deleteRequest !== null}
        onOpenChange={(open) => { if (!open) setDeleteRequest(null); }}
        title={deleteRequest?.title || "删除账户"}
        description={deleteRequest?.description}
        onConfirm={deleteRequestedRows}
      />
    </>
  );
}

export default function AccountsPage() {
  const { isCheckingAuth, session } = useAuthGuard(["admin"]);

  if (isCheckingAuth || !session || session.role !== "admin") {
    return (
      <div className="flex min-h-[40vh] items-center justify-center">
        <LoaderCircle className="size-5 animate-spin text-stone-400" />
      </div>
    );
  }

  return <AccountsPageContent />;
}
