import { randomUUID } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import type { JobMeta } from "./jobs";
import { jobsRoot, safeId } from "./paths";

export type JobMetric = "case-success" | "path-success" | "path-latency";
const schemaVersions: Record<JobMetric, number> = { "case-success": 1, "path-success": 2, "path-latency": 10 };

export function completedMetricKey(job: JobMeta, metric: JobMetric): string | undefined {
  if (job.status === "queued" || job.status === "running") return undefined;
  const verdicts = metric === "path-latency" ? undefined : Object.entries(job.manualVerdicts ?? {}).sort();
  return JSON.stringify([schemaVersions[metric], job.status, job.createdAt, job.startedAt, job.finishedAt, job.summaryPath, job.remote?.attempt, verdicts]);
}

function snapshotPath(id: string, metric: JobMetric) {
  return path.join(jobsRoot(), safeId(id), `metrics-${metric}.json`);
}

export function readJobMetric<T>(job: JobMeta, metric: JobMetric): T | undefined {
  const key = completedMetricKey(job, metric);
  if (!key) return undefined;
  try {
    const saved = JSON.parse(fs.readFileSync(snapshotPath(job.id, metric), "utf8")) as { key?: string; value?: T } | null;
    return saved?.key === key ? saved.value : undefined;
  } catch {
    return undefined;
  }
}

export function saveJobMetric<T>(job: JobMeta, metric: JobMetric, value: T): void {
  const key = completedMetricKey(job, metric);
  if (!key) return;
  const destination = snapshotPath(job.id, metric);
  const temporary = `${destination}.${randomUUID()}.tmp`;
  try {
    // An in-flight calculation must not overwrite a newer rerun or review.
    const current = JSON.parse(fs.readFileSync(path.join(path.dirname(destination), "job.json"), "utf8")) as JobMeta;
    if (current.id !== job.id || completedMetricKey(current, metric) !== key) return;
    fs.writeFileSync(temporary, JSON.stringify({ key, value }), { encoding: "utf8", flag: "wx" });
    fs.renameSync(temporary, destination);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
      console.warn("无法保存任务指标", job.id, metric, error);
    }
  } finally {
    try { fs.rmSync(temporary, { force: true }); } catch { /* Only a temporary file may remain. */ }
  }
}

export function invalidateJobMetrics(id: string): void {
  for (const metric of ["case-success", "path-success", "path-latency"] as const) {
    try {
      fs.rmSync(snapshotPath(id, metric), { force: true });
    } catch (error) {
      console.warn("无法清除任务指标", id, metric, error);
    }
  }
}
