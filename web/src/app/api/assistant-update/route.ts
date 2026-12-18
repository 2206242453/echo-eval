import { createHash, randomUUID } from "node:crypto";
import fs from "node:fs";
import { Readable, Transform } from "node:stream";
import { pipeline } from "node:stream/promises";
import { NextResponse } from "next/server";
import { apkPath, maxApkBytes, pendingUpdate, queueUpdate, updateDir } from "@/lib/assistant-update";
import { pendingAgentEnvCheck } from "@/lib/agent-env-check";
import { getAgentState } from "@/lib/agent-state";
import { rejectCloudAdmin } from "@/lib/cloud-admin";
import { validAgentId } from "@/lib/cloud-agent-config";
import { cloudMode } from "@/lib/cloud-mode";
import { agentHasActiveJob } from "@/lib/jobs";
import { liveBusy } from "@/lib/live-session";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";
const error = (message: string, status = 409) => NextResponse.json({ error: message }, { status });

function available(agentId: string, ip: string | null) {
  const state = getAgentState(agentId);
  if (!state?.connectionId || !state.deviceOk) return error("笔记本离线或 S50 尚未连接");
  if (!state.assistantUpdateSupported) return error("请先更新并重启笔记本 Agent");
  if ((state.s50Ip ?? null) !== ip) return error("S50 地址已变化，请刷新后重新确认设备");
  if (pendingUpdate(agentId)) return error("该设备已有语音助手更新进行中");
  if (agentHasActiveJob(agentId, true) || liveBusy(agentId) || pendingAgentEnvCheck(agentId, state.connectionId)) {
    return error("该设备有测试任务、实时体验或环境检查，请结束后再更新");
  }
  return state.connectionId;
}

export async function POST(req: Request) {
  if (!cloudMode()) return error("仅限云端控制台使用", 404);
  const rejected = await rejectCloudAdmin(req, new URL(req.url).origin);
  if (rejected) return rejected;
  const query = new URL(req.url).searchParams;
  const agentId = query.get("agentId");
  const s50Ip = query.get("s50Ip") || null;
  const name = query.get("name")?.trim();
  if (!validAgentId(agentId)) return error("请选择有效的设备", 400);
  if (!name || name.length > 255 || !/^[^/\\\x00-\x1f]+\.apk$/i.test(name) ||
      !req.body || req.headers.get("content-type") !== "application/vnd.android.package-archive") {
    return error("请选择一个有效的 .apk 文件", 400);
  }
  const length = Number(req.headers.get("content-length"));
  if (length > maxApkBytes) return error("APK 不能超过 256 MB", 413);
  const connectionId = available(agentId, s50Ip);
  if (typeof connectionId !== "string") return connectionId;

  const id = randomUUID();
  const file = apkPath(id);
  let queued = false;
  let size = 0;
  let signature = Buffer.alloc(0);
  const digest = createHash("sha256");
  try {
    fs.mkdirSync(updateDir(), { recursive: true, mode: 0o700 });
    await pipeline(
      Readable.fromWeb(req.body as Parameters<typeof Readable.fromWeb>[0]),
      new Transform({
        transform(chunk: Buffer, _, done) {
          size += chunk.length;
          if (size > maxApkBytes) return done(new Error("oversize"));
          if (signature.length < 4) signature = Buffer.concat([signature, chunk.subarray(0, 4 - signature.length)]);
          digest.update(chunk);
          done(null, chunk);
        },
      }),
      fs.createWriteStream(file, { flags: "wx", mode: 0o600 }),
    );
    if (size < 22 || (length && size !== length) || signature.toString("hex") !== "504b0304") {
      return error("APK 格式无效或上传不完整", 400);
    }
    // Another tab may have started a test while the browser was uploading.
    const current = available(agentId, s50Ip);
    if (typeof current !== "string") return current;
    if (current !== connectionId) return error("上传期间 Agent 已重新连接，请重新确认设备");
    const item = queueUpdate(agentId, { id, connectionId, s50Ip, name, size, sha256: digest.digest("hex") });
    if (!item) return error("该设备已有更新任务");
    queued = true;
    return NextResponse.json({ item }, { status: 201, headers: { "Cache-Control": "private, no-store" } });
  } catch {
    return size > maxApkBytes ? error("APK 不能超过 256 MB", 413) : error("上传失败，请检查连接和云端磁盘空间", 500);
  } finally {
    if (!queued) await fs.promises.rm(file, { force: true }).catch(() => {});
  }
}
