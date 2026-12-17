import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from "node:fs";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { setTimeout as sleep } from "node:timers/promises";

const hook = registerHooks({
  resolve(specifier, context, next) {
    return next(context.parentURL?.endsWith(".ts") && /^\.\/[\w-]+$/.test(specifier)
      ? specifier + ".ts" : specifier, context);
  },
});
const { backgroundConfig, saveBackgroundSettings, makeBackgroundPlan, validateBackgroundPlan } =
  await import("../src/lib/concurrency-config.ts");
const { syncStreams, streamView, suspendStreams } = await import("../src/lib/concurrency.ts");
const { listJobSummaries } = await import("../src/lib/jobs.ts");
hook.deregister();

function fixture(t) {
  const root = mkdtempSync(path.join(tmpdir(), "echo-concurrency-"));
  const before = {...process.env};
  t.after(() => {
    suspendStreams("device");
    process.env = before;
    rmSync(root, {recursive:true, force:true, maxRetries:5});
  });
  Object.assign(process.env, {ECHO_EVAL_ROOT:root, ECHO_EVAL_MODE:"cloud", AISF_P12_PASSWORD:"test",
    AISF_TASK_TOKEN_01:"fake-value", AISF_TASK_TOKEN_02:"fake-value2"});
  delete process.env.AISF_TASK_TOKEN_03;
  delete process.env.AISF_TLS_DIR;
  const dir = path.join(root, ".runtime","aisf");
  mkdirSync(path.join(dir,"tls"), {recursive:true});
  mkdirSync(path.join(dir,"photo"), {recursive:true});
  for (const name of ["tls/ca.crt", "tls/tls.p12","photo/test.jpg"]) writeFileSync(path.join(dir,name),"");
  const profiles = [1,2,3].map(i => ({account:"account"+i, device_uuid:"device"+i, token_env:"AISF_TASK_TOKEN_0"+i,text:"click"+i}));
  writeFileSync(path.join(dir,"profiles.json"),JSON.stringify({profiles}));
  return root;
}

test("one real device by default; cap total by available distinct slots; no credentials in settings or plans", t => {
  const root = fixture(t);
  assert.equal(makeBackgroundPlan(1), undefined);
  assert.equal(makeBackgroundPlan(undefined), undefined);
  assert.equal(backgroundConfig().capacity, 2);
  for (const invalid of [null, "3",0,2.5,4,22]) assert.throws(() => makeBackgroundPlan(invalid));
  assert.throws(() => saveBackgroundSettings({interval:0,timeout:2,enabled:[1],text:""}));
  saveBackgroundSettings({interval:2,timeout:3,enabled:[2,3],text:"override"});
  const plan = makeBackgroundPlan(2);
  assert.deepEqual(plan.lanes, [{slot:2,text:"override"}]);
  assert.doesNotMatch(JSON.stringify({plan,config:backgroundConfig()}), /fake-value|account2|device2/);
  assert.throws(() => makeBackgroundPlan(3));
  writeFileSync(path.join(root,".runtime/aisf/profiles.json"), "{}");
  assert.throws(() => validateBackgroundPlan(plan));
  process.env.ECHO_EVAL_MODE = "local";
  assert.throws(() => makeBackgroundPlan(2));
});

test("PEM mode creates 20 independent lanes from business templates with no fixed credentials", t => {
  const root = fixture(t);
  const dir = path.join(root, ".runtime", "aisf");
  const legacy = makeBackgroundPlan(2);
  assert.equal(legacy.accountMode, "fixed");
  const pem = path.join(root, "dev-tls");
  mkdirSync(pem);
  process.env.AISF_TLS_DIR = pem;
  delete process.env.AISF_P12_PASSWORD;
  delete process.env.AISF_TASK_TOKEN_01;
  delete process.env.AISF_TASK_TOKEN_02;
  for (const name of ["ca.pem","tls.pem","tls.key"]) writeFileSync(path.join(pem,name),"test");
  const config = backgroundConfig();
  assert.equal(config.accountMode,"random");
  assert.equal(config.capacity,20);
  assert.deepEqual(config.issues,[]);
  assert.throws(() => validateBackgroundPlan(legacy));
  const plan = makeBackgroundPlan(6);
  assert.equal(plan.accountMode,"random");
  assert.deepEqual(plan.lanes.map(l => l.text), ["click1","click2","click3","click1","click2"]);
  assert.doesNotMatch(JSON.stringify({plan,config}), /account1|device2|dev-tls|fake-value/);
  validateBackgroundPlan(plan);
  writeFileSync(path.join(dir,"profiles.json"),JSON.stringify({defaults:{text:"默认语料"}}));
  assert.equal(makeBackgroundPlan(21).lanes[19].text,"默认语料");
  saveBackgroundSettings({interval:2,timeout:12,enabled:[2,20],text:"点击第一行"});
  assert.deepEqual(makeBackgroundPlan(3).lanes,[{slot:2,text:"点击第一行"},{slot:20,text:"点击第一行"}]);
});

test("a partial PEM bundle blocks dispatch even when P12 files are available", t => {
  const root = fixture(t);
  const tls = path.join(root,".runtime","aisf","tls");
  writeFileSync(path.join(tls,"ca.pem"),"");
  assert.equal(backgroundConfig().capacity,0);
  assert.throws(() => makeBackgroundPlan(2), /tls\.pem.*tls\.key/);
  assert.equal(makeBackgroundPlan(1),undefined);
  process.env.AISF_TLS_DIR = "relative";
  assert.ok(backgroundConfig().issues.some(issue => issue.includes("绝对路径")));
});

test("run list counts the S50 plus the saved background lanes independently of current account capacity", t => {
  const root = fixture(t);
  const lanes = Array.from({length:5}, (_, i) => ({slot:i+1, text:"background text"}));
  for (const [id, fields] of Object.entries({
    job_six: {taskType:"sec-control", background:{lanes}, status:"queued"},
    job_single: {taskType:"sec-control"},
    job_legacy: {evaluationLabel:"sec-control"},
    job_dialogue: {taskType:"dialogue-voice"},
    job_demo: {demo:true},
  })) {
    const dir = path.join(root,"artifacts","web","jobs",id);
    mkdirSync(dir,{recursive:true});
    writeFileSync(path.join(dir,"job.json"), JSON.stringify({
      id, datasetName:id, status:"passed", results:[], remote:{attempt:1}, ...fields,
    }));
  }
  const rows = listJobSummaries();
  assert.deepEqual(Object.fromEntries(rows.map(row => [row.id, row.totalConcurrency])), {
    job_six:6, job_single:1, job_legacy:1, job_dialogue:null, job_demo:null,
  });
  assert.doesNotMatch(JSON.stringify(rows), /background text/);
});

test("an Agent claim starts N-1 lanes once, pause and disconnect halt them, attempts stay separate", async t => {
  const root = fixture(t);
  const workerDir = path.join(root, "src","echo_eval","aisf");
  mkdirSync(workerDir,{recursive:true});
  writeFileSync(path.join(workerDir,"worker.py"), [
    "import sys,json", "plan=json.loads(sys.stdin.readline())",
    "assert plan['runKey'] in ('job_stream__1', 'job_stream__2')",
    "for i,lane in enumerate(plan['lanes'],1):",
    "    print(json.dumps(dict(lane=i, seq=1, kind='ok' if i==1 else 'fail', message='reply')),flush=True)",
    "for line in sys.stdin: pass",
  ].join("\n"));
  const job = {id:"job_stream", datasetName:"demo", taskType:"sec-control", background:makeBackgroundPlan(3),
    remote:{attempt:1, targetAgentId:"device"},status:"queued"};
  const state = () => streamView(null).state;
  const waitFor = async (n) => {
    for(let i=0;i<100 && state()?.lanes[1].fail !== n;i++) await sleep(30);
    assert.equal(state().lanes[1].fail,n,JSON.stringify(state()));
    assert.equal(state().lanes[0].ok,n);
  };
  syncStreams({...job,taskType:"dialogue-voice"},true);
  syncStreams({...job,demo:true},true);
  assert.equal(state(),undefined);
  syncStreams(job);
  assert.equal(state().phase,"queued");
  job.status = "running";
  Object.assign(job.remote,{agentId:"device",claimId:"claim"});
  syncStreams(job);
  assert.equal(state().phase,"queued");
  syncStreams(job,true);
  syncStreams(job,true);
  await waitFor(1);
  assert.equal(state().entries.filter(e => e.kind==="system").length,2);
  job.remote.command="pause";
  syncStreams(job);
  assert.equal(state().phase,"paused");
  delete job.remote.command;
  syncStreams(job,true);
  await waitFor(2);
  suspendStreams("device");
  assert.equal(state().phase,"offline");
  syncStreams(job,true);
  await waitFor(3);
  job.progress={phase:"judging"};
  syncStreams(job,true);
  assert.equal(state().phase,"ended");
  job.remote.attempt=2;
  job.progress={phase:"device_running"};
  syncStreams(job,true);
  await waitFor(1);
  job.remote.command="stop";
  syncStreams(job);
  assert.equal(state().phase,"ended");
  assert.equal(streamView("job_stream__1").state.lanes[1].fail,3);
  assert.equal(streamView("job_stream__2").state.lanes[0].seq,1);
});
