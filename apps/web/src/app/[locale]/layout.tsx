import React from "react";
import { notFound } from "next/navigation";
import { NextIntlClientProvider } from "next-intl";
import { getMessages, getTranslations, setRequestLocale } from "next-intl/server";
import { Inter_Tight, Manrope, Zen_Kaku_Gothic_New } from "next/font/google";
import "../globals.css";
import { routing } from "@/i18n/routing";
import { isExplicitMockMode } from "@/lib/api/api";
import { devAuthEnabled } from "@/lib/auth/session";
import { SessionBadge } from "@/components/app/SessionBadge";

const zenKaku = Zen_Kaku_Gothic_New({ weight: ["400", "500", "700"], subsets: ["latin"], preload: false, variable: "--font-zen-kaku" });
const manrope = Manrope({ weight: ["400", "500", "600", "700"], subsets: ["latin"], variable: "--font-manrope" });
const interTight = Inter_Tight({ weight: ["600", "700"], subsets: ["latin"], variable: "--font-inter-tight" });

export const metadata = {
  title: "ALBA ONE — Decision OS",
  description: "Enterprise Decision OS by ALBACONNECT Inc. / ALBACONNECTの意思決定OS",
};

export function generateStaticParams() {
  return routing.locales.map((locale) => ({ locale }));
}

export default async function LocaleLayout({ children, params }: { children: React.ReactNode; params: Promise<{ locale: string }> }) {
  const { locale } = await params;
  if (!(routing.locales as readonly string[]).includes(locale)) notFound();
  setRequestLocale(locale);
  const messages = await getMessages();
  const t = await getTranslations("app");
  const mocked = isExplicitMockMode();
  const nav = [
    ["", t("workspace")], ["/approvals", t("approvals")], ["/knowledge", t("knowledge")],
    ["/outcomes", t("outcomes")], ["/quality", t("quality")],
  ] as const;
  return (
    <html lang={locale} data-mocked={mocked ? "true" : "false"} className={`${zenKaku.variable} ${manrope.variable} ${interTight.variable}`}>
      <head><title>ALBA ONE — Decision OS</title><meta name="description" content="Enterprise Decision OS by ALBACONNECT Inc." /></head>
      <body className="min-h-screen bg-neutral-surface font-sans text-neutral-text antialiased">
        <NextIntlClientProvider messages={messages}>
          {mocked && (
            <div role="status" data-testid="mock-data-banner" className="border-b border-tertiary-40 px-4 py-1 text-center text-[11px] font-semibold text-tertiary-40">
              デモデータ / Demo data (NEXT_PUBLIC_USE_MOCKS=true)
            </div>
          )}
          {devAuthEnabled() && (
            <div role="status" data-testid="dev-auth-banner" className="border-b border-quaternary-40 px-4 py-1 text-center text-[11px] font-semibold text-quaternary-40">
              {t("devAuth")}
            </div>
          )}
          <header className="sticky top-0 z-30 border-b border-neutral-ruleLight bg-neutral-surface">
            <div className="mx-auto flex min-h-16 max-w-7xl flex-wrap items-center justify-between gap-3 px-6 py-2 lg:px-10">
              <a href={`/${locale}`} className="flex items-center gap-3">
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img src="/brand/albaconnect-logo.svg" alt="ALBACONNECT — ALBA ONE" width={148} height={30} />
              </a>
              <nav aria-label="Main navigation" className="flex flex-wrap items-center gap-4 text-sm font-medium">
                {nav.map(([path, label]) => (
                  <a key={path || "home"} href={`/${locale}${path}`} className="text-neutral-text hover:text-primary-40">{label}</a>
                ))}
              </nav>
              <div className="flex items-center gap-4">
                <div className="flex items-center gap-1.5 text-xs font-semibold">
                  <a href="/en" className={locale === "en" ? "font-bold text-primary-40 underline" : "text-neutral-muted"}>EN</a>
                  <span className="text-neutral-rule">/</span>
                  <a href="/ja" className={locale === "ja" ? "font-bold text-primary-40 underline" : "text-neutral-muted"}>JP</a>
                </div>
                <SessionBadge />
              </div>
            </div>
          </header>
          <main>{children}</main>
          <footer className="border-t border-neutral-ruleLight px-6 py-8 text-xs text-neutral-muted lg:px-10">
            <div className="mx-auto flex max-w-7xl flex-wrap justify-between gap-3">
              <span>© 2026 ALBACONNECT Inc. · ALBA ONE Decision OS</span>
              <span>ISMS ISR016 (ISO/IEC 27001)</span>
            </div>
          </footer>
        </NextIntlClientProvider>
      </body>
    </html>
  );
}
