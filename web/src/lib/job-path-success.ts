import path from "node:path";
import { getJobCaseStatus, getManualCaseVerdict } from "./job-case-status";
import { completedMetricKey, readJobMetric, saveJobMetric } from "./job-metric-snapshots";
import { resolveJobDataset, type JobMeta } from "./jobs";
import { repoRoot } from "./paths";
import { runPythonModule } from "./python-settings";

type PathSuccessCounts = Record<"overall" | "fast" | "medium" | "slow", {
  passed: number;
  count: number;
}>;
export type JobPathSuccess = PathSuccessCounts & { asr_match: PathSuccessCounts };

type PathSuccessResponse = { items?: Record<string, JobPathSuccess>; error?: string };
type PathSuccessOutcome = { value: JobPathSuccess } | { error: string; status: number };
const pending = new Map<string, Promise<PathSuccessOutcome>>();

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

    // A recorded attempt without a capture must not reuse a previous judgment.
    const runDir = current?.run_dir || (current?.path_labels === undefined ? result?.run_dir : undefined);
    cases.push({ case_id: caseId, status, manual_verdict: manualVerdict, run_dir: runDir });
  }

  let source: string | undefined;
  if (cases.length && !job.demo) {
    try {
      source = resolveJobDataset(job);
    } catch {
      // Historical jobs can still use the copy of each case saved with its results.
    }
  }
  return { source, cases };
}

function calculate(jobs: JobMeta[]) {
  return runPythonModule("echo_eval.runner.path_success", "路径成功率统计", {
    args: [path.join(repoRoot(), "artifacts")],
    body: Object.fromEntries(jobs.map((job) => [job.id, prepareJob(job)])),
    timeoutMs: 30_000,
  });
}

export async function readJobsPathSuccess(jobs: JobMeta[]): Promise<{ data: PathSuccessResponse; status: number }> {
  const items: Record<string, JobPathSuccess> = {};
  const waiting: Array<Promise<readonly [string, PathSuccessOutcome]>> = [];
  const missing: Array<{ job: JobMeta; key?: string }> = [];
  for (const job of jobs) {
    const saved = readJobMetric<JobPathSuccess>(job, "path-success");
    if (saved) {
      items[job.id] = saved;
      continue;
    }
    const version = completedMetricKey(job, "path-success");
    const key = version ? JSON.stringify([job.id, version]) : undefined;
    const previous = key ? pending.get(key) : undefined;
    if (previous) waiting.push(previous.then((outcome) => [job.id, outcome] as const));
    else missing.push({ job, key });
  }

  if (missing.length) {
    const batch = calculate(missing.map(({ job }) => job)).catch(() => ({
      status: 500, data: { error: "无法读取路径成功率" },
    }));
    for (const { job, key } of missing) {
      const promise = batch.then(({ data, status }): PathSuccessOutcome => {
        const payload = data as PathSuccessResponse | null;
        const value = status === 200 ? payload?.items?.[job.id] : undefined;
        if (!value?.overall) {
          return { error: payload?.error || "路径成功率缺少统计结果", status: status === 200 ? 500 : status };
        }
        saveJobMetric(job, "path-success", value);
        return { value };
      }).finally(() => { if (key) pending.delete(key); });
      if (key) pending.set(key, promise);
      waiting.push(promise.then((outcome) => [job.id, outcome] as const));
    }
  }

  let failure: { error: string; status: number } | undefined;
  for (const [id, outcome] of await Promise.all(waiting)) {
    if ("value" in outcome) items[id] = outcome.value;
    else failure ??= outcome;
  }
  return failure && !Object.keys(items).length
    ? { data: { error: failure.error }, status: failure.status }
    : { data: { items, error: failure?.error }, status: 200 };
}
