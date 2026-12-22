"use client";

import { Badge } from "@/components/ui/badge";
import { AudioLines, Timer, Waves } from "lucide-react";
import { CaseActualPaths, UtteranceVerdictBadge } from "@/components/case-execution-details";
import type { UtteranceVerdict } from "@/lib/job-case-status";
import { SecPerfCloudStatus, SecPerfRawLog } from "@/components/secperf-cloud-status";
import { formatBeijingLog, formatBeijingTime, parseBeijingTimestamp } from "@/lib/beijing-time";
import { controlWssLatency, type CloudSecperfEvidence, type SecPerfRawLogs } from "@/lib/secperf-cloud-types";
import { measuredPath } from "@/lib/secperf-path";

type AsrUtterance = {
  index?: number;
  spoken_text?: string;
  recognized_text?: string;
  passed?: boolean;
  reason?: string;
};

type LatencyUtterance = {
  index?: number;
  text?: string;
  status?: string;
  latency_sec?: number | null;
  action_frame?: string;
  actual_path?: "fast" | "medium" | "slow" | null;
  plan?: string;
  start_at?: string;
  end_event?: string;
  action_started_at?: string | null;
  action_ended_at?: string | null;
  playback_ended_at?: string | null;
  device_received_at?: string | null;
  device_received_event?: string | null;
  device_control_ms?: number | null;
  device_control_status?: string;
  end_to_end_control_ms?: number | null;
  end_to_end_control_status?: string;
  match_source?: string;
  asr_text?: string;
  error?: string;
  cloud?: CloudSecperfEvidence | null;
  local_logs?: SecPerfRawLogs;
};

type MosUtterance = {
  index?: number;
  status?: string;
  mos?: number | null;
  reason?: string;
};

type AsrSummary = {
  enabled?: boolean;
  total?: number;
  passed?: number;
  failed?: number;
  accuracy?: number | null;
  utterances?: AsrUtterance[];
};

type AsrTailUtterance = {
  index: number;
  text: string;
  asr_text: string | null;
  asr_text_length?: number;
  start_at: string | null;
  end_at: string | null;
  latency_ms: number | null;
  text_differs?: boolean;
  semantic?: { reason: string; source: string };
  status: "measured" | "final_before_start" | "no_final" | "ambiguous" | "invalid_clock" | "log_unavailable";
};

type LatencySummary = {
  schema_version?: number;
  input_mode?: "text" | "voice";
  device_control_start_event?: string;
  enabled?: boolean;
  mode?: string;
  start_event?: string;
  end_event?: string;
  total?: number;
  measured?: number;
  no_action?: number;
  mean_sec?: number | null;
  utterances?: LatencyUtterance[];
  asr_tail?: { utterances: AsrTailUtterance[] };
};

const latencyStatuses: Record<string, string> = {
  action_before_start: "动作早于起点",
  no_action_end: "未匹配到目标动作结束日志",
  no_trace: "未匹配到语料日志",
  no_ingress: "缺少 SDK 收指令日志",
  no_asr_final: "缺少可配对的 ASR 终稿",
  no_intent_start: "缺少意图处理开始日志",
  no_action: "未见目标动作",
  ambiguous_trace: "匹配到多条日志",
  log_unavailable: "日志读取失败",
  invalid_clock: "设备时间无效",
  skipped: "时延统计已关闭",
};

function displayLatencyTime(iso?: string | null) {
  if (!iso || !Number.isFinite(parseBeijingTimestamp(iso))) return "—";
  return (
    <time dateTime={iso} title={`${formatBeijingTime(iso, { milliseconds: true, preserveFraction: true })}（北京时间）`}>
      {formatBeijingTime(iso, { date: false, milliseconds: true })}
    </time>
  );
}

function displayAsrTranscript(row?: AsrTailUtterance) {
  if (row?.asr_text) return row.asr_text;
  return row?.asr_text_length ? `日志记录了文本长度 ${row.asr_text_length}` : "—";
}

const asrTailStatuses: Record<AsrTailUtterance["status"], string> = {
  measured: "",
  final_before_start: "终稿早于取时",
  no_final: "缺少可用 ASR 终稿",
  ambiguous: "ASR 终稿归属不明确",
  invalid_clock: "设备时间无效",
  log_unavailable: "ASR 日志读取失败",
};

function TranscriptResult({ row }: { row?: AsrTailUtterance }) {
  if (!row?.asr_text?.trim() || typeof row.text_differs !== "boolean") return null;
  return <>
    <Badge variant={row.text_differs ? "secondary" : "outline"}>
      {row.text_differs ? "转写与语料不同" : "转写与语料相同"}
    </Badge>
    {row.semantic && row.semantic.source !== "exact" && (
      <span className="text-xs text-muted-foreground">{row.semantic.reason}</span>
    )}
  </>;
}

function AsrTailPanel({ utterances }: { utterances: AsrTailUtterance[] }) {
  return (
    <section className="min-w-0 space-y-3 rounded-xl border bg-card p-4 shadow-sm sm:p-5">
      <h2 className="flex items-center gap-2 text-base font-semibold">
        <Timer className="size-4 text-primary" aria-hidden="true" />ASR 尾字时延
      </h2>
      <p className="text-xs text-muted-foreground">播放结束后读取 S50 时间，终点为本轮 ASR 终稿的设备时间。</p>
      <ul className="divide-y rounded-lg border">
        {utterances.map((row) => (
          <li key={row.index} className="space-y-1.5 px-3 py-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="min-w-0 break-words text-sm font-medium">第 {row.index} 句 · {row.text}</p>
              <span className="shrink-0 text-sm font-semibold tabular-nums">
                {row.latency_ms == null ? "—" : row.latency_ms + " ms"}
              </span>
            </div>
            <div className="flex flex-wrap items-baseline gap-2">
              <p className="min-w-0 whitespace-pre-wrap break-words text-sm">实际 ASR 转写 · {displayAsrTranscript(row)}</p>
              <TranscriptResult row={row} />
            </div>
            <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
              <span>起点 {displayLatencyTime(row.start_at)}</span>
              <span>终点 {displayLatencyTime(row.end_at)}</span>
              {asrTailStatuses[row.status] && <span>{asrTailStatuses[row.status]}</span>}
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
}

function LatencyValue({ label, value, status }: { label: string; value?: number | null; status?: string }) {
  return (
    <div className="rounded-lg bg-muted/50 px-3 py-2">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="font-semibold tabular-nums">{value == null ? "—" : `${value} ms`}</dd>
      {status && <dd className="text-xs text-muted-foreground">{status}</dd>}
    </div>
  );
}

function CloudLatencyValues({ row }: { row: LatencyUtterance }) {
  const { cloud } = row;
  const { ms, missingDevice } = controlWssLatency(row);
  const reason = missingDevice ? "缺少有效端侧操控时延，未计入统计"
    : cloud?.wss_output_status === "status_only" ? "仅收到任务状态"
    : cloud?.wss_output_status === "ambiguous_request" ? "同一会话有多次任务写出"
    : cloud?.wss_output_status === "ambiguous_window" ? "时间窗口内有多个候选或任务重叠"
    : cloud?.wss_output_status === "unmatched_request" ? "缺少可与本会话配对的 WSS 写出"
    : cloud?.wss_output_status === "no_output" ? "未收到业务输出" : "缺少可配对的日志";
  return (
    <>
      <LatencyValue
        label="WSS 写出 → 首条业务输出"
        value={ms}
        status={ms == null ? reason : cloud?.wss_match === "time_window" ? "按时间窗口配对" : undefined}
      />
      {cloud?.sdk_first_response_ms != null && (
        <LatencyValue label="SDK 写出 → 首响" value={cloud.sdk_first_response_ms} />
      )}
    </>
  );
}

function UtteranceLogLink({ url }: { url: string }) {
  return <a href={url} target="_blank" rel="noreferrer" className="inline-block text-xs text-primary underline underline-offset-2">查看该句完整日志</a>;
}

type VerdictProps = { utteranceVerdicts?: UtteranceVerdict[]; manual?: boolean };

function SecControlLatencyPanel({ latency, utteranceLogs, utteranceVerdicts, manual }:
  VerdictProps & { latency: LatencySummary; utteranceLogs: Record<number, string> }) {
  const voice = latency.input_mode === "voice";
  const fromIntent = latency.start_event === "text_intent_start";
  const fromAsrFinal = latency.device_control_start_event === "asr_final";
  const tailRows = new Map(latency.asr_tail?.utterances?.map((row) => [row.index, row]));
  return (
    <section className="min-w-0 space-y-3 rounded-xl border bg-card p-4 shadow-sm sm:p-5">
      <h2 className="flex items-center gap-2 text-base font-semibold">
        <Timer className="size-4 text-primary" aria-hidden="true" />秒控时延
      </h2>
      <ul className="divide-y rounded-lg border">
        {(latency.utterances ?? []).map((row, index) => {
          const step = row.index ?? index + 1;
          const verdict = utteranceVerdicts?.[step - 1];
          const tail = tailRows.get(step);
          const actualPath = measuredPath(row.actual_path, row.plan);
          const showWss = actualPath === "slow" && latency.enabled !== false;
          const fullLog = utteranceLogs[step];
          const endsAtStart = (row.end_event ?? latency.end_event) === "action_start";
          return (
            <li key={step} className="space-y-2 px-3 py-3 text-sm [overflow-wrap:anywhere]">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium">第 {step} 句 · {row.text}</span>
                <CaseActualPaths paths={actualPath ? [actualPath] : []} />
                {utteranceVerdicts && <UtteranceVerdictBadge verdict={verdict} manual={manual} />}
                {utteranceVerdicts && verdict !== "passed" && (
                  <span className="text-xs text-muted-foreground">不计入操控和 WSS 时延统计</span>
                )}
                {(row.match_source === "asr_window" || row.match_source === "asr_final_window") && (
                  <Badge variant="secondary">按时间窗口关联</Badge>
                )}
              </div>
              {voice && <div className="flex flex-wrap items-center gap-2">
                <span className="whitespace-pre-wrap">实际 ASR 转写 · {displayAsrTranscript(tail)}</span>
                <TranscriptResult row={tail} />
                {!tail?.asr_text && row.asr_text && <span className="text-xs text-muted-foreground">指令入口文本 · {row.asr_text}</span>}
              </div>}
              <dl className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,12rem),1fr))] gap-2">
                {voice && <LatencyValue label="ASR 尾字时延" value={tail?.latency_ms}
                  status={tail ? asrTailStatuses[tail.status] : undefined} />}
                <LatencyValue label="端侧操控时延" value={row.device_control_ms}
                  status={latencyStatuses[row.device_control_status ?? ""]} />
                {voice && <LatencyValue label="端到端操控时延" value={row.end_to_end_control_ms}
                  status={latencyStatuses[row.end_to_end_control_status ?? ""]} />}
                {showWss && <CloudLatencyValues row={row} />}
              </dl>
              <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground" aria-label="取点（北京时间）">
                {voice && <><span>播放结束取时 {displayLatencyTime(row.playback_ended_at)}</span>
                  <span>{fromAsrFinal ? "ASR 终稿 · 端侧起点" : "ASR 终稿"} {displayLatencyTime(tail?.end_at)}</span></>}
                {!fromAsrFinal && (fromIntent
                  ? <span title="SecPerf INTENT START">开始意图处理 {displayLatencyTime(row.start_at)}</span>
                  : <span title={row.device_received_event ?? undefined}>SDK 收到指令 {displayLatencyTime(row.device_received_at)}</span>)}
                {endsAtStart
                  ? <span title="SecPerf ACTION START">目标动作开始 {displayLatencyTime(row.action_started_at)}</span>
                  : <span title="SecPerf ACTION END">目标 API 返回 {displayLatencyTime(row.action_ended_at)}</span>}
              </div>
              {row.error && <p className="text-xs text-muted-foreground">{formatBeijingLog(row.error)}</p>}
              {fullLog && <UtteranceLogLink url={fullLog} />}
              {row.cloud && <SecPerfCloudStatus evidence={row.cloud} />}
              {!fullLog && row.local_logs && <SecPerfRawLog evidence={row.local_logs} label={row.cloud ? "查看端侧原始日志" : undefined} />}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

type MosSummary = {
  enabled?: boolean;
  total?: number;
  scored?: number;
  na?: number;
  mean_mos?: number | null;
  utterances?: MosUtterance[];
};

function pct(n: number | null | undefined): string {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
  return `${(Number(n) * 100).toFixed(1)}%`;
}

function Stat({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="min-w-0 rounded-lg border bg-muted/60 px-3 py-3">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="mt-0.5 text-lg font-semibold tabular-nums">{value}</div>
    </div>
  );
}

export function CaseMetricsPanels({
  utteranceVerdicts,
  manual,
  asr,
  latency,
  mos,
  asrFrames,
  mosAudios,
  utteranceLogs = {},
}: VerdictProps & {
  asr?: AsrSummary | null;
  latency?: LatencySummary | null;
  mos?: MosSummary | null;
  asrFrames?: { name: string; url: string }[];
  mosAudios?: { name: string; url: string }[];
  utteranceLogs?: Record<number, string>;
}) {
  const showAsr = asr && (asr.enabled !== false || (asr.total ?? 0) > 0);
  const showLat = latency && (latency.enabled !== false || (latency.total ?? 0) > 0);
  const fromSecperf = latency?.mode === "secperf";
  const startsBeforeBroadcast = latency?.start_event === "text_broadcast_start";
  const startsAfterBroadcast = latency?.start_event === "text_broadcast_return";
  const textBroadcast = startsBeforeBroadcast || startsAfterBroadcast;
  const startsAfterPlayback = latency?.start_event === "voice_playback_end";
  const endEvent = latency?.end_event ?? latency?.utterances?.find((row) => row.end_event)?.end_event;
  const latencyTarget = fromSecperf
    ? `${endEvent === "action_end" ? "目标动作接口调用结束" : "目标动作开始"}（北京时间）`
    : "画面首变";
  const latencyReference = textBroadcast
    ? `广播${startsBeforeBroadcast ? "发送前" : "返回后"}读取 S50 时间 → ${latencyTarget}`
    : fromSecperf && startsAfterPlayback ? `播放结束后读取 S50 时间 → ${latencyTarget}`
    : fromSecperf ? "S50 SecPerf · 北京时间" : "说完 → 画面首变（忽略底部文字）";
  const showMos = mos && (mos.enabled !== false || (mos.total ?? 0) > 0);
  const combinedLatency = latency?.schema_version === 2;
  const asrTail = startsAfterPlayback && !combinedLatency ? latency?.asr_tail?.utterances : undefined;
  if (!showAsr && !showLat && !showMos && !asrTail?.length) {
    return (
      <p className="rounded-xl border bg-card px-5 py-4 text-sm text-muted-foreground">
        暂无 ASR / 时延 / MOS 数据（可能未启用或用例尚未写完指标文件）。
      </p>
    );
  }

  return (
    <div className="min-w-0 space-y-5">
      {asrTail?.length ? <AsrTailPanel utterances={asrTail} /> : null}
      {showLat && combinedLatency && <SecControlLatencyPanel latency={latency} utteranceLogs={utteranceLogs}
        utteranceVerdicts={utteranceVerdicts} manual={manual} />}
      {showAsr ? (
        <section className="min-w-0 space-y-3 rounded-xl border bg-card p-4 shadow-sm sm:p-5">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 className="flex items-center gap-2 text-base font-semibold"><AudioLines className="size-4 text-primary" aria-hidden="true" />ASR 准确率</h2>
            <span className="text-xs text-muted-foreground">与 GUI 成功率互不影响</span>
          </div>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            <Stat label="准确率" value={pct(asr.accuracy)} />
            <Stat label="通过句" value={asr.passed ?? 0} />
            <Stat label="失败句" value={asr.failed ?? 0} />
            <Stat label="总句数" value={asr.total ?? 0} />
          </div>
          <ul className="divide-y">
            {(asr.utterances || []).map((u, i) => (
              <li key={i} className="px-1 py-2.5 text-sm [overflow-wrap:anywhere]">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-medium">第 {u.index ?? i + 1} 句</span>
                  {u.passed ? (
                    <Badge variant="pass">一致</Badge>
                  ) : (
                    <Badge variant="fail">不一致</Badge>
                  )}
                </div>
                <div className="mt-1 text-muted-foreground">
                  播报：{u.spoken_text || "—"}
                  <span className="mx-1.5 opacity-40">→</span>
                  识别：{u.recognized_text || "—"}
                </div>
                {u.reason ? <div className="mt-0.5 text-xs text-muted-foreground">{u.reason}</div> : null}
              </li>
            ))}
          </ul>
          {asrFrames && asrFrames.length > 0 ? (
            <div className="space-y-2">
              <p className="text-xs text-muted-foreground">ASR / 句后截屏（{asrFrames.length}）</p>
              <div className="flex gap-2 overflow-x-auto pb-1">
                {asrFrames.slice(0, 16).map((f) => (
                  // eslint-disable-next-line @next/next/no-img-element
                  <img
                    key={f.url}
                    src={f.url}
                    alt={f.name}
                    loading="lazy"
                    className="h-28 w-auto shrink-0 rounded border bg-black/5 object-contain"
                    title={f.name}
                  />
                ))}
              </div>
            </div>
          ) : null}
        </section>
      ) : null}

      {showLat && !combinedLatency ? (
        <section className="min-w-0 space-y-3 rounded-xl border bg-card p-4 shadow-sm sm:p-5">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 className="flex items-center gap-2 text-base font-semibold">
              <Timer className="size-4 text-primary" aria-hidden="true" />
              {fromSecperf ? "时延与实际执行类型" : textBroadcast ? "文字指令时延" : "端到端时延"}
            </h2>
            <span className="text-xs text-muted-foreground">
              {latencyReference}
            </span>
          </div>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            <Stat
              label="原始平均时延"
              value={
                latency.mean_sec === null || latency.mean_sec === undefined
                  ? "—"
                  : `${Number(latency.mean_sec).toFixed(fromSecperf ? 3 : 1)}s`
              }
            />
            <Stat label="已测到" value={latency.measured ?? 0} />
            <Stat label={fromSecperf ? "未见目标动作" : "无操控"} value={latency.no_action ?? 0} />
            <Stat label="总句数" value={latency.total ?? 0} />
          </div>
          <ul className="divide-y">
            {(latency.utterances || []).map((u, i) => (
              <li key={i} className="px-1 py-2.5 text-sm [overflow-wrap:anywhere]">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-medium">第 {u.index ?? i + 1} 句 {u.text || ""}</span>
                  {utteranceVerdicts && <UtteranceVerdictBadge verdict={utteranceVerdicts[(u.index ?? i + 1) - 1]} manual={manual} />}
                  {fromSecperf ? <CaseActualPaths paths={u.actual_path ? [u.actual_path] : []} /> : null}
                  {u.status === "measured" ? (
                    <Badge variant="pass">{u.latency_sec != null ? `${u.latency_sec}s` : "已测"}</Badge>
                  ) : u.status === "no_action" ? (
                    <Badge variant="secondary">{fromSecperf ? "未见目标动作" : "无操控"}</Badge>
                  ) : (
                    <Badge variant="secondary">
                      {latencyStatuses[u.status || ""] || u.status || "—"}
                      {u.latency_sec != null ? ` · ${u.latency_sec}s` : ""}
                    </Badge>
                  )}
                  {fromSecperf && u.match_source === "asr_window" ? (
                    <Badge variant="secondary">按时间窗口关联</Badge>
                  ) : null}
                </div>
                {fromSecperf ? (
                  <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs tabular-nums text-muted-foreground">
                    <span>起点 {displayLatencyTime(u.start_at)}</span>
                    <span>终点 {displayLatencyTime((u.end_event ?? latency.end_event) === "action_end" ? u.action_ended_at : u.action_started_at)}</span>
                    {u.error ? <span className="break-all">{formatBeijingLog(u.error)}</span> : null}
                  </div>
                ) : null}
                {fromSecperf && u.match_source === "asr_window" && u.asr_text ? (
                  <div className="mt-0.5 text-xs text-muted-foreground">日志转写 {u.asr_text}</div>
                ) : null}
                {fromSecperf && latency.enabled !== false && measuredPath(u.actual_path, u.plan) === "slow" &&
                  <dl className="mt-2"><CloudLatencyValues row={u} /></dl>}
                {u.cloud && <div className="mt-2"><SecPerfCloudStatus evidence={u.cloud} /></div>}
                {u.local_logs && <SecPerfRawLog evidence={u.local_logs} label={u.cloud ? "查看端侧原始日志" : undefined} />}
                {u.action_frame ? (
                  <div className="mt-0.5 text-xs text-muted-foreground">首变帧：{u.action_frame}</div>
                ) : null}
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {showMos ? (
        <section className="min-w-0 space-y-3 rounded-xl border bg-card p-4 shadow-sm sm:p-5">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 className="flex items-center gap-2 text-base font-semibold"><Waves className="size-4 text-primary" aria-hidden="true" />TTS MOS</h2>
            <span className="text-xs text-muted-foreground">主机麦 · 无回复记 N/A</span>
          </div>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            <Stat
              label="平均 MOS"
              value={
                mos.mean_mos === null || mos.mean_mos === undefined
                  ? "—"
                  : Number(mos.mean_mos).toFixed(1)
              }
            />
            <Stat label="已评分" value={mos.scored ?? 0} />
            <Stat label="N/A" value={mos.na ?? 0} />
            <Stat label="总句数" value={mos.total ?? 0} />
          </div>
          <ul className="divide-y">
            {(mos.utterances || []).map((u, i) => (
              <li key={i} className="px-1 py-2.5 text-sm [overflow-wrap:anywhere]">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-medium">第 {u.index ?? i + 1} 句</span>
                  {u.status === "scored" ? (
                    <Badge variant="pass">MOS {u.mos ?? "—"}</Badge>
                  ) : u.status === "no_speech" ? (
                    <Badge variant="secondary">N/A</Badge>
                  ) : (
                    <Badge variant="secondary">{u.status || "—"}</Badge>
                  )}
                </div>
                {u.reason ? <div className="mt-0.5 text-xs text-muted-foreground">{u.reason}</div> : null}
              </li>
            ))}
          </ul>
          {mosAudios && mosAudios.length > 0 ? (
            <div className="space-y-2">
              <p className="text-xs text-muted-foreground">MOS 录音</p>
              <ul className="space-y-2">
                {mosAudios.map((a) => (
                  <li key={a.url} className="flex flex-wrap items-center gap-3 text-sm">
                    <span className="text-muted-foreground">{a.name}</span>
                    <audio controls preload="none" src={a.url} className="h-8 max-w-full" />
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </section>
      ) : null}
    </div>
  );
}

/** Compact one-line chips for case lists. */
export function MetricsChips({
  metrics,
}: {
  metrics?: {
    asr_accuracy?: number | null;
    asr_passed?: number;
    asr_total?: number;
    latency_mean_sec?: number | null;
    latency_no_action?: number;
    actual_paths?: Array<"fast" | "medium" | "slow">;
    mos_mean?: number | null;
    mos_na?: number;
  } | null;
}) {
  if (!metrics) return null;
  const parts: string[] = [];
  if (metrics.asr_total != null && metrics.asr_total > 0) {
    parts.push(
      `ASR ${
        metrics.asr_accuracy != null
          ? `${(Number(metrics.asr_accuracy) * 100).toFixed(0)}%`
          : `${metrics.asr_passed ?? 0}/${metrics.asr_total}`
      }`
    );
  }
  if (metrics.latency_mean_sec != null) {
    parts.push(`原始时延 ${Number(metrics.latency_mean_sec).toFixed(metrics.actual_paths ? 3 : 1)}s`);
  } else if ((metrics.latency_no_action ?? 0) > 0) {
    parts.push(metrics.actual_paths ? "时延 未见目标动作" : "时延 无操控");
  }
  if (metrics.mos_mean != null) {
    parts.push(`MOS ${Number(metrics.mos_mean).toFixed(1)}`);
  } else if ((metrics.mos_na ?? 0) > 0) {
    parts.push("MOS N/A");
  }
  if (!parts.length) return null;
  return <span className="text-xs text-muted-foreground">{parts.join(" · ")}</span>;
}
