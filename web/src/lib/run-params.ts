import { spawnSync } from "child_process";
import path from "path";
import { pythonChildEnv } from "./python-env";
import { repoRoot } from "./paths";

/** Flat overrides the console can pass for a single job (not written to device.yaml). */
export type RunParamOverrides = {
  dialogue_voiceprint?: boolean;
  voiceprint_grouping?: "auto" | "balanced" | "three-first";
  dialogue_adb_wake?: boolean;
  dialogue_case_video?: boolean;
  dialogue_reply_quiet_sec?: number;
  step_wait_sec?: number;
  head_delay_sec?: number;
  recording_enabled?: boolean;
  tail_sec?: number;
  fps?: number;
  judge_frame_change_threshold_pct?: number;
  max_retries?: number;
  step_settle_sec?: number;
  asr_enabled?: boolean;
  asr_semantic_enabled?: boolean;
  asr_capture_mode?: string;
  asr_window_sec?: number;
  asr_interval_sec?: number;
  asr_early_stop?: boolean;
  latency_enabled?: boolean;
  latency_window_sec?: number;
  mos_enabled?: boolean;
  mos_window_sec?: number;
  mos_input_device?: string;
  wake_enabled?: boolean;
  wake_check_enabled?: boolean;
  skip_launch_ads?: boolean;
  mute_after_case?: boolean;
  use_text_interface?: boolean;
  wake_text?: string;
  wake_wait_sec?: number;
  tts_backend?: string;
  tts_voice?: string;
  tts_prefer_library?: boolean;
  tts_library_dir?: string;
};

export type RunParamDefaults = {
  step_wait_sec: number;
  head_delay_sec: number;
  recording_enabled: boolean;
  tail_sec: number;
  fps: number;
  judge_frame_change_threshold_pct: number;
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

const FALLBACK_DEFAULTS: RunParamDefaults = {
  step_wait_sec: 3,
  head_delay_sec: 1,
  recording_enabled: true,
  tail_sec: 0,
  fps: 1,
  judge_frame_change_threshold_pct: 5,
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
  mos_enabled: true,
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

function pythonBin(): string {
  return process.env.ECHO_EVAL_PYTHON || (process.platform === "win32" ? "python" : "python3");
}

function runPythonJson(code: string, args: string[] = []): unknown {
  const r = spawnSync(pythonBin(), ["-c", code, ...args], {
    cwd: repoRoot(),
    env: pythonChildEnv(),
    encoding: "utf-8",
    windowsHide: true,
  });
  if (r.error) throw r.error;
  if (r.status !== 0) {
    throw new Error((r.stderr || r.stdout || `python exit ${r.status}`).trim());
  }
  const text = (r.stdout || "").trim();
  if (!text) throw new Error("python returned empty output");
  return JSON.parse(text);
}

/** Read current defaults from configs/device.yaml via echo_eval. */
export function readRunParamDefaults(): RunParamDefaults {
  try {
    const raw = runPythonJson(
      "from echo_eval.config import public_run_defaults\n" +
        "import json\n" +
        "print(json.dumps(public_run_defaults(), ensure_ascii=False))"
    ) as Partial<RunParamDefaults>;
    return {
      step_wait_sec: Number(raw.step_wait_sec ?? FALLBACK_DEFAULTS.step_wait_sec),
      head_delay_sec: Number(raw.head_delay_sec ?? FALLBACK_DEFAULTS.head_delay_sec),
      recording_enabled: raw.recording_enabled ?? FALLBACK_DEFAULTS.recording_enabled,
      tail_sec: Number(raw.tail_sec ?? FALLBACK_DEFAULTS.tail_sec),
      fps: Number(raw.fps ?? FALLBACK_DEFAULTS.fps),
      judge_frame_change_threshold_pct: raw.judge_frame_change_threshold_pct ?? FALLBACK_DEFAULTS.judge_frame_change_threshold_pct,
      max_retries: Math.max(1, Math.floor(Number(raw.max_retries ?? FALLBACK_DEFAULTS.max_retries))),
      step_settle_sec: Number(raw.step_settle_sec ?? FALLBACK_DEFAULTS.step_settle_sec),
      asr_enabled: raw.asr_enabled !== undefined ? Boolean(raw.asr_enabled) : FALLBACK_DEFAULTS.asr_enabled,
      asr_semantic_enabled: FALLBACK_DEFAULTS.asr_semantic_enabled,
      asr_capture_mode:
        String(raw.asr_capture_mode ?? FALLBACK_DEFAULTS.asr_capture_mode) ||
        FALLBACK_DEFAULTS.asr_capture_mode,
      asr_window_sec: Number(raw.asr_window_sec ?? FALLBACK_DEFAULTS.asr_window_sec),
      asr_interval_sec: Number(raw.asr_interval_sec ?? FALLBACK_DEFAULTS.asr_interval_sec),
      asr_early_stop:
        raw.asr_early_stop !== undefined
          ? Boolean(raw.asr_early_stop)
          : FALLBACK_DEFAULTS.asr_early_stop,
      latency_enabled:
        raw.latency_enabled !== undefined ? Boolean(raw.latency_enabled) : FALLBACK_DEFAULTS.latency_enabled,
      latency_window_sec: Number(raw.latency_window_sec ?? FALLBACK_DEFAULTS.latency_window_sec),
      mos_enabled: raw.mos_enabled !== undefined ? Boolean(raw.mos_enabled) : FALLBACK_DEFAULTS.mos_enabled,
      mos_window_sec: Number(raw.mos_window_sec ?? FALLBACK_DEFAULTS.mos_window_sec),
      mos_input_device: String(raw.mos_input_device ?? FALLBACK_DEFAULTS.mos_input_device),
      wake_enabled: raw.wake_enabled !== undefined ? Boolean(raw.wake_enabled) : FALLBACK_DEFAULTS.wake_enabled,
      wake_check_enabled: typeof raw.wake_check_enabled === "boolean"
        ? raw.wake_check_enabled : FALLBACK_DEFAULTS.wake_check_enabled,
      skip_launch_ads: raw.skip_launch_ads !== undefined ? Boolean(raw.skip_launch_ads) : FALLBACK_DEFAULTS.skip_launch_ads,
      mute_after_case: raw.mute_after_case ?? FALLBACK_DEFAULTS.mute_after_case,
      use_text_interface: raw.use_text_interface ?? FALLBACK_DEFAULTS.use_text_interface,
      wake_text: String(raw.wake_text ?? FALLBACK_DEFAULTS.wake_text) || FALLBACK_DEFAULTS.wake_text,
      wake_wait_sec: Number(raw.wake_wait_sec ?? FALLBACK_DEFAULTS.wake_wait_sec),
      tts_backend: String(raw.tts_backend ?? FALLBACK_DEFAULTS.tts_backend) || FALLBACK_DEFAULTS.tts_backend,
      tts_voice: String(raw.tts_voice ?? FALLBACK_DEFAULTS.tts_voice) || FALLBACK_DEFAULTS.tts_voice,
      tts_prefer_library:
        raw.tts_prefer_library !== undefined
          ? Boolean(raw.tts_prefer_library)
          : FALLBACK_DEFAULTS.tts_prefer_library,
      tts_library_dir:
        String(raw.tts_library_dir ?? FALLBACK_DEFAULTS.tts_library_dir) ||
        FALLBACK_DEFAULTS.tts_library_dir,
    };
  } catch {
    return { ...FALLBACK_DEFAULTS };
  }
}

/** Keep only known overrides; drop NaN / empty numbers. */
export function sanitizeOverrides(input: RunParamOverrides | null | undefined): RunParamOverrides {
  if (!input) return {};
  const out: RunParamOverrides = {};
  if (typeof input.dialogue_case_video === "boolean") out.dialogue_case_video = input.dialogue_case_video;
  if (input.dialogue_voiceprint === true) {
    out.dialogue_voiceprint = true;
    out.voiceprint_grouping = input.voiceprint_grouping === "balanced" || input.voiceprint_grouping === "three-first"
      ? input.voiceprint_grouping : "auto";
  }
  if (typeof input.dialogue_adb_wake === "boolean") out.dialogue_adb_wake = input.dialogue_adb_wake;
  if (typeof input.wake_check_enabled === "boolean") out.wake_check_enabled = input.wake_check_enabled;
  if (typeof input.asr_semantic_enabled === "boolean") out.asr_semantic_enabled = input.asr_semantic_enabled;
  if (typeof input.recording_enabled === "boolean") out.recording_enabled = input.recording_enabled;
  const quiet = input.dialogue_reply_quiet_sec;
  if (typeof quiet === "number" && Number.isSafeInteger(quiet) && quiet >= 1) out.dialogue_reply_quiet_sec = quiet;
  const threshold = input.judge_frame_change_threshold_pct;
  if (typeof threshold === "number" && threshold >= 0 && threshold <= 100) {
    out.judge_frame_change_threshold_pct = threshold;
  }
  const numKeys = [
    "step_wait_sec",
    "head_delay_sec",
    "tail_sec",
    "fps",
    "max_retries",
    "step_settle_sec",
    "asr_window_sec",
    "asr_interval_sec",
    "latency_window_sec",
    "mos_window_sec",
    "wake_wait_sec",
  ] as const;
  for (const k of numKeys) {
    const v = input[k];
    if (v === undefined || v === null || Number.isNaN(Number(v))) continue;
    const n = Number(v);
    out[k] = k === "max_retries" ? Math.max(1, Math.floor(n)) : Math.max(0, n);
  }
  const boolKeys = [
    "asr_enabled",
    "asr_early_stop",
    "latency_enabled",
    "mos_enabled",
    "wake_enabled",
    "skip_launch_ads",
    "mute_after_case",
    "use_text_interface",
    "tts_prefer_library",
  ] as const;
  for (const k of boolKeys) {
    if (input[k] === undefined || input[k] === null) continue;
    out[k] = Boolean(input[k]);
  }
  if (input.asr_capture_mode !== undefined && input.asr_capture_mode !== null) {
    const m = String(input.asr_capture_mode).trim().toLowerCase();
    if (m === "live" || m === "offline" || m === "hybrid") {
      out.asr_capture_mode = m;
    }
  }
  if (input.mos_input_device !== undefined && input.mos_input_device !== null) {
    out.mos_input_device = String(input.mos_input_device);
  }
  if (input.wake_text !== undefined && input.wake_text !== null) {
    const t = String(input.wake_text).trim();
    if (t) out.wake_text = t;
  }
  if (input.tts_backend !== undefined && input.tts_backend !== null) {
    const b = String(input.tts_backend).trim().toLowerCase();
    if (b === "sapi" || b === "edge" || b === "file" || b === "http") {
      out.tts_backend = b;
    }
  }
  if (input.tts_voice !== undefined && input.tts_voice !== null) {
    const v = String(input.tts_voice).trim();
    if (v) out.tts_voice = v;
  }
  if (input.tts_library_dir !== undefined && input.tts_library_dir !== null) {
    const d = String(input.tts_library_dir).trim();
    if (d) out.tts_library_dir = d;
  }
  return out;
}

/**
 * Write a full JSON config for one job (base device.yaml + overrides).
 * Returns absolute path suitable for `echo_eval --config`.
 */
export function materializeJobConfig(
  outPath: string,
  overrides: RunParamOverrides | null | undefined
): string {
  const clean = sanitizeOverrides(overrides);
  const abs = path.resolve(outPath);
  runPythonJson(
    "from echo_eval.config import materialize_config\n" +
      "import json, sys\n" +
      "overrides = json.loads(sys.argv[1])\n" +
      "path = materialize_config(sys.argv[2], overrides or None)\n" +
      "print(json.dumps({\"path\": str(path)}))",
    [JSON.stringify(clean), abs]
  );
  return abs;
}
