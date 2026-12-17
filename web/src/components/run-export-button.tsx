"use client";

import { useState } from "react";
import { Download, FileAudio } from "lucide-react";
import { Button } from "@/components/ui/button";

function downloadFilename(response: Response, jobId: string) {
  const disposition = response.headers.get("Content-Disposition") || "";
  const encodedName = /filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1];
  if (encodedName) {
    try {
      return decodeURIComponent(encodedName);
    } catch {
      // Use the response type when the filename is malformed.
    }
  }
  const type = response.headers.get("Content-Type");
  if (type?.includes("application/zip")) return `${jobId}-语料音频.zip`;
  const extension = type?.includes("text/csv") ? "csv" : "xlsx";
  return `${jobId}-评测结果.${extension}`;
}

export function RunExportButton({ jobId, audio = false }: { jobId: string; audio?: boolean }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const Icon = audio ? FileAudio : Download;

  async function download() {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const response = await fetch(`/api/runs/${encodeURIComponent(jobId)}/export${audio ? "?format=audio" : ""}`, { cache: "no-store" });
      if (!response.ok) {
        const payload = await response.json().catch(() => null) as { error?: string } | null;
        throw new Error(payload?.error || `导出失败（HTTP ${response.status}）`);
      }
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = downloadFilename(response, jobId);
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 30_000);
      if (audio) {
        const count = Number(response.headers.get("X-Audio-Count"));
        const missing = Number(response.headers.get("X-Audio-Missing"));
        setNotice(`已打包 ${count} 个音频${missing ? `，另有 ${missing} 句缺少音频` : ""}`);
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col items-end gap-1">
      <Button type="button" size="sm" disabled={busy} aria-busy={busy} onClick={() => void download()}
        variant={audio ? "outline" : "default"}
        title={audio ? "下载整个任务的语料音频 ZIP，按“用例ID_轮次.wav”命名" : undefined}>
        <Icon className="h-4 w-4" aria-hidden="true" />
        {busy ? (audio ? "正在打包音频…" : "正在导出…") : (audio ? "导出音频文件" : "导出结果")}
      </Button>
      {notice && <p role="status" className="max-w-xs text-right text-xs text-muted-foreground">{notice}</p>}
      {error ? <p role="alert" className="max-w-xs text-right text-xs text-destructive">{error}</p> : null}
    </div>
  );
}
