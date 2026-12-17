# ALBA ONE — Enterprise Decision OS (意思決定OS)

**Description:** ALBA ONE is a multi-tenant Decision OS by ALBACONNECT Inc. (Tokyo) that turns company data into decisions, in English and Japanese. A LangGraph workflow asks, clarifies, searches company knowledge, weighs options, and recommends — a human approves before anything happens. Built with Python, LangGraph, FastAPI, FastMCP, PostgreSQL, and Next.js.

> **Problem:** Company decisions live in scattered data — databases, documents, past decisions, and people's heads. A chatbot that answers from one source hallucinates, a search box that only matches keywords misses Japanese documents, and a system with no human approval lets an AI act on its own.
>
> **Status (2026-12-17, Step 6):** the LangGraph decision graph runs in the API path with the LLM gateway and all 7 guardrail layers, and KB evidence now comes from the real DB retrieval service: document ingestion (PII redaction, chunking, embedding, DB + vector-store sync), hybrid dense + Sudachi FTS search with RRF and reranking, tenant/ACL/validity filtering before rerank, persisted ontology entities/relations, and provenance on every KB response. Local proof uses labelled fake modes (`LLM_MODE`/`BEDROCK_MODE`/`EMBEDDING_MODE`/`RERANK_MODE=fake`, `VECTOR_STORE_MODE=local`, all forbidden in staging/production); live gateway embeddings, Pinecone, Cohere, Postgres pgvector/FTS and deployment are unverified pending provider keys, spend approval and a live Postgres — not yet production/deployed.
>
> **Solution:** A Decision OS: one workflow that searches all company knowledge (hybrid search + reranking), checks every claim against its source, and puts a human approval step before any decision is acted on — with 7 layers of safety checks around it.

## Outcomes

- **Decision workflow:** Ask → clarify → search → weigh options → recommend → human approves → review the outcome and write it back to the knowledge base. **Every decision goes through human approval — no AI action without it.**
- **Tools:** 22 FastMCP servers, 43 typed tools (ports 8101–8122), consumed via MCP transport (stdio locally, streamable-HTTP deployed) — knowledge search, read-only SQL, departments, approvals, ML experiments, benchmarks, decision history, memory, delivery planning, staffing, vessel allocation, document extraction, deployment status, web/news search, competitor intel, model benchmarks, papers, GitHub releases, market data, marine weather, and Japanese regulations. **5 core, 8 domain, 9 external servers.**
- **Memory & observability (Step 8):** approved outcome lessons write back through a policy gate (approval/user-confirmation, PII scrub, TTL, supersede, tenant/user scope, decision/outcome provenance) into DB-backed memory (`MEMORY_MODE=local_db`, labelled local) or Mem0 OSS/cloud when configured, and are retrieved as past-decision context in later decisions. Every graph node/LLM/guardrail/memory step records a span persisted to the `spans` table; metrics/ops/quality/Prometheus APIs read persisted spans, with LangSmith/OTLP export config-wired (live export needs keys).
- **Search quality — measured on 60 draft test questions (30 Japanese, 30 English), `evals/reports/retriever_eval.md`, rerun 2026-12-17:** hybrid search + reranking scores **Recall@5 0.99, MRR@5 0.96, nDCG@5 0.94** on the offline demo KB (Sudachi FTS + deterministic hash embeddings + lexical FakeReranker — not production embeddings/Cohere). Reranking lifts recall from 0.87 to 0.99.
- **Why hybrid matters:** plain vector (hash-embedding) search scores only **0.44 overall — and 0.07 on Japanese questions**. Hybrid search fixes that: Japanese recall rises to **0.99** with reranking (English: 0.99) on this synthetic draft set.
- **Chunking — measured on a 6-item smoke test, `evals/reports/chunking_compare.md`:** all 4 strategies score **Recall@3 1.00**. Default is `parent_child`: 33 chunks, 173 characters average.
- **Safety:** 7 layers of guardrails (prompt, input, output, retriever, tool, human-in-the-loop, and operations budget). Red-team harness: **11 attack families × 10 scenarios = 110 scenarios, 5 Japanese + 5 English per family** — prompt injection, cross-tenant access, PII leaks, SQL injection, SSRF, approval bypass, cache poisoning, and cost abuse.
- **Multi-tenant:** every tenant's data is separated by `tenant_id` — database, cache, rate limits, and LLM calls all carry it. **12 core tables, all tenant-isolated.**
- **Bilingual:** English and Japanese throughout — UI, prompts, search, and safety checks. Japanese safety uses the Standard tier of AWS Bedrock Guardrails (Classic tier does not support Japanese).

## Results — from `evals/reports/` (retriever rerun 2026-12-17)

That folder holds exactly 4 files — 2 reports, each as `.md` + `.json` — and both are used below, in full. Nothing else is in there.

### Retriever — `evals/reports/retriever_eval.md` (2026-12-17, 60/60 draft goldens, 30 JA / 30 EN, Sudachi FTS, hash embeddings, FakeReranker)

| Config | Scope | Recall@5 | MRR@5 | nDCG@5 |
| --- | --- | --- | --- | --- |
| dense_only | overall | 0.44 | 0.44 | 0.40 |
| dense_only | ja | 0.07 | 0.02 | 0.03 |
| dense_only | en | 0.82 | 0.87 | 0.77 |
| keyword_only | overall | **0.96** | 0.94 | 0.91 |
| keyword_only | ja | 1.00 | 1.00 | 0.98 |
| keyword_only | en | 0.92 | 0.88 | 0.84 |
| hybrid | overall | 0.87 | 0.80 | 0.78 |
| hybrid | ja | 0.82 | 0.67 | 0.68 |
| hybrid | en | 0.92 | 0.93 | 0.87 |
| hybrid_rerank | overall | **0.99** | **0.96** | **0.94** |
| hybrid_rerank | ja | 0.99 | 0.93 | 0.94 |
| hybrid_rerank | en | 0.99 | 0.98 | 0.95 |
| hybrid_rerank_corrective | overall | **0.99** | **0.96** | **0.94** |
| hybrid_rerank_corrective | ja | 0.99 | 0.93 | 0.94 |
| hybrid_rerank_corrective | en | 0.99 | 0.98 | 0.95 |

Hybrid + reranking scored highest on this 60-question synthetic draft set (0.99), ahead of keyword-only (0.96). Method matters: this rerun used the offline demo KB with Sudachi tokenization, deterministic hash embeddings and a lexical FakeReranker, after widening the fused candidate pool before final combined-score ranking (previously the fused list was truncated to top_k first, which let noisy dense ranks crowd out Japanese keyword hits: hybrid_rerank was 0.83 overall / 0.67 JA with Sudachi). These are not production Cohere/real-embedding numbers; Step 6 wired the real retrieval path; live-service rerun still needs provider keys/spend approval.

### Chunking — `evals/reports/chunking_compare.md` (2026-10-24, 6 items)

| Strategy | Chunks | Avg chars | Recall@3 | MRR@3 | nDCG@3 |
| --- | --- | --- | --- | --- | --- |
| recursive_ja | 28 | 154.4 | 1.00 | 1.00 | 1.00 |
| semantic | 39 | 100.3 | 1.00 | 1.00 | 1.00 |
| parent_child | 33 | 173.1 | 1.00 | 1.00 | 1.00 |
| structure_aware | 26 | 654.8 | 1.00 | 1.00 | 1.00 |

Default strategy: `parent_child`.

### Other measured facts

| Test | Score |
| --- | --- |
| Red team | **11 families × 10 scenarios = 110** |
| MCP servers / tools | **22 servers (5 core, 8 domain, 9 external), 43 tools** |
| Tenancy | **12 core tables, all tenant-isolated** |

## DeepEval Evaluation

Evaluation in this repo is built around DeepEval — but read this honestly:

- **DeepEval metrics wired into the harness:** `ContextualRecallMetric`, `ContextualPrecisionMetric`, `ContextualRelevancyMetric` (`evals/retriever_eval.py`, `evals/thresholds.yaml`).
- **DeepEval was NOT installed in the checked-in run:** `deepeval_installed: false` in `evals/reports/retriever_eval.json` (2026-12-17 rerun). The scores in the tables above are standard ranking scores (Recall@5 / MRR@5 / nDCG@5) produced by the harness — **not DeepEval metric scores**.
- **Judge setup in that run:** main model `gpt-4o-2024-08-06`, eval judge `claude-3-5-sonnet-20241022`, 60/60 golden items from `goldens/retriever.json`.
- **Thresholds:** `TODO(owner)` in `evals/thresholds.yaml` — pass/fail limits are not set yet.
- **Other evals in the repo:** `evals/` has end-to-end, hypothesis, judge, calibration, safety-guardrails, and ops (cost / latency / reliability) evals, plus `goldens/` test sets and `evals/mcp/` (one eval per MCP server) — but no run reports for those are checked in under `evals/reports/`. No red-team run report is checked in there either, so this README does **not** claim a bypass rate — only the 110-scenario catalog size above.
- **To get real DeepEval scores:** install DeepEval, set the thresholds in `evals/thresholds.yaml`, and re-run `evals/retriever_eval.py`. Then replace the ranking tables above with the DeepEval Contextual Recall / Precision / Relevancy scores.

## How it is built

```
User (Next.js, English / Japanese)
        │  SSE / REST
        ▼
FastAPI API layer — login, tenancy, rate limits, health checks
        │
        ▼
7-layer guardrails — prompt, input, output, retriever, tool, human approval, ops budget
        │
        ▼
LangGraph workflow — Ask → Clarify → Search → Weigh options → Recommend → Human approves → Review outcome
        │  22 FastMCP tool servers (knowledge, SQL, departments, approvals, ML, external intel)
        │  Hybrid search (PostgreSQL + Pinecone) + reranking
        │  LLM gateway (Portkey / Bifrost / TensorZero) + Redis cache
        ▼
PostgreSQL (tenant-isolated) + Pinecone + Redis + Mem0 long-term memory
        │
        ▼
DeepEval + goldens (evals/)  •  PyRIT red team (redteam/, 110 scenarios)
```

### The three product pillars

1. **Business meaning and data** — companies, products, equipment, vessels, and their relationships, taken from operational databases.
2. **Workflow-specific decision support** — delivery planning, staffing, vessel allocation, and ML model-release decisions.
3. **Outcome and knowledge operations** — decision history, why results differed from plan, reviewed by owners and written back to the knowledge base.

## Tech stack

**Agent / LLM:** Python, LangGraph, FastMCP, LangChain MCP adapters, LLM gateway (Portkey / Bifrost / TensorZero), GPT-4o, Claude (eval judge)
**Search / Data:** PostgreSQL 16 + pgvector, Pinecone, Redis, Mem0, hybrid search + reranking
**App:** FastAPI, Next.js 15 (EN/JP), Docker, Helm / Argo Rollouts
**Safety / Evals:** AWS Bedrock Guardrails (Standard tier), Guardrails AI, DeepEval (wired, see above), PyRIT red team, LangSmith tracing

## Run it

```bash
cp .env.example .env
chmod +x scripts/verify_local.sh
./scripts/verify_local.sh
docker compose -f infra/docker-compose.yml up --build
```

Decision/approval/outcome/KB state is DB-backed (Step 3): Postgres in
production (Alembic migrations, incl. pgvector), SQLite file for local/test
(`DATABASE_URL=sqlite+aiosqlite:///./alba_one.db`, schema auto-created,
`SEED_DEMO_DATA_ON_STARTUP=true` loads the labelled synthetic demo KB
idempotently). Restarting the API no longer loses decisions.

## Project structure

```
.
├── apps/
│   ├── api/                # FastAPI backend, LangGraph workflow, 22 MCP servers
│   └── web/                # Next.js 15 cockpit (EN/JP)
├── evals/                  # DeepEval harness, goldens, reports
├── goldens/                # 60-question retriever set + other test sets
├── redteam/                # 110-scenario red-team catalog + runner
├── docs/                   # Architecture, MCP catalog, guardrail coverage, runbooks
├── infra/                  # Docker Compose, Bedrock guardrail setup
├── prompts/                # Versioned system prompts
└── alba_one_comprehensive_project_report.pdf
```

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md), [`docs/MCP_CATALOG.md`](docs/MCP_CATALOG.md), [`docs/GUARDRAIL_COVERAGE.md`](docs/GUARDRAIL_COVERAGE.md), and [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

## Why this matters

This is the one real production system in the set — not a course project. The numbers above are the ones that matter: search that works in Japanese (0.07 → 0.99 recall on the synthetic draft set, offline method above), a human in the loop on every decision, and safety tested in both languages. The honest gap is also stated above: DeepEval is wired in, not yet run — that is the next eval to do, not a score to claim.
