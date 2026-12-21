import { AudioLines, ChartNoAxesColumn, CircleCheck, MessageSquareText, Timer, Waves } from "lucide-react";
import { Card } from "@/components/ui/card";
import { type DialogueMetrics, type Segment, segmentColumns } from "@/lib/dialogue-metrics";

const value = (x: number | null, digits = 1) => (x == null ? "—" : x.toFixed(digits));
const percent = (x: number | null) => (x == null ? "—" : (100 * x).toFixed(2) + "%");

const stages: [Segment, string, string][] = [
  ["tail_to_final_ms", "问句尾音 → 末次终稿", "bg-blue-500"],
  ["final_to_output_ms", "末次终稿 → 设备首播", "bg-violet-500"],
  ["output_to_audio_ms", "设备首播 → 录音首音", "bg-emerald-500"],
  ["tail_to_output_ms", "问句尾音 → 设备首播", "bg-slate-400"],
  ["tail_to_audio_ms", "问句尾音 → 录音首音", "bg-primary"],
];

function Delays({ metrics: m }: { metrics: DialogueMetrics }) {
  const means = stages.map(([k]) => m.segments[k].mean ?? 0);
  const min = Math.min(0, ...means),
    max = Math.max(1, ...means);
  const place = (x: number) => (100 * (x - min)) / (max - min);
  return (
    <Card className="px-4 py-4 sm:px-5">
      <div className="mb-3 flex flex-wrap items-baseline justify-between gap-1">
        <h3 className="flex items-center gap-2 text-base font-semibold">
          <Timer className="size-4 text-primary" aria-hidden />
          时延分析
        </h3>
        <span className="text-xs text-muted-foreground">单位 ms · 负值表示结束事件更早</span>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[310px] text-right text-[11px] sm:text-xs tabular-nums" aria-label="分段时延及首音对照">
          <thead className="text-muted-foreground">
            <tr>
              <th className="pb-2 text-left font-medium">起止事件</th>
              {["平均", "P50", "P90", "有效轮"].map((v) => (
                <th key={v} className="w-[17%] sm:w-[13%] pb-2 font-medium">
                  {v}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {stages.map(([key, label, color], i) => {
              const s = m.segments[key],
                avg = s.mean;
              return (
                <tr key={key} className={i === 0 || i === 3 ? "border-t" : "border-t border-border/40"}>
                  <th scope="row" className="py-2 text-left font-normal">
                    <div className="flex items-center gap-3">
                      <span className="w-[6.25rem] shrink-0 sm:w-44">{label}</span>
                      <span className="relative hidden h-2 flex-1 rounded-sm bg-muted lg:block" aria-hidden>
                        {min < 0 && (
                          <span
                            className="absolute -inset-y-1 border-l border-muted-foreground/60"
                            style={{ left: place(0) + "%" }}
                          />
                        )}
                        {avg != null && (
                          <span
                            className={"absolute inset-y-0 rounded-sm " + (avg < 0 ? "bg-amber-500" : color)}
                            style={{ left: place(Math.min(0, avg)) + "%", width: (100 * Math.abs(avg)) / (max - min) + "%" }}
                          />
                        )}
                      </span>
                    </div>
                  </th>
                  {[avg, s.p50, s.p90].map((x, j) => (
                    <td key={j} className={x != null && x < 0 ? "font-medium text-amber-800" : "font-medium"}>
                      {value(x)}
                    </td>
                  ))}
                  <td>{s.count}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="mt-2 text-xs leading-relaxed text-muted-foreground">
        {m.perMetric ? "各段按有效样本统计，失败和待确认轮也可贡献时延。" : "前三段统计全部可对齐轮，末两行仅看问答成功轮。"}
        设备首播取播放输出事件，录音首音取麦克风起音。
      </p>
    </Card>
  );
}

export function DialogueOverview({ metrics: m }: { metrics: DialogueMetrics }) {
  const cards = [
    {
      label: "问答成功率",
      text: percent(m.success / m.planned),
      sub: m.success + " / " + m.planned + " 计划轮",
      Icon: CircleCheck,
      color: "bg-emerald-50 text-emerald-700",
    },
    {
      label: "ASR 准确率 · 全量",
      text: percent(m.asr.mean),
      sub: m.asr.count + " 轮",
      Icon: AudioLines,
      color: "bg-blue-50 text-blue-700",
      extra: "问答成功轮 " + percent(m.successAsr.mean) + " · " + m.successAsr.count + " 轮",
    },
    {
      label: "ASR 首字时延",
      text: value(m.asrFirst.mean),
      sub: "ms · " + m.asrFirst.count + " 轮",
      Icon: Timer,
      color: "bg-violet-50 text-violet-700",
      extra: "P50 " + value(m.asrFirst.p50) + " · P90 " + value(m.asrFirst.p90),
    },
  ];
  const total = (m.perMetric ? m.played : m.success) + " 轮";
  const quality = [
    { label: "文本回复质量", s: m.text, scale: 100, total },
    { label: "TTS 播报 MOS · 端侧外放", s: m.mos, scale: 5, total },
    { label: "端到端 MOS · 整场", s: m.session, scale: 5, total: null },
  ];
  return (
    <div className="space-y-3">
      <div className="grid gap-2 sm:grid-cols-2 sm:gap-3 xl:grid-cols-4">
        {cards.map(({ label, text, sub, extra, Icon, color }) => (
          <Card key={label} className="p-4">
            <h3 className="flex items-center gap-2 text-sm font-medium">
              <span className={"grid size-7 shrink-0 place-items-center rounded-lg " + color}>
                <Icon className="size-4" aria-hidden />
              </span>
              {label}
            </h3>
            <div className="mt-2 flex flex-wrap items-baseline gap-x-2 tabular-nums">
              <strong className="text-2xl tracking-tight">{text}</strong>
              <span className="text-xs text-muted-foreground">{sub}</span>
            </div>
            {extra ? (
              <p className="mt-1 text-xs tabular-nums text-muted-foreground">{extra}</p>
            ) : (
              <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-muted" aria-hidden>
                <div className="h-full rounded-full bg-emerald-600" style={{ width: percent(m.success / m.planned) }} />
              </div>
            )}
          </Card>
        ))}
        <Card className="p-4">
          <h3 className="flex items-center gap-2 text-sm font-medium">
            <span className="grid size-7 shrink-0 place-items-center rounded-lg bg-cyan-50 text-cyan-800">
              <Waves className="size-4" aria-hidden />
            </span>
            端到端首音时延
            <span className="text-xs font-normal text-muted-foreground">ms</span>
          </h3>
          <dl className="mt-2 grid grid-cols-2 divide-x tabular-nums">
            {([["设备首播", m.segments.tail_to_output_ms], ["录音首音", m.audio]] as const).map(([name, stat]) => (
              <div key={name} className="min-w-0 first:pr-2 last:pl-3">
                <dt className="text-xs text-muted-foreground">{name} · {stat.count} 轮</dt>
                <dd className="mt-1 text-xl font-semibold tracking-tight">{value(stat.mean)}</dd>
              </div>
            ))}
          </dl>
        </Card>
      </div>
      <Card className="grid divide-y px-4 py-1 sm:grid-cols-3 sm:divide-x sm:divide-y-0 sm:px-0 sm:py-3">
        {quality.map(({ label, s, scale, total }) => (
          <div key={label} className="px-1 py-2 sm:px-4 sm:py-0">
            <p className="text-xs font-medium text-muted-foreground">{label}</p>
            <div className="mt-1 flex flex-wrap items-baseline gap-x-1 text-xs tabular-nums text-muted-foreground">
              <strong className="text-lg text-foreground">{value(s.mean, 2)}</strong> / {scale}
              <span className="ml-2">
                有效 {s.count}
                {total ? " / " + total : " 场"}
              </span>
            </div>
          </div>
        ))}
      </Card>
      <div className="grid gap-3 xl:grid-cols-[minmax(0,2fr)_minmax(16rem,1fr)]">
        <Delays metrics={m} />
        <Card className="px-4 py-4 sm:px-5">
          <h3 className="flex items-center gap-2 text-base font-semibold">
            <ChartNoAxesColumn className="size-4 text-primary" aria-hidden />
            问答分析
          </h3>
          <p className="mt-2 text-xs text-muted-foreground">ASR 准确率须超过 {m.threshold}%。待确认和未执行轮计入计划轮数。</p>
          <div className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-xs tabular-nums">
            <span>
              待确认 <b>{m.pending}</b> 轮
            </span>
            <span>
              未执行 <b>{m.notRun}</b> 轮
            </span>
          </div>
          <dl className="mt-3 max-h-36 space-y-2 overflow-auto text-xs">
            {Object.entries(m.reasons)
              .sort((a, b) => b[1] - a[1])
              .map(([reason, n]) => (
                <div className="grid grid-cols-[1fr_auto] gap-x-2" key={reason}>
                  <dt className="break-words">{reason}</dt>
                  <dd className="text-right font-medium tabular-nums">{n} 轮</dd>
                  <dd className="col-span-2 mt-1 h-1 rounded-full bg-muted" aria-hidden>
                    <div className="h-full rounded-full bg-amber-500" style={{ width: percent(Math.min(1, n / m.planned)) }} />
                  </dd>
                </div>
              ))}
          </dl>
          <div className="mt-3 border-t pt-3">
            <h4 className="flex items-center gap-1.5 text-xs font-medium">
              <MessageSquareText className="size-3.5 text-primary" aria-hidden />
              识别诊断 · 已播放 {m.played} 轮
            </h4>
            <dl className="mt-2 grid grid-cols-3 gap-1 text-xs text-muted-foreground">
              {[
                ["整句匹配", m.matches],
                ["空识别", m.empty],
                ["疑似截断", m.truncated],
              ].map(([key, n]) => (
                <div key={key}>
                  <dt>{key}</dt>
                  <dd className="mt-1 font-semibold text-foreground">
                    {n} 轮{" "}
                    <span className="ml-1 font-normal text-muted-foreground">
                      {m.played ? ((Number(n) * 100) / m.played).toFixed(1) + "%" : "—"}
                    </span>
                  </dd>
                </div>
              ))}
            </dl>
          </div>
        </Card>
      </div>
    </div>
  );
}

// Stages share a time axis, with zero fixed to the recorded end of the question.
// Missing events leave a gap. Never backfill a measured event from a later one.
export function TurnTimeline({ score }: { score: Record<string, string> }) {
  const get = (k: Segment) => {
    const raw = score[segmentColumns[k]]?.trim();
    return raw && Number.isFinite(Number(raw)) ? Number(raw) : null;
  };
  const final = get("tail_to_final_ms"),
    output = get("tail_to_output_ms"),
    audio = get("tail_to_audio_ms");
  if (final == null && output == null) return null;
  const points = [0, final, output, audio];
  const min = Math.min(0, final ?? 0, output ?? 0, audio ?? 0),
    max = Math.max(1, final ?? 0, output ?? 0, audio ?? 0);
  const place = (x: number) => (100 * (x - min)) / (max - min);
  return (
    <div className="rounded-lg border bg-muted/20 p-3 text-xs tabular-nums">
      <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
        <h4 className="flex items-center gap-1.5 font-semibold">
          <Timer className="size-4 text-primary" aria-hidden />
          分段时延
        </h4>
        <p className="text-muted-foreground">
          问句尾音为 0 ms · 设备首播 {output ?? "—"} ms · 录音首音 {audio ?? "—"} ms
        </p>
      </div>
      {stages.slice(0, 3).map(([key, label, color], i) => {
        const start = points[i],
          end = points[i + 1],
          duration = get(key);
        return (
          <div
            key={key}
            className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 py-1 sm:grid-cols-[10.5rem_minmax(0,1fr)_6rem]"
          >
            <span>{label}</span>
            <span
              className="relative col-span-2 row-start-2 h-3 rounded-sm bg-muted sm:col-span-1 sm:col-start-2 sm:row-start-1"
              aria-hidden
            >
              <span
                className="absolute -inset-y-1 border-l border-dashed border-muted-foreground"
                style={{ left: place(0) + "%" }}
              />
              {duration != null && start != null && end != null && (
                <span
                  className={"absolute inset-y-0 rounded-sm " + (duration < 0 ? "bg-amber-500" : color)}
                  style={{ left: place(Math.min(start, end)) + "%", width: (100 * Math.abs(end - start)) / (max - min) + "%" }}
                />
              )}
            </span>
            <b className={duration != null && duration < 0 ? "text-right text-amber-800" : "text-right"}>{duration ?? "—"} ms</b>
          </div>
        );
      })}
      {final != null && final < 0 && (
        <p className="mt-2 text-amber-800">末次终稿比问句尾音早 {Math.abs(final)} ms，建议核对识别原文和录音。</p>
      )}
    </div>
  );
}
