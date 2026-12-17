"use client";

import { useRouter } from "next/navigation";
import { useState, useTransition } from "react";
import type { ManualCaseVerdict } from "@/lib/job-case-status";

export function CaseVerdictControl({ jobId, caseId, verdict, voice }: {
  jobId: string;
  caseId: string;
  verdict?: ManualCaseVerdict;
  voice?: boolean;
}) {
  const router = useRouter();
  const [saving, setSaving] = useState(false);
  const [refreshing, startTransition] = useTransition();
  const [error, setError] = useState("");

  async function save(next: ManualCaseVerdict | null) {
    setSaving(true);
    setError("");
    try {
      const response = await fetch(`/api/runs/${encodeURIComponent(jobId)}/case-verdict`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ caseId, verdict: next }),
      });
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        throw new Error(data?.error || "保存手工标记失败");
      }
      startTransition(() => router.refresh());
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存手工标记失败");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="space-y-1">
      <select
        aria-label={`${caseId} 手工标记`}
        title={voice ? "手工标记仅调整用例执行状态，逐轮问答指标仍按原始证据计算" : "手工标记将覆盖本例全部语料，并重新统计成功率和时延"}
        aria-busy={saving || refreshing}
        className="h-9 max-w-full cursor-pointer rounded-md border border-input bg-card px-2 text-sm font-medium hover:border-primary/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-default disabled:opacity-50"
        value={verdict ?? ""}
        disabled={saving || refreshing}
        onChange={({ target }) => {
          const value = target.value;
          void save(value === "passed" || value === "failed" ? value : null);
        }}
      >
        <option value="">{verdict ? "恢复自动判定" : "手工标记"}</option>
        <option value="passed">整例通过</option>
        <option value="failed">整例失败</option>
      </select>
      {error ? <p role="alert" className="max-w-[12rem] text-xs text-destructive">{error}</p> : null}
    </div>
  );
}
