"use client";

import { Fragment, useState } from "react";
import { Copy } from "lucide-react";
import type { KeyLog } from "@/lib/dialogue-key-log";
import { dialogueTimeline, timingNote } from "@/lib/dialogue-log-timeline";
import { Button } from "./ui/button";

function relative(ms?: number) {
  if (ms === undefined) return "—";
  if (!ms) return "问句结束时";
  return "结束" + (ms < 0 ? "前 " : "后 ") + (Math.abs(ms)/1000).toFixed(3) + " 秒";
}

async function copyText(text: string) {
  if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(text);
  // The shared lab also runs on HTTP, where the Clipboard API is unavailable.
  const area = document.createElement("textarea");
  area.value = text;
  area.style.cssText = "position:fixed;left:-9999px;top:0";
  document.body.appendChild(area);
  try {
    area.select();
    if (!document.execCommand("copy")) throw new Error();
  } finally {
    area.remove();
  }
}

type Props = { log: KeyLog; context: string; question?: string; input?: string; output?: string;
  inferred: boolean; interrupted: boolean };

function EventText({text}: {text: string}) {
  if (text.length <= 96) return <p className="whitespace-pre-wrap">{text}</p>;
  return <details>
    <summary className="cursor-pointer text-primary">{text.slice(0,64)}… 展开全文</summary>
    <p className="mt-1 whitespace-pre-wrap">{text}</p>
  </details>;
}

const layout = "grid grid-cols-[7rem_minmax(0,1fr)] gap-x-3 gap-y-1 px-3 md:grid-cols-[8rem_13rem_minmax(0,1fr)]";

function AppEvent({row, start}: {row: KeyLog["rows"][number]; start: string}) {
  const note = timingNote(row, start);
  return <li className={layout + " items-start py-2 hover:bg-muted/30"}>
    <time className="tabular-nums" title={row.time === "—" ? undefined : [row.time, row.delta === undefined ? "" : relative(row.delta)].filter(Boolean).join(" · ")}>
      {row.time === "—" ? "未对齐" : row.time.slice(-12)}
    </time>
    <div className="min-w-0 [overflow-wrap:anywhere]">
      <div className="font-medium">{row.title}</div>
      <code className="text-[11px] text-muted-foreground">{row.code} {row.seq !== undefined && "#" + row.seq}</code>
    </div>
    <div className="col-span-2 min-w-0 space-y-0.5 leading-5 [overflow-wrap:anywhere] md:col-span-1">
      {note && <p className={(row.delta ?? 0) < 0 ? "font-semibold text-amber-700 dark:text-amber-400" : "text-primary"}>{note}</p>}
      {row.text && <EventText text={row.text} />}
      {row.detail && <p className={row.warning && !note ? "text-amber-700 dark:text-amber-400" : row.text || note ? "text-muted-foreground" : ""}>{row.detail}</p>}
      {!note && !row.text && !row.detail && <span className="text-muted-foreground">—</span>}
    </div>
  </li>;
}

function EventTable({log}: {log: KeyLog}) {
  const { timed, untimed } = dialogueTimeline(log);
  return <div className="overflow-hidden rounded-lg border text-xs">
    <div className={layout + " hidden bg-muted/60 py-2 text-muted-foreground md:grid"}>
      <span>北京时间</span><span>事件</span><span>事件描述</span>
    </div>
    <ol className="divide-y border-t">
      {timed.map(({row, time, marker}, i) => row
        ? <AppEvent key={i} row={row} start={log.start} />
        : <li key={i} className={layout + " items-center bg-primary/5 py-2 font-semibold text-primary"}>
            <time title={time} className="tabular-nums">{time.slice(-12)}</time>
            <span className="flex items-center gap-2 md:col-span-2">
              <span className="size-2 rounded-full bg-primary" aria-hidden />{marker}
              <span className="font-normal text-muted-foreground">录音定位</span>
            </span>
          </li>
      )}
      {untimed.length > 0 && <li className="bg-muted/40 px-3 py-2 text-muted-foreground">以下事件未能与录音对时，按采集顺序列出</li>}
      {untimed.map((row, i) => <AppEvent key={i} row={row} start={log.start} />)}
    </ol>
  </div>;
}

export function DialogueKeyLog({log, context, question, input, output, inferred, interrupted}: Props) {
  const [feedback, setFeedback] = useState("");
  const gap = log.omitted ? "中间省略 " + log.omitted + " 条事件" : "";
  const ids = [
    ["用户 ID", "user_id", log.user],
    ["对话 ID", "session_id", log.session],
    ["请求 ID", "request_id", log.request],
  ];
  const end = log.finish.slice(0,10) === log.start.slice(0,10) ? log.finish.slice(-12) : log.finish;
  const period = log.start + " 至 " + end;
  const outputName = interrupted ? "中断字幕（仅复核）" : inferred ? "助手回复（推定字幕）" : "助手回复";
  const lines = log.rows.map(row => [row.time, relative(row.delta), row.seq !== undefined ? "#" + row.seq : "",
    row.code, row.title, row.text, row.detail].filter(Boolean).join("  "));
  if (gap) lines.splice(15, 0, gap);
  const diagnosis = [context, ...ids.map(([name,key,value]) => name + " " + key + "=" + (value || "未采集")),
    "问句时间（北京时间）  " + period, "参考问句  " + (question || "未采集"),
    "识别输入  " + (input || "未取得识别文本"), outputName + "  " + (output || "未取得可归属的回复"),
    "", ...lines, log.end && "平台记录  " + log.end].join("\n");
  async function copy(raw: boolean) {
    try {
      await copyText(raw ? log.originals.join("\n") : diagnosis);
      setFeedback(raw ? "已复制原始日志" : "已复制本轮信息");
    } catch {
      setFeedback("请手动选择日志复制");
    }
  }

  return (
    <details className="space-y-3 border-t pt-3 text-sm" data-dialogue-log>
      <summary className="cursor-pointer font-medium" onClick={() => setFeedback("")}>
        关键日志 <span className="ml-1 text-xs font-normal text-muted-foreground">{log.rows.length ? log.rows.length + " 条事件" : "暂无事件"}</span>
      </summary>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs tabular-nums">录音中的问句（北京时间） {period}</p>
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs text-muted-foreground" role="status">{feedback}</span>
          <Button variant="outline" size="sm" type="button" onClick={() => copy(false)}>
            <Copy className="size-3.5" aria-hidden />复制本轮信息
          </Button>
        </div>
      </div>
      <dl className="grid gap-x-4 gap-y-1.5 rounded-lg border bg-muted/30 px-3 py-2.5 text-xs sm:grid-cols-[auto_1fr]">
        {ids.map(([name,key,value]) => <Fragment key={key}>
          <dt className="text-muted-foreground">{name} <code>{key}</code></dt>
          <dd className="font-mono [overflow-wrap:anywhere]">{value || "未采集"}</dd>
        </Fragment>)}
      </dl>
      {log.rows.length ? <>
        {gap && <p className="text-xs text-muted-foreground">仅展示采集到的前 15 条和后 15 条事件，{gap}。</p>}
        <EventTable log={log} />
        <p className="text-xs text-muted-foreground">字幕记录不代表完整播出。</p>
      </> : <p className="text-xs text-muted-foreground">未收到可展示的本轮 APP 事件。</p>}
      {log.end && <p className="text-xs"><span className="mr-2 text-muted-foreground">平台记录</span>{log.end}</p>}
      {log.originals.length > 0 ? <details className="space-y-2">
        <summary className="cursor-pointer text-xs font-medium text-primary">查看 APP 原始日志（{log.originals.length} 行）</summary>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-xs text-muted-foreground">仅保留关键事件原行。原始时间未做校准。</span>
          <span className="ml-auto text-xs text-muted-foreground">{feedback === "已复制本轮信息" ? "" : feedback}</span>
          <Button variant="outline" size="sm" type="button" onClick={() => copy(true)}>
            <Copy className="size-3.5" aria-hidden />复制原始日志
          </Button>
        </div>
        <pre className="max-h-96 overflow-auto whitespace-pre-wrap rounded-lg border bg-muted/40 p-3 text-xs leading-5 [overflow-wrap:anywhere]">{log.originals.join("\n")}</pre>
      </details> : <p className="text-xs text-muted-foreground">本轮未回传 APP 原始日志。</p>}
    </details>
  );
}
