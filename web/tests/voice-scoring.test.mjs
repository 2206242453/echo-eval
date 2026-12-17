import assert from "node:assert/strict";
import { test } from "node:test";
import { scoringSignal, scoringStatus } from "../src/lib/voice-scoring.ts";

test("a worker failure wins even when the last summary still says running or is missing", () => {
  const signal = { played: 7, interrupted: true };
  assert.deepEqual(scoringStatus(signal, { state: "running", processed_played_rounds: 1 }),
    { played: 7, processed: 1, interrupted: true });
  assert.deepEqual(scoringStatus(signal, undefined), { played: 7, processed: null, interrupted: true });
  assert.equal(scoringStatus(undefined, { state: "interrupted" }).interrupted, true);
});

test("normal lag, incomplete model results and a completed rescore do not raise an alarm", () => {
  const signal = { played: 10, interrupted: false };
  assert.equal(scoringStatus(signal, { state: "running", processed_played_rounds: 0 }).interrupted, false);
  assert.equal(scoringStatus({ ...signal, interrupted: true }, { state: "completed" }).interrupted, false);
  assert.equal(scoringStatus(undefined, undefined), undefined);
});

test("legacy coverage excludes preview rows and unplayed turns", () => {
  const summary = { state: "running", processed_rounds: 17, coverage: { asr: { total: 8 } }, text_status: { pending: 1 } };
  assert.deepEqual(scoringStatus(undefined, summary, 10), { played: 10, processed: 7, interrupted: false });
});

test("ignore invalid payloads and retain the last count during a temporary file error", () => {
  assert.equal(scoringSignal({ played: 4, interrupted: "false" }), undefined);
  assert.deepEqual(scoringSignal({ played: null, interrupted: true }, { played: 5, interrupted: false }),
    { played: 5, interrupted: true });
  assert.deepEqual(scoringSignal({ played: -1, interrupted: true, message: "private" }),
    { played: null, interrupted: true });
});

test("playback and processed progress use distinct counters with the planned batch denominator", () => {
  const summary = {planned_rounds:12, qa:{played:6}, processed_played_rounds:3};
  assert.deepEqual(scoringStatus(undefined,summary), {played:6,processed:3,planned:12,interrupted:false});
  assert.equal(scoringStatus({played:8,interrupted:false},summary).played,8);
});
