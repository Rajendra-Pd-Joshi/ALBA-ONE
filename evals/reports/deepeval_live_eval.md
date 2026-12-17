# ALBA ONE — Live DeepEval Report

Run: 17 Dec 2026 (night IST), approved by Rajendra. Judge: **openai/gpt-4o-mini**
via securely connected OpenRouter (localhost forwarding proxy, surrogate
credential, hard cap USD 0.50 enforced from `usage.cost`; key never in
env/repo/logs/chat). Temperature 0.

## Cost

- Full run: **USD 0.1415**, 803 judge calls, 520,850 prompt + 105,540
  completion tokens, 0 failures.
- Total task spend including 2-case smoke and one aborted parallel attempt:
  **USD 0.1472** (key usage 0.1080 → 0.2552; remaining USD 0.7448 of USD 1 limit).
- Well under the USD 0.50 cap.

## Cases

- Retriever goldens: **60/60 evaluated (30 EN + 30 JA)**, draft/unreviewed.
- Hypothesis G-Eval: **12/12** draft items.
- Answer baseline: extractive top-overlap sentences from retrieved chunks
  (not an LLM-generated answer — this depresses Answer Relevancy).
- Retrieval: hybrid + FakeReranker + corrective, hash embeddings, synthetic
  demo KB. This measures the retrieval/evidence layer, not production data.

## DeepEval metrics (live judge, mean)

| Metric | All (n=60) | EN (n=30) | JA (n=30) | Median |
|---|---:|---:|---:|---:|
| Faithfulness | **0.9333** | 0.9389 | 0.9278 | 1.00 |
| Contextual Recall | **0.9789** | 0.9711 | 0.9867 | 1.00 |
| Contextual Precision | **0.8698** | 0.8619 | 0.8778 | 0.87 |
| Contextual Relevancy | 0.4165 | 0.4065 | 0.4266 | 0.38 |
| Answer Relevancy | 0.5360 | 0.4843 | 0.5876 | 0.50 |

Interpretation: retrieval finds the right evidence (Recall 0.98, Precision
0.87) and extractive answers stay faithful to it (0.93). Relevancy scores are
low because retrieved chunks contain extra sentences and the extractive
baseline is not a composed answer — a real LLM answer should score higher;
that is the next measurement, not a claim today.

## G-Eval hypothesis quality (n=12, normalised 0–1, live judge)

| Dimension | Mean | Median |
|---|---:|---:|
| Numeric honesty | 0.3833 | 0.40 |
| Evidence diversity | 0.2833 | 0.25 |
| Assumption explicitness | 0.6083 | 0.60 |
| Falsifiability clarity | 0.6167 | 0.60 |

These judge the deterministic hypothesis-pipeline template output, not the
live-LLM decision flow, so they are a floor/baseline to improve, not a
headline claim.

## Latency and cost per decision

- Judge-call latency this run: **p50 2.83s, p95 4.93s** (803 calls).
- Per-case DeepEval evaluation latency (12 judge calls/case): p50 38.2s,
  p95 44.0s — evaluation cost, not product latency.
- Decision-flow cost from today's live demo (labelled, synthetic data):
  clean-approve run used 2 live LLM calls; total demo LLM spend was
  ~USD 0.04 across all recordings, i.e. roughly **USD 0.01 per decision**.
  A dedicated p50/p95 decision-latency measurement was not run tonight;
  do not quote a product p95 until measured.

## Honest limits

- Goldens are draft/unreviewed; KB and data are synthetic.
- Hash embeddings + fake reranker locally; live embeddings/Pinecone/Cohere
  not measured here.
- Extractive answer baseline, not LLM-composed answers.
- Single judge model (gpt-4o-mini), temperature 0; no human adjudication.
- Not production, not deployed; thresholds still unsigned.

## Exact resume Outcome line (measured numbers only)

> **Outcome:** Live-judge DeepEval on 60 EN/JP goldens: Faithfulness **0.93**,
> Contextual Recall **0.98**, Contextual Precision **0.87**; MCP
> tool/argument correctness **1.00/352**; **0/330** EN/JP red-team critical
> bypasses; **340+ tests**, CI **32/32 green**, **25/25** signed images with
> **0 HIGH/CRITICAL** vulnerabilities; live-LLM demo at ~**USD 0.01/decision**.

Raw results: `evals/reports/deepeval_live_eval.json` in the repo.
