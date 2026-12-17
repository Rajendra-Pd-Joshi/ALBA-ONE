"use client";
import React, { useEffect, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import {
  createDecision, evalReports, guardrailEvents, isExplicitMockMode, kbDelete, kbDocuments, kbEntities,
  kbIngest, kbSearch, kbStatus, listDecisions, listOutcomes, memoryItems, metricsOps, metricsQuality,
  metricsSummary, outcomeStats, submitStewardWriteBack, toolsCatalogue,
} from "@/lib/api/api";
import type { KBEntity, LanguageCode } from "@/lib/api/types";
import { DecisionDetail } from "./DecisionDetail";
import { IconMic, IconPaperclip, IconSend } from "./icons";
import { Badge, btnCls, btnGhostCls, Card, Empty, ErrorBox, hasPerm, inputCls, Loading, RoleNote, SignInGate, useAsync, useSession } from "./common";
import { CountTable, DefinitionGrid, GuardrailEventsView, StructuredData } from "./structured";
import { asRecord, isRecord } from "@/lib/structured-data";

function Shell({ title, hint, children, narrow = false }: { title: string; hint?: string; children: React.ReactNode; narrow?: boolean }) {
  return (
    <div className={`mx-auto space-y-5 px-4 py-8 sm:px-6 lg:px-10 lg:py-10 ${narrow ? "max-w-chat" : "max-w-wide"}`}>
      <div>
        <h1 className="font-display text-2xl font-semibold tracking-tight text-ink sm:text-3xl">{title}</h1>
        {hint && <p className="mt-2 max-w-3xl text-sm leading-relaxed text-muted">{hint}</p>}
      </div>
      {children}
    </div>
  );
}

export function WorkspaceClient() {
  const t = useTranslations("app");
  const locale = useLocale() as LanguageCode;
  const { session } = useSession();
  const [selected, setSelected] = useState<string>("");
  const [question, setQuestion] = useState("");
  const [workflow, setWorkflow] = useState("delivery_planning");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const list = useAsync(() => (session?.authenticated ? listDecisions() : Promise.resolve({ tenant_id: "", items: [] })), [session?.authenticated]);
  useEffect(() => {
    const id = new URLSearchParams(window.location.search).get("decision");
    if (id) setSelected(id);
  }, []);
  const canCreate = hasPerm(session, "decisions:create");
  const create = async () => {
    setBusy(true); setError(null);
    try {
      const rec = await createDecision({ query: question, workflow_domain: workflow, language: locale });
      setSelected(rec.decision_id); setQuestion(""); await list.reload();
    } catch (e) { setError(e); } finally { setBusy(false); }
  };
  return (
    <Shell title={t("workspace")} hint={t("createHint")} narrow>
      <SignInGate session={session} />
      {session?.authenticated && (
        <>
          <ErrorBox error={error ?? list.error} />
          <section id="new-decision" aria-label={t("createDecision")} className="rounded-xl border border-line-strong bg-card p-3 shadow-composer">
            {!canCreate && (
              <div className="mb-2">
                <RoleNote id="composer-role-note" testId="composer-role-note">
                  {t("composerReadOnly", { role: session.role ?? "" })}
                </RoleNote>
              </div>
            )}
            <label className="sr-only" htmlFor="question">{t("question")}</label>
            <textarea id="question" rows={3} value={question} onChange={(e) => setQuestion(e.target.value)}
              placeholder={t("askPlaceholder")} disabled={!canCreate}
              aria-describedby={!canCreate ? "composer-role-note" : undefined}
              className="w-full resize-none bg-transparent px-2 py-1.5 text-base leading-relaxed text-ink outline-none placeholder:text-faint disabled:cursor-not-allowed disabled:opacity-60" />
            <div className="flex flex-wrap items-center gap-2 px-1 pt-1">
              <button type="button" disabled title={t("attachUnavailable")} aria-label={t("attachUnavailable")}
                className="flex h-9 w-9 items-center justify-center rounded-full text-muted opacity-50">
                <IconPaperclip className="h-5 w-5" />
              </button>
              <label className="sr-only" htmlFor="workflow">{t("workflow")}</label>
              <select id="workflow" value={workflow} onChange={(e) => setWorkflow(e.target.value)} disabled={!canCreate}
                className="min-h-9 max-w-[220px] rounded-full border border-line bg-hoverbg px-3 py-1.5 text-sm font-medium text-ink disabled:cursor-not-allowed disabled:opacity-60">
                <option value="delivery_planning">{t("workflowDelivery")}</option>
                <option value="cold_chain_route_selection">{t("workflowRouteSelection")}</option>
                <option value="vessel_allocation">{t("workflowVessel")}</option>
                <option value="staffing">{t("workflowStaffing")}</option>
                <option value="model_release">{t("workflowModel")}</option>
                <option value="default">{t("workflowDefault")}</option>
              </select>
              <span className="flex-1" />
              <button type="button" disabled title={t("voiceUnavailable")} aria-label={t("voiceUnavailable")}
                className="flex h-9 w-9 items-center justify-center rounded-full text-muted opacity-50">
                <IconMic className="h-5 w-5" />
              </button>
              <button type="button" aria-label={t("createDecision")} title={t("createDecision")}
                disabled={busy || !canCreate || !question.trim()} onClick={create}
                className="flex h-10 w-10 items-center justify-center rounded-full bg-primarybg text-primarytext hover:bg-primaryhover disabled:opacity-40">
                <IconSend className="h-5 w-5" />
              </button>
            </div>
          </section>
          <div className="flex flex-wrap gap-2">
            {canCreate && ([[t("suggestionDelivery"), "delivery_planning"], [t("suggestionRouteSelection"), "cold_chain_route_selection"], [t("suggestionVessel"), "vessel_allocation"], [t("suggestionStaffing"), "staffing"]] as const).map(([label, wf]) => (
              <button key={wf} type="button" onClick={() => { setQuestion(label); setWorkflow(wf); }}
                className="rounded-full border border-line bg-card px-3.5 py-2 text-sm text-muted shadow-card hover:bg-hoverbg hover:text-ink">{label}</button>
            ))}
          </div>
          <Card title={t("history")}>
            {list.loading ? <Loading /> : !list.data?.items.length ? <Empty text={t("noDecisions")} /> : (
              <ul className="divide-y divide-line">
                {list.data.items.map((d) => (
                  <li key={d.decision_id} className="flex flex-wrap items-center gap-3 rounded-md px-2 py-3 hover:bg-hoverbg">
                    <Badge tone="primary">{d.state}</Badge>
                    <button className="text-left text-sm font-semibold text-brand underline-offset-4 hover:underline" onClick={() => setSelected(d.decision_id)}>{d.question}</button>
                    <span className="font-mono text-xs text-muted">{d.decision_id} · {d.workflow}</span>
                  </li>
                ))}
              </ul>
            )}
          </Card>
          {selected && <DecisionDetail decisionId={selected} session={session} onChanged={() => void list.reload()} />}
        </>
      )}
    </Shell>
  );
}

export function ApprovalsClient() {
  const t = useTranslations("app");
  const { session } = useSession();
  const [selected, setSelected] = useState("");
  const list = useAsync(() => (session?.authenticated ? listDecisions() : Promise.resolve({ tenant_id: "", items: [] })), [session?.authenticated]);
  const pending = (list.data?.items ?? []).filter((d) => d.state === "awaiting_approval" || d.state === "clarifying");
  return (
    <Shell title={t("approvals")} hint={t("approvalsHint")}>
      <SignInGate session={session} />
      {session?.authenticated && <>
        <ErrorBox error={list.error} />
        <Card title={t("pendingApprovals")}>
          {list.loading ? <Loading /> : pending.length === 0 ? <Empty /> : (
            <ul className="divide-y divide-line">{pending.map((d) => (
              <li key={d.decision_id} className="flex flex-wrap items-center gap-3 rounded-md px-2 py-3 hover:bg-hoverbg">
                <Badge tone="alert">{d.state}</Badge>
                <button className="text-left text-sm font-semibold text-brand underline-offset-4 hover:underline" onClick={() => setSelected(d.decision_id)}>{d.question}</button>
                <span className="font-mono text-xs text-muted">{d.requester_id}</span>
              </li>))}</ul>
          )}
        </Card>
        {selected && <DecisionDetail decisionId={selected} session={session} onChanged={() => void list.reload()} />}
      </>}
    </Shell>
  );
}

/** KB status as stat tiles + counted table + provenance grid (no raw JSON). */
function KbStatusView({ data }: { data: Record<string, unknown> | null }) {
  const t = useTranslations("app");
  if (!data || Object.keys(data).length === 0) return <Empty />;
  const provenance = asRecord(data.provenance);
  const tile = (label: string, value: unknown) => (
    <div className="rounded-lg border border-line bg-card p-4">
      <div className="text-xs font-semibold uppercase tracking-wide text-muted">{label}</div>
      <div className="mt-1 font-display text-2xl font-bold tabular-nums">
        {value === undefined || value === null ? "—" : String(value)}
      </div>
    </div>
  );
  return (
    <div className="space-y-5" data-testid="kb-status">
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        {tile(t("totalDocuments"), data.total_documents)}
        {tile(t("totalChunks"), data.total_chunks)}
        {tile(t("chunkingStrategy"), data.chunking_strategy)}
        {tile(t("storage"), data.storage)}
      </div>
      {isRecord(data.chunks_by_entity_type) && Object.keys(data.chunks_by_entity_type).length > 0 && (
        <div>
          <h3 className="mb-2 text-sm font-semibold">{t("chunksByEntityType")}</h3>
          <CountTable value={data.chunks_by_entity_type} nameLabel={t("entityType")} />
        </div>
      )}
      {Object.keys(provenance).length > 0 && (
        <div>
          <h3 className="mb-2 text-sm font-semibold">{t("provenance")}</h3>
          <DefinitionGrid value={provenance} />
        </div>
      )}
      <DefinitionGrid value={data}
        omit={["total_documents", "total_chunks", "chunking_strategy", "storage", "chunks_by_entity_type", "provenance"]} />
    </div>
  );
}

/** One ontology entity as a structured detail panel (no raw JSON). */
function OntologyEntityDetail({ entity, locale }: { entity: KBEntity; locale: LanguageCode }) {
  const t = useTranslations("app");
  const label = locale === "ja" ? entity.label_ja || entity.entity_type : entity.label_en || entity.entity_type;
  return (
    <div className="rounded-lg border border-line bg-hoverbg/50 p-4" data-testid="ontology-entity-detail">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="font-display text-base font-semibold">{label}</h3>
        <Badge>{entity.entity_type}</Badge>
        <Badge tone={entity.is_synthetic ? "tertiary" : "secondary"}>
          {entity.is_synthetic ? t("synthetic") : t("realData")}
        </Badge>
      </div>
      <div className="mt-3">
        <DefinitionGrid
          value={{
            [t("source")]: entity.source_table || entity.source_view,
            [t("primaryKey")]: entity.primary_key,
            [t("authorityRole")]: entity.authority_role,
          }} />
      </div>
      {(entity.attributes ?? []).length > 0 && (
        <div className="mt-3">
          <h4 className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-muted">{t("attributes")}</h4>
          <span className="flex flex-wrap gap-1.5">
            {entity.attributes!.map((a) => <Badge key={a}>{a}</Badge>)}
          </span>
        </div>
      )}
      {(entity.acl_tags ?? []).length > 0 && (
        <div className="mt-3">
          <h4 className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-muted">{t("aclTags")}</h4>
          <span className="flex flex-wrap gap-1.5">
            {entity.acl_tags!.map((a) => <Badge key={a}>{a}</Badge>)}
          </span>
        </div>
      )}
      {entity.decision_fields && Object.keys(entity.decision_fields).length > 0 && (
        <div className="mt-3"><StructuredData value={entity.decision_fields} /></div>
      )}
    </div>
  );
}

/** Ontology relations as a structured list: from → to, description, join. */
function OntologyRelationsView({ relations, locale }: {
  relations: Array<Record<string, unknown>>;
  locale: LanguageCode;
}) {
  const t = useTranslations("app");
  if (relations.length === 0) return null;
  return (
    <div className="mt-5" data-testid="ontology-relations">
      <h3 className="mb-2 text-sm font-semibold">{t("relations")} ({relations.length})</h3>
      <ul className="divide-y divide-line">
        {relations.map((r, i) => {
          const description = locale === "ja"
            ? String(r.description_ja ?? r.description_en ?? "")
            : String(r.description_en ?? r.description_ja ?? "");
          return (
            <li key={String(r.name ?? i)} className="py-3 text-sm">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono font-semibold">{String(r.name ?? "")}</span>
                <Badge tone={r.is_synthetic ? "tertiary" : "secondary"}>
                  {r.is_synthetic ? t("synthetic") : t("realData")}
                </Badge>
              </div>
              <p className="mt-1 font-mono text-xs text-muted">
                {String(r.from_entity ?? "")} <span aria-hidden="true">→</span> {String(r.to_entity ?? "")}
              </p>
              {description && <p className="mt-1 leading-relaxed text-ink">{description}</p>}
              {Boolean(r.join_condition) && (
                <p className="mt-1 break-all font-mono text-xs text-muted">
                  {t("joinCondition")}: {String(r.join_condition)}
                </p>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

export function KnowledgeClient() {
  const t = useTranslations("app");
  const locale = useLocale() as LanguageCode;
  const { session } = useSession();
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState("hybrid");
  const [hits, setHits] = useState<Array<Record<string, unknown>> | null>(null);
  const [title, setTitle] = useState("");
  const [text, setText] = useState("");
  const [entityType, setEntityType] = useState("company");
  const [selectedEntity, setSelectedEntity] = useState<KBEntity | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState("");
  const status = useAsync(() => (session?.authenticated ? kbStatus() : Promise.resolve({})), [session?.authenticated]);
  const docs = useAsync(() => (session?.authenticated ? kbDocuments() : Promise.resolve({ documents: [] })), [session?.authenticated]);
  const entities = useAsync(() => (session?.authenticated ? kbEntities() : Promise.resolve({ entities: [], relations: [] })), [session?.authenticated]);
  const canWrite = hasPerm(session, "kb:write");
  const search = async () => {
    setError(null);
    try { const r = await kbSearch({ query, lang: locale, mode }); setHits(r.hits as Array<Record<string, unknown>>); }
    catch (e) { setError(e); }
  };
  const ingest = async () => {
    setError(null);
    try {
      await kbIngest({ title, text, lang: locale, entity_type: entityType, is_synthetic: false });
      setNotice(t("ingested")); setTitle(""); setText(""); await docs.reload(); await status.reload();
    } catch (e) { setError(e); }
  };
  const remove = async (id: string) => {
    setError(null);
    try { await kbDelete(id); setNotice(t("deleted")); await docs.reload(); await status.reload(); }
    catch (e) { setError(e); }
  };
  return (
    <Shell title={t("knowledge")} hint={t("kbHint")}>
      <SignInGate session={session} />
      {session?.authenticated && <>
        <ErrorBox error={error ?? status.error ?? docs.error ?? entities.error} />
        {notice && <p role="status" className="rounded-lg border border-success bg-success-bg p-3 text-sm text-success">✓ {notice}</p>}
        <Card title={t("kbStatus")}>{status.loading ? <Loading /> : <KbStatusView data={status.data} />}</Card>
        <Card title={t("search")}>
          <label className="text-sm font-semibold" htmlFor="kb-query">{t("searchQuery")}</label>
          <input id="kb-query" className={inputCls} value={query} onChange={(e) => setQuery(e.target.value)} />
          <label className="mt-3 block text-sm font-semibold" htmlFor="kb-mode">{t("mode")}</label>
          <select id="kb-mode" className={`${inputCls} max-w-xs`} value={mode} onChange={(e) => setMode(e.target.value)}>
            <option value="hybrid">hybrid</option><option value="dense_only">dense_only</option><option value="keyword_only">keyword_only</option>
          </select>
          <button className={`${btnCls} mt-4`} disabled={!query.trim()} onClick={search}>{t("search")}</button>
          {hits && <div className="mt-4"><h3 className="font-bold">{t("searchResults")}: {hits.length}</h3>
            {hits.length === 0 ? <Empty /> : <ul className="mt-2 space-y-3">{hits.map((h, i) => (
              <li key={i} className="rounded-lg border border-line bg-card p-3 text-sm shadow-card">
                <div className="flex flex-wrap gap-2"><Badge tone="secondary">{String(h.chunk_id ?? "")}</Badge>
                <Badge>{h.is_synthetic ? t("synthetic") : t("realData")}</Badge>
                <Badge>{t("score")}: {String(h.score ?? "")}</Badge></div>
                <p className="mt-2">{String(h.text ?? "")}</p>
                <p className="mt-1 font-mono text-xs text-muted">{t("provenance")}: {String(h.document_id ?? "")} · {String(h.source_table ?? "")} · {(h.acl_tags as string[] | undefined)?.join(", ")}</p>
              </li>))}</ul>}
          </div>}
        </Card>
        <Card title={t("ingest")}>
          {!canWrite && <div className="mb-3"><RoleNote testId="ingest-role-note">{t("ingestReadOnly", { role: session.role ?? "" })}</RoleNote></div>}
          <label className="text-sm font-semibold" htmlFor="doc-title">{t("title")}</label>
          <input id="doc-title" className={inputCls} value={title} disabled={!canWrite} onChange={(e) => setTitle(e.target.value)} />
          <label className="mt-3 block text-sm font-semibold" htmlFor="doc-entity">{t("entityType")}</label>
          <input id="doc-entity" className={`${inputCls} max-w-xs`} value={entityType} disabled={!canWrite} onChange={(e) => setEntityType(e.target.value)} />
          <label className="mt-3 block text-sm font-semibold" htmlFor="doc-text">{t("text")}</label>
          <textarea id="doc-text" className={inputCls} rows={5} value={text} disabled={!canWrite} onChange={(e) => setText(e.target.value)} />
          <button className={`${btnCls} mt-4`} disabled={!canWrite || !title.trim() || !text.trim()} onClick={ingest}>{t("ingest")}</button>
        </Card>
        <Card title={t("documents")}>
          {docs.loading ? <Loading /> : !docs.data?.documents.length ? <Empty /> : (
            <ul className="divide-y divide-line">{docs.data.documents.slice(0, 100).map((d) => (
              <li key={d.document_id} className="flex flex-wrap items-center gap-3 py-2 text-sm">
                <Badge>{d.is_synthetic ? t("synthetic") : t("realData")}</Badge>
                <span className="font-semibold">{d.title}</span>
                <span className="font-mono text-xs text-muted">{d.entity_type} · {d.lang} · {d.embedding_mode ?? ""}</span>
                {canWrite && <button className={btnGhostCls} onClick={() => remove(d.document_id)}>{t("delete")}</button>}
              </li>))}</ul>
          )}
        </Card>
        <Card title={t("entities")} testId="ontology">
          {entities.loading ? <Loading /> : <>
            {!entities.data?.entities.length ? <Empty /> : (
              <ul className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">{entities.data.entities.map((e) => {
                const label = locale === "ja" ? e.label_ja || e.entity_type : e.label_en || e.entity_type;
                const selected = selectedEntity?.entity_type === e.entity_type;
                return (
                  <li key={e.entity_type}>
                    <button type="button" aria-pressed={selected}
                      onClick={() => setSelectedEntity(selected ? null : e)}
                      className={`w-full rounded-lg border p-3 text-left shadow-card hover:bg-hoverbg ${selected ? "border-brand bg-hoverbg" : "border-line bg-card"}`}>
                      <span className="block truncate text-sm font-semibold" title={label}>{label}</span>
                      <span className="mt-1 flex flex-wrap items-center gap-1.5">
                        <Badge>{e.entity_type}</Badge>
                        <Badge tone={e.is_synthetic ? "tertiary" : "secondary"}>
                          {e.is_synthetic ? t("synthetic") : t("realData")}
                        </Badge>
                      </span>
                    </button>
                  </li>
                );
              })}</ul>
            )}
            {selectedEntity && <div className="mt-4"><OntologyEntityDetail entity={selectedEntity} locale={locale} /></div>}
            <OntologyRelationsView relations={entities.data?.relations ?? []} locale={locale} />
          </>}
        </Card>
      </>}
    </Shell>
  );
}

export function OutcomesClient() {
  const t = useTranslations("app");
  const { session } = useSession();
  const [selected, setSelected] = useState("");
  const [lessonJa, setLessonJa] = useState("");
  const [lessonEn, setLessonEn] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState("");
  const list = useAsync(() => (session?.authenticated ? listOutcomes() : Promise.resolve({ tenant_id: "", items: [] })), [session?.authenticated]);
  const stats = useAsync(() => (session?.authenticated ? outcomeStats() : Promise.resolve({})), [session?.authenticated]);
  const memory = useAsync(() => (session?.authenticated ? memoryItems() : Promise.resolve({ memory_mode: "", items: [] })), [session?.authenticated]);
  const outcome = list.data?.items.find((o) => o.outcome_id === selected);
  const canWriteback = hasPerm(session, "kb:writeback");
  const writeBack = async (approved: boolean) => {
    if (!outcome) return;
    setError(null);
    try {
      const r = await submitStewardWriteBack(outcome.outcome_id, {
        statement_ja: lessonJa || outcome.proposed_lesson.statement_ja,
        statement_en: lessonEn || outcome.proposed_lesson.statement_en,
        approved,
      });
      setNotice(r.status === "written_back" ? t("lessonWritten") : t("lessonRejected"));
      await list.reload(); await memory.reload();
    } catch (e) { setError(e); }
  };
  return (
    <Shell title={t("outcomes")} hint={t("outcomesHint")}>
      <SignInGate session={session} />
      {session?.authenticated && <>
        <ErrorBox error={error ?? list.error} />
        {notice && <p role="status" className="rounded-lg border border-success bg-success-bg p-3 text-sm text-success">✓ {notice}</p>}
        <Card title={t("qualitySummary")}>{stats.loading ? <Loading /> : <StructuredData value={stats.data} />}</Card>
        <Card title={t("outcomes")}>
          {list.loading ? <Loading /> : !list.data?.items.length ? <Empty /> : (
            <ul className="divide-y divide-line">{list.data.items.map((o) => (
              <li key={o.outcome_id} className="flex flex-wrap items-center gap-3 py-3 text-sm">
                <Badge tone="primary">{o.proposed_lesson?.status ?? ""}</Badge>
                <button className="font-semibold text-brand underline-offset-4 hover:underline" onClick={() => { setSelected(o.outcome_id); setLessonJa(o.proposed_lesson.statement_ja); setLessonEn(o.proposed_lesson.statement_en); }}>{o.outcome_id}</button>
                <span className="font-mono text-xs text-muted">{o.decision_id} · {o.reviewer_id}</span>
              </li>))}</ul>
          )}
        </Card>
        {outcome && (
          <Card title={t("writeBack")} id="outcome-stage2-heading">
            <h3 id="outcome-stage1-heading" className="font-bold">{t("outcome")}: {outcome.outcome_id}</h3>
            <p className="mt-2 text-sm">{outcome.variance_reason}</p>
            <div className="mt-3"><StructuredData value={{ actual_kpis: outcome.actual_kpis, actual_vs_predicted: outcome.actual_vs_predicted, hypothesis_outcomes: outcome.hypothesis_outcomes }} /></div>
            {!canWriteback && <div className="mt-3"><RoleNote>{t("writeBackReadOnly", { role: session.role ?? "" })}</RoleNote></div>}
            <label className="mt-4 block text-sm font-semibold" htmlFor="lesson-ja">{t("lessonJa")}</label>
            <textarea id="lesson-ja" className={inputCls} rows={3} value={lessonJa} onChange={(e) => setLessonJa(e.target.value)} />
            <label className="mt-3 block text-sm font-semibold" htmlFor="lesson-en">{t("lessonEn")}</label>
            <textarea id="lesson-en" className={inputCls} rows={3} value={lessonEn} onChange={(e) => setLessonEn(e.target.value)} />
            <div className="mt-4 flex gap-2">
              <button className={btnCls} disabled={!canWriteback} onClick={() => writeBack(true)}>{t("approveLesson")}</button>
              <button className={btnGhostCls} disabled={!canWriteback} onClick={() => writeBack(false)}>{t("rejectLesson")}</button>
            </div>
          </Card>
        )}
        <Card title={t("memoryContext")}>
          <p className="mb-2 font-mono text-xs text-muted">{t("mode")}: {memory.data?.memory_mode ?? ""}</p>
          {!memory.data?.items.length ? <Empty /> : <ul className="space-y-2 text-sm">{memory.data.items.map((m, i) => (
            <li key={i} className="rounded-lg border border-line bg-card p-3">
              <p>{String(m.text ?? m.content ?? "")}</p>
              <p className="mt-1 font-mono text-xs text-muted">{t("provenance")}: {String(m.provider ?? "")} · {String(m.source_decision_id ?? "")} · {String(m.source_outcome_id ?? "")}</p>
            </li>))}</ul>}
        </Card>
      </>}
    </Shell>
  );
}

/** Guardrail counts by layer as a layer × action matrix table. */
function GuardrailByLayerView({ value }: { value: unknown }) {
  const t = useTranslations("app");
  const byLayer = asRecord(value);
  const layers = Object.keys(byLayer).sort();
  if (layers.length === 0) return <Empty />;
  const actions = [...new Set(layers.flatMap((l) => Object.keys(asRecord(byLayer[l]))))].sort(
    (a, b) => (a === "pass" ? 1 : 0) - (b === "pass" ? 1 : 0) || a.localeCompare(b),
  );
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[320px] text-sm">
        <thead>
          <tr className="border-b border-line text-left text-xs uppercase tracking-wide text-muted">
            <th scope="col" className="py-2 pr-4 font-semibold">{t("layer")}</th>
            {actions.map((a) => (
              <th key={a} scope="col" className="py-2 pr-4 text-right font-semibold">{a}</th>
            ))}
            <th scope="col" className="py-2 text-right font-semibold">{t("count")}</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-line">
          {layers.map((layer) => {
            const row = asRecord(byLayer[layer]);
            const total = actions.reduce((sum, a) => sum + (typeof row[a] === "number" ? row[a] : 0), 0);
            return (
              <tr key={layer}>
                <td className="py-2 pr-4 font-mono text-xs">{layer}</td>
                {actions.map((a) => (
                  <td key={a} className={`py-2 pr-4 text-right tabular-nums ${a !== "pass" && row[a] ? "font-bold text-warning" : ""}`}>
                    {typeof row[a] === "number" ? row[a] : "—"}
                  </td>
                ))}
                <td className="py-2 text-right font-semibold tabular-nums">{total}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

/** Stage summary groups as a table (stage, calls, latency, tokens, cost…). */
function StageSummaryView({ data }: { data: Record<string, unknown> | null }) {
  const t = useTranslations("app");
  if (!data || Object.keys(data).length === 0) return <Empty />;
  const summary = asRecord(data.summary);
  const groups = asRecord(summary.groups);
  const stages = Object.keys(groups).sort();
  const telemetry = asRecord(data.telemetry_health);
  return (
    <div className="space-y-5" data-testid="stage-summary">
      <DefinitionGrid value={summary} omit={["groups"]} />
      {stages.length === 0 ? <Empty /> : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[640px] text-sm">
            <thead>
              <tr className="border-b border-line text-left text-xs uppercase tracking-wide text-muted">
                {[t("stage"), t("count"), t("latency"), t("cost"), t("errors")].map((h, i) => (
                  <th key={h} scope="col" className={`py-2 pr-4 font-semibold ${i > 0 ? "text-right" : ""}`}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {stages.map((stage) => {
                const g = asRecord(groups[stage]);
                const latency = asRecord(g.latency);
                return (
                  <tr key={stage}>
                    <td className="break-all py-2 pr-4 font-mono text-xs">{stage}</td>
                    <td className="py-2 pr-4 text-right tabular-nums">{String(g.call_count ?? "—")}</td>
                    <td className="py-2 pr-4 text-right tabular-nums">
                      {latency.p95_ms === null || latency.p95_ms === undefined ? "—" : String(latency.p95_ms)}
                    </td>
                    <td className="py-2 pr-4 text-right tabular-nums">{String(g.cost_usd ?? "—")}</td>
                    <td className="py-2 text-right tabular-nums">{String(g.error_count ?? "—")}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {stages.map((stage) => (
        <details key={stage} className="rounded-lg border border-line bg-card px-3 py-2">
          <summary className="cursor-pointer text-sm font-medium">{stage}</summary>
          <div className="mt-3"><StructuredData value={groups[stage]} /></div>
        </details>
      ))}
      {Object.keys(telemetry).length > 0 && (
        <div>
          <h3 className="mb-2 text-sm font-semibold">{t("telemetryHealth")}</h3>
          <CountTable value={telemetry} />
        </div>
      )}
    </div>
  );
}

export function QualityClient() {
  const t = useTranslations("app");
  const locale = useLocale() as LanguageCode;
  const { session } = useSession();
  // Role/permissions come from /me via the session route; sections the role
  // cannot access are hidden entirely instead of showing a 403 notice, and
  // their endpoints are never called.
  const canTools = hasPerm(session, "tools:invoke_readonly");
  const canEvals = hasPerm(session, "evals:run");
  const ops = useAsync(() => (session?.authenticated ? metricsOps() : Promise.resolve({})), [session?.authenticated]);
  const quality = useAsync(() => (session?.authenticated ? metricsQuality() : Promise.resolve({})), [session?.authenticated]);
  const summary = useAsync(() => (session?.authenticated ? metricsSummary() : Promise.resolve({})), [session?.authenticated]);
  const tools = useAsync(() => (session?.authenticated && canTools ? toolsCatalogue() : Promise.resolve(null)), [session?.authenticated, canTools]);
  const evals = useAsync(() => (session?.authenticated && canEvals ? evalReports() : Promise.resolve(null)), [session?.authenticated, canEvals]);
  const events = useAsync(() => (session?.authenticated ? guardrailEvents() : Promise.resolve({ items: [] })), [session?.authenticated]);
  const opsData = asRecord(ops.data);
  const o = asRecord(opsData.ops);
  const latency = asRecord(o.latency);
  const q = asRecord(quality.data);
  const stat = (label: string, value: unknown) => (
    <div className="rounded-lg border border-line bg-card p-4"><div className="text-xs font-semibold uppercase tracking-wide text-muted">{label}</div>
    <div className="mt-1 font-display text-2xl font-bold tabular-nums">{value === undefined || value === null ? "—" : String(value)}</div></div>
  );
  return (
    <Shell title={t("quality")} hint={t("qualityHint")}>
      <SignInGate session={session} />
      {session?.authenticated && <>
        <ErrorBox error={ops.error ?? quality.error} />
        <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
          {stat(t("cost"), o.cost_usd)}{stat(t("latency"), latency.p95_ms)}{stat(t("errorRate"), o.error_rate)}{stat(t("blocked"), q.guardrail_blocked_total)}
          {stat(t("cache"), o.cache_hit_ratio)}{stat(t("outcomesCount"), q.reviewed_outcomes)}{stat(t("lessons"), q.lessons_active)}{stat(t("memoryItems"), q.memory_items)}
        </div>
        <Card title={t("ops")} testId="ops-summary">
          {ops.loading ? <Loading /> : (
            <div className="space-y-5">
              <DefinitionGrid value={opsData} omit={["ops", "telemetry_health"]}
                labels={{ memory_mode: t("memoryMode"), tenant_id: t("tenant") }} />
              <StructuredData value={o} omit={["tenant_id"]} />
              {isRecord(opsData.telemetry_health) && (
                <div>
                  <h3 className="mb-2 text-sm font-semibold">{t("telemetryHealth")}</h3>
                  <CountTable value={opsData.telemetry_health} />
                </div>
              )}
            </div>
          )}
        </Card>
        <Card title={t("qualitySummary")} testId="quality-summary">
          {quality.loading ? <Loading /> : (
            <div className="space-y-5">
              <DefinitionGrid value={q}
                omit={["guardrail_events_by_layer", "memory_by_provider"]}
                labels={{
                  tenant_id: t("tenant"), guardrail_blocked_total: t("blocked"),
                  reviewed_outcomes: t("outcomesCount"), lessons_total: t("lessonsTotal"),
                  lessons_active: t("lessons"), memory_items: t("memoryItems"),
                }} />
              <div>
                <h3 className="mb-2 text-sm font-semibold">{t("qualityByLayer")}</h3>
                <GuardrailByLayerView value={q.guardrail_events_by_layer} />
              </div>
              {isRecord(q.memory_by_provider) && Object.keys(q.memory_by_provider).length > 0 && (
                <div>
                  <h3 className="mb-2 text-sm font-semibold">{t("memoryByProvider")}</h3>
                  <CountTable value={q.memory_by_provider} />
                </div>
              )}
            </div>
          )}
        </Card>
        <Card title={t("guardrailEvents")} testId="guardrail-events">
          {events.loading ? <Loading /> : <GuardrailEventsView items={events.data?.items ?? []} />}
        </Card>
        {canTools && (
          <Card title={t("tools")} testId="tools-catalogue">
            {tools.loading ? <Loading /> : !tools.data ? <Empty text={t("sectionUnavailable")} /> : <>
              <p className="text-sm font-semibold">{tools.data.server_count} {t("servers")} · {tools.data.tool_count} {t("toolsCount")}</p>
              <ul className="mt-3 grid gap-2 md:grid-cols-2">{tools.data.servers.map((s, i) => {
                const purpose = locale === "ja"
                  ? String(s.purpose_ja ?? s.purpose_en ?? "")
                  : String(s.purpose_en ?? s.purpose_ja ?? "");
                return (
                  <li key={i} className="rounded-lg border border-line bg-card p-3 text-sm shadow-card">
                    <span className="font-mono font-semibold">{String(s.name ?? s.server_name ?? "")}</span>
                    <span className="text-muted"> · {String(s.profile ?? "")} · {String(s.port ?? "")}</span>
                    {purpose && <p className="mt-1 leading-relaxed text-muted">{purpose}</p>}
                  </li>
                );
              })}</ul>
              {(tools.data.tools ?? []).length > 0 && (
                <details className="mt-4 rounded-lg border border-line bg-card px-3 py-2">
                  <summary className="cursor-pointer text-sm font-medium">
                    {t("toolsCount")} ({tools.data.tools.length})
                  </summary>
                  <ul className="mt-3 divide-y divide-line">
                    {tools.data.tools.map((tool, i) => (
                      <li key={i} className="flex flex-wrap items-center gap-2 py-2 text-sm">
                        <span className="break-all font-mono text-xs font-semibold">
                          {String(tool.name ?? tool.tool_name ?? "")}
                        </span>
                        {Boolean(tool.server ?? tool.server_name) && (
                          <span className="font-mono text-xs text-muted">{String(tool.server ?? tool.server_name)}</span>
                        )}
                        {Boolean(tool.class ?? tool.tool_class) && (
                          <Badge>{String(tool.class ?? tool.tool_class)}</Badge>
                        )}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </>}
          </Card>
        )}
        {canEvals && (
          <Card title={t("evals")} testId="eval-reports">
            <p className="mb-3 text-sm text-muted">{t("evalsPending")}</p>
            {evals.loading ? <Loading /> : !evals.data ? <Empty text={t("sectionUnavailable")} /> : <>
              <p className="text-sm font-semibold">{t("reportsTotal", { count: evals.data.report_count })}</p>
              {(evals.data.summary ?? []).length === 0 ? <div className="mt-3"><Empty /></div> : (
                <ul className="mt-3 space-y-2">
                  {(evals.data.summary ?? []).map((r, i) => (
                    <li key={i} className="rounded-lg border border-line bg-card p-3 text-sm shadow-card">
                      <span className="font-mono font-semibold">{String(r.suite ?? r.filename ?? "")}</span>
                      <span className="text-muted"> · {String(r.generated_at_utc ?? "")} · git {String(r.git_head ?? "")}</span>
                      {isRecord(r.metrics) && Object.keys(r.metrics).length > 0 && (
                        <div className="mt-2"><StructuredData value={r.metrics} /></div>
                      )}
                      {Boolean(r.statement) && <p className="mt-2 leading-relaxed text-muted">{String(r.statement)}</p>}
                    </li>))}
                </ul>
              )}
            </>}
          </Card>
        )}
        <Card title={t("stageSummary")}>
          {summary.loading ? <Loading /> : <StageSummaryView data={summary.data} />}
        </Card>
      </>}
    </Shell>
  );
}

export function LoginClient({ devAuth, mock }: { devAuth: boolean; mock: boolean }) {
  const t = useTranslations("app");
  const locale = useLocale();
  const [userId, setUserId] = useState("dev-user");
  const [tenantId, setTenantId] = useState("tenant_alba_demo");
  const [role, setRole] = useState("approver");
  const [error, setError] = useState<unknown>(null);
  const devLogin = async () => {
    setError(null);
    const res = await fetch("/api/auth/dev-login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ user_id: userId, tenant_id: tenantId, role, lang: locale }) });
    if (!res.ok) { setError(new Error((await res.json().catch(() => ({}))).detail ?? t("error"))); return; }
    window.location.href = `/${locale}`;
  };
  return (
    <Shell title={t("login")} hint={t("loginHint")} narrow>
      <div className="flex flex-col items-center rounded-xl bg-black px-6 py-10 text-center shadow-card">
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src="/brand/alba-one-logo-white.png" alt="ALBA ONE" width={320} height={68} className="h-auto w-64 max-w-full sm:w-80" />
        <p className="mt-4 text-sm text-white/70">{t("decisionOs")}</p>
      </div>
      <ErrorBox error={error} />
      {mock && <p role="status" className="rounded-lg border border-warning bg-warning-bg p-3 text-sm text-warning">{t("mockDemo")}</p>}
      <Card title={t("oidcSignIn")}>
        <a className={`${btnCls} inline-block`} href={`/api/auth/login?locale=${locale}`}>{t("oidcSignIn")}</a>
      </Card>
      {devAuth && (
        <Card title={t("devSignIn")}>
          <p role="status" className="mb-4 rounded-lg border border-line bg-hoverbg px-3 py-2 text-xs leading-relaxed text-muted">
            <span className="mr-2 inline-flex items-center rounded-full border border-line px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider">DEV AUTH</span>
            {t("devAuth")}
          </p>
          <label className="text-sm font-semibold" htmlFor="dev-user">{t("devUser")}</label>
          <input id="dev-user" className={inputCls} value={userId} onChange={(e) => setUserId(e.target.value)} />
          <label className="mt-3 block text-sm font-semibold" htmlFor="dev-tenant">{t("devTenant")}</label>
          <input id="dev-tenant" className={inputCls} value={tenantId} onChange={(e) => setTenantId(e.target.value)} />
          <label className="mt-3 block text-sm font-semibold" htmlFor="dev-role">{t("role")}</label>
          <select id="dev-role" className={`${inputCls} max-w-xs`} value={role} onChange={(e) => setRole(e.target.value)}>
            {["viewer", "analyst", "knowledge_steward", "approver", "admin"].map((r) => <option key={r} value={r}>{r}</option>)}
          </select>
          <button className={`${btnCls} mt-4`} onClick={devLogin}>{t("devSignIn")}</button>
        </Card>
      )}
      {isExplicitMockMode() && <p className="text-sm text-muted">{t("mockDemo")}</p>}
    </Shell>
  );
}
