"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import {
  ArrowUpLeft, AudioLines, CircleAlert, Clock3, Expand, ListOrdered, LoaderCircle,
  Mic, MonitorPlay, Radio, RefreshCw, Send, Shrink, Square, Tablet, Trash2, Volume2,
} from "lucide-react";
import { CloudDeviceSelect, selectedCloudDevice, useCloudDevices } from "@/components/cloud-device-select";
import { PageHeading } from "@/components/page-heading";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { formatBeijingTime } from "@/lib/beijing-time";
import type { CloudAgentDevice } from "@/lib/cloud-agent-config";
import { cn } from "@/lib/utils";
import { LiveView } from "./live-view";
import { LiveMicPanel } from "./live-mic-panel";

type Voice = { id: string; label: string };
type Entry = {
  id: number;
  time: string;
  message: string;
  kind: "error" | "done" | "sent" | "info";
};
const defaultVoice = { id: "zh-CN-XiaoxiaoNeural", label: "晓晓（女·温暖）" };
const micOff = { phase: "idle" as TalkPhase, seconds: 0, level: 0 };

function elapsedTime(seconds: number) {
  return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map((n) => String(n).padStart(2, "0")).join(":");
}

function useVoices() {
  const [voices, setVoices] = useState<Voice[]>([defaultVoice]);
  useEffect(() => {
    const controller = new AbortController();
    fetch("/api/tts/voices?curated=1&locale=zh-CN", { signal: controller.signal })
      .then((response) => response.ok ? response.json() : null)
      .then((data) => {
        if (!Array.isArray(data?.voices) || controller.signal.aborted) return;
        const options = data.voices.filter((v: Voice) => v?.id && v?.label && v.id !== defaultVoice.id);
        setVoices([defaultVoice, ...options]);
      })
      .catch(() => { /* The default voice and Windows SAPI remain available. */ });
    return () => controller.abort();
  }, []);
  return voices;
}

function availability(devices: CloudAgentDevice[] | null, selected: CloudAgentDevice | undefined, failed: boolean) {
  if (failed) return "无法获取现场设备，正在重试。";
  if (!devices) return "正在读取设备…";
  const online = devices.filter((item) => item.enabled && item.online);
  if (!online.length) return "没有在线设备，请先启动现场 Agent。";
  const connected = online.filter((item) => item.deviceOk);
  if (!connected.length) return "请在现场笔记本上连接 S50 并检查 ADB。";
  const supported = connected.filter((item) => item.liveExperience);
  if (!supported.length) return "请更新现场 Agent 并重启，以支持实时体验。";
  if (supported.every((item) => item.liveBusy)) return "现场设备正在使用中，请稍后再试。";
  if (!selected) return "请先选择一台空闲的现场设备。";
  return "";
}

export function LiveExperience() {
  const { devices, loadError } = useCloudDevices();
  const [pickedId, setPickedId] = useState("");
  const [current, setCurrent] = useState<CloudAgentDevice | null>(null);
  const [ready, setReady] = useState(false);
  const [canRefresh, setCanRefresh] = useState(false);
  const [canMic, setCanMic] = useState(false);
  const [micMode, setMicMode] = useState(false);
  const [input, setInput] = useState(micOff);
  const [pairing, setPairing] = useState({ paired: false, code: "" });
  const talk = useRef<EchoLiveTalk | null>(null);
  const [connectionStep, setConnectionStep] = useState("");
  const [idleSeconds, setIdleSeconds] = useState(0);
  const [metrics, setMetrics] = useState({ elapsed: 0, fps: 0 });
  const [stage, setStage] = useState("");
  const [problem, setProblem] = useState("");
  const [entries, setEntries] = useState<Entry[]>([]);
  const [text, setText] = useState("");
  const [voice, setVoice] = useState(defaultVoice.id);
  const [wake, setWake] = useState(true);
  const [expanded, setExpanded] = useState(false);
  const canvas = useRef<HTMLCanvasElement>(null);
  const monitor = useRef<HTMLDivElement>(null);
  const editor = useRef<HTMLTextAreaElement>(null);
  const view = useRef<LiveView | null>(null);
  const nextEntryId = useRef(0);
  const voices = useVoices();

  // Keep the selected device visible even when the server marks our own session busy.
  const supported = (devices ?? []).filter((d) => d.enabled && d.online && d.deviceOk && d.liveExperience);
  const selected = current ?? selectedCloudDevice(supported, pickedId);
  const help = current ? "" : availability(devices, selected, loadError);
  const connecting = current && !ready;
  const busy = !!stage || input.phase !== "idle";
  const canSend = ready && !micMode && !busy && !!text.trim() && text.length <= 200;
  const indicator = ready ? "已连接" : connecting ? "连接中" : "未连接";

  useEffect(() => {
    function closeView() { view.current?.stop(); }
    function onVisibility() {
      if (document.hidden) talk.current?.cancel();
    }
    function syncFullscreen() { setExpanded(document.fullscreenElement === monitor.current); }
    function escape(event: KeyboardEvent) {
      if (event.key === "Escape" && !document.fullscreenElement) setExpanded(false);
    }
    window.addEventListener("pagehide", closeView);
    document.addEventListener("visibilitychange", onVisibility);
    document.addEventListener("fullscreenchange", syncFullscreen);
    document.addEventListener("keydown", escape);
    return () => {
      window.removeEventListener("pagehide", closeView);
      document.removeEventListener("visibilitychange", onVisibility);
      document.removeEventListener("fullscreenchange", syncFullscreen);
      document.removeEventListener("keydown", escape);
      const active = view.current;
      view.current = null;
      talk.current?.dispose();
      talk.current = null;
      active?.stop();
    };
  }, []);

  async function toggleFullscreen() {
    const element = monitor.current;
    if (!element || !ready) return;
    if (document.fullscreenElement === element) {
      await document.exitFullscreen().catch(() => {});
    } else if (expanded) {
      setExpanded(false);
    } else {
      // Some browsers only support page-level enlargement.
      try { await element.requestFullscreen(); }
      catch { if (view.current) setExpanded(true); }
    }
  }

  function log(message: string, kind: Entry["kind"] = "info") {
    const entry = { id: ++nextEntryId.current, time: formatBeijingTime(Date.now(), { date: false }), message, kind };
    setEntries((old) => [entry, ...old.slice(0, 99)]);
  }

  function start() {
    if (view.current || !canvas.current || !selected || help) return;
    const session = new LiveView(canvas.current, {
      started() {
        setReady(true);
        log("已收到首帧，可以发送语音。", "done");
      },
      pairing(paired, code, speaking) {
        setPairing({ paired, code });
        if (speaking) {
          setProblem("");
          setStage("连接扬声器");
        } else if (paired) log("本地麦克风工具已配对。", "done");
      },
      status(event) {
        const { phase, message } = event;
        if (typeof event.canRefresh === "boolean") setCanRefresh(event.canRefresh);
        if (typeof event.canMic === "boolean") setCanMic(event.canMic);
        talk.current?.status(event);
        if ((phase === "starting" || phase === "info") && !event.utteranceId) setConnectionStep(message);
        if (phase === "done" || phase === "error") {
          setStage("");
          if (phase === "error") setProblem(message || "本次语音未能播放，请重新发送。");
        } else if (phase === "mic-ready") {
          setStage("可以说话");
        } else if (phase === "synthesizing") setStage("合成语音");
        else if (phase === "waking") setStage("播放唤醒词");
        else if (phase === "waiting") setStage("等待聆听");
        else if (phase === "playing") setStage("现场播报");
        if (message) log(message, phase === "done" || phase === "error" ? phase : "info");
      },
      metrics(elapsed, fps) {
        setMetrics({ elapsed, fps });
        setIdleSeconds((n) => fps ? 0 : n + 1);
      },
      closed(reason) {
        if (view.current !== session) return;
        view.current = null;
        if (document.fullscreenElement === monitor.current && document.fullscreenElement) {
          void document.exitFullscreen().catch(() => {});
        }
        setExpanded(false);
        setCurrent(null);
        setReady(false);
        setCanRefresh(false);
        setCanMic(false);
        setPairing({ paired: false, code: "" });
        talk.current?.dispose();
        talk.current = null;
        setInput(micOff);
        setConnectionStep("");
        setIdleSeconds(0);
        setMetrics({ elapsed: 0, fps: 0 });
        setStage("");
        setProblem(reason || "");
        log(reason || "本次体验已结束。", reason ? "error" : "info");
      },
    });
    view.current = session;
    setProblem("");
    setCurrent(selected);
    setPickedId(selected.agentId);
    log("正在连接 " + selected.name + " 的 S50。");
    void session.start(selected.agentId);
  }

  function speak() {
    if (!canSend || !view.current?.speak(text, voice, wake)) return;
    log(text.trim(), "sent");
    setProblem("");
    setStage("正在发送");
    setText("");
    editor.current?.focus({ preventScroll: true });
  }

  function startMic() {
    const session = view.current;
    if (!session || busy || !ready || !canMic) return;
    setProblem("");
    talk.current?.dispose();
    talk.current = new window.EchoLiveTalk({
      send: value => session.sendMic(value),
      onState: (phase, seconds, level) => setInput({ phase, seconds, level }),
      onError: message => setProblem(message),
    });
    void talk.current.start();
  }

  function switchMode(mic: boolean) {
    if (busy || mic === micMode) return;
    if (!mic) view.current?.pairMic(false);
    setMicMode(mic);
    setProblem("");
  }

  return (
    <div className="space-y-5">
      <PageHeading
        icon={MonitorPlay}
        title="实时体验"
        description="查看 S50 画面，通过现场笔记本外放合成语音或麦克风原声。"
        actions={
          <div className="flex w-full min-w-0 flex-wrap items-end gap-3 sm:flex-nowrap">
            <div className="min-w-0 flex-1 basis-52 sm:w-[min(38vw,22rem)] sm:flex-none">
              <CloudDeviceSelect
                id="live-device" label="现场设备" value={selected?.agentId ?? ""}
                disabled={!!current || !supported.length || loadError}
                devices={current ? [current] : supported}
                onChange={(id) => { setPickedId(id); setProblem(""); }}
              />
            </div>
            {current ? (
              <Button type="button" variant="destructive" size="lg" onClick={() => view.current?.stop()}>
                <Square className="size-4" aria-hidden />结束体验
              </Button>
            ) : (
              <Button type="button" size="lg" disabled={!!help} onClick={start}>
                <Radio className="size-4" aria-hidden />开始体验
              </Button>
            )}
          </div>
        }
      />
      {problem && (
        <div role="alert" className="flex items-center gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800 [overflow-wrap:anywhere]">
          <CircleAlert aria-hidden className="size-4 shrink-0" />{problem}
        </div>
      )}
      <div className="grid min-w-0 gap-5 md:grid-cols-[minmax(0,1fr)_18rem] xl:grid-cols-[minmax(0,1fr)_21rem] 2xl:grid-cols-[minmax(0,1fr)_23rem]">
        <div
          ref={monitor}
          className={cn(
            "flex min-w-0 flex-col overflow-hidden bg-[#101a30] text-white",
            expanded ? "fixed inset-0 z-[80] h-dvh w-screen" : "rounded-xl border border-slate-800 shadow-sm"
          )}
        >
          <div className="flex shrink-0 items-center gap-2.5 border-b border-white/10 bg-[#172440] px-3.5 py-2.5 sm:px-5">
            <Tablet className="size-[18px] text-blue-200" aria-hidden />
            <h2 className="text-sm font-semibold sm:text-base">S50 画面</h2>
            <span className={cn("inline-flex items-center gap-1.5 text-xs", ready ? "text-emerald-300" : "text-slate-300")}>
              <span aria-hidden className={cn("size-1.5 rounded-full", ready ? "bg-emerald-400" : connecting ? "animate-pulse-dot bg-amber-400" : "bg-slate-400")} />
              {indicator}
            </span>
            <span className="ml-auto text-xs tabular-nums text-slate-300" title="静止画面可能不产生新帧">
              {ready && idleSeconds >= 5 ? idleSeconds + " 秒无新帧" : (ready ? metrics.fps : "—") + " FPS"}
            </span>
            {canRefresh && (
              <button type="button" aria-label="刷新画面" title="通过 ADB 重新获取当前画面，不会重播语音"
                onClick={() => view.current?.refresh()}
                className="flex h-8 shrink-0 items-center gap-1 rounded-md px-1.5 text-xs text-blue-100 hover:bg-white/10">
                <RefreshCw aria-hidden className="size-4" /><span className="hidden sm:inline">刷新画面</span>
              </button>
            )}
            <button
              className="grid size-8 place-items-center rounded-md text-slate-200 hover:bg-white/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-300 disabled:pointer-events-none disabled:opacity-40"
              type="button" onClick={() => void toggleFullscreen()} disabled={!ready}
              aria-label={expanded ? "退出全屏" : "全屏查看"} title={expanded ? "退出全屏" : "全屏查看"}
            >
              {expanded ? <Shrink aria-hidden className="size-4" /> : <Expand aria-hidden className="size-4" />}
            </button>
          </div>
          <div className={cn("relative", expanded ? "min-h-0 flex-1" : "aspect-[16/10] min-h-[190px] w-full flex-auto")}>
            <canvas ref={canvas} className={cn("absolute inset-0 size-full bg-black object-contain", !ready && "hidden")} aria-label="S50 实时画面" />
            {!ready && (
              <div
                className="absolute inset-0 flex flex-col items-center justify-center gap-2 px-5 text-center"
                style={{ backgroundImage: "radial-gradient(ellipse at 50% 44%, #1c345c 0%, #0f192e 72%)" }}
              >
                <span className="mb-1.5 grid size-14 place-items-center rounded-2xl border border-blue-200/15 bg-blue-400/10 text-blue-200">
                  {connecting ? <LoaderCircle aria-hidden className="size-7 motion-safe:animate-spin" /> : <MonitorPlay aria-hidden className="size-7" strokeWidth={1.6} />}
                </span>
                <p className="font-semibold">{connecting ? "正在获取 S50 画面" : "等待连接 S50"}</p>
                <p role="status" className="max-w-sm text-sm leading-relaxed text-slate-300">
                  {connecting ? connectionStep || "等待云端分配设备。" : help || "点击「开始体验」查看现场画面。"}
                </p>
                {help && devices && !loadError && !supported.length && (
                  <Link href="/agents" className="text-sm text-blue-200 underline underline-offset-4 hover:text-white">前往设备管理</Link>
                )}
              </div>
            )}
          </div>
          <div className="flex min-w-0 shrink-0 items-center justify-between gap-3 border-t border-white/10 bg-[#172440] px-4 py-3 text-xs text-slate-300 sm:px-5">
            <span className="truncate">{current ? current.name + (current.s50Ip ? " · " + current.s50Ip : "") : "画面仅供实时查看"}</span>
            <span className="flex items-center gap-1.5 tabular-nums"><Clock3 aria-hidden className="size-3.5" />{elapsedTime(metrics.elapsed)}</span>
          </div>
        </div>

        <Card className="flex flex-col gap-5 p-4 xl:p-5">
          <div className="flex items-center justify-between gap-2">
            <h2 className="flex items-center gap-2 font-semibold"><AudioLines className="size-[18px] text-primary" aria-hidden />语音指令</h2>
            <Badge variant={busy ? "running" : ready ? "pass" : "secondary"}>
              <span role="status">{stage || (busy ? "准备中" : ready ? micMode ? "已连接" : "可发送" : "等待连接")}</span>
            </Badge>
          </div>
          <div role="group" aria-label="语音输入模式" className="grid grid-cols-2 gap-1 rounded-lg bg-muted p-1">
            {[false, true].map(mic => (
              <button key={String(mic)} type="button" aria-pressed={micMode === mic} disabled={busy}
                onClick={() => switchMode(mic)}
                className={cn("flex items-center justify-center gap-1.5 rounded-md px-1 py-2 text-sm font-medium disabled:cursor-default",
                  mic === micMode ? "bg-card text-primary shadow-sm" : "text-muted-foreground enabled:hover:text-foreground")}>
                {mic ? <Mic aria-hidden className="size-4" /> : <Volume2 aria-hidden className="size-4" />}
                {mic ? "实时语音" : "文本合成"}
              </button>
            ))}
          </div>
          {micMode ? (
            <LiveMicPanel {...input} {...pairing} ready={ready} busy={busy} canMic={canMic}
              start={startMic} stop={() => void talk.current?.stop()} pair={active => view.current?.pairMic(active)} />
          ) : (
            <>
              <div className="space-y-2">
                <Label htmlFor="live-voice">播报音色</Label>
                <select
                  id="live-voice" value={voice} disabled={!!stage} onChange={(e) => setVoice(e.target.value)}
                  className="h-10 w-full min-w-0 rounded-md border border-input bg-card px-3 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring/30 disabled:opacity-60"
                >
                  <optgroup label="Edge TTS">
                    {voices.map((v) => <option key={v.id} value={v.id}>{v.label}</option>)}
                  </optgroup>
                  <option value="sapi">Windows 系统音色（SAPI）</option>
                </select>
              </div>
              <label className="flex cursor-pointer items-start justify-between gap-3 rounded-lg border bg-muted/30 px-3.5 py-3 text-sm">
                <span className="space-y-1">
                  <span className="block font-medium">自动唤醒</span>
                  <span className="block text-xs leading-relaxed text-muted-foreground">{wake ? "唤醒词播完 2 秒后播放指令" : "仅播放本次指令"}</span>
                </span>
                <input
                  type="checkbox" role="switch" aria-label="自动唤醒" checked={wake} disabled={!!stage}
                  onChange={(e) => setWake(e.target.checked)}
                  className="mt-0.5 h-5 w-9 shrink-0 cursor-pointer appearance-none rounded-full bg-slate-400 p-0.5 transition-colors before:block before:size-4 before:rounded-full before:bg-white before:shadow-sm before:transition-transform before:content-[''] checked:bg-primary checked:before:translate-x-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:cursor-default disabled:opacity-60"
                />
              </label>
              <div className="flex flex-1 flex-col gap-2">
                <div className="flex items-baseline justify-between">
                  <Label htmlFor="live-text">文本语料</Label>
                  <span className="text-xs tabular-nums text-muted-foreground">{text.length} / 200</span>
                </div>
                <textarea
                  ref={editor} id="live-text" rows={4} maxLength={200} value={text}
                  placeholder="例如，帮我打开爱奇艺" aria-describedby="live-input-help"
                  className="min-h-24 w-full flex-1 resize-none rounded-lg border border-input bg-card p-3 text-sm leading-relaxed outline-none transition-shadow placeholder:text-muted-foreground/70 focus-visible:border-primary/60 focus-visible:ring-2 focus-visible:ring-ring/20"
                  onChange={(e) => setText(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && e.nativeEvent.keyCode !== 229) {
                      e.preventDefault();
                      if (!e.repeat) speak();
                    }
                  }}
                />
                <p className="text-xs text-muted-foreground" id="live-input-help">Enter 发送，Shift + Enter 换行</p>
              </div>
              <Button type="button" size="lg" className="w-full" disabled={!canSend} onClick={speak}>
                {stage ? <LoaderCircle aria-hidden className="size-4 motion-safe:animate-spin" /> : <Send aria-hidden className="size-4" />}
                {stage || "发送语音"}
              </Button>
            </>
          )}
        </Card>
      </div>

      <Card>
        <div className="flex items-center justify-between gap-3 border-b px-4 py-3 sm:px-5">
          <h2 className="flex items-center gap-2 font-semibold"><ListOrdered className="size-[18px] text-primary" aria-hidden />执行记录</h2>
          <Button type="button" size="sm" variant="ghost" onClick={() => setEntries([])} disabled={!entries.length}>
            <Trash2 aria-hidden className="size-3.5" />清空
          </Button>
        </div>
        <div className="max-h-64 overflow-y-auto px-4 sm:px-5" aria-label="最近的执行记录">
          {entries.length ? (
            <ol className="divide-y" aria-live="polite" aria-relevant="additions">
              {entries.map((entry) => (
                <li key={entry.id} className="flex items-start gap-3 py-2.5 text-sm">
                  <time title="北京时间" className="pt-0.5 font-mono text-xs tabular-nums text-muted-foreground">{entry.time}</time>
                  <span aria-hidden className={cn("mt-[7px] size-1.5 shrink-0 rounded-full",
                    entry.kind === "sent" ? "bg-primary" : entry.kind === "error" ? "bg-rose-600" : entry.kind === "done" ? "bg-emerald-600" : "bg-slate-400")} />
                  <span className={cn("min-w-0 flex-1 whitespace-pre-wrap [overflow-wrap:anywhere]", entry.kind === "error" && "text-rose-700")}>
                    {entry.kind === "sent" && <span className="mr-2 inline-flex items-baseline gap-1 text-xs font-medium text-primary"><Volume2 aria-hidden className="size-3 self-center" />语料</span>}
                    {entry.message}
                  </span>
                  {entry.kind === "sent" && (
                    <button
                      className="flex shrink-0 items-center gap-1 rounded-sm text-xs leading-5 text-primary hover:underline focus-visible:ring-2 focus-visible:ring-ring"
                      type="button" disabled={micMode && busy} onClick={() => {
                        switchMode(false);
                        setText(entry.message);
                        requestAnimationFrame(() => editor.current?.focus());
                      }}
                    >
                      <ArrowUpLeft className="size-3.5" aria-hidden />填入
                    </button>
                  )}
                </li>
              ))}
            </ol>
          ) : <p className="py-5 text-sm text-muted-foreground">连接、语音合成和现场播报进度将显示在这里。</p>}
        </div>
      </Card>
    </div>
  );
}
