import path from "node:path";
import fs from "node:fs";
import { createHash } from "node:crypto";
import { jobsRoot } from "./paths";
import { scoringStatus, type VoiceScoringSignal } from "./voice-scoring";
import type { DashboardMetric, DashboardMetrics } from "./evaluation-dashboard-types";
import { latencyStatistics } from "./latency-statistics";
import { voiceReportRows } from "./voice-report-csv";

export const voiceReports: Record<string,string> = {
  "turns.html":"quality/turns.html", "turns.csv":"quality/turns.csv", "ASR待复核.csv":"quality/ASR待复核.csv",
  "turn_results.csv":"turn_results.csv", "batch_results.csv":"batch_results.csv",
};
export function voiceAttempt(job: string, attempt: string) {
  return /^job_[0-9A-Za-z_-]+$/.test(job) && /^[1-9]\d{0,8}$/.test(attempt)
    ? path.join(jobsRoot(),job,"attempts",attempt) : null;
}
export function voiceCaseDir(dir: string, id: string) {
  return path.join(dir,"cases",createHash("sha256").update(id).digest("hex").slice(0,24));
}

const coverageLabels = {
  asr: "ASR 字符准确率", asr_first_ms: "ASR 首字时延", first_audio_ms: "端到端首音时延",
  text: "文本回复质量", mos: "TTS 播报 MOS", e2e_mos: "端到端 MOS",
};

export function readVoiceScoring(dir: string, signal?: VoiceScoringSignal) {
  const read = (name: string) => {
    try {
      return JSON.parse(fs.readFileSync(path.join(dir, "batch", name), "utf8"));
    } catch {
      return undefined;
    }
  };
  return scoringStatus(signal, read("quality/summary.json"),
    signal?.played == null ? read("summary.json")?.played_rounds : undefined);
}

export function readCoverage(dir: string) {
  try {
    const { coverage } = JSON.parse(fs.readFileSync(path.join(dir, "batch", "quality", "summary.json"), "utf8"));
    return Object.entries(coverageLabels).flatMap(([key, label]) => {
      const row = coverage?.[key];
      if (!row || ![row.total, row.scored, row.inferred].every(Number.isSafeInteger) || row.total <= 0) return [];
      return [{ label, total: row.total, scored: row.scored, inferred: row.inferred,
        unit: key === "e2e_mos" ? "场" : "轮", percent: (row.scored * 100 / row.total).toFixed(1) }];
    });
  } catch {
    return [];
  }
}

const timings = [
  { name: "asr_first_ms", label: "ASR 首字时延（ms）", key: "asrFirst" },
  { name: "first_audio_ms", label: "端到端首音时延（ms）", key: "firstAudio" },
] as const;
type TimingName = typeof timings[number]["name"];
type VoiceTimings = Record<TimingName, ReturnType<typeof latencyStatistics>>;
const legacyCache = new Map<string, { stamp: string; values: VoiceTimings }>();

// Old Agents publish the same raw timings in the CSV, but only averages in summary.json.
function legacyTimings(file: string): VoiceTimings | undefined {
  try {
    const stat = fs.statSync(file);
    const stamp = stat.mtimeMs + ":" + stat.size;
    const saved = legacyCache.get(file);
    if (saved?.stamp === stamp) return saved.values;
    const samples: Record<TimingName, number[]> = { asr_first_ms: [], first_audio_ms: [] };
    for (const {headers, row} of voiceReportRows(file)) {
      for (const {name, label} of timings) {
        const raw = row[headers.indexOf(label)]?.trim();
        if (raw) samples[name].push(Number(raw));
      }
    }
    const values = { asr_first_ms: latencyStatistics(samples.asr_first_ms),
      first_audio_ms: latencyStatistics(samples.first_audio_ms) };
    if (legacyCache.size >= 128) legacyCache.delete(legacyCache.keys().next().value!);
    legacyCache.set(file, {stamp, values});
    return values;
  } catch {
    return undefined;
  }
}

function percentiles(dir: string, report: Record<string, unknown>, name: TimingName) {
  const mean = report[name + "_mean"], count = report[name + "_count"];
  const p50 = report[name + "_p50"], p90 = report[name + "_p90"];
  if (typeof p50 === "number" && Number.isFinite(p50) && typeof p90 === "number" && Number.isFinite(p90)) {
    return {p50, p90};
  }
  if (typeof mean === "number" && typeof count === "number" && count > 0) {
    if (count === 1) return {p50: mean, p90: mean};
    const saved = legacyTimings(path.join(dir, "batch", "quality", "turns.csv"))?.[name];
    // The two files can arrive at different times during an active run.
    if (saved?.count === count && saved.mean != null && Math.abs(saved.mean - mean) < 1e-6) {
      return {p50: saved.p50, p90: saved.p90};
    }
  }
  return {p50: null, p90: null};
}

export function readDisplayMetrics(dir: string): [string, string, string?][] {
  try {
    const file = path.join(dir, "batch", "quality", "summary.json");
    const report = JSON.parse(fs.readFileSync(file, "utf8"));
    return Object.entries(report.display_metrics ?? {}).filter((row): row is [string, string] => typeof row[1] === "string")
      .map(([label, value]) => {
        const timing = timings.find(item => item.label === label);
        if (!timing) return [label, value];
        const {p50, p90} = percentiles(dir, report, timing.name);
        return [label, "平均 " + value, `P50 ${p50?.toFixed(1) ?? "—"} · P90 ${p90?.toFixed(1) ?? "—"}`];
      });
  } catch {
    return [];
  }
}

export function readDialogueDashboardMetrics(dir: string): DashboardMetrics {
  try {
    const file = path.join(dir, "batch", "quality", "summary.json");
    const report = JSON.parse(fs.readFileSync(file, "utf8"));
    const metrics: DashboardMetrics = {};
    function add(key: DashboardMetric, value: unknown, count: unknown, unit: string, evidence?: unknown) {
      if (typeof value !== "number" || !Number.isFinite(value) || typeof count !== "number" || !Number.isSafeInteger(count) || count <= 0) return;
      const inferred = typeof evidence === "number" && Number.isSafeInteger(evidence) && evidence > 0 && evidence <= count
        ? ` · 推定 ${evidence}` : "";
      metrics[key] = { value, samples: `${count} ${unit}${inferred}` };
    }

    // The per-language numeric summaries mix character and word error rates.
    // The display metric applies the existing character-based report definition to all languages.
    const display = report?.display_metrics?.["ASR 字符准确率"];
    const asr = typeof display === "string" ? /^(-?\d+(?:\.\d+)?)%（(\d+) 轮）$/.exec(display) : null;
    if (asr) add("asrAccuracy", Number(asr[1]), Number(asr[2]), "轮", report.coverage?.asr?.inferred);
    add("replyQuality", report?.text_mean, report?.text_status?.scored, "轮", report?.coverage?.text?.inferred);
    for (const {key, name} of timings) {
      add(key, report[name + "_mean"], report[name + "_count"], "轮", report.coverage?.[name]?.inferred);
      const sample = metrics[key];
      if (sample) Object.assign(sample, percentiles(dir, report, name));
    }
    add("ttsMos", report?.mos_mean, report?.mos_status?.scored, "轮", report?.coverage?.mos?.inferred);
    add("dialogueMos", report?.e2e_mos_mean, report?.e2e_mos_status?.scored, "场");
    return metrics;
  } catch {
    return {};
  }
}
