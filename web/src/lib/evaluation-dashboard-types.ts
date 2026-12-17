export const DASHBOARD_NOTE_MAX_LENGTH = 500;

export type DashboardKind = "sec-control" | "dialogue-voice";
export const controlLatencyKeys = {
  deviceVoice: { fast: "deviceVoiceFast", slow: "deviceVoiceSlow" },
  deviceText: { fast: "deviceTextFast", slow: "deviceTextSlow" },
  endToEnd: { fast: "endToEndFast", slow: "endToEndSlow" },
} as const;
type ControlLatencyKeys = typeof controlLatencyKeys;
type ControlMetric = ControlLatencyKeys[keyof ControlLatencyKeys][keyof ControlLatencyKeys["endToEnd"]];
export type DashboardMetric = "fastSuccess" | "slowSuccess" | "fastLatency" | "slowLatency"
  | "qaSuccess" | "successAsr" | "firstOutput" | "asrTail" | "asrAccuracy" | "replyQuality" | "firstAudio" | "asrFirst" | "ttsMos" | "dialogueMos" | ControlMetric;

export type DashboardSample = { value: number; samples: string; p50?: number | null; p90?: number | null };
export type DashboardMetrics = Partial<Record<DashboardMetric, DashboardSample>>;

export type DashboardRun = {
  id: string;
  datasetName: string;
  at: number;
  note: string;
  attempt?: number;
  metrics: DashboardMetrics;
};

export type DashboardResult = {
  runs: DashboardRun[];
  warning?: string;
};
