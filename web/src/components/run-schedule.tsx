"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { beijingIsoTimestamp } from "@/lib/beijing-time";
import { nextBeijingStart, startGraceMinutes } from "@/lib/run-schedule";

function timeOptions(count: number) {
  return Array.from({ length: count }, (_, index) => {
    const value = String(index).padStart(2, "0");
    return <option key={value} value={value}>{value}</option>;
  });
}

const selectClass = "h-10 rounded-md border border-input bg-card px-2 text-sm tabular-nums focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/30";

export function RunSchedule({ busy, disabled, summary, onSchedule }: {
  busy: boolean;
  disabled: boolean;
  summary: string;
  onSchedule: (time: string) => void;
}) {
  const [start, setStart] = useState(() => nextBeijingStart(3));
  const [day, clock] = start.split("T");
  const [hour, minute] = clock.split(":");
  const now = beijingIsoTimestamp().slice(0, 16);
  const invalid = !day || start <= now;

  function preset(hour: 3 | 4) {
    const selected = `${day}T0${hour}:00`;
    setStart(day && selected > now ? selected : nextBeijingStart(hour));
  }

  return (
    <section id="schedule-run" aria-label="预约测试" className="space-y-3 rounded-lg border bg-card p-4">
      <div className="flex flex-wrap items-end gap-3">
        <div className="space-y-1.5">
          <Label htmlFor="schedule-date">开始日期（北京时间）</Label>
          <Input id="schedule-date" type="date" min={now.slice(0, 10)} value={day} disabled={busy}
            onChange={event => setStart(`${event.target.value}T${clock}`)} />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="schedule-hour">开始时间（24 小时制）</Label>
          <div className="flex items-center gap-1">
            <select id="schedule-hour" aria-label="小时" className={selectClass} disabled={busy}
              value={hour} onChange={event => setStart(`${day}T${event.target.value}:${minute}`)}>{timeOptions(24)}</select>
            <span aria-hidden="true">:</span>
            <select aria-label="分钟" className={selectClass} disabled={busy}
              value={minute} onChange={event => setStart(`${day}T${hour}:${event.target.value}`)}>{timeOptions(60)}</select>
          </div>
        </div>
        <div className="flex gap-2">
          {([3, 4] as const).map(h => (
            <Button key={h} type="button" variant="outline" disabled={busy} onClick={() => preset(h)}>0{h}:00</Button>
          ))}
        </div>
        <Button type="button" className="sm:ml-auto" disabled={busy || disabled || invalid}
          onClick={() => onSchedule(start)}>{busy ? "处理中…" : "确认预约"}</Button>
      </div>
      <div className="space-y-1 text-sm text-muted-foreground">
        {invalid
          ? <p role="alert" className="text-destructive">请选择晚于当前北京时间的日期和时间。</p>
          : <p aria-live="polite" className="break-words"><strong className="text-foreground">{day} {clock}</strong> 执行一次 · {summary}</p>}
        <p>预约后可以关闭网页。请保持便携电脑开机、Agent 在线并连接 S50。到点后若设备忙碌或离线，最多等待 {startGraceMinutes} 分钟。</p>
      </div>
    </section>
  );
}
