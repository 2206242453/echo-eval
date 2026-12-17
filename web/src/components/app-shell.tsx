"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState } from "react";
import {
  Activity, AudioLines, BookOpen, ChartNoAxesCombined, ChevronDown, ChevronRight, Database, FileSpreadsheet,
  ListChecks, ListTodo, Menu, Mic, MonitorPlay, Network, Play, Settings, ShieldCheck, Terminal, Workflow, X,
  type LucideIcon,
} from "lucide-react";
import { buttonVariants } from "@/components/ui/button";
import { cn } from "@/lib/utils";

type NavLink = { href: string; label: string; icon: LucideIcon; cloudOnly?: boolean };

const environment: NavLink = { href: "/env", label: "环境检查", icon: Activity };
const datasets: NavLink[] = [
  { href: "/datasets", label: "数据集", icon: FileSpreadsheet },
  { href: "/datasets/tts", label: "预合成语音", icon: AudioLines },
  { href: "/wake-audio", label: "唤醒语音管理", icon: Mic },
];
const evaluation: NavLink[] = [
  { href: "/run", label: "开始测试", icon: Play },
  { href: "/live", label: "实时体验", icon: MonitorPlay, cloudOnly: true },
  { href: "/agent-task", label: "探索式评测", icon: ListTodo },
  { href: "/runs", label: "任务管理", icon: ListChecks },
  { href: "/evaluation-dashboard", label: "评测结果看板", icon: ChartNoAxesCombined },
];
const tools: NavLink[] = [
  { href: "/system-config", label: "系统配置", icon: Settings },
  { href: "/agents", label: "设备管理", icon: Network, cloudOnly: true },
  { href: "/concurrency", label: "秒控并发管理", icon: Workflow, cloudOnly: true },
  { href: "/guide", label: "使用指南", icon: BookOpen },
];

const sidebarLink = "flex min-h-10 items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sidebar-ring";

function SidebarLink({ link, pathname, onNavigate }: { link: NavLink; pathname: string; onNavigate: () => void }) {
  const hasSubpages = link.href === "/runs" || link.href === "/agent-task";
  const active = pathname === link.href || (hasSubpages && pathname.startsWith(`${link.href}/`));
  const Icon = link.icon;
  return (
    <Link
      href={link.href}
      aria-current={active ? "page" : undefined}
      onClick={onNavigate}
      className={cn(sidebarLink, active
        ? "bg-sidebar-primary/20 text-white ring-1 ring-inset ring-sidebar-primary/35"
        : "text-sidebar-foreground hover:bg-sidebar-accent hover:text-sidebar-accent-foreground")}
    >
      <Icon aria-hidden="true" className={cn("size-[17px] shrink-0", active ? "text-sidebar-primary" : "opacity-80")} strokeWidth={1.8} />
      {link.label}
    </Link>
  );
}

function currentPage(pathname: string): string {
  if (pathname.startsWith("/runs/")) return pathname.includes("/cases/") ? "用例详情" : "任务详情";
  if (pathname === "/agent-task/history") return "探索式评测历史";
  if (pathname.startsWith("/agent-task/history/")) return "探索任务详情";
  if (pathname === "/datasets/calibrate") return "预置校准";
  if (pathname === "/check") return "无脚本检查";
  return [environment, ...datasets, ...evaluation, ...tools].find((item) => item.href === pathname)?.label ?? "评测工作台";
}

export function AppShell({ children, cloud }: { children: React.ReactNode; cloud: boolean }) {
  const pathname = usePathname() || "/";
  const [mobileOpen, setMobileOpen] = useState(false);
  const [datasetsOpen, setDatasetsOpen] = useState(true);
  const insideDatasets = pathname === "/datasets" || pathname.startsWith("/datasets/") || pathname === "/wake-audio";
  const agentWorkspace = pathname === "/agent-task" || pathname.startsWith("/agent-task/history/");
  const showDatasets = insideDatasets || datasetsOpen;
  const closeMenu = () => setMobileOpen(false);

  return (
    <div className={cn("group/workspace flex min-h-dvh bg-background text-foreground", agentWorkspace && "h-dvh overflow-hidden")}>
      {mobileOpen ? (
        <button type="button" className="fixed inset-0 z-40 bg-slate-950/45 lg:hidden" aria-label="关闭菜单" onClick={closeMenu} />
      ) : null}

      <aside
        id="workspace-sidebar"
        onKeyDown={(event) => { if (event.key === "Escape") closeMenu(); }}
        className={cn(
          "fixed inset-y-0 left-0 z-50 flex w-60 shrink-0 flex-col border-r border-sidebar-border bg-sidebar text-sidebar-foreground transition-transform motion-reduce:transition-none lg:visible lg:sticky lg:top-0 lg:h-dvh lg:translate-x-0",
          mobileOpen ? "visible translate-x-0" : "invisible -translate-x-full"
        )}
      >
        <div className="flex h-[4.5rem] shrink-0 items-center gap-2 border-b border-sidebar-border px-4">
          <Link href="/env" onClick={closeMenu} className="flex min-w-0 flex-1 items-center gap-2.5 rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sidebar-ring">
            <span className="grid size-9 shrink-0 place-items-center rounded-xl bg-primary text-white shadow-sm" aria-hidden="true">
              <AudioLines className="size-5" />
            </span>
            <span className="min-w-0">
              <span className="block truncate text-sm font-bold text-white">
                <span className="group-has-[[data-dialogue-view]]/workspace:hidden">秒控测试平台</span>
                <span className="hidden group-has-[[data-dialogue-view]]/workspace:inline">主对话测试平台</span>
              </span>
              <span className="block text-[11px] text-sidebar-foreground">S50 语音评测</span>
            </span>
          </Link>
          <button type="button" aria-label="关闭菜单" className="rounded-md p-1.5 hover:bg-sidebar-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sidebar-ring lg:hidden" onClick={closeMenu}>
            <X className="size-4" aria-hidden="true" />
          </button>
        </div>

        <nav className="flex-1 space-y-5 overflow-y-auto px-3 py-5" aria-label="主导航">
          <div className="space-y-1">
            <p className="mb-2 px-3 text-xs font-semibold text-sidebar-foreground/70">评测工作台</p>
            <SidebarLink link={environment} pathname={pathname} onNavigate={closeMenu} />
            <div>
              <button
                type="button"
                aria-expanded={showDatasets}
                aria-controls="dataset-links"
                className={cn(sidebarLink, "w-full text-left", insideDatasets && "text-white", "hover:bg-sidebar-accent hover:text-sidebar-accent-foreground")}
                onClick={() => setDatasetsOpen((open) => !open)}
              >
                <Database aria-hidden="true" className="size-[17px] shrink-0 opacity-80" strokeWidth={1.8} />
                <span className="flex-1">数据集管理</span>
                <ChevronDown className={cn("size-4 transition-transform", !showDatasets && "-rotate-90")} aria-hidden="true" />
              </button>
              {showDatasets ? (
                <ul id="dataset-links" className="my-1 ml-[1.25rem] space-y-1 border-l border-sidebar-border pl-2">
                  {datasets.map((link) => <li key={link.href}><SidebarLink link={link} pathname={pathname} onNavigate={closeMenu} /></li>)}
                </ul>
              ) : null}
            </div>
            {evaluation.filter((link) => cloud || !link.cloudOnly).map((link) => <SidebarLink key={link.href} link={link} pathname={pathname} onNavigate={closeMenu} />)}
          </div>
          <div className="space-y-1 border-t border-sidebar-border pt-5">
            <p className="mb-2 px-3 text-xs font-semibold text-sidebar-foreground/70">管理与帮助</p>
            {tools.filter((link) => cloud || !link.cloudOnly).map((link) => <SidebarLink key={link.href} link={link} pathname={pathname} onNavigate={closeMenu} />)}
          </div>
        </nav>

        <div className="space-y-2 border-t border-sidebar-border px-5 py-4 text-xs">
          <div className="flex items-center gap-2 text-sidebar-foreground/80">
            <Terminal className="size-4 shrink-0" aria-hidden="true" />
            {cloud ? "云端控制台" : <>本机控制台 <span className="font-mono text-[11px]">:59372</span></>}
          </div>
          {cloud ? null : (
            <Link href="/check" onClick={closeMenu} className="inline-flex items-center gap-2 rounded-sm text-sidebar-foreground hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sidebar-ring">
              <ShieldCheck className="size-4 shrink-0" aria-hidden="true" />无脚本检查
            </Link>
          )}
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-30 flex h-[4.5rem] shrink-0 items-center justify-between gap-3 border-b border-border/90 bg-card/95 px-4 backdrop-blur sm:px-6 xl:px-8">
          <div className="flex min-w-0 items-center gap-3">
            <button type="button" className={buttonVariants({ variant: "outline", size: "sm", className: "h-9 shrink-0 px-2.5 lg:hidden" })} aria-label="打开菜单" aria-expanded={mobileOpen} aria-controls="workspace-sidebar" onClick={() => setMobileOpen(true)}>
              <Menu className="size-4" aria-hidden="true" />
            </button>
            <nav aria-label="当前位置" className="flex min-w-0 items-center gap-2 text-sm">
              <span className="hidden shrink-0 text-muted-foreground sm:inline">评测工作台</span>
              <ChevronRight className="hidden size-3.5 shrink-0 text-muted-foreground/75 sm:block" aria-hidden="true" />
              <span className="truncate font-semibold" aria-current="page">{currentPage(pathname)}</span>
            </nav>
          </div>
          {pathname !== "/run" && pathname !== "/live" ? (
            <Link href="/run" aria-label="开始测试" className={buttonVariants({ size: "sm", className: "shrink-0" })}>
              <Play className="size-3.5" aria-hidden="true" />开始测试
            </Link>
          ) : null}
        </header>
        <main className={cn("flex flex-1 flex-col px-4 py-5 sm:px-6 sm:py-7 xl:px-8", agentWorkspace && "min-h-0")}>
          <div className={cn(
            "mx-auto w-full max-w-[1480px] min-w-0",
            (pathname === "/datasets" || agentWorkspace) && "flex flex-1 flex-col",
            agentWorkspace && "min-h-0",
          )}>{children}</div>
        </main>
      </div>
    </div>
  );
}
