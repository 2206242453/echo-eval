import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const script = await readFile(new URL("../public/live-talk.js", import.meta.url), "utf8");

function setup(t, { permission, send = () => true } = {}) {
  const sent = [], states = [], errors = [], mics = [];
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval", "Date"], now: 1000 });
  class Microphone {
    constructor(callbacks) {
      Object.assign(this, callbacks);
      mics.push(this);
      this.starts = 0;
    }
    open() { return permission; }
    start() { this.starts++; }
    async stop() {
      // The audio thread posts a final, short PCM buffer before acknowledging.
      await Promise.resolve();
      this.onPacket(new ArrayBuffer(120));
    }
    cancel() { this.cancelled = true; }
  }
  const window = { EchoLiveMicrophone: Microphone };
  vm.runInNewContext(script, {
    window, crypto: webcrypto, performance: { now: () => Date.now() },
    setTimeout, clearTimeout, setInterval, clearInterval,
  });
  const talk = new window.EchoLiveTalk({
    send(value) {
      if (!send(value)) return false;
      sent.push(value);
      return true;
    },
    onState: (phase, seconds, level) => states.push({ phase, seconds, level }),
    onError: (message) => errors.push(message),
  });
  t.after(() => talk.dispose());
  function status(phase, utteranceId = sent[0].utteranceId, message) {
    talk.status({ phase, utteranceId, message });
  }
  const sequence = () => sent.map((v) => v instanceof ArrayBuffer ? v.byteLength : v.type);
  return { talk, mics, sent, states, errors, sequence, status };
}

test("live talk: cancelling a pending permission prompt prevents a late start", async (t) => {
  let grant;
  const permission = new Promise((resolve) => { grant = resolve; });
  const { talk, states, mics, sent, errors } = setup(t, { permission });
  const starting = talk.start();
  await talk.start();
  assert.equal(mics.length, 1);
  assert.equal(states.at(-1).phase, "permission");
  talk.cancel();
  grant();
  await starting;
  assert.ok(mics[0].cancelled);
  assert.equal(states.at(-1).phase, "idle");
  assert.deepEqual(sent, []);
  assert.deepEqual(errors, []);
});

test("live talk: only matching mic-ready opens the stream, stop drains the last packet before mic-stop", async (t) => {
  const { talk, mics, sent, sequence, states, status, errors } = setup(t);
  await talk.start();
  const id = sent[0].utteranceId;
  assert.match(id, /^[0-9a-f]{32}$/);
  status("mic-ready", "previous-session");
  status("error", "previous-session", "stale");
  assert.equal(mics[0].starts, 0);
  assert.equal(states.at(-1).phase, "connecting");
  mics[0].onPacket(new ArrayBuffer(640));
  assert.deepEqual(sequence(), ["mic-start"]);
  status("mic-ready");
  status("mic-ready");
  assert.equal(mics[0].starts, 1);
  mics[0].onPacket(new ArrayBuffer(640));
  mics[0].onLevel(0.9);
  mics[0].onLevel(0.3);
  t.mock.timers.tick(100);
  assert.equal(states.at(-1).level, 0.9);
  await Promise.all([talk.stop(), talk.stop()]);
  assert.equal(states.at(-1).phase, "stopping");
  talk.cancel(); // switching tabs after the stop was already sent
  mics[0].onPacket(new ArrayBuffer(640));
  assert.deepEqual(sequence(), ["mic-start", 640, 120, "mic-stop"]);
  assert.equal(sent.at(-1).utteranceId, id);
  status("done", "other");
  assert.equal(states.at(-1).phase, "stopping");
  status("done");
  assert.deepEqual(states.at(-1), { phase: "idle", seconds: 0, level: 0 });
  assert.deepEqual(errors, []);
});

test("live talk: cancelling while draining suppresses the pending tail and stale callbacks on a second turn", async (t) => {
  const { talk, mics, sent, sequence, status, errors } = setup(t);
  await talk.start();
  status("mic-ready");
  const draining = talk.stop();
  talk.cancel();
  await draining;
  assert.deepEqual(sequence(), ["mic-start", "mic-cancel"]);
  status("done");
  await talk.start();
  const id = sent.at(-1).utteranceId;
  assert.notEqual(id, sent[0].utteranceId);
  status("mic-ready"); // stale acknowledgement from the first turn
  assert.equal(mics[1].starts, 0);
  status("mic-ready", id);
  mics[0].onPacket(new ArrayBuffer(640));
  mics[0].onError("stale");
  mics[1].onPacket(new ArrayBuffer(640));
  assert.deepEqual(sequence(), ["mic-start", "mic-cancel", "mic-start", 640]);
  status("error", id, "现场播放失败");
  assert.ok(mics[1].cancelled);
  assert.deepEqual(errors, ["现场播放失败"]);
});

test("live talk: speaker readiness timeout cancels once and missing final acknowledgement releases the UI", async (t) => {
  const { talk, mics, sequence, states, status, errors } = setup(t);
  await talk.start();
  t.mock.timers.tick(12000);
  assert.ok(mics[0].cancelled);
  assert.match(errors[0], /超时/);
  status("mic-ready");
  assert.equal(mics[0].starts, 0);
  t.mock.timers.tick(8000);
  assert.deepEqual(sequence(), ["mic-start", "mic-cancel"]);
  assert.equal(states.at(-1).phase, "idle");
  assert.match(errors.at(-1), /超时/);
});

test("live talk: two-minute limit uses normal stop and preserves the final audio", async (t) => {
  const { talk, sequence, status, errors } = setup(t);
  await talk.start();
  status("mic-ready");
  t.mock.timers.tick(120000);
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(sequence(), ["mic-start", 120, "mic-stop"]);
  status("done");
  t.mock.timers.tick(10000);
  assert.deepEqual(errors, []);
});

test("live talk: congestion aborts streaming and never queues or retries rejected PCM", async (t) => {
  let attempts = 0;
  const { talk, mics, sequence, status, errors } = setup(t, {
    send(value) {
      if (!(value instanceof ArrayBuffer)) return true;
      attempts++;
      return false;
    },
  });
  await talk.start();
  status("mic-ready");
  mics[0].onPacket(new ArrayBuffer(640));
  mics[0].onPacket(new ArrayBuffer(640));
  assert.equal(attempts, 1);
  assert.deepEqual(sequence(), ["mic-start", "mic-cancel"]);
  assert.ok(mics[0].cancelled);
  assert.match(errors[0], /拥塞/);
});

test("live talk: disposal on disconnect removes timers and ignores pending callbacks and restarts", async (t) => {
  const { talk, sequence, states, status, mics, errors } = setup(t);
  await talk.start();
  status("mic-ready");
  const count = states.length;
  talk.dispose();
  assert.ok(mics[0].cancelled);
  mics[0].onPacket(new ArrayBuffer(640));
  mics[0].onError("stale");
  status("done");
  t.mock.timers.tick(150000);
  await talk.start();
  assert.equal(mics.length, 1);
  assert.equal(states.length, count);
  assert.deepEqual(sequence(), ["mic-start"]);
  assert.deepEqual(errors, []);
});
