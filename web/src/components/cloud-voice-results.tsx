import fs from "node:fs";
import path from "node:path";
import { VoiceScoringProgress } from "./voice-scoring-progress";
import { readCoverage, readDisplayMetrics, readVoiceScoring, voiceAttempt, voiceCaseDir, voiceReports } from "@/lib/cloud-voice-reports";
import { readVoiceCase, turnMetricNames } from "@/lib/cloud-voice-turns";
import type { JobMeta } from "@/lib/jobs";

function attemptsFor(job: JobMeta) {
  const latest = job.remote?.attempt || 1;
  return Array.from({length: latest}, (_, index) => {
    const attempt = latest - index;
    return {attempt, dir: voiceAttempt(job.id, String(attempt)), base: `/api/runs/${job.id}/voice/${attempt}/`};
  });
}

function MetricGrid({values}: {values: [string, string | undefined, string?][]}) {
  return <dl className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
    {values.map(([label, value, percentiles]) => <div key={label} className="rounded border p-3">
      <dt className="text-sm text-muted-foreground">{label}</dt>
      <dd className="font-semibold tabular-nums">{value || "—"}</dd>
      {percentiles && <dd className="mt-1 text-sm tabular-nums text-muted-foreground">{percentiles}</dd>}
    </div>)}
  </dl>;
}

export function CloudVoiceResults({job}: {job: JobMeta}) {
  return <section className="space-y-3"><h2 className="text-xl font-semibold">主对话指标</h2>
    {attemptsFor(job).map(({attempt, dir, base}) => {
      if (!dir) return null;
      const files = Object.entries(voiceReports).filter(([, file]) =>
        file.startsWith("quality/") && fs.existsSync(path.join(dir, "batch", file)));
      const metrics = readDisplayMetrics(dir);
      const coverage = readCoverage(dir);
      const scoring = readVoiceScoring(dir, job.voiceScoringByAttempt?.[attempt]);
      return <article key={attempt} className="space-y-3 rounded border p-4">
        <h3 className="font-semibold">第 {attempt} 次执行</h3>
        <VoiceScoringProgress status={scoring} />
        {metrics.length > 0 ? <MetricGrid values={metrics}/> : <p>暂无已回传的汇总指标</p>}
        {coverage.length > 0 && <details className="text-sm">
          <summary className="cursor-pointer">评分覆盖率与推定数量</summary>
          <p className="my-2 text-muted-foreground">按已处理的播放轮次统计，端到端 MOS 按场统计。推定结果计入均值，ASR 中间文本不计分。</p>
          <table className="w-full text-left tabular-nums"><thead><tr>
            <th>指标</th><th>有效 / 总数</th><th>覆盖率</th><th>其中推定</th>
          </tr></thead><tbody>{coverage.map(row => <tr key={row.label} className="border-t">
            <td className="py-1">{row.label}</td><td>{row.scored} / {row.total} {row.unit}</td>
            <td>{row.percent}%</td><td>{row.inferred}</td>
          </tr>)}</tbody></table>
        </details>}
        <nav className="flex flex-wrap gap-3 text-sm">{files.map(([name]) =>
          <a className="underline" key={name} href={base + encodeURIComponent(name)} target="_blank" rel="noreferrer">
            {name === "turns.html" ? "查看逐轮评分" : name}
          </a>)}</nav>
      </article>;
    })}
  </section>;
}

function videoWarning(directory: string): string | undefined {
  const file = path.join(directory, "capture-status.json");
  try {
    if (fs.statSync(file).size > 256 * 1024) return undefined;
    const status = JSON.parse(fs.readFileSync(file, "utf8"));
    if (status.status === "screen_failed") return "录屏失败：" + (typeof status.error === "string" ? status.error : "请查看 Agent 日志");
    if (status.size_bytes > 256 * 1024 * 1024) return "录屏超过单文件 256 MiB 上限，已保存在 Agent 本机。";
    if (status.status === "partial") return "部分轮次缺少可对齐的录音。";
  } catch { /* Older attempts have no video status. */ }
}

export function CloudVoiceCaseResults({job, caseId}: {job: JobMeta; caseId: string}) {
  const attempts = attemptsFor(job).flatMap(({attempt, dir, base}) => {
    if (!dir) return [];
    const {turns, mos} = readVoiceCase(dir, caseId);
    const directory = voiceCaseDir(dir, caseId);
    const hasVideo = fs.existsSync(path.join(directory, "capture.mp4"));
    const warning = videoWarning(directory);
    return turns.length || hasVideo || warning ? [{attempt, base, turns, mos, hasVideo, warning}] : [];
  });
  if (!attempts.length) return <p>暂无已回传的逐轮结果。</p>;
  return <div className="space-y-6">{attempts.map(({attempt, base, turns, mos, hasVideo, warning}) =>
    <section key={attempt} className="space-y-3">
      <header className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-lg font-semibold">第 {attempt} 次执行</h2>
        <p>端到端 MOS（整场，5 分制） <strong>{mos || "—"}</strong></p>
      </header>
      {warning && <p className="text-sm text-muted-foreground">{warning}</p>}
      {hasVideo && <div className="space-y-1"><h3 className="font-semibold">用例录屏</h3>
        <video className="w-full max-w-3xl" controls preload="metadata" aria-label="用例录屏"
          src={base + "capture.mp4?" + new URLSearchParams({case:caseId})}/></div>}
      {turns.map(turn => <article key={turn.n} className="space-y-4 rounded border p-4">
        <header className="flex flex-wrap items-baseline gap-3"><h3 className="font-semibold">第 {turn.n} 轮</h3>
          {turn.status && <span className="text-sm text-muted-foreground">{turn.status}</span>}
        </header>
        <dl className="grid gap-x-4 gap-y-2 text-sm sm:grid-cols-[auto_1fr]">
          <dt>参考问句</dt><dd className="whitespace-pre-wrap break-words">{turn.question || "暂无问句"}</dd>
          <dt>ASR 识别文本</dt><dd className="whitespace-pre-wrap break-words">{turn.capturedAsr || turn.scoredAsr || "未取得识别文本"}</dd>
          {turn.scoredAsr && turn.capturedAsr && turn.scoredAsr !== turn.capturedAsr && <>
            <dt>ASR 评分原文</dt><dd className="whitespace-pre-wrap break-words">{turn.scoredAsr}</dd>
          </>}
          {turn.score?.["ASR 中间文本（未评分）"] && <>
            <dt>ASR 中间文本（未评分）</dt><dd>{turn.score["ASR 中间文本（未评分）"]}</dd>
          </>}
          <dt>S50 回复</dt><dd className="whitespace-pre-wrap break-words">{turn.reply || "未取得可归属的回复文本"}</dd>
          {turn.captions && <><dt>S50 窗口内最终字幕（归属待确认）</dt><dd className="whitespace-pre-wrap break-words">{turn.captions}</dd></>}
        </dl>
        <div className="flex flex-wrap gap-2 text-xs">
          {["ASR 归属", "回复归属", "首音定位", "播报切分"].map(key => {
            const basis = turn.score?.[key];
            return basis ? <span key={key} className={basis.includes("推定")
              ? "rounded border border-amber-500 px-2 py-1" : "rounded border px-2 py-1"}>{key} · {basis}</span> : null;
          })}
        </div>
        <MetricGrid values={turnMetricNames.map(label => [label, turn.score?.[label]])}/>
        {turn.note && <p className="text-sm text-muted-foreground">{turn.note}</p>}
        <div className="space-y-1"><h4 className="text-sm font-medium">本轮录音</h4>
          {turn.audio !== undefined ? <audio className="w-full" controls preload="none" aria-label={`第 ${turn.n} 轮录音`}
            src={base + "microphone.wav?" + new URLSearchParams({case: caseId, turn: turn.audio})}/> :
            <p className="text-sm text-muted-foreground">暂无本轮录音</p>}
        </div>
      </article>)}
    </section>)}</div>;
}
