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

test("live viewer behind a TLS proxy requires the exact public HTTPS origin and port", async (t) => {
  const before = process.env.ECHO_EVAL_PUBLIC_ORIGIN;
  const origin = "https://192.0.2.10:8780";
  process.env.ECHO_EVAL_PUBLIC_ORIGIN = origin;
  const server = createServer();
  const gateway = createLiveGateway({ connected: () => false, scheduleState() {} });
  t.after(() => {
    gateway.close();
    server.close();
    if (before === undefined) delete process.env.ECHO_EVAL_PUBLIC_ORIGIN;
    else process.env.ECHO_EVAL_PUBLIC_ORIGIN = before;
  });
  server.on("upgrade", gateway.upgrade);
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const url = "ws://127.0.0.1:" + server.address().port + "/ws/live-view";
  const connect = (origin) => once(new WebSocket(url, { origin }), "open");
  await assert.rejects(connect("http://192.0.2.10:8780"), /403/);
  await assert.rejects(connect("https://192.0.2.10"), /403/);
  await connect(origin);
});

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
    "x-echo-live-refresh": "1", "x-echo-live-pcm": "1",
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
  assert.equal(connected.canMic, true);
  assert.equal(connected.acknowledgeFrame, true);
  assert.equal((await browser.read()).message, "正在取流");
  const mic = { type: "mic-start", utteranceId: "pcm" };
  browser.send(mic);
  assert.equal((await browser.read()).phase, "error"); // before video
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
  browser.send(mic);
  assert.equal((await browser.read()).phase, "error"); // TTS still owns speaker
  agent.send({type:"status", phase:"done", message:"", utteranceId:"third"});
  assert.equal((await browser.read()).phase, "done");
  browser.send(mic);
  assert.deepEqual(await agent.read(), mic);
  browser.ws.send(Buffer.alloc(640, 2)); // too early, not forwarded
  browser.send({...speak, utteranceId:"busy"});
  assert.equal((await browser.read()).phase, "error");
  const status = {type:"status", phase:"mic-ready", message:"", utteranceId:mic.utteranceId};
  agent.send(status);
  assert.deepEqual(await browser.read(), status);
  const sample = Buffer.alloc(640, 5);
  browser.ws.send(sample);
  agent.ws.send(frame);
  assert.deepEqual(await agent.read(), sample);
  assert.deepEqual(await browser.read(), frame);
  browser.ws.send(sample.subarray(0, 48));
  browser.send({...mic, type:"mic-stop"});
  assert.deepEqual(await agent.read(), sample.subarray(0, 48));
  assert.deepEqual(await agent.read(), {...mic, type:"mic-stop"});
  browser.ws.send(sample); // after stop, not forwarded
  agent.send({...status, phase:"done"});
  assert.equal((await browser.read()).phase, "done");

  const helperUrl = address + "/ws/live-mic";
  browser.send({type:"mic-pair"});
  const {code} = await browser.read();
  assert.match(code, /^[A-F0-9]{12}$/);
  await assert.rejects(open(helperUrl, {origin:"http://wrong.invalid"}), /403/);
  const invalid = await open(helperUrl, {origin:"null"});
  invalid.send({type:"pair", code:"invalid"});
  assert.equal((await invalid.read()).phase,"error");
  const helper = await open(helperUrl, {origin:"null"});
  helper.send({type:"pair", code});
  assert.deepEqual(await helper.read(), {type:"paired", agentId:"a"});
  assert.equal((await browser.read()).paired, true);
  await assert.rejects(open(helperUrl, {origin:"null"}), /403/); // consumed
  const remote = {...mic, utteranceId:"remote"};
  helper.send(remote);
  assert.deepEqual(await agent.read(), remote);
  assert.equal((await browser.read()).utteranceId,remote.utteranceId);
  agent.send({...status, utteranceId:remote.utteranceId});
  assert.equal((await browser.read()).phase, "mic-ready");
  assert.equal((await helper.read()).phase, "mic-ready");
  browser.ws.send(Buffer.alloc(640, 9)); // wrong source
  agent.ws.send(frame);
  assert.deepEqual(await browser.read(), frame);
  helper.ws.send(sample);
  assert.deepEqual(await agent.read(), sample);
  helper.ws.send(Buffer.alloc(7)); // malformed data cancels only this utterance
  assert.deepEqual(await agent.read(), {...remote, type:"mic-cancel"});
  agent.send({...status, phase:"done", utteranceId:remote.utteranceId});
  assert.equal((await helper.read()).phase, "error");
  assert.equal((await browser.read()).phase, "error");
  helper.send({...remote, utteranceId:"aborted"});
  assert.equal((await agent.read()).utteranceId, "aborted");
  assert.equal((await browser.read()).utteranceId, "aborted");
  helper.ws.close();
  assert.deepEqual(await agent.read(), {type:"mic-cancel", utteranceId:"aborted"});
  assert.equal((await browser.read()).paired, false);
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
