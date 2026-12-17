import { NextResponse } from "next/server";
import { cloudMode } from "@/lib/cloud-mode";
import { backgroundConfig, makeBackgroundPlan, saveBackgroundSettings } from "@/lib/concurrency-config";
import { checkBackgroundPlan } from "@/lib/concurrency-check";
import { streamView } from "@/lib/concurrency";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";
const unavailable = () => NextResponse.json({error:"仅云端开放"}, {status:404});

export function GET(req: Request) {
  if (!cloudMode()) return unavailable();
  try {
    const query = new URL(req.url).searchParams;
    return NextResponse.json(query.get("view") === "logs" ? streamView(query.get("key")) : backgroundConfig(),
      {headers: {"Cache-Control":"no-store"}});
  } catch {
    return NextResponse.json({error:"读取并发配置或日志失败"}, {status:500});
  }
}

export async function PUT(req: Request) {
  if (!cloudMode()) return unavailable();
  try {
    saveBackgroundSettings(await req.json().catch(() => null));
    return NextResponse.json(backgroundConfig());
  } catch (error) {
    return NextResponse.json({error: error instanceof Error && !("code" in error) ? error.message : "无法保存并发配置"}, {status:400});
  }
}

export async function POST() {
  if (!cloudMode()) return unavailable();
  try {
    const {issues, capacity} = backgroundConfig();
    if (issues.length) throw Error(issues.join("、"));
    const total = capacity + 1;
    if (total === 1) throw Error("请先启用至少一路背景流，并检查语料及截图配置");
    await checkBackgroundPlan(makeBackgroundPlan(total)!);
    return NextResponse.json({ok:true});
  } catch (error) {
    return NextResponse.json({error: error instanceof Error && !("code" in error) ? error.message : "配置检查失败"}, {status:400});
  }
}
