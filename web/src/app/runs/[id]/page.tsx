import { CloudVoiceResults } from "@/components/cloud-voice-results";
import Form from "next/form";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Suspense, type ReactNode } from "react";
import { AlertTriangle, ArrowLeft, AudioLines, CircleCheck, CircleX, ClipboardList, ListFilter, Search, Timer, Waves, type LucideIcon } from "lucide-react";
import { readCaseTimingFilterMetrics, readJob, type JobMeta } from "@/lib/jobs";
import { loadJobPathLabels } from "@/lib/job-case-metadata";
import { getJobCaseStatus, getManualCaseVerdict, utteranceSuccessRule, type JobCaseStatus } from "@/lib/job-case-status";
import { readJobPathLatency, type JobLatency } from "@/lib/job-path-latency";
import { readJobsPathSuccess, type JobPathSuccess } from "@/lib/job-path-success";
import { aggregateJobMetrics } from "@/lib/metrics-aggregate";
import { actualPathLabels, asrFilterLabels, caseListHref, caseListSearch, categoryLabels, pageSizes, parseCaseListQuery, resultLabels, type CaseListQuery } from "@/lib/run-case-list-query";
import { Button, buttonVariants } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { PageHeading } from "@/components/page-heading";
import { PathLatencyValues } from "@/components/path-latency-values";
import { getCloudAgent } from "@/lib/cloud-agent-config";
import { RunCaseRow } from "@/components/run-case-row";
import { RunExportButton } from "@/components/run-export-button";
import { RunRerunControls } from "@/components/run-rerun-controls";
import { formatBeijingTime } from "@/lib/beijing-time";
import { RunAutoRefresh, RunStatusBadge, RunTaskControls } from "@/components/run-task-controls";
import { measuredPath } from "@/lib/secperf-path";

export const dynamic = "force-dynamic";

function MetricTile({ label, value, Icon, color, count, countUnit = "条" }: {
  label: string;
  value: string | number;
  Icon: LucideIcon;
  color: string;
  count?: number;
  countUnit?: string;
}) {
  return (
    <Card className="px-3 py-3.5 sm:px-4 sm:py-4">
      <div className={`grid size-8 place-items-center rounded-lg ${color}`}>
        <Icon className="size-4" aria-hidden="true" />
      </div>
      <p className="mt-2.5 text-xs font-medium text-muted-foreground">{label}</p>
      <div className="mt-1 flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
        <span className="text-xl font-bold tracking-tight tabular-nums sm:text-2xl">{value}</span>
        {count ? <span className="text-xs text-muted-foreground">{count} {countUnit}</span> : null}
      </div>
    </Card>
  );
}

const pathLatencyTiles = [
  { path: "fast", label: "实测快路径", color: "bg-emerald-50 text-emerald-700" },
  { path: "slow", label: "实测慢路径", color: "bg-orange-50 text-orange-800" },
] as const;

function PathLatencyTiles({ metrics }: { metrics?: JobLatency }) {
  return (
    <section aria-label="按实测路径统计平均时延、P50 和 P90" aria-busy={!metrics} className="grid gap-2 sm:grid-cols-2 sm:gap-3">
      {pathLatencyTiles.map(({ path, label, color }) => (
        <Card key={path} className="min-w-0 px-3 py-3.5 sm:px-4 sm:py-4">
          <h2 className="mb-2 flex items-center gap-2 text-sm font-medium">
            <span className={`grid size-7 shrink-0 place-items-center rounded-lg ${color}`}>
              <Timer className="size-4" aria-hidden="true" />
            </span>
            {label}
          </h2>
          <PathLatencyValues metrics={metrics} path={path} loading={!metrics} showWss />
        </Card>
      ))}
    </section>
  );
}

async function RunPathLatency({ job }: { job: JobMeta }) {
  return <PathLatencyTiles metrics={await readJobPathLatency(job)} />;
}

const successRateFormat = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 1 });

function PathSuccessValue({ label, result, loading }: { label: string; result?: JobPathSuccess["fast"]; loading: boolean }) {
  return (
    <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="flex flex-wrap items-baseline gap-x-1.5 font-semibold tabular-nums">
        {result?.count ? successRateFormat.format(result.passed / result.count) : loading ? "…" : "—"}
        {result ? <span className="text-[11px] font-normal text-muted-foreground">{result.passed}/{result.count} 句</span> : null}
      </dd>
    </div>
  );
}

function PathSuccessTiles({ metrics, showAsr, loading = false, error = false }: {
  metrics?: JobPathSuccess; showAsr: boolean; loading?: boolean; error?: boolean;
}) {
  return (
    <section aria-labelledby="path-success-heading" aria-busy={loading} className="space-y-2">
      <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1">
        <h2 id="path-success-heading" className="text-sm font-semibold">语料成功率</h2>
        <p className="text-xs text-muted-foreground">按评测集的语料分类统计。{utteranceSuccessRule}</p>
      </div>
      {error ? <p className="text-sm text-muted-foreground">语料成功率暂未加载，请刷新重试。</p> : (
        <div className={`grid gap-2 sm:gap-3 ${showAsr ? "sm:grid-cols-3" : "sm:grid-cols-2"}`}>
          {([["fast", "快路径"], ["slow", "慢路径"]] as const).map(([path, label]) => (
            <Card key={path} className="min-w-0 px-3 py-3.5 sm:px-4 sm:py-4">
              <h3 className="mb-2 text-sm font-medium">{label}</h3>
              <dl className="space-y-1 text-xs">
                <PathSuccessValue label="成功率" result={metrics?.[path]} loading={loading} />
                {showAsr && <PathSuccessValue label="转写相同时的成功率" result={metrics?.asr_match?.[path]} loading={loading} />}
                {metrics && <div className="flex justify-between gap-2 text-muted-foreground">
                  <dt>评判异常</dt><dd className="tabular-nums">{metrics.judge_errors[path]} 句</dd>
                </div>}
              </dl>
            </Card>
          ))}
          {showAsr && (
            <Card className="min-w-0 px-3 py-3.5 sm:px-4 sm:py-4">
              <h3 className="mb-2 text-sm font-medium">ASR 转写</h3>
              <dl className="text-xs">
                <PathSuccessValue label="转写准确率" result={metrics?.asr_accuracy} loading={loading} />
              </dl>
              <p className="mt-1 text-[11px] text-muted-foreground">判为转写相同的句数 ÷ 有转写判定的句数。单独唤醒词不计，包含 GUI 失败的语料。</p>
            </Card>
          )}
        </div>
      )}
      {metrics && metrics.judge_errors.overall > 0 && (
        <p className="text-xs text-muted-foreground">评判异常合计 {metrics.judge_errors.overall} 句</p>
      )}
    </section>
  );
}

async function RunPathSuccess({ job, showAsr }: { job: JobMeta; showAsr: boolean }) {
  const { data } = await readJobsPathSuccess([job]);
  const metrics = data.items?.[job.id];
  return <PathSuccessTiles metrics={metrics} showAsr={showAsr} error={!metrics} />;
}

function countResults(cases: { status: JobCaseStatus }[]) {
  const counts = new Map<string, number>([["all", cases.length]]);
  for (const row of cases) counts.set(row.status, (counts.get(row.status) || 0) + 1);
  return counts;
}

function CaseFilterRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <nav aria-label={label} className="grid grid-cols-[4.5rem_minmax(0,1fr)] items-start gap-x-2">
      <span className="pt-1.5 text-sm text-muted-foreground">{label}</span>
      <div className="flex min-w-0 flex-wrap items-center gap-1.5">{children}</div>
    </nav>
  );
}

export default async function RunDetailPage({ params, searchParams }: {
  params: Promise<{ id: string }>;
  searchParams: Promise<CaseListQuery>;
}) {
  const [{ id }, query] = await Promise.all([params, searchParams]);
  const job = readJob(id);
  if (!job) notFound();
  const agentId = job.remote?.targetAgentId ?? job.remote?.agentId;
  const agentName = agentId ? getCloudAgent(agentId)?.name : undefined;

  const { result: activeResult, category, actualPath: pathFilter, asr, pageSize, page: requestedPage, q } = parseCaseListQuery(query);
  const dialogue = job.taskType === "dialogue-voice";
  const activeCategory = dialogue ? "all" : category;
  const actualPath = dialogue ? "all" : pathFilter;
  const showAsrFilter = !dialogue && job.params?.use_text_interface !== true;
  const activeAsr = showAsrFilter ? asr : "all";
  const agg = aggregateJobMetrics(job.results || []);
  const progressCases = job.progress?.cases || [];
  const resultById = new Map((job.results || []).map((r) => [r.case_id, r]));
  const progressById = new Map(progressCases.map((c) => [c.case_id, c]));
  const scheduled = job.status === "scheduled";
  const running = scheduled || ["queued", "running"].includes(job.status);
  const reviewingAsr = job.results.some(row => row.asrReview?.pending);
  const asrFallback = job.results.filter(row => row.asrReview?.fallback).length;
  const pidTimeout = job.taskType === "dialogue-voice" && job.progress?.phase === "pid_timeout";
  const audioBlocked = job.taskType === "dialogue-voice" && job.progress?.phase === "audio_enhancements_enabled";
  // Finished or cancelled (not demo): allow per-case rerun regardless of pass/fail.
  const canRerunJob = !job.demo && !running;

  // Union progress + results so a single-case rerun (progress subset) does not
  // hide sibling history. Prefer results order when it already has siblings.
  const progressIdSet = new Set(progressCases.map((c) => c.case_id));
  const resultIds = (job.results || []).map((r) => r.case_id);
  const hasSiblingResults = resultIds.some((id) => !progressIdSet.has(id));
  const orderedIds: string[] = [];
  const seenIds = new Set<string>();
  const pushId = (id: string) => {
    if (!id || seenIds.has(id)) return;
    orderedIds.push(id);
    seenIds.add(id);
  };
  if (hasSiblingResults && resultIds.length) {
    for (const id of resultIds) pushId(id);
    for (const c of progressCases) pushId(c.case_id);
  } else if (progressCases.length) {
    for (const c of progressCases) pushId(c.case_id);
    for (const id of resultIds) pushId(id);
  } else {
    for (const id of resultIds) pushId(id);
  }

  const cases = orderedIds.map((caseId) => {
    const r = resultById.get(caseId);
    const c = progressById.get(caseId);
    const automaticStatus = getJobCaseStatus(r, c, job.status);
    const manualVerdict = getManualCaseVerdict(job, caseId);
    const runDirMatches = (c?.run_dir || "") === (r?.run_dir || "");
    const currentResult = automaticStatus === "pending" || (c?.path_labels !== undefined && !runDirMatches)
      ? undefined
      : r;
    return { caseId, r, c, automaticStatus, manualVerdict, status: manualVerdict ?? automaticStatus, currentResult };
  });
  const resultCounts = countResults(cases);
  const keyword = q.normalize("NFKC").toLowerCase();
  let pathLabelsById = new Map<string, string[]>();
  let matchingCases = keyword ? cases.filter(({ caseId, c, r }) =>
    caseId.normalize("NFKC").toLowerCase().includes(keyword) ||
    (c?.name || r?.name || "").normalize("NFKC").toLowerCase().includes(keyword),
  ) : cases;
  if (activeCategory !== "all" && matchingCases.length) {
    const categoryLabel = categoryLabels.get(activeCategory) ?? "";
    pathLabelsById = await loadJobPathLabels(job);
    matchingCases = matchingCases.filter(({ caseId, c, r }) => {
      const corpusPaths = c?.path_labels ?? r?.path_labels ?? pathLabelsById.get(caseId);
      return corpusPaths?.includes(categoryLabel);
    });
  }
  if (activeAsr !== "all" || actualPath !== "all") {
    matchingCases = matchingCases.filter(({ c, automaticStatus, currentResult }) => {
      if (automaticStatus === "pending" || (automaticStatus === "running" && !c?.run_dir)) return false;
      const runDir = c?.run_dir || currentResult?.run_dir;
      if (!runDir) return false;
      const cached = runDir === currentResult?.run_dir ? currentResult.metrics : undefined;
      const cachedAsr = cached?.asr_transcript_status ?? (cached?.asr_text_differs === true ? "mismatch" : undefined);
      const evidence = (activeAsr !== "all" && cachedAsr === undefined) ||
        (actualPath !== "all" && cached?.actual_paths === undefined)
        ? readCaseTimingFilterMetrics(runDir)
        : undefined;
      const transcript = cachedAsr ?? evidence?.asr_transcript_status;
      const actualPaths = cached?.actual_paths ?? evidence?.actual_paths;
      return (activeAsr === "all" || transcript === activeAsr) &&
        (actualPath === "all" || actualPaths?.some((path) => measuredPath(path) === actualPath));
    });
  }
  const filterCounts = matchingCases === cases ? resultCounts : countResults(matchingCases);
  const filteredCases = activeResult === "all" ? matchingCases : matchingCases.filter((row) => row.status === activeResult);
  const listQuery = { result: activeResult, category: activeCategory, actualPath, asr: activeAsr, pageSize, q };
  const totalPages = Math.max(1, Math.ceil(filteredCases.length / pageSize));
  const page = Math.min(totalPages, requestedPage);
  const detailSearch = caseListSearch({ ...listQuery, page });
  const offset = (page - 1) * pageSize;
  const pageCases = filteredCases.slice(offset, offset + pageSize);
  const numberedPages = Array.from(new Set([1, page - 1, page, page + 1, totalPages]))
    .filter((number) => number >= 1 && number <= totalPages)
    .sort((a, b) => a - b);
  if (activeCategory === "all" && pageCases.some(({ c, r }) => c?.path_labels === undefined && r?.path_labels === undefined)) {
    pathLabelsById = await loadJobPathLabels(job);
  }

  const visibleRows = pageCases.map(({ caseId, r, c, automaticStatus, manualVerdict, status, currentResult }) => {
    const stopped = job.status === "cancelled";
    const judgeBusy = ["pending", "queued", "running", "等待"].includes(c?.judge_status || c?.judge_label || "");
    return {
      case_id: caseId,
      name: c?.name || r?.name || caseId,
      error: c?.error || currentResult?.error,
      run_dir: c?.run_dir || currentResult?.run_dir,
      metrics: currentResult?.metrics,
      path_labels: c?.path_labels ?? r?.path_labels ?? pathLabelsById.get(caseId),
      started_at: c?.started_at || currentResult?.started_at,
      finished_at: c?.finished_at || currentResult?.finished_at,
      device_label: stopped && c?.device_status === "running" ? "已停止" : c?.device_label || c?.device_status,
      judge_label: stopped && judgeBusy ? "已停止" : c?.judge_label || c?.judge_status,
      status,
      manualVerdict,
      executionError: automaticStatus === "error",
    };
  });

  const hasQualityMetrics = Boolean(agg.asr_n || agg.mos_n);
  return (
    <div className="animate-rise space-y-6" data-dialogue-view={dialogue || undefined}>
      <PageHeading
        icon={ClipboardList}
        title={dialogue ? "主对话任务详情" : "任务详情"}
        description={job.id}
        actions={<RunStatusBadge status={job.status} completed={job.completed} pauseState={job.pauseState} recoveryState={job.recoveryState} />}
      >
        <Link href="/runs" className="inline-flex items-center gap-2 text-sm font-medium text-muted-foreground hover:text-primary">
          <ArrowLeft className="size-4" aria-hidden="true" /> 历史任务
        </Link>
      </PageHeading>

      <Card className="flex flex-wrap items-start justify-between gap-4 px-4 py-4 sm:px-5">
        <div className="min-w-0 space-y-1 [overflow-wrap:anywhere]">
          <p className="text-sm font-semibold">{job.datasetName}</p>
          <p className="text-xs text-muted-foreground">
            {dialogue ? "语音问答" : `${job.backend} 评判`} · {job.caseId ? `用例 ${job.caseId}` : "全表"}
            {job.status === "cancelled" ? " · 保留已完成用例" : ""}
            {reviewingAsr && " · ASR 转写复核中，统计将自动更新"}
            {asrFallback > 0 && ` · ${asrFallback} 个用例复核异常，按保守规则比对`}
          </p>
          {job.scheduledAt && <p className="text-sm font-medium">
            预约时间 {formatBeijingTime(job.scheduledAt, { seconds: false })}（北京时间）
          </p>}
          {reviewingAsr && !running && <RunAutoRefresh enabled />}
          {agentId ? (
            <p className="text-xs text-muted-foreground">测试设备 {agentName && agentName !== agentId ? <>{agentName} · </> : null}<span className="font-mono">{agentId}</span></p>
          ) : null}
          {job.background && <Link className="inline-block text-xs font-semibold text-primary hover:underline"
            href={"/concurrency?key=" + job.id + "__" + job.remote?.attempt}>
            总并发 {job.background.lanes.length + 1} · 1 台 S50 + {job.background.lanes.length} 路背景流 · 查看线程日志 →
          </Link>}
        </div>
        {running && !job.demo ? (
          <RunTaskControls
            scheduled={scheduled}
            job={{ id: job.id, pauseState: job.pauseState, pauseSupported: job.pauseSupported, recoveryState: job.recoveryState }}
            phase={job.progress?.phase}
          />
        ) : null}
        {canRerunJob ? (
          <div className="flex min-w-0 flex-wrap items-start gap-2">
            <RunRerunControls jobId={job.id} mode="failed" disabled={!resultCounts.get("failed")} />
            <RunRerunControls jobId={job.id} mode="error" disabled={!resultCounts.get("error")} />
            <RunRerunControls jobId={job.id} mode="pending" />
            <RunRerunControls jobId={job.id} />
            {(job.taskType === "dialogue-voice" || !job.params?.use_text_interface) && <RunExportButton jobId={job.id} audio />}
            {job.taskType !== "dialogue-voice" && <RunExportButton jobId={job.id} />}
          </div>
        ) : null}
      </Card>

      {scheduled ? null : job.taskType === "dialogue-voice" ? <CloudVoiceResults job={job} /> : (
        <>
          <div className={hasQualityMetrics ? "grid grid-cols-3 gap-2 sm:gap-3 xl:grid-cols-5" : "grid grid-cols-3 gap-2 sm:gap-3"}>
            <MetricTile label="GUI 通过" value={resultCounts.get("passed") ?? 0} Icon={CircleCheck} color="bg-emerald-50 text-emerald-700" />
            <MetricTile label="GUI 失败" value={resultCounts.get("failed") ?? 0} Icon={CircleX} color="bg-rose-50 text-rose-700" />
            <MetricTile label="错误" value={resultCounts.get("error") ?? 0} Icon={AlertTriangle} color="bg-amber-50 text-amber-800" />
            {hasQualityMetrics ? (
              <>
                <MetricTile label="平均 ASR 准确率" value={agg.asr_mean != null ? `${(agg.asr_mean * 100).toFixed(0)}%` : "—"} count={agg.asr_n} Icon={AudioLines} color="bg-blue-50 text-blue-700" />
                <MetricTile label="平均 MOS" value={agg.mos_mean != null ? agg.mos_mean.toFixed(1) : "—"} count={agg.mos_n} Icon={Waves} color="bg-cyan-50 text-cyan-800" />
              </>
            ) : null}
          </div>
          {job.taskType !== "agent-task" && (
            <Suspense fallback={<PathSuccessTiles showAsr={showAsrFilter} loading />}>
              <RunPathSuccess job={job} showAsr={showAsrFilter} />
            </Suspense>
          )}
          <p className="text-xs text-muted-foreground">时延按实测路径统计。端侧、端到端和 WSS 统计独立通过且有有效打点的语料。ASR 尾字保留全部有效样本。</p>
          <Suspense fallback={<PathLatencyTiles />}>
            <RunPathLatency job={job} />
          </Suspense>
        </>
      )}

      {job.remote && job.note ? <p role="status" className="text-sm text-muted-foreground">{job.note}</p> : null}
      {audioBlocked ? (
        <div role="alert" className="rounded-lg border border-rose-300 bg-rose-50 px-4 py-3 text-sm text-rose-800">
          <p className="font-semibold">麦克风音频增强检查未通过，已停止采集</p>
          <p>{job.progress?.phase_label}</p>
          <p>{running ? "正在保存已有结果。" : "已完成的用例保留原结果，其余用例未执行。"}</p>
        </div>
      ) : pidTimeout ? (
        <div role="alert" className="rounded-lg border border-rose-300 bg-rose-50 px-4 py-3 text-sm text-rose-800">
          <p className="font-semibold">ADB 查询超时，批次采集已中断</p>
          <p>{job.progress?.phase_label}</p>
          <p>请检查 PC2 与 S50 的 ADB 连接。{running ? "正在收尾并保存已采集的结果。" : "恢复连接后，可重跑全部非成功用例，或选择重跑未执行用例。"}</p>
        </div>
      ) : !job.completed && job.error ? <p className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 [overflow-wrap:anywhere]">{job.error}</p> : null}

      {cases.length ? (
        <Card id="case-results" className="scroll-mt-20 px-4 py-4 sm:px-5">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <h2 className="flex items-center gap-2 text-base font-semibold"><ListFilter className="size-4 text-primary" aria-hidden="true" />{dialogue ? "用例执行记录" : "用例结果"}</h2>
            <p className="text-xs tabular-nums text-muted-foreground">
              {visibleRows.length ? `第 ${offset + 1}–${offset + visibleRows.length} 条，共 ${filteredCases.length} 条` : "当前筛选没有匹配的用例。"}
            </p>
          </div>
          <Form action={`/runs/${encodeURIComponent(job.id)}`} prefetch={false} scroll={false}
            role="search" aria-label="搜索用例" className="mb-3 flex w-full max-w-xl min-w-0 items-center gap-2">
            {activeResult !== "all" && <input type="hidden" name="result" value={activeResult} />}
            {activeCategory !== "all" && <input type="hidden" name="category" value={activeCategory} />}
            {actualPath !== "all" && <input type="hidden" name="actualPath" value={actualPath} />}
            {activeAsr !== "all" && <input type="hidden" name="asr" value={activeAsr} />}
            {pageSize !== pageSizes[0] && <input type="hidden" name="pageSize" value={pageSize} />}
            <Input key={q} type="search" name="q" defaultValue={q} aria-label="用例 ID 或名称"
              placeholder="搜索用例 ID 或名称" className="h-9 min-w-0 flex-1" />
            <Button type="submit" variant="outline" size="sm" className="h-9 shrink-0">
              <Search className="size-4" aria-hidden="true" />搜索
            </Button>
            {q && (
              <Button asChild variant="ghost" size="sm" className="h-9 shrink-0">
                <Link href={caseListHref(job.id, { ...listQuery, q: "" })} prefetch={false} scroll={false}>清除</Link>
              </Button>
            )}
          </Form>
          <div className="space-y-2 border-t pt-3">
            <CaseFilterRow label="执行结果">
              {Array.from(resultLabels, ([result, label]) => (
                <Link
                  key={result}
                  href={caseListHref(job.id, { ...listQuery, result })}
                  prefetch={false}
                  scroll={false}
                  aria-current={activeResult === result ? "page" : undefined}
                  className={buttonVariants({ size: "sm", variant: activeResult === result ? "default" : "outline", className: "rounded-full" })}
                >
                  {label} <span className="tabular-nums opacity-80">{filterCounts.get(result) || 0}</span>
                </Link>
              ))}
            </CaseFilterRow>
            {!dialogue && ([
              ["category", "语料路径", categoryLabels],
              ["actualPath", "实测路径", actualPathLabels],
            ] as const).map(([field, name, labels]) => (
              <CaseFilterRow key={field} label={name}>
                {Array.from(labels, ([value, label]) => (
                  <Link
                    key={value}
                    href={caseListHref(job.id, { ...listQuery, [field]: value })}
                    prefetch={false}
                    scroll={false}
                    aria-current={listQuery[field] === value ? "true" : undefined}
                    className={buttonVariants({ size: "sm", variant: listQuery[field] === value ? "secondary" : "ghost" })}
                  >
                    {label}
                  </Link>
                ))}
              </CaseFilterRow>
            ))}
            {showAsrFilter && (
              <CaseFilterRow label="转写结果">
                {asrFilterLabels.map(([value, label]) => (
                  <Link
                    key={value}
                    href={caseListHref(job.id, { ...listQuery, asr: value })}
                    prefetch={false}
                    scroll={false}
                    aria-current={activeAsr === value ? "true" : undefined}
                    className={buttonVariants({ size: "sm", variant: activeAsr === value ? "secondary" : "ghost" })}
                  >
                    {label}
                  </Link>
                ))}
              </CaseFilterRow>
            )}
            <nav className="flex flex-wrap items-center justify-end gap-1.5" aria-label="每页条数">
              <span className="mr-1 text-sm text-muted-foreground">每页</span>
              {pageSizes.map((size) => (
                <Link
                  key={size}
                  href={caseListHref(job.id, { ...listQuery, pageSize: size })}
                  prefetch={false}
                  scroll={false}
                  aria-label={`每页 ${size} 条`}
                  aria-current={size === pageSize ? "true" : undefined}
                  className={buttonVariants({ size: "sm", variant: size === pageSize ? "secondary" : "ghost" })}
                >
                  {size} 条
                </Link>
              ))}
            </nav>
          </div>
        </Card>
      ) : (
        <Card className="px-4 py-8 text-center text-sm text-muted-foreground">暂无用例记录。</Card>
      )}

      {visibleRows.length ? (
        <>
          <Card>
            <ul className="divide-y" aria-label="用例列表">
              {visibleRows.map((row) => (
                <RunCaseRow
                  key={row.case_id}
                  jobId={job.id}
                  row={row}
                  detailSearch={detailSearch}
                  voice={job.taskType === "dialogue-voice"}
                  canRerun={canRerunJob}
                  statusLabel={resultLabels.get(row.status) || row.status}
                />
              ))}
            </ul>
          </Card>
          {totalPages > 1 ? (
            <nav className="flex flex-wrap items-center justify-end gap-2" aria-label="用例分页">
              {page > 1 ? (
                <Link href={`${caseListHref(job.id, { ...listQuery, page: page - 1 })}#case-results`} prefetch={false}
                  className={buttonVariants({ size: "sm", variant: "outline" })}>上一页</Link>
              ) : (
                <span className={buttonVariants({ size: "sm", variant: "outline", className: "opacity-50" })}
                  aria-disabled="true">上一页</span>
              )}
              {numberedPages.map((number, index) => (
                <span key={number} className="flex items-center gap-2">
                  {index > 0 && number - numberedPages[index - 1] > 1 ? <span aria-hidden="true">…</span> : null}
                  {number === page ? (
                    <span aria-current="page" aria-label={`第 ${number} 页`}
                      className={buttonVariants({ size: "sm", variant: "default" })}>{number}</span>
                  ) : (
                    <Link href={`${caseListHref(job.id, { ...listQuery, page: number })}#case-results`} prefetch={false}
                      aria-label={`第 ${number} 页`}
                      className={buttonVariants({ size: "sm", variant: "outline" })}>{number}</Link>
                  )}
                </span>
              ))}
              {page < totalPages ? (
                <Link href={`${caseListHref(job.id, { ...listQuery, page: page + 1 })}#case-results`} prefetch={false}
                  className={buttonVariants({ size: "sm", variant: "outline" })}>下一页</Link>
              ) : (
                <span className={buttonVariants({ size: "sm", variant: "outline", className: "opacity-50" })}
                  aria-disabled="true">下一页</span>
              )}
            </nav>
          ) : null}
        </>
      ) : null}
    </div>
  );
}
