import { NextResponse } from "next/server";
import { agentTaskName, listAgentApps, readAgentTask, startAgentTask, stopAgentTask } from "@/lib/agent-tasks";
import { AGENT_GOAL_MAX_LENGTH, type AgentTaskSelection } from "@/lib/agent-task-types";
import { hasActiveCalibrateJob } from "@/lib/calibrate-jobs";
import { hasActiveRunJob } from "@/lib/jobs";
import { validAgentId } from "@/lib/cloud-agent-config";
import { cloudMode } from "@/lib/cloud-mode";
import { readCloudAgentTask, startCloudAgentTask, stopCloudAgentTask } from "@/lib/cloud-agent-task";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export function GET(request: Request) {
  const params = new URL(request.url).searchParams;
  const id = params.get("id");
  const agentId = params.get("agentId") ?? undefined;
  if (agentId !== undefined && !validAgentId(agentId)) {
    return NextResponse.json({ error: "无效的现场设备" }, { status: 400 });
  }
  const job = cloudMode() ? readCloudAgentTask(id ?? undefined, agentId) : readAgentTask(id ?? undefined);
  if (id && !job) return NextResponse.json({ error: "找不到该任务" }, { status: 404 });
  return NextResponse.json({ job }, { headers: { "Cache-Control": "no-store" } });
}

export async function POST(request: Request) {
  const body = await request.json().catch(() => null) as { task?: unknown; agentId?: unknown; scope?: unknown; app?: unknown; goal?: unknown; useTextInterface?: unknown } | null;
  const { goal = "", useTextInterface = true } = body ?? {};
  if (typeof useTextInterface !== "boolean" || typeof goal !== "string" || goal.trim().length > AGENT_GOAL_MAX_LENGTH) {
    return NextResponse.json({ error: "请选择有效的输入方式，任务目标最多填写 500 个字符" }, { status: 400 });
  }
  const scope = body?.scope;
  let selection: AgentTaskSelection | undefined;
  if (scope === "home" || scope === "settings") {
    selection = { scope };
  } else if (scope === "app" && typeof body?.app === "string" && listAgentApps().includes(body.app)) {
    selection = { scope, app: body.app };
  } else if (scope !== undefined) {
    return NextResponse.json({ error: "请选择 S50 首页、S50 设置或已配置的 App" }, { status: 400 });
  }
  const task = selection ? agentTaskName(selection) : typeof body?.task === "string" ? body.task.trim() : "";
  if (!task || task.length > 1000) {
    return NextResponse.json({ error: "请输入 1 到 1000 个字符的任务" }, { status: 400 });
  }

  const options = { goal: goal.trim(), useTextInterface };
  if (!selection && (options.goal || !options.useTextInterface)) {
    return NextResponse.json({ error: "请先选择评测范围" }, { status: 400 });
  }
  const agentId = body?.agentId;
  if (agentId !== undefined && !validAgentId(agentId)) {
    return NextResponse.json({ error: "无效的现场设备" }, { status: 400 });
  }
  const cloud = cloudMode();
  if (!cloud && (hasActiveRunJob() || hasActiveCalibrateJob())) {
    return NextResponse.json({ error: "S50 正在执行测试或校准，请等待完成后再试" }, { status: 409 });
  }
  try {
    const job = cloud ? startCloudAgentTask(task, agentId, selection, options) : startAgentTask(task, selection, options);
    return NextResponse.json({ job }, { status: 202 });
  } catch (error) {
    console.warn("启动探索式评测失败", error);
    return NextResponse.json({
      error: error instanceof Error ? error.message : "无法启动探索式评测",
    }, { status: 409 });
  }
}

export function DELETE(request: Request) {
  const params = new URL(request.url).searchParams;
  const id = params.get("id");
  if (!id) return NextResponse.json({ error: "缺少任务 ID" }, { status: 400 });
  const agentId = params.get("agentId") ?? undefined;
  if (agentId !== undefined && !validAgentId(agentId)) {
    return NextResponse.json({ error: "无效的现场设备" }, { status: 400 });
  }
  const job = cloudMode() ? stopCloudAgentTask(id, agentId) : stopAgentTask(id);
  if (!job) return NextResponse.json({ error: "找不到该任务" }, { status: 404 });
  return NextResponse.json({ job });
}
