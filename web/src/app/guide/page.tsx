import type { Metadata } from "next";
import type { ReactNode } from "react";
import Link from "next/link";
import { ArrowUpRight, AudioLines, BookOpen, ChartNoAxesCombined, CircleHelp, Database, List, ListTodo, Mic, Play, Plug, Terminal } from "lucide-react";
import { PageHeading } from "@/components/page-heading";
import { Button } from "@/components/ui/button";
import { cloudMode } from "@/lib/cloud-mode";
import { utteranceSuccessRule } from "@/lib/job-case-status";

export const metadata: Metadata = { title: "使用指南 · 秒控测试平台" };

const sections = {
  setup: { label: "启动与联机", icon: Plug },
  dataset: { label: "数据集与预置", icon: Database },
  input: { label: "语音与文字模式", icon: AudioLines },
  run: { label: "开测与任务控制", icon: Play },
  exploration: { label: "探索式评测", icon: ListTodo },
  results: { label: "批量结果与指标", icon: ChartNoAxesCombined },
  troubleshooting: { label: "常见问题", icon: CircleHelp },
} as const;

function GuideSection({ id, children }: { id: keyof typeof sections; children: ReactNode }) {
  const { label, icon: Icon } = sections[id];
  return (
    <section id={id} aria-labelledby={`${id}-title`} className="scroll-mt-24 rounded-2xl border bg-card shadow-sm">
      <div className="flex items-center gap-3 border-b px-4 py-3 sm:px-5 sm:py-4">
        <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-primary/10 text-primary" aria-hidden="true">
          <Icon className="size-4" strokeWidth={1.8} />
        </span>
        <h2 id={`${id}-title`} className="font-display text-lg font-bold tracking-tight">{label}</h2>
      </div>
      <div className="px-4 py-4 sm:p-5">{children}</div>
    </section>
  );
}

function PageLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <Link href={href} className="inline-flex items-center gap-1 font-semibold text-primary underline-offset-4 hover:underline">
      {children}<ArrowUpRight className="size-3.5" aria-hidden="true" />
    </Link>
  );
}

export default function GuidePage() {
  const cloud = cloudMode();
  return (
    <div className="mx-auto max-w-6xl animate-rise space-y-6">
      <PageHeading
        icon={BookOpen}
        title="使用指南"
        description="用数据集批量测试已知用例，或让模型根据 S50 截图发现并验证可见操作。"
        actions={(
          <>
            <Button asChild variant="outline"><Link href="/env"><Plug className="size-4" aria-hidden="true" />环境检查</Link></Button>
            <Button asChild variant="outline"><Link href="/agent-task"><ListTodo className="size-4" aria-hidden="true" />探索式评测</Link></Button>
            <Button asChild><Link href="/run"><Play className="size-4" aria-hidden="true" />开始测试</Link></Button>
          </>
        )}
      />

      <div className="grid items-start gap-5 xl:grid-cols-[12rem_minmax(0,1fr)]">
        <nav aria-label="本页目录" className="rounded-2xl border bg-card p-3 shadow-sm xl:sticky xl:top-20">
          <p className="mb-2 flex items-center gap-2 px-2 text-sm font-semibold"><List className="size-4 text-primary" aria-hidden="true" />本页目录</p>
          <ul className="flex flex-wrap gap-1 text-sm text-muted-foreground xl:flex-col">
            {Object.entries(sections).map(([id, { label, icon: Icon }]) => (
              <li key={id}>
                <a href={`#${id}`} className="flex items-center gap-2 rounded-lg px-2.5 py-2 transition-colors hover:bg-accent hover:text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
                  <Icon className="size-3.5 shrink-0" aria-hidden="true" />{label}
                </a>
              </li>
            ))}
          </ul>
        </nav>

        <div className="min-w-0 space-y-5 text-sm leading-relaxed [&_code]:break-all [&_code]:rounded [&_code]:bg-muted [&_code]:px-1.5 [&_code]:py-0.5 [&_code]:text-xs [&_code]:text-foreground">
          <GuideSection id="setup">
            <ol className="list-decimal divide-y pl-6 marker:font-bold marker:text-primary">
              {cloud ? (
                <li className="space-y-1 pb-4 pl-1.5">
                  <h3 className="font-semibold">启动现场 Agent</h3>
                  <p>在「<PageLink href="/agents">设备管理</PageLink>」为每台 Windows 笔记本添加设备，复制设备 ID 和令牌。</p>
                  <p>让笔记本和 S50 接入同一局域网，在 S50 开启无线 ADB 并授权。在笔记本双击 <code>EchoEvalAgent.exe</code>，也可以在源码目录运行 <code>start-agent-gui.cmd</code>。</p>
                  <p>填写云端地址、设备 ID、令牌、S50 IP 和 ADB 端口后启动 Agent。若控制台地址为 <code>https://服务器IP:8780</code>，Agent 的云端地址就填 <code>wss://服务器IP:8780</code>。在「设备管理」查看 Agent 在线与 S50 连接状态。</p>
                  <p>打开「<PageLink href="/env">环境检查</PageLink>」，选择在线设备后点击「开始检查」，查看该笔记本的 ADB、S50 和录屏工具检查结果。</p>
                </li>
              ) : (<>
              <li className="space-y-1 pb-4 pl-1.5">
                <h3 className="font-semibold">启动 Windows 控制台</h3>
                <p>在项目根目录双击 <code>start.cmd</code>，或在终端运行 <code>.\start.cmd</code>。启动后访问 <code>http://127.0.0.1:59372</code>。</p>
                <p className="text-muted-foreground">脚本默认启动生产构建。要启用开发模式，运行 <code>.\start.cmd --dev</code>。再次运行会重启同一项目的旧服务，建议在测试结束后重启。</p>
                <p className="text-muted-foreground">首次在电脑上使用时，准备 Node.js、Python、ADB 和 FFmpeg。带声录屏使用 scrcpy，读取 Excel 需要 Python 的 <code>openpyxl</code>。</p>
              </li>
              <li className="space-y-1 py-4 pl-1.5">
                <h3 className="font-semibold">连接 S50</h3>
                <p>让电脑和 S50 接入同一局域网，在 S50 开启无线 ADB，并在弹出授权提示时允许调试。</p>
                <p>在「系统配置 → 设备与评测 → S50 设备连接」填写设备 IP 和 ADB 端口。填写设备序列号时会优先使用它。保存后到「环境检查」点击「开始检查」，确认设备连接、FFmpeg 和所选录屏工具可用。</p>
                <p><PageLink href="/system-config">打开系统配置</PageLink></p>
              </li>
              </>)}
              <li className="space-y-1 pt-4 pl-1.5">
                <h3 className="font-semibold">配置大模型判分</h3>
                <p>在「系统配置 → 模型配置」选中 <code>vl_eval</code>，填写支持图片输入的模型 ID、OpenAI 兼容 API 基础地址，以及该地址对应的 API Key，点击保存。探索式评测和批量测试的模型评判均使用此配置。</p>
              </li>
            </ol>
          </GuideSection>

          <GuideSection id="dataset">
            <div className="space-y-3">
              <p>在「数据集」上传 Excel 或 CSV，并选用本次评测集。重点检查用例 ID、文本语料和预期结果。同一用例 ID 的多行按顺序执行，每行填写对应的文本语料、预期结果和用例分类。</p>
              <p>预置条件写每步的具体命令。可由 ADB 直接执行的预置会按规则处理。{cloud ? "需要界面回放的预置在现场通过 CLI 校准。" : "对需要界面回放的预置，在「预置校准」先点「查看覆盖情况」，按提示补做校准。"}启用覆盖检查时，预置未就绪的用例会被跳过。</p>
              <div className="flex flex-wrap gap-x-4 gap-y-1">
                <PageLink href="/datasets">打开数据集</PageLink>
                {cloud ? null : <PageLink href="/datasets/calibrate">查看预置校准</PageLink>}
              </div>
            </div>
          </GuideSection>

          <GuideSection id="input">
            {cloud && (
              <article className="mb-4 space-y-2 rounded-xl border bg-secondary/25 p-4">
                <h3 className="text-base font-semibold"><PageLink href="/live">实时体验</PageLink></h3>
                <p>在笔记本启动新版 Agent，确认已连接 S50 并安装 FFmpeg 和 scrcpy。选择空闲设备，点击「开始体验」，看到画面后选择音色并输入语料。按 Enter 发送，Shift + Enter 换行，每条最多 200 字。</p>
                <p>选「文本合成」时，每次发送后现场笔记本才合成该句，无需预合成。默认先播放随机唤醒录音，库为空时现场合成唤醒词。唤醒词播完等 2 秒再外放指令。持续对话时可关闭「自动唤醒」。</p>
                <p>用 Chrome 或 Edge 打开 <code>https://服务器IP:8780/live</code>，确认浏览器信任网站证书。选「实时语音」，点击「开始说话」并允许访问麦克风。HTTPS 和 localhost 页面可直接收音，无需下载工具或配对。</p>
                <p>等提示可以说话后，先说“小翼管家”，看到 S50 进入聆听状态后再说指令。现场 Windows 笔记本会边收边播。讲完请点击「停止说话」，单次最长 2 分钟。</p>
                <p>旧版 HTTP 页面可下载麦克风工具，在说话的电脑上用 Chrome 或 Edge 打开文件。回到网页获取一次性配对码，2 分钟内在工具中输入并连接，核对设备后点击「开始说话」。工具切到后台仍可收音，结束体验后需重新配对。HTTP 和 WS 明文传输，请仅在可信网络使用。</p>
                <p>网页只回传画面。请观察 S50 的实际反应，播放完成仅代表笔记本已播完。离开页面或点击「结束体验」会释放设备。体验期间不能在同一设备上运行测试任务或环境检查。</p>
              </article>
            )}
            <div className="grid gap-4 md:grid-cols-2">
              <article className="min-w-0 space-y-3 rounded-xl border bg-secondary/25 p-4">
                <h3 className="flex items-center gap-2 text-base font-semibold"><Mic className="size-4 text-primary" aria-hidden="true" />语音外放</h3>
                <p>验证从笔记本播报、S50 收音与语音识别到设备操控的完整流程。开测时关闭「使用 S50 文字接口（ADB）」。</p>
                <ul className="list-disc space-y-2 pl-4">
                  <li>把笔记本扬声器朝向 S50 麦克风。开启用例前唤醒时，优先随机播放一条已上传的真实录音。无可用录音时，用 TTS 播放「开始测试」中的唤醒词。</li>
                  <li>语音库有可用音色后即可开测。在「预合成语音」可批量生成正式语料，也可补齐缺失的 WAV。</li>
                  <li>保持「运行时优先用语音库」开启时，优先复用同一音色的 WAV，缺失条目在该用例录屏前合成。</li>
                </ul>
                <div className="flex flex-wrap gap-x-4 gap-y-1">
                  <PageLink href="/wake-audio">上传唤醒录音</PageLink>
                  <PageLink href="/datasets/tts">打开预合成语音</PageLink>
                </div>
              </article>
              <article className="min-w-0 space-y-3 rounded-xl border bg-secondary/25 p-4">
                <h3 className="flex items-center gap-2 text-base font-semibold"><Terminal className="size-4 text-primary" aria-hidden="true" />ADB 文字指令</h3>
                <p>在「开始测试」勾选「使用 S50 文字接口（ADB）」。适合 S50 收音暂不可用，或单独验证文本到设备操控的场景。</p>
                <ul className="list-disc space-y-2 pl-4">
                  <li>每轮通过 S50 的 ADB 广播接口提交一条语料，跳过唤醒、TTS 合成、外放及 ASR。</li>
                  <li>录屏、抽帧和 GUI 判分照常执行，可按需开启文字指令时延和设备回复音质评估。</li>
                </ul>
                <p><PageLink href="/run">打开开始测试</PageLink></p>
              </article>
            </div>
          </GuideSection>

          <GuideSection id="run">
            <div className="space-y-4">
              <p>在「开始测试」选好数据集和输入方式。填写用例编号可跑单条，留空则跑整份数据集。首次联调可先跑单条，也可用「打开演示任务」预览已有结果。</p>
              {cloud && <p>不同设备可以同时执行任务。例如，设备 A 正在跑主对话时，切换到设备 B 即可启动秒控。「当前任务」随选择的设备切换，设备 A 会继续运行。每个 Agent 同时只能执行一个任务，请确保各自连接不同的 S50。</p>}
              {cloud && <p>秒控任务默认总并发数为 1。先在 <PageLink href="/concurrency">秒控并发管理</PageLink> 选择背景流、语料、轮间隔和回包超时，保存后做离线检查。使用开发提供的 PEM 客户端证书时，每路自动生成独立测试账号。开测时填 5 表示 1 台 S50 加 4 路背景请求，每路独立循环。任务详情可打开线程日志。背景流只统计业务回包，不参与真机评分和时延汇总。</p>}
              <p>「开启模型评判秒控结果」默认勾选，使用系统配置中的 <code>vl_eval</code> 评判。取消勾选后，有截图且预期结果非空即判 GUI 通过。「TTS MOS」默认关闭，「每条用例结束后将音量设为 0」默认勾选，可按需调整。</p>
              <p>用例表里的「等待时间」优先于页面的默认等待时间。开启时延统计后，可单独调整「指令执行等待窗口」。遇到支持的 App 开屏广告时，可尝试启用「打开 App 后尝试点击开屏广告的『跳过』」。</p>
              <dl className="grid gap-3 sm:grid-cols-3 [&>div]:space-y-1 [&>div]:rounded-xl [&>div]:border [&>div]:bg-secondary/25 [&>div]:p-3">
                <div><dt className="font-semibold">暂停</dt><dd className="text-muted-foreground">当前设备用例收尾后生效，已提交的评判继续完成。</dd></div>
                <div><dt className="font-semibold">继续</dt><dd className="text-muted-foreground">从下一条待执行用例继续。</dd></div>
                <div><dt className="font-semibold">停止</dt><dd className="text-muted-foreground">结束任务进程，保留已完成用例的结果。</dd></div>
              </dl>
              <p>在「开始测试」的当前任务区或「任务管理」的详情页操作。<PageLink href="/runs">打开任务管理</PageLink></p>
              <p><PageLink href="/evaluation-dashboard">打开评测结果看板</PageLink></p>
            </div>
          </GuideSection>

          <GuideSection id="exploration">
            <ol className="list-decimal space-y-3 pl-6 marker:font-bold marker:text-primary">
              <li className="pl-1.5"><strong>选择范围。</strong>{cloud ? "选择运行新版现场 Agent 且已连接 S50 的设备。" : null}选择 S50 首页、S50 设置、芒果TV或网易云音乐，然后点击「开始执行」。默认使用 ADB 文字接口，取消勾选后由现场电脑合成并外放。可选填任务目标，模型优先执行能推进目标的操作。启用唤醒时，请先上传唤醒录音。</li>
              <li className="pl-1.5"><strong>观察执行。</strong>模型根据截图发现可见操作并生成语料。每句语料下发一次，之后可多次截图验证。当页面出现新内容时，模型可以继续发现操作。</li>
              <li className="pl-1.5"><strong>复核结果。</strong>查看语料、截图、耗时和验证依据，可按成功或失败筛选。对已执行并可复核的语料可标记成功、失败或恢复自动判定。筛选和覆盖统计优先使用人工标记，执行记录保留模型证据。</li>
            </ol>
            <p className="mt-4">芒果TV支持测试一步倍速和搜索，网易云音乐支持测试一步收藏和搜索。搜索判定核对关键词对应的结果或明确的无结果提示。</p>
            <p className="mt-3">点击「停止任务」可结束探索。已结束任务的执行记录和标记可在「历史任务」查看。</p>
            <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1">
              <PageLink href="/agent-task">打开探索式评测</PageLink>
              <PageLink href="/agent-task/history">查看历史任务</PageLink>
            </div>
          </GuideSection>

          <GuideSection id="results">
            <div className="space-y-4">
              <p>在「任务管理」打开任务，按 ID 或名称搜索用例，也可按结果和路径筛选。进入用例详情查看逐句时间线、录屏、抽帧和判分理由。任务结束后可重跑单条用例，也可重跑失败、错误、未执行或全部非成功用例。批量重跑按原任务范围选取用例，刷新相应用例的结果和执行起止时间。</p>
              <p>任务结束后，可在用例行或用例详情中将整例标记为通过或失败。所有语料和导出结果同步更新，成功率与时延重新统计。选择「恢复自动判定」可恢复各句原始结果。</p>
              <p>秒控语料成功率按评测集分类统计。{utteranceSuccessRule}端侧、端到端和 WSS 时延使用相同的排除规则。ASR 转写准确率按有转写判定的语料计算，取转写相同的占比，排除单独唤醒词。</p>
              <p>实测路径的端侧、端到端和 WSS 时延只计入通过且有有效打点的语料。ASR 尾字保留所有有效样本。用例详情和导出表保留每句原始打点，手工标记不会补齐缺失的时延。</p>
              <p>点击「导出结果」可按原评测集格式下载秒控表格，查看执行结果、评判摘要、实际 ASR 转写、实测路径，以及每句的时延和取点时间。</p>
              <p>语音任务结束或停止后，点击「导出音频文件」下载整个任务的 ZIP。秒控导出任务保存的指令音频，主对话从原语音包提取对应轮次的问句。文件按「用例ID_轮次.wav」命名，同轮多句的重名文件放入独立子目录。导出不受列表筛选或分页影响，不含唤醒词和麦克风录音。</p>
              <dl className="divide-y rounded-xl border bg-secondary/25 [&>div]:grid [&>div]:gap-1 [&>div]:px-3 [&>div]:py-3 sm:[&>div]:grid-cols-[6.75rem_minmax(0,1fr)]">
                <div><dt className="font-semibold text-primary">GUI 成功率</dt><dd>按预期结果评判界面证据。音量、亮度和静音先看截图，截图不足时参考当前轮次的 ADB 前后读数。</dd></div>
                <div><dt className="font-semibold text-primary">ASR 准确率</dt><dd>在语音模式下，将 S50 显示的识别结果与正式语料对比。</dd></div>
                <div><dt className="font-semibold text-primary">时延和日志</dt><dd>ADB 文字从 S50 开始意图处理（SecPerf INTENT START）计算端侧操控时延。语音端侧从 ASR 终稿起算，语音端到端从播完语料后取得的 S50 时间起算，操控时延统一到目标动作开始（ACTION START）。看板也展示 ASR 尾字时延，用例详情可查看每句完整日志。</dd></div>
                <div><dt className="font-semibold text-primary">时延统计</dt><dd>平均值、P50（中位数）和 P90（第 90 百分位）使用同一组有效样本。分位数按 Excel PERCENTILE.INC 线性插值，单条样本的三项数值相同。秒控路径按句统计，主对话按轮统计。开测页的秒控概览按各用例的时延均值统计。看板折线显示均值，选中任务可查看分位数。</dd></div>
                <div><dt className="font-semibold text-primary">慢路径 WSS</dt><dd>开启时延统计后，用例详情和导出表展示从 S50 写出 TaskAssignment 到同一会话收到首条 UserOutput 的时延。仅收到任务状态的语料单独计数，不参与时延统计。</dd></div>
                <div><dt className="font-semibold text-primary">MOS</dt><dd>评估设备回复音质。音频可从 scrcpy 录屏或电脑麦克风获得；无有效回复时可显示 N/A。</dd></div>
              </dl>
              <p className="break-words text-muted-foreground">任务日志默认在 <code>artifacts/web/jobs/</code>，用例录屏、时间线和评判内容在各用例的输出目录。清理任务媒体可释放磁盘空间并保留文字评判结果。</p>
              <p className="text-muted-foreground">在「系统配置 → 设备与评测 → 录屏与抽帧」调整「送模画面变化阈值（%）」，可减少提交给 GUI 评判模型的重复画面。</p>
            </div>
          </GuideSection>

          <GuideSection id="troubleshooting">
            <div className="divide-y rounded-xl border bg-secondary/20 [&>details]:p-3 [&_summary]:text-foreground [&_summary]:marker:text-primary [&_summary]:hover:text-primary">
              <details>
                <summary className="cursor-pointer font-semibold">环境检查中 S50 连接超时</summary>
                <p className="mt-2 text-muted-foreground">{cloud ? "先在设备管理确认 Agent 在线，再从笔记本核对 S50 的无线 ADB 地址和授权状态。" : "核对两端网络、S50 的无线 ADB 地址和授权状态。若设置了设备序列号，先确认它指向当前设备，再重新运行环境检查。"}</p>
              </details>
              <details>
                <summary className="cursor-pointer font-semibold">「开始测试」按钮不可用</summary>
                <p className="mt-2 text-muted-foreground">{cloud ? "检查所选设备是否在线、已连接 S50 且空闲。任务排队、暂停、等待重连或停止确认期间仍会占用原设备，可以选择其他空闲设备。" : "检查是否已有测试或校准在运行。"}秒控语音模式还需要至少一个已入库的音色。可去「预合成语音」生成音频，或切换到 ADB 文字模式。</p>
              </details>
              <details>
                <summary className="cursor-pointer font-semibold">模型请求失败</summary>
                <p className="mt-2 text-muted-foreground">检查 <code>vl_eval</code> 中的 API 地址、模型 ID 和密钥。地址填写基础地址，例如以 <code>/v1</code> 结尾；具体格式以网关提供的信息为准。</p>
              </details>
              <details>
                <summary className="cursor-pointer font-semibold">录屏没有设备内录声</summary>
                <p className="mt-2 text-muted-foreground">确认「录屏与抽帧」选用 <code>scrcpy</code>，可执行文件路径和音频编码配置可用。需要替代音源时，在「音质 MOS」选择主机麦克风。</p>
              </details>
            </div>
          </GuideSection>
        </div>
      </div>
    </div>
  );
}
