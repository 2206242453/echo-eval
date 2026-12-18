import { NextResponse } from "next/server";
import { queueAgentEnvCheck, readAgentEnvCheck, validEnvCheckId } from "@/lib/agent-env-check";
import { getAgentState } from "@/lib/agent-state";
import { pendingUpdate } from "@/lib/assistant-update";
import { rejectCloudAdmin } from "@/lib/cloud-admin";
import { getCloudAgent, validAgentId } from "@/lib/cloud-agent-config";
import { cloudMode } from "@/lib/cloud-mode";
import { agentHasActiveJob } from "@/lib/jobs";
import { liveBusy } from "@/lib/live-session";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const json = (body: unknown, status = 200) => NextResponse.json(body, {
  status, headers: { "Cache-Control": "private, no-store" },
});

function rejectRequest(request: Request) {
  if (!cloudMode()) return json({ error: "现场 Agent 环境检查仅用于云端控制台" }, 404);
  return rejectCloudAdmin(request, new URL(request.url).origin);
}

export async function POST(request: Request) {
  const rejected = await rejectRequest(request);
  if (rejected) return rejected;
  const body = await request.json().catch(() => null);
  const { agentId } = body ?? {};
  if (!validAgentId(agentId)) return json({ error: "请选择有效的现场 Agent" }, 400);

  const agent = getCloudAgent(agentId);
  if (!agent) return json({ error: "现场 Agent 不存在" }, 404);
  if (!agent.enabled) return json({ error: "该现场 Agent 已停用" }, 409);
  const state = getAgentState(agentId);
  if (!state?.connectionId) return json({ error: "该现场 Agent 未在线，请启动后重试" }, 409);
  if (!state.envCheckSupported) return json({ error: "该现场 Agent 版本不支持环境检查，请更新现场端" }, 409);
  if (pendingUpdate(agentId)) return json({ error: "该设备正在更新语音助手，请稍后再试" }, 409);
  if (agentHasActiveJob(agentId, true)) return json({ error: "该现场 Agent 有排队或运行中的测试任务，请稍后再检查" }, 409);
  if (liveBusy(agentId)) return json({ error: "设备正在实时体验，请结束体验后再检查" }, 409);

  const check = queueAgentEnvCheck(agentId, state.connectionId);
  return check ? json(check, 201) : json({ error: "该现场 Agent 已有正在进行的环境检查" }, 409);
}

export async function GET(request: Request) {
  const rejected = await rejectRequest(request);
  if (rejected) return rejected;
  const query = new URL(request.url).searchParams;
  const agentId = query.get("agentId");
  const id = query.get("id");
  if (!validAgentId(agentId) || !validEnvCheckId(id)) return json({ error: "环境检查编号或现场 Agent 无效" }, 400);
  const check = readAgentEnvCheck(agentId, id, getAgentState(agentId)?.connectionId);
  return check ? json(check) : json({ error: "未找到该环境检查，结果可能已过期" }, 404);
}
