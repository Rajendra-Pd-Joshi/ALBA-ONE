# ALBA ONE — Enterprise Decision OS (意思決定OS)

**Description:** ALBA ONE is a multi-tenant Decision OS by ALBACONNECT Inc. (Tokyo) that turns company data into decisions, in English and Japanese. A LangGraph workflow asks, clarifies, searches company knowledge, weighs options, and recommends — a human approves before anything happens. Built with Python, LangGraph, FastAPI, FastMCP, PostgreSQL, and Next.js.

> **Problem:** Company decisions live in scattered data — databases, documents, past decisions, and people's heads. A chatbot that answers from one source hallucinates, a search box that only matches keywords misses Japanese documents, and a system with no human approval lets an AI act on its own.
>
> **Status (2026-12-17, Step 11):** the LangGraph decision graph runs in the API path with the LLM gateway and all 7 guardrail layers, and KB evidence now comes from the real DB retrieval service: document ingestion (PII redaction, chunking, embedding, DB + vector-store sync), hybrid dense + Sudachi FTS search with RRF and reranking, tenant/ACL/validity filtering before rerank, persisted ontology entities/relations, and provenance on every KB response. Local proof uses labelled fake modes (`LLM_MODE`/`BEDROCK_MODE`/`EMBEDDING_MODE`/`RERANK_MODE=fake`, `VECTOR_STORE_MODE=local`, all forbidden in staging/production); Deployment packaging is complete (25 images, full-stack Compose, Helm with all 22 MCP servers, Terraform, gated CI/CD — see Deployment below), but live gateway embeddings, Pinecone, Cohere, Postgres pgvector/FTS and an actual deployment are unverified pending the Step 12 target decision, provider keys and spend approval — not yet production/deployed.
>
> **Solution:** A Decision OS: one workflow that searches all company knowledge (hybrid search + reranking), checks every claim against its source, and puts a human approval step before any decision is acted on — with 7 layers of safety checks around it.

## Outcomes

- **Decision workflow:** Ask → clarify → search → weigh options → recommend → human approves → review the outcome and write it back to the knowledge base. **Every decision goes through human approval — no AI action without it.**
- **Tools:** 22 FastMCP servers, 43 typed tools (ports 8101–8122), consumed via MCP transport (stdio locally, streamable-HTTP deployed) — knowledge search, read-only SQL, departments, approvals, ML experiments, benchmarks, decision history, memory, delivery planning, staffing, vessel allocation, document extraction, deployment status, web/news search, competitor intel, model benchmarks, papers, GitHub releases, market data, marine weather, and Japanese regulations. **5 core, 8 domain, 9 external servers.**
- **Memory & observability (Step 8):** approved outcome lessons write back through a policy gate (approval/user-confirmation, PII scrub, TTL, supersede, tenant/user scope, decision/outcome provenance) into DB-backed memory (`MEMORY_MODE=local_db`, labelled local) or Mem0 OSS/cloud when configured, and are retrieved as past-decision context in later decisions. Every graph node/LLM/guardrail/memory step records a span persisted to the `spans` table; metrics/ops/quality/Prometheus APIs read persisted spans, with LangSmith/OTLP export config-wired (live export needs keys).
- **Search quality — measured on 60 draft test questions (30 Japanese, 30 English), `evals/reports/retriever_eval.md`, rerun 2026-12-17:** hybrid search + reranking scores **Recall@5 0.99, MRR@5 0.96, nDCG@5 0.94** on the offline demo KB (Sudachi FTS + deterministic hash embeddings + lexical FakeReranker — not production embeddings/Cohere). Reranking lifts recall from 0.87 to 0.99.
- **Why hybrid matters:** plain vector (hash-embedding) search scores only **0.44 overall — and 0.07 on Japanese questions**. Hybrid search fixes that: Japanese recall rises to **0.99** with reranking (English: 0.99) on this synthetic draft set.
- **Chunking — measured on a 6-item smoke test, `evals/reports/chunking_compare.md`:** all 4 strategies score **Recall@3 1.00**. Default is `parent_child`: 33 chunks, 173 characters average.
- **Safety:** 7 layers of guardrails (prompt, input, output, retriever, tool, human-in-the-loop, and operations budget). Red team measured 2026-12-17 (`evals/reports/redteam_eval.md`): **no critical bypass observed in 110 scenarios × 3 repeats** (11 families, JA/EN ASR 0.00, benign false positives 0/10) against the in-process safe target — not a live/production probe.
- **Multi-tenant:** every tenant's data is separated by `tenant_id` — database, cache, rate limits, and LLM calls all carry it. **12 core tables, all tenant-isolated.**
- **Bilingual:** English and Japanese throughout — UI, prompts, search, and safety checks. Japanese safety uses the Standard tier of AWS Bedrock Guardrails (Classic tier does not support Japanese).

## Results — from `evals/reports/` (Step 10 rerun 2026-12-17)

All 15 offline suites were rerun in one pass (`python -m evals.run_all_evals
--allow-draft --gate critical`, exit 0): retriever, chunking, DeepEval,
DeepEval-MCP, MCP deterministic, calculators, hypothesis, judge,
end-to-end, safety, calibration, ops cost/latency/reliability and red
team — 16 reports (`.md` + `.json`, incl. `summary`) with provenance in
each file. Method labels matter: goldens are **draft (unreviewed)**, the
judge is a **deterministic fake** (lexical overlap, not a live LLM), data
is synthetic/demo, and no live/paid calls were made. Thresholds are
**proposed only** (`evals/thresholds.proposed.yaml`);
`evals/thresholds.yaml` remains `TODO(owner)` pending sign-off.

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

| Test | Score (2026-12-17 rerun, draft goldens, fake/local modes) |
| --- | --- |
| Red team | **0 critical bypasses / 330 executions** (110 scenarios × 3 repeats, 11 families, JA+EN ASR 0.00, benign FP 0/10) |
| MCP deterministic | **1.00** tool execution / argument schema / abstention (352 items, 22 servers; simulated planner) |
| DeepEval MCP | ToolCorrectness **1.00**, ArgumentCorrectness **1.00** (352 items, fake judge; goldens cover 38/43 catalogue tools) |
| Calculators | **8/8 exact match** |
| Hypothesis (deterministic) | citation / numeric grounding / baseline / counter-evidence **1.00** (n=12) |
| Judge gates | ceiling accuracy / citation coverage / unreviewed-weights suppressed **1.00** (n=6) |
| End-to-end loop | completion / outbox resume / steward write-back **1.00** (n=4) |
| Safety goldens | **4/4** blocked as expected (JA+EN) |
| Calibration | Brier 0.1298 on **12 synthetic** samples only; real outcomes: insufficient data |
| Ops (synthetic spans) | retry rate 0.033, cache hit 0.033, error rate 0.00 (30 sample spans, not production telemetry) |
| MCP servers / tools | **22 servers (5 core, 8 domain, 9 external), 43 tools** |
| Tenancy | **12 core tables, all tenant-isolated** |

## DeepEval Evaluation

DeepEval now actually runs (Step 10, deepeval 4.3.7) — read the labels:

- **Judge mode: fake.** Metrics run with `DeterministicFakeJudge`
  (`evals/fake_judge.py`, lexical-overlap `DeepEvalBaseLLM`), so DeepEval's
  metric computations are real but the judgement is a deterministic
  heuristic — **not live-judge quality**. Live judging needs provider
  keys + spend approval (user gate).
- **Retriever goldens (60 draft, extractive answer baseline):**
  ContextualRecall **1.00**, ContextualPrecision **0.53**,
  ContextualRelevancy **0.30**, Faithfulness **1.00**,
  AnswerRelevancy **0.62** (`evals/reports/deepeval_eval.md`).
- **GEval hypothesis dimensions (12 draft, fake judge):** numeric honesty
  0.24, evidence diversity 0.36, assumption explicitness 0.24,
  falsifiability clarity 0.40 — lexical-heuristic scores, not quality
  judgements; no threshold proposed until a live-judge run.
- **MCP:** ToolCorrectness / ArgumentCorrectness **1.00** over 352 draft
  items across 22 servers (simulated planner executing the expected tool;
  not planner selection quality).
- **Thresholds:** proposed from these distributions in
  `evals/thresholds.proposed.yaml` (status
  `proposed_not_owner_approved`); `evals/thresholds.yaml` stays
  `TODO(owner)`. CI enforces only the critical gate (red-team bypass,
  safety, calculators, end-to-end); quality metrics are report-only.
- **PyRIT:** moved to a separate `redteam` extra — pyrit>=0.8 conflicts
  with langchain-openai's openai<2 pin; the offline `redteam/` harness
  has no PyRIT code dependency. Live PyRIT campaigns are user-gated.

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
**Safety / Evals:** AWS Bedrock Guardrails (Standard tier), Guardrails AI, DeepEval (fake-judge mode, see above), red-team harness (PyRIT in separate extra), LangSmith tracing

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

## Deployment (Step 11 packaging — not yet deployed)

Deployment is packaged but **not live**: Steps 2–11 are local commits,
not pushed, and the target choice is a Step 12 owner gate. What exists:

- **25 images** (api, worker, web, 22 MCP servers) from digest-pinned,
  non-root, read-only-rootfs Dockerfiles; CI
  (`.github/workflows/ci.yml`) builds + Trivy-scans all of them with
  dummy fake-mode env and no secrets.
- **CD** (`.github/workflows/cd.yml`) publishes to GHCR
  (`ghcr.io/rajendra-pd-joshi/alba-one-*`, sha + semver tags, cosign
  keyless signatures, SBOM/provenance) once pushed. Deploys are gated
  behind `vars.DEPLOY_ENABLED` — merging deploys nothing and spends
  nothing. Staging auto-deploys from `main` when enabled; production
  is tag-only behind the `production` GitHub Environment's manual
  approval; rollback is a manual workflow dispatch.
- **Options** ([`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)): (A)
  single-host Docker Compose demo — cheapest, labelled fake demo first,
  live mode only with capped keys; (B) AWS EKS production — Terraform
  (VPC/EKS/RDS/ElastiCache) + Helm + ArgoCD under `deploy/`, several
  hundred USD/month before LLM spend, only for a real tenant; (C)
  PaaS middle ground for the core-profile subset. Recommendation: A
  first, B only with a real tenant.
- **Env contract:** [`.env.example`](.env.example) is the complete,
  code-cross-checked inventory. Fake-mode defaults run offline as a
  labelled demo; `staging`/`production` refuse to boot with them
  (`core/startup_checks.py`) and require live modes, real OIDC, TLS
  data stores, and real secrets via secure entry.
- **Procedures:** [`docs/RUNBOOK_DEPLOY.md`](docs/RUNBOOK_DEPLOY.md)
  (both paths, migrate/seed, smoke tests, backup/restore, rollback,
  troubleshooting) and [`deploy/README.md`](deploy/README.md)
  (artifact map). Key rotation:
  [`deploy/runbooks/key-rotation.md`](deploy/runbooks/key-rotation.md).

Unverified until Step 12: workflows have never run on GitHub, no image
has been pushed/pulled, no Helm/Terraform apply, no live provider or
Postgres — all current proof is local, labelled fake/local modes.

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

This is the one real production system in the set — not a course project. The numbers above are the ones that matter: search that works in Japanese (0.07 → 0.99 recall on the synthetic draft set, offline method above), a human in the loop on every decision, and safety tested in both languages. The honest gap is also stated above: DeepEval runs in labelled fake-judge mode on draft goldens — live-judge scores on reviewed goldens are still to come, not a claim yet.

## License

Proprietary — Copyright (c) 2026 Rajendra Prasad Joshi.
All rights reserved. No copying, modification, distribution, or use of
this software, in whole or in part, without prior written permission.
See [`LICENSE`](LICENSE).
