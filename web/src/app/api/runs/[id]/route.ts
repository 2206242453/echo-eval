import { NextResponse } from "next/server";
import { cancelJob, readJob, setJobPaused } from "@/lib/jobs";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(_: Request, ctx: { params: Promise<{ id: string }> }) {
  const { id } = await ctx.params;
  const job = readJob(id);
  if (!job) return NextResponse.json({ error: "not found" }, { status: 404 });
  return NextResponse.json(job);
}

export async function PATCH(req: Request, ctx: { params: Promise<{ id: string }> }) {
  const body = await req.json().catch(() => null);
  if (body?.action !== "pause" && body?.action !== "resume") {
    return NextResponse.json({ error: "请选择暂停或继续" }, { status: 400 });
  }
  const { id } = await ctx.params;
  try {
    const job = setJobPaused(id, body.action === "pause");
    if (!job) return NextResponse.json({ error: "任务不存在" }, { status: 404 });
    return NextResponse.json(job);
  } catch (error) {
    return NextResponse.json({ error: error instanceof Error ? error.message : String(error) }, { status: 409 });
  }
}

export async function DELETE(req: Request, ctx: { params: Promise<{ id: string }> }) {
  const { id } = await ctx.params;
  try {
    const job = cancelJob(id, { scheduleOnly: new URL(req.url).searchParams.get("scheduleOnly") === "1" });
    if (!job) return NextResponse.json({ error: "任务不存在" }, { status: 404 });
    return NextResponse.json(job);
  } catch (error) {
    return NextResponse.json({ error: error instanceof Error ? error.message : String(error) }, { status: 409 });
  }
}
