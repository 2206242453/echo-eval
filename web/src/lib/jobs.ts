import { spawn, spawnSync, type ChildProcess } from "child_process";
import fs from "fs";
import path from "path";
import { randomUUID } from "node:crypto";
import { notifyAgentGateway } from "./agent-bridge";
import { pendingAgentEnvCheck } from "./agent-env-check";
import { pendingUpdate } from "./assistant-update";
import { scheduleAsrReviews, type AsrReview } from "./asr-semantic";
import { readDialogueMetrics } from "./dialogue-metrics";
import type { VoiceScoringSignal } from "./voice-scoring";
import type { AgentEvent, AgentTaskSelection, AgentStepVerdict, AgentTaskOptions } from "./agent-task-types";
import { invalidateJobMetrics, readJobMetric, saveJobMetric, type JobMetric } from "./job-metric-snapshots";
import { hasActiveAgentTask } from "./agent-tasks";
import { agentOfflineSince, getAgentState, selectReadyCloudAgent } from "./agent-state";
import { liveBusy } from "./live-session";
import { beijingIsoTimestamp } from "./beijing-time";
import { parseScheduledStart, startGraceMinutes, startWindow } from "./run-schedule";
import { getCloudAgent } from "./cloud-agent-config";
import { cloudMode, type RemoteRun } from "./cloud-mode";
import { syncStreams } from "./concurrency";
import { validateBackgroundPlan, type BackgroundPlan } from "./concurrency-config";
import { getDataset, resolveDownload } from "./datasets";
import { isEvaluationLabel, type EvaluationLabel } from "./evaluation-label";
import { currentCaseDirectory, getJobCaseStatus, getManualCaseVerdict, hasJobCaseStarted, type ManualCaseVerdict } from "./job-case-status";
import { ensureDir, jobsRoot, repoRoot, safeId } from "./paths";
import { pythonChildEnv } from "./python-env";
import {
  materializeJobConfig,
  readRunParamDefaults,
  sanitizeOverrides,
  type RunParamOverrides,
} from "./run-params";
import { needsWakeCheckControl } from "./run-wake-check";
import { measuredPath, type MeasuredPath } from "./secperf-path";

export { aggregateJobMetrics } from "./metrics-aggregate";

export type JobStatus = "scheduled" | "queued" | "running" | "passed" | "failed" | "error" | "cancelled";
export type JobPauseState = "pausing" | "paused" | "resuming";
export type JobRecoveryState = "waiting_agent" | "stop_pending";
export type JobRerunMode = "case" | "non_success" | "pending" | "failed" | "error";

/** Parallel metrics (ASR / latency / MOS) brief for list views. */
export type CaseMetricsBrief = {
  asr_accuracy?: number | null;
  asr_text_differs?: boolean;
  asr_transcript_status?: "match" | "mismatch" | "unavailable";
  asr_passed?: number;
  asr_failed?: number;
  asr_total?: number;
  latency_mean_sec?: number | null;
  latency_measured?: number;
  latency_no_action?: number;
  latency_total?: number;
  actual_paths?: Array<"fast" | "medium" | "slow">;
  mos_mean?: number | null;
  mos_scored?: number;
  mos_na?: number;
  mos_total?: number;
};

export type JobCaseResult = {
  asrReview?: AsrReview;
  case_id: string;
  name: string;
  passed: boolean | null;
  run_dir: string;
  error?: string;
  evidence_warning?: string;
  report_path?: string;
  evaluation_path?: string;
  path_labels?: string[];
  started_at?: string;
  finished_at?: string;
  metrics?: CaseMetricsBrief;
};

export type JobProgressCase = {
  index: number;
  case_id: string;
  name: string;
  status: string;
  phase?: string;
  phase_label?: string;
  device_status?: string;
  device_label?: string;
  judge_status?: string;
  judge_label?: string;
  error?: string;
  path_labels?: string[];
  started_at?: string;
  finished_at?: string;
  /** Populated when the case artifact directory is created. */
  run_dir?: string;
};

export type JobProgress = {
  total: number;
  done?: number;
  device_done?: number;
  judge_done?: number;
  current_index: number;
  current_case_id: string;
  current_name: string;
  phase: string;
  phase_label: string;
  device_phase_label?: string;
  judge_phase_label?: string;
  updated_at?: string;
  cases: JobProgressCase[];
};

export type JobMeta = {
  voiceScoringByAttempt?: Record<number, VoiceScoringSignal>;
  taskType?: "sec-control" | "dialogue-voice" | "agent-task";
  evaluationLabel?: EvaluationLabel;
  agentTask?: { task: string; selection?: AgentTaskSelection; options?: AgentTaskOptions; events: AgentEvent[]; manualVerdicts?: Record<number, AgentStepVerdict> };
  datasetSha256?: string;
  id: string;
  datasetId: string;
  datasetName: string;
  datasetSourcePath?: string;
  remote?: RemoteRun;
  background?: BackgroundPlan;
  caseId: string | null;
  backend: "auto" | "vl" | "mock";
  status: JobStatus;
  scheduledAt?: string;
  completed?: boolean;
  createdAt: string;
  startedAt?: string;
  finishedAt?: string;
  pid?: number;
  summaryPath?: string;
  logPath?: string;
  error?: string;
  results: JobCaseResult[];
  manualVerdicts?: Record<string, ManualCaseVerdict>;
  passed?: number;
  failed?: number;
  errors?: number;
  demo?: boolean;
  note?: string;
  progress?: JobProgress;
  pauseSupported?: boolean;
  pauseState?: JobPauseState;
  recoveryState?: JobRecoveryState;
  /** Per-job overrides (not written to device.yaml). */
  params?: RunParamOverrides;
  /** Large media (mp4/frames/wav) removed; text results kept. */
  mediaPurged?: boolean;
  mediaPurgedAt?: string;
  mediaBytesFreed?: number;
};

const live = new Map<string, ChildProcess>();
const runConfirmationTimeoutMs = 15_000;
// Each Agent confirms its own claim. Reconnecting must still require a fresh
// confirmation on the new socket, even while other Agents are reporting.
type RunConfirmation = { claimId: string; connectionId: string; at: number };
const runConfirmationStore = globalThis as typeof globalThis & {
  echoEvalRunConfirmations?: Map<string, RunConfirmation>;
};
const runConfirmations = runConfirmationStore.echoEvalRunConfirmations ??= new Map<string, RunConfirmation>();

function pythonBin(): string {
  return process.env.ECHO_EVAL_PYTHON || (process.platform === "win32" ? "python" : "python3");
}

function isPidAlive(pid?: number | null): boolean {
  if (!pid || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

/** Kill the job process and its children (Windows needs taskkill /T). */
function killJobProcess(child: ChildProcess | undefined, pid?: number | null): boolean {
  const target = child?.pid || pid || 0;
  if (!isPidAlive(target)) return true;
  if (process.platform === "win32") {
    const result = spawnSync("taskkill", ["/pid", String(target), "/T", "/F"], {
      windowsHide: true,
      stdio: "ignore",
      timeout: 10_000,
    });
    return result.status === 0 || !isPidAlive(target);
  }
  try {
    if (child && !child.killed) child.kill("SIGTERM");
    else process.kill(target, "SIGTERM");
    if (isPidAlive(target)) process.kill(target, "SIGKILL");
    return true;
  } catch {
    return !isPidAlive(target);
  }
}

/** Mark in-flight progress rows so the UI does not stay on「running」after stop. */
export function markProgressInterrupted(
  progress: JobProgress | undefined,
  label = "已停止"
): JobProgress | undefined {
  if (!progress?.cases?.length) return progress;
  const interruptedAt = beijingIsoTimestamp();
  const cases = progress.cases.map((c) => {
    const deviceBusy = ["pending", "running"].includes(c.device_status || "");
    const judgeBusy = ["pending", "queued", "running", ""].includes(c.judge_status || "");
    const statusBusy = ["pending", "running", "queued"].includes(c.status || "");
    if (!deviceBusy && !judgeBusy && !statusBusy) return c;
    if (c.status === "pending" && c.device_status === "pending" && !c.started_at && !c.run_dir) return c;
    return {
      ...c,
      status: statusBusy ? "cancelled" : c.status,
      phase: "cancelled",
      phase_label: label,
      device_status: deviceBusy ? "error" : c.device_status,
      device_label: deviceBusy ? label : c.device_label,
      judge_status: judgeBusy ? "skipped" : c.judge_status,
      judge_label: judgeBusy ? label : c.judge_label,
      finished_at: c.finished_at || (c.started_at && c.device_status === "running" ? interruptedAt : undefined),
    };
  });
  return { ...progress, cases, phase: "cancelled", phase_label: label, device_phase_label: label, judge_phase_label: label };
}

/**
 * If job.json says running/queued but the process is gone (server restart,
 * failed kill, lost live handle), reclaim it so rerun is not blocked forever.
 */
function reconcileStaleRunningJob(job: JobMeta): void {
  if (job.remote) {
    if (job.status !== "running" || !job.remote.agentId || !job.remote.claimId) return;
    if (job.remote.resumableRun) return;
    const since = agentOfflineSince(job.remote.agentId, job.startedAt || job.createdAt);
    if (since === null || Date.now() - since < 60_000) return;
    job.status = "cancelled";
    job.completed = false;
    job.finishedAt = beijingIsoTimestamp();
    job.note = job.taskType === "agent-task" ? "现场 Agent 离线超过 60 秒，任务已停止"
      : "现场 Agent 离线超过 60 秒，任务已停止，可选择用例重跑";
    delete job.pauseState;
    job.progress = markProgressInterrupted(readProgress(job.id) || job.progress, job.note);
    if (job.progress) writeProgress(job.id, job.progress);
    writeJob(job);
    return;
  }
  if (job.status !== "running" && job.status !== "queued") return;
  const child = live.get(job.id);
  if (child && child.exitCode === null && !child.killed && isPidAlive(child.pid)) return;
  if (!child && isPidAlive(job.pid)) return;

  live.delete(job.id);
  fs.rmSync(pausePath(job.id), { force: true });
  job.status = "cancelled";
  job.finishedAt = job.finishedAt || beijingIsoTimestamp();
  job.error = job.error || "进程已退出，任务状态已自动回收（可重新重跑）";
  job.progress = markProgressInterrupted(readProgress(job.id) || job.progress, "已停止（进程退出）");
  if (job.progress) writeProgress(job.id, job.progress);
  const harvested = harvestJobResults(job, false);
  if (harvested.length) recountJob(job, harvested);
  writeJob(job);
}

// The gateway sweeps even when no browser or Agent is connected. Never
// replay a missed overnight appointment hours later after a restart.
function expireMissedStart(job: JobMeta) {
  if (job.status !== "scheduled" || startWindow(job.scheduledAt) !== "expired") return;
  job.status = "error";
  job.finishedAt = beijingIsoTimestamp();
  job.error = job.note = `已错过预约时间，指定设备在 ${startGraceMinutes} 分钟内未领取任务。未执行测试。`;
  writeJob(job);
}

export function reconcileOfflineAgentJobs() {
  for (const job of storedRunJobs()) {
    expireMissedStart(job);
    if (job.remote && job.status === "running") reconcileStaleRunningJob(job);
  }
}

export function jobDir(id: string): string {
  return path.join(jobsRoot(), safeId(id));
}

export function resolveJobDataset(job: JobMeta): string {
  const ext = path.extname(job.datasetSourcePath ?? "").toLowerCase();
  if ([".xlsx", ".xlsm", ".csv", ".txt", ".zip"].includes(ext)) {
    const snapshot = path.join(jobDir(job.id), `dataset${ext}`);
    if (fs.existsSync(snapshot)) return snapshot;
  }
  return resolveDownload(job.datasetId).absolutePath;
}

function pausePath(id: string): string {
  return path.join(jobDir(id), "pause.requested");
}

function appCleanupPath(id: string): string {
  return path.join(jobDir(id), "case-apps.json");
}

function cleanupStoppedJobApps(job: JobMeta): void {
  const pendingPath = appCleanupPath(job.id);
  if (!fs.existsSync(pendingPath)) return;
  const configPath = path.join(jobDir(job.id), "device.override.json");
  const logPath = job.logPath || path.join(jobDir(job.id), "run.log");
  const result = spawnSync(pythonBin(), [
    "-B", "-c",
    "import sys; from echo_eval.device.app_cleanup import cleanup_interrupted_job; cleanup_interrupted_job(*sys.argv[1:])",
    configPath, pendingPath,
  ], {
    cwd: repoRoot(), env: pythonChildEnv(), encoding: "utf8", windowsHide: true, timeout: 15_000,
  });
  const warning = result.error || result.status !== 0
    ? `\n[echo-eval][warn] 停止任务后清理 App 失败: ${result.error?.message || `退出码 ${result.status}`}\n`
    : "";
  try {
    fs.appendFileSync(logPath, `${result.stdout || ""}${result.stderr || ""}${warning}`, "utf-8");
  } catch (error) {
    console.warn(`写入 App 清理日志失败（${job.id}）`, error);
  }
}

function persistJob(job: JobMeta): void {
  const dir = jobDir(job.id);
  ensureDir(dir);
  const target = path.join(dir, "job.json");
  const snapshot = { ...job };
  delete snapshot.recoveryState;
  fs.writeFileSync(`${target}.tmp`, JSON.stringify(snapshot, null, 2));
  fs.renameSync(`${target}.tmp`, target);
}

function schedulePendingReviews(job: JobMeta) {
  scheduleAsrReviews(job, { read: readStoredRunJob, save: persistJob });
}

export function writeJob(job: JobMeta, confirmed = false): void {
  persistJob(job);
  const remote = job.remote;
  if (job.status !== "running" && remote?.agentId && remote.claimId &&
      runConfirmations.get(remote.agentId)?.claimId === remote.claimId) {
    runConfirmations.delete(remote.agentId);
  }
  schedulePendingReviews(job);
  syncStreams(job, confirmed);
  if (cloudMode()) notifyAgentGateway("job");
}

export function writeFinishedJob(job: JobMeta): void {
  writeJob(job);
  if (job.taskType === "agent-task") return;
  summarizeJobVerdicts(job);
  if (job.taskType === "dialogue-voice") return;
  void Promise.all([
    import("./job-path-success").then(({ readJobsPathSuccess }) => readJobsPathSuccess([job])),
    import("./job-path-latency").then(({ readJobPathLatency }) => readJobPathLatency(job)),
  ]).catch((error) => console.warn("无法刷新任务指标", job.id, error));
}

function readProgress(id: string): JobProgress | undefined {
  const p = path.join(jobDir(id), "progress.json");
  if (!fs.existsSync(p)) return undefined;
  try {
    return JSON.parse(fs.readFileSync(p, "utf-8")) as JobProgress;
  } catch {
    return undefined;
  }
}

function readJsonFile(filePath: string): Record<string, unknown> | null {
  if (!fs.existsSync(filePath)) return null;
  try {
    return JSON.parse(fs.readFileSync(filePath, "utf-8")) as Record<string, unknown>;
  } catch {
    return null;
  }
}

type CaseTimingFilterMetrics = Pick<CaseMetricsBrief, "asr_transcript_status" | "actual_paths">;

function caseTimingFilterMetrics(latency: Record<string, unknown> | undefined): CaseTimingFilterMetrics {
  const asr = (latency?.asr_tail as { utterances?: unknown } | undefined)?.utterances;
  const utterances = Array.isArray(asr) ? asr : [];
  const metrics: CaseTimingFilterMetrics = { asr_transcript_status: "unavailable" };
  if (utterances.some((row) => row?.text_differs === true)) {
    metrics.asr_transcript_status = "mismatch";
  } else if (utterances.length && utterances.every((row) => row?.text_differs === false) &&
      (typeof latency?.total !== "number" || latency.total === utterances.length)) {
    metrics.asr_transcript_status = "match";
  }
  if (latency?.mode === "secperf" && Array.isArray(latency.utterances)) {
    const paths = new Set<MeasuredPath>();
    for (const row of latency.utterances) {
      const path = measuredPath(row?.actual_path, row?.plan);
      if (path) paths.add(path);
    }
    metrics.actual_paths = [...paths];
  }
  return metrics;
}

export function readCaseTimingFilterMetrics(runDir: string): CaseTimingFilterMetrics {
  const latency = readJsonFile(path.join(runDir, "latency_summary.json")) ||
    (readJsonFile(path.join(runDir, "run_meta.json"))?.latency as Record<string, unknown> | undefined);
  return caseTimingFilterMetrics(latency);
}

/** Load ASR / latency / MOS summary brief from a case run_dir. */
export function loadCaseMetricsBrief(runDir: string): CaseMetricsBrief | undefined {
  if (!runDir || !fs.existsSync(runDir)) return undefined;
  const asr = readJsonFile(path.join(runDir, "asr_summary.json"));
  const lat = readJsonFile(path.join(runDir, "latency_summary.json"));
  const mos = readJsonFile(path.join(runDir, "mos_summary.json"));
  const meta = readJsonFile(path.join(runDir, "run_meta.json"));
  const asrSrc = asr || (meta?.asr as Record<string, unknown> | undefined);
  const latSrc = lat || (meta?.latency as Record<string, unknown> | undefined);
  const mosSrc = mos || (meta?.mos as Record<string, unknown> | undefined);
  if (!asrSrc && !latSrc && !mosSrc) return undefined;
  const brief: CaseMetricsBrief = {};
  if (asrSrc) {
    brief.asr_total = Number(asrSrc.total ?? 0);
    brief.asr_passed = Number(asrSrc.passed ?? 0);
    brief.asr_failed = Number(asrSrc.failed ?? 0);
    brief.asr_accuracy =
      asrSrc.accuracy === null || asrSrc.accuracy === undefined
        ? null
        : Number(asrSrc.accuracy);
  }
  if (latSrc) {
    const filters = caseTimingFilterMetrics(latSrc);
    Object.assign(brief, filters);
    brief.asr_text_differs = filters.asr_transcript_status === "mismatch";
    brief.latency_total = Number(latSrc.total ?? 0);
    brief.latency_measured = Number(latSrc.measured ?? 0);
    brief.latency_no_action = Number(latSrc.no_action ?? 0);
    // Only expose a mean when at least one utterance was measured.
    brief.latency_mean_sec =
      brief.latency_measured > 0 &&
      latSrc.mean_sec !== null &&
      latSrc.mean_sec !== undefined
        ? Number(latSrc.mean_sec)
        : null;
  }
  if (mosSrc) {
    brief.mos_total = Number(mosSrc.total ?? 0);
    brief.mos_scored = Number(mosSrc.scored ?? 0);
    brief.mos_na = Number(mosSrc.na ?? 0);
    // Only expose a mean when at least one utterance was scored.
    brief.mos_mean =
      brief.mos_scored > 0 &&
      mosSrc.mean_mos !== null &&
      mosSrc.mean_mos !== undefined
        ? Number(mosSrc.mean_mos)
        : null;
  }
  return brief;
}

function safeCaseFolderSuffix(caseId: string): string {
  return (
    String(caseId || "")
      .split("")
      .map((ch) => (/[a-zA-Z0-9\-_.]/.test(ch) ? ch : "_"))
      .join("")
      .slice(0, 80) || "case"
  );
}

/** Locate capture/judge run_dir under artifacts/ for a case (cancel / partial). */
function findCaseRunDir(caseId: string, startedAt?: string): string {
  const root = path.join(repoRoot(), "artifacts");
  if (!fs.existsSync(root)) return "";
  const suffix = `_${safeCaseFolderSuffix(caseId)}`;
  const minMs = startedAt ? Date.parse(startedAt) - 60_000 : 0;
  let best = "";
  let bestMs = 0;
  let names: string[] = [];
  try {
    names = fs.readdirSync(root);
  } catch {
    return "";
  }
  for (const name of names) {
    if (!name.endsWith(suffix) && name !== safeCaseFolderSuffix(caseId)) continue;
    const dir = path.join(root, name);
    let st: fs.Stats;
    try {
      st = fs.statSync(dir);
    } catch {
      continue;
    }
    if (!st.isDirectory()) continue;
    if (minMs && st.mtimeMs < minMs) continue;
    const caseJson = readJsonFile(path.join(dir, "case.json"));
    if (caseJson && String(caseJson.case_id || "") && String(caseJson.case_id) !== caseId) {
      continue;
    }
    // Prefer dirs that look like a real capture.
    const hasCapture =
      fs.existsSync(path.join(dir, "capture.mp4")) ||
      fs.existsSync(path.join(dir, "timeline.json")) ||
      fs.existsSync(path.join(dir, "run_meta.json")) ||
      fs.existsSync(path.join(dir, "evaluation.json"));
    if (!hasCapture && !caseJson) continue;
    if (st.mtimeMs >= bestMs) {
      bestMs = st.mtimeMs;
      best = dir;
    }
  }
  return best;
}

function passedFromJudgeStatus(judge?: string): boolean | null {
  if (judge === "passed") return true;
  if (judge === "failed") return false;
  return null;
}

function recountJob(job: JobMeta, results: JobCaseResult[]): void {
  job.results = results;
  job.passed = results.filter((r) => r.passed === true).length;
  job.failed = results.filter((r) => r.passed === false).length;
  job.errors = results.filter(
    (r) => r.passed === null && (Boolean(r.error) || !r.run_dir)
  ).length;
}

/**
 * Build/merge case results from progress.json + artifacts so running/cancelled
 * jobs still show finished cases in history.
 */
export function harvestJobResults(job: JobMeta, includeMetrics = true): JobCaseResult[] {
  const byId = new Map<string, JobCaseResult>();
  for (const r of job.results || []) {
    if (r?.case_id) byId.set(r.case_id, { ...r });
  }

  const progress = job.progress || readProgress(job.id);
  const cases = progress?.cases || [];
  for (const c of cases) {
    if (c.status === "cancelled" && !c.run_dir) continue;
    const device = c.device_status || "";
    const judge = c.judge_status || "";
    const started =
      device !== "pending" ||
      !["pending", ""].includes(judge) ||
      Boolean(c.run_dir);
    if (!started) continue;

    const existing = byId.get(c.case_id);
    const hasRecordedMetadata = c.path_labels !== undefined;
    let runDir = (c.run_dir || (!hasRecordedMetadata ? existing?.run_dir : "") || "").trim();
    if (!hasRecordedMetadata && (!runDir || !fs.existsSync(runDir))) {
      runDir = findCaseRunDir(c.case_id, job.startedAt || job.createdAt);
    }

    let passed = passedFromJudgeStatus(judge);
    if (passed === null && runDir) {
      const ev = readJsonFile(path.join(runDir, "evaluation.json"));
      if (ev && typeof ev.passed === "boolean") passed = ev.passed;
      else if (existing?.run_dir === runDir && typeof existing.passed === "boolean") passed = existing.passed;
    } else if (!hasRecordedMetadata && passed === null && existing && typeof existing.passed === "boolean") {
      passed = existing.passed;
    }

    const previousAttempt = !hasRecordedMetadata || (Boolean(runDir) && runDir === existing?.run_dir)
      ? existing : undefined;

    const row: JobCaseResult = {
      case_id: c.case_id,
      name: c.name || existing?.name || c.case_id,
      passed,
      run_dir: runDir || previousAttempt?.run_dir || "",
      error: c.error || previousAttempt?.error || (c.status === "error"
        ? (c.device_status === "error" ? c.device_label : c.judge_label)
        : undefined),
      path_labels: c.path_labels ?? previousAttempt?.path_labels,
      started_at: c.started_at || previousAttempt?.started_at,
      finished_at: c.finished_at || previousAttempt?.finished_at,
      metrics: runDir && runDir === existing?.run_dir && ["passed", "failed", "error", "skipped", "cancelled"].includes(c.status)
        ? existing.metrics
        : undefined,
      report_path:
        previousAttempt?.report_path ||
        (runDir && fs.existsSync(path.join(runDir, "report.md"))
          ? path.join(runDir, "report.md")
          : undefined),
      evaluation_path:
        previousAttempt?.evaluation_path ||
        (runDir && fs.existsSync(path.join(runDir, "evaluation.json"))
          ? path.join(runDir, "evaluation.json")
          : undefined),
    };
    byId.set(c.case_id, row);
  }

  // Prefer progress order, but always keep sibling results that a partial
  // rerun's progress.json no longer lists (single-case / failed-only overwrite).
  const progressIds = (progress?.cases || []).map((c) => c.case_id).filter(Boolean);
  const progressIdSet = new Set(progressIds);
  const resultIds = Array.from(byId.keys());
  const hasSiblingsOutsideProgress = resultIds.some((id) => !progressIdSet.has(id));

  let orderedIds: string[];
  if (hasSiblingsOutsideProgress && resultIds.length) {
    orderedIds = [...resultIds];
    for (const id of progressIds) {
      if (!orderedIds.includes(id)) orderedIds.push(id);
    }
  } else if (progressIds.length) {
    orderedIds = progressIds.filter((id) => byId.has(id));
  } else {
    orderedIds = resultIds;
  }

  const out = orderedIds
    .map((id) => byId.get(id))
    .filter((r): r is JobCaseResult => Boolean(r));

  return includeMetrics ? withCaseMetrics(out) : out;
}

function withCaseMetrics(results: JobCaseResult[]): JobCaseResult[] {
  return results.map((row) => {
    if (!row.run_dir || row.metrics) return row;
    const metrics = loadCaseMetricsBrief(row.run_dir);
    return metrics ? { ...row, metrics } : row;
  });
}

function writeProgress(id: string, progress: JobProgress): void {
  const p = path.join(jobDir(id), "progress.json");
  ensureDir(jobDir(id));
  fs.writeFileSync(p, JSON.stringify(progress, null, 2));
}

/** Merge a partial-rerun progress snapshot back into the previous full list. */
export function mergeProgressForRerun(
  previous: JobProgress | undefined,
  incoming: JobProgress | undefined,
  updatedCaseIds: string[]
): JobProgress | undefined {
  if (!incoming) return previous;
  if (!previous?.cases?.length) return incoming;
  const updated = new Set(updatedCaseIds.filter(Boolean));
  if (!updated.size) return incoming;

  const byId = new Map(previous.cases.map((c) => [c.case_id, { ...c }]));
  for (const c of incoming.cases || []) {
    if (!c?.case_id || !updated.has(c.case_id)) continue;
    const old = byId.get(c.case_id);
    byId.set(c.case_id, old ? { ...c, index: old.index } : { ...c });
  }

  const cases: JobProgressCase[] = [];
  const seen = new Set<string>();
  for (const c of previous.cases) {
    const row = byId.get(c.case_id);
    if (!row || seen.has(c.case_id)) continue;
    cases.push(row);
    seen.add(c.case_id);
  }
  for (const c of incoming.cases || []) {
    if (!c?.case_id || seen.has(c.case_id)) continue;
    cases.push({ ...c, index: cases.length + 1 });
    seen.add(c.case_id);
  }
  cases.forEach((c, i) => {
    c.index = i + 1;
  });

  const deviceDone = cases.filter((c) =>
    ["done", "error"].includes(c.device_status || "")
  ).length;
  const judgeDone = cases.filter((c) =>
    ["passed", "failed", "error", "skipped"].includes(c.judge_status || "")
  ).length;
  const done = cases.filter(
    (c) =>
      ["passed", "failed", "error"].includes(c.status) &&
      ["done", "error"].includes(c.device_status || "") &&
      ["passed", "failed", "error", "skipped"].includes(c.judge_status || "")
  ).length;

  return {
    ...previous,
    ...incoming,
    total: cases.length,
    device_done: deviceDone,
    judge_done: judgeDone,
    done,
    cases,
  };
}

function statusFromResults(job: JobMeta, exitCode: number | null): JobStatus {
  const results = job.results || [];
  const failed = results.filter((r) => r.passed === false).length;
  const errors = results.filter(
    (r) => r.passed === null && (Boolean(r.error) || !r.run_dir)
  ).length;
  if (errors > 0) return "error";
  if (failed > 0) return "failed";
  if (results.length > 0 && results.every((r) => r.passed === true)) return "passed";
  if (exitCode === 0) return "passed";
  if (exitCode && exitCode !== 0) return "error";
  return "failed";
}

function artifactUrl(jobId: string, caseId: string, file: string): string {
  return `/api/artifacts?job=${encodeURIComponent(jobId)}&case=${encodeURIComponent(caseId)}&file=${encodeURIComponent(file)}`;
}

function listMediaUrls(
  runDir: string,
  jobId: string,
  caseId: string,
  subdir: string,
  re: RegExp
): { name: string; url: string }[] {
  const dir = path.join(runDir, subdir);
  if (!fs.existsSync(dir)) return [];
  return fs
    .readdirSync(dir)
    .filter((f) => re.test(f))
    .sort()
    .map((f) => ({
      name: f,
      url: artifactUrl(jobId, caseId, `${subdir}/${f}`),
    }));
}

function readStoredRunJob(id: string): JobMeta | null {
  const p = path.join(jobDir(id), "job.json");
  if (!fs.existsSync(p)) return null;
  const job = JSON.parse(fs.readFileSync(p, "utf-8")) as JobMeta & { kind?: string };
  return job.kind === "precondition_calibrate" ? null : job;
}

export function confirmResumableRun(
  id: string, agentId: string, claimId: string, attempt: number, connectionId: string,
): { command: NonNullable<RemoteRun["command"]> | null } | null {
  const job = readStoredRunJob(id);
  const remote = job?.remote;
  if (job?.status !== "running" || !remote?.resumableRun || remote.agentId !== agentId ||
      remote.claimId !== claimId || remote.attempt !== attempt) return null;

  runConfirmations.set(agentId, { claimId, connectionId, at: Date.now() });
  syncStreams(job, true);
  return { command: remote.command ?? null };
}

function getRunRecoveryState(job: JobMeta): JobRecoveryState | undefined {
  const remote = job.remote;
  if (job.status !== "running" || !remote?.resumableRun || !remote.claimId || !remote.agentId) return;
  if (remote.command === "stop") return "stop_pending";
  const confirmation = runConfirmations.get(remote.agentId);
  if (confirmation?.claimId !== remote.claimId || Date.now() - confirmation.at >= runConfirmationTimeoutMs ||
      getAgentState(remote.agentId)?.connectionId !== confirmation.connectionId) return "waiting_agent";
}

function hydrateJob(job: JobMeta, includeMetrics: boolean): JobMeta {
  // Recovery also works on the first read after a cloud restart.
  expireMissedStart(job);
  schedulePendingReviews(job);
  reconcileStaleRunningJob(job);
  job.recoveryState = getRunRecoveryState(job);
  if (job.taskType === "agent-task") return job;
  const progress = readProgress(job.id);
  if (progress) job.progress = progress;
  if (!job.remote && job.pauseSupported && ["queued", "running"].includes(job.status)) {
    const requested = fs.existsSync(pausePath(job.id));
    const paused = job.progress?.phase === "paused";
    job.pauseState = requested ? (paused ? "paused" : "pausing") : (paused ? "resuming" : undefined);
  }

  // Running / cancelled / incomplete: merge progress + artifacts so history
  // shows cases that already finished device/judge even without summary.json.
  const needsHarvest =
    job.status === "running" ||
    job.status === "queued" ||
    job.status === "cancelled" ||
    !job.results?.length ||
    job.results.some((r) => !r.run_dir);
  if (needsHarvest && !job.remote) {
    const harvested = harvestJobResults(job, false);
    if (harvested.length) {
      recountJob(job, harvested);
    }
  }

  if (includeMetrics && Array.isArray(job.results)) {
    job.results = withCaseMetrics(job.results);
  }
  job.completed = hasCompletedRun(job);
  return job;
}

export function readJob(id: string, { includeAgentTasks = false, includeMetrics = true } = {}): JobMeta | null {
  const job = readStoredRunJob(id);
  return job && (job.taskType !== "agent-task" || includeAgentTasks) ? hydrateJob(job, includeMetrics) : null;
}

export function readJobDashboardNote(id: string): string {
  try {
    return fs.readFileSync(path.join(jobDir(id), "dashboard-note.txt"), "utf8");
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return "";
    throw error;
  }
}

export function setJobDashboardNote(id: string, note: string): boolean {
  if (!id.startsWith("job_") || safeId(id) !== id) return false;
  const job = readStoredRunJob(id);
  if (!job || job.id !== id || job.demo || job.taskType === "agent-task" || job.status === "scheduled" || job.status === "queued" || job.status === "running") return false;

  const destination = path.join(jobDir(id), "dashboard-note.txt");
  if (!note) {
    fs.rmSync(destination, { force: true });
    return true;
  }
  const temporary = path.join(jobDir(id), `dashboard-note-${randomUUID()}.tmp`);
  try {
    fs.writeFileSync(temporary, note, { encoding: "utf8", flag: "wx" });
    fs.renameSync(temporary, destination);
  } finally {
    fs.rmSync(temporary, { force: true });
  }
  return true;
}

export function setJobCaseVerdict(id: string, caseId: string, verdict: ManualCaseVerdict | null): boolean {
  const job = readStoredRunJob(id);
  if (!job) return false;
  if (job.demo || job.status === "scheduled" || job.status === "queued" || job.status === "running") {
    throw new Error("请在实际评测任务结束后标记结果");
  }
  const progress = readProgress(job.id) || job.progress;
  if (!job.results?.some((row) => row.case_id === caseId) &&
      !progress?.cases?.some((row) => row.case_id === caseId)) return false;

  if (verdict === null) {
    const manualVerdicts = { ...job.manualVerdicts };
    delete manualVerdicts[caseId];
    job.manualVerdicts = Object.keys(manualVerdicts).length ? manualVerdicts : undefined;
  } else {
    job.manualVerdicts = { ...job.manualVerdicts, [caseId]: verdict };
  }
  job.progress = progress;
  writeFinishedJob(job);
  return true;
}

function hasCompletedRun(job: JobMeta): boolean {
  if (!["passed", "failed", "error"].includes(job.status) || !job.finishedAt) return false;
  if (job.demo) return Boolean(job.results?.length);

  const progress = job.progress;
  const resolvedIds = new Set((job.results ?? []).map((row) => row.case_id));
  if (progress && (
    progress.phase !== "finished" || progress.total < 1 || progress.cases?.length !== progress.total ||
    progress.cases.some((row) => !["passed", "failed", "error", "skipped"].includes(row.status) || !resolvedIds.has(row.case_id))
  )) return false;
  if (job.caseId && !job.caseId.split(",").every((value) => resolvedIds.has(value.trim()))) return false;

  // Remote completion is acknowledged by the active claim; the laptop clock may differ from the server.
  if (job.remote) return !job.error && Boolean(progress);

  const startedAt = Date.parse(job.startedAt || job.createdAt);
  if (!Number.isFinite(startedAt)) return false;
  // Neither completed progress nor a summary from an older attempt is enough.
  if (progress?.updated_at && Date.parse(progress.updated_at) >= startedAt) return true;
  if (!job.summaryPath) return false;
  const summary = readJsonFile(job.summaryPath);
  if (!summary || !Array.isArray(summary.results) || summary.results.length === 0) return false;
  return Date.parse(String(summary.finished_at ?? "")) >= startedAt;
}

function* storedRunJobs(): Generator<JobMeta> {
  const root = jobsRoot();
  if (!fs.existsSync(root)) return;
  for (const id of fs.readdirSync(root)) {
    const job = readStoredRunJob(id);
    if (job) yield job;
  }
}

export function listJobs({ includeMetrics = true, includeAgentTasks = false } = {}): JobMeta[] {
  return Array.from(storedRunJobs())
    .filter((job) => includeAgentTasks || job.taskType !== "agent-task")
    .map((job) => hydrateJob(job, includeMetrics))
    .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt));
}

export function listJobsForMetrics(...metrics: JobMetric[]): JobMeta[] {
  return Array.from(storedRunJobs())
    .filter((job) => job.taskType !== "agent-task")
    .map((job) => metrics.every((metric) => readJobMetric(job, metric) !== undefined) ? job : hydrateJob(job, false));
}

export function jobTargetsAgent(job: JobMeta, agentId: string): boolean {
  return (job.remote?.agentId ?? job.remote?.targetAgentId) === agentId;
}

function* activeRunJobs(agentId?: string, forDispatch = false): Generator<JobMeta> {
  for (const job of storedRunJobs()) {
    // An appointment never reserves the device. Only the nominated Agent's
    // signal/claim can see it, and only during its start window.
    if (job.status === "scheduled") {
      if (forDispatch && agentId && job.remote?.targetAgentId === agentId && startWindow(job.scheduledAt) === "due") yield job;
      continue;
    }
    if (job.status !== "queued" && job.status !== "running") continue;
    // Untargeted legacy jobs can be claimed by a free Agent, but don't reserve all devices.
    const unassigned = job.status === "queued" && job.remote && !job.remote.targetAgentId && !job.remote.agentId;
    if (agentId && !jobTargetsAgent(job, agentId) && !(forDispatch && unassigned)) continue;
    reconcileStaleRunningJob(job);
    if (job.status === "running" || job.status === "queued") yield job;
  }
}

export function listActiveRemoteJobs(agentId: string): JobMeta[] {
  const jobs = [...activeRunJobs(agentId, true)];
  // Never jump ahead of an immediate job that already owns the queue.
  const reserved = jobs.some((job) => job.status !== "scheduled" && jobTargetsAgent(job, agentId));
  return jobs.filter((job) => !reserved || job.status !== "scheduled")
    .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt));
}

export function agentHasActiveJob(agentId: string, includeQueued = false): boolean {
  for (const job of activeRunJobs(agentId)) {
    if (includeQueued || job.status === "running") return true;
  }
  return false;
}

function otherDeviceActivity(agentId: string): string | undefined {
  if (pendingUpdate(agentId)) return "该设备正在更新语音助手，请等待更新结束或选择其他设备。";
  if (liveBusy(agentId)) return "该设备正在实时体验，请结束体验或选择其他设备。";
  const connection = getAgentState(agentId)?.connectionId;
  if (connection && pendingAgentEnvCheck(agentId, connection)) return "该设备正在检查环境，请稍后再试或选择其他设备。";
}

export class DeviceBusyError extends Error {}

// Keep the check and the first queued write synchronous in the single cloud
// process. This also covers two tabs submitting before the first Agent claim.
function assertDeviceAvailable(agentId: string): void {
  if (agentHasActiveJob(agentId, true)) {
    throw new DeviceBusyError(`设备 ${agentId} 已有排队或运行中的任务，请等待任务结束或选择其他设备。`);
  }
  const reason = otherDeviceActivity(agentId);
  if (reason) throw new DeviceBusyError(reason);
}

function calculateJobVerdicts(job: JobMeta) {
  const results = new Map((job.results ?? []).map((row) => [row.case_id, row]));
  const progress = new Map((job.progress?.cases ?? []).map((row) => [row.case_id, row]));
  const caseIds = new Set([...results.keys(), ...progress.keys()]);
  const counts = caseIds.size
    ? { passed: 0, failed: 0, error: 0 }
    : { passed: job.passed ?? 0, failed: job.failed ?? 0, error: job.errors ?? 0 };
  for (const caseId of caseIds) {
    const status = getJobCaseStatus(results.get(caseId), progress.get(caseId), job.status, getManualCaseVerdict(job, caseId));
    if (status === "passed" || status === "failed" || status === "error") counts[status]++;
  }
  const scoredCount = counts.passed + counts.failed + counts.error;
  return {
    passed: counts.passed,
    failed: counts.failed,
    errors: counts.error,
    scoredCount,
    successRate: scoredCount > 0 ? counts.passed / scoredCount : null,
  };
}

function summarizeJobVerdicts(job: JobMeta) {
  const saved = readJobMetric<ReturnType<typeof calculateJobVerdicts>>(job, "case-success");
  if (saved) return saved;
  const verdicts = calculateJobVerdicts(job);
  saveJobMetric(job, "case-success", verdicts);
  return verdicts;
}

export function listJobSummaries() {
  const datasetLabels = new Map<string, EvaluationLabel | undefined>();
  return listJobs({ includeMetrics: false }).map((job) => {
    let evaluationLabel = job.evaluationLabel;
    if (!isEvaluationLabel(evaluationLabel)) {
      if (job.datasetId && !datasetLabels.has(job.datasetId)) {
        let label: unknown;
        try {
          label = getDataset(job.datasetId)?.label;
        } catch {
          // The saved task type is still available if dataset metadata is unreadable.
        }
        datasetLabels.set(job.datasetId, isEvaluationLabel(label) ? label : undefined);
      }
      evaluationLabel = datasetLabels.get(job.datasetId) ?? (job.taskType === "dialogue-voice" ? "dialogue-voice" : "sec-control");
    }
    const isDialogue = (job.taskType ?? evaluationLabel) === "dialogue-voice";
    const dialogue = isDialogue ? readDialogueMetrics(path.join(jobDir(job.id),"attempts",String(job.remote?.attempt || 1))) : undefined;
    return {
      id: job.id,
      datasetName: job.datasetName,
      evaluationLabel,
      isDialogue,
      dialogue: dialogue && {
        planned: dialogue.planned, success: dialogue.success, played: dialogue.played,
        asr: dialogue.asr.mean, firstAudio: dialogue.audio.mean, firstOutput: dialogue.segments.tail_to_output_ms.mean,
      },
      totalConcurrency: !job.demo && (job.taskType ?? evaluationLabel) === "sec-control"
        ? 1 + (job.background?.lanes.length ?? 0)
        : null,
      backend: job.backend,
      status: job.status,
      completed: job.completed,
      scheduledAt: job.scheduledAt,
      startedAt: job.startedAt,
      finishedAt: job.finishedAt,
      pauseState: job.pauseState,
      recoveryState: job.recoveryState,
      demo: job.demo,
      ...summarizeJobVerdicts(job),
      mediaPurged: job.mediaPurged,
      mediaBytesFreed: job.mediaBytesFreed,
    };
  });
}

export type JobSummary = ReturnType<typeof listJobSummaries>[number];

function findActiveRunJob(agentId?: string): JobMeta | null {
  let queued: JobMeta | null = null;
  for (const job of activeRunJobs(agentId)) {
    if (!agentId && job.taskType === "agent-task") continue;
    if (job.status === "running") return job;
    queued ??= job;
  }
  return queued;
}

export function hasActiveRunJob(): boolean {
  return !activeRunJobs().next().done;
}

export function readActiveRunJob(id?: string, agentId?: string): {job: JobMeta | null; busy?: boolean; reason?: string} {
  let job = id ? readStoredRunJob(id) : findActiveRunJob(agentId);
  if (agentId && id && (!job || !jobTargetsAgent(job, agentId) || !["running", "queued"].includes(job.status))) {
    job = findActiveRunJob(agentId);
  }
  if (job && job.status !== "queued" && job.status !== "running") job = null;
  if (job?.taskType === "agent-task") {
    return agentId ? { job: null, busy: true, reason: "该设备正在执行探索式评测，请等待任务结束或选择其他设备。" } : { job: null };
  }
  if (job) {
    const current = hydrateJob(job, true);
    if (current.status === "queued" || current.status === "running") return { job: current };
  }
  const reason = agentId && otherDeviceActivity(agentId);
  return reason ? { job: null, busy: true, reason } : { job: null };
}

function newJobId(): string {
  const d = new Date();
  const stamp = d.toISOString().replace(/[:.]/g, "-");
  return `job_${stamp}${cloudMode() ? `-${randomUUID().slice(0, 8)}` : ""}`;
}

export function queueCloudAgentTask(task: string, agentId?: string, selection?: AgentTaskSelection, options: AgentTaskOptions = { goal: "", useTextInterface: true }): JobMeta {
  const targetAgentId = selectReadyCloudAgent(agentId, { agentTask: true, agentTaskCoverage: Boolean(selection), agentTaskOptions: Boolean(options.goal || !options.useTextInterface) });
  assertDeviceAvailable(targetAgentId);
  const job: JobMeta = {
    id: newJobId(), taskType: "agent-task", agentTask: { task, selection, options, events: [] },
    datasetId: "", datasetName: "任务式评测", caseId: null, backend: "vl",
    status: "queued", createdAt: beijingIsoTimestamp(), results: [],
    remote: { attempt: 1, targetAgentId }, note: "已加入队列，等待指定现场 Agent 领取",
  };
  writeJob(job);
  console.info("[cloud-job] queued", {
    at: job.createdAt, jobId: job.id, agentId: targetAgentId, attempt: 1, taskType: job.taskType,
  });
  return job;
}

/** Bump when demo fixture set changes so local caches re-seed. */
const DEMO_FIXTURE_ID = "demo-two-cases-v3";

type DemoFixtureSpec = {
  fixtureDir: string;
  caseFolder: string;
};

/** Real packaged runs under web/fixtures/ (SYS2-009 pass + IQ-SCR-026 fail). */
function demoFixtureSpecs(): DemoFixtureSpec[] {
  const fixtures = path.join(repoRoot(), "web", "fixtures");
  return [
    { fixtureDir: path.join(fixtures, "demo_sys2_009"), caseFolder: "SYS2-009" },
    { fixtureDir: path.join(fixtures, "demo_iq_scr_026"), caseFolder: "IQ-SCR-026" },
  ];
}

function copyDirRecursive(src: string, dest: string): void {
  ensureDir(dest);
  for (const name of fs.readdirSync(src)) {
    const from = path.join(src, name);
    const to = path.join(dest, name);
    const st = fs.statSync(from);
    if (st.isDirectory()) copyDirRecursive(from, to);
    else fs.copyFileSync(from, to);
  }
}

function seedDemoCase(jobRoot: string, spec: DemoFixtureSpec): JobCaseResult {
  if (!fs.existsSync(spec.fixtureDir)) {
    throw new Error(`演示素材缺失: ${spec.fixtureDir}`);
  }
  const caseDir = path.join(jobRoot, spec.caseFolder);
  fs.rmSync(caseDir, { recursive: true, force: true });
  copyDirRecursive(spec.fixtureDir, caseDir);

  const caseJson = readJsonFile(path.join(caseDir, "case.json")) || {};
  const caseId = String(caseJson.case_id || spec.caseFolder);
  const caseName = String(caseJson.name || caseId);
  const evalJson = readJsonFile(path.join(caseDir, "evaluation.json"));
  const guiPassed = evalJson?.passed === true;

  return {
    case_id: caseId,
    name: caseName,
    passed: guiPassed,
    run_dir: caseDir,
    report_path: path.join(caseDir, "report.md"),
    evaluation_path: path.join(caseDir, "evaluation.json"),
    metrics: loadCaseMetricsBrief(caseDir),
  };
}

function isLegacyDemoLayout(dir: string, specs: DemoFixtureSpec[]): boolean {
  if (fs.existsSync(path.join(dir, "demo_case"))) return true;
  const existing = readStoredRunJob("job_demo_sample");
  if (!existing?.results?.length) return true;
  if (existing.results.length !== specs.length) return true;
  if (existing.results.some((r) => r.case_id === "demo_weather_001")) return true;
  const want = new Set(specs.map((s) => s.caseFolder));
  return existing.results.some((r) => !want.has(r.case_id));
}

/**
 * Seed a browsable multi-case demo job from packaged fixtures. MOS omitted.
 * Pass `{ force: true }` from「打开演示任务」so stale local caches are always replaced.
 */
export function ensureDemoJob(opts?: { force?: boolean }): JobMeta {
  const id = "job_demo_sample";
  const dir = jobDir(id);
  ensureDir(dir);
  const markerPath = path.join(dir, "DEMO_JOB.txt");
  const specs = demoFixtureSpecs();
  for (const s of specs) {
    if (!fs.existsSync(s.fixtureDir)) {
      throw new Error(
        `演示素材缺失: ${s.fixtureDir}。请确认已 git pull 且存在 web/fixtures/demo_sys2_009 与 demo_iq_scr_026。`
      );
    }
  }

  const markerOk =
    fs.existsSync(markerPath) &&
    fs.readFileSync(markerPath, "utf-8").trim() === DEMO_FIXTURE_ID;
  const casesPresent = specs.every((s) =>
    fs.existsSync(path.join(dir, s.caseFolder, "case.json"))
  );
  const needSeed =
    !!opts?.force ||
    !markerOk ||
    !casesPresent ||
    isLegacyDemoLayout(dir, specs);

  let results: JobCaseResult[];
  if (needSeed) {
    invalidateJobMetrics(id);
    // Drop legacy single-case layout (demo_case/ / weather demo).
    const legacy = path.join(dir, "demo_case");
    if (fs.existsSync(legacy)) fs.rmSync(legacy, { recursive: true, force: true });
    results = specs.map((s) => seedDemoCase(dir, s));
    fs.writeFileSync(markerPath, `${DEMO_FIXTURE_ID}\n`, "utf-8");
  } else {
    results = specs.map((s) => {
      const caseDir = path.join(dir, s.caseFolder);
      const caseJson = readJsonFile(path.join(caseDir, "case.json")) || {};
      const caseId = String(caseJson.case_id || s.caseFolder);
      const caseName = String(caseJson.name || caseId);
      const evalJson = readJsonFile(path.join(caseDir, "evaluation.json"));
      return {
        case_id: caseId,
        name: caseName,
        passed: evalJson?.passed === true,
        run_dir: caseDir,
        report_path: path.join(caseDir, "report.md"),
        evaluation_path: path.join(caseDir, "evaluation.json"),
        metrics: loadCaseMetricsBrief(caseDir),
      };
    });
  }

  const passed = results.filter((r) => r.passed === true).length;
  const failed = results.filter((r) => r.passed === false).length;

  const job: JobMeta = {
    id,
    datasetId: "demo_field_samples",
    datasetName: "现场样例演示（SYS2-009 + IQ-SCR-026）",
    caseId: null,
    backend: "vl",
    status: failed > 0 ? "failed" : "passed",
    completed: true,
    createdAt: "2026-11-24T12:36:22.000Z",
    finishedAt: "2026-11-24T12:40:05.000Z",
    demo: true,
    note: "SYS2-009（GUI PASS，时延≈1.2s 按截帧估算）+ IQ-SCR-026（GUI FAIL，ASR 热锅榜≠热播榜）；MOS 跳过",
    results,
    passed,
    failed,
    errors: 0,
  };
  writeJob(job);
  return job;
}

export function createAndStartJob(opts: {
  scheduledAt?: string;
  datasetId: string;
  agentId?: string;
  background?: BackgroundPlan;
  caseId?: string | null;
  backend?: "auto" | "vl" | "mock";
  forceDemo?: boolean;
  params?: RunParamOverrides;
}): JobMeta {
  const scheduledAt = opts.scheduledAt === undefined ? undefined : parseScheduledStart(opts.scheduledAt);
  if (scheduledAt && (!cloudMode() || !opts.agentId || opts.forceDemo || process.env.ECHO_EVAL_DEMO === "1")) {
    throw new Error("定时测试必须指定云端现场设备");
  }
  if (opts.forceDemo || process.env.ECHO_EVAL_DEMO === "1") {
    return ensureDemoJob();
  }
  if (!cloudMode()) {
    if (hasActiveAgentTask()) throw new Error("任务式评测正在使用 S50，请先停止后再开测");
    // Calibration is only available on the local runner.
    // eslint-disable-next-line @typescript-eslint/no-require-imports -- break jobs↔calibrate-jobs cycle
    const { hasActiveCalibrateJob } = require("./calibrate-jobs") as typeof import("./calibrate-jobs");
    if (hasActiveCalibrateJob()) {
      throw new Error("有预置校准任务正在运行，请先停止后再开测（设备互斥）");
    }
    if (hasActiveRunJob()) throw new Error("已有测试任务在运行");
  }

  const { meta: ds, absolutePath: datasetPath } = resolveDownload(opts.datasetId);
  const taskType = ds.kind || "sec-control";
  if (opts.background) {
    if (taskType !== "sec-control") throw Error("背景流仅支持秒控任务");
    validateBackgroundPlan(opts.background);
  }
  const backend = opts.backend || "auto";
  const params = sanitizeOverrides(opts.params);
  if (cloudMode() && taskType === "sec-control" && !params.use_text_interface) {
    params.asr_semantic_enabled ??= true;
  } else {
    delete params.asr_semantic_enabled;
  }
  if (taskType !== "dialogue-voice") {
    delete params.dialogue_voiceprint;
    delete params.voiceprint_grouping;
  }
  const targetAgentId = cloudMode()
    ? selectReadyCloudAgent(opts.agentId, { voiceprintBatch: params.dialogue_voiceprint === true,
        wakeCheckControl: needsWakeCheckControl({ taskType, backend, params }) })
    : undefined;

  if (ds.kind === "dialogue-voice" && !targetAgentId) throw Error("主对话云端任务需要 Windows Agent");
  if (scheduledAt && targetAgentId) {
    for (const existing of storedRunJobs()) {
      if (existing.status === "scheduled" && existing.scheduledAt === scheduledAt && jobTargetsAgent(existing, targetAgentId)) {
        throw new DeviceBusyError("这台设备在该时间已有预约，请在任务管理中查看");
      }
    }
  } else if (targetAgentId) assertDeviceAvailable(targetAgentId);
  const id = newJobId();
  const dir = jobDir(id);
  ensureDir(dir);
  const datasetSourcePath = path.join(dir, `dataset${path.extname(datasetPath).toLowerCase()}`);
  fs.copyFileSync(datasetPath, datasetSourcePath);
  const logPath = path.join(dir, "run.log");
  if (ds.kind === "dialogue-voice") params.dialogue_adb_wake ??= true;
  else if (targetAgentId) {
    params.judge_frame_change_threshold_pct ??= readRunParamDefaults().judge_frame_change_threshold_pct;
  }

  const job: JobMeta = {
    id,
    datasetId: ds.id,
    taskType,
    ...(opts.background ? {background: opts.background} : {}),
    evaluationLabel: isEvaluationLabel(ds.label) ? ds.label : undefined,
    datasetSha256: ds.sha256,
    datasetName: ds.name,
    datasetSourcePath,
    caseId: opts.caseId || null,
    backend,
    status: "queued",
    createdAt: beijingIsoTimestamp(),
    logPath,
    results: [],
    params,
    pauseSupported: true,
    ...(targetAgentId ? { remote: { attempt: 1, targetAgentId }, note: "已加入队列，等待指定现场 Agent 领取" } : {}),
  };
  if (scheduledAt && targetAgentId) {
    job.status = "scheduled";
    job.scheduledAt = scheduledAt;
    job.note = `仅执行一次，预约后可关闭网页。请保持 Agent 在线并连接 S50。设备忙碌或离线时最多等待 ${startGraceMinutes} 分钟。`;
    persistJob(job);
    return job;
  }
  writeJob(job);
  if (job.remote) {
    console.info("[cloud-job] queued", { at: job.createdAt, jobId: job.id, agentId: job.remote.targetAgentId, attempt: job.remote.attempt, backend: job.backend });
    return job;
  }

  const configPath = materializeJobConfig(path.join(dir, "device.override.json"), params);

  const root = repoRoot();
  const args = [
    "-m",
    "echo_eval",
    "run",
    "--config",
    configPath,
    "--excel",
    datasetSourcePath,
    "--backend",
    job.backend,
  ];
  if (job.caseId) {
    args.push("--case-id", job.caseId);
  }

  job.status = "running";
  job.startedAt = beijingIsoTimestamp();
  writeJob(job);

  const progressPath = path.join(dir, "progress.json");
  const logFd = fs.openSync(logPath, "a");
  const child = spawn(pythonBin(), args, {
    cwd: root,
    env: pythonChildEnv({
      ECHO_EVAL_PROGRESS_FILE: progressPath,
      ECHO_EVAL_PAUSE_FILE: pausePath(id),
      ECHO_EVAL_APP_CLEANUP_FILE: appCleanupPath(id),
    }),
    stdio: ["ignore", logFd, logFd],
    windowsHide: true,
  });
  live.set(id, child);
  job.pid = child.pid;
  writeJob(job);

  child.on("close", (code) => {
    if (live.get(id) === child) live.delete(id);
    fs.closeSync(logFd);
    // Read raw job.json (avoid harvest side-effects before merging summary).
    const rawPath = path.join(jobDir(id), "job.json");
    if (!fs.existsSync(rawPath)) return;
    let latest: JobMeta = job;
    try {
      latest = JSON.parse(fs.readFileSync(rawPath, "utf-8")) as JobMeta;
    } catch {
      latest = { ...job };
    }
    if (latest.pid !== child.pid) return;
    fs.rmSync(pausePath(id), { force: true });
    latest.finishedAt = beijingIsoTimestamp();
    latest.progress = readProgress(id);

    // Parse summary from log or newest batch summary
    try {
      const log = fs.readFileSync(logPath, "utf-8");
      const m = log.match(/summary_path:\s*(.+)/);
      if (m) {
        latest.summaryPath = m[1].trim();
        if (fs.existsSync(latest.summaryPath)) {
          const summary = JSON.parse(fs.readFileSync(latest.summaryPath, "utf-8")) as {
            passed?: number;
            failed?: number;
            errors?: number;
            results?: JobCaseResult[];
          };
          latest.passed = summary.passed ?? 0;
          latest.failed = summary.failed ?? 0;
          latest.errors = summary.errors ?? 0;
          latest.results = summary.results || [];
        }
      }
    } catch (e) {
      latest.error = String(e);
    }

    // Always harvest partial cases (cancel mid-run, missing summary, empty run_dir).
    const harvested = harvestJobResults(latest);
    if (harvested.length) {
      // Prefer summary rows when present; fill gaps from harvest.
      if (latest.results?.length) {
        const byId = new Map(latest.results.map((r) => [r.case_id, r]));
        for (const h of harvested) {
          const cur = byId.get(h.case_id);
          if (!cur) byId.set(h.case_id, h);
          else if (!cur.run_dir && h.run_dir) byId.set(h.case_id, { ...cur, ...h, passed: cur.passed ?? h.passed });
        }
        recountJob(latest, Array.from(byId.values()));
      } else {
        recountJob(latest, harvested);
      }
    }

    if (latest.status === "cancelled") {
      latest.progress = markProgressInterrupted(
        latest.progress || readProgress(id),
        "已停止"
      );
      if (latest.progress) writeProgress(id, latest.progress);
      writeFinishedJob(latest);
      return;
    }
    if (code === 0) latest.status = "passed";
    else if ((latest.failed || 0) > 0 && (latest.errors || 0) === 0) latest.status = "failed";
    else if (code && code !== 0) {
      latest.status = (latest.errors || 0) > 0 || !latest.results.length ? "error" : "failed";
      if (!latest.error) latest.error = `进程退出码 ${code}`;
    } else latest.status = "failed";
    writeFinishedJob(latest);
  });

  return job;
}

function rerunTargetAgent(job: JobMeta): string {
  const target = job.remote?.targetAgentId;
  if (target && !getCloudAgent(target)?.enabled) {
    throw new Error(`原任务指定的现场 Agent（${target}）已停用或删除，请恢复该设备后再重跑`);
  }
  const previous = job.remote?.agentId;
  const agentId = target ?? (previous && getCloudAgent(previous)?.enabled ? previous : undefined);
  const wakeCheckControl = needsWakeCheckControl(job);
  const voiceprintBatch = job.params?.dialogue_voiceprint === true;
  if (!agentId) return selectReadyCloudAgent(undefined, { wakeCheckControl, voiceprintBatch });
  const state = wakeCheckControl || voiceprintBatch ? getAgentState(agentId) : null;
  if (voiceprintBatch && state && !state.voiceprintBatch) {
    throw new Error("重跑前请更新现场 Agent 并准备声纹注册音频");
  }
  if (wakeCheckControl && state && state.wakeCheckControl !== true) {
    throw new Error("原任务的现场 Agent 不支持所选唤醒确认方式，请更新 Agent");
  }
  return agentId;
}

/**
 * Re-run selected cases inside an existing job and **overwrite** those rows
 * in job.results (no child job).
 */
export function rerunJobOverwrite(
  jobId: string,
  { mode, caseId }: { mode: JobRerunMode; caseId?: string }
): JobMeta {
  if (!cloudMode()) {
    if (hasActiveAgentTask()) throw new Error("任务式评测正在使用 S50，请先停止后再重跑");
    if (hasActiveRunJob()) throw new Error("已有测试任务在运行，请先停止");
    // eslint-disable-next-line @typescript-eslint/no-require-imports -- break jobs↔calibrate-jobs cycle
    const { hasActiveCalibrateJob } = require("./calibrate-jobs") as typeof import("./calibrate-jobs");
    if (hasActiveCalibrateJob()) throw new Error("有预置校准任务正在运行，请先停止");
  }

  const job = readJob(jobId);
  if (!job) throw new Error("任务不存在");
  if (job.demo) throw new Error("演示任务不可重跑");
  // Allow finished (passed/failed/error) and cancelled; block only in-flight.
  if (["scheduled", "queued", "running"].includes(job.status)) {
    throw new Error("预约或执行中的任务不可重跑");
  }
  const targetAgentId = job.remote || cloudMode() ? rerunTargetAgent(job) : undefined;
  if (targetAgentId) assertDeviceAvailable(targetAgentId);
  if (job.background) validateBackgroundPlan(job.background);

  const results = [...(job.results || [])];
  const previousProgress = readProgress(job.id) || job.progress;
  const resultById = new Map(results.map((row) => [row.case_id, row]));
  const progressById = new Map((previousProgress?.cases ?? []).map((row) => [row.case_id, row]));
  const originalCaseId = job.caseId;
  const datasetPath = resolveJobDataset(job);
  let caseIds: string[] = [];
  if (mode === "case") {
    const cid = (caseId || "").trim();
    if (!cid) throw new Error("缺少 caseId");
    // Any case id is allowed (pass / fail / error / never finished).
    caseIds = [cid];
  } else {
    const readScope = job.taskType === "dialogue-voice" ? [
      "import json, sys",
      "from echo_eval.cases.cloud_voice_dataset import case_ids",
      "print(json.dumps(case_ids(sys.argv[1], sys.argv[2])))",
    ].join("\n") : [
      "import json, sys",
      "from echo_eval.cases.excel_cases import load_cases",
      "print(json.dumps([case.case_id for case in load_cases(sys.argv[1], case_id=sys.argv[2] or None)]))",
    ].join("\n");
    const scope = spawnSync(pythonBin(), ["-B", "-c", readScope, datasetPath, originalCaseId || ""], {
      cwd: repoRoot(), env: pythonChildEnv(), encoding: "utf8", windowsHide: true, timeout: 15_000,
    });
    if (scope.error || scope.status !== 0) {
      const reason = scope.error?.message || (scope.stderr || scope.stdout || "").trim();
      throw new Error(`读取任务原始用例范围失败${reason ? `：${reason}` : ""}`);
    }
    const originalIds: string[] = JSON.parse(scope.stdout.trim().split(/\r?\n/).at(-1) ?? "[]");
    if (!originalIds.length) throw new Error("原评测集没有可执行的用例");
    caseIds = originalIds.filter((id) => {
      const result = resultById.get(id);
      const progress = progressById.get(id);
      if (mode === "pending") {
        return !hasJobCaseStarted(result, progress) && getJobCaseStatus(result, progress, job.status) === "pending";
      }
      const status = getJobCaseStatus(result, progress, job.status, getManualCaseVerdict(job, id));
      return mode === "non_success" ? status !== "passed" : status === mode;
    });
    if (!caseIds.length) {
      const messages = {
        pending: "任务范围内没有未执行用例",
        non_success: "任务范围内的用例已全部成功",
        failed: "任务范围内没有失败用例",
        error: "任务范围内没有错误用例",
      };
      throw new Error(messages[mode]);
    }
  }

  const dir = jobDir(job.id);
  ensureDir(dir);
  const datasetSourcePath = path.join(dir, `dataset${path.extname(datasetPath).toLowerCase()}`);
  if (datasetPath !== datasetSourcePath) fs.copyFileSync(datasetPath, datasetSourcePath);
  const logPath = job.logPath || path.join(dir, "run.log");
  const rerunIds = new Set(caseIds);
  const queuedAt = beijingIsoTimestamp();
  const pendingProgress = mergeProgressForRerun(previousProgress, {
    total: caseIds.length,
    done: 0,
    device_done: 0,
    judge_done: 0,
    current_index: 0,
    current_case_id: "",
    current_name: "",
    phase: "queued",
    phase_label: targetAgentId ? "等待指定现场 Agent 领取" : "排队中（覆盖重跑）",
    device_phase_label: "设备：等待开始",
    judge_phase_label: "评判：等待",
    updated_at: queuedAt,
    cases: caseIds.map((id, index) => ({
      index: index + 1,
      case_id: id,
      name: progressById.get(id)?.name ?? resultById.get(id)?.name ?? id,
      status: "pending",
      phase: "pending",
      phase_label: "等待设备执行",
      device_status: "pending",
      device_label: "等待",
      judge_status: "pending",
      judge_label: "等待",
      path_labels: progressById.get(id)?.path_labels ?? resultById.get(id)?.path_labels ?? [],
    })),
  }, caseIds);
  if (job.manualVerdicts) {
    for (const id of rerunIds) delete job.manualVerdicts[id];
  }
  if (targetAgentId) {
    job.progress = pendingProgress;
    if (pendingProgress) writeProgress(job.id, pendingProgress);
    recountJob(job, results.filter((row) => !rerunIds.has(row.case_id)));
    job.remote = { attempt: (job.remote?.attempt ?? 0) + 1, caseIds, targetAgentId };
    job.status = "queued";
    delete job.scheduledAt;
    job.completed = false;
    job.startedAt = job.finishedAt = job.error = undefined;
    job.datasetSourcePath = datasetSourcePath;
    job.pauseState = undefined;
    job.mediaPurged = false;
    job.note = "已加入队列，等待指定现场 Agent 领取";
    writeJob(job);
    console.info("[cloud-job] rerun queued", { at: new Date().toISOString(), jobId: job.id, agentId: targetAgentId, attempt: job.remote.attempt, caseCount: rerunIds.size });
    return job;
  }
  const params = sanitizeOverrides(job.params);
  // Jobs created before the text interface used voice input.
  params.use_text_interface ??= false;
  const configPath = materializeJobConfig(path.join(dir, "device.override.json"), params);
  const progressPath = path.join(dir, "progress.json");
  fs.rmSync(pausePath(job.id), { force: true });
  const selectionPath = path.join(dir, "rerun.case-ids.json");
  fs.writeFileSync(selectionPath, JSON.stringify(caseIds), "utf-8");
  const remainingResults = results.filter((row) => !rerunIds.has(row.case_id));

  // Keep the full case scope and clear old evidence for selected cases before starting.
  job.status = "running";
  job.completed = false;
  job.pauseSupported = true;
  job.startedAt = queuedAt;
  job.finishedAt = undefined;
  job.error = undefined;
  job.datasetSourcePath = datasetSourcePath;
  recountJob(job, remainingResults);
  job.progress = pendingProgress;
  if (pendingProgress) writeProgress(job.id, pendingProgress);
  writeJob(job);

  fs.appendFileSync(
    logPath,
    `\n[echo-eval] rerun overwrite mode=${mode} cases=${caseIds.join(",")}\n`,
    "utf-8"
  );
  const logStart = fs.statSync(logPath).size;

  const root = repoRoot();
  const args = [
    "-m",
    "echo_eval",
    "run",
    "--config",
    configPath,
    "--excel",
    datasetSourcePath,
    "--backend",
    job.backend,
    "--case-ids-file",
    selectionPath,
  ];

  const logFd = fs.openSync(logPath, "a");
  const child = spawn(pythonBin(), args, {
    cwd: root,
    env: pythonChildEnv({
      ECHO_EVAL_PROGRESS_FILE: progressPath,
      ECHO_EVAL_PAUSE_FILE: pausePath(job.id),
      ECHO_EVAL_APP_CLEANUP_FILE: appCleanupPath(job.id),
    }),
    stdio: ["ignore", logFd, logFd],
    windowsHide: true,
  });
  live.set(job.id, child);
  job.pid = child.pid;
  writeJob(job);

  child.on("close", (code) => {
    if (live.get(job.id) === child) live.delete(job.id);
    fs.closeSync(logFd);
    const rawPath = path.join(jobDir(job.id), "job.json");
    if (!fs.existsSync(rawPath)) return;
    let latest: JobMeta = job;
    try {
      latest = JSON.parse(fs.readFileSync(rawPath, "utf-8")) as JobMeta;
    } catch {
      latest = { ...job };
    }
    if (latest.pid !== child.pid) return;
    fs.rmSync(pausePath(job.id), { force: true });
    latest.finishedAt = beijingIsoTimestamp();
    latest.caseId = originalCaseId;

    let newRows: JobCaseResult[] = [];
    let fatalReason: string | undefined;
    try {
      const log = fs.readFileSync(logPath).subarray(logStart).toString("utf-8");
      fatalReason = log.match(/^run: FAIL\r?\n([^\r\n]+)/m)?.[1]?.trim();
      const matches = [...log.matchAll(/summary_path:\s*(.+)/g)];
      const lastSummary = matches.length ? matches[matches.length - 1][1].trim() : "";
      if (lastSummary && fs.existsSync(lastSummary)) {
        latest.summaryPath = lastSummary;
        const summary = JSON.parse(fs.readFileSync(lastSummary, "utf-8")) as {
          results?: JobCaseResult[];
        };
        newRows = summary.results || [];
      }
    } catch (e) {
      latest.error = String(e);
    }

    const interrupted = code !== 0 && !newRows.length;
    const interruptionReason = fatalReason
      ? `重跑中断，${fatalReason}`
      : `重跑中断（退出码 ${code ?? "未知"}）。详情见任务日志。`;
    let incomingProgress = readProgress(job.id) || pendingProgress;
    if (interrupted && latest.status !== "cancelled" && incomingProgress?.phase === "queued") {
      incomingProgress = {
        ...incomingProgress,
        phase: "error",
        phase_label: "重跑中断",
        cases: incomingProgress.cases.map((row) => rerunIds.has(row.case_id) && row.status === "pending"
          ? { ...row, status: "error", device_status: "error", judge_status: "skipped", error: interruptionReason }
          : row),
      };
    }
    latest.progress = mergeProgressForRerun(previousProgress, incomingProgress, caseIds);
    if (latest.progress) writeProgress(job.id, latest.progress);

    const byId = new Map(remainingResults.map((r) => [r.case_id, r]));
    for (const r of latest.results || []) {
      if (r?.case_id && !byId.has(r.case_id)) byId.set(r.case_id, r);
    }
    for (const row of newRows) {
      if (row?.case_id && rerunIds.has(row.case_id)) byId.set(row.case_id, row);
    }
    const harvested = harvestJobResults({
      ...latest,
      results: Array.from(byId.values()),
      progress: latest.progress,
    });
    for (const h of harvested) {
      if (rerunIds.has(h.case_id)) byId.set(h.case_id, h);
    }
    // Preserve original order when possible.
    const ordered: JobCaseResult[] = [];
    const seen = new Set<string>();
    for (const r of results) {
      const row = byId.get(r.case_id);
      if (row) {
        ordered.push(row);
        seen.add(r.case_id);
      }
    }
    for (const [id, row] of byId) {
      if (!seen.has(id)) ordered.push(row);
    }
    recountJob(latest, ordered);

    // Stop/cancel must win over exit-code status (same as createAndStartJob).
    if (latest.status === "cancelled") {
      latest.progress = markProgressInterrupted(
        latest.progress || readProgress(job.id),
        "已停止"
      );
      if (latest.progress) writeProgress(job.id, latest.progress);
      writeFinishedJob(latest);
      return;
    }

    latest.status = interrupted ? "error" : statusFromResults(latest, code);
    if (!latest.error && interrupted) {
      latest.error = interruptionReason;
    } else if (!latest.error && code === 2) {
      const rerunErrors = newRows.filter((row) => row.passed === null).length;
      latest.error = `本次重跑已完成，${rerunErrors} 条用例执行出错。可筛选「错误」查看详情。`;
    }
    writeFinishedJob(latest);
  });

  return job;
}

/** Subpaths under a case run_dir that dominate disk (safe to drop after judge). */
const PURGE_MEDIA_FILES = ["capture.mp4"] as const;
const PURGE_MEDIA_DIRS = [
  "frames",
  "asr_frames",
  "post_speech_frames",
  "steps",
  "mos_audio",
] as const;

function artifactsRoot(): string {
  return path.resolve(repoRoot(), "artifacts");
}

function isSafeArtifactsPath(abs: string): boolean {
  const root = artifactsRoot();
  const resolved = path.resolve(abs);
  if (resolved !== root && !resolved.startsWith(root + path.sep)) return false;
  const rel = path.relative(root, resolved).replace(/\\/g, "/");
  if (!rel || rel.startsWith("..")) return false;
  if (rel === "precondition_cache" || rel.startsWith("precondition_cache/")) return false;
  if (rel === "web/datasets" || rel.startsWith("web/datasets/")) return false;
  return true;
}

function rmPathBytes(target: string): number {
  if (!fs.existsSync(target)) return 0;
  let freed = 0;
  const st = fs.statSync(target);
  if (st.isFile()) {
    freed = st.size;
    fs.unlinkSync(target);
    return freed;
  }
  if (st.isDirectory()) {
    for (const name of fs.readdirSync(target)) {
      freed += rmPathBytes(path.join(target, name));
    }
    try {
      fs.rmdirSync(target);
    } catch {
      /* non-empty or race */
    }
  }
  return freed;
}

function collectJobRunDirs(job: JobMeta): string[] {
  const dirs = new Set<string>();
  for (const r of job.results || []) {
    const d = (r.run_dir || "").trim();
    if (d) dirs.add(path.resolve(d));
  }
  for (const c of job.progress?.cases || []) {
    const d = (c.run_dir || "").trim();
    if (d) dirs.add(path.resolve(d));
  }
  // Also rediscover under artifacts/ for partial jobs
  for (const r of harvestJobResults(job)) {
    const d = (r.run_dir || "").trim();
    if (d) dirs.add(path.resolve(d));
  }
  return [...dirs].filter((d) => isSafeArtifactsPath(d) && fs.existsSync(d));
}

export type PurgeMediaResult = {
  jobId: string;
  ok: boolean;
  skipped?: boolean;
  reason?: string;
  bytesFreed: number;
  pathsRemoved: number;
  job?: JobMeta;
};

/** Delete heavy media for one finished job; keep job.json + evaluation text. */
export function purgeJobMedia(id: string): PurgeMediaResult {
  const job = readJob(id);
  if (!job) {
    return { jobId: id, ok: false, reason: "not found", bytesFreed: 0, pathsRemoved: 0 };
  }
  if (job.status === "scheduled" || job.status === "queued" || job.status === "running") {
    return {
      jobId: id,
      ok: false,
      skipped: true,
      reason: "任务进行中，请先停止后再清理",
      bytesFreed: 0,
      pathsRemoved: 0,
      job,
    };
  }
  if (job.mediaPurged) {
    return {
      jobId: id,
      ok: true,
      skipped: true,
      reason: "媒体已清理过",
      bytesFreed: 0,
      pathsRemoved: 0,
      job,
    };
  }

  let bytesFreed = 0;
  let pathsRemoved = 0;
  for (const runDir of collectJobRunDirs(job)) {
    for (const name of PURGE_MEDIA_FILES) {
      const p = path.join(runDir, name);
      if (!isSafeArtifactsPath(p)) continue;
      const before = fs.existsSync(p);
      const n = rmPathBytes(p);
      if (n > 0 || before) {
        bytesFreed += n;
        pathsRemoved += 1;
      }
    }
    for (const name of PURGE_MEDIA_DIRS) {
      const p = path.join(runDir, name);
      if (!isSafeArtifactsPath(p)) continue;
      if (!fs.existsSync(p)) continue;
      bytesFreed += rmPathBytes(p);
      pathsRemoved += 1;
    }
  }

  job.mediaPurged = true;
  job.mediaPurgedAt = beijingIsoTimestamp();
  job.mediaBytesFreed = (job.mediaBytesFreed || 0) + bytesFreed;
  writeJob(job);
  return { jobId: id, ok: true, bytesFreed, pathsRemoved, job };
}

/** Purge media for all finished jobs (not running/queued). */
export function purgeAllFinishedJobMedia(): {
  results: PurgeMediaResult[];
  bytesFreed: number;
  purged: number;
  skipped: number;
} {
  const results: PurgeMediaResult[] = [];
  let bytesFreed = 0;
  let purged = 0;
  let skipped = 0;
  for (const job of listJobs()) {
    const r = purgeJobMedia(job.id);
    results.push(r);
    bytesFreed += r.bytesFreed;
    if (r.skipped || !r.ok) skipped += 1;
    else purged += 1;
  }
  return { results, bytesFreed, purged, skipped };
}

export function formatBytes(n: number): string {
  if (!n || n < 0) return "0 B";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function cancelJob(id: string, options?: { includeAgentTasks?: boolean; scheduleOnly?: boolean }): JobMeta | null {
  const job = readJob(id, options);
  if (!job) return null;
  if (options?.scheduleOnly && job.status !== "scheduled") throw new Error("预约状态已变化，请刷新后查看任务");
  if (job.demo || !["scheduled", "queued", "running"].includes(job.status)) return job;
  if (job.remote) {
    const alreadyStopping = job.remote.command === "stop";
    if (job.status === "queued" || job.status === "scheduled") {
      job.status = "cancelled";
      job.finishedAt = beijingIsoTimestamp();
      delete job.note;
    } else {
      job.remote.command = "stop";
      job.note = "已请求停止，等待现场执行端确认";
    }
    delete job.pauseState;
    job.recoveryState = getRunRecoveryState(job);
    writeJob(job);
    if (!alreadyStopping) {
      const event = job.status === "cancelled" ? "queued job cancelled" : "stop requested";
      console.info(`[cloud-job] ${event}`, { at: new Date().toISOString(), jobId: id, agentId: job.remote.agentId ?? job.remote.targetAgentId });
    }
    return job;
  }
  if (!killJobProcess(live.get(id), job.pid)) {
    throw new Error("测试任务进程仍在运行，停止失败，请重试");
  }
  cleanupStoppedJobApps(job);
  fs.rmSync(pausePath(id), { force: true });
  delete job.pauseState;
  job.progress = readProgress(id) || job.progress;
  const harvested = harvestJobResults(job);
  if (harvested.length) recountJob(job, harvested);
  job.status = "cancelled";
  job.finishedAt = beijingIsoTimestamp();
  job.progress = markProgressInterrupted(job.progress);
  if (job.progress) writeProgress(id, job.progress);
  writeFinishedJob(job);
  live.delete(id);
  return job;
}

export function setJobPaused(id: string, paused: boolean): JobMeta | null {
  const job = readJob(id);
  if (!job) return null;
  if (!job.pauseSupported || job.demo || !["queued", "running"].includes(job.status)) {
    throw new Error("当前任务无法暂停或继续");
  }
  if (paused && ["judging", "finished"].includes(job.progress?.phase || "")) {
    throw new Error("设备用例已执行完毕，当前只剩后台评判");
  }
  if (job.remote) {
    if (job.remote.command === "stop") throw new Error("任务正在停止");
    const previousCommand = job.remote.command;
    job.remote.command = paused ? "pause" : undefined;
    job.pauseState = paused ? "pausing" : job.status === "running" ? "resuming" : undefined;
    writeJob(job);
    if (previousCommand !== job.remote.command) {
      const event = paused ? "pause requested" : "resume requested";
      console.info(`[cloud-job] ${event}`, { at: new Date().toISOString(), jobId: id, agentId: job.remote.agentId ?? job.remote.targetAgentId });
    }
    return job;
  }
  if (paused) fs.writeFileSync(pausePath(id), "");
  else fs.rmSync(pausePath(id), { force: true });
  return readJob(id);
}

export function getCaseDetail(jobId: string, caseId: string, job = readJob(jobId)) {
  if (!job) return null;
  let row = job.results.find((r) => r.case_id === caseId);
  const progress = job.progress?.cases?.find((c) => c.case_id === caseId);
  let runDir = (currentCaseDirectory(row, progress) || "").trim();
  if (!runDir || !fs.existsSync(runDir)) {
    if (job.remote || progress?.path_labels !== undefined || row?.path_labels !== undefined ||
        (progress && !runDir && row?.run_dir)) return null;
    runDir = findCaseRunDir(caseId, job.startedAt || job.createdAt);
  }
  if (!runDir || !fs.existsSync(runDir)) return null;
  if (!row) {
    row = {
      case_id: caseId,
      name: caseId,
      passed: null,
      run_dir: runDir,
    };
  } else if (row.run_dir !== runDir) {
    row = { ...row, run_dir: runDir };
  }
  const readJson = (name: string) => {
    const p = path.join(runDir, name);
    if (!fs.existsSync(p)) return null;
    try {
      return JSON.parse(fs.readFileSync(p, "utf-8"));
    } catch {
      return null;
    }
  };

  const framesDir = path.join(runDir, "frames");
  const frames = fs.existsSync(framesDir)
    ? fs
        .readdirSync(framesDir)
        .filter((f) => /\.(png|jpg|jpeg|webp)$/i.test(f))
        .sort()
        .map((f) => `/api/artifacts?job=${encodeURIComponent(jobId)}&case=${encodeURIComponent(caseId)}&file=frames/${encodeURIComponent(f)}`)
    : [];

  const stepsDir = path.join(runDir, "steps");
  const audios = fs.existsSync(stepsDir)
    ? fs
        .readdirSync(stepsDir)
        .filter((f) => /\.wav$/i.test(f))
        .sort()
        .map((f) => ({
          name: f,
          url: `/api/artifacts?job=${encodeURIComponent(jobId)}&case=${encodeURIComponent(caseId)}&file=steps/${encodeURIComponent(f)}`,
        }))
    : [];

  const reportPath = path.join(runDir, "report.md");
  const report = fs.existsSync(reportPath) ? fs.readFileSync(reportPath, "utf-8") : "";

  const asrSummary = readJson("asr_summary.json") || (readJson("run_meta.json") as { asr?: unknown } | null)?.asr || null;
  const latencySummary =
    readJson("latency_summary.json") ||
    (readJson("run_meta.json") as { latency?: unknown } | null)?.latency ||
    null;
  const mosSummary =
    readJson("mos_summary.json") ||
    (readJson("run_meta.json") as { mos?: unknown } | null)?.mos ||
    null;

  const asrFrames = listMediaUrls(runDir, jobId, caseId, "asr_frames", /\.(png|jpg|jpeg|webp)$/i);
  const postSpeechFrames = listMediaUrls(
    runDir,
    jobId,
    caseId,
    "post_speech_frames",
    /\.(png|jpg|jpeg|webp)$/i
  );
  const mosAudios = listMediaUrls(runDir, jobId, caseId, "mos_audio", /\.wav$/i);
  const utteranceLogs = Object.fromEntries(
    listMediaUrls(runDir, jobId, caseId, "utterance_logs", /^step-[1-9][0-9]*\.log$/)
      .map(({ name, url }) => [Number(name.slice(5, -4)), url]),
  );

  const capturePath = path.join(runDir, "capture.mp4");
  const video = fs.existsSync(capturePath)
    ? {
        name: "capture.mp4",
        url: `/api/artifacts?job=${encodeURIComponent(jobId)}&case=${encodeURIComponent(caseId)}&file=capture.mp4`,
      }
    : null;

  return {
    job,
    result: { ...row, metrics: loadCaseMetricsBrief(runDir) || row.metrics },
    caseJson: readJson("case.json"),
    evaluation: readJson("evaluation.json"),
    timeline: readJson("timeline.json"),
    runMeta: readJson("run_meta.json"),
    asr: asrSummary,
    latency: latencySummary,
    mos: mosSummary,
    asrFrames: asrFrames.length ? asrFrames : postSpeechFrames,
    mosAudios,
    utteranceLogs,
    frames,
    audios,
    video,
    report,
  };
}
