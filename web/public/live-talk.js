// Shared by the HTTPS/localhost viewer and the self-contained file:// helper.
// A click creates exactly one capture, never resumed on reconnection.
(() => {
  "use strict";
  window.EchoLiveTalk = class {
    constructor({ send, onState, onError }) {
      this.send = send;
      this.onState = onState;
      this.onError = onError;
      this.phase = "idle";
    }

    update(phase) {
      this.phase = phase;
      this.onState(phase, this.started ? Math.floor((performance.now() - this.started) / 1000) : 0, this.level || 0);
    }

    transmit(value) {
      try { return this.send(value); }
      catch { return false; }
    }

    async start() {
      if (this.disposed || this.mic) return;
      const mic = this.mic = new window.EchoLiveMicrophone({
        onPacket: (pcm) => {
          if (this.mic !== mic || this.cancelling || (this.phase !== "live" && !this.draining)) return;
          if (!this.transmit(pcm)) this.cancel("语音发送中断或网络拥塞，请重新说话。");
        },
        onLevel: (v) => { if (this.mic === mic) this.level = Math.max(this.level, v); },
        onError: (message) => { if (this.mic === mic) this.cancel(message); },
      });
      this.update("permission");
      try {
        await mic.open();
        if (this.mic !== mic) return;
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        this.id = Array.from(bytes, n => n.toString(16).padStart(2, "0")).join("");
        this.update("connecting");
        if (!this.transmit({ type: "mic-start", utteranceId: this.id })) {
          this.finish("无法连接现场扬声器，请检查体验会话。");
          return;
        }
        this.timer = setTimeout(() => this.cancel("等待现场扬声器超时，请重新连接。"), 12000);
      } catch (error) {
        if (this.mic === mic) this.finish(error.message || "无法使用麦克风。");
      }
    }

    status(event) {
      if (!this.id || event.utteranceId !== this.id) return;
      if (event.phase === "error" || event.phase === "done") {
        this.finish(event.phase === "error" ? event.message : undefined);
      } else if (event.phase === "mic-ready" && this.phase === "connecting") {
        clearTimeout(this.timer);
        try {
          this.mic.start();
          this.started = performance.now();
          this.level = 0;
          this.update("live");
          this.meter = setInterval(() => {
            this.update("live");
            this.level = 0;
          }, 100);
          this.timer = setTimeout(() => this.stop(), 120000);
        } catch (error) {
          this.cancel(error.message || "麦克风启动失败。");
        }
      }
    }

    async stop() {
      const mic = this.mic;
      if (!mic || this.phase === "stopping") return;
      if (this.phase !== "live") return this.cancel();
      clearTimeout(this.timer);
      clearInterval(this.meter);
      this.update("stopping");
      this.draining = true;
      try {
        await mic.stop(); // keep accepting the final partial PCM packet
        if (this.mic === mic && !this.cancelling) {
          this.draining = false;
          this.end(false);
        }
      } catch {
        if (this.mic === mic) this.cancel("释放麦克风失败。");
      }
    }

    cancel(message) {
      if (!this.mic || this.cancelling || (this.phase === "stopping" && !this.draining)) return;
      if (!this.id) return this.finish(message);
      this.cancelling = true;
      clearInterval(this.meter);
      this.mic.cancel();
      this.update("stopping");
      if (message) this.onError(message);
      this.end(true);
    }

    end(cancel) {
      clearTimeout(this.timer);
      if (!this.transmit({ type: cancel ? "mic-cancel" : "mic-stop", utteranceId: this.id })) {
        return this.finish("语音通道已断开。");
      }
      this.timer = setTimeout(() => this.finish("等待外放结束超时，请检查连接。"), 8000);
    }

    finish(message) {
      clearTimeout(this.timer);
      clearInterval(this.meter);
      this.mic?.cancel();
      this.mic = this.id = this.started = undefined;
      this.cancelling = false;
      this.draining = false;
      this.level = 0;
      if (this.disposed) return;
      this.update("idle");
      if (message) this.onError(message);
    }

    dispose() {
      this.disposed = true;
      this.finish();
    }
  };
})();
