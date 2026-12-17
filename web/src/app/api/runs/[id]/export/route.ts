import { spawn } from "node:child_process";
import { createReadStream } from "node:fs";
import { mkdtemp, rm, stat } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { Readable } from "node:stream";
import { NextResponse } from "next/server";
import { currentCaseDirectory, getJobCaseStatus, getManualCaseVerdict } from "@/lib/job-case-status";
import { jobDir, readJob, resolveJobDataset, type JobMeta } from "@/lib/jobs";
import { repoRoot } from "@/lib/paths";
import { pythonChildEnv } from "@/lib/python-env";
import { runPythonModule } from "@/lib/python-settings";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

class ExportError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

function exportCases(job: JobMeta) {
  const results = new Map((job.results || []).map((row) => [row.case_id, row]));
  const progress = new Map((job.progress?.cases || []).map((row) => [row.case_id, row]));
  return Array.from(new Set([...results.keys(), ...progress.keys()]), (caseId) => {
    const result = results.get(caseId);
    const step = progress.get(caseId);
    const manualVerdict = getManualCaseVerdict(job, caseId);
    return {
      case_id: caseId,
      status: getJobCaseStatus(result, step, job.status, manualVerdict),
      manual_verdict: manualVerdict,
      run_dir: currentCaseDirectory(result, step),
      error: result?.error || step?.error,
    };
  });
}

async function generateAudioExport(job: JobMeta, source: string, output: string) {
  const cases = exportCases(job).map(({ case_id, run_dir }) => ({ case_id, run_dir }));
  const root = job.remote ? jobDir(job.id) : path.join(repoRoot(), "artifacts");
  const response = await runPythonModule("echo_eval.runner.audio_export", "音频打包", {
    args: [root, output], body: { cases, package: source || undefined }, timeoutMs: 180_000,
  });
  const data = response.data as {count?: number; missing?: number; error?: string} | null;
  if (response.status !== 200 || typeof data?.count !== "number") {
    throw new ExportError(data?.error || "无法打包任务音频", response.status === 200 ? 500 : response.status);
  }
  if (data.count === 0) {
    throw new ExportError(job.mediaPurged && !source ? "本任务的语料音频已清理，无法导出。" :
      "本任务没有可导出的语料音频，请检查音频是否生成并上传。", 404);
  }
  return { "X-Audio-Count": String(data.count), "X-Audio-Missing": String(data.missing ?? 0) };
}

function generateExport(job: JobMeta, source: string, output: string): Promise<void> {
  const cases = exportCases(job);
  return new Promise((resolve, reject) => {
    const python = process.env.ECHO_EVAL_PYTHON || (process.platform === "win32" ? "python" : "python3");
    const root = repoRoot();
    const child = spawn(python, ["-B", "-m", "echo_eval.runner.run_export", source, output, path.join(root, "artifacts")], {
      cwd: root,
      env: pythonChildEnv(),
      windowsHide: true,
      stdio: ["pipe", "ignore", "pipe"],
    });
    let diagnostic = "";
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      child.kill();
    }, 90_000);
    child.stderr.setEncoding("utf8").on("data", (chunk: string) => {
      diagnostic = (diagnostic + chunk).slice(-2000);
    });
    child.stdin.on("error", () => { /* Process failure is reported on close. */ });
    child.once("error", () => {
      clearTimeout(timer);
      reject(new ExportError("无法启动 Python 导出结果", 500));
    });
    child.once("close", (code) => {
      clearTimeout(timer);
      if (timedOut) reject(new ExportError("导出任务结果超时，请重试", 504));
      else if (code === 0) resolve();
      else reject(new ExportError(diagnostic.trim() || "无法生成结果文件", 422));
    });
    child.stdin.end(JSON.stringify(cases));
  });
}

export async function GET(request: Request, ctx: { params: Promise<{ id: string }> }) {
  const { id } = await ctx.params;
  const audio = new URL(request.url).searchParams.get("format") === "audio";
  const job = readJob(id, { includeMetrics: false });
  if (!job) return NextResponse.json({ error: "任务不存在" }, { status: 404 });
  if (job.demo || !["passed", "failed", "error", "cancelled"].includes(job.status)) {
    return NextResponse.json({ error: "请在实际评测任务结束后导出结果" }, { status: 409 });
  }

  const dialogue = job.taskType === "dialogue-voice";
  if (audio && !dialogue && job.params?.use_text_interface) {
    return NextResponse.json({ error: "文字接口任务没有语料音频。" }, { status: 409 });
  }
  let source = "";
  if (!audio || dialogue) {
    try {
      source = resolveJobDataset(job);
    } catch {
      return NextResponse.json({ error: audio ? "找不到本任务的主对话语音包。" :
        "任务的原始评测集已找不到，无法按原格式导出" }, { status: 404 });
    }
  }
  const sourceExtension = path.extname(source).toLowerCase();
  const isExcel = sourceExtension === ".xlsx" || sourceExtension === ".xlsm";
  const extension = audio ? ".zip" : isExcel ? sourceExtension : ".csv";
  const contentType = audio ? "application/zip" : extension === ".xlsm"
    ? "application/vnd.ms-excel.sheet.macroEnabled.12"
    : isExcel
      ? "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
      : "text/csv; charset=utf-8";
  const name = job.datasetName.replace(/\.(?:xlsx|xlsm|csv|txt|zip)$/i, "") || job.id;
  const filename = `${name}-${job.id}-${audio ? "语料音频" : "评测结果"}${extension}`;
  const encodedFilename = encodeURIComponent(filename).replace(/['()*]/g, (char) =>
    `%${char.charCodeAt(0).toString(16).toUpperCase()}`
  );
  let temporaryDirectory = "";
  let streaming = false;
  try {
    temporaryDirectory = await mkdtemp(path.join(os.tmpdir(), "echo-eval-export-"));
    const output = path.join(temporaryDirectory, `result${extension}`);
    let extra: Record<string, string> = {};
    if (audio) extra = await generateAudioExport(job, source, output);
    else await generateExport(job, source, output);
    const file = await stat(output);
    const stream = createReadStream(output);
    stream.once("close", () => { void rm(temporaryDirectory, { recursive: true, force: true }).catch(() => {}); });
    streaming = true;
    return new NextResponse(Readable.toWeb(stream, { strategy: { highWaterMark: 8 } }) as ReadableStream<Uint8Array>, {
      headers: {
        ...extra,
        "Content-Type": contentType,
        "Content-Disposition": `attachment; filename*=UTF-8''${encodedFilename}`,
        "Content-Length": String(file.size),
        "Cache-Control": "no-store",
      },
    });
  } catch (error) {
    return NextResponse.json({ error: error instanceof ExportError ? error.message : audio ? "导出任务音频失败" : "导出任务结果失败" }, {
      status: error instanceof ExportError ? error.status : 500,
    });
  } finally {
    if (temporaryDirectory && !streaming) {
      await rm(temporaryDirectory, { recursive: true, force: true }).catch(() => {});
    }
  }
}
