import type { KeyLog } from "./dialogue-key-log";

type Row = KeyLog["rows"][number];
type Entry = { time: string; marker: string; row?: undefined } | { time: string; row: Row; marker?: undefined };

// The server supplies fixed-width Beijing timestamps. Keep untimed APP lines out
// of the recording interval, and never reorder the original log attachment.
export function dialogueTimeline(log: KeyLog) {
  const timed: Entry[] = [];
  const untimed: Row[] = [];
  const start = log.start !== "—" && (log.finish === "—" || log.start <= log.finish) ? log.start : "";
  if (start) timed.push({ time: start, marker: "用户开始提问" });
  if (log.finish !== "—") timed.push({ time: log.finish, marker: "用户说完" });
  for (const row of log.rows) {
    if (row.time === "—") untimed.push(row);
    else timed.push({ time: row.time, row });
  }
  timed.sort((a, b) => a.time < b.time ? -1 : a.time > b.time ? 1 : 0);
  return { timed, untimed };
}

export function timingNote(row: Row, start: string) {
  const playback = row.code === "TTS_FIRST_OUTPUT";
  if ((!playback && row.code !== "ASR_FINAL") || row.delta === undefined) return "";
  const seconds = (Math.abs(row.delta) / 1000).toFixed(3);
  const action = playback ? "开始播放" : "生成终稿";
  if (row.delta === 0) return "用户说完时" + action;
  if (row.delta > 0) return "用户说完 " + seconds + " 秒后" + action;
  if (start !== "—" && row.time < start) return "用户提问前已" + action;
  return "距用户说完还有 " + seconds + " 秒";
}
