import { NextResponse } from "next/server";
import { DeviceBusyError, readJob, rerunJobOverwrite } from "@/lib/jobs";
import { checkBackgroundPlan } from "@/lib/concurrency-check";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(req: Request, ctx: { params: Promise<{ id: string }> }) {
  const { id } = await ctx.params;
  let body: { mode?: unknown; caseId?: unknown };
  try {
    const raw = await req.text();
    const parsed: unknown = raw.trim() ? JSON.parse(raw) : {};
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return NextResponse.json({ error: "无效的重跑请求" }, { status: 400 });
    }
    body = parsed;
  } catch {
    return NextResponse.json({ error: "无效的重跑请求" }, { status: 400 });
  }
  const { mode = "non_success", caseId } = body;
  if (mode !== "case" && mode !== "non_success" && mode !== "pending" && mode !== "failed" && mode !== "error") {
    return NextResponse.json({ error: "不支持的重跑范围" }, { status: 400 });
  }
  try {
    const background = readJob(id, {includeMetrics:false})?.background;
    if (background) await checkBackgroundPlan(background);
    const job = rerunJobOverwrite(id, {
      mode,
      caseId: typeof caseId === "string" ? caseId : undefined,
    });
    return NextResponse.json(job);
  } catch (e) {
    return NextResponse.json({ error: String(e) }, { status: e instanceof DeviceBusyError ? 409 : 400 });
  }
}
