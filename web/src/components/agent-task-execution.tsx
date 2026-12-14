"use client";

import { useRef, useState } from "react";
import { isFinalAgentVerification, type AgentCandidate, type AgentCoverage, type AgentEvent, type AgentStepVerdict, type AgentTaskView } from "@/lib/agent-task-types";
import { ScreenshotPreview } from "@/components/screenshot-preview";
import { SecPerfCloudStatus, SecPerfRawLog } from "@/components/secperf-cloud-status";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { formatBeijingLog, formatBeijingTime } from "@/lib/beijing-time";
import { wssFirstOutputMs } from "@/lib/secperf-cloud-types";

const statusLabels: Record<AgentTaskView["status"], string> = {
  queued: "排队中",
  running: "执行中",
  succeeded: "已完成",
  interrupted: "已中断",
  error: "执行异常",
  cancelled: "已停止",
};

const clock = { date: false, milliseconds: true };

function duration(ms: number) {
  return ms < 1000 ? `${ms} 毫秒` : `${(ms / 1000).toFixed(2)} 秒`;
}

function phaseBadge(status: AgentTaskView["status"]) {
  if (status === "running") return "running";
  if (status === "succeeded") return "pass";
  if (status === "error" || status === "interrupted") return "fail";
  return "secondary";
}

export function AgentTaskStatusBadge({ status }: { status: AgentTaskView["status"] }) {
  return <Badge variant={phaseBadge(status)}>{statusLabels[status]}</Badge>;
}

type Attempt = { screenshot?: AgentEvent; verification?: AgentEvent };
type Step = {
  number: number;
  generated?: AgentEvent;
  dispatch?: AgentEvent;
  secperf?: AgentEvent;
  preparations: AgentEvent[];
  attempts: Map<number, Attempt>;
  errors: AgentEvent[];
};
type TimelineItem = { kind: "entry" | "discovery"; event: AgentEvent } | { kind: "step"; step: Step };
type ResultFilter = "all" | "passed" | "failed";

const resultFilterLabels: ReadonlyArray<[ResultFilter, string]> = [
  ["all", "全部"],
  ["passed", "成功"],
  ["failed", "失败"],
];

function finalVerification(step: Step): AgentEvent | undefined {
  const latest = Array.from(step.attempts.values()).at(-1)?.verification;
  // Historical records have no final marker and used up to four attempts.
  return isFinalAgentVerification(latest) ? latest : undefined;
}

function stepResult(step: Step): Exclude<ResultFilter, "all"> | undefined {
  const verification = finalVerification(step);
  if (step.errors.length || verification?.error || verification?.outcome === "failed" || verification?.outcome === "inconclusive") {
    return "failed";
  }
  return verification?.outcome === "passed" ? "passed" : undefined;
}

function buildTimeline(events: AgentEvent[]) {
  const steps = new Map<number, Step>();
  const items: TimelineItem[] = [];
  let startup: AgentEvent | undefined;
  let initial: AgentEvent | undefined;
  let result: AgentEvent | undefined;
  let coverage: AgentCoverage | undefined;
  let queue: AgentEvent | undefined;
  let model: AgentEvent | undefined;

  for (const item of events) {
    coverage = item.coverage ?? coverage;
    if (item.type === "result") {
      result = item;
      continue;
    }
    if (item.type === "queue") {
      queue = item;
      continue;
    }
    if (item.type === "model") {
      model = item;
      continue;
    }
    if (item.type === "entry" && item.phase === "initial") {
      startup = item;
      continue;
    }
    if (item.type === "entry" || item.type === "discovery") {
      const previous = items.at(-1);
      if (item.type === "entry" && item.outcome && previous?.kind === "entry"
          && !previous.event.outcome && previous.event.utterance === item.utterance) {
        previous.event = item;
      } else {
        items.push({ kind: item.type, event: item });
      }
      continue;
    }
    if (item.type === "screenshot" && item.step === 0) {
      initial = item;
      continue;
    }
    if (!item.step || item.step < 1) continue;
    let step = steps.get(item.step);
    if (!step) {
      step = { number: item.step, preparations: [], attempts: new Map(), errors: [] };
      steps.set(item.step, step);
      items.push({ kind: "step", step });
    }
    if (item.type === "step") step.generated = item;
    if (item.type === "dispatch") step.dispatch = item;
    if (item.type === "secperf") step.secperf = item;
    if (item.type === "verification_prep") step.preparations.push(item);
    if (item.type === "step_error") step.errors.push(item);
    if ((item.type === "screenshot" || item.type === "verification") && item.attempt) {
      const attempt = step.attempts.get(item.attempt) ?? {};
      attempt[item.type] = item;
      step.attempts.set(item.attempt, attempt);
    }
  }

  return { startup, initial, result, coverage, queue, model, items };
}

function Screenshot({ id, image, label }: { id: string; image: string; label: string }) {
  const url = `/api/agent-tasks/${encodeURIComponent(id)}/images/${encodeURIComponent(image)}`;
  return <ScreenshotPreview src={url} label={label} />;
}

function StepVerdictControl({ id, step, verdict, onSave }: {
  id: string;
  step: number;
  verdict?: AgentStepVerdict | null;
  onSave: (step: number, verdict: AgentStepVerdict | null) => void;
}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  async function save(next: AgentStepVerdict | null) {
    setSaving(true);
    setError("");
    try {
      const response = await fetch(`/api/agent-tasks/${encodeURIComponent(id)}/step-verdict`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ step, verdict: next }),
      });
      if (!response.ok) {
        const body = await response.json().catch(() => null) as { error?: string } | null;
        throw new Error(body?.error || "保存人工标记失败");
      }
      onSave(step, next);
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存人工标记失败");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="space-y-1">
      <select
        aria-label={`第 ${step} 步人工标记`}
        aria-busy={saving}
        className="h-8 max-w-full cursor-pointer rounded-md border border-input bg-card px-2 text-xs font-medium hover:border-primary/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-default disabled:opacity-50"
        value={verdict ?? ""}
        disabled={saving}
        onChange={({ target }) => {
          const value = target.value;
          void save(value === "passed" || value === "failed" ? value : null);
        }}
      >
        <option value="">{verdict ? "恢复自动判定" : "人工标记"}</option>
        <option value="passed">标记成功</option>
        <option value="failed">标记失败</option>
      </select>
      {error && <p role="alert" className="max-w-40 text-xs text-destructive">{error}</p>}
    </div>
  );
}

function StepLog({ id, step, running, verdict, onSave }: {
  id: string;
  step: Step;
  running: boolean;
  verdict?: AgentStepVerdict | null;
  onSave: (step: number, verdict: AgentStepVerdict | null) => void;
}) {
  const attempts = Array.from(step.attempts.entries());
  const verificationResult = finalVerification(step);
  const wssMs = step.secperf?.local_logs ? undefined : wssFirstOutputMs(step.secperf?.cloud);
  const hasError = Boolean(verificationResult?.error || step.errors.length);
  const canReview = Boolean(step.generated?.utterance && (verificationResult || step.errors.length || (!running && step.dispatch)));
  return (
    <li className="space-y-4 px-5 py-4 sm:px-6">
      <div className="space-y-2">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h3 className="min-w-0 [overflow-wrap:anywhere] text-base font-semibold">第 {step.number} 步 <span className="font-normal text-muted-foreground">·</span> {step.generated?.utterance}</h3>
          <div className="flex flex-wrap items-center gap-2">
            {verdict ? <Badge variant={verdict === "passed" ? "pass" : "fail"}>{verdict === "passed" ? "人工成功" : "人工失败"}</Badge> : (
              <>
                {verificationResult?.outcome === "passed" && <Badge variant="pass">验证通过</Badge>}
                {verificationResult?.outcome === "failed" && <Badge variant="fail">未达成</Badge>}
                {verificationResult?.outcome === "inconclusive" && !hasError && <Badge variant="secondary">证据不足</Badge>}
                {hasError && <Badge variant="fail">处理异常</Badge>}
              </>
            )}
            {canReview && <StepVerdictControl id={id} step={step.number} verdict={verdict} onSave={onSave} />}
          </div>
        </div>
        {step.generated?.expected && <p className="break-words text-sm text-muted-foreground">预期效果 · {step.generated.expected}</p>}
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs tabular-nums text-muted-foreground">
          {step.generated && <span>生成时间 <time dateTime={step.generated.at}>{formatBeijingTime(step.generated.at, clock)}</time></span>}
          {step.dispatch && <span>下发完成 <time dateTime={step.dispatch.at}>{formatBeijingTime(step.dispatch.at, clock)}</time></span>}
          {step.dispatch?.elapsedMs != null && <span>下发耗时 {duration(step.dispatch.elapsedMs)}</span>}
          {wssMs != null && <span>WSS 写出 → 首条业务输出 {wssMs} ms</span>}
          {verificationResult?.elapsedMs != null && <span>执行至验证完成 {duration(verificationResult.elapsedMs)}</span>}
        </div>
        {step.secperf?.cloud && <SecPerfCloudStatus evidence={step.secperf.cloud} />}
        {step.secperf?.local_logs && <SecPerfRawLog evidence={step.secperf.local_logs}
          label={step.secperf.cloud ? "查看端侧原始日志" : undefined} />}
        {step.secperf?.error && (
          <p className="break-words text-xs text-muted-foreground">SecPerf 读取失败 · {formatBeijingLog(step.secperf.error)}</p>
        )}
        {step.errors.map((error, index) => (
          <p key={index} className="[overflow-wrap:anywhere] text-sm text-destructive">{formatBeijingLog(error.error || error.reason || "处理异常")}</p>
        ))}
      </div>
      {step.generated?.image && (
        <div className="max-w-sm space-y-2">
          <h4 className="text-sm font-semibold">操作前截图</h4>
          <Screenshot id={id} image={step.generated.image} label={`第 ${step.number} 步操作前截图`} />
        </div>
      )}
      {step.preparations.map((preparation, index) => (
        <div key={index} className="space-y-1.5 rounded-lg border bg-accent/20 px-3 py-2.5">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <h4 className="text-sm font-semibold">{preparation.attempt ? `第 ${preparation.attempt} 次验证前操作` : "验证前操作"}</h4>
            <Badge variant={preparation.error ? "fail" : "secondary"}>
              {preparation.error ? "准备失败" : "已下发"}
            </Badge>
            <time dateTime={preparation.at} className="text-xs tabular-nums text-muted-foreground">
              {formatBeijingTime(preparation.at, clock)}
            </time>
          </div>
          {preparation.reason && <p className="text-sm [overflow-wrap:anywhere]">{formatBeijingLog(preparation.reason)}</p>}
          {preparation.utterance && <p className="text-xs text-muted-foreground [overflow-wrap:anywhere]">{preparation.utterance}</p>}
          {preparation.error && <p className="text-sm text-destructive [overflow-wrap:anywhere]">{formatBeijingLog(preparation.error)}</p>}
        </div>
      ))}
      {attempts.length > 0 ? (
        <ol aria-label={`第 ${step.number} 步验证截图`} className="grid min-w-0 gap-3 sm:grid-cols-2">
          {attempts.map(([number, { screenshot, verification }]) => {
            const shot = screenshot?.image ?? verification?.image;
            const outcome = verification?.outcome;
            const verdict = verification?.error ? "验证异常" : outcome === "passed" ? "达成" : outcome === "failed" ? "未达成" : "证据不足";
            return (
              <li key={number} className="min-w-0 space-y-2.5 rounded-lg border bg-accent/20 p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h4 className="text-sm font-semibold">第 {number} 次验证</h4>
                  <Badge variant={verification?.error || outcome === "failed" ? "fail" : outcome === "passed" ? "pass" : "secondary"}>
                    {verification ? verdict : running ? "评判中" : "验证未完成"}
                  </Badge>
                </div>
                {shot && <Screenshot id={id} image={shot} label={`第 ${step.number} 步第 ${number} 次验证截图`} />}
                <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs tabular-nums text-muted-foreground">
                  {screenshot && <span>截图时间 <time dateTime={screenshot.at}>{formatBeijingTime(screenshot.at, clock)}</time></span>}
                  {verification && <span>验证时间 <time dateTime={verification.at}>{formatBeijingTime(verification.at, clock)}</time></span>}
                  {verification?.elapsedMs != null && <span>执行至验证 {duration(verification.elapsedMs)}</span>}
                </div>
                {verification?.reason && <p className="[overflow-wrap:anywhere] text-sm text-muted-foreground">{formatBeijingLog(verification.reason)}</p>}
                {verification?.error && verification.error !== verification.reason && (
                  <p className="[overflow-wrap:anywhere] text-sm text-destructive">{formatBeijingLog(verification.error)}</p>
                )}
              </li>
            );
          })}
        </ol>
      ) : running ? <p className="text-sm text-muted-foreground">等待执行和截图</p> : null}
    </li>
  );
}

const coverageLabels: ReadonlyArray<[keyof AgentCoverage, string]> = [
  ["discovered", "发现操作"],
  ["executed", "已执行"],
  ["passed", "通过"],
  ["failed", "未达成"],
  ["inconclusive", "证据不足"],
  ["skipped", "跳过"],
];

function EntryLog({ id, event, duplicateImage }: { id: string; event: AgentEvent; duplicateImage?: string }) {
  const title = event.phase === "restore" ? "恢复评测范围" : "进入评测范围";
  return (
    <div className="space-y-2 rounded-lg border bg-accent/20 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">{title}</h3>
        {event.outcome === "failed" && <Badge variant="fail">未进入</Badge>}
        {event.outcome === "passed" && <Badge variant="pass">已就绪</Badge>}
      </div>
      {event.utterance && <p className="text-sm">入口语料 · {event.utterance}</p>}
      {event.reason && <p className="text-sm text-muted-foreground [overflow-wrap:anywhere]">{formatBeijingLog(event.reason)}</p>}
      <time dateTime={event.at} className="block text-xs tabular-nums text-muted-foreground">{formatBeijingTime(event.at, clock)}</time>
      {event.image && event.image !== duplicateImage && (
        <div className="max-w-sm"><Screenshot id={id} image={event.image} label={`${title}截图`} /></div>
      )}
    </div>
  );
}

const actionLabels: Record<AgentCandidate["action"], string> = {
  click: "点击",
  scroll: "滑动",
  reveal: "显示控件",
  media: "播放控制",
  search: "一句话搜索",
};

function DiscoveryLog({ id, event }: { id: string; event: AgentEvent }) {
  const candidates = event.candidates ?? [];
  return (
    <details className="rounded-lg border bg-accent/20">
      <summary className="cursor-pointer rounded-lg px-3 py-2.5 text-sm font-semibold focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
        发现 {candidates.length} 项可见操作
        {event.page && <span className="ml-2 font-normal text-muted-foreground">· {event.page}</span>}
        {!!event.warnings?.length && <span className="ml-2 text-xs font-normal text-destructive">{event.warnings.length} 项解析异常</span>}
        <time dateTime={event.at} className="ml-2 text-xs font-normal tabular-nums text-muted-foreground">{formatBeijingTime(event.at, clock)}</time>
      </summary>
      <div className="space-y-3 border-t p-3">
        {event.image && <div className="max-w-sm"><Screenshot id={id} image={event.image} label="控件识别截图" /></div>}
        {event.reason && <p className="text-sm text-muted-foreground [overflow-wrap:anywhere]">{formatBeijingLog(event.reason)}</p>}
        {event.warnings?.map((warning, index) => (
          <p key={index} className="text-sm text-destructive [overflow-wrap:anywhere]">{formatBeijingLog(warning)}</p>
        ))}
        {candidates.length > 0 && (
          <ul className="divide-y" aria-label="已识别操作">
            {candidates.map((candidate, index) => (
              <li key={index} className="space-y-1 py-2 first:pt-0 last:pb-0">
                <div className="flex flex-wrap items-center gap-1.5">
                  <p className="text-sm font-medium [overflow-wrap:anywhere]">{candidate.target} · {actionLabels[candidate.action]}</p>
                  {candidate.blockedReason && <Badge variant="secondary">跳过</Badge>}
                </div>
                <p className="text-sm [overflow-wrap:anywhere]">{candidate.utterance}</p>
                <p className="text-xs text-muted-foreground [overflow-wrap:anywhere]">{candidate.blockedReason || candidate.expected}</p>
              </li>
            ))}
          </ul>
        )}
      </div>
    </details>
  );
}

function QueueStatus({ queue, running }: { queue: AgentEvent; running: boolean }) {
  if (typeof queue.remaining !== "number") return null;
  return (
    <div role="status" aria-label="当前待测清单" className="space-y-1 border-t pt-2 text-xs text-muted-foreground">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 tabular-nums">
        <span className="font-medium text-foreground">待测 {queue.remaining} 项</span>
        {queue.deferred ? <span>延后滑动 {queue.deferred} 项</span> : null}
        {queue.page && <span className="min-w-0 truncate" title={queue.view ?? queue.page}>{queue.page}</span>}
      </div>
      {running && queue.nextTarget && <p className="truncate" title={queue.nextTarget}>当前目标 {queue.nextTarget}</p>}
    </div>
  );
}

const modelStageLabels: Record<NonNullable<AgentEvent["stage"]>, string> = {
  ready: "页面就绪检查",
  discovery: "可见操作识别",
  verification: "操作结果验证",
};

const modelStateLabels: Record<NonNullable<AgentEvent["state"]>, string> = {
  started: "进行中",
  retrying: "正在重试",
  finished: "已返回",
  failed: "失败",
};

function ModelStatus({ model, running, taskReason }: { model: AgentEvent; running: boolean; taskReason?: string }) {
  if (!model.stage || !model.state || (!running && model.state !== "failed")) return null;
  const stage = modelStageLabels[model.stage];
  const state = modelStateLabels[model.state];
  if (!stage || !state) return null;

  return (
    <div role="status" aria-label="视觉模型状态" className="space-y-1 border-t pt-2 text-xs text-muted-foreground">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 tabular-nums">
        <span className={model.state === "failed" ? "font-medium text-destructive" : "font-medium text-foreground"}>
          视觉模型 · {stage}{state}
        </span>
        {model.step && <span>第 {model.step} 步</span>}
        {typeof model.elapsedMs === "number" ? (
          <span>耗时 {duration(model.elapsedMs)}</span>
        ) : model.state === "started" ? (
          <span>开始 <time dateTime={model.at}>{formatBeijingTime(model.at, clock)}</time></span>
        ) : null}
      </div>
      {model.reason && model.reason !== taskReason && (
        <p className="[overflow-wrap:anywhere]">{formatBeijingLog(model.reason)}</p>
      )}
    </div>
  );
}

export function AgentTaskExecution({ job, loading = false, connectionError = "" }: {
  job: AgentTaskView | null;
  loading?: boolean;
  connectionError?: string;
}) {
  const [selection, setSelection] = useState<{ jobId: string; filter: ResultFilter }>();
  const [savedVerdicts, setSavedVerdicts] = useState<Record<string, Record<number, AgentStepVerdict | null>>>({});
  const executionBody = useRef<HTMLDivElement>(null);
  const filter = selection?.jobId === job?.id ? selection?.filter ?? "all" : "all";
  const running = job?.status === "running" || job?.status === "queued";
  const timeline = buildTimeline(job?.events ?? []);
  const verdicts = job ? { ...job.manualVerdicts, ...savedVerdicts[job.id] } : {};
  const coverage = timeline.coverage && { ...timeline.coverage };
  if (coverage) {
    for (const item of timeline.items) {
      if (item.kind !== "step" || item.step.number > coverage.executed) continue;
      const verdict = verdicts[item.step.number];
      if (!verdict) continue;
      const original = finalVerification(item.step)?.outcome;
      if (original === "passed" || original === "failed" || original === "inconclusive") {
        coverage[original] = Math.max(0, coverage[original] - 1);
      }
      coverage[verdict] += 1;
    }
  }
  const reason = job?.reason || timeline.result?.reason;
  const modelPending = timeline.model?.state === "started" || timeline.model?.state === "retrying";
  const items = filter === "all" ? timeline.items : timeline.items.filter(
    (item) => item.kind === "step" && (verdicts[item.step.number] ?? stepResult(item.step)) === filter,
  );

  function updateVerdict(step: number, verdict: AgentStepVerdict | null) {
    if (!job) return;
    // Keep the saved value visible if an earlier live poll finishes after the save.
    setSavedVerdicts((previous) => ({
      ...previous,
      [job.id]: { ...previous[job.id], [step]: verdict },
    }));
  }

  return (
    <Card className="flex min-h-0 flex-1 flex-col overflow-hidden">
      <CardHeader className="shrink-0 border-b p-4 sm:p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <CardTitle>执行记录</CardTitle>
          {job && (
            <div className="flex flex-wrap items-center gap-2">
              <div role="group" aria-label="语料结果筛选" className="flex gap-1">
                {resultFilterLabels.map(([key, label]) => (
                  <Button
                    key={key}
                    type="button"
                    size="sm"
                    variant={key === filter ? "secondary" : "ghost"}
                    aria-pressed={key === filter}
                    className="h-7 px-2 text-xs"
                    onClick={() => {
                      setSelection({ jobId: job.id, filter: key });
                      executionBody.current?.scrollTo({ top: 0 });
                    }}
                  >
                    {label}
                  </Button>
                ))}
              </div>
              <AgentTaskStatusBadge status={job.status} />
            </div>
          )}
        </div>
        {job && (
          <>
            <CardDescription className="whitespace-pre-wrap [overflow-wrap:anywhere]">{job.task} · {job.useTextInterface ? "ADB 文字" : "语音外放"}</CardDescription>
            <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs tabular-nums text-muted-foreground">
              {job.agentId && <span>现场设备 {job.agentId}</span>}
              <span>{job.status === "queued" ? "排队" : "开始"} <time dateTime={job.startedAt}>{formatBeijingTime(job.startedAt)}</time></span>
              {job.finishedAt && <span>结束 <time dateTime={job.finishedAt}>{formatBeijingTime(job.finishedAt)}</time></span>}
              {timeline.result?.elapsedMs != null && <span>总耗时 {duration(timeline.result.elapsedMs)}</span>}
            </div>
          </>
        )}
        {timeline.queue && <QueueStatus queue={timeline.queue} running={running} />}
        {timeline.model && <ModelStatus model={timeline.model} running={running} taskReason={reason} />}
      </CardHeader>
      <div
        ref={executionBody}
        role="region"
        aria-label="执行记录内容"
        tabIndex={0}
        className="min-h-0 flex-1 overflow-y-auto overscroll-y-contain [scrollbar-gutter:stable] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
      >
        {job?.goal && (
          <div className="space-y-1 border-b px-5 py-3 sm:px-6">
            <h3 className="text-sm font-semibold">任务目标</h3>
            <p className="whitespace-pre-wrap text-sm [overflow-wrap:anywhere]">{job.goal}</p>
          </div>
        )}
        <div aria-live="polite" className="space-y-1 border-b px-5 py-3 empty:hidden sm:px-6">
          {reason && <p className="text-sm [overflow-wrap:anywhere]">{formatBeijingLog(reason)}</p>}
          {connectionError && <p role="status" className="text-sm text-destructive">{connectionError}</p>}
        </div>
        {job ? (
          <>
            {coverage && (
              <dl aria-label="评测结果" className="grid grid-cols-2 gap-3 border-b px-5 py-4 min-[480px]:grid-cols-3 sm:px-6 lg:grid-cols-6">
                {coverageLabels.map(([field, label]) => (
                  <div key={field} className="space-y-1">
                    <dt className="text-xs text-muted-foreground">{label}</dt>
                    <dd className="text-lg font-semibold tabular-nums">{coverage[field]}</dd>
                  </div>
                ))}
              </dl>
            )}
            {filter === "all" && timeline.startup && <div className="border-b px-5 py-4 sm:px-6"><EntryLog id={job.id} event={timeline.startup} duplicateImage={timeline.initial?.image} /></div>}
            {filter === "all" && timeline.initial?.image && (
              <div className="space-y-2.5 border-b px-5 py-4 sm:px-6">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <h3 className="text-sm font-semibold">S50 初始截图</h3>
                  <time dateTime={timeline.initial.at} className="text-xs tabular-nums text-muted-foreground">{formatBeijingTime(timeline.initial.at, clock)}</time>
                </div>
                <div className="max-w-md"><Screenshot id={job.id} image={timeline.initial.image} label="S50 初始截图" /></div>
              </div>
            )}
            {items.length > 0 && (
              <ol aria-label="执行过程" className="divide-y">
                {items.map((item, index) => {
                  if (item.kind === "step") return (
                    <StepLog key={`${job.id}-step-${item.step.number}`} id={job.id} step={item.step} running={running}
                      verdict={verdicts[item.step.number]} onSave={updateVerdict} />
                  );
                  return (
                    <li key={`${item.kind}-${index}`} className="px-5 py-4 sm:px-6">
                      {item.kind === "entry" ? <EntryLog id={job.id} event={item.event} /> : <DiscoveryLog id={job.id} event={item.event} />}
                    </li>
                  );
                })}
              </ol>
            )}
            {filter !== "all" && items.length === 0 && <p className="px-5 py-4 text-sm text-muted-foreground sm:px-6">暂无符合筛选条件的语料</p>}
            {running && (!modelPending || job.stopRequested) && <p role="status" className="border-t px-5 py-4 text-sm text-muted-foreground sm:px-6">{job.stopRequested ? "正在停止任务…" : job.status === "queued" ? "等待现场 Agent 领取…" : timeline.initial ? "正在执行任务…" : "正在获取 S50 截图…"}</p>}
          </>
        ) : <CardContent className="pt-5"><p role="status" className="rounded-lg border border-dashed px-4 py-9 text-center text-sm text-muted-foreground">{loading ? "正在读取执行记录…" : "开始执行后会在这里显示语料、截图和耗时。"}</p></CardContent>}
      </div>
    </Card>
  );
}
