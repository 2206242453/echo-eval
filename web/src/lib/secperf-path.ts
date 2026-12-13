export type MeasuredPath = "fast" | "slow";

export function measuredPath(path: unknown, plan?: unknown): MeasuredPath | undefined {
  if ((typeof plan === "string" && plan.startsWith("cloud_")) || path === "medium" || path === "slow") return "slow";
  return path === "fast" ? "fast" : undefined;
}
