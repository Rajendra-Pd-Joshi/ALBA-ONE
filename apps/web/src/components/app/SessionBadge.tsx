"use client";
import React from "react";
import { useLocale, useTranslations } from "next-intl";
import { Badge, useSession } from "./common";

export function SessionBadge({ compact = false }: { compact?: boolean }) {
  const t = useTranslations("app");
  const locale = useLocale();
  const { session } = useSession();
  if (!session) return null;
  if (!session.authenticated) {
    return <a href={`/${locale}/login`} className="flex min-h-10 items-center justify-center rounded-md bg-primarybg px-4 py-2 text-sm font-semibold text-primarytext hover:bg-primaryhover">{t("login")}</a>;
  }
  const logout = async () => {
    const res = await fetch(`/api/auth/logout?locale=${locale}`, { method: "POST" });
    const body = (await res.json().catch(() => ({}))) as { logout_url?: string; redirect?: string };
    window.location.href = body.logout_url ?? body.redirect ?? `/${locale}/login`;
  };
  if (compact) {
    return (
      <button onClick={logout} title={`${session.user_id} · ${t("logout")}`} aria-label={t("logout")}
        className="mx-auto flex h-9 w-9 items-center justify-center rounded-full bg-activebg text-xs font-bold text-ink hover:bg-hoverbg">
        {(session.user_id ?? "?").slice(0, 1).toUpperCase()}
      </button>
    );
  }
  return (
    <div className="flex flex-wrap items-center gap-2 px-1 text-xs">
      <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-activebg text-xs font-bold text-ink" aria-hidden="true">{(session.user_id ?? "?").slice(0, 1).toUpperCase()}</span>
      <span className="min-w-0 flex-1 truncate text-muted">{session.tenant_id} · {session.user_id}</span>
      <Badge tone="primary">{session.role}</Badge>
      {session.auth_mode === "dev_stub" && <Badge tone="alert">DEV AUTH</Badge>}
      {session.auth_mode === "mock_demo" && <Badge tone="tertiary">MOCK</Badge>}
      <button onClick={logout} className="rounded-full border border-line-strong px-3 py-1.5 font-semibold text-ink hover:bg-hoverbg">{t("logout")}</button>
    </div>
  );
}
