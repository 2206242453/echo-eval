import type { CloudSecperfEvidence, SecPerfRawLogs } from "./secperf-cloud-types";

export type AgentTaskStatus = "queued" | "running" | "succeeded" | "interrupted" | "error" | "cancelled";
export type AgentStepVerdict = "passed" | "failed";

export type AgentTaskSelection =
  | { scope: "app"; app: string }
  | { scope: "home" | "settings" };

export const AGENT_GOAL_MAX_LENGTH = 500;
export const AGENT_RECENT_HISTORY_LIMIT = 5;

export type AgentTaskOptions = { useTextInterface: boolean; goal: string };

export type AgentCandidate = {
  target: string;
  action: "click" | "scroll" | "reveal" | "media" | "search";
  utterance: string;
  expected: string;
  direction?: string;
  blockedReason?: string;
  candidateId?: string;
  goalRole?: "target" | "explore";
};

export type AgentCoverage = {
  discovered: number;
  executed: number;
  passed: number;
  failed: number;
  inconclusive: number;
  skipped: number;
};

export type AgentEvent = {
  type: "entry" | "discovery" | "queue" | "model" | "screenshot" | "step" | "dispatch" | "verification_prep" | "verification" | "step_error" | "secperf" | "result";
  at: string;
  step?: number;
  utterance?: string;
  expected?: string;
  target?: string;
  candidateId?: string;
  goalRole?: "target" | "explore";
  viewChange?: "same" | "page" | "content" | "unknown";
  page?: string;
  view?: string;
  remaining?: number;
  tested?: number;
  deferred?: number;
  nextTarget?: string;
  image?: string;
  attempt?: number;
  final?: boolean;
  stage?: "ready" | "discovery" | "verification";
  state?: "started" | "retrying" | "finished" | "failed";
  elapsedMs?: number;
  reason?: string;
  phase?: "initial" | "restore" | "before";
  candidates?: AgentCandidate[];
  warnings?: string[];
  coverage?: AgentCoverage;
  cloud?: CloudSecperfEvidence | null;
  local_logs?: SecPerfRawLogs;
  error?: string;
  outcome?: "passed" | "failed" | "inconclusive" | Exclude<AgentTaskStatus, "queued" | "running">;
};

export type AgentTaskSummary = AgentTaskOptions & {
  id: string;
  task: string;
  selection?: AgentTaskSelection;
  status: AgentTaskStatus;
  startedAt: string;
  finishedAt?: string;
  agentId?: string;
  reason?: string;
};

export type AgentTaskView = AgentTaskSummary & {
  events: AgentEvent[];
  stopRequested?: boolean;
  manualVerdicts?: Record<number, AgentStepVerdict>;
};

export function isFinalAgentVerification(event: AgentEvent | undefined): boolean {
  return event?.type === "verification" &&
    (event.outcome === "passed" || (event.final ?? (event.attempt === 4)));
}

export type AgentTaskHistoryPage = {
  items: AgentTaskSummary[];
  page: number;
  pageSize: number;
  total: number;
  totalPages: number;
};
