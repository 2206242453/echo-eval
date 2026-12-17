"use client";

import Link from "next/link";
import { formatBeijingTime } from "@/lib/beijing-time";
import { useEffect, useState, type FormEvent } from "react";
import { ChevronRight, Play, Square } from "lucide-react";
import { AGENT_GOAL_MAX_LENGTH, AGENT_RECENT_HISTORY_LIMIT, type AgentTaskSelection, type AgentTaskSummary, type AgentTaskView } from "@/lib/agent-task-types";
import { AgentTaskExecution } from "@/components/agent-task-execution";
import { CloudDeviceSelect, selectedCloudDevice, useCloudDevices } from "@/components/cloud-device-select";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";

const selectClassName = "block h-10 w-full rounded-md border border-input bg-background px-3 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-70";

type RecentTask = Pick<AgentTaskSummary, "id" | "task" | "startedAt" | "goal">;

function taskUrl(agentId: string, id?: string) {
  const params = new URLSearchParams();
  if (agentId) params.set("agentId", agentId);
  if (id) params.set("id", id);
  return params.size ? `/api/agent-tasks?${params}` : "/api/agent-tasks";
}

async function requestJob(url: string, options?: RequestInit): Promise<AgentTaskView | null> {
  const response = await fetch(url, { ...options, cache: "no-store" });
  const body = await response.json().catch(() => null) as { job?: AgentTaskView | null; error?: string } | null;
  if (!response.ok || !body || !("job" in body)) throw new Error(body?.error || `读取任务状态失败（${response.status}）`);
  return body.job ?? null;
}

function isActive(job: AgentTaskView | null) {
  return job?.status === "queued" || job?.status === "running";
}

function RecentAgentHistory({ tasks }: { tasks: RecentTask[] }) {
  return (
    <Card className="flex min-h-0 flex-col overflow-hidden md:flex-1">
      <CardHeader className="flex shrink-0 flex-row items-center justify-between space-y-0 border-b px-4 py-3 sm:px-5">
        <CardTitle>历史任务</CardTitle>
        <Button asChild variant="ghost" size="sm" className="h-7 px-2 text-xs">
          <Link href="/agent-task/history">查看全部</Link>
        </Button>
      </CardHeader>
      {tasks.length ? (
        <ul aria-label="近期探索任务" className="min-h-0 flex-1 divide-y overflow-y-auto overscroll-y-contain">
          {tasks.map((task) => (
            <li key={task.id}>
              <Link
                href={`/agent-task/history/${task.id}`} prefetch={false}
                className="flex items-center justify-between gap-2 px-4 py-2.5 hover:bg-muted/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring sm:px-5"
              >
                <div className="min-w-0 space-y-0.5">
                  <p className="truncate text-sm font-medium">{task.task}</p>
                  <time dateTime={task.startedAt} title="开始时间（北京时间）" className="block text-xs tabular-nums text-muted-foreground">
                    {formatBeijingTime(task.startedAt)}
                  </time>
                  {task.goal && (
                    <p className="line-clamp-2 break-words text-xs text-muted-foreground" title={task.goal}>目标 · {task.goal}</p>
                  )}
                </div>
                <ChevronRight className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
              </Link>
            </li>
          ))}
        </ul>
      ) : (
        <p className="px-4 py-3 text-sm text-muted-foreground sm:px-5">暂无已结束的任务。</p>
      )}
    </Card>
  );
}

export function AgentTaskClient({ apps, cloud, initialHistory }: { apps: string[]; cloud: boolean; initialHistory: RecentTask[] }) {
  const [scope, setScope] = useState<AgentTaskSelection["scope"]>("home");
  const [app, setApp] = useState("");
  const [useTextInterface, setUseTextInterface] = useState(true);
  const [goal, setGoal] = useState("");
  const [history, setHistory] = useState(initialHistory);
  const [job, setJob] = useState<AgentTaskView | null>(null);
  const [loading, setLoading] = useState(true);
  const [operation, setOperation] = useState<"start" | "stop" | null>(null);
  const [actionError, setActionError] = useState("");
  const [connectionError, setConnectionError] = useState("");
  const [pickedId, setPickedId] = useState("");
  const { devices, loadError } = useCloudDevices(cloud);
  const supportedDevices = (devices ?? []).filter(({ enabled, online, deviceOk, agentTask }) =>
    enabled && online && deviceOk && agentTask,
  );
  const active = isActive(job);
  const activeId = active ? job?.id : undefined;
  const selectedDevice = selectedCloudDevice(supportedDevices, pickedId);
  const agentId = pickedId || selectedDevice?.agentId || "";
  const needsUpdate = selectedDevice && (!selectedDevice.agentTaskCoverage ||
    ((goal.trim() || !useTextInterface) && !selectedDevice.agentTaskOptions));
  const canStart = !loading && !operation && !active && (scope !== "app" || apps.includes(app)) &&
    (!cloud || (selectedDevice && !needsUpdate));
  const deviceHelp = loadError ? "暂时无法读取现场设备，正在重连。"
    : !devices ? "正在读取现场设备…"
    : !supportedDevices.length ? "暂无可用设备。请更新并启动支持范围评测的现场 Agent，再连接 S50。"
    : needsUpdate && !active ? "请更新现场 Agent 以支持所选评测范围和输入方式。"
    : !selectedDevice ? "请选择现场设备查看或启动任务。"
    : undefined;

  useEffect(() => {
    if (!job || isActive(job)) return;
    const { id, task, startedAt, goal } = job;
    setHistory((previous) => previous[0]?.id === id ? previous : [
      { id, task, startedAt, goal }, ...previous.filter((entry) => entry.id !== id),
    ].sort((a, b) => Date.parse(b.startedAt) - Date.parse(a.startedAt)).slice(0, AGENT_RECENT_HISTORY_LIMIT));
  }, [job]);

  useEffect(() => {
    if (cloud && !agentId) return;
    // Keep the first automatic selection stable when other devices connect.
    if (cloud) setPickedId(agentId);
    const controller = new AbortController();
    requestJob(taskUrl(agentId), { signal: controller.signal }).then((current) => {
      if (controller.signal.aborted) return;
      setJob(current);
      setUseTextInterface(current?.useTextInterface ?? true);
      setGoal(current?.goal ?? "");
      setScope(current?.selection?.scope ?? "home");
      setApp(current?.selection?.scope === "app" && apps.includes(current.selection.app) ? current.selection.app : "");
    }).catch((err: Error) => {
      if (!controller.signal.aborted) setConnectionError(err.message);
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [apps, cloud, agentId]);

  useEffect(() => {
    if (!activeId || operation) return;
    const controller = new AbortController();
    const url = taskUrl(agentId, activeId);
    let timer: ReturnType<typeof setTimeout> | undefined;

    async function poll() {
      try {
        const current = await requestJob(url, { signal: controller.signal });
        if (controller.signal.aborted) return;
        setJob((previous) => previous?.id === activeId && isActive(previous) ? current : previous);
        setConnectionError("");
        if (!isActive(current)) return;
      } catch {
        if (!controller.signal.aborted) setConnectionError("暂时无法更新执行记录，正在重连。");
      }
      if (!controller.signal.aborted) timer = setTimeout(poll, 1000);
    }

    void poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [activeId, agentId, operation]);

  async function start(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canStart) return;
    setOperation("start");
    setActionError("");
    try {
      const current = await requestJob("/api/agent-tasks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope, goal, useTextInterface, app: scope === "app" ? app : undefined, agentId: cloud ? selectedDevice?.agentId : undefined }),
      });
      if (!current) throw new Error("启动后未收到任务记录");
      setJob(current);
      setConnectionError("");
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      setOperation(null);
    }
  }

  async function stop() {
    if (!activeId || operation || job?.stopRequested) return;
    setOperation("stop");
    setActionError("");
    try {
      setJob(await requestJob(taskUrl(agentId, activeId), { method: "DELETE" }));
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      setOperation(null);
    }
  }

  return (
    <div className="grid min-h-0 min-w-0 flex-1 grid-rows-[fit-content(43%)_minmax(0,1fr)] gap-4 md:grid-cols-[minmax(15rem,0.8fr)_minmax(0,1.65fr)] md:grid-rows-[minmax(0,1fr)] md:gap-5">
      <div className="flex min-h-0 flex-col gap-4 overflow-y-auto">
      <Card className="shrink-0">
        <CardHeader className="p-4 sm:p-5">
          <CardTitle>评测范围</CardTitle>
          <CardDescription>先进入所选范围，再根据 S50 截图测试可见操作。</CardDescription>
        </CardHeader>
        <CardContent className="px-4 pb-4 sm:px-5 sm:pb-5">
          <form className="space-y-3 md:space-y-4" onSubmit={start}>
            {cloud && <CloudDeviceSelect id="agent-task-device" label="现场设备" devices={supportedDevices}
              value={selectedDevice?.agentId ?? ""} disabled={operation !== null || !supportedDevices.length}
              help={deviceHelp} onChange={(id) => {
                setLoading(true);
                setJob(null);
                setActionError("");
                setConnectionError("");
                setPickedId(id);
              }} />}
            <fieldset disabled={loading || active || operation !== null} className="grid grid-cols-2 gap-3 md:grid-cols-1">
              <div className={scope === "app" ? "min-w-0 space-y-1.5" : "col-span-full space-y-1.5"}>
                <Label htmlFor="agent-task-scope">评测对象</Label>
                <select id="agent-task-scope" className={selectClassName} value={scope}
                  onChange={(event) => setScope(event.target.value as AgentTaskSelection["scope"])}>
                  <option value="home">S50 首页</option>
                  <option value="settings">S50 设置</option>
                  <option value="app" disabled={!apps.length}>指定 App</option>
                </select>
              </div>
              {scope === "app" && (
                <div className="min-w-0 space-y-1.5">
                  <Label htmlFor="agent-task-app">应用</Label>
                  <select id="agent-task-app" className={selectClassName} value={app} onChange={(event) => setApp(event.target.value)} required>
                    <option value="" disabled>请选择 App</option>
                    {apps.map((name) => <option key={name} value={name}>{name}</option>)}
                  </select>
                </div>
              )}
              <div className="col-span-full space-y-1">
                <Label htmlFor="agent-task-goal">任务目标（可选）</Label>
                <textarea id="agent-task-goal" rows={2} maxLength={AGENT_GOAL_MAX_LENGTH}
                  className="block w-full rounded-md border border-input bg-background p-2 text-sm"
                  value={goal} onChange={(event) => setGoal(event.target.value)} />
              </div>
              <label className="col-span-full flex items-center gap-2 text-sm">
                <input type="checkbox" checked={useTextInterface} onChange={(event) => setUseTextInterface(event.target.checked)} />
                使用 S50 文字接口（ADB）
              </label>
            </fieldset>
            <div className="flex flex-wrap gap-2">
              <Button type="submit" disabled={!canStart}>
                <Play className="size-4" aria-hidden="true" />{operation === "start" ? "正在启动…" : "开始执行"}
              </Button>
              {active && <Button type="button" variant="outline" disabled={operation !== null || job?.stopRequested} onClick={() => void stop()}>
                <Square className="size-4" aria-hidden="true" />{operation === "stop" || job?.stopRequested ? "正在停止…" : "停止任务"}
              </Button>}
            </div>
            {actionError && <p role="alert" className="[overflow-wrap:anywhere] text-sm text-destructive">{actionError}</p>}
          </form>
        </CardContent>
      </Card>
      <RecentAgentHistory tasks={history} />
      </div>

      <AgentTaskExecution job={job} loading={loading && (!cloud || !!agentId)} connectionError={connectionError} />
    </div>
  );
}
