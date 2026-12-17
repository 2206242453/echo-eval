import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { createContext, Script } from "node:vm";
import { microphoneDownload } from "../src/app/api/live/microphone/download.ts";

process.chdir(fileURLToPath(new URL("../", import.meta.url)));

const request = new Request("http://0.0.0.0:8780/api/live/microphone?token=private-token", {
  headers: { host: "cloud.test:8780", authorization: "Basic secret" },
});

test("download embeds local capture and a dedicated WebSocket endpoint, without account or session data", async () => {
  const response = await microphoneDownload(request);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("Content-Disposition"), 'attachment; filename="echo-live-microphone.html"');
  assert.match(response.headers.get("Cache-Control"), /no-store/);
  const html = await response.text();
  assert.match(html, /ws:\/\/cloud\.test:8780\/ws\/live-mic/);
  assert.match(html, /window\.EchoLiveMicrophone/);
  assert.ok(html.indexOf("window.EchoLiveTalk") > html.indexOf("window.EchoLiveMicrophone"));
  assert.doesNotMatch(html, /private-token|Basic secret|\{\{[A-Z]+\}\}|<script\s+src=/);
  for (const [, source] of html.matchAll(/<script>([\s\S]*?)<\/script>/g)) new Script(source);
});

test("public origin takes precedence and contributes only its protocol and host", async () => {
  const response = await microphoneDownload(request, "https://user:secret@eval.test:444/live?ticket=123#token");
  const html = await response.text();
  assert.match(html, /wss:\/\/eval\.test:444\/ws\/live-mic/);
  assert.doesNotMatch(html, /user:secret|cloud\.test|ticket=123|#token/);
});

test("rejects unsafe schemes and malformed authorities before embedding the endpoint", async () => {
  for (const origin of ["bad host", "file:///local", "javascript:alert(1)", "http://bad'host.test"]) {
    assert.equal((await microphoneDownload(request, origin)).status, 400);
  }
  for (const host of ["host.test/other", "host.test:65537", "host.test@other.test", "bad'host.test"]) {
    const forged = new Request(request.url, { headers: { host } });
    assert.equal((await microphoneDownload(forged)).status, 400);
  }
});

test("the local file pairs without capturing, limits queued audio and releases capture when disconnected", async (t) => {
  const controls = {};
  const listeners = {};
  const document = {
    getElementById(id) {
      return controls[id] ??= { classList: { toggle() {}, contains() { return false; } }, focus() {}, style: {} };
    },
  };
  const sent = [];
  let callbacks, starts = 0, disposed = 0;
  class Socket {
    static OPEN = 1;
    readyState = 1;
    constructor(url) { this.url = url; Socket.current = this; }
    send(value) { sent.push(value); }
    close() { this.readyState = 3; }
    receive(value) { this.onmessage({ data: JSON.stringify(value) }); }
  }
  const context = createContext({
    URL, WebSocket: Socket, document, location: { protocol: "file:" }, ArrayBuffer, setTimeout, clearTimeout,
    navigator: { mediaDevices: { getUserMedia() { assert.fail("premature capture"); } } },
    addEventListener: (name, fn) => { listeners[name] = fn; },
  });
  context.top = context.self = context.window = context;
  const html = await (await microphoneDownload(request)).text();
  const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  for (const [, source] of scripts) new Script(source).runInContext(context);
  context.EchoLiveTalk = class {
    constructor(options) { callbacks = options; }
    start() { starts++; }
    dispose() { disposed++; }
  };
  t.after(() => listeners.pagehide());
  controls.code.value = "abcd-1234 a001";
  controls.pairing.onsubmit({ preventDefault() {} });
  const socket = Socket.current;
  assert.equal(socket.url, "ws://cloud.test:8780/ws/live-mic");
  socket.onopen();
  assert.deepEqual(sent.map(v => JSON.parse(v)), [{ type: "pair", code: "ABCD1234A001" }]);
  socket.receive({ type: "paired", agentId: "s50-2" });
  assert.equal(controls.agent.textContent, "s50-2");
  assert.equal(controls.code.value, "");
  assert.equal(starts, 0);
  controls.talk.onclick();
  assert.equal(starts, 1);
  socket.bufferedAmount = 12 * 640;
  assert.equal(callbacks.send(new ArrayBuffer(640)), false);
  assert.equal(callbacks.send({ type: "mic-cancel" }), true);
  socket.onclose();
  assert.equal(disposed, 1);
  assert.equal(controls.controls.hidden, true);
  assert.equal(callbacks.send(new ArrayBuffer(640)), false);
});
