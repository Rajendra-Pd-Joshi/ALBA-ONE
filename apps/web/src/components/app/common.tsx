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
  return <div role="alert" className="border border-quaternary-40 bg-neutral-surface p-4 text-sm text-quaternary-40">{msg}</div>;
}

export function Loading() {
  const t = useTranslations("app");
  return <p role="status" className="p-4 text-sm text-neutral-muted">{t("loading")}</p>;
}

export function Empty({ text }: { text?: string }) {
  const t = useTranslations("app");
  return <p className="border border-neutral-ruleLight bg-neutral-surfaceSubtle p-4 text-sm text-neutral-muted">{text ?? t("empty")}</p>;
}

export function Badge({ children, tone = "neutral" }: { children: React.ReactNode; tone?: "neutral" | "primary" | "secondary" | "tertiary" | "alert" }) {
  const cls = {
    neutral: "border-neutral-rule text-neutral-text",
    primary: "border-primary-40 text-primary-40",
    secondary: "border-secondary-40 text-secondary-40",
    tertiary: "border-tertiary-40 text-tertiary-40",
    alert: "border-quaternary-40 text-quaternary-40",
  }[tone];
  return <span className={`inline-block border px-2 py-0.5 text-xs font-semibold ${cls}`}>{children}</span>;
}

export function Card({ title, children, id }: { title: string; children: React.ReactNode; id?: string }) {
  return (
    <section id={id} className="border border-neutral-ruleLight bg-neutral-surface p-5">
      <h2 className="mb-3 font-display text-lg font-bold text-neutral-text">{title}</h2>
      {children}
    </section>
  );
}

export function Json({ value }: { value: unknown }) {
  return <pre tabIndex={0} className="max-h-64 overflow-auto whitespace-pre-wrap break-words bg-neutral-surfaceSubtle p-3 font-mono text-xs text-neutral-text">{JSON.stringify(value, null, 2)}</pre>;
}

export const inputCls = "w-full border border-neutral-rule bg-neutral-surface px-3 py-2 text-sm text-neutral-text focus:border-primary-40 focus:outline-none";
export const btnCls = "border border-primary-40 bg-primary-40 px-4 py-2 text-sm font-semibold text-neutral-surface disabled:opacity-50";
export const btnGhostCls = "border border-neutral-rule bg-neutral-surface px-4 py-2 text-sm font-semibold text-neutral-text hover:border-primary-40 disabled:opacity-50";

export function SignInGate({ session }: { session: SessionInfo | null }) {
  const t = useTranslations("app");
  const locale = useLocale();
  if (!session) return <Loading />;
  if (session.authenticated) return null;
  return (
    <div className="border border-neutral-rule bg-neutral-surface p-6">
      <p className="text-sm text-neutral-text">{t("signInRequired")}</p>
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
