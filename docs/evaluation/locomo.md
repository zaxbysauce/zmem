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
