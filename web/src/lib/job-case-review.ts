import { getCaseDetail, type JobMeta } from "./jobs";
import { getJobCaseStatus, getManualCaseVerdict, type UtteranceVerdict } from "./job-case-status";
import { readJobUtteranceVerdicts } from "./job-path-success";

function storedSteps(data: { steps?: {text: string; wait_sec?: number}[]; rounds?: {utterances?: string[]}[] } | null) {
  if (Array.isArray(data?.steps) && data.steps.length) return data.steps;
  if (!Array.isArray(data?.rounds)) return [];
  return data.rounds.flatMap(row => Array.isArray(row?.utterances)
    ? row.utterances.filter(text => typeof text === "string").map(text => ({ text })) : []);
}

/** Apply the review when reading results. Keep all captured files available for undo. */
export async function readReviewedCaseDetail(jobId: string, caseId: string, job?: JobMeta) {
  const detail = getCaseDetail(jobId, caseId, job);
  if (!detail) return null;
  const manualVerdict = getManualCaseVerdict(detail.job, caseId);
  const progress = detail.job.progress?.cases?.find(row => row.case_id === caseId);
  const automaticStatus = getJobCaseStatus(detail.result, progress, detail.job.status);
  const recorded = manualVerdict ? undefined : (await readJobUtteranceVerdicts(detail.job))?.[caseId];
  const steps = storedSteps(detail.caseJson);
  const count = Math.max(steps.length, detail.latency?.utterances?.length ?? 0, recorded?.length ?? 0);
  const utteranceVerdicts = Array.from({length: count}, (_, i): UtteranceVerdict =>
    manualVerdict ?? (recorded ? recorded[i] ?? null : automaticStatus === "passed" ? "passed" : null));
  const original = detail.evaluation ?? detail.runMeta?.evaluation;
  const parsed = Array.isArray(original?.result_parsed) ? original.result_parsed : [];
  const passed = manualVerdict === "passed";
  const evaluation = manualVerdict ? {
    ...original, passed,
    result_parsed: parsed.map((item: Record<string, unknown>) => ({
      ...item, result: passed ? "success" : "failed", reason: passed ? "整例手工标记为通过" : "整例手工标记为失败",
    })),
  } : original;
  return {
    ...detail, manualVerdict, automaticStatus, utteranceVerdicts, evaluation,
    caseJson: detail.caseJson && { ...detail.caseJson, steps },
    originalEvaluation: manualVerdict ? original : undefined,
    result: manualVerdict ? { ...detail.result, passed } : detail.result,
  };
}
