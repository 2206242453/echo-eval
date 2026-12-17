import assert from "node:assert/strict";
import { resolveObjectURL } from "node:buffer";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const script = await readFile(new URL("../public/live-microphone.js", import.meta.url), "utf8");

// Exercise both the actual Blob worklet and the compatibility fallback. No
// real audio input, playback device, browser, or network service is needed.
function setup(t, { rate = 48000, blocked = false, file = false, permission } = {}) {
  const packets = [], levels = [], errors = [];
  const track = { stop() { this.stopped = true; } };
  const stream = { getTracks: () => [track], getAudioTracks: () => [track] };
  const node = () => ({
    connect(target) { this.target = target; },
    disconnect() { this.target = null; },
  });
  const source = node();
  const silent = { ...node(), gain: { value: 1 } };
  const main = {
    postMessage(data) { queueMicrotask(() => audio.onmessage({ data })); },
    close() { this.closed = true; },
  };
  const audio = {
    postMessage(data, transfer) {
      const copy = structuredClone(data, { transfer });
      queueMicrotask(() => main.onmessage?.({ data: copy }));
    },
  };
  let Processor, processor, fallback;
  const context = {
    sampleRate: rate,
    state: "running",
    destination: node(),
    async resume() {},
    async close() { this.state = "closed"; },
    createMediaStreamSource: () => source,
    createGain: () => silent,
    createBiquadFilter: () => ({ ...node(), frequency: {} }),
    createScriptProcessor(...args) {
      assert.deepEqual(args, [512, 1, 1]);
      fallback = node();
      return fallback;
    },
    audioWorklet: {
      async addModule(url) {
        if (blocked) throw new Error("Module unavailable");
        if (file) assert.match(url, /^data:text\/javascript/);
        const source = file ? decodeURIComponent(url.slice(url.indexOf(",") + 1)) : await resolveObjectURL(url).text();
        vm.runInNewContext(source, {
          sampleRate: rate,
          AudioWorkletProcessor: class { port = audio; },
          registerProcessor(name, ctor) {
            assert.equal(name, "echo-live-pcm");
            Processor = ctor;
          },
        });
      },
    },
  };
  const window = {
    location: { protocol: file ? "file:" : "https:" },
    AudioContext: class { constructor() { return context; } },
    AudioWorkletNode: class {
      constructor(ctx, name, options) {
        assert.equal(options.channelCount, 1);
        processor = new Processor();
        return { ...node(), port: main };
      }
    },
  };
  const navigator = {
    mediaDevices: { getUserMedia: permission || (async () => stream) },
  };
  vm.runInNewContext(script, { window, navigator, Blob, URL, DOMException, setTimeout, clearTimeout });
  const mic = new window.EchoLiveMicrophone({
    onPacket: (pcm) => packets.push(Buffer.from(pcm)),
    onLevel: (v) => levels.push(v),
    onError: (message) => errors.push(message),
  });
  t.after(() => mic.cancel());
  function feed(samples) {
    if (blocked) fallback.onaudioprocess?.({ inputBuffer: { getChannelData: () => samples } });
    else processor.process([[samples]]);
  }
  return { mic, feed, track, stream, packets, levels, errors, context, source, silent, main, navigator };
}

for (const [rate, blocked, file] of [[44100, false, false], [48000, true, false], [48000, false, true]]) {
  test(`live capture: ${rate} Hz ${blocked ? "fallback" : file ? "file worklet" : "worklet"} streams exact 20 ms frames without local feedback`, async (t) => {
    const { mic, feed, packets, levels, track, context, source, silent } = setup(t, { rate, blocked, file });
    await mic.open();
    assert.equal(source.target, undefined);
    assert.equal(packets.length, 0);
    mic.start();
    assert.equal(silent.gain.value, 0);
    assert.equal(silent.target, context.destination);
    const input = new Float32Array(rate).fill(-0.5);
    for (let i = 0; i < rate; i += 128) feed(input.subarray(i, i + 128));
    await Promise.resolve();
    assert.equal(packets.length, 50);
    assert.ok(packets.every((p) => p.length === 640 && p.readInt16LE(638) === -16384));
    assert.equal(levels.length, 50);
    assert.ok(levels.every((v) => v === 0.5));
    feed(new Float32Array(Math.round(rate / 100)).fill(1));
    const done = mic.stop();
    assert.equal(track.stopped, true);
    await done;
    assert.equal(context.state, "closed");
    assert.equal(silent.target, null);
    assert.equal(packets.length, 51);
    assert.equal(packets.at(-1).length, 320);
    assert.equal(packets.at(-1).readInt16LE(0), 32767);
    await mic.stop();
    assert.equal(packets.length, 51);
  });
}

test("live capture: signed little-endian PCM and clipped level, no padding on stop", async (t) => {
  const { mic, feed, packets, levels } = setup(t, { rate: 16000 });
  await mic.open();
  mic.start();
  feed([-2, -0.5, 0, 0.5, 2]);
  assert.equal(packets.length, 0);
  await mic.stop();
  assert.deepEqual([...packets[0]], [0, 128, 0, 192, 0, 0, 0, 64, 255, 127]);
  assert.deepEqual(levels, [1]);
});

test("live capture: cancel drops buffered audio and in-flight worklet messages", async (t) => {
  const { mic, feed, track, packets, context, main } = setup(t);
  await mic.open();
  mic.start();
  feed(new Float32Array(1200));
  mic.cancel();
  await Promise.resolve();
  assert.equal(packets.length, 0);
  assert.equal(context.state, "closed");
  assert.equal(main.closed, true);
  assert.equal(track.stopped, true);
});

test("live capture: cancelling a pending request stops even a late permission grant", async (t) => {
  let grant;
  const permission = () => new Promise((resolve) => { grant = resolve; });
  const { mic, track, stream, context } = setup(t, { permission });
  const opened = mic.open();
  mic.cancel();
  await assert.rejects(opened, { name: "AbortError" });
  assert.equal(context.state, "closed");
  grant(stream);
  await Promise.resolve();
  assert.equal(track.stopped, true);
  assert.throws(() => mic.start(), /尚未就绪/);
});

test("live capture: disconnected input closes audio and reports failure once", async (t) => {
  const { mic, errors, track, context } = setup(t);
  await mic.open();
  mic.start();
  track.onended();
  assert.equal(track.stopped, true);
  assert.equal(context.state, "closed");
  assert.equal(errors.length, 1);
  assert.match(errors[0], /麦克风已断开/);
});

test("live capture: distinguishes denied permissions and unsupported pages", async (t) => {
  const denied = setup(t, { permission: async () => { throw new DOMException("", "NotAllowedError"); } });
  await assert.rejects(denied.mic.open(), /麦克风权限/);
  assert.equal(denied.context.state, "closed");
  const unsupported = setup(t);
  unsupported.navigator.mediaDevices = undefined;
  await assert.rejects(unsupported.mic.open(), /HTTPS/);
});
