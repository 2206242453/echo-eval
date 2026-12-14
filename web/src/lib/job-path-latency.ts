import { readFile } from "node:fs/promises";
import path from "node:path";
import type { JobMeta } from "./jobs";
import { completedMetricKey, readJobMetric, saveJobMetric } from "./job-metric-snapshots";
import { measuredPath, type MeasuredPath } from "./secperf-path";
import { wssFirstOutputMs, type CloudSecperfEvidence } from "./secperf-cloud-types";

type LatencyMetric = { count: number; meanMs: number | null };
export type JobPathLatency = Record<MeasuredPath, LatencyMetric>;
type ControlSeries = "deviceVoice" | "deviceText" | "endToEnd";
type ControlEndEvent = "action_start" | "action_end";
export type JobLatency = JobPathLatency & {
  asrTail: LatencyMetric;
  asrTailByPath: JobPathLatency;
  wssFirstOutput: LatencyMetric & { statusOnlyCount: number };
  control: Record<ControlSeries, JobPathLatency>;
  controlEndEvent: ControlEndEvent | null;
  legacyPaths: JobPathLatency;
};

type StepKey = { index?: number };
type Latency = StepKey & {
  cloud?: CloudSecperfEvidence;
  actual_path?: MeasuredPath | "medium" | null;
  plan?: string;
  mode?: string;
  start_event?: string;
  end_event?: string;
  status?: string;
  start_at?: string;
  action_started_at?: string | null;
  action_ended_at?: string | null;
  start_offset_sec?: number;
  latency_start_offset_sec?: number;
  play_end_offset_sec?: number;
  action_offset_sec?: number;
  device_control_ms?: number | null;
  device_control_status?: string;
  end_to_end_control_ms?: number | null;
  end_to_end_control_status?: string;
};
type TimelineStep = StepKey & {
  latency?: Latency;
  broadcast_started_at?: string;
  latency_started_at?: string;
  play_ended_at?: string;
  latency_start_offset_sec?: number;
  play_end_offset_sec?: number;
};
type LatencySummary = {
  mode?: string; start_event?: string; end_event?: string; enabled?: boolean; utterances?: Latency[];
  schema_version?: number; input_mode?: "text" | "voice";
  device_control_start_event?: string;
  asr_tail?: { utterances?: (StepKey & { status?: string; latency_ms?: number | null })[] };
};
type Sample = { actualPath: MeasuredPath; milliseconds: number };
type ControlSample = Sample & { series: ControlSeries };

const pending = new Map<string, Promise<JobLatency>>();

async function readJson<T>(dir: string, filename: string): Promise<T | undefined> {
  try {
    return JSON.parse(await readFile(path.join(dir, filename), "utf8")) as T;
  } catch {
    return undefined;
  }
}

function indexed<T extends StepKey>(steps?: T[]): Map<number, T> {
  const map = new Map<number, T>();
  if (Array.isArray(steps)) {
    steps.forEach((step, position) => {
      if (step && typeof step === "object") map.set(step.index ?? position + 1, step);
    });
  }
  return map;
}

function timestamp(value: unknown): { epochMs: number; fractionUs: number } | undefined {
  if (typeof value !== "string") return undefined;
  const match = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})?$/.exec(value.trim());
  if (!match) return undefined;
  // Parse the whole seconds and fractional microseconds separately to avoid
  // dropping the device-clock precision in Date.parse's millisecond result.
  const epochMs = Date.parse(`${match[1]}T${match[2]}${match[4] ?? "Z"}`);
  if (!Number.isFinite(epochMs)) return undefined;
  return { epochMs, fractionUs: Number((match[3] ?? "").slice(0, 6).padEnd(6, "0")) };
}

function latencyMilliseconds(row: Latency, step: TimelineStep | undefined, summary: LatencySummary | undefined): number | undefined {
  const recorded = step?.latency;
  const status = row.status ?? recorded?.status;
  if (status && status !== "measured" && status !== "action_before_start") return undefined;

  const startEvent = row.start_event ?? recorded?.start_event ?? summary?.start_event;
  const broadcastStart = startEvent === "text_broadcast_start" ? timestamp(step?.broadcast_started_at) : undefined;
  const start = timestamp(row.start_at) ?? timestamp(recorded?.start_at) ?? broadcastStart
    ?? timestamp(step?.latency_started_at) ?? timestamp(step?.play_ended_at);
  const endEvent = row.end_event ?? recorded?.end_event ?? summary?.end_event;
  const end = endEvent === "action_end"
    ? timestamp(row.action_ended_at) ?? timestamp(recorded?.action_ended_at)
    : timestamp(row.action_started_at) ?? timestamp(recorded?.action_started_at);
  if (start && end) {
    return end.epochMs - start.epochMs + (end.fractionUs - start.fractionUs) / 1000;
  }

  // Older offline measurements used offsets on the same recording clock.
  if (status !== "measured" || (row.mode ?? recorded?.mode ?? summary?.mode) !== "offline_video") return undefined;
  const startOffset = row.start_offset_sec ?? row.latency_start_offset_sec ?? row.play_end_offset_sec
    ?? recorded?.start_offset_sec ?? recorded?.latency_start_offset_sec ?? recorded?.play_end_offset_sec
    ?? step?.latency_start_offset_sec ?? step?.play_end_offset_sec;
  const endOffset = row.action_offset_sec ?? recorded?.action_offset_sec;
  return typeof startOffset === "number" && Number.isFinite(startOffset)
    && typeof endOffset === "number" && Number.isFinite(endOffset)
    ? Math.round((endOffset - startOffset) * 1_000_000) / 1000
    : undefined;
}

async function readSamples(dir: string) {
  const [timeline, savedSummary] = await Promise.all([
    readJson<{ steps?: TimelineStep[] }>(dir, "timeline.json"),
    readJson<LatencySummary>(dir, "latency_summary.json"),
  ]);
  const summary = savedSummary ?? (await readJson<{ latency?: LatencySummary }>(dir, "run_meta.json"))?.latency;
  const asrTail = new Map<number, number>();
  const hasControlSchema = summary?.schema_version === 2;
  const voice = hasControlSchema ? summary?.input_mode === "voice" : summary?.start_event === "voice_playback_end";
  const versioned = hasControlSchema && (voice || summary?.start_event === "text_intent_start");
  const controlEndEvent: ControlEndEvent | null = !versioned ? null
    : summary?.end_event === "action_start" ? "action_start" : "action_end";
  if (voice) {
    for (const [index, row] of indexed(summary?.asr_tail?.utterances)) {
      const value = row?.latency_ms;
      if ((row?.status === "measured" || row?.status === "final_before_start") &&
          typeof value === "number" && Number.isFinite(value)) asrTail.set(index, value);
    }
  }
  const asrTailByPath: Sample[] = [];
  const paths: Sample[] = [];
  const control: ControlSample[] = [];
  const wss = { sum: 0, count: 0, statusOnlyCount: 0 };

  const timelineSteps = indexed(timeline?.steps);
  const summarySteps = indexed(summary?.utterances);
  const indices = new Set([...timelineSteps.keys(), ...summarySteps.keys()]);
  for (const index of indices) {
    const step = timelineSteps.get(index);
    const recorded = summarySteps.get(index) ?? {};
    const actualPath = measuredPath(recorded.actual_path ?? step?.latency?.actual_path, recorded.plan ?? step?.latency?.plan);
    if (!actualPath) continue;
    const tail = asrTail.get(index);
    if (tail !== undefined) asrTailByPath.push({ actualPath, milliseconds: tail });
    if (summary?.enabled === false) continue;

    if (actualPath === "slow") {
      const cloud = recorded.cloud ?? step?.latency?.cloud;
      const ms = wssFirstOutputMs(cloud);
      if (ms !== undefined) {
        wss.sum += ms;
        wss.count++;
      } else if (cloud?.wss_output_status === "status_only") {
        wss.statusOnlyCount++;
      }
    }
    if (versioned) {
      const row = { ...step?.latency, ...recorded };
      const device = row.device_control_ms;
      const endToEnd = row.end_to_end_control_ms;
      const usableDevice = voice
        ? summary?.device_control_start_event === "asr_final" &&
          (row.device_control_status === "measured" || row.device_control_status === "action_before_start")
        : row.device_control_status === "measured" && typeof device === "number" && device >= 0;
      if (usableDevice && typeof device === "number" && Number.isFinite(device)) {
        control.push({ series: voice ? "deviceVoice" : "deviceText", actualPath, milliseconds: device });
        if (!voice) paths.push({ actualPath, milliseconds: device });
      }
      if (voice && (row.end_to_end_control_status === "measured" || row.end_to_end_control_status === "action_before_start") &&
          typeof endToEnd === "number" && Number.isFinite(endToEnd)) {
        control.push({ series: "endToEnd", actualPath, milliseconds: endToEnd });
        paths.push({ actualPath, milliseconds: endToEnd });
      }
    } else {
      const milliseconds = latencyMilliseconds(recorded, step, summary);
      if (milliseconds !== undefined) paths.push({ actualPath, milliseconds });
    }
  }
  return { paths, control, asrTail: asrTail.values(), asrTailByPath, controlEndEvent, wss };
}

function currentCaptures(job: JobMeta): string[] {
  const captures = new Map<string, string>();
  for (const result of job.results ?? []) {
    if (result.run_dir) captures.set(result.case_id, result.run_dir);
  }
  for (const current of job.progress?.cases ?? []) {
    if (current.run_dir) {
      captures.set(current.case_id, current.run_dir);
    } else if (current.path_labels !== undefined || ["pending", "queued", "running", "skipped"].includes(current.status)) {
      // A new attempt without a capture supersedes the old result.
      captures.delete(current.case_id);
    }
  }
  return [...captures.values()];
}

async function aggregate(captures: string[]): Promise<JobLatency> {
  const pathTotals = () => ({ fast: { sum: 0, count: 0 }, slow: { sum: 0, count: 0 } });
  const legacyTotals = pathTotals();
  const tailTotals = pathTotals();
  const controlTotals = () => ({ deviceVoice: pathTotals(), deviceText: pathTotals(), endToEnd: pathTotals() });
  const byEndEvent = {
    action_start: { paths: pathTotals(), control: controlTotals() },
    action_end: { paths: pathTotals(), control: controlTotals() },
  };
  const observedEndEvents = new Set<ControlEndEvent>();
  const tail = { sum: 0, count: 0 };
  const wssTotal = { sum: 0, count: 0, statusOnlyCount: 0 };
  for (let i = 0; i < captures.length; i += 8) {
    const batch = await Promise.all(captures.slice(i, i + 8).map(readSamples));
    for (const { paths, control, asrTail, asrTailByPath, controlEndEvent, wss } of batch) {
      wssTotal.sum += wss.sum;
      wssTotal.count += wss.count;
      wssTotal.statusOnlyCount += wss.statusOnlyCount;
      for (const milliseconds of asrTail) {
        tail.sum += milliseconds;
        tail.count++;
      }
      for (const { actualPath, milliseconds } of asrTailByPath) {
        tailTotals[actualPath].sum += milliseconds;
        tailTotals[actualPath].count++;
      }
      const totals = controlEndEvent ? byEndEvent[controlEndEvent].paths : legacyTotals;
      for (const { actualPath, milliseconds } of paths) {
        totals[actualPath].sum += milliseconds;
        totals[actualPath].count++;
      }
      if (controlEndEvent) {
        observedEndEvents.add(controlEndEvent);
        for (const { series, actualPath, milliseconds } of control) {
          const total = byEndEvent[controlEndEvent].control[series][actualPath];
          total.sum += milliseconds;
          total.count++;
        }
      }
    }
  }
  const metric = ({ count, sum }: { count: number; sum: number }) => ({ count, meanMs: count ? sum / count : null });
  const byPath = (totals: ReturnType<typeof pathTotals>) => ({
    fast: metric(totals.fast), slow: metric(totals.slow),
  });
  const controlEndEvent = observedEndEvents.has("action_start") ? "action_start"
    : observedEndEvents.has("action_end") ? "action_end" : null;
  const selected = controlEndEvent ? byEndEvent[controlEndEvent] : null;
  const control = selected?.control ?? controlTotals();
  const legacyPaths = byPath(observedEndEvents.has("action_end") ? byEndEvent.action_end.paths : legacyTotals);
  return { ...(selected ? byPath(selected.paths) : legacyPaths), legacyPaths, controlEndEvent, asrTail: metric(tail),
    asrTailByPath: byPath(tailTotals),
    wssFirstOutput: { ...metric(wssTotal), statusOnlyCount: wssTotal.statusOnlyCount },
    control: { deviceVoice: byPath(control.deviceVoice), deviceText: byPath(control.deviceText),
      endToEnd: byPath(control.endToEnd) } };
}

export async function readJobPathLatency(job: JobMeta): Promise<JobLatency> {
  const saved = readJobMetric<JobLatency>(job, "path-latency");
  if (saved) return saved;
  const version = completedMetricKey(job, "path-latency");
  if (!version) return aggregate(currentCaptures(job));

  const key = JSON.stringify([job.id, version]);
  const previous = pending.get(key);
  if (previous) return previous;
  const result = aggregate(currentCaptures(job)).then((value) => {
    saveJobMetric(job, "path-latency", value);
    return value;
  }).finally(() => pending.delete(key));
  pending.set(key, result);
  return result;
}
