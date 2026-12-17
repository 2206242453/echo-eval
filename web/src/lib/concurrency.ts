import fs from "node:fs";
import path from "node:path";
import { spawn, type ChildProcess } from "node:child_process";
import { createInterface } from "node:readline";
import type { JobMeta } from "./jobs";
import { ensureDir, repoRoot, webDataRoot } from "./paths";
import { pythonChildEnv } from "./python-env";
import { cloudMode } from "./cloud-mode";
import { validateBackgroundPlan, type BackgroundPlan } from "./concurrency-config";

type Phase = "queued" | "running" | "paused" | "offline" | "ended" | "error";
type Entry = {at: string; lane: number; seq: number; kind: "step" | "ok" | "fail" | "error" | "system"; message: string};
export type StreamStatus = {
  id: string; attempt: number; name: string; agentId: string; phase: Phase;
  interval: number; timeout: number;
  lanes: {slot: number; ok: number; fail: number; seq: number; message: string}[];
  entries: Entry[];
};
type Live = {child: ChildProcess; state: StreamStatus; lease: NodeJS.Timeout; flush: NodeJS.Timeout};
const shared = globalThis as typeof globalThis & {echoEvalStreams?: Map<string, Live>};
const live = shared.echoEvalStreams ??= new Map<string, Live>();
const folder = () => path.join(webDataRoot(), "concurrency");
const file = (key: string) => path.join(folder(), key + ".json");
const keyPattern = /^job_[\w-]+__\d+$/;
const labels: Record<Phase, string> = {
  queued: "排队，等待真机领取任务", running: "背景流已启动", paused: "随真机暂停",
  offline: "等待现场 Agent 重新确认任务", ended: "背景流已停止", error: "背景流异常退出",
};

function save(key: string, state: StreamStatus) {
  try {
    ensureDir(folder());
    fs.writeFileSync(file(key) + ".tmp", JSON.stringify(state), { mode: 0o600 });
    fs.renameSync(file(key) + ".tmp", file(key));
  } catch {
    console.warn("[concurrency] 线程日志保存失败", key);
  }
}

function read(key: string): StreamStatus | undefined {
  try {
    return live.get(key)?.state ?? JSON.parse(fs.readFileSync(file(key), "utf8"));
  } catch {
    return undefined;
  }
}

export function streamView(requested: string | null) {
  const keys = fs.existsSync(folder()) ? fs.readdirSync(folder()).filter(name => name.endsWith(".json"))
    .map(name => name.slice(0, -5)).filter(key => keyPattern.test(key))
    .sort((a, b) => b.localeCompare(a, "en", {numeric:true})) : [];
  if (requested && !keys.includes(requested)) return {keys, missing:true};
  const key = requested || live.keys().next().value || keys[0];
  const state = key ? read(key) : undefined;
  if (state?.phase === "running" && !live.has(key)) state.phase = "offline";
  return { keys, key, state };
}

function event(state: StreamStatus, row: Omit<Entry, "at">) {
  state.entries.push({...row, at: new Date().toISOString()});
  if (state.entries.length > 500) state.entries.shift();
}

function transition(key: string, state: StreamStatus, phase: Phase, message = labels[phase]) {
  state.phase = phase;
  event(state, {lane: 0, seq: 0, kind: phase === "error" ? "error" : "system", message});
  save(key, state);
}

function halt(key: string, phase: Phase, message?: string) {
  const worker = live.get(key);
  if (!worker) return;
  live.delete(key);
  clearTimeout(worker.lease);
  clearInterval(worker.flush);
  worker.child.stdin?.end();
  worker.child.kill();
  transition(key, worker.state, phase, message);
}

export function suspendStreams(agentId: string) {
  for (const [key, worker] of live) {
    if (worker.state.agentId === agentId) halt(key, "offline");
  }
}

function start(key: string, state: StreamStatus, plan: BackgroundPlan) {
  try {
    validateBackgroundPlan(plan);
  } catch {
    transition(key, state, "error", "并发配置已变化，请检查账号、证书和截图");
    return;
  }
  const python = process.env.ECHO_EVAL_PYTHON || (process.platform === "win32" ? "python" : "python3");
  const child = spawn(python, ["-B", "-m", "echo_eval.aisf.worker"], {
    cwd: repoRoot(), env: pythonChildEnv(), windowsHide: true, stdio: ["pipe", "pipe", "ignore"],
  });
  const current = () => live.get(key)?.child === child;
  const failed = () => { if (current()) halt(key, "error"); };
  child.on("error", failed).on("close", failed);
  child.stdin.on("error", failed);
  const offsets = state.lanes.map(lane => lane.seq);
  const lease = setTimeout(() => { if (current()) halt(key, "offline"); }, 30_000);
  const flush = setInterval(() => save(key, state), 2000);
  live.set(key, {child, state, lease, flush});
  createInterface({input: child.stdout}).on("line", line => {
    if (!current()) return;
    try {
      const row: Entry = JSON.parse(line);
      if (row.kind === "error") return halt(key, "error", row.message);
      const lane = state.lanes[row.lane - 1];
      if (!lane || !["step","ok","fail"].includes(row.kind)) return;
      row.seq += offsets[row.lane - 1];
      lane.seq = row.seq;
      lane.message = row.message;
      if (row.kind === "ok" || row.kind === "fail") lane[row.kind]++;
      event(state, row);
    } catch {
      halt(key, "error", "线程输出格式异常");
    }
  });
  transition(key, state, "running");
  child.stdin.write(JSON.stringify({...plan, runKey: key}) + "\n");
}

// Only an authenticated Agent confirmation or progress update may start/renew traffic.
// Generic job writes (including UI requests) can only queue, pause or terminate it.
export function syncStreams(job: JobMeta, confirmed = false) {
  if (!job.background || !job.remote || !cloudMode() || job.taskType !== "sec-control" || job.demo) return;
  const key = job.id + "__" + job.remote.attempt;
  if (!keyPattern.test(key)) return;
  const plan = job.background;
  const remote = job.remote;
  const phase = job.progress?.phase;
  const target: Phase = job.status === "queued" ? "queued"
    : job.status !== "running" || remote.command === "stop" || ["judging","finished","cancelled","error"].includes(phase || "") ? "ended"
    : remote.command === "pause" || phase === "paused" ? "paused" : "running";
  const worker = live.get(key);
  if (worker) {
    if (target !== "running") halt(key, target);
    else if (confirmed) {
      worker.lease.refresh();
      worker.child.stdin?.write("alive\n");
    }
    return;
  }
  if (target === "running" && (!confirmed || !remote.claimId || !remote.agentId)) return;
  const state = read(key) ?? {
    id: job.id, attempt: remote.attempt, name: job.datasetName, agentId: remote.targetAgentId || "",
    interval: plan.interval, timeout: plan.timeout, phase: "queued", entries: [],
    lanes: plan.lanes.map(l => ({slot:l.slot, seq:0, ok:0, fail:0, message:"等待发送"})),
  };
  if (["error", "ended"].includes(state.phase)) return;
  if (target === "running") {
    state.agentId = remote.agentId!;
    start(key, state, plan);
  } else if (state.phase !== target || !state.entries.length) transition(key, state, target);
}
