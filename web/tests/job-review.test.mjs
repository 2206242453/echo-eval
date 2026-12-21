import assert from "node:assert/strict";
import { cp, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

test("whole-case review updates individual utterances and cached success and latency, then restores the original", async t => {
  const hook = registerHooks({
    resolve(specifier, context, next) {
      return next(context.parentURL?.endsWith(".ts") && /^\.\/[\w-]+$/.test(specifier)
        ? specifier + ".ts" : specifier, context);
    },
  });
  const root = await mkdtemp(path.join(tmpdir(), "echo-review-"));
  const src = path.join(root, "src");
  const before = {...process.env};
  t.after(async () => {
    hook.deregister();
    process.env = before;
    await rm(root, {recursive:true, force:true, maxRetries:3});
  });
  await cp(fileURLToPath(new URL("../../src",import.meta.url)), src, {
    recursive:true, filter:entry => path.basename(entry) !== "__pycache__",
  });
  Object.assign(process.env, {ECHO_EVAL_ROOT:root, ECHO_EVAL_MODE:"local"});
  const {readJob, listJobSummaries, setJobCaseVerdict} = await import("../src/lib/jobs.ts");
  const {readReviewedCaseDetail} = await import("../src/lib/job-case-review.ts");
  const {readJobsPathSuccess} = await import("../src/lib/job-path-success.ts");
  const {readJobPathLatency} = await import("../src/lib/job-path-latency.ts");
  const {completedMetricKey, saveJobMetric, readJobMetric} = await import("../src/lib/job-metric-snapshots.ts");
  const id = "job_review";
  const folder = path.join(root, "artifacts", "web", "jobs", id);
  const dir = path.join(folder, "evidence");
  await mkdir(dir, {recursive:true});
  const caseId = "MIX";
  const put = (file, data) => writeFile(file, JSON.stringify(data));
  const result = {case_id:caseId, passed:false, run_dir:dir};
  await put(path.join(folder,"job.json"), {
    id, status:"failed", taskType:"sec-control", evaluationLabel:"sec-control", remote:{attempt:1},
    createdAt:"2026-12-16T00:00:00Z", results:[result], progress:{cases:[{...result,status:"failed"}]},
  });
  const rounds = ["快路径", "慢路径", "快路径", "慢路径"].map((category,i) => ({
    round_index:i+1, source_row:i+2, category, utterances:["say"+i], expected:"effect"+i,
  }));
  await put(path.join(dir, "case.json"), {
    case_id:caseId, rounds, steps:rounds.map(r => ({text:r.utterances[0]})),
  });
  const evaluation = {passed:false, result_parsed:rounds.map((r,i) => ({
    round:i+1, expectation:r.expected, result:i === 0 || i === 2 ? "success" : "failed", reason:"original",
  }))};
  const evaluationFile = path.join(dir, "evaluation.json");
  await put(evaluationFile, evaluation);
  const latency = {
    schema_version:2, mode:"secperf", input_mode:"voice", device_control_start_event:"asr_final", end_event:"action_start",
    asr_tail:{utterances:rounds.map((r,i) => ({index:i+1, status:"measured", text_differs:i === 1, latency_ms:50}))},
    utterances:[100,300,600,null].map((ms,i) => ({
      index:i+1, actual_path:i===2 ? "fast" : "slow", device_control_ms:ms, device_control_status:ms ? "measured" : "no_action",
      end_to_end_control_status:ms ? "measured" : "no_action", end_to_end_control_ms:ms ? ms+50 : null,
      cloud:{session_status:"matched",wss_output_status:"measured",wss_first_output_ms:ms ? ms/2 : 9000},
    })),
  };
  await put(path.join(dir, "latency_summary.json"), latency);
  const snapshot = async () => {
    const job = readJob(id);
    const [success, metrics, detail] = await Promise.all([
      readJobsPathSuccess([job]), readJobPathLatency(job), readReviewedCaseDetail(id,caseId,job),
    ]);
    assert.equal(success.status,200);
    assert.equal(metrics.verdictsUnavailable,undefined);
    assert.equal(metrics.asrTail.count,4);
    assert.equal(metrics.asrTailByPath.slow.count,3);
    assert.deepEqual(readJobMetric(job,"path-latency"),metrics);
    assert.equal(success.data.items[id].verdicts,undefined);
    return {job, metrics, detail, counts:success.data.items[id]};
  };
  // A completed job may have a snapshot from before wake / failed-launch filtering.
  const oldKey = JSON.parse(completedMetricKey(readJob(id), "path-success"));
  oldKey[0] = 3;
  await put(path.join(folder,"metrics-path-success.json"), {
    key: JSON.stringify(oldKey), value: { overall: { passed: 99, count: 99 }, verdicts: {} },
  });
  const auto = await snapshot();
  assert.deepEqual(readJobMetric(auto.job, "path-success").overall, {passed:1, count:2});
  assert.deepEqual(auto.detail.utteranceVerdicts,["passed","failed","passed","failed"]);
  assert.deepEqual(auto.counts.fast,{passed:1,count:1});
  assert.deepEqual(auto.counts.asr_accuracy,{passed:3,count:4});
  assert.equal(auto.metrics.control.endToEnd.fast.count,0);
  assert.equal(auto.metrics.control.endToEnd.slow.count,1);
  assert.equal(auto.metrics.control.endToEnd.slow.meanMs,150);
  assert.equal(auto.metrics.wssFirstOutput.count,1);
  assert.ok(setJobCaseVerdict(id,caseId,"passed"));
  const pass = await snapshot();
  assert.deepEqual(pass.detail.utteranceVerdicts,Array(4).fill("passed"));
  assert.ok(pass.detail.evaluation.result_parsed.every(row => row.result==="success"));
  assert.deepEqual(pass.detail.originalEvaluation,evaluation);
  assert.equal(listJobSummaries()[0].passed,1);
  assert.deepEqual(pass.counts.overall,{passed:4,count:4});
  assert.deepEqual(pass.counts.asr_match.overall,{passed:3,count:3});
  assert.deepEqual(pass.metrics.control.deviceVoice.slow,{count:2,meanMs:200,p50Ms:200,p90Ms:280});
  assert.deepEqual(pass.metrics.control.endToEnd.slow,{count:2,meanMs:250,p50Ms:250,p90Ms:330});
  assert.equal(pass.metrics.fast.count,1);
  assert.equal(pass.metrics.wssFirstOutput.count,2);
  assert.equal(pass.metrics.wssFirstOutput.meanMs,100);
  assert.ok(setJobCaseVerdict(id,caseId,"failed"));
  const fail = await snapshot();
  assert.deepEqual(fail.detail.utteranceVerdicts,Array(4).fill("failed"));
  assert.ok(fail.detail.evaluation.result_parsed.every(row => row.result==="failed"));
  assert.equal(listJobSummaries()[0].failed,1);
  assert.deepEqual(fail.counts.overall,{passed:0,count:4});
  assert.equal(fail.metrics.slow.count + fail.metrics.fast.count + fail.metrics.wssFirstOutput.count,0);
  assert.equal(fail.metrics.control.deviceVoice.slow.p90Ms,null);
  saveJobMetric(pass.job,"path-latency",pass.metrics);
  assert.deepEqual(readJobMetric(fail.job,"path-latency"),fail.metrics);
  assert.ok(setJobCaseVerdict(id,caseId,null));
  const restored = await snapshot();
  assert.deepEqual(restored.detail.utteranceVerdicts,auto.detail.utteranceVerdicts);
  assert.deepEqual(restored.metrics,auto.metrics);
  assert.deepEqual(restored.counts,auto.counts);
  assert.deepEqual(JSON.parse(await readFile(evaluationFile,"utf8")),evaluation);
  assert.deepEqual(restored.detail.evaluation,evaluation);

  // Older interrupted runs can have a dataset copy but no judge output or latency.
  await put(path.join(dir,"case.json"),{case_id:caseId,rounds});
  await rm(evaluationFile);
  await rm(path.join(dir,"latency_summary.json"));
  assert.ok(setJobCaseVerdict(id,caseId,"passed"));
  const reviewed = readJob(id);
  const [detail, success, metrics] = await Promise.all([
    readReviewedCaseDetail(id,caseId,reviewed), readJobsPathSuccess([reviewed]), readJobPathLatency(reviewed),
  ]);
  assert.deepEqual(detail.caseJson.steps.map(step => step.text), rounds.flatMap(row => row.utterances));
  assert.deepEqual(detail.utteranceVerdicts,Array(4).fill("passed"));
  assert.deepEqual(success.data.items[id].overall,{passed:4,count:4});
  assert.equal(metrics.fast.count + metrics.slow.count + metrics.wssFirstOutput.count + metrics.asrTail.count,0);
});
