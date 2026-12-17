/**
 * Pure helpers for rendering API payloads as structured UI (tables/cards)
 * instead of raw JSON dumps. Kept framework-free so they can be unit-tested.
 */
import type { GuardrailEvent } from "./api/types";

export type RecordValue = Record<string, unknown>;

export function isRecord(value: unknown): value is RecordValue {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function asRecord(value: unknown): RecordValue {
  return isRecord(value) ? value : {};
}

export function isScalar(value: unknown): value is string | number | boolean | null {
  return value === null || ["string", "number", "boolean"].includes(typeof value);
}

/** "chunks_by_entity_type" -> "Chunks by entity type"; keeps ids readable. */
export function humanizeKey(key: string): string {
  const words = key.replace(/[_-]+/g, " ").trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return key;
  return words
    .map((w, i) => {
      if (/^(id|url|api|mcp|usd|jpy|p50|p95|p99|acl|fts|otel)$/i.test(w)) return w.toUpperCase();
      return i === 0 ? w.charAt(0).toUpperCase() + w.slice(1) : w;
    })
    .join(" ");
}

/** Entries of a {name: count} map, largest first, name as tie-breaker. */
export function countEntries(value: unknown): Array<[string, number]> {
  if (!isRecord(value)) return [];
  return Object.entries(value)
    .filter(([, v]) => typeof v === "number")
    .map(([k, v]) => [k, v as number] as [string, number])
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}

export interface GuardrailEventGroup {
  layer: string;
  action: string;
  policy: string;
  decisionId: string;
  count: number;
}

const ACTION_RANK: Record<string, number> = { block: 0, escalate: 1, mask: 2, error: 3, pass: 5 };

/**
 * Collapse repeated guardrail events (e.g. dozens of identical
 * "tool · pass · tool_guardrail_clean" rows for one decision) into one
 * counted row each. Non-pass actions sort first so blocks/escalations
 * are never buried under passes.
 */
export function groupGuardrailEvents(items: GuardrailEvent[]): GuardrailEventGroup[] {
  const groups = new Map<string, GuardrailEventGroup>();
  for (const g of items) {
    const layer = String(g.layer ?? "");
    const action = String(g.action ?? "");
    const policy = String(g.policy ?? "");
    const decisionId = String(g.decision_id ?? "");
    const key = [layer, action, policy, decisionId].join("\u0000");
    const existing = groups.get(key);
    if (existing) existing.count += 1;
    else groups.set(key, { layer, action, policy, decisionId, count: 1 });
  }
  return [...groups.values()].sort(
    (a, b) =>
      (ACTION_RANK[a.action] ?? 4) - (ACTION_RANK[b.action] ?? 4) ||
      b.count - a.count ||
      a.layer.localeCompare(b.layer) ||
      a.policy.localeCompare(b.policy),
  );
}

export function guardrailActionCounts(items: GuardrailEvent[]): Array<[string, number]> {
  const counts = new Map<string, number>();
  for (const g of items) {
    const action = String(g.action ?? "");
    if (action) counts.set(action, (counts.get(action) ?? 0) + 1);
  }
  return [...counts.entries()].sort(
    (a, b) => (ACTION_RANK[a[0]] ?? 4) - (ACTION_RANK[b[0]] ?? 4) || b[1] - a[1],
  );
}
