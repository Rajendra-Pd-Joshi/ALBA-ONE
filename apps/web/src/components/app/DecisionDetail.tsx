"use client";
import React, { useEffect, useMemo, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { clarifyDecision, fetchDecision, guardrailEvents, isExplicitMockMode, submitApprovalDecision, submitOutcome } from "@/lib/api/api";
import { subscribeToDecisionEvents, type SSEConnectionState } from "@/lib/api/sse";
import type { ApprovalAction, DecisionRecord, DecisionSSEEvent, SessionInfo } from "@/lib/api/types";
import { ComparisonTable } from "@/components/decision/ComparisonTable";
import { Badge, btnCls, btnGhostCls, Card, Empty, ErrorBox, hasPerm, inputCls, Json, Loading } from "./common";

export function DecisionDetail({ decisionId, session, onChanged }: { decisionId: string; session: SessionInfo | null; onChanged?: () => void }) {
  const t = useTranslations("app");
  const locale = useLocale() as "en" | "ja";
  const [record, setRecord] = useState<DecisionRecord | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [clarifyText, setClarifyText] = useState("");
  const [rationale, setRationale] = useState("");
  const [conditionsText, setConditionsText] = useState("");
  const [questionsText, setQuestionsText] = useState("");
  const [sseState, setSseState] = useState<SSEConnectionState | "off">("off");
  const [events, setEvents] = useState<DecisionSSEEvent[]>([]);
  const [guardrails, setGuardrails] = useState<Array<Record<string, unknown>>>([]);
  const [kpis, setKpis] = useState("{}");
  const [variance, setVariance] = useState("");
  const [labels, setLabels] = useState<Record<string, string>>({});

  const load = async () => {
    try { setRecord(await fetchDecision(decisionId)); setError(null); }
    catch (e) { setError(e); }
    try { setGuardrails((await guardrailEvents(decisionId)).items as Array<Record<string, unknown>>); } catch { /* guardrails optional */ }
  };
  useEffect(() => { void load(); /* eslint-disable-next-line */ }, [decisionId]);

  useEffect(() => {
    if (isExplicitMockMode()) return;
    const off = subscribeToDecisionEvents({
      decisionId,
      onEvent: (ev) => setEvents((prev) => [...prev.slice(-49), ev]),
      onPollSnapshot: (snap) => setRecord(snap),
      onStateChange: setSseState,
    });
    return off;
  }, [decisionId]);

  const rec = record?.recommendation;
  const canApprove = hasPerm(session, "decisions:approve");
  const canReview = hasPerm(session, "outcomes:review");
  const awaiting = record?.state === "awaiting_approval";
  const clarifying = record?.state === "clarifying";

  const act = async (action: ApprovalAction) => {
    if (!record || !rec) return;
    setBusy(true); setError(null); setNotice("");
    try {
      const conditions = conditionsText.split("\n").filter(Boolean).map((line) => {
        const [description = "", owner = "", due_date = "", verification_method = ""] = line.split("|").map((s) => s.trim());
        return { description, owner, due_date, verification_method };
      });
      const questions = questionsText.split("\n").map((s) => s.trim()).filter(Boolean);
      await submitApprovalDecision(record.decision_id, {
        action, rationale, conditions, questions,
        recommendation_id: rec.recommendation_id,
        recommendation_hash: rec.recommendation_hash,
        expected_version: rec.version,
      }, `web-${record.decision_id}-${action}-${rec.version}-${Date.now()}`);
      setNotice(t("approvalRecorded"));
      await load(); onChanged?.();
    } catch (e) { setError(e); } finally { setBusy(false); }
  };

  const submitClarify = async () => {
    setBusy(true); setError(null);
    try { setRecord(await clarifyDecision(decisionId, clarifyText)); setClarifyText(""); onChanged?.(); }
    catch (e) { setError(e); } finally { setBusy(false); }
  };

  const submitOutcomeForm = async () => {
    if (!record) return;
    setBusy(true); setError(null);
    try {
      const actual = JSON.parse(kpis || "{}") as Record<string, number>;
      const hypothesis_outcomes: Record<string, { label: string; rationale: string }> = {};
      for (const h of record.hypotheses) hypothesis_outcomes[h.hypothesis_id] = { label: labels[h.hypothesis_id] ?? "inconclusive", rationale: variance };
      await submitOutcome(record.decision_id, { actual_kpis: actual, hypothesis_outcomes, variance_reason: variance });
      setNotice(t("outcomeSaved")); await load(); onChanged?.();
    } catch (e) { setError(e); } finally { setBusy(false); }
  };

  const evidence = useMemo(() => (record?.hypotheses ?? []).flatMap((h) => h.citations ?? []), [record]);
  if (!record && !error) return <Loading />;
  if (!record) return <ErrorBox error={error} />;

  return (
    <div className="space-y-5" data-testid="decision-detail">
      <ErrorBox error={error} />
      {notice && <p role="status" className="rounded-lg border border-success bg-success-bg p-3 text-sm text-success">✓ {notice}</p>}
      <Card title={t("decisionDetail")}>
        <div className="flex flex-wrap gap-2">
          <Badge tone="primary">{record.state}</Badge>
          <Badge>{record.workflow}</Badge>
          <Badge>{record.decision_id}</Badge>
          {record.llm_mode && <Badge tone="tertiary">LLM: {record.llm_mode}</Badge>}
          <Badge tone="secondary">SSE: {sseState}</Badge>
        </div>
        <div className="mt-4 flex justify-end">
          <p className="max-w-[85%] rounded-xl bg-bubble px-4 py-3 text-base leading-relaxed text-ink">{record.question}</p>
        </div>
        <p className="mt-1 text-xs text-muted">{t("tenant")}: {record.tenant_id} · {t("user")}: {record.requester_id} · v{record.version}</p>
        {events.length > 0 && (
          <details className="mt-4 rounded-lg border border-line bg-hoverbg px-4 py-3" open={sseState === "connected"}>
            <summary className="cursor-pointer text-sm font-semibold text-ink">
              {t("steps")} · {t("liveEvents")} ({events.length}) · SSE: {sseState}
            </summary>
            <ul className="mt-2 space-y-1.5 font-mono text-xs text-muted">
              {events.map((e) => <li key={e.event_id}>✓ {e.event_type} · {"state" in e ? e.state : ""} · {e.timestamp}</li>)}
            </ul>
          </details>
        )}
      </Card>

      {clarifying && (
        <Card title={t("clarification")}>
          <ul className="mb-3 list-disc pl-5 text-sm">{(record.clarification_questions ?? []).map((q, i) => <li key={i}>{q}</li>)}</ul>
          <label className="text-sm font-semibold" htmlFor="clarify-answer">{t("clarify")}</label>
          <textarea id="clarify-answer" className={inputCls} rows={3} value={clarifyText} onChange={(e) => setClarifyText(e.target.value)} placeholder={t("clarifyHint")} />
          <button className={`${btnCls} mt-3`} disabled={busy || !clarifyText.trim()} onClick={submitClarify}>{t("submit")}</button>
        </Card>
      )}

      {rec && (
        <Card title={t("recommendation")}>
          <div className="flex flex-wrap gap-2">
            <Badge tone="tertiary">{t("verdict")}: {rec.verdict}</Badge>
            <Badge>{rec.leading_option_id ?? "-"}</Badge>
          </div>
          <p className="mt-3 text-sm leading-relaxed">{rec.rationale}</p>
          {(rec.gates_applied ?? []).length > 0 && (
            <div className="mt-3 rounded-lg border border-error bg-error-bg p-3">
              <h3 className="text-sm font-bold text-error">{t("gates")}</h3>
              <ul className="mt-1 list-disc pl-5 text-sm">{rec.gates_applied.map((g) => <li key={g}>{g}</li>)}</ul>
            </div>
          )}
          {(rec.risks ?? []).length > 0 && <><h3 className="mt-3 text-sm font-bold">{t("risks")}</h3><ul className="list-disc pl-5 text-sm text-muted">{rec.risks.map((r, i) => <li key={i}>{r}</li>)}</ul></>}
          {rec.comparison_table && <div className="mt-4 overflow-x-auto"><ComparisonTable table={rec.comparison_table} lang={locale} onSelectEvidence={() => undefined} /></div>}
        </Card>
      )}

      <Card title={t("hypotheses")}>
        {record.hypotheses.length === 0 ? <Empty /> : (
          <div className="space-y-4">
            {record.hypotheses.map((h) => (
              <article key={h.hypothesis_id} className="rounded-lg border border-line bg-card p-4 shadow-card">
                <div className="flex flex-wrap gap-2">
                  <Badge tone="secondary">{h.hypothesis_id}</Badge>
                  {h.is_baseline && <Badge>{t("baseline")}</Badge>}
                  <Badge>{h.stance}</Badge>
                  <Badge>{t("confidence")}: {h.confidence_score}</Badge>
                </div>
                <h3 className="mt-2 font-semibold">{h.option_label}</h3>
                <p className="mt-1 text-sm">{h.statement}</p>
                <p className="mt-1 text-sm text-muted">{h.rationale}</p>
                {(h.acknowledged_gaps ?? []).length > 0 && <><h4 className="mt-2 text-sm font-bold">{t("gaps")}</h4><ul className="list-disc pl-5 text-xs text-muted">{h.acknowledged_gaps.map((g, i) => <li key={i}>{g}</li>)}</ul></>}
                {(h.citations ?? []).length > 0 && (
                  <><h4 className="mt-2 text-sm font-bold">{t("citations")}</h4>
                  <ul className="space-y-1 text-xs">{h.citations.map((c) => (
                    <li key={c.evidence_id}><Badge tone="secondary">{c.evidence_id}</Badge> {c.source_type} · {c.source_id} {c.locator ? `· ${c.locator}` : ""} {c.resolved_value !== undefined ? `· ${JSON.stringify(c.resolved_value)}` : ""}</li>
                  ))}</ul></>
                )}
              </article>
            ))}
          </div>
        )}
        {evidence.length > 0 && <p className="mt-3 text-xs text-muted">{t("evidence")}: {evidence.length}</p>}
      </Card>

      {(record.memory_context ?? []).length > 0 && (
        <Card title={t("memoryContext")}>
          <ul className="space-y-2 text-sm">{(record.memory_context ?? []).map((m, i) => (
            <li key={i} className="rounded-lg border border-line bg-card p-3">
              <p>{m.text ?? m.content ?? ""}</p>
              <p className="mt-1 font-mono text-xs text-muted">{t("provenance")}: {m.provider ?? ""} · {m.source_decision_id ?? ""} · {m.source_outcome_id ?? ""}</p>
            </li>))}</ul>
        </Card>
      )}

      {awaiting && (
        <Card title={t("approvals")}>
          {!canApprove && <p className="mb-3 text-sm text-error">{t("forbidden")}</p>}
          <label className="text-sm font-semibold" htmlFor="rationale">{t("rationale")}</label>
          <textarea id="rationale" className={inputCls} rows={3} value={rationale} onChange={(e) => setRationale(e.target.value)} placeholder={t("rationaleHint")} />
          <label className="mt-3 block text-sm font-semibold" htmlFor="conditions">{t("conditions")}</label>
          <textarea id="conditions" className={inputCls} rows={2} value={conditionsText} onChange={(e) => setConditionsText(e.target.value)} />
          <label className="mt-3 block text-sm font-semibold" htmlFor="questions">{t("evidenceQuestions")}</label>
          <textarea id="questions" className={inputCls} rows={2} value={questionsText} onChange={(e) => setQuestionsText(e.target.value)} />
          <p className="mt-2 text-xs text-muted">{t("editNote")}</p>
          <div className="mt-4 flex flex-wrap gap-2">
            <button className={btnCls} disabled={busy || !canApprove || !rationale.trim()} onClick={() => act("approve")}>{t("approve")}</button>
            <button className={btnGhostCls} disabled={busy || !canApprove || !rationale.trim() || !conditionsText.trim()} onClick={() => act("approve_with_conditions")}>{t("approveConditions")}</button>
            <button className={btnGhostCls} disabled={busy || !canApprove || !rationale.trim()} onClick={() => act("reject")}>{t("reject")}</button>
            <button className={btnGhostCls} disabled={busy || !canApprove || !questionsText.trim()} onClick={() => act("request_more_evidence")}>{t("requestEvidence")}</button>
          </div>
        </Card>
      )}

      {(record.state === "approved" || record.state === "approved_with_conditions" || record.state === "outcome_pending") && (
        <Card title={t("outcome")}>
          <p className="mb-3 text-sm text-muted">{t("outcomeHint")}</p>
          {!canReview && <p className="mb-3 text-sm text-error">{t("forbidden")}</p>}
          <label className="text-sm font-semibold" htmlFor="kpis">{t("actualKpis")}</label>
          <textarea id="kpis" className={`${inputCls} font-mono`} rows={2} value={kpis} onChange={(e) => setKpis(e.target.value)} />
          {record.hypotheses.map((h) => (
            <div key={h.hypothesis_id} className="mt-3 flex flex-wrap items-center gap-3">
              <label className="text-sm" htmlFor={`label-${h.hypothesis_id}`}>{h.hypothesis_id}: {t("hypothesisOutcome")}</label>
              <select id={`label-${h.hypothesis_id}`} className="rounded-md border border-line-strong bg-card px-2.5 py-1.5 text-sm text-ink" value={labels[h.hypothesis_id] ?? "inconclusive"} onChange={(e) => setLabels({ ...labels, [h.hypothesis_id]: e.target.value })}>
                <option value="confirmed">{t("confirmed")}</option>
                <option value="refuted">{t("refuted")}</option>
                <option value="inconclusive">{t("inconclusive")}</option>
              </select>
            </div>
          ))}
          <label className="mt-3 block text-sm font-semibold" htmlFor="variance">{t("variance")}</label>
          <textarea id="variance" className={inputCls} rows={2} value={variance} onChange={(e) => setVariance(e.target.value)} />
          <button className={`${btnCls} mt-3`} disabled={busy || !canReview} onClick={submitOutcomeForm}>{t("submitOutcome")}</button>
        </Card>
      )}

      <Card title={t("guardrailEvents")}>
        {guardrails.length === 0 ? <Empty /> : (
          <ul className="space-y-1 font-mono text-xs">{guardrails.slice(0, 50).map((g, i) => (
            <li key={i}>{String(g.layer ?? "")} · {String(g.action ?? "")} · {String(g.policy ?? "")}</li>
          ))}</ul>
        )}
        {record.retrieval_provenance && <div className="mt-3"><h3 className="text-sm font-bold">{t("provenance")}</h3><Json value={record.retrieval_provenance} /></div>}
      </Card>
    </div>
  );
}
