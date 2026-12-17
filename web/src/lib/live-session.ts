import { EventEmitter } from "node:events";

// The Next route bundles and the custom WS server share the process, but not
// necessarily the same module cache. Keep reservations synchronous with job claims.
type LiveAssignment = { id: string; token: string };
type Command =
  | { op: "reserve"; agentId: string; connectionId: string; wakeDir: string }
  | { op: "release"; id: string; token: string }
  | { op: "busy"; agentId: string }
  | { op: "assignment"; agentId: string; connectionId: string }
  | { op: "offline"; agentId: string; connectionId: string };

function liveCommand<T>(command: Command): T | undefined {
  let result: T | undefined;
  EventEmitter.prototype.emit.call(process, "echo-eval-live-command", command, (value: T) => { result = value; });
  return result;
}

export function reserveLive(agentId: string, connectionId: string, wakeDir: string) {
  return liveCommand<LiveAssignment | { error: string }>({ op: "reserve", agentId, connectionId, wakeDir });
}

export function releaseLive(id: string, token: string) {
  return liveCommand<boolean>({ op: "release", id, token }) === true;
}

export function liveBusy(agentId: string) {
  return liveCommand<boolean>({ op: "busy", agentId }) === true;
}

export function liveAssignment(agentId: string, connectionId: string) {
  return liveCommand<LiveAssignment>({ op: "assignment", agentId, connectionId });
}

export function endDeviceLive(agentId: string, connectionId: string) {
  liveCommand({ op: "offline", agentId, connectionId });
}
