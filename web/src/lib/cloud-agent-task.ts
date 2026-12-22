import fs from "node:fs/promises";
import path from "node:path";
import { isFinalAgentVerification, type AgentCandidate, type AgentCoverage, type AgentEvent, type AgentStepVerdict, type AgentTaskHistoryPage, type AgentTaskOptions, type AgentTaskSelection, type AgentTaskStatus, type AgentTaskSummary, type AgentTaskView } from "./agent-task-types";
import type { CloudSecperfEvidence, SecPerfRawLogs } from "./secperf-cloud-types";
import { cloudMode } from "./cloud-mode";
import { cancelJob, jobDir, jobTargetsAgent, listJobs, queueCloudAgentTask, readJob, writeJob, type JobMeta } from "./jobs";

const taskIdPattern = /^job_[0-9A-Za-z_-]{1,96}$/;
const maxSteps = 12;
const maxAttempts = 4;
const maxCoverageSteps = 24;
const maxEvents = 2 + maxSteps * (2 + 2 * maxAttempts);
const maxRawLogLines = 64;
const maxRawLogChars = 24_000;
const imageNamePattern = /^(?:initial|step-(?:0[1-9]|1[0-2])-attempt-0[1-4])\.png$/;
const coverageImageNamePattern = /^(?:initial|restore)-[0-9]{2}-0[1-4]\.png$|^(?:before-[0-9]{2,3}|step-(?:0[1-9]|1[0-9]|2[0-4])-attempt-0[1-4])\.png$/;
const statusByJob: Record<JobMeta["status"], AgentTaskStatus> = {
  scheduled: "queued", queued: "queued", running: "running", passed: "succeeded",
  failed: "interrupted", error: "error", cancelled: "cancelled",
};

function integerInRange(value: unknown, min: number, max: number): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= min && value <= max;
}

function eventText(value: unknown, max: number): value is string {
  return typeof value === "string" && value.length <= max * 2 && Array.from(value).length <= max &&
    value.trim().length > 0 && !value.includes("\0");
}

export function agentTaskImagePath(job: JobMeta, image: string): string | null {
  if (job.taskType !== "agent-task" || !job.remote) return null;
  if (!(job.agentTask?.selection ? coverageImageNamePattern : imageNamePattern).test(image)) return null;
  return path.join(jobDir(job.id), "attempts", String(job.remote.attempt), "agent-task", image);
}

function parseEvent(value: unknown): AgentEvent | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const row = value as Record<string, unknown>;
  const { type, at, step, attempt, image, outcome, elapsedMs, utterance, expected, reason } = row;
  if (!eventText(at, 60) || !Number.isFinite(Date.parse(at))) return null;
  if (elapsedMs !== undefined && !integerInRange(elapsedMs, 0, Number.MAX_SAFE_INTEGER)) return null;
  const timing = { at, ...(typeof elapsedMs === "number" ? { elapsedMs } : {}) };

  if (type === "result") {
    if (outcome !== "succeeded" && outcome !== "interrupted" && outcome !== "cancelled" && outcome !== "error") {
      return null;
    }
    if (step !== undefined && !integerInRange(step, 1, maxSteps)) return null;
    if (typeof reason !== "string" || !reason.trim() || reason.includes("\0")) return null;
    return { type, ...timing, ...(typeof step === "number" ? { step } : {}), outcome, reason: reason.slice(0, 2000) };
  }

  if (type === "screenshot" && step === 0 && attempt === undefined && image === "initial.png") {
    return { type, ...timing, step, image };
  }
  if (!integerInRange(step, 1, maxSteps)) return null;
  if (type === "step" && eventText(utterance, 120) && eventText(expected, 300)) {
    return { type, ...timing, step, utterance, expected };
  }
  if (type === "dispatch") return { type, ...timing, step };
  if (!integerInRange(attempt, 1, maxAttempts)) return null;
  const expectedImage = `step-${String(step).padStart(2, "0")}-attempt-${String(attempt).padStart(2, "0")}.png`;
  if (image !== expectedImage) return null;
  if (type === "screenshot") return { type, ...timing, step, attempt, image };
  if (type === "verification" && (outcome === "passed" || outcome === "failed") && eventText(reason, 600)) {
    return { type, ...timing, step, attempt, image, outcome, reason };
  }
  return null;
}

const coverageFields = ["discovered", "executed", "passed", "failed", "inconclusive", "skipped"] as const;
const cloudStatuses = {
  session_status: ["matched", "unavailable", "ambiguous", "unconfirmed"],
  screenshot_status: ["uploaded", "failed", "not_started", "not_observed"],
  request_status: ["sent_with_image", "sent_without_image", "sent_image_unverified", "submitted", "not_observed"],
  reply_status: ["received", "not_observed"],
  execution_status: ["succeeded", "failed", "started", "not_observed"],
} as const;
const cloudTextFields = [
  "client_session_id", "screenshot_reason", "screenshot_file_uuid", "request_file_uuid",
  "reply_message_type", "reply_task_id", "execution_plan", "observed_at", "screenshot_at",
  "assembly_ended_at", "submitted_at", "request_at", "reply_at", "first_output_at",
  "sdk_tx_at", "sdk_first_response_at",
  "execution_started_at", "execution_finished_at", "execution_feedback_at",
] as const;

function recordOf(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function parseCoverage(value: unknown): AgentCoverage | undefined {
  const row = recordOf(value);
  if (!row || !coverageFields.every((key) => integerInRange(row[key], 0, Number.MAX_SAFE_INTEGER))) return;
  return Object.fromEntries(coverageFields.map((key) => [key, row[key]])) as AgentCoverage;
}

function parseCandidate(value: unknown): AgentCandidate | null {
  const row = recordOf(value);
  if (!row) return null;
  const { target, action, utterance, expected, direction, blockedReason, candidateId } = row;
  if (!eventText(target, 120) || !eventText(utterance, 80) || !eventText(expected, 300)) return null;
  if (action !== "click" && action !== "scroll" && action !== "reveal" && action !== "media" && action !== "search") return null;
  if (action === "scroll" && (typeof direction !== "string" || !["up", "down", "left", "right"].includes(direction))) return null;
  return {
    target, action, utterance, expected,
    ...(typeof direction === "string" && direction ? { direction } : {}),
    ...(eventText(blockedReason, 240) ? { blockedReason } : {}),
    ...(eventText(candidateId, 120) ? { candidateId } : {}),
    ...(row.goalRole === "target" || row.goalRole === "explore" ? { goalRole: row.goalRole } : {}),
  };
}

function parseRawLogs(value: unknown): SecPerfRawLogs | undefined {
  const row = recordOf(value);
  const lines = row?.raw_log_lines;
  if (!Array.isArray(lines) || lines.length > maxRawLogLines) return;
  let remaining = maxRawLogChars;
  if (!lines.every((line): line is string => {
    if (!eventText(line, remaining - 1)) return false;
    remaining -= Array.from(line).length + 1;
    return true;
  })) return;
  const omitted = row?.raw_log_omitted;
  return { raw_log_lines: lines,
    ...(integerInRange(omitted, 0, Number.MAX_SAFE_INTEGER) ? { raw_log_omitted: omitted } : {}) };
}

function parseCloudEvidence(value: unknown): CloudSecperfEvidence | undefined {
  const row = recordOf(value);
  if (!row) return;
  const output: Record<string, unknown> = {};
  for (const [key, allowed] of Object.entries(cloudStatuses)) {
    const status = row[key];
    if (typeof status !== "string" || !(allowed as readonly string[]).includes(status)) return;
    output[key] = status;
  }
  for (const key of cloudTextFields) {
    if (typeof row[key] === "string") output[key] = row[key].slice(0, 600);
  }
  if (integerInRange(row.screenshot_bytes, 0, Number.MAX_SAFE_INTEGER)) output.screenshot_bytes = row.screenshot_bytes;
  if (integerInRange(row.wss_first_output_ms, 0, Number.MAX_SAFE_INTEGER)) {
    output.wss_first_output_ms = row.wss_first_output_ms;
  }
  if (typeof row.sdk_first_response_ms === "number" && Number.isFinite(row.sdk_first_response_ms) &&
      row.sdk_first_response_ms >= 0) {
    output.sdk_first_response_ms = row.sdk_first_response_ms;
  }
  if (typeof row.wss_output_status === "string" &&
      ["measured", "status_only", "no_output", "ambiguous_request", "ambiguous_window", "unmatched_request"].includes(row.wss_output_status)) {
    output.wss_output_status = row.wss_output_status;
  }
  if (row.wss_match === "session_id" || row.wss_match === "time_window") output.wss_match = row.wss_match;
  if (typeof row.execution_match === "string" && ["trace", "session_id", "window"].includes(row.execution_match)) {
    output.execution_match = row.execution_match;
  }
  if (Array.isArray(row.execution_actions)) {
    output.execution_actions = row.execution_actions.filter((action): action is string => eventText(action, 240)).slice(0, 48);
  }
  return { ...output, ...parseRawLogs(row) } as CloudSecperfEvidence;
}

function parseCoverageEvent(value: unknown): AgentEvent | null {
  const row = recordOf(value);
  if (!row) return null;
  const { type, at, step, attempt, outcome, elapsedMs, utterance, expected, reason, target, page, phase } = row;
  if (!eventText(at, 60) || !Number.isFinite(Date.parse(at))) return null;
  if (elapsedMs !== undefined && !integerInRange(elapsedMs, 0, Number.MAX_SAFE_INTEGER)) return null;
  const timing = { at, ...(typeof elapsedMs === "number" ? { elapsedMs } : {}) };
  const rawImage = row.image;
  const image = typeof rawImage === "string" && coverageImageNamePattern.test(rawImage) ? rawImage : undefined;
  if (rawImage !== undefined && image === undefined) return null;
  const coverage = parseCoverage(row.coverage);
  const warningList = Array.isArray(row.warnings)
    ? row.warnings.filter((warning): warning is string => eventText(warning, 600)).slice(0, 96)
    : undefined;
  const diagnostics = typeof row.error === "string" && eventText(row.error.slice(0, 2000), 2000)
    ? { error: row.error.slice(0, 2000) } : {};
  const stage = row.stage === "ready" || row.stage === "discovery" || row.stage === "verification" ? row.stage : undefined;

  if (type === "result") {
    const result = parseEvent(value);
    return result && (coverage ? { ...result, coverage } : result);
  }
  if (type === "entry" && (phase === "initial" || phase === "restore") && eventText(utterance, 80) &&
      (outcome === undefined || outcome === "passed" || outcome === "failed")) {
    return { type, ...timing, phase, utterance, outcome, image, ...(eventText(reason, 600) ? { reason } : {}) };
  }
  if (type === "discovery" && image && eventText(page, 120) && coverage &&
      Array.isArray(row.candidates) && row.candidates.length <= 96) {
    const candidates = row.candidates.map(parseCandidate);
    if (!candidates.every((candidate): candidate is AgentCandidate => candidate !== null)) return null;
    return { type, ...timing, image, page, candidates, coverage, ...(warningList ? { warnings: warningList } : {}) };
  }
  if (type === "screenshot" && image && (phase === "initial" || phase === "restore" || phase === "before")) {
    return { type, ...timing, phase, image, ...(phase === "initial" ? { step: 0 } : {}) };
  }
  if (type === "queue" && eventText(page, 120) && eventText(row.view, 160) &&
      integerInRange(row.remaining, 0, 10_000) && integerInRange(row.tested, 0, maxCoverageSteps) &&
      integerInRange(row.deferred, 0, 10_000)) {
    return {
      type, ...timing, page, view: row.view, remaining: row.remaining, tested: row.tested, deferred: row.deferred,
      ...(eventText(row.nextTarget, 120) ? { nextTarget: row.nextTarget } : {}),
    };
  }
  if (type === "model" && stage && (row.state === "started" || row.state === "retrying" ||
      row.state === "finished" || row.state === "failed")) {
    return {
      type, ...timing, stage, state: row.state,
      ...(integerInRange(step, 1, maxCoverageSteps) ? { step } : {}),
      ...(eventText(reason, 600) ? { reason } : {}), ...diagnostics,
    };
  }
  if (!integerInRange(step, 1, maxCoverageSteps)) return null;
  if (type === "step_error" && diagnostics.error) return { type, ...timing, step, stage, ...diagnostics };
  if (type === "step" && image && eventText(utterance, 80) && eventText(expected, 300) &&
      eventText(target, 120) && eventText(page, 120)) {
    return {
      type, ...timing, step, utterance, expected, target, page, image,
      ...(eventText(row.candidateId, 120) ? { candidateId: row.candidateId } : {}),
    };
  }
  if (type === "dispatch") return { type, ...timing, step };
  if (type === "secperf") {
    const cloud = parseCloudEvidence(row.cloud);
    const localLogs = parseRawLogs(row.local_logs);
    if (cloud || localLogs) return { type, ...timing, step, ...(cloud ? { cloud } : {}), ...(localLogs ? { local_logs: localLogs } : {}) };
    return typeof row.error === "string" && row.error.trim() ? { type, ...timing, step, error: row.error.slice(0, 2000) } : null;
  }
  if (!integerInRange(attempt, 1, maxAttempts)) return null;
  if (type === "verification_prep" && eventText(reason, 600) &&
      (eventText(utterance, 80) || (utterance == null && diagnostics.error))) {
    return { type, ...timing, step, attempt, ...(typeof utterance === "string" ? { utterance } : {}), reason, ...diagnostics };
  }
  const expectedImage = "step-" + String(step).padStart(2, "0") + "-attempt-" + String(attempt).padStart(2, "0") + ".png";
  if (image !== expectedImage) return null;
  if (type === "screenshot") return { type, ...timing, step, attempt, image };
  if (type === "verification" && (outcome === "passed" || outcome === "failed" || outcome === "inconclusive") &&
      eventText(reason, 600)) {
    const { final, viewChange } = row;
    return {
      type, ...timing, step, attempt, image, outcome, reason,
      ...(typeof final === "boolean" ? { final } : {}),
      ...(viewChange === "same" || viewChange === "page" || viewChange === "content" || viewChange === "unknown" ? { viewChange } : {}),
      ...diagnostics,
    };
  }
  return null;
}

export function mergeAgentTaskEvents(previous: AgentEvent[], incoming: unknown, coverageTask = false): AgentEvent[] | null {
  if (!Array.isArray(incoming) || incoming.length > (coverageTask ? 1024 : maxEvents)) return null;
  const next: AgentEvent[] = [];
  for (const [index, value] of incoming.entries()) {
    const event = coverageTask ? parseCoverageEvent(value) : parseEvent(value);
    if (!event || (event.type === "result" && index !== incoming.length - 1)) return null;
    if (index < previous.length && JSON.stringify(previous[index]) !== JSON.stringify(event)) return null;
    next.push(event);
  }
  return next.length > previous.length ? next : previous;
}

export function agentTaskResult(events: AgentEvent[]): AgentEvent | undefined {
  const last = events.at(-1);
  return last?.type === "result" ? last : undefined;
}

function toSummary(job: JobMeta): AgentTaskSummary | null {
  if (job.taskType !== "agent-task" || !job.agentTask) return null;
  const status = statusByJob[job.status];
  const result = agentTaskResult(job.agentTask.events);
  return {
    id: job.id, task: job.agentTask.task, selection: job.agentTask.selection, status,
    goal: job.agentTask.options?.goal ?? "", useTextInterface: job.agentTask.options?.useTextInterface ?? true, startedAt: job.startedAt ?? job.createdAt,
    finishedAt: job.finishedAt,
    agentId: job.remote?.agentId ?? job.remote?.targetAgentId,
    reason: job.note || job.error || (result?.outcome === status ? result?.reason : undefined),
  };
}

function toView(job: JobMeta): AgentTaskView | null {
  const summary = toSummary(job);
  if (!summary || !job.agentTask) return null;
  return {
    ...summary, events: job.agentTask.events, manualVerdicts: job.agentTask.manualVerdicts,
    stopRequested: summary.status === "running" && job.remote?.command === "stop",
  };
}

function matchesAgentTask(job: JobMeta, agentId?: string): boolean {
  return job.taskType === "agent-task" && (agentId === undefined || jobTargetsAgent(job, agentId));
}

function findAgentTask(id: string, agentId?: string): JobMeta | null {
  if (!taskIdPattern.test(id)) return null;
  const job = readJob(id, { includeAgentTasks: true });
  return job && matchesAgentTask(job, agentId) ? job : null;
}

export function setCloudAgentStepVerdict(
  id: string, step: number, verdict: AgentStepVerdict | null,
): "saved" | "missing" | "pending" {
  const job = findAgentTask(id);
  if (!job?.agentTask) return "missing";
  const events = job.agentTask.events.filter((event) => event.step === step);
  if (!events.some((event) => event.type === "step" && event.utterance)) return "missing";
  const complete = events.some((event) => event.type === "step_error" || isFinalAgentVerification(event));
  const active = job.status === "queued" || job.status === "running";
  if (!complete && (active || !events.some((event) => event.type === "dispatch"))) return "pending";

  const manualVerdicts = { ...job.agentTask.manualVerdicts };
  if (verdict === null) delete manualVerdicts[step];
  else manualVerdicts[step] = verdict;
  job.agentTask.manualVerdicts = manualVerdicts;
  writeJob(job);
  return "saved";
}

export function startCloudAgentTask(task: string, agentId?: string, selection?: AgentTaskSelection, options: AgentTaskOptions = { goal: "", useTextInterface: true }): AgentTaskView {
  if (!cloudMode()) throw new Error("任务式评测需要云端运行模式");
  if (!eventText(task, 1000)) throw new Error("请输入 1 到 1000 个字符的任务");
  // The queue enforces the same per-device reservation for all cloud task types.
  return toView(queueCloudAgentTask(task, agentId, selection, options))!;
}

export function readCloudAgentTask(id?: string, agentId?: string): AgentTaskView | null {
  const job = id === undefined
    ? listJobs({ includeMetrics: false, includeAgentTasks: true }).find((entry) => matchesAgentTask(entry, agentId))
    : findAgentTask(id, agentId);
  return job ? toView(job) : null;
}

export function listCloudAgentTaskHistory(requestedPage: number, pageSize = 20): AgentTaskHistoryPage {
  const history = listJobs({ includeMetrics: false, includeAgentTasks: true }).flatMap((job) => {
    if (job.status === "queued" || job.status === "running") return [];
    const task = toSummary(job);
    return task ? [task] : [];
  });
  const size = Number.isSafeInteger(pageSize) && pageSize > 0 ? pageSize : 20;
  const total = history.length;
  const totalPages = Math.max(1, Math.ceil(total / size));
  const page = Number.isSafeInteger(requestedPage) ? Math.min(totalPages, Math.max(1, requestedPage)) : 1;
  const offset = (page - 1) * size;
  return { items: history.slice(offset, offset + size), page, pageSize: size, total, totalPages };
}

export function stopCloudAgentTask(id: string, agentId?: string): AgentTaskView | null {
  if (!findAgentTask(id, agentId)) return null;
  const job = cancelJob(id, { includeAgentTasks: true });
  return job ? toView(job) : null;
}

export async function readCloudAgentTaskImage(id: string, image: string): Promise<Buffer | null> {
  const job = findAgentTask(id);
  const file = job && agentTaskImagePath(job, image);
  if (!file) return null;
  try {
    return await fs.readFile(file);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw error;
  }
}
