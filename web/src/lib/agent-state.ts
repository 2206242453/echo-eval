import fs from "node:fs";
import { isIP } from "node:net";
import path from "node:path";
import { listCloudAgents, validAgentId, type CloudAgentDevice, type CloudAgentRegistration } from "./cloud-agent-config";
import { webDataRoot } from "./paths";
import { liveBusy } from "./live-session";

export type AgentState = {
  agentId: string;
  onlineAt: string;
  deviceOk: boolean;
  envCheckSupported?: boolean;
  assistantUpdateSupported?: boolean;
  liveExperience?: boolean;
  agentTask?: boolean;
  agentTaskCoverage?: boolean;
  voiceprintBatch?: boolean;
  agentTaskOptions?: boolean;
  wakeCheckControl?: boolean;
  s50Ip?: string | null;
  detail: string;
  connectionId?: string;
};

type StoredAgentState = AgentState & { disconnected?: boolean; disconnectedAt?: string };
type AgentStateUpdate = Pick<AgentState, "agentId" | "onlineAt" | "connectionId"> &
  Partial<Pick<AgentState, "deviceOk" | "envCheckSupported" | "assistantUpdateSupported" | "liveExperience" | "agentTask" | "agentTaskCoverage" | "agentTaskOptions" | "voiceprintBatch" | "wakeCheckControl" | "s50Ip" | "detail">>;
type DeviceWithCapabilities = CloudAgentDevice & { agentTask: boolean };
const statePath = () => path.join(webDataRoot(), "agent.json");
const heartbeatTimeoutMs = 60_000;

function validS50Ip(value: unknown): value is string {
  return typeof value === "string" && value.length <= 64 && isIP(value) !== 0;
}

export function reportedS50Ip(value: unknown): string | null | undefined {
  return value === undefined || validS50Ip(value) ? value : null;
}

function isState(value: unknown): value is StoredAgentState {
  if (!value || typeof value !== "object") return false;
  const state = value as Partial<StoredAgentState>;
  return validAgentId(state.agentId) && typeof state.onlineAt === "string" && Number.isFinite(Date.parse(state.onlineAt)) &&
    typeof state.deviceOk === "boolean" && typeof state.detail === "string" &&
    (state.envCheckSupported === undefined || typeof state.envCheckSupported === "boolean") &&
    (state.assistantUpdateSupported === undefined || typeof state.assistantUpdateSupported === "boolean") &&
    (state.liveExperience === undefined || typeof state.liveExperience === "boolean") &&
    (state.agentTask === undefined || typeof state.agentTask === "boolean") &&
    (state.agentTaskCoverage === undefined || typeof state.agentTaskCoverage === "boolean") &&
    (state.voiceprintBatch === undefined || typeof state.voiceprintBatch === "boolean") &&
    (state.wakeCheckControl === undefined || typeof state.wakeCheckControl === "boolean") &&
    (state.s50Ip === undefined || state.s50Ip === null || validS50Ip(state.s50Ip)) &&
    (state.connectionId === undefined || typeof state.connectionId === "string") &&
    (state.disconnected === undefined || typeof state.disconnected === "boolean");
}

function readStates(): Map<string, StoredAgentState> {
  try {
    const saved = JSON.parse(fs.readFileSync(statePath(), "utf8"));
    const entries: unknown[] = saved?.version === 1 && Array.isArray(saved.states) ? saved.states : [saved];
    return new Map(entries.filter(isState).map((state) => [state.agentId, state]));
  } catch {
    return new Map();
  }
}

function writeStates(states: Map<string, StoredAgentState>) {
  const target = statePath();
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(`${target}.tmp`, JSON.stringify({ version: 1, states: [...states.values()] }), { mode: 0o600 });
  fs.renameSync(`${target}.tmp`, target);
}

export function connectAgentState(state: AgentState & { connectionId: string }) {
  const states = readStates();
  states.set(state.agentId, state);
  writeStates(states);
}

export function updateAgentState(state: AgentStateUpdate): boolean {
  const states = readStates();
  const previous = states.get(state.agentId);
  if (state.connectionId) {
    if (previous?.connectionId !== state.connectionId || previous.disconnected) return false;
  } else if (previous?.connectionId && !previous.disconnected) {
    return false;
  }
  const deviceOk = state.deviceOk ?? previous?.deviceOk ?? false;
  const previousIp = previous && Date.parse(state.onlineAt) - Date.parse(previous.onlineAt) < heartbeatTimeoutMs
    ? previous.s50Ip
    : null;
  const s50Ip = deviceOk ? (state.s50Ip === undefined ? previousIp ?? null : state.s50Ip) : null;
  states.set(state.agentId, {
    ...state, deviceOk, s50Ip, detail: state.detail ?? previous?.detail ?? "",
    envCheckSupported: state.envCheckSupported ?? previous?.envCheckSupported,
    assistantUpdateSupported: state.assistantUpdateSupported ?? previous?.assistantUpdateSupported,
    liveExperience: state.liveExperience ?? previous?.liveExperience,
    agentTask: state.agentTask ?? previous?.agentTask,
    agentTaskCoverage: state.agentTaskCoverage ?? previous?.agentTaskCoverage,
    voiceprintBatch: state.voiceprintBatch ?? previous?.voiceprintBatch,
    agentTaskOptions: state.agentTaskOptions ?? previous?.agentTaskOptions,
    wakeCheckControl: state.wakeCheckControl ?? previous?.wakeCheckControl,
  });
  writeStates(states);
  return true;
}

export function disconnectAgentState(agentId: string, connectionId: string) {
  const states = readStates();
  const current = states.get(agentId);
  if (current?.connectionId !== connectionId || current.disconnected) return;
  states.set(agentId, { ...current, s50Ip: null, envCheckSupported: false, disconnected: true, disconnectedAt: new Date().toISOString() });
  writeStates(states);
}

export function agentOfflineSince(agentId: string, claimedAt: string): number | null {
  const state = readStates().get(agentId);
  const claimed = Date.parse(claimedAt);
  if (!state) return claimed;
  if (state.disconnected) return Math.max(claimed, Date.parse(state.disconnectedAt || state.onlineAt));
  const lastSeen = Date.parse(state.onlineAt);
  const serverId = process.env.ECHO_EVAL_AGENT_SERVER_ID;
  if (serverId && !state.connectionId?.startsWith(serverId + ":")) return Math.max(claimed, lastSeen);
  return Date.now() - lastSeen >= heartbeatTimeoutMs ? Math.max(claimed, lastSeen + heartbeatTimeoutMs) : null;
}

function registeredState(agent: CloudAgentRegistration, state?: StoredAgentState): StoredAgentState | undefined {
  if (!state || (agent.createdAt && Date.parse(state.onlineAt) < Date.parse(agent.createdAt))) return undefined;
  return state;
}

function isOnline(agent: CloudAgentRegistration, state?: StoredAgentState): boolean {
  const serverId = process.env.ECHO_EVAL_AGENT_SERVER_ID;
  if (!agent.enabled || !state?.connectionId || state.disconnected ||
      (serverId && !state.connectionId.startsWith(`${serverId}:`))) return false;
  const lastSeen = Date.parse(state.onlineAt);
  return Date.now() - lastSeen < heartbeatTimeoutMs &&
    (!agent.authorizationChangedAt || lastSeen > Date.parse(agent.authorizationChangedAt));
}

function toDevice(agent: CloudAgentRegistration, previous?: StoredAgentState): DeviceWithCapabilities {
  const state = registeredState(agent, previous);
  const online = isOnline(agent, state);
  return {
    agentId: agent.agentId,
    name: agent.name,
    enabled: agent.enabled,
    createdAt: agent.createdAt,
    updatedAt: agent.updatedAt,
    online,
    deviceOk: state?.deviceOk ?? null,
    envCheckSupported: online && state?.envCheckSupported === true,
    assistantUpdateSupported: online && state?.assistantUpdateSupported === true,
    liveExperience: online && state?.liveExperience === true,
    liveBusy: liveBusy(agent.agentId),
    agentTask: online && state?.agentTask === true,
    agentTaskCoverage: online && state?.agentTask === true && state.agentTaskCoverage === true,
    voiceprintBatch: online && state?.voiceprintBatch === true,
    agentTaskOptions: online && state?.agentTaskOptions === true,
    wakeCheckControl: online && state?.wakeCheckControl === true,
    s50Ip: online && state?.deviceOk ? state.s50Ip ?? null : null,
    lastSeenAt: state?.onlineAt ?? null,
    detail: state?.detail ?? "",
  };
}

export function cloudAgentDevice(agent: CloudAgentRegistration): DeviceWithCapabilities {
  return toDevice(agent, readStates().get(agent.agentId));
}

export function listCloudAgentDevices(): DeviceWithCapabilities[] {
  const states = readStates();
  return listCloudAgents().map((agent) => toDevice(agent, states.get(agent.agentId)));
}

export function selectReadyCloudAgent(
  agentId?: string,
  { agentTask = false, agentTaskCoverage = false, agentTaskOptions = false, voiceprintBatch = false, wakeCheckControl = false } = {},
): string {
  const online = listCloudAgentDevices().filter((agent) => agent.enabled && agent.online && agent.deviceOk);
  const connected = online.filter((agent) => !agent.liveBusy);
  if (agentId ? liveBusy(agentId) : online.length > 0 && !connected.length) {
    throw new Error("现场设备正在实时体验，请结束体验后再启动任务");
  }
  const ready = connected.filter((agent) =>
    (!voiceprintBatch || agent.voiceprintBatch) &&
    (!agentTask || agent.agentTask) && (!agentTaskCoverage || agent.agentTaskCoverage) &&
    (!wakeCheckControl || agent.wakeCheckControl) && (!agentTaskOptions || agent.agentTaskOptions),
  );
  if (agentId) {
    if (ready.some((agent) => agent.agentId === agentId)) return agentId;
    if (voiceprintBatch && connected.some((agent) => agent.agentId === agentId && !agent.voiceprintBatch)) {
      throw new Error("请更新现场 Agent 并准备声纹注册音频");
    }
    if (wakeCheckControl && connected.some((agent) => agent.agentId === agentId)) {
      throw new Error("选定的现场 Agent 不支持所选唤醒确认方式，请更新 Agent");
    }
    if ((agentTask || agentTaskCoverage) && connected.some((agent) => agent.agentId === agentId)) {
      throw new Error("选定的现场 Agent 不支持任务式评测，请更新 Agent");
    }
    throw new Error("选定的现场 Agent 不在线或未连接 S50，请检查设备后重试");
  }
  if (ready.length === 1) return ready[0].agentId;
  if (ready.length > 1) throw new Error("有多个可用的现场 Agent，请选择要执行任务的设备");
  if (wakeCheckControl && connected.length) throw new Error("在线的现场 Agent 不支持所选唤醒确认方式，请更新 Agent");
  if ((agentTask || agentTaskCoverage) && connected.length) throw new Error("在线的现场 Agent 暂不支持任务式评测，请更新 Agent");
  throw new Error("没有在线且已连接 S50 的现场 Agent");
}

export function getAgentState(agentId?: string): AgentState | null {
  const states = readStates();
  const online: AgentState[] = [];
  for (const agent of listCloudAgents()) {
    if (agentId && agent.agentId !== agentId) continue;
    const state = registeredState(agent, states.get(agent.agentId));
    if (state && isOnline(agent, state)) online.push(state);
  }
  return online.sort((a, b) => Number(b.deviceOk) - Number(a.deviceOk) || b.onlineAt.localeCompare(a.onlineAt))[0] ?? null;
}
