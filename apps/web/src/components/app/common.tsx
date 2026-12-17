"use client";
import React, { useCallback, useEffect, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { APIRequestError, fetchSession } from "@/lib/api/api";
import type { SessionInfo } from "@/lib/api/types";

export function useSession() {
  const [session, setSession] = useState<SessionInfo | null>(null);
  const reload = useCallback(async () => { setSession(await fetchSession()); }, []);
  useEffect(() => { void reload(); }, [reload]);
  return { session, reload };
}

export function hasPerm(session: SessionInfo | null, perm: string): boolean {
  return Boolean(session?.permissions?.includes(perm));
}

export function ErrorBox({ error }: { error: unknown }) {
  const t = useTranslations("app");
  const locale = useLocale();
  if (!error) return null;
  let msg = t("error");
  if (error instanceof APIRequestError) {
    msg = error.status === 401 ? t("unauthorized") : `${error.status === 403 ? t("forbidden") + " " : ""}${locale === "ja" ? error.messageJa : error.messageEn}`;
  } else if (error instanceof Error) msg = error.message;
  return <div role="alert" className="rounded-lg border border-error bg-error-bg p-4 text-sm text-error">{msg}</div>;
}

export function Loading() {
  const t = useTranslations("app");
  return <p role="status" className="p-4 text-sm text-muted">{t("loading")}</p>;
}

export function Empty({ text }: { text?: string }) {
  const t = useTranslations("app");
  return <p className="rounded-lg border border-dashed border-line bg-card p-4 text-sm text-muted">{text ?? t("empty")}</p>;
}

export function Badge({ children, tone = "neutral" }: { children: React.ReactNode; tone?: "neutral" | "primary" | "secondary" | "tertiary" | "alert" }) {
  const cls = {
    neutral: "bg-hoverbg text-muted",
    primary: "bg-activebg text-ink",
    secondary: "bg-success-bg text-success",
    tertiary: "bg-warning-bg text-warning",
    alert: "bg-error-bg text-error",
  }[tone];
  return <span className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-semibold ${cls}`}>{children}</span>;
}

export function Card({ title, children, id, testId }: { title: string; children: React.ReactNode; id?: string; testId?: string }) {
  return (
    <section id={id} data-testid={testId} className="rounded-lg border border-line bg-card p-5 shadow-card sm:p-6">
      <h2 className="mb-4 font-display text-lg font-semibold tracking-tight text-ink">{title}</h2>
      {children}
    </section>
  );
}

/**
 * Polite, non-error explanation shown when the signed-in role cannot use
 * a control. Role limits are expected (e.g. a knowledge steward browsing
 * the workspace), so they are never rendered as a red 403 error.
 */
export function RoleNote({ children, id, testId }: { children: React.ReactNode; id?: string; testId?: string }) {
  return (
    <p id={id} data-testid={testId} role="note"
      className="rounded-lg border border-line bg-hoverbg px-3 py-2 text-sm leading-relaxed text-muted">
      {children}
    </p>
  );
}

export function Json({ value }: { value: unknown }) {
  return <pre tabIndex={0} className="max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-md bg-hoverbg p-3 font-mono text-xs leading-relaxed text-ink">{JSON.stringify(value, null, 2)}</pre>;
}

export const inputCls = "w-full rounded-md border border-line-strong bg-card px-3.5 py-2.5 text-sm text-ink placeholder:text-faint focus:border-brand focus:outline-none";
export const btnCls = "inline-flex min-h-10 items-center justify-center gap-2 rounded-md bg-primarybg px-4 py-2 text-sm font-semibold text-primarytext hover:bg-primaryhover disabled:opacity-45";
export const btnGhostCls = "inline-flex min-h-10 items-center justify-center gap-2 rounded-md border border-line-strong bg-card px-4 py-2 text-sm font-semibold text-ink hover:bg-hoverbg disabled:opacity-45";

export function SignInGate({ session }: { session: SessionInfo | null }) {
  const t = useTranslations("app");
  const locale = useLocale();
  if (!session) return <Loading />;
  if (session.authenticated) return null;
  return (
    <div className="rounded-lg border border-line bg-card p-6 shadow-card">
      <p className="text-sm text-ink">{t("signInRequired")}</p>
      <a className={`${btnCls} mt-4 inline-block`} href={`/${locale}/login`}>{t("login")}</a>
    </div>
  );
}

export function useAsync<T>(fn: () => Promise<T>, deps: unknown[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const reload = useCallback(async () => {
    setLoading(true); setError(null);
    try { setData(await fn()); } catch (e) { setError(e); } finally { setLoading(false); }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  useEffect(() => { void reload(); }, [reload]);
  return { data, error, loading, reload, setData };
}
