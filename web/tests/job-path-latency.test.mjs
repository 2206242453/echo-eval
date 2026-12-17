import assert from "node:assert/strict";
import { mkdtemp, rmdir, unlink, writeFile } from "node:fs/promises";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

process.env.ECHO_EVAL_ROOT = fileURLToPath(new URL("../../", import.meta.url));

// Resolve the same extensionless relative TypeScript imports as Next.js.
const hook = registerHooks({
  resolve(specifier, context, next) {
    return next(context.parentURL?.endsWith(".ts") && /^\.\/[\w-]+$/.test(specifier)
      ? specifier + ".ts" : specifier, context);
  },
});
const { readJobPathLatency } = await import("../src/lib/job-path-latency.ts");
const { controlWssLatency } = await import("../src/lib/secperf-cloud-types.ts");
const { aggregateJobMetrics } = await import("../src/lib/metrics-aggregate.ts");
const { latencyStatistics } = await import("../src/lib/latency-statistics.ts");
const { completedMetricKey } = await import("../src/lib/job-metric-snapshots.ts");
hook.deregister();

async function capture(t, caseId, files) {
  const dir = await mkdtemp(path.join(tmpdir(), "echo-wss-"));
  const names = Object.keys(files).map((name) => path.join(dir, name + ".json"));
  t.after(async () => {
    await Promise.all(names.map((name) => unlink(name)));
    await rmdir(dir);
  });
  await Promise.all(Object.values(files).map((value, i) => writeFile(names[i], JSON.stringify(value))));
  return { case_id: caseId, run_dir: dir, passed: true };
}

const measured = (index, ms, actual_path = "slow") => ({
  index, actual_path, status: "measured", device_control_ms: 1200, device_control_status: "measured",
  cloud: { session_status: "matched", wss_output_status: "measured", wss_first_output_ms: ms },
});

test("WSS mean weights slow utterances equally and counts status-only replies separately", async (t) => {
  const voice = await capture(t, "voice", {
    latency_summary: {
      schema_version: 2, input_mode: "voice", device_control_start_event: "asr_final", enabled: true, utterances: [
        measured(1, 1068), { ...measured(2, 0), device_control_ms: 0 }, measured(3, 250, "fast"), measured(4, -10),
        { index: 5, actual_path: "slow", cloud: { session_status: "matched", wss_output_status: "status_only" } },
        { ...measured(6, 3977), device_control_ms: null, device_control_status: "no_action" },
      ],
    },
    timeline: { steps: [{ index: 1, latency: measured(1, 1068) }] },
  });
  const text = await capture(t, "text", { timeline: { steps: [{ index: 1, latency: measured(1, 432) }] } });
  const disabled = await capture(t, "off", { latency_summary: { enabled: false, utterances: [measured(1, 45)] } });
  const result = await readJobPathLatency({ status: "running", results: [voice, text, disabled] });
  assert.deepEqual(result.wssFirstOutput, { count: 3, meanMs: 500, p50Ms: 432, p90Ms: 940.8, statusOnlyCount: 1 });
});

test("MGTV-SCR-019: a WSS reply without control timing is excluded even if another step has timing", async t => {
  const missing = { ...measured(2, 3977), status: "no_action", device_control_status: "no_action",
    device_control_ms: null, end_to_end_control_ms: null };
  const voice = await capture(t, "MGTV-SCR-019", {
    latency_summary: {schema_version: 2, input_mode: "voice", device_control_start_event: "asr_final",
      end_event: "action_start", utterances: [measured(1, 200, "fast"), missing],
      asr_tail: {utterances:[{index:2, status:"measured", latency_ms:1138.377}]}},
    timeline: {steps: [{ index: 2, latency: measured(2, 3977) }]},
  });
  const text = await capture(t, "text", { latency_summary: {
    schema_version: 2, input_mode: "text", start_event: "text_intent_start", end_event: "action_start",
    utterances: [{ ...measured(1, 310), device_control_ms: null }, { ...measured(2, 990), device_control_status: "invalid_clock" }],
  }});
  const result = await readJobPathLatency({status:"running", results:[voice, text]});
  assert.deepEqual(result.wssFirstOutput, {count:0, meanMs:null, p50Ms:null, p90Ms:null, statusOnlyCount:0});
  assert.equal(result.asrTailByPath.slow.meanMs, 1138.377);
  assert.equal(result.control.deviceVoice.fast.count, 1);
  assert.deepEqual(controlWssLatency(missing), {ms:undefined, missingDevice:true});
  assert.equal(missing.cloud.wss_first_output_ms, 3977);
  for (const invalid of [undefined, NaN, Infinity, -1, "0", false]) {
    assert.equal(controlWssLatency({...measured(1, 23), device_control_ms:invalid}).ms, undefined);
  }
});

test("legacy captures require a confirmed first UserOutput and ordered timestamps", async (t) => {
  const cloud = {
    session_status: "matched", reply_message_type: "UserOutput",
    request_at: "2026-12-12T20:05:01.594+08:00", reply_at: "2026-12-12T20:05:03.479+08:00",
  };
  const utterances = [cloud, { ...cloud, reply_message_type: "TaskStatusReport" },
    { ...cloud, session_status: "ambiguous" }, { ...cloud, reply_at: "2026-12-12T20:05:00.000+08:00" },
  ].map((entry) => ({ actual_path: "medium", device_control_ms: 2000, cloud: entry }));
  utterances.push({ actual_path: "medium", cloud });
  const result = await capture(t, "old", { run_meta: { latency: { utterances } } });
  const job = { status: "running", results: [result] };
  assert.deepEqual((await readJobPathLatency(job)).wssFirstOutput, { count: 1, meanMs: 1885, p50Ms: 1885, p90Ms: 1885, statusOnlyCount: 0 });
  job.progress = { cases: [{ case_id: "old", status: "running" }] };
  assert.deepEqual((await readJobPathLatency(job)).wssFirstOutput, { count: 0, meanMs: null, p50Ms: null, p90Ms: null, statusOnlyCount: 0 });
});

test("interpolation uses unrounded finite samples and leaves input order intact", () => {
  const values = [110, 10, 100, 0, null, NaN, Infinity];
  assert.deepEqual(latencyStatistics(values), { count: 4, mean: 55, p50: 55, p90: 107 });
  assert.equal(values[0], 110);
  assert.deepEqual(latencyStatistics([]), {count:0, mean:null, p50:null, p90:null});
  const metrics = aggregateJobMetrics([0, 2, 4, NaN].map(latency_mean_sec => ({
    metrics: {latency_mean_sec, latency_measured: 1},
  })).concat([{metrics:{latency_mean_sec:100, latency_measured:0}}]));
  assert.deepEqual([metrics.latency_n, metrics.latency_mean_sec, metrics.latency_p50_sec, metrics.latency_p90_sec],
    [3, 2, 2, 3.6]);
  assert.ok(JSON.parse(completedMetricKey({status:"passed"}, "path-latency"))[0] > 10);
});

test("percentiles are per utterance, preserving path, input, timing end event and rerun boundaries", async t => {
  const voice = (id, rows, end_event = "action_start") => capture(t, id, {latency_summary: {
    schema_version:2, input_mode:"voice", device_control_start_event:"asr_final", end_event,
    asr_tail: {utterances: rows.map(([,ms]) => ({status:ms < 0 ? "final_before_start" : "measured", latency_ms:ms}))},
    utterances: rows.map(([actual_path, , device, total]) => ({
      actual_path, device_control_status:"measured", device_control_ms:device,
      end_to_end_control_status:"measured", end_to_end_control_ms:total,
    })),
  }});
  const a = await voice("a", [["fast", 100, 200, 300], ["fast", 200, 200, 400], ["slow", -10, 30, 20]]);
  const b = await voice("b", [["fast", 1000, 2000, 3000], ["medium", 30, null, null]]);
  const old = await voice("old", [["fast", null, 99, 9999]], "action_end");
  const text = await capture(t, "text", {latency_summary: {
    schema_version:2, input_mode:"text", start_event:"text_intent_start", end_event:"action_start",
    utterances: [10, 20, 90, -7].map(device_control_ms => ({actual_path:"fast", device_control_ms, device_control_status:"measured"})),
  }});
  const job = { status:"running", results:[a,b,old,text] };
  const latency = await readJobPathLatency(job);
  assert.deepEqual(latency.control.deviceVoice.fast, {count:3,meanMs:800,p50Ms:200,p90Ms:1640});
  assert.deepEqual(latency.control.deviceText.fast, {count:3,meanMs:40,p50Ms:20,p90Ms:76});
  assert.deepEqual(latency.control.endToEnd.fast, {count:3,meanMs:3700/3,p50Ms:400,p90Ms:2480});
  assert.deepEqual(latency.asrTailByPath.slow, {count:2,meanMs:10,p50Ms:10,p90Ms:26});
  assert.deepEqual(latency.asrTailByPath.fast, {count:3,meanMs:1300/3,p50Ms:200,p90Ms:840});
  assert.equal(latency.asrTail.p50Ms, 100);
  assert.equal(latency.legacyPaths.fast.p90Ms,9999);
  job.progress = {cases:[{case_id:"b",status:"pending"}]};
  assert.deepEqual((await readJobPathLatency(job)).control.endToEnd.fast,{count:2,meanMs:350,p50Ms:350,p90Ms:390});
});
