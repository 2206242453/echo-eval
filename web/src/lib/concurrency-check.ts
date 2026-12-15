import { runPythonModule } from "./python-settings";
import { validateBackgroundPlan, type BackgroundPlan } from "./concurrency-config";

export async function checkBackgroundPlan(plan: BackgroundPlan) {
  validateBackgroundPlan(plan);
  const check = await runPythonModule("echo_eval.aisf.worker", "并发配置检查", {args: ["--check"], body: plan});
  const data = check.data as {ok?: boolean; error?: string; message?: string};
  if (check.status !== 200 || !data?.ok) throw Error(data?.message || data?.error || "并发配置检查失败");
}
