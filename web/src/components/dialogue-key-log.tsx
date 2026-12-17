"use client";

import { Fragment, useState } from "react";
import { Copy } from "lucide-react";
import type { KeyLog } from "@/lib/dialogue-key-log";
import { Button } from "./ui/button";

function relative(ms?: number) {
  return ms === undefined ? "—" : (ms > 0 ? "+" : "") + ms + " ms";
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

export function DialogueKeyLog({log, context}: {log: KeyLog; context: string}) {
  const [feedback, setFeedback] = useState("");
  const gap = log.omitted ? "中间省略 " + log.omitted + " 条事件" : "";
  const ids = [log.session && "session_id=" + log.session, log.request && "request_id=" + log.request].filter(Boolean);
  async function copy() {
    const lines = log.rows.map(row => [row.time, relative(row.delta), row.seq !== undefined ? "#" + row.seq : "",
      row.code, row.title, row.detail].filter(Boolean).join("  "));
    if (gap) lines.splice(15, 0, gap);
    try {
      await copyText([context, ...ids, "北京时间  相对问句尾字  事件序号  事件  说明", ...lines,
        log.end && "平台记录  " + log.end].filter(Boolean).join("\n"));
      setFeedback("已复制");
    } catch {
      setFeedback("请手动选择日志复制");
    }
  }
  return (
    <details className="space-y-3 border-t pt-3 text-sm" data-dialogue-log>
      <summary className="cursor-pointer font-medium" onClick={() => setFeedback("")}>
        关键日志 <span className="ml-1 text-xs font-normal text-muted-foreground">{log.rows.length ? log.rows.length + " 条" : "暂无事件"}</span>
      </summary>
      {log.rows.length ? <>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="min-w-0 space-y-1 font-mono text-xs text-muted-foreground [overflow-wrap:anywhere]">
            {ids.map(line => <div key={line}>{line}</div>)}
          </div>
          <div className="flex items-center gap-2">
            <span className="text-xs text-muted-foreground" role="status">{feedback}</span>
            <Button variant="outline" size="sm" type="button" onClick={copy}><Copy className="size-3.5" aria-hidden />复制本轮日志</Button>
          </div>
        </div>
        <div className="overflow-hidden rounded-lg border text-xs">
          <div className="hidden grid-cols-[8rem_7rem_12rem_1fr] gap-2 bg-muted/60 px-3 py-2 text-muted-foreground md:grid">
            <span>北京时间</span><span>相对尾字</span><span>APP 事件</span><span>说明</span>
          </div>
          <ol className="divide-y">
            {log.rows.map((row, i) => <Fragment key={i}>
              {i === 15 && gap && <li className="bg-muted/40 py-2 text-center text-muted-foreground">{gap}</li>}
              <li className="grid grid-cols-2 items-center gap-x-2 gap-y-1 px-3 py-2 tabular-nums md:grid-cols-[8rem_7rem_12rem_1fr]">
                <time title={row.time}>{row.time.slice(-12)}</time>
                <span className={row.warning ? "font-semibold text-amber-700 dark:text-amber-400" : "text-muted-foreground"}>
                  <span className="md:hidden">相对尾字 </span>{relative(row.delta)}
                </span>
                <code className="col-span-2 text-[11px] md:col-span-1">{row.code} {row.seq !== undefined && <span className="text-muted-foreground">#{row.seq}</span>}</code>
                <span className="col-span-2 [overflow-wrap:anywhere] md:col-span-1">{row.title}
                  {row.detail && <span className="ml-2 text-muted-foreground">{row.detail}</span>}
                </span>
              </li>
            </Fragment>)}
          </ol>
        </div>
        <p className="text-xs text-muted-foreground">按采集顺序显示。负值表示事件早于问句尾字，时间无法对齐时显示 —。同一回复仅保留最后一次字幕状态。</p>
      </> : <p className="text-xs text-muted-foreground">未收到可展示的本轮 APP 事件。</p>}
      {log.end && <p className="text-xs"><span className="mr-2 text-muted-foreground">平台记录</span>{log.end}</p>}
    </details>
  );
}
