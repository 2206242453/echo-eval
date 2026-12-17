// Plain script shared by the live page and the standalone microphone page.
(() => {
  "use strict";

  // One input sample spans 16000 ticks and one output sample spans inputRate
  // ticks. Carry partial areas across callbacks, even at 44100 Hz.
  class PcmEncoder {
    constructor(inputRate, send) {
      this.rate = inputRate;
      this.send = send;
      this.area = this.ticks = 0;
      this.reset();
    }

    reset() {
      this.view = new DataView(new ArrayBuffer(640));
      this.count = this.peak = 0;
    }

    push(input) {
      for (const sample of input) {
        let left = 16000;
        while (left > 0) {
          const n = Math.min(left, this.rate - this.ticks);
          this.area += sample * n;
          this.ticks += n;
          left -= n;
          if (this.ticks === this.rate) this.sample();
        }
      }
    }

    sample() {
      const value = Math.max(-1, Math.min(1, this.area / this.ticks));
      this.ticks = this.area = 0;
      this.peak = Math.max(this.peak, Math.abs(value));
      this.view.setInt16(this.count * 2, Math.round(value * (value < 0 ? 32768 : 32767)), true);
      if (++this.count === 320) this.flush();
    }

    flush() {
      if (!this.count) return;
      const pcm = this.count === 320 ? this.view.buffer : this.view.buffer.slice(0, this.count * 2);
      this.send({ pcm, level: this.peak });
      this.reset();
    }

    finish() {
      if (this.ticks * 2 >= this.rate) this.sample();
      this.flush();
    }
  }

  // Serialize both declarations together for the audio thread.
  // Downmix occurs in the audio graph. The processor's outputs remain silent.
  function installProcessor() {
    registerProcessor("echo-live-pcm", class extends AudioWorkletProcessor {
      constructor() {
        super();
        this.encoder = new PcmEncoder(sampleRate, (packet) => this.port.postMessage(packet, [packet.pcm]));
        this.port.onmessage = ({ data }) => {
          if (data !== "finish" || !this.encoder) return;
          this.encoder.finish();
          this.encoder = null;
          this.port.postMessage("finished");
        };
      }

      process(inputs) {
        if (!this.encoder) return false;
        if (inputs[0]?.[0]) this.encoder.push(inputs[0][0]);
        return true;
      }
    });
  }

  function explain(error) {
    switch (error?.name) {
      case "NotAllowedError":
      case "SecurityError": return "麦克风权限未开启，请在浏览器和系统设置中允许访问麦克风。";
      case "NotFoundError": return "未检测到麦克风，请连接输入设备后重试。";
      case "NotReadableError":
      case "AbortError": return "无法读取麦克风，请检查是否被其他应用占用。";
      default: return "麦克风初始化失败，请检查默认输入设备和浏览器的音频支持。";
    }
  }

  class EchoLiveMicrophone {
    constructor({ onPacket, onLevel = () => {}, onError = () => {} }) {
      this.onPacket = onPacket;
      this.onLevel = onLevel;
      this.onError = onError;
      this.state = "new";
    }

    async open() {
      if (this.state !== "new") throw new Error("请为新一轮通话重新开启麦克风。");
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error("当前页面无法使用麦克风，请使用 HTTPS 或在本机浏览器打开麦克风页面。");
      }
      this.state = "opening";
      const cancelled = new Promise((_, reject) => { this.rejectOpen = reject; });
      const timeout = setTimeout(() => this.fail("等待麦克风超时，请允许浏览器使用麦克风后重试。"), 45000);
      try {
        await Promise.race([this.prepare(), cancelled]);
        if (this.state === "closed") throw this.reason;
        this.state = "ready";
      } catch (error) {
        if (this.state === "closed") throw this.reason;
        this.cancel();
        throw new Error(explain(error));
      } finally {
        this.rejectOpen = undefined;
        clearTimeout(timeout);
      }
    }

    async prepare() {
      const Context = window.AudioContext || window.webkitAudioContext;
      const context = this.context = new Context({ latencyHint: "interactive" });
      // Both calls start during the user's click. A pending permission prompt
      // cannot be aborted, so stop any tracks arriving after cancellation.
      const resumed = context.resume();
      const opened = navigator.mediaDevices.getUserMedia({
        video: false,
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      }).then((stream) => {
        if (this.state === "closed") {
          for (const track of stream.getTracks()) track.stop();
          return;
        }
        this.stream = stream;
        const track = stream.getAudioTracks()[0];
        if (!track || track.readyState === "ended") throw new DOMException("", "NotFoundError");
        track.onended = () => this.fail("麦克风已断开，请检查输入设备后重新连接。");
        track.onmute = () => {
          clearTimeout(this.mutedTimer);
          this.mutedTimer = setTimeout(() => this.fail("麦克风输入已中断，请检查系统权限及输入设备。"), 2000);
        };
        track.onunmute = () => clearTimeout(this.mutedTimer);
        if (track.muted) track.onmute();
      });
      await Promise.all([resumed, opened]);
      if (this.state === "closed") return;
      this.source = context.createMediaStreamSource(this.stream);
      context.onstatechange = () => {
        if (context.state !== "running" && this.state !== "stopping") {
          this.fail("浏览器已中断语音采集，请重新开启麦克风。");
        }
      };
      if (context.audioWorklet && window.AudioWorkletNode) {
        const source = PcmEncoder.toString() + "\n(" + installProcessor.toString() + ")();";
        // Chromium may reject blob:null as cross-origin in a local file.
        this.moduleUrl = window.location?.protocol === "file:"
          ? "data:text/javascript;charset=utf-8," + encodeURIComponent(source)
          : URL.createObjectURL(new Blob([source], { type: "text/javascript" }));
        try {
          await context.audioWorklet.addModule(this.moduleUrl);
          if (this.state === "closed") return;
          const node = new window.AudioWorkletNode(context, "echo-live-pcm", {
            channelCount: 1, channelCountMode: "explicit", outputChannelCount: [1],
          });
          node.port.onmessage = ({ data }) => {
            if (data === "finished") this.release();
            else this.packet(data);
          };
          node.onprocessorerror = () => this.fail("麦克风音频处理失败，请重新开始。");
          this.processor = node;
        } catch {
          // Restricted browsers can fall back to the main audio callback.
        } finally {
          this.revokeModule();
        }
      }
      if (this.state === "closed") return;
      if (!this.processor) {
        this.encoder = new PcmEncoder(context.sampleRate, (packet) => this.packet(packet));
        this.processor = context.createScriptProcessor(512, 1, 1);
        this.processor.onaudioprocess = ({ inputBuffer }) => {
          if (this.state === "streaming") this.encoder.push(inputBuffer.getChannelData(0));
        };
      }
      if (context.state !== "running") throw new Error("AudioContext suspended");
    }

    start() {
      if (this.state !== "ready") throw new Error("麦克风尚未就绪。");
      this.state = "streaming";
      try {
        // Connect only after the remote player is ready. Never monitor the
        // operator's microphone on the operator's own speakers.
        const context = this.context;
        this.silence = context.createGain();
        this.silence.gain.value = 0;
        this.processor.connect(this.silence);
        this.silence.connect(context.destination);
        if (context.sampleRate > 16000) {
          this.lowpass = context.createBiquadFilter();
          this.lowpass.type = "lowpass";
          this.lowpass.frequency.value = 7000;
          this.source.connect(this.lowpass);
          this.lowpass.connect(this.processor);
        } else {
          this.source.connect(this.processor);
        }
      } catch {
        this.cancel();
        throw new Error("无法开始语音采集，请检查麦克风后重试。");
      }
    }

    packet({ pcm, level }) {
      if (this.state !== "streaming" && this.state !== "stopping") return;
      try {
        this.onPacket(pcm);
        if (this.state !== "closed") this.onLevel(level);
      } catch {
        this.fail("实时语音发送失败，请检查连接后重试。");
      }
    }

    fail(message) {
      if (this.state === "closed") return;
      const opening = this.state === "opening";
      this.release(new Error(message));
      if (!opening) this.onError(message);
    }

    stopInput() {
      clearTimeout(this.mutedTimer);
      if (this.source) this.source.disconnect();
      this.source = null;
      if (this.stream) {
        for (const track of this.stream.getTracks()) {
          track.onended = track.onmute = track.onunmute = null;
          track.stop();
        }
        this.stream = null;
      }
    }

    revokeModule() {
      if (this.moduleUrl?.startsWith("blob:")) URL.revokeObjectURL(this.moduleUrl);
      this.moduleUrl = null;
    }

    async stop() {
      if (this.state === "stopping") return this.drained;
      if (this.state !== "streaming") {
        this.cancel();
        return;
      }
      this.state = "stopping";
      this.stopInput();
      if (this.encoder) {
        this.encoder.finish();
        this.release();
        return;
      }
      // Drain the final incomplete packet before the caller sends mic-stop.
      this.drained = new Promise((resolve) => { this.finish = resolve; });
      this.drainTimer = setTimeout(() => this.release(), 300);
      try { this.processor.port.postMessage("finish"); }
      catch { this.release(); }
      return this.drained;
    }

    cancel() {
      this.release(new DOMException("已取消麦克风采集。", "AbortError"));
    }

    release(reason) {
      if (this.state === "closed") return;
      this.state = "closed";
      this.reason = reason;
      this.rejectOpen?.(reason);
      clearTimeout(this.drainTimer);
      this.stopInput();
      this.revokeModule();
      if (this.processor?.port) {
        this.processor.port.onmessage = null;
        this.processor.port.close();
        this.processor.onprocessorerror = null;
      } else if (this.processor) {
        this.processor.onaudioprocess = null;
      }
      for (const node of [this.lowpass, this.processor, this.silence]) node?.disconnect();
      if (this.context) {
        this.context.onstatechange = null;
        this.context.close().catch(() => {});
      }
      this.finish?.();
    }
  }

  window.EchoLiveMicrophone = EchoLiveMicrophone;
})();
