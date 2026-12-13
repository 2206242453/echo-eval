export type SecPerfRawLogs = {
  raw_log_lines?: string[];
  raw_log_omitted?: number;
};

export type CloudSecperfEvidence = SecPerfRawLogs & {
  session_status: "matched" | "unavailable" | "ambiguous" | "unconfirmed";
  screenshot_status: "uploaded" | "failed" | "not_started" | "not_observed";
  request_status: "sent_with_image" | "sent_without_image" | "sent_image_unverified" | "not_observed";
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
  request_at?: string;
  reply_at?: string;
  execution_started_at?: string;
  execution_finished_at?: string;
};
