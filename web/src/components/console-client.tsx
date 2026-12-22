"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Activity, AudioLines, CircleCheck, Clock3, Database, Download, FileSpreadsheet, ListChecks, Play, RefreshCw, SlidersHorizontal, Terminal, Trash2, Upload } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { CloudDeviceSelect, selectedCloudDevice, useCloudDevices } from "@/components/cloud-device-select";
import { ConcurrencyInput } from "@/components/concurrency-input";
import { EvaluationLabelFilter, type EvaluationLabelFilterValue } from "@/components/evaluation-label-filter";
import { MetricsChips } from "@/components/case-metrics";
import { VoiceScoringProgress } from "@/components/voice-scoring-progress";
import type { VoiceScoringStatus } from "@/lib/voice-scoring";
import { PageHeading } from "@/components/page-heading";
import { RunStatusBadge, RunTaskControls } from "@/components/run-task-controls";
import { beijingIsoTimestamp, formatBeijingLog, formatBeijingTime } from "@/lib/beijing-time";
import { RunSchedule } from "@/components/run-schedule";
import { aggregateJobMetrics } from "@/lib/metrics-aggregate";
import type { RemoteRun } from "@/lib/cloud-mode";
import { evaluationLabels, isEvaluationLabel, type EvaluationLabel } from "@/lib/evaluation-label";
import type { JobMeta, JobPauseState } from "@/lib/jobs";
import { uploadVoice } from "@/lib/upload-voice";
import { cn } from "@/lib/utils";

type EnvItem = { key: string; label: string; ok: boolean; detail: string; required: boolean };
type EnvResult = {
  ok: boolean;
  demoMode: boolean;
  items: EnvItem[];
  serial?: string;
  checkedAt: string;
  error?: string;
};
type Dataset = {
  kind?: string;
  label?: EvaluationLabel;
  id: string;
  name: string;
  size: number;
  uploadedAt?: string;
  builtin?: boolean;
};

function formatUploadAt(iso?: string): string {
  return formatBeijingTime(iso, { seconds: false });
}

function formatSize(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}
type JobProgressCase = {
  index: number;
  case_id: string;
  name: string;
  status: string;
  phase?: string;
  phase_label?: string;
  device_status?: string;
  device_label?: string;
  judge_status?: string;
  judge_label?: string;
  run_dir?: string;
};

type JobProgress = {
  total: number;
  done?: number;
  device_done?: number;
  judge_done?: number;
  current_index: number;
  current_case_id: string;
  current_name: string;
  phase: string;
  phase_label: string;
  device_phase_label?: string;
  judge_phase_label?: string;
  cases: JobProgressCase[];
};

type CaseMetrics = {
  asr_accuracy?: number | null;
  asr_passed?: number;
  asr_total?: number;
  latency_mean_sec?: number | null;
  latency_measured?: number;
  latency_no_action?: number;
  mos_mean?: number | null;
  mos_scored?: number;
  mos_na?: number;
};

type Job = {
  taskType?: string;
  voiceMetrics?: [string, string, string?][];
  voiceScoring?: VoiceScoringStatus;
  id: string;
  datasetName: string;
  status: string;
  completed?: boolean;
  backend: string;
  caseId: string | null;
  passed?: number;
  failed?: number;
  errors?: number;
  demo?: boolean;
  results: {
    case_id: string;
    name: string;
    passed: boolean | null;
    run_dir: string;
    metrics?: CaseMetrics;
  }[];
  error?: string;
  note?: string;
  progress?: JobProgress;
  pauseSupported?: boolean;
  pauseState?: JobPauseState;
  recoveryState?: JobMeta["recoveryState"];
  remote?: RemoteRun;
};

type RunActivity = {
  agentId: string;
  job: Job | null;
  busyReason?: string;
  unavailable?: boolean;
};

type CoverageStep = {
  index: number;
  text: string;
  status: string;
  deterministic: boolean;
  ready: boolean;
  reason: string;
};
type CoverageCase = {
  case_id: string;
  name: string;
  skip: boolean;
  skip_reason: string;
  ready: boolean;
  steps: CoverageStep[];
};
type CoverageReport = {
  counts?: Record<string, number>;
  skip_case_ids?: string[];
  cases?: CoverageCase[];
  error?: string;
};

type CalibrateJob = {
  id: string;
  kind?: string;
  datasetName: string;
  status: string;
  backend: string;
  scope?: "pending" | "all";
  retryFailed?: boolean;
  force?: boolean;
  passed?: number;
  failed?: number;
  skipped?: number;
  error?: string;
  logTail?: string;
  steps?: { status: string; case_id: string; step_text: string; attempts?: number; error?: string }[];
};

type RunParams = {
  step_wait_sec: number;
  head_delay_sec: number;
  recording_enabled: boolean;
  tail_sec: number;
  fps: number;
  max_retries: number;
  step_settle_sec: number;
  asr_enabled: boolean;
  asr_semantic_enabled: boolean;
  asr_capture_mode: string;
  asr_window_sec: number;
  asr_interval_sec: number;
  asr_early_stop: boolean;
  latency_enabled: boolean;
  latency_window_sec: number;
  mos_enabled: boolean;
  mos_window_sec: number;
  mos_input_device: string;
  wake_enabled: boolean;
  wake_check_enabled: boolean;
  skip_launch_ads: boolean;
  mute_after_case: boolean;
  use_text_interface: boolean;
  wake_text: string;
  wake_wait_sec: number;
  tts_backend: string;
  tts_voice: string;
  tts_prefer_library: boolean;
  tts_library_dir: string;
};

type TtsVoiceOption = { id: string; label: string; gender?: string; locale?: string };

type LibraryVoice = {
  profile: string;
  backend: string;
  voice: string;
  label: string;
  count: number;
  sample_rel_path?: string;
};

type TtsLibraryStatus = {
  library_root?: string;
  exists?: boolean;
  entry_count?: number;
  missing_files?: number;
  updated_at?: string;
  voices?: LibraryVoice[];
  entries?: Array<{
    case_id?: string;
    step_index?: number;
    text?: string;
    voice_profile?: string;
    source?: string;
  }>;
  error?: string;
};

const PARAM_FALLBACK: RunParams = {
  step_wait_sec: 3,
  head_delay_sec: 1,
  recording_enabled: true,
  tail_sec: 0,
  fps: 1,
  max_retries: 3,
  step_settle_sec: 1,
  asr_enabled: true,
  asr_semantic_enabled: true,
  asr_capture_mode: "offline",
  asr_window_sec: 8,
  asr_interval_sec: 0.3,
  asr_early_stop: false,
  latency_enabled: true,
  latency_window_sec: 8,
  mos_enabled: false,
  mos_window_sec: 5,
  mos_input_device: "",
  wake_enabled: true,
  wake_check_enabled: true,
  skip_launch_ads: false,
  mute_after_case: true,
  use_text_interface: false,
  wake_text: "小翼管家",
  wake_wait_sec: 3,
  tts_backend: "edge",
  tts_voice: "zh-CN-XiaoxiaoNeural",
  tts_prefer_library: true,
  tts_library_dir: "assets/tts_library",
};

const TTS_VOICE_FALLBACK: TtsVoiceOption[] = [
  { id: "zh-CN-XiaoxiaoNeural", label: "晓晓（女·温暖）", gender: "Female" },
  { id: "zh-CN-XiaoyiNeural", label: "晓伊（女·活泼）", gender: "Female" },
  { id: "zh-CN-YunxiNeural", label: "云希（男·阳光）", gender: "Male" },
  { id: "zh-CN-YunyangNeural", label: "云扬（男·新闻）", gender: "Male" },
  { id: "zh-CN-YunjianNeural", label: "云健（男·热情）", gender: "Male" },
  { id: "zh-CN-YunxiaNeural", label: "云夏（男·可爱）", gender: "Male" },
];

const ACTIVE_CAL_KEY = "echo_eval_active_calibrate";

type StepRow = {
  id: string;
  label: string;
  state: "pending" | "running" | "ok" | "fail";
  detail?: string;
};

const STEP_DEFS: { id: string; label: string }[] = [
  { id: "config", label: "读取设备配置" },
  { id: "python", label: "检查 echo-eval 源码" },
  { id: "adb", label: "检查 ADB" },
  { id: "device", label: "连接设备（短超时）" },
  { id: "ffmpeg", label: "检查 FFmpeg" },
  { id: "audio", label: "检查音频播放" },
  { id: "scrcpy", label: "检查 scrcpy（带声录屏）" },
  { id: "tts", label: "检查 TTS / edge-tts" },
  { id: "vl", label: "检查 VL 配置" },
  { id: "mos", label: "MOS 音源 / 拾音（可选）" },
];

function blankSteps(): StepRow[] {
  return STEP_DEFS.map((s) => ({ id: s.id, label: s.label, state: "pending" }));
}

export type ConsoleSection = "env" | "datasets" | "tts" | "calibrate" | "run";

const DATASET_ID_KEY = "echo_eval_dataset_id";
const DATASET_SELECT_CLASS = "h-9 rounded-md border border-input bg-card px-2.5 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/30";

export function ConsoleClient({ section, cloud = false }: { section: ConsoleSection; cloud?: boolean }) {
  const router = useRouter();
  const [mounted, setMounted] = useState(false);
  // Seed a line so SSR/HTML is not stuck on “（暂无日志）”; effects append more.
  const [logs, setLogs] = useState<string[]>([
    "[boot] ConsoleClient 已渲染。若本行之后没有新日志，说明浏览器 JS 未完成加载（请强刷或看 F12）。",
  ]);
  const [env, setEnv] = useState<EnvResult | null>(null);
  const [steps, setSteps] = useState<StepRow[]>(blankSteps);
  const [envChecking, setEnvChecking] = useState(false);
  const [envProgress, setEnvProgress] = useState("点击开始检查，逐项确认运行环境");
  const [envError, setEnvError] = useState("");
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [datasetLabelFilter, setDatasetLabelFilter] = useState<EvaluationLabelFilterValue>("all");
  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const [uploadLabel, setUploadLabel] = useState<EvaluationLabel>("sec-control");
  const [datasetId, setDatasetId] = useState(() => {
    if (typeof window === "undefined") return "__builtin_v012__";
    return sessionStorage.getItem(DATASET_ID_KEY) || "__builtin_v012__";
  });
  const [caseId, setCaseId] = useState("");
  const [voiceVideo, setVoiceVideo] = useState("agent");
  const [voiceprintGrouping, setVoiceprintGrouping] = useState("auto");
  const [voiceprint, setVoiceprint] = useState(false);
  const [dialogueAdbWake, setDialogueAdbWake] = useState(true);
  const [voiceQuiet, setVoiceQuiet] = useState("");
  const [modelJudgeEnabled, setModelJudgeEnabled] = useState(true);
  const [calBackend, setCalBackend] = useState<"auto" | "vl" | "mock">("vl");
  /** pending = 只校准未通过（默认）；all = 全部重新校准 */
  const [calScope, setCalScope] = useState<"pending" | "all">("pending");
  const [params, setParams] = useState<RunParams>(PARAM_FALLBACK);
  const paramDefaults = useRef(PARAM_FALLBACK);
  const [paramSource, setParamSource] = useState("configs/device.yaml");
  const [ttsVoices, setTtsVoices] = useState<TtsVoiceOption[]>(TTS_VOICE_FALLBACK);
  const [ttsPreviewBusy, setTtsPreviewBusy] = useState(false);
  const [ttsPreviewUrl, setTtsPreviewUrl] = useState<string | null>(null);
  const [ttsPreviewError, setTtsPreviewError] = useState("");
  const [ttsLibrary, setTtsLibrary] = useState<TtsLibraryStatus | null>(null);
  const [ttsLibraryBusy, setTtsLibraryBusy] = useState(false);
  const [ttsLibraryMsg, setTtsLibraryMsg] = useState("");
  const [ttsCustomText, setTtsCustomText] = useState("");
  /** Prebuild-only; independent from run/preview tts_* params. */
  const [libBackend, setLibBackend] = useState("edge");
  const [libVoice, setLibVoice] = useState("zh-CN-XiaoxiaoNeural");
  const [libPreviewBusy, setLibPreviewBusy] = useState(false);
  const [libPreviewUrl, setLibPreviewUrl] = useState<string | null>(null);
  const [libPreviewError, setLibPreviewError] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const { devices: agents, loadError: agentLoadError } = useCloudDevices(cloud && section === "run");
  const [pickedAgentId, setPickedAgentId] = useState("");
  const [scheduling, setScheduling] = useState(false);
  const readyAgents = !agentLoadError && agents
    ? agents.filter(({ enabled, online, deviceOk }) => enabled && online && deviceOk === true)
    : [];
  const selectedAgent = selectedCloudDevice(readyAgents, pickedAgentId);
  const selectedAgentId = selectedAgent?.agentId ?? "";
  const [activity, setActivity] = useState<RunActivity | null>(null);
  // Never show controls for the previous device while a new request is in flight.
  const currentActivity = activity?.agentId === selectedAgentId ? activity : null;
  const active = currentActivity?.job ?? null;
  const activeJobId = active?.id;
  const [concurrency, setConcurrency] = useState("1");
  const [calJob, setCalJob] = useState<CalibrateJob | null>(null);
  const [coverage, setCoverage] = useState<CoverageReport | null>(null);
  const [coverageWarn, setCoverageWarn] = useState("");
  const [hostPing, setHostPing] = useState<{
    hostRole?: string;
    hostLabel?: string;
    platform?: string;
    hostname?: string;
    repoRoot?: string;
    portHint?: number;
  } | null>(null);
  const runIdRef = useRef(0);
  const envCheckRef = useRef<AbortController | null>(null);
  const autoStarted = useRef(false);
  const datasetFileInput = useRef<HTMLInputElement>(null);

  const pushLog = useCallback((line: string) => {
    const stamp = beijingIsoTimestamp();
    const full = `[${stamp}] ${formatBeijingLog(line)}`;
    console.log(`[echo-eval][ui] ${full}`);
    setLogs((prev) => [...prev.slice(-80), full]);
  }, []);

  const refreshDatasets = useCallback(async () => {
    try {
      pushLog("GET /api/datasets …");
      const res = await fetch("/api/datasets", { cache: "no-store" });
      const data = (await res.json()) as { items: Dataset[] };
      setDatasets(data.items || []);
      pushLog(`datasets OK count=${(data.items || []).length}`);
    } catch (e) {
      pushLog(`datasets FAIL ${String(e)}`);
      setMsg(`加载数据集失败: ${String(e)}`);
    }
  }, [pushLog]);

  const refreshParamDefaults = useCallback(async () => {
    try {
      pushLog("GET /api/config/defaults …");
      const res = await fetch("/api/config/defaults", { cache: "no-store" });
      const data = (await res.json()) as {
        defaults?: RunParams;
        source?: string;
        error?: string;
      };
      if (!res.ok) throw new Error(data.error || "读取配置默认值失败");
      if (data.defaults) {
        const defaults = { ...PARAM_FALLBACK, ...data.defaults };
        if (section === "run") defaults.mos_enabled = PARAM_FALLBACK.mos_enabled;
        paramDefaults.current = defaults;
        setParams(defaults);
      }
      if (data.source) setParamSource(data.source);
      pushLog(`config defaults OK from ${data.source || "device.yaml"}`);
    } catch (e) {
      pushLog(`config defaults FAIL ${String(e)}`);
    }
  }, [pushLog, section]);

  function setParam<K extends keyof RunParams>(key: K, raw: string) {
    if (
      key === "mos_input_device" ||
      key === "asr_capture_mode" ||
      key === "wake_text" ||
      key === "tts_backend" ||
      key === "tts_voice" ||
      key === "tts_library_dir"
    ) {
      setParams((prev) => ({ ...prev, [key]: raw }));
      return;
    }
    if (
      key === "asr_enabled" ||
      key === "asr_semantic_enabled" ||
      key === "recording_enabled" ||
      key === "latency_enabled" ||
      key === "mos_enabled" ||
      key === "asr_early_stop" ||
      key === "wake_enabled" ||
      key === "wake_check_enabled" ||
      key === "mute_after_case" ||
      key === "use_text_interface" ||
      key === "tts_prefer_library"
    ) {
      return;
    }
    const n = Number(raw);
    if (Number.isNaN(n)) return;
    setParams((prev) => ({
      ...prev,
      [key]: key === "max_retries" ? Math.max(1, Math.floor(n)) : Math.max(0, n),
    }));
  }

  const loadTtsVoices = useCallback(async () => {
    try {
      const res = await fetch("/api/tts/voices?curated=1&locale=zh-CN", { cache: "no-store" });
      const data = (await res.json()) as { voices?: TtsVoiceOption[]; error?: string };
      if (res.ok && Array.isArray(data.voices) && data.voices.length) {
        setTtsVoices(data.voices);
      }
    } catch {
      /* keep fallback list */
    }
  }, []);

  const refreshTtsLibrary = useCallback(async () => {
    try {
      const dir = encodeURIComponent(params.tts_library_dir || "assets/tts_library");
      const res = await fetch(`/api/tts/library?library_dir=${dir}`, { cache: "no-store" });
      const data = (await res.json()) as TtsLibraryStatus;
      if (!res.ok) throw new Error(data.error || `library HTTP ${res.status}`);
      setTtsLibrary(data);
    } catch (e) {
      setTtsLibrary({ error: String(e), entry_count: 0 });
    }
  }, [params.tts_library_dir]);

  async function previewTtsVoice(opts: {
    backend: string;
    voice: string;
    setBusy: (v: boolean) => void;
    setError: (v: string) => void;
    url: string | null;
    setUrl: (v: string | null) => void;
  }) {
    if (opts.backend !== "edge") {
      opts.setError("试听目前仅支持 edge-tts");
      return;
    }
    opts.setBusy(true);
    opts.setError("");
    try {
      if (opts.url) {
        URL.revokeObjectURL(opts.url);
        opts.setUrl(null);
      }
      const res = await fetch("/api/tts/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          backend: "edge",
          voice: opts.voice,
          text: "小翼管家",
        }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error((err as { error?: string }).error || `preview HTTP ${res.status}`);
      }
      const blob = await res.blob();
      opts.setUrl(URL.createObjectURL(blob));
    } catch (e) {
      opts.setError(String(e));
    } finally {
      opts.setBusy(false);
    }
  }

  const libraryVoices = ttsLibrary?.voices || [];
  const asrActive = params.asr_enabled && !params.use_text_interface;
  const wakeActive = params.wake_enabled && !params.use_text_interface;
  const voiceSelected = datasets.find(d => d.id === datasetId)?.kind === "dialogue-voice";
  const showAsrSemantic = cloud && !voiceSelected && !params.use_text_interface;
  const needsAudioLibrary = !voiceSelected && !params.use_text_interface && !libraryVoices.length;

  function selectLibraryVoiceForRun(profile: string) {
    const hit = libraryVoices.find((v) => v.profile === profile);
    if (!hit) return;
    setParams((prev) => ({
      ...prev,
      tts_backend: hit.backend || "edge",
      tts_voice: hit.voice || prev.tts_voice,
      tts_prefer_library: true,
    }));
  }

  async function previewLibraryProfile(
    profile: string,
    opts: {
      setBusy: (v: boolean) => void;
      setError: (v: string) => void;
      url: string | null;
      setUrl: (v: string | null) => void;
    }
  ) {
    opts.setBusy(true);
    opts.setError("");
    try {
      if (opts.url) {
        URL.revokeObjectURL(opts.url);
        opts.setUrl(null);
      }
      const dir = encodeURIComponent(params.tts_library_dir || "assets/tts_library");
      const res = await fetch(
        `/api/tts/library?library_dir=${dir}&sample_profile=${encodeURIComponent(profile)}`,
        { cache: "no-store" }
      );
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error((err as { error?: string }).error || `sample HTTP ${res.status}`);
      }
      const blob = await res.blob();
      opts.setUrl(URL.createObjectURL(blob));
    } catch (e) {
      opts.setError(String(e));
    } finally {
      opts.setBusy(false);
    }
  }

  async function previewTts() {
    const profile = `${params.tts_backend}:${params.tts_voice || "default"}`;
    const inLib = libraryVoices.some((v) => v.profile === profile);
    if (inLib) {
      await previewLibraryProfile(profile, {
        setBusy: setTtsPreviewBusy,
        setError: setTtsPreviewError,
        url: ttsPreviewUrl,
        setUrl: setTtsPreviewUrl,
      });
      return;
    }
    await previewTtsVoice({
      backend: params.tts_backend,
      voice: params.tts_voice,
      setBusy: setTtsPreviewBusy,
      setError: setTtsPreviewError,
      url: ttsPreviewUrl,
      setUrl: setTtsPreviewUrl,
    });
  }

  // Keep run voice selection aligned with library when voices load / change.
  useEffect(() => {
    if (section !== "run") return;
    if (!libraryVoices.length) return;
    const current = `${params.tts_backend}:${params.tts_voice || "default"}`;
    if (!libraryVoices.some((v) => v.profile === current)) {
      selectLibraryVoiceForRun(libraryVoices[0].profile);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only re-sync when library voice list changes
  }, [section, libraryVoices.map((v) => v.profile).join("|")]);

  async function previewLibTts() {
    await previewTtsVoice({
      backend: libBackend,
      voice: libVoice,
      setBusy: setLibPreviewBusy,
      setError: setLibPreviewError,
      url: libPreviewUrl,
      setUrl: setLibPreviewUrl,
    });
  }

  async function prebuildTtsLibrary(force = false) {
    setTtsLibraryBusy(true);
    setTtsLibraryMsg(
      force
        ? "强制重合成中…"
        : "补充合成中（跳过已有，重建缺失文件）…"
    );
    try {
      const res = await fetch("/api/tts/library", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action: "prebuild",
          datasetId,
          backend: libBackend,
          voice: libVoice,
          library_dir: params.tts_library_dir,
          force,
        }),
      });
      if (!res.ok) {
        const errText = await res.text();
        throw new Error(errText.slice(0, 300) || `prebuild HTTP ${res.status}`);
      }
      const reader = res.body?.getReader();
      if (!reader) throw new Error("无进度流");
      const dec = new TextDecoder();
      let buf = "";
      type PrebuildDone = {
        created?: number;
        exists?: number;
        total?: number;
        errors?: Array<{ case_id?: string; step?: string; error?: string }>;
        entry_count?: number;
        error?: string;
      };
      let lastDone: PrebuildDone | null = null;
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let nl: number;
        while ((nl = buf.indexOf("\n")) >= 0) {
          const line = buf.slice(0, nl).trim();
          buf = buf.slice(nl + 1);
          if (!line.startsWith("{")) continue;
          try {
            const ev = JSON.parse(line) as {
              type?: string;
              percent?: number;
              done?: number;
              total?: number;
              label?: string;
              status?: string;
              created?: number;
              exists?: number;
              errors?: number | Array<{ case_id?: string; step?: string; error?: string }>;
              entry_count?: number;
              error?: string;
              text?: string;
            };
            if (ev.type === "start") {
              setTtsLibraryMsg(
                `开始预合成 0/${ev.total ?? "?"} · ${libBackend}/${libVoice}` +
                  " · 仅正式测试语料"
              );
            } else if (ev.type === "progress") {
              setTtsLibraryMsg(
                `进度 ${ev.percent ?? 0}%（${ev.done}/${ev.total}）` +
                  ` · ${ev.label || ""} · ${ev.status || ""}` +
                  ` · 新建 ${ev.created ?? 0} / 已有 ${ev.exists ?? 0}` +
                  (typeof ev.errors === "number" && ev.errors ? ` / 失败 ${ev.errors}` : "")
              );
            } else if (ev.type === "done") {
              lastDone = {
                created: ev.created,
                exists: ev.exists,
                total: ev.total,
                errors: Array.isArray(ev.errors) ? ev.errors : [],
                entry_count: ev.entry_count,
                error: ev.error,
              };
            } else if (ev.type === "error") {
              throw new Error(ev.error || ev.text || "预合成失败");
            }
          } catch (parseErr) {
            if (parseErr instanceof SyntaxError) continue;
            throw parseErr;
          }
        }
      }
      if (!lastDone) throw new Error("预合成未返回完成结果");
      const errList = Array.isArray(lastDone.errors) ? lastDone.errors : [];
      setTtsLibraryMsg(
        `预合成完成（${libBackend}/${libVoice}）：新建 ${lastDone.created ?? 0} / 已有 ${lastDone.exists ?? 0} / 合计 ${lastDone.total ?? 0}` +
          (errList.length ? `，失败 ${errList.length}` : "") +
          `，库内 ${lastDone.entry_count ?? "?"} 条` +
          (errList.length
            ? `\n失败条目可再点「补充缺失」重试：\n` +
              errList
                .slice(0, 8)
                .map(
                  (e: { case_id?: string; step?: string; error?: string }) =>
                    `- ${e.case_id}#${e.step}: ${e.error}`
                )
                .join("\n")
            : "")
      );
      await refreshTtsLibrary();
    } catch (e) {
      setTtsLibraryMsg(String(e));
    } finally {
      setTtsLibraryBusy(false);
    }
  }

  async function addCustomTts() {
    const text = ttsCustomText.trim();
    if (!text) {
      setTtsLibraryMsg("请输入要合成的文本");
      return;
    }
    setTtsLibraryBusy(true);
    setTtsLibraryMsg("");
    try {
      const res = await fetch("/api/tts/library", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action: "custom",
          text,
          backend: libBackend,
          voice: libVoice,
          library_dir: params.tts_library_dir,
        }),
      });
      const data = (await res.json()) as {
        error?: string;
        status?: string;
        entry?: { text?: string; rel_path?: string };
      };
      if (!res.ok) throw new Error(data.error || `custom HTTP ${res.status}`);
      setTtsLibraryMsg(
        data.status === "exists"
          ? `已存在：${data.entry?.text || text}`
          : `已写入库（${libBackend}/${libVoice}）：${data.entry?.text || text}`
      );
      setTtsCustomText("");
      await refreshTtsLibrary();
    } catch (e) {
      setTtsLibraryMsg(String(e));
    } finally {
      setTtsLibraryBusy(false);
    }
  }

  function setBoolParam(
    key:
      | "asr_enabled"
      | "asr_semantic_enabled"
      | "recording_enabled"
      | "latency_enabled"
      | "mos_enabled"
      | "asr_early_stop"
      | "wake_enabled"
      | "wake_check_enabled"
      | "skip_launch_ads"
      | "mute_after_case"
      | "use_text_interface"
      | "tts_prefer_library",
    value: boolean
  ) {
    setParams((prev) => ({ ...prev, [key]: value }));
  }

  const refreshEnv = useCallback(async () => {
    envCheckRef.current?.abort();
    const check = new AbortController();
    envCheckRef.current = check;
    const { signal } = check;
    const runId = ++runIdRef.current;
    pushLog(`环境检查开始 runId=${runId}`);
    setEnvChecking(true);
    setEnvError("");
    setEnv(null);
    setSteps(blankSteps());
    setEnvProgress("① 先探测 /api/ping …");

    const items: EnvItem[] = [];
    let serial: string | undefined;

    try {
      try {
        pushLog("GET /api/ping …");
        const pingRes = await fetch("/api/ping", { cache: "no-store", signal });
        const pingText = await pingRes.text();
        if (signal.aborted) return;
        pushLog(`ping HTTP ${pingRes.status}: ${pingText.slice(0, 220)}`);
        if (!pingRes.ok) throw new Error(`ping 失败 HTTP ${pingRes.status}`);
        try {
          const pingJson = JSON.parse(pingText) as {
            hostRole?: string;
            hostLabel?: string;
            platform?: string;
            hostname?: string;
            repoRoot?: string;
            portHint?: number;
          };
          setHostPing(pingJson);
          if (pingJson.hostRole === "cloud_agent") {
            pushLog(
              `警告：当前打到的是云端 Agent（${pingJson.repoRoot}），不是 Windows 本机。请改用 http://127.0.0.1:59372`
            );
          }
        } catch {
          /* ignore parse */
        }
      } catch (e) {
        if (signal.aborted) return;
        const message = `无法连接本机 API: ${String(e)}。请检查 start.cmd 的启动终端，并打开 http://127.0.0.1:59372。`;
        pushLog(message);
        setEnvError(message);
        setEnvProgress("API 不通，已停止");
        setEnvChecking(false);
        return;
      }

      for (let i = 0; i < STEP_DEFS.length; i++) {
        if (signal.aborted) return;
        const def = STEP_DEFS[i];
        setEnvProgress(`(${i + 1}/${STEP_DEFS.length}) 正在检查：${def.label}`);
        setSteps((prev) =>
          prev.map((s) => (s.id === def.id ? { ...s, state: "running", detail: "检查中…" } : s))
        );
        pushLog(`GET /api/env/step?step=${def.id} …`);

        const ac = new AbortController();
        const abortStep = () => ac.abort();
        signal.addEventListener("abort", abortStep, { once: true });
        const timer = window.setTimeout(abortStep, 20000);
        let item: EnvItem;
        try {
          const res = await fetch(`/api/env/step?step=${encodeURIComponent(def.id)}`, {
            cache: "no-store",
            signal: ac.signal,
          });
          const text = await res.text();
          if (signal.aborted) return;
          pushLog(`step=${def.id} HTTP ${res.status}: ${text.slice(0, 220)}`);
          let data: { item?: EnvItem; serial?: string; error?: string } = {};
          try {
            data = JSON.parse(text) as typeof data;
          } catch {
            data = { error: `非 JSON 响应: ${text.slice(0, 120)}` };
          }
          if (!res.ok) {
            item = {
              key: def.id,
              label: def.label,
              ok: false,
              detail: data.error || `HTTP ${res.status}`,
              required: true,
            };
          } else {
            item = data.item || {
              key: def.id,
              label: def.label,
              ok: false,
              detail: "无返回",
              required: true,
            };
            if (data.serial) serial = data.serial;
          }
        } catch (e) {
          if (signal.aborted) return;
          const aborted = (e as { name?: string }).name === "AbortError";
          item = {
            key: def.id,
            label: def.label,
            ok: false,
            detail: aborted
              ? "本步超时（20s）。请查看当前服务终端的 Python 或 ADB 日志。"
              : `请求失败: ${String(e)}`,
            required: !["audio", "tts", "vl", "mos"].includes(def.id),
          };
          pushLog(`step=${def.id} EXCEPTION ${item.detail}`);
        } finally {
          window.clearTimeout(timer);
          signal.removeEventListener("abort", abortStep);
        }

        items.push(item);
        setSteps((prev) =>
          prev.map((s) =>
            s.id === def.id
              ? { ...s, state: item.ok ? "ok" : "fail", detail: item.detail }
              : s
          )
        );
        setEnvProgress(
          `(${i + 1}/${STEP_DEFS.length}) ${def.label}: ${item.ok ? "OK" : "失败"}`
        );
      }

      const requiredFail = items.filter((it) => it.required && !it.ok);
      const result: EnvResult = {
        ok: requiredFail.length === 0,
        demoMode: requiredFail.length > 0,
        items,
        serial,
        checkedAt: beijingIsoTimestamp(),
      };
      setEnv(result);
      setEnvProgress(result.ok ? "全部完成：环境就绪" : "全部完成：环境未就绪（可用演示任务）");
      pushLog(`环境检查结束 ok=${result.ok}`);
    } catch (e) {
      if (signal.aborted) return;
      const message = String(e);
      pushLog(`环境检查中断 ${message}`);
      setEnvError(message);
      setEnvProgress("检查中断");
      setEnv({
        ok: false,
        demoMode: true,
        items,
        serial,
        checkedAt: beijingIsoTimestamp(),
        error: message,
      });
    } finally {
      if (envCheckRef.current === check) {
        envCheckRef.current = null;
        setEnvChecking(false);
      }
    }
  }, [pushLog]);

  useEffect(() => {
    setMounted(true);
    pushLog("浏览器脚本已加载（hydration OK）");
  }, [pushLog]);

  useEffect(() => {
    if (section !== "env") return;
    return () => envCheckRef.current?.abort();
  }, [section]);

  useEffect(() => {
    if (!mounted || autoStarted.current) return;
    autoStarted.current = true;
    if (section !== "env") void refreshDatasets();
    if (section === "run" || section === "tts" || section === "calibrate") void refreshParamDefaults();
    if (section === "tts") void loadTtsVoices();
    if (section === "tts" || section === "run") void refreshTtsLibrary();
    const savedCal = section === "calibrate" ? sessionStorage.getItem(ACTIVE_CAL_KEY) : null;
    if (savedCal) {
      void (async () => {
        try {
          const res = await fetch(`/api/precondition/calibrate/${savedCal}`, { cache: "no-store" });
          if (!res.ok) {
            sessionStorage.removeItem(ACTIVE_CAL_KEY);
            return;
          }
          const job = (await res.json()) as CalibrateJob;
          setCalJob(job);
          pushLog(`恢复校准任务 ${job.id} status=${job.status}`);
        } catch (e) {
          pushLog(`恢复校准失败 ${String(e)}`);
        }
      })();
    }
  }, [mounted, section, refreshDatasets, refreshParamDefaults, loadTtsVoices, refreshTtsLibrary, pushLog]);

  useEffect(() => {
    if (section !== "run" || (cloud && !selectedAgentId)) return;
    const controller = new AbortController();
    const query = new URLSearchParams({ view: "active" });
    if (cloud) query.set("agentId", selectedAgentId);
    if (activeJobId) query.set("id", activeJobId);
    let timer: number | undefined;

    async function refreshActiveJob() {
      try {
        const response = await fetch(`/api/runs?${query}`, { cache: "no-store", signal: controller.signal });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const { job, busy, reason } = (await response.json()) as { job: Job | null; busy?: boolean; reason?: string };
        if (!controller.signal.aborted) {
          setActivity((current) => {
            // A start/stop operation may have completed since the poll began.
            if (current?.agentId === selectedAgentId && current.job?.id !== activeJobId) return current;
            return { agentId: selectedAgentId, job, busyReason: busy && !job ? reason || "该设备正在使用中。" : undefined };
          });
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          pushLog(`读取进行中的任务失败 ${String(error)}`);
          if (cloud) setActivity((current) => current?.agentId === selectedAgentId && current.job
            ? current : { agentId: selectedAgentId, job: null, unavailable: true });
        }
      } finally {
        // Another browser may start a run on an idle cloud device.
        if ((cloud || activeJobId) && !controller.signal.aborted) {
          timer = window.setTimeout(refreshActiveJob, activeJobId ? 1000 : 5000);
        }
      }
    }

    if (activeJobId) timer = window.setTimeout(refreshActiveJob, 1000);
    else void refreshActiveJob();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [activeJobId, cloud, pushLog, section, selectedAgentId]);

  useEffect(() => {
    if (section !== "calibrate" || !calJob || !["queued", "running"].includes(calJob.status)) return;
    const t = setInterval(async () => {
      const res = await fetch(`/api/precondition/calibrate/${calJob.id}`, { cache: "no-store" });
      if (!res.ok) return;
      const job = (await res.json()) as CalibrateJob;
      setCalJob(job);
      sessionStorage.setItem(ACTIVE_CAL_KEY, job.id);
    }, 1000);
    return () => clearInterval(t);
  }, [calJob, section]);

  async function onUpload() {
    if (!uploadFile || busy) return;
    setBusy(true);
    setMsg("");
    try {
      if (/\.zip$/i.test(uploadFile.name)) {
        const data = await uploadVoice(uploadFile, uploadLabel);
        setDatasetId(data.id);
        setMsg(`已导入 ${data.name}（${evaluationLabels[uploadLabel]}），${data.caseCount} 个用例，${data.roundCount} 轮。`);
      } else {
        const fd = new FormData();
        fd.append("file", uploadFile);
        fd.append("label", uploadLabel);
        const res = await fetch("/api/datasets", { method: "POST", body: fd });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || "上传失败");
        setDatasetId(data.id);
        setMsg(`已上传 ${data.name}（${evaluationLabels[uploadLabel]}）。`);
      }
      setUploadFile(null);
      await refreshDatasets();
    } catch (e) {
      setMsg(String(e));
    } finally {
      setBusy(false);
    }
  }

  async function labelDataset(d: Dataset, label: EvaluationLabel) {
    if (busy || d.label || d.builtin) return;
    setBusy(true);
    setMsg("");
    try {
      const res = await fetch(`/api/datasets/${encodeURIComponent(d.id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label }),
      });
      const data = await res.json();
      if (!res.ok) {
        if (res.status === 404 || res.status === 409) await refreshDatasets();
        throw new Error(data.error || "保存标签失败");
      }
      setDatasets((items) => items.map((item) => item.id === d.id ? { ...item, label: data.label } : item));
      setMsg(`已为 ${d.name} 补标为${evaluationLabels[label]}。`);
    } catch (e) {
      setMsg(String(e));
    } finally {
      setBusy(false);
    }
  }

  function downloadDataset(d: Dataset) {
    pushLog(`下载数据集 ${d.id}`);
    window.open(`/api/datasets/${encodeURIComponent(d.id)}`, "_blank");
  }

  async function deleteDataset(d: Dataset) {
    if (d.builtin) {
      setMsg("内置样例不可删除");
      return;
    }
    if (!window.confirm(`确认删除数据集「${d.name}」？\n上传于 ${formatUploadAt(d.uploadedAt)}`)) {
      return;
    }
    setBusy(true);
    setMsg("");
    try {
      pushLog(`DELETE /api/datasets/${d.id}`);
      const res = await fetch(`/api/datasets/${encodeURIComponent(d.id)}`, { method: "DELETE" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || "删除失败");
      setMsg(`已删除：${d.name}`);
      await refreshDatasets();
      if (datasetId === d.id) {
        setDatasetId("__builtin_v012__");
      }
    } catch (e) {
      setMsg(String(e));
      pushLog(`delete FAIL ${String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    if (!mounted) return;
    sessionStorage.setItem(DATASET_ID_KEY, datasetId);
  }, [datasetId, mounted]);

  const calibrateRunning = !!(calJob && ["queued", "running"].includes(calJob.status));
  const runRunning = !!(active && ["queued", "running"].includes(active.status));
  const activeAgentId = active?.remote?.agentId ?? active?.remote?.targetAgentId;
  const activeAgentName = agents?.find(({ agentId }) => agentId === activeAgentId)?.name;
  const visibleDatasets = datasets.filter(({ label }) => {
    if (datasetLabelFilter === "all") return true;
    return datasetLabelFilter === "unlabeled" ? !label : label === datasetLabelFilter;
  });

  function getDeviceBlock(forSchedule = false) {
    if (!cloud) return;
    if (agentLoadError) return { status: "状态未知", reason: "无法读取设备状态，正在重试。" };
    if (!agents) return { status: "查询中", reason: "正在读取设备…" };
    if (!readyAgents.length) return { status: "无可用设备", reason: "暂无在线且已连接 S50 的设备。" };
    if (!selectedAgent) return {
      status: "未选择设备",
      reason: pickedAgentId ? "原来选择的设备已不可用，请重新选择。" : "请选择要执行本次测试的设备。",
    };
    if (!currentActivity) return { status: "查询中", reason: "正在确认该设备的任务状态…" };
    if (currentActivity.unavailable) return { status: "状态未知", reason: "读取设备任务状态失败，正在重试。" };
    if (forSchedule) return;
    if (runRunning) return { status: "占用中", reason: "该设备已有测试任务，可切换到其他空闲设备。" };
    if (currentActivity.busyReason) return { status: "占用中", reason: currentActivity.busyReason };
  }
  const deviceBlock = getDeviceBlock();
  const deviceHelp = deviceBlock?.reason;

  const datasetPicker = (
    <div className="space-y-2">
      <Label htmlFor="console-dataset">当前数据集</Label>
      <select
        id="console-dataset"
        className="flex h-11 w-full rounded-md border border-input bg-card px-3 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/30"
        value={datasetId}
        disabled={busy}
        onChange={(e) => setDatasetId(e.target.value)}
      >
        {datasets.map((d) => (
          <option key={d.id} value={d.id}>
            {d.kind === "dialogue-voice" ? "主对话语音 · " : ""}{d.name}
            {d.builtin ? "（内置）" : ""}
          </option>
        ))}
      </select>
    </div>
  );

  const pageTitle =
    section === "env"
      ? "环境检查"
      : section === "datasets"
        ? "数据集"
        : section === "tts"
          ? "预合成语音"
          : section === "calibrate"
            ? "预置校准"
            : "开始测试";

  const pageDesc =
    section === "env"
      ? "检查本机 ADB / 设备 / FFmpeg / TTS / VL 等依赖。"
      : section === "datasets"
        ? "上传、选用、下载或删除 Excel/CSV 用例集。"
        : section === "tts"
          ? "将数据集步骤预合成到语音库，裁剪句尾静音。补充合成也会处理库中的旧音频。"
          : section === "calibrate"
            ? "正式开测前校准预置条件（截屏 + VL → ADB）。"
            : "配置本次节奏与评判项，启动或停止测试。";

  async function checkCoverage() {
    setBusy(true);
    setMsg("");
    setCoverageWarn("");
    try {
      pushLog(`POST /api/precondition/coverage dataset=${datasetId}`);
      const res = await fetch("/api/precondition/coverage", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ datasetId, caseId: caseId || null }),
      });
      const data = (await res.json()) as CoverageReport & { error?: string };
      if (!res.ok) throw new Error(data.error || "覆盖检查失败");
      setCoverage(data);
      const skips = data.skip_case_ids || [];
      if (skips.length) {
        setCoverageWarn(
          `有 ${skips.length} 条用例预置未就绪（将在开测时跳过）。建议先「开始校准」。`
        );
      } else {
        setCoverageWarn("");
        setMsg("覆盖检查：全部预置步骤就绪");
      }
      pushLog(
        `coverage OK skip=${skips.length} counts=${JSON.stringify(data.counts || {})}`
      );
    } catch (e) {
      setMsg(String(e));
      pushLog(`coverage FAIL ${String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  function changedRunParams() {
    const keys = Object.keys(params) as (keyof RunParams)[];
    return Object.fromEntries(keys
      .filter((key) => key !== "wake_check_enabled" && key !== "asr_semantic_enabled" && key !== "recording_enabled" && params[key] !== paramDefaults.current[key])
      .map((key) => [key, params[key]]));
  }

  async function startCalibrate() {
    if (runRunning) {
      setMsg("有测试任务正在运行，请先停止后再校准");
      return;
    }
    setBusy(true);
    setMsg("");
    try {
      pushLog(
        `POST /api/precondition/calibrate backend=${calBackend} scope=${calScope}`
      );
      const res = await fetch("/api/precondition/calibrate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          datasetId,
          caseId: caseId || null,
          backend: calBackend,
          scope: calScope,
          params: changedRunParams(),
        }),
      });
      const data = (await res.json()) as CalibrateJob & { error?: string };
      if (!res.ok) throw new Error(data.error || "启动校准失败");
      setCalJob(data);
      sessionStorage.setItem(ACTIVE_CAL_KEY, data.id);
      setMsg(`预置校准已启动：${data.id}`);
    } catch (e) {
      setMsg(String(e));
      pushLog(`calibrate FAIL ${String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function stopCalibrate() {
    if (!calJob) return;
    setBusy(true);
    try {
      await fetch(`/api/precondition/calibrate/${calJob.id}`, { method: "DELETE" });
      const res = await fetch(`/api/precondition/calibrate/${calJob.id}`);
      const job = (await res.json()) as CalibrateJob;
      setCalJob(job);
      sessionStorage.setItem(ACTIVE_CAL_KEY, job.id);
    } finally {
      setBusy(false);
    }
  }

  async function startRun(demo = false, scheduledAt?: string) {
    if (!demo && cloud && !voiceSelected && (!Number.isInteger(Number(concurrency)) || Number(concurrency) < 1 || Number(concurrency) > 21)) {
      setMsg("总并发数需为 1 至 21 的整数");
      return;
    }
    if (!demo && voiceSelected && voiceQuiet && (!Number.isSafeInteger(Number(voiceQuiet)) || Number(voiceQuiet) < 1)) {
      setMsg("主对话追问等待秒数必须是正整数");
      return;
    }
    const block = getDeviceBlock(scheduledAt !== undefined);
    if (!demo && block) {
      setMsg(block.reason);
      return;
    }
    if (!demo && calibrateRunning) {
      setMsg("有预置校准正在运行，请先停止后再开测");
      return;
    }
    setBusy(true);
    setMsg("");
    try {
      if (!demo && coverage && (coverage.skip_case_ids || []).length) {
        setCoverageWarn(
          `提示：仍有 ${(coverage.skip_case_ids || []).length} 条用例预置未就绪，开测时会跳过这些用例。`
        );
      }
      const res = await fetch("/api/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(
          demo
            ? { demo: true }
            : {
                datasetId,
                caseId: caseId || null,
                backend: voiceSelected || modelJudgeEnabled ? "vl" : "mock",
                ...(cloud ? { agentId: selectedAgentId, scheduledAt } : {}),
                ...(cloud && !voiceSelected ? { concurrency: Number(concurrency) } : {}),
                params: {
                  ...changedRunParams(),
                  ...(!voiceSelected ? { recording_enabled: params.recording_enabled } : {}),
                  ...(showAsrSemantic ? { asr_semantic_enabled: params.asr_semantic_enabled } : {}),
                  ...(!voiceSelected && !params.use_text_interface ? { wake_enabled: params.wake_enabled } : {}),
                  ...(!voiceSelected && wakeActive ? { wake_check_enabled: params.wake_check_enabled } : {}),
                  ...(cloud && voiceSelected && voiceprint ? {dialogue_voiceprint: true, voiceprint_grouping: voiceprintGrouping} : {}),
                  ...(cloud && voiceSelected ? {dialogue_adb_wake: dialogueAdbWake} : {}),
                  ...(cloud && voiceSelected && voiceVideo !== "agent" ? {dialogue_case_video: voiceVideo === "on"} : {}),
                  ...(cloud && voiceSelected && voiceQuiet ? {dialogue_reply_quiet_sec: Number(voiceQuiet)} : {}),
                  mos_enabled: params.mos_enabled,
                  mute_after_case: params.mute_after_case,
                },
              }
        ),
      });
      const data = (await res.json()) as Job;
      if (!res.ok) throw new Error((data as { error?: string }).error || "启动失败");
      if (data.demo || data.status === "scheduled") {
        setScheduling(false);
        router.push(`/runs/${encodeURIComponent(data.id)}`);
        return;
      }
      if (cloud) setPickedAgentId(selectedAgentId);
      setActivity({ agentId: selectedAgentId, job: data });
      setMsg(
        data.note || (cloud
          ? `任务已启动：${data.id}。请在本页或「任务管理」查看进度。`
          : `任务已启动：${data.id}。语音由本机进程播放，切换页面不会中断。`)
      );
    } catch (e) {
      setMsg(String(e));
    } finally {
      setBusy(false);
    }
  }

  function progressBadge(status: string) {
    if (status === "passed") return <Badge variant="pass">PASS</Badge>;
    if (status === "failed") return <Badge variant="fail">FAIL</Badge>;
    if (status === "running") return <Badge variant="running">进行中</Badge>;
    if (status === "error") return <Badge variant="fail">ERROR</Badge>;
    if (status === "cancelled") return <Badge variant="secondary">已停止</Badge>;
    return <Badge variant="outline">等待</Badge>;
  }

  const statusBadge = (s: string) => {
    if (s === "passed") return <Badge variant="pass">PASS</Badge>;
    if (s === "failed") return <Badge variant="fail">FAIL</Badge>;
    if (s === "running" || s === "queued") return <Badge variant="running">{s}</Badge>;
    return <Badge variant="secondary">{s}</Badge>;
  };

  const pageIcon = { env: Activity, datasets: Database, tts: AudioLines, calibrate: SlidersHorizontal, run: Play }[section];

  return (
    <div className={cn({
      "grid items-start gap-6 xl:grid-cols-[minmax(0,1.32fr)_minmax(0,1fr)]": section === "run",
      "flex flex-1 flex-col gap-6": section === "datasets",
      "space-y-6": section !== "run" && section !== "datasets",
    })}>
      <div data-dialogue-view={(section==="run" && voiceSelected) || undefined} className={section === "run" ? "space-y-3 xl:col-span-2" : undefined}>
        <PageHeading
          title={pageTitle}
          description={pageDesc}
          icon={pageIcon}
          actions={section === "run" ? (
            <>
              <Button type="button" variant="outline" disabled={busy || (!cloud && runRunning)} onClick={() => void startRun(true)}>
                打开演示任务
              </Button>
              {cloud && (
                <Button type="button" variant="outline" disabled={busy}
                  aria-expanded={scheduling} aria-controls="schedule-run"
                  onClick={() => { setMsg(""); setScheduling(open => !open); }}>
                  <Clock3 aria-hidden="true" className="size-4" />{scheduling ? "收起定时" : "定时开始"}
                </Button>
              )}
              <Button
                type="button"
                disabled={busy || scheduling || runRunning || calibrateRunning || needsAudioLibrary || !!deviceBlock}
                title={deviceHelp ?? (needsAudioLibrary ? "请先预合成语音库音色" : calibrateRunning ? "请先停止预置校准" : undefined)}
                onClick={() => void startRun(false)}
              >
                <Play aria-hidden="true" className="size-4" />{busy ? "处理中…" : "开始测试"}
              </Button>
            </>
          ) : undefined}
        />
        {section === "run" && cloud && scheduling && (
          <RunSchedule busy={busy}
            disabled={!datasetId || needsAudioLibrary || calibrateRunning || !!getDeviceBlock(true)}
            summary={[selectedAgentId || "请选择现场设备", datasets.find(d => d.id === datasetId)?.name || "请选择测试集",
              caseId ? `用例 ${caseId}` : "全部用例"].join(" · ")}
            onSchedule={time => void startRun(false, time)}
          />
        )}
        {section === "run" && msg ? <p role="status" className="rounded-lg border bg-card px-3 py-2 text-sm text-muted-foreground">{msg}</p> : null}
      </div>

      {hostPing && (section === "env" || hostPing.hostRole === "cloud_agent") ? (
        <div
          className={`rounded-lg border px-4 py-3 text-sm [overflow-wrap:anywhere] xl:col-span-2 ${
            hostPing.hostRole === "cloud_agent"
              ? "border-rose-300 bg-rose-50 text-rose-950"
              : "border-emerald-300 bg-emerald-50 text-emerald-950"
          }`}
        >
          <strong>{hostPing.hostLabel || hostPing.hostRole}</strong>
          <span className="ml-2 text-xs opacity-90">
            {hostPing.platform}/{hostPing.hostname} · {hostPing.repoRoot}
          </span>
          {hostPing.hostRole === "cloud_agent" ? (
            <p className="mt-1 text-xs">
              请在 Windows 本机运行 <code>start.cmd</code>，然后打开{" "}
              <code>http://127.0.0.1:59372</code>（不要点 Cursor 云端端口预览）。
            </p>
          ) : null}
        </div>
      ) : null}

      {section === "env" ? (
        <section className="animate-rise grid items-start gap-6 xl:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)]" aria-label="环境检查结果">
          <Card>
            <CardHeader>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle className="flex items-center gap-2"><ListChecks aria-hidden="true" className="size-4 text-primary" />检查结果</CardTitle>
                {envChecking ? <Badge variant="running">检查中</Badge>
                  : env ? <Badge variant={env.ok ? "pass" : "fail"}>{env.ok ? "环境就绪" : "未就绪"}</Badge>
                    : <Badge variant="secondary">等待开始</Badge>}
              </div>
              <CardDescription aria-live="polite">{envProgress}</CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="flex flex-wrap items-center gap-2">
                <Button type="button" disabled={envChecking} onClick={() => void refreshEnv()}>
                  <RefreshCw className="size-4" aria-hidden="true" />{envChecking ? "检查中…" : env || envError ? "重新检查" : "开始检查"}
                </Button>
              </div>
              {envError ? <p role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-800">{envError}</p> : null}
              <ul className="divide-y rounded-lg border">
                {steps.map((s) => (
                  <li key={s.id} className="flex items-start justify-between gap-3 px-3.5 py-3 text-sm sm:px-4">
                    <div className="min-w-0">
                      <div className="font-semibold">{s.label}</div>
                      {s.detail ? <p className="mt-1 text-xs leading-relaxed text-muted-foreground [overflow-wrap:anywhere]">{s.detail}</p> : null}
                    </div>
                    <Badge variant={s.state === "ok" ? "pass" : s.state === "fail" ? "fail" : s.state === "running" ? "running" : "secondary"}>
                      {s.state === "ok" ? "通过" : s.state === "fail" ? "失败" : s.state === "running" ? "检查中" : "等待"}
                    </Badge>
                  </li>
                ))}
              </ul>
            </CardContent>
          </Card>
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2"><Terminal aria-hidden="true" className="size-4 text-primary" />调试日志</CardTitle>
              <CardDescription>与启动终端的 <code>[echo-eval]</code> 日志同步。</CardDescription>
            </CardHeader>
            <CardContent>
              <pre className="max-h-96 min-h-44 overflow-auto whitespace-pre-wrap rounded-lg bg-sidebar p-4 text-xs leading-6 text-sidebar-foreground [overflow-wrap:anywhere]">
                {logs.length ? logs.join("\n") : "暂无日志"}
              </pre>
            </CardContent>
          </Card>
        </section>
      ) : null}

      {section === "datasets" ? (
        <section className="animate-rise flex flex-1 flex-col gap-5">
          <Card className="border-primary/15 bg-gradient-to-br from-card to-accent/55">
            <div className="flex flex-wrap items-center justify-between gap-4 p-5 sm:p-6">
              <div className="flex min-w-0 items-start gap-3 sm:items-center">
                <span className="grid size-11 shrink-0 place-items-center rounded-xl border border-primary/15 bg-primary/10 text-primary" aria-hidden="true">
                  <Upload className="size-5" />
                </span>
                <div className="min-w-0">
                  <CardTitle>上传评测集</CardTitle>
                  <CardDescription id="dataset-file-formats" className="mt-1">支持 XLSX、XLSM、CSV 和 ZIP。选择文件后确认标签再上传。</CardDescription>
                </div>
              </div>
              <form
                className="flex flex-wrap items-center gap-2"
                onSubmit={(e) => {
                  e.preventDefault();
                  void onUpload();
                }}
              >
                <input
                  ref={datasetFileInput}
                  type="file"
                  accept=".csv,.xlsx,.xlsm,.zip"
                  hidden
                  disabled={busy}
                  onChange={({ currentTarget }) => {
                    const file = currentTarget.files?.[0];
                    currentTarget.value = "";
                    if (!file) return;
                    setUploadFile(file);
                    setUploadLabel(/\.zip$/i.test(file.name) ? "dialogue-voice" : "sec-control");
                    setMsg("");
                  }}
                />
                <Button type="button" variant="outline" aria-describedby="dataset-file-formats" disabled={busy} onClick={() => datasetFileInput.current?.click()}>
                  选择文件
                </Button>
                <Label htmlFor="upload-dataset-label">标签</Label>
                <select id="upload-dataset-label" className={DATASET_SELECT_CLASS} value={uploadLabel} disabled={busy || !uploadFile}
                  onChange={(e) => { if (isEvaluationLabel(e.target.value)) setUploadLabel(e.target.value); }}>
                  {Object.entries(evaluationLabels).map(([label, name]) => <option key={label} value={label}>{name}</option>)}
                </select>
                <Button type="submit" disabled={busy || !uploadFile}>
                  <Upload className="size-4" aria-hidden="true" />上传
                </Button>
                {uploadFile ? <p className="w-full truncate text-xs text-muted-foreground" title={uploadFile.name}>{uploadFile.name}</p> : null}
              </form>
            </div>
            {msg ? <p role="status" className="border-t border-primary/15 px-5 py-3 text-sm text-muted-foreground [overflow-wrap:anywhere]">{msg}</p> : null}
          </Card>
          <Card className="flex flex-1 flex-col overflow-hidden">
            <CardHeader className="flex-row flex-wrap items-start justify-between gap-2">
              <div>
                <CardTitle>评测集列表</CardTitle>
                <CardDescription className="mt-1">选中的数据集供预合成、校准和开测使用。</CardDescription>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <EvaluationLabelFilter value={datasetLabelFilter} onChange={setDatasetLabelFilter} includeUnlabeled />
                <Badge variant="secondary">{visibleDatasets.length} 个评测集</Badge>
              </div>
            </CardHeader>
            {visibleDatasets.length ? (
              <div aria-hidden="true" className="hidden grid-cols-[minmax(0,1fr)_9.5rem_5rem_9rem] gap-4 border-y bg-muted/55 px-5 py-2.5 text-xs font-semibold text-muted-foreground lg:grid">
                <span>名称</span><span>上传时间</span><span>大小</span><span className="text-right">操作</span>
              </div>
            ) : null}
            <ul className="flex-1 divide-y divide-border/75" aria-label="评测集列表">
              {visibleDatasets.length ? visibleDatasets.map((d) => {
                const selected = datasetId === d.id;
                return (
                  <li key={d.id} className={cn(
                    "grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-2 px-4 py-3 sm:px-5 lg:grid-cols-[minmax(0,1fr)_9.5rem_5rem_9rem] lg:gap-x-4",
                    selected ? "bg-accent/65" : "hover:bg-muted/35"
                  )}>
                    <button type="button" aria-pressed={selected} disabled={busy} onClick={() => setDatasetId(d.id)}
                      className="flex min-w-0 items-center gap-3 rounded-md text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
                      <span className={cn("hidden size-9 shrink-0 place-items-center rounded-lg sm:grid", selected ? "bg-primary/15 text-primary" : "bg-secondary text-muted-foreground")}>
                        <FileSpreadsheet aria-hidden="true" className="size-4" />
                      </span>
                      <span className="min-w-0">
                        <span className="block truncate text-sm font-semibold" title={d.name}>{d.name}</span>
                        <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
                          <span className={cn("rounded-full border px-2 py-0.5 font-medium", d.label ? "border-primary/20 bg-primary/10 text-primary" : "border-border")}>{d.label ? evaluationLabels[d.label] : "未标注"}</span>
                          {selected ? <span className="inline-flex items-center gap-1 font-medium text-primary"><CircleCheck className="size-3.5" aria-hidden="true" />已选用</span> : null}
                          {d.builtin ? <span>内置</span> : null}
                          <span className="tabular-nums lg:hidden">{formatUploadAt(d.uploadedAt)}{d.size ? ` · ${formatSize(d.size)}` : ""}</span>
                        </span>
                      </span>
                    </button>
                    <span className="hidden text-xs tabular-nums text-muted-foreground lg:block">{formatUploadAt(d.uploadedAt)}</span>
                    <span className="hidden text-xs tabular-nums text-muted-foreground lg:block">{d.size ? formatSize(d.size) : "—"}</span>
                    <div className="flex justify-end gap-1">
                      <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => downloadDataset(d)}
                        aria-label={`下载 ${d.name}`} className="h-8 px-2 sm:px-2.5">
                        <Download className="size-3.5" aria-hidden="true" /><span className="hidden sm:inline">下载</span>
                      </Button>
                      <Button type="button" variant="ghost" size="sm" disabled={busy || !!d.builtin} onClick={() => void deleteDataset(d)}
                        aria-label={`删除 ${d.name}`} title={d.builtin ? "内置样例不可删除" : "删除"}
                        className="h-8 px-2 text-destructive hover:bg-rose-50 hover:text-destructive sm:px-2.5">
                        <Trash2 className="size-3.5" aria-hidden="true" /><span className="hidden sm:inline">删除</span>
                      </Button>
                    </div>
                    {!d.label && !d.builtin ? (
                      <form className="col-span-full flex flex-wrap items-center gap-2 sm:pl-12" onSubmit={(e) => {
                        e.preventDefault();
                        const label = new FormData(e.currentTarget).get("label");
                        if (isEvaluationLabel(label)) void labelDataset(d, label);
                      }}>
                        <select name="label" aria-label={`${d.name} 的标签`} required defaultValue="" disabled={busy} className={DATASET_SELECT_CLASS}>
                          <option value="" disabled>选择标签</option>
                          {Object.entries(evaluationLabels).map(([label, name]) => <option key={label} value={label}>{name}</option>)}
                        </select>
                        <Button type="submit" variant="outline" size="sm" disabled={busy}>补标</Button>
                      </form>
                    ) : null}
                  </li>
                );
              }) : (
                <li className="grid min-h-40 place-items-center border-t px-5 py-6 text-sm text-muted-foreground">
                  {datasetLabelFilter === "all" ? "暂无评测集，请先上传。" : "没有符合当前筛选的评测集。"}
                </li>
              )}
            </ul>
          </Card>
        </section>
      ) : null}

      {section === "tts" ? (
        <section className="animate-rise grid items-start gap-6 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)]">
          <Card>
            <CardHeader>
              <CardTitle>合成设置</CardTitle>
              <CardDescription>为当前数据集生成语音，开测时可直接读取语音库。</CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              {datasetPicker}
              <div className="space-y-2 border-t border-border/60 pt-3">
                <p className="text-sm font-semibold">预合成音色</p>
                <p className="text-xs text-muted-foreground">
                  数据集语料和自定义文本都按这里选择的后端与音色合成。
                </p>
                <div className="grid gap-3 sm:grid-cols-2">
                  <div className="space-y-1">
                    <Label className="text-xs text-muted-foreground">预合成后端</Label>
                    <select
                      className="flex h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
                      value={libBackend}
                      onChange={(e) => setLibBackend(e.target.value)}
                    >
                      <option value="edge">edge-tts（推荐）</option>
                      <option value="sapi">本机 SAPI</option>
                    </select>
                  </div>
                  <div className="space-y-1">
                    <Label className="text-xs text-muted-foreground">预合成音色</Label>
                    <select
                      className="flex h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
                      disabled={libBackend !== "edge"}
                      value={libVoice}
                      onChange={(e) => setLibVoice(e.target.value)}
                    >
                      {ttsVoices.map((v) => (
                        <option key={`lib-${v.id}`} value={v.id}>
                          {v.label || v.id}
                        </option>
                      ))}
                      {!ttsVoices.some((v) => v.id === libVoice) && libVoice ? (
                        <option value={libVoice}>{libVoice}</option>
                      ) : null}
                    </select>
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-3">
                  <Button
                    type="button"
                    variant="secondary"
                    disabled={libPreviewBusy || libBackend !== "edge"}
                    onClick={() => void previewLibTts()}
                  >
                    {libPreviewBusy ? "合成中…" : "试听预合成音色"}
                  </Button>
                  {libPreviewUrl ? (
                    <audio controls src={libPreviewUrl} className="h-8 max-w-full" />
                  ) : null}
                </div>
                {libPreviewError ? (
                  <p className="text-xs text-rose-700">{libPreviewError}</p>
                ) : null}
                <p className="text-xs text-muted-foreground">
                  当前写入音色：
                  <span className="font-medium text-foreground">
                    {" "}
                    {libBackend === "edge"
                      ? ttsVoices.find((v) => v.id === libVoice)?.label || libVoice
                      : "本机 SAPI"}
                  </span>
                  （{libBackend}:{libBackend === "edge" ? libVoice : "default"}）· 库内{" "}
                  {ttsLibrary?.entry_count ?? "—"} 条
                  {ttsLibrary?.missing_files
                    ? `（缺文件 ${ttsLibrary.missing_files}）`
                    : ""}
                </p>
                <div className="flex flex-wrap gap-2 pt-2">
                  <Button type="button" disabled={ttsLibraryBusy || !datasetId} onClick={() => void prebuildTtsLibrary(false)}>
                    <AudioLines className="size-4" aria-hidden="true" />{ttsLibraryBusy ? "处理中…" : "补充缺失"}
                  </Button>
                  <Button type="button" variant="outline" disabled={ttsLibraryBusy || !datasetId} onClick={() => void prebuildTtsLibrary(true)}>
                    强制全部重合成
                  </Button>
                </div>
                <p className="text-xs leading-relaxed text-muted-foreground">「补充缺失」会重建缺失或失败的音频。唤醒录音在「唤醒语音管理」维护。</p>
              </div>
            </CardContent>
          </Card>
          <Card>
            <CardHeader>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle className="flex items-center gap-2"><Database className="size-4 text-primary" aria-hidden="true" />语音库</CardTitle>
                <Button type="button" size="sm" variant="outline" disabled={ttsLibraryBusy} onClick={() => void refreshTtsLibrary()}>
                  <RefreshCw className="size-3.5" aria-hidden="true" />刷新状态
                </Button>
              </div>
            </CardHeader>
            <CardContent className="space-y-4">
                {libraryVoices.length ? (
                  <div className="overflow-x-auto rounded-lg border">
                    <table className="w-full text-left text-xs">
                      <thead className="bg-secondary/50 text-muted-foreground">
                        <tr>
                          <th className="px-3 py-2 font-medium">已入库音色</th>
                          <th className="px-3 py-2 font-medium">profile</th>
                          <th className="px-3 py-2 font-medium">条数</th>
                          <th className="px-3 py-2 font-medium">试听</th>
                        </tr>
                      </thead>
                      <tbody>
                        {libraryVoices.map((v) => (
                          <tr key={v.profile} className="border-t border-border/70">
                            <td className="px-3 py-2 font-medium">{v.label}</td>
                            <td className="px-3 py-2 text-muted-foreground [overflow-wrap:anywhere]">{v.profile}</td>
                            <td className="px-3 py-2">{v.count}</td>
                            <td className="px-3 py-2">
                              <button
                                type="button"
                                className="text-primary underline-offset-2 hover:underline"
                                disabled={libPreviewBusy}
                                onClick={() =>
                                  void previewLibraryProfile(v.profile, {
                                    setBusy: setLibPreviewBusy,
                                    setError: setLibPreviewError,
                                    url: libPreviewUrl,
                                    setUrl: setLibPreviewUrl,
                                  })
                                }
                              >
                                播放样例
                              </button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p className="rounded-lg border border-dashed bg-muted/30 px-4 py-7 text-center text-sm text-muted-foreground">
                    库中尚无音色。选择数据集和音色后，点击「补充缺失」开始生成。
                  </p>
                )}
                <div className="flex flex-col gap-2 border-t pt-4 sm:flex-row sm:items-end">
                  <div className="min-w-0 flex-1 space-y-1">
                    <Label className="text-xs text-muted-foreground">自定义文本（数据集外）</Label>
                    <Input
                      value={ttsCustomText}
                      placeholder="例如：打开设置"
                      maxLength={200}
                      onChange={(e) => setTtsCustomText(e.target.value)}
                    />
                  </div>
                  <Button
                    type="button"
                    variant="secondary"
                    disabled={ttsLibraryBusy || !ttsCustomText.trim()}
                    onClick={() => void addCustomTts()}
                  >
                    写入语音库
                  </Button>
                </div>
                {ttsLibraryMsg ? (
                  <p className="text-xs text-muted-foreground whitespace-pre-wrap">{ttsLibraryMsg}</p>
                ) : null}
                {ttsLibrary?.error ? (
                  <p className="text-xs text-rose-700">{ttsLibrary.error}</p>
                ) : null}
            </CardContent>
          </Card>
        </section>
      ) : null}

      {section === "calibrate" ? (
        <section className="animate-rise grid items-start gap-6 xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
          <Card>
            <CardHeader>
              <CardTitle>校准设置</CardTitle>
              <CardDescription>
                正式开测前独立校准预置条件（截屏+VL→ADB）。与「开始测试」互斥占用设备。
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              {datasetPicker}

            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="cal-backend">校准后端</Label>
                <select
                  id="cal-backend"
                  className="flex h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
                  value={calBackend}
                  onChange={(e) => setCalBackend(e.target.value as "auto" | "vl" | "mock")}
                >
                  <option value="vl">vl</option>
                  <option value="auto">auto</option>
                  <option value="mock">mock（仅联调）</option>
                </select>
              </div>
              <div className="space-y-2">
                <Label>校准范围</Label>
                <div
                  className="grid grid-cols-2 gap-1 rounded-lg border border-border/80 bg-background p-1"
                  role="radiogroup"
                  aria-label="校准范围"
                >
                  <button
                    type="button"
                    role="radio"
                    aria-checked={calScope === "pending"}
                    className={`rounded-md px-3 py-2 text-sm transition-colors ${
                      calScope === "pending"
                        ? "bg-foreground text-background shadow-sm"
                        : "text-muted-foreground hover:bg-secondary"
                    }`}
                    onClick={() => setCalScope("pending")}
                  >
                    只校准未通过
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={calScope === "all"}
                    className={`rounded-md px-3 py-2 text-sm transition-colors ${
                      calScope === "all"
                        ? "bg-foreground text-background shadow-sm"
                        : "text-muted-foreground hover:bg-secondary"
                    }`}
                    onClick={() => setCalScope("all")}
                  >
                    全部重新校准
                  </button>
                </div>
                <p className="text-xs text-muted-foreground">
                  {calScope === "pending"
                    ? "跳过预置已全部通过的用例；失败与未完成的会重训。已通过的步骤只回放 ADB。"
                    : "含已通过步骤一并重训，耗时更长。"}
                </p>
              </div>
            </div>

            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1.5">
                <Label htmlFor="p-retries" className="text-xs text-muted-foreground">
                  单步最多重试次数
                </Label>
                <Input
                  id="p-retries"
                  type="number"
                  min={1}
                  step={1}
                  value={params.max_retries}
                  onChange={(e) => setParam("max_retries", e.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="p-settle" className="text-xs text-muted-foreground">
                  预置步默认等待（秒）
                </Label>
                <Input
                  id="p-settle"
                  type="number"
                  min={0}
                  step={0.5}
                  value={params.step_settle_sec}
                  onChange={(e) => setParam("step_settle_sec", e.target.value)}
                />
              </div>
            </div>

            <div className="flex flex-wrap gap-3">
              <Button type="button" variant="outline" disabled={busy} onClick={() => void checkCoverage()}>
                查看覆盖情况
              </Button>
              <Button
                type="button"
                disabled={busy || runRunning}
                title={runRunning ? "请先停止测试任务" : undefined}
                onClick={() => void startCalibrate()}
              >
                开始校准
              </Button>
              {calibrateRunning ? (
                <Button type="button" variant="destructive" disabled={busy} onClick={() => void stopCalibrate()}>
                  停止校准
                </Button>
              ) : null}
            </div>
            {msg ? <p role="status" className="text-sm text-muted-foreground [overflow-wrap:anywhere]">{msg}</p> : null}
            {coverageWarn ? <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-900">{coverageWarn}</p> : null}
            </CardContent>
          </Card>
          <Card>
            <CardHeader>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle className="flex items-center gap-2"><ListChecks className="size-4 text-primary" aria-hidden="true" />校准结果</CardTitle>
                {calJob ? statusBadge(calJob.status) : null}
              </div>
            </CardHeader>
            <CardContent className="space-y-4">
            {!calJob && !coverage?.cases?.length ? (
              <div className="rounded-lg border border-dashed bg-muted/30 px-4 py-9 text-center text-sm leading-relaxed text-muted-foreground">
                查看覆盖情况或开始校准，结果会显示在这里。
              </div>
            ) : null}
            {calJob ? (
              <div className="space-y-3 rounded-md border border-border/80 bg-secondary/40 px-3 py-3">
                <div className="text-sm font-medium">
                  {calJob.datasetName} · {calJob.backend}
                  {calJob.scope === "all" || calJob.force
                    ? " · 全部重新校准"
                    : " · 只校准未通过"}
                </div>
                <div className="grid grid-cols-3 gap-2 text-center text-sm">
                  <div className="rounded-md bg-background px-2 py-2">
                    <div className="text-xs text-muted-foreground">通过步</div>
                    <div className="text-lg font-semibold">{calJob.passed ?? "—"}</div>
                  </div>
                  <div className="rounded-md bg-background px-2 py-2">
                    <div className="text-xs text-muted-foreground">失败步</div>
                    <div className="text-lg font-semibold">{calJob.failed ?? "—"}</div>
                  </div>
                  <div className="rounded-md bg-background px-2 py-2">
                    <div className="text-xs text-muted-foreground">跳过步</div>
                    <div className="text-lg font-semibold">{calJob.skipped ?? "—"}</div>
                  </div>
                </div>
                {calJob.error ? <p className="text-sm text-rose-700">{formatBeijingLog(calJob.error)}</p> : null}
                <ul className="max-h-40 space-y-1 overflow-y-auto text-xs">
                  {(calJob.steps || []).slice(-40).map((s, i) => (
                    <li key={`${s.case_id}-${i}`} className="truncate">
                      <span className="font-medium uppercase">{s.status}</span> {s.case_id} · {s.step_text}
                      {s.error ? ` · ${formatBeijingLog(s.error)}` : ""}
                    </li>
                  ))}
                </ul>
                <div>
                  <div className="mb-1 text-xs font-medium text-muted-foreground">校准日志（尾部）</div>
                  <pre
                    className="max-h-48 overflow-auto whitespace-pre-wrap rounded-lg bg-sidebar p-3 text-xs leading-5 text-sidebar-foreground [overflow-wrap:anywhere]"
                  >
                    {calJob.logTail ? formatBeijingLog(calJob.logTail) : "（等待日志…）"}
                  </pre>
                </div>
              </div>
            ) : null}

            {coverage?.cases?.length ? (
              <div className="space-y-2">
                <div className="text-sm font-medium">
                  覆盖摘要
                  {coverage.counts
                    ? ` · passed=${coverage.counts.passed ?? 0} untested=${coverage.counts.untested ?? 0} failed=${coverage.counts.failed ?? 0} skip_cases=${coverage.counts.skip_cases ?? 0}`
                    : ""}
                  {(coverage as { cache_path?: string }).cache_path
                    ? ` · cache=${(coverage as { cache_path?: string }).cache_path}`
                    : ""}
                </div>
                <ul className="max-h-48 space-y-1 overflow-y-auto text-xs">
                  {coverage.cases.map((c) => (
                    <li key={c.case_id} className={c.skip ? "text-amber-800" : "text-emerald-800"}>
                      {c.skip ? "SKIP" : "OK"} {c.case_id} {c.name}
                      {c.skip_reason ? ` — ${c.skip_reason}` : ""}
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
          
            </CardContent>
          </Card>
        </section>
      ) : null}

      {section === "run" ? (
        <>
        <section className="animate-rise space-y-6" style={{ animationDelay: "60ms" }}>
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2"><SlidersHorizontal className="size-4 text-primary" aria-hidden="true" />测试参数</CardTitle>
              <CardDescription>扬声器请朝向设备麦克风。参数只影响本次任务。</CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              {datasetPicker}
              {cloud ? (
                <CloudDeviceSelect
                  id="run-agent"
                  label="测试设备"
                  devices={readyAgents}
                  value={selectedAgentId}
                  disabled={busy || !readyAgents.length}
                  help={deviceHelp ? (
                    <>
                      {deviceHelp}
                      {agents && !agentLoadError && !readyAgents.length ? (
                        <> <Link href="/agents" className="font-semibold text-primary underline">设备管理</Link></>
                      ) : null}
                    </>
                  ) : undefined}
                  onChange={(id) => {
                    setPickedAgentId(id);
                    setActivity(null);
                    setMsg("");
                  }}
                />
              ) : null}
              {cloud && !voiceSelected && <ConcurrencyInput value={concurrency} onChange={setConcurrency} disabled={busy} />}
            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="case">用例编号（默认空=跑全部）</Label>
                <Input
                  id="case"
                  value={caseId}
                  onChange={(e) => setCaseId(e.target.value)}
                  placeholder="留空跑全部；也可填单个编号"
                />
              </div>
              {voiceSelected ? <div className="space-y-2">
                <p className="text-sm">主对话语音批测使用数据集原声。现场 Agent 录音并评分，数据按轮回传。</p>
                {cloud && <>
                  <label className="flex items-center gap-2 text-sm font-medium">
                    <input type="checkbox" role="switch" checked={dialogueAdbWake}
                      onChange={e => setDialogueAdbWake(e.target.checked)} aria-describedby="dialogue-wake-help"/>
                    ADB 唤醒
                  </label>
                  <p id="dialogue-wake-help" className="text-xs text-muted-foreground">
                    {dialogueAdbWake ? "每个用例开始时调用一次 ADB，跳过唤醒词播放。" : "每个用例开始时只播放语音唤醒词。"}
                  </p>
                  <label className="flex items-center gap-2 text-sm font-medium">
                    <input type="checkbox" role="switch" checked={voiceprint}
                      onChange={e => setVoiceprint(e.target.checked)} aria-describedby="voiceprint-help" />
                    测试前注册并启用声纹
                  </label>
                  <p id="voiceprint-help" className="text-xs text-muted-foreground">
                    {selectedAgent?.voiceprintBatch
                      ? "使用现场专用录音，复用已注册的测试声纹。切组时重启语音助手。埃及版按批次切换英语或阿语，结束后恢复原语言、成员和开关。"
                      : "需更新现场 Agent 并准备专用声纹音频。"}
                  </p>
                  {voiceprint && <>
                    <Label htmlFor="voiceprint-grouping">声纹注册方式</Label>
                    <select id="voiceprint-grouping" className="w-full rounded border p-2"
                      value={voiceprintGrouping} onChange={e => setVoiceprintGrouping(e.target.value)}>
                      <option value="auto">自动按设备容量和云端大小分组</option>
                      <option value="balanced">兼容模式 · 均衡分组（4 人时 2+2）</option>
                      <option value="three-first">兼容模式 · 优先 3 人一组（4 人时 3+1）</option>
                    </select>
                    <p className="text-xs text-muted-foreground">新版每库最多 32 位，按声纹编码大小分组，每组不超过 48 KiB。旧版和兼容模式每组最多 3 位。组内保持用例原序。</p>
                  </>}
                  <Label htmlFor="dialogue-video">整条用例录屏（带现场声音）</Label>
                  <select id="dialogue-video" className="w-full rounded border p-2" value={voiceVideo} onChange={e => setVoiceVideo(e.target.value)}>
                    <option value="agent">使用 Agent 配置</option><option value="on">开启</option><option value="off">关闭</option>
                  </select>
                  <Label htmlFor="dialogue-quiet">无新回复或播放活动后追问（秒）</Label>
                  <Input id="dialogue-quiet" type="number" min={1} step={1} placeholder="使用 Agent 配置，默认 5 秒"
                    value={voiceQuiet} onChange={e => setVoiceQuiet(e.target.value)}/>
                </>}
              </div> : <div className="space-y-1.5 self-end rounded-lg border border-primary/15 bg-accent/40 px-3 py-2.5">
                <label className="flex items-center gap-2 text-sm font-medium">
                  <input
                    type="checkbox"
                    checked={modelJudgeEnabled}
                    onChange={(e) => setModelJudgeEnabled(e.target.checked)}
                    aria-describedby="model-judge-help"
                  />
                  开启模型评判秒控结果
                </label>
                <p id="model-judge-help" className="text-xs text-muted-foreground">
                  {modelJudgeEnabled
                    ? "使用「系统配置」中的 vl_eval 模型评判。"
                    : "有截图且预期结果非空时，判定 GUI 通过。"}
                </p>
              </div>}
            </div>

            {!voiceSelected && <><div className="space-y-1 rounded-lg border bg-muted/40 px-4 py-3">
              <label className="flex items-center gap-2 text-sm font-medium">
                <input
                  type="checkbox"
                  checked={params.use_text_interface}
                  onChange={(e) => setBoolParam("use_text_interface", e.target.checked)}
                />
                使用 S50 文字接口（ADB）
              </label>
              {params.use_text_interface && (
                <p className="text-xs text-muted-foreground">
                  直接下发文本语料，跳过唤醒、语音外放和 ASR。时延从发送前读取的 S50 时间算到目标动作接口调用结束。
                </p>
              )}
            </div>

            <div className="space-y-4 rounded-lg border bg-muted/40 px-4 py-4">
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <p className="text-sm font-semibold">本次节奏</p>
                <button
                  type="button"
                  className="text-xs text-muted-foreground underline-offset-2 hover:underline"
                  onClick={() => void refreshParamDefaults()}
                >
                  恢复配置默认
                </button>
              </div>
              <p className="text-xs leading-relaxed text-muted-foreground [overflow-wrap:anywhere]">
                默认来自 {paramSource}，调整仅用于本次任务。
              </p>
              <div className="space-y-1">
                <label className="flex items-center gap-2 text-sm font-medium">
                  <input
                    type="checkbox"
                    checked={params.recording_enabled}
                    onChange={(e) => setBoolParam("recording_enabled", e.target.checked)}
                    aria-describedby="recording-help"
                  />
                  录制 S50 屏幕
                </label>
                <p id="recording-help" className="text-xs text-muted-foreground">
                  关闭后，GUI 判分使用首句执行前和各句执行后的截图，设备日志和时延照常采集。离线 ASR 截图评判和录屏音轨 MOS 需要录屏。
                </p>
              </div>
              <div className="grid gap-3 sm:grid-cols-2 2xl:grid-cols-4">
                <div className="space-y-1.5">
                  <Label htmlFor="p-wait" className="text-xs text-muted-foreground">
                    句间等待默认（秒）
                  </Label>
                  <Input
                    id="p-wait"
                    type="number"
                    min={0}
                    step={0.5}
                    value={params.step_wait_sec}
                    onChange={(e) => setParam("step_wait_sec", e.target.value)}
                  />
                  <p className="text-[11px] text-muted-foreground">
                    表「等待时间」优先；多轮对话的轮间距也是上一句的 wait（无单独 round_gap）。
                  </p>
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="p-head" className="text-xs text-muted-foreground">
                    开录延迟（秒）
                  </Label>
                  <Input
                    id="p-head"
                    type="number"
                    min={0}
                    step={0.5}
                    value={params.head_delay_sec}
                    disabled={!params.recording_enabled}
                    onChange={(e) => setParam("head_delay_sec", e.target.value)}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="p-tail" className="text-xs text-muted-foreground">
                    观察结束后额外录制（秒）
                  </Label>
                  <Input
                    id="p-tail"
                    type="number"
                    min={0}
                    step={0.5}
                    value={params.tail_sec}
                    disabled={!params.recording_enabled}
                    onChange={(e) => setParam("tail_sec", e.target.value)}
                  />
                  {!params.use_text_interface && params.recording_enabled && (
                    <p className="text-[11px] text-muted-foreground">
                      末句播完后至少观察 8 秒，已包含各项评测的等待时间。这里填写额外录制的秒数。
                    </p>
                  )}
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="p-fps" className="text-xs text-muted-foreground">
                    抽帧 fps
                  </Label>
                  <Input
                    id="p-fps"
                    type="number"
                    min={0}
                    step={0.5}
                    value={params.fps}
                    disabled={!params.recording_enabled}
                    onChange={(e) => setParam("fps", e.target.value)}
                  />
                </div>
              </div>
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={params.mute_after_case}
                  onChange={(e) => setBoolParam("mute_after_case", e.target.checked)}
                />
                每条用例结束后将音量设为 0
              </label>
            </div>

            <div className="space-y-4 rounded-lg border bg-muted/40 px-4 py-4">
              <p className="text-sm font-semibold">评判项（本次任务）</p>
              {!params.use_text_interface && (
                <p className="text-xs text-muted-foreground">
                  {wakeActive ? "唤醒时优先随机播放一条已上传的录音，无可用录音时用 TTS 播放唤醒词。" : ""}
                  ASR 准确率默认离线抽帧，MOS 默认从录屏取音频。
                </p>
              )}
              {showAsrSemantic && (
                <div className="space-y-1">
                  <label className="flex items-center gap-2 text-sm">
                    <input
                      type="checkbox"
                      checked={params.asr_semantic_enabled}
                      onChange={(e) => setBoolParam("asr_semantic_enabled", e.target.checked)}
                      aria-describedby="asr-semantic-help"
                    />
                    ASR 转写语义评判
                  </label>
                  <p id="asr-semantic-help" className="text-xs leading-relaxed text-muted-foreground">
                    云端异步比对 S50 日志中的转写与语料。数字表达、标点、同音字和不改变词义的儿化差异可判为相同。无需开启 ASR 准确率。
                  </p>
                </div>
              )}
              <div className="grid gap-3 sm:grid-cols-2">
                <label className="flex items-center gap-2 text-sm">
                  <input
                    type="checkbox"
                    checked={asrActive}
                    disabled={params.use_text_interface}
                    onChange={(e) => setBoolParam("asr_enabled", e.target.checked)}
                  />
                  ASR 准确率
                </label>
                <div className="grid grid-cols-2 gap-2 sm:col-span-2 sm:grid-cols-3">
                  <div className="space-y-1">
                    <Label className="text-xs text-muted-foreground">ASR 采图模式</Label>
                    <select
                      className="flex h-10 w-full rounded-md border border-input bg-background px-2 text-sm"
                      disabled={!asrActive}
                      value={params.asr_capture_mode}
                      onChange={(e) => setParam("asr_capture_mode", e.target.value)}
                    >
                      <option value="offline">offline（录屏抽帧，推荐）</option>
                      <option value="hybrid">hybrid（现场+视频补）</option>
                      <option value="live">live（仅现场截屏）</option>
                    </select>
                  </div>
                  <div className="space-y-1">
                    <Label className="text-xs text-muted-foreground">ASR 窗口（秒）</Label>
                    <Input
                      type="number"
                      min={0.5}
                      step={0.5}
                      disabled={!asrActive}
                      value={params.asr_window_sec}
                      onChange={(e) => setParam("asr_window_sec", e.target.value)}
                    />
                  </div>
                  <div className="space-y-1">
                    <Label className="text-xs text-muted-foreground">ASR 间隔（秒）</Label>
                    <Input
                      type="number"
                      min={0.15}
                      step={0.1}
                      disabled={!asrActive}
                      value={params.asr_interval_sec}
                      onChange={(e) => setParam("asr_interval_sec", e.target.value)}
                    />
                  </div>
                </div>
                <label className="flex items-center gap-2 text-sm sm:col-span-2">
                  <input
                    type="checkbox"
                    checked={asrActive && params.asr_early_stop}
                    disabled={!asrActive}
                    onChange={(e) => setBoolParam("asr_early_stop", e.target.checked)}
                  />
                  ASR 早停（live/hybrid 现场采图；字幕闪现时建议关闭）
                </label>
                <label className="flex items-center gap-2 text-sm">
                  <input
                    type="checkbox"
                    checked={params.latency_enabled}
                    onChange={(e) => setBoolParam("latency_enabled", e.target.checked)}
                  />
                  {params.use_text_interface ? "文字指令时延（S50 日志）" : "端到端时延（S50 日志）"}
                </label>
                <div className="space-y-1">
                  <Label className="text-xs text-muted-foreground">指令执行等待窗口（秒）</Label>
                  <Input
                    type="number"
                    min={0.5}
                    step={0.5}
                    disabled={!params.latency_enabled}
                    value={params.latency_window_sec}
                    onChange={(e) => setParam("latency_window_sec", e.target.value)}
                  />
                </div>
                <label className="flex items-center gap-2 text-sm">
                  <input
                    type="checkbox"
                    checked={params.mos_enabled}
                    onChange={(e) => setBoolParam("mos_enabled", e.target.checked)}
                  />
                  TTS MOS
                </label>
                <div className="space-y-1">
                  <Label className="text-xs text-muted-foreground">MOS 录音（秒）</Label>
                  <Input
                    type="number"
                    min={0.5}
                    step={0.5}
                    disabled={!params.mos_enabled}
                    value={params.mos_window_sec}
                    onChange={(e) => setParam("mos_window_sec", e.target.value)}
                  />
                </div>
              </div>
              <div className="space-y-1">
                <Label className="text-xs text-muted-foreground">
                  MOS 麦克风（dshow，可写 audio=名称 或纯名称）
                </Label>
                <Input
                  disabled={!params.mos_enabled}
                  placeholder="例：麦克风阵列 (适用于数字麦克风的英特尔® 智音技术)"
                  value={params.mos_input_device}
                  onChange={(e) => setParam("mos_input_device", e.target.value)}
                />
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                <label className="flex items-center gap-2 text-sm sm:col-span-2">
                  <input
                    type="checkbox"
                    checked={wakeActive}
                    disabled={params.use_text_interface}
                    onChange={(e) => setBoolParam("wake_enabled", e.target.checked)}
                  />
                  用例开始前唤醒
                </label>
                {wakeActive && (
                  <>
                    <div className="space-y-1">
                      <label className="flex items-center gap-2 text-sm">
                        <input
                          type="checkbox"
                          checked={params.wake_check_enabled}
                          onChange={(e) => setBoolParam("wake_check_enabled", e.target.checked)}
                          aria-describedby="wake-check-help"
                        />
                        使用模型确认唤醒
                      </label>
                      <p id="wake-check-help" className="text-xs text-muted-foreground">
                        取消勾选后，唤醒词播完等待 2 秒，再播放第一句语料。
                      </p>
                    </div>
                    <div className="space-y-1">
                      <Label htmlFor="wake-check-wait" className="text-xs text-muted-foreground">唤醒截图等待（秒）</Label>
                      <Input
                        id="wake-check-wait"
                        type="number"
                        min={0}
                        step={0.5}
                        disabled={!params.wake_check_enabled}
                        value={params.wake_wait_sec}
                        onChange={(e) => setParam("wake_wait_sec", e.target.value)}
                      />
                    </div>
                  </>
                )}
                <div className="space-y-1 sm:col-span-2">
                  <Label className="text-xs text-muted-foreground">唤醒词（用于识别及 TTS 回退）</Label>
                  <Input
                    disabled={!wakeActive}
                    value={params.wake_text}
                    onChange={(e) => setParam("wake_text", e.target.value)}
                  />
                </div>
                <label className="flex items-center gap-2 text-sm sm:col-span-2">
                  <input
                    type="checkbox"
                    checked={params.skip_launch_ads}
                    onChange={(e) => setBoolParam("skip_launch_ads", e.target.checked)}
                  />
                  打开 App 后尝试点击开屏广告的「跳过」
                </label>
              </div>
            </div>
              {!params.use_text_interface && <div className="space-y-2 border-t border-border/60 pt-3">
                <p className="text-sm font-medium">开测音色（仅语音库）</p>
                <p className="text-xs text-muted-foreground">
                  优先使用已入库的语音。缺失语料按所选音色合成，Edge 失败时按工程配置处理。
                </p>
                {libraryVoices.length ? (
                  <div className="space-y-1">
                    <Label className="text-xs text-muted-foreground">已入库音色</Label>
                    <select
                      className="flex h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
                      value={`${params.tts_backend}:${params.tts_voice || "default"}`}
                      onChange={(e) => selectLibraryVoiceForRun(e.target.value)}
                    >
                      {libraryVoices.map((v) => (
                        <option key={v.profile} value={v.profile}>
                          {v.label} · {v.count} 条 · {v.profile}
                        </option>
                      ))}
                    </select>
                  </div>
                ) : (
                  <p className="rounded-md border border-amber-200/80 bg-amber-50 px-3 py-2 text-sm text-amber-950">
                    语音库尚无可用音色。请先到侧栏「数据集管理 → 预合成语音」生成后再开测。
                  </p>
                )}
                <div className="flex flex-wrap items-center gap-3">
                  <Button
                    type="button"
                    variant="secondary"
                    disabled={ttsPreviewBusy || !libraryVoices.length}
                    onClick={() => void previewTts()}
                  >
                    {ttsPreviewBusy ? "合成中…" : "试听库内样例"}
                  </Button>
                  {ttsPreviewUrl ? (
                    <audio controls src={ttsPreviewUrl} className="h-8 max-w-full" />
                  ) : null}
                  <label className="flex items-center gap-2 text-xs">
                    <input
                      type="checkbox"
                      checked={params.tts_prefer_library}
                      onChange={(e) => setBoolParam("tts_prefer_library", e.target.checked)}
                    />
                    运行时优先用语音库
                  </label>
                </div>
                {ttsPreviewError ? (
                  <p className="text-xs text-rose-700">{ttsPreviewError}</p>
                ) : null}
              </div>}


            </>}
            {!voiceSelected && coverageWarn ? (
              <p className="rounded-md border border-amber-200/80 bg-amber-50 px-3 py-2 text-sm text-amber-950">
                {coverageWarn}
              </p>
            ) : null}
            </CardContent>
          </Card>
        </section>

        <section className="animate-rise space-y-6 xl:sticky xl:top-24" style={{ animationDelay: "100ms" }}>
        <Card className="overflow-hidden">
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle className="flex items-center gap-2"><Activity className="size-4 text-primary" aria-hidden="true" />当前任务</CardTitle>
              {active ? <RunStatusBadge status={active.status} completed={active.completed} pauseState={active.pauseState} recoveryState={active.recoveryState} /> : (
                <Badge variant="outline">{deviceBlock?.status ?? "空闲"}</Badge>
              )}
            </div>
            <CardDescription>
              {active
                ? `${active.datasetName} · ${active.taskType === "dialogue-voice" ? "主对话" : active.backend}${active.demo ? " · 演示数据" : ""}`
                : "启动后在此查看进度与用例入口"}
            </CardDescription>
            {activeAgentId ? (
              <p className="break-words text-xs text-muted-foreground">
                测试设备 {activeAgentName && activeAgentName !== activeAgentId ? <>{activeAgentName} · </> : null}<span className="font-mono">{activeAgentId}</span>
              </p>
            ) : null}
          </CardHeader>
          <CardContent className="space-y-4">
            {!active ? (
              <div className="space-y-3 rounded-lg border border-dashed bg-muted/30 px-5 py-10 text-center">
                <span className="mx-auto grid size-11 place-items-center rounded-xl bg-card text-primary shadow-sm" aria-hidden="true"><ListChecks className="size-5" /></span>
                <p className="text-sm font-semibold">{deviceHelp ?? "暂无进行中的任务"}</p>
                <p className="text-sm text-muted-foreground">历史结果可在任务管理中查看。</p>
              </div>
            ) : (
              <>
                {runRunning && !active.demo ? (
                  <RunTaskControls key={active.id} job={active} phase={active.progress?.phase} disabled={busy} onUpdate={(job) => {
                    setActivity((current) => current?.job?.id === job.id && current.agentId === selectedAgentId
                      ? { agentId: selectedAgentId, job: job.status === "queued" || job.status === "running" ? job : null }
                      : current);
                  }} />
                ) : null}
                {active.progress ? (
                  <div className="space-y-4 rounded-lg border bg-accent/40 px-4 py-4">
                    <div className="space-y-1.5">
                      <div className="flex flex-wrap items-baseline justify-between gap-2 text-sm">
                        <span className="font-medium">
                          设备 {active.progress.device_done ?? 0}/{active.progress.total}
                          {active.progress.current_case_id
                            ? ` · ${active.progress.current_case_id}`
                            : ""}
                        </span>
                        <span className="text-xs text-muted-foreground">
                          {active.progress.device_phase_label || "设备执行"}
                        </span>
                      </div>
                      <div className="h-2 overflow-hidden rounded-full bg-background">
                        <div
                          className="h-full rounded-full bg-primary transition-all duration-500"
                          style={{
                            width: `${
                              active.progress.total > 0
                                ? Math.min(
                                    100,
                                    Math.round(
                                      ((active.progress.device_done ?? 0) / active.progress.total) * 100
                                    )
                                  )
                                : 0
                            }%`,
                          }}
                        />
                      </div>
                    </div>
                    <div className="space-y-1.5">
                      <div className="flex flex-wrap items-baseline justify-between gap-2 text-sm">
                        <span className="font-medium">
                          {active.taskType==="dialogue-voice" ? "记录" : "评判"} {active.progress.judge_done ?? 0}/{active.progress.total}
                        </span>
                        <span className="text-xs text-muted-foreground">
                          {active.progress.judge_phase_label ||
                            active.progress.phase_label ||
                            "评判"}
                        </span>
                      </div>
                      <div className="h-2 overflow-hidden rounded-full bg-background">
                        <div
                          className="h-full rounded-full bg-emerald-600 transition-all duration-500"
                          style={{
                            width: `${
                              active.progress.total > 0
                                ? Math.min(
                                    100,
                                    Math.round(
                                      ((active.progress.judge_done ?? 0) / active.progress.total) * 100
                                    )
                                  )
                                : 0
                            }%`,
                          }}
                        />
                      </div>
                    </div>
                  </div>
                ) : ["running", "queued"].includes(active.status) ? (
                  <p className="text-sm text-muted-foreground">正在启动用例，稍后显示进度…</p>
                ) : null}
                {active.taskType !== "dialogue-voice" && <div className="grid grid-cols-3 gap-2 text-center text-sm">
                  <div className="rounded-lg border border-emerald-100 bg-emerald-50/70 px-2 py-3 text-emerald-900">
                    <div className="text-xs text-muted-foreground">GUI 通过</div>
                    <div className="text-lg font-semibold">{active.passed ?? "—"}</div>
                  </div>
                  <div className="rounded-lg border border-rose-100 bg-rose-50/70 px-2 py-3 text-rose-900">
                    <div className="text-xs text-muted-foreground">GUI 失败</div>
                    <div className="text-lg font-semibold">{active.failed ?? "—"}</div>
                  </div>
                  <div className="rounded-lg border border-amber-100 bg-amber-50/70 px-2 py-3 text-amber-900">
                    <div className="text-xs text-muted-foreground">错误</div>
                    <div className="text-lg font-semibold">{active.errors ?? "—"}</div>
                  </div>
                </div>}
                {(() => {
                  if (active.taskType === "dialogue-voice") {
                    return <>
                      <VoiceScoringProgress status={active.voiceScoring} />
                      {active.voiceMetrics?.length ? <dl className="grid gap-2 sm:grid-cols-3">
                        {active.voiceMetrics.map(([label, value, percentiles]) => <div className="rounded-md border p-2" key={label}>
                          <dt className="text-xs text-muted-foreground">{label}</dt>
                          <dd className="font-semibold tabular-nums">{value}</dd>
                          {percentiles && <dd className="mt-1 text-xs tabular-nums text-muted-foreground">{percentiles}</dd>}
                        </div>)}
                      </dl> : !active.voiceScoring?.interrupted && <p className="text-sm text-muted-foreground">等待主对话评分结果</p>}
                    </>;
                  }
                  const agg = aggregateJobMetrics(active.results || []);
                  if (!agg.asr_n && !agg.latency_n && !agg.mos_n) return null;
                  return (
                    <div className="grid grid-cols-3 gap-2 text-center text-sm">
                      <div className="rounded-md border border-border/70 bg-card/50 px-2 py-2">
                        <div className="text-[11px] text-muted-foreground">
                          ASR 均{agg.asr_n ? ` · n=${agg.asr_n}` : ""}
                        </div>
                        <div className="font-semibold">
                          {agg.asr_mean != null ? `${(agg.asr_mean * 100).toFixed(0)}%` : "—"}
                        </div>
                      </div>
                      <div className="rounded-md border border-border/70 bg-card/50 px-2 py-2">
                        <div className="text-[11px] text-muted-foreground">
                          平均时延{agg.latency_n ? ` · ${agg.latency_n} 条` : ""}
                        </div>
                        <div className="font-semibold">
                          {agg.latency_mean_sec != null
                            ? `${agg.latency_mean_sec.toFixed(3)}s`
                            : "—"}
                        </div>
                        {agg.latency_n > 0 && <div className="mt-1 text-xs tabular-nums text-muted-foreground" title="按各用例已测时延的均值统计">
                          <div>P50 {agg.latency_p50_sec?.toFixed(3)}s</div>
                          <div>P90 {agg.latency_p90_sec?.toFixed(3)}s</div>
                        </div>}
                      </div>
                      <div className="rounded-md border border-border/70 bg-card/50 px-2 py-2">
                        <div className="text-[11px] text-muted-foreground">
                          MOS 均{agg.mos_n ? ` · n=${agg.mos_n}` : ""}
                        </div>
                        <div className="font-semibold">
                          {agg.mos_mean != null ? agg.mos_mean.toFixed(1) : "—"}
                        </div>
                      </div>
                    </div>
                  );
                })()}
                {cloud && !active.demo && active.note ? <p role="status" className="text-sm text-muted-foreground">{active.note}</p> : null}
                {!active.completed && active.error ? <p className="text-sm text-rose-700">{active.error}</p> : null}
                <ul className="max-h-72 space-y-2 overflow-y-auto">
                  {(active.progress?.cases?.length
                    ? active.progress.cases.map((c) => {
                        const result = (active.results || []).find(
                          (r) => r.case_id === c.case_id
                        );
                        const hasRun = Boolean(result?.run_dir) || Boolean(c.run_dir);
                        const started =
                          hasRun ||
                          !["pending", ""].includes(c.device_status || "pending") ||
                          ["passed", "failed", "error", "skipped"].includes(
                            c.judge_status || c.status
                          );
                        return {
                          key: `${c.index}-${c.case_id}`,
                          case_id: c.case_id,
                          name: c.name,
                          status: c.status,
                          device_label: c.device_label || c.device_status || "",
                          judge_label: c.judge_label || c.judge_status || "",
                          linkable: hasRun || ["passed", "failed"].includes(c.status),
                          show:
                            started ||
                            active.status === "running" ||
                            active.status === "queued",
                          metrics: result?.metrics,
                        };
                      })
                    : (active.results || []).map((r) => ({
                        key: r.case_id,
                        case_id: r.case_id,
                        name: r.name,
                        status:
                          r.passed === true ? "passed" : r.passed === false ? "failed" : "pending",
                        device_label: "",
                        judge_label: "",
                        linkable: Boolean(r.run_dir) || r.passed === true || r.passed === false,
                        show: true,
                        metrics: r.metrics,
                      }))
                  )
                    .filter((row) => row.show)
                    .map((row) => {
                    const body = (
                      <>
                        <span className="min-w-0">
                          <span className="font-medium">{row.case_id}</span>
                          <span className="ml-2 text-muted-foreground">{row.name}</span>
                          <span className="mt-0.5 block text-xs text-muted-foreground">
                            设备：{row.device_label || "—"}
                            <span className="mx-1.5 opacity-40">|</span>
                            {active.taskType === "dialogue-voice" ? "评测" : "GUI"}：{row.judge_label || "—"}
                          </span>
                          {active.taskType !== "dialogue-voice" && <span className="mt-0.5 block">
                            <MetricsChips metrics={row.metrics} />
                          </span>}
                        </span>
                        {progressBadge(row.status)}
                      </>
                    );
                    return (
                      <li key={row.key}>
                        {row.linkable ? (
                          <Link
                            href={`/runs/${active.id}/cases/${encodeURIComponent(row.case_id)}`}
                            className="flex items-center justify-between gap-2 rounded-md border border-border/80 bg-card/60 px-3 py-2 text-sm transition hover:border-primary/40 hover:bg-accent/40"
                          >
                            {body}
                          </Link>
                        ) : (
                          <div className="flex items-center justify-between gap-2 rounded-md border border-border/80 bg-card/60 px-3 py-2 text-sm">
                            {body}
                          </div>
                        )}
                      </li>
                    );
                  })}
                </ul>
                <Link href={`/runs/${active.id}`} className="text-sm font-medium text-primary hover:underline">
                  查看任务详情 →
                </Link>
              </>
            )}
          </CardContent>
        </Card>
        </section>
        </>
      ) : null}
    </div>
  );
}
