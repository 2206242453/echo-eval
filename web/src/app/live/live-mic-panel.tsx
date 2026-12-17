"use client";

import { useState } from "react";
import Script from "next/script";
import { AudioLines, CircleCheck, Download, Mic, Square, Unplug } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

type Props = {
  ready: boolean;
  canMic: boolean;
  paired: boolean;
  code: string;
  busy: boolean;
  phase: TalkPhase;
  seconds: number;
  level: number;
  start: () => void;
  stop: () => void;
  pair: (active: boolean) => void;
};

export function LiveMicPanel({ ready, canMic, paired, code, busy, phase, seconds, level, start, stop, pair }: Props) {
  const [capture, setCapture] = useState(false);
  const [controller, setController] = useState(false);
  const [failed, setFailed] = useState(false);
  // This panel opens on a user gesture, after hydration.
  const direct = typeof window !== "undefined" && window.isSecureContext && !!navigator.mediaDevices?.getUserMedia;
  const https = typeof window !== "undefined" && window.location.protocol === "https:";
  const active = phase !== "idle";
  if (ready && !canMic) return (
    <p role="alert" className="rounded-lg bg-amber-50 p-4 text-sm leading-6 text-amber-900">
      当前 Agent 不支持实时语音。请在现场 Windows 笔记本上更新并重启 Agent，再重新开始体验。
    </p>
  );

  return (
    <>
      {direct ? (
        <>
          <Script src="/live-microphone.js" onReady={() => setCapture(true)} onError={() => setFailed(true)} />
          <Script src="/live-talk.js" onReady={() => setController(true)} onError={() => setFailed(true)} />
          <div className="flex flex-1 flex-col items-center justify-center gap-4 rounded-lg border bg-muted/30 px-4 py-6">
            <span className={cn("grid size-14 place-items-center rounded-full",
              phase === "live" ? "bg-emerald-100 text-emerald-700" : "bg-blue-100 text-primary")}>
              {phase === "live" ? <AudioLines className="size-7" aria-hidden /> : <Mic className="size-6" aria-hidden />}
            </span>
            <div className="text-center">
              <p className="text-sm font-medium">{{ idle: "麦克风已关闭", permission: "请允许使用麦克风", connecting: "正在连接现场扬声器", live: "正在向现场传送原声", stopping: "正在结束外放" }[phase]}</p>
              <p className="mt-1 font-mono text-xs text-muted-foreground">{String(Math.floor(seconds / 60)).padStart(2, "0")}:{String(seconds % 60).padStart(2, "0")} / 02:00</p>
            </div>
            <div role="meter" aria-label="麦克风音量" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(level * 100)}
              className="flex w-full max-w-52 gap-1">
              {Array.from({ length: 24 }, (_, i) => (
                <span key={i} className={cn("h-3 flex-1 rounded-sm", i < Math.sqrt(level) * 24 ? "bg-emerald-500" : "bg-slate-200")} />
              ))}
            </div>
          </div>
          {failed && <p role="alert" className="text-sm text-rose-700">麦克风组件加载失败，请刷新页面后重试。</p>}
        </>
      ) : paired ? (
        <div className="space-y-2 rounded-lg border border-emerald-200 bg-emerald-50 p-4 text-sm leading-6 text-emerald-900">
          <p className="flex items-center gap-2 font-semibold"><CircleCheck className="size-4" aria-hidden />已配对本地麦克风</p>
          <p>在麦克风工具中点击「开始说话」，可切回这里查看画面。结束后在工具中点击「停止说话」。</p>
        </div>
      ) : (
        <div className="flex flex-col gap-3 text-sm leading-6">
          <p>{https
            ? "浏览器未提供麦克风功能。请确认网站证书受信任，再用 Chrome 或 Edge 打开此页。"
            : "公网 HTTP 页面无法直接收音。请优先通过 HTTPS 访问实时体验。"}</p>
          <p>也可以在说话的电脑上下载麦克风工具，用 Chrome 或 Edge 打开。</p>
          <Button asChild variant="outline">
            <a download href="/api/live/microphone"><Download className="size-4" aria-hidden />下载麦克风工具</a>
          </Button>
          <div className="space-y-2 rounded-lg border bg-muted/30 p-3">
            {code ? (
              <>
                <p className="text-xs text-muted-foreground">在工具中输入一次性配对码，2 分钟内有效</p>
                <p className="select-all break-all text-center font-mono text-xl font-semibold tracking-wide text-primary" aria-label="麦克风配对码">{code.match(/.{4}/g)?.join("-")}</p>
              </>
            ) : <p>{ready ? "获取配对码并填入工具，配对后即可说话。" : "开始体验并看到画面后即可获取配对码。"}</p>}
            <Button type="button" className="w-full" disabled={!ready || busy} onClick={() => pair(true)}>
              {code ? "重新获取配对码" : "获取配对码"}
            </Button>
          </div>
          {!https && <p className="text-xs text-amber-800">HTTP 和 WS 会明文传输声音，请仅在可信网络中使用。</p>}
        </div>
      )}
      <p className="text-sm leading-6 text-muted-foreground">
        现场笔记本会边收边播。看到可说话提示后，先说“小翼管家”，等 S50 进入聆听状态再说指令。每次最长 2 分钟。
      </p>
      {direct && (active ? (
        <Button type="button" size="lg" variant="destructive" disabled={phase === "stopping"} onClick={stop}>
          <Square aria-hidden className="size-4" />{phase === "live" || phase === "stopping" ? "停止说话" : "取消"}
        </Button>
      ) : (
        <Button type="button" size="lg" disabled={!ready || busy || !capture || !controller} onClick={start}>
          <Mic aria-hidden className="size-4" />开始说话
        </Button>
      ))}
      {!direct && paired && (
        <Button type="button" variant="outline" onClick={() => pair(false)}>
          <Unplug className="size-4" aria-hidden />断开麦克风
        </Button>
      )}
    </>
  );
}
