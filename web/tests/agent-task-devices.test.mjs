import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

test("exploratory tasks reserve, display and stop only the selected device", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "echo-agent-tasks-"));
  const before = { ...process.env };
  const hooks = registerHooks({
    resolve(specifier, context, next) {
      if (specifier === "next/server") return next("next/server.js", context);
      if (specifier.startsWith("@/lib/")) return next(new URL("../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
      return next(context.parentURL?.endsWith(".ts") && /^\.\/[\w-]+$/.test(specifier)
        ? specifier + ".ts" : specifier, context);
    },
  });
  t.after(async () => {
    hooks.deregister();
    process.env = before;
    await rm(root, { recursive: true, force: true, maxRetries: 3 });
  });
  Object.assign(process.env, { ECHO_EVAL_ROOT: root, ECHO_EVAL_MODE: "cloud", ECHO_EVAL_AGENT_SERVER_ID: "test" });
  const { createCloudAgent } = await import("../src/lib/cloud-agent-config.ts");
  const { connectAgentState } = await import("../src/lib/agent-state.ts");
  const { GET, POST, DELETE } = await import("../src/app/api/agent-tasks/route.ts");
  const { startCloudAgentTask } = await import("../src/lib/cloud-agent-task.ts");
  for (const agentId of ["s50-a", "s50-b"]) {
    createCloudAgent(agentId, agentId);
    connectAgentState({
      agentId, onlineAt: new Date().toISOString(), connectionId: "test:" + agentId, deviceOk: true,
      agentTask: true, agentTaskCoverage: true, detail: "",
    });
  }

  const url = "http://localhost/api/agent-tasks";
  const start = async (agentId) => {
    const response = await POST(new Request(url, { method: "POST", body: JSON.stringify({ agentId, scope: "home" }) }));
    assert.equal(response.status, 202);
    return (await response.json()).job;
  };
  const get = async (agentId) => (await GET(new Request(url + "?agentId=" + agentId)).json()).job;
  const a = await start("s50-a");
  assert.equal(await get("s50-b"), null);
  const b = await start("s50-b");
  assert.notEqual(a.id, b.id);
  assert.equal((await get("s50-a")).id, a.id);
  assert.equal((await get("s50-b")).id, b.id);
  assert.throws(() => startCloudAgentTask("重复提交", "s50-a"), /s50-a/);
  const query = url + "?id=" + a.id + "&agentId=";
  assert.equal(GET(new Request(query + "s50-b")).status, 404);
  assert.equal(DELETE(new Request(query + "s50-b", { method: "DELETE" })).status, 404);
  assert.equal((await get("s50-a")).status, "queued");
  assert.equal(DELETE(new Request(query + "s50-a", { method: "DELETE" })).status, 200);
  assert.equal((await get("s50-a")).status, "cancelled");
  assert.equal((await get("s50-b")).status, "queued");
});
