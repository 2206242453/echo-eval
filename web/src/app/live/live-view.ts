type ViewKey = { id: string; token: string };
type PairEvent = { type: "mic-pair"; paired: boolean; code?: string; utteranceId?: string };
type ViewEvent = {
  type: "status";
  phase: "starting" | "ready" | "synthesizing" | "waking" | "waiting" | "playing" | "done" | "error" | "info" | "mic-ready";
  message: string;
  utteranceId?: string;
  canRefresh?: boolean;
  canMic?: boolean;
  acknowledgeFrame?: boolean;
};

type Handlers = {
  started: () => void;
  status: (event: ViewEvent) => void;
  pairing?: (paired: boolean, code: string, speaking: boolean) => void;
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

async function decodeFrame(frame: Blob): Promise<ImageBitmap | HTMLImageElement> {
  // Some browser builds support JPEG in <img> but not createImageBitmap on WS blobs.
  if (typeof createImageBitmap === "function") {
    try { return await createImageBitmap(frame); } catch { /* try the image decoder */ }
  }
  const url = URL.createObjectURL(frame.slice(0, frame.size, "image/jpeg"));
  try {
    const image = new Image();
    await new Promise<void>((resolve, reject) => {
      image.onload = () => resolve();
      image.onerror = () => reject(new Error("JPEG decode failed"));
      image.src = url;
    });
    return image;
  } finally {
    URL.revokeObjectURL(url);
  }
}

/** Each object owns exactly one view. Reconnecting never retransmits a command. */
export class LiveView {
  private socket?: WebSocket;
  private key?: ViewKey;
  private closed = false;
  private startTimeout?: number;
  private statsTimer?: number;
  private canRefresh = false;
  private canMic = false;
  private mic?: "opening" | "streaming" | "stopping";
  private acknowledgeFrame = false;
  private nextRefreshAt = 0;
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
      this.stop("尚未建立实时体验连接，请检查网站及视频通道。");
    }, 45_000);
    try {
      const response = await fetch("/api/live", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agentId }),
      });
      const data = await response.json().catch(() => null);
      if (!response.ok || !data?.id || !data?.token) {
        this.stop(data?.error || (response.status === 401 ? "登录已失效，请重新登录。" : "无法开始体验，请检查设备状态（HTTP " + response.status + "）。"));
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
      socket.onerror = () => this.stop("网页视频通道异常，请检查 /ws/live-view 是否可连接。");
      socket.onclose = (event) => this.stop("视频通道已断开" + (event?.code ? "（" + event.code + "）" : "") + "，请重新开始体验。");
    } catch {
      this.stop("无法连接实时体验服务，请检查网络后重试。");
    }
  }

  private receiveStatus(raw: string) {
    let event: ViewEvent | PairEvent;
    try {
      event = JSON.parse(raw);
    } catch {
      return;
    }
    if (event?.type === "mic-pair" && this.canMic) {
      if (event.utteranceId && event.paired && !this.pendingId) {
        this.pendingId = event.utteranceId;
        this.mic = "opening";
      }
      this.handlers.pairing?.(event.paired, event.code || "", !!event.utteranceId);
      return;
    }
    if (event?.type !== "status" || typeof event.message !== "string") return;
    if (event.phase === "starting" && event.acknowledgeFrame === true) {
      this.canRefresh = event.canRefresh === true;
      this.canMic = event.canMic === true;
      this.acknowledgeFrame = true;
      if (!this.playing) {
        window.clearTimeout(this.startTimeout);
        this.startTimeout = window.setTimeout(() => {
          this.stop("已连接现场 Agent，浏览器未能显示首帧，请检查现场取流和网络。");
        }, 45_000);
      }
    }
    // Only the first decoded frame makes the browser ready, not the Agent's status.
    if (event.phase === "ready" || (event.utteranceId && event.utteranceId !== this.pendingId)) return;
    if (event.phase === "error" && !event.utteranceId) {
      this.stop(event.message || "实时体验连接失败。");
      return;
    }
    if (event.phase === "mic-ready") {
      if (!event.utteranceId || this.mic !== "opening") return;
      this.mic = "streaming";
    }
    if (event.phase === "done" || event.phase === "error") {
      if (!event.utteranceId) return;
      this.pendingId = undefined;
      this.mic = undefined;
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
        const image = await decodeFrame(frame);
        try {
          if (this.closed) return;
          if (this.canvas.width !== image.width || this.canvas.height !== image.height) {
            this.canvas.width = image.width;
            this.canvas.height = image.height;
          }
          context.drawImage(image, 0, 0);
        } finally {
          if ("close" in image) image.close();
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
    if (this.acknowledgeFrame && this.socket?.readyState === WebSocket.OPEN) {
      this.socket.send(JSON.stringify({ type: "rendered" }));
    }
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

  refresh() {
    if (this.closed || !this.canRefresh || this.socket?.readyState !== WebSocket.OPEN ||
        performance.now() < this.nextRefreshAt) return false;
    try {
      this.socket.send(JSON.stringify({ type: "refresh" }));
      this.nextRefreshAt = performance.now() + 1100;
      return true;
    } catch {
      this.stop("无法请求刷新画面，请重新开始体验。");
      return false;
    }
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

  pairMic(active: boolean) {
    const socket = this.socket;
    if (!this.canMic || !this.playing || this.closed || socket?.readyState !== WebSocket.OPEN) return false;
    if (active && this.pendingId) return false;
    try {
      socket.send(JSON.stringify({ type: active ? "mic-pair" : "mic-unpair" }));
      return true;
    } catch {
      this.stop("麦克风配对失败，请重新开始体验。");
      return false;
    }
  }

  sendMic(value: TalkCommand | ArrayBuffer) {
    const socket = this.socket;
    if (!this.canMic || !this.playing || this.closed || socket?.readyState !== WebSocket.OPEN) return false;
    try {
      if (value instanceof ArrayBuffer) {
        // Don't queue old speech when the uplink falls behind by 240 ms.
        if (this.mic !== "streaming" || socket.bufferedAmount >= 12 * 640 ||
            !value.byteLength || value.byteLength > 640 || value.byteLength % 2) return false;
        socket.send(value);
        return true;
      }
      if (value.type === "mic-start") {
        if (this.pendingId) return false;
        this.pendingId = value.utteranceId;
        this.mic = "opening";
      } else {
        if (!this.mic || this.mic === "stopping" || value.utteranceId !== this.pendingId) return false;
        this.mic = "stopping";
      }
      socket.send(JSON.stringify(value));
      return true;
    } catch {
      this.stop("语音通道已断开，请重新开始体验。");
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
