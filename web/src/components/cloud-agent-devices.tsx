"use client";

import { type FormEvent, useEffect, useRef, useState } from "react";
import { Network } from "lucide-react";
import { PageHeading } from "@/components/page-heading";
import { AssistantUpdater } from "@/components/assistant-updater";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { CloudAgentDevice } from "@/lib/cloud-agent-config";

type DeviceChange = { agentId: string; name?: string; enabled?: boolean; rotateToken?: true };
type IssuedToken = { agentId: string; token: string };

export function CloudAgentDevices() {
  const [items, setItems] = useState<CloudAgentDevice[] | null>(null);
  const [listError, setListError] = useState("");
  const [actionError, setActionError] = useState("");
  const [working, setWorking] = useState(false);
  const [newAgentId, setNewAgentId] = useState("");
  const [newName, setNewName] = useState("");
  const [editing, setEditing] = useState<{ agentId: string; name: string } | null>(null);
  const [issuedToken, setIssuedToken] = useState<IssuedToken | null>(null);
  const [copyMessage, setCopyMessage] = useState("");
  const tokenInput = useRef<HTMLInputElement>(null);
  const mutationVersion = useRef(0);

  useEffect(() => {
    const controller = new AbortController();
    let pending = false;
    async function load() {
      if (pending) return;
      pending = true;
      const version = mutationVersion.current;
      try {
        const response = await fetch("/api/config/agent", { cache: "no-store", signal: controller.signal });
        if (!response.ok) throw new Error("读取设备失败");
        const data = await response.json() as { items: CloudAgentDevice[] };
        if (!Array.isArray(data?.items)) throw new Error("设备列表格式不正确");
        if (!controller.signal.aborted && version === mutationVersion.current) {
          setItems(data.items);
          setListError("");
        }
      } catch (err) {
        if (!controller.signal.aborted && version === mutationVersion.current) {
          setListError(err instanceof Error ? err.message : "读取设备失败");
        }
      } finally {
        pending = false;
      }
    }
    void load();
    const timer = window.setInterval(() => void load(), 5000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, []);

  useEffect(() => {
    if (issuedToken) tokenInput.current?.focus();
  }, [issuedToken]);

  async function change(method: "POST" | "PATCH" | "DELETE", payload: DeviceChange) {
    setWorking(true);
    setActionError("");
    try {
      const response = await fetch("/api/config/agent", {
        method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => null) as
        { item?: CloudAgentDevice; token?: string; error?: string } | null;
      if (!response.ok) throw new Error(data?.error || "更新设备失败");
      if (method !== "DELETE" && !data?.item) throw new Error("服务器未返回更新后的设备信息");
      mutationVersion.current += 1;
      if (method === "DELETE") {
        setItems(current => current?.filter(item => item.agentId !== payload.agentId) ?? []);
        setIssuedToken(current => current?.agentId === payload.agentId ? null : current);
      } else if (data?.item) {
        const updated = data.item;
        setItems(current => method === "POST" ? [...(current ?? []), updated] :
          (current ?? []).map(item => item.agentId === updated.agentId ? updated : item));
        if (data.token) {
          setIssuedToken({ agentId: updated.agentId, token: data.token });
          setCopyMessage("");
        }
      }
      return true;
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "更新设备失败");
      return false;
    } finally {
      setWorking(false);
    }
  }

  async function addDevice(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (await change("POST", { agentId: newAgentId.trim(), name: newName.trim() })) {
      setNewAgentId("");
      setNewName("");
    }
  }

  async function saveName(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (editing && await change("PATCH", { agentId: editing.agentId, name: editing.name.trim() })) {
      setEditing(null);
    }
  }

  function rotate(device: CloudAgentDevice) {
    if (window.confirm(`更换「${device.name}」的令牌？现有令牌会立即失效。`)) {
      void change("PATCH", { agentId: device.agentId, rotateToken: true });
    }
  }

  function remove(device: CloudAgentDevice) {
    if (window.confirm(`删除「${device.name}」？该设备将需要重新注册才能连接。`)) {
      void change("DELETE", { agentId: device.agentId });
    }
  }

  async function copyToken() {
    if (!issuedToken) return;
    try {
      await navigator.clipboard.writeText(issuedToken.token);
      setCopyMessage("已复制令牌");
    } catch {
      tokenInput.current?.focus();
      tokenInput.current?.select();
      setCopyMessage("已选中令牌，可按 Ctrl+C 复制");
    }
  }

  return (
    <div className="animate-rise max-w-5xl space-y-5">
      <PageHeading icon={Network} title="设备管理" />
      {listError && <p role="alert" className="text-sm text-destructive">{listError}</p>}
      {actionError && <p role="alert" className="text-sm text-destructive">{actionError}</p>}

      <form onSubmit={addDevice} className="space-y-4 rounded-lg border bg-card p-5">
        <h2 className="font-semibold">添加设备</h2>
        <div className="grid gap-4 sm:grid-cols-[1fr_1fr_auto] sm:items-end">
          <label className="block min-w-0 space-y-2 text-sm">
            <span>设备 ID</span>
            <Input value={newAgentId} maxLength={64} required autoComplete="off" placeholder="s50-site"
              disabled={working || !items} onChange={event => setNewAgentId(event.target.value)} />
          </label>
          <label className="block min-w-0 space-y-2 text-sm">
            <span>设备名称</span>
            <Input value={newName} maxLength={80} required placeholder="实验室笔记本"
              disabled={working || !items} onChange={event => setNewName(event.target.value)} />
          </label>
          <Button disabled={working || !items || !newAgentId.trim() || !newName.trim()}>添加并生成令牌</Button>
        </div>
      </form>

      {issuedToken && (
        <section className="space-y-3 rounded-lg border border-primary/40 bg-primary/5 p-5">
          <h2 className="font-semibold">设备令牌 <span className="font-mono text-sm">{issuedToken.agentId}</span></h2>
          <p className="text-sm text-muted-foreground">令牌仅在生成时显示。请复制后填入这台笔记本的 Agent 配置。</p>
          <div className="flex flex-wrap items-center gap-2">
            <Input ref={tokenInput} aria-label="新设备令牌" value={issuedToken.token} readOnly className="min-w-0 flex-1 font-mono"
              onFocus={event => event.target.select()} />
            <Button type="button" variant="outline" onClick={() => void copyToken()}>复制令牌</Button>
            <Button type="button" variant="ghost" onClick={() => setIssuedToken(null)}>关闭</Button>
          </div>
          {copyMessage && <p role="status" className="text-sm">{copyMessage}</p>}
        </section>
      )}

      <section aria-labelledby="registered-agents" className="space-y-3">
        <h2 id="registered-agents" className="text-lg font-semibold">已注册设备</h2>
        {!items && !listError && <p role="status" className="text-sm text-muted-foreground">正在读取设备…</p>}
        {items?.length === 0 && <p className="rounded-lg border bg-card p-5 text-sm text-muted-foreground">暂无设备。</p>}
        {items?.map(device => (
          <article key={device.agentId} className="space-y-4 rounded-lg border bg-card p-5">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="min-w-0 space-y-1">
                <h3 className="break-all font-semibold">{device.name}</h3>
                <p className="break-all font-mono text-xs text-muted-foreground">{device.agentId}</p>
              </div>
              <div className="flex flex-wrap gap-2">
                <Badge variant={device.online ? "pass" : "secondary"}>{device.online ? "在线" : "离线"}</Badge>
                <Badge variant="outline">{device.enabled ? "已启用" : "已停用"}</Badge>
              </div>
            </div>
            <dl className="grid gap-3 text-sm sm:grid-cols-2 lg:grid-cols-3">
              <div>
                <dt className="text-muted-foreground">{device.online ? "S50 连接" : "最近一次 S50 状态"}</dt>
                <dd>
                  {device.deviceOk === null ? "未上报" : device.deviceOk ? "已连接" : "未连接"}
                  {device.detail && <p className="mt-1 break-words text-xs text-muted-foreground">{device.detail}</p>}
                </dd>
              </div>
              {device.online && (
                <div>
                  <dt className="text-muted-foreground">S50 IP</dt>
                  <dd className="break-all">
                    {device.s50Ip ? <span className="font-mono">{device.s50Ip}</span> : "未上报"}
                  </dd>
                </div>
              )}
              <div>
                <dt className="text-muted-foreground">上次心跳</dt>
                <dd>{device.lastSeenAt ? (
                  <time dateTime={device.lastSeenAt}>{new Date(device.lastSeenAt).toLocaleString("zh-CN", { hour12: false })}</time>
                ) : "从未连接"}</dd>
              </div>
            </dl>
            <AssistantUpdater device={device} onQueued={update => {
              mutationVersion.current += 1;
              setItems(current => current?.map(item => item.agentId === device.agentId
                ? { ...item, assistantUpdate: update } : item) ?? []);
            }} />
            {editing?.agentId === device.agentId ? (
              <form onSubmit={saveName} className="flex flex-wrap items-end gap-2 border-t pt-4">
                <label className="block min-w-0 flex-1 space-y-2 text-sm">
                  <span>设备名称</span>
                  <Input value={editing.name} maxLength={80} required disabled={working}
                    onChange={event => setEditing({ agentId: device.agentId, name: event.target.value })} />
                </label>
                <Button disabled={working || !editing.name.trim() || editing.name.trim() === device.name}>保存</Button>
                <Button type="button" variant="ghost" disabled={working} onClick={() => setEditing(null)}>取消</Button>
              </form>
            ) : (
              <div className="flex flex-wrap gap-2 border-t pt-4">
                <Button variant="outline" size="sm" disabled={working} onClick={() => setEditing({ agentId: device.agentId, name: device.name })}>重命名</Button>
                <Button variant="outline" size="sm" disabled={working}
                  onClick={() => void change("PATCH", { agentId: device.agentId, enabled: !device.enabled })}>
                  {device.enabled ? "停用" : "启用"}
                </Button>
                <Button variant="outline" size="sm" disabled={working} onClick={() => rotate(device)}>更换令牌</Button>
                <Button variant="ghost" size="sm" className="text-destructive" disabled={working} onClick={() => remove(device)}>删除</Button>
              </div>
            )}
          </article>
        ))}
      </section>
    </div>
  );
}
