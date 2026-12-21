import path from "node:path";
import { currentCaseDirectory, getJobCaseStatus, getManualCaseVerdict, type UtteranceVerdict } from "./job-case-status";
import { completedMetricKey, readJobMetric, saveJobMetric } from "./job-metric-snapshots";
import { resolveJobDataset, type JobMeta } from "./jobs";
import { repoRoot } from "./paths";
import { runPythonModule } from "./python-settings";

type PathSuccessCounts = Record<"overall" | "fast" | "medium" | "slow", {
  passed: number;
  count: number;
}>;
export type JobPathSuccess = PathSuccessCounts & {
  asr_match: PathSuccessCounts;
  asr_accuracy: PathSuccessCounts["overall"];
  judge_errors: Record<keyof PathSuccessCounts, number>;
};
type PathResults = JobPathSuccess & {
  verdicts: Record<string, UtteranceVerdict[]>;
  control_excluded: Record<string, number[]>;
};

type PathSuccessResponse<T = JobPathSuccess> = { items?: Record<string, T>; error?: string };
type PathSuccessOutcome = { value: PathResults } | { error: string; status: number };
const pending = new Map<string, Promise<PathSuccessOutcome>>();
const active = new WeakMap<JobMeta, Promise<PathSuccessOutcome>>();

function prepareJob(job: JobMeta) {
  const results = new Map((job.results ?? []).map((row) => [row.case_id, row]));
  const progress = new Map((job.progress?.cases ?? []).map((row) => [row.case_id, row]));
  const cases = [];
  for (const caseId of new Set([...results.keys(), ...progress.keys()])) {
    const result = results.get(caseId);
    const current = progress.get(caseId);
    const manualVerdict = getManualCaseVerdict(job, caseId);
    const status = getJobCaseStatus(result, current, job.status, manualVerdict);
    if (status !== "passed" && status !== "failed" && status !== "error") continue;

    const runDir = currentCaseDirectory(result, current);
    cases.push({
      case_id: caseId, status, manual_verdict: manualVerdict, run_dir: runDir,
      error: current?.error || result?.error,
      device_error: current?.device_status === "error",
      judge_error: current?.judge_status === "error" && current?.device_status === "done",
    });
  }

  let source: string | undefined;
  if (cases.length && !job.demo) {
    try {
      source = resolveJobDataset(job);
    } catch {
      // Historical jobs can still use the copy of each case saved with its results.
    }
  }
  return { source, cases, input_mode: job.params?.use_text_interface ? "text" : "voice" };
}

function calculate(jobs: JobMeta[]) {
  return runPythonModule("echo_eval.runner.path_success", "路径成功率统计", {
    args: [path.join(repoRoot(), "artifacts")],
    body: Object.fromEntries(jobs.map((job) => [job.id, prepareJob(job)])),
    timeoutMs: 30_000,
  });
}

async function readPathResults(jobs: JobMeta[]) {
  const items: Record<string, PathResults> = {};
  const waiting: Array<Promise<readonly [string, PathSuccessOutcome]>> = [];
  const missing: Array<{ job: JobMeta; key?: string }> = [];
  for (const job of jobs) {
    // Never publish a finished-job snapshot from provisional ASR comparisons.
    const reviewing = job.results?.some(row => row.asrReview?.pending);
    const saved = reviewing ? undefined : readJobMetric<PathResults>(job, "path-success");
    if (saved) {
      items[job.id] = saved;
      continue;
    }
    const version = reviewing ? undefined : completedMetricKey(job, "path-success");
    const key = version ? JSON.stringify([job.id, version]) : undefined;
    const previous = key ? pending.get(key) : active.get(job);
    if (previous) waiting.push(previous.then((outcome) => [job.id, outcome] as const));
    else missing.push({ job, key });
  }

  if (missing.length) {
    const batch = calculate(missing.map(({ job }) => job)).catch(() => ({
      status: 500, data: { error: "无法读取路径成功率" },
    }));
    for (const { job, key } of missing) {
      const promise = batch.then(({ data, status }): PathSuccessOutcome => {
        const payload = data as PathSuccessResponse<PathResults> | null;
        const value = status === 200 ? payload?.items?.[job.id] : undefined;
        if (!value?.overall || !value.verdicts || !value.control_excluded || !value.asr_accuracy || !value.judge_errors) {
          return { error: payload?.error || "路径成功率缺少统计结果", status: status === 200 ? 500 : status };
        }
        if (key) saveJobMetric(job, "path-success", value);
        return { value };
      }).finally(() => {
        if (key) pending.delete(key);
        else active.delete(job);
      });
      if (key) pending.set(key, promise);
      else active.set(job, promise);
      waiting.push(promise.then((outcome) => [job.id, outcome] as const));
    }
  }

  let failure: { error: string; status: number } | undefined;
  for (const [id, outcome] of await Promise.all(waiting)) {
    if ("value" in outcome) items[id] = outcome.value;
    else failure ??= outcome;
  }
  return { items, failure };
}

export async function readJobUtteranceStatistics(job: JobMeta) {
  const { items } = await readPathResults([job]);
  return items[job.id];
}

export async function readJobUtteranceVerdicts(job: JobMeta) {
  return (await readJobUtteranceStatistics(job))?.verdicts;
}

export async function readJobsPathSuccess(jobs: JobMeta[]): Promise<{ data: PathSuccessResponse; status: number }> {
  const { items, failure } = await readPathResults(jobs);
  if (failure && !Object.keys(items).length) return { data: { error: failure.error }, status: failure.status };
  // The list endpoint needs counts only, not every utterance in every job.
  const counts = Object.fromEntries(Object.entries(items).map(([id, {overall, fast, medium, slow, asr_match, asr_accuracy, judge_errors}]) =>
    [id, {overall, fast, medium, slow, asr_match, asr_accuracy, judge_errors}]));
  return { data: { items: counts, error: failure?.error }, status: 200 };
}
