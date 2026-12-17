import assert from "node:assert/strict";
import { test } from "node:test";
import { setImmediate as flush } from "node:timers/promises";
import { LiveView } from "../src/app/live/live-view.ts";

const key = { id: "session", token: "view-token" };

function fixture(t, grant = Promise.resolve(key)) {
  t.after(() => view.stop());
  const requests = [], sent = [], drawn = [], events = [], closed = [], sockets = [];
  let started = 0;

  function replace(name, value) {
    const old = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, value });
    t.after(() => {
      if (old) Object.defineProperty(globalThis, name, old);
      else delete globalThis[name];
    });
  }
  class FakeSocket {
    static OPEN = 1;
    readyState = FakeSocket.OPEN;
    constructor(url) { sockets.push(this); this.url = String(url); }
    send(value) { sent.push(value instanceof ArrayBuffer ? value : JSON.parse(value)); }
    close() { this.readyState = 3; }
  }
  replace("WebSocket", FakeSocket);
  replace("window", {
    location: { href: "http://localhost:8780/live" },
    setTimeout, clearTimeout, setInterval, clearInterval,
  });
  replace("fetch", async (url, { method, body }) => {
    requests.push({ url, method, body: JSON.parse(body) });
    return { ok: true, json: () => grant };
  });
  replace("createImageBitmap", async (blob) => ({
    width: 800, height: 500, blob, close() {},
  }));
  const canvas = { getContext: () => ({ drawImage: (image) => drawn.push(image.blob) }) };
  const view = new LiveView(canvas, {
    started: () => started++, metrics() {},
    status: (event) => events.push(event.phase),
    closed: (reason) => closed.push(reason),
  });
  return {
    view, requests, sent, canvas, drawn, events, closed,
    get socket() { return sockets[0]; },
    get started() { return started; },
    frame(blob = new Blob()) { this.socket.onmessage({ data: blob }); },
    status(phase, utteranceId) {
      this.socket.onmessage({ data: JSON.stringify({ type: "status", phase, utteranceId, message: phase }) });
    },
  };
}

test("only a decoded frame enables speech, and only the matching reply allows the next utterance", async (t) => {
  const f = fixture(t);
  try {
    await f.view.start("s50-1");
    assert.deepEqual(f.requests, [{ method: "POST", url: "/api/live", body: { agentId: "s50-1" } }]);
    assert.equal(f.socket.url, "ws://localhost:8780/ws/live-view");
    f.socket.onopen();
    f.status("ready");
    const speak = () => f.view.speak("  增大音量  ", "zh-CN-XiaoxiaoNeural", true);
    assert.equal(speak(), false);
    f.frame();
    assert.equal(speak(), false);
    await flush();
    assert.deepEqual(f.sent, [{ type: "join", ...key }]);
    assert.equal(f.started, 1);
    assert.equal(f.view.speak("   ", "sapi", false), false);
    assert.equal(f.view.speak("字".repeat(201), "sapi", false), false);
    assert.equal(speak(), true);
    const utteranceId = f.sent[1].utteranceId;
    assert.match(utteranceId, /^[a-z0-9-]{1,80}$/i);
    assert.deepEqual(f.sent[1], { type: "speak", text: "增大音量", voice: "zh-CN-XiaoxiaoNeural", wake: true, utteranceId });
    f.status("synthesizing", utteranceId);
    f.status("done", "other-id");
    assert.equal(speak(), false);
    f.status("done", utteranceId);
    assert.equal(f.view.speak("返回", "sapi", false), true);
    assert.notEqual(f.sent[2].utteranceId, utteranceId);
    f.status("error", f.sent[2].utteranceId);
    assert.deepEqual(f.events, ["synthesizing", "done", "error"]);
    assert.equal(speak(), true);
    f.status("error");
    assert.deepEqual(f.closed, ["error"]);
    assert.equal(speak(), false);
  } finally {
    f.view.stop();
  }
  assert.equal(f.sent.at(-1).type, "stop");
  assert.equal(f.socket.readyState, 3);
  assert.equal(f.requests.length, 2);
  assert.deepEqual(f.requests[1], { method: "DELETE", url: "/api/live", body: key });
});

test("live microphone waits for speaker, excludes TTS, guards backpressure and allows the next turn", async (t) => {
  const f = fixture(t);
  window.location.href = "https://192.0.2.10:8780/live?agent=s50-1";
  await f.view.start("s50-1");
  assert.equal(f.socket.url, "wss://192.0.2.10:8780/ws/live-view");
  assert.equal(f.requests[0].url, "/api/live");
  f.socket.onopen();
  const start = {type:"mic-start", utteranceId:"m1"};
  f.frame();
  await flush();
  assert.equal(f.view.sendMic(start), false); // legacy Agent
  f.socket.onmessage({data:JSON.stringify({
    type:"status", phase:"starting", message:"ok", canMic:true, acknowledgeFrame:true,
  })});
  assert.equal(f.view.sendMic(start), true);
  const pcm = new ArrayBuffer(640);
  assert.equal(f.view.sendMic(pcm), false);
  f.status("mic-ready", "old");
  assert.equal(f.view.sendMic(pcm), false);
  f.status("mic-ready", "m1");
  assert.equal(f.view.speak("返回", "sapi", false), false);
  assert.equal(f.view.sendMic(pcm), true);
  assert.equal(f.sent.at(-1), pcm);
  f.socket.bufferedAmount = 12 * 640;
  assert.equal(f.view.sendMic(pcm), false);
  assert.equal(f.view.sendMic({type:"mic-cancel",utteranceId:"m1"}), true);
  assert.equal(f.view.sendMic(pcm), false);
  f.status("done","m1");
  assert.equal(f.view.pairMic(true), true);
  assert.deepEqual(f.sent.at(-1), {type:"mic-pair"});
  f.socket.onmessage({data:JSON.stringify({type:"mic-pair",paired:true,utteranceId:"paired-id"})});
  f.status("mic-ready","paired-id");
  assert.equal(f.view.speak("返回", "sapi", false), false);
  f.status("done","paired-id");
  assert.equal(f.view.pairMic(false), true);
  assert.equal(f.view.speak("返回", "sapi", false), true);
});

test("slow rendering skips intermediate frames and disconnect discards any unfinished decode", async (t) => {
  const f = fixture(t);
  try {
    await f.view.start("s50-2");
    f.socket.onopen();
    const first = new Blob(["1"]), latest = new Blob(["3"]);
    f.frame(first);
    f.frame(new Blob(["2"]));
    f.frame(latest);
    await flush();
    assert.equal(f.started, 1);
    assert.equal(f.drawn.length, 2);
    assert.equal(f.drawn[0], first);
    assert.equal(f.drawn[1], latest);
    assert.equal(f.canvas.width, 800);
    f.frame(new Blob(["4"]));
    f.socket.onclose();
    await flush();
    assert.equal(f.canvas.width, 1);
    assert.equal(f.drawn.length, 2);
    assert.equal(f.closed.length, 1);
    assert.equal(f.view.speak("返回", "sapi", false), false);
  } finally {
    f.view.stop();
  }
});

test("leaving during the initial POST releases a late session without opening a socket", async (t) => {
  let resolve;
  const f = fixture(t, new Promise((done) => { resolve = done; }));
  const starting = f.view.start("s50-2");
  f.view.stop();
  resolve(key);
  await starting;
  assert.equal(f.socket, undefined);
  assert.deepEqual(f.requests.map((r) => r.method), ["POST", "DELETE"]);
  assert.deepEqual(f.requests[1].body, key);
  assert.deepEqual(f.closed, [undefined]);
});

test("refresh requests are opt-in and never replay speech or enable it before rendering", async (t) => {
  const f = fixture(t);
  await f.view.start("s50-2");
  f.socket.onopen();
  assert.equal(f.view.refresh(), false);
  f.socket.onmessage({data: JSON.stringify({
    type: "status", phase: "starting", message: "连接成功", canRefresh: true, acknowledgeFrame: true,
  })});
  assert.equal(f.view.refresh(), true);
  assert.equal(f.view.refresh(), false);
  assert.equal(f.view.speak("返回", "sapi", false), false);
  f.frame();
  await flush();
  assert.equal(f.started, 1);
  assert.deepEqual(f.sent.slice(1), [{type: "refresh"}, {type: "rendered"}]);
  assert.equal(f.view.speak("返回", "sapi", false), true);
  f.frame();
  await flush();
  assert.equal(f.sent.length, 4);
});

test("the browser image decoder displays JPEG when bitmap decoding is unavailable", async (t) => {
  const f = fixture(t);
  const original = Object.getOwnPropertyDescriptor(globalThis, "Image");
  t.after(() => {
    if (original) Object.defineProperty(globalThis, "Image", original);
    else delete globalThis.Image;
  });
  Object.defineProperty(globalThis, "createImageBitmap", {value: undefined, configurable: true});
  globalThis.Image = class {
    width = 960;
    height = 540;
    set src(url) {
      assert.match(url, /^blob:/);
      this.onload();
    }
  };
  await f.view.start("s50-2");
  f.socket.onopen();
  f.frame();
  await flush();
  assert.equal(f.canvas.width, 960);
  assert.equal(f.started, 1);
});
