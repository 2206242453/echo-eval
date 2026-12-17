import { createHash, randomUUID } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import type { JobCaseResult, JobMeta } from "./jobs";
import { jobsRoot, safeId } from "./paths";
import { runPythonModule } from "./python-settings";

type Pair = { index: number; text: string; asr_text: string; context?: string };
type Verdict = { index: number; same: boolean; source: string; reason: string };
type Review = { items: Verdict[]; failure?: string };
type Utterance = Partial<Pair> & { raw_text_differs?: boolean; text_differs?: boolean; semantic?: Verdict };
type Step = { text?: string; index?: number; source_row?: number; round_index?: number };
type Summary = { input_mode?: string; asr_tail?: { utterances?: Utterance[]; reviewKey?: string } };
export type AsrReview = { key: string; pending?: boolean; fallback?: boolean };

export function semanticEnabled(job: JobMeta) {
  return !!job.remote && !job.demo && (job.taskType ?? "sec-control") === "sec-control" &&
    !job.params?.use_text_interface && job.params?.asr_semantic_enabled !== false;
}

function json<T>(file: string): T | undefined {
  try { return JSON.parse(fs.readFileSync(file, "utf8")) as T; }
  catch { return undefined; }
}

function saveJson(file: string, data: unknown) {
  const temp = file + "." + randomUUID() + ".tmp";
  try {
    fs.writeFileSync(temp, JSON.stringify(data), { flag: "wx" });
    fs.renameSync(temp, file);
  } finally { fs.rmSync(temp, { force: true }); }
}

function readInput(job: JobMeta, row: JobCaseResult) {
  const dir = row.run_dir;
  if (!dir || !semanticEnabled(job) || !path.resolve(dir).startsWith(
    path.join(jobsRoot(), safeId(job.id), "attempts") + path.sep)) return;
  const summaryPath = path.join(dir, "latency_summary.json");
  const summary = json<Summary>(summaryPath) ?? json<{ latency?: Summary }>(path.join(dir, "run_meta.json"))?.latency;
  const tail = summary?.asr_tail;
  if (!summary || summary.input_mode === "text" || !Array.isArray(tail?.utterances)) return;
  const meta = json<{case_id: string; object?: string; input_mode?: string; steps?: Step[];
    rounds?: {utterances?: string[]}[]}>(path.join(dir, "case.json"));
  if (!meta || meta.case_id !== row.case_id || meta.input_mode === "text") return;
  const steps: Step[] = meta.steps?.length ? meta.steps :
    (meta.rounds ?? []).flatMap(r => (r.utterances ?? []).map(text => ({ text })));
  const timeline = json<{steps?: Step[]}>(path.join(dir, "timeline.json"))?.steps;
  const pairs: Pair[] = [];
  const seen = new Set<number>();
  for (const u of tail.utterances) {
    if (!u || typeof u.index !== "number" || !Number.isInteger(u.index) || u.index < 1 || seen.has(u.index)) return;
    seen.add(u.index);
    const step = steps[u.index - 1];
    const recorded = timeline?.[u.index - 1];
    if (!step || !step.text || (u.text != null && u.text !== step.text) ||
        (recorded && (recorded.text !== step.text || recorded.index !== u.index ||
          (recorded.source_row != null && step.source_row != null && recorded.source_row !== step.source_row) ||
          (recorded.round_index != null && step.round_index != null && recorded.round_index !== step.round_index)))) continue;
    if (typeof u.asr_text !== "string" || !u.asr_text.trim() || step.text.trim() === "小翼管家") continue;
    pairs.push({ index: u.index, text: step.text, asr_text: u.asr_text, context: meta.object });
  }
  if (!pairs.length) return;
  const key = createHash("sha256").update(JSON.stringify([1, row.case_id, dir, pairs])).digest("hex");
  return { summaryPath, summary, tail, pairs, key, cache: path.join(dir, "asr_semantic.json") };
}

// The pending marker is part of job.json, persisted before the Agent gets its ACK.
// No model calls on the upload/heartbeat request path.
export function prepareAsrReview(job: JobMeta, row: JobCaseResult): AsrReview | undefined {
  try {
    const input = readInput(job, row);
    if (!input) return;
    return { key: input.key, pending: input.tail.reviewKey !== input.key };
  } catch {
    console.warn("[asr] invalid evidence", job.id, row.case_id);
    return;
  }
}

type Input = NonNullable<ReturnType<typeof readInput>>;
type Store = { read: (id: string) => JobMeta | null; save: (job: JobMeta) => void };
type Execute = (pairs: Pair[]) => Promise<Review>;

async function compare(pairs: Pair[]): Promise<Review> {
  const result = await runPythonModule("echo_eval.runner.asr_semantic", "ASR 转写评判",
    { body: pairs, timeoutMs: 75_000 });
  if (result.status !== 200) throw Error("ASR worker unavailable");
  return result.data as Review;
}

function applyReview(input: Input, review: Review) {
  const verdicts = new Map(review.items.map(item => [item.index, item]));
  if (review.items.length !== input.pairs.length || input.pairs.some(p =>
    typeof verdicts.get(p.index)?.same !== "boolean")) throw Error("ASR result mismatch");
  for (const item of input.tail.utterances ?? []) {
    const verdict = verdicts.get(item.index!);
    if (!verdict) continue;
    item.raw_text_differs ??= item.text_differs;
    item.text_differs = !verdict.same;
    item.semantic = verdict;
  }
  // The Agent can resend unannotated evidence after a lost acknowledgement.
  // Keep a separate, content-keyed answer so a replay never needs a second model call.
  input.tail.reviewKey = input.key;
  saveJson(input.cache, { key: input.key, ...review });
  saveJson(input.summaryPath, input.summary);
}

export function createAsrQueue(execute: Execute = compare) {
  let active = 0;
  const pending = new Map<string, () => Promise<void>>();
  const running = new Set<string>();
  function drain() {
    while (active < 2 && pending.size) {
      const [id, run] = pending.entries().next().value!;
      pending.delete(id);
      running.add(id);
      active++;
      void run().catch(() => console.warn("[asr] result persistence failed", id)).finally(() => {
        active--;
        running.delete(id);
        drain();
      });
    }
  }
  function schedule(job: JobMeta, store: Store) {
    if (!semanticEnabled(job)) return;
    for (const row of job.results ?? []) {
      if (!row.asrReview?.pending) continue;
      const { key } = row.asrReview;
      if (running.has(key) || pending.has(key)) continue;
      const jobId = job.id, caseId = row.case_id, dir = row.run_dir;
      const current = () => {
        const latest = store.read(jobId);
        const item = latest?.results.find(r => r.case_id === caseId);
        if (latest && item?.run_dir === dir && item.asrReview?.pending && item.asrReview.key === key) {
          return { latest, item };
        }
      };
      pending.set(key, async () => {
        let result: Review | undefined;
        try {
          const target = current();
          if (!target) return;
          const input = readInput(target.latest, target.item);
          if (input?.key === key) {
            const saved = json<Review & { key: string }>(input.cache);
            result = saved?.key === key ? saved : await execute(input.pairs);
          }
        } catch { /* Keep the previous literal comparison on a process failure. */ }
        // Re-read after awaiting the model. A partial rerun can still own other old directories.
        const target = current();
        if (!target) return;
        const { latest, item } = target;
        try {
          const input = readInput(latest, item);
          if (!input || input.key !== key || !result) throw Error("ASR input unavailable");
          applyReview(input, result);
        } catch { result = undefined; }
        item.asrReview = { key, fallback: !result || !!result.failure };
        delete item.metrics;
        store.save(latest);
        if (item.asrReview.fallback) {
          console.warn("[asr] using conservative comparison", jobId, caseId, result?.failure || "worker");
        }
      });
    }
    if (pending.size) setImmediate(drain);
  }
  return schedule;
}

// Next.js can instantiate the same server module in multiple route bundles.
const shared = globalThis as typeof globalThis & { echoAsrQueue?: ReturnType<typeof createAsrQueue> };
export const scheduleAsrReviews = shared.echoAsrQueue ??= createAsrQueue();
