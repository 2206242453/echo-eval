import { createHash, randomUUID } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { notifyAgentGateway } from "./agent-bridge";
import { webDataRoot } from "./paths";

export const maxApkBytes = 256 * 1024 * 1024;
export type AssistantUpdate = {
  id: string;
  name: string;
  s50Ip: string | null;
  size: number;
  updatedAt: string;
  status: "queued" | "downloading" | "installing" | "completed" | "failed" | "unknown";
  message: string;
};
type StoredUpdate = AssistantUpdate & {
  connectionId: string;
  sha256: string;
  claimId?: string;
  expires: number;
};

export const updateDir = () => path.join(webDataRoot(), "assistant-updates");
const statePath = (agentId: string) =>
  path.join(updateDir(), createHash("sha256").update(agentId).digest("hex") + ".json");
export const apkPath = (id: string) => path.join(updateDir(), id + ".apk");
const busy = (s: AssistantUpdate) => ["queued", "downloading", "installing"].includes(s.status);

function save(agentId: string, update: StoredUpdate) {
  const target = statePath(agentId);
  const tmp = target + "." + randomUUID() + ".tmp";
  update.updatedAt = new Date().toISOString();
  try {
    fs.writeFileSync(tmp, JSON.stringify(update), { flag: "wx", mode: 0o600 });
    fs.renameSync(tmp, target);
  } finally {
    fs.rmSync(tmp, { force: true });
  }
  if (!busy(update) || update.status === "installing") {
    try { fs.rmSync(apkPath(update.id), { force: true }); }
    catch { console.warn("[assistant-update] 临时安装包清理失败", update.id); }
  }
  notifyAgentGateway("agent");
}

function read(agentId: string): StoredUpdate | null {
  let update: StoredUpdate;
  try {
    update = JSON.parse(fs.readFileSync(statePath(agentId), "utf8"));
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw error;
  }
  if (busy(update) && Date.now() >= update.expires) {
    const installing = update.status === "installing";
    update.status = installing ? "unknown" : "failed";
    update.message = installing ? "安装结果未回传，请在 S50 上核实版本。" : "等待 Agent 领取或下载超时，未安装。";
    save(agentId, update);
  }
  return update;
}

export function lastUpdate(agentId: string): AssistantUpdate | null {
  const update = read(agentId);
  if (!update) return null;
  const { id, name, size, updatedAt, status, message, s50Ip } = update;
  return { id, name, size, updatedAt, status, message, s50Ip };
}

export function clearUpdate(agentId: string) {
  fs.rmSync(statePath(agentId), { force: true });
}

export function pendingUpdate(agentId: string) {
  const update = read(agentId);
  return update && busy(update) ? update : null;
}

export function queueUpdate(agentId: string, data: Pick<StoredUpdate, "id" | "name" | "size" | "sha256" | "connectionId" | "s50Ip">) {
  if (pendingUpdate(agentId)) return null;
  save(agentId, {
    ...data, status: "queued", updatedAt: "", message: "等待笔记本领取", expires: Date.now() + 60_000,
  });
  return lastUpdate(agentId);
}

export function claimUpdate(agentId: string, connectionId: string, id: string) {
  const update = pendingUpdate(agentId);
  if (!update || update.id !== id || update.connectionId !== connectionId || update.status !== "queued") return null;
  update.claimId = randomUUID();
  update.status = "downloading";
  update.message = "笔记本正在下载并校验安装包";
  update.expires = Date.now() + 300_000;
  save(agentId, update);
  return { id, claimId: update.claimId, sha256: update.sha256, size: update.size, s50Ip: update.s50Ip };
}

function downloadState(agentId: string, connectionId: string, id: string, claim: string) {
  const update = pendingUpdate(agentId);
  return update && update.status === "downloading" && update.connectionId === connectionId &&
    update.id === id && update.claimId && update.claimId === claim ? update : null;
}

export function updateDownload(agentId: string, connectionId: string, id: string, claim: string) {
  const update = downloadState(agentId, connectionId, id, claim);
  return update ? apkPath(update.id) : null;
}

export function startInstall(agentId: string, connectionId: string, id: string, claim: string, s50Ip: string | null) {
  const update = downloadState(agentId, connectionId, id, claim);
  if (!update || update.s50Ip !== s50Ip) return false;
  update.status = "installing";
  update.message = "正在通过 ADB 覆盖安装语音助手";
  update.expires = Date.now() + 210_000;
  save(agentId, update);
  return true;
}

export function finishUpdate(agentId: string, id: string, claim: string, status: unknown, message: unknown) {
  const update = read(agentId);
  if (!update || update.id !== id || !update.claimId || update.claimId !== claim ||
      (status !== "completed" && status !== "failed" && status !== "unknown") ||
      typeof message !== "string" || !message.trim() || message.length > 400) return false;
  // A result may arrive over a new connection after installation. Never reissue the install.
  if (update.status === "completed" || update.status === "failed") return update.status === status;
  if (update.status === "queued" || (update.status === "downloading" && status !== "failed")) return false;
  update.status = status;
  update.message = message.trim();
  save(agentId, update);
  return true;
}

export function interruptUpdate(agentId: string, connectionId: string) {
  const update = pendingUpdate(agentId);
  if (!update || update.connectionId !== connectionId || update.status === "installing") return;
  update.status = "failed";
  update.message = "Agent 连接中断，未安装。请重新上传。";
  save(agentId, update);
}
