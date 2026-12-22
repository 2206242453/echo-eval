import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdir, mkdtemp, readdir, rm, writeFile } from "node:fs/promises";
import { readFileSync } from "node:fs";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";

const hooks = registerHooks({
  // The runs route also loads JobHistoryError, which uses a TS parameter property.
  load(url, context, next) {
    if (!url.endsWith("/lib/job-history.ts")) return next(url, context);
    const source = stripTypeScriptTypes(readFileSync(new URL(url), "utf8"), { mode: "transform" });
    return { format: "module", source, shortCircuit: true };
  },
  resolve(specifier, context, next) {
    if (specifier === "next/server") return next("next/server.js", context);
    if (specifier.startsWith("@/")) return next(new URL("../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    return next(context.parentURL?.endsWith(".ts") && /^\.\/[\w-]+$/.test(specifier)
      ? specifier + ".ts" : specifier, context);
  },
});
const { POST, GET: download } = await import("../src/app/api/agent/route.ts");
const updates = await import("../src/app/api/assistant-update/route.ts");
const agentConfig = await import("../src/app/api/config/agent/route.ts");
const { updateDir, lastUpdate, maxApkBytes } = await import("../src/lib/assistant-update.ts");
const runs = await import("../src/app/api/runs/route.ts");
const runControl = await import("../src/app/api/runs/[id]/route.ts");
const { nextBeijingStart } = await import("../src/lib/run-schedule.ts");
const reruns = await import("../src/app/api/runs/[id]/rerun/route.ts");
const { datasetsRoot } = await import("../src/lib/paths.ts");
const { queueAgentEnvCheck } = await import("../src/lib/agent-env-check.ts");
const { createCloudAgent } = await import("../src/lib/cloud-agent-config.ts");
const { cancelJob, jobDir, readJob, setJobPaused, writeJob } = await import("../src/lib/jobs.ts");
hooks.deregister();

async function connect(agentId) {
  const { token } = createCloudAgent(agentId, agentId);
  const headers = {
    authorization: "Bearer " + token,
    "x-echo-agent": agentId,
    "x-echo-agent-connection": "test:" + agentId,
    "x-echo-agent-bridge-key": process.env.ECHO_EVAL_AGENT_BRIDGE_KEY,
  };
  async function post(action, data = {}, status = 200) {
    const response = await POST(new Request("http://localhost/api/agent", {
      method: "POST", headers, body: JSON.stringify({ action, deviceOk: true, voiceBatch: true, ...data }),
    }));
    assert.equal(response.status, status, agentId + ": " + action);
    return response.json();
  }
  await post("socket-connect");
  await post("heartbeat");
  post.apk = (job, claim) => download(new Request("http://localhost/api/agent?" +
    new URLSearchParams({ kind: "assistant-apk", job, claim }), { headers }));
  return post;
}

async function queue(id, targetAgentId, taskType) {
  const datasetSourcePath = path.join(jobDir(id), taskType === "dialogue-voice" ? "dataset.zip" : "dataset.xlsx");
  writeJob({
    id, datasetSourcePath, taskType, createdAt: new Date().toISOString(), pauseSupported: true,
    backend: "mock", status: "queued", results: [], remote: { attempt: 1, targetAgentId },
  });
  await writeFile(datasetSourcePath, "");
}

async function devices(t) {
  const root = await mkdtemp(path.join(tmpdir(), "echo-agent-dispatch-"));
  const before = { ...process.env };
  t.after(async () => {
    process.env = before;
    await rm(root, { recursive: true, force: true, maxRetries: 3 });
  });
  Object.assign(process.env, {
    ECHO_EVAL_ROOT: root, ECHO_EVAL_MODE: "cloud", ECHO_EVAL_AGENT_SERVER_ID: "test", ECHO_EVAL_AGENT_BRIDGE_KEY: "test",
  });
  const a = await connect("s50-a");
  const b = await connect("s50-b");
  return { a, b };
}

async function dataset(id) {
  const dir = path.join(datasetsRoot(), id);
  const filename = id === "dialogue-voice" ? "dataset.zip" : "dataset.csv";
  await mkdir(dir, { recursive: true });
  await writeFile(path.join(dir, filename), "test");
  await writeFile(path.join(dir, "meta.json"), JSON.stringify({ id, name: id, kind: id, filename }));
}

const url = "http://localhost/api/runs";
const request = body => new Request(url, { method: "POST", body: JSON.stringify(body) });
const start = (agentId, datasetId = "sec-control") => runs.POST(request({
  agentId, datasetId, backend: "mock", params: { use_text_interface: true },
}));
const rerun = id => reruns.POST(request({ mode: "case", caseId: "one" }), { params: Promise.resolve({ id }) });
const active = async (agentId, id = "") => (await runs.GET(
  new Request(url + "?" + new URLSearchParams({ view: "active", agentId, id })),
)).json();

const capability = { s50Ip: "192.168.8.100", assistantUpdateSupported: true };
const apk = Buffer.concat([Buffer.from("504b0304", "hex"), Buffer.alloc(90000, 1)]);
function adminHeaders() {
  Object.assign(process.env, {
    ECHO_EVAL_WEB_USER: "test-admin", ECHO_EVAL_WEB_PASSWORD: "a-long-test-password", ECHO_EVAL_PUBLIC_ORIGIN: "http://localhost",
  });
  return { authorization: "Basic " + btoa("test-admin:a-long-test-password"), origin: "http://localhost" };
}
const upload = (params = {}, body = apk, headers = {}) => updates.POST(
  new Request("http://localhost/api/assistant-update?" + new URLSearchParams({
    agentId: "s50-a", name: "语音助手.apk", s50Ip: capability.s50Ip, ...params,
  }), {
    method: "POST", body, duplex: "half",
    headers: { ...adminHeaders(), "content-type": "application/vnd.android.package-archive", ...headers },
  }),
);
const pendingFiles = async () => (await readdir(updateDir())).filter(name => name.endsWith(".apk"));

test("assistant APK is exclusive to the selected S50 and cannot be installed twice", async t => {
  const { a, b } = await devices(t);
  await dataset("sec-control");
  await a("heartbeat", capability);
  await b("heartbeat", { ...capability, s50Ip: "192.168.8.101" });
  const result = await upload();
  assert.equal(result.status, 201);
  const { item } = await result.json();
  assert.equal(item.status, "queued");
  assert.equal((await upload()).status, 409);
  assert.equal((await start("s50-a")).status, 409);
  assert.equal((await a("signal")).assistantUpdateId, item.id);
  assert.equal((await b("signal")).assistantUpdateId, undefined);
  assert.equal((await b("assistant-claim", { id: item.id })).update, null);
  const { update } = await a("assistant-claim", { id: item.id });
  const { id, claimId } = update;
  assert.equal(update.sha256, createHash("sha256").update(apk).digest("hex"));
  assert.equal(update.s50Ip, capability.s50Ip);
  assert.equal((await a("assistant-claim", { id })).update, null);
  assert.equal((await b.apk(id, claimId)).status, 409);
  assert.equal((await a.apk(id, "other")).status, 409);
  assert.deepEqual(Buffer.from(await (await a.apk(id, claimId)).arrayBuffer()), apk);
  const receipt = { id, claimId, status: "completed", message: "安装成功，当前版本 2.0" };
  assert.equal((await a("assistant-finish", receipt)).ok, false);
  assert.equal((await a("assistant-install", { id, claimId })).ok, true);
  assert.equal((await a("assistant-install", { id, claimId })).ok, false);
  assert.deepEqual(await pendingFiles(), []);
  assert.equal((await a.apk(id, claimId)).status, 409);
  assert.equal((await b("assistant-finish", receipt)).ok, false);
  await a("socket-disconnect");
  assert.equal(lastUpdate("s50-a").status, "installing");
  await a("socket-connect");
  await a("heartbeat", capability);
  assert.equal((await a("signal")).assistantUpdateId, undefined);
  assert.equal((await a("assistant-finish", receipt)).ok, true);
  assert.equal((await a("assistant-finish", receipt)).ok, true);
  const config = await agentConfig.GET(new Request("http://localhost/api/config/agent", { headers: adminHeaders() }));
  const state = (await config.json()).items.find(agent => agent.agentId === "s50-a");
  assert.equal(state.assistantUpdateSupported, true);
  assert.equal(state.assistantUpdate.message, receipt.message);
  assert.equal(state.assistantUpdate.status, "completed");
  assert.equal(state.assistantUpdate.s50Ip, capability.s50Ip);
  assert.equal(state.assistantUpdate.claimId, undefined);
  assert.equal((await start("s50-a")).status, 200);
  assert.equal((await upload()).status, 409);
});

test("assistant upload checks credentials, agent capability, target, APK format and cleanup after disconnection", async t => {
  const { a } = await devices(t);
  assert.equal((await upload({}, apk, { authorization: "" })).status, 401);
  assert.equal((await upload({}, apk, { origin: "https://other.invalid" })).status, 403);
  assert.equal((await upload()).status, 409);
  await a("heartbeat", capability);
  assert.equal((await upload({ s50Ip: "192.168.8.101" })).status, 409);
  assert.equal((await upload({ name: "../x.apk" })).status, 400);
  assert.equal((await upload({ name: "x.exe" })).status, 400);
  assert.equal((await upload({}, apk, { "content-length": String(maxApkBytes + 1) })).status, 413);
  assert.equal((await upload({}, Buffer.alloc(99))).status, 400);
  assert.deepEqual(await pendingFiles(), []);
  const { item } = await (await upload()).json();
  const { update } = await a("assistant-claim", { id: item.id });
  await a("heartbeat", { ...capability, s50Ip: "192.168.8.101" });
  assert.equal((await a("assistant-install", update)).ok, false);
  await a("socket-disconnect");
  assert.equal(lastUpdate("s50-a").status, "failed");
  assert.deepEqual(await pendingFiles(), []);
  assert.equal((await upload()).status, 409);
});

test("an unclaimed APK expires, while a missing installation receipt needs manual verification", async t => {
  const { a, b } = await devices(t);
  await a("heartbeat", capability);
  await b("heartbeat", capability);
  queueAgentEnvCheck("s50-b", "test:s50-b");
  assert.equal((await upload({ agentId: "s50-b" })).status, 409);
  assert.equal((await upload()).status, 201);
  const advance = ms => {
    const now = Date.now();
    const clock = t.mock.method(Date, "now", () => now + ms);
    try { return lastUpdate("s50-a"); }
    finally { clock.mock.restore(); }
  };
  assert.equal(advance(61000).status, "failed");
  assert.deepEqual(await pendingFiles(), []);
  const { item } = await (await upload()).json();
  const { update } = await a("assistant-claim", { id: item.id });
  assert.equal((await a("assistant-install", update)).ok, true);
  assert.equal(advance(211000).status, "unknown");
  assert.equal((await a("assistant-install", update)).ok, false);
  assert.equal((await a("assistant-finish", { ...update, status: "completed", message: "ok" })).ok, true);
  assert.equal(lastUpdate("s50-a").status, "completed");
});

test("an overlapping test started during an APK upload prevents the update", async t => {
  const { a } = await devices(t);
  await dataset("sec-control");
  await a("heartbeat", capability);
  const body = new ReadableStream({
    async pull(controller) {
      assert.equal((await start("s50-a")).status, 200);
      controller.enqueue(apk);
      controller.close();
    },
  }, { highWaterMark: 0 });
  assert.equal((await upload({}, body)).status, 409);
  assert.deepEqual(await pendingFiles(), []);
  assert.equal(lastUpdate("s50-a"), null);
});

test("queued, paused and stopping runs reserve only their device, including reruns and simultaneous submissions", async t => {
  const { a, b } = await devices(t);
  await dataset("dialogue-voice");
  await dataset("sec-control");
  const submissions = await Promise.all([start("s50-a", "dialogue-voice"), start("s50-a", "dialogue-voice")]);
  assert.deepEqual(submissions.map(res => res.status).sort(), [200, 409]);
  const first = await submissions.find(res => res.ok).json();
  assert.equal((await active("s50-a")).job.id, first.id);
  assert.equal((await active("s50-b", first.id)).job, null);
  assert.equal((await start("s50-a")).status, 409);
  const claim = (await a("claim")).job;
  setJobPaused(first.id, true);
  assert.equal((await start("s50-a")).status, 409);
  const second = await (await start("s50-b")).json();
  assert.equal((await active("s50-b", first.id)).job.id, second.id);
  assert.equal((await b("claim")).job.id, second.id);
  cancelJob(first.id);
  assert.equal((await start("s50-a")).status, 409);
  await a("finish", { id: first.id, claimId: claim.claimId, stopped: true });
  const next = await (await start("s50-a")).json();
  assert.equal((await rerun(first.id)).status, 409);
  assert.equal(readJob(first.id).remote.attempt, 1);
  cancelJob(next.id);
  assert.equal((await rerun(first.id)).status, 200);
  assert.equal((await active("s50-a")).job.remote.attempt, 2);
  assert.equal((await active("s50-b")).job.status, "running");
});

test("confirmations and disconnected states are independent for two resumable runs", async t => {
  const { a, b } = await devices(t);
  await dataset("sec-control");
  for (const agentId of ["s50-a", "s50-b"]) assert.equal((await start(agentId)).status, 200);
  const left = (await a("claim", { resumableRun: true })).job;
  const right = (await b("claim", { resumableRun: true })).job;
  await a("confirm-run", left);
  await b("confirm-run", right);
  assert.equal(readJob(left.id).recoveryState, undefined);
  assert.equal(readJob(right.id).recoveryState, undefined);
  await a("socket-disconnect");
  assert.equal(readJob(left.id).recoveryState, "waiting_agent");
  assert.equal(readJob(right.id).recoveryState, undefined);
  assert.equal((await b("signal")).jobId, right.id);
  assert.equal((await start("s50-b")).status, 409);
});

test("pending environment check reserves its own device and surfaces the reason", async t => {
  await devices(t);
  await dataset("sec-control");
  queueAgentEnvCheck("s50-a", "test:s50-a");
  const check = await active("s50-a");
  assert.equal(check.busy, true);
  assert.match(check.reason, /环境/);
  assert.equal((await start("s50-a")).status, 409);
  assert.equal((await start("s50-b")).status, 200);
});

test("Agents run dialogue and sec-control together, but claim and control only their own jobs", async t => {
  const { a, b } = await devices(t);
  await queue("job_a", "s50-a", "dialogue-voice");
  assert.equal((await b("signal")).ready, false);
  assert.equal((await b("claim")).job, null);
  const first = (await a("claim")).job;
  assert.equal(first.id, "job_a");
  await queue("job_b", "s50-b", "sec-control");
  assert.deepEqual(await b("signal"), { ready: true, command: null });
  const claims = await Promise.all([b("claim"), b("claim")]);
  const second = claims.find(result => result.job)?.job;
  assert.equal(second.id, "job_b");
  assert.deepEqual(claims.find(result => !result.job), { job: null, blocked: "job_b" });
  assert.equal((await a("recover")).job.claimId, first.claimId);
  assert.equal((await b("recover")).job.claimId, second.claimId);

  setJobPaused(first.id, true);
  assert.deepEqual(await a("signal"), { ready: false, jobId: first.id, command: "pause" });
  assert.deepEqual(await b("signal"), { ready: false, jobId: second.id, command: null });
  assert.equal((await b("progress", { id: first.id, claimId: first.claimId }, 409)).code, "claim_lost");
  assert.equal((await b("progress", { id: second.id, claimId: second.claimId })).command, null);
  setJobPaused(first.id, false);
  assert.equal((await a("signal")).command, null);
  cancelJob(first.id);
  assert.equal((await a("signal")).command, "stop");
  assert.equal((await b("signal")).command, null);
  await a("finish", { id: first.id, claimId: first.claimId, stopped: true });
  assert.equal(readJob(first.id).status, "cancelled");
  assert.equal(readJob(second.id).status, "running");
  await queue("job_next", "s50-a", "sec-control");
  assert.equal((await a("claim")).job.id, "job_next");
  assert.equal((await b("signal")).jobId, second.id);
});

test("a legacy untargeted job goes to exactly one Agent without blocking the other", async t => {
  const { a, b } = await devices(t);
  await queue("job_legacy", undefined, "dialogue-voice");
  const [left, right] = await Promise.all([a("claim"), b("claim")]);
  assert.equal([left, right].filter(reply => reply.job?.id === "job_legacy").length, 1);
  const [idle, active, target] = left.job ? [b, a, "s50-b"] : [a, b, "s50-a"];
  await queue("job_dialogue", target, "dialogue-voice");
  assert.equal((await idle("claim")).job.id, "job_dialogue");
  assert.equal((await active("signal")).jobId, "job_legacy");
});

test("voiceprint batches require explicit support at submission and claim", async t => {
  const {a} = await devices(t);
  await dataset("dialogue-voice");
  const create = value => runs.POST(request({
    agentId: "s50-a", datasetId: "dialogue-voice", backend: "mock", params: {dialogue_voiceprint: value},
  }));
  assert.equal((await create("true")).status, 400);
  assert.equal((await create(true)).ok, false);
  await a("heartbeat", {voiceprintBatch: true});
  const response = await create(true);
  assert.equal(response.ok, true, JSON.stringify(await response.clone().json()));
  assert.equal((await a("claim")).job, null);
  const {job} = await a("claim", {voiceprintBatch: true});
  assert.equal(job.params.dialogue_voiceprint, true);
  assert.equal(job.params.voiceprint_grouping, "auto");
});

const overnight = "2026-12-22T03:00";
const due = Date.parse(overnight + ":00+08:00");
const schedule = (overrides = {}) => runs.POST(request({
  agentId: "s50-a", datasetId: "dialogue-voice", caseId: "239", backend: "mock",
  scheduledAt: overnight, params: { dialogue_reply_quiet_sec: 12 }, ...overrides,
}));
const cancelAppointment = id => runControl.DELETE(
  new Request(url + "/" + id + "?scheduleOnly=1", { method: "DELETE" }), { params: Promise.resolve({ id }) },
);

async function evening(t) {
  t.mock.timers.enable({apis: ["Date"], now: Date.parse("2026-12-21T21:00:00+08:00")});
  const connections = await devices(t);
  await dataset("dialogue-voice");
  return connections;
}

test("Beijing presets choose the next occurrence, including midnight and year rollover", () => {
  assert.equal(nextBeijingStart(3, due - 1), overnight);
  assert.equal(nextBeijingStart(3, due), "2026-12-23T03:00");
  assert.equal(nextBeijingStart(4, due), "2026-12-22T04:00");
  assert.equal(nextBeijingStart(4, Date.parse("2026-12-31T16:30:00Z")), "2027-01-01T04:00");
});

test("appointment survives a closed browser, respects the chosen device and can be claimed only once", async t => {
  const { a, b } = await evening(t);
  const response = await schedule();
  assert.equal(response.status, 200);
  const job = await response.json();
  assert.equal(job.status, "scheduled");
  assert.equal(job.scheduledAt, overnight + ":00.000+08:00");
  assert.equal((await active("s50-a")).job, null);
  assert.equal((await a("signal")).ready, false);
  assert.equal((await a("claim")).job, null);
  assert.equal((await rerun(job.id)).ok, false);
  assert.equal((await schedule()).status, 409);
  await writeFile(path.join(datasetsRoot(), "dialogue-voice", "dataset.zip"), "replacement");
  assert.equal(readFileSync(job.datasetSourcePath, "utf8"), "test");
  await a("socket-disconnect");
  t.mock.timers.setTime(due - 1);
  await a("socket-connect");
  await a("heartbeat");
  assert.equal((await a("claim")).job, null);
  t.mock.timers.setTime(due);
  assert.equal((await b("signal")).ready, false);
  assert.equal((await b("claim")).job, null);
  assert.equal((await a("signal")).ready, true);
  assert.equal((await a("claim", { deviceOk: false })).job, null);
  assert.equal((await a("claim", { voiceBatch: false })).job, null);
  const attempts = await Promise.all([a("claim"), a("claim")]);
  const claimed = attempts.filter(x => x.job);
  assert.equal(claimed.length, 1);
  assert.equal(claimed[0].job.id, job.id);
  assert.equal(claimed[0].job.caseId, "239");
  assert.equal(claimed[0].job.params.dialogue_reply_quiet_sec, 12);
  assert.equal((await cancelAppointment(job.id)).status, 409);
  assert.equal((await a("signal")).command, null);
  await a("finish", { id: job.id, claimId: claimed[0].job.claimId, stopped: true });
  t.mock.timers.setTime(due + 86400000);
  assert.equal((await a("claim")).job, null);
});

test("scheduled run does not reserve the Agent and waits behind a manual job", async t => {
  const { a } = await evening(t);
  const scheduled = await (await schedule()).json();
  const manual = await (await start("s50-a", "dialogue-voice")).json();
  assert.equal(manual.status, "queued");
  t.mock.timers.setTime(due);
  const { job } = await a("claim");
  assert.equal(job.id, manual.id);
  assert.equal((await a("claim")).blocked, manual.id);
  assert.equal(readJob(scheduled.id).status, "scheduled");
  await a("finish", { id: job.id, claimId: job.claimId, stopped: true });
  t.mock.timers.setTime(due + 60000);
  assert.equal((await a("claim")).job.id, scheduled.id);
});

test("offline appointments expire even without an Agent and cannot start late", async t => {
  const { a } = await evening(t);
  const { id } = await (await schedule()).json();
  await a("socket-disconnect");
  t.mock.timers.setTime(due + 15 * 60000);
  const sweep = await POST(new Request("http://localhost/api/agent", {
    method: "POST", headers: { "x-echo-agent-bridge-key": process.env.ECHO_EVAL_AGENT_BRIDGE_KEY },
    body: JSON.stringify({action: "sweep-offline"}),
  }));
  assert.equal(sweep.status, 200);
  const missed = JSON.parse(readFileSync(path.join(jobDir(id), "job.json"), "utf8"));
  assert.equal(missed.status, "error");
  assert.match(missed.note, /错过预约时间/);
  await a("socket-connect");
  await a("heartbeat");
  assert.equal((await a("claim")).job, null);
});

test("cancelled appointments cannot be dispatched, even after a prior ready signal", async t => {
  const { a } = await evening(t);
  const { id } = await (await schedule()).json();
  t.mock.timers.setTime(due);
  await a("heartbeat");
  assert.equal((await a("signal")).ready, true);
  assert.equal((await cancelAppointment(id)).status, 200);
  assert.equal(readJob(id).status, "cancelled");
  assert.equal((await a("claim")).job, null);
});

test("an appointed sec-control run passes its disabled recording setting to the Agent", async t => {
  const { a } = await evening(t);
  await dataset("sec-control");
  const response = await schedule({
    datasetId: "sec-control",
    params: { recording_enabled: false },
  });
  assert.equal(response.status, 200);
  const { id } = await response.json();
  t.mock.timers.setTime(due);
  await a("heartbeat");
  const { job } = await a("claim");
  assert.equal(job.id, id);
  assert.equal(job.params.recording_enabled, false);
});

test("a missing target, invalid date, past time or demo must not start an immediate job", async t => {
  const { a } = await evening(t);
  for (const options of [{agentId: undefined}, {scheduledAt: null}, {scheduledAt: ""}, {demo: true},
    {scheduledAt: "2027-02-30T03:00"}, {scheduledAt: "2026-12-21T21:00"}, {scheduledAt: "2026-12-21T03:00"}]) {
    assert.equal((await schedule(options)).ok, false);
  }
  assert.equal((await a("claim")).job, null);
});

test("a custom daytime schedule starts at the selected minute in Beijing, independently of host time zone", async t => {
  const { a } = await evening(t);
  const when = "2026-12-22T14:37";
  const ms = Date.parse(when + ":00+08:00");
  const {id} = await (await schedule({scheduledAt: when})).json();
  assert.equal(readJob(id).scheduledAt, "2026-12-22T14:37:00.000+08:00");
  t.mock.timers.setTime(ms - 1);
  await a("heartbeat");
  assert.equal((await a("signal")).ready, false);
  assert.equal((await a("claim")).job, null);
  t.mock.timers.setTime(ms);
  assert.equal((await a("signal")).ready, true);
  assert.equal((await a("claim")).job.id, id);
});

test("a scheduled control run can be booked during another run and stays bound to its own Agent", async t => {
  const { a, b } = await evening(t);
  await dataset("sec-control");
  const manual = await (await start("s50-a")).json();
  const first = await a("claim");
  assert.equal(first.job.id, manual.id);
  const params = { datasetId: "sec-control", params: {use_text_interface: true} };
  const scheduled = await (await schedule(params)).json();
  const second = await (await schedule({...params, agentId: "s50-b"})).json();
  assert.equal(scheduled.status, "scheduled");
  assert.equal(second.status, "scheduled");
  assert.equal((await active("s50-a")).job.id, manual.id);
  t.mock.timers.setTime(due);
  await a("heartbeat");
  await b("heartbeat");
  assert.equal((await a("signal")).ready, false);
  assert.equal((await b("claim")).job.id, second.id);
  await a("finish", { id: first.job.id, claimId: first.job.claimId, stopped: true });
  assert.equal((await a("claim")).job.id, scheduled.id);
  t.mock.timers.setTime(due + 16 * 60000);
  await a("heartbeat");
  assert.equal(readJob(scheduled.id).status, "running");
});
