"use client";
import React from "react";
import { useLocale, useTranslations } from "next-intl";
import { Badge, useSession } from "./common";

export function SessionBadge() {
  const t = useTranslations("app");
  const locale = useLocale();
  const { session } = useSession();
  if (!session) return null;
  if (!session.authenticated) {
    return <a href={`/${locale}/login`} className="border border-primary-40 bg-primary-40 px-4 py-2 text-xs font-semibold text-neutral-surface">{t("login")}</a>;
  }
  const logout = async () => {
    const res = await fetch(`/api/auth/logout?locale=${locale}`, { method: "POST" });
    const body = (await res.json().catch(() => ({}))) as { logout_url?: string; redirect?: string };
    window.location.href = body.logout_url ?? body.redirect ?? `/${locale}/login`;
  };
  return (
    <div className="flex items-center gap-2 text-xs">
      <span className="hidden text-neutral-muted lg:inline">{session.tenant_id} · {session.user_id}</span>
      <Badge tone="primary">{session.role}</Badge>
      {session.auth_mode === "dev_stub" && <Badge tone="alert">DEV AUTH</Badge>}
      {session.auth_mode === "mock_demo" && <Badge tone="tertiary">MOCK</Badge>}
      <button onClick={logout} className="border border-neutral-rule px-3 py-1.5 font-semibold hover:border-primary-40">{t("logout")}</button>
    </div>
  );
}
