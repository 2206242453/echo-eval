import fs from "node:fs";
import path from "node:path";

// The optional companion file contains original APP lines, never a general logcat dump.
const linePattern = /^\d\d-\d\d \d\d:\d\d:\d\d\.\d+\s+\d+\s+\d+\s+\w\s+(?:LogService\s*:\s*)?AISF_VOICE_TIM(?:E)?ING\s*:\s*(\{.*\})$/;
const fields = new Set(`version event origin time timezone time_basis wake_sequence run record_seq emitted_time
wake_source basis status latency_ms reason chain generation request_id session_id media_sequence direction pts_ms
payload_bytes observation scope association wake_requested_at wake_accepted_at first_audio_sent_at first_audio_sent_seq
utterance turn revision complete suppressed interrupted gap text_id part parts text text_length update_count text_status
request_turn output_epoch snapshot_reason interrupt_sequence confirmed user_id userId`.split(/\s+/));

type Fields = Record<string, unknown>;
export function safeTimingFields(e: Fields) {
  return Object.entries(e).every(([k,v]) => (fields.has(k) || k === "clock_offset_ms") &&
    (v === null || ["number","string","boolean"].includes(typeof v)));
}

function scope(e: Fields) {
  const keys = [e.run,e.request_id,e.generation,e.session_id,e.utterance];
  return keys.every(Boolean) ? JSON.stringify(keys) : "";
}

export function readOriginal(dir: string, events: Fields[]) {
  const lines = new Map<number,string>();
  const file = path.join(dir, "s50-events.log");
  try {
    const stat = fs.lstatSync(file);
    if (!stat.isFile() || stat.size > 1024*1024) return lines;
    const known = new Map(events.map(e => [e.record_seq,e]));
    const scopes = new Set(events.filter(e => e.event === "ASR_FINAL" || e.event === "TTS_TEXT").map(scope).filter(Boolean));
    for (const line of fs.readFileSync(file,"utf8").split(/\r?\n/)) {
      const match = linePattern.exec(line);
      if (!match) continue;
      let e: Fields;
      try { e = JSON.parse(match[1]); } catch { continue; }
      if (!e || typeof e !== "object" || typeof e.run !== "string" || typeof e.event !== "string"
          || "clock_offset_ms" in e) continue;
      const seq = e.record_seq;
      if (typeof seq !== "number" || !Number.isSafeInteger(seq) || lines.has(seq) || !safeTimingFields(e)) continue;
      const prior = known.get(seq);
      if (prior) {
        if (Object.keys(e).some(k => e[k] !== prior[k])) continue;
      } else {
        // A late subtitle can arrive while closing the recording. Never amend the scoring timeline.
        if (e.event !== "TTS_TEXT" || !scopes.has(scope(e))) continue;
        events.push(e);
      }
      lines.set(seq,line);
    }
  } catch { /* Older recordings have only the structured timeline. */ }
  return lines;
}
