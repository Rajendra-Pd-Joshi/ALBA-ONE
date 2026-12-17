/**
 * Typed API client (Step 9). Browser -> /api/proxy/v1/... -> backend
 * /api/v1/... (see proxy route). Mocks only when
 * NEXT_PUBLIC_USE_MOCKS=true (explicit demo mode, banner shown, refused
 * in production build/startup). Real-mode errors throw APIRequestError
 * with bilingual messages; never silently switch to mock data.
 */
import { MOCK_DECISIONS, MOCK_OUTCOMES } from "./mocks";
import type {
  ApprovalSubmitPayload, ApprovalSubmitResponse, DecisionRecord, GuardrailEvent,
  KBDocument, KBEntity, KBSearchHit, LanguageCode, OutcomeRecordResponse,
  SessionInfo, StewardWriteBackPayload, StewardWriteBackResponse, ToolsCatalogue,
} from "./types";

export class APIRequestError extends Error {
  public readonly status: number;
  public readonly messageJa: string;
  public readonly messageEn: string;
  constructor(status: number, messageJa: string, messageEn: string) {
    super(`[HTTP ${status}] ${messageJa} / ${messageEn}`);
    this.status = status; this.messageJa = messageJa; this.messageEn = messageEn;
  }
}

export function isExplicitMockMode(): boolean {
  return process.env.NEXT_PUBLIC_USE_MOCKS === "true";
}

async function request<T>(path: string, init?: RequestInit & { idempotencyKey?: string }): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (init?.body) headers["Content-Type"] = "application/json";
  if (init?.idempotencyKey) headers["Idempotency-Key"] = init.idempotencyKey;
  let res: Response;
  try {
    res = await fetch(`/api/proxy/${path}`, { ...init, headers, cache: "no-store" });
  } catch {
    throw new APIRequestError(0, "ネットワークエラーが発生しました。", "Network error. Is the backend running?");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { detail?: unknown };
    const detail = body.detail as { message_ja?: string; message_en?: string } | string | undefined;
    throw new APIRequestError(
      res.status,
      typeof detail === "object" ? detail.message_ja ?? "リクエストに失敗しました。" : String(detail ?? "リクエストに失敗しました。"),
      typeof detail === "object" ? detail.message_en ?? "Request failed." : String(detail ?? "Request failed."),
    );
  }
  return (await res.json()) as T;
}

const mockDecisions = () => Object.values(MOCK_DECISIONS).map((d) => structuredClone(d));
const mockOutcomes = () => Object.values(MOCK_OUTCOMES).map((o) => structuredClone(o));

export async function fetchSession(): Promise<SessionInfo> {
  const res = await fetch("/api/auth/session", { cache: "no-store" });
  const body = (await res.json().catch(() => ({}))) as SessionInfo;
  if (!res.ok) return { authenticated: false, auth_mode: body.auth_mode ?? "none", permissions: [] };
  return body;
}

export async function listDecisions(): Promise<{ tenant_id: string; items: DecisionRecord[] }> {
  if (isExplicitMockMode()) return { tenant_id: "tenant_demo_mock", items: mockDecisions() };
  return request("v1/decisions");
}

export async function fetchDecision(decisionId: string): Promise<DecisionRecord> {
  if (isExplicitMockMode()) return structuredClone(MOCK_DECISIONS[decisionId] ?? MOCK_DECISIONS.dec_mock_gates_ja);
  return request(`v1/decisions/${encodeURIComponent(decisionId)}`);
}

export async function createDecision(input: { query: string; workflow_domain: string; language: LanguageCode }): Promise<DecisionRecord> {
  if (isExplicitMockMode()) {
    const base = structuredClone(MOCK_DECISIONS.dec_mock_gates_en);
    base.decision_id = `dec_mock_${Date.now()}`; base.question = input.query;
    return base;
  }
  return request("v1/decisions", { method: "POST", body: JSON.stringify(input) });
}

export async function clarifyDecision(decisionId: string, answer: string): Promise<DecisionRecord> {
  if (isExplicitMockMode()) return fetchDecision(decisionId);
  return request(`v1/decisions/${encodeURIComponent(decisionId)}/clarify`, { method: "POST", body: JSON.stringify({ answer }) });
}

export async function submitApprovalDecision(
  decisionId: string, payload: ApprovalSubmitPayload, idempotencyKey: string,
  options?: { simulateStale409?: boolean },
): Promise<ApprovalSubmitResponse> {
  if (isExplicitMockMode()) {
    if (options?.simulateStale409) throw new APIRequestError(409, "表示以降に推奨内容が更新されています。", "Recommendation changed since display; refresh before deciding.");
    return { http_status: 202, decision_id: decisionId, approval_id: `apr_mock_${Date.now()}`, state: "approved", outbox_status: "pending", diverged_from_recommendation: false, tracked_conditions: payload.conditions ?? [] };
  }
  return request(`v1/approvals/${encodeURIComponent(decisionId)}/decide`, { method: "POST", body: JSON.stringify(payload), idempotencyKey });
}

export async function listOutcomes(): Promise<{ tenant_id: string; items: OutcomeRecordResponse[] }> {
  if (isExplicitMockMode()) return { tenant_id: "tenant_demo_mock", items: mockOutcomes() };
  return request("v1/outcomes");
}

export async function fetchOutcomeRecord(outcomeId: string): Promise<OutcomeRecordResponse> {
  if (isExplicitMockMode()) return structuredClone(MOCK_OUTCOMES[outcomeId] ?? MOCK_OUTCOMES.out_mock_01);
  return request(`v1/outcomes/${encodeURIComponent(outcomeId)}`);
}

export async function submitOutcome(decisionId: string, payload: Record<string, unknown>): Promise<OutcomeRecordResponse> {
  if (isExplicitMockMode()) return structuredClone(MOCK_OUTCOMES.out_mock_01);
  return request(`v1/decisions/${encodeURIComponent(decisionId)}/outcomes`, { method: "POST", body: JSON.stringify(payload) });
}

export async function outcomeStats(): Promise<Record<string, unknown>> {
  if (isExplicitMockMode()) return { status: "mock_demo", reviewed_outcomes: 1 };
  return request("v1/outcomes/stats");
}

export async function submitStewardWriteBack(outcomeId: string, payload: StewardWriteBackPayload): Promise<StewardWriteBackResponse> {
  if (isExplicitMockMode()) {
    const lesson = structuredClone(MOCK_OUTCOMES.out_mock_01.proposed_lesson);
    lesson.statement_ja = payload.statement_ja; lesson.statement_en = payload.statement_en;
    lesson.status = payload.approved ? "active" : "rejected";
    return { status: payload.approved ? "written_back" : "rejected", lesson, superseded_lesson_ids: [], kb_chunks_indexed: payload.approved ? 2 : 0, memory_id: "mem_mock_wb_01" };
  }
  return request(`v1/outcomes/${encodeURIComponent(outcomeId)}/write-back`, { method: "POST", body: JSON.stringify(payload) });
}

export async function kbStatus(): Promise<Record<string, unknown>> {
  if (isExplicitMockMode()) return { tenant_id: "tenant_demo_mock", total_documents: 0, total_chunks: 0, chunking_strategy: "parent_child", provenance: { mode: "mock_demo" } };
  return request("v1/kb/status");
}
export async function kbDocuments(): Promise<{ documents: KBDocument[] }> {
  if (isExplicitMockMode()) return { documents: [] };
  return request("v1/kb/documents");
}
export async function kbIngest(payload: Record<string, unknown>): Promise<Record<string, unknown>> {
  if (isExplicitMockMode()) return { status: "mock_demo" };
  return request("v1/kb/documents", { method: "POST", body: JSON.stringify(payload) });
}
export async function kbDelete(documentId: string): Promise<Record<string, unknown>> {
  if (isExplicitMockMode()) return { status: "mock_demo" };
  return request(`v1/kb/documents/${encodeURIComponent(documentId)}`, { method: "DELETE" });
}
export async function kbSearch(payload: Record<string, unknown>): Promise<{ hits: KBSearchHit[]; provenance?: Record<string, unknown> }> {
  if (isExplicitMockMode()) return { hits: [], provenance: { mode: "mock_demo" } };
  return request("v1/kb/search", { method: "POST", body: JSON.stringify(payload) });
}
export async function kbEntities(): Promise<{ entities: KBEntity[]; relations: Array<Record<string, unknown>> }> {
  if (isExplicitMockMode()) return { entities: [], relations: [] };
  return request("v1/kb/entities");
}
export async function guardrailEvents(decisionId?: string): Promise<{ items: GuardrailEvent[] }> {
  if (isExplicitMockMode()) return { items: [] };
  return request(`v1/guardrail-events${decisionId ? `?decision_id=${encodeURIComponent(decisionId)}` : ""}`);
}
export async function memoryItems(): Promise<{ memory_mode: string; items: Array<Record<string, unknown>> }> {
  if (isExplicitMockMode()) return { memory_mode: "mock_demo", items: [] };
  return request("v1/memory");
}
export async function metricsOps(): Promise<Record<string, unknown>> {
  if (isExplicitMockMode()) return { ops: {}, memory_mode: "mock_demo" };
  return request("v1/metrics/ops");
}
export async function metricsQuality(): Promise<Record<string, unknown>> {
  if (isExplicitMockMode()) return { guardrail_events_by_layer: {}, reviewed_outcomes: 0 };
  return request("v1/metrics/quality");
}
export async function metricsSummary(): Promise<Record<string, unknown>> {
  if (isExplicitMockMode()) return { summary: {} };
  return request("v1/metrics/summary?group_by=stage");
}
export async function toolsCatalogue(): Promise<ToolsCatalogue> {
  if (isExplicitMockMode()) return { tenant_id: "tenant_demo_mock", server_count: 0, tool_count: 0, servers: [], tools: [] };
  return request("v1/tools");
}
export async function evalReports(): Promise<{ report_count: number; labels?: Record<string, string>; summary?: Array<Record<string, unknown>>; reports: Array<Record<string, unknown>> }> {
  if (isExplicitMockMode()) return { report_count: 0, summary: [], reports: [] };
  return request("v1/evals");
}
