import React from "react";
import { notFound } from "next/navigation";
import { NextIntlClientProvider } from "next-intl";
import { getMessages, getTranslations, setRequestLocale } from "next-intl/server";
import { Inter_Tight, Manrope, Zen_Kaku_Gothic_New } from "next/font/google";
import "../globals.css";
import { routing } from "@/i18n/routing";
import { isExplicitMockMode } from "@/lib/api/api";
import { devAuthEnabled } from "@/lib/auth/session";
import { THEME_INIT_SCRIPT } from "@/lib/theme";
import { AppShell } from "@/components/app/AppShell";

const zenKaku = Zen_Kaku_Gothic_New({ weight: ["400", "500", "700"], subsets: ["latin"], preload: false, variable: "--font-zen-kaku" });
const manrope = Manrope({ weight: ["400", "500", "600", "700"], subsets: ["latin"], variable: "--font-manrope" });
const interTight = Inter_Tight({ weight: ["600", "700"], subsets: ["latin"], variable: "--font-inter-tight" });

export const metadata = {
  title: "ALBA ONE — Decision OS",
  description: "Enterprise Decision OS by ALBACONNECT Inc. / ALBACONNECTの意思決定OS",
  icons: { icon: "/brand/favicon.png" },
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
  return (
    <html lang={locale} data-mocked={mocked ? "true" : "false"} suppressHydrationWarning
      className={`${zenKaku.variable} ${manrope.variable} ${interTight.variable}`}>
      <head>
        <title>ALBA ONE — Decision OS</title>
        <meta name="description" content="Enterprise Decision OS by ALBACONNECT Inc." />
        <link rel="icon" href="/brand/favicon.png" />
        {/* No-flash theme: sets data-theme before first paint */}
        <script dangerouslySetInnerHTML={{ __html: THEME_INIT_SCRIPT }} />
      </head>
      <body className="min-h-screen bg-bg font-sans text-ink antialiased">
        <NextIntlClientProvider messages={messages}>
          {mocked && (
            <div role="status" data-testid="mock-data-banner" className="border-b border-warning bg-warning-bg px-4 py-1 text-center text-[11px] font-semibold text-warning">
              デモデータ / Demo data (NEXT_PUBLIC_USE_MOCKS=true)
            </div>
          )}
          {devAuthEnabled() && (
            <div role="status" data-testid="dev-auth-banner" className="border-b border-error bg-error-bg px-4 py-1 text-center text-[11px] font-semibold text-error">
              {t("devAuth")}
            </div>
          )}
          <AppShell>{children}</AppShell>
        </NextIntlClientProvider>
      </body>
    </html>
  );
}
