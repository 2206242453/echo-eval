import { parseRange } from "@/lib/media-range";
import { NextResponse } from "next/server";
import fs from "fs";
import path from "path";
import { getCaseDetail, readJob } from "@/lib/jobs";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const MIME: Record<string, string> = {
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".wav": "audio/wav",
  ".mp4": "video/mp4",
  ".json": "application/json",
  ".md": "text/markdown; charset=utf-8",
  ".log": "text/plain; charset=utf-8",
};

export async function GET(req: Request) {
  const url = new URL(req.url);
  const jobId = url.searchParams.get("job");
  const caseId = url.searchParams.get("case");
  const file = url.searchParams.get("file");
  if (!jobId || !caseId || !file) {
    return NextResponse.json({ error: "job, case, file required" }, { status: 400 });
  }
  if (file.includes("..") || path.isAbsolute(file)) {
    return NextResponse.json({ error: "invalid file" }, { status: 400 });
  }

  const job = readJob(jobId);
  if (!job) return NextResponse.json({ error: "job not found" }, { status: 404 });
  const detail = getCaseDetail(jobId, caseId);
  if (!detail?.result.run_dir) {
    return NextResponse.json({ error: "case not found" }, { status: 404 });
  }

  const abs = path.resolve(detail.result.run_dir, file);
  const root = path.resolve(detail.result.run_dir);
  if (!abs.startsWith(root + path.sep) && abs !== root) {
    return NextResponse.json({ error: "path denied" }, { status: 403 });
  }
  if (!fs.existsSync(abs) || !fs.statSync(abs).isFile()) {
    return NextResponse.json({ error: "file missing" }, { status: 404 });
  }

  const st = fs.statSync(abs);
  const size = st.size;
  const ext = path.extname(abs).toLowerCase();
  const contentType = MIME[ext] || "application/octet-stream";
  const rangeHeader = req.headers.get("range") || req.headers.get("Range");
  const range = parseRange(rangeHeader, size);

  if (rangeHeader && !range) {
    return new NextResponse(null, {
      status: 416,
      headers: {
        "Content-Range": `bytes */${size}`,
        "Accept-Ranges": "bytes",
      },
    });
  }

  if (range) {
    const { start, end } = range;
    const chunkSize = end - start + 1;
    const fd = fs.openSync(abs, "r");
    try {
      const buf = Buffer.alloc(chunkSize);
      fs.readSync(fd, buf, 0, chunkSize, start);
      return new NextResponse(buf, {
        status: 206,
        headers: {
          "Content-Type": contentType,
          "Content-Length": String(chunkSize),
          "Content-Range": `bytes ${start}-${end}/${size}`,
          "Accept-Ranges": "bytes",
          "Cache-Control": "private, max-age=60",
        },
      });
    } finally {
      fs.closeSync(fd);
    }
  }

  // Full body (still advertise Accept-Ranges so browsers enable seeking)
  const buf = fs.readFileSync(abs);
  return new NextResponse(buf, {
    status: 200,
    headers: {
      "Content-Type": contentType,
      "Content-Length": String(size),
      "Accept-Ranges": "bytes",
      "Cache-Control": "private, max-age=60",
    },
  });
}
