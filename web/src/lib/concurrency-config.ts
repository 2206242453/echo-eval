import fs from "node:fs";
import path from "node:path";
import { createHash } from "node:crypto";
import { ensureDir, repoRoot, webDataRoot } from "./paths";
import { cloudMode } from "./cloud-mode";

export type BackgroundSettings = {
  interval: number;
  timeout: number;
  enabled: number[];
  text: string;
};
export type BackgroundPlan = Pick<BackgroundSettings, "interval" | "timeout"> & {
  lanes: { slot: number; text: string }[];
  revision: string;
};
export type BackgroundConfig = {
  settings: BackgroundSettings;
  slots: { slot: number; text: string; photo: string; issue: string }[];
  issues: string[];
  capacity: number;
};

const defaults: BackgroundSettings = {
  interval: 2, timeout: 12, enabled: Array.from({length: 20}, (_, i) => i + 1), text: "",
};
const configFile = () => path.join(webDataRoot(), "concurrency.json");
const gatewayRoot = () => path.join(repoRoot(), ".runtime", "aisf");
const profileFile = () => path.join(gatewayRoot(), "profiles.json");

function parseSettings(value: BackgroundSettings): BackgroundSettings {
  if (!value || ![value.interval, value.timeout].every(v => Number.isInteger(v) && v >= 1 && v <= 60)) {
    throw Error("请求间隔和回包超时需为 1 至 60 秒的整数");
  }
  if (!Array.isArray(value.enabled) || value.enabled.length > 20 ||
      value.enabled.some(slot => !Number.isInteger(slot) || slot < 1 || slot > 20)) throw Error("账号选择无效");
  if (typeof value.text !== "string" || value.text.length > 200) throw Error("背景语料最多 200 字");
  return { interval: value.interval, timeout: value.timeout, enabled: [...new Set(value.enabled)], text: value.text.trim() };
}

export function saveBackgroundSettings(value: BackgroundSettings) {
  const settings = parseSettings(value);
  const file = configFile();
  ensureDir(webDataRoot());
  fs.writeFileSync(file + ".tmp", JSON.stringify(settings), {mode: 0o600});
  fs.renameSync(file + ".tmp", file);
}

type Account = {
  account?: string; device_uuid?: string; token_env?: string; password_env?: string; text?: string; photo?: string;
};

function credential(kind: "TOKEN" | "PASSWORD", key?: string) {
  return key && key.startsWith("AISF_TASK_" + kind + "_") && /^AISF_TASK_(TOKEN|PASSWORD)_[0-9]{2}$/.test(key) && process.env[key]?.trim();
}

export function backgroundConfig(): BackgroundConfig {
  const settings = fs.existsSync(configFile()) ?
    parseSettings(JSON.parse(fs.readFileSync(configFile(), "utf8"))) : defaults;
  const issues: string[] = [];
  const slots: BackgroundConfig["slots"] = [];
  const folder = gatewayRoot();
  const tls = path.join(folder, "tls");
  if (!fs.existsSync(profileFile())) issues.push("缺少 profiles.json");
  else {
    try {
      const config = JSON.parse(fs.readFileSync(profileFile(), "utf8").replace(/^\uFEFF/, ""));
      if (!Array.isArray(config.profiles) || !config.profiles.length) throw Error();
      const dir = path.join(folder, "photo");
      const photos = fs.existsSync(dir) ? fs.readdirSync(dir).filter(p => /\.(jpe?g|png|webp)$/i.test(p)).sort() : [];
      if (!photos.length) issues.push("photo 目录缺少截图");
      const accounts = new Set<string>(), devices = new Set<string>();
      for (const item of config.profiles.slice(0, 20) as Account[]) {
        const slot = slots.length + 1;
        const photo = item.photo || photos[(slot - 1) % photos.length] || "";
        const text = String(item.text ?? config.defaults?.text ?? "").trim().slice(0, 200);
        let issue = "";
        if (!item.account || !item.device_uuid) issue = "缺少账号或设备标识";
        else if (accounts.has(item.account) || devices.has(item.device_uuid)) issue = "账号或设备重复";
        else if (!credential("TOKEN", item.token_env) && !credential("PASSWORD", item.password_env)) issue = "未配置凭据";
        else if (!photos.includes(photo)) issue = "缺少截图";
        else if (!text && !settings.text) issue = "缺少语料";
        else {
          accounts.add(item.account);
          devices.add(item.device_uuid);
        }
        slots.push({slot, text, photo, issue});
      }
    } catch {
      issues.push("profiles.json 格式错误");
    }
  }
  for (const name of ["ca.crt", "tls.p12"]) {
    if (!fs.existsSync(path.join(tls, name))) issues.push("缺少 tls/" + name);
  }
  if (process.env.AISF_P12_PASSWORD === undefined && !fs.existsSync(path.join(tls, "tls-key.pwd"))) {
    issues.push("未配置证书口令");
  }
  const capacity = issues.length ? 0 : slots.filter(s => !s.issue && settings.enabled.includes(s.slot)).length;
  return { settings, slots, issues, capacity };
}

function revision() {
  return createHash("sha256").update(fs.readFileSync(profileFile())).digest("hex");
}

export function makeBackgroundPlan(total: number | undefined): BackgroundPlan | undefined {
  if (total === undefined || total === 1) return;
  if (!Number.isSafeInteger(total) || total < 2 || total > 21) throw Error("总并发数需为 1 至 21 的整数");
  if (!cloudMode()) throw Error("只有云端秒控任务支持背景流");
  const {settings, slots, capacity, issues} = backgroundConfig();
  if (issues.length) throw Error("秒控并发配置未就绪，" + issues.join("、"));
  if (total - 1 > capacity) throw Error("仅有 " + capacity + " 个可用背景账号，请调整并发数或检查秒控并发管理");
  const lanes = slots.filter(s => !s.issue && settings.enabled.includes(s.slot)).slice(0, total - 1)
    .map(s => ({slot: s.slot, text: settings.text || s.text}));
  return {interval: settings.interval, timeout: settings.timeout, revision: revision(), lanes};
}

export function validateBackgroundPlan(plan: BackgroundPlan) {
  const config = backgroundConfig();
  if (!cloudMode() || config.issues.length || revision() !== plan.revision ||
      plan.lanes.some(l => !config.slots.some(s => s.slot === l.slot && !s.issue))) {
    throw Error("并发账号、证书或网关配置发生变化，请检查秒控并发管理后重新开测");
  }
}
