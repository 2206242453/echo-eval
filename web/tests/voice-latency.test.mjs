import assert from "node:assert/strict";
import { mkdtemp, mkdir, writeFile, rm } from "node:fs/promises";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";

const hook = registerHooks({
  resolve(specifier, context, next) {
    return next(context.parentURL?.endsWith(".ts") && /^\.\/[\w-]+$/.test(specifier)
      ? specifier + ".ts" : specifier, context);
  },
});
const { readDialogueDashboardMetrics, readDisplayMetrics } = await import("../src/lib/cloud-voice-reports.ts");
const { readVoiceCase } = await import("../src/lib/cloud-voice-turns.ts");
const { readDialogueMetrics } = await import("../src/lib/dialogue-metrics.ts");
hook.deregister();

const asr = "ASR 首字时延（ms）", audio = "端到端首音时延（ms）";
async function report(t, extra = {}) {
  const dir = await mkdtemp(path.join(tmpdir(), "echo-voice-latency-"));
  t.after(() => rm(dir, {recursive:true,force:true}));
  const quality = path.join(dir, "batch", "quality");
  await mkdir(quality,{recursive:true});
  const summary = {
    display_metrics: {[asr]:"100.0（3 轮）",[audio]:"1400.0（2 轮）","文本回复质量（百分制）":"80.00（2 轮）"},
    asr_first_ms_count:3, asr_first_ms_mean:100, first_audio_ms_count:2, first_audio_ms_mean:1400, ...extra,
  };
  await writeFile(path.join(quality,"summary.json"),JSON.stringify(summary));
  return {dir,csv:path.join(quality,"turns.csv")};
}

test("main dialogue uses new latency summaries even when no CSV remains", async t => {
  const {dir} = await report(t, {asr_first_ms_p50:60,asr_first_ms_p90:204,first_audio_ms_p50:1400,first_audio_ms_p90:1480});
  assert.deepEqual(readDisplayMetrics(dir),[
    [asr,"平均 100.0（3 轮）","P50 60.0 · P90 204.0"],
    [audio,"平均 1400.0（2 轮）","P50 1400.0 · P90 1480.0"],
    ["文本回复质量（百分制）","80.00（2 轮）"],
  ]);
  assert.deepEqual(readDialogueDashboardMetrics(dir).asrFirst,{value:100,samples:"3 轮",p50:60,p90:204});
});

test("legacy dialogue reads quoted CSV and only uses complete matching samples", async t => {
  const {dir,csv} = await report(t);
  const header = "\uFEFF用例 ID,轮次,ASR 首字时延（ms）,端到端首音时延（ms）,参考问句\r\n";
  const rows = 'a,1,0,1300,"含有,标点\n和""引号"""\r\na,2,60,,第二句\r\n';
  await writeFile(csv,header+rows);
  assert.deepEqual(readDialogueDashboardMetrics(dir).asrFirst,{value:100,samples:"3 轮",p50:null,p90:null});
  await writeFile(csv,header+rows+"b,1,240,1500,第三句\r\n");
  const metrics = readDialogueDashboardMetrics(dir);
  assert.deepEqual(metrics.asrFirst,{value:100,samples:"3 轮",p50:60,p90:204});
  assert.deepEqual(metrics.firstAudio,{value:1400,samples:"2 轮",p50:1400,p90:1480});
  assert.equal(readVoiceCase(dir, "a").turns[0].question, '含有,标点\n和"引号"');
  assert.equal(readDisplayMetrics(dir)[0][2],"P50 60.0 · P90 204.0");
});

test("QA-aware batches keep zeroes, signs and sample denominators, legacy reports do not invent QA", async t => {
  const old = await report(t);
  assert.equal(readDialogueMetrics(old.dir), undefined);
  assert.equal(readDialogueDashboardMetrics(old.dir).qaSuccess, undefined);
  const {dir} = await report(t, {
    qa:{planned:6,success:0,played:3,asr_accuracy:0,asr_count:2,not_run:3,pending:1},
    latency_segments:{tail_to_final_ms:{mean:-17,count:2,p50:-17,p90:0}},
    first_audio_ms_count:0, asr_first_ms_count:0,
  });
  const stats = readDialogueMetrics(dir);
  assert.equal(stats.success, 0);
  assert.equal(stats.played, 3);
  assert.equal(stats.asr.mean, 0);
  assert.equal(stats.audio.mean, null);
  assert.deepEqual(stats.segments.tail_to_final_ms,{count:2,mean:-17,p50:-17,p90:0});
  assert.deepEqual(readDialogueDashboardMetrics(dir).qaSuccess,{value:0,samples:"0/6 轮"});
  assert.equal(readDialogueDashboardMetrics(dir).successAsr, undefined);
  assert.deepEqual(readDisplayMetrics(dir)[0],["本批问答成功率","0.00%（0/6 轮）"]);
});

test("reruns deduplicate by case and turn, weight ASR by characters and limit voice metrics to eligible turns",async t=>{
  const {dir} = await report(t);
  const header = ["用例 ID","轮次","问答结果","问答原因","正文已播放","参考字符数","字符错误数","疑似截断",
    "尾音至末次终稿(ms)","尾音至首播(ms)",audio,"ASR文本事件",asr,"文本回复质量（百分制）",
    "TTS 播报 MOS（5 分制）","端到端 MOS（每场一次，5 分制）"].join(",")+"\n";
  const first = path.join(dir,"attempts","1","batch","quality");
  const latest = path.join(dir,"attempts","2"), second=path.join(latest,"batch","quality");
  for (const [quality, planned, processed] of [[first,5,3],[second,2,2]]) {
    await mkdir(quality,{recursive:true});
    await writeFile(path.join(quality,"summary.json"),JSON.stringify({
      qa:{planned,success:1,threshold:80},processed_rounds:processed,state:"completed",
    }));
  }
  await writeFile(path.join(first,"turns.csv"),header+
    "a,1,失败,空识别,是,10,10,否,-200,700,800,ASR_FIRST,12,65,2,3\n"+
    "a,2,成功,,是,10,0,否,20,800,1000,ASR_FINAL,42,100,5,\n"+
    "b,1,失败,空识别,是,20,20,是,-800,900,1100,ASR_FIRST,30,10,1,2\n");
  assert.equal(readDialogueMetrics(latest),undefined);
  const file=path.join(second,"turns.csv");
  const partial = header+"a,1,成功,,是,30,3,否,80,1000,1200,ASR_FIRST,0,90,4,5\n";
  await writeFile(file,partial);
  assert.equal(readDialogueMetrics(latest),undefined);
  assert.deepEqual(readDialogueDashboardMetrics(latest),{});
  await writeFile(file,partial+"c,1,待确认,播完未确认,是,10,0,否,100,800,900,ASR_FIRST,42,60,2,\n");
  const m = readDialogueMetrics(latest);
  assert.equal(m.planned,5);
  assert.equal(m.success,2);
  assert.equal(m.pending,1);
  assert.equal(m.notRun,1);
  assert.equal(m.truncated,1);
  assert.deepEqual(m.reasons,{"空识别":1,"播完未确认":1,"未播放":1});
  assert.equal(m.asr.mean,1-23/70);
  assert.equal(m.successAsr.mean,1-3/40);
  assert.deepEqual(m.asrFirst,{count:1,mean:0,p50:0,p90:0});
  assert.equal(m.text.mean,95);
  assert.equal(m.mos.mean,4.5);
  assert.equal(m.session.mean,3.5);
  assert.equal(m.segments.tail_to_final_ms.mean,-150);
  assert.equal(m.segments.tail_to_output_ms.mean,900);
  assert.deepEqual(m.audio,{count:2,mean:1100,p50:1100,p90:1180});
  assert.equal(readDialogueDashboardMetrics(latest).qaSuccess.value,40);
  // New attempts retain measured values on pending/failed rows. A legacy
  // failed row is still excluded, and the old attempt's replaced row is gone.
  await writeFile(path.join(second,"summary.json"),JSON.stringify({
    qa:{planned:2,success:1,threshold:80},processed_rounds:2,state:"completed",metric_scope:"per_metric",
  }));
  const combined = readDialogueMetrics(latest);
  assert.equal(combined.perMetric,true);
  assert.equal(combined.success,2);
  assert.equal(combined.asrFirst.mean,21);
  assert.equal(combined.segments.tail_to_output_ms.count,3);
  assert.equal(combined.text.count,3);
  assert.equal(combined.audio.count,3);
  assert.equal(combined.mos.count,3);
  await writeFile(file,"");
  assert.equal(readDialogueMetrics(latest),undefined);
});

test("review-only interrupted captions never become scored replies",async t=>{
  const {dir,csv} = await report(t);
  await writeFile(csv,"用例 ID,轮次,已归属回复原文,回复归属,中断时字幕（仅复核）\n"+
    "a,1,,,中断片段\na,2,回放内容,推定·本轮播放器排空与末次非终稿字幕,其他片段\n");
  const [interrupted,inferred] = readVoiceCase(dir,"a").turns;
  assert.equal(interrupted.reply,"");
  assert.equal(interrupted.interruptedCaption,"中断片段");
  assert.equal(interrupted.inferredCaption,false);
  assert.equal(inferred.reply,"回放内容");
  assert.equal(inferred.interruptedCaption,undefined);
  assert.equal(inferred.inferredCaption,true);
});
