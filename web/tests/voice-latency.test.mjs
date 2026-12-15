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
