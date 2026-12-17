"use client";

import Link from "next/link";
import { useEffect, useId, useMemo, useRef, useState, type FormEvent, type PointerEvent } from "react";
import { ArrowUpRight, Pencil, RefreshCw } from "lucide-react";
import { formatBeijingTime } from "@/lib/beijing-time";
import { utteranceSuccessRule } from "@/lib/job-case-status";
import { controlLatencyKeys, DASHBOARD_NOTE_MAX_LENGTH, type DashboardKind, type DashboardMetric, type DashboardResult, type DashboardRun } from "@/lib/evaluation-dashboard-types";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";

type Series = { key: DashboardMetric; label: string; color: string };
type TrendConfig = {
  title: string;
  description: string;
  unit: "%" | "秒" | "ms" | "分";
  ticks?: number[];
  series: Series[];
  optional?: boolean;
  includeTitleInColumns?: boolean;
};

function controlTrend(title: string, description: string, keys: Record<"fast" | "slow", DashboardMetric>): TrendConfig {
  return { title, description, unit: "ms", includeTitleInColumns: true, series: [
    { key: keys.fast, label: "快路径", color: "#059669" },
    { key: keys.slow, label: "慢路径", color: "#d2661d" },
  ] };
}

const charts: Record<DashboardKind, TrendConfig[]> = {
  "sec-control": [
    { title: "语料成功率", description: `按语料分类统计。${utteranceSuccessRule}`, unit: "%", ticks: [0, 25, 50, 75, 100], series: [
      { key: "fastSuccess", label: "快路径", color: "#059669" },
      { key: "slowSuccess", label: "慢路径", color: "#d2661d" },
    ] },
    { title: "平均 ASR 尾字时延", description: "秒控语音 · 按有效语料逐句求平均", unit: "ms", series: [
      { key: "asrTail", label: "平均 ASR 尾字时延", color: "#0369a1" },
    ] },
    controlTrend("端侧操控时延（语音）", "ASR 终稿 → 目标动作开始", controlLatencyKeys.deviceVoice),
    controlTrend("端侧操控时延（ADB 文字）", "开始意图处理 → 目标动作开始", controlLatencyKeys.deviceText),
    controlTrend("端到端操控时延（语音）", "播放结束后设备取时 → 目标动作开始", controlLatencyKeys.endToEnd),
    { title: "历史实测平均时延", description: "按当时的时延口径展示", unit: "秒", optional: true, series: [
      { key: "fastLatency", label: "快路径", color: "#059669" },
      { key: "slowLatency", label: "慢路径", color: "#d2661d" },
    ] },
  ],
  "dialogue-voice": [
    { title: "问答成功率", description: "问答成功轮数 ÷ 计划轮数", unit: "%", ticks: [0, 25, 50, 75, 100], series: [
      { key: "qaSuccess", label: "问答成功率", color: "#059669" },
    ] },
    { title: "ASR 准确率", description: "按参考字符数加权", unit: "%", series: [
      { key: "asrAccuracy", label: "全量", color: "#0369a1" },
      { key: "successAsr", label: "问答成功轮", color: "#059669" },
    ] },
    { title: "文本回复质量", description: "按已评分轮次计算均值", unit: "分", ticks: [0, 25, 50, 75, 100], series: [
      { key: "replyQuality", label: "回复质量", color: "#7c3aed" },
    ] },
    { title: "ASR 首字时延", description: "从问句首字到首个正文识别事件", unit: "ms", series: [
      { key: "asrFirst", label: "ASR 首字", color: "#0369a1" },
    ] },
    { title: "端到端首音时延", description: "问答成功轮 · 从问句尾音算起", unit: "ms", optional:true, series: [
      { key: "firstOutput", label: "设备首播", color: "#7c3aed" },
      { key: "firstAudio", label: "录音首音", color: "#d2661d" },
    ] },
    { title: "平均语音质量", description: "播报 MOS 按轮，端到端 MOS 按场", unit: "分", ticks: [0, 1, 2, 3, 4, 5], series: [
      { key: "ttsMos", label: "TTS 播报 MOS", color: "#0369a1" },
      { key: "dialogueMos", label: "端到端 MOS", color: "#7c3aed" },
    ] },
  ],
};
const evaluationKinds = [{ key: "sec-control", label: "秒控" }, { key: "dialogue-voice", label: "主对话" }] as const;
const limits = [{ label: "全部", count: Infinity }, { label: "最近 5 次", count: 5 }, { label: "最近 10 次", count: 10 }];
const decimal = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const seconds = new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 3, maximumFractionDigits: 3 });
const axisNumber = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 3 });
const plotInset = { left: 63, right: 15, top: 16, bottom: 34 };

function labelOf(run: DashboardRun, key: DashboardMetric, unit: TrendConfig["unit"]) {
  const sample = run.metrics[key];
  if (!sample) return "—";
  const formatter = unit === "秒" ? seconds : decimal;
  const value = formatter.format(sample.value);
  const suffix = unit === "%" ? "%" : " " + unit;
  const summary = value + suffix + (sample.samples ? "（" + sample.samples + "）" : "");
  if (unit !== "ms" && unit !== "秒") return summary;
  return <>
    <span>平均 {summary}</span>
    <span className="mt-0.5 flex flex-wrap gap-x-3 font-normal text-muted-foreground">
      {(["p50", "p90"] as const).map(stat => <span key={stat} className="whitespace-nowrap">
        {stat.toUpperCase()} {sample[stat] == null ? "—" : formatter.format(sample[stat]) + suffix}
      </span>)}
    </span>
  </>;
}

function timeLabel(at: number, span: number) {
  const text = formatBeijingTime(at, { seconds: span < 5 * 60 * 1000 });
  return span >= 24 * 60 * 60 * 1000 ? text.slice(5, 10) : text.slice(11);
}

function axisValues(config: TrendConfig, runs: DashboardRun[]) {
  if (config.ticks) return config.ticks;
  const values = runs.flatMap((run) => config.series.flatMap(({ key }) => run.metrics[key]?.value ?? []));
  const low = Math.min(0, ...values);
  const high = Math.max(0, ...values);
  const range = high - low || 1;
  const power = 10 ** Math.floor(Math.log10(range / 4));
  const step = ([1, 2, 2.5, 5, 10].find((tick) => tick * power >= range / 4) ?? 10) * power;
  const bottom = Math.floor(low / step);
  const top = Math.max(bottom + 1, Math.ceil(high / step));
  return Array.from({ length: top - bottom + 1 }, (_, index) => (bottom + index) * step);
}

function position(at: number, from: number, to: number) {
  return from === to ? 0.5 : (at - from) / (to - from);
}

function drawChart(canvas: HTMLCanvasElement, runs: DashboardRun[], config: TrendConfig, activeAt: number | undefined) {
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (width < 90 || height < 70) return;
  const context = canvas.getContext("2d");
  if (!context) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  context.scale(ratio, ratio);
  const { left, right, top, bottom } = plotInset;
  const plotWidth = width - left - right;
  const plotHeight = height - top - bottom;
  const ticks = axisValues(config, runs);
  const firstAt = runs[0].at;
  const lastAt = runs[runs.length - 1].at;
  const x = (at: number) => left + position(at, firstAt, lastAt) * plotWidth;
  const y = (value: number) => top + (1 - position(value, ticks[0], ticks[ticks.length - 1])) * plotHeight;
  context.lineWidth = 1;
  context.font = "11px system-ui, sans-serif";
  context.fillStyle = "#64748b";
  context.textAlign = "right";
  context.textBaseline = "middle";
  for (const tick of ticks) {
    const py = y(tick);
    context.strokeStyle = "#e2e8f0";
    context.beginPath();
    context.moveTo(left, py);
    context.lineTo(width - right, py);
    context.stroke();
    const formatted = axisNumber.format(tick);
    context.fillText(formatted + (config.unit === "%" ? "%" : " " + config.unit), left - 9, py);
  }

  context.textAlign = "center";
  const columns = width < 400 ? 3 : 5;
  for (let index = 0; index < columns; index++) {
    if (firstAt === lastAt && index > 0) break;
    const at = firstAt + (lastAt - firstAt) * index / (columns - 1);
    const px = x(at);
    context.fillText(timeLabel(at, lastAt - firstAt), Math.min(width - 22, px), height - 13);
  }

  if (activeAt !== undefined) {
    context.strokeStyle = "#94a3b8";
    context.setLineDash([3, 4]);
    context.beginPath();
    context.moveTo(x(activeAt), top);
    context.lineTo(x(activeAt), height - bottom);
    context.stroke();
    context.setLineDash([]);
  }

  for (const { key, color } of config.series) {
    const points = runs.map((run) => {
      const value = run.metrics[key]?.value;
      return value === undefined ? null : { x: x(run.at), y: y(value), active: run.at === activeAt };
    });
    context.strokeStyle = color;
    context.lineWidth = 2;
    context.beginPath();
    let connected = false;
    for (const point of points) {
      if (!point) {
        connected = false;
      } else {
        if (connected) context.lineTo(point.x, point.y);
        else context.moveTo(point.x, point.y);
        connected = true;
      }
    }
    context.stroke();
    for (const point of points) {
      if (!point) continue;
      context.beginPath();
      context.fillStyle = color;
      context.arc(point.x, point.y, point.active ? 5 : 3, 0, 2 * Math.PI);
      context.fill();
      context.lineWidth = 1.5;
      context.strokeStyle = "#fff";
      context.stroke();
    }
  }
}

function TaskNote({ run, disabled, onSave }: {
  run: DashboardRun;
  disabled: boolean;
  onSave: (id: string, note: string) => void;
}) {
  const modal = useRef<HTMLDialogElement>(null);
  const title = useId();
  const field = useId();
  const [editing, setEditing] = useState<DashboardRun>();
  const [draft, setDraft] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!editing || saving) return;
    setSaving(true);
    setError("");
    try {
      const response = await fetch(`/api/evaluation-dashboard/${encodeURIComponent(editing.id)}/note`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ note: draft }),
      });
      const body = await response.json().catch(() => null) as { note?: string; error?: string } | null;
      if (!response.ok || typeof body?.note !== "string") throw new Error(body?.error ?? "备注保存失败，请重试。");
      onSave(editing.id, body.note);
      modal.current?.close();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "备注保存失败，请重试。");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="mt-2 flex items-start justify-end gap-2 border-t pt-2">
      <p className="line-clamp-2 min-w-0 self-center whitespace-pre-wrap break-words text-right text-[11px] italic leading-4 text-muted-foreground" title={run.note}>
        {run.note || "暂无备注"}
      </p>
      <Button
        type="button" variant="ghost" size="sm" className="h-7 shrink-0 px-2 text-xs"
        disabled={disabled} aria-haspopup="dialog"
        onClick={() => {
          setEditing(run);
          setDraft(run.note);
          setError("");
          modal.current?.showModal();
        }}
      >
        <Pencil className="size-3" aria-hidden="true" />{run.note ? "编辑备注" : "添加备注"}
      </Button>
      <dialog
        ref={modal}
        aria-labelledby={title}
        onCancel={(event) => { if (saving) event.preventDefault(); }}
        onClose={() => setEditing(undefined)}
        className="fixed inset-0 m-auto w-[min(92vw,30rem)] max-w-none rounded-xl border bg-card p-5 text-card-foreground shadow-xl backdrop:bg-slate-950/55"
      >
        <form onSubmit={save} className="space-y-3">
          <div>
            <h3 id={title} className="text-base font-semibold">任务备注</h3>
            <p className="mt-1 break-words text-xs text-muted-foreground">{editing?.datasetName}</p>
          </div>
          <label htmlFor={field} className="sr-only">备注内容</label>
          <textarea
            id={field} rows={5} maxLength={DASHBOARD_NOTE_MAX_LENGTH} value={draft}
            onChange={(event) => setDraft(event.target.value)} disabled={saving} autoFocus
            placeholder="例如，使用的设备版本、执行环境或异常现象"
            className="block w-full resize-y rounded-md border border-input bg-background p-3 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          />
          <div className="flex min-w-0 justify-between gap-3 text-xs text-muted-foreground">
            <span>清空后保存可移除备注。</span>
            <span className="tabular-nums">{draft.length}/{DASHBOARD_NOTE_MAX_LENGTH}</span>
          </div>
          {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" size="sm" disabled={saving} onClick={() => modal.current?.close()}>取消</Button>
            <Button type="submit" size="sm" disabled={saving}>{saving ? "保存中…" : "保存备注"}</Button>
          </div>
        </form>
      </dialog>
    </div>
  );
}

function Trend({ runs, config, activeIndex, onSelect, onNoteSave, loading }: {
  runs: DashboardRun[];
  config: TrendConfig;
  activeIndex: number;
  onSelect: (index: number) => void;
  onNoteSave: (id: string, note: string) => void;
  loading: boolean;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const { title, description, series } = config;
  const hasData = runs.some((run) => series.some(({ key }) => run.metrics[key] !== undefined));
  const selected = runs[activeIndex];

  useEffect(() => {
    const element = canvas.current;
    if (!element || !hasData) return;
    const redraw = () => drawChart(element, runs, config, selected.at);
    redraw();
    const resize = new ResizeObserver(redraw);
    resize.observe(element);
    return () => resize.disconnect();
  }, [config, hasData, runs, selected.at]);

  function selectAtPointer(event: PointerEvent<HTMLCanvasElement>) {
    const rect = event.currentTarget.getBoundingClientRect();
    const width = rect.width - plotInset.left - plotInset.right;
    if (width <= 0) return;
    const fraction = (event.clientX - rect.left - plotInset.left) / width;
    const first = runs[0].at;
    const last = runs[runs.length - 1].at;
    const at = first + (last - first) * fraction;
    let nearest = 0;
    for (let index = 1; index < runs.length; index++) {
      if (Math.abs(at - runs[index].at) < Math.abs(at - runs[nearest].at)) nearest = index;
    }
    onSelect(nearest);
  }

  return (
    <Card className="flex min-w-0 flex-col overflow-hidden">
      <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2 px-5 pt-5">
        <div>
          <h2 className="text-base font-semibold">{title}</h2>
          <p className="mt-1 text-xs text-muted-foreground">{description}</p>
        </div>
        <ul aria-label="图例" className="flex gap-3 text-xs text-muted-foreground">
          {series.map(({ key, color, label }) => (
            <li key={key} className="flex items-center gap-1.5">
              <span className="size-2 shrink-0 rounded-full" style={{ backgroundColor: color }} />{label}
            </li>
          ))}
        </ul>
      </div>
      {hasData ? (
        <div className="px-2 pt-3 sm:px-3">
          <canvas
            ref={canvas}
            tabIndex={0}
            aria-label={`${title}趋势，横轴为北京时间，按左右方向键查看任务`}
            onPointerMove={selectAtPointer}
            onPointerDown={selectAtPointer}
            onKeyDown={(event) => {
              if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
              event.preventDefault();
              onSelect(Math.min(runs.length - 1, Math.max(0, activeIndex + (event.key === "ArrowLeft" ? -1 : 1))));
            }}
            className="block h-[248px] w-full rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:h-[280px]"
          />
        </div>
      ) : (
        <p className="grid h-[248px] place-items-center px-5 text-center text-sm text-muted-foreground sm:h-[280px]">
          当前任务范围暂无{title}样本。
        </p>
      )}
      <div className="mt-auto border-t bg-muted/30 px-5 py-3 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
          <time className="tabular-nums text-muted-foreground">{formatBeijingTime(selected.at, { seconds: false })}</time>
          <Link href={`/runs/${selected.id}`} prefetch={false} className="inline-flex min-w-0 items-center gap-1 font-medium text-primary hover:underline">
            <span className="truncate" title={selected.datasetName}>{selected.datasetName}</span>
            <ArrowUpRight className="size-3 shrink-0" aria-hidden="true" />
          </Link>
        </div>
        <dl className="mt-2 flex flex-wrap gap-x-5 gap-y-1">
          {series.map(({ key, label }) => (
            <div key={key} className="flex flex-wrap items-baseline gap-x-1.5">
              <dt className="text-muted-foreground">{label}</dt>
              <dd className="font-medium tabular-nums">{labelOf(selected, key, config.unit)}</dd>
            </div>
          ))}
        </dl>
        <TaskNote run={selected} disabled={loading} onSave={onNoteSave} />
      </div>
    </Card>
  );
}

function HistoryTable({ runs, configs }: { runs: DashboardRun[]; configs: TrendConfig[] }) {
  const columns = configs.flatMap(({ title, series, unit, includeTitleInColumns }) => series.map((item) => ({
    ...item, unit, heading: includeTitleInColumns || (series.length > 1 && unit !== "ms" && title !== "平均语音质量")
      ? title + " · " + item.label : item.label,
  }))).filter((column,i,all)=>all.findIndex(c=>c.key===column.key)===i);
  const showAttempt = runs.some((run) => run.attempt !== undefined);
  return (
    <Card className="overflow-hidden">
      <details>
        <summary className="cursor-pointer px-5 py-4 text-sm font-semibold">逐任务数据</summary>
        <div className="max-h-96 overflow-auto border-t">
          <table className="w-full min-w-[820px] text-left text-xs tabular-nums">
            <thead className="sticky top-0 bg-card text-muted-foreground">
              <tr>{["任务开始（北京时间）", "任务", ...(showAttempt ? ["执行批次"] : []), ...columns.map((column) => column.heading), "备注"].map((label) =>
                <th key={label} scope="col" className="whitespace-nowrap px-4 py-3 font-medium">{label}</th>)}</tr>
            </thead>
            <tbody>
              {[...runs].reverse().map((run) => (
                <tr key={run.id} className="border-t">
                  <td className="whitespace-nowrap px-4 py-2.5">{formatBeijingTime(run.at)}</td>
                  <td className="max-w-64 px-4 py-2.5">
                    <Link href={`/runs/${run.id}`} prefetch={false} className="break-words font-medium text-primary hover:underline">{run.datasetName}</Link>
                  </td>
                  {showAttempt && <td className="whitespace-nowrap px-4 py-2.5">{run.attempt ?? "—"}</td>}
                  {columns.map(({ key, unit }) =>
                    <td key={key} className="whitespace-nowrap px-4 py-2.5">{labelOf(run, key, unit)}</td>,
                  )}
                  <td className="max-w-52 px-4 py-2.5">
                    <span className="line-clamp-2 whitespace-pre-wrap break-words text-right text-[11px] italic text-muted-foreground" title={run.note}>{run.note || "—"}</span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </Card>
  );
}

export function EvaluationDashboard() {
  const [kind, setKind] = useState<DashboardKind>("sec-control");
  const [response, setResponse] = useState<DashboardResult>();
  const [message, setMessage] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [count, setCount] = useState(Infinity);
  const [activeId, setActiveId] = useState<string>();
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setMessage("");
    fetch("/api/evaluation-dashboard?kind=" + kind, { cache: "no-store", signal: controller.signal })
      .then(async (result) => {
        if (!result.ok) throw new Error("暂时无法读取评测结果。");
        const data = await result.json() as DashboardResult;
        if (!controller.signal.aborted) setResponse(data);
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setMessage(error instanceof Error ? error.message : "暂时无法读取评测结果。");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [kind, refresh]);

  const runs = useMemo(() => {
    const all = response?.runs ?? [];
    return all.slice(Math.max(0, all.length - count));
  }, [response, count]);
  const selected = runs.findIndex((run) => run.id === activeId);
  const activeIndex = selected < 0 ? runs.length - 1 : selected;
  const configs = charts[kind].filter((config) => !config.optional || runs.some((run) =>
    config.series.some(({ key }) => run.metrics[key] !== undefined)));

  function updateNote(id: string, note: string) {
    setResponse((value) => value && { ...value, runs: value.runs.map((run) => run.id === id ? { ...run, note } : run) });
  }

  return (
    <section className="space-y-4" aria-label="评测趋势" data-dialogue-view={kind==="dialogue-voice" || undefined}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <div role="group" aria-label="评测类型" className="inline-flex rounded-lg border bg-card p-0.5">
            {evaluationKinds.map(({ key, label }) => (
              <Button key={key} type="button" size="sm" aria-pressed={kind === key}
                variant={kind === key ? "secondary" : "ghost"}
                onClick={() => {
                  if (kind === key) return;
                  setResponse(undefined); setMessage(""); setLoading(true); setActiveId(undefined); setKind(key);
                }}>{label}</Button>
            ))}
          </div>
          <p className="mt-1 text-xs text-muted-foreground">{response ? `${runs.length} 个任务 · 北京时间` : "已结束任务 · 北京时间"}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div role="group" aria-label="任务范围" className="flex rounded-lg border bg-card p-0.5">
            {limits.map((limit) => (
              <Button
                type="button" key={limit.label} size="sm" aria-pressed={count === limit.count}
                variant={count === limit.count ? "secondary" : "ghost"}
                onClick={() => { setCount(limit.count); setActiveId(undefined); }}
                className="h-7 px-2.5 text-xs"
              >{limit.label}</Button>
            ))}
          </div>
          <Button type="button" variant="outline" size="sm" disabled={loading} onClick={() => setRefresh((value) => value + 1)}>
            <RefreshCw className={`size-3.5 ${loading ? "animate-spin" : ""}`} aria-hidden="true" />刷新
          </Button>
        </div>
      </div>
      {message || response?.warning ? <p role="alert" className="text-sm text-destructive">{message || response?.warning}</p> : null}
      {runs.length ? (
        <>
          {kind==="dialogue-voice" && <p className="text-xs text-muted-foreground">首字、首音、文本和外放 MOS 按问答成功轮统计。无问答成功率的历史任务按原报告展示。</p>}
          <div className="grid gap-4 xl:grid-cols-2">
            {configs.map((config) => (
              <Trend key={config.title} runs={runs} config={config} activeIndex={activeIndex}
                onSelect={(index) => setActiveId(runs[index].id)} loading={loading} onNoteSave={updateNote} />
            ))}
          </div>
          <HistoryTable runs={runs} configs={configs} />
        </>
      ) : (
        <Card className="grid min-h-52 place-items-center px-6 py-10 text-center text-sm text-muted-foreground">
          {loading ? <p role="status">正在读取评测结果…</p> : <p>{message ? "刷新后可重新读取。" : kind === "sec-control" ? "暂无已结束的秒控评测任务。" : "暂无已结束的主对话任务。"}</p>}
        </Card>
      )}
    </section>
  );
}
