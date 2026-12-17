"use client";

import { useEffect, useState } from "react";
import { Label } from "@/components/ui/label";
import type { CloudAgentDevice } from "@/lib/cloud-agent-config";

export function useCloudDevices(enabled = true) {
  const [devices, setDevices] = useState<CloudAgentDevice[] | null>(null);
  const [loadError, setLoadError] = useState(false);

  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    let timer: number | undefined;

    async function refreshDevices() {
      try {
        const response = await fetch("/api/config/agent", { cache: "no-store", signal: controller.signal });
        if (!response.ok) throw new Error("读取设备失败");
        const { items } = (await response.json()) as { items: CloudAgentDevice[] };
        if (!Array.isArray(items)) throw new Error("设备列表格式不正确");
        if (!controller.signal.aborted) {
          setDevices(items);
          setLoadError(false);
        }
      } catch {
        if (!controller.signal.aborted) setLoadError(true);
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(refreshDevices, 5000);
      }
    }

    void refreshDevices();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [enabled]);

  return { devices, loadError };
}

export function selectedCloudDevice(devices: CloudAgentDevice[], pickedId: string) {
  const idle = devices.filter((device) => !device.liveBusy);
  return pickedId
    ? idle.find(({ agentId }) => agentId === pickedId)
    : idle.length === 1 ? idle[0] : undefined;
}

export function CloudDeviceSelect({ id, label, devices, value, disabled, showEnvCheckSupport, help, onChange }: {
  id: string;
  label: string;
  devices: CloudAgentDevice[];
  value: string;
  disabled: boolean;
  showEnvCheckSupport?: boolean;
  help?: React.ReactNode;
  onChange: (agentId: string) => void;
}) {
  const allBusy = devices.length > 0 && devices.every((device) => device.liveBusy);
  return (
    <div className="space-y-2">
      <Label htmlFor={id}>{label}</Label>
      <select
        id={id}
        className="flex h-11 w-full rounded-md border border-input bg-card px-3 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/30 disabled:opacity-60"
        required
        disabled={disabled || allBusy}
        value={value}
        aria-describedby={help ? id + "-help" : undefined}
        onChange={(event) => onChange(event.target.value)}
      >
        <option value="" disabled>{allBusy ? "设备均在实时体验中" : "请选择设备"}</option>
        {devices.map(({ agentId, name, s50Ip, envCheckSupported, liveBusy }) => (
          <option key={agentId} value={agentId} disabled={liveBusy}>
            {name}{name !== agentId ? " (" + agentId + ")" : ""} · {s50Ip ?? "S50 IP 未上报"}
            {liveBusy ? " · 实时体验中" : showEnvCheckSupport && !envCheckSupported ? " · 需更新 Agent" : ""}
          </option>
        ))}
      </select>
      {help ? <p id={id + "-help"} role="status" className="text-xs text-muted-foreground">
        {allBusy ? "请在实时体验结束后重试。" : help}
      </p> : null}
    </div>
  );
}
