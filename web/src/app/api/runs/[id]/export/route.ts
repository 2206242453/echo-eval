import { spawn } from "node:child_process";
import { createReadStream } from "node:fs";
import { mkdtemp, rm, stat } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { Readable } from "node:stream";
import { NextResponse } from "next/server";
import { currentCaseDirectory, getJobCaseStatus, getManualCaseVerdict } from "@/lib/job-case-status";
import { readJob, resolveJobDataset, type JobMeta } from "@/lib/jobs";
import { repoRoot } from "@/lib/paths";
import { pythonChildEnv } from "@/lib/python-env";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

class ExportError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

function generateExport(job: JobMeta, source: string, output: string): Promise<void> {
  const results = new Map((job.results || []).map((row) => [row.case_id, row]));
  const progress = new Map((job.progress?.cases || []).map((row) => [row.case_id, row]));
  const cases = Array.from(new Set([...results.keys(), ...progress.keys()]), (caseId) => {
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

export async function GET(_: Request, ctx: { params: Promise<{ id: string }> }) {
  const { id } = await ctx.params;
  const job = readJob(id);
  if (!job) return NextResponse.json({ error: "任务不存在" }, { status: 404 });
  if (job.demo || !["passed", "failed", "error", "cancelled"].includes(job.status)) {
    return NextResponse.json({ error: "请在实际评测任务结束后导出结果" }, { status: 409 });
  }

  let source: string;
  try {
    source = resolveJobDataset(job);
  } catch {
    return NextResponse.json({ error: "任务的原始评测集已找不到，无法按原格式导出" }, { status: 404 });
  }
  const sourceExtension = path.extname(source).toLowerCase();
  const isExcel = sourceExtension === ".xlsx" || sourceExtension === ".xlsm";
  const extension = isExcel ? sourceExtension : ".csv";
  const contentType = extension === ".xlsm"
    ? "application/vnd.ms-excel.sheet.macroEnabled.12"
    : isExcel
      ? "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
      : "text/csv; charset=utf-8";
  const name = job.datasetName.replace(/\.(?:xlsx|xlsm|csv|txt)$/i, "") || job.id;
  const filename = `${name}-${job.id}-评测结果${extension}`;
  const encodedFilename = encodeURIComponent(filename).replace(/['()*]/g, (char) =>
    `%${char.charCodeAt(0).toString(16).toUpperCase()}`
  );
  let temporaryDirectory = "";
  let streaming = false;
  try {
    temporaryDirectory = await mkdtemp(path.join(os.tmpdir(), "echo-eval-export-"));
    const output = path.join(temporaryDirectory, `result${extension}`);
    await generateExport(job, source, output);
    const file = await stat(output);
    const stream = createReadStream(output);
    stream.once("close", () => { void rm(temporaryDirectory, { recursive: true, force: true }).catch(() => {}); });
    streaming = true;
    return new NextResponse(Readable.toWeb(stream) as ReadableStream<Uint8Array>, {
      headers: {
        "Content-Type": contentType,
        "Content-Disposition": `attachment; filename*=UTF-8''${encodedFilename}`,
        "Content-Length": String(file.size),
        "Cache-Control": "no-store",
      },
    });
  } catch (error) {
    return NextResponse.json({ error: error instanceof ExportError ? error.message : "导出任务结果失败" }, {
      status: error instanceof ExportError ? error.status : 500,
    });
  } finally {
    if (temporaryDirectory && !streaming) {
      await rm(temporaryDirectory, { recursive: true, force: true }).catch(() => {});
    }
  }
}
