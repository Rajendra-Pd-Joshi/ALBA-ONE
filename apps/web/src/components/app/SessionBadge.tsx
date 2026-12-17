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
  const userId = session.user_id ?? "";
  const tenantLabel = session.tenant_name || session.tenant_id || "";
  const identityTitle = [userId, session.tenant_id, session.role].filter(Boolean).join(" · ");
  if (compact) {
    return (
      <button onClick={logout} title={`${identityTitle} · ${t("logout")}`} aria-label={t("logout")}
        className="mx-auto flex h-9 w-9 items-center justify-center rounded-full bg-activebg text-xs font-bold text-ink hover:bg-hoverbg">
        {(userId || "?").slice(0, 1).toUpperCase()}
      </button>
    );
  }
  return (
    <div className="space-y-2 px-1" data-testid="session-badge">
      {/* Identity gets its own row so the user name is never squeezed to
          "tena…" by the (long) role badge; full value is in the tooltip. */}
      <div className="flex min-w-0 items-center gap-2" title={identityTitle}>
        <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-activebg text-xs font-bold text-ink" aria-hidden="true">
          {(userId || "?").slice(0, 1).toUpperCase()}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[13px] font-semibold leading-tight text-ink">{userId}</span>
          {tenantLabel && (
            <span className="block truncate text-[11px] leading-tight text-muted">{tenantLabel}</span>
          )}
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        {session.role && (
          <span title={session.role}><Badge tone="primary">{session.role}</Badge></span>
        )}
        {session.auth_mode === "dev_stub" && (
          <span data-testid="dev-auth-badge" title={t("devAuth")}
            className="inline-flex items-center rounded-full border border-line px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-muted">
            DEV AUTH
          </span>
        )}
        {session.auth_mode === "mock_demo" && (
          <span title={t("mockDemo")}
            className="inline-flex items-center rounded-full border border-line px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-muted">
            MOCK
          </span>
        )}
        <span className="flex-1" />
        <button onClick={logout} className="rounded-full border border-line-strong px-3 py-1.5 text-xs font-semibold text-ink hover:bg-hoverbg">{t("logout")}</button>
      </div>
    </div>
  );
}
