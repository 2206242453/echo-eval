import { rejectCloudAdmin } from "@/lib/cloud-admin";
import { cloudMode } from "@/lib/cloud-mode";
import { microphoneDownload } from "./download";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  if (!cloudMode()) return new Response("实时体验需要云端服务和现场 Agent", { status: 404 });
  const rejected = await rejectCloudAdmin(request, new URL(request.url).origin);
  if (rejected) return rejected;
  return microphoneDownload(request, process.env.ECHO_EVAL_PUBLIC_ORIGIN);
}
