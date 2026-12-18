import { NextResponse } from "next/server";
import { cloudAgentDevice, listCloudAgentDevices } from "@/lib/agent-state";
import { rejectCloudAdmin } from "@/lib/cloud-admin";
import { createCloudAgent, deleteCloudAgent, updateCloudAgent, validAgentId, validAgentName } from "@/lib/cloud-agent-config";
import { cloudMode } from "@/lib/cloud-mode";
import { agentHasActiveJob } from "@/lib/jobs";
import { clearUpdate, lastUpdate, pendingUpdate } from "@/lib/assistant-update";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const json = (body: unknown, status = 200) => NextResponse.json(body, {
  status, headers: { "Cache-Control": "private, no-store" },
});

async function rejectRequest(req: Request) {
  if (!cloudMode()) return json({ error: "现场 Agent 配置仅用于云端控制台" }, 404);
  return rejectCloudAdmin(req, new URL(req.url).origin);
}

function invalidId() {
  return json({ error: "Agent 标识应以字母或数字开头，最多 64 个字符，可包含点、下划线和连字符" }, 400);
}

export async function GET(req: Request) {
  const rejected = await rejectRequest(req);
  if (rejected) return rejected;
  return json({ items: listCloudAgentDevices().map(device => ({
    ...device, assistantUpdate: lastUpdate(device.agentId),
  })) });
}

export async function POST(req: Request) {
  const rejected = await rejectRequest(req);
  if (rejected) return rejected;
  const body = await req.json().catch(() => null);
  const agentId = typeof body?.agentId === "string" ? body.agentId.trim() : undefined;
  const name = typeof body?.name === "string" ? body.name.trim() : undefined;
  if (!validAgentId(agentId)) return invalidId();
  if (!validAgentName(name)) return json({ error: "请输入不超过 80 个字符的设备名称" }, 400);
  const created = createCloudAgent(agentId, name);
  if (!created) return json({ error: "Agent 标识已存在" }, 409);
  return json({ item: cloudAgentDevice(created.item), token: created.token }, 201);
}

export async function PATCH(req: Request) {
  const rejected = await rejectRequest(req);
  if (rejected) return rejected;
  const body = await req.json().catch(() => null);
  const agentId = typeof body?.agentId === "string" ? body.agentId.trim() : undefined;
  if (!validAgentId(agentId)) return invalidId();
  const name = typeof body.name === "string" ? body.name.trim() : undefined;
  const { enabled, rotateToken } = body;
  if (body.name !== undefined && !validAgentName(name)) {
    return json({ error: "请输入不超过 80 个字符的设备名称" }, 400);
  }
  if (enabled !== undefined && typeof enabled !== "boolean") return json({ error: "启用状态无效" }, 400);
  if (rotateToken !== undefined && rotateToken !== true) return json({ error: "令牌轮换参数无效" }, 400);
  if ((rotateToken || enabled === false) && pendingUpdate(agentId)) {
    return json({ error: "该设备正在更新语音助手，请稍后操作" }, 409);
  }
  if (name === undefined && enabled === undefined && rotateToken === undefined) {
    return json({ error: "请选择要修改的设备设置" }, 400);
  }
  if (enabled === false && agentHasActiveJob(agentId, true)) {
    return json({ error: "现场 Agent 已绑定排队或运行中的任务，请先取消排队任务或等待运行结束" }, 409);
  }
  if (rotateToken && agentHasActiveJob(agentId)) {
    return json({ error: "现场 Agent 正在执行任务，请在任务结束后更换令牌" }, 409);
  }
  const updated = updateCloudAgent(agentId, { name, enabled, rotateToken });
  if (!updated) return json({ error: "设备不存在" }, 404);
  return json({ item: { ...cloudAgentDevice(updated.item), assistantUpdate: lastUpdate(agentId) }, token: updated.token });
}

export async function DELETE(req: Request) {
  const rejected = await rejectRequest(req);
  if (rejected) return rejected;
  const body = await req.json().catch(() => null);
  const agentId = typeof body?.agentId === "string" ? body.agentId.trim() : undefined;
  if (!validAgentId(agentId)) return invalidId();
  if (pendingUpdate(agentId)) return json({ error: "该设备正在更新语音助手，请稍后操作" }, 409);
  if (agentHasActiveJob(agentId, true)) {
    return json({ error: "现场 Agent 已绑定排队或运行中的任务，请先取消排队任务或等待运行结束" }, 409);
  }
  if (!deleteCloudAgent(agentId)) return json({ error: "设备不存在" }, 404);
  clearUpdate(agentId);
  return json({ ok: true });
}
