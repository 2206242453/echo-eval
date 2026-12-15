"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Workflow } from "lucide-react";
import { Input } from "./ui/input";
import { Label } from "./ui/label";

export function ConcurrencyInput({value, onChange, disabled}: {
  value: string; onChange: (value: string) => void; disabled: boolean;
}) {
  const [capacity, setCapacity] = useState<number>();
  useEffect(() => {
    const controller = new AbortController();
    const load = () => fetch("/api/concurrency", {cache:"no-store", signal:controller.signal})
      .then(res => res.ok ? res.json() : Promise.reject())
      .then(data => setCapacity(data.capacity)).catch(() => { if (!controller.signal.aborted) setCapacity(-1); });
    void load();
    window.addEventListener("focus", load);
    return () => { controller.abort(); window.removeEventListener("focus", load); };
  }, []);
  const count = Number(value) - 1;
  const valid = Number.isInteger(count) && count >= 0 && count <= 20;
  return <div className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-lg border bg-muted/30 px-4 py-3">
    <Label htmlFor="concurrency" className="inline-flex items-center gap-2"><Workflow className="size-4 text-primary"/>总并发数</Label>
    <Input id="concurrency" className="w-24 bg-card" type="number" min={1} max={21} step={1} value={value}
      disabled={disabled} onChange={event => onChange(event.target.value)} aria-describedby="background-count" />
    <div id="background-count" className="flex-1 basis-52 text-sm">
      {valid ? <span className="font-medium">1 台 S50{count ? " + " + count + " 路背景流" : " · 不启用背景流"}</span> : "请输入 1 至 21 的整数"}
      <p className={count > (capacity ?? 20) && count > 0 ? "text-xs text-amber-700" : "text-xs text-muted-foreground"}>
        {capacity === undefined ? "正在检查并发配置…" : capacity < 0 ? "无法获取背景账号状态" :
          "可用背景账号 " + capacity + " 个" + (count > capacity ? "，请补齐配置或调低总并发数" : "，仅真机计入评测")}
      </p>
    </div>
    <Link className="text-sm font-medium text-primary hover:underline" href="/concurrency">秒控并发管理 →</Link>
  </div>;
}
