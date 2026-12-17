"use client";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { usePathname } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { listDecisions } from "@/lib/api/api";
import { applyThemeMode, currentThemeMode, type ThemeMode } from "@/lib/theme";
import { SessionBadge } from "./SessionBadge";
import {
  IconApprovals, IconKnowledge, IconMenu, IconMonitor, IconMoon, IconOutcomes, IconPanel,
  IconPlus, IconQuality, IconSearch, IconSun, IconWorkspace, IconX,
} from "./icons";

type NavItem = { path: string; label: string; Icon: (p: { className?: string }) => React.ReactNode };

export function ThemeControl({ compact = false }: { compact?: boolean }) {
  const t = useTranslations("app");
  const [mode, setMode] = useState<ThemeMode>("system");
  useEffect(() => {
    setMode(currentThemeMode());
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const onChange = () => { if (currentThemeMode() === "system") applyThemeMode("system"); };
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  const choose = (m: ThemeMode) => { setMode(m); applyThemeMode(m); };
  const opts: Array<[ThemeMode, string, (p: { className?: string }) => React.ReactNode]> = [
    ["light", t("themeLight"), IconSun], ["system", t("themeSystem"), IconMonitor], ["dark", t("themeDark"), IconMoon],
  ];
  return (
    <div role="group" aria-label={t("theme")} data-testid="theme-control"
      className="flex items-center gap-0.5 rounded-full border border-line bg-card p-0.5">
      {opts.map(([m, label, Icon]) => (
        <button key={m} type="button" aria-pressed={mode === m} title={label}
          aria-label={`${t("theme")}: ${label}`} data-theme-option={m} onClick={() => choose(m)}
          className={`flex h-8 items-center justify-center gap-1 rounded-full px-2 text-xs font-medium ${
            mode === m ? "bg-activebg text-ink" : "text-muted hover:bg-hoverbg hover:text-ink"}`}>
          <Icon className="h-4 w-4" />{!compact && <span className="sr-only">{label}</span>}
        </button>
      ))}
    </div>
  );
}

function Logo({ collapsed = false }: { collapsed?: boolean }) {
  const locale = useLocale();
  return (
    <a href={`/${locale}`} aria-label="ALBA ONE" className="flex items-center gap-2 px-2 py-1">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img src="/brand/alba-one-icon-black.png" alt="" width={28} height={28} className="h-7 w-7 shrink-0 dark:hidden" />
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img src="/brand/alba-one-icon-white.png" alt="" width={28} height={28} className="hidden h-7 w-7 shrink-0 dark:block" />
      {!collapsed && <span className="font-display text-[15px] font-bold tracking-[0.08em] text-ink">ALBA ONE</span>}
    </a>
  );
}

export function AppShell({ children }: { children: React.ReactNode }) {
  const t = useTranslations("app");
  const locale = useLocale();
  const pathname = usePathname() ?? `/${locale}`;
  const [collapsed, setCollapsed] = useState(false);
  const [drawer, setDrawer] = useState(false);
  const [palette, setPalette] = useState(false);
  const [query, setQuery] = useState("");
  const [decisions, setDecisions] = useState<Array<{ decision_id: string; question: string; state: string }>>([]);
  const searchRef = useRef<HTMLInputElement>(null);

  const nav: NavItem[] = useMemo(() => [
    { path: "", label: t("workspace"), Icon: IconWorkspace },
    { path: "/approvals", label: t("approvals"), Icon: IconApprovals },
    { path: "/knowledge", label: t("knowledge"), Icon: IconKnowledge },
    { path: "/outcomes", label: t("outcomes"), Icon: IconOutcomes },
    { path: "/quality", label: t("quality"), Icon: IconQuality },
  ], [t]);

  useEffect(() => { setCollapsed(localStorage.getItem("alba-one-sidebar") === "collapsed"); }, []);
  const toggleCollapse = () => setCollapsed((c) => {
    localStorage.setItem("alba-one-sidebar", c ? "expanded" : "collapsed");
    return !c;
  });
  const openPalette = useCallback(() => {
    setPalette(true); setQuery("");
    listDecisions().then((r) => setDecisions(r.items)).catch(() => setDecisions([]));
  }, []);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openPalette(); }
      if (e.key === "Escape") { setPalette(false); setDrawer(false); }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [openPalette]);
  useEffect(() => { if (palette) searchRef.current?.focus(); }, [palette]);

  const isActive = (path: string) => pathname === `/${locale}${path}`;
  const q = query.trim().toLowerCase();
  const pageHits = nav.filter((n) => !q || n.label.toLowerCase().includes(q));
  const decisionHits = decisions.filter((d) => !q || d.question.toLowerCase().includes(q)).slice(0, 8);

  const sidebarBody = (isCollapsed: boolean, inDrawer = false) => (
    <div className="flex h-full flex-col gap-1 px-3 py-4">
      <div className="flex items-center justify-between">
        <Logo collapsed={isCollapsed} />
        {!inDrawer && (
          <button type="button" onClick={toggleCollapse} title={isCollapsed ? t("expandSidebar") : t("collapseSidebar")}
            aria-label={isCollapsed ? t("expandSidebar") : t("collapseSidebar")}
            className="flex h-8 w-8 items-center justify-center rounded-md text-muted hover:bg-hoverbg hover:text-ink">
            <IconPanel className="h-[18px] w-[18px]" />
          </button>
        )}
        {inDrawer && (
          <button type="button" onClick={() => setDrawer(false)} aria-label={t("closeMenu")}
            className="flex h-8 w-8 items-center justify-center rounded-md text-muted hover:bg-hoverbg">
            <IconX className="h-[18px] w-[18px]" />
          </button>
        )}
      </div>
      <a href={`/${locale}#new-decision`} title={t("newDecision")}
        className="mt-3 flex h-10 items-center gap-2.5 rounded-md bg-primarybg px-3 text-sm font-semibold text-primarytext hover:bg-primaryhover">
        <IconPlus className="h-[18px] w-[18px] shrink-0" />{!isCollapsed && t("newDecision")}
      </a>
      <button type="button" onClick={openPalette} title={`${t("searchPalette")} (⌘K)`}
        className="flex h-10 items-center gap-2.5 rounded-md px-3 text-sm text-muted hover:bg-hoverbg hover:text-ink">
        <IconSearch className="h-[18px] w-[18px] shrink-0" />
        {!isCollapsed && <><span className="flex-1 text-left">{t("searchPalette")}</span><kbd className="rounded border border-line px-1.5 py-0.5 font-mono text-[11px]">⌘K</kbd></>}
      </button>
      <nav aria-label={t("mainNav")} className="mt-2 flex flex-col gap-0.5">
        {nav.map(({ path, label, Icon }) => (
          <a key={path || "home"} href={`/${locale}${path}`} title={label} aria-current={isActive(path) ? "page" : undefined}
            onClick={() => setDrawer(false)}
            className={`flex h-[38px] items-center gap-3 rounded-md px-3 text-sm ${
              isActive(path) ? "bg-activebg font-semibold text-ink" : "font-medium text-muted hover:bg-hoverbg hover:text-ink"}`}>
            <Icon className="h-5 w-5 shrink-0" />{!isCollapsed && label}
          </a>
        ))}
      </nav>
      <div className="mt-auto flex flex-col gap-3 border-t border-line pt-3">
        {!isCollapsed && (
          <div className="flex items-center justify-between gap-2 px-1">
            <div className="flex items-center gap-1.5 text-xs font-semibold">
              <a href="/en" className={locale === "en" ? "text-ink underline underline-offset-4" : "text-muted hover:text-ink"}>EN</a>
              <span className="text-faint">/</span>
              <a href="/ja" className={locale === "ja" ? "text-ink underline underline-offset-4" : "text-muted hover:text-ink"}>JP</a>
            </div>
            <ThemeControl />
          </div>
        )}
        {isCollapsed && <div className="flex justify-center"><ThemeControl compact /></div>}
        <SessionBadge compact={isCollapsed} />
      </div>
    </div>
  );

  return (
    <div className="min-h-screen bg-bg text-ink">
      {/* Desktop sidebar */}
      <aside data-testid="sidebar"
        className={`fixed inset-y-0 left-0 z-30 hidden border-r border-line bg-sidebar transition-[width] duration-base lg:block ${collapsed ? "w-16" : "w-[272px]"}`}>
        {sidebarBody(collapsed)}
      </aside>
      {/* Mobile drawer */}
      {drawer && (
        <div className="fixed inset-0 z-40 lg:hidden">
          <button aria-label={t("closeMenu")} className="absolute inset-0 bg-black/40" onClick={() => setDrawer(false)} />
          <aside className="absolute inset-y-0 left-0 w-[272px] border-r border-line bg-sidebar shadow-popover">{sidebarBody(false, true)}</aside>
        </div>
      )}
      <div className={collapsed ? "lg:pl-16" : "lg:pl-[272px]"}>
        {/* Mobile top bar */}
        <header className="sticky top-0 z-20 flex h-14 items-center justify-between border-b border-line bg-bg/95 px-4 backdrop-blur lg:hidden">
          <button type="button" onClick={() => setDrawer(true)} aria-label={t("openMenu")}
            className="flex h-9 w-9 items-center justify-center rounded-md text-muted hover:bg-hoverbg">
            <IconMenu className="h-5 w-5" />
          </button>
          <Logo />
          <button type="button" onClick={openPalette} aria-label={t("searchPalette")}
            className="flex h-9 w-9 items-center justify-center rounded-md text-muted hover:bg-hoverbg">
            <IconSearch className="h-5 w-5" />
          </button>
        </header>
        <main className="pb-20 lg:pb-0">{children}</main>
        <footer className="hidden border-t border-line px-6 py-6 text-xs text-muted lg:block">
          <div className="mx-auto flex max-w-wide flex-wrap justify-between gap-3">
            <span>© 2026 ALBACONNECT Inc. · ALBA ONE {t("decisionOs")}</span>
            <span>ISMS ISR016 (ISO/IEC 27001)</span>
          </div>
        </footer>
      </div>
      {/* Mobile bottom bar */}
      <nav aria-label={t("mainNav")} className="fixed inset-x-0 bottom-0 z-30 flex border-t border-line bg-sidebar pb-[env(safe-area-inset-bottom)] lg:hidden">
        {nav.map(({ path, label, Icon }) => (
          <a key={path || "home"} href={`/${locale}${path}`} aria-current={isActive(path) ? "page" : undefined}
            className={`flex min-h-[56px] flex-1 flex-col items-center justify-center gap-0.5 px-1 text-[10px] font-medium ${
              isActive(path) ? "text-ink" : "text-muted"}`}>
            <Icon className="h-5 w-5" /><span className="max-w-full truncate">{label}</span>
          </a>
        ))}
      </nav>
      {/* Cmd+K palette */}
      {palette && (
        <div className="fixed inset-0 z-50 flex items-start justify-center px-4 pt-[12vh]" role="dialog" aria-modal="true" aria-label={t("searchPalette")}>
          <button aria-label={t("closeMenu")} className="absolute inset-0 bg-black/40" onClick={() => setPalette(false)} />
          <div className="relative w-full max-w-xl overflow-hidden rounded-xl border border-line bg-elevated shadow-popover">
            <div className="flex items-center gap-2 border-b border-line px-4">
              <IconSearch className="h-5 w-5 text-muted" />
              <input ref={searchRef} value={query} onChange={(e) => setQuery(e.target.value)}
                placeholder={t("searchPlaceholder")} aria-label={t("searchPlaceholder")}
                className="h-12 flex-1 bg-transparent text-[15px] text-ink outline-none placeholder:text-faint" />
              <kbd className="rounded border border-line px-1.5 py-0.5 font-mono text-[11px] text-muted">esc</kbd>
            </div>
            <div className="max-h-[50vh] overflow-auto p-2">
              {pageHits.map(({ path, label, Icon }) => (
                <a key={path || "home"} href={`/${locale}${path}`} onClick={() => setPalette(false)}
                  className="flex items-center gap-3 rounded-md px-3 py-2.5 text-sm font-medium text-ink hover:bg-hoverbg">
                  <Icon className="h-5 w-5 text-muted" />{label}
                </a>
              ))}
              {decisionHits.map((d) => (
                <a key={d.decision_id} href={`/${locale}?decision=${encodeURIComponent(d.decision_id)}`} onClick={() => setPalette(false)}
                  className="flex items-center gap-3 rounded-md px-3 py-2.5 text-sm text-ink hover:bg-hoverbg">
                  <IconWorkspace className="h-5 w-5 shrink-0 text-muted" />
                  <span className="min-w-0 flex-1 truncate">{d.question}</span>
                  <span className="shrink-0 text-xs text-muted">{d.state}</span>
                </a>
              ))}
              {pageHits.length === 0 && decisionHits.length === 0 && (
                <p className="px-3 py-4 text-sm text-muted">{t("noSearchResults")}</p>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
