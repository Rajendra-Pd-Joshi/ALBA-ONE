"use client";
import React from "react";
import { useLocale, useTranslations } from "next-intl";
import type { GuardrailEvent } from "@/lib/api/types";
import {
  asRecord, countEntries, groupGuardrailEvents, guardrailActionCounts,
  humanizeKey, isRecord, isScalar, type RecordValue,
} from "@/lib/structured-data";
import { Badge, Empty } from "./common";

/**
 * Structured renderers for API payloads that used to be shown as raw JSON
 * dumps (Quality ops/quality/stage, KB status/ontology). Every field is
 * still shown — scalars as a definition grid, {name: count} maps as a
 * counted table with bars, nested objects as labelled sub-sections —
 * just in a form a demo audience can scan.
 */

export function formatScalar(value: unknown, locale: string, yes: string, no: string): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") return value ? yes : no;
  if (typeof value === "number") {
    return value.toLocaleString(locale, { maximumFractionDigits: 6 });
  }
  return String(value);
}

function useFormat() {
  const t = useTranslations("app");
  const locale = useLocale();
  return (value: unknown) => formatScalar(value, locale, t("yes"), t("no"));
}

/** Label/value grid for the scalar fields of a payload. */
export function DefinitionGrid({ value, labels = {}, omit = [] }: {
  value: unknown;
  labels?: Record<string, string>;
  omit?: string[];
}) {
  const format = useFormat();
  const entries = Object.entries(asRecord(value)).filter(
    ([k, v]) => !omit.includes(k) && isScalar(v),
  );
  if (entries.length === 0) return null;
  return (
    <dl className="grid gap-x-6 gap-y-3 sm:grid-cols-2 lg:grid-cols-3">
      {entries.map(([k, v]) => (
        <div key={k} className="min-w-0">
          <dt className="text-xs font-semibold uppercase tracking-wide text-muted">
            {labels[k] ?? humanizeKey(k)}
          </dt>
          <dd className="mt-0.5 break-words text-sm font-medium tabular-nums text-ink" title={String(v ?? "")}>
            {format(v)}
          </dd>
        </div>
      ))}
    </dl>
  );
}

/** {name: count} map as a table with proportional bars. */
export function CountTable({ value, nameLabel, countLabel }: {
  value: unknown;
  nameLabel?: string;
  countLabel?: string;
}) {
  const t = useTranslations("app");
  const format = useFormat();
  const rows = countEntries(value);
  if (rows.length === 0) return <Empty />;
  const max = Math.max(...rows.map(([, n]) => n), 1);
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[280px] text-sm">
        <thead>
          <tr className="border-b border-line text-left text-xs uppercase tracking-wide text-muted">
            <th scope="col" className="py-2 pr-4 font-semibold">{nameLabel ?? t("name")}</th>
            <th scope="col" className="w-40 py-2 pr-4 font-semibold" aria-hidden="true" />
            <th scope="col" className="py-2 text-right font-semibold">{countLabel ?? t("count")}</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-line">
          {rows.map(([name, n]) => (
            <tr key={name}>
              <td className="break-all py-2 pr-4 font-mono text-xs text-ink">{name}</td>
              <td className="py-2 pr-4">
                <span className="block h-2 rounded-full bg-hoverbg" aria-hidden="true">
                  <span className="block h-2 rounded-full bg-brand" style={{ width: `${Math.max(4, (n / max) * 100)}%` }} />
                </span>
              </td>
              <td className="py-2 text-right font-semibold tabular-nums">{format(n)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function isCountMap(value: unknown): boolean {
  return isRecord(value) && Object.keys(value).length > 0 &&
    Object.values(value).every((v) => typeof v === "number");
}

/** Generic structured view of any JSON-ish payload; nothing is dropped. */
export function StructuredData({ value, labels = {}, omit = [], depth = 0 }: {
  value: unknown;
  labels?: Record<string, string>;
  omit?: string[];
  depth?: number;
}) {
  const t = useTranslations("app");
  const format = useFormat();
  if (isScalar(value)) return <span className="break-words text-sm text-ink">{format(value)}</span>;
  if (Array.isArray(value)) {
    if (value.length === 0) return <Empty />;
    if (value.every(isScalar)) {
      return (
        <span className="flex flex-wrap gap-1.5">
          {value.map((v, i) => <Badge key={i}>{format(v)}</Badge>)}
        </span>
      );
    }
    // Uniform rows of scalars -> table; otherwise stacked cards.
    const rows = value.filter(isRecord);
    const columns = [...new Set(rows.flatMap((r) => Object.keys(r)))];
    if (rows.length === value.length && columns.length > 0 && columns.length <= 6 &&
        rows.every((r) => columns.every((c) => isScalar(r[c])))) {
      return (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[320px] text-sm">
            <thead>
              <tr className="border-b border-line text-left text-xs uppercase tracking-wide text-muted">
                {columns.map((c) => (
                  <th key={c} scope="col" className="py-2 pr-4 font-semibold">{labels[c] ?? humanizeKey(c)}</th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {rows.map((r, i) => (
                <tr key={i}>
                  {columns.map((c) => (
                    <td key={c} className="break-all py-2 pr-4 tabular-nums">{format(r[c])}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    }
    return (
      <ul className="space-y-3">
        {value.map((item, i) => (
          <li key={i} className="rounded-lg border border-line bg-card p-3">
            <StructuredData value={item} labels={labels} depth={depth + 1} />
          </li>
        ))}
      </ul>
    );
  }
  const record: RecordValue = asRecord(value);
  const nested = Object.entries(record).filter(([k, v]) => !omit.includes(k) && !isScalar(v));
  const hasScalars = Object.entries(record).some(([k, v]) => !omit.includes(k) && isScalar(v));
  if (!hasScalars && nested.length === 0) return <Empty />;
  return (
    <div className="space-y-4">
      <DefinitionGrid value={record} labels={labels} omit={omit} />
      {nested.map(([k, v]) => (
        <div key={k}>
          <h3 className="mb-2 text-sm font-semibold text-ink">{labels[k] ?? humanizeKey(k)}</h3>
          {isCountMap(v)
            ? <CountTable value={v} />
            : depth >= 3
              ? <p className="break-all font-mono text-xs text-muted">{JSON.stringify(v)}</p>
              : <StructuredData value={v} labels={labels} depth={depth + 1} />}
        </div>
      ))}
      {depth === 0 && !hasScalars && nested.length === 0 && <p className="text-sm text-muted">{t("empty")}</p>}
    </div>
  );
}

const ACTION_TONE: Record<string, "neutral" | "primary" | "secondary" | "tertiary" | "alert"> = {
  pass: "secondary", block: "alert", escalate: "tertiary", mask: "tertiary", error: "alert",
};

/**
 * Guardrail events grouped by layer/action/policy/decision with counts,
 * non-pass first — replaces the huge repeated one-line-per-event list.
 */
export function GuardrailEventsView({ items }: { items: GuardrailEvent[] }) {
  const t = useTranslations("app");
  const format = useFormat();
  if (items.length === 0) return <Empty />;
  const groups = groupGuardrailEvents(items);
  return (
    <div data-testid="guardrail-events-grouped">
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <span className="text-sm font-semibold">{t("eventsTotal", { count: items.length })}</span>
        {guardrailActionCounts(items).map(([action, n]) => (
          <Badge key={action} tone={ACTION_TONE[action] ?? "neutral"}>{action}: {format(n)}</Badge>
        ))}
      </div>
      <p className="mb-3 text-xs text-muted">{t("guardrailGroupedHint")}</p>
      <div className="max-h-96 overflow-auto">
        <table className="w-full min-w-[520px] text-sm">
          <thead>
            <tr className="border-b border-line text-left text-xs uppercase tracking-wide text-muted">
              <th scope="col" className="py-2 pr-4 font-semibold">{t("layer")}</th>
              <th scope="col" className="py-2 pr-4 font-semibold">{t("action")}</th>
              <th scope="col" className="py-2 pr-4 font-semibold">{t("policy")}</th>
              <th scope="col" className="py-2 pr-4 font-semibold">{t("decision")}</th>
              <th scope="col" className="py-2 text-right font-semibold">{t("count")}</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-line">
            {groups.map((g) => (
              <tr key={`${g.layer}|${g.action}|${g.policy}|${g.decisionId}`}
                className={g.action === "pass" ? "" : "bg-warning-bg/40"}>
                <td className="py-2 pr-4 font-mono text-xs">{g.layer || "—"}</td>
                <td className="py-2 pr-4"><Badge tone={ACTION_TONE[g.action] ?? "neutral"}>{g.action || "—"}</Badge></td>
                <td className="break-all py-2 pr-4 font-mono text-xs">{g.policy || "—"}</td>
                <td className="break-all py-2 pr-4 font-mono text-xs text-muted">{g.decisionId || "—"}</td>
                <td className="py-2 text-right font-semibold tabular-nums">×{format(g.count)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
