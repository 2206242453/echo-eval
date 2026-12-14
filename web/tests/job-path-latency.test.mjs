import assert from "node:assert/strict";
import { mkdtemp, rmdir, unlink, writeFile } from "node:fs/promises";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";

// Resolve the same extensionless relative TypeScript imports as Next.js.
const hook = registerHooks({
  resolve(specifier, context, next) {
    return next(context.parentURL?.endsWith(".ts") && /^\.\/[\w-]+$/.test(specifier)
      ? specifier + ".ts" : specifier, context);
  },
});
const { readJobPathLatency } = await import("../src/lib/job-path-latency.ts");
hook.deregister();

async function capture(t, caseId, files) {
  const dir = await mkdtemp(path.join(tmpdir(), "echo-wss-"));
  const names = Object.keys(files).map((name) => path.join(dir, name + ".json"));
  t.after(async () => {
    await Promise.all(names.map((name) => unlink(name)));
    await rmdir(dir);
  });
  await Promise.all(Object.values(files).map((value, i) => writeFile(names[i], JSON.stringify(value))));
  return { case_id: caseId, run_dir: dir };
}

const measured = (index, ms, actual_path = "slow") => ({
  index, actual_path, status: "no_action",
  cloud: { session_status: "matched", wss_output_status: "measured", wss_first_output_ms: ms },
});

test("WSS mean weights slow utterances equally and counts status-only replies separately", async (t) => {
  const voice = await capture(t, "voice", {
    latency_summary: {
      schema_version: 2, input_mode: "voice", enabled: true, utterances: [
        measured(1, 1068), measured(2, 0), measured(3, 250, "fast"), measured(4, -10),
        { index: 5, actual_path: "slow", cloud: { session_status: "matched", wss_output_status: "status_only" } },
      ],
    },
    timeline: { steps: [{ index: 1, latency: measured(1, 1068) }] },
  });
  const text = await capture(t, "text", { timeline: { steps: [{ index: 1, latency: measured(1, 432) }] } });
  const disabled = await capture(t, "off", { latency_summary: { enabled: false, utterances: [measured(1, 45)] } });
  const result = await readJobPathLatency({ status: "running", results: [voice, text, disabled] });
  assert.deepEqual(result.wssFirstOutput, { count: 3, meanMs: 500, statusOnlyCount: 1 });
});

test("legacy captures require a confirmed first UserOutput and ordered timestamps", async (t) => {
  const cloud = {
    session_status: "matched", reply_message_type: "UserOutput",
    request_at: "2026-12-12T20:05:01.594+08:00", reply_at: "2026-12-12T20:05:03.479+08:00",
  };
  const utterances = [cloud, { ...cloud, reply_message_type: "TaskStatusReport" },
    { ...cloud, session_status: "ambiguous" }, { ...cloud, reply_at: "2026-12-12T20:05:00.000+08:00" },
  ].map((entry) => ({ actual_path: "medium", cloud: entry }));
  const result = await capture(t, "old", { run_meta: { latency: { utterances } } });
  const job = { status: "running", results: [result] };
  assert.deepEqual((await readJobPathLatency(job)).wssFirstOutput, { count: 1, meanMs: 1885, statusOnlyCount: 0 });
  job.progress = { cases: [{ case_id: "old", status: "running" }] };
  assert.deepEqual((await readJobPathLatency(job)).wssFirstOutput, { count: 0, meanMs: null, statusOnlyCount: 0 });
});
