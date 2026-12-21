import { createHash, randomUUID } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { Readable, Transform } from "node:stream";
import { pipeline } from "node:stream/promises";
import { NextResponse } from "next/server";
import { claimAgentEnvCheck, finishAgentEnvCheck, interruptAgentEnvCheck, pendingAgentEnvCheck, validEnvCheckId } from "@/lib/agent-env-check";
import { connectAgentState, disconnectAgentState, getAgentState, reportedS50Ip, updateAgentState, type AgentState } from "@/lib/agent-state";
import { endDeviceLive, liveAssignment, liveBusy } from "@/lib/live-session";
import { isAgentBridgeRequest } from "@/lib/agent-bridge";
import { claimUpdate, finishUpdate, interruptUpdate, pendingUpdate, startInstall, updateDownload } from "@/lib/assistant-update";
import { prepareAsrReview } from "@/lib/asr-semantic";
import { suspendStreams } from "@/lib/concurrency";
import { beijingIsoTimestamp } from "@/lib/beijing-time";
import { startWindow } from "@/lib/run-schedule";
import { authenticateAgentBearer } from "@/lib/cloud-agent-config";
import { agentTaskImagePath, agentTaskResult, mergeAgentTaskEvents } from "@/lib/cloud-agent-task";
import type { EnvCheckItem } from "@/lib/env-check";
import { agentHasActiveJob, confirmResumableRun, jobDir, listActiveRemoteJobs, markProgressInterrupted, mergeProgressForRerun, readJob, reconcileOfflineAgentJobs, resolveJobDataset, writeFinishedJob, writeJob, type JobMeta, type JobProgress, type JobCaseResult } from "@/lib/jobs";
import { repoRoot, webDataRoot } from "@/lib/paths";
import { runPythonSettings } from "@/lib/python-settings";
import { needsWakeCheckControl } from "@/lib/run-wake-check";
import { scoringSignal } from "@/lib/voice-scoring";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const maxFileBytes = 256 * 1024 * 1024;
const maxAgentTaskImageBytes = 24 * 1024 * 1024;
const pngSignature = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]);
const json = (value: unknown, status = 200) => NextResponse.json(value, { status });
const staleConnection = () => json({ error: "连接已失效", code: "connection_stale" }, 409);
const lostClaim = () => json({ error: "领用已失效", code: "claim_lost" }, 409);
const safeJob = /^job_[0-9A-Za-z_-]+$/;
const loggedProgressPhases = new Set(["queued", "device", "device_running", "paused", "judging", "finished"]);
const evidenceNames = /^(?:(?:capture\.mp4|case\.json|precondition\.json|timeline\.json|run_meta\.json|evaluation\.json|report\.md|(?:asr|latency|mos)_summary\.json)|(?:frames|steps|asr_frames|latency_frames|mos_audio|wake_check|post_speech_frames)\/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png|wav)|utterance_logs\/step-[1-9][0-9]*\.log)$/i;

function agentFor(req: Request): string | null {
  const agentId = authenticateAgentBearer(req);
  return agentId === req.headers.get("x-echo-agent") ? agentId : null;
}

function queuedForAgent(
  job: JobMeta,
  agentId: string,
  capabilities: Pick<AgentState, "agentTask" | "agentTaskCoverage" | "agentTaskOptions" | "voiceprintBatch" | "wakeCheckControl">,
): boolean {
  const { status, remote, taskType, agentTask } = job;
  const due = status === "scheduled" && remote?.targetAgentId === agentId && startWindow(job.scheduledAt) === "due";
  return (status === "queued" || due) && !!remote && !remote.command &&
    (taskType !== "agent-task" || (capabilities.agentTask === true && (!agentTask?.selection || capabilities.agentTaskCoverage === true))) &&
    (!(agentTask?.options?.goal || agentTask?.options?.useTextInterface === false) || capabilities.agentTaskOptions === true) &&
    (!job.params?.dialogue_voiceprint || capabilities.voiceprintBatch === true) &&
    (!needsWakeCheckControl(job) || capabilities.wakeCheckControl === true) &&
    (!remote.targetAgentId || remote.targetAgentId === agentId);
}

function envCheckReport(body: { items?: unknown; error?: unknown }): { items: EnvCheckItem[]; error?: string } | null {
  const error = typeof body.error === "string" ? body.error.trim().slice(0, 1000) : undefined;
  if (body.error !== undefined && !error) return null;
  const source = body.items ?? (error ? [] : undefined);
  if (!Array.isArray(source) || source.length > 16 || (!source.length && !error)) return null;
  const items: EnvCheckItem[] = [];
  const keys = new Set<string>();
  for (const item of source) {
    if (!item || typeof item.key !== "string" || !/^[a-zA-Z0-9_-]{1,40}$/.test(item.key) || keys.has(item.key) ||
        typeof item.label !== "string" || !item.label.trim() || typeof item.detail !== "string" ||
        typeof item.ok !== "boolean" || typeof item.required !== "boolean") return null;
    keys.add(item.key);
    items.push({ key: item.key, label: item.label.trim().slice(0, 120), detail: item.detail.slice(0, 1500),
      ok: item.ok, required: item.required });
  }
  return { items, error };
}

function getClaim(req: Request, id: string, claim: string, { includeMetrics = true } = {}): JobMeta | null {
  if (typeof id !== "string" || !safeJob.test(id) || typeof claim !== "string" || !claim) return null;
  const agentId = agentFor(req);
  const connectionId = req.headers.get("x-echo-agent-connection");
  if (!agentId || !connectionId || getAgentState(agentId)?.connectionId !== connectionId) return null;
  const job = readJob(id, { includeAgentTasks: true, includeMetrics });
  return job?.status === "running" && job.remote?.agentId === agentId && job.remote?.claimId === claim ? job : null;
}

function claimError(req: Request, agentId: string) {
  return getAgentState(agentId)?.connectionId !== req.headers.get("x-echo-agent-connection")
    ? staleConnection() : lostClaim();
}

function evidenceDir(job: JobMeta, caseId: string) {
  const key = createHash("sha256").update(caseId).digest("hex").slice(0, 24);
  return path.join(jobDir(job.id), "attempts", String(job.remote?.attempt), "cases", key);
}

function remapCase(job: JobMeta, caseId: string): string {
  const dir = evidenceDir(job, caseId);
  return fs.existsSync(path.join(dir, job.taskType === "dialogue-voice" ? "voice.json" : "case.json")) ? dir : "";
}

function isTransferableAsset(name: string): boolean {
  return name === "index.json" || /\.(wav|mp3|m4a|ogg|flac|aac|webm)$/i.test(name);
}

function listFiles(root: string, rel = ""): string[] {
  if (!fs.existsSync(path.join(root, rel))) return [];
  return fs.readdirSync(path.join(root, rel), { withFileTypes: true }).flatMap((entry) => {
    const file = rel ? `${rel}/${entry.name}` : entry.name;
    if (entry.isDirectory()) return listFiles(root, file);
    return entry.isFile() && isTransferableAsset(file) ? [file] : [];
  });
}

function resolveTtsAsset(root: string, name: string): string | null {
  if (!isTransferableAsset(name) || name.includes("\\") || name.includes(":") || name.includes("\0")) return null;
  const parts = name.split("/");
  if (parts.some((part) => !part || part === "." || part === "..")) return null;

  try {
    const library = fs.realpathSync.native(root);
    const directories = parts.slice(0, -1);
    let folder = library;
    for (const directory of directories) {
      folder = path.join(folder, directory);
      if (!fs.lstatSync(folder).isDirectory()) return null;
    }
    const file = path.join(folder, parts[parts.length - 1]);
    if (!fs.lstatSync(file).isFile()) return null;
    const resolved = fs.realpathSync.native(file);
    return path.relative(library, resolved).split(path.sep).join("/") === name ? resolved : null;
  } catch (error) {
    if (["ENOENT", "ENOTDIR", "ELOOP", "ENAMETOOLONG"].includes((error as NodeJS.ErrnoException).code ?? "")) return null;
    throw error;
  }
}

function syncProgress(job: JobMeta, incoming: JobProgress) {
  const current = {
    ...incoming,
    cases: incoming.cases.map((row) => ({ ...row, run_dir: remapCase(job, row.case_id) })),
  };
  job.progress = mergeProgressForRerun(job.progress, current, current.cases.map((row) => row.case_id)) ?? current;
  const running = job.remote?.command;
  job.progress.total = job.progress.cases.length;
  job.progress.device_done = job.progress.cases.filter((row) => ["done", "error", "skipped"].includes(row.device_status || "")).length;
  job.progress.judge_done = job.progress.cases.filter((row) => ["passed", "failed", "error", "skipped"].includes(row.judge_status || "")).length;
  job.progress.done = job.progress.cases.filter((row) => ["passed", "failed", "error", "skipped", "cancelled"].includes(row.status)).length;
  if (running === "pause") job.pauseState = incoming.phase === "paused" ? "paused" : "pausing";
  else if (running !== "stop") job.pauseState = incoming.phase === "paused" ? "resuming" : undefined;
  const p = path.join(jobDir(job.id), "progress.json");
  fs.writeFileSync(`${p}.tmp`, JSON.stringify(job.progress));
  fs.renameSync(`${p}.tmp`, p);
}

export async function POST(req: Request) {
  if (!isAgentBridgeRequest(req)) return json({ error: "请通过 /ws/agent 连接" }, 426);
  const body = await req.json().catch(() => null);
  if (body?.action === "sweep-offline" && !req.headers.has("x-echo-agent")) {
    reconcileOfflineAgentJobs();
    return json({ ok: true });
  }
  const agentId = agentFor(req);
  if (!agentId) return json({ error: "Agent 认证失败" }, 401);
  if (!body || typeof body.action !== "string") return json({ error: "无效消息" }, 400);
  const connectionId = req.headers.get("x-echo-agent-connection");
  if (!connectionId) return json({ error: "缺少连接信息" }, 400);
  const onlineAt = new Date().toISOString();
  if (body.action === "socket-auth") return json({ ok: true });
  if (body.action === "socket-connect") {
    reconcileOfflineAgentJobs();
    connectAgentState({ agentId, connectionId, onlineAt, deviceOk: false, detail: "等待 S50 状态上报" });
    return json({ ok: true });
  }
  if (body.action === "socket-disconnect") {
    if (getAgentState(agentId)?.connectionId === connectionId) suspendStreams(agentId);
    disconnectAgentState(agentId, connectionId);
    interruptAgentEnvCheck(agentId, connectionId);
    interruptUpdate(agentId, connectionId);
    return json({ ok: true });
  }
  if (body.action === "confirm-run") {
    if (getAgentState(agentId)?.connectionId !== connectionId) return staleConnection();
    const { id, claimId, attempt } = body;
    if (typeof id !== "string" || !safeJob.test(id) || typeof claimId !== "string" ||
        !claimId || !Number.isSafeInteger(attempt) || attempt < 1) return lostClaim();
    const confirmation = confirmResumableRun(id, agentId, claimId, attempt, connectionId);
    if (!confirmation) return lostClaim();
    return json({ ok: true, id, claimId, attempt, command: confirmation.command });
  }
  if (body.action === "signal") {
    const state = getAgentState(agentId);
    if (state?.connectionId !== connectionId) return json({ ready: false, command: null });
    updateAgentState({ agentId, connectionId, onlineAt });
    if (liveBusy(agentId)) {
      return json({ ready: false, command: null, liveSession: liveAssignment(agentId, connectionId) });
    }
    const update = pendingUpdate(agentId);
    if (update) return json({
      ready: false, command: null,
      assistantUpdateId: update.status === "queued" && update.connectionId === connectionId &&
        state.assistantUpdateSupported && state.deviceOk ? update.id : undefined,
    });
    const jobs = listActiveRemoteJobs(agentId);
    const active = jobs.find((job) => job.status === "running");
    const ownJob = active?.remote?.agentId === agentId ? active : undefined;
    const check = state.envCheckSupported ? pendingAgentEnvCheck(agentId, connectionId) : null;
    return json({
      ready: !active && !check && state.deviceOk && jobs.some((job) => queuedForAgent(job, agentId, state)),
      jobId: ownJob?.id,
      command: ownJob?.remote?.command ?? null,
      envCheckId: !ownJob && check?.status === "queued" ? check.id : undefined,
    });
  }
  if (["assistant-claim", "assistant-install", "assistant-finish"].includes(body.action)) {
    const state = getAgentState(agentId);
    if (state?.connectionId !== connectionId) return staleConnection();
    const { id, claimId } = body;
    if (body.action === "assistant-finish") {
      return json({ ok: finishUpdate(agentId, id, claimId, body.status, body.message) });
    }
    if (!state.assistantUpdateSupported || !state.deviceOk || agentHasActiveJob(agentId, true) ||
        liveBusy(agentId) || pendingAgentEnvCheck(agentId, connectionId)) return json({ ok: false });
    if (body.action === "assistant-claim") {
      return json({ update: claimUpdate(agentId, connectionId, id) });
    }
    return json({ ok: startInstall(agentId, connectionId, id, claimId, state.s50Ip ?? null) });
  }
  if (body.action === "env-check-claim" || body.action === "env-check-finish") {
    const state = getAgentState(agentId);
    const checkId = body.checkId;
    if (state?.connectionId !== connectionId || !state.envCheckSupported || !validEnvCheckId(checkId)) {
      return json({ ok: false });
    }
    if (body.action === "env-check-claim") {
      const ok = !pendingUpdate(agentId) && !liveBusy(agentId) && !agentHasActiveJob(agentId) && claimAgentEnvCheck(agentId, connectionId, checkId);
      if (ok) console.info("[cloud-agent] environment check claimed", { at: onlineAt, agentId, checkId });
      return json({ ok });
    }
    const report = envCheckReport(body);
    const ok = !!report && finishAgentEnvCheck(agentId, connectionId, checkId, report.items, report.error);
    if (ok && report) {
      const failedChecks = report.items.filter((item) => !item.ok).map((item) => item.key);
      console.info("[cloud-agent] environment check finished", {
        at: onlineAt, agentId, checkId, failedChecks, errorReported: Boolean(report.error),
      });
    }
    return json({ ok });
  }
  if (body.action === "heartbeat" || body.action === "claim") {
    const deviceOk = body.deviceOk === true;
    const capabilities = {
      voiceprintBatch: body.voiceBatch === true && body.voiceprintBatch === true,
      agentTask: body.agentTask === true,
      agentTaskCoverage: body.agentTask === true && body.agentTaskCoverage === true,
      agentTaskOptions: body.agentTaskCoverage === true && body.agentTaskOptions === true,
      wakeCheckControl: body.wakeCheckControl === true,
      liveExperience: body.liveExperience === true,
      assistantUpdateSupported: body.assistantUpdateSupported === true,
    };
    const previousDeviceOk = getAgentState(agentId)?.deviceOk;
    const updated = updateAgentState({ agentId, connectionId, onlineAt, deviceOk,
      envCheckSupported: typeof body.envCheckSupported === "boolean" ? body.envCheckSupported : undefined,
      ...capabilities,
      s50Ip: reportedS50Ip(body.s50Ip),
      detail: typeof body.detail === "string" ? body.detail.slice(0, 500) : "" });
    if (!updated) return staleConnection();
    if (!deviceOk) endDeviceLive(agentId, connectionId);
    if (previousDeviceOk !== deviceOk) console.info("[cloud-agent] S50 state changed", { at: onlineAt, agentId, deviceOk });
    if (body.action === "heartbeat") return json({ ok: true });
    if (liveBusy(agentId) || pendingUpdate(agentId) || pendingAgentEnvCheck(agentId, connectionId)) return json({ job: null });
    const jobs = listActiveRemoteJobs(agentId);
    const active = jobs.find((job) => job.status === "running");
    if (active) return json({ job: null, blocked: active.id });
    if (body.deviceOk !== true) return json({ job: null });
    const job = jobs.filter((entry) => queuedForAgent(entry, agentId, capabilities) && (entry.taskType !== "dialogue-voice" || body.voiceBatch === true))
      .sort((a, b) => Date.parse(a.scheduledAt ?? a.createdAt) - Date.parse(b.scheduledAt ?? b.createdAt))[0];
    if (!job?.remote) return json({ job: null });
    // Claim and write occur synchronously in the single control-plane process.
    const resumableRun = body.resumableRun === true && (!job.taskType || job.taskType === "sec-control");
    job.remote = { ...job.remote, targetAgentId: job.remote.targetAgentId ?? agentId, agentId, claimId: randomUUID(),
      resumableRun: resumableRun ? true : undefined };
    job.status = "running";
    job.startedAt = beijingIsoTimestamp();
    job.note = undefined;
    writeJob(job, true);
    console.info("[cloud-job] claimed", { at: job.startedAt, jobId: job.id, agentId, attempt: job.remote.attempt });
    let audioMosModel: string | undefined;
    if (job.taskType === "dialogue-voice" && job.backend !== "mock") {
      const settings = await runPythonSettings("echo_eval.judge.model_settings", "模型配置");
      const audio = (settings.data as { models?: { audio_mos?: { api_key?: string; model_id?: string } } })?.models?.audio_mos;
      if (audio?.api_key) audioMosModel = audio.model_id;
    }
    const agentParams = job.params && { ...job.params };
    if (agentParams) delete agentParams.asr_semantic_enabled;
    return json({ job: {
      audioMosModel,
      ...(job.taskType === "dialogue-voice" ? {voiceCaseVideo: true} : {}),
      id: job.id, taskType: job.taskType, datasetSha256: job.datasetSha256, caseId: job.caseId, caseIds: job.remote.caseIds, params: agentParams,
      backend: job.backend === "mock" ? "mock" : "vl", attempt: job.remote.attempt,
      claimId: job.remote.claimId,
      ...(resumableRun ? { resumableRun: true } : {}),
      ...(job.taskType === "agent-task"
        ? { task: job.agentTask?.task, selection: job.agentTask?.selection, options: job.agentTask?.options }
        : { extension: path.extname(resolveJobDataset(job)) }),
    } });
  }

  if (body.action === "recover") {
    const active = listActiveRemoteJobs(agentId)
      .find((entry) => entry.status === "running" && entry.remote?.agentId === agentId);
    if (!active?.remote?.claimId) return json({ job: null });
    return json({ job: {
      id: active.id, claimId: active.remote.claimId, attempt: active.remote.attempt,
      ...(active.remote.resumableRun ? { resumableRun: true } : {}),
      ...(active.taskType === "agent-task" ? { taskType: active.taskType, task: active.agentTask?.task, selection: active.agentTask?.selection, options: active.agentTask?.options } : {}),
    } });
  }

  const job = getClaim(req, body.id, body.claimId);
  if (!job) {
    if (body.action === "finish" && typeof body.id === "string" && safeJob.test(body.id)) {
      const ended = readJob(body.id, { includeAgentTasks: true });
      if (ended?.remote?.agentId === agentId && ended.remote.claimId === body.claimId && ended.finishedAt) {
        return json({ ok: true });
      }
    }
    return claimError(req, agentId);
  }
  if (!updateAgentState({ agentId, connectionId, onlineAt, detail: "执行任务中" })) {
    return staleConnection();
  }
  if (job.taskType === "agent-task") {
    if (!job.agentTask) return json({ error: "任务式评测记录无效" }, 409);
    if (body.action !== "progress" && body.action !== "finish") return json({ error: "未知操作" }, 400);
    const previous = job.agentTask.events;
    if (body.agentTaskEvents !== undefined) {
      const events = mergeAgentTaskEvents(previous, body.agentTaskEvents, Boolean(job.agentTask.selection));
      if (!events) return json({ error: "任务式评测事件无效或与已保存的记录不一致" }, 400);
      job.agentTask.events = events;
    }
    if (body.action === "progress") {
      if (job.agentTask.events !== previous) writeJob(job);
      return json({ command: job.remote?.command ?? null });
    }
  }
  if (job.taskType === "dialogue-voice" && job.remote && (body.action === "progress" || body.action === "finish")) {
    const attempt = job.remote.attempt;
    const signal = scoringSignal(body.voiceScoring, job.voiceScoringByAttempt?.[attempt]);
    if (signal) (job.voiceScoringByAttempt ??= {})[attempt] = signal;
  }
  if (body.action === "progress") {
    const previousPhase = job.progress?.phase;
    const previousDone = job.progress?.done ?? 0;
    const previousResultCount = job.results.length;
    const previousErrors = job.errors ?? 0;
    if (Array.isArray(body.progress?.cases) && body.progress.cases.length <= 20_000) syncProgress(job, body.progress);
    if (Array.isArray(body.results)) mergeResults(job, body.results);
    writeJob(job, true);
    const phase = job.progress?.phase;
    const done = job.progress?.done ?? 0;
    const total = job.progress?.total ?? 0;
    const errors = job.errors ?? 0;
    const newPhase = phase && loggedProgressPhases.has(phase) && phase !== previousPhase;
    const firstResult = previousResultCount === 0 && job.results.length > 0;
    const doneMilestone = Math.floor(done / 10) > Math.floor(previousDone / 10) ||
      (total > 0 && done >= total && previousDone < total);
    const errorMilestone = errors > previousErrors &&
      (previousErrors === 0 || Math.floor(errors / 10) > Math.floor(previousErrors / 10));
    if (newPhase || firstResult || doneMilestone || errorMilestone) {
      const context = {
        at: onlineAt, jobId: job.id, agentId, attempt: job.remote?.attempt,
        phase: phase && loggedProgressPhases.has(phase) ? phase : undefined,
        done, total, passed: job.passed ?? 0, failed: job.failed ?? 0, errors,
      };
      if (errorMilestone) console.warn("[cloud-job] case errors reported", context);
      else console.info("[cloud-job] progress", context);
    }
    return json({ command: job.remote?.command ?? null });
  }
  if (body.action === "finish") {
    if (job.taskType !== "agent-task") {
      if (Array.isArray(body.progress?.cases) && body.progress.cases.length <= 20_000) syncProgress(job, body.progress);
      if (Array.isArray(body.results)) mergeResults(job, body.results);
    }
    if (typeof body.error === "string") job.error = body.error.slice(0, 8000);
    const taskOutcome = job.agentTask && agentTaskResult(job.agentTask.events)?.outcome;
    const stopped = body.stopped === true || job.remote?.command === "stop" || taskOutcome === "cancelled";
    const pidTimeout = job.taskType === "dialogue-voice" && job.progress?.phase === "pid_timeout";
    if (pidTimeout && !stopped) job.error = job.progress!.phase_label;
    if (job.taskType === "agent-task") {
      job.status = stopped ? "cancelled" : taskOutcome === "succeeded" && body.exitCode === 0 ? "passed"
        : taskOutcome === "interrupted" && (body.exitCode === 0 || body.exitCode === 1) ? "failed" : "error";
    } else {
      job.status = stopped ? "cancelled"
        : pidTimeout || job.errors || (body.exitCode !== 0 && body.exitCode !== 1) ? "error"
        : job.failed || body.exitCode === 1 ? "failed" : "passed";
    }
    if (job.status === "error" && !job.error && job.progress?.phase !== "finished") {
      job.error = job.taskType === "agent-task" && taskOutcome === "error"
        ? agentTaskResult(job.agentTask!.events)?.reason
        : `现场执行中断（退出码 ${body.exitCode ?? "未知"}），可在现场日志查看详情。`;
    }
    if (stopped) {
      job.progress = markProgressInterrupted(job.progress);
      if (job.progress) fs.writeFileSync(path.join(jobDir(job.id), "progress.json"), JSON.stringify(job.progress));
    }
    job.pauseState = undefined;
    job.note = undefined;
    job.finishedAt = beijingIsoTimestamp();
    writeFinishedJob(job);
    const context = {
      at: job.finishedAt, jobId: job.id, agentId, attempt: job.remote?.attempt, status: job.status,
      exitCode: typeof body.exitCode === "number" && Number.isInteger(body.exitCode) ? body.exitCode : undefined,
      passed: job.passed ?? 0, failed: job.failed ?? 0, errors: job.errors ?? 0,
      errorReported: Boolean(job.error),
    };
    if (job.status === "error") console.warn("[cloud-job] finished", context);
    else console.info("[cloud-job] finished", context);
    return json({ ok: true });
  }
  return json({ error: "未知操作" }, 400);
}

function mergeResults(job: JobMeta, incoming: JobCaseResult[]) {
  const rows = new Map(job.results.map((row) => [row.case_id, row]));
  for (const row of incoming) {
    if (typeof row?.case_id !== "string" || row.case_id.length > 250) continue;
    const { case_id, name, passed, error, started_at, finished_at, path_labels } = row;
    const evidence_warning = typeof row.evidence_warning === "string" ? row.evidence_warning.slice(0, 2000) : undefined;
    const run_dir = remapCase(job, case_id);
    const result = { case_id, name, passed, error, evidence_warning, started_at, finished_at, path_labels, run_dir };
    rows.set(case_id, { ...result, asrReview: prepareAsrReview(job, result) });
  }
  job.results = Array.from(rows.values());
  job.passed = job.results.filter((row) => row.passed === true).length;
  job.failed = job.results.filter((row) => row.passed === false).length;
  job.errors = job.results.filter((row) => row.passed === null && row.error).length;
}

const assetRoots: Record<string, string> = { wake: "wake-audio", tts: "assets/tts_library" };

export async function GET(req: Request) {
  if (!isAgentBridgeRequest(req)) return json({ error: "请通过 /ws/agent 连接" }, 426);
  const agentId = agentFor(req);
  if (!agentId) return json({ error: "Agent 认证失败" }, 401);
  const q = new URL(req.url).searchParams;
  const kind = q.get("kind") || "dataset";
  if (kind === "assistant-apk") {
    const connection = req.headers.get("x-echo-agent-connection");
    if (!connection || getAgentState(agentId)?.connectionId !== connection) return staleConnection();
    const file = updateDownload(agentId, connection, q.get("job") || "", q.get("claim") || "");
    if (!file || !fs.existsSync(file)) return lostClaim();
    return new NextResponse(Readable.toWeb(fs.createReadStream(file)) as ReadableStream<Uint8Array>, {
      headers: { "Content-Type": "application/octet-stream", "Cache-Control": "no-store" },
    });
  }
  const name = q.get("name");
  const job = getClaim(req, q.get("job") || "", q.get("claim") || "", { includeMetrics: !(kind === "tts" && name) });
  if (!job) return claimError(req, agentId);
  if (job.taskType === "agent-task" && (kind !== "wake" || job.agentTask?.options?.useTextInterface !== false)) {
    return json({ error: "任务式评测没有该资源" }, 404);
  }
  let file: string;
  if (kind === "dataset") file = resolveJobDataset(job);
  else if (Object.hasOwn(assetRoots, kind)) {
    const root = kind === "wake" ? path.join(webDataRoot(), assetRoots[kind]) : path.join(repoRoot(), assetRoots[kind]);
    if (!name) return json({ files: listFiles(root) });
    const asset = kind === "tts" ? resolveTtsAsset(root, name) : listFiles(root).includes(name) && path.join(root, name);
    if (!asset) return json({ error: "素材不存在" }, 404);
    file = asset;
  } else return json({ error: "未知资源" }, 400);
  const stream = Readable.toWeb(fs.createReadStream(file)) as ReadableStream<Uint8Array>;
  return new NextResponse(stream, { headers: { "Content-Type": "application/octet-stream", "Cache-Control": "no-store" } });
}

export async function PUT(req: Request) {
  if (!isAgentBridgeRequest(req)) return json({ error: "请通过 /ws/agent 连接" }, 426);
  const agentId = agentFor(req);
  if (!agentId) return json({ error: "Agent 认证失败" }, 401);
  const q = new URL(req.url).searchParams;
  const id = q.get("job") || "", claim = q.get("claim") || "";
  const job = getClaim(req, id, claim);
  if (!job) return claimError(req, agentId);
  const caseId = q.get("case") || "", name = q.get("name") || "";
  const sha = req.headers.get("x-content-sha256") || "";
  const empty = req.headers.get("content-length") === "0";
  const voice = job.taskType === "dialogue-voice";
  const agentTask = job.taskType === "agent-task";
  const taskImage = agentTask && caseId === "agent-task" ? agentTaskImagePath(job, name) : null;
  const batchFile = voice && /^batch\/(?:summary\.json|turn_results\.csv|batch_results\.csv|quality\/(?:turns\.csv|turns\.html|ASR待复核\.csv|summary\.json))$/.test(name);
  const permitted = agentTask ? taskImage !== null && !empty
    : voice ? name === "capture.mp4" || name === "capture-status.json" || batchFile || /^(?:turn-\d+\/)?(?:voice\.json|timeline\.json|s50-events\.log|steps\/microphone\.wav)$/.test(name)
    : evidenceNames.test(name);
  if (!caseId || caseId.length > 250 || !permitted || name.includes("..") ||
      (!req.body && !empty) || !/^[a-f0-9]{64}$/.test(sha)) {
    return json({ error: "无效证据路径或校验值" }, 400);
  }
  const target = taskImage ?? (batchFile ? path.join(jobDir(job.id), "attempts", String(job.remote?.attempt), name) : path.join(evidenceDir(job, caseId), name));
  const tmp = `${target}.${randomUUID()}.tmp`;
  fs.mkdirSync(path.dirname(target), { recursive: true });
  let bytes = 0;
  let signature = Buffer.alloc(0);
  const byteLimit = agentTask ? maxAgentTaskImageBytes : name.endsWith("s50-events.log") ? 1024 * 1024 : maxFileBytes;
  const hash = createHash("sha256");
  try {
    const source = req.body ? Readable.fromWeb(req.body as Parameters<typeof Readable.fromWeb>[0]) : Readable.from([]);
    await pipeline(source, new Transform({
      transform(chunk: Buffer, _encoding, done) {
        bytes += chunk.length;
        if (bytes > byteLimit) return done(new Error("证据文件超过大小限制"));
        if (agentTask && signature.length < pngSignature.length) {
          signature = Buffer.concat([signature, chunk.subarray(0, pngSignature.length - signature.length)]);
        }
        hash.update(chunk);
        done(null, chunk);
      },
    }), fs.createWriteStream(tmp));
    if (agentTask && !signature.equals(pngSignature)) return json({ error: "截图不是 PNG 文件" }, 400);
    if (hash.digest("hex") !== sha) return json({ error: "上传校验失败" }, 409);
    if (!getClaim(req, id, claim)) return claimError(req, agentId);
    fs.renameSync(tmp, target);
    return json({ ok: true });
  } catch {
    return json({ error: agentTask ? "截图上传失败或文件超过 24 MiB" : "证据上传失败或文件超过 256 MiB" }, 400);
  } finally {
    fs.rmSync(tmp, { force: true });
  }
}
