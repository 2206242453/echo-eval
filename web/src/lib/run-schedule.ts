import { beijingIsoTimestamp, parseBeijingTimestamp } from "./beijing-time";

export const startGraceMinutes = 15;

// The browser's datetime-local control and the server both use Beijing wall time.
export function nextBeijingStart(hour: 3 | 4, now = Date.now()): string {
  const day = beijingIsoTimestamp(new Date(now)).slice(0, 10);
  const start = parseBeijingTimestamp(`${day}T0${hour}:00`);
  return beijingIsoTimestamp(new Date(start > now ? start : start + 86400000)).slice(0, 16);
}

export function parseScheduledStart(input: unknown, now = Date.now()): string {
  const time = typeof input === "string" ? parseBeijingTimestamp(input) : NaN;
  if (!Number.isFinite(time) || beijingIsoTimestamp(new Date(time)).slice(0, 16) !== input) {
    throw new Error("请选择有效的预约日期和时间（北京时间）");
  }
  if (time <= now) throw new Error("预约时间必须晚于当前北京时间");
  return beijingIsoTimestamp(new Date(time));
}

export function startWindow(at: string | undefined, now = Date.now()) {
  const start = parseBeijingTimestamp(at);
  if (!Number.isFinite(start) || now >= start + startGraceMinutes * 60_000) return "expired";
  return now < start ? "waiting" : "due";
}
