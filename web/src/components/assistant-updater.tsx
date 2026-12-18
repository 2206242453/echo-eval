"use client";

import { useState } from "react";
import { PackageOpen, Upload } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { AssistantUpdate } from "@/lib/assistant-update";
import type { CloudAgentDevice } from "@/lib/cloud-agent-config";

const labels = {
  queued: "等待领取", downloading: "正在下载", installing: "正在安装",
  completed: "安装成功", failed: "更新失败", unknown: "待核实",
};

function upload(file: File, device: CloudAgentDevice, progress: (percent: number) => void) {
  const query = new URLSearchParams({ agentId: device.agentId, s50Ip: device.s50Ip || "", name: file.name });
  return new Promise<AssistantUpdate>((resolve, reject) => {
    const req = new XMLHttpRequest();
    req.open("POST", "/api/assistant-update?" + query);
    req.setRequestHeader("Content-Type", "application/vnd.android.package-archive");
    req.responseType = "json";
    req.upload.onprogress = event => {
      if (event.lengthComputable) progress(Math.round(event.loaded / event.total * 100));
    };
    req.onload = () => {
      if (req.status === 201 && req.response?.item) resolve(req.response.item);
      else reject(new Error(req.response?.error || "上传失败，请检查网络和文件大小。"));
    };
    req.onerror = () => reject(new Error("上传连接中断，请查看设备更新状态。"));
    req.send(file);
  });
}

export function AssistantUpdater({ device, onQueued }: {
  device: CloudAgentDevice;
  onQueued: (item: AssistantUpdate) => void;
}) {
  const [open, setOpen] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState("");
  const [percent, setPercent] = useState<number | null>(null);
  const uploading = percent !== null;
  const update = device.assistantUpdate;
  const busy = update && ["queued", "downloading", "installing"].includes(update.status);
  const blocked = !device.enabled ? "请先启用设备" : !device.online ? "请先连接笔记本 Agent" :
    !device.assistantUpdateSupported ? "请更新并重启笔记本 Agent" :
    !device.deviceOk ? "请先连接 S50" : device.liveBusy ? "请先结束实时体验" : "";

  async function install() {
    if (!file || uploading || busy || blocked) return;
    const target = [device.name, device.agentId, device.s50Ip].filter(Boolean).join(" · ");
    if (!window.confirm("确认覆盖安装语音助手？\n\n设备 " + target + "\n文件 " + file.name +
      "\n\n安装时语音助手可能短暂中断。请确认安装包来源可信。")) return;
    setError("");
    setPercent(0);
    try {
      onQueued(await upload(file, device, setPercent));
      setFile(null);
      setOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "上传失败");
    } finally {
      setPercent(null);
    }
  }

  return (
    <section className="space-y-3 rounded-lg border bg-muted/30 px-4 py-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <PackageOpen className="h-4 w-4 text-primary" aria-hidden />
          <h4 className="font-medium">语音助手</h4>
          {update && <Badge variant={update.status === "completed" ? "pass" : update.status === "failed" ? "fail" : "running"}>
            {labels[update.status]}
          </Badge>}
          {!busy && blocked && <span className="text-xs text-muted-foreground">{blocked}</span>}
        </div>
        {!busy && !open && <Button size="sm" variant="outline" disabled={!!blocked} onClick={() => setOpen(true)}>
          <Upload className="mr-1.5 h-4 w-4" aria-hidden />更新语音助手
        </Button>}
      </div>
      {update && <div role="status" className="min-w-0 space-y-1 [overflow-wrap:anywhere]">
        <p>{update.message}</p>
        <p className="text-xs text-muted-foreground">
          {update.s50Ip && <>S50 {update.s50Ip} · </>}
          {update.name} · {(update.size / 1048576).toFixed(1)} MB · {new Date(update.updatedAt).toLocaleString("zh-CN", { hour12: false })}
        </p>
      </div>}
      {open && !busy && <div className="space-y-2">
        <p className="text-xs text-muted-foreground">选择与当前语音助手签名一致的 APK，最大 256 MB。更新保留应用数据。</p>
        <div className="flex flex-wrap items-center gap-2">
          <Input type="file" accept=".apk" aria-label={"为" + device.name + "选择语音助手 APK"}
            className="min-w-0 flex-1 basis-56" disabled={uploading} onChange={event => {
              const selected = event.target.files?.[0];
              const invalid = selected && (!/\.apk$/i.test(selected.name) || !selected.size || selected.size > 256 * 1048576);
              setFile(invalid ? null : selected ?? null);
              setError(invalid ? "请选择不超过 256 MB 的有效 APK。" : "");
            }} />
          <Button disabled={!!blocked || !file || uploading} onClick={() => void install()}>
            {uploading ? (percent === 100 ? "正在校验…" : "已上传 " + percent + "%") : "上传并安装"}
          </Button>
          <Button variant="ghost" disabled={uploading} onClick={() => { setFile(null); setError(""); setOpen(false); }}>取消</Button>
        </div>
        {uploading && <progress value={percent} max={100} aria-label="APK 上传进度" className="w-full accent-primary" />}
        {error && <p role="alert" className="text-destructive">{error}</p>}
      </div>}
    </section>
  );
}
