import type { JobLatency } from "@/lib/job-path-latency";
import type { MeasuredPath } from "@/lib/secperf-path";

export function PathLatencyValues({ metrics, path, loading = false, showWss = false }: {
  metrics?: JobLatency;
  path: MeasuredPath;
  loading?: boolean;
  showWss?: boolean;
}) {
  const voice = metrics?.control.deviceVoice[path];
  const text = metrics?.control.deviceText[path];
  const includeWss = showWss && path === "slow";
  const controlEndLabel = metrics?.controlEndEvent === "action_start" ? "终点为目标动作开始"
    : metrics?.controlEndEvent === "action_end" ? "终点为目标 API 返回" : undefined;
  const rows = [
    { label: "平均端到端时延", metric: metrics?.control.endToEnd[path], title: controlEndLabel },
    { label: "平均 ASR 尾字时延", metric: metrics?.asrTailByPath[path] },
    ...(voice?.count && text?.count ? [
      { label: "平均端侧操控时延（语音）", metric: voice, title: controlEndLabel },
      { label: "平均端侧操控时延（文字）", metric: text, title: controlEndLabel },
    ] : [{ label: "平均端侧操控时延", metric: voice?.count ? voice : text, title: controlEndLabel }]),
    ...(includeWss ? [{
      label: "平均 WSS 写出 → 首条业务输出", metric: metrics?.wssFirstOutput,
      title: "同一会话从写出 TaskAssignment 到收到首条 UserOutput。仅收到任务状态的语料不计入平均值。",
    }] : []),
  ];

  return (
    <dl className="space-y-1 text-xs tabular-nums">
      {rows.map(({ label, metric, title }) => (
        <div key={label} title={title} className="flex flex-wrap items-baseline justify-between gap-x-2">
          <dt className="text-muted-foreground">{label}</dt>
          <dd className="flex flex-wrap items-baseline gap-x-1.5 font-semibold">
            {metric?.meanMs != null ? `${(metric.meanMs / 1000).toFixed(3)} 秒` : loading ? "…" : "—"}
            {metric?.count ? <span className="text-[11px] font-normal text-muted-foreground">{metric.count} 句</span> : null}
          </dd>
        </div>
      ))}
      {includeWss && !!metrics?.wssFirstOutput?.statusOnlyCount && (
        <div className="flex flex-wrap justify-between gap-x-2 text-muted-foreground">
          <dt>仅收到任务状态（不计入均值）</dt>
          <dd>{metrics.wssFirstOutput.statusOnlyCount} 句</dd>
        </div>
      )}
    </dl>
  );
}
