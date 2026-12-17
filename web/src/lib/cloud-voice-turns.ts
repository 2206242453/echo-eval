import fs from "node:fs";
import path from "node:path";
import { voiceCaseDir } from "./cloud-voice-reports";
import { readOriginal } from "./dialogue-original";
import { keyLog, type LogMeta } from "./dialogue-key-log";
import { voiceReportRows } from "./voice-report-csv";

export const turnMetricNames = ["ASR 字符准确率", "ASR 首字时延（ms）", "端到端首音时延（ms）",
  "文本回复质量（百分制）", "TTS 播报 MOS（5 分制）"];
const sessionMetric = "端到端 MOS（每场一次，5 分制）";

function caseRows(file: string, caseId: string) {
  const result = new Map<number, Record<string, string>>();
  for (const {headers, row} of voiceReportRows(file)) {
    if (row[0] === caseId) result.set(Number(row[1]), Object.fromEntries(headers.map((key, col) => [key, row[col] ?? ""])));
  }
  return result;
}

type Capture = LogMeta & {
  turn?: number; expected_text?: string; asr_text?: string; reply_text?: string;
  rounds?: Capture[]; question_event_index?: number; question_playback_completed?: boolean;
  note?: string; match_status?: string;
};
type Caption = {
  event?: string; text?: string; turn?: string; session_id?: string; text_id?: number | string;
  run?: string; request_id?: string; generation?: number; utterance?: number;
  revision?: string; part?: number; parts?: number; complete?: boolean; suppressed?: boolean;
};

function readJson<T>(file: string): T | undefined {
  try { return JSON.parse(fs.readFileSync(file, "utf8")); } catch { return undefined; }
}

function finalWindowCaption(events: Caption[], start: number) {
  const finals = events.slice(Math.max(0, start)).filter(e => e.event === "TTS_TEXT" && e.complete === true && !e.suppressed);
  const last = finals.at(-1);
  if (!last) return "";
  const count = last.parts ?? 1;
  if (!Number.isInteger(count) || count < 1 || count > finals.length) return "";
  if (count === 1) return (last.part ?? 1) === 1 ? last.text?.trim() || "" : "";

  const parts = new Map<number, string>();
  for (const event of finals) {
    if (event.run !== last.run || event.request_id !== last.request_id || event.generation !== last.generation ||
        event.session_id !== last.session_id || event.utterance !== last.utterance || event.turn !== last.turn ||
        event.text_id !== last.text_id || event.revision !== last.revision) continue;
    const index = event.part;
    if (event.parts !== count || index === undefined || !Number.isInteger(index) || index < 1 || index > count ||
        typeof event.text !== "string" || (parts.has(index) && parts.get(index) !== event.text)) return "";
    parts.set(index, event.text);
  }
  if (parts.size !== count) return "";
  return Array.from({length: count}, (_, i) => parts.get(i + 1)).join("").trim();
}

export function readVoiceCase(attemptDir: string, caseId: string) {
  const dir = voiceCaseDir(attemptDir, caseId);
  const batch = path.join(attemptDir, "batch");
  const scored = caseRows(path.join(batch, "quality", "turns.csv"), caseId);
  const recorded = caseRows(path.join(batch, "turn_results.csv"), caseId);
  const root = readJson<Capture>(path.join(dir, "voice.json"));
  const folders = new Map<number, string>();
  if (fs.existsSync(dir)) {
    for (const entry of fs.readdirSync(dir, {withFileTypes: true})) {
      if (entry.isDirectory() && /^turn-[1-9]\d*$/.test(entry.name)) folders.set(Number(entry.name.slice(5)), entry.name);
    }
    if (!folders.has(1) && (fs.existsSync(path.join(dir, "steps", "microphone.wav")) || root?.expected_text)) folders.set(1, "");
  }
  const captures = new Map(root?.rounds?.map((r, i) => [r.turn ?? i + 1, r]));
  const numbers = new Set([...recorded.keys(), ...scored.keys(), ...folders.keys(), ...captures.keys()]);
  const owners = new Map<string, number>();
  const turns = [...numbers].sort((a, b) => a - b).map(n => {
    const folder = folders.get(n);
    const turnDir = folder !== undefined ? path.join(dir, folder) : undefined;
    const meta = (turnDir && readJson<Capture>(path.join(turnDir, "voice.json"))) || captures.get(n);
    const raw = turnDir && readJson<Caption[]>(path.join(turnDir, "timeline.json"));
    const events = Array.isArray(raw) ? raw.filter(e => e && typeof e === "object") : [];
    const logEvents = events.slice();
    const originals = turnDir ? readOriginal(turnDir, logEvents) : undefined;
    const score = scored.get(n);
    const row = recorded.get(n);
    const captureReply = !meta?.match_status || meta.match_status === "matched" ? meta?.reply_text : undefined;
    const reply = score?.["已归属回复原文"] ?? captureReply;
    const interruptedCaption = !reply ? score?.["中断时字幕（仅复核）"] : undefined;
    const inferredCaption = Boolean(reply && score?.["回复归属"]?.includes("推定"));
    const capturedAsr = meta?.asr_text || row?.["ASR原文"];
    return {
      n, log: keyLog(logEvents, meta ?? {}, n, owners, originals),
      question: score?.["参考问句"] || meta?.expected_text || row?.["参考问句"], capturedAsr, scoredAsr: score?.["ASR 评分原文"],
      reply, interruptedCaption, inferredCaption, captions: !reply && !interruptedCaption && turnDir && typeof meta?.question_event_index === "number" && meta?.question_playback_completed !== false
        ? finalWindowCaption(events, meta.question_event_index) : "",
      score, note: score?.["备注"] || row?.["说明"] || meta?.note,
      status: row?.["执行状态"], audio: turnDir && fs.existsSync(path.join(turnDir, "steps", "microphone.wav")) ? folder : undefined,
    };
  });
  const mos = turns.map(t => t.score?.[sessionMetric]).find(Boolean);
  return {turns, mos};
}
