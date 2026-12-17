# ALBA ONE — Phase 3 Retriever Evaluation Report

- **Dataset:** `goldens/retriever.json` (60/60 items evaluated; 60 drafts)
- **Main Model:** `gpt-4o-2024-08-06` | **Eval Judge Model:** `claude-3-5-sonnet-20241022`
- **DeepEval Installed:** `False` (metrics: `ContextualRecallMetric`, `ContextualPrecisionMetric`, `ContextualRelevancyMetric`)
- **FTS Tokenizer:** `sudachipy SplitMode.C` | **Embedder:** `DeterministicHashEmbedder (EMBEDDING_MODE=fake)` | **Vector store:** `local` | **Reranker:** `FakeReranker (RERANK_MODE=fake)`
- **Thresholds:** `TODO(owner)` (`evals/thresholds.yaml`)

| Configuration | Scope | Count | Recall@5 | MRR@5 | nDCG@5 |
| :--- | :--- | ---: | ---: | ---: | ---: |
| `dense_only` | `overall` | 60 | 0.4444 | 0.4442 | 0.4010 |
| `dense_only` | `ja` | 30 | 0.0667 | 0.0217 | 0.0302 |
| `dense_only` | `en` | 30 | 0.8222 | 0.8667 | 0.7718 |
| `keyword_only` | `overall` | 60 | 0.9611 | 0.9417 | 0.9123 |
| `keyword_only` | `ja` | 30 | 1.0000 | 1.0000 | 0.9834 |
| `keyword_only` | `en` | 30 | 0.9222 | 0.8833 | 0.8413 |
| `hybrid` | `overall` | 60 | 0.8694 | 0.7992 | 0.7783 |
| `hybrid` | `ja` | 30 | 0.8167 | 0.6706 | 0.6849 |
| `hybrid` | `en` | 30 | 0.9222 | 0.9278 | 0.8718 |
| `hybrid_rerank` | `overall` | 60 | 0.9889 | 0.9556 | 0.9441 |
| `hybrid_rerank` | `ja` | 30 | 0.9889 | 0.9333 | 0.9420 |
| `hybrid_rerank` | `en` | 30 | 0.9889 | 0.9778 | 0.9462 |
| `hybrid_rerank_corrective` | `overall` | 60 | 0.9889 | 0.9556 | 0.9441 |
| `hybrid_rerank_corrective` | `ja` | 30 | 0.9889 | 0.9333 | 0.9420 |
| `hybrid_rerank_corrective` | `en` | 30 | 0.9889 | 0.9778 | 0.9462 |
