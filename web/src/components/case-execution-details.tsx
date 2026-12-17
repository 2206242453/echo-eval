import { Badge } from "@/components/ui/badge";
import { formatBeijingLog, formatBeijingTime, parseBeijingTimestamp } from "@/lib/beijing-time";
import { measuredPath, type MeasuredPath } from "@/lib/secperf-path";
import type { UtteranceVerdict } from "@/lib/job-case-status";

export function UtteranceVerdictBadge({ verdict, manual }: { verdict?: UtteranceVerdict; manual?: boolean }) {
  if (!verdict) return <Badge variant="secondary">未判定</Badge>;
  const label = verdict === "passed" ? "通过" : verdict === "failed" ? "失败" : "错误";
  return <Badge variant={verdict === "passed" ? "pass" : "fail"}>{manual ? "手工" : ""}{label}</Badge>;
}

const pathBadgeColors = new Map([
  ["快路径", "border-emerald-200 bg-emerald-100 text-emerald-800"],
  ["中路径", "border-yellow-200 bg-yellow-100 text-yellow-900"],
  ["慢路径", "border-orange-200 bg-orange-100 text-orange-900"],
]);

export function formatExecutionTime(iso?: string) {
  const time = parseBeijingTimestamp(iso);
  return Number.isFinite(time) ? <time dateTime={iso}>{formatBeijingTime(time)}</time> : "—";
}

export function CasePathBadge({ label }: { label: string }) {
  return <Badge variant="outline" className={pathBadgeColors.get(label)}>{label}</Badge>;
}

export function CasePathLabels({ pathLabels }: { pathLabels?: string[] }) {
  if (!pathLabels?.length) return null;

  return (
    <ul className="flex flex-wrap gap-1.5" aria-label="语料用例分类">
      {pathLabels.map((label) => (
        <li key={label}><CasePathBadge label={label} /></li>
      ))}
    </ul>
  );
}

export function CaseActualPaths({ paths }: { paths: Array<MeasuredPath | "medium"> }) {
  const actualPaths = [...new Set(paths.map((path) => measuredPath(path)).filter((path) => path !== undefined))];
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5 text-xs" aria-label="实际执行类型">
      {actualPaths.length ? actualPaths.map((path) => (
        <CasePathBadge key={path} label={path === "fast" ? "快路径" : "慢路径"} />
      )) : <span className="text-muted-foreground">未确认</span>}
    </span>
  );
}

export function CaseExecutionTimes({
  startedAt,
  finishedAt,
}: {
  startedAt?: string;
  finishedAt?: string;
}) {
  return (
    <dl className="min-w-0 space-y-1 text-xs tabular-nums" aria-label="设备执行时间（北京时间）">
      <div className="grid grid-cols-[max-content_minmax(0,1fr)] gap-2">
        <dt className="text-muted-foreground">执行开始</dt>
        <dd className="[overflow-wrap:anywhere]">{formatExecutionTime(startedAt)}</dd>
      </div>
      <div className="grid grid-cols-[max-content_minmax(0,1fr)] gap-2">
        <dt className="text-muted-foreground">执行结束</dt>
        <dd className="[overflow-wrap:anywhere]">{formatExecutionTime(finishedAt)}</dd>
      </div>
    </dl>
  );
}

export function CaseExecutionError({ reason, original }: { reason?: string; original?: boolean }) {
  const error = (
    <div className="mt-2 rounded-md bg-rose-50 px-3 py-2 text-sm text-rose-900">
      <p className="font-medium">失败原因</p>
      <p className="mt-0.5 whitespace-pre-wrap [overflow-wrap:anywhere]">{reason?.trim() ? formatBeijingLog(reason.trim()) : "执行记录未提供错误详情。"}</p>
    </div>
  );
  return original ? (
    <details className="mt-2 text-xs text-muted-foreground">
      <summary className="cursor-pointer">查看手工标记前的执行错误</summary>
      {error}
    </details>
  ) : error;
}
