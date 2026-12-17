type ViewKey = { id: string; token: string };
type ViewEvent = {
  type: "status";
  phase: "starting" | "ready" | "synthesizing" | "waking" | "waiting" | "playing" | "done" | "error" | "info";
  message: string;
  utteranceId?: string;
};

type Handlers = {
  started: () => void;
  status: (event: ViewEvent) => void;
  metrics: (elapsed: number, fps: number) => void;
  closed: (reason?: string) => void;
};

function release(key: ViewKey) {
  // Session credentials only travel in request bodies, including during pagehide.
  void fetch("/api/live", {
    method: "DELETE",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(key),
    keepalive: true,
  }).catch(() => {});
}

function newUtteranceId() {
  // randomUUID needs a secure context. Some installations use HTTP on a lab LAN.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (n) => n.toString(16).padStart(2, "0")).join("");
}

/** Each object owns exactly one view. Reconnecting never retransmits a command. */
export class LiveView {
  private socket?: WebSocket;
  private key?: ViewKey;
  private closed = false;
  private startTimeout?: number;
  private statsTimer?: number;
  private pendingId?: string;
  private frames = 0;
  private playing = false;
  private decoding = false;
  private nextFrame?: Blob;

  private readonly canvas: HTMLCanvasElement;
  private readonly handlers: Handlers;

  constructor(canvas: HTMLCanvasElement, handlers: Handlers) {
    this.canvas = canvas;
    this.handlers = handlers;
  }

  async start(agentId: string) {
    this.startTimeout = window.setTimeout(() => {
      this.stop("等待首帧超时，请检查现场设备的录屏环境后重试。");
    }, 45_000);
    try {
      const response = await fetch("/api/live", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agentId }),
      });
      const data = await response.json().catch(() => null);
      if (!response.ok || !data?.id || !data?.token) {
        this.stop(data?.error || "无法开始体验，请检查设备状态。");
        return;
      }
      const key = { id: data.id, token: data.token };
      // The user may have left or cancelled before the server returned a key.
      if (this.closed) {
        release(key);
        return;
      }
      this.key = key;
      const url = new URL("/ws/live-view", window.location.href);
      url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
      const socket = new WebSocket(url);
      this.socket = socket;
      socket.binaryType = "blob";
      socket.onopen = () => {
        if (this.closed) return;
        try {
          socket.send(JSON.stringify({ type: "join", ...key }));
        } catch {
          this.stop("连接画面失败，请重新开始体验。");
        }
      };
      socket.onmessage = ({ data }) => {
        if (this.closed) return;
        if (data instanceof Blob) {
          // At most one decode in progress plus the newest pending frame.
          this.nextFrame = data;
          if (!this.decoding) void this.renderFrames();
        } else if (typeof data === "string") {
          this.receiveStatus(data);
        }
      };
      socket.onerror = () => this.stop("画面连接异常，请检查网络后重新开始体验。");
      socket.onclose = () => this.stop("现场连接已断开，请确认设备在线后重新开始体验。");
    } catch {
      this.stop("无法连接实时体验服务，请检查网络后重试。");
    }
  }

  private receiveStatus(raw: string) {
    let event: ViewEvent;
    try {
      event = JSON.parse(raw);
    } catch {
      return;
    }
    if (event?.type !== "status" || typeof event.message !== "string") return;
    // Only the first decoded frame makes the browser ready, not the Agent's status.
    if (event.phase === "ready" || (event.utteranceId && event.utteranceId !== this.pendingId)) return;
    if (event.phase === "error" && !event.utteranceId) {
      this.stop(event.message || "实时体验连接失败。");
      return;
    }
    if (event.phase === "done" || event.phase === "error") {
      if (!event.utteranceId) return;
      this.pendingId = undefined;
    }
    this.handlers.status(event);
  }

  private async renderFrames() {
    this.decoding = true;
    try {
      const context = this.canvas.getContext("2d", { alpha: false });
      if (!context) throw new Error("Canvas is unavailable");
      while (this.nextFrame && !this.closed) {
        const frame = this.nextFrame;
        this.nextFrame = undefined;
        const image = await createImageBitmap(frame);
        try {
          if (this.closed) return;
          if (this.canvas.width !== image.width || this.canvas.height !== image.height) {
            this.canvas.width = image.width;
            this.canvas.height = image.height;
          }
          context.drawImage(image, 0, 0);
        } finally {
          image.close();
        }
        if (!this.playing) this.startClock();
        this.frames++;
      }
    } catch {
      this.stop("无法显示现场画面，请使用支持图像解码的浏览器重新连接。");
    } finally {
      this.decoding = false;
    }
  }

  private startClock() {
    this.playing = true;
    window.clearTimeout(this.startTimeout);
    const started = performance.now();
    let previous = started;
    this.statsTimer = window.setInterval(() => {
      const now = performance.now();
      const fps = Math.round(this.frames * 1000 / Math.max(1, now - previous));
      this.frames = 0;
      previous = now;
      this.handlers.metrics(Math.floor((now - started) / 1000), fps);
    }, 1000);
    this.handlers.started();
  }

  speak(text: string, voice: string, wake: boolean) {
    const socket = this.socket;
    if (!this.playing || this.closed || this.pendingId || socket?.readyState !== WebSocket.OPEN) return false;
    if (!text.trim() || text.length > 200 || !voice) return false;
    try {
      this.pendingId = newUtteranceId();
      socket.send(JSON.stringify({ type: "speak", utteranceId: this.pendingId, text: text.trim(), voice, wake }));
      return true;
    } catch {
      this.stop("语料发送失败，请重新连接。");
      return false;
    }
  }

  stop(reason?: string) {
    if (this.closed) return;
    this.closed = true;
    window.clearTimeout(this.startTimeout);
    window.clearInterval(this.statsTimer);
    this.nextFrame = undefined;
    this.canvas.width = 1;
    this.canvas.height = 1;
    const socket = this.socket;
    if (socket) {
      socket.onmessage = socket.onopen = socket.onerror = socket.onclose = null;
      if (socket.readyState === WebSocket.OPEN) {
        try { socket.send(JSON.stringify({ type: "stop" })); } catch { /* Already disconnected. */ }
      }
      socket.close();
    }
    if (this.key) release(this.key);
    this.handlers.closed(reason);
  }
}
