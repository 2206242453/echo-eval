import { NextResponse } from "next/server";
import { beijingIsoTimestamp } from "@/lib/beijing-time";
import { cloudMode } from "@/lib/cloud-mode";
import { repoRoot } from "@/lib/paths";
import fs from "fs";
import os from "os";
import path from "path";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET() {
  const root = repoRoot();
  const script = path.join(root, "scripts", "env_doctor.py");
  // Cursor Cloud agent workspaces live under /agent/… — not your Windows PC1.
  const cloudLike =
    root.includes("/agent/repos/") ||
    root.includes("\\agent\\repos\\") ||
    process.env.CURSOR_AGENT === "1" ||
    process.env.CURSOR_CLOUD_AGENT === "1";
  const payload = {
    ok: true,
    time: beijingIsoTimestamp(),
    cwd: process.cwd(),
    repoRoot: root,
    hostname: os.hostname(),
    platform: process.platform,
    node: process.version,
    // Behind Caddy, PORT is the private loopback listener.
    portHint: Number(process.env.ECHO_EVAL_WEB_PORT || process.env.PORT || 59372),
    hostRole: cloudMode() ? "cloud_control_plane" : cloudLike ? "cloud_agent" : "local_pc",
    hostLabel: cloudMode() ? "云端控制台" : cloudLike
      ? "云端 Agent（不是你的 Windows 本机）"
      : "本机 PC1",
    hasEnvDoctor: fs.existsSync(script),
    pythonHint: process.env.ECHO_EVAL_PYTHON || (process.platform === "win32" ? "python" : "python3"),
  };
  console.log(`[echo-eval][ping] ${JSON.stringify(payload)}`);
  return NextResponse.json(payload);
}
