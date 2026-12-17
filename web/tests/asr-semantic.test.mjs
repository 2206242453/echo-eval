import assert from "node:assert/strict";
import { cp, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { test, after } from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const hook = registerHooks({
  resolve(specifier, context, next) {
    return next(context.parentURL?.endsWith(".ts") && /^\.\/[\w-]+$/.test(specifier)
      ? specifier + ".ts" : specifier, context);
  },
});
after(() => hook.deregister());
const { createAsrQueue, prepareAsrReview, semanticEnabled } = await import("../src/lib/asr-semantic.ts");
const { sanitizeOverrides, readRunParamDefaults } = await import("../src/lib/run-params.ts");
const jobId = "job_asr";
const put = (file, data) => writeFile(file, JSON.stringify(data));
const read = async file => JSON.parse(await readFile(file, "utf8"));

async function until(fn) {
  for (let i = 0; i < 160; ++i) {
    if (await fn()) return;
    await sleep(40);
  }
  assert.fail("Timed out waiting for the asynchronous comparison");
}

async function fixture(t) {
  const root = await mkdtemp(path.join(tmpdir(), "echo-asr-"));
  const env = { ...process.env };
  t.after(async () => {
    process.env = env;
    await rm(root, { recursive: true, force: true, maxRetries: 3 });
  });
  process.env.ECHO_EVAL_ROOT = root;
  process.env.ECHO_EVAL_MODE = "cloud";
  const base = path.join(root, "artifacts", "web", "jobs", jobId);
  const job = { id: jobId, status: "passed", taskType: "sec-control", remote: {attempt: 1},
    createdAt:"2026-12-16T00:00:00Z", results: [], params: { asr_enabled: false } };
  const dir = path.join(base, "attempts", "1", "cases", "one");
  await mkdir(dir, { recursive: true });
  const row = {case_id:"TEST", run_dir:dir, passed:true, metrics:{asr_transcript_status:"mismatch"}};
  const text = "音量调到50%";
  const steps = [{index:1, text, source_row:2, round_index:1}];
  const rounds = [{round_index:1, source_row:2, utterances:[text], category:"快路径", expected:"音量改变"}];
  await put(path.join(dir, "case.json"), {case_id: row.case_id, object:"系统操控", steps, rounds});
  await put(path.join(dir, "timeline.json"), {steps});
  const raw = {mode:"secperf", total:1, asr_tail: {utterances:[{text,index:1,text_differs:true,
    asr_text:"音量调到百分之五十。",latency_ms:56}]},utterances:[{index:1,text,device_control_ms:123}]};
  const file = path.join(dir,"latency_summary.json");
  await put(file, raw);
  row.asrReview = prepareAsrReview(job, row);
  job.results.push(row);
  return {job,root,base,row,raw,file};
}

test("default on for cloud voice control only, independent of the screenshot judge", async t => {
  const {job,row,raw,file} = await fixture(t);
  assert.equal(readRunParamDefaults().asr_semantic_enabled,true);
  assert.equal(sanitizeOverrides({asr_semantic_enabled:false}).asr_semantic_enabled,false);
  assert.equal(semanticEnabled(job),true);
  for (const change of [{taskType:"dialogue-voice"},{taskType:"agent-task"},{remote:undefined},
    {params:{use_text_interface:true}}, {params:{asr_semantic_enabled:false}}]) {
    assert.equal(prepareAsrReview({...job,...change},row),undefined);
  }
  for (const bad of [{asr_text:null},{text:"其它指令"},{index:8},{asr_text:"  "}]) {
    const original = raw.asr_tail.utterances[0];
    await put(file,{...raw,asr_tail:{utterances:[{...original,...bad}]}});
    assert.equal(prepareAsrReview(job,row),undefined);
  }
});

test("recover persisted job, invalidate provisional path success and refresh the existing filter", async t => {
  const {job,root,base,row,file,raw} = await fixture(t);
  await cp(fileURLToPath(new URL("../../src", import.meta.url)), path.join(root,"src"), {
    recursive:true, filter:entry => path.basename(entry) !== "__pycache__",
  });
  const {readJob, getCaseDetail} = await import("../src/lib/jobs.ts");
  const {readJobsPathSuccess} = await import("../src/lib/job-path-success.ts");
  const {readJobMetric} = await import("../src/lib/job-metric-snapshots.ts");
  const state = path.join(base,"job.json");
  await put(state,job);
  const initial = readJob(job.id);
  assert.equal(initial.results[0].asrReview.pending,true);
  await readJobsPathSuccess([initial]);
  assert.equal(readJobMetric(initial,"path-success"),undefined);
  await until(async () => !(await read(state)).results[0].asrReview.pending);
  const completed = readJob(job.id);
  assert.equal(completed.results[0].metrics.asr_transcript_status,"match");
  const detail = getCaseDetail(job.id,row.case_id,completed);
  const record = detail.latency.asr_tail.utterances[0];
  assert.equal(record.text_differs,false);
  assert.equal(record.raw_text_differs,true);
  assert.equal(record.asr_text,raw.asr_tail.utterances[0].asr_text);
  assert.equal(record.latency_ms,56);
  assert.deepEqual((await read(file)).utterances,raw.utterances);
  const result = await readJobsPathSuccess([completed]);
  assert.deepEqual(result.data.items[job.id].asr_match.fast,{passed:1,count:1});
  assert.deepEqual(readJobMetric(completed,"path-success").asr_match.fast,{passed:1,count:1});
});

test("deduplicate progress, replay lost ACK without a second call and ignore stale rerun", async t => {
  const {job,row,file,raw} = await fixture(t);
  let calls = 0, saves = 0;
  const queue = createAsrQueue(async pairs => {
    calls++;
    await sleep(20);
    return { items: pairs.map(p => ({ index:p.index, same:true, reason:"数字", source:"rule" })) };
  });
  const store = { read:() => job, save:() => saves++ };
  queue(job,store);
  queue(job,store);
  assert.equal(calls,0);
  await until(() => saves === 1);
  assert.equal(calls,1);
  assert.equal(row.metrics,undefined);
  await put(file,raw);
  row.asrReview=prepareAsrReview(job,row);
  queue(job,store);
  await until(() => saves === 2);
  assert.equal(calls,1);
  assert.equal((await read(file)).asr_tail.utterances[0].text_differs,false);

  raw.asr_tail.utterances[0].asr_text="音量调到50％";
  await put(file,raw);
  row.asrReview=prepareAsrReview(job,row);
  let release;
  const gate = new Promise(res => {release=res});
  let started = false;
  const delayed = createAsrQueue(async () => {
    started = true;
    await gate;
    return {items:[{index:1,same:true,reason:"数字",source:"rule"}]};
  });
  delayed(job,store);
  await until(() => started);
  job.remote.attempt=2;
  job.results=[{...row,run_dir:"other",asrReview:undefined}];
  release();
  await sleep(30);
  assert.equal(saves,2);
  assert.deepEqual(await read(file),raw);
});
