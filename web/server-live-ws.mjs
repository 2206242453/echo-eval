import { randomBytes, randomInt, randomUUID } from "node:crypto";
import { readdir, readFile, lstat } from "node:fs/promises";
import path from "node:path";
import { WebSocket, WebSocketServer } from "ws";

const eventName = "echo-eval-live-command";
const phases = new Set(["starting", "ready", "info", "synthesizing", "waking", "waiting", "playing", "done", "error"]);
const token = () => randomBytes(32).toString("hex");
const open = (ws) => ws?.readyState === WebSocket.OPEN;
function send(ws, data) {
  if (open(ws)) ws.send(JSON.stringify(data));
}
function parse(frame) {
  try { return JSON.parse(frame.toString()); } catch { return null; }
}

function trace(session, stage) {
  // No tokens, screen contents or utterances in the cloud log.
  console.info("[live]", {
    agentId: session.agentId, stage, elapsedMs: Date.now() - session.started,
    frames: session.frames, rendered: Boolean(session.rendered),
  });
}

async function wakeRecording(dir) {
  // Only normalized recordings managed by the server can be sent to an Agent.
  const choices = (await readdir(dir, { withFileTypes: true }).catch(() => []))
    .filter((d) => d.isDirectory() && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(d.name));
  while (choices.length) {
    const [entry] = choices.splice(randomInt(choices.length), 1);
    const file = path.join(dir, entry.name, "recording.wav");
    try {
      const stat = await lstat(file);
      if (!stat.isFile() || stat.size > 2 * 1024 * 1024 || stat.size < 44) continue;
      const wav = await readFile(file);
      if (wav.toString("ascii", 0, 4) === "RIFF" && wav.toString("ascii", 8, 12) === "WAVE") {
        return wav.toString("base64");
      }
    } catch { /* Recording removed while the session was open. */ }
  }
}

// Independent JPEG frames let us replace queued frames without breaking decoding.
function forwardFrame(session, frame) {
  if (!open(session.viewer)) return;
  if (session.sending) {
    session.latest = frame;
    return;
  }
  session.sending = true;
  session.viewer.send(frame, { binary: true }, (error) => {
    session.sending = false;
    const next = session.latest;
    session.latest = undefined;
    if (error) session.viewer.terminate();
    else if (next) forwardFrame(session, next);
  });
}

function closeSocket(ws) {
  if (!open(ws)) return;
  ws.close(1000);
  const timer = setTimeout(() => ws.terminate(), 2000).unref();
  ws.once("close", () => clearTimeout(timer));
}

// One controller and one device per session. The two sockets use independent
// short-lived capabilities issued via the authenticated UI and control channel.
export function createLiveGateway({ connected, scheduleState }) {
  const devices = new Map();
  const sessions = new Map();
  const viewers = new WebSocketServer({ noServer: true, perMessageDeflate: false, maxPayload: 4096 });
  const agents = new WebSocketServer({ noServer: true, perMessageDeflate: false, maxPayload: 1024 * 1024 });

  function end(session, reason, stage = "closed") {
    if (!sessions.delete(session.id)) return;
    trace(session, stage);
    devices.delete(session.agentId);
    clearTimeout(session.timeout);
    session.latest = undefined;
    if (reason) send(session.viewer, { type: "status", phase: "error", message: reason });
    send(session.agent, { type: "stop" });
    closeSocket(session.agent);
    closeSocket(session.viewer);
    scheduleState();
  }

  function deadline(session, ms, reason, stage = "timeout") {
    clearTimeout(session.timeout);
    session.timeout = setTimeout(() => end(session, reason, stage), ms).unref();
  }

  function offline(agentId, connectionId) {
    const session = devices.get(agentId);
    if (session && session.connectionId === connectionId) end(session, "现场 Agent 或 S50 已断开，请检查设备后重新连接");
  }

  function command(req, respond) {
    const current = devices.get(req.agentId);
    switch (req.op) {
      case "busy": return respond(Boolean(current));
      case "assignment":
        if (current && current.connectionId === req.connectionId && open(current.viewer)) {
          respond({ id: current.id, token: current.agentToken });
        }
        return;
      case "offline": return offline(req.agentId, req.connectionId);
      case "release": {
        const session = sessions.get(req.id);
        // The socket stop and pagehide DELETE can arrive in either order.
        if (!session) return respond(true);
        if (session.viewerToken !== req.token) return respond(false);
        end(session);
        return respond(true);
      }
      case "reserve": {
        if (current) return respond({ error: "设备已有实时体验会话，请先结束当前体验" });
        if (!connected(req.agentId, req.connectionId)) return respond({ error: "Agent 连接已变更，请刷新设备列表" });
        const session = {
          id: randomUUID(), agentId: req.agentId, connectionId: req.connectionId, wakeDir: req.wakeDir,
          viewerToken: token(), agentToken: token(), seen: new Set(), started: Date.now(), frames: 0,
        };
        sessions.set(session.id, session);
        devices.set(req.agentId, session);
        trace(session, "reserved");
        deadline(session, 15_000, "等待网页连接超时", "viewer-timeout");
        return respond({ id: session.id, token: session.viewerToken });
      }
    }
  }

  async function speak(session, data) {
    const { utteranceId, text, voice, wake } = data;
    const fail = (message) => send(session.viewer, { type: "status", phase: "error", utteranceId, message });
    if (typeof utteranceId !== "string" || !/^[a-zA-Z0-9_-]{1,80}$/.test(utteranceId) ||
        typeof text !== "string" || !text.trim() || text.trim().length > 200 || typeof wake !== "boolean" ||
        typeof voice !== "string" || !/^(?:sapi|zh-CN-[A-Za-z]{1,50}Neural)$/.test(voice)) {
      return fail("请检查语料和音色，单条最多 200 字");
    }
    if (!session.firstFrame || !open(session.agent)) return fail("请等画面就绪后再发送");
    if (session.seen.has(utteranceId)) return;
    if (session.current) return fail("上一条语音尚未播放完成");
    session.current = utteranceId;
    session.seen.add(utteranceId);
    if (session.seen.size > 512) session.seen.delete(session.seen.values().next().value);
    deadline(session, 120_000, "现场合成或播放超时，请重新连接");
    const wakeWav = wake ? await wakeRecording(session.wakeDir) : undefined;
    if (sessions.has(session.id) && session.current === utteranceId) {
      send(session.agent, { type: "speak", utteranceId, text: text.trim(), voice, wake, wakeWav });
    }
  }

  function acceptViewer(ws) {
    let session;
    const timer = setTimeout(() => ws.terminate(), 5000).unref();
    ws.on("close", () => {
      clearTimeout(timer);
      if (session) end(session);
    });
    ws.on("message", (frame, binary) => {
      const data = !binary && parse(frame);
      if (!session) {
        const candidate = data?.type === "join" && sessions.get(data.id);
        if (!candidate || candidate.viewer || candidate.viewerToken !== data.token ||
            !connected(candidate.agentId, candidate.connectionId)) {
          return ws.close(1008, "Invalid session");
        }
        clearTimeout(timer);
        session = candidate;
        session.viewer = ws;
        trace(session, "viewer-connected");
        deadline(session, 20_000, "现场 Agent 未接通视频通道，请检查 Agent 运行日志和 /ws/live-agent 的连接。", "agent-timeout");
        send(ws, { type: "status", phase: "starting", message: "网页已连接，正在等待现场 Agent 接入视频通道。" });
        scheduleState();
      } else if (data?.type === "stop") end(session);
      else if (data?.type === "rendered") {
        if (session.firstFrame && !session.rendered) {
          session.rendered = true;
          trace(session, "first-frame-displayed");
        }
      } else if (data?.type === "refresh") {
        if (!session.canRefresh || !open(session.agent)) {
          send(ws, { type: "status", phase: "info", message: "当前 Agent 不支持单帧刷新，请更新并重启 Agent。" });
        } else if (!session.refreshedAt || Date.now() - session.refreshedAt >= 1000) {
          session.refreshedAt = Date.now();
          send(session.agent, { type: "refresh" });
          trace(session, "refresh-requested");
        }
      } else if (data?.type === "speak") {
        void speak(session, data).catch(() => end(session, "下发语音失败，请重新连接"));
      } else ws.close(1008, "Invalid command");
    });
  }

  function acceptAgent(ws, session, canRefresh) {
    session.agent = ws;
    let confirmed = false;
    ws.on("close", () => {
      if (session.agent !== ws || !sessions.has(session.id)) return;
      // Before the first Agent message a lost handshake can still be retried.
      // Leave the original join deadline intact and never restart a running session.
      if (!confirmed) {
        session.agent = undefined;
        trace(session, "handshake-interrupted");
        return;
      }
      end(session, "现场视频连接已断开，请重新连接", "agent-disconnected");
    });
    ws.on("message", (frame, binary) => {
      if (!sessions.has(session.id) || session.agent !== ws) return;
      if (!confirmed) {
        confirmed = true;
        session.canRefresh = canRefresh;
        trace(session, "agent-connected");
        deadline(session, 42_000, "视频通道已连接，但现场未返回 S50 首帧。请检查 ADB、录屏权限和 FFmpeg。", "capture-timeout");
        send(session.viewer, {
          type: "status", phase: "starting", canRefresh, acknowledgeFrame: true,
          message: "现场视频通道已连接，等待 S50 返回画面。",
        });
      }
      if (binary) {
        if (frame.length < 4 || frame.readUInt16BE(0) !== 0xffd8 ||
            frame.readUInt16BE(frame.length - 2) !== 0xffd9) return end(session, "现场视频帧格式错误");
        session.frames++;
        if (!session.firstFrame) {
          session.firstFrame = true;
          clearTimeout(session.timeout);
          trace(session, "first-frame-received");
        }
        forwardFrame(session, frame);
        return;
      }
      const event = parse(frame);
      if (event?.type !== "status" || !phases.has(event.phase) || typeof event.message !== "string") return;
      const { phase, utteranceId } = event;
      if (utteranceId && session.current !== utteranceId) return;
      if (phase === "error" && !utteranceId) return end(session, event.message.slice(0, 300) || "现场采集失败", "capture-error");
      if (phase === "done" || phase === "error") {
        if (!utteranceId) return;
        clearTimeout(session.timeout);
        session.current = undefined;
      }
      send(session.viewer, { type: "status", phase, utteranceId, message: event.message.slice(0, 300) });
    });
    send(ws, { type: "ready" });
  }

  const ping = setInterval(() => {
    for (const pool of [viewers, agents]) {
      for (const ws of pool.clients) {
        if (!open(ws)) continue;
        if (Date.now() - ws.lastPong > 32_000) ws.terminate();
        else ws.ping();
      }
    }
  }, 12_000).unref();
  process.on(eventName, command);
  return {
    offline,
    upgrade(request, socket, head) {
      const viewer = request.url === "/ws/live-view";
      if (!viewer && request.url !== "/ws/live-agent") return false;
      const headers = request.headers;
      const origin = process.env.ECHO_EVAL_PUBLIC_ORIGIN ||
        (request.socket.encrypted ? "https://" : "http://") + headers.host;
      const session = sessions.get(headers["x-echo-live-id"]);
      const allowed = viewer ? headers.origin === origin :
        session && !session.agent && open(session.viewer) && headers["x-echo-agent"] === session.agentId &&
        headers["x-echo-live-token"] === session.agentToken && connected(session.agentId, session.connectionId);
      if (!allowed) {
        socket.on("error", () => socket.destroy());
        socket.end("HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n");
        return true;
      }
      (viewer ? viewers : agents).handleUpgrade(request, socket, head, (ws) => {
        ws.lastPong = Date.now();
        ws.on("pong", () => { ws.lastPong = Date.now(); });
        ws.on("error", () => ws.terminate());
        if (viewer) acceptViewer(ws);
        else acceptAgent(ws, session, headers["x-echo-live-refresh"] === "1");
      });
      return true;
    },
    close() {
      process.off(eventName, command);
      clearInterval(ping);
      for (const session of sessions.values()) end(session, "云端服务停止");
      for (const pool of [viewers, agents]) {
        for (const ws of pool.clients) ws.terminate();
        pool.close();
      }
    },
  };
}
