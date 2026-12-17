import { safeTimingFields } from "./dialogue-original";
import { formatBeijingTime, parseBeijingTimestamp } from "./beijing-time";

const names = new Map([
  ["WAKE_REQUESTED", "APP 收到唤醒请求"], ["WAKE_ACCEPTED", "APP 接受唤醒请求"],
  ["AUDIO_FIRST_SENT", "发出第一包用户音频"], ["ASR_FIRST_TEXT", "识别首字"],
  ["ASR_TEXT", "首次识别文本"], ["ASR_FINAL", "识别终稿"],
  ["TTS_TEXT", "回复字幕"], ["TTS_FIRST_AUDIO", "收到第一包回复音频"],
  ["TTS_FIRST_OUTPUT", "播放器开始输出声音"], ["INTERRUPT_REQUESTED", "请求打断"],
  ["INTERRUPT_STOPPED", "播放器停止输出"],
]);

const endings = new Map([
  ["follow_up_ready", "进入追问窗口"], ["local_playback_drained", "本地播放结束"],
  ["unlinked_playback_drained", "本地播放结束，采集时未确认归属"],
  ["interrupted_reply_ready", "回复被打断"], ["no_progress_timeout", "等待进展超时"],
  ["no_audible_reply_timeout", "等待可听回复超时"],
]);

type Fields = Record<string, unknown>;
export type LogMeta = {
  user_id?: string; userId?: string; wake_event?: Fields; mic_start_device_bounds_ms?: number[]; voice_metrics?: { question_tail_ms?: number; question_onset_ms?: number };
  recording_end_reason?: string; session_close?: { status?: string }; question_playback_completed?: boolean;
};
function id(value: unknown) {
  return typeof value === "string" && /^[\w.:-]{1,96}$/.test(value) ? value : "";
}
function isInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value);
}

// Match voice_clock.device_event_ms. Log delivery can be much later than the event.
function eventTime(e: Fields) {
  const time = parseBeijingTimestamp(typeof e.time === "string" ? e.time : null);
  if (isInteger(e.clock_offset_ms)) return time + e.clock_offset_ms;
  if (e.version === 2 && e.time_basis === "monotonic_anchor" && typeof e.emitted_time === "string"
      && Math.abs(parseBeijingTimestamp(e.emitted_time) - time) >= 60000) return NaN;
  return time;
}

// dialogue_qa.segments uses Python round(), including at half-millisecond midpoints.
function offsetMs(delta: number) {
  if (!Number.isFinite(delta)) return undefined;
  const lower = Math.floor(delta);
  return delta - lower === 0.5 && lower % 2 === 0 ? lower : Math.round(delta);
}

function micTime(meta: LogMeta, point?: number) {
  const bounds = meta.mic_start_device_bounds_ms;

  if (!Array.isArray(bounds) || bounds.length !== 2 || !bounds.every(isInteger)
      || bounds[1] < bounds[0] || bounds[1] - bounds[0] > 1000
      || !meta.question_playback_completed || !isInteger(point) || point < 0) return NaN;
  return (bounds[0] + bounds[1]) / 2 + point;
}

type LogRow = { time: string; delta?: number; code: string; seq?: number; title: string; text?: string; detail: string; warning: boolean };
export type KeyLog = {
  user: string; start: string; finish: string; originals: string[];
  request: string; session: string; rows: LogRow[]; omitted: number; end: string;
};

function userId(value: unknown) {
  return isInteger(value) ? String(value) : id(value);
}
export function keyLog(events: unknown[], meta: LogMeta, turn: number, owners: Map<string, number>, lines = new Map<number, string>()): KeyLog {
  const wake = meta.wake_event ?? {};
  const requests = new Set([id(wake.request_id)].filter(Boolean));
  const users = new Set([meta.user_id,meta.userId,wake.user_id,wake.userId].map(userId).filter(Boolean));
  const onset = micTime(meta, meta.voice_metrics?.question_onset_ms);
  const tail = micTime(meta, meta.voice_metrics?.question_tail_ms);
  const originals: string[] = [];
  const finals = new Map<string,number>();
  const rows: LogRow[] = [];
  const seen = new Set<number>();
  const firstText = new Set<string>();
  const captions = new Map<string, {key: string; parts: Map<number,string>; index: number}>();
  const sessions = new Set<string>();
  for (const raw of events) {
    if (!raw || typeof raw !== "object") continue;
    const e = raw as Fields;
    const code = id(e.event);
    const title = names.get(code);
    if (!title || ["request_id","run","generation","session_id"].some(
      k => wake[k] != null && e[k] != null && wake[k] !== e[k])) continue;
    const seq = isInteger(e.record_seq) ? e.record_seq : undefined;
    if (seq !== undefined) {
      if (seen.has(seq)) continue;
      seen.add(seq);
    }
    if (seq !== undefined && lines.has(seq)) originals.push(lines.get(seq)!);
    const user = userId(e.user_id) || userId(e.userId);
    if (user) users.add(user);
    if (id(e.request_id)) requests.add(id(e.request_id));
    const session = id(e.session_id);
    if (session) sessions.add(session);
    const utterance = isInteger(e.utterance) ? e.utterance : undefined;
    const turnId = id(e.turn);
    const scope = [id(e.run), id(e.request_id), session, utterance].join("/");
    const owner = owners.get(scope);
    if (session && utterance !== undefined && code.startsWith("ASR_") && !owner) owners.set(scope, turn);
    const info: string[] = [];
    const content = typeof e.text === "string" && safeTimingFields(e) ? e.text : "";
    let text = code.startsWith("ASR_") ? content : "";
    const duration = typeof e.latency_ms === "number" && e.status === "measured" ? Math.round(e.latency_ms) : null;
    if (code === "WAKE_ACCEPTED" && duration !== null) info.push("唤醒耗时 " + duration + " ms");
    if ((code === "AUDIO_FIRST_SENT" || code === "TTS_FIRST_AUDIO") && isInteger(e.payload_bytes)) info.push(e.payload_bytes + " 字节");
    if (code === "ASR_FIRST_TEXT" || code === "ASR_TEXT") {
      const key = scope + "/" + turnId;
      if (firstText.has(key)) continue;
      firstText.add(key);
    }
    if (code.startsWith("ASR_") && turnId) info.push(turnId);
    if (code === "ASR_FINAL") {
      if (e.text === "") info.push("空终稿");
      if (turnId && seq !== undefined && !e.suppressed && !e.gap) finals.set(session + "/" + turnId, seq);
    }
    if (code === "TTS_FIRST_OUTPUT") {
      const ref = finals.get(session + "/" + id(e.request_turn));
      if (ref !== undefined) info.push("对应识别终稿 #" + ref);
      info.push(id(e.request_turn) || "缺少 request_turn，无法直接关联问句");
      if (isInteger(e.output_epoch)) info.push("epoch " + e.output_epoch);
    }
    if (code.startsWith("INTERRUPT_")) {
      if (isInteger(e.interrupt_sequence)) info.push("序号 " + e.interrupt_sequence);
      if (e.origin === "cloud_playback_stop") info.push("云端要求停止播报");
      if (code === "INTERRUPT_STOPPED" && duration !== null) info.push("停止耗时 " + duration + " ms");
      if (e.confirmed === false) info.push("未确认");
    }
    if (code === "TTS_TEXT") {
      // Summarize one subtitle stream by its latest observed revision, in capture order.
      const stream = scope + "/" + turnId;
      const key = [id(e.revision), isInteger(e.text_id) ? e.text_id : id(e.text_id), e.complete === true].join("/");
      const prev = captions.get(stream);
      const parts = prev?.key === key ? prev.parts : new Map<number,string>();
      const count = isInteger(e.parts) && e.parts > 0 ? e.parts : 1;
      const part = isInteger(e.part) ? e.part : 1;
      if (part > 0 && part <= count) parts.set(part,content);
      if (parts.size === count) text = [...parts].sort(([a],[b])=>a-b).map(([,s])=>s).join("");
      else info.push("分片不全");
      captions.set(stream, { key, parts, index: rows.length });
      if (owner && owner !== turn) info.push("第 " + owner + " 轮延迟字幕");
      info.push(e.complete === true ? "终稿" : "非终稿");
      if (isInteger(e.parts) && e.parts > 1) info.push(parts.size + "/" + e.parts + " 片");
      if (turnId) info.push(turnId);
    }
    if (e.interrupted === true) info.push("带打断标记");
    if (e.suppressed === true) info.push("已抑制");
    if (e.gap === true) info.push("有缺口");
    const at = eventTime(e);
    const delta = offsetMs(at - tail);
    const warning = e.gap === true || e.interrupted === true || e.confirmed === false ||
      (code === "TTS_FIRST_OUTPUT" && !id(e.request_turn)) ||
      (["ASR_FINAL", "TTS_FIRST_OUTPUT"].includes(code) && delta !== undefined && delta < 0);
    rows.push({code, seq, title, time: formatBeijingTime(at, {milliseconds:true}), delta, warning, text, detail: info.join(" · ")});
  }
  const latest = new Set([...captions.values()].map(c => c.index));
  const selected = rows.filter((r,i) => r.code !== "TTS_TEXT" || latest.has(i));
  const end = [endings.get(meta.recording_end_reason ?? ""), meta.session_close?.status === "CLOSED" && "会话已关闭"]
    .filter(Boolean).join(" · ");
  return { user: [...users].join(", "), request: [...requests].join(", "), originals,
    start: formatBeijingTime(onset, {milliseconds:true}), finish: formatBeijingTime(tail, {milliseconds:true}),
    session: [...sessions].slice(0, 3).join(", "), end,
    omitted: Math.max(0, selected.length - 30),
    rows: selected.length <= 30 ? selected : [...selected.slice(0, 15), ...selected.slice(-15)] };
}
