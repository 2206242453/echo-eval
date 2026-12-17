import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { test } from "node:test";

const hooks = registerHooks({resolve(specifier, context, next) {
  return next(["./beijing-time","./dialogue-original"].includes(specifier) ? specifier + ".ts" : specifier, context);
}});
const {keyLog} = await import("../src/lib/dialogue-key-log.ts");
hooks.deregister();

const meta = {wake_event:{request_id:"r", generation:2}, question_playback_completed:true,
  mic_start_device_bounds_ms:[900,1100], voice_metrics:{question_tail_ms:6000}};
const event = (record_seq, event, extra={}) => ({
  record_seq, event, session_id:"s", request_id:"r", generation:2, utterance:4,
  time:"1970-01-01 08:00:01.123 +08:00", clock_offset_ms:5000, ...extra,
});
const log = events => keyLog(events, meta, 1, new Map());

test("only selected fields and events leave the server, including distinct ASR finals and playback epochs", () => {
  const events = [null, event(1,"service_state"), event(2,"ASR_FIRST_TEXT"),event(3,"ASR_TEXT"),
    event(4,"ASR_TEXT_PROGRESS"),event(5,"ASR_FINAL",{text:"sensitive",payload:"key"}),
    event(5,"ASR_FINAL"),event(6,"ASR_FINAL",{request_id:"wrong"}),
    event(7,"ASR_FINAL",{generation:3}),event(8,"ASR_FINAL",{text:""}),
    event(9,"TTS_FIRST_OUTPUT",{output_epoch:3,request_turn:"u"}),event(10,"TTS_FIRST_OUTPUT",{output_epoch:4}),
    event(11,"TTS_TEXT_PROGRESS"),event(12,"unknown",{text:"secret"})];
  const result = log(events);
  assert.deepEqual(result.rows.map(x=>x.seq),[2,5,8,9,10]);
  assert.doesNotMatch(JSON.stringify(result), /sensitive|payload|secret|PROGRESS/);
  const first=result.rows[1];
  assert.equal(first.time,"1970-01-01 08:00:06.123");
  assert.equal(first.delta,-877);
  assert.equal(first.warning,true);
  assert.match(result.rows[2].detail,/空终稿/);
  assert.match(result.rows.at(-1).detail,/缺少 request_turn/);
});

test("collapse revisions and multipart subtitles and flag a previous turn only in the same session", () => {
  const owners = new Map();
  keyLog([event(1,"ASR_FINAL")],meta,1,owners);
  const events = [
    event(2,"TTS_TEXT",{turn:"b",text_id:1}),
    ...[1,2,3].map(i=>event(i+2,"TTS_TEXT",{turn:"b",text_id:2,part:i,parts:3,interrupted:true,complete:true})),
    event(6,"TTS_TEXT",{session_id:"another",turn:"b",text_id:1}),
  ];
  const {rows}=keyLog(events,meta,2,owners);
  assert.deepEqual(rows.map(x=>x.seq),[5,6]);
  assert.match(rows[0].detail,/第 1 轮延迟字幕.*终稿.*3\/3 片.*打断/);
  assert.doesNotMatch(rows[1].detail,/延迟/);
});

test("no fabricated times on missing or unsynchronized evidence, no unbounded detail", () => {
  assert.deepEqual(log([]).rows,[]);
  const raw=event(1,"ASR_FINAL",{time_basis:"monotonic_anchor",version:2,clock_offset_ms:undefined,
    emitted_time:"1970-01-03 08:00:01.123 +08:00"});
  assert.equal(log([raw]).rows[0].time,"—");
  assert.equal(log([raw]).rows[0].delta,undefined);
  assert.equal(keyLog([event(1,"ASR_FINAL")],{},1,new Map()).rows[0].delta,undefined);
  const result=log(Array.from({length:35},(_,i)=>event(i,"ASR_FINAL")));
  assert.equal(result.omitted,5);
  assert.equal(result.rows.length,30);
  assert.equal(result.rows.at(-1).seq,34);
});

test("half-ms offsets round to even like the QA report, including early events", () => {
  const record=event(1,"ASR_FINAL");
  const delta = tail => keyLog([record],{...meta,mic_start_device_bounds_ms:[1000,1001],
    voice_metrics:{question_tail_ms:tail}},1,new Map()).rows[0].delta;
  assert.equal(delta(1370),3752);
  assert.equal(delta(1371),3752);
  assert.equal(delta(6000),-878);
});

test("show the actual text, reference the final behind playback, and only use explicit user IDs", () => {
  const events = [event(617,"ASR_FINAL",{turn:"u",text:"今天我准备陪我妈去日本。"}),
    event(622,"TTS_FIRST_OUTPUT",{request_turn:"u"}),
    event(623,"TTS_TEXT",{part:1,parts:2,text:"祝你们"}),
    event(624,"TTS_TEXT",{part:2,parts:2,text:"旅途愉快"})];
  const {rows,user} = log(events);
  assert.equal(user,"");
  assert.equal(rows[0].text,events[0].text);
  assert.match(rows[1].detail,/对应识别终稿 #617/);
  assert.equal(rows[2].text,"祝你们旅途愉快");
  assert.equal(log([event(1,"ASR_FINAL",{user_id:123})]).user,"123");
});

test("keep original key lines verbatim, scope late captions and leave scoring events intact", async t => {
  const {readOriginal} = await import("../src/lib/dialogue-original.ts");
  const fs = await import("node:fs");
  const os = await import("node:os");
  const path = await import("node:path");
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),"dialogue-"));
  t.after(()=>fs.rmSync(dir,{recursive:true,force:true}));
  const final=event(1,"ASR_FINAL",{run:"a",clock_offset_ms:undefined,text:"问句"});
  const late={...final,event:"TTS_TEXT",record_seq:2,text:"收到"};
  const timeline=[{...final,clock_offset_ms:5000}];
  const events=timeline.slice();
  assert.equal(readOriginal(dir,events).size,0);
  const line = e => "12-17 18:01:02.003  123  456 I AISF_VOICE_TIMING: " + JSON.stringify(e);
  fs.writeFileSync(path.join(dir,"s50-events.log"),["system",...[{...final,text:"wrong"},final,final,
    {...late,token:"secret"},{...late,utterance:1},{...late,run:"b"},{...late,session_id:"other"},late].map(line)].join("\r\n"));
  const result=keyLog(events,meta,1,new Map(),readOriginal(dir,events));
  assert.deepEqual(result.originals,[line(final),line(late)]);
  assert.equal(timeline.length,1);
  assert.equal(result.rows[1].text,"收到");
});

const {dialogueTimeline,timingNote} = await import("../src/lib/dialogue-log-timeline.ts");

test("recording boundaries bracket APP events by Beijing time, leaving capture order intact", () => {
  const at = (seq,code,ms) => event(seq,code,{clock_offset_ms:ms-1123});
  const result=keyLog([at(1,"WAKE_REQUESTED",900),at(2,"TTS_FIRST_OUTPUT",2676),
    at(3,"ASR_FINAL",2000),at(4,"ASR_FINAL",7000),at(5,"TTS_FIRST_OUTPUT",9388)],
    {...meta,voice_metrics:{question_onset_ms:100,question_tail_ms:6000}},1,new Map());
  const {timed,untimed}=dialogueTimeline(result);
  assert.deepEqual(timed.map(e=>e.marker ?? e.row.seq),[1,"用户开始提问",3,2,"用户说完",4,5]);
  assert.deepEqual(result.rows.map(r=>r.seq),[1,2,3,4,5]);
  assert.deepEqual(untimed,[]);
  assert.deepEqual(result.rows.map(r=>timingNote(r,result.start)),[
    "","距用户说完还有 4.324 秒","距用户说完还有 5.000 秒","用户说完时生成终稿","用户说完 2.388 秒后开始播放"]);
});

test("untimed events cannot imply early playback or create a recording boundary", () => {
  const result=keyLog([event(1,"ASR_FINAL",{time:""}),event(2,"TTS_FIRST_OUTPUT"),event(3,"TTS_TEXT",{time:""})],{},1,new Map());
  const {timed,untimed}=dialogueTimeline(result);
  assert.deepEqual(timed.map(e=>e.row.seq),[2]);
  assert.deepEqual(untimed.map(r=>r.seq),[1,3]);
  assert.equal(timingNote(timed[0].row,result.start),"");
});
