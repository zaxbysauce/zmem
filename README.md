# ZMem — Multi-Tier Memory for ZCode + Claude Code + Codex + Hermes

A local-first memory system that gives your agent persistent, cross-session
knowledge — shared box-wide across [ZCode](https://z.ai), Claude Code, Codex,
and [Hermes Agent](https://github.com/NousResearch/hermes-agent) workflows
that can reach the same physical store: always-on core memory,
FTS5-backed lesson recall, and reflection-on-failure. Zero cloud dependency.

## Box-wide shared memory

ZMem is designed to be **one memory brain for the whole box**, not a separate
copy per tool. ZCode and Claude Code point at the same store —
`~/.zmem/store.sqlite` + `~/.zmem/core.md` by default — Codex can use that
same store when the path is inside its writable roots or when a local broker
owns the store on Codex's behalf, and Hermes reads/writes the same store via
its memory-provider adapter (`hermes-plugin/`). A Hermes agent on a **different
machine** reaches the same store over the LAN through the bundled MCP server.
The host adapter (`hooks/zmem-launch.js`)
detects which tool is running and sets a canonical env (`ZMEM_HOST`,
`ZMEM_DATA`, `ZMEM_TIER0`, etc.) so the hook scripts and `store.py` never need
to branch on host. Override the shared store location with the `ZMEM_DATA` env
var (or the CC plugin's `storeDirectory` userConfig setting) if `~/.zmem`
isn't where you want it.

**Fleet topology:** the single-machine default is one canonical store per
machine, but a multi-machine fleet runs ONE authoritative hub with a broker
on every other machine — installers, per-machine principals, `doctor
--fleet`, backup, and the migration runbook live in
[docs/FLEET.md](docs/FLEET.md) (issue #291; the fleet install scripts are
under `scripts/fleet/`).

## What it does

- **Tier 0 — Core:** `core.md` (user-level) is auto-injected into context at
  every session start on both hosts. `<repo>/AGENTS.md` (project-level) is also
  injected on ZCode; on Claude Code, project-level Tier 0 is CC's own
  `CLAUDE.md` instead (see "Project-level memory" below), so `AGENTS.md` is
  skipped there to avoid injecting the same tier twice.
- **Tier 2 — Semantic:** a SQLite store (FTS5 + tombstone supersession) for
  cross-task lessons, facts, conventions, and preferences. Keyword recall with
  a confidence floor — high-precision-first (retrieved-wrong hurts more than
  retrieved-nothing). Optional ONNX embeddings (all-MiniLM-L6-v2) add semantic
  dedup-on-write, hybrid vector recall, and embedding-seeded consolidation;
  without the embedding runtime, recall degrades gracefully to FTS5 (see
  "Embeddings" under Operations notes).
- **Reflection loop:** on session stop, if tool failures were detected and no
  lesson was captured, you're prompted to capture a grounded lesson. Non-blocking.
- **Relevance-based recall:** when you submit a prompt, matching memories are
  injected as context *before* the agent starts working — not just the 3 most
  recent at session start.

### One passive-injection path (issue #158)

Passive injection has one store-owned entry point,
`select_and_budget_for_injection`, and one complete JSON envelope. The store
owns selection, the per-session delivery ledger, pre-tool operation-token
composition, token budgeting, and the canonical untrusted fenced rendering.
The recall hooks, SessionStart, and the Hermes provider are subprocess-only
adapters: they consume the envelope's `rendered` string and do not read
SQLite, sidecars, rings, or render memory rows themselves. The selector's
closed moments are `session_start`, `user_prompt`, `pretool`, `subagent`, and
`precompact`.

The passive `--for-injection --json` lane of `recall` and `recent` accepts
`--session-id`, `--moment`, `--lane`, and repeatable `--ops-token` attribution
flags. On the `pretool` passive lane, `recall` also accepts
`--state-hint dirty|clean` (issue #397: refused with exit 2 unless the
passive shape and `--moment pretool` are present; remote mode refuses
it outright - PR #453 review PRR-fix, the hub read tools carry no hint)
and the delegating
`--delegation-prompt <text>` (issue #253: parked store-side for the child's
SubagentStart; redacted before it touches disk). Issue #428:
`--delegation-agent-id <id>` tags that park and `--consume-agent-id <id>`
(recall/recent/prefetch) lets the child's SubagentStart take exactly its own
tagged prompt; untagged parks (every probed host today) keep the FIFO +
aged-head rule unchanged, and remote mode refuses both flags by name.
`--consume-tasktext`
(issue #339) grants that lane the store-side consume of a parked
delegation. DEFAULT-OFF and CALLER-ASSERTED: any caller may pass it (an
authenticated hub principal can self-grant on the MCP prefetch tool), so
the boundary is convention, not enforcement — the stash is keyed by
session id only. Trusted-fleet assumption; see FLEET.md's disclosed
boundary. An empty query selects recent memories on every moment except
`subagent`, where an empty query first consumes a parked delegation when
this call carries the grant (issue #253); `pretool` is the only moment
that composes the store-side operation ring. Use
`<interpreter> <store.py> delivery-clear --session-id=<id>` for terminal session
cleanup of both the ledger and pending sidecars. Use
`<interpreter> <store.py> ledger-clear --session-id=<id>` for the reusable,
ledger-only PreCompact path; the equals form supports ids beginning with `-`.
Neither command opens SQLite. The former
hook-owned pending and compact-summary sidecars, plus the
UserPromptSubmit operation tail, are intentionally retired; task-text
parking returned in 0.98.0 as a STORE-side bridge (issue #253) — the
delegating prompt rides the pretool store subprocess and is consumed by
the store-owned selector at SubagentStart, never by hook-owned sidecar
code. The MCP server's
passive surface now rides the same selector — see *Query-aware passive
prefetch* below. This selector path remains schema-neutral; schema-v14 evidence
storage is documented below.

- **Live correction capture:** a `capture-correction` hook registered under
  `UserPromptSubmit` (Claude Code, ZCode, and Codex) silently queues mid-session
  user corrections ("no, use X", "don't refactor unrelated code",
  "remember: ...") to a namespace-scoped sidecar file — it never writes the store.
  The next session shows a pending count, and the closeout skill reviews the
  queue and writes only what clears the bar as `--signal user` rows.

Correction capture classifies the user's own words outside closed, single-line
double quotes (straight or curly) and before the first paste marker. Single
quotes, backticks, and unmatched quotes remain ordinary text. Live and history
capture can keep the original message for context. Auto-retain keeps only the
text preceding the paste marker. A self-quoted restatement and a correction
after pasted material are refused. Positive feedback alone cannot authorize a
quoted or pasted correction.

A line-anchored correction opener after a quote must start directly after the
closing quote or on a new line. On the same line, a bare `No ...` such as
`no matter ...` is treated as commentary. Use `No, ...` or start a new line for
a genuine correction. An unanchored signal such as `remember:` can also match
elsewhere in the user's own text.

Signal tiers set how trustworthy a memory is: `test/compile/lint` (high, grounded
in deterministic verification) > `reviewer/user` (medium) > `none` (low, below the
retrieval floor by default). This follows the finding that intrinsic self-correction
(lessons from the agent's own opinion, ungrounded) degrades accuracy.

### Scoped five-tier recall (issue #167)

The ordinary implicit `recall` and `recent` commands resolve the current project,
fleet, and host through the shared scope resolver when no `--namespace` is given;
hostnames are normalized to lowercase for `host:` scope lookup.
Their scoped path reserves independent slots in this order:
`project`, `domain`, `fleet_host`, `cross_project`, `user_global`, with defaults
`5/2/2/2/3`. The programmatic `recall_memory`, `recent_memory`, and
`explain_recall` APIs opt in with a `scopes=` map using those same keys (the
resolver's `agent` key is ignored). `user_global` is included only when
`include_global=True`.

Set `ZMEM_TIER_SLOTS` to exactly five comma-separated ASCII nonnegative integers
in that order to change the caps per call. The scoped cross-project reservation
remains closed until a public admission policy is available. While disabled,
recall and recent skip the unfiltered candidate scan. The legacy
`--include-cross-project` hazard lane remains separate. Fenced scoped rows carry
`[tier=<name>]` prefixes, while the generic tierless renderer uses
`[tier=unknown]` and the legacy `tier=cross` marker keeps its suffix form.
Ordinary plain-text recall/recent output includes the unknown marker too. Passive
injection retains its established tierless wire bytes. Explicit `--namespace`,
search, hook, and injection calls retain their legacy routing and limits — with
one addition (issue #235): on the gated passive moments (`pretool`/`subagent`)
a `user:global` injection candidate whose best measured relevance lane is
below `ZMEM_INJECT_FLOOR_USER_GLOBAL` (default 0.5, `0` disables) is withheld
and its slot returns empty rather than being backfilled; the injection envelope
reports the count as `global_withheld`. Query-less pulls (no measured lanes)
keep the not-measured exemption.
Hermes `namespace="*"` searches and namespace-less unscoped MCP reads retain the
full-store legacy path through an internal dispatch marker.
On implicit ordinary recall and recent, `--include-global` opts into the
scoped `user_global` reservation and preserves tier labels. Explicit
`--namespace` calls retain their legacy union behavior; `--include-cross-project`
retains the legacy hazard semantics.
The `domain` reservation is available to programmatic callers that supply a
domain scope; shipped CLI, hook, and MCP resolvers do not currently create one.
Programmatic scoped recall and recent reject `include_cross_project=True`.

### Cross-project hazard lane (issue #98)

A fourth, precision-gated recall tier can deliver up to **2** live, grounded rows
from FOREIGN `project:*` namespaces on the passive injection surface — a lesson
another project already paid for, surfaced exactly when you are about to repeat
its incident. Admission requires ALL of: the running operation's derived ops
tokens whole-token-intersect the hazard-verb set (`git push/reset/stash pop/
rebase/...` by default), the row's `signal` is one of `test/compile/lint/
reviewer`, the row passes the standard score floor, and the row is live. The
tier ships **no data copy**: rows render in place inside the untrusted fence,
tagged `[ns=<source namespace>] [tier=cross]`, and never consume project or
global slots.

`ZMEM_CROSS_PROJECT` surface switch: **unset** → `pretool` only (PostToolBatch
maps to `pretool`); **`0`** → off everywhere (wins even over an explicit flag);
**`1`** → `pretool` and `user_prompt` (the session selector then derives
ops tokens from the prompt event store-side — the hook stays a thin flag
forwarder); any other non-empty value → `pretool` only plus a one-shot
warning. `ZMEM_CROSS_PROJECT_HAZARD_VERBS` overrides the hazard-verb set
(comma-separated, trimmed, case-folded, de-duplicated; unknown verbs are
dropped with the one-shot warning). `store.py recall|recent
--include-cross-project` opts in for direct calls — the env switch still
governs. The tier is query-time: the queryless `recent` pull never admits
cross rows. The #155 real-corpus replay baseline has landed: the predeclared
measurement record `eval/real-corpus-2026-09-19.json` is the calibration
reference for this tier.
Scoped MCP principals keep their `ops_tokens`; the selector's cross-project
lane intersects its foreign namespace set with the principal's authorized
allow-list (issue #283), so foreign projects outside the allow-list are
excluded before rendering, context construction, or delivery-ledger
updates, while allow-listed cross-project rows can be admitted when
operation tokens ground them. The selector and delivery boundary are
described in Query-aware passive prefetch (#159) below.

### Query-aware passive prefetch (issue #159)

`prefetch` exposes the selector's query-aware passive lane on the CLI and the
MCP server — one `select_and_budget_for_injection` call and one complete JSON
envelope; no consumer-side renderer, no second budget run:

```
<interpreter> <store.py> prefetch --query "<text>" --namespace <ns> \
  --session-id <id> --moment <session_start|user_prompt|pretool|subagent|precompact> \
  [--lane <claude|codex|zcode|deepseek|hermes-provider|hermes-compat>] \
  [--ops-token <token>]... [--exclude <memory-id>]... \
  [--authorized-namespace <ns>]... [--reserve] \
  [--principal <id>] [--harness <id>]
```

`--query`, `--namespace`, `--session-id`, and `--moment` are required; JSON is
the command's only output mode. `--reserve` (issue #284, T-05) selects
WITHOUT committing the delivery ledger — the envelope carries a
`reservation` id; acknowledge it with `store.py prefetch-ack
--reservation <id>` once the text was emitted (a duplicate ack is a
no-op; an unacknowledged reservation expires — default 120 s,
`ZMEM_RESERVATION_TTL_S`; at most 32 unacked reservations live per ledger
key, oldest evicted first — a committed sidecar is never evicted before its
TTL reap, so the duplicate-ack no-op holds at cap pressure).
`--principal`/`--harness` key the delivery
ledger as `principal|harness|session`, so fleet callers sharing a native
session id never share delivery state; omitted they keep the legacy
session-only key. The MCP `prefetch` tool takes the same inputs
(`query`, `namespace`, `session_id`, `moment` required; optional `lane` —
validated against the five-value tuple, never defaulted — `ops_tokens`, and
`reserve`), enforces namespace scope and the `ZMEM_INJECT=0` kill switch,
returns the complete selector envelope plus the additive `context` alias
equal to `rendered`, and pairs with the MCP `prefetch_ack` tool, which
commits a reservation id from that envelope exactly once (same duplicate /
expired semantics as the CLI). The selector owns the relevance/trust gate
and the 1,500-token
budget on both surfaces; like every passive lane, prefetch never advances
`retrieval_count`. Delivery is session-attributed: a second turn for the same
session whose delivery ledger already holds the candidate rows returns the
silent `already-delivered` envelope (`ledger-clear --session-id` resets the
ledger; terminal session cleanup uses `delivery-clear --session-id`).
The MCP `session_start` tool rides the same store-owned queryless selector
path (`recent --for-injection --json --session-id ... --moment session_start`),
returning that envelope with the same `context` alias plus the back-compat
`result`/`namespace`/`ids` fields.

MCP `hello` can describe the selected backend's tools and retry rules. Use
`doctor.py --delivery --delivery-host <host> --format json` to see the latest
observed delivery stage and its freshness for that host. Observations older
than 24 hours are marked stale. Freshness describes the age of the last local
observation and is not a live host health check.
See [fleet operation discovery](docs/FLEET.md#discover-operations-and-explain-delivery).

### Evidence, query rewriting, and deterministic replay (0.43.0)

Schema v14 adds three additive evidence tables: `evidence`,
`episode_evidence`, and `memory_evidence`. Evidence is bounded, untrusted
observation data rather than model instructions. The writer validates the
closed lane/moment/kind sets, requires a second-precision UTC timestamp
(the flagged delegation mode generates it inside the store process), caps the
excerpt at 400 characters — redacting first, except for the flagged
delegation mode (issue #164) whose validated digest-only payload skips
redaction — and stores `SHA256(kind|ts|final_excerpt)`. The strict JSONL
importer verifies each row's hash against its exported excerpt verbatim
first (falling back to redact-then-verify), so redaction-exempt rows
round-trip. When the zmem provider is active (issue #163), the plugin natively registers
`post_tool_call`, `pre_llm_call`, and `pre_verify`: `post_tool_call` admits a
bounded payload to a detached local writer and fails open on malformed or
unavailable host data; `pre_llm_call` delivers passive recall through the
#160 transport with strict envelope validation; `pre_verify` delivers the
reflect-before-stop continue nudge once per session. Since issue #164 the
provider also implements the `on_delegation` callback: each subagent
delegation is recorded as one bounded, fail-open evidence write carrying the
task/result SHA-256 digests plus the child and parent session ids — never
the raw text. Every callback fails
open — the callbacks above never raise into Hermes.

Legacy unscoped CLI/operator reads use `evidence list --namespace NS` and
`evidence show --namespace NS --id UUID`; on these commands, `--namespace` is a
required compatibility/context marker that is ignored. Evidence rows have no
namespace filter or authorization boundary on this legacy list/show path.
`evidence list` filters by `--session-id`, `--lane`, and `--moment`; `evidence show`
selects by `--id` only. The hidden unscoped helper used by the operator MCP
bridge, `evidence associations --id UUID --json`, returns association rows.
Use `evidence write` for the validated JSON stdin writer; with the
issue-#164 flags (`evidence write --kind delegation --session-id PARENT
--lane hermes-provider --moment subagent --ref-path delegation:PARENT:CHILD`)
it takes the four-key compact delegation payload on stdin, validates both
digests as lowercase 64-hex, and answers a JSON envelope on stdout. The
scoped store
lookup is `evidence scoped-show --namespace NS --id UUID [--json]`: it returns a
row only when the evidence is associated with a memory in `NS`, and emits
`namespace_not_allowed` for a missing, unassociated, or foreign ID.

The Hermes MCP `evidence_for(memory_id)` and `evidence_show(id, namespace)`
tools apply namespace authority for scoped tokens. `evidence_for` derives the
memory namespace; a scoped token receives the hash-free evidence rows only for
an allowed memory, while a missing or foreign memory returns the same
`namespace_not_allowed` response with `namespace: null`. For scoped
`evidence_show`, missing, unassociated, and foreign evidence IDs all return the
same `namespace_not_allowed` response for the requested namespace. Unscoped
operators retain the exact missing-ID responses (`memory id not found` for
`evidence_for` and `evidence id not found` for `evidence_show`) and the legacy
association behavior.

### Provenance source lookup (issue #139)

The explicit `source` commands provide a bounded, local explanation for an
existing memory. They resolve evidence associations before considering the
stored source reference, authorize the project/global namespace and source
authority, and refuse missing, unsafe, ambiguous, or unavailable sources.
They do not browse arbitrary files, write the store, update namespace caches,
or make network calls.

```bash
<interpreter> skills/memory/scripts/store.py source --id <memory-uuid> --context 2
<interpreter> skills/memory/scripts/store.py source scan --id <memory-uuid> \
  --needle "literal text"
```

`--context` accepts only an integer from 0 through 20. `source scan` is a
literal, case-sensitive scan with a maximum of 50 matches; the result reports
when that bound truncates the output. Needles are never regular expressions,
and malformed arguments use the single-line `store.py: error: ...` exit-2
contract.

The resolver recognizes four source layouts: Claude transcript JSONL, Codex
`MEMORY.md`, native ZCode SQLite, and native Hermes
`SessionDB`. With `HERMES_HOME` unset, Hermes resolves its canonical home;
Hermes JSONL is an explicitly bounded fallback only when that home has no
canonical database. File-backed records calculate offsets in
the original UTF-8 bytes. Native Hermes and ZCode records retain stable
source/session/message identifiers and return explicit `null` byte offsets
when their stores do not retain the original transcript byte stream.

`ZMEM_TRANSCRIPT`, `ZMEM_AGENT_TRANSCRIPT`, and `ZMEM_CODEX_MEMORY` are trusted
operator selections of one exact local regular file. A relative provenance
basename can select only that configured file when its basename matches; it
cannot select a sibling, parent, alternate file, or a new root. Absolute
paths, URLs, UNC paths, and traversal references refuse even when they spell
the configured file. `ZMEM_HERMES_SESSIONS` and `HERMES_HOME/sessions` provide
directory authority instead: candidates must remain contained by the selected
directory, pass regular-file and reparse checks, and stay within the existing
file and count bounds. When no explicit input is set, the canonical roots are
`~/.codex/MEMORY.md` and `~/.hermes/sessions`. Memory rows, evidence rows, and
other metadata never grant file-reading authority.

Source lookup keeps the exact requested namespace available even when legacy
alias metadata has a non-project shape; such aliases are ignored. Only
project-to-project compatibility aliases are followed, and malformed alias
metadata refuses safely. Ordinary recall and namespace migration keep their
existing behavior.

The lookup opens existing SQLite sources with `mode=ro` and
`query_only=1`. It may coordinate an existing SQLite `-shm`; a newly created
WAL must be empty, and database/WAL bytes remain unchanged. External native
WAL sources require existing regular safe sidecars. Returned excerpts are
redacted before clipping and hashing, and no source text, absolute path,
credential, or provider-install detail is emitted in refusal diagnostics. See
the full source contract and WAL boundary in
[`docs/CLOUD.md`](docs/CLOUD.md#provenance-lookup-issue-139).

Retention is applied by
the existing session-cadence maintenance path: rows older than
the supplied cadence time minus `ZMEM_EVIDENCE_DAYS` (default 30) expire, then the newest
`ZMEM_EVIDENCE_CAP` rows (default 50,000) survive by stable `ts,id` order.
Association rows are removed in the same transaction, and stale associations
are repaired. An invalid retention setting disables that sweep rather than
guessing a limit.

`add` and `update` accept `--evidence ID[,ID...]`, with at most 256 evidence
IDs per memory write. The writer emits any capture-policy advisory before
opening its transaction, then validates every supplied ID before memory
mutation and links it to the resulting memory before commit;
repeated links are idempotent. `evidence for MEMORY_ID --json` returns that
memory's namespace and its hash-free evidence rows. It accepts `--limit`
(1–256, default 100) and `--after-id` for keyset pagination and returns
`has_more` plus `next_cursor`, so no association is silently omitted. Reverse
association output accepts `--limit`, `--after-namespace`, and
`--after-memory-id`, and reports `associations_has_more` with
`next_association_cursor`. The legacy
`evidence for --memory-id MEMORY_ID --json` form is also accepted. If both forms
are supplied, their IDs must match; conflicting IDs exit 2. Explicit JSON
`recall`, `recent`, and `recall --explain` rows include sorted `evidence_ids`;
when more than 256 links exist, a row adds `evidence_ids_truncated: true` and
the remaining IDs are available through the paged `evidence for` command.
The hidden `evidence associations --json` helper now returns an object with
`associations` and pagination metadata instead of its former bare JSON list;
this is a breaking shape change within the still-unmerged #171 surface.
human and passive-injection output stay unchanged. Strict JSONL import
prevalidates `memory_evidence` endpoints and rejects a missing endpoint with
its physical input line before inserting any staged association.

`export-jsonl` is one consistent read snapshot. An unscoped export includes all
evidence rows and only associations whose parent rows are in that export. A
namespace-scoped export includes only evidence reached through the exported
memory/episode associations and omits unassociated evidence, because evidence
has no namespace column. New records with a top-level `table` discriminator use
a single staged read, duplicate-key and reference validation, redaction/hash
checks, and one all-or-nothing import transaction. The explicit
`ingest-jsonl --strict` form is the safe choice with bounded staging when the
source must be all-or-nothing even if its discriminator is damaged. Legacy
memory-only JSONL keeps its historical best-effort, per-row behavior; a file
that is entirely malformed cannot be classified automatically as either form.

For passive `user_prompt` recall only, the deterministic rewrite lane adds
bounded local context when a prompt has fewer than the configured minimum of
content terms and no exact anchor. Exact slash/backslash/dot/underscore,
namespace, flag, `Error`, and `Exception` tokens bypass rewriting. Context is
source-order deduplicated from the first 12 safe operation tokens and newest
three safe edit basenames, capped at 150 context characters and 500 total
characters. The threshold defaults to 4 and is overridden by the positive
integer `ZMEM_AMBIG_MIN_TERMS`. `ZMEM_QUERY_CONTEXT=0` bypasses the rewrite at every host/store
boundary. `ZMEM_PRETOOL_SANITIZE=0` turns off the local
pre-tool query sanitizer and restores the raw command text as the query. Host consumers fail open silently on missing or malformed context,
read errors, and timeouts; the standalone query-rewrite CLI preserves the
original prompt with `rewrite=0` and emits one sanitized warning when its store
or context is unavailable. Explicit search and other passive moments are
unchanged. This is the bounded local capability needed here, not a claim to
complete all of issue #163.

The replay evaluator is a read-only decision audit over explicitly supplied
offline inputs (CI uses the committed snapshot), not a live efficacy test:

```bash
python scripts/eval_replay.py \
  --store tests/fixtures/replay/store.sqlite \
  --log tests/fixtures/replay/decisions.log \
  --days 30 \
  --compare-baseline eval/baseline-replay.json \
  --json-out replay-report.json
```

The report has exactly two lanes (`claude` and `hermes-provider`) crossed with
`session_start`, `user_prompt`, `pretool`, and `precompact` (eight rows).
Optional `--transcript PATH` inputs are repeatable but explicit, regular,
bounded JSONL files (at most 16 files, 4 MiB per file, 32 MiB total, and
100,000 physical lines per file); there is no glob, rotation, failure-database,
ring, or ambient operator-store discovery. The evaluator pins its scoring clock from
the latest valid decision-log timestamp and clears ambient `ZMEM_*` routing and
recall knobs before imports. With no eligible later same-session observations,
observation-dependent counts/rates are unavailable and represented by numeric
zero compatibility values; those zeroes are not measured success, failure, or
live efficacy. See [`tests/fixtures/replay/README.md`](tests/fixtures/replay/README.md)
for the fixture and two-build reproducibility contract.

Observational action matching (issue #156) is a report-only `--actions` mode
on the same evaluator. Pass `--actions --actions-input PATH`, where the input
is an explicit JSON file of recorded `delivered_rows` and `evidence_rows`
(delivered rows carry `id`, `session_id`, `timestamp`, and `operation`;
evidence rows carry `session_id`, `timestamp`, `event_kind`, and `operation`). For each delivered row the matcher selects the first later
same-session evidence event inside the fixed `ZMEM_MATCH_WINDOW_S = 1800`
second window whose `derive_ops_tokens` normalization shares at least
`ZMEM_MATCH_MIN_OVERLAP = 2` tokens with the delivered trigger, and classifies
it `applied` (success), `violated` (failure), or `ignored` (no qualifying
event). Both constants are fixed — there are no environment overrides — and
the report records them next to the sorted `results`. The mode is strictly
observational: it writes no action counter, opens no write transaction, and
leaves the store bytes unchanged; durable usefulness counters belong to
issue #124. The committed oracle pair
`tests/fixtures/replay/actions.json` / `actions-expected.json` is generated
only by `tests/fixtures/replay/generate_actions.py`, which refuses to replace
committed bytes on drift. Malformed rows or non-UTC timestamps exit 2 before
any output file is written.

Counterfactual replay (issue #157) measures with/without-memory divergence on
a recorded five-session task set. `scripts/eval_counterfactual.py` replays the
committed tasks twice — `ZMEM_INJECT=1` through the real passive injection
lane (delivery ledger redirected to a scratch directory) and `ZMEM_INJECT=0`
with delivery disabled — through the pinned `recorded-stub-v1` model path,
which returns each task's recorded successful action exactly when the
delivered fence contains that task's `memory_row_id`. It reports
`repeated_failure_rate` and `first_action_agreement` per condition against
the Draft 2020-12 contract
[`eval/counterfactual-schema.json`](eval/counterfactual-schema.json) (on the
committed fixture: 0.0/1.0 with memory, 1.0/0.0 without). The evaluator is
read-only (read-only store URI, store SHA-256 verified before and after) and
refuses the operator home store before opening anything. The replay measures
delivery, not benefit: the stub succeeds exactly when the right memory's ID is
in the delivered text. The `--allow-model-calls` switch is reserved. The
repository has no adapter for a real model, so a non-stub model id with the
switch exits 2 (`no adapter registered`). Without the switch, a non-stub id
prints exactly `SKIPPED: model calls disabled` and exits 0 (writing the
skipped report when `--json-out` is given). The oracle pair
`tests/fixtures/counterfactual/tasks.json`/`expected.json` (+ `store.sqlite`)
is written only by `tests/fixtures/counterfactual/generate.py`, a
developer-side generator CI never runs.

The predeclared private real-corpus measurement of record (issue #155) is
committed at [`eval/real-corpus-2026-09-19.json`](eval/real-corpus-2026-09-19.json).
It was produced by replaying a cohort frozen at declaration time — a standalone
store snapshot (SHA-256 recorded in the predeclaration on the issue and pinned
by the report's `store_sha256`), the `ver=0.49.0` release-availability
projection of the frozen decision log, and the cohort's one Claude-shaped
transcript — after the declaration and its addendum were published on the
issue and before any evaluation ran. The committed file carries aggregates and
digests only; the private cohort is never committed, and
`tests/test_eval_real_corpus_record.py` pins its digests, schema, and privacy
boundary. Any future real-corpus replay must follow the same rule: freeze the
store snapshot and declare its SHA-256 before the measurement runs — a
measurement over undeclared, live, or outcome-selected inputs is not a
baseline.

### Retrieval debugger, lineage unfold, and honest eval (issue #82)

- `recall --explain [--target ID|fragment] [--json]` re-runs the real pipeline
  with ZERO writes and explains every verdict — found, below_limit, below_floor,
  omitted_injection, omitted_untrusted_web, namespace, superseded,
  not_valid_at_as_of, vec_lane_miss, not_in_pool, not_in_db — using zmem's own
  gates as first-class reasons. With `--json`, the `explain` object also records
  `query_shape`: the normalized, capped FTS terms and the exact column-filtered
  MATCH expression that ran (#112).
- On explicit recall only, a change-intent query ("what changed about X") can
  append the tombstoned predecessors of a hit as budgeted `[PREVIOUSLY]` rows
  (never counted against the limit, never popularity-bumped). Hooks and other
  passive surfaces never unfold; `--no-unfold` opts out.
- The offline eval covers retraction, polarity, and change-intent buckets
  alongside the original six, and `scripts/eval_self_corpus.py` measures recall
  against a snapshot of your own corpus (home store refused by design).
- The injection-direction precision gold (issue #111) runs the REAL
  `--for-injection` lane — the same composition, selective-inject gate and
  token budget the hooks execute — and scores the rendered set with negative
  controls and per-moment suites: `python scripts/eval_inject_runner.py
  --store <path>`. Reports precision@k, false-injection rate, empty-pool rate
  and hit@k overall and per moment; the committed
  `eval/baseline-injection.json` records the HEAD numbers (including the
  measured failure that negative controls DO inject — 0.30 at the gold's
  seed set) so later phases show a delta via `--compare-baseline`. The
  harness refuses (exit 2) if the gate or the token budget is stubbed out.
- Every public capability claim is audited in `docs/CLAIMS-AUDIT.md`; scores
  never gate CI.

### Evaluation evidence scorecard

Use `--scorecard` with `scripts/eval_inject_runner.py` or
`scripts/eval_replay.py` to add a versioned `scorecard` to the existing
evaluation report. The scorecard accounts for eligible, missing, and excluded
samples. It reports a missing denominator as `null` and marks an entirely
unscored run `insufficient_evidence`. `--require-evidence` returns exit 1
for that status. To save replay's full report, supply `--json-out PATH`.
Input errors and incompatible comparisons return exit 2. When requesting both
the report and a standalone scorecard row, check the exit code before using
the files together.

Injection evaluates the actual rendered IDs at the lane's token budget. The
scorecard distinguishes any hit, partial hits, complete evidence, misses,
false injections and justified silence. Required rows clipped by the renderer
and forbidden rows prevent complete support. The forbidden-evidence count is
independent of hits and misses. With `as_of`, the scorecard checks ingestion
time and the interval from inclusive `valid_from` to exclusive `valid_until`.
Without a decision time, it excludes superseded labels without testing for
historical leakage. It also checks the labeled namespace (including the
runner's global tier). The reasons
`missing_reference`, `future_reference`, `expired_reference`,
`unknown_reference_time`, `out_of_scope` and `unlabeled` describe unscored cases. Replay counts lane/moment buckets and
reports its measured reference and miss denominators, with
`observation_unavailable` on populated buckets without observations and
`empty_bucket` on empty buckets. Replay logs cannot supply labeled support
or render-token measurements. In scorecard mode, injection thresholds use
eligible cases, and a missing denominator fails the requested threshold.
Replay's `--fail-under` uses `--scorecard-baseline` deltas and fails when the
requested delta is unavailable.

Supply a disposable, standalone SQLite snapshot. Injection fingerprints the
exact SQLite backup it evaluated. `--scorecard-row-out PATH`
writes the dated scorecard object as local JSON. `--scorecard-baseline PATH`
returns deltas for matched input digests, eligibility, Python and SQLite
versions, and profile. Injection also matches its effective admission floors.
The build can change. `--scorecard-paired PATH` takes an object
with `schema_version` set to 1 and a `pairs` list. Each row has an eligible
`id` and two booleans, `baseline_passed` and `candidate_passed`. Injection
uses gold IDs and replay uses `lane:moment` IDs.

To import results for other tasks, add a `set_name` string and a `task_ids`
list to the same object. Each row `id` must then be in `task_ids`, and each
declared ID needs exactly one row. A file that breaks either rule is refused.
The scorecard reports the set name, pair count, wins, losses and ties under
`external_paired`, apart from `paired`. These are counts only; a small set
does not show that either side is better. The scorecard carries
counts, build/input fingerprints and, for such a file, its `set_name`. The
existing detailed report can contain query text, so use the summary row when
sharing only counts, and choose a `set_name` that you can share.

Scorecard mode stages all requested files before atomically replacing each
destination. Use regular file destinations in writable directories. A report
symlink to a regular file remains a symlink, and the command replaces its
target. Scorecard mode rejects nonregular targets, multiply linked files, and
row directory links that would invalidate another requested path. Use a
separate regular file in these cases. Existing injection reports and profiles
retain their permission bits. Summary rows and replay reports are written
private (0600 on POSIX), including when replacing an existing file. Replacement
can change ownership, ACLs, extended attributes, and Windows file attributes.
Backing up an existing regular file requires a successful hard link or permission
to read it for a copy. Otherwise the command exits 2 before publishing any
requested output. These restrictions apply to scorecard mode only.

If an output operation fails and recovery succeeds, the commands restore the
previous file contents and remove any newly published files. A copied backup
restores contents and permission bits, but can change owner, group, and ACLs
on rollback. If recovery also fails,
the command exits 2 and reports where any retained backup can be found. A
scratch cleanup failure after successful publication emits a warning and
preserves the evaluation's exit status. Stdout and created parent directories
are outside the recovery guarantee. Readers may observe different outputs
update at different times. Concurrent writes and interruptions are outside
this guarantee.

### Operation feedback (issue #124)

Passive recall alone can't tell a helpful memory from a harmful one, so the
Voyager counters stayed at zero and the promotion ladder was unreachable.
`operation-feedback` closes that loop: after a `PostToolUseFailure` or a
successful `PostToolBatch`, the host hooks report the operation outcome to
`store.py operation-feedback`, which matches the event against the memories
that session actually received (the #156 observational action matcher, 1,800
second window, two-token overlap), checks the evidence association, and
increments `applied_count` (the memory helped) or `violated_count` (it
misled) through the same writer as the explicit `feedback` command. One
session event can never count the same memory twice, and ranking popularity
is now usefulness feedback rather than read exposure:
`0.15 * sqrt(applied_count) - 0.25 * sqrt(violated_count)`, clamped to
[0.0, 1.0]. `stats`, `doctor`, and the miss-rate report expose the totals as
`total_applied`, `total_violated`, `nonzero_applied`, `nonzero_violated`,
`matched_applied`, `matched_violated`, and `unmatched_operations`, with the
per-event `feedback_associations` in the miss-rate JSON. Each event is
recorded in a per-session sidecar (`<data>/ops/<sha256(session)[:32]>.feedback.jsonl`)
so replays stay idempotent.

### Knowledge companion (optional, off by default)

An explicit, opt-in external-knowledge workflow (PR1): publish a note you
author as an immutable, content-addressed version to a local Markdown vault
or a configured knowledge-base HTTP endpoint, and record a reserved
`knowledge:<target>:<key>` pointer row in the store so the note stays
findable, re-readable, and digest-checkable
(`<interpreter> <store.py> knowledge capture|read|check|status|flush`). It
is OFF BY DEFAULT — nothing activates until a strict `knowledge` object is
added to the store's `config.json` — and it never injects, never rides the
core op queue, and never publishes raw session transcripts. In remote mode
(`ZMEM_REMOTE_URL`) the pointer op goes to the hub through a separate
capability-gated delivery queue (`knowledge_link_v1`); an old hub leaves
the pointer explicitly pending without affecting core memory. PR2 adds
the knowledge routing policy — a concise, display-only block that names
the lane and its configured target ids, surfaced once per session on
natively wired hosts (Hermes once per provider instance per capture
mode, dsh once per session per adapter process, hooks once per
SessionStart — no latch survives a restart); it is gated by
`ZMEM_INJECT` (and `ZMEM_CAPTURE=0`
still renders read-routing), empty by default with byte-identical output,
and it never captures anything — capture stays explicit-command-only
(the one standing opt-in: a closeout the user actually requested, run
with the companion enabled, authorizes evaluating and capturing that
session's worthwhile notes — no per-note confirmation; the capture bar
still decides)
([docs/KNOWLEDGE-ROUTING.md](docs/KNOWLEDGE-ROUTING.md)). Config schema,
CLI contract, security posture, and limits:
[docs/KNOWLEDGE-COMPANION.md](docs/KNOWLEDGE-COMPANION.md).

## Requirements

- ZCode and/or Claude Code (the plugin registers hooks + a skill via each
  tool's native plugin system)
- Codex, if you want Codex to share the same store, with either:
  - the shared store path added as a writable root, or
  - a local broker process that owns the store and exposes read/write actions
- Hermes Agent (optional), if you want Hermes to share the same store:
  - local Hermes: Python 3.11+ (Hermes already requires it); the
    `hermes-plugin/` adapter auto-detects `store.py` relative to this repo
  - remote Hermes (different machine): the MCP server needs
    `pip install -r hermes-plugin/server/requirements.txt` (`mcp` + `uvicorn`)
    on the store-host box; for semantic recall/dedup on that host, also install
    `pip install -r hermes-plugin/server/requirements-embeddings.txt`
    (optional — without it the server logs a startup warning and `add` stores
    rows without embeddings); the remote box needs only the `mcp_servers:`
    config entry (Hermes bundles the MCP client SDK)
- Python 3.11+ with sqlite3 + FTS5 (standard in CPython; verify with
  `python -c "import sqlite3; sqlite3.connect(':memory:').execute('CREATE VIRTUAL TABLE t USING fts5(x)')"` )
- Git Bash / Cygwin on Windows (for the ZCode/CC hook scripts); or any POSIX shell on macOS/Linux.
  The Hermes hooks are pure stdlib Python — no shell dependency.
- Node.js (the ZCode/CC cross-platform hook launcher; both tools already require it)

## Install

### Preflight

Before cutover, run the read-only doctor:

```bash
python skills/memory/scripts/doctor.py --project <repo> --format human
```

It checks the resolved store path, split-brain env/config risks, native-memory
conflicts, schema compatibility, Windows shell requirements, canonical
namespace derivation, whether the expected host surfaces are present, the
size of the always-injected Tier-0 files (`core.md`, project `AGENTS.md`) so
an overgrown file cannot silently eat the context budget, and the Claude Code
transcript retention window (`cleanupPeriodDays`) that bounds how far back
the transcript-mining commands can see.

### Post-install canary

After any install or refresh, verify the delivery lane end to end (issue #108):

```bash
python scripts/host_canary.py --host claude --self-test
python scripts/host_canary.py --host codex --self-test   # also: zcode, hermes
```

`--compact-self-test` (issue #118) runs the deterministic compaction lane
instead: it drives the full `precompact` → `postcompact` →
`session-start(source=compact)` sequence through the launcher and passes
only when the store-owned `session_start` selector re-injects the seeded row
after the delivery ledger is cleared. The decision log may retain
`moment=session_start_compact` as a local diagnostic label; it is not a
selector moment. The canary seeds one recognizable row into an **isolated** scratch store (your
real store is never touched — ambient `ZMEM_STORE`/`ZMEM_DATA` and the
plugin-data vars are stripped, so they cannot redirect it), drives the host's
SessionStart hook chain, and asserts a fresh `zmem-hook status=... reason=...`
decision line whose `ids=[...]` carries the seeded row, plus the served-tree
drift status from #107. Without `--self-test` it runs a real minimal session
of the host binary instead — a host binary that is absent yields
`verdict=skip reason=host-binary-absent` (exit 0); a hook that never fires
exits 2 (`reason=hook-not-fired`); a hook that fires but injects nothing
exits 3 (`reason=no-row-id`). The `drift=` field is informational only —
`drift=unknown` (including on pre-0.17.0 trees with no manifest) never fails
the run. Live mode ships one-shot session forms for `claude` and `codex`
today; `zcode`/`hermes` live runs exit 5
(`reason=host-session-unsupported`) until their session forms land in #96 —
their `--self-test` lanes work. On Codex the canary also reads
`.codex-plugin/plugin.json` before driving the chain: a manifest whose
`hooks` path lost the required `./` prefix fails
`reason=codex-manifest-contract` (exit 2) instead of green-lighting hooks
codex-cli >= 0.153.0 would silently ignore. On Codex, an install whose hook
trust has not been granted (interactive `/hooks` browser after a refresh)
correctly reports `hook-not-fired` until you re-trust — that is the canary
doing its job, not a canary bug. Hermes' `--self-test` exercises the shared hook machinery under
hermes identity; hermes' adapter-based delivery lane is tracked in #122. The
optional `--fail-on-scratch-leftover` flag applies only to `--self-test` and
`--compact-self-test`: it returns nonzero when cleanup of the default scratch
directory fails, but does not replace an existing nonzero result. Without the
flag, cleanup failure remains a stderr warning and does not change the exit
status. Caller-owned `--data-dir` paths are never removed or treated as a
cleanup failure.

```bash
python scripts/host_canary.py --host claude --self-test --fail-on-scratch-leftover
```

### Live host canary lanes (issue #96)

Beyond the deterministic self-test, nine **live host-canary lanes** probe the
real hosts against an isolated store. Each lane is dispatched with `--lane`,
writes a schema-valid result artifact, and — unlike the legacy modes —
**always exits 0 for a completed run**: the verdict lives in the artifact,
not in `$?` (only usage errors exit 2). Consumers (CI, tooling) must read the
artifact and/or run `--validate-result`; a structured `fail` artifact is a
measured negative observation, never a crash and never a silent green.

```bash
# every lane: python scripts/host_canary.py --host <host> --lane <lane> \
#   --result-json canary/<lane>.json --data-dir <scratch>
python scripts/host_canary.py --host hermes --lane hermes-gateway        --hermes-root "$HERMES_ROOT" --hermes-sha cdf4c76 --result-json canary/hermes-gateway.json        --data-dir "$SCRATCH/hermes-gateway"
python scripts/host_canary.py --host hermes --lane hermes-provider-mode  --hermes-root "$HERMES_ROOT" --hermes-sha cdf4c76 --result-json canary/hermes-provider-mode.json --data-dir "$SCRATCH/hermes-provider"
python scripts/host_canary.py --host hermes --lane hermes-compat-mode    --hermes-root "$HERMES_ROOT" --hermes-sha cdf4c76 --result-json canary/hermes-compat-mode.json   --data-dir "$SCRATCH/hermes-compat"
python scripts/host_canary.py --host claude --lane claude-compact        --result-json canary/claude-compact.json        --data-dir "$SCRATCH/claude-compact"
python scripts/host_canary.py --host codex --lane codex-trust            --result-json canary/codex-trust.json           --data-dir "$SCRATCH/codex-trust"
python scripts/host_canary.py --host zcode --lane zcode-duplicate        --result-json canary/zcode-duplicate.json       --data-dir "$SCRATCH/zcode-duplicate"
python scripts/host_canary.py --host claude --lane exec-form-claude      --result-json canary/exec-form-claude.json      --data-dir "$SCRATCH/exec-claude"
python scripts/host_canary.py --host codex --lane exec-form-codex        --result-json canary/exec-form-codex.json       --data-dir "$SCRATCH/exec-codex"
python scripts/host_canary.py --host zcode --lane exec-form-zcode        --result-json canary/exec-form-zcode.json       --data-dir "$SCRATCH/exec-zcode"
```

Every artifact validates against the strict result contract
(`scripts/canary-schema.json`, enforced by the standard-library validator):

```bash
python scripts/host_canary.py --validate-result canary/hermes-gateway.json
```

Semantics every consumer should know:

- **Measured values.** Each artifact records the executable's SHA-256 and a
  version line **only when the host's documented surface emitted one**
  (Hermes `--version`, the supported `codex exec` invocation, the lane's own
  probe stdout). On the exec-form, codex-trust, and zcode-duplicate lanes, a
  host that emits no version produces the structured
  `verdict=fail reason=version-unavailable` (the Hermes lanes record
  `hermes-measure-failed` instead) — the canary never appends an
  undocumented `--version` flag. A missing executable produces
  `verdict=skip` with `sha: null` and `version: null`.
- **Structured negative results.** A measured negative (sha mismatch,
  untrusted hook state, unverified delivery, compaction undetermined) is a
  **schema-valid `fail` artifact with the exact command outcome in `notes`**
  — never a traceback and never a faked pass. Hermes pass/fail artifacts
  additionally carry nonempty `callback_evidence` (the asserted delivery
  callback, e.g. `pre_llm_call`).
- **Hermes delivery.** Each Hermes lane seeds its isolated store with one
  row and runs with passive injection enabled (`ZMEM_CAPTURE=0`,
  `ZMEM_AUTO_RETAIN=0`). Every run seeds its own row, also on a reused
  `--data-dir`, and the prompt names that row's marker and run tag. A lane
  passes only on delivery evidence that names this run's row: a decision line
  written after the probe began that reports its injection, or a delivery
  ledger file that is new or changed since the probe began and holds its
  entry. A ledger file that was rewritten counts as changed even when its
  rows are old, so entries for other rows are ignored. Do not run two lanes at
  the same time on one `--data-dir`: each could deliver the row of the other.
  Session registrations,
  store-open timing and operation-ring entries are not delivery. A store that
  cannot be seeded is `reason=hermes-seed-failed`.
- **Derived hook identifiers.** `manifest_hook_ids` (the full
  `<event>:<command-basename>` set derived from the host's real manifest,
  e.g. `PreCompact:zmem-launch.js`) and `fired_hook_ids` (the runtime-fired
  subset) are always recorded; identifiers are derived, never invented.
- **Isolation proof.** Every artifact carries four sorted before/after
  inventory maps (`canary-data`, `codex-config`, `host-roots`,
  `operator-config`). `operator-config` and `host-roots` must stay
  byte-identical across the run; `canary-data` changes are limited to the
  schema's `allowed_canary_data_changes` set — the isolated store (+ SQLite
  sidecars), `zmem-decisions.log` / `zmem-bg.log`, the delivery-ledger
  `ops/` paths, and the driven hook chain's own operational caches
  (`namespace-cache/`, `.drift-checked-*`, `backups/`, `.capture-prompted-*`,
  `core.md`), enforced both at lane runtime and by `--validate-result`. A
  symlink escaping its declared root fails the lane.
- **Deterministic fixtures.** `tests/fixtures/canary/expected-lanes.json` is
  generated, never hand-edited: `python scripts/generate_canary_fixtures.py
  --write`. Committed `canary/*.json` artifacts are live measurements and
  are never compared to that fixture.

`claude-compact` records `compact_result` as exactly one of `survived`
(measured fence after `/compact`), `dropped` (clean exit without it), or
`unknown` (indeterminate — timeout, missing capture, or a platform without a
standard-library PTY); `unknown` is the structured
`reason=compact-undetermined` fail. The ZCode duplicate-install lane
demonstrates the two-copy condition (`reason=duplicate-install`) and proves
the one-copy run (`single-copy-pass`) in the same artifact.

### ZCode — from this GitHub repo (recommended)

1. In ZCode: **Settings → Plugin Management → Discover → `+`**
2. Paste this repository's GitHub URL.
3. Install the **zmem** plugin. It enables by default.
4. Restart your session (or start a new one). On first start, the hook seeds a
   default `core.md` in the shared store from the template — edit it to taste.

### Claude Code — from this GitHub repo

1. Add this repository as a plugin marketplace/source and install the **zmem**
   plugin (see Claude Code's plugin docs for the current install flow).
2. **Turn off Claude Code's native memory** by adding to your own
   `~/.claude/settings.json`:
   ```json
   { "autoMemoryEnabled": false }
   ```
   (or set env `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`). **A plugin cannot set this
   for you** — Claude Code only honors a plugin-bundled `settings.json`'s
   `agent`/`subagentStatusLine` keys, not `autoMemoryEnabled` — so this is a
   one-time manual step you do yourself. Without it, CC's native memory and
   ZMem both inject context every session: genuine double-memory, not a
   supported mode. If you forget, ZMem's SessionStart hook shows a one-time
   nudge reminding you.
3. Restart your session. `<repo>/CLAUDE.md` (CC's own always-on project memory)
   is untouched by ZMem — it keeps working exactly as it always has.

### Codex — shipped plugin, shared-store skill / broker mode

The Codex plugin is **shipped**: the repo's `.codex-plugin/plugin.json` manifest
points at `./hooks/hooks.codex.json` and `./skills/`, and both files are
required `doctor.py` surfaces (`host-surfaces` fails if either is missing).
The shipped manifest registers `PreToolUse` with the matcher
`Bash|apply_patch` and `PostToolUse` with the matcher
`Edit|Write|MultiEdit|NotebookEdit|Bash|apply_patch` (shown unescaped here;
the table below renders the same matchers markdown-escaped), over these hook
events:

| Event | Matcher |
|---|---|
| `SessionStart` | — |
| `UserPromptSubmit` | — |
| `PreToolUse` | `Bash\|apply_patch` |
| `PostToolUse` | `Edit\|Write\|MultiEdit\|NotebookEdit\|Bash\|apply_patch` |
| `Stop` | — |
| `SubagentStart` | — |
| `SubagentStop` | — |
| `PreCompact` | — |
| `SessionEnd` | — |

PreToolUse context is **advisory** (it lands as `additionalContext`, never as
a tool refusal — zmem never emits `permissionDecision`), and compaction is the
separate `PreCompact` moment. On Codex the recall envelope is additionally
capped at **8000 encoded bytes** by the launcher; `ZMEM_CTX_BUDGET` is
host-dependent when unset — `25000` on the ZCode launcher path and `9000` on
the Claude Code path and the ZCode non-launcher path (an operator-set value on
Codex is clamped to the 8000 cap with a stderr warning).

Codex does not need a second physical store. Point it at the same canonical
store directory the plugin hosts use.

1. Disable Codex native memories in your own `~/.codex/config.toml` before
   cutover. The current doctor inspects these keys read-only, in the config of
   the Codex home (`$CODEX_HOME` when it is set and non-empty, else
   `~/.codex`). The report names that home, and a damaged `config.toml` warns:
   ```toml
   [features]
   memories = false

   [memories]
   use_memories = false
   generate_memories = false
   ```
   Those three native flags (`features.memories`, `memories.use_memories`,
   `memories.generate_memories`) are reported by the `codex-native-memory`
   check separately from project trust (`codex-hook-trust`) and from shipped
   plugin hook trust (`untrusted-hook`). Do this yourself; zmem should never
   auto-edit Codex config.
2. Make the canonical shared store path writable from Codex. If Codex cannot
   write that path directly, add it as a writable root or use a small local
   broker that owns the store.
3. Use `ZMEM_TIER0=native` for Codex cutover: keep Codex project instructions
   as the host's native Tier 0 and let zmem own the shared Tier 2 store.
4. After every upgrade, re-approve the shipped hooks in the Codex TUI
   (`/hooks`), also when the hook manifest did not change: trust the project,
   then reapprove the events the manifest registers. Codex stops the hooks when
   any content of the plugin changed, and doctor cannot see that. Codex records
   each approval as a `trusted_hash` under `hooks.state` in `config.toml`, and `untrusted-hook` stops warning when the
   SessionStart and PreToolUse handlers each have one.

#### Doctor install-skew and orphan-store checks (issue #185)

`doctor.py` also inventories, read-only:

- **install-skew** — `duplicate-install` (fail) when more than one enabled
  user-scope zmem install is registered for a host; `marketplace-skew`
  (warn) when an installed cache version differs from the marketplace
  version its registry entry names; `project-pin` (warn) when a
  project-scoped zmem pin is behind the enabled user-scope install.
  Registries are read with the #184 strict codecs; a missing registry skips
  and a malformed one warns. Doctor never edits host state.
- **`zcode-native-memory`** — reads `~/.zcode/v2/setting.json`
  `memoryEnabled`: explicit `true` fails cutover, explicit `false` passes,
  anything unreadable warns. Disable it yourself; zmem never auto-edits it.
- **`untrusted-hook`** — the repo's Codex manifest registers nine events
  (SessionStart, UserPromptSubmit, PreToolUse `Bash|apply_patch`, PostToolUse
  `Edit|Write|MultiEdit|NotebookEdit|Bash|apply_patch`, Stop, SubagentStart,
  SubagentStop, PreCompact, SessionEnd); doctor compares the PRE-APPROVAL
  subset of those (SessionStart, PreToolUse — the events that can execute
  code before you approve) with the `hooks.state` entry Codex keeps for each
  handler (`<source>:<event>:<group>:<handler>`). It compares those two
  events only. Each plugin needs the handlers of its own cached manifest (the
  version Codex loads); without one, doctor uses the repo manifest and says so;
  a damaged config or manifest warns. The source is the `zmem`
  plugin or this repository's `hooks/hooks.codex.json`; other files and
  plugins do not count. When `config.toml` lists `zmem` plugins under
  `[plugins."<id>"]`, each enabled one needs its own approval and the others do
  not count. Doctor reads only the user `config.toml` of the Codex home
  (`$CODEX_HOME` when set, else `~/.codex`), but Codex also uses other
  configuration layers and remote installs. So a `zmem` plugin in that home's
  `plugins/cache` needs approval too when `config.toml` does not
  list it, or turns it off only through `[plugins._default]`; remove a leftover
  folder. Only `enabled = false` for the plugin itself exempts it. Doctor does
  not see another layer that enables such a plugin again. A handler
  with no `trusted_hash`, or with `enabled = false`, warns
  `untrusted-hook <ids>`. Doctor does not compute Codex's hash, so a pass can
  be an approval of older plugin contents.
  Reapproval is always manual.
- **`plugin-registries`** (issue #127) — read-only plugin-registry
  diagnostics: every Claude/ZCode registry entry is validated for `name`,
  `version`, and `install_path`, and a **dangling install path** (the
  registry names an install directory that no longer exists — the residue
  of an uninstall or cache purge) warns with the exact registry path,
  plugin name, version, and missing install path. Codex has no host
  registry: it installs from the checkout
  (`registry="checkout"`, validating `.codex-plugin/plugin.json`); Hermes
  is deployed by provider or compatibility configuration
  (`registry="provider-or-compatibility-config"`) and makes no cache-path
  claim. A registry warning never fails the report.
- **`orphan-store`** — warns with `schema=`/`rows=` for each non-canonical
  SQLite store on the known host paths (plugin-data env dirs,
  `~/.zcode/memory/store.sqlite`). Inspect, then merge with
  `promote-store --from <path>` and retire it manually; doctor never
  deletes or migrates anything.

#### Hermes deployment modes — provider vs compatibility

Hermes has exactly two deployment modes for zmem memory (issue #127 matrix;
native integration landed with #165):

| | `provider` | `compatibility` |
|---|---|---|
| Path | Native `MemoryManager` / `ZmemMemoryProvider` plugin | Shell hooks (`zmem-hermes-reflect.py`, `zmem-hermes-convention.py`) |
| Providers | ONE provider (`memory.provider = zmem`) | none (`memory.provider = hindsight` or unset — hooks carry the surface) |
| Context placement | Tier 0 / system placement; the MemoryManager wrapper emits one `<memory-context>` block | `pre_llm_call` injects context; the native callback returns its result directly as `{"context": ...}` rather than the manager's `<memory-context>` wrapper |
| Recall timing | current-turn prefetch (joins the manager's 8.0-second join contract) | passive delivery on `pre_llm_call`, with ops-ring context |
| Corrections | provider tools | correction capture before delivery (issue #71 D) |
| Compatibility-hook scripts | the native provider callback itself spawns ZERO compatibility-hook scripts; operator-installed shell hooks MAY still run beside it | the shell-hook path IS the surface; optional MCP passive prefetch when remote |
| Non-hooks | `pre_tool_call` is not a zmem hook and performs no zmem I/O in either mode | same |

`ZMEM_MCP_TIMEOUT` is a float, default `8.0` seconds, clamped to `1.0`–`30.0`
(garbage parses to the 8.0 default; the hook's own shell-side timeout is 15 s,
so anything above it would never be honored anyway). A timeout or provider
error yields EMPTY context and exit success — remote delivery always fails
open. To move between modes, change `memory.provider`; a running Hermes
gateway loads MCP servers at startup, so restart the gateway once after a
config change (Hermes runtime behavior, not zmem's).

#### Desktop host quick reference

Per-host facts at a glance (details in each host section above):

| Host | Hook events (manifest) | Context limit | Trust | Native memory flags | Refresh |
|---|---|---|---|---|---|
| Claude Code | SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, PostToolBatch, PostToolUseFailure, Stop, SubagentStart, SubagentStop, PreCompact, PostCompact, SessionEnd | `ZMEM_CTX_BUDGET` default 9000 | plugin install (marketplace) | `autoMemoryEnabled=false` (`~/.claude/settings.json`) | `scripts/refresh_hosts.py` |
| Codex | SessionStart, UserPromptSubmit, PreToolUse (`Bash\|apply_patch`), PostToolUse (`Edit\|Write\|MultiEdit\|NotebookEdit\|Bash\|apply_patch`), Stop, SubagentStart, SubagentStop, PreCompact, SessionEnd | 8000 encoded bytes (launcher cap; `ZMEM_CTX_BUDGET` clamped to it) | `/hooks` TUI approval + `hooks.state` refresh after upgrades | `features.memories`, `memories.use_memories`, `memories.generate_memories` all false (`~/.codex/config.toml`) | checkout install (`registry="checkout"`) |
| ZCode | SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, PostToolUseFailure, Stop | `ZMEM_CTX_BUDGET` default 25000 (launcher path); 9000 non-launcher | plugin cache install (`~/.zcode/cli/plugins/`) | `memoryEnabled` false (`~/.zcode/v2/setting.json`) | `scripts/refresh_hosts.py` |
| Hermes | provider mode has no shell hooks; compatibility mode uses `pre_llm_call` + observational `post_tool_call` | `ZMEM_MCP_TIMEOUT` float, default 8.0 s, clamp 1.0–30.0 | provider plugin dir or compat hooks config | `memory.provider` (`zmem` = provider mode) | gateway restart after config change |

OpenCode host support shipped in 0.154.0 (PR #467); its host facts live in
`opencode-plugin/` — this table covers the four hosts issue #127 scoped.

### Hermes Agent — local (memory provider + reflection hooks)

The provider picks its transport from configuration alone (issue #160):
an explicit `ZMEM_HERMES_MODE` (`local` or `mcp`) wins; otherwise a
nonempty `ZMEM_MCP_URL` selects the MCP-over-HTTP transport and a
resolvable local `skills/memory/scripts/store.py` checkout selects the
local subprocess transport. Availability is path/environment checks only —
a remote-only box with `ZMEM_MCP_URL` set is available with zero socket
probes — and `unavailable_reason()` reports the exact resolution reason.
Every prefetch runs under `ZMEM_HERMES_DEADLINE_S` (default 6.0 s; the
deadline value stays below the manager's 8 s join, and wall time adds a
bounded 1.0 s post-cancel grace — a deadline hit kills the local child or
cancels the MCP coroutine and fails open). The MCP transport resolves its
bearer token as explicit argument > `ZMEM_MCP_TOKEN_FILE` (bare or JSON
`{"token": ...}`) > `ZMEM_MCP_TOKEN`.

Hermes reads/writes the same canonical store via a `MemoryProvider` adapter.
Unlike ZCode/CC/Codex (which use the host adapter + bash hooks), Hermes has
its own first-class memory-provider ABC and a shell-hook system, so the
adapter is native Python: passive recall before each turn, explicit memory
tools (`zmem_add` / `zmem_search` / `zmem_update` / `zmem_invalidate` /
`zmem_supersede` / `zmem_session_start` / `zmem_session_end`), Tier-0 `core.md`
injection, and an optional reflection loop.

Hermes' plugin discovery scans `~/.hermes/plugins/memory/<name>/`, so install
the adapter there. The adapter auto-detects `store.py` relative to its own
location **when installed via symlink or junction** (it follows the link back
into this repo). If you copy instead (the Windows `cp -r` path), the copy
isn't inside the repo, so auto-detection fails silently and the provider stays
inactive — **copy users must set `ZMEM_HOME`** to this repo's checkout path
(see step 5).

1. Clone this repo to a stable path (if you haven't already for ZCode/CC).
2. Symlink or copy the adapter into Hermes' plugin dir:
   ```bash
   # symlink (recommended — stays in sync with this repo, auto-detect works):
   ln -s /path/to/zmem/hermes-plugin ~/.hermes/plugins/memory/zmem
   # or copy (auto-detect BREAKS — you MUST set ZMEM_HOME in step 5):
   cp -r /path/to/zmem/hermes-plugin ~/.hermes/plugins/memory/zmem
   ```
   On Windows (no symlinks without admin): a directory junction
   (`mklink /J %USERPROFILE%\.hermes\plugins\memory\zmem C:\code\zmem\hermes-plugin`)
   preserves auto-detection; a plain copy does not.
3. Enable the provider in `~/.hermes/config.yaml`:
   ```yaml
   memory:
     provider: zmem
   ```
4. (Optional, recommended) Enable the compatibility reflection loop. With
   `memory.provider: zmem` the plugin already registers native
   `post_tool_call` / `pre_llm_call` / `pre_verify` callbacks (issue #163);
   the shell hooks below are the compatibility reflection loop and can run
   BESIDE the native callbacks — install them only if you want the richer
   convention/failure shell behavior too. Find your absolute plugin path
   first:
   ```bash
   python -c "from hermes_constants import get_hermes_home; print(get_hermes_home())"
   ```
   Then add to `~/.hermes/config.yaml` (replace `<hh>` with that path):
   ```yaml
   hooks:
     post_tool_call:
       - command: "python <hh>/plugins/memory/zmem/hooks/zmem-hermes-convention.py"
         matcher: "^(terminal|file_edit|read_file|search_files|write_file|delegate_task)$"
         timeout: 15
     pre_llm_call:
       - command: "python <hh>/plugins/memory/zmem/hooks/zmem-hermes-reflect.py"
         timeout: 15
     pre_verify:
       - command: "python <hh>/plugins/memory/zmem/hooks/zmem-hermes-verify.py"
         timeout: 15

   # Required for the reflection hooks to register without a TTY prompt:
   hooks_auto_accept: true
   ```
   > **`hooks_auto_accept: true` is required.** Hermes gates shell hooks behind
   > a per-`(event, command)` consent prompt on first use. Without this flag
   > (or `HERMES_ACCEPT_HOOKS=1` / `--accept-hooks`), each hook prompts at the
   > TTY once and is **skipped silently** in non-TTY contexts (gateway, cron).
   >
   > The convention/failure hooks record signal on `post_tool_call` (an
   > observational event in Hermes — its results are discarded) and the
   > `pre_llm_call` reflect hook delivers the nudges on the next turn. This
   > split respects Hermes' hook-consumption contract.
5. **If you copied (not symlinked/junctioned) in step 2**, set `ZMEM_HOME` so
   the provider can locate `store.py`. Add to `~/.hermes/.env` (or your
   shell environment):
   ```ini
   ZMEM_HOME=/path/to/zmem
   ```
   Symlink/junction installs skip this — auto-detection handles it.

#### Background prefetch cache (issue #162)

The Hermes provider caches the complete recall envelope for 30 seconds per
(session, normalized query): a fresh hit serves the store-rendered fence
with zero transport calls, and `queue_prefetch` warms likely prompts in the
background — deduplicated per session and fingerprint, with per-session
generations so a session switch never lands a stale envelope.
Already-delivered envelopes are passed through but never cached.
`recall_status()` reports the count delivered by the last recall. A session
switch invalidates the provider cache and pending warm-ups; `reset=True`
additionally clears the store-side delivery ledger for the old session
(local mode — in MCP mode the server-side ledger is not cleared and the
provider logs a warning instead; rewinds never clear the ledger, so
delivered ids stay excluded).

### Hermes Agent — remote (MCP server, different machine on the LAN)

A Hermes agent running on a **different machine** (e.g. a gateway box serving
Telegram/Discord) cannot read this box's `~/.zmem/store.sqlite` directly —
zmem deliberately refuses network-mounted paths (SQLite WAL corruption risk).
Instead, run the **zmem MCP server** on this box (the store host) and point
the remote Hermes at it. The remote gets the same `recall` / `add` / `search`
/ `supersede` / `recent` tools over the network.

**Compatibility handshake (issue #285)** — an authenticated client can call
the `hello` tool to learn the hub's full negotiation identity in one round
trip: `protocol` (major), `event_schema` (envelope schema version),
`capture_policy`, `store_schema`, `embed_profile`, `reranker_profile`,
`zmem_version`, `supported_protocol_majors` (the accepted window), and a
sorted `capabilities` list (auth mode, reservation support, evidence
paging, …). Every other tool accepts an optional
`client_protocol` (your protocol major): a major outside the hub's supported
window is refused on writes and interactive reads with the stable
`protocol_incompatible` error (nothing is stored), while passive reads
(`prefetch`, `session_start`) fail open with the empty envelope and
`reason: "protocol-incompatible"` — distinguishable from `empty-pool`, never
an error. An omitted `client_protocol` is a legacy client, treated as
protocol 1 for one release. (Boundary note: a call that is BOTH malformed
— missing required fields — and protocol-incompatible fails FastMCP's
argument validation before the gate runs; the stable
`protocol_incompatible` token is guaranteed for well-formed calls.) The
unauthenticated `/health` probe stays
minimal by design (liveness only — no version identity).

**Caller deadlines (issue #286)** — every tool except `hello` also accepts
an optional `deadline_ms` (the caller's REMAINING budget, in
milliseconds). The hub bounds queue admission, the store subprocess and
its response reserve by that budget and returns the stable
`deadline_exceeded` error when it expires (an expired call is killed at
the deadline; a write that committed just before the kill is not rolled
back — verify before retrying; an unacknowledged prefetch reservation
left behind commits nothing and TTL-reaps per the T-05 contract; the
same eager-write window exists on `session_start`'s selector leg). Reads
and writes draw from separate concurrency pools
(`ZMEM_MCP_MAX_CONCURRENT_READ` / `ZMEM_MCP_MAX_CONCURRENT_WRITE`), so a
burst of writes cannot starve passive injection; the legacy
`ZMEM_MCP_MAX_CONCURRENT` knob seeds both pools, doubling the aggregate
cap it capped before. Calls without `deadline_ms` keep the fixed legacy
budgets (60 s queue wait, 30 s subprocess).

**On the store-host box** (this machine, with `~/.zmem/store.sqlite`):

```bash
pip install -r hermes-plugin/server/requirements.txt   # mcp>=1.28.1,<2.0.0, uvicorn

# Generate a strong token:
python -c "import secrets; print(secrets.token_hex(32))"

# Start the server (auto-detects your LAN IP; refuses 0.0.0.0 by default):
ZMEM_MCP_TOKEN=<the-generated-secret> \
  python hermes-plugin/server/mcp_server.py --port 8765
```

**On the remote Hermes box**, add to `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  zmem:
    url: "http://192.168.1.X:8765/mcp"
    headers:
      Authorization: "Bearer <the-same-secret>"
    timeout: 30
```

The remote Hermes auto-discovers `mcp__zmem__recall`, `mcp__zmem__add`, etc.
No zmem checkout or plugin install needed on the remote box.

> **Security:** the Bearer token is the only authentication — generate a long
> random secret. Over plain HTTP on a trusted LAN the token travels in
> cleartext; for untrusted networks use TLS (`--tls-keyfile` / `--tls-certfile`,
> which must be provided together, or a reverse proxy). The server refuses to
> start without a token and refuses wildcard binds unless
> `ZMEM_MCP_ALLOW_INSECURE_BIND=1` is set. For Windows persistence, register
> the server as a Scheduled Task (`New-ScheduledTaskAction -Execute python.exe
> -Argument "hermes-plugin/server/mcp_server.py --port 8765"`) or wrap it with
> [nssm](https://nssm.cc/); set `ZMEM_MCP_TOKEN` and `ZMEM_HOME` as system env
> vars.
>
> **Limitation (shipped):** the remote Hermes gets explicit `mcp__zmem__*`
> tools AND the passive prefetch — with Hindsight still enabled as
> `memory.provider`, the `pre_llm_call` shell hook (issue #71 A) fetches a
> `--no-bump` `session_start` prefetch over MCP before the model sees the
> turn. Kill the MCP server or the token and the turn proceeds without
> injection (fail-open).

**Remote passive prefetch (issue #71 A)** — on the remote Hermes box:

1. Install the `mcp` client library (REQUIRED — without it prefetch fails
   open silently): `pip install -r hermes-plugin/server/requirements.txt`
   (same file the store host uses for the server).
2. Copy the hook and EVERYTHING it resolves at runtime. Two supported
   layouts:
   - **Preferred:** copy the full checkout subset — `hermes-plugin/`
     (including `server/mcp_client.py`, which the prefetch subprocess
     invokes) and `skills/memory/scripts/` in full (the query-context lane
     additionally imports `ops_tokens` + `storelib`, and correction capture
     imports `corrections`). Keep the relative layout
     (`hermes-plugin/hooks/` next to `skills/memory/scripts/`).
   - **Minimal:** copy only `hermes-plugin/hooks/` +
     `hermes-plugin/server/mcp_client.py` +
     `skills/memory/scripts/{host.py,correction_queue.py,corrections.py}` —
     passive prefetch and correction capture work; the local query-context
     recall lane silently degrades to no-op (fail-open) without
     `ops_tokens`/`storelib`.
   Copy installs that break the relative layout must set `ZMEM_HOME`.
3. Wire the hook in `~/.hermes/config.yaml` (same `hooks:` block as the
   local install above — the `pre_llm_call` entry is the prefetcher) and set
   the remote env:
   ```ini
   ZMEM_MCP_URL=http://192.168.1.X:8765/mcp
   ZMEM_MCP_TOKEN=<the-same-secret>
   # optional: ZMEM_MCP_NAMESPACE=project:github.com/owner/repo  (else the
   # server default user:global), ZMEM_MCP_TIMEOUT=8
   ```
   **Scoped-token deployments MUST set `ZMEM_MCP_NAMESPACE`** (issue #71
   review): the server rejects a namespace the token is not scoped for, and
   an unset namespace resolves to `user:global` — name a namespace the token
   allows or every prefetch fails open.
4. `hermes mcp test zmem` must still discover the tools; if a running
   gateway must be restarted to load a config change, that is a Hermes
   runtime behavior — one restart, documented here. Caveat: upstream
   `pre_llm_call` is documented to fire in CLI and Gateway modes, but
   gateway-mode firing is being verified upstream (zmem issue #96); zmem's
   local delivery rides the same event, so a gateway-mode gap would affect
   both equally.

Remote corrections (issue #71 D): the same hook also captures user
corrections ("No, use X") into the remote box's own sidecar queue
(`~/.zmem/queue/` on that box) for review by the closeout skill there —
hooks never write the store over MCP. Corrections use the same namespace
chain as the prefetch (`ZMEM_MCP_NAMESPACE` → `ZMEM_NAMESPACE` →
`user:global`). In remote or MCP mode a namespace that looks like a credential is
refused with one stderr line (`namespace_secret_like`).
`ZMEM_HERMES_CORRECTIONS=0` disables.


#### Hermes adapter env vars

Paths / store resolution:

| Var | Purpose | Default |
|-----|---------|---------|
| `ZMEM_HOME` | Path to the zmem checkout (where `store.py` lives). **Required for copy installs;** optional for symlink/junction. | — |
| `ZMEM_DATA` | Override the store data directory (holds `store.sqlite` + `core.md`). | `~/.zmem` |
| `ZMEM_STORE` | Override the store SQLite path directly (wins over `ZMEM_DATA`). A **bare filename** (`ZMEM_STORE=store.sqlite`) is kept verbatim by `host.resolve_store_path` — a relative path resolved against the process working directory, with no directory qualification of its own (the store lands wherever the process runs) — so operators must provide a directory-qualified path (e.g. `<dir>/store.sqlite`). | — |
| `ZMEM_BACKUP_DIR` | Override the directory snapshots are written to (`store.py backup`). Off-volume recommended for drive-loss protection. | `<store dir>/backups` |
| `ZMEM_CORE_MD` | Override the Tier-0 `core.md` path directly (wins over the store-dir default). | `<data dir>/core.md` |
| `ZMEM_SKILLS_DIRS` | Replaces the default skills directories used by skill promotion (`;`-delimited on Windows, `:` elsewhere). The default is the `skills` directory of Codex, Claude Code, ZCode and OpenCode, plus that of a `CLAUDE_CONFIG_DIR` that names an existing directory. | derived |
| `ZMEM_PROMOTION_REVIEW_DIR` | Directory holding promotion-review artifacts (the `promote` flow). | derived |

Namespace / host:

| Var | Purpose | Default |
|-----|---------|---------|
| `ZMEM_NAMESPACE` | Force a namespace for the local provider (e.g. `project:myrepo`). Default derives from the git remote. | derived |
| `ZMEM_HOST` | Identify the host adapter (`zmem` / `claude` / `codex`) for host-specific gating (Tier-0 injection, native-memory nudge). | derived |
| `ZMEM_TIER0` | Tier-0 gating mode: `zmem` (inject core.md + AGENTS.md) vs `native` (CC native memory). | derived |
| `ZMEM_PROXY_FORGE_HOST` | Forward the local provider's tools through a host adapter's forge endpoint. | unset |
| `ZMEM_BASH_PATH` | Path to a bash binary (used when the default `bash` is not on PATH, e.g. some Windows setups). | `bash` |

Maintenance cadence (the session-start hook runs `backup --if-due`, `consolidate`, and `sweep` on these cadences):

| Var | Purpose | Default |
|-----|---------|---------|
| `ZMEM_BACKUP_INTERVAL_DAYS` | `backup --if-due` runs at most once per this many days. | `1` |
| `ZMEM_BACKUP_RETENTION` | Number of snapshots kept by `backup --retention`. | `7` |
| `ZMEM_CONSOLIDATE_MIN_INTERVAL_DAYS` | Minimum days between consolidate runs (unless `--force` or growth exceeds the threshold). | `7` |
| `ZMEM_CONSOLIDATE_GROWTH_THRESHOLD` | Consolidate runs early if live rows grew by at least this fraction since the last run. | `0.20` |
| `ZMEM_SENTINEL_SWEEP_DAYS` | `sweep` prunes per-session cooldown markers older than this many days. | `7` |
| `ZMEM_BG_LOG` | Set `0` to send session-start maintenance output (consolidate/backup/sweep) to `/dev/null` instead of `<data dir>/zmem-bg.log`. | `1` |
| `ZMEM_SESSION_CADENCE` | Set `0` to skip the session-start hook's 15s background-maintenance sleep entirely (issue #351: tests, canaries, and CI set this so a hook run cannot stall a bounded runner). Only the trimmed literal `0` is honored; any other value keeps the sleep. | — |

Consolidate / recall / dedup tuning:

| Var | Purpose | Default |
|-----|---------|---------|
| `ZMEM_CONSOLIDATE_THRESHOLD` | Cosine similarity above which two memories consolidate (embedding mode). | `0.80` |
| `ZMEM_CONSOLIDATE_LEXICAL_THRESHOLD` | Jaccard token-overlap threshold used in the no-embeddings lexical fallback. | `0.60` |
| `ZMEM_DEDUP_THRESHOLD` | Cosine similarity above which an incoming memory is deduped against an existing one. | `0.85` |
| `ZMEM_UPDATE_FOLD_THRESHOLD` | Update-path dedup fold gate (issue #472). Default `1.0`: an `update` only folds when its content is NORMALIZED-EXACT (content equality — never similarity; distinct strings can share an embedding) and every other update lands as its own live row with a skip notice. A value below `1.0` opts into near-duplicate folding: a semantic candidate then folds only above BOTH this knob and `ZMEM_DEDUP_THRESHOLD` (the detector's floor; the exact-content lane is exempt from both thresholds), and every non-exact fold discloses the content drop on stdout and in `update --json`'s `warnings`. Malformed values (non-numeric, non-finite, <= 0) refuse the update (exit 2) before anything is written. Locality: the knob is read from the applying engine's environment only — it does not travel with queued ops in remote/fleet mode (a hub applies queued updates under the HUB's own knob and engine version), and a malformed hub-side value surfaces there as a content-free `store_refused` receipt. The knob does not gate `update --no-dedup`. Calibration caveat: near-dup thresholds tuned on the deterministic test profile may not transfer to MiniLM — measure before lowering. | `1.0` |
| `ZMEM_CTX_BUDGET` | Approx byte budget for the Tier-1 pack / context payload. Host-dependent when unset: `25000` (ZCode) vs `9000` (Claude Code). On Codex the envelope is capped at `8000` (approx 2000 tokens, a 20% margin under Codex's 2,500-token hook-output spill limit; dense multi-byte content such as CJK tokenizes at fewer chars/token, so it has less real headroom); an operator-set value on Codex is clamped to the cap with a stderr warning. | `25000` / `9000` / codex cap `8000` |
| `ZMEM_INJECT_TOKEN_BUDGET` | Token budget (default 1500, 4 chars/token heuristic) for hook/session_start memory injection: bullet admission stops at the budget, `decision`/`constraint` rows are never dropped, lowest-score `signal=none` rows drop first (issue #65, 10.9). | `1500` |

Capture:

| Var | Purpose | Default |
|-----|---------|---------|
| `ZMEM_CAPTURE` | Global fail-open capture switch. Only a trimmed `0` disables the failure, convention, Stop, SubagentStop, and Hermes compatibility surfaces before payload parsing or state access, and correction capture in remote mode. Audits and probes set `ZMEM_CAPTURE=0`; empty, whitespace, `false`, and `00` remain enabled. | `1` |
| `ZMEM_CAPTURE_MODE` | Capture policy for writes: `manual` (advisory secret warnings only, trusted local use) or `auto` (redact secret-like content, refuse secret-like provenance — the MCP/network default). Unset = `auto` for explicit `store.py add`/`update` writes (the issue-#288 capture-intent default) and `manual` for the ingest path; the MCP/network default stays `auto`. In remote mode, `off` also stops correction capture. | `auto` (CLI add/update) / `manual` (ingest) |
| `ZMEM_CONVENTION_INTERVAL` | Legacy cadence for the Hermes convention-compatibility hook only. It does not control the commit-only `zmem-convention-capture.sh` prompt. | `10` |
| `ZMEM_CONVENTION_ROW_CAP` | Bound on retained parseable `*_convention_count_*` meta rows enforced by the hermes convention writer itself (issue #446) — a Hermes-only host (no launcher sweep) bounds its own rows. Accounting: the current session's parseable row consumes one slot and is never deleted; retained non-current rows are pruned oldest-first (`last_seen`, then key) down to the cap; a first write for a NEW session at an exactly-cap population prunes one extra row so the post-write total stays at the cap; malformed rows are never deleted (operator-inspection contract) and sit outside the cap arithmetic. When the prune runs (family count above the cap) it ALSO applies the sweep's age rules — non-current rows older than `ZMEM_SENTINEL_SWEEP_DAYS` (default 7) and every non-current legacy integer row are deleted regardless of the cap value; raising the cap above the family population suppresses the prune entirely, so a Hermes-only host with no launcher sweep retains stale rows until the population crosses the cap. Invalid/negative values fall back to the default; `0` is a valid aggressive setting. Hot path: one indexed key-only count plus a point key-lookup per convention call; when the count exceeds the cap the classification pass re-runs (prefix-range scans over the family plus per-row parsing, inside a ~1s-timeout write transaction under the maintenance lock) and is idempotent — a population held above the cap by undeletable rows re-classifies each call and writes nothing. | `64` |

Embedding model (the model file is gitignored; these control how/whether it is obtained):

| Var | Purpose | Default |
|-----|---------|---------|
| `ZMEM_MODEL_AUTODOWNLOAD` | Set `1` to attempt a lazy download of the embedding model when absent. Defaults to `0` (off; the download is opt-in and the CI sets it to `0`). | `0` |
| `ZMEM_MODEL_URL` | URL fetched for the lazy download. The default Xenova export is NOT byte-identical to the pinned checksum (`_MODEL_SHA256` in `embeddings.py`, a deliberately hard-coded trust root — there is no env override for it); see the PLAN.md §7-P10 known gap. | Xenova HF URL |
| `ZMEM_MODELS_DIR` | Override the directory holding `minilm.onnx` (+ tokenizer/config). | `<checkout>/skills/memory/models` |
| `ZMEM_EMBEDDING_WORKER` | Set `1` to use the [local embedding worker](docs/EMBEDDING-WORKER.md) for recall queries. | Off |
| `ZMEM_WRITE_EMBEDDING_WORKER` | Set `1` to use the local embedding worker for eligible write vector preparation. If it is unavailable, the writer tries local inference before opening the database transaction. | Off |
| `ZMEM_EMBEDDING_WORKER_DIR` | Absolute path to the worker's private discovery directory. Use the same path in the worker and recall client. | `~/.zmem-embedding-worker` |
| `ZMEM_EMBEDDING_WORKER_TRACE` | Set `1` to report successful worker use on stderr. Fallback reasons are reported by default. | Off |

MCP server:

| Var | Purpose | Default |
|-----|---------|---------|
| `ZMEM_MCP_TOKEN` | Bearer token for the MCP server. **Required to start the server** unless `ZMEM_MCP_TOKENS_FILE` is set (the per-machine token map, which takes precedence). | — |
| `ZMEM_HERMES_MODE` | Explicit Hermes provider transport override (issue #160): `local` or `mcp`. Explicit `local` requires a resolvable local store (never falls back to MCP); any other nonempty value is invalid. Unset = auto (`ZMEM_MCP_URL` or `ZMEM_REMOTE_URL` → mcp, else local store). | — |
| `ZMEM_HERMES_DEADLINE_S` | Hermes provider prefetch deadline in seconds (issue #160). Nonnumeric, nonfinite, zero, negative, and `>= 8.0` values resolve to `6.0` with one stderr warning. | `6` |
| `ZMEM_MCP_URL` | Remote mode (issue #71 A): point the Hermes `pre_llm_call` hook at the LAN MCP server; the passive prefetch rides `session_start` (`--no-bump`). Unset = local-store mode. | — |
| `ZMEM_REMOTE_URL` | Fleet remote mode (issue #287, Workstream T PR 8): point EVERY harness launcher hook (Claude Code, Codex, ZCode) at the hub's MCP endpoint. The per-machine broker (`skills/memory/scripts/fleet/`) resolves namespace/session/Tier-0 client-side, calls the hub with a propagated deadline and reservation, and sends Stop/SubagentStop failure evidence as bounded redacted data (`stop_evidence`); a project name that looks like a credential is refused in every automatic capture, these failure reports included, with the reason `namespace_secret_like` (see `docs/FLEET.md`); unreachable hubs fail open with the distinct `hub-unreachable` reason in `<data dir>/broker-log.jsonl`. Unset = the unchanged local path for every hook. `ZMEM_MCP_URL` stays the Hermes-side alias (either selects the MCP transport). | — |
| `ZMEM_OPQUEUE_MAX_BYTES` | Fleet op-queue size bound (issue #288): enqueue REFUSES loudly when the per-principal queue file exceeds this — never a silent drop. Expired entries (age bound) are reaped first. | `10485760` |
| `ZMEM_OPQUEUE_MAX_AGE_DAYS` | Fleet op-queue age bound (issue #288): entries older than this are reaped on enqueue. | `7` |
| `ZMEM_MCP_TIMEOUT` | Prefetch subprocess timeout in seconds (the hook itself allows 15). | `8` |
| `ZMEM_MCP_NAMESPACE` | Namespace for the remote prefetch, correction capture, and query-context recall when `ZMEM_NAMESPACE` is unset (empty → server default `user:global`). **Required for scoped-token deployments** — name a namespace the token allows. | — |
| `ZMEM_MCP_DEFAULT_NS` | Opt-in configured default namespace for MCP `add` when the client omits it (issue #71 C; `user:global` otherwise — never a near-miss form like `global`). | — |
| `ZMEM_AUTO_REKEY` | `0` disables the automatic near-miss namespace rekey on store open (issue #71 C; `--no-auto-rekey` per invocation). | `1` |
| `ZMEM_HERMES_CORRECTIONS` | `0` disables Hermes correction capture on `pre_llm_call` (issue #71 D; default ON for parity with the other hosts). | `1` |
| `ZMEM_TRANSCRIPT` | Exact operator-selected Claude transcript file for provenance lookup. The file must be regular and its configured basename must match the relative source reference. | — |
| `ZMEM_AGENT_TRANSCRIPT` | Exact operator-selected Claude agent transcript file for provenance lookup, with the same basename and regular-file checks as `ZMEM_TRANSCRIPT`. | — |
| `ZMEM_CODEX_MEMORY` | Codex `MEMORY.md` path for `mine-history --source codex` and exact-file provenance lookup. | `~/.codex/MEMORY.md` |
| `ZMEM_HERMES_SESSIONS` | Hermes session-JSONL root for `mine-history --source hermes` (issue #71 I). | `~/.hermes/sessions` |
| `ZMEM_MCP_TOKEN_FILE` | Path to a file containing the token (alternative to `ZMEM_MCP_TOKEN`). A bare text file is an UNSCOPED operator token (full access). A JSON file `{"token": "...", "namespaces": ["project:x", "user:global"]}` scopes the token: requests outside the allow-list fail closed with the stable `namespace_not_allowed` error, and scoped tokens must pass an allowed namespace explicitly on every read (issue #65, 10.2). Omitting `namespaces` — or setting it to `null` — means an UNSCOPED operator token (full access), exactly like a bare text file. | — |
| `ZMEM_MCP_TOKENS_FILE` | Path to a JSON map of per-machine principals (fleet mode, issue #281): `{"<token>": {"principal": "web01", "host": "web01", "harness": "claude", "namespaces": ["project:x"]}, ...}`. Takes precedence over `ZMEM_MCP_TOKEN` / `ZMEM_MCP_TOKEN_FILE`. `principal` must be unique across entries; `host`/`harness` are required and are stamped server-side as `host:`/`agent:` tags on every write (client-supplied ones are stripped); `namespaces` absent = unscoped; `revoked: true` (or removing the token) takes effect on the next request after a map reload — any change to the file's mtime, including a rewind from an mtime-preserving restore (checked at most once a second), or SIGHUP where available; no restart. Entry keys are allow-listed: an unrecognized field name is a hard startup error (a typo must never silently widen a principal or keep a revoked credential live), and two keys that normalize to the same token are refused. An unreadable/invalid RELOAD keeps the previous map (a corrupt rewrite defers pending revocations until a valid rewrite lands; logged as `zmem_mcp_principal_map_reload_failed` (an unreadable path logs `zmem_mcp_principal_map_stat_failed`)), and until then `apply_ops` refuses each batch with the retryable reason `principal_map_unavailable`; a malformed map at STARTUP exits 2. A PERMISSION drift fails closed everywhere (issue #406): at startup the load exits 2; on SIGHUP reload the refusal raises out of the signal handler and terminates the process; on the per-request once-per-second mtime/permission check the hub logs `zmem_mcp_principal_map_permission_refused` and terminates with `os._exit(2)` — deliberately uncatchable, because the ASGI layer (uvicorn) swallows exceptions into HTTP 500s and would otherwise keep serving the exposed map (a chmod does not change content, so keeping the previous map keeps serving the exposed credentials; the supervisor's restart then hits the startup refusal until `chmod 600` / `icacls <map> /inheritance:r /grant "<hub-account>":F` fixes it; the Windows Scheduled Task stops after its RestartCount budget). `doctor --fleet` (run before upgrading a fleet) fails the fleet-principal check naming the offending shape (POSIX mode bits; Windows DACL: Everyone, BUILTIN\Users, or Authenticated-Users allow ACEs; NULL or absent DACL; or an inspection failure — matching what `install-hub.sh` (mode 0600) and `install-hub.ps1` (no broad allow ACE) enforce at creation). `capabilities` (`read`, `passive`, `write`, `mutate`, `admin`) is enforced on the issue-#288 apply-ops route (`update`/`supersede`/`invalidate` require `mutate` or `admin`; revoked/unknown deny); #283 shipped namespace-allow-list selection in 0.105.0. | — |
| `ZMEM_MCP_ALLOW_INSECURE_BIND` | Set to `1` to allow `0.0.0.0` / `::` (and IPv4-mapped) wildcard binds. | unset |
| `ZMEM_MCP_MAX_CONCURRENT` | Legacy cap on simultaneous `store.py` subprocesses the MCP server will run (overload protection). With the issue #286 split pools this seeds BOTH per-pool bounds when they are unset; a specific per-pool var wins. | `8` |
| `ZMEM_MCP_MAX_CONCURRENT_READ` | Cap for the passive/interactive READ pool (recall, search, recent, evidence, prefetch, session_start) — a burst of writes cannot starve injection (issue #286). Specific value wins over `ZMEM_MCP_MAX_CONCURRENT`. | `8` |
| `ZMEM_MCP_MAX_CONCURRENT_WRITE` | Cap for the WRITE pool (add, update, supersede, invalidate, session_end, prefetch_ack) (issue #286). Specific value wins over `ZMEM_MCP_MAX_CONCURRENT`. | `8` |
| `ZMEM_MCP_QUEUE_TIMEOUT_S` | How long a queued tool call waits for a concurrency slot before returning an overload error (a call carrying `deadline_ms` instead gives up at its own remaining budget and returns the stable `deadline_exceeded` error). | `60` |
| `ZMEM_MCP_RESIDENT_READER` | Set to `1` so that the hub's `get_memory` reads through one resident child process, not one `store.py` process for each read (issue #634). No other tool uses it. The first read goes to `store.py` and starts the child; so does each read that the child cannot do. See `docs/FLEET.md`. | unset |

> **Performance characteristics (inherent, not bugs):** `store.py backup` is
> O(store size) by nature — SQLite's Online Backup API copies the live database
> page-by-page. This is mitigated by the `--if-due` cadence (the session-start
> hook only snapshots once per `ZMEM_BACKUP_INTERVAL_DAYS`). Separately, the
> launcher's `fitEnvelope` content truncation is O(n log n) in content length
> (it binary-searches a truncation point, re-serializing the envelope each
> iteration), but only ever runs on content already over the context budget — a
> rare path bounded by `MAX_CONTENT_CHARS`. Neither is a defect; both are noted
> here so operators can reason about steady-state cost. (#37 L19/L20)

#### Decision attribution and the miss-rate matrix (issue #153)

Passive decision lines carry an additive attribution suffix after `moment=`:
`lane=<lane> ver=<manifest-semver> t_ms=<nonnegative-rounded-ms>`. The exact
closed lane vocabulary is `claude`, `codex`, `zcode`, `deepseek`,
`hermes-provider`, and `hermes-compat`. Runtime moments are `session_start`, `user_prompt`,
`pretool`, `subagent`, and `precompact`. The exact silent-reason vocabulary is
`empty-pool`, `omitted`, `below-bar`, `budget-drop`, `below-relevance`,
`already-delivered`, and `expired`; `expired` names a pool that was eligible
before the live-expiry gate drained it (issue #174). The decision line can
additionally carry `reason=store-error` — the transport token for a store
child that exited nonzero (e.g. a partial-upgrade store rejecting an
unknown flag) — or `reason=envelope-error` — the transport token for a
store child that exited zero whose stdout was not a JSON envelope (a
corrupted output channel of the same version-skew family, issue #435).
Both are transport classifications emitted by the hook body, the
hermes-provider lane, and the hermes MCP server's session prefetch,
never a store-side silent reason, and miss-rate
reporting excludes them from the
missed count like the other negotiation refusals. `reason=injected` is the successful
decision, while `reason=disabled` is the separate passive-injection kill-switch
marker.

The field order is stable: historical fields through `sid=` and `moment=`
come first, then optional `lane=`, `ver=`, and `t_ms=`, followed by historical
additive tails such as `arms=`, `batch=`, `tools=`, `paths=`, and margin fields.
`ver=` and `t_ms=` are atomic: a valid release manifest and a nonnegative
rounded `perf_counter` duration are both required for an enriched line. If a
writer cannot load a valid manifest, it preserves the complete legacy line and
omits the attribution suffix. `lane=` is optional for compatibility callers;
when present it must be one of the closed values above. A lane-less enriched
line remains visible in aggregate statistics but is not assigned to a named
matrix cell.

`already-delivered` means the pre-delivery ledger had nonempty candidate ids
but the post-ledger pool is empty; it outranks relevance/bar/omitted/empty-pool
classification after `budget-drop`. Empty pre- and post-ledger pools remain
`empty-pool`. The legacy parser still accepts lines without attribution. If a
line contains any attribution token, it must have a valid `ver=` semver and a
decimal, nonnegative `t_ms=`; malformed enriched lines are refused. `moment=`
remains open for older compatibility values, including
`session_start_compact`, which is aggregate-only.

The report projection is a deterministic, zero-filled 20-row matrix: the five
closed lanes crossed with the four report moments `session_start`,
`user_prompt`, `pretool`, and `precompact`, sorted by `(lane, moment)`. The
runtime `subagent` moment, lane-less lines, and other compatibility moments
remain available in aggregate counts but are intentionally excluded from this
named 5x4 matrix. The Hermes provider writes `hermes-provider`; the remote
compatibility path writes `hermes-compat`. Invalid explicit compatibility lanes
are rejected with structured status 2 before store work, while an absent lane
is omitted for legacy callers.

### Local directory (for testing / air-gapped)

1. Clone or copy this repo to a stable path.
2. In ZCode or Claude Code: point the plugin discovery/marketplace flow at the
   local directory instead of the GitHub URL.
3. Install + enable.

### Upgrade

The host tool (ZCode / Claude Code / Codex) discovers new versions by comparing
the `version` field in your installed plugin manifest against the marketplace
entry. The configured Release App opens a release PR for maintainers to
[prepare and review](docs/release-please.md). The release proposal job waits for
the publisher in the [Release workflow](.github/workflows/release.yml) to
successfully reconcile `main`. The publisher checks manifest parity, the matching
[CHANGELOG section](CHANGELOG.md), and release evidence on the exact main
commit before publishing the tag, notes, and verified manifest asset.

The publisher rejects partial version bumps, a missing matching changelog
section, duplicate release headings, or headings that are not newest-first in
descending version order. A normal merge with no version bump creates no new
release candidate, though the workflow run can still reconcile a previously
pending candidate. If no candidate is ready after reconciliation, no new
release is published. For an irreparably invalid merge, follow the
[unpublished candidate recovery procedure](docs/release-please.md#recover-an-unpublished-candidate).

To pick up a new release:

1. Re-run the same install/discovery flow you used above (the GitHub URL or the
   marketplace source). The host tool sees the higher `version` and offers the
   update.
2. Reinstall / update the **zmem** plugin and restart your session.

Notes:

- Plugin caches **pin a version directory** (e.g.
  `.../cache/zmem/zmem/<version>/`). A cache for an older version is not
  overwritten by a bump — it coexists until the host tool refreshes it, so after
  upgrading confirm the active path points at the new version directory.
- The plugin has no built-in "update available" notifier of its own; update
  signalling is handled entirely by the host tool's plugin manager comparing the
  marketplace `version` field.
- To pin a specific version, install from a checked-out git tag rather than the
  rolling `main` branch.

#### Detecting served-code drift and forcing a refresh (issue #107)

A version string cannot tell you which code is actually running: a partially
refreshed plugin cache can serve different bytes under the same `version`. Since
0.17.0 every release ships `release-manifest.json` — a sha-256 content hash of
the runtime surface (`hooks/**`, `skills/memory/scripts/**`,
`skills/memory/references/**`, `skills/**/SKILL.md`,
`hermes-plugin/**`, `scripts/**` — the last joined in 0.18.0 so the canary is
integrity-visible — plus every version-bearing host manifest
`plugin.json`/`plugin.yaml`/`marketplace.json` outside the test fixtures,
discovered by name since issue #359 so a tampered manifest is drift-visible),
committed at the repo root and attached to the GitHub
Release. zmem compares the served tree against it in two places:

- **`doctor`** — the `served-drift` check reports `matched` (pass), `drifted`
  (warn, with the first 10 differing paths and both digests), or `unknown`/skip
  when the tree has no manifest (pre-0.17.0 caches, dev checkouts).
- **Session start** — on the first hook decision of a session, a drifted tree
  appends one line to `zmem-bg.log`
  (`zmem-drift served=<sha8> release=<sha8> files=<n>`) and shows the OPERATOR a
  `systemMessage` notice (never model context; it fires even with
  `ZMEM_INJECT=0`). Detection is log-only and never blocks a hook, and runs at
  most once per session id — each session id gets its own
  `.drift-checked-<key>` marker file in the data dir (the key appends a short
  hash of the full session id so distinct sessions can never collide), and
  hosts that supply no session id share one marker, so such boxes log at most
  one drift line total until the marker is cleared. Markers are reaped by the
  session sweep after the standard sentinel TTL (7 days,
  `ZMEM_SENTINEL_SWEEP_DAYS`), like the capture/convention prompt markers.
  Since 0.152.0 (issue #213) the notice survives budget saturation via a
  guarded co-fit retry — the content is re-fitted at the budget minus the
  message's encoded marginal size — under a content-wins floor: a retry that
  would leave less than 256 bytes of content drops the notice and keeps the
  full-budget content fit.

To force a refresh per host when doctor reports drift:

1. **Transactional refresh (recommended)**: from the release checkout, run:

   ```text
   python scripts/refresh_hosts.py --checkout <checkout> --hosts codex,claude,zcode --report <report-path>
   ```

   The four public flags are `--checkout`, `--hosts`, `--report`, and
   `--dry-run`. Omitting `--hosts` refreshes `codex,claude,zcode` in that order.
   Add `--dry-run` to perform the complete checkout, registry, marketplace, and
   digest validation without changing any cache, registry, or marketplace path;
   only the requested report is written.
2. **ZCode / Claude Code / Codex**: re-run the install/discovery flow from the
   top of this README (or your marketplace update) and restart the session;
   then confirm the active cache path changed.
3. **Manual cache mirror** (robocopy/rsync flows): re-mirror the release tag's
   tree into the cache dir — a partial mirror is exactly what drift detects.
4. Verify: `python <plugin-root>/skills/memory/scripts/doctor.py` shows
   `served-drift ... pass (matched)`, and no new `zmem-drift` line appears in
   `zmem-bg.log` on the next session start.

#### Host refresh paths, reports, and recovery (issue #184)

The refresh command mirrors one checkout into version-pinned host directories:

- **Codex**: `~/.codex/plugins/cache/personal/zmem/<version>/`.
- **Claude Code**: `~/.claude/plugins/cache/zmem/zmem/<version>/`, with the
  registry at `~/.claude/plugins/installed_plugins.json`. When
  `CLAUDE_CONFIG_DIR` is set, both are under that directory in place of
  `~/.claude`. The directory must already hold the registry, and it must not
  be reached through a symlink. Its registry must list zmem, or the refresh
  of every selected host fails. Use a full path: Claude Code does not
  expand `~`. A scheduled refresh needs the variable in its own environment.
- **ZCode**: `~/.zcode/cli/plugins/cache/zmem/zmem/<version>/`, with the
  registry at `~/.zcode/cli/plugins/installed_plugins.json` and the checkout's
  `marketplace.json` plus `.claude-plugin/marketplace.json` copied into the
  `~/.zcode/cli/plugins/marketplaces/zmem/` clone.

The JSON report records the validated `checkout`, release `version`, 40-character
`gitCommitSha`, ordered `hosts`, aggregate `mismatchCount`, and overall `ok`
result. Each host record contains `host`, `cacheRoot`, `registryPath`,
`marketplacePaths`, `beforeDigest`, `afterDigest`, `status`, and `mismatches`.
The digests cover the served runtime surface; a successful run has
`mismatchCount: 0`, `ok: true`, and no per-host mismatches. A failure records
actionable mismatch text and returns nonzero.

A destination that already matches what would be written is left untouched: a
cache must equal the staged mirror exactly (same files with case-sensitive
paths, raw-byte-equal, no links; `.git`, `graphify-out`, `__pycache__`, `.pyc`,
and `.pyo` are ignored as in the mirror, and Claude Code's root-level
`.in_use/` liveness-marker directory is ignored only for Claude caches, but not
`.orphaned_at`), and a
registry or marketplace file must hold the exact staged bytes. A host with
nothing to change reports `status: "unchanged"` (otherwise `"refreshed"`;
`"dry-run"` and `"failed"` are unchanged), so an up-to-date run no longer
renames the live cache. Any cache difference still replaces the cache
directory and can still fail on Windows while a session holds files open in it; a version
bump installs beside the old version directory instead.

Refresh is fail-closed. It validates every requested host, registry shape,
release manifest, staged copy, marketplace source, and digest before the first
destination replacement.
Because the version-bearing host manifests are part of the hashed release surface (issue #359), a checkout whose manifests were edited without a corresponding `release_gate.py --emit-manifest` re-emit is REFUSED by the refresh's verification — re-emit and commit first, then refresh. During commit it backs up every existing destination
and atomically replaces staged paths. If staging, replacement, digest
verification, or report writing fails, it restores every preimage, removes
newly installed paths and staging/backup residue, writes a failure report when
possible, and leaves the prior host state intact. A dry run never creates a
cache, registry, or marketplace destination.

The external scheduled operator script
`<codex-scripts-root>\update-zmem.ps1` must run this refresh before any host
installer or discovery mutation (including `codex plugin add`). The refresh is
the recoverable boundary: only after it exits successfully may the operator
perform installer side effects. The script should use an absolute `python.exe`,
all three hosts, an explicit dated report path, and a 600-second bounded
process; fail-fast handling must propagate a nonzero refresh exit and skip
installer commands so a failed refresh cannot leave a partially updated host.
The updater is operator-local and untracked here, so deployments that still
run `codex plugin add` first must be reordered before use; the direct refresh
command above is the safe fallback.

Release maintainers: regenerate the manifest with
`python scripts/release_gate.py --emit-manifest` and commit it with the release;
the Release workflow runs `--verify-manifest` and refuses to publish a release
whose manifest does not describe its own tree. Run
`python scripts/release_gate.py --verify-manifest` locally as the pre-push
check on any release-prep branch (a manual `gh release create` bypasses the
workflow's verify, so verify before you push).

## Project-level memory

On ZCode, ZMem injects `<repo>/AGENTS.md` if present — this is project-level
Tier 0. On Claude Code, `AGENTS.md` is **not** injected by ZMem; CC already has
its own always-on project-level memory (`CLAUDE.md`), and injecting both would
double up the same tier. Copy
[`templates/AGENTS.md.template`](templates/AGENTS.md.template) into each repo
where you want project-scoped conventions (ZCode only), and fill it in
(build commands, gotchas, standards). This file is repo-owned, not plugin-owned.

## Usage

The SessionStart hook injects a ready-to-run store command into context each
session — the shell-quoted interpreter the hook resolved, then the `store.py`
path. Run it as-is, or substitute any resolved interpreter for `<interpreter>`
below (`py -3` on Windows). Common operations:

```bash
# Recall relevant lessons before a task (scoped to current project)
<interpreter> <store.py> recall --query "FTS5 sqlite" --namespace "project:myrepo"

# Capture a lesson (signal=test means a test verified it)
<interpreter> <store.py> add \
  --namespace "project:myrepo" --type lesson \
  --content "This repo uses pytest, not unittest." \
  --tags "python,testing" --signal test

# See what's stored
<interpreter> <store.py> list --namespace "project:myrepo"
<interpreter> <store.py> stats

# Tombstone a stale lesson (keeps history)
<interpreter> <store.py> supersede --id <uuid> --reason "no longer applies"

# Capture an expiring environment fact (v15 `state` type, issue #173)
<interpreter> <store.py> add \
  --namespace "project:myrepo" --type state \
  --content "staging api base url is https://staging.example.com/v2" \
  --tags "env,endpoint" --signal none --expiry-class endpoint
```

### Bounded list and recall previews

Use `--json` with any of `--max-total-rows`, `--max-response-bytes`,
`--max-render-tokens`, `--ids-only`, or `--cursor` to request a page
instead of an ordinary interactive list or recall.

```bash
<interpreter> <store.py> list --namespace project:myrepo --json \
  --ids-only --limit 20 --max-response-bytes 8192
```

A page returns `results`, `revision`, `omitted_count`, and `next_cursor`.
Reuse the same query, namespace, and visibility options on the next request.
You can change the page size and budgets. Restart without a cursor after a
`stale_cursor` response. Unaltered cursors expire after 15 minutes
and confer no permission. The store checks access and revision on each request.

Defaults are 100 total rows, 65,536 response bytes, and 2,048 render tokens.
Response bytes count CLI JSON output or the complete MCP tool result.
The surrounding MCP JSON-RPC frame is outside this budget. Render tokens
use a four-character estimate over the page's rendered evidence. A
`minimum_budget` response reports the binding byte or token requirements
when an item cannot fit. Recall acquires up to 128 primary matches and,
if requested, up to 128 additional global matches, plus linked evidence.
The omitted count and cursor cover this acquisition window. List pages use
a stable order and revalidate the eligible revision on each request.

IDs-only pages return IDs and evidence availability. All pages, including
full-content pages, are previews and leave retrieval and delivery counters
unchanged. Use the normal scoped detail operation to fetch an item by ID.

SQLite MCP `list_memories` and `recall` accept the same controls with
underscore names. The hub advertises `bounded-preview-v1`. A fleet-routed
CLI uses the hub's preview-only tools. The requested mode is unavailable
with offline snapshots, pending queue overlays, and the PostgreSQL hub.

### `state` rows and injection expiry (v15, issue #173)

A `state` memory records a piece of the current environment — an endpoint, a
setting, a metric — that is only worth injecting while it is CURRENT. It is a
first-class type alongside `fact`/`lesson`/…, and it carries expiry metadata in
an additive `memory_expiry` side table (`memory_id`, `inject_until`,
`expiry_class`); the `memory` table itself is unchanged. `--type state` requires
`--expiry-class`:

| class | default TTL | env override |
|---|---|---|
| `endpoint` | 30 days | `ZMEM_STATE_ENDPOINT_DAYS` |
| `setting` | 90 days | `ZMEM_STATE_SETTING_DAYS` |
| `metric`  | 14 days | `ZMEM_STATE_METRIC_DAYS` |

An omitted `--inject-until` computes `now + TTL`; an explicit one must be UTC
ISO-8601 (`...Z` or `+00:00`, fractional seconds preserved) and bypasses the
TTL. The side table is injection-only: since 0.98.0 (issue #174) **passive
injection stops delivering an expired row** — `inject_until <= now`, compared
by the parsed true instant — at an inclusive boundary, on `recall
--for-injection`, `recent --for-injection`, and the Hermes prefetch lane
alike. Expired rows never enter delivered results, budget accounting, or
surfaced/retrieval telemetry; on an engaged lane the envelope reports the
pre-expiry candidate pool (`candidate_ids` in arrival order plus
`candidate_lanes` over the same population) and an integer `expired` count
over that same population — an id the gate removed appears in both fields,
never one without the other — and a fully-expired-but-eligible pool names
the `expired` silent reason. Since 0.119.0 (issues #342/#343/#349) the gate
also fails closed on UNKNOWN expiry state: a side-table read failure
withholds the un-read candidates and keys `expiry_read_failed` into the
envelope (count only when nonzero); belief heads resolve their deadline
through their source rows' earliest `inject_until`; and
`doctor --expiring` keys `expiry_read_error` on a failed read and names
unparseable deadlines in `unreadable_expiry_states`. The row itself is never deleted:
explicit present-time `recall`/`search` keep returning it with an
`[EXPIRED] ` content prefix and an `expired: true` flag, and `--as-of` views
neither filter nor mark. `--for-injection` combined with `--as-of` is refused
before the store is opened (exit 2). The TTL overrides are per-call reads, so
an operator can tighten or widen a class without a rebuild. Export/import
round-trips the records as a `memory_expiry` JSONL kind immediately following
each parent memory record.

Two read-only operators cover the horizon (issue #174), and `renew` acts on it
(issue #721):

```bash
# state rows whose inject_until falls within the next N days
python skills/memory/scripts/doctor.py --store <store> --expiring 7d --format json

# due in 7 days, or expired in the last 30 days
python skills/memory/scripts/doctor.py --store <store> --expiring

# keep a fact that is still true: a successor with the same text and a new date
python skills/memory/scripts/store.py renew --id <id>

# deterministic state-candidate classification (dry-run only; no writes)
python skills/memory/scripts/store.py classify-state --dry-run --json
```

`doctor --expiring` lists `now < inject_until <= now + N days` ordered by
`inject_until, memory_id` (parsed instants; honors `ZMEM_TEST_NOW`).
`classify-state` scans every live row and proposes `state` + an expiry
class (`endpoint` > `metric` > `setting` regex precedence) for the rows that
match a rule; a non-matching row keeps its current type with a null class
and `matched_rule: none`. It is strictly read-only: the
store is opened through a read-only URI with `PRAGMA query_only=ON` and no
writer lease is acquired.

The full command reference is in the `memory` skill (type `/memory` in ZCode).

### Schema 16 — entity kinds v2 (issue #175, UPGRADE-REQUIRED)

Schema 16 expands the entity `kind` vocabulary to exactly twelve kinds —
`person`, `project`, `tool`, `preference`, `host`, `service`, `model`,
`repo`, `file`, `command`, `error_class`, `other` — enforced by the `entity`
table's SQL CHECK, rendered at every DDL site from the single
`schema_meta.ENTITY_KINDS` authority (a vocabulary append now updates every
site at once). Migrating a v15 store to v16 REBUILDS that table (the
CHECK cannot be altered in place) in one atomic transaction; every entity,
alias, and memory link row is preserved, verified against the committed
canonical fixture (`tests/fixtures/entity/migration-expected.json`).

**First-open rebuild and the schema lock (operator guide, issue #357).** The
first command that opens an older store after an upgrade runs the migration
chain — including the v16 entity rebuild — under the schema lock, so the
first open takes noticeably longer than a normal command (typically seconds;
proportional to entity count). While a LIVE holder has the lock, later
commands wait up to `ZMEM_SCHEMA_LOCK_WAIT_SECONDS` (default 15 s) and then
refuse with a clear message — re-run when the migration finishes. A holder
that DIED mid-migration (crash, kill) is detected by PID liveness and its
lock is broken automatically for the next writer: SQLite rolls back the
uncommitted rebuild transaction, so the store is never half-migrated, and a
dead process no longer blocks every command for the 300 s stale window.
**Backup and restore:** `store.py backup` snapshots the store on demand
(pass `--if-due` for the daily-gated form — a bare manual run ALWAYS takes
a fresh snapshot) to `ZMEM_BACKUP_DIR` (default `<store dir>/backups`,
off-volume recommended); `store.py restore` is the inverse ladder. To
recover from a bad migration, stop zmem sessions, restore the newest good
snapshot, and re-run (an older client refuses a newer store as the destination,
so first move the store away, see [CUTOVER.md](CUTOVER.md)); `import-store.py` additionally builds a sanitized
copy with the destination replaced only after the store copy succeeds —
a failure in the copy or its gates never touches the prior store, though a
failure in the LATER `core.md` swap can leave the new store installed
alongside an old core (re-running the import converges).

This schema change is UPGRADE-REQUIRED, not additive: `SUPPORTED_SCHEMA_VERSION`
becomes 16 while `FORWARD_COMPAT_SCHEMA_VERSION` stays 15, so every client
older than the schema-16 release refuses a migrated store with an actionable
message. Upgrade every zmem installation that shares the store (plugin
marketplace update), or set `ZMEM_ALLOW_NEWER_SCHEMA=1` to proceed at the
operator's own risk — the override never downgrades or migrates the store.
The #172 taxonomy decision for the proposed `entity_card` memory type is
reject: it is not part of this release and `ALLOWED_TYPES` is unchanged.
The #172 decision was reject; the #179 workstream contract reverses it and
ships the type — cards are born only through the refresh path. Since 0.107.0
`ALLOWED_TYPES` carries `entity_card` as a card-refresh-only type: card rows
live in `user:global` with `source_ref=card:<entity_id>`, are written only by
`store.py entity-card build|refresh` and the organize cadence sweep, and every
interactive add surface (CLI `add --type`, the Hermes/MCP add tools, jsonl
ingest) refuses the type. See the [entity card guidance](skills/memory/references/historical-overlay.md)
for rendering, provenance, refresh lifecycle, and same-fence recall suppression.

### Entity classification, reclassification and lane weights (issue #176)

Since 0.102.0 a DETERMINISTIC classifier assigns kinds to entity values that
carry no explicit kind. It is a pure string function — no LLM, no shell, no
network, no DNS, no filesystem access — applied to the stripped, case-folded
name with this precedence (first match wins):

1. **host** — `localhost`; strict IPv4 (four 0–255 octets); DNS names with
   at least two dots (final label not digit-leading); one-dot names whose
   first label contains a hyphen and whose final label starts with a letter
   (`build-host-1.example`, `db-host.internal`).
2. **service** — `label:port` (`postgres:5432`) or a whole-word
   service/server/daemon/database noun (`api-service`, `the-database`).
3. **model** — literal prefixes `gpt-`, `claude-`, `llama-`, `mistral-`,
   `gemma-`, `text-embedding-`, `embedding-`.
4. **repo** — `github.com/org/repo`, its `https://` form, or a dot-free
   `owner/repo` (`openai/zmem`).
5. **file** — a drive-rooted Windows path, a slash-rooted POSIX path, any
   `/`-containing string with a recognized source suffix
   (`src/main.py`, `/var/log/app.log`), or a README-like doc basename.
6. **command** — the first token is a known runner verb
   (`git status`, `python -m unittest`, `docker build .`).
7. **error_class** — `[A-Za-z_][A-Za-z0-9_]*(Error|Exception)`
   (`ValueError`, `DatabaseException`).
8. otherwise **other**.

At write time the classifier applies wherever an extracted value would
otherwise land as `other` (plain tag tokens, untyped `entity:Name` tags,
CamelCase identifiers); explicit TYPED tags (`entity:host:web01`), the
`project:` namespace rule, and backtick→`tool` stay authoritative.

Stored `other` rows are rekinded with the operator command:

```bash
<interpreter> <store.py> reclassify-entities --dry-run --json   # propose (read-only)
<interpreter> <store.py> reclassify-entities --apply --json     # apply under the writer lease
```

Exactly one of `--dry-run`/`--apply` is required (both or neither exits 2).
Only rows currently kinded `other` are ever considered; entity ids, aliases
and memory links are preserved; apply runs in one transaction and rolls back
completely on any error. Dry-run runs before the writer lease on a read-only
connection and changes zero database bytes; its JSON is byte-identical to
apply's (the canonical envelope `{"scanned","changed",
"before_other_link_share","after_other_link_share","changes"}`).

A vocabulary widening can also leave whole pre-widening identities behind (a
tag like `host:acme-prod` stored as one `other` entity whose alias is the
whole token). `reconcile-entity-aliases` reports — and, behind `--apply`,
merges — those orphans back onto the entity that owns their suffix alias:

```bash
<interpreter> <store.py> reconcile-entity-aliases --dry-run --json  # report (read-only)
<interpreter> <store.py> reconcile-entity-aliases --apply --json    # merge under the writer lease
```

Dry-run's `orphans` array lists every pre-widening `<kind>:<name>` other-entity
with its prefix, suffix, and owner (null when nothing owns the suffix yet —
an orphan that owns its own suffix stays untouched); `--apply` merges each
ownerless-suffix chain into its terminal live owner in
one transaction (cyclic chains are refused and reported as
`skipped_cycle`/`cycle_ids`). Run it after upgrading past a widening and
BEFORE the next `purge`. See SKILL.md's `reconcile-entity-aliases` section
for the full contract.

Recall's entity lane is weighted per kind through `ZMEM_ENTITY_KIND_WEIGHTS`
(one JSON object, e.g. `{"other":0.6,"host":1.0}`; defaults are `1.0` for
every kind except `other=0.6`). The weight scales ONLY the entity lane's RRF
contribution — BM25, vector, and graph contributions are unchanged — and is
the MAX weight across the kinds of the entities the QUERY matched, so an
`other`-only
alias match ranks below a typed match. An invalid object (bad JSON, unknown
key, nonnumeric/NaN/infinite/zero/negative value) logs exactly one warning
and uses the complete defaults; recall never crashes on a malformed knob.
`recall --explain` reports the effective weights under `entity_kind_weights`.

## Bootstrap / cold start

zmem installs empty and learns going forward (live capture, issue #47). If you
have existing Claude Code transcripts on this machine, `mine-history` (issue
#48) salvages the high-signal parts *for you to review* — it never auto-writes:

```bash
# Scan the current project's Claude Code transcripts (read-only)
<interpreter> <store.py> mine-history --days 90 --json          # report only
# OR queue candidates for the closeout review flow (source=history-mine)
<interpreter> <store.py> mine-history --days 90 --queue
# sweep everything, not just the current project
<interpreter> <store.py> mine-history --all-projects --days 90 --queue
```

With `CLAUDE_CONFIG_DIR` set, the transcripts come from `projects` under that
directory, and `~/.claude/projects` is not read. Transcripts that you copied
there are scanned again, so the queue can offer an item that you already
reviewed.

Then run the **closeout** skill (`/closeout`) to review the queued candidates:
the Step 2 closeout bar applies to mined candidates exactly as to live ones —
recall-before-write, supersede what's wrong, 0–5 rows per review sitting (a
first bootstrap may reasonably accept more). The queue lists `kind: "correction"`
(mined corrections, with an `occurrences` count) and `kind: "error_pattern"`
(recurring tool errors; rewrite each `suggested_guideline` draft as a `lesson`
with the real trigger condition). Mined candidates are reviewed and written with
the agent-assigned *honest* signal — repeated errors do not auto-qualify as
`test`/`compile` grounding.

Notes:
- The default source is Claude Code history. Other sources can be selected
  with `--source`; report mode remains available for each supported source.
- Every `mine-history` report gives `files_seen`, `turns_parsed` and
  `lines_skipped`. A warning on stderr means files were seen and no turn could
  be read, so an empty result is not a clean one. The counts cover whole files,
  also the parts that an earlier `--queue` run already offered.
- For the Claude Code source only: with `--queue --limit`, the corrections over
  the limit are offered by later runs. A full review queue does the same and
  gives exit 2. An error pattern below `--min-count` is counted across runs.
  The other `--source` values keep no checkpoint.
- For the Claude Code source, only one `--queue` run goes on at a time. A
  second one waits for 3 seconds. If the first one is still not done, the second
  one reads and offers nothing, prints `another run is in progress` on stderr
  and gives exit 75. With `--json`, `error` has that text. Start it again later.
  The lock ends with its run, also when the run is killed: do not delete
  `<store-data-dir>/mine-history.lock`. If the lock cannot be used at all, the
  message is `run lock unavailable` and the exit code is 2. A run without
  `--queue` needs no lock. Older zmem versions do not know the lock.
- A checkpoint file that cannot be read skips its transcript. The message names
  the file, the other transcripts are read, and the exit code is 2. Correct the
  file permissions, or delete the named file. If you delete it, its corrections
  can be offered again. With `--json`, `error` is a short text and
  `unreadable_checkpoints` lists the files.
- **Output is host-agnostic:** accepted rows land in the single shared
  `~/.zmem/store.sqlite`, so a bootstrap seeds memory for all four hosts
  (Claude Code, ZCode, Codex, Hermes) from one box.
- `mine-history` is read-only against transcripts AND the store; `--queue` is
  its only write surface (the sidecar review queue). Claude archive records
  must identify their original working directory; OpenCode candidates need an
  absolute per-turn workdir. Each is routed to its originating project.
  Candidates from folders with unresolved or ambiguous origins are skipped and
  named; resolvable folders still queue, while skipped folders keep their
  transcript checkpoints for a later retry. Codex MEMORY.md, Hermes, and
  DeepSeek exports currently lack supported project provenance and are report
  only. Namespace resolution may spawn a short `git` subprocess; repeated cwd
  values within a scan share one resolution.
  `ZMEM_CAPTURE_MODE` applies to mined candidates too:
  `auto` redacts secret-like text in correction messages, error_pattern
  messages, and repeated-error samples; `manual`/`reviewed` keeps wording
  verbatim and flags those candidates with `secret_warning` for the reviewer.
- When `quoted from`, `pasted from` or `verbatim:` cuts an instruction on the
  same line, auto-retain skips an unfinished explicit instruction. It keeps a
  correction or decision through the last complete sentence only if that
  sentence independently qualifies. A same-line lead-in with no final
  punctuation is treated as unfinished. A period after an abbreviation counts
  as a sentence ending.
- **Retention caveat:** Claude Code deletes transcripts after
  `cleanupPeriodDays` (default 30), so mining sees only what still exists. The
  `session-retention` doctor check reports this window (see *Preflight*).

## Where data lives

- **Store + core.md (box-wide default):** `~/.zmem/` — one shared, tool-neutral
  directory holding `store.sqlite` + `core.md`, read and written by both ZCode
  and Claude Code, and by Codex when that path is explicitly reachable. This is
  the box-wide model: a lesson captured in one host is recallable in the others.
  Subagent auto-recall/reflect is wired for Claude Code and Codex (which emit
  `SubagentStart`/`SubagentStop` hook events); ZCode supports exactly seven hook
  events and does **not** emit subagent lifecycle hooks, so on ZCode
  subagent memory is scoped to the parent session rather than getting its own recall/reflect
  cycle. Since #204 the subagent reflect cycle is parent-side: the SubagentStop
  hook never prompts a finishing subagent (a stop-time prompt would replace
  its `<result>` deliverable on Claude Code) — it writes a hand-off sidecar
  under `<ZMEM_DATA>/subagent-reflections/` that the parent's Stop hook
  surfaces and consumes. Subagent recall uses task/query text present in the event when
  available, else the delegating prompt parked store-side by the parent's
  PreToolUse(`Agent`/`Task`) call (issue #253), and falls back to the store-owned
  recent selector last. Override with the `ZMEM_DATA` env var (or the CC plugin's `storeDirectory`
  userConfig option) if you want it elsewhere.
- **Legacy per-plugin data dirs** (`${ZCODE_PLUGIN_DATA}` /
  `${CLAUDE_PLUGIN_DATA}`) still work as a fallback if `ZMEM_DATA` isn't set
  and the plugin runner injects one, but these are per-tool and deleted on
  uninstall — not the box-wide store.
- **Bare/manual-install default changed:** a manual invocation of `store.py`
  with none of the above set now resolves to `~/.zmem` (previously
  `~/.zcode/memory`). If you have an existing store at the old path, run
  `skills/memory/scripts/import-store.py` to copy it (checkpointed, read-only
  on the source) into `~/.zmem` — this is the supported migration path, not a
  manual file copy.
- **Legacy project namespaces:** before the first v5 open, set
  `ZMEM_NS_MIGRATION_MAP` to a JSON object from each old namespace to a live
  checkout, for example `{"project:oldname":"C:/src/owner/repo"}`. ZMem uses
  each checkout's current remote to derive the canonical key. Missing entries
  are retried on later opens but remain under the old key until supplied.
- **Episodic memory (read-only):** `~/.zcode/cli/db/db.sqlite` — ZCode's own
  session/tool-call database. ZMem reads this for failure detection; never writes it.
  On Claude Code, failure detection instead scans the session transcript
  (`transcript_path`) — no separate db.sqlite exists there.
- **Live-capture correction queue:** `<store-data-dir>/queue/<namespace>.json`
  (default `~/.zmem/queue/<namespace>.json`; follows the same `ZMEM_STORE` /
  `ZMEM_DATA` override chain as the store, not a fixed path) — one file
  per namespace (namespace names are encoded filesystem-safely: `_` → `__`,
  `:` → `_c`, `/` → `_s`, `\` → `_b`, other chars → their UTF-8 bytes as
  `_x<hex>`). It holds
  candidates captured by the `capture-correction` hook until the closeout skill
  reviews them. The queue shares the store's data dir, so a candidate captured in
  one host is reviewable from any other host on the same box (same single-brain
  model as the store). `ZMEM_CAPTURE_FEEDBACK=1` makes the hook emit a one-line
  acknowledgment; `ZMEM_CAPTURE_MODE=auto` redacts secrets at capture time
  (default `manual` keeps the original wording and flags `secret_warning`).
  Set `ZMEM_CWD` to the agent project's absolute path or set `ZMEM_NAMESPACE`
  explicitly for live DeepSeek correction capture. The
  queue is capped at 100 items (oldest first) and stale items are flagged, never
  auto-deleted. **Hermes captures corrections live** (issue #71 D): the compat
  hook runs one store-owned capture/prepare call before passive delivery on
  `pre_llm_call`, and remote corrections land in that box's own sidecar queue
  (`~/.zmem/queue/`) for review by the closeout skill there. `ZMEM_HERMES_CORRECTIONS=0`
  disables it (default ON, for parity with the other hosts). Hermes'
  `post_tool_call` surface stays observational (results discarded); `pre_tool_call`
  is not a zmem hook and performs no zmem I/O.
- **Capture recurrence + history progress:**
  `<store-data-dir>/ops/<session-hash>.capture-failure.json` and
  `<store-data-dir>/history-checkpoints/<session-hash>-<path-hash>.json` are
  compact atomic session state. `store.py sweep` prunes stale final files after
  `ZMEM_SENTINEL_SWEEP_DAYS` while retaining fresh state and active lock files.
  After a history checkpoint is deleted, the next `mine-history` run offers that
  whole transcript again.

## Cloud sessions

The store is local-first, so a session with no filesystem access to this box
— a Claude Code cloud session, Claude Code Remote (CCR), a GitHub Action —
can't reach it directly. Three supported tiers cover that, from a read-only
committed snapshot up to a full sync-repo read/write loop: see
[`docs/CLOUD.md`](docs/CLOUD.md); the fleet parity contract is [`docs/FLEET.md`](docs/FLEET.md).

## Security notes

Use `store.py source repair --id <memory-id> --evidence-id <evidence-id>
--preview` to inspect an evidence-backed identifier repair before applying it.
Use `--apply` in place of `--preview` to write the repair. Trusted-source repair
checks the quoted excerpt and the nearest nonblank line on each side in the
same file or transcript message. The neighboring-line check recognizes
standalone labels and fields starting with a credential label. A successful trusted-source
apply warns that a later `store.py rescan-secrets --apply` can redact the
restored value again.

- The store is a **local plaintext SQLite file**. Do not store secrets, credentials,
  or PII in it. The write-time secret scanner is an advisory heuristic (regex +
  entropy), **not a guarantee**.
- All memory stays on your machine. No telemetry, no cloud calls. (Fleet deployments are the documented exception: a hub broker is authoritative for rows, embeddings, ledger and policy — see [`docs/FLEET.md`](docs/FLEET.md).)
- Remote harvests, sync outboxes, and any future broker inputs are **untrusted
  until reviewed**. Only promote or ingest reviewed content into the shared
  store.
- **Tier 3 sync changes that.** If you wire up a private sync repo
  (`docs/CLOUD.md`), write access to that repo is effectively write access to
  the *content* of your store — including `user:global` rows, which are
  injected into every future session on this box. Read the "Trust model"
  section of [`docs/CLOUD.md`](docs/CLOUD.md) before setting it up.

## Operations notes

- Keep **one canonical physical store path** per machine. If two hosts resolve
  to different physical stores, that is a cutover failure, not a supported mode.
  (Fleet deployments — one authoritative hub plus broker machines — are the
  documented exception; see [docs/FLEET.md](docs/FLEET.md).)
- Backups and restores are first-class maintenance commands:
  `<interpreter> <store.py> backup` and `<interpreter> <store.py> restore --from <snapshot> --force`.
  Run restores when no session is actively writing.
- Use `<interpreter> <store.py> fts-maintenance --preview --json` to inspect the
  local SQLite full-text index. See the [FTS maintenance guide](docs/FTS-MAINTENANCE.md)
  for bounded merge slices.
- Review skill promotion before writing it. `promote --confirm` writes into the
  host skill surfaces and should stay a reviewed step, not an automatic one.
- For procedures backed by repeated successful use and a counterexample,
  record each use with `store.py operation-feedback --session-id SESSION_ID
  --event-id EVENT_ID --operation-token OPERATION_TOKEN --outcome success
  --evidence-id EVIDENCE_ID`. Record counterexamples with the same command
  and `--outcome failure`. Each evidence ID must come from the session
  that produced its outcome. Create a draft with
  `store.py procedure create --namespace project:my-project --title "Run the tests"
  --trigger "After editing the project" --step "Run pytest" --verification
  "All tests pass" --source-memory-id SOURCE_ID --counterexample-memory-id COUNTEREXAMPLE_ID`.
  Repeat the source and counterexample options for additional memories.
  Inspect the skill and its sources with `store.py procedure show --id ID`,
  approve the displayed digest with `store.py procedure approve --id ID --sha256 DIGEST`,
  and install with `store.py procedure install --id ID --confirm`. Use
  `store.py procedure inventory` to find stale or revoked copies, and
  `store.py procedure reconcile --confirm` to retry incomplete retirement.
  Retirement moves only owned, unchanged directories to a recoverable location
  and preserves operator edits and extra files.

### Disabling passive injection & rolling a host back (issue #110)

**Kill switch.** `ZMEM_INJECT=0` turns off every passive recall-injection
surface at once: the recall hooks (UserPromptSubmit, PreToolUse,
SubagentStart, PreCompact), the SessionStart hook (Tier 2 recall **and Tier
0** — under the switch SessionStart emits its empty `{}` envelope, so
`core.md`/`AGENTS.md` are not injected either), the Hermes provider
(`prefetch`, the `zmem_session_start` tool, and the system-prompt `core.md`
block), the Hermes reflect hook's delivery, and MCP `session_start`. Each
silenced surface emits its empty envelope and logs
`status=silent reason=disabled` (`zmem-bg.log` for the hook surfaces; the
Hermes/MCP loggers for theirs).
Only the literal `0` disables — `ZMEM_INJECT=false`/`no`/empty leave injection
ON (the `ZMEM_QUERY_CONTEXT` convention; `ZMEM_QUERY_CONTEXT` remains the
narrower ops-lane switch). Beware near-miss spellings: `0.0`, `00`, `False`
(case-sensitive), `off` do NOT disable — a typo'd value fails silently toward
injection staying ON, so verify with `doctor` (its `inject-switch` line shows
the live state) after setting the variable.

**What keeps running under the switch.** Every capture path: correction
capture, failure capture, the PostToolUse ops ring, convention counters, and
the SessionStart maintenance dispatch (session-cadence). The capture-side
PROMPT hooks also stay active by design — `zmem-reflect.sh` (Stop
reflection), `zmem-subagent-reflect.sh` (which since #204 writes a
parent-side hand-off sidecar instead of prompting the finishing subagent),
`zmem-convention-capture.sh`, and
the capture-failure/correction prompts — because they prompt the agent to
CAPTURE a lesson rather than inject recalled memory (issue #110 scopes the
switch to recall surfaces and states "capture paths are unaffected"). The
one documented divergence: the Hermes reflect hook (named in #110 as a gated
surface) silences its delivery nudges under the switch, since recalled
query-context rides the same delivery path there. Parked pre-tool fences and
armed nudge markers stay on disk and deliver on the first enabled run —
nothing is lost. `doctor` shows the state on its `inject-switch` line (WARN
when disabled), so a confused operator sees the reason immediately.

**Capture switch.** `ZMEM_CAPTURE=0` is separate from `ZMEM_INJECT` and
`ZMEM_QUERY_CONTEXT`. It disables the five capture surfaces before payload
parsing, store subprocesses, or marker/queue/ring/checkpoint writes. Only a
trimmed literal `0` disables; undefined defaults to `"1"`, while defined empty
and whitespace values are preserved by the launcher and remain enabled.
Recognized test/compile/lint runners receive their honest signal; arbitrary
failures use `none` and prompt only after recurrence. Convention prompts fire
once on an exact non-amend `git commit`, while eligible tool events continue
feeding the operation ring. Complete `<<<ZMEM_UNTRUSTED_FENCE>>>` blocks - and the per-render token form `<<<ZMEM_UNTRUSTED_FENCE:<token>>>` - through
`<<<END_ZMEM_UNTRUSTED_FENCE>>>` (or its matching token form) are stripped before history projection.

`ZMEM_FENCE_TOKEN` pins the per-render boundary token so fixtures and byte-parity checks are deterministic; a pin outside the shared `[0-9A-Za-z]{1,32}` grammar is ignored and a fresh token is minted.

The global switch covers those five named capture surfaces. In remote mode
(`ZMEM_REMOTE_URL`) it also stops the UserPromptSubmit correction capture and
the DeepSeek capture entry, because that text goes to the shared hub without
closeout review;
`ZMEM_CAPTURE_MODE=off` stops it too. `ZMEM_CAPTURE_MODE=off` does not stop
auto-retain (`ZMEM_AUTO_RETAIN`, off by default), which writes candidates to the
local correction queue: `ZMEM_CAPTURE=0` does. In local mode the correction queue
and the Hermes convention-compatibility cadence are separate legacy paths; use their own
capture-mode/interval controls when auditing them.

Capture adapters use two public, machine-readable bridge commands rather than
importing store internals:

```text
<interpreter> <store.py> source-exists --namespace NS --source-ref REF --json
<interpreter> <store.py> ops-append --namespace NS --session-id SESSION --tool TOOL --operation OP --json
```

`source-exists` prints `{"exists":false}` and exits 0 when the store is absent;
it opens an existing store read-only and never creates or migrates one.
It can read committed rows in an existing WAL, including an empty retained
WAL. SQLite may use its normal WAL and shared-memory coordination for this
probe and the provider's lesson-only `source-ref-exists` probe. Quiet stores
stay sidecar-free. If SQLite cannot answer within the lookup budget, the
command exits 1 without an `exists` value.
`ops-append` prints `{"ok":true}` after appending the bounded operation-ring
record; an operation that derives no tokens is the declared successful no-op
(the ring is keyed by session id; the namespace is carried for the provider
path, issue #163). Invalid input or unavailable state prints `{"ok":false}`
and returns a nonzero status so hook adapters can preserve their documented
fail-open envelope.

**Rolling a host back to a previous version.** Plugin caches pin a version
directory and never overwrite older ones (see [Upgrade](#upgrade)), so a
rollback is a re-pin, not a download:

- **Claude Code**: point the installed plugin back at the previous cache dir
  (`~/.claude/plugins/cache/zmem/zmem/<old-version>/`, recorded with its
  `gitCommitSha` in `~/.claude/plugins/installed_plugins.json`) or reinstall
  from the release git tag, then restart the session. With
  `CLAUDE_CONFIG_DIR` set, use that directory in place of `~/.claude`.
- **ZCode**: point the installed plugin back to
  `~/.zcode/cli/plugins/cache/zmem/zmem/<old-version>/` (+ the
  `installed_plugins.json` next to it); or reinstall
  from the git tag.
- **Codex**: point the installed plugin back to
  `~/.codex/plugins/cache/personal/zmem/<old-version>/`, or pin the checkout
  to the release tag (`git checkout v0.14.0`) when using shared-store/broker
  mode.

**Verifying a rollback (or a refresh).** The `zmem-bg.log` decision lines are
the discriminator — but read the RECALL-BODY line, not a session-start line:
trigger a prompt, then check the line that prompt just appended. On current
code every recall-body line carries `reason=`; a host stuck on a pre-#87 tree
writes `status=`-only recall lines. Session-start lines are a weaker
discriminator here: their `reason=` field is recent (#89/#114-era; verified
2026-09-05 — an older tree writes `status=`-only session-start lines too, and
the `reason=disabled` kill-switch line has existed the longest), so a
`status=`-only session-start line only proves the tree predates the
reason-era (that writer shape is where the #106 field proof originated,
which is why the recall-body line is the reliable discriminator). `doctor`
corroborates (version surfaces + `inject-switch` state). The per-host
injection canary that automates the delivery check — seed, fire, and assert
the fence — ships as **`python scripts/host_canary.py --host claude
--self-test`** (see *Post-install canary* above; issue #108).

### Embeddings (semantic recall / dedup)

ZMem's semantic features — semantic dedup-on-write, hybrid vector recall, and
embedding-seeded consolidation — run on an optional local ONNX model
(all-MiniLM-L6-v2, 384-dim). **The model file is deliberately NOT bundled**
(it is ~90MB and gitignored; CI asserts its absence in a fresh checkout). A
fresh install therefore runs in **degraded mode** (FTS5 keyword recall + lexical
token-overlap consolidation) until you provide the model. Degraded mode is fully
supported — `recall`, `consolidate`, and all writes keep working — but semantic
dedup and vector recall are off, and unembedded rows are skipped as consolidation
seeds.

#### Bounded ONNX resource policy (issue #473)

Both ONNX sessions (the embedding model and the cross-encoder) are constructed
with an explicit, bounded `SessionOptions` policy instead of onnxruntime's
unbounded defaults: intra-op threads capped at `min(4, cpu_count)`, inter-op
threads 1, sequential execution, and both spin keys
(`session.intra_op.allow_spinning` / `session.inter_op.allow_spinning`)
disabled where the installed runtime supports them. Override with:

- `ZMEM_ORT_INTRA_THREADS` (int 1..64) — intra-op thread cap
- `ZMEM_ORT_INTER_THREADS` (int 1..64) — inter-op thread cap
- `ZMEM_ORT_DISABLE_SPIN` (0/1, default 1) — disable thread spinning

Invalid values fall back to the documented defaults and are reported in
`availability_status()["resource_options"]["invalid_overrides"]` (also visible
via `zmem doctor`) — never a crash, never silently unbounded. Vector bytes are
byte-identical under the policy (pinned by the real-model parity gate in CI).
`scripts/bench_hook_latency.py --phase-report <path>` measures the per-phase
cost of a recall (interpreter/imports, sqlite_vec, model/tokenizer read+hash,
session construction, inference, SQL) against a fresh fixture store; it refuses
to open an existing store and forces `ZMEM_MODEL_AUTODOWNLOAD=0`.

#### Path patterns

`store.py add --path-pattern 'migrations/**'` ties a memory to files. The
pre-tool recall then delivers it when a tool is about to change a matching file
of the project, even when the text of the memory does not match. All other
checks stay, and at most two such rows are added for each call. Local mode only.
See [the rules](skills/memory/references/cli-reference.md#path-patterns).

#### Local obligations and passive recall receipts

Use the local store CLI to schedule an existing memory for a related command.
The namespace and session must match. Pick a future RFC 3339 timestamp and
use the actual bounded operation, such as `git stash pop`.

```bash
python skills/memory/scripts/store.py obligation put --namespace "$NS" --session-id "$SID" --memory-id "$MID" --operation "git stash pop" --expires-at "$DEADLINE" --json
python skills/memory/scripts/store.py obligation list --namespace "$NS" --session-id "$SID" --json
```

Use `complete` or `cancel` with the same scope and memory ID to remove the
pending reference. SessionStart can show up to three ready headlines.
`store.py get --id "$MID"` reads the associated memory. A headline or clipped
row earns no delivery credit. Recognized cheap read operations are skipped
and cannot be scheduled as obligations.

A pending obligation reserves that memory for its matching operation in the
session's passive recall. Explicit lookups remain available. The standard hook
completes the marker when it publishes the delivery locally, before the host
consumes the hook response. Callers that reserve delivery explicitly complete
the marker when they acknowledge the reservation.

Set `ZMEM_SESSION_RECEIPTS=1` to enable local terminal receipt capture.
An explicit `store.py delivery-clear --session-id "$SID" --namespace "$NS"
--transcript "$TRANSCRIPT" --json` also requests a receipt. Terminal cleanup
finishes before transcript attribution. When the Codex fast path lacks time
to scan, it records a provisional receipt with no citation credit. The
explicit command can then capture attribution for that session once. Receipts
contain acknowledged and cited memory IDs and omit transcript text.
The store keeps bounded local acknowledgement IDs and timestamps so an
explicit clear can attribute earlier deliveries even when automatic terminal
receipts were disabled. Scheduled sidecar maintenance can remove idle receipt
indexes after the configured age limit. An unexpired obligation survives that
maintenance until its own deadline.

If the transcript scan hits a limit, a partial receipt credits only verified
citations. A receipt without a trustworthy scan reports `not-scanned`. If
namespace lookup fails transiently, an explicit clear can retry attribution.

`ZMEM_INJECT_RECEIPT_WEIGHTING=1` adds 0.06 per distinct completed session
that cited an eligible local row after delivery, with a 0.20 cap. The bonus
changes selection priority within the existing result limits. Set `ZMEM_INJECT_ABSTAIN=1` with a
positive `ZMEM_INJECT_MARGIN` to withhold ordinary candidates when their top
scores are too close. Decisions and constraints remain eligible. The two
switches default off. Local obligations and receipts stay outside fleet
and offline exchange. A configured abstention margin can apply to the
selector's eligible results without any local receipt state.

#### Recall reuse (issue #474, default OFF)

Identical successful recall work can be reused in-process instead of
recomputed. DEFAULT OFF — opt in per process:

- `ZMEM_RECALL_REUSE=1` — serve cached results for identical recall keys
  (identity + session/fence + options + resolved-config fingerprint + store
  mutation generation + store incarnation) within the TTL
- `ZMEM_RECALL_REUSE_TTL_S` (float seconds, default 30, 0 disables)
- `ZMEM_RECALL_REUSE_REFRESH=1` — force one call to recompute-and-replace
- `ZMEM_RECALL_REUSE_OBSERVE=1` — shadow observation WITHOUT serving:
  records anonymized per-key observations to `ops/reuse-observe.jsonl`
  beside the store (digests and counters only — never query text) so the
  duplicate-equivalent recall rate of a REAL workload can be measured across
  hook process boundaries. The observation writer holds
  `ops/reuse-observe.lock` for its bounded rewrite window; a writer killed
  mid-rewrite leaves the lock behind and observation pauses (fail-visible:
  the report marks itself incomplete with drops) until the operator removes
  the lock file. The report names a suspect lock via
  `stale_lock_suspected` (lock path + remedy) when drops coexist with a
  present lock file; the journal grows only on lock incidents, and the
  report's `coverage.dropped` line-count stays cheap to re-read.

Every 0.162.0-and-later store mutation that changes recall selection invalidates
cached keys (mutation generation, maintained inside the existing write
transactions); wholesale store replacement (backup restore, import-store)
rotates the store incarnation so a restored store can never alias the previous
incarnation's cached identities. **Mixed-version note:** writers older than
0.162.0 do not advance the mutation generation — if a pre-0.162 client writes
to a store shared with an opted-in long-lived 0.162.0+ process, that process
serves cached results until the TTL expires; upgrade all writers sharing the
store, or shorten `ZMEM_RECALL_REUSE_TTL_S`. Scope: this is an in-process
layer — hook subprocess-per-prompt paths are cold by construction; it serves
long-lived recall callers (the Workstream V embedding worker, in-process
selector consumers, eval harnesses). Telemetry (retrieval/surfaced counters),
`_capture` population, and stdout output are replayed identically on hits.

For an opt-in foreground session shared across local recall processes, see
[Local recall embedding worker](docs/EMBEDDING-WORKER.md).

**To enable embeddings:**

1. Make sure the embedding + vector-recall runtime is installed in the Python
   interpreter ZMem resolves (the hooks' interpreter, or the Hermes MCP server's
   interpreter): `onnxruntime`, `tokenizers`, `numpy`, and `sqlite-vec` (the
   `vec0` virtual table that powers vector recall and semantic dedup; without it
   the store degrades to FTS5 keyword recall). For the Hermes MCP store host,
   `pip install -r hermes-plugin/server/requirements-embeddings.txt` installs
   all four.
2. Obtain a checksum-verified `minilm.onnx` and place it at the resolved models
   dir (see "Check status" below for the exact path), OR set:
   - `ZMEM_MODEL_URL` to a source whose bytes match the pinned SHA-256, and
   - `ZMEM_MODEL_AUTODOWNLOAD=1` (off by default; ZMem never makes an
     unsolicited network call). On checksum mismatch the download is discarded
     and ZMem stays in degraded mode rather than loading an unverified binary.

   Note: the default `ZMEM_MODEL_URL` (the widely-used Xenova ONNX export) is
   NOT byte-identical to the pinned checksum — different ONNX export toolchains
   produce different bytes for the same weights — so an autodownload from the
   default URL will fetch-then-reject-checksum and leave you in degraded mode
   ~100% of the time. Either place a verified `minilm.onnx` manually, or point
   `ZMEM_MODEL_URL` at a source you have confirmed matches the pin.

`ZMEM_MODELS_DIR` overrides the models directory — point it at a shared,
populated, checksum-verified model cache to reuse one model across checkouts
(e.g. `~/.zmem/models`). This is a supported production knob, not just a test
affordance.

When `ZMEM_MODELS_DIR` is unset, ZMem resolves the models directory in this
order: (1) the plugin's bundled `<checkout>/skills/memory/models` if it
contains a model; (2) otherwise the box-wide shared cache at
`<store data dir>/../models` (the `models` sibling of the store `data`/`store`
file — e.g. `~/.zmem/models` for the default `~/.zmem` store) if it contains a
model; (3) otherwise the bundled directory, which reports `model_file_missing`.
The shared-cache fallback is what lets a checkout that does not ship the
gitignored model keep embeddings working with no env var, so a fresh checkout
or a host where the model is installed once under `~/.zmem` does not silently
lose semantic recall.

**Check status** (one command away from noticing drift):

- `<interpreter> <store.py> stats` reports live embedding coverage
  (`with_embedding=` / `without_embedding=`), whether embeddings are available,
  the reason if not, and the resolved models dir.
- `python skills/memory/scripts/doctor.py` reports embedding availability + the
  reason + the resolved interpreter (so the multi-Python case is diagnosable).

**Backfill existing unembedded rows:** once the root cause is fixed, run
`<interpreter> <store.py> reembed` to embed live rows that are missing embeddings.
   Use `reembed --all [--profile NAME]` to convert the whole store to another
   profile/dimension atomically (see SKILL.md "reembed" and "Embedding
   profiles"); profiles are selected with `ZMEM_EMBED_PROFILE`.
   `--profile` requires `--all`: without it the command refuses with exit 2
   rather than silently doing nothing.

Operators can also opt in to [managed vector providers](docs/MANAGED-VECTOR-PROVIDERS.md)
on the authoritative hub for versioned local CPU, GPU, or remote inference.

   Shipped profiles: `minilm` (all-MiniLM-L6-v2 ONNX, 384-d,
   checksum-pinned) and `fake` (16-d deterministic placeholders for
   model-absent tests/CI only). The pin covers the original operator-box ONNX
   export (preserved in this repo's LFS history at commit 3240ea1a and served
   as the `model-minilm-bbd7b466` release asset) — the public Xenova HF export
   and the sentence-transformers PyTorch weights are different builds and hash
   differently by design; verification has no override or bypass.

   Run `<interpreter> <store.py> reembed --check` for a read-only consistency census.
   It reports live rows missing vectors, orphan vector rows, and live embedding
   blobs whose byte length does not match the declared vector dimension. A
   clean store prints `reembed check: 0 inconsistencies`; an inconsistent store
   exits 1, and a store with an active `-wal` sidecar exits 2 so the check cannot
   recover or create shared-memory files. If the native table declaration
   query fails, the check also exits 2 with a diagnostic. When the native
   index table (`memory_vec`) is absent, the check exits 0 with a per-revision blob census
   marked `native_index_absent` instead of refusing. The command never
   downloads a model or changes the store.

   Add `--json` (issue #609) for a structured, machine-readable census from one
   read-only snapshot: `status` (`ok` or `unavailable` with a non-empty
   `reason`), the store `generation` read on that same snapshot, an explicit
   `payload_integrity: "unchecked"` field, per-category `count`s plus up to ten
   sorted example IDs each (`active`, `without_blob`, `embedded_missing_key`,
   `orphan_key`, `dimension_mismatch`), the legacy `missing`/`orphan`/`dimension`
   totals (physical-row semantics; category counts and examples are distinct
   IDs), and `revisions` with the per-revision blob census when the native index
   is absent. Inconsistent stores exit 1, clean or absent-index stores exit 0,
   and a failed snapshot read rolls back and answers `status: "unavailable"`
   with exit 2 instead of publishing mixed-snapshot counts. For a quiet WAL
   store, `--json` uses lock-observable read-only pinning; SQLite may create
   empty reader bootstrap `-wal`/`-shm` sidecars, which the census never
   deletes (so a concurrent writer's WAL is never orphaned). The plain
   `--check` path tolerates them; doctor's lock-aware expiry scan and the
   per-recall embedding-health probe treat them as residue until the next
   writer opens and closes the store — a transient, harmless false alarm.
   When real WAL or journal residue exists, `--json` reads a private
   snapshot. The plain path retains its WAL refusal. `--json` requires
   `--check`.

Backfilling before fixing the root cause only treats the backlog — new captures
keep landing unembedded until embeddings are available in the capturing
environment. When embeddings are unavailable, ZMem prints a one-time-per-process
warning naming the reason and the resolved models dir on the first unembedded
capture, so silent drift does not recur.

**First-run lane diagnosis (issue #131).** A fresh install that degrades to
FTS5-only now says so, once per data directory, on four surfaces:

- The first unembedded live capture writes the sentinel
  `<data dir>/embedding-degraded.notice` (`reason=<slug>`, the resolved
  `models_dir`, the active `profile`, and a `timestamp`) and prints the
  degraded warning. Delete the file to re-arm the notice after fixing the
  model.
- `python skills/memory/scripts/store.py embedding-health --json` prints one
  compact JSON object (`reason`, `vector_status`, `notice_created`,
  `notice_present`, `models_dir`, `profile`, `last_successful_embed`,
  `last_successful_index`, `unembedded_backlog`) and, when degraded, the
  operator line `vector lane: degraded (<reason>)` on stderr. Every
  recognized degraded reason exits 0 — a degraded vector lane is a supported
  state; only an unreadable store exits 1.
- `doctor.py` carries the same reason vocabulary, the backlog count, and a
  top-level five-lane object (`fts`/`vector`/`entity`/`graph`/`temporal`,
  each entry carrying a lane status and optional reason) — a degraded
  lane never fails doctor.
- The host canary prints a `{"lanes": {...}}` JSON line BEFORE its
  verdict line on a passing self-test/compact/live run (it is not emitted
  on the skip/fail paths), with the isolated model env
  (`<data dir>/models`, `ZMEM_MODEL_AUTODOWNLOAD=0`) so an ambient value
  can never mask the lane.

Verify the shared cache and the checksum before installing a model:

```bash
# Resolve the shared cache path (the models CHILD of the store data dir):
ls ~/.zmem/models            # i.e. <store data dir>/models
# Print the SHA-256 of a candidate minilm.onnx (hashlib; portable):
python -c "from hashlib import sha256; print(sha256(open('minilm.onnx','rb').read()).hexdigest())"
# Or with coreutils / Windows:
sha256sum minilm.onnx        # certutil -hashfile minilm.onnx SHA256
```

The digest must match the pinned SHA-256 in
`skills/memory/scripts/embed_profiles.py` (`MINILM_SHA256`). Two remediation
actions — either one restores the vector lane when the runtime deps import
and the active profile is valid (`imports_missing` needs the embedding
runtime installed; `unknown_profile` needs a valid `ZMEM_EMBED_PROFILE`):
(1) install a checksum-matching `minilm.onnx` AND a `tokenizer.json` whose
bytes match its own pinned SHA-256 (`embed_profiles.TOKENIZER_SHA256` —
the tokenizer is digest-verified at load exactly like the model; restore it
from the plugin-bundled copy at `skills/memory/models/tokenizer.json`, or
fetch the upstream `Xenova/all-MiniLM-L6-v2` tokenizer.json whose digest
equals the pin) at the resolved models dir; or (2) set `ZMEM_MODEL_URL` to
a source whose bytes match the pinned SHA-256 together with
`ZMEM_MODEL_AUTODOWNLOAD=1`.
Note that the default Xenova export URL is NOT byte-identical to the
pinned hash — different ONNX export toolchains produce different bytes
for the same weights, which is exactly what the checksum refuses. No
credential-bearing URLs are involved in any of these flows.

### Imported namespace remediation

For imported rows whose namespace needs an operator-supplied correction, use an
ordered map of quoted `source_ref` prefixes to validated namespace targets:

```bash
<interpreter> <store.py> rekey-namespace --map map.yaml --dry-run
<interpreter> <store.py> rekey-namespace --map map.yaml --confirm
```

The map is a narrow UTF-8 YAML subset: unindented quoted pairs only, with blank
lines and full-line comments allowed. Entries are evaluated in file order, so
the first matching prefix wins. Preview is read-only and prints one count per
entry plus `unmapped`; apply takes one verified snapshot and transaction, moves
only matched live rows whose namespace changes, and records one decision-log
line per entry with separate `matched` and `moved` counts. A post-commit log
failure returns exit 3 and says explicitly that the map changes are committed;
pre-commit failures return nonzero without that committed-state diagnostic. Use
the verified snapshot with the restore command when recovery is required. Both
map modes and `reembed --check` refuse a store whose schema version is newer
than this plugin supports;
upgrade the plugin (or use the documented compatibility override) before
inspecting or changing that store. See the memory skill for the complete grammar
and failure semantics.

Source prefixes cannot contain control characters, whitespace, or `=` because
they are written as key/value fields in the decision log. Valid target namespace
values are percent-encoded in that log. Apply loads the optional sqlite-vec
extension when available to verify vector bytes; link endpoints are checked on
every apply.

### A git remote with a password in its URL

The namespace of a checkout comes from the URL of `origin`. zmem removes the
user name and the password. Before issue #758 a part of a password with a raw
`@` or `/` stayed in the namespace. zmem now removes these too, so the namespace
of such a checkout changes, and the memories under the old name are not found.
Move them once, on the machine that holds the store:

```bash
<interpreter> <store.py> rekey-namespace --from "project:<old name>" --to "project:<new name>" --dry-run
<interpreter> <store.py> rekey-namespace --from "project:<old name>" --to "project:<new name>" --confirm
```

`list` shows the old name. When the namespace holds knowledge pointers, do the
drain in `docs/KNOWLEDGE-COMPANION.md` first. The command moves live rows only:
a superseded row keeps the old name. Change the password in each case.

A remote without a password keeps its name. The one exception is a URL with
text that is not a port after a host without a dot, and an `@` in a later folder
(`rclone://remote:dir/a@b.example/x`). In these forms zmem cannot tell a
password from a host or a path, so a part of the password stays in the name:

- a raw `/` with nothing or only digits between the `:` and it
  (`user:12/rest@host`), because that reads as a host and a port;
- a raw `/` when the user name has one letter or holds a dot, or when the next
  host has no dot and no port (`user:pass/word@gitea/org/repo`);
- a raw `@` and then a raw `/` (`user:one@two/three@host`);
- a raw `/`, then an `@` and a name with a dot or a port, then a `/` again
  (`user:one/two@three.four/five@host`);
- an `@` in a user name without a password (`me@corp.example@host`), except when
  that text looks like a token;
- a URL without a path after the host (`https://user:password@host`).

Write `@` as `%40` and `/` as `%2F` in a password: these forms are always
removed when a path follows the host. Or keep the password out of the URL, in a
git credential helper.

## Cross-platform hook execution

Hook commands are launched via `node hooks/zmem-launch.js`, not `bash` directly.
This avoids a Windows-specific issue where bare `bash` resolves to WSL's
`bash.exe` instead of Git Bash (WSL bash cannot run these scripts). Node.js is
guaranteed to be on the PATH (ZCode is a Node app), so it resolves reliably on
all platforms. The launcher auto-detects the correct bash and execs the hook
script under it — no manual configuration needed.

If the auto-detection fails (non-standard Git install), set the
`ZMEM_BASH_PATH` environment variable to your bash executable path.

### Stop-hook controls (ZCode db reader)

The Stop hook's failure detector reads ZCode's episodic db
(`~/.zcode/cli/db/db.sqlite`) read-only (a `mode=ro` SQLite URI plus
`PRAGMA query_only`) and never waits on a busy database for long. Three
environment variables control it:

- `ZMEM_FAILURES_DB_TIMEOUT_S` — seconds the reader waits for a busy ZCode db
  before reporting a substrate error and failing open (default `1.0`; clamped
  to 0.1–5.0; an invalid value falls back to the default;
  `store.py failures --db-timeout <s>` overrides).
- `ZMEM_ZCODE_DB` — path override for the ZCode db, so tests and operators can
  point the detector at a scratch copy without touching `~/.zcode` (empty or
  unset means the default path).
- `ZMEM_REFLECT` — set to exactly `0` to disable the Stop hook entirely;
  unset, empty, or any other value keeps it enabled.

#### A/B test under ZCode lock storms

To measure whether the Stop hook contributes to ZCode `database is locked`
events, run the same parallel-subagent workload twice — once with
`ZMEM_REFLECT=0` exported in ZCode's environment (hook fully disabled) and
once without — and compare the counts:

```bash
grep -cF "database is locked" ~/.zcode/cli/log/zcode-<date>.jsonl
```

A count that does not change with the hook disabled shows no measurable
contribution from the hook in that run (it does not prove the hook can never
contribute); a count that drops is the contention the bounded read-only reader
addresses.

## License

MIT
