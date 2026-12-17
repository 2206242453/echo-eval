"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { CircleCheck, CircleX, RefreshCw, SlidersHorizontal, Terminal, Users, Workflow } from "lucide-react";
import type { BackgroundConfig, BackgroundSettings } from "@/lib/concurrency-config";
import type { StreamStatus } from "@/lib/concurrency";
import { PageHeading } from "./page-heading";
import { Button } from "./ui/button";
import { Card } from "./ui/card";
import { Input } from "./ui/input";
import { Label } from "./ui/label";

async function api(query = "", method = "GET", body?: BackgroundSettings, signal?: AbortSignal) {
  const response = await fetch("/api/concurrency" + query, {
    method, cache:"no-store", signal, headers: {"Content-Type":"application/json"},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json();
  if (!response.ok) throw Error(data.error || "并发服务暂不可用");
  return data;
}

const phases = {queued:"排队中", running:"运行中", offline:"等待重连", paused:"已暂停", ended:"已结束", error:"异常"};
const selectStyle = "h-9 min-w-0 rounded-md border bg-card px-2 text-sm";
const laneName = (index: number) => String(index).padStart(2, "0");
const clock = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai", hour12:false, hour:"2-digit", minute:"2-digit", second:"2-digit"});

function StreamMonitor({initialKey}: {initialKey:string}) {
  const [selected, setSelected] = useState(initialKey);
  const [lane, setLane] = useState(0);
  const [failures, setFailures] = useState(false);
  const [view, setView] = useState<{key?:string; keys:string[]; state?:StreamStatus; missing?:boolean}>();
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    let pending = false;
    async function load() {
      if (pending) return;
      pending = true;
      try {
        const data = await api("?view=logs&key=" + encodeURIComponent(selected), "GET", undefined, controller.signal);
        if (!controller.signal.aborted) {
          setView(data);
          setError("");
        }
      } catch {
        if (!controller.signal.aborted) setError("日志刷新失败，正在重试");
      } finally { pending = false; }
    }
    void load();
    const timer = setInterval(load, 2000);
    return () => { clearInterval(timer); controller.abort(); };
  }, [selected]);
  const state = view?.state;
  const lanes = state?.lanes || [];
  useEffect(() => { setLane(0); }, [view?.key]);
  const ok = lanes.reduce((sum, item) => sum + item.ok, 0);
  const fail = lanes.reduce((sum, item) => sum + item.fail, 0);
  const rows = state?.entries.filter(row => (!lane || row.lane === lane || !row.lane) &&
    (!failures || row.kind === "fail" || row.kind === "error")).reverse();
  return <Card className="space-y-4 p-5">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="flex items-center gap-2 font-semibold"><Terminal className="size-4 text-primary"/>背景线程日志</h2>
      <span className="flex items-center gap-2 text-xs text-muted-foreground">
        <span className={"size-2 rounded-full " + (error ? "bg-amber-500" : "bg-emerald-500")}/>
        {error || "每 2 秒刷新"}
      </span>
    </div>
    {!!view?.keys.length && <select aria-label="并发任务" className={selectStyle + " w-full"} value={selected}
      onChange={e => {setSelected(e.target.value); setLane(0);}}>
      <option value="">自动跟随当前任务</option>
      {view.missing && <option value={selected}>未找到所选任务的日志</option>}
      {view.keys.map(key => <option value={key} key={key}>{key.replace("__"," · 第 ")} 次</option>)}
    </select>}
    {state && <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
      <span className={"rounded-full px-2 py-0.5 text-xs font-semibold " + (state.phase === "error" ? "bg-red-50 text-red-700" : "bg-primary/10 text-primary")}>
        {phases[state.phase]}
      </span>
      <Link href={"/runs/" + state.id} className="break-all font-medium hover:text-primary hover:underline">{state.name} ↗</Link>
      <span className="text-xs text-muted-foreground">{state.agentId} · 第 {state.attempt} 次 · 间隔 {state.interval}s · 超时 {state.timeout}s</span>
    </div>}
    <div className="grid grid-cols-3 gap-2 text-sm">
      <div className="rounded-lg bg-muted/60 p-3"><div className="flex items-center gap-1.5 text-xs text-muted-foreground"><Users className="size-4"/>背景线程</div>
        <p className="mt-1 text-2xl font-semibold tabular-nums">{lanes.length}</p></div>
      <div className="rounded-lg bg-emerald-50 p-3 text-emerald-800"><div className="flex items-center gap-1.5 text-xs"><CircleCheck className="size-4"/>成功</div>
        <p className="mt-1 text-2xl font-semibold tabular-nums">{ok}</p></div>
      <div className="rounded-lg bg-red-50 p-3 text-red-800"><div className="flex items-center gap-1.5 text-xs"><CircleX className="size-4"/>失败</div>
        <p className="mt-1 text-2xl font-semibold tabular-nums">{fail}</p></div>
    </div>
    {state && <div className="flex flex-wrap items-center justify-between gap-2">
      <select className={selectStyle} value={lane} aria-label="筛选线程" onChange={e => setLane(Number(e.target.value))}>
        <option value={0}>全部线程</option>
        {lanes.map((l, i) => <option value={i+1} key={l.slot}>线程 {laneName(i+1)} · 配置 {laneName(l.slot)} · 成功 {l.ok} / 失败 {l.fail}</option>)}
      </select>
      <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={failures}
        onChange={e => setFailures(e.target.checked)}/>只看失败</label>
    </div>}
    <div role="log" aria-label="背景请求记录" aria-live="off" className="h-[22rem] overflow-auto rounded-lg bg-slate-950 p-4 font-mono text-xs leading-6 text-slate-200">
      {rows?.length ? rows.map((row, i) => <div key={row.at + i} className="flex flex-wrap gap-x-3 border-b border-white/5">
        <span className="text-slate-400">{clock.format(new Date(row.at))}</span>
        <span className="text-sky-300">{row.lane ? "线程 " + laneName(row.lane) + " #" + row.seq : "系统"}</span>
        <span className={row.kind === "ok" ? "text-emerald-300" : ["fail","error"].includes(row.kind) ? "text-rose-300" : ""}>
          {row.kind === "ok" ? "成功 · " : row.kind === "fail" ? "失败 · " : ""}{row.message}
        </span>
      </div>) : <div className="flex h-full flex-col items-center justify-center gap-2 text-center text-slate-400">
        <Terminal className="size-7"/>
        <p className="text-sm text-slate-200">{state ? "暂无匹配记录" : view?.missing ? "未找到所选任务的日志" : view ? "暂无并发任务" : "正在读取日志…"}</p>
        {!state && !view?.missing && <p>开测时将总并发数设为 2 或以上，真机领取任务后在此查看。</p>}
      </div>}
    </div>
    <p className="text-xs leading-relaxed text-muted-foreground">按北京时间倒序展示最近 500 条事件。成功计数仅包含匹配本轮请求的业务输出或任务完成回包，每轮最多计一次。</p>
  </Card>;
}

export function ConcurrencyManager({initialKey}: {initialKey:string}) {
  const [config, setConfig] = useState<BackgroundConfig>();
  const [form, setForm] = useState<BackgroundSettings>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [info, setInfo] = useState("");
  const [dirty, setDirty] = useState(false);
  async function update(action: "GET" | "PUT" | "POST", body?: BackgroundSettings) {
    setBusy(true);
    setError("");
    setInfo("");
    try {
      const data = await api("", action, body);
      if (action === "POST") setInfo("本地配置检查通过，未向网关发送请求。");
      else {
        setConfig(data); setForm(data.settings); setDirty(false);
        if (action === "PUT") setInfo("配置已保存，将用于新任务。");
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "请求失败");
    } finally { setBusy(false); }
  }
  useEffect(() => { void update("GET"); }, []);
  function edit(patch: Partial<BackgroundSettings>) {
    if (form) setForm({...form, ...patch});
    setDirty(true); setInfo(""); setError("");
  }
  return <div className="animate-rise space-y-5">
    <PageHeading icon={Workflow} title="秒控并发管理"
      description="1 台 S50 执行评测，云端补足其余并发。背景请求只统计响应成功和失败。"/>
    <div className="grid items-start gap-5 min-[1120px]:grid-cols-[minmax(350px,0.85fr)_minmax(0,1.35fr)]">
      <Card className="space-y-5 p-5">
        <div className="flex items-center justify-between">
          <h2 className="flex items-center gap-2 font-semibold"><SlidersHorizontal className="size-4 text-primary"/>背景流配置</h2>
          <Button size="sm" variant="ghost" disabled={busy || dirty} onClick={() => update("GET")}><RefreshCw className="size-4"/>刷新状态</Button>
        </div>
        {config && form && <>
          <div className="rounded-lg border bg-muted/30 p-3 text-sm">
            <p className="flex flex-wrap justify-between gap-2"><span>已配置背景流 <b>{config.capacity}</b> / {config.slots.length}</span>
              <span className="font-medium text-primary">总并发上限 {1 + config.capacity}</span></p>
            <p className="mt-1.5 text-xs leading-relaxed">{config.accountMode === "random"
              ? "PEM 证书 · 每路随机生成测试账号，暂停恢复后沿用，重跑时重新生成。开测前请离线检查证书和私钥口令。"
              : "P12 证书 · 使用原有固定账号及对应凭据。"}</p>
            {!!config.issues.length && <p className="mt-1.5 text-xs leading-relaxed text-amber-800">{config.issues.join("、")}</p>}
            <details className="mt-2 text-xs leading-relaxed text-muted-foreground">
              <summary className="cursor-pointer font-medium text-primary">如何配置网关与账号</summary>
              <p className="mt-2">云端 .runtime/aisf/ 下保留 profiles.json 和 photo 目录。将开发提供的 ca.pem、tls.pem 和 tls.key 放入 tls 目录，或设置 AISF_TLS_DIR 指向独立证书目录。加密私钥的口令在云端 .env 设置 AISF_TLS_KEY_PASSWORD，修改后重启服务。</p>
              <p>PEM 模式需要支持动态测试账号的网关。无需逐个配置账号或密码。离线检查可验证证书和私钥能否加载，登录和截图上传权限需联调确认。</p>
              {config.accountMode === "fixed" && <p>旧版使用 ca.crt、tls.p12、AISF_P12_PASSWORD 和各账号的 Token 或密码。放入 PEM 文件后优先使用新模式。</p>}
            </details>
          </div>
          <fieldset disabled={busy} className="min-w-0 space-y-4">
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-2"><Label htmlFor="interval">轮间隔（秒）</Label>
                <Input id="interval" type="number" min={1} max={60} value={form.interval || ""} onChange={e => edit({interval:Number(e.target.value)})}/></div>
              <div className="space-y-2"><Label htmlFor="timeout">回包超时（秒）</Label>
                <Input id="timeout" type="number" min={1} max={60} value={form.timeout || ""} onChange={e => edit({timeout:Number(e.target.value)})}/></div>
            </div>
            <div className="space-y-2">
              <Label htmlFor="background-text">统一背景语料（可选）</Label>
              <Input id="background-text" maxLength={200} value={form.text} placeholder="留空使用各路原始语料" onChange={e => edit({text:e.target.value})}/>
              <p className="text-xs leading-relaxed text-muted-foreground">每个线程使用独立账号和对应截图，本轮结束后等待指定间隔再发下一轮。</p>
            </div>
            {!!config.slots.length && <div className="space-y-2">
              <div className="flex items-center justify-between text-sm font-medium">
                <span>参与的背景流</span>
                <button type="button" className="text-xs text-primary" onClick={() => edit({enabled:config.slots.every(s => form.enabled.includes(s.slot)) ? [] : config.slots.map(s => s.slot)})}>
                  {config.slots.every(s => form.enabled.includes(s.slot)) ? "清空选择" : "全选"}
                </button>
              </div>
              <div className="max-h-48 divide-y overflow-auto rounded-md border">
                {config.slots.map(s => <label key={s.slot} className="flex cursor-pointer items-center gap-2 px-3 py-2 text-xs hover:bg-muted/40">
                  <input type="checkbox" aria-label={"背景流 " + s.slot} checked={form.enabled.includes(s.slot)}
                    onChange={e => edit({enabled:e.target.checked ? [...form.enabled,s.slot] : form.enabled.filter(n => n !== s.slot)})}/>
                  <span className="font-mono font-semibold">{laneName(s.slot)}</span>
                  <span className="min-w-0 flex-1"><span className="block truncate">{form.text || s.text}</span>
                    <span className="block truncate text-muted-foreground">{s.photo}</span></span>
                  <span className={s.issue ? "text-amber-800" : "text-emerald-700"}>{s.issue || "已配置"}</span>
                </label>)}
              </div>
              <p className="text-xs text-muted-foreground">按编号从小到大选取已勾选且可用的背景流。</p>
            </div>}
          </fieldset>
          <div className="flex flex-wrap gap-2">
            <Button disabled={busy || !dirty} onClick={() => update("PUT", form)}>保存配置</Button>
            <Button variant="outline" disabled={busy || dirty} onClick={() => update("POST")}>离线检查配置</Button>
          </div>
        </>}
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
        {info && <p role="status" className="text-sm text-emerald-700">{info}</p>}
      </Card>
      <StreamMonitor initialKey={initialKey}/>
    </div>
  </div>;
}
