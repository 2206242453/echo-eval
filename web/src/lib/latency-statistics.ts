/** Inclusive linear interpolation (Excel PERCENTILE.INC), before display rounding. */
export function latencyStatistics(values: readonly number[]) {
  const samples = values.filter(Number.isFinite);
  const count = samples.length;
  if (!count) return { count, mean: null, p50: null, p90: null };
  const mean = samples.reduce((sum, ms) => sum + ms, 0) / count;
  samples.sort((a, b) => a - b);
  function percentile(p: number) {
    const index = (count - 1) * p;
    const lower = Math.floor(index);
    return samples[lower] + (samples[Math.ceil(index)] - samples[lower]) * (index - lower);
  }
  return { count, mean, p50: percentile(0.5), p90: percentile(0.9) };
}
