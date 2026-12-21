import fs from "node:fs";
import path from "node:path";
import { latencyStatistics } from "./latency-statistics";
import { voiceReportRows } from "./voice-report-csv";

type Stats = { count: number; mean: number | null; p50: number | null; p90: number | null };
export const segmentColumns = {
  tail_to_final_ms: "尾音至末次终稿(ms)",
  final_to_output_ms: "末次终稿至首播(ms)",
  output_to_audio_ms: "首播至首音(ms)",
  tail_to_output_ms: "尾音至首播(ms)",
  tail_to_audio_ms: "端到端首音时延（ms）",
} as const;
export type Segment = keyof typeof segmentColumns;
export type DialogueMetrics = {
  perMetric: boolean;
  planned: number;
  played: number;
  success: number;
  pending: number;
  notRun: number;
  threshold: number;
  reasons: Record<string, number>;
  empty: number;
  matches: number;
  truncated: number;
  asr: Stats;
  successAsr: Stats;
  asrFirst: Stats;
  audio: Stats;
  text: Stats;
  mos: Stats;
  session: Stats;
  segments: Record<Segment, Stats>;
  merged: boolean;
};

const number = (x: unknown) => (typeof x === "number" && Number.isFinite(x) ? x : null);
const count = (x: unknown) => (typeof x === "number" && Number.isSafeInteger(x) && x >= 0 ? x : 0);
function stat(n: unknown, value: unknown, p50?: unknown, p90?: unknown): Stats {
  return { count: count(n), mean: count(n) ? number(value) : null, p50: number(p50), p90: number(p90) };
}
function segments(calc: (k: Segment) => Stats) {
  return Object.fromEntries((Object.keys(segmentColumns) as Segment[]).map((k) => [k, calc(k)])) as DialogueMetrics["segments"];
}
export function parseDialogueMetrics(report: ReturnType<typeof JSON.parse>): DialogueMetrics | undefined {
  const q = report?.qa;
  if (!count(q?.planned) || q.success !== count(q.success) || q.success > q.planned) return;
  return {
    perMetric: report.metric_scope === "per_metric",
    planned: q.planned,
    success: q.success,
    played: count(q.played),
    pending: count(q.pending),
    notRun: count(q.not_run),
    threshold: number(q.threshold) ?? 80,
    merged: false,
    empty: count(q.empty_asr),
    matches: count(q.sentence_matches),
    truncated: count(q.suspected_truncations),
    reasons: Object.fromEntries(Object.entries(q.reasons ?? {}).filter((r): r is [string, number] => count(r[1]) > 0)),
    asr: stat(q.asr_count, q.asr_accuracy),
    successAsr: stat(q.asr_success_count, q.asr_success_accuracy),
    text: stat(report.text_status?.scored, report.text_mean),
    mos: stat(report.mos_status?.scored, report.mos_mean),
    session: stat(report.e2e_mos_status?.scored, report.e2e_mos_mean),
    asrFirst: stat(report.asr_first_ms_count, report.asr_first_ms_mean, report.asr_first_ms_p50, report.asr_first_ms_p90),
    audio: stat(report.first_audio_ms_count, report.first_audio_ms_mean, report.first_audio_ms_p50, report.first_audio_ms_p90),
    segments: segments((k) => {
      const s = report.latency_segments?.[k];
      return stat(s?.count, s?.mean, s?.p50, s?.p90);
    }),
  };
}

type Turn = Record<string, string>;
function values(rows: Turn[], key: string, nonnegative = false) {
  return latencyStatistics(rows.flatMap((r) => {
    if (!r[key]?.trim()) return [];
    const value = Number(r[key]);
    return nonnegative && value < 0 ? [] : [value];
  }));
}
function characters(rows: Turn[]) {
  let refs = 0,
    errors = 0,
    samples = 0;
  for (const row of rows) {
    if (!row["参考字符数"] || !row["字符错误数"]) continue;
    const n = Number(row["参考字符数"]),
      e = Number(row["字符错误数"]);
    if (count(n) > 0 && count(e) === e) {
      samples++;
      refs += n;
      errors += e;
    }
  }
  return stat(samples, refs ? 1 - errors / refs : null);
}

// A rerun may cover just one case. Replace individual (case, turn) rows;
// never average averages or count the repeated plan a second time.
function merge(first: DialogueMetrics, dirs: string[]): DialogueMetrics | undefined {
  const distinct = new Map<string, Turn>();
  const independent = new Set<Turn>();
  let running = false;
  for (const dir of dirs) {
    const file = path.join(dir, "turns.csv");
    if (!fs.existsSync(file)) return;
    const batch = JSON.parse(fs.readFileSync(path.join(dir, "summary.json"), "utf8"));
    if (parseDialogueMetrics(batch)?.threshold !== first.threshold) return;
    running = batch.state === "running";
    let records = 0;
    for (const { headers, row } of voiceReportRows(file)) {
      const fields: Turn = Object.fromEntries(headers.map((key, i) => [key, row[i] ?? ""]));
      if (!["成功", "失败", "待确认", "未执行"].includes(fields["问答结果"]) || row.length !== headers.length) return;
      records++;
      if (batch.metric_scope === "per_metric") independent.add(fields);
      distinct.set(JSON.stringify([row[0], Number(row[1])]), fields);
    }
    if (records !== batch.processed_rounds) return;
  }
  const rows = [...distinct.values()];
  if (rows.length > first.planned) return;
  const passed = rows.filter((r) => r["问答结果"] === "成功");
  const played = rows.filter((r) => r["正文已播放"] === "是");
  // Older agents only certified successful rows. Keep each latest row's own rules.
  const eligible = played.filter((r) => independent.has(r) || r["问答结果"] === "成功");
  const reasons = new Map<string, number>();
  for (const row of rows) {
    const reason = row["问答原因"];
    if (reason && row["问答结果"] !== "成功") reasons.set(reason, (reasons.get(reason) ?? 0) + 1);
  }
  const missing = running ? 0 : first.planned - rows.length;
  if (missing) reasons.set("未播放", (reasons.get("未播放") ?? 0) + missing);
  return {
    perMetric: rows.some((r) => independent.has(r)),
    planned: first.planned,
    threshold: first.threshold,
    merged: true,
    success: passed.length,
    played: played.length,
    notRun: reasons.get("未播放") ?? 0,
    pending: rows.filter((r) => r["问答结果"] === "待确认").length,
    reasons: Object.fromEntries(reasons),
    empty: reasons.get("空识别") ?? 0,
    matches: rows.filter((r) => r["字符错误数"] === "0" && Number(r["参考字符数"]) > 0).length,
    truncated: rows.filter((r) => r["疑似截断"] === "是").length,
    asr: characters(rows),
    successAsr: characters(passed),
    asrFirst: values(
      eligible.filter((r) => r["ASR文本事件"] !== "ASR_FINAL"),
      "ASR 首字时延（ms）", true,
    ),
    audio: values(eligible, segmentColumns.tail_to_audio_ms, true),
    text: values(eligible, "文本回复质量（百分制）"),
    mos: values(eligible, "TTS 播报 MOS（5 分制）"),
    session: values(rows, "端到端 MOS（每场一次，5 分制）"),
    segments: segments((k) => values(k === "tail_to_output_ms" || k === "tail_to_audio_ms" ? eligible : played,
      segmentColumns[k], k === "tail_to_audio_ms")),
  };
}

const cache = new Map<string, { stamp: string; result: DialogueMetrics | undefined }>();
function version(file: string) {
  const s = fs.statSync(file, { throwIfNoEntry: false });
  return s ? [s.ino, s.size, s.mtimeMs] : null;
}
export function readDialogueMetrics(attemptDir: string): DialogueMetrics | undefined {
  try {
    const n = Number(path.basename(attemptDir));
    const retries = Number.isSafeInteger(n) && n > 1 && path.basename(path.dirname(attemptDir)) === "attempts";
    const dirs: string[] = [],
      stamps = [];
    for (let i = 1; i <= (retries ? n : 1); i++) {
      const attempt = retries ? path.join(path.dirname(attemptDir), String(i)) : attemptDir;
      const dir = path.join(attempt, "batch", "quality");
      const summary = version(path.join(dir, "summary.json"));
      if (!summary) return;
      dirs.push(dir);
      stamps.push([summary, retries && version(path.join(dir, "turns.csv"))]);
    }
    const stamp = JSON.stringify(stamps);
    const saved = cache.get(attemptDir);
    if (saved?.stamp === stamp) return saved.result;
    const first = parseDialogueMetrics(JSON.parse(fs.readFileSync(path.join(dirs[0], "summary.json"), "utf8")));
    const result = first && (dirs.length === 1 ? first : merge(first, dirs));
    if (cache.size >= 256) cache.delete(cache.keys().next().value!);
    cache.set(attemptDir, { stamp, result });
    return result;
  } catch {
    // Missing or partially uploaded reports must not manufacture an overall success rate.
    return;
  }
}
