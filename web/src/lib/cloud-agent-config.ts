import { createHash, randomBytes, timingSafeEqual } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { notifyAgentGateway } from "./agent-bridge";
import { cloudMode } from "./cloud-mode";
import { webDataRoot } from "./paths";
import type { AssistantUpdate } from "./assistant-update";

export type CloudAgentRegistration = {
  agentId: string;
  name: string;
  enabled: boolean;
  createdAt?: string;
  updatedAt?: string;
  authorizationChangedAt?: string;
};

export type CloudAgentDevice = Omit<CloudAgentRegistration, "authorizationChangedAt"> & {
  online: boolean;
  deviceOk: boolean | null;
  envCheckSupported: boolean;
  assistantUpdateSupported?: boolean;
  assistantUpdate?: AssistantUpdate | null;
  liveExperience?: boolean;
  liveBusy?: boolean;
  agentTask?: boolean;
  agentTaskCoverage?: boolean;
  voiceprintBatch?: boolean;
  agentTaskOptions?: boolean;
  wakeCheckControl?: boolean;
  s50Ip: string | null;
  lastSeenAt: string | null;
  detail: string;
};

type StoredAgent = CloudAgentRegistration & { tokenHash: string };
type AgentChanges = { name?: string; enabled?: boolean; rotateToken?: true };

const agentIdPattern = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/;
const tokenHashPattern = /^[0-9a-f]{64}$/;
const settingsPath = () => path.join(webDataRoot(), "agent-config.json");
const hashToken = (token: string) => createHash("sha256").update(token).digest();

export const validAgentId = (value: unknown): value is string => typeof value === "string" && agentIdPattern.test(value);
export const validAgentName = (value: unknown): value is string => typeof value === "string" && value.length > 0 && value.length <= 80;

function isTimestamp(value: unknown): value is string {
  return typeof value === "string" && Number.isFinite(Date.parse(value));
}

function isTokenHash(value: unknown): value is string {
  return typeof value === "string" && tokenHashPattern.test(value);
}

function isStoredAgent(value: unknown): value is StoredAgent {
  if (!value || typeof value !== "object") return false;
  const agent = value as Partial<StoredAgent>;
  return validAgentId(agent.agentId) && validAgentName(agent.name) && typeof agent.enabled === "boolean" &&
    isTokenHash(agent.tokenHash) && (agent.createdAt === undefined || isTimestamp(agent.createdAt)) &&
    (agent.updatedAt === undefined || isTimestamp(agent.updatedAt)) &&
    (agent.authorizationChangedAt === undefined || isTimestamp(agent.authorizationChangedAt));
}

function readRegistry(): StoredAgent[] {
  try {
    const saved = JSON.parse(fs.readFileSync(settingsPath(), "utf8"));
    if (saved?.version === 1 && Array.isArray(saved.agents) && saved.agents.every(isStoredAgent) &&
        new Set(saved.agents.map((agent: StoredAgent) => agent.agentId)).size === saved.agents.length) {
      return saved.agents;
    }
    if (validAgentId(saved?.agentId) && isTokenHash(saved.tokenHash) && isTimestamp(saved.updatedAt)) {
      return [{ agentId: saved.agentId, name: saved.agentId, enabled: true, tokenHash: saved.tokenHash,
        createdAt: saved.updatedAt, updatedAt: saved.updatedAt, authorizationChangedAt: saved.updatedAt }];
    }
    throw new Error("Invalid Agent configuration");
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code !== "ENOENT") throw err;
  }

  const agentId = process.env.ECHO_EVAL_AGENT_ID || "s50-site";
  const token = process.env.ECHO_EVAL_AGENT_TOKEN || "";
  return token.length >= 32 && validAgentId(agentId)
    ? [{ agentId, name: agentId, enabled: true, tokenHash: hashToken(token).toString("hex") }]
    : [];
}

function writeRegistry(agents: StoredAgent[]) {
  const file = settingsPath();
  const temporary = `${file}.${randomBytes(8).toString("hex")}.tmp`;
  fs.mkdirSync(path.dirname(file), { recursive: true });
  try {
    fs.writeFileSync(temporary, JSON.stringify({ version: 1, agents }), { flag: "wx", mode: 0o600 });
    fs.renameSync(temporary, file);
  } finally {
    fs.rmSync(temporary, { force: true });
  }
  notifyAgentGateway("agent");
}

function registration({ agentId, name, enabled, createdAt, updatedAt, authorizationChangedAt }: StoredAgent): CloudAgentRegistration {
  return { agentId, name, enabled, createdAt, updatedAt, authorizationChangedAt };
}

export function listCloudAgents(): CloudAgentRegistration[] {
  return readRegistry().map(registration);
}

export function getCloudAgent(agentId: string): CloudAgentRegistration | null {
  const agent = readRegistry().find((entry) => entry.agentId === agentId);
  return agent ? registration(agent) : null;
}

export function createCloudAgent(agentId: string, name: string): { item: CloudAgentRegistration; token: string } | null {
  const agents = readRegistry();
  if (agents.some((agent) => agent.agentId === agentId)) return null;
  const token = randomBytes(32).toString("base64url");
  const now = new Date().toISOString();
  const agent = { agentId, name, enabled: true, createdAt: now, updatedAt: now, tokenHash: hashToken(token).toString("hex") };
  writeRegistry([...agents, agent]);
  return { item: registration(agent), token };
}

export function updateCloudAgent(agentId: string, changes: AgentChanges): { item: CloudAgentRegistration; token?: string } | null {
  const agents = readRegistry();
  const index = agents.findIndex((agent) => agent.agentId === agentId);
  if (index < 0) return null;
  const previous = agents[index];
  const token = changes.rotateToken ? randomBytes(32).toString("base64url") : undefined;
  const now = new Date().toISOString();
  const agent = {
    ...previous,
    name: changes.name ?? previous.name,
    enabled: changes.enabled ?? previous.enabled,
    updatedAt: now,
    authorizationChangedAt: token || changes.enabled === false ? now : previous.authorizationChangedAt,
    tokenHash: token ? hashToken(token).toString("hex") : previous.tokenHash,
  };
  agents[index] = agent;
  writeRegistry(agents);
  return { item: registration(agent), token };
}

export function deleteCloudAgent(agentId: string): boolean {
  const agents = readRegistry();
  const retained = agents.filter((agent) => agent.agentId !== agentId);
  if (agents.length === retained.length) return false;
  writeRegistry(retained);
  return true;
}

export function authenticateAgentBearer(req: Request): string | null {
  const header = req.headers.get("authorization") || "";
  if (!cloudMode() || !header.startsWith("Bearer ")) return null;
  const hash = hashToken(header.slice(7));
  const agent = readRegistry().find((entry) => entry.enabled && timingSafeEqual(Buffer.from(entry.tokenHash, "hex"), hash));
  return agent?.agentId ?? null;
}
