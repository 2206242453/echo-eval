export type SecPerfRawLogs = {
  raw_log_lines?: string[];
  raw_log_omitted?: number;
};

export type CloudSecperfEvidence = SecPerfRawLogs & {
  session_status: "matched" | "unavailable" | "ambiguous" | "unconfirmed";
  screenshot_status: "uploaded" | "failed" | "not_started" | "not_observed";
  request_status: "sent_with_image" | "sent_without_image" | "sent_image_unverified" | "submitted" | "not_observed";
  reply_status: "received" | "not_observed";
  execution_status: "succeeded" | "failed" | "started" | "not_observed";
  client_session_id?: string;
  screenshot_reason?: string;
  screenshot_file_uuid?: string;
  screenshot_bytes?: number;
  request_file_uuid?: string;
  reply_message_type?: string;
  reply_task_id?: string;
  execution_plan?: string;
  execution_actions?: string[];
  execution_match?: "trace" | "session_id" | "window";
  observed_at?: string;
  screenshot_at?: string;
  assembly_ended_at?: string;
  submitted_at?: string;
  request_at?: string;
  reply_at?: string;
  first_output_at?: string;
  wss_first_output_ms?: number;
  wss_output_status?: "measured" | "status_only" | "no_output" | "ambiguous_request" | "ambiguous_window" | "unmatched_request";
  wss_match?: "session_id" | "time_window";
  sdk_tx_at?: string;
  sdk_first_response_at?: string;
  sdk_first_response_ms?: number;
  execution_started_at?: string;
  execution_finished_at?: string;
  execution_feedback_at?: string;
};

export function wssFirstOutputMs(cloud?: CloudSecperfEvidence | null): number | undefined {
  if (cloud?.session_status !== "matched") return;
  if (cloud.wss_output_status === "measured") {
    const ms = cloud.wss_first_output_ms;
    return typeof ms === "number" && Number.isFinite(ms) && ms >= 0 ? ms : undefined;
  }
  // Older captures only identified the first reply. A status report alone
  // does not establish when (or whether) a UserOutput arrived.
  if (cloud.wss_output_status === undefined && cloud.reply_message_type === "UserOutput" &&
      cloud.request_at && cloud.reply_at) {
    const ms = Date.parse(cloud.reply_at) - Date.parse(cloud.request_at);
    if (Number.isFinite(ms) && ms >= 0) return ms;
  }
}

// Keep the gateway timestamps available for diagnostics, but only count WSS
// when the same utterance also has a usable device-control measurement.
export function controlWssLatency(row: {
  cloud?: CloudSecperfEvidence | null;
  device_control_ms?: number | null;
  device_control_status?: string;
}) {
  const ms = wssFirstOutputMs(row.cloud);
  const device = row.device_control_ms;
  const valid = typeof device === "number" && Number.isFinite(device) && device >= 0 &&
    (row.device_control_status === undefined || row.device_control_status === "measured");
  return { ms: valid ? ms : undefined, missingDevice: ms !== undefined && !valid };
}
