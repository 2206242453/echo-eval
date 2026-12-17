import { test } from "node:test";
import assert from "node:assert/strict";
import { once, on } from "node:events";
import { randomUUID } from "node:crypto";
import { createServer } from "node:http";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { WebSocket } from "ws";
import { createLiveGateway } from "../server-live-ws.mjs";

function call(op, args = {}) {
  let result;
  process.emit("echo-eval-live-command", { op, agentId: "a", connectionId: "c", ...args }, v => { result = v; });
  return result;
}

test("private live preview gates speech on frames, serializes utterances and releases the device", {timeout: 12000}, async (t) => {
  const wakeDir = await mkdtemp(path.join(tmpdir(), "live-test-"));
  const server = createServer();
  const gateway = createLiveGateway({ connected: (a, c) => a === "a" && c === "c", scheduleState() {} });
  server.on("upgrade", gateway.upgrade);
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(async () => {
    gateway.close();
    server.close();
    await rm(wakeDir, { recursive: true, force: true });
  });
  const origin = "http://127.0.0.1:" + server.address().port;
  const address = origin.replace("http:", "ws:");
  const view = address + "/ws/live-view";
  const site = address + "/ws/live-agent";
  const open = async (url, options) => {
    const ws = new WebSocket(url, options);
    const inbox = on(ws, "message", { signal: AbortSignal.timeout(10000) });
    await once(ws, "open");
    return {
      ws,
      send: data => ws.send(JSON.stringify(data)),
      read: async () => {
        const [frame, binary] = (await inbox.next()).value;
        return binary ? frame : JSON.parse(frame);
      },
    };
  };
  const key = call("reserve", { wakeDir });
  assert.ok(key.id && key.token);
  assert.ok(call("reserve", { wakeDir }).error);
  assert.equal(call("release", { id: key.id, token: "wrong" }), false);
  assert.equal(call("assignment"), undefined);
  await assert.rejects(open(view, {origin: "http://wrong.invalid"}), /403/);
  const browser = await open(view, {origin: process.env.ECHO_EVAL_PUBLIC_ORIGIN || origin});
  browser.send({ type: "join", ...key });
  assert.equal((await browser.read()).phase, "starting");
  assert.equal(call("assignment", {connectionId:"old"}), undefined);
  const live = call("assignment");
  assert.equal(live.id, key.id);
  assert.notEqual(live.token, key.token);
  const agentOptions = (token) => ({ headers: {
    "x-echo-agent": "a", "x-echo-live-id": live.id, "x-echo-live-token": token,
    "x-echo-live-refresh": "1",
  } });
  await assert.rejects(open(site, agentOptions(key.token)), /403/);
  const interrupted = await open(site, agentOptions(live.token));
  assert.equal((await interrupted.read()).type, "ready");
  const interruptedClosed = once(interrupted.ws, "close");
  interrupted.ws.close();
  await interruptedClosed;
  assert.equal(call("busy"), true);
  const agent = await open(site, agentOptions(live.token));
  assert.equal((await agent.read()).type, "ready");
  agent.send({type: "status", phase: "starting", message: "正在取流"});
  const connected = await browser.read();
  assert.equal(connected.canRefresh, true);
  assert.equal(connected.acknowledgeFrame, true);
  assert.equal((await browser.read()).message, "正在取流");
  browser.send({type: "refresh", text: "ignore", wake: true});
  browser.send({type: "refresh"});
  assert.deepEqual(await agent.read(), {type: "refresh"});
  const speak = { type: "speak", text: "增大音量", voice: "zh-CN-XiaoxiaoNeural", wake: false, utteranceId: "first" };
  browser.send(speak);
  assert.equal((await browser.read()).phase, "error");
  const frame = Buffer.from([255,216,3,4,255,217]);
  agent.ws.send(frame);
  assert.deepEqual(await browser.read(), frame);
  browser.send({type: "rendered"});
  browser.send({ ...speak, text: " " });
  assert.equal((await browser.read()).phase, "error");
  browser.send({ ...speak, wakeWav: "not-from-cloud", extra: "discard" });
  assert.deepEqual(await agent.read(), speak);
  browser.send(speak);
  browser.send({ ...speak, utteranceId: "second" });
  assert.equal((await browser.read()).phase, "error");
  agent.ws.send(frame);
  assert.deepEqual(await browser.read(), frame);
  agent.send({type:"status", phase:"done", message:"已播放", utteranceId:"first"});
  assert.equal((await browser.read()).phase, "done");
  const next = { ...speak, wake: true, utteranceId: "second" };
  browser.send(next);
  assert.deepEqual(await agent.read(), next);
  agent.send({type:"status", phase:"error", message:"合成失败", utteranceId:"second"});
  assert.equal((await browser.read()).phase, "error");
  const folder = path.join(wakeDir, randomUUID());
  await mkdir(folder);
  const wav = Buffer.from("RIFF....WAVE" + " ".repeat(64));
  await writeFile(path.join(folder, "recording.wav"), wav);
  browser.send({ ...next, utteranceId: "third" });
  assert.equal((await agent.read()).wakeWav, wav.toString("base64"));
  gateway.offline("a", "stale");
  assert.equal(call("busy"), true);
  browser.ws.close();
  assert.equal((await agent.read()).type, "stop");
  assert.equal(call("busy"), false);
  const reserved = call("reserve", { wakeDir });
  assert.equal(call("release", key), true);
  assert.equal(call("busy"), true);
  assert.equal(call("release", reserved), true);
  assert.equal(call("busy"), false);
});
