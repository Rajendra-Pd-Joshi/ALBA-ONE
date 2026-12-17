# ALBA ONE — Real Product p95 Latency Report

Measured 2026-12-17 night. Live LLM: OpenRouter `openai/gpt-4o-mini` (main + judge) via local forwarding proxy with securely connected credential; key never in env/repo/logs/chat. Hard cap USD 0.30; total spend **USD 0.0385** (54 calls incl. 2 proxy smoke calls; 20 verdict decisions USD 0.038486). Key remaining after: USD 0.7049.

## Method

- Real FastAPI app + LangGraph decision flow in-process (TestClient), synthetic seed KB, local SQLite, fake/local embedding+rerank+Bedrock labelled, dev-stub auth.
- 26 decision requests: 14 EN `cold_chain_route_selection`, 6 EN `delivery_planning`, 6 JA `cold_chain_route_selection`.
- 20 reached a verdict; 6 JA requests stopped at `clarifying` interrupt (no verdict, no LLM call) and are reported separately, excluded from verdict-flow percentiles.
- Full-flow latency = wall clock POST /api/v1/decisions -> verdict response. Stage latency = graph-node spans from persisted trace (nested LLM child spans excluded to avoid double counting; hypothesis graph span includes evidence-retry loops: 25 hypothesis LLM calls / 20 decisions).
- Percentiles: linear interpolation. n=20, so p95 is tail-sensitive.

## Results (20 verdict decisions)

| Measure | p50 | p95 | mean | max |
|---|---:|---:|---:|---:|
| Full flow question -> verdict | **12.91 s** | **32.30 s** | 17.20 s | 53.42 s |
| Cold-chain workflow only (n=14) | 11.89 s | 28.30 s | 14.22 s | 31.19 s |
| Delivery planning only (n=6) | 17.27 s | 47.40 s | 24.17 s | 53.42 s |
| Retrieve stage | 124 ms | **379 ms** | 166 ms | 393 ms |
| Hypothesis stage (incl. retries) | 9.16 s | 29.03 s | 13.81 s | 49.78 s |
| Judge stage | 3.03 s | 3.74 s | 3.07 s | 4.14 s |
| Cost per decision | USD 0.00135 | USD 0.00365 | USD 0.00192 | USD 0.00709 |

Verdicts: recommend_approve 11, needs_more_info 6 (all delivery/Article 36), recommend_reject 3. HTTP failures: 0/26.

JA clarifying path (n=6): p50 62 ms, p95 93 ms to clarification interrupt. This is not a verdict latency; JA cold-chain question phrasing triggers clarification before retrieval/LLM — a real product finding to fix, not hide.

## Non-LLM API (local)

| Endpoint | n | p50 | p95 |
|---|---:|---:|---:|
| GET /api/v1/decisions (list) | 40 | 87 ms | 284 ms |
| POST /api/v1/kb/search | 20 | 31 ms | 53 ms |
| POST approve decide | 20 | 140 ms | 226 ms |
| SSE events replay, first byte | 26 | 49 ms | 86 ms |

SSE figure is replay first-byte after completion, not live first-progress during generation.

## Vs targets

- Retrieval p95 379 ms < 500 ms target: **pass**.
- Non-LLM API p95 <= 284 ms < 300 ms target: **pass** (list endpoint closest).
- Full flow p95 32.3 s vs 20-30 s target: **slightly over**; cold-chain workflow p95 28.3 s inside target. Tail is hypothesis retries (evidence loop) + delivery-planning complexity, not retrieval/judge.
- Cost: mean USD 0.0019/decision, p95 USD 0.0037 — well under any sane cap.

## Honest limits

Local single host, in-process client (no network/TLS/browser), SQLite not Postgres, synthetic seed data, fake/local embeddings+rerank, one tenant, sequential requests (no concurrency/load), n=20 verdicts. Not production latency. Re-measure on deployed host with Postgres/pgvector and concurrent load before quoting as production p95.

## Resume Outcome line (measured numbers only)

> Live-judge DeepEval on 60 EN/JP goldens: Faithfulness 0.93, Contextual Recall 0.98, Contextual Precision 0.87; MCP tool/argument correctness 1.00/352; 0/330 EN/JP red-team critical bypasses; decision flow p50 12.9s / p95 32.3s end-to-end over 20 live decisions (retrieval p95 379ms, non-LLM API p95 <=284ms) at mean USD 0.0019/decision; 340+ tests, CI 32/32 green, 25/25 signed images with 0 HIGH/CRITICAL vulnerabilities.

Safer shorter variant if space is tight: "p50 12.9s decision latency (20 live decisions), retrieval p95 379ms, mean USD 0.0019/decision" — do not quote p95 28.3s without naming the cold-chain workflow.
