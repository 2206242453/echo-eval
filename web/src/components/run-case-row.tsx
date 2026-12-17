import Link from "next/link";
import { ChevronRight } from "lucide-react";
import { CaseActualPaths, CaseExecutionError, CaseExecutionTimes, CasePathLabels } from "@/components/case-execution-details";
import { MetricsChips } from "@/components/case-metrics";
import { CaseVerdictControl } from "@/components/case-verdict-control";
import { RunRerunControls } from "@/components/run-rerun-controls";
import { Badge } from "@/components/ui/badge";
import type { JobCaseStatus, ManualCaseVerdict } from "@/lib/job-case-status";
import type { CaseMetricsBrief } from "@/lib/jobs";

type RunCaseRowData = {
  case_id: string;
  name: string;
  error?: string;
  run_dir?: string;
  metrics?: CaseMetricsBrief;
  path_labels?: string[];
  started_at?: string;
  finished_at?: string;
  device_label?: string;
  judge_label?: string;
  status: JobCaseStatus;
  manualVerdict?: ManualCaseVerdict;
  executionError: boolean;
};

export function RunCaseRow({ jobId, row, detailSearch, canRerun, statusLabel, voice = false }: {
  jobId: string;
  row: RunCaseRowData;
  detailSearch: string;
  canRerun: boolean;
  statusLabel: string;
  voice?: boolean;
}) {
  const title = (
    <span className="block font-semibold [overflow-wrap:anywhere]">{row.case_id}</span>
  );
  const badgeVariant = row.status === "passed" ? "pass"
    : row.status === "failed" || row.status === "error" ? "fail"
    : row.status === "running" ? "running" : "secondary";
  const badgeLabel = row.manualVerdict ? `手工${statusLabel}`
    : voice ? (["passed","failed"].includes(row.status) ? `执行${statusLabel}` : statusLabel) : row.status === "passed" ? "GUI PASS" : row.status === "failed" ? "GUI FAIL" : statusLabel;

  return (
    <li className="min-w-0 px-4 py-4 transition-colors hover:bg-muted/40 sm:px-5">
      <div className="grid min-w-0 items-start gap-x-5 gap-y-3 text-sm sm:grid-cols-2 xl:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)_minmax(0,1fr)_auto]">
        <div className="min-w-0 space-y-1.5">
          {voice || row.run_dir ? (
            <Link
              href={`/runs/${encodeURIComponent(jobId)}/cases/${encodeURIComponent(row.case_id)}${detailSearch}`}
              prefetch={false}
              className="inline-flex max-w-full items-center gap-1 text-primary hover:underline"
            >
              {title}
              <ChevronRight className="size-3.5 shrink-0" aria-hidden="true" />
            </Link>
          ) : title}
          {row.name !== row.case_id ? <p className="text-xs text-muted-foreground [overflow-wrap:anywhere]">{row.name}</p> : null}
          <CasePathLabels pathLabels={row.path_labels} />
          {row.metrics?.actual_paths ? (
            <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
              <span>实测</span><CaseActualPaths paths={row.metrics.actual_paths} />
            </div>
          ) : null}
        </div>

        <div className="min-w-0">
          <dl className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-3 gap-y-1.5 text-xs" aria-label="设备与评判进度">
            <dt className="text-muted-foreground">设备</dt>
            <dd className="[overflow-wrap:anywhere]">{row.device_label || "—"}</dd>
            <dt className="text-muted-foreground">{voice ? "评测" : "GUI"}</dt>
            <dd className="[overflow-wrap:anywhere]">{row.manualVerdict ? badgeLabel : row.judge_label || "—"}</dd>
          </dl>
          {!voice && row.metrics ? <div className="mt-1.5"><MetricsChips metrics={row.metrics} /></div> : null}
        </div>

        <CaseExecutionTimes startedAt={row.started_at} finishedAt={row.finished_at} />

        <div className="flex min-w-0 flex-wrap items-center gap-2 sm:justify-end xl:flex-col xl:items-end">
          <Badge variant={badgeVariant}>{badgeLabel}</Badge>
          {canRerun ? (
            <div className="flex max-w-full flex-wrap items-start gap-2 sm:justify-end">
              <CaseVerdictControl voice={voice} jobId={jobId} caseId={row.case_id} verdict={row.manualVerdict} />
              <RunRerunControls jobId={jobId} caseId={row.case_id} />
            </div>
          ) : null}
        </div>
      </div>
      {row.executionError && <CaseExecutionError reason={row.error} original={!!row.manualVerdict} />}
    </li>
  );
}
