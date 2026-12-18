import { randomUUID } from "node:crypto";
import { PassThrough } from "node:stream";
import { setTimeout as delay } from "node:timers/promises";
import { WebSocket, WebSocketServer } from "ws";
import { createLiveGateway } from "./server-live-ws.mjs";

const agentPath = "/api/agent";
const socketPath = "/ws/agent";
const requestId = /^[a-f0-9]{32}$/;
const agentIdPattern = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/;
const modelPath = /^\/api\/agent\/model\/job_[0-9a-zA-Z_-]+\/[0-9a-zA-Z_-]+\/chat\/completions$/;
const actions = new Set([
  "assistant-claim", "assistant-install", "assistant-finish",
  "heartbeat", "claim", "recover", "confirm-run", "progress", "finish", "env-check-claim", "env-check-finish",
]);
const maxFile = 256 * 1024 * 1024;
const maxChunk = 256 * 1024;
const maxMessage = 25 * 1024 * 1024;
// 32 MiB of session audio JSON plus the authenticated request envelope.
const maxAudioMessage = 33 * 1024 * 1024;
const maxRequests = 8;
const uploadTimeoutMs = 45_000;
const statusRequestTimeoutMs = 8_000;
const loggedAssetKinds = new Set(["dataset", "tts", "wake"]);

function logRequestFailure(agentId, target, message, status, reason) {
  const isModel = target.pathname !== agentPath;
  const { method } = message;
  const job = isModel ? target.pathname.split("/")[4]
    : method === "POST" ? message.body?.id : target.searchParams.get("job");
  const kind = target.searchParams.get("kind") || "dataset";
  let operation = "vision-judge";
  if (!isModel) {
    if (method === "GET") operation = loggedAssetKinds.has(kind) ? kind : "asset-download";
    else if (method === "PUT") operation = "evidence-upload";
    else operation = message.body.action;
  }
  const jobId = typeof job === "string" && /^job_[0-9A-Za-z_-]{1,96}$/.test(job) ? job : undefined;
  console.warn("[cloud-agent] request failed", {
    at: new Date().toISOString(), agentId, jobId, requestId: message.id, operation, status, reason,
  });
}

function rejectUpgrade(socket, code, reason) {
  if (!socket.destroyed) {
    socket.end(`HTTP/1.1 ${code} ${reason}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n`);
  }
}

function send(ws, message) {
  const data = Buffer.isBuffer(message) ? message : JSON.stringify(message);
  return new Promise((resolve, reject) => {
    if (ws.readyState !== WebSocket.OPEN) {
      reject(new Error("WebSocket is closed"));
      return;
    }
    ws.send(data, (error) => error ? reject(error) : resolve());
  });
}

function requestTarget(origin, message) {
  if (typeof message.path !== "string" || !message.path.startsWith(agentPath) || message.path.length > 4096) return null;
  const target = new URL(message.path, origin);
  if (target.origin !== origin || target.hash) return null;
  if (target.pathname === agentPath) {
    if (message.method === "POST" && !target.search && actions.has(message.body?.action)) return target;
    if (message.method === "GET" || message.method === "PUT") return target;
  }
  if (message.method === "POST" && !target.search && modelPath.test(target.pathname)) return target;
  return null;
}

async function sendDownload(ws, id, response) {
  await send(ws, { type: "response", id, status: response.status, binary: true });
  const prefix = Buffer.from(id, "hex");
  for await (const value of response.body ?? []) {
    const bytes = Buffer.from(value);
    for (let offset = 0; offset < bytes.length; offset += maxChunk) {
      await send(ws, Buffer.concat([prefix, bytes.subarray(offset, offset + maxChunk)]));
    }
  }
  await send(ws, { type: "end", id });
}

function closeSession(session, cause, code, reason) {
  session.closeCause ??= cause;
  if (code === undefined) session.ws.terminate();
  else session.ws.close(code, reason);
}

function rememberUploadRemainder(session, id, remaining) {
  if (!remaining || session.abort.signal.aborted) return;
  session.discardedUploads.set(id, { remaining, expiresAt: Date.now() + uploadTimeoutMs });
  if (session.discardedUploads.size > maxRequests) {
    session.discardedUploads.delete(session.discardedUploads.keys().next().value);
  }
}

function uploadLength(message) {
  const { length, sha256 } = message;
  if (Number.isSafeInteger(length) && length >= 0 && length <= maxFile &&
      typeof sha256 === "string" && /^[a-f0-9]{64}$/.test(sha256)) return length;
}

function readUploadChunk(session, bytes) {
  const size = bytes.length - 16;
  if (size <= 0 || size > maxChunk) {
    closeSession(session, "invalid-upload-chunk", 1008, "Unexpected upload data");
    return;
  }
  const id = bytes.subarray(0, 16).toString("hex");
  const upload = session.upload;
  if (upload?.id !== id) {
    const discarded = session.discardedUploads.get(id);
    if (discarded && Date.now() <= discarded.expiresAt && size <= discarded.remaining) {
      discarded.remaining -= size;
      if (!discarded.remaining) session.discardedUploads.delete(id);
      return;
    }
    closeSession(session, "unexpected-upload-chunk", 1008, "Unexpected upload data");
    return;
  }
  if (size > upload.remaining) {
    closeSession(session, "upload-length-exceeded", 1008, "Unexpected upload data");
    return;
  }
  const chunk = bytes.subarray(16);
  upload.remaining -= size;
  if (upload.remaining === 0) {
    clearTimeout(upload.timer);
    upload.stream.end(chunk);
  } else {
    upload.timer.refresh();
    if (!upload.stream.write(chunk)) {
      session.ws.pause();
      upload.stream.once("drain", () => session.ws.resume());
    }
  }
}

async function handleRequest(session, origin, message) {
  const { ws, requests, headers } = session;
  const agentId = headers["x-echo-agent"];
  const { id, method } = message;
  const target = requestTarget(origin, message);
  if (!target) {
    await send(ws, { type: "response", id, status: 400, body: { error: "不支持的 Agent 请求" } });
    return;
  }

  requests.add(id);
  let upload;
  let streaming = false;
  try {
    const options = { method, headers: { ...headers }, redirect: "manual" };
    if (method === "PUT") {
      const length = uploadLength(message);
      if (session.upload || length === undefined) {
        rememberUploadRemainder(session, id, length);
        logRequestFailure(agentId, target, message, 400, "invalid-upload");
        await send(ws, { type: "response", id, status: 400, body: { error: "无效证据上传请求" } });
        return;
      }
      options.headers["content-type"] = "application/octet-stream";
      options.headers["x-content-sha256"] = message.sha256;
      options.headers["content-length"] = String(length);
      if (length === 0) {
        options.body = Buffer.alloc(0);
      } else {
        const stream = new PassThrough({ highWaterMark: maxChunk * 2 });
        stream.on("error", () => {});
        const timer = setTimeout(() => {
          logRequestFailure(agentId, target, message, 408, "upload-timeout");
          closeSession(session, "upload-timeout");
        }, uploadTimeoutMs);
        upload = { id, stream, timer, remaining: length };
        session.upload = upload;
        options.body = stream;
        options.duplex = "half";
      }
    } else if (method === "POST") {
      options.headers["content-type"] = "application/json";
      options.body = JSON.stringify(message.body);
    }

    if (!await session.registration) return;
    const action = method === "POST" && target.pathname === agentPath ? message.body.action : undefined;
    const isHeartbeat = action === "heartbeat";
    const timeout = isHeartbeat || action === "confirm-run" || action === "progress" ? statusRequestTimeoutMs : 300_000;
    options.signal = AbortSignal.any([session.abort.signal, AbortSignal.timeout(timeout)]);
    const response = await fetch(target, options);
    const contentType = response.headers.get("content-type") ?? "";
    if (response.ok && method === "GET" && message.download === true) {
      streaming = true;
      await sendDownload(ws, id, response);
    } else {
      const body = contentType.includes("application/json")
        ? await response.json()
        : { error: "云端未返回 JSON" };
      if (!contentType.includes("application/json")) await response.body?.cancel();
      const status = response.ok && !contentType.includes("application/json") ? 502 : response.status;
      if (status >= 500 || (status >= 400 && !isHeartbeat)) {
        logRequestFailure(agentId, target, message, status, "bridge-response");
      }
      await send(ws, { type: "response", id, status, body });
    }
  } catch (error) {
    const reason = session.abort.signal.aborted ? "agent-disconnected"
      : error?.name === "TimeoutError" ? "bridge-timeout" : "bridge-error";
    logRequestFailure(agentId, target, message, 502, reason);
    if (streaming) closeSession(session, "download-interrupted");
    else if (ws.readyState === WebSocket.OPEN) {
      await send(ws, { type: "response", id, status: 502, body: { error: "云端处理 Agent 请求失败" } });
    }
  } finally {
    requests.delete(id);
    if (upload) {
      clearTimeout(upload.timer);
      // Frames already queued by the Agent may arrive after the bridge rejects this upload.
      rememberUploadRemainder(session, id, upload.remaining);
      upload.stream.destroy();
      session.upload = null;
      ws.resume();
    }
  }
}

export function attachAgentGateway(server, { origin, bridgeKey, serverId = randomUUID() }) {
  const sessions = new Map();
  const wss = new WebSocketServer({ noServer: true, maxPayload: maxAudioMessage, perMessageDeflate: false });
  let scheduled;
  let closed = false;
  const live = createLiveGateway({
    scheduleState,
    connected(agentId, connectionId) {
      const session = sessions.get(agentId);
      return session?.registered && session.ws.readyState === WebSocket.OPEN &&
        session.headers["x-echo-agent-connection"] === connectionId;
    },
  });

  function control(headers, action) {
    return fetch(origin + agentPath, {
      method: "POST",
      headers: { ...headers, "content-type": "application/json" },
      body: JSON.stringify({ action }),
      redirect: "error",
      signal: AbortSignal.timeout(5000),
    });
  }

  async function sendState(session) {
    if (!session.registered || session.ws.readyState !== WebSocket.OPEN) return;
    if (session.checking) {
      session.refresh = true;
      return;
    }
    session.checking = true;
    try {
      do {
        session.refresh = false;
        const response = await control(session.headers, "signal");
        if (response.status === 401 || response.status === 403) {
          await response.body?.cancel();
          closeSession(session, "signal-auth-rejected", 4003, "Agent access revoked");
          return;
        }
        if (!response.ok) {
          await response.body?.cancel();
          return;
        }
        const data = await response.json();
        const dataKey = JSON.stringify(data);
        if (dataKey !== session.lastState) {
          await send(session.ws, { type: "state", ...data });
          session.lastState = dataKey;
        }
      } while (session.refresh && session.ws.readyState === WebSocket.OPEN);
    } catch {
      // Periodic reconciliation refreshes state after a transient local failure.
    } finally {
      session.checking = false;
    }
  }

  function scheduleState() {
    if (closed || scheduled) return;
    scheduled = setTimeout(() => {
      scheduled = undefined;
      for (const session of sessions.values()) void sendState(session);
    }, 40);
  }

  async function registerSession(session, agentId) {
    for (let attempt = 1; ; attempt++) {
      let status;
      let cause = "bridge-response";
      try {
        const response = await control(session.headers, "socket-connect");
        status = response.status;
        await response.body?.cancel().catch(() => {});
        if (response.ok) {
          session.registered = true;
          console.info("[cloud-agent] WebSocket connected", { at: new Date().toISOString(), agentId });
          return true;
        }
      } catch (error) {
        cause = error?.name === "TimeoutError" ? "bridge-timeout" : "bridge-error";
      }
      if (closed || session.abort.signal.aborted) return false;
      const unauthorized = status === 401 || status === 403;
      const retry = attempt === 1 && (status === undefined || status >= 500);
      console.warn("[cloud-agent] WebSocket registration failed", {
        at: new Date().toISOString(), agentId, phase: "socket-connect", attempt, status, cause, retry,
      });
      if (!retry) {
        if (unauthorized) closeSession(session, "registration-auth-rejected", 4003, "Agent access revoked");
        else closeSession(session, "registration-unavailable", 1013, "Agent registration unavailable");
        return false;
      }
      await delay(250);
      if (closed || session.abort.signal.aborted) return false;
    }
  }

  function accept(ws, agentId, headers) {
    const session = {
      ws, headers, abort: new AbortController(), requests: new Set(), upload: null,
      discardedUploads: new Map(), lastPong: Date.now(),
    };
    sessions.set(agentId, session);
    session.registration = registerSession(session, agentId);
    ws.on("pong", () => { session.lastPong = Date.now(); });
    ws.on("error", () => closeSession(session, "websocket-error"));
    ws.on("close", (code, reason) => {
      live.offline(agentId, headers["x-echo-agent-connection"]);
      const pendingRequests = session.requests.size;
      const cause = session.closeCause ?? (reason.toString() === "keepalive ping timeout" ? "peer-ping-timeout"
        : code === 1006 ? "transport-interrupted" : "peer-close");
      const at = new Date().toISOString();
      session.abort.abort();
      if (session.upload) {
        clearTimeout(session.upload.timer);
        session.upload.stream.destroy();
      }
      void session.registration.then(async (registered) => {
        // Registration may still be writing this ID. After it settles the API
        // scopes disconnect cleanup to the old connectionId.
        if (sessions.get(agentId) === session) sessions.delete(agentId);
        const context = { at, agentId, code, cause, pendingRequests, registered };
        if (closed || code === 1000 || code === 1001) console.info("[cloud-agent] WebSocket disconnected", context);
        else console.warn("[cloud-agent] WebSocket disconnected", context);
        if (registered && !closed) {
          const response = await control(headers, "socket-disconnect");
          await response.body?.cancel();
        }
      }).catch(() => {});
    });
    ws.on("message", (frame, binary) => {
      if (binary) {
        readUploadChunk(session, frame);
        return;
      }
      let message;
      try { message = JSON.parse(frame.toString()); } catch { /* Leave invalid messages undefined. */ }
      if (message?.type !== "request" || typeof message.id !== "string" || !requestId.test(message.id) ||
          session.requests.has(message.id) || session.discardedUploads.has(message.id)) {
        closeSession(session, "invalid-request", 1008, "Invalid request");
        return;
      }
      if (frame.length > maxMessage && !(message.method === "POST" &&
          modelPath.test(message.path) && message.body?.profile === "audio_mos")) {
        void send(ws, { type: "response", id: message.id, status: 413, body: { error: "Agent 请求过大" } })
          .catch(() => closeSession(session, "response-send-failed"));
        return;
      }
      if (session.requests.size >= maxRequests) {
        if (message.method === "PUT") rememberUploadRemainder(session, message.id, uploadLength(message));
        void send(ws, { type: "response", id: message.id, status: 429, body: { error: "并行请求过多，请稍后重试" } })
          .catch(() => closeSession(session, "response-send-failed"));
        return;
      }
      void handleRequest(session, origin, message).catch(() => closeSession(session, "request-send-failed"));
    });
    void session.registration.then(() => sendState(session));
  }

  server.on("upgrade", (request, socket, head) => {
    if (!closed && live.upgrade(request, socket, head)) return;
    const onError = () => socket.destroy();
    socket.on("error", onError);
    if (closed || request.url !== socketPath) {
      rejectUpgrade(socket, 404, "Not Found");
      return;
    }
    const agentId = request.headers["x-echo-agent"];
    const authorization = request.headers.authorization;
    if (typeof agentId !== "string" || !agentIdPattern.test(agentId) || !authorization ||
        !authorization.startsWith("Bearer ") || authorization.length > 512) {
      rejectUpgrade(socket, 401, "Unauthorized");
      return;
    }
    const headers = {
      authorization,
      "x-echo-agent": agentId,
      "x-echo-agent-bridge-key": bridgeKey,
      "x-echo-agent-connection": `${serverId}:${randomUUID()}`,
    };
    void control(headers, "socket-auth").then(async (response) => {
      await response.body?.cancel();
      if (!response.ok) {
        const status = response.status;
        const unauthorized = status === 401 || status === 403;
        console.warn("[cloud-agent] WebSocket registration failed", {
          at: new Date().toISOString(), agentId, phase: "socket-auth", status, cause: "bridge-response",
        });
        rejectUpgrade(socket, unauthorized ? status : 503, status === 401 ? "Unauthorized" : status === 403 ? "Forbidden" : "Unavailable");
      } else if (sessions.has(agentId)) {
        console.warn("[cloud-agent] duplicate WebSocket rejected", { at: new Date().toISOString(), agentId });
        rejectUpgrade(socket, 409, "Agent already connected");
      } else if (!closed && !socket.destroyed) {
        socket.off("error", onError);
        wss.handleUpgrade(request, socket, head, (ws) => accept(ws, agentId, headers));
      }
    }).catch((error) => {
      console.warn("[cloud-agent] WebSocket registration failed", {
        at: new Date().toISOString(), agentId, phase: "socket-auth",
        cause: error?.name === "TimeoutError" ? "bridge-timeout" : "bridge-error",
      });
      rejectUpgrade(socket, 503, "Unavailable");
    });
  });

  const stateTimer = setInterval(() => {
    scheduleState();
    // An offline agent cannot supply heartbeats. Sweep even with no clients.
    void control({ "x-echo-agent-bridge-key": bridgeKey }, "sweep-offline")
      .then(response => response.body?.cancel()).catch(() => {});
  }, 8000);
  const pingTimer = setInterval(() => {
    for (const session of sessions.values()) {
      if (Date.now() - session.lastPong > 35_000) closeSession(session, "pong-timeout");
      else if (session.ws.readyState === WebSocket.OPEN) session.ws.ping();
    }
  }, 15_000);
  process.on("echo-eval-cloud-job-change", scheduleState);
  process.on("echo-eval-cloud-agent-change", scheduleState);

  return {
    close() {
      closed = true;
      live.close();
      clearTimeout(scheduled);
      clearInterval(stateTimer);
      clearInterval(pingTimer);
      process.off("echo-eval-cloud-job-change", scheduleState);
      process.off("echo-eval-cloud-agent-change", scheduleState);
      for (const session of sessions.values()) closeSession(session, "server-shutdown");
      wss.close();
    },
  };
}
