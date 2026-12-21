import { AudioLines, Camera, FileText, ListChecks, MessageSquareText } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Card } from "@/components/ui/card";
import { DialogueOverview, TurnTimeline } from "@/components/dialogue-overview";
import { readDialogueMetrics, segmentColumns } from "@/lib/dialogue-metrics";
import fs from "node:fs";
import path from "node:path";
import { DialogueKeyLog } from "./dialogue-key-log";
import { VoiceScoringProgress } from "./voice-scoring-progress";
import {
  readCoverage,
  readDisplayMetrics,
  readVoiceScoring,
  voiceAttempt,
  voiceCaseDir,
  voiceReports,
} from "@/lib/cloud-voice-reports";
import { readVoiceCase, turnMetricNames } from "@/lib/cloud-voice-turns";
import type { JobMeta } from "@/lib/jobs";

function attemptsFor(job: JobMeta) {
  const latest = job.remote?.attempt || 1;
  return Array.from({ length: latest }, (_, index) => {
    const attempt = latest - index;
    return { attempt, dir: voiceAttempt(job.id, String(attempt)), base: `/api/runs/${job.id}/voice/${attempt}/` };
  });
}

function MetricGrid({ values }: { values: [string, string | undefined, string?][] }) {
  return (
    <dl className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
      {values.map(([label, value, percentiles]) => (
        <div key={label} className="rounded border p-3">
          <dt className="text-sm text-muted-foreground">{label}</dt>
          <dd className="font-semibold tabular-nums">{value || "—"}</dd>
          {percentiles && <dd className="mt-1 text-sm tabular-nums text-muted-foreground">{percentiles}</dd>}
        </div>
      ))}
    </dl>
  );
}

export function CloudVoiceResults({ job }: { job: JobMeta }) {
  const attempts = attemptsFor(job);
  const latest = attempts[0];
  const overview = latest?.dir ? readDialogueMetrics(latest.dir) : undefined;
  return (
    <section className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-1">
        <h2 className="flex items-center gap-2 text-base font-semibold">
          <ListChecks className="size-4 text-primary" aria-hidden />
          主对话指标
        </h2>
        {overview && (
          <span className="text-xs text-muted-foreground">
            {overview.merged ? "已合并重跑 · 同一轮取最新结果 · " : ""}
            {overview.perMetric ? "各指标按有效样本统计，问答成功率单独计算" : "首字、首音、文本和外放 MOS 按问答成功轮统计"}
          </span>
        )}
      </div>
      {overview && <DialogueOverview metrics={overview} />}
      {attempts.map(({ attempt, dir, base }) => {
        if (!dir) return null;
        const files = Object.entries(voiceReports).filter(
          ([, file]) => file.startsWith("quality/") && fs.existsSync(path.join(dir, "batch", file)),
        );
        const metrics = overview ? [] : readDisplayMetrics(dir);
        const coverage = readCoverage(dir);
        const scoring = readVoiceScoring(dir, job.voiceScoringByAttempt?.[attempt]);
        return (
          <Card key={attempt} className="space-y-3 p-4">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <h3 className="text-sm font-semibold">第 {attempt} 次执行</h3>
              <VoiceScoringProgress status={scoring} />
            </div>
            {!overview &&
              (metrics.length > 0 ? (
                <>
                  <p className="text-xs text-muted-foreground">本批原始口径 · 未取得完整的任务级问答统计</p>
                  <MetricGrid values={metrics} />
                </>
              ) : (
                <p className="text-sm text-muted-foreground">等待主对话评分结果</p>
              ))}
            {coverage.length > 0 && (
              <details className="text-sm">
                <summary className="cursor-pointer">评分覆盖率与推定数量</summary>
                <p className="my-2 text-muted-foreground">分母按本批各项评分范围计算，端到端 MOS 按场统计。</p>
                <table className="w-full text-left tabular-nums">
                  <thead>
                    <tr>
                      <th>指标</th>
                      <th>有效 / 总数</th>
                      <th>覆盖率</th>
                      <th>其中推定</th>
                    </tr>
                  </thead>
                  <tbody>
                    {coverage.map((row) => (
                      <tr key={row.label} className="border-t">
                        <td className="py-1">{row.label}</td>
                        <td>
                          {row.scored} / {row.total} {row.unit}
                        </td>
                        <td>{row.percent}%</td>
                        <td>{row.inferred}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </details>
            )}
            <nav className="flex flex-wrap gap-4 text-sm">
              {files.map(([name]) => (
                <a
                  className="inline-flex items-center gap-1.5 text-primary hover:underline"
                  key={name}
                  href={base + encodeURIComponent(name)}
                  target="_blank"
                  rel="noreferrer"
                >
                  <FileText className="size-3.5" aria-hidden />
                  {name === "turns.html" ? "查看逐轮评分" : name}
                </a>
              ))}
            </nav>
          </Card>
        );
      })}
    </section>
  );
}

function videoWarning(directory: string): string | undefined {
  const file = path.join(directory, "capture-status.json");
  try {
    if (fs.statSync(file).size > 256 * 1024) return undefined;
    const status = JSON.parse(fs.readFileSync(file, "utf8"));
    if (status.status === "screen_failed")
      return "录屏失败：" + (typeof status.error === "string" ? status.error : "请查看 Agent 日志");
    if (status.size_bytes > 256 * 1024 * 1024) return "录屏超过单文件 256 MiB 上限，已保存在 Agent 本机。";
    if (status.status === "partial") return "部分轮次缺少可对齐的录音。";
  } catch {
    /* Older attempts have no video status. */
  }
}

export function CloudVoiceCaseResults({ job, caseId }: { job: JobMeta; caseId: string }) {
  const attempts = attemptsFor(job).flatMap(({ attempt, dir, base }) => {
    if (!dir) return [];
    const { turns, mos } = readVoiceCase(dir, caseId);
    const directory = voiceCaseDir(dir, caseId);
    const hasVideo = fs.existsSync(path.join(directory, "capture.mp4"));
    const warning = videoWarning(directory);
    return turns.length || hasVideo || warning ? [{ attempt, base, turns, mos, hasVideo, warning }] : [];
  });
  if (!attempts.length) return <p>暂无已回传的逐轮结果。</p>;
  return (
    <div className="space-y-6">
      {attempts.map(({ attempt, base, turns, mos, hasVideo, warning }) => (
        <section key={attempt} className="space-y-3">
          <header className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 className="text-lg font-semibold">第 {attempt} 次执行</h2>
            <p>
              端到端 MOS（整场，5 分制） <strong>{mos || "—"}</strong>
            </p>
          </header>
          {warning && <p className="text-sm text-muted-foreground">{warning}</p>}
          {hasVideo && (
            <Card>
              <details className="group p-4">
                <summary className="cursor-pointer text-sm font-semibold text-primary">
                  <Camera className="mx-2 inline size-4" aria-hidden />
                  查看整场录屏
                </summary>
                <video
                  className="mt-3 w-full max-w-3xl rounded-lg"
                  controls
                  preload="metadata"
                  aria-label="用例录屏"
                  src={base + "capture.mp4?" + new URLSearchParams({ case: caseId })}
                />
              </details>
            </Card>
          )}
          {turns.map((turn) => {
            const verdict = turn.score?.["问答结果"];
            const reason = turn.score?.["问答原因"];
            const finalProxy = turn.score?.["ASR文本事件"] === "ASR_FINAL";
            return (
              <Card key={turn.n} id={`attempt-${attempt}-turn-${turn.n}`} className="scroll-mt-20 space-y-4 p-4 sm:p-5">
                <header className="flex flex-wrap items-center gap-2">
                  <h3 className="flex items-center gap-2 font-semibold">
                    <MessageSquareText className="size-4 text-primary" aria-hidden />第 {turn.n} 轮
                  </h3>
                  {verdict && (
                    <Badge variant={verdict === "成功" ? "pass" : verdict === "失败" ? "fail" : "secondary"}>问答{verdict}</Badge>
                  )}
                  <span className="text-sm text-muted-foreground">{reason || turn.status}</span>
                  {turn.score?.["疑似截断"] === "是" && <Badge variant="running">疑似截断</Badge>}
                </header>
                <dl className="grid gap-x-4 gap-y-2 text-sm sm:grid-cols-[auto_1fr]">
                  <dt>参考问句</dt>
                  <dd className="whitespace-pre-wrap break-words">{turn.question || "暂无问句"}</dd>
                  <dt>ASR 识别文本</dt>
                  <dd className="whitespace-pre-wrap break-words">{turn.capturedAsr || turn.scoredAsr || "未取得识别文本"}</dd>
                  {turn.scoredAsr && turn.capturedAsr && turn.scoredAsr !== turn.capturedAsr && (
                    <>
                      <dt>ASR 评分原文</dt>
                      <dd className="whitespace-pre-wrap break-words">{turn.scoredAsr}</dd>
                    </>
                  )}
                  {turn.score?.["ASR 中间文本（未评分）"] && (
                    <>
                      <dt>ASR 中间文本（未评分）</dt>
                      <dd>{turn.score["ASR 中间文本（未评分）"]}</dd>
                    </>
                  )}
                  <dt>S50 回复</dt>
                  <dd className="whitespace-pre-wrap break-words">
                    {turn.inferredCaption && (
                      <Badge variant="running" className="mr-2">
                        推定字幕
                      </Badge>
                    )}
                    {turn.interruptedCaption && (
                      <Badge variant="running" className="mr-2">
                        中断时字幕 · 仅复核
                      </Badge>
                    )}
                    {turn.reply || turn.interruptedCaption || "未取得可归属的回复文本"}
                  </dd>
                  {turn.captions && (
                    <>
                      <dt>S50 窗口内最终字幕（归属待确认）</dt>
                      <dd className="whitespace-pre-wrap break-words">{turn.captions}</dd>
                    </>
                  )}
                </dl>
                <dl className="grid grid-cols-2 gap-px overflow-hidden rounded-lg border bg-border/70 text-sm sm:grid-cols-6">
                  {turnMetricNames.map((key, i) => i === 2 ? (
                    <div key={key} className="col-span-2 bg-card px-3 py-2.5">
                      <dt className="text-xs text-muted-foreground">端到端首音时延 (ms)</dt>
                      <dd className="mt-1 flex flex-wrap gap-x-4 font-semibold tabular-nums">
                        <span><span className="text-xs font-normal text-muted-foreground">设备首播 </span>{turn.score?.[segmentColumns.tail_to_output_ms] || "—"}</span>
                        <span><span className="text-xs font-normal text-muted-foreground">录音首音 </span>{turn.score?.[key] || "—"}</span>
                      </dd>
                    </div>
                  ) : (
                    <div key={key} className="bg-card px-3 py-2.5">
                      <dt className="text-xs text-muted-foreground">
                        {
                          [
                            "ASR 准确率",
                            finalProxy ? "仅终稿 (ms)" : "ASR 首字 (ms)",
                            "录音首音 (ms)",
                            "文本质量 / 100",
                            "外放 MOS / 5",
                          ][i]
                        }
                      </dt>
                      <dd className="mt-1 font-semibold tabular-nums">{turn.score?.[key] || "—"}</dd>
                    </div>
                  ))}
                </dl>
                {finalProxy && <p className="text-xs text-muted-foreground">本轮仅记录到终稿，未计入首字时延。</p>}
                {turn.score && <TurnTimeline score={turn.score} />}
                <div className="space-y-1">
                  <h4 className="flex items-center gap-1.5 text-sm font-medium">
                    <AudioLines className="size-4 text-primary" aria-hidden />
                    本轮录音
                  </h4>
                  {turn.audio !== undefined ? (
                    <audio
                      className="w-full"
                      controls
                      preload={turn.n === 1 && attempt === attempts[0].attempt ? "metadata" : "none"}
                      aria-label={`第 ${turn.n} 轮录音`}
                      src={base + "microphone.wav?" + new URLSearchParams({ case: caseId, turn: turn.audio })}
                    />
                  ) : (
                    <p className="text-sm text-muted-foreground">暂无本轮录音</p>
                  )}
                </div>
                <DialogueKeyLog log={turn.log} question={turn.question} input={turn.capturedAsr ?? turn.scoredAsr}
                  output={turn.reply || turn.interruptedCaption} inferred={turn.inferredCaption}
                  interrupted={Boolean(turn.interruptedCaption)} context={`${job.id} · 用例 ${caseId} · 第 ${attempt} 次执行 · 第 ${turn.n} 轮`} />
                <details className="space-y-2 border-t pt-3 text-sm">
                  <summary className="cursor-pointer font-medium">执行与评分依据</summary>
                  <div className="flex flex-wrap gap-2 text-xs">
                    {["问句标注来源", "ASR文本事件", "ASR 归属", "回复归属", "首音定位", "播报切分"].map((key) => {
                      const basis = turn.score?.[key];
                      return basis ? (
                        <span
                          key={key}
                          className={
                            basis.includes("推定") ? "rounded border border-amber-500 px-2 py-1" : "rounded border px-2 py-1"
                          }
                        >
                          {key} · {basis}
                        </span>
                      ) : null;
                    })}
                  </div>
                  {turn.note && <p className="break-words text-xs leading-relaxed text-muted-foreground">{turn.note}</p>}
                </details>
              </Card>
            );
          })}
        </section>
      ))}
    </div>
  );
}
