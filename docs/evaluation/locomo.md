# Official LoCoMo evaluation

Use the published [LoCoMo corpus](https://github.com/snap-research/locomo/tree/3eb6f2c585f5e1699204e3c3bdf7adc5c28cb376/data). The audit used its pinned `locomo10.json` with SHA-256 `79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4`. It contains 10 samples, 5,882 dialogue turns and 1,986 questions. The scripts use a local file.

```text
python scripts/eval_adapters.py --adapter locomo-official --input locomo10.json --out questions.jsonl --history-out history.jsonl --answers-out answers.jsonl --report-out corpus.json
python scripts/eval_locomo.py --input locomo10.json --out run.json --top-k 5
```

The adapter assigns stable IDs to turns and questions. Each sample has its own namespace. History contains dialogue text, speakers, session dates and available textual image captions. The evaluator uses zmem's strict JSONL importer to populate a disposable store and checks that every turn survives under its original ID and scope. It passes only question text and namespace to scoped lexical recall. The JSON report records the ranked turn IDs without publishing answer keys.

Optional `--responses` accepts JSONL rows with the question `id` and a recorded `answer`. Use JSON `null` for an explicit abstention. A question without a response row contributes to retrieval scores only. Category 5 measures correct abstentions and false answers separately. Categories 1–4 use exact match after Unicode NFKC normalization, case folding and whitespace collapse. The resulting answer and abstention measures use a different protocol from the upstream LoCoMo scoring code.

The report distinguishes any evidence, all resolvable evidence and the entire labeled evidence set within the top K. A missing reference disqualifies the question from the complete-evidence denominator. Recall's safety filter still applies. The report counts omissions per query, which can count the same turn on multiple queries. The retrieval mode is `lexical+entity` because recall fuses FTS and entity matches in this configuration.

Use `--max-items` to limit evaluated questions. History and its counts still cover the full input. Add `--baseline earlier-run.json` to compare the same corpus, question IDs, scoring policy and retrieval configuration. Each paired metric lists both beneficial and harmful changes. The evaluator requires an unused output path unless `--force` is given.

## Experimental multi-hop recall

Set `ZMEM_MULTI_HOP_EVIDENCE=1` to try clause-aware recall for questions with two or three explicit parts. Recall looks for candidates that cover each part and uses the existing ranker for the remaining slots. The experiment is disabled by default. A question with a single part, an ambiguous split, or too few result slots uses the regular path. Namespace, recency, safety, and injection budget checks still apply.

A leading phrase such as “For instrument NS-41, …” can anchor each clause to the same identifier. The identifier alone does not count as evidence of either clause.

```text
python scripts/eval_locomo.py --input locomo10.json --out comparison.json --compare-multihop --top-k 5 --token-budget 512 --model-dir /path/to/preinstalled/minilm
```

The comparison runs lexical retrieval, installed hybrid retrieval, a control with the same clause candidate work as the selector, and the selector itself. Each run uses a separate disposable store. The report measures evidence at the scored-candidate, top-K, and passive for-injection delivery stages, using the production gate and token-budget admission result. It records paired changes by question category, candidate work, and p50/p95 timing for passive retrieval through gate and budget admission; these timings exclude indexing and the active candidate/top-K pass.

Pass a local `--model-dir` containing the MiniLM model and tokenizer to measure hybrid against real artifacts. The hybrid arm's embedding profile can be selected explicitly with `--embedding-profile`; without a profile and `--model-dir`, the arm defaults to the registered artifact-free `fake` profile so a hermetic comparison still executes a distinct second identity. Local artifact-backed profiles require `--model-dir` (the report records why hybrid is unavailable when requested assets or vector coverage are missing); the `managed` profile selects through provider configuration (`ZMEM_PROVIDER_CONFIG`) and needs no local directory. `--rerank` and `--embedding-profile` require `--compare-multihop`, and an unknown profile name is rejected before any arm runs. `--rerank` applies only to the hybrid arm and runs in shadow mode: the rendered final set is scored through the configured managed reranker as a separate `reranked` outcome (partial reranker coverage is reported, not silently merged). When no managed reranker is configured the arm reports `rerank_status: "not-run"` (reason `no-managed-reranker`) instead of falling back to the local scorer. An arm that ran on the `fake` profile carries `semantic: false`, because its vectors are placeholders, and its results are not comparable with earlier runs that reported hybrid as unavailable without `--model-dir`. Comparison mode scores retrieval only. Use the single-run `--responses` option to score recorded answers and abstentions for that run.

When an armed rerank query renders fewer than two rows, it is covered with
reason `trivial` and keeps the rendered order. An entirely trivial arm
reports `executed` with zero scored rows and a null executed reranker
identity. The latency definition includes scorer time only for arms that
attempted scoring.
