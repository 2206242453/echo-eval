import type { JobCaseResult, JobMeta, JobProgressCase, JobStatus } from "./jobs";

export type JobCaseStatus = "passed" | "failed" | "error" | "skipped" | "cancelled" | "pending" | "running";
export type ManualCaseVerdict = "passed" | "failed";
export type UtteranceVerdict = ManualCaseVerdict | "error" | null;

export const utteranceSuccessRule = "单独的唤醒词、评判异常和依赖失败步骤的语料不参与统计。重新打开应用、返回桌面或直接设置音量、亮度的操作可独立统计。";

export function getManualCaseVerdict(job: Pick<JobMeta, "manualVerdicts">, caseId: string): ManualCaseVerdict | undefined {
  const verdict = job.manualVerdicts?.[caseId];
  return verdict === "passed" || verdict === "failed" ? verdict : undefined;
}

/** A pending rerun or a recorded attempt without a capture supersedes older evidence. */
export function currentCaseDirectory(result?: JobCaseResult, current?: JobProgressCase): string | undefined {
  if (current?.run_dir) return current.run_dir;
  if (current && (current.path_labels !== undefined ||
      ["pending", "queued", "running", "skipped"].includes(current.status))) return undefined;
  return result?.run_dir;
}

export function hasJobCaseStarted(result?: JobCaseResult, progress?: JobProgressCase): boolean {
  return Boolean(progress?.started_at || progress?.finished_at || progress?.run_dir ||
    result?.started_at || result?.finished_at || result?.run_dir || progress?.status === "running");
}

export function getJobCaseStatus(
  result?: JobCaseResult,
  progress?: JobProgressCase,
  jobStatus?: JobStatus,
  manualVerdict?: ManualCaseVerdict,
): JobCaseStatus {
  if (manualVerdict) return manualVerdict;
  const status = progress?.status;
  if (status === "skipped" || progress?.device_status === "skipped") return "skipped";
  if (status === "passed" || status === "failed" || status === "error") return status;
  if (status === "cancelled") {
    return hasJobCaseStarted(result, progress) ? "cancelled" : "pending";
  }

  const active = jobStatus === "queued" || jobStatus === "running";
  if (active && (status === "pending" || status === "queued")) return "pending";
  if (active && status === "running") return "running";
  if (result?.passed === true) return "passed";
  if (result?.error) return "error";
  if (result?.passed === false) return "failed";

  const started = hasJobCaseStarted(result, progress);
  if (started && jobStatus === "cancelled") return "cancelled";
  if (started && jobStatus === "error") return "error";
  return status === "running" ? "running" : "pending";
}
