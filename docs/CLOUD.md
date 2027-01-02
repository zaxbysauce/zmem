# Cloud / GitHub Sessions

ZMem's store (`~/.zmem/store.sqlite`) is local-first and box-wide by design —
which means a session with no filesystem access to that box (a Claude Code
cloud session, Claude Code Remote/CCR, a GitHub Action, or any other machine)
cannot read or write it directly. This doc covers the three supported ways
to give those sessions useful memory anyway, roughly in order of effort and
capability:

| Tier | What it gives the cloud session | Effort |
|---|---|---|
| 1 — Memory pack | Read-only snapshot of top project + global memories, committed to the repo | Lowest |
| 2 — closeout-remote + /ingest-harvest | Write path, but staged through human/agent review before it lands | Medium |
| 3 — Private sync repo | Full read (FTS-only recall) + write (outbox) loop, no manual copy/paste | Highest |

**Quick decision tree:**

- Need the cloud session to just *know* your conventions (read-only)? → **Tier 1**
- Need it to occasionally *write back* discoveries for review before they land? → **Tier 2**
- Need a frequent, no-copy-paste read + write loop? → **Tier 3**

Pick the lowest tier that solves your problem. Tier 1 alone is enough for
"the cloud session should know our conventions." Tier 2 is enough for
occasional cloud sessions that discover something worth keeping. Tier 3 is
for cloud sessions that run often enough that a manual harvest loop is
friction.

Codex sandbox note: a local Codex session that cannot write the canonical
shared store path behaves like a cloud/remote session for store access
purposes. Do **not** silently point it at a second physical store. Either:
- add the canonical store directory as a writable root, or
- keep one canonical store on the machine and use a local broker that owns it
  while Codex calls into that broker.

This doc still assumes **single-machine phase 1** (for fleet deployments see the parity contract in [`docs/FLEET.md`](FLEET.md), which supersedes this assumption): one canonical physical
store path on one machine. The tiers below are hand-off/sync mechanisms, not a
license to let each host invent its own store path.

These cloud-session "Tiers 1-3" are a distinct numbering from zmem's own
memory tiers (Tier 0 core.md, Tier 2 semantic store) described in
`skills/memory/SKILL.md` — the two schemes happen to overlap in the numbers
1 and 2, but they classify different things (cloud hand-off mechanism here vs.
where memory physically lives there) and the overlap is coincidental.

## Governed dataset paths (issue #134) — export, publish, import

Beyond the sync tiers below, zmem ships an explicit, governed dataset
artifact layer with **four distinct paths** — local export, private sync,
explicit Hub publish, and revision-pinned import. SQLite stays the source of
truth in every one of them; the dataset artifact (Parquet records +
`manifest.json` + `README.md`) is disposable and rebuildable, and no
embeddings or derived index bytes ever leave the store through it.

### Path 1 — Local export (`export-dataset`)

```bash
<interpreter> skills/memory/scripts/store.py export-dataset ./my-dataset \
  --namespace "project:github.com/you/your-repo"
```

Writes `manifest.json`, `README.md`, and `data/*.parquet` (one record file
per family: memories, episodes, episode_members, links, and — since the
#414 round — memory_expiry side records). Deterministic: two
exports from one store snapshot produce byte-identical artifacts. Tombstones
are audit-only by default; `--include-tombstones` produces the audit view.
An unscoped export (every namespace) demands `--all-namespaces --yes`, and
an omitted `--namespace` is resolved from the project — if no project
namespace can be determined, the command refuses rather than silently
exporting a global scope.

### Path 2 — Private sync

The Tier 3 sync-repo contract below (plaintext content, write access =
store content, keep it **private**) applies with full force to anything a
dataset export contains — a dataset export is a complete authority
projection of the exported namespaces, not a redacted view. Keep generated
datasets under the same access discipline as the store itself until they are
deliberately published.

### Path 3 — Explicit Hub publish (`publish-dataset`)

```bash
<interpreter> skills/memory/scripts/store.py publish-dataset ./my-dataset \
  hf://datasets/you/your-memories
```

Publication is **explicit-only**: no capture path, hook, provider, queue,
ledger, cron, or MCP surface ever publishes; `store.py publish-dataset` is
the only process boundary, and Hub datasets are private by default. The
target must be `hf://datasets/owner/repo`, and every serialized row (plus
tags, source references, governance fields, README, and manifest) is scanned
with TruffleHog before upload:

- clean scan → publish proceeds;
- a flagged row is **held back** — removed from the upload and reported in
  `held_back.json` (id, reason, checksum). A positive finding is never
  bypassable;
- TruffleHog missing → the publish refuses; `--allow-unscanned` is the only
  bypass and is recorded in the dataset manifest;
- scanner failure (any other exit) → refuse, no override. The invocation
  passes `--fail` so a finding-bearing scan can never masquerade as clean;
- `held_back.json` is written **next to the local export only** — it is an
  audit record of secret content (row ids + content-derived checksums) and
  is deliberately never uploaded.

Republishing over namespaces the target already carries demands `--yes`,
as does publishing to a target repo that already exists **public**
(`create_repo` cannot change the visibility of an existing repo, so zmem
refuses a public target instead of silently writing into it — the publish
result reports the actual visibility either way). Commits are CAS-guarded:
one parent-conflict retry, then fail closed. When rows are held back, the
uploaded artifact is **re-hashed over the surviving rows** and the published
manifest carries that new `source_snapshot_hash`/`export_snapshot_id` —
importers must use the revision reported by the publish (printed as
`dataset revision`), not the pre-publish export hash.

### Path 4 — Revision-pinned import (`import-dataset`)

```bash
<interpreter> skills/memory/scripts/store.py import-dataset ./my-dataset --revision <source_snapshot_hash> --dest ./imported-snap
<interpreter> skills/memory/scripts/store.py import-dataset hf://datasets/you/your-memories --revision <40-char-commit-sha> --dest ./imported-snap
```

The revision must match the dataset's `source_snapshot_hash` exactly (Hub
sources additionally require the 40-character commit SHA and read only the
local Hub cache for that SHA). Every record checksum is verified, then the
import builds an **isolated snapshot** — `<dest>/snapshot.sqlite`, written
atomically and never the caller's store — applying filters before recall:
`--namespace` (an absent namespace refuses; no empty substitute),
`--min-confidence`, `--min-trust`, `--taint`, `--include-tombstones`, and
temporal validity (rows not yet in force — `valid_from` in the future — and
expired rows are dropped). Episodes whose summary row is excluded by a
filter import with an empty `summary_memory_id` rather than a dangling
reference. Scope note: the snapshot hash certifies RECORD content; the
manifest-level `governance`/`namespaces` metadata sits outside that chain,
and records are materialized fully in memory (bounded per row by the
store's content cap) — datasets are sized for personal-memory corpora,
not unlimited streams. Point recall at the snapshot by running later commands with
`ZMEM_STORE=<dest>/snapshot.sqlite`.

## Provenance lookup (issue #139)

`source` is an explicit, local read-only lookup over an existing memory's
evidence association. It is useful when a local session needs to inspect the
source window that justified a row; it is not a general transcript or file
browser. The resolver authorizes the namespace and source authority first,
then uses the associated evidence. If an association is present but its
source is missing, unsafe, ambiguous, or unavailable, the command refuses and
does not fall back to the row's `source_ref`.

```bash
<interpreter> skills/memory/scripts/store.py source --id <memory-uuid> --context 2
<interpreter> skills/memory/scripts/store.py source scan --id <memory-uuid> --needle "literal text"
```

`--context` is bounded to 0 through 20. `source scan` is a literal scan of one
resolved session, returns at most 50 matches, and reports truncation when more
than 50 matches are found; its needle is never interpreted as a regular
expression. Malformed `--context` or scan input uses the command's single
`store.py: error: ...` line and exit 2 contract. Resolution failures are
visible nonzero refusals.

When `HERMES_HOME` is unset, native Hermes provenance uses Hermes' own
canonical-home resolver. JSONL remains a bounded fallback only when that
resolved home has no canonical database.

The show result has exactly these keys: `memory_id`, `namespace`, `source_ref`,
`evidence_ids`, `source_kind`, `source_path`, `session_id`, `capture_time`,
`turn_start`, `turn_end`, `byte_start`, `byte_end`, `context_requested`,
`context_returned`, `truncated`, `truncated_reason`, `excerpt_sha256`, and
`excerpt`. File-backed hosts select the original UTF-8 byte range before
decoding, redaction, and hashing, so their byte offsets refer to the original
file. Native Hermes and ZCode stores retain their verified source/session/
message anchors but expose explicit `null` byte offsets because those stores do
not retain the original UTF-8 transcript byte stream.

Authorization is evidence-first and local. `source_ref` is accepted only as a
relative approved name or recognized scheme identifier; absolute paths, URLs,
UNC paths, parent escapes, reparse escapes, arbitrary roots, and raw memory
files are refused. `ZMEM_TRANSCRIPT`, `ZMEM_AGENT_TRANSCRIPT`, and
`ZMEM_CODEX_MEMORY` are trusted operator selections of one exact local regular
file, including when that file is outside the repository or a conventional
home. A relative basename can select only the exact configured file; it cannot
select a sibling, parent, alternate file, or a new root. `ZMEM_HERMES_SESSIONS`
and `HERMES_HOME/sessions` establish directory authority and retain their
resolved containment, regular-file, reparse, count, and size checks. With no
explicit input, the canonical defaults are `~/.codex/MEMORY.md` and
`~/.hermes/sessions`. Memory rows, evidence rows, and other provenance
metadata never grant file-reading authority. A nonempty `ZMEM_NAMESPACE` value
is used as the explicit scope. Otherwise, namespace resolution uses the
normal project identity with cache writes and cache drops disabled for this
read. Source lookup always retains the exact requested namespace; compatibility
aliases are followed only when both sides are nonempty `project:*` namespaces.
Malformed metadata refuses safely. Aliases outside that project-to-project
shape are not followed, while the exact requested namespace remains usable;
this cannot widen source authorization. Ordinary recall and namespace
migration are unchanged. Source lookup opens an existing store with
SQLite `mode=ro` and `query_only=1`; it does not migrate, checkpoint, rekey,
lease, queue, feedback, telemetry, transcript, or cache state.

SQLite's coordination behavior has one measured boundary. For the existing
canonical zmem store, SQLite may create its exact coordination sidecars and
update SQLite-managed SHM; a newly created WAL must be empty, while
the database and any pre-existing WAL remain byte-identical. External native
WAL sources require existing regular safe sidecars; the resolver may coordinate
an existing `-shm`, but it must not create or delete source sidecars. These
preflight checks do not prove a concurrent host replacement is race-free;
changes or failures after preflight remain visible refusals.

Hermes native lookup uses the pinned provider's read-only `SessionDB` API. If
the canonical Hermes database exists but import, open, validation, or provider
lookup fails, the resolver refuses without using an export. A JSONL export is
accepted only when that canonical database is absent, only from an explicitly
permitted local export, and only within the 50-file and 8 MiB bounds. No runtime
provider download or installation occurs during lookup; the pinned provider
lane is provisioned by CI and validated before the fixture is created.
Repository maintainers must make the `test-source-hermes` status required in
branch protection; adding the workflow does not enable that policy by itself.

## Governed training views (issue #135)

Training views are a local, reviewed projection of completed task captures.
They are separate from `export-dataset`: the training exporter never syncs
capture rows, transcript text, embeddings, or event vectors, and it never
publishes to a remote service. The local capture, review, correlation, and
snapshot-binding tables are retained for the doctor and backup/restore paths,
while ordinary sync remains unchanged.

Every automatic Claude, Codex, ZCode, and Hermes hook may create a partial
capture, but capture governance defaults to deny. A denied or missing policy
stores only capture metadata and a reason; it does not store prompt,
response, fence, ops-token text, hashes, or embeddings. Capture consent allows
local redacted partial storage, but does not grant export consent.

The Claude, Codex, and ZCode launcher callbacks are keyless unless their
payload explicitly supplies the supported stable `capture_key` or `turn_id`.
Keyless callbacks create fresh partials without a reusable sidecar; under
default-deny they contain metadata only, while configured capture consent
permits bounded redacted content. Later observations or delivery snapshots
cannot bind to those partials automatically. The current masking covers
credential-like values,
email addresses, and filesystem paths. It is not comprehensive PII
anonymization; hostnames, usernames, and other identifying values may remain
and must not be treated as masked by default.

The state machine is deliberately staged:

1. The hook stores a `capture_id` and, when the actual injection result is
   emitted, an immutable delivery snapshot. `capture_id` is local store
   correlation; `host_task_id` is used only when the host supplied one.
2. A trusted local workflow acknowledges the delivery snapshot. This is a
   local-operator attestation, not an external reviewer or display receipt.
   Host observations, Stop, tool success/failure, and displayed text do not
   count as acknowledgement or an outcome.
3. A trusted verifier completes the capture with a supported outcome, evidence
   id, and scoped memory ids. Completion validates the current export
   governance and associates the exact evidence/memory pairs in one
   transaction. Reviewer accepted correction pairs also require the configured
   reviewer fields and correction closeout. Reviewer trust is local-operator
   trust for this workflow; no external reviewer registry is implied.

Completion evidence is type checked against the outcome: test, compile, and
lint outcomes require test_result evidence; user_acceptance requires turn
evidence; reviewer_acceptance accepts turn or correction evidence. When
correction_closeout is true, the outcome must be reviewer_acceptance and the
evidence must be correction evidence.

The explicit local adapters use JSON input files so the attestation and
completion fields can be reviewed before the write:

```bash
<interpreter> skills/memory/scripts/store.py capture-training-delivery \
  --input delivery.json
<interpreter> skills/memory/scripts/store.py capture-training-acknowledge \
  --input acknowledgement.json
<interpreter> skills/memory/scripts/store.py capture-training-completion \
  --input completion.json
```

The delivery command returns the store `capture_id` and an immutable
`delivery_snapshot_id`; acknowledgement and completion resolve the capture
through that snapshot id. Replaying identical trusted input is idempotent.

The acknowledgement response retains `capture_id`, `delivery_snapshot_id`, and
`state`. It also returns `replayed`, the original
`historical_acknowledgement.acknowledged_at`, and `current_consent`.
`current_consent.eligible` reports permission under capture-time governance.
Its reason is `null` when eligible, or `revoked`, `governance_missing`, or
`quarantined` in that order. A revoked replay reports the original receipt and
the current `revoked_at` timestamp. Export still requires separately verified
completion, evidence, and export governance.

The exporter rechecks its input before replacing public files. If the source
changes after the export snapshot ID was bound, the previous generation
remains available and you can retry with a new snapshot ID.

No host callback may supply `source_memory_ids` as export authority or infer a
verified outcome from observations.

An independent local review is required for reviewer-acceptance corrections:

```bash
ZMEM_TRAINING_CALLER_ID=operator-a \
ZMEM_TRAINING_REVIEWER_IDS=operator-b \
<interpreter> skills/memory/scripts/store.py capture-training-review \
  --input review.json
```

`ZMEM_TRAINING_CALLER_ID` identifies the trusted local operator invoking the
adapter. `ZMEM_TRAINING_REVIEWER_IDS` is a comma-separated allow-list, and the
reviewer must differ from the verifier recorded in the completion. These
environment variables establish a local workflow boundary; they do not claim
that a hostile process on the same machine is an external reviewer. Correlation
keys and host task ids are local metadata used to associate delivery and
observations, never export authority.

### Exporting reviewed views

Install the declared training dependency in the same Python environment that
runs the store host before enabling export:

```bash
python -m pip install --disable-pip-version-check \
  -r skills/memory/scripts/requirements-training.txt
```

The Hermes server requirements contain only the MCP server dependencies. They do
not install the optional training exporter, so installing them alone keeps
PyArrow out of the shared host environment:

```bash
python -m pip install --disable-pip-version-check \
  -r hermes-plugin/server/requirements.txt
```

Install `requirements-training.txt` separately in the interpreter that runs
`export-training` when Parquet output is needed.

After installing or updating a plugin, reload the host so its cache uses the
new release tree, then run the read-only doctor and confirm the training
dependency check. Doctor reports the exact requirements-file command when
PyArrow is unavailable; it never installs packages or edits host state.

Export requires an immutable source snapshot and an explicit reviewer
confirmation before opening the store:

```bash
<interpreter> skills/memory/scripts/store.py export-training ./training \
  --snapshot-id <snapshot-id> \
  --reviewer-confirmed \
  [--namespace project:github.com/you/your-repo] \
  [--quarantine-raw]
```

`DIR` is the training output directory itself. It contains
`sft-000.parquet`, `preferences-000.parquet`, `manifest.json`, and
`deletion-map.json` directly. With `--quarantine-raw`, the top-level
`quarantine-manifest.json` is also written directly under `DIR`; its bounded
redacted dump is written under `DIR/quarantine/`. `deletion-map.json` is derived
deduplication and exclusion metadata for the export; it does not delete canonical
SQLite rows or prior output directories. It uses the same verified, acknowledged
completion gate as SFT and preference output; partial, refused, revoked,
incomplete, or capture-quarantined records never reach any derived artifact.
The main manifest records row counts and the export snapshot identity. A
missing PyArrow dependency or failed nonempty semantic dedup closes the export
before output is published.

Training output is staged on the same volume and validated before publish; a
persistent sibling advisory lock serializes writers on supported local
filesystems. NFS and SMB support is not promised. Data files are replaced
first and the manifest is written last as the completion marker. Parquet,
quarantine, deletion-map, and staging files are operator-owned disposable
artifacts; canonical SQLite rows remain the retention authority. SQLite capture
purge does not delete operator-owned published export folders. Consumers must
reject a directory without a valid final manifest.
The exporter records detached quarantine cleanup before publishing and removes
the retired files after releasing SQLite writer admission. If cleanup fails after
publication, the command reports an error and leaves the completed manifest in
place. A subsequent confirmed export to the same directory retries cleanup under
the output lock before reading source data, including after a process interruption.
If recursive deletion still fails, a newer export without `--quarantine-raw`
can publish while the command continues to report pending cleanup. New
quarantine dumps require the previous cleanup to finish. Doctor can still report
staging residue when no export is retried. An unremovable cleanup marker
whose recorded trees are all gone does not block a later export.
If the filesystem prevents detaching the public quarantine directory, export
reports the error and keeps the previous data files. The previous manifest is
restored only if its selection still matches the revalidated source. Otherwise,
consumers see an incomplete export until the directory can be detached and the
new generation published.
The exporter bounds work at 10,000 source captures by default; operators can
set ZMEM_TRAINING_MAX_ROWS to a lower positive limit. Exceeding the limit
fails before publication and leaves no new manifest.
Doctor reports incomplete staging output, illegal capture states, missing
redaction metadata, and stale local capture records for cleanup. Revoked rows
are counted informationally and remain excluded from export.
Doctor remains read-only by default. After confirming no export is active, an
operator can explicitly remove only stale direct, non-symlink
`.training-staging-*` siblings of `DIR` with:

```bash
python skills/memory/scripts/doctor.py \
  --project . --training-output ./training \
  --cleanup-training-staging --confirm-no-training-export
```

The cleanup skips candidates newer than 24 hours and rechecks their mtimes
before removal. For `./training`, a candidate is `./.training-staging-*`.
Doctor does not inspect the writer lock and cannot prove that an export is
inactive, so the confirmation flag is an operator assertion; consumers still
reject any output missing its final manifest.

The Hermes `sync_turn` callback automatically attempts to record a fresh partial. It establishes a
reusable association before detached observations only when the host supplies
an explicit `capture_key` or `turn_id`; otherwise the partial remains keyless.
The Hermes capture subprocess is intentionally synchronous and has its own
5-second per-operation bound. It can still contend with the store's 5-second
SQLite busy timeout, and capture may add up to 5 seconds to `sync_turn` or the
session-end maintenance path. There is no whole-callback wall-clock guarantee;
capture failures remain fail-open to the host. The Claude, Codex, and ZCode
launcher start path is also synchronous with a private 5-second capture cap,
clamped to the remaining 12-second watchdog deadline with a 500 ms output
reserve. A full 5-second capture leaves roughly 6.5–7 seconds for the rest of
the path, so the watchdog can preempt recall even though the store recall
budget is 8 seconds. The outer launcher watchdog protects the host hook process
and does not turn a partial capture into an acknowledgement, outcome, or
verified export.

Capture retention is local SQLite retention. Purging expired rows does not
remove earlier operator-owned training output folders or their published
copies. Doctor reports an intentional expired-retention warning with
`status: "warn"`; after checking that no export is active, run
`<interpreter> <store.py> purge-training-captures --confirm` and rerun doctor.

## Tier 1 — Memory pack (read-only snapshot, committed to the repo)

The simplest option: periodically export the store's most relevant memories
for a project into a single markdown file, commit it, and point the repo's
`CLAUDE.md` at it. Any session that can read the repo — cloud or local — then
gets that memory for free, with no store connection at all.

Scope note: this Tier-1 pack is repo-committed CONTEXT for sessions without
a store connection — it is NOT the fleet's offline fallback. When a machine
runs against a hub (`ZMEM_REMOTE_URL`), hub unavailability is served by
T-11's broker snapshot (issue #290: revisioned, 72 h-expiring,
principal-scoped, refreshed on reconnect — see `docs/FLEET.md`), and hub
disaster recovery is T-12's Litestream replication (issue #291) — neither
reads this pack.

```bash
<interpreter> <store.py> export-pack \
  --namespace project:github.com/<org>/<repo> \
  --out <repo>/.zmem-pack.md \
  [--project-limit 50] \
  [--global-limit 15] \
  [--min-confidence 0.6] \
  [--max-bytes 32768]
```

- `--namespace` — required; the project namespace to export (see `resolve_namespace`
  in `skills/memory/scripts/host.py` for how that key is derived from a git
  remote).
- `--out` — where to write the pack (default: stdout). Commit this file to
  the repo.
- `--project-limit` — max rows pulled from the project namespace (default 50).
- `--global-limit` — max rows pulled from `user:global` (default 15), so
  portable lessons ride along without drowning out project-specific ones.
- `--min-confidence` — floor below which a memory is not worth shipping into
  a pack a cloud session can't independently verify (default 0.6).
- `--max-bytes` — budget, in UTF-8 bytes, over the **whole rendered pack**
  (default 32768), so a large store can't silently balloon the pack into
  something that eats context budget. Precisely:
  - Each bullet is tested against the pack as rendered so far — structural
    framing (the auto-generated header comment, the title, the section
    headings, any `(none)` placeholder) counts toward the cap, so at an
    absurdly small `--max-bytes` every bullet is omitted and only the
    framing renders. The only text appended after the budget walk is the
    trailing omitted-count note and, if a later section is empty, that
    section's heading + `(none)` — which is why the file can exceed the
    budget by that trailing framing alone, never by an earlier bullet.
  - A bullet is emitted whole or not at all — never truncated.
  - A bullet that would exceed the remaining budget is skipped and counted,
    and the walk continues: later, smaller rows still make it in. One long
    memory does not evict the rest of the pack.
  - Skipped rows are reported in a trailing
    `*(N row(s) omitted to stay within --max-bytes=…)*` note.
- **Credential withhold** — since 0.144.0 (issue #443) the pack is a
  filtered surface: a credential-shaped row renders as
  `[WITHHELD: SECRET]` instead of its content (never silently dropped), and
  a credential-shaped `--namespace` is blanked in the title and in the
  empty-pack refusal line.
- **Exit code** — `export-pack` exits `2` when the pack would be empty (no
  live rows at/above `--min-confidence` in `--namespace` **and** none in
  `user:global` — e.g. a wrong or not-yet-populated namespace), and `0`
  otherwise. Check the exit code before committing `--out`'s file rather than
  assuming a nonempty write.

`export-pack` ships in zmem 0.5.0.

### Wiring it in

1. Generate the pack (command above) and commit `.zmem-pack.md` to the repo
   root (or wherever your `CLAUDE.md` conventions expect generated docs to
   live).
2. Add a line to the repo's `CLAUDE.md`:
   ```markdown
   Read .zmem-pack.md before non-trivial work.
   ```
3. Refresh on a cadence. Two good triggers:
   - **On closeout** — add an `export-pack` call to the end of your local
     `closeout` routine (or a wrapper script) so the pack updates whenever
     new memory is captured for that project.
   - **Scheduled task** — a cron job / Task Scheduler entry / CI workflow
     that runs `export-pack` and opens a PR (or commits directly, if your
     branch protection allows it) on a fixed interval (daily/weekly is
     usually enough — memory doesn't change that fast).

The pack is a **snapshot**, not a live connection: a cloud session reading it
never sees anything captured after the last refresh, and it cannot write
back through this path at all. That's what Tiers 2 and 3 are for.

## Tier 2 — closeout-remote + /ingest-harvest

For a cloud/CCR session that discovers something worth keeping mid-session,
Tier 1 doesn't help (it's read-only and stale). Tier 2 gives a write path,
but staged: the remote session drafts a harvest, and a session **with** store
access reviews and dedups it before anything is actually written. Nothing a
remote session claims is trusted blind.

### The contract

1. **On the cloud/remote session**, at end-of-session (or whenever the user
   says "closeout" there), invoke the **`closeout-remote`** skill
   (`skills/closeout-remote/SKILL.md`). It applies the same high capture bar
   as the local `closeout` skill — zero captures is a fine outcome — and
   emits a single fenced JSON array, one object per captured item:
   ```json
   [
     {
       "namespace": "user:global",
       "type": "lesson",
       "content": "...",
       "tags": "a,b",
       "signal": "test",
       "why": "..."
     }
   ]
   ```
   Namespace defaults to `user:global`; a `project:github.com/<org>/<repo>`
   namespace is only used when verified from a real `github.com` remote URL
   — remote/CCR sessions see a loopback proxy remote instead
   (`http://local_proxy@127.0.0.1:<port>/git/<org>/<repo>`), and the skill
   either derives org/repo from that path (stating so in `why`) or falls
   back to `user:global` when unsure.
2. **Delivery.** The skill pastes the JSON directly in the reply. If the
   remote session has a working branch, it *also* writes the same JSON to
   `zmem-harvest/<short-session-id>.json` in the repo and includes that file
   in the branch — so the harvest survives after the conversation ends and
   can be picked up later (e.g. when the branch is checked out locally, or
   the PR is reviewed).
3. **On a session with store access**, run the **`/ingest-harvest`**
   command (`commands/ingest-harvest.md`) against either the pasted block or
   the `zmem-harvest/*.json` file. That command:
   - parses the harvest,
   - runs a dedup recall (`store.py recall --query ... --namespace ...`)
     for each item and reads the near-hits,
   - merges/trims/drops overlapping items (capturing nothing from an item is
     valid),
   - ingests the survivors via `scripts/ingest_harvest.py <file> --source-ref
     session:<batch-tag>` (or per-item `store.py add`),
   - verifies with a follow-up recall and reports added/merged/dropped with
     reasons.

The capture bar is applied **twice**: once by the remote session drafting
the harvest, and again — against the real store, which the remote session
could never see — by the ingesting agent. That second pass is not optional;
it's the only thing standing between a remote session's self-assessment and
what actually lands in the shared store.

### Why the on-branch copy matters

A pasted JSON block lives only in that conversation's transcript. If the
conversation is closed before anyone runs `/ingest-harvest`, it's gone.
Writing `zmem-harvest/<short-session-id>.json` into the branch means the
harvest rides along with the PR — reviewable, diffable, and pickable-up by
whoever merges or later checks out that branch, with no dependency on the
original conversation still being open.

## Tier 3 — Private sync repo (`export-jsonl` / `ingest-jsonl`)

For cloud sessions that run often enough that Tier 2's manual harvest loop
becomes friction, Tier 3 gives the cloud session its own real (if smaller)
copy of the store, kept in sync through a private git repo — no manual
copy/paste, no waiting for a human to run `/ingest-harvest`.

### Trust model — read this before setting Tier 3 up

**Write access to the sync repo is write access to the content of your local
memory store.** There is no weaker way to state it. Anyone (or anything) that
can push a JSONL file the local side later ingests can:

- insert arbitrary rows into any namespace they name — **including
  `user:global`**, which is injected into the context of *every* future
  session on this box, in every project;
- choose the `confidence` and `signal` those rows carry, and therefore how
  highly they rank in recall and whether they clear `export-pack`'s
  `--min-confidence` floor into a committed pack;
- with `--allow-tombstones`, kill live local rows by id.

That is a persistent instruction-injection channel into your own agent, not
just "some data got synced." zmem reduces the blast radius — incoming rows
are validated and clamped, remote content is sanitized before it is rendered
into a pack, tombstones against live rows are refused unless you explicitly
opt in — but none of that makes an attacker-controlled sync repo safe. It
makes an *honest* sync repo survivable when a row is corrupt.

So: keep the sync repo **private**, restrict who and what can push to it,
prefer a PR (reviewable) over a direct push for the outbox, and give it the
same care you give the store itself. Treat a compromise of the sync repo as a
compromise of the store, and rebuild rather than "clean up" — see the
`--allow-tombstones` rule below for which direction of ingest is trusted.

#### Ingesting a file you do not fully trust (issue #282)

Any ingest whose sender is NOT authoritative over this store — another
machine's outbox, a peer exchange — must run:

```
ingest-jsonl --in FILE --trust untrusted-peer \
  --allow-namespace <your namespaces...> [--attribute-host <this box>] \
  --capture-mode auto
```

Peer mode clamps self-declared trust fields (taint, signal grounding,
confidence, trust score, usage counters and state revision), drops path
patterns (a match would skip the relevance check before an edit), stamps
caller-derived attribution and provenance, gates EVERY record kind against
the allow-list (evidence records refused outright), refuses `type: event`
rows (issue #503: the default lane refuses the row and ends its summary line
with `peer_type_refused=N`; `--strict` refuses the whole file), and refuses
tombstone authority. The default lane can continue past a corrupt row.
`--strict` makes violations fatal. The default `--trust authoritative`
path imports new rows from a trusted export. For an existing row, a greater
`state_rev` advances the counters, confidence, tags and trust score in one
write when content, namespace and type match. The local row keeps its safety
tags (`prompt-injection-risk`, `auto-redacted`). Equal or lower revisions
preserve local state. Pre-v20 exports read as revision zero. A peer file can
submit an authority-bearing link (`contradicts`, `supports`, `updates`)
only when it authored both endpoints. The default lane refuses other such
edges and counts them in `authorship_refused`. `--strict` refuses the whole
file.

Scheduled obligations are local, session-scoped references. JSONL can carry
the referenced memory row. Neither peer nor authoritative import creates,
acknowledges or cancels a local obligation. An authorized tombstone can make
the referenced memory ineligible for pending delivery while the local sidecar
remains unchanged.

Peer mode also decides how secrets are handled (issue #505): a peer file is
never treated as your own writing, so it always gets the `auto` secret
policy whatever `--capture-mode` says. A credential-shaped value is redacted
before it is stored. Rows containing values that cannot be redacted safely
are refused without writing a quarantine copy. The original peer file
retains the refused input. Other refusals enter the quarantine ledger only
after their payload has been sanitized. The default lane reports dropped
and quarantined rows separately. `--strict` refuses the whole file on an
unredactable value.

Operator-side argument values stay out of the shell (issue #517): `update`
reads its content and source reference from `--content-file` / `--source-ref-file`
(strict UTF-8, byte-exact), the `hygiene` report passes each value through an
`.owner`-marked sidecar next to the report instead of quoting it into a
command, and its per-shell command updates the `none` row with that row's own
content. Nothing here changes what a remote client sends: the queued-operation
payload still carries the value itself, and `--content-file` is resolved by the
local CLI before the operation is built.

**A peer is never authoritative over a row it did not author.** Where the
boundary is authorship rather than namespace, the summary counts it
separately from the namespace gate: `authorship_refused=N` (on top of
`namespace_refused=N`) for a `memory_expiry` aimed at a row this import did
not land, because an allow-listed namespace necessarily holds local rows. That
gate covers *mutations*, so replaying a file you already accepted stays a
no-op: a lifetime already recorded for the row is left exactly as it is. A
peer that re-states a row's expiry with DIFFERENT values is still refused —
the tolerance is identical-only, and under `--strict` the refusal is fatal for
the whole file.

### The pattern

- **Local side** (the box that owns the real `~/.zmem` store) periodically
  exports the store to JSONL and pushes it to a **private** sync repo (never
  the public/working repo — this is your memory, not shippable content):
  ```bash
  <interpreter> <store.py> export-jsonl \
    --out sync/memory.jsonl \
    [--namespace NS] \
    [--include-superseded]
  # commit + push sync/memory.jsonl to the private sync repo, on a cadence
  ```
  Omit `--namespace` to export everything; `--include-superseded` also ships
  tombstones (useful if the cloud side should know something was corrected,
  not just see it silently vanish).

- **Cloud side** clones both the `zmem` plugin repo and the private sync
  repo, points `ZMEM_DATA` at a workspace-local directory (never a shared
  path), and initializes + ingests:
  ```bash
  export ZMEM_DATA=/workspace/.zmem-cloud
  python zmem/skills/memory/scripts/store.py init
  python zmem/skills/memory/scripts/store.py ingest-jsonl \
    --in sync-repo/sync/memory.jsonl \
    --allow-tombstones \
    [--source-ref REF]
  ```
  `--allow-tombstones` belongs **here** and only here in this loop: this file
  is your own box's export, the authoritative source for these ids, flowing
  downstream into a throwaway cloud store. A row you superseded locally must
  actually die in the cloud copy, or the cloud session keeps recalling
  something you already corrected. (See "Which direction gets
  `--allow-tombstones`" below.)

  **Exit code** — `ingest-jsonl` exits `2` when `--in` is missing or otherwise
  inaccessible (permission denied, is a directory, etc.) or contains no data
  lines whatsoever (empty or whitespace-only). It exits `1` when a quarantine
  write failed for any row (`quarantine_failed` non-zero), and `0` for every
  other outcome, including a file full of malformed rows: a bad row is never fatal
  to the run, it is counted and reported by line number on stderr, and the
  summary line (`added=… tombstoned=… tombstones_refused=… capture_refused=…
  quarantined=… quarantine_failed=… deduped=… skipped=… malformed=…`) always prints on stdout so "the run finished" and
  "every row landed" are never confused for each other. Check
  `malformed`/`tombstones_refused`/`capture_refused`/`quarantined` in that summary, not just the exit code, to
  know whether the file was clean. Under issue #180, `quarantined` is non-zero
  under `--capture-mode auto` when a row looked secret-like (source_ref,
  unredactable content, or unsafe path) and was NOT stored — the original row
  is appended to the store's `quarantine/` directory for operator review;
  `capture_refused` is non-zero under `--capture-mode reviewed` for the same
  shapes (refused, no quarantine record) — see the ingest-jsonl capture policy. (A file that is present and readable but
  not valid UTF-8 is a separate, unhandled failure mode outside this: it
  raises past `ingest-jsonl`'s own guard and exits `1` with a traceback.)

  This gives the cloud session real `recall`/`search`/`list` against that
  data. Skip installing the ONNX embedding runtime on the cloud box — plain
  `recall` (and `--hybrid` when embeddings are unavailable) already falls
  back to FTS5 keyword matching, which is enough for a cloud session that
  mostly needs "what does the project already know", without paying for a
  model runtime on every ephemeral cloud workspace.

  **Cross-project recall:** `recall`/`recent`/`search` accept
  `--include-global` (with `--global-limit`, default 3) to union the
  `user:global` tier into a project-scoped query, project-first so global rows
  never crowd out project rows (issue #18). This is what the automatic hooks
  use, so a cloud project-scoped session inherits cross-project lessons
  alongside the project ones. Going unscoped (no `--namespace`) still searches
  everything.

- **Cloud writes** go to an **outbox JSONL** rather than back into the real
  store directly, so the local side controls what actually merges into it
  (same principle as Tier 2's ingesting-agent review, just automated instead
  of manual). `export-jsonl` has no "only what changed this run" filter — it
  exports everything matching `--namespace` (or the whole store, if omitted)
  — so this necessarily re-exports rows the cloud store already ingested
  from the sync file, not just what the cloud session newly wrote:
  ```bash
  python zmem/skills/memory/scripts/store.py export-jsonl \
    --out sync-repo/outbox/<cloud-session-id>.jsonl \
    --namespace <whatever the cloud session wrote to>
  # commit + push to the sync repo
  ```
  That overlap is harmless, not wasteful-but-broken: re-shipping a row the
  receiving store already has does not duplicate it (details under "What
  re-ingesting the same row actually does"). It costs a little bandwidth, not
  correctness. If bandwidth matters, scope `--namespace` tightly to just the
  namespace(s) the cloud session actually wrote to.

- **Local side ingests the outbox** on its own cadence — **with**
  `--trust untrusted-peer`, because a remote session is not authoritative
  over your local rows. Peer mode clamps the file's trust claims, gates
  every record kind against `--allow-namespace`, and refuses tombstone
  authority outright (`--allow-tombstones` is a usage error with peer
  mode — stricter than merely skipping tombstones):
  ```bash
  <interpreter> <store.py> ingest-jsonl --in sync-repo/outbox/<file>.jsonl \
    --source-ref "cloud:<cloud-session-id>" \
    --trust untrusted-peer --allow-namespace <your namespaces...> \
    --capture-mode auto
  ```
  Repeated ingestion of the same outbox file — or overlap between two cloud
  sessions' outboxes — is safe in both lanes, peer mode included (the
  authorship gate blocks *mutations* of rows this import did not author, so
  re-stating a lifetime the store already holds is a no-op). Same exit-code
  contract as the cloud-side ingest above: `2` only for a missing/inaccessible
  or empty/whitespace-only outbox file, `0` otherwise (malformed rows never
  fail the run). A cloud outbox is remote-authored data: ingest always tags
  `prompt-injection-risk` on rows matching injection patterns (in every mode),
  and `--capture-mode auto` additionally redacts secret-like values and
  quarantines rows that look secret-like (source_ref, unredactable content,
  or unsafe path — counted as `quarantined`, original row recorded under the
  store's `quarantine/` directory). Prefer `auto` for an outbox you do not
  fully control.

- **Re-embed after ingesting an outbox.** Ingest only computes an embedding
  when the embedding runtime is available on the ingesting box; rows that
  land without one are FTS-only until they are embedded, so semantic recall
  and dedup silently under-perform on exactly the newest knowledge:
  ```bash
  <interpreter> <store.py> reembed   # backfill missing embeddings
  # or convert the whole store to another profile:
  #   reembed --all [--profile NAME] [--batch N] [--dry-run] [--confirm]
  ```
  Cheap and idempotent — it backfills only live rows that are missing an
  embedding. Put it at the end of your ingest cadence.

### Which direction gets `--allow-tombstones`

`ingest-jsonl` will not let an incoming superseded row kill a **live local
row** unless you pass `--allow-tombstones`. The rule is about *authority over
those ids*, not about convenience:

| Ingest | Flag | Why |
|---|---|---|
| Local store ← your own export (rebuild, restore, box-to-box move) | `--allow-tombstones` | The file is authoritative for those ids; a supersession you made must propagate. |
| Cloud store ← `sync/memory.jsonl` (your box's export) | `--allow-tombstones` | Same: your box owns those ids, the cloud copy is downstream. |
| Local store ← `outbox/*.jsonl` (cloud/remote session output) | **`--trust untrusted-peer`** (required; see "Ingesting a file you do not fully trust" above) | A remote session is not authoritative over your local rows, so peer mode clamps the row's trust claims, gates every record kind against `--allow-namespace`, and refuses tombstone authority outright (`--allow-tombstones` is a usage error with peer mode). |

Without the flag, such a row is left alone and counted in the summary as
`tombstones_refused=N`, with a single stderr note naming the first refused
id. Nothing is lost — re-run with the flag if you decide the file is
authoritative after all. A brand-new id that arrives *already* tombstoned is
still inserted as history in both modes: it was never live here, so nothing
is destroyed, and keeping it makes future syncs consistent.

### What re-ingesting the same row actually does

Two different mechanisms, easy to conflate:

- **Same `id` already present locally** → the row is **skipped**. Local
  content is never overwritten by a sync import; the local row is not
  mutated, not refreshed, not re-ranked. (The one exception is the tombstone
  path above.) This is what makes re-ingesting the same file idempotent.
- **Different `id`, duplicate content in the same namespace** → the row is
  **deduped**: the same dedup-on-write `add` uses (semantic when embeddings
  are available, exact-match otherwise) merges it into the existing local
  row, taking the higher confidence and the stronger signal and unioning
  tags, instead of inserting a second copy.

Neither case duplicates the row, which is the property the outbox loop relies
on — but only the second one updates anything.

`export-jsonl` / `ingest-jsonl` ship in zmem 0.5.0; `--allow-tombstones` and
the `tombstones_refused=` summary field were added in the hardening pass on
top of it.

### Minimal GitHub Actions snippet (cloud side)

This example syncs a cloud/CI job's memory read side from the private sync
repo before running an agent task, and pushes anything the job wrote back
to the outbox afterward. Adjust checkout refs/secrets to your setup.

```yaml
name: agent-task
on: workflow_dispatch

jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout zmem plugin
        uses: actions/checkout@v4
        with:
          repository: zaxbysauce/zmem
          path: zmem

      - name: Checkout private sync repo
        uses: actions/checkout@v4
        with:
          repository: <your-org>/<private-sync-repo>
          token: ${{ secrets.SYNC_REPO_TOKEN }}
          path: sync-repo

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Initialize workspace store and ingest latest sync
        # --allow-tombstones: sync/memory.jsonl is the owning box's own
        # export, authoritative for these ids, and this workspace store is a
        # throwaway downstream copy. The LOCAL side's ingest of outbox/*.jsonl
        # must NOT use the flag -- see "Which direction gets
        # --allow-tombstones".
        env:
          ZMEM_DATA: ${{ github.workspace }}/.zmem-cloud
        run: |
          python zmem/skills/memory/scripts/store.py init
          python zmem/skills/memory/scripts/store.py ingest-jsonl \
            --in sync-repo/sync/memory.jsonl \
            --allow-tombstones \
            --source-ref "sync:${{ github.run_id }}"

      # ... run your agent task here, recalling/adding against ZMEM_DATA ...

      - name: Export the workspace store to the outbox
        # Re-exports the whole workspace store (export-jsonl has no
        # "only what changed this run" filter), including rows this run
        # ingested from sync/memory.jsonl. Harmless: on the local side those
        # ids are already known, so ingest-jsonl skips them -- it does not
        # duplicate them (and does not update them either). Add --namespace
        # here to scope it down if bandwidth matters.
        env:
          ZMEM_DATA: ${{ github.workspace }}/.zmem-cloud
        run: |
          python zmem/skills/memory/scripts/store.py export-jsonl \
            --out sync-repo/outbox/run-${{ github.run_id }}.jsonl

      - name: Commit outbox back to the sync repo
        working-directory: sync-repo
        run: |
          git config user.name "zmem-cloud-sync"
          git config user.email "actions@users.noreply.github.com"
          git add outbox/run-${{ github.run_id }}.jsonl
          git commit -m "cloud outbox: run ${{ github.run_id }}" || echo "nothing to commit"
          git push
```

The local side then runs its own `ingest-jsonl` pass against
`sync-repo/outbox/*.jsonl` on its normal cadence (a scheduled task, or as
part of `closeout`) to fold cloud-session writes into the real store — with
no `--allow-tombstones`, and followed by a `reembed`.

### `ZMEM_PROXY_FORGE_HOST` — namespace keys behind a loopback git proxy

Remote/CCR sessions reach their repo through a local HTTP proxy
(`http://local_proxy@127.0.0.1:<port>/git/<org>/<repo>`). The ephemeral port
would otherwise land in the `project:*` namespace key, fragmenting one repo's
memory across sessions, so `resolve_namespace` collapses a loopback remote
whose path starts with `git/` (matched case-insensitively) to
`<forge>/<org>/<repo>`. The rewrite recognizes all four loopback forms a
proxy URL might use as the host — `127.0.0.1`, `localhost`, `::1`, and
`[::1]` — not just `127.0.0.1`. The env var has
FOUR states:

| `ZMEM_PROXY_FORGE_HOST` | Behavior |
|---|---|
| unset | Rewrite to `github.com/<org>/<repo>` (the default; CCR proxies GitHub today). |
| set, **valid** `host[:port]` | Rewrite to `<value>/<org>/<repo>`, using the value VERBATIM (lowercased, including `:port` if present) -- for a proxy fronting another forge, e.g. `gitlab.example.com` or `gitea.internal:3000`. |
| set, non-empty, **unparseable** | **Disabled**, silently (no stderr -- host.py runs in a hook context). No rewrite; the remote keeps its literal `127.0.0.1:<port>/git/...` (or `localhost`/`::1`/`[::1]`) key. |
| set but **empty** (`""` or whitespace) | **Opt out.** No rewrite; the remote keeps its literal `127.0.0.1:<port>/git/...` (or `localhost`/`::1`/`[::1]`) key. |

A "valid" value must parse as `host[:port]`: the optional port is 1-5 digits,
and the host is one or more dot-separated labels, each matching
`^[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?$` (letters, digits, and underscores at each
label's start/end; hyphens allowed only in the middle; no empty labels). Examples:
`gitlab.internal:8443` and `my_forge.internal` are valid; `a..b`, `-a.com`, and
`a-.com` are not. The port is kept verbatim (not stripped) because ordinary,
non-proxy remote normalization also keeps `host:port` in the key
(`https://gitea.example:3000/org/repo` -> `gitea.example:3000/org/repo`) -- if
the proxy override dropped the port, the same forge would key differently
depending on whether it was reached through the proxy or cloned directly.

A value that is non-empty but fails that grammar is **not** silently coerced to
`github.com` -- that would wrongly attribute a private forge's repos to the
public one's namespace -- and it is **not** emitted verbatim into the key either,
since an unparseable value could produce a malformed key. Instead the rewrite
is disabled entirely, exactly like the empty-string opt-out below: falling
through to the legacy loopback key is wrong-but-stable and never collides with
any real forge's namespace.

The empty-string opt-out exists for a genuine **local** git server that serves
repos under a `/git/` prefix — Gitea's default layout, for instance. Those are
not proxies for a public forge, and collapsing them onto `github.com/<org>/<repo>`
would merge an unrelated local repo's memory into a public repo's namespace.
Set `ZMEM_PROXY_FORGE_HOST=` (empty) in that environment.

### Never

- Never point `ZMEM_DATA` at a shared/synced path from a cloud job — always
  a workspace-local temp/ephemeral directory that dies with the job. The
  private sync repo, not a shared `ZMEM_DATA`, is the sync mechanism.
- Never "fix" a Codex writable-root problem by aiming Codex at a different
  local store path than the plugin hosts use. Add the writable root or use a
  broker; do not create split-brain memory on the same machine.
- Never make the sync repo public — it carries plaintext memory content,
  same as the real store (see the Security notes in the main `README.md`),
  and write access to it is write access to the store's content (see "Trust
  model" above).
- Never pass `--allow-tombstones` when ingesting an outbox, or any other file
  a session that is not authoritative over your ids produced.
- Never skip the outbox review discipline just because it's automated: a
  cloud job's `export-jsonl` output is still only as trustworthy as
  whatever wrote it. If a cloud task's memory writes need human review
  before they count, gate the local-side `ingest-jsonl` step behind that
  review (a PR against the sync repo, not a direct push) rather than
  auto-ingesting every outbox on arrival.
- Never wire dataset publication into anything automatic (issue #134):
  `publish-dataset` is an explicit operator command, never a hook, provider,
  queue, ledger, cron, or MCP side effect — and never publish with
  `--allow-unscanned` as a habit; the override is an auditable exception,
  recorded in the dataset manifest, for boxes that genuinely lack
  TruffleHog.

## Belief heads (issue #137)

`organize --belief-heads` (and `consolidate --belief-heads`) maintains three
additive side tables — `belief_head`, `belief_head_source`,
`belief_head_evidence` — that aggregate live memory rows into deterministic
"belief heads". A head is keyed by a stable topic identity
(`sha256(lowercase namespace + NUL + sorted member ids)`) and carries its
full provenance: every source id with its role, ingestion timestamp, and
content checksum, plus every evidence id inherited from `memory_evidence`.
Heads inherit the WEAKEST source floor (numeric minimum for confidence and
trust, lowest signal rank, worst taint rank) and one of the states `active`,
`contested` (an in-topic `contradicts` edge exists), or `retracted` (no live
source remains). Refreshing updates heads in place — head identity never
changes when membership shrinks; a tombstoned source is dropped and its id
recorded in a sorted `belief_retracted:<head_id>` version record.

At recall time heads surface as VIRTUAL rows with ids `belief:<head_id>` (type
`belief_head`) carrying `source_ids`, `evidence_ids`, and `represented_ids`.
They never enter the canonical `memory` table. A trusted, admitted, ACTIVE
head suppresses its represented source rows — but only within the same
namespace and the same delivered fence (the fence identity is the session id
plus the runtime moment on the passive surfaces; explicit CLI recall uses a
fresh per-call fence id). Contested, filtered, budget-dropped, and
not-admitted heads suppress zero rows.

The optional local-LLM action path (`--llm-local`, only together with
`--belief-heads`) runs a local adapter during the explicit maintenance
command and may only mutate heads through validated, all-or-nothing actions
(`replace_quote`, `add_source`, `mark_contested`, `retract_source`); any
invalid target, unresolved citation, over-400-byte text, illegal state
transition, or adapter failure rolls the whole action set back and preserves
the prior head content, source set, and watermark. No recall, hook, provider,
or capture path ever invokes the adapter.

The `observation` memory type is governed by the recorded #172 taxonomy
decision (`evidence/gates/172-observation.json`): the type is added to the
effective vocabulary only when that artifact records `accept`; `reject`
(default and currently recorded) leaves the type vocabulary unchanged and
ships virtual heads only.

## Curated knowledge pages (issue #138)

Curated pages are explicit, local filesystem artifacts grounded in the
canonical store. They are not memory rows and they never feed page text,
page paths, or `page:` source references back into canonical memory. Pages use
the same resolved data root as the passive selector and delivery ledger. The
resolution chain gives an explicit `ZMEM_STORE` path precedence over
`ZMEM_DATA`, so an explicit store keeps `pages/` beside that store; when no
store path is set, `ZMEM_DATA` supplies the data directory before the host
fallbacks. Each validated page id has its own directory:

```
<resolved-data-root>/pages/<page-id>/
  definition.json
  current.json
  page.md
  versions/v000001.json
  versions/v000002.json
```

`definition.json` records the namespace, refresh query, sorted tags, generator
revision, and creation policy. Each version JSON stores the canonical Markdown
and its source/evidence grounding. `current.json` is the committed pointer and
records the version id, freshness watermark, source ids, evidence ids,
retracted source ids, and the 64-character page checksum. Version files are
immutable and JSON is sorted, compact UTF-8 with one final LF. `page.md` is a
compatibility projection; reads and historical reads use the validated pointer
and immutable version. A lagging or missing projection is repaired only by a
locked refresh, never by `page read` or `page list`.

Use the explicit commands below. `read` and `list` inspect only the page
filesystem and do not create, migrate, or open SQLite. `refresh` requires an
existing store, opens it read-only with query-only mode, waits for the normal
maintenance/writer quiescence protocol inside the page library, and writes no
canonical memory rows.

```
<interpreter> <store.py> page read --id <page-id> [--version <version-id>]
<interpreter> <store.py> page list [--namespace <namespace>]
<interpreter> <store.py> page refresh --id <page-id> --query "<source query>" \
  --namespace <namespace> [--tag <tag>]... [--llm-local]
```

Refresh snapshots belief heads and live rows matching every requested tag,
revalidates namespace, temporal, confidence, trust, taint, and evidence
eligibility before publication, and derives a deterministic freshness
watermark from the eligible source snapshot. A source tombstone is retracted
in the next successful version; older versions retain their original text and
grounding. Empty, invalid, exceptional, or partially published refreshes
preserve the last committed pointer, projection, checksum, version id, and
watermark and report `[zmem] page refresh: refused`.

Eligibility is evidence-first: the requested namespace and resolved data root
are validated before a page source can participate, and every represented
ordinary source must have a live evidence row. New candidates without evidence
are excluded before publication; if a previously published live source loses
its evidence during revalidation, refresh refuses and preserves the committed
pointer. Page IDs and page directories
must remain regular, contained filesystem paths. Refresh tags are repeated
literal values over stored comma-separated tokens: only delimiter-edge
whitespace is trimmed, while internal spaces and case are exact. A comma in a
requested tag is literal input, not a wildcard, and stored commas have no
escaping extension. A blank or whitespace-only query keeps the existing
recent-query selector behavior; a nonblank query that normalizes to zero terms
has zero lexical coverage.

The first refresh may bootstrap a page directory from a valid existing
`page.md`, preserving every untouched section byte-for-byte; it records the
supplied namespace, query, and sorted tags in a new `definition.json` and
publishes `v000001`. A genuinely new directory receives the default required
refresh section. Once a definition is committed, a refresh with a different
namespace, query, or tag set is refused without changing any artifact. This
prevents a command from silently retargeting an existing page.

The optional `--llm-local` path is a recorded local adapter for deterministic
maintenance tests and offline operation. Set `ZMEM_PAGE_ADAPTER_ACTIONS` to a
local JSON action file. The adapter receives at most 20 bounded candidates;
each content field is capped at 400 UTF-8 bytes, and each Markdown operation
at 4000 UTF-8 bytes. Each action set permits at most 20 operations, with at
most 20 distinct citations per operation. Serialized definition, pointer,
and version JSON are each limited to 262144 UTF-8 bytes before publication.
Only `replace_section`, `append_bullet`, and
`retract_bullet` operations with in-scope citations are accepted. The file is
data only: no shell commands, dynamic imports, network calls, filesystem paths,
raw page queries, or executable instruction fields are interpreted. Missing
recorded configuration is rejected before the store or maintenance lock is
touched. Invalid actions preserve the prior committed page.

The adapter is a data-only local maintenance input. It cannot run commands,
load code, access the network, or name files. The page CLI does not populate or
drop a cache as part of these operations. `ZMEM_PAGE_ADAPTER_ACTIONS` must be a
nonblank path to an existing file; a missing or unusable configured path is
refused before the store is opened. An existing recording is opened and
validated during refresh, so unreadable bytes, malformed JSON, and over-limit
actions follow the normal atomic refresh refusal. Adapter failures preserve the
last committed page and do not change canonical memory.

Passive delivery uses the existing shared selector, token budget, lane floors,
untrusted fence, and delivery ledger. A page is admitted and budgeted as one
candidate; represented canonical sources are suppressed only after the page
itself is admitted and rendered. Filtering, floor rejection, or budget
dropping a page suppresses zero represented source rows. The recorded
`evidence/gates/172-observation.json` currently says `reject`, so page metadata
does not expose `runbook` (and since 0.107.0 the `ALLOWED_TYPES` vocabulary
is the EIGHT-type set — `entity_card` joined as the card-refresh-only
type; see SKILL.md "Entity cards (issue #179)").

Passive verification has a finite cost policy. Metadata discovery may enumerate
pages, but expensive source/evidence verification is limited to the 50
namespace-eligible committed pages with the greatest canonical source snapshot
watermark (maximum source `ingestion_ts` plus snapshot hash), ordered
descending and then by page ID ascending. The eligible set is the requested
namespace plus `user:global`, and both share this one 50-page cap; a newer
global page can therefore displace a page from the requested namespace. A 51st
eligible page is deterministically withheld. It re-enters only when a later
refresh advances its canonical source snapshot watermark sufficiently;
refreshing an unchanged snapshot preserves its watermark and may leave it
withheld. A foreign namespace remains outside the eligible set. This policy
documents the bound without promising a universal filesystem latency.

Publication uses a temporary nonce staging directory and installs the
immutable version and projection before replacing `current.json` last. An
ordinary precommit failure restores the prior projection and removes the just-
installed uncommitted version while leaving prior immutable history untouched.
A process crash can leave staging or unreferenced version residue. Default and
passive readers ignore anything not named by the valid current pointer, while
an explicit `page read --version` selects and validates the requested version
file directly; it can read valid unreferenced residue and does not prove that
the version is the committed current pointer. There is no automatic garbage
collector: operator maintenance removes a whole staging or page artifact only
after inspection, then retries the operation. A first publication recovery
takes a fresh authority snapshot and preserves any existing immutable
versions. No individual version is deleted as a repair.
If filesystem rollback itself fails, refresh reports an explicit refusal and
the last valid pointer remains authoritative. Directory fsync is used where
the platform supports it; Windows directory durability limits remain explicit,
so the implementation does not claim a universal crash-atomic filesystem.

Page versions use a private format-2 source-content binding. The binding stores
the UTF-8 content hash for each represented source and is checked before
passive admission, while `page_read`, `page_list`, and `page_for_injection`
retain their existing public key sets. `page_read` returns the version keys
`version_id`, `freshness_watermark`, `source_ids`, `evidence_ids`,
`retracted_source_ids`, `page_checksum`, and `content`, plus `namespace` and
the existing optional `bullet_sources`; `format_version` and
`source_content_hashes` remain private. Legacy format-1 versions stay
operator-readable but are withheld from passive delivery until a normal
refresh creates a bound version. Unknown formats are refused. A source
content change therefore causes passive withholding and refresh recovery rather
than rewriting old history.

Before canonical `purge` deletes live rows, it preflights derived needles
against the whole pages artifact directory. An existing needle, unsafe path,
or unscannable artifact fails closed before the row-deletion transaction. The
operator inspects and removes the whole affected page or staging artifact,
then retries; historical page versions are never individually deleted as
cleanup. When page artifacts exist, the preflight intentionally snapshots the
full live SQLite database into an in-memory connection, reapplies the pending
purge there, and derives needles from the exact post-purge survivor set. This
privacy check has memory and latency that scale with the store; no performance
bound is promised. If the snapshot or artifact scan cannot complete, purge
refuses before live row deletion. Passive credential withholding is a delivery
decision and does not claim at-rest encryption or redaction of the stored page
content.

## Off-tailnet runners — the fleet path (issue #291)

The tier system above is the fallback for boxes that cannot join the
tailnet. A runner that CAN join (GitHub Actions with Tailscale, cloud
sessions) gets a scoped fleet principal instead: ephemeral tagged auth
keys join the tailnet, and `python scripts/fleet/issue-principal.py --map
<principal-map.json> --principal <id> --host <runner> --harness gha
--namespaces <ns> --preset off-tailnet` issues a `read,passive`
capabilities entry scoped to `--namespaces` (an entry without namespaces
is UNSCOPED hub-side = every namespace allowed; the issuer refuses it
unless `--allow-unscoped` is passed). Capabilities gate op-queue MUTATIONS
only — `add`/capture are never capability-gated — so the namespace scope
is the real restriction. The hub map stays on the hub; the runner carries
only its own token file (`scripts/fleet/install-broker.sh`). See
[docs/FLEET.md](FLEET.md) for the full fleet contract.
