import { Badge } from "@/components/ui/badge";
import { buttonVariants } from "@/components/ui/button";
import { beijingIsoTimestamp, formatBeijingLog, formatBeijingTime, parseBeijingTimestamp } from "@/lib/beijing-time";
import type { CloudSecperfEvidence, SecPerfRawLogs } from "@/lib/secperf-cloud-types";

const screenshotLabels = {
  uploaded: "截图上传成功",
  failed: "截图上传失败",
  not_started: "未发起截图上传",
  not_observed: "未见截图上传记录",
} satisfies Record<CloudSecperfEvidence["screenshot_status"], string>;

const requestLabels = {
  sent_with_image: "业务报文已发出（带图）",
  sent_without_image: "业务报文已发出（无图）",
  sent_image_unverified: "业务报文已发出（图片关联待确认）",
  submitted: "已提交云端（WSS 写出待确认）",
  not_observed: "未见业务报文发出",
} satisfies Record<CloudSecperfEvidence["request_status"], string>;

const executionLabels = {
  succeeded: "云控执行成功",
  failed: "云控执行失败",
  started: "云控已开始执行（结果待确认）",
  not_observed: "未见云控执行",
} satisfies Record<CloudSecperfEvidence["execution_status"], string>;

const sessionLabels = {
  unavailable: "云会话不可用",
  ambiguous: "云会话关联不唯一",
  unconfirmed: "云会话 ID 未确认",
} satisfies Record<Exclude<CloudSecperfEvidence["session_status"], "matched">, string>;

const executionMatchLabels = {
  trace: "设备跟踪链路",
  session_id: "相同云会话 ID",
  window: "当前语料窗口中的唯一回包与云控计划",
} satisfies Record<NonNullable<CloudSecperfEvidence["execution_match"]>, string>;

function logTimeInBeijing(line: string) {
  const converted = formatBeijingLog(line);
  if (/(^|\s)ts=\d{4}-\d{2}-\d{2}/.test(line)) return converted;
  const epoch = /\bepochMs=(\d+)\b/.exec(line)?.[1];
  if (!epoch) return converted;
  const time = parseBeijingTimestamp(Number(epoch));
  return Number.isFinite(time) ? `ts=${beijingIsoTimestamp(new Date(time))} ${converted}` : converted;
}

export function SecPerfRawLog({ evidence, label = "查看原始日志" }: { evidence: SecPerfRawLogs; label?: string }) {
  return (
    <details className="mt-2 min-w-0 text-xs text-muted-foreground">
      <summary className={buttonVariants({ variant: "outline", size: "sm", className: "h-7 cursor-pointer px-2 text-xs" })}>
        {label}
      </summary>
      {evidence.raw_log_lines?.length ? (
        <pre className="mt-2 max-h-72 overflow-auto rounded-md border bg-muted/30 p-2.5 font-mono text-xs text-foreground"
          aria-label="原始日志（北京时间）">{evidence.raw_log_lines.map(logTimeInBeijing).join("\n")}</pre>
      ) : <p className="mt-2">暂无此语料的原始日志。</p>}
      {!!evidence.raw_log_omitted && <p className="mt-1">另有 {evidence.raw_log_omitted} 行超过展示上限。</p>}
    </details>
  );
}

export function SecPerfCloudStatus({ evidence }: { evidence: CloudSecperfEvidence }) {
  const times = [
    { label: "会话状态时间", timestamp: evidence.observed_at },
    { label: "截图上传时间", timestamp: evidence.screenshot_at },
    { label: "请求组装完成时间", timestamp: evidence.assembly_ended_at },
    { label: "云端提交反馈时间", timestamp: evidence.submitted_at },
    { label: "WSS 写出时间", timestamp: evidence.request_at },
    { label: "云侧首次回包时间", timestamp: evidence.reply_at },
    { label: "首条业务输出时间", timestamp: evidence.first_output_at },
    { label: "SDK 写出时间", timestamp: evidence.sdk_tx_at },
    { label: "SDK 首响时间", timestamp: evidence.sdk_first_response_at },
    { label: "云控开始时间", timestamp: evidence.execution_started_at },
    { label: "云控结束时间", timestamp: evidence.execution_finished_at },
    { label: "云控执行反馈时间", timestamp: evidence.execution_feedback_at },
  ].filter((entry): entry is { label: string; timestamp: string } =>
    typeof entry.timestamp === "string" && Number.isFinite(parseBeijingTimestamp(entry.timestamp)),
  );
  const fields = [
    { label: "云会话 ID", value: evidence.client_session_id, wide: true },
    { label: "截图上传原因", value: evidence.screenshot_reason },
    { label: "截图文件 UUID", value: evidence.screenshot_file_uuid },
    { label: "截图大小", value: evidence.screenshot_bytes != null ? `${evidence.screenshot_bytes} B` : null },
    { label: "报文图片 UUID", value: evidence.request_file_uuid },
    { label: "回包类型", value: evidence.reply_message_type },
    { label: "回包任务 ID", value: evidence.reply_task_id },
    { label: "云控计划", value: evidence.execution_plan },
    { label: "云控动作", value: evidence.execution_actions?.join("、") },
    { label: "云控关联依据", value: evidence.execution_match && executionMatchLabels[evidence.execution_match] },
  ].filter(({ value }) => value);

  return (
    <div className="space-y-1.5" aria-label="SecPerf 云侧链路">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-xs font-medium text-muted-foreground">云侧链路</span>
        {evidence.session_status !== "matched" && (
          <Badge variant="secondary">{sessionLabels[evidence.session_status]}</Badge>
        )}
        <Badge variant={evidence.screenshot_status === "uploaded" ? "pass" : evidence.screenshot_status === "failed" ? "fail" : "secondary"}>
          {screenshotLabels[evidence.screenshot_status]}
        </Badge>
        <Badge variant={evidence.request_status === "sent_with_image" ? "pass" : "secondary"}>
          {evidence.wss_match === "time_window" ? "已匹配 WSS 写出（时间窗口）" : requestLabels[evidence.request_status]}
        </Badge>
        <Badge variant={evidence.reply_status === "received" ? "pass" : "secondary"}>
          {evidence.wss_output_status === "status_only" ? "仅收到任务状态"
            : evidence.reply_status === "received" ? "已收到云侧回包" : "未见云侧回包"}
        </Badge>
        <Badge variant={evidence.execution_status === "succeeded" ? "pass" : evidence.execution_status === "failed" ? "fail" : "secondary"}>
          {executionLabels[evidence.execution_status]}
        </Badge>
      </div>
      <details className="text-xs text-muted-foreground">
        <summary className="w-fit cursor-pointer rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
          查看日志证据{times.length > 0 && "（北京时间）"}
        </summary>
        {(fields.length > 0 || times.length > 0) && (
          <dl className="mt-2 grid gap-x-4 gap-y-2 rounded-md border bg-muted/30 p-2.5 sm:grid-cols-2">
            {times.map(({ label, timestamp }) => (
              <div key={label}>
                <dt>{label}</dt>
                <dd className="font-mono tabular-nums text-foreground"><time dateTime={timestamp}>{formatBeijingTime(timestamp, { milliseconds: true, preserveFraction: true })}</time></dd>
              </div>
            ))}
            {fields.map(({ label, value, wide }) => (
              <div key={label} className={wide ? "sm:col-span-2" : undefined}>
                <dt>{label}</dt>
                <dd className="break-all font-mono text-foreground">{value}</dd>
              </div>
            ))}
          </dl>
        )}
        <SecPerfRawLog evidence={evidence} />
      </details>
    </div>
  );
}
