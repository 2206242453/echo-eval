import { randomBytes, randomUUID } from "node:crypto";
import { closeSync } from "node:fs";
import { createServer } from "node:http";
import next from "next";
import { attachAgentGateway } from "./server-agent-ws.mjs";

const hostname = process.env.ECHO_EVAL_WEB_HOST || "127.0.0.1";
const port = Number(process.env.PORT || 8780);
const origin = `http://127.0.0.1:${port}`;
const bridgeKey = randomBytes(32).toString("hex");
const serverId = randomUUID();
const ownsStartupLock = process.platform === "linux" && process.env.ECHO_EVAL_STARTUP_LOCK_FD === "9";
delete process.env.ECHO_EVAL_STARTUP_LOCK_FD;
process.env.ECHO_EVAL_AGENT_BRIDGE_KEY = bridgeKey;
process.env.ECHO_EVAL_AGENT_SERVER_ID = serverId;

function logSignal(signal) {
  console.info("[cloud] OS signal received", { at: new Date().toISOString(), pid: process.pid, signal });
}

if (process.platform !== "win32") {
  process.on("SIGHUP", () => logSignal("SIGHUP"));
}

const app = next({ dev: false, hostname, port });
await app.prepare();
const handle = app.getRequestHandler();
const server = createServer((request, response) => {
  if (["/ws/agent", "/ws/live-view", "/ws/live-agent", "/ws/live-mic"].includes(request.url)) {
    response.writeHead(426, { Upgrade: "websocket" }).end("WebSocket upgrade required");
    return;
  }
  void handle(request, response).catch(() => {
    if (response.headersSent) response.destroy();
    else response.writeHead(500).end("Internal server error");
  });
});

const gateway = attachAgentGateway(server, { origin, bridgeKey, serverId });
server.once("error", (error) => {
  console.error(error);
  gateway.close();
  process.exit(1);
});
server.listen(port, hostname, () => {
  if (ownsStartupLock) closeSync(9);
  console.log(`Echo Eval is listening on ${hostname}:${port}`);
  console.log(`Echo Eval process ID: ${process.pid}`);
  console.log("Field Agent WebSocket endpoint: /ws/agent");
});

function shutdown(signal) {
  logSignal(signal);
  gateway.close();
  server.close(() => process.exit(0));
  server.closeAllConnections();
}

process.once("SIGINT", () => shutdown("SIGINT"));
process.once("SIGTERM", () => shutdown("SIGTERM"));
