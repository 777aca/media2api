const accountDateTime = new Intl.DateTimeFormat("zh-CN", {
  dateStyle: "medium",
  timeStyle: "medium",
  hour12: false,
});

export function AccountDetails({
  email,
  createdAt,
}: {
  email?: string | null;
  createdAt: Date | null;
}) {
  return (
    <dl className="grid gap-x-4 gap-y-3 rounded-lg bg-muted/50 p-3 text-sm sm:grid-cols-2">
      <div className="min-w-0">
        <dt className="text-xs text-muted-foreground">账号邮箱</dt>
        <dd className="mt-1 break-all">{email || "—"}</dd>
      </div>
      <div>
        <dt className="text-xs text-muted-foreground">创建时间</dt>
        <dd className="mt-1 tabular-nums">
          {createdAt ? <time dateTime={createdAt.toISOString()}>{accountDateTime.format(createdAt)}</time> : "—"}
        </dd>
      </div>
    </dl>
  );
}

export function AccountQuotaMeter({
  label,
  remaining,
  total,
  baselineLabel,
  unit = "",
  showRemaining = true,
}: {
  label: string;
  remaining: number | null;
  total?: number | null;
  baselineLabel?: string;
  unit?: string;
  showRemaining?: boolean;
}) {
  const used = remaining !== null && total != null && total > 0 && remaining >= 0 && remaining <= total
    ? total - remaining
    : null;
  const percentage = used !== null && total ? (used / total) * 100 : null;
  const percentageLabel = percentage === null ? "—" : `${Math.round(percentage)}%`;
  const detail = used === null
    ? "已用比例未知"
    : `已用 ${percentageLabel}（${used} / ${total}${unit}${baselineLabel ? `，以${baselineLabel}计算` : ""}）`;
  const title = `${label} ${detail}`;

  return (
    <div className="flex min-w-36 items-center gap-2 whitespace-nowrap text-xs tabular-nums" title={title}>
      {showRemaining && remaining !== null && <span className="text-muted-foreground">剩余 {remaining}{unit}</span>}
      <div
        className="h-1.5 min-w-8 flex-1 overflow-hidden rounded-full bg-muted"
        role={percentage === null ? undefined : "meter"}
        aria-label={percentage === null ? undefined : `${label}已用比例`}
        aria-valuemin={percentage === null ? undefined : 0}
        aria-valuemax={percentage === null ? undefined : 100}
        aria-valuenow={percentage ?? undefined}
        aria-valuetext={percentage === null ? undefined : title}
        aria-hidden={percentage === null || undefined}
      >
        {percentage !== null && (
          <div className="h-full rounded-full bg-emerald-600 dark:bg-emerald-500" style={{ width: `${percentage}%` }} />
        )}
      </div>
      <span className="text-right font-medium text-foreground">已用 {percentageLabel}</span>
    </div>
  );
}
