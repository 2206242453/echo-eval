import { NextResponse } from "next/server";
import { parseBeijingTimestamp } from "@/lib/beijing-time";
import { readDialogueDashboardMetrics, voiceAttempt } from "@/lib/cloud-voice-reports";
import { controlLatencyKeys, type DashboardMetric, type DashboardMetrics, type DashboardResult, type DashboardRun } from "@/lib/evaluation-dashboard-types";
import { readJobPathLatency, type LatencyMetric } from "@/lib/job-path-latency";
import { readJobsPathSuccess } from "@/lib/job-path-success";
import { listJobsForMetrics, readJobDashboardNote } from "@/lib/jobs";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  const kind = new URL(request.url).searchParams.get("kind") ?? "sec-control";
  if (kind !== "sec-control" && kind !== "dialogue-voice") {
    return NextResponse.json({ error: "无效的评测类型" }, { status: 400 });
  }
  const completed = listJobsForMetrics(...(kind === "sec-control" ? ["path-success", "path-latency"] as const : []))
    .flatMap((job) => {
      const jobKind = job.taskType ?? "sec-control";
      if (jobKind !== kind || job.demo || ["scheduled", "queued", "running"].includes(job.status)) return [];
      const at = parseBeijingTimestamp(job.startedAt ?? job.createdAt);
      return Number.isFinite(at) ? [{ job, at }] : [];
    })
    .sort((a, b) => a.at - b.at || a.job.id.localeCompare(b.job.id));

  const common = ({job, at}: (typeof completed)[number]) => ({
    id: job.id, datasetName: job.datasetName, at, note: readJobDashboardNote(job.id),
  });
  const runs: DashboardRun[] = [];
  let warning: string | undefined;
  if (kind === "dialogue-voice") {
    for (const entry of completed) {
      const attempt = entry.job.remote?.attempt ?? 1;
      const directory = voiceAttempt(entry.job.id, String(attempt));
      runs.push({ ...common(entry), attempt, metrics: directory ? readDialogueDashboardMetrics(directory) : {} });
    }
  } else if (completed.length) {
    const successRequest = readJobsPathSuccess(completed.map(({ job }) => job));
    const latencies = [];
    for (let offset = 0; offset < completed.length; offset += 3) {
      latencies.push(...await Promise.all(completed.slice(offset, offset + 3).map(({ job }) => readJobPathLatency(job))));
    }
    const response = await successRequest;
    if (response.status !== 200 || response.data.error || latencies.some(row => row.verdictsUnavailable)) {
      warning = "部分任务的逐句判定加载失败，成功率和操控时延统计不完整，请刷新重试。";
    }
    for (const [index, entry] of completed.entries()) {
      const metrics: DashboardMetrics = {};
      const counts = response.data.items?.[entry.job.id];
      const latency = latencies[index];
      function addLatency(key: DashboardMetric, {count, meanMs, p50Ms, p90Ms}: LatencyMetric, divisor = 1) {
        if (!count || meanMs == null || !Number.isFinite(meanMs)) return;
        metrics[key] = {
          value: meanMs / divisor, samples: `${count} 句`,
          p50: p50Ms == null ? null : p50Ms / divisor,
          p90: p90Ms == null ? null : p90Ms / divisor,
        };
      }
      for (const path of ["fast", "slow"] as const) {
        const success = counts?.[path];
        if (success && success.count > 0) {
          metrics[path === "fast" ? "fastSuccess" : "slowSuccess"] = {
            value: success.passed / success.count * 100, samples: `${success.passed}/${success.count} 句`,
          };
        }
        addLatency(path === "fast" ? "fastLatency" : "slowLatency", latency.legacyPaths[path], 1000);
      }
      if (latency.controlEndEvent === "action_start") {
        for (const series of ["deviceVoice", "deviceText", "endToEnd"] as const) {
          for (const path of ["fast", "slow"] as const) {
            addLatency(controlLatencyKeys[series][path], latency.control[series][path]);
          }
        }
      }
      addLatency("asrTail", latency.asrTail);
      runs.push({ ...common(entry), metrics });
    }
  }
  return NextResponse.json({ runs, warning } satisfies DashboardResult, { headers: { "Cache-Control": "no-store" } });
}
