"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type { JobMeta, JobPauseState } from "@/lib/jobs";

const pauseLabels: Record<JobPauseState, string> = {
  pausing: "等待暂停",
  paused: "已暂停",
  resuming: "正在继续",
};

export function RunStatusBadge({ status, completed, pauseState, recoveryState }: {
  status: string;
  completed?: boolean;
  pauseState?: JobPauseState;
  recoveryState?: JobMeta["recoveryState"];
}) {
  if (status === "scheduled") return <Badge variant="secondary">已预约</Badge>;
  if (recoveryState === "stop_pending") return <Badge variant="secondary">停止待确认</Badge>;
  if (recoveryState === "waiting_agent") return <Badge variant="secondary">等待重连</Badge>;
  if (pauseState) return <Badge variant="secondary">{pauseLabels[pauseState]}</Badge>;
  if (status === "running" || status === "queued") {
    return <Badge variant="running">{status === "running" ? "进行中" : "排队中"}</Badge>;
  }
  if (status === "cancelled") return <Badge variant="secondary">已停止</Badge>;
  if (completed) return <Badge variant="pass">已完成</Badge>;
  if (status === "error") return <Badge variant="fail">执行异常</Badge>;
  return <Badge variant="secondary">未完成</Badge>;
}

export function RunAutoRefresh({ enabled, interval = 1500 }: { enabled: boolean; interval?: number }) {
  const router = useRouter();
  useEffect(() => {
    if (!enabled) return;
    const timer = setInterval(() => router.refresh(), interval);
    return () => clearInterval(timer);
  }, [enabled, interval, router]);
  return null;
}

export function RunTaskControls({ job, phase, disabled, onUpdate, scheduled }: {
  scheduled?: boolean;
  job: Pick<JobMeta, "id" | "pauseSupported" | "pauseState" | "recoveryState">;
  phase?: string;
  disabled?: boolean;
  onUpdate?: (job: JobMeta) => void;
}) {
  const router = useRouter();
  const [pending, setPending] = useState<"pause" | "resume" | "stop" | null>(null);
  const [error, setError] = useState("");
  const wantsResume = job.pauseState === "pausing" || job.pauseState === "paused";
  const deviceDone = phase === "judging" || phase === "finished";
  const stopPending = job.recoveryState === "stop_pending";
  const busy = !!pending || disabled || stopPending;

  async function send(action: "pause" | "resume" | "stop") {
    setPending(action);
    setError("");
    try {
      const response = await fetch(`/api/runs/${encodeURIComponent(job.id)}${scheduled ? "?scheduleOnly=1" : ""}`, action === "stop"
        ? { method: "DELETE" }
        : { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action }) });
      const result = (await response.json()) as JobMeta;
      if (!response.ok) throw new Error(result.error || `任务操作失败（HTTP ${response.status}）`);
      if (onUpdate) onUpdate(result);
      else router.refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setPending(null);
    }
  }

  return (
    <div className="space-y-1">
      <RunAutoRefresh key={job.id} enabled={!onUpdate} interval={scheduled ? 15000 : undefined} />
      <div className="flex flex-wrap gap-2">
        {!scheduled && job.pauseSupported && (wantsResume || !deviceDone) && (
          <Button type="button" variant="outline" disabled={busy || job.pauseState === "resuming"}
            onClick={() => void send(wantsResume ? "resume" : "pause")}>
            {wantsResume ? "继续测试" : "暂停测试"}
          </Button>
        )}
        <Button type="button" variant={scheduled ? "outline" : "destructive"} disabled={busy} onClick={() => void send("stop")}>
          {scheduled ? (pending ? "取消中…" : "取消预约") : pending === "stop" || stopPending ? "正在停止…" : "停止测试"}
        </Button>
      </div>
      {stopPending ? <p role="status" className="text-xs text-muted-foreground">已提交停止指令，等待现场 Agent 确认。</p>
        : job.recoveryState === "waiting_agent"
          ? <p role="status" className="text-xs text-muted-foreground">现场 Agent 将在用例间等待，确认原任务后按最新指令执行。</p>
          : job.pauseState === "pausing" && <p role="status" className="text-xs text-muted-foreground">当前用例收尾后暂停。</p>}
      {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
    </div>
  );
}
