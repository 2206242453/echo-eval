export type VoiceScoringSignal = { played: number | null; interrupted: boolean };
export type VoiceScoringStatus = VoiceScoringSignal & { processed: number | null; planned?: number };

function count(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

// Keep only validated counters from the current authenticated Agent assignment.
export function scoringSignal(value: unknown, previous?: VoiceScoringSignal): VoiceScoringSignal | undefined {
  if (!value || typeof value !== "object") return;
  const row = value as Partial<VoiceScoringSignal>;
  if (typeof row.interrupted !== "boolean") return;
  const played = count(row.played) ?? previous?.played ?? null;
  return { played, interrupted: row.interrupted };
}

export function scoringStatus(signal: VoiceScoringSignal | undefined, summary: {
  state?: string;
  planned_rounds?: number;
  qa?: {played?:number};
  processed_played_rounds?: number;
  coverage?: { asr?: { total?: number } };
  text_status?: { pending?: number };
} | undefined, finalPlayed?: unknown): VoiceScoringStatus | undefined {
  const played = count(signal?.played) ?? count(finalPlayed) ?? count(summary?.qa?.played);
  const planned = count(summary?.planned_rounds);
  const total = count(summary?.coverage?.asr?.total);
  const pending = count(summary?.text_status?.pending) ?? 0;
  // Older reports include the live preview row and can also contain unplayed turns.
  const processed = count(summary?.processed_played_rounds) ??
    (total !== null && total >= pending ? total - pending : null);
  const interrupted = summary?.state === "interrupted" ||
    (summary?.state !== "completed" && signal?.interrupted === true);
  if (!interrupted && played === null && processed === null) return;
  return { played, processed, interrupted, ...(planned ? {planned} : {}) };
}
