import path from "node:path";
import { NextResponse } from "next/server";
import { pendingAgentEnvCheck } from "@/lib/agent-env-check";
import { pendingUpdate } from "@/lib/assistant-update";
import { getAgentState } from "@/lib/agent-state";
import { rejectCloudAdmin } from "@/lib/cloud-admin";
import { validAgentId } from "@/lib/cloud-agent-config";
import { cloudMode } from "@/lib/cloud-mode";
import { agentHasActiveJob } from "@/lib/jobs";
import { releaseLive, reserveLive } from "@/lib/live-session";
import { webDataRoot } from "@/lib/paths";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const json = (data: unknown, status = 200) => NextResponse.json(data, {
  status, headers: { "Cache-Control": "private, no-store" },
});

async function reject(req: Request) {
  if (!cloudMode()) return json({ error: "实时体验需要云端服务和现场 Agent" }, 404);
  return rejectCloudAdmin(req, new URL(req.url).origin);
}

export async function POST(req: Request) {
  const rejected = await reject(req);
  if (rejected) return rejected;
  const { agentId } = await req.json().catch(() => null) ?? {};
  if (!validAgentId(agentId)) return json({ error: "请选择现场设备" }, 400);
  const state = getAgentState(agentId);
  if (!state?.connectionId || !state.deviceOk) return json({ error: "设备离线或 S50 尚未连接" }, 409);
  if (!state.liveExperience) return json({ error: "请先更新并重启现场 Agent，当前版本不支持实时体验" }, 409);
  if (pendingUpdate(agentId)) return json({ error: "该设备正在更新语音助手，请稍后再试" }, 409);
  if (agentHasActiveJob(agentId, true) || pendingAgentEnvCheck(agentId, state.connectionId)) {
    return json({ error: "设备正在排队、执行测试或进行环境检查，请稍后再试" }, 409);
  }
  const session = reserveLive(agentId, state.connectionId, path.join(webDataRoot(), "wake-audio"));
  if (!session) return json({ error: "实时体验服务未就绪，请使用云端启动脚本" }, 503);
  return json(session, "error" in session ? 409 : 201);
}

export async function DELETE(req: Request) {
  const rejected = await reject(req);
  if (rejected) return rejected;
  const { id, token } = await req.json().catch(() => null) ?? {};
  if (typeof id !== "string" || typeof token !== "string") return json({ error: "缺少会话凭据" }, 400);
  return releaseLive(id, token) ? json({ ok: true }) : json({ error: "会话凭据无效" }, 403);
}
