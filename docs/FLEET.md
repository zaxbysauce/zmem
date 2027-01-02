# FLEET — The zmem fleet parity contract

Workstream T PR 1 of 12 (issue #280, epic #292). This document is the
written definition of "full parity on every machine and harness" that every
later Workstream T PR is judged against. The machine-checkable companion is
[`docs/fleet-capability-matrix.json`](fleet-capability-matrix.json) —
one row per (harness, moment, hook_event) — the single deliberate two-row
moment is codex capture-failure, whose second row records the
PostToolUseFailure event codex does not have — with per-input locality, hub
operations, and the declared degraded behaviour — produced by
`docs/generate-fleet-matrix.py` (run it with `--check` to verify; the
wiring is derived from `hooks/hooks.*.json` and the Hermes
`register_hook` surface on every run). `tests/test_t01_fleet_matrix.py`
fails whenever a `hooks/hooks.*.json` manifest registers an event the
matrix does not account for, and enforces the grid, the closed input
vocabulary, the floors, and the launcher bindings by identity rather than
by presence, so coverage gaps cannot reopen silently.

## Goal

Give every agent harness on every machine of the fleet (one private
Tailscale tailnet) the same zmem behaviour: the same passive injection at
every lifecycle moment, the same explicit tools, and the same write and
capture semantics. Parity is asserted among machines **at or above their
harness's pinned floor** (see Supported harness floors): a machine running
below its harness's floor is out of parity scope, not a parity defect.

## Consistency model

**Connected parity at an identified hub revision; degrade, never block,
when the hub is unreachable.**

- **Connected parity at an identified hub revision.** When a client can
  reach the hub, every moment behaves identically to every other client at
  the same hub revision: one authoritative SQLite writer (the hub — a
  single host on the tailnet) owns retrieval models, policy, and the
  delivery ledger; a small
  broker on every machine owns client-local context extraction, session
  identity, deadlines, and a durable typed-operation queue. Literal
  byte-identical behaviour during a partition is impossible by
  construction — several inputs are client-local (below) — so the contract
  is parity *at a hub revision*, never an unconstrained "always
  identical".
- **Degrade, never block, when the hub is unreachable.** No lifecycle
  moment may hang or fail because the hub is down. Each moment's declared
  degraded behaviour is a cell of the matrix and is normative for T-08
  (per-machine broker), T-09 (durable typed operation queue), and T-11
  (declared offline mode):

| Moment class | Moments | Declared degraded behaviour |
|---|---|---|
| Inject | SessionStart, UserPromptSubmit (recall), PreToolUse, PostToolBatch, SubagentStart, PreCompact, PostCompact, hermes `pre_llm_call` | Inject from a valid, unexpired broker snapshot labelled `[OFFLINE SNAPSHOT r<rev>, <age> old]` (T-11); if no valid unexpired snapshot exists, inject nothing and record `reason: "hub-unreachable"`. |
| Reflect | Stop, SubagentStop, hermes `pre_verify` | Compute failure evidence locally, queue it to the durable op queue (T-09), and render the reflection nudge locally. |
| Capture | PostToolUse, PostToolUseFailure, UserPromptSubmit (capture-correction), hermes `post_tool_call`, every explicit write | Capture locally and enqueue to the durable op queue (T-09); acknowledge locally and replay on reconnect. |
| Session end | SessionEnd | No broker moment (session-end routing stays local by design); queued ops flush at the next read moment. Never blocks session teardown. |
| Explicit recall | `store.py recall` / explicit memory tools | Answer from the valid, unexpired broker snapshot with the same `[OFFLINE SNAPSHOT r<rev>, <age> old]` label; if none, return no rows with `reason: "hub-unreachable"`. |

Two notes on this table. **PostCompact is registered but inert today:**
`hooks/zmem-postcompact.sh` is a deliberate no-op per issue #158 (it prints
`{}` and exits, and the verb is absent from `TRANSLATED_HOOKS`), so the
Inject row for PostCompact describes the moment T-08 will implement, not
behaviour any client performs now — the matrix row carries the same note.
And **"valid, unexpired" is defined by T-11, not here:** issue #290 AC2/AC5
already settles the parameters (72 h expiry with `reason:
"snapshot-expired"`, 64 MB cap, owner-only permissions, hourly refresh,
`user:global` plus authorized project namespaces touched in the last 30
days, `mode=ro`/`query_only=1`, atomic replace), and T-12's `doctor
--fleet` reports snapshot age and full-disk-encryption-off (issue #291
AC2). The snapshot is **principal-scoped**: it is filtered by the T-04
selection/authorization policy before it leaves the hub, and a reconnect
supersedes it rather than merging with it.

The `[OFFLINE SNAPSHOT r<rev>, <age> old]` label is a **broker-emitted
fence header line, never row content**: the rendered fence must not let a
captured row forge it (the marker-grammar discipline of
`storelib/inject.py`), and `<age>` is computed on the client from a
possibly skewed clock, so it is advisory.

The `reason: "hub-unreachable"` token (and #290 AC2's `snapshot-expired`)
are **contract tokens of the closed vocabulary since T-11 (0.122.0)**:
`INJECT_SILENT_REASONS` (`skills/memory/scripts/schema_meta.py`) now holds
exactly `empty-pool`, `omitted`, `below-bar`, `budget-drop`,
`below-relevance`, `already-delivered`, `expired`, `hub-unreachable`,
`snapshot-expired`, with byte-identical fallback literals in
`storelib/inject.py`, `storelib/eval_gold.py`, and the MCP server twin —
the exact-equality pin in `tests/test_inject_silent_reason.py` (both the
schema_meta arm and the partial-deployment fallback arm) is the guardrail.
The classifier still never emits either remote-mode token (both are
produced by the broker/transport layer only). The launcher's outer-timeout
`reason=omitted` decision-log lines are a single pre-existing vocabulary
token by design and stay as-is (they name a watchdog event, never a
silent-reason tally).

## Codex first-prompt double-fire policy

Codex CLI fires SessionStart and UserPromptSubmit back-to-back on the
first prompt of a session (openai/codex#15266). This is handled
**unconditionally by ledger/reservation dedupe, never by version gating**:
the delivery ledger's cross-moment dedupe (and, from T-05, reservations)
absorbs the double delivery on every supported Codex build. The matrix's
codex `session-start` and codex `recall` rows carry this note — the two
delivery rows; codex `capture-correction` also rides UserPromptSubmit but
is a capture moment, so the delivery-ledger dedupe does not apply to it. A
future change that gates the dedupe on a Codex version floor violates this
contract. The dedupe rests on the delivery ledger. T-05 closed the
cross-process double-fire window on the reserve→ack path (the admit-once
`record_undelivered` API serializes the check+publish under the
delivery-state lock) and the reservations below carry the remote-caller
case. Issue #362's general case is closed as of 0.118.0 on the RECORD
side: the non-reserve local path — every hook and the default MCP prefetch
— records through the same admit-once `record_undelivered` API
(`refresh_delivered=True`, so escalation and bridged-subagent re-deliveries
keep refreshing their entries), and two concurrent fires can no longer both
admit — except the disclosed lock-pathology corner (both callers exhausting
the retry behind a crashed holder fall back lock-free, the module
docstring's fail-open posture). The remaining emission-side window (render
before record) stays the documented residual, bounded by next-turn
suppression.

## Reservations and delivery commitment (T-05, issue #284)

Selection and delivery commitment are separate steps for remote callers:
`prefetch --reserve` (MCP `prefetch(reserve=true)`) returns the selection
plus a reservation id WITHOUT recording delivery (an identical retry
inside the reservation TTL returns the same ids — a lost response is no
longer indistinguishable from a delivered one), and
`prefetch-ack --reservation <id>` (MCP `prefetch_ack`) commits exactly
the reserved ids once (a duplicate ack is a no-op within the
reservation TTL; an expired reservation commits nothing). The delivery
ledger is keyed by `principal|harness|session` when the caller carries
identity (the MCP server forwards it for map-mode principals), so two
machines or harnesses sharing a native session id never share a ledger;
local hooks keep the one-step session-keyed behavior byte-identically.
The cross-process record race (#362) is closed on every 0.118.0 path by
the admit-once `record_undelivered` ledger API (the delivery-state lock
serializes the check+publish; the non-reserve local path routes through it
too, with `refresh_delivered=True` preserving the escalation/bridged upsert
law). Two disclosed boundaries: during a mixed-version window — a live
pre-0.118.0 process beside a 0.118.0 one on the same data dir — the old
process still records lock-free, so admit-once holds only between new
processes until it exits; and in the lock-pathology corner (both callers
exhausting the retry behind a crashed holder) both fall back lock-free, per
`record_undelivered`'s docstring. The emission-side window remains the
documented residual bounded by next-turn suppression.

**Disclosed boundary — the SubagentStart consume grant (0.138.0,
issue #339):** the store-side task-text consume is INTENDED for the local
SubagentStart hook lane and the broker's SubagentStart prefetch (the MCP
`consume_tasktext` param); the gate is default-off but CALLER-ASSERTED —
by convention, not enforcement (any authenticated principal may pass it;
the stash is keyed by session id only). The rollout policy is LOCKSTEP
broker/hub upgrades: an old broker against a new hub sends no grant, so
its remote SubagentStart loses the delegation bridge (the child degrades
to the query-less recent lane — degrade, never block) until the broker
upgrades; a new broker against an old hub passes a param the old hub's
arg model IGNORES (extra arguments are dropped, not rejected), so the OLD
store gate still applies in that window — the child KEEPS the delegation
bridge, and the unconditional empty-query consume (#339's original hole)
remains open to any principal until the paired upgrade closes it. Neither
window is protected by the grant; only the paired upgrade closes them.

**Disclosed residual — the ack-vs-ingestion gap:** the broker can
acknowledge only what its adapter EMITTED, never what the model actually
INGESTED. An ack asserts successful emission into the harness's context
channel, not comprehension or use. This gap is inherent to the
architecture (the harness offers no delivery receipt for context it
rendered) and is why the reservation TTL is short (default 120 s,
`ZMEM_RESERVATION_TTL_S`): an unacknowledged selection expires and may be
re-selected, at-least-once emission, rather than pretending ingestion.

## Client-local vs hub-authoritative inputs

Several per-moment inputs exist only on the client machine and cannot be
computed on the hub: the project namespace, the Tier 0 files (`core.md` /
`AGENTS.md`, where the host decides whether AGENTS.md is included at all),
the session transcript, the agent transcript, and the working directory.
The hub is authoritative for memory rows, embeddings, the delivery ledger,
and selection policy. Every matrix row classifies each of its inputs as
`client_local` or `hub_authoritative` from a closed vocabulary;
`tests/test_t01_fleet_matrix.py` enforces the classification, requires
every issue-named input to be present, and rejects names outside the
vocabulary — so T-08 cannot silently ship a moment whose client-local
input is read on the hub, and cannot drop an input by renaming it.

The namespace deserves its own sentence because it is the identity-bearing
input. `host.resolve_namespace` has four outcomes, all client-derived: the
git remote (`project:<host/org/repo>`), the checkout's absolute path when
no origin exists (`project:<abspath>`), a client-local cache entry, and —
when git errors and no cache exists — the literal `user:global`, the one
namespace every session on the box reads. The matrix's `git remote` input
is the derivation input for the remote case; the other three outcomes are
derivation results, not additional inputs.

One terminology note, because the word is already loaded in this repo: the
existing `fleet:<value>` namespace scope label (from `ZMEM_FLEET`, via
`host.resolve_scopes`) names ONE machine's scope — `fleet:dgx-spark` is a
single box, not the collection — whereas this contract's "the fleet" means
every machine on the tailnet. T-02's per-machine principals must not assume
the existing label already scopes to the fleet.

A namespace is therefore a
client-asserted row key, never an authenticated principal: binding
authorization to the authenticated machine principal instead is T-02's
"server-derived attribution" (issue #281), and until it lands the hub must
treat the caller-claimed namespace as untrusted.

## Supported harness floors

The matrix pins one `min_version` per harness row. Floors are
point-in-time facts that rot as hosts move; raising one is a deliberate
contract change made through a matrix PR that updates this provenance
block **and** the `PINNED_MIN_VERSIONS` dict in
`tests/test_t01_fleet_matrix.py` (the guardrail asserts every row against
it, so a matrix-only edit fails CI), never a silent edit.

| Harness | Floor | Provenance |
|---|---|---|
| Claude Code | 2.1.283 | Fleet-hub install fact at issue #280 filing (2026-10-05); no in-repo numeric pin exists. |
| Codex CLI | 0.160.0 | Fleet-hub install fact at issue #280 filing (2026-10-05); no in-repo numeric pin exists. |
| OpenCode | 1.18.30 | Fleet-hub install fact at issue #280 filing (2026-10-05); the native OpenCode plugin registers a split surface — passive recall via `experimental.chat.system.transform`, precompact via `experimental.session.compacting`, explicit recall via `zmem_recall`/`zmem_session_start`, and explicit fleet capture via `zmem_add`. The capture tool derives `session:<OpenCode session>` provenance itself, routes remote writes to the authenticated hub (including its namespace guard and attribution), and has no local fallback; session-start and automatic capture/retention moments remain `capability_gap`. In fleet mode `zmem_recall` calls the hub `recall` tool and names the cause when no search ran. One user turn has one memory text; see [OpenCode memory in a user turn](#opencode-memory-in-a-user-turn). A PostgreSQL hub gives memory to an OpenCode compaction, through a reservation, and none to a conversation: the adapter cannot acknowledge a reservation and the hub has no `recall` tool, so the plugin shows one toast per top-level session and adds a system line, repeated on every step until the final answer of a user turn that carried it completes without error (at most 10 user turns per session, or about 3 turns when the host reports no reply). The archive keeps the first and last 2,000 characters of each tool output. The OpenCode transcript archive masks secret shapes, so it can lose text that only looks like one (for example `PASS: tests/foo.sh` at the start of a line). On Linux and macOS the default archive (`<ZMEM_DATA>/transcripts/opencode`) is private to the user: before each write the adapter sets the folder to 0700 and the session file to 0600, also when an earlier version made them, so other accounts (for example a backup or service user) lose access to that folder. Files of an earlier version stay as they were until the first write after the upgrade. A program that had such a file open before keeps its read access, also to later text, until it closes the file. The adapter writes no turn and prints one line on stderr for each turn when a mount ignores the mode change, or when the folder or the file is a symlink or has another owner; symlinks higher in the path are followed. The remedy is to set `ZMEM_OPENCODE_TRANSCRIPTS` to another folder: the adapter does not change modes there, so choose a private folder: files there follow your umask, and they now hold assistant text and tool output. A `~` at the start of that variable now means the home folder, as in `mine-history`; files that an earlier version wrote to a folder named `~` are not moved. A nested host that inherits `ZMEM_OPENCODE_TRANSCRIPTS` while its `ZMEM_DATA` differs does not harden the folder; the outer host normally has already made it private. A symlink to the default folder, or another letter case on macOS, counts as another folder. Windows has no such mode bits: there the ACL of the data folder applies, and the adapter does not check it. An explicit `zmem_recall` takes a `global_limit`; see [OpenCode fleet recall bound](#opencode-fleet-recall-bound). With `limit` 0 a hub is not searched: the answer is empty, with the reason `zero-limit`. With a local store, `limit` 0 stops only the project rows. |
| Hermes | 0.21.1 | In-repo source pin `cdf4c76` (`scripts/host_canary.py` default; `tests/fixtures/canary/hermes/cdf4c76.json`; asserted by `tests/test_host_canary.py`). Present at the issue's pinned base 80b39602 and unchanged at d116a67. |
| ZCode | 3.15.3 | **Disclosed deviation:** AC4 asks for "the versions their adapters in this repo target", but the repo contains no numeric ZCode host pin anywhere (checked the plugin manifests, the canary, README, and docs/CLAIMS-AUDIT at both 80b39602 and d116a67). The floor recorded here is `ZCode.exe` ProductVersion 3.15.3.8237, probed on the dev box on 2026-10-15 — the host generation the `hooks.zcode.json` process-hook adapter actually runs on — and is a probe, not an adapter-targeted pin. |
| DeepSeek (dsh) | 0.2.1-rc.2 | Native Cordis adapter (`deepseek-plugin/`, issues #374/#375). The peerDependencies in `deepseek-plugin/package.json` pin the exact published `@deepseek-ai/*` set the adapter was probed against; **preview-scoped** — first-class support claims require the passing native canary at `docs/host-gate-evidence/deepseek/` (currently `win32`/`headless` only). |

### OpenCode memory in a user turn

To install the adapter, add the folder `opencode-plugin` of a ZMem checkout to
`plugin` in the OpenCode configuration. First run `npm ci` in that folder to
install its dependencies.
OpenCode reads the entry from `package.json` (`server.mjs`) and refuses
`index.mjs` as an entry, because that module also exports values that are not
plugins. At load the plugin writes its version and the configured transport to
the OpenCode log, without a check that the store or the hub is there.
`store.py doctor` shows the version on disk and the transport that its own
environment gives, or `unavailable`. To remove the adapter, remove the folder from `plugin` and restart
OpenCode: the held text is only in the memory of that process.

OpenCode builds the system prompt again for every model call, but a hub gives a
row to a session once. The plugin therefore asks for memory at the first
conversation step of a user prompt, and every later step and provider retry of
that turn gets the same text. A new prompt asks again, also a prompt that waits
while OpenCode works: it starts a new turn in the same run. With a hub, the
memory of the earlier prompt is then gone for the rest of that run.

- A title request before that step gets no memory and uses no rows. OpenCode
  does not tell this hook which requests are titles, so a title request during
  the turn gets the held text, without another call to the hub.
- A compaction gets its rows through a reservation that is never acknowledged,
  so they stay available to the conversation. A hub before 0.109.0 cannot
  reserve: there, a compaction gets no memory. A PostgreSQL hub gives a
  compaction memory in this way, but a conversation none.
- An empty answer is asked for once more in the same turn, because a failed call
  can look empty. After two empty answers the turn has no memory.
- The text is released when the session becomes idle or is deleted, at the next
  prompt, and when the plugin is disposed. The plugin holds at most 256 sessions
  and 4 MiB. A memory that is purged, superseded or expired during a turn, or
  whose access is revoked, stays in the prompt until that turn ends.
- The hub counts rows as delivered when it selects them. A turn that is
  cancelled after that, or an answer that is lost, uses up its rows for the
  session (6 hours). A new prompt that arrives while the hub still answers the
  earlier one can therefore get no memory. Local mode keeps no such record and repeats rows in the
  next turn.
- On a host that does not run `experimental.chat.messages.transform`, the first
  conversation request after the start gets no memory, and a title before it
  gets none either. Later the first request of a turn asks for memory, also when
  that is a title.

### OpenCode fleet prefetch bounds

OpenCode's local bridge has always accepted `limit`, `global_limit`, and
`budget_tokens` for its recall/session-start tools. Fleet prefetch carries
these only when an OpenCode caller changes the historic `5` / `3` / `1500`
defaults, preserving the wire shape required by older hubs for normal calls.
Updated hubs reject values outside `0..50`, `0..50`, and `1..6000`
respectively before forwarding a valid request to `store.py`. An older hub that rejects
the optional fields fails open with `reason=hub-bounds-unsupported`; the bridge
does not replace that response with a client-local SQLite read or pretend the
hub's default bounds were honored.

### OpenCode fleet recall bound

The hub `recall` and `recall_preview` tools take an optional `global_limit`, an
integer in `0..50`. Other values are refused before a search. The hub applies
it where it selects rows, so entity cards, linked rows, earlier versions and
belief heads belong to the limited result, and only returned rows raise
`retrieval_count`. In a search of one namespace the `user:global` rows come on
top of `limit` (default 3). In a search of all namespaces they count inside
`limit` (default: no separate bound), and linked rows and belief heads then come
from the other namespaces only. Earlier versions of a returned row are not
counted. The argument has no effect in `user:global`, where `limit` bounds the
rows. In a preview it bounds the candidates of all pages together, not each page.

Before it sends the argument, the client reads the tool schemas of the hub, as
it does for the prefetch bounds. If the hub does not list `global_limit`,
`zmem_recall` asks again without it and cuts the answer itself. The first
request stops before a search. A client that does not send the argument gets the
same answer as before. In `user:global`, `zmem_recall` does not send it, and 0
returns an empty answer.

The cut of an older hub's answer has these limits:

- That hub matches at most 3 `user:global` rows in a project search. In a search
  of all namespaces `zmem_recall` reads up to 48 rows from it. Removed rows are
  counted as used, and the `omitted` and `arms` totals can include them.
- `global_rows_removed` gives the number of removed rows. The reason is
  `global-limit` when no row is left.
- The hub leaves out the project rows that an entity card stands for. When
  `zmem_recall` then removes or cuts that card, the answer says that project rows
  can be missing.
- In a search of all namespaces `limit` counts the ranked rows. Linked rows,
  earlier versions and belief heads come on top, as on the hub.
- In a search of all namespaces some linked rows, earlier versions and belief
  heads can be missing, because the hub chooses them from all the rows that it
  read. The answer gives the number of withheld earlier versions that were left
  out because no row names them.

## DeepSeek adapter (T-13/T-14, preview)

`deepseek-plugin/` is the native DeepSeek Harness adapter: passive recall
enters the **first accepted `agent/pre-step`** through the T-05
`prefetch --reserve` CLI seam with the reservation acknowledged only after
observed session admission; the explicit `zmem_*` tools ride the same
backend (typed `ops-enqueue`/`ops-flush --local` receipts — pending in
remote mode, committed locally); capture delegates to the shared python
surface (`hooks/lib/zmem-capture-entry.py`) with always-on redaction and
content+session dedup, and reflection runs the shared reflect hook
(`hooks/zmem-reflect.sh`) inside a once-per-session bound whose nudge is
surfaced as state for the host (never a self-triggered continuation);
 `mine-history --source deepseek` parses the versioned session
export with refusal contracts; `doctor --fleet` reports the
`deepseek-plugin` lane. The harness's own plugin loader is not part of
the published packages: installation is validated at the profile-row
(`cordis.yml`) level, and activation honestly requires a host restart.

## Trust model

The hub trusts authenticated per-machine principals (T-02) and clamps
caller-claimed trust, taint, signal, and confidence at the ingest boundary
(T-03); one authorization-aware selection policy serves local and remote
recall alike (T-04). T-02 (per-machine principals) and T-03 (the
ingest-side trust boundary: `--trust untrusted-peer`, the namespace
allow-list, caller-derived attribution) shipped in 0.103.0 and 0.104.0;
T-04's namespace-allow-list selection shipped in 0.105.0; capability
enforcement and the broker lanes remain (#288, T-05+).

Hook payloads, transcripts, and tool output are untrusted data on every
path. Capture payloads are redacted before they leave the machine:
`skills/memory/scripts/redaction.py` is the standing convention, and every
surface that actually crosses a network boundary forces capture mode
`auto` (`hermes-plugin/server/mcp_server.py` sets it for network writes;
`storelib/write.py` states the rule), so only count-only messages leave.

Credential lifecycle is T-02's to specify, but the substrate already exists
and the reader should be pointed at it: the only network transport today
resolves a single shared operator token (`hermes-plugin/transport.py`,
`hermes-plugin/server/auth.py` — a scoped token file with a `namespaces`
allow-list and a fail-closed `namespace_not_allowed` denial, plus the
doctor's unscoped-token advisory). Per-machine principals replace that
shared secret; rotation and revocation are part of T-02, not of this
contract.

Two limits are stated here because T-08/T-09 will inherit them: redaction
covers secret-shaped values, not PII or absolute paths (those strippers
live on the training-capture path), and remote content is
**untrusted until reviewed — only promote or ingest reviewed content into
the shared store** (the README/CUTOVER rule; T-03 owns the ingest-side
enforcement, issue #288 AC4/AC6).

## Relationship to the single-machine docs

This contract supersedes, **for fleet deployments**: the "Phase-1
limitation" paragraph in `README.md` (one canonical physical store path on
one machine), the repeat of that rule in the README Operations notes, the
"single-machine phase 1" assumption in `docs/CLOUD.md`, the equivalent
single-store statements in `CUTOVER.md` and
`skills/memory/SKILL.md`, and the "All memory stays on your machine. No
telemetry, no cloud calls." sentence in the README Security notes — which
is the paragraph a fleet operator is most likely to act on. Those
documents still govern single-machine installs until the Workstream T
runtime PRs land; nothing outside this repo's docs+matrix+tests changed in
this PR (T-01 is a contract artifact, not runtime). The supersession is
recorded here, in the PR, and as forward pointers added to README and
docs/CLOUD.md; the superseded rules themselves stay in force until the
Workstream T runtime PRs land.

## How later PRs use this

The matrix is the single source of truth: T-08 (per-machine broker),
T-09 (durable typed operation queue), and T-11 (declared offline mode) add
or update the rows they implement rather than inventing their own moment
lists — regenerate with `docs/generate-fleet-matrix.py` (or edit rows and
run it with `--check`), never by hand-editing the JSON alone. T-04's
parity fixtures live under `tests/fixtures/fleet/` so local and remote
envelope equality can be asserted against the same recorded payloads and
seed rows; their contract, provenance policy, and replay preconditions are
in that directory's README. The write half of the contract has no
authorization input yet (the `policy` input appears on selection rows
only); T-03 (issue #282) shipped that row input in 0.104.0 — the ingest
mode gates every record kind against `--allow-namespace` — while T-09
(issue #288) still owns the queue-side rows, and the durable-queue replay's idempotency key is T-09's
`applied_ops` table (issue #288) — until then, treat duplicate-delivery
trust inflation as the known gap the follow-up issue tracks.


## T-08 delivery: remote passive memory through the per-machine broker (issue #287)

Remote mode is selected by `ZMEM_REMOTE_URL` (plus the same token
resolution the hub already uses: `ZMEM_MCP_TOKEN` / `ZMEM_MCP_TOKEN_FILE` /
per-machine principal map `ZMEM_MCP_TOKENS_FILE`). With the variable set,
the launcher routes the broker-covered moments through
`skills/memory/scripts/fleet/broker_cli.py` — a library entry, never a
daemon — which resolves identity CLIENT-SIDE (git-derived namespace, session
id, Tier-0), calls the hub under the propagated deadline (`deadline_ms`,
T-07) with a T-05 reservation, emits the hub envelope's `rendered` member
(fence-neutralized exactly like the local bash wrappers), and acknowledges
delivery. With the variable unset, every hook takes the unchanged local
path.

Routing (launcher verb → moment): `recall` → UserPromptSubmit,
`pretool-recall` → PreToolUse, `posttoolbatch-recall` → PostToolBatch,
`subagent-recall` → SubagentStart, `precompact` → PreCompact,
`session-start` → SessionStart, `reflect` → Stop, `subagent-reflect` →
SubagentStop. Stop/SubagentStop send bounded, redacted failure EVIDENCE
(the subagent's own transcript for SubagentStop — the parent transcript is
never opened) to the hub's `stop_evidence` tool as data: count plus at most
5 details, each whitespace-collapsed and capped at 200 chars, with secrets
AND email AND filesystem paths scrubbed (`redact_training_text`). The hub
never opens a client-supplied path. It refuses the call when the namespace,
session ID or agent ID is path-shaped. When the tool or error text of a detail
still looks like it holds an absolute path, the hub stores `[REDACTED_PATH]` in
place of that whole text and keeps the rest of the report (issue #699). The
client and the hub remove terminal codes (color, cursor, hyperlink, also written
as text such as `\033[31m`) from this evidence, and only from it: corrections and
explicit writes keep them. They search for secrets before and after that step.
When the results differ, the whole text becomes `[REDACTED_SECRET]`, which can
also hide a harmless colored text. The path search is a pattern check. Common
regular expressions, escaped line breaks and relative paths stay as they are,
but a text that can be both counts as a path (for example `/help` or `\server`).
Known gaps, which stay in the text, include:

- a route after an HTTP method that is really a path (`GET /data/x`);
- a slash path directly after `*`, and one directly after `<`, `@` or `#`
  (`@/data/x`) unless it starts with a usual root directory such as `/etc/`;
- a rooted Windows name or server name that also reads as an escape and a word
  (`open \new`, `cwd:\backup`, `cwd:\nas\temp`, `cwd:\\nas`);
- a rooted Windows name of one or two characters (`open \hr`);
- a rooted Windows path or a server path directly after `*`, `+`, `?` or `}`,
  unless it starts with a usual root directory such as `\Windows\`.

The hub has its own path patterns for this check (`_EVIDENCE_PATH_RES` in
`hermes-plugin/server/mcp_server.py`), next to the path rules of `redaction.py`.
This is deliberate. `redaction.py` replaces a path inside text that is kept, also
training text, so its rules match few forms and keep the words around the path.
The hub drops the whole text, so its patterns can match many more forms, also a
path whose end is unknown. With one list, training text would lose ordinary words
or the hub would keep some paths. The hub applies the `redaction.py` rules first
and then searches the text before and after them, so a new rule there also works
here.

Disclosed divergences from the local path (all deliberate):

- **Corrections go to the hub; other capture moments stay local.** In
  remote mode `capture-correction` redacts the user's text and puts it in the
  durable operation queue (issue #288). The hub stores it as an untrusted
  `lesson` with a `correction-<class>` tag, for example `correction-explicit`
  (issue #698). **These corrections reach the shared hub without closeout
  review**, with `ZMEM_CAPTURE_MODE` unset, `auto`, `reviewed` or `manual`. To
  stop that, set `ZMEM_CAPTURE=0` (a trimmed `0`) or `ZMEM_CAPTURE_MODE=off`.
  The hook then writes nothing, on this machine or on the hub. The DeepSeek
  capture entry (corrections and failures) has the same rule.
  `ZMEM_CAPTURE_MODE=off` does not stop the Stop and SubagentStop failure
  reports. Only `ZMEM_CAPTURE` or `ZMEM_REFLECT` (`0`, `false` or `off`) keeps
  those from the hub. Operations that are already in the queue are still sent,
  also corrections that an older client queued: they now arrive as a `lesson`.
  When their namespace was masked, or `ZMEM_CAPTURE=0` or
  `ZMEM_CAPTURE_MODE=off` is set at that time, they are sent in the old form and
  the hub refuses them as before. The hub stores the namespace exactly
  as the client named it. When a namespace looks like a credential, the op
  queue refuses the write: it is not queued or sent. Upper and lower case count
  the same, because a name from a git remote or a folder is in lower case. A
  percent code such as `%5F` counts as its character, also when it is coded more
  than once. A `/` in a `gh*_` or `npm_` token does not hide it. A
  plain hex run (32 or more characters) or base64 run (40 or more) counts only
  in the part after a label such as `token/`, `secret:` or `key=`, also after a
  longer or plural label (`deploy-token/`, `tokens/`) and after other text
  (`token/v1-<run>`). There a base64 run that `-`, `_` or `/` splits counts too,
  when its letters and digits alternate as in a random value. So a commit or
  checksum folder without a label stays allowed. In
  remote mode these automatic producers follow the same rule, and none of them
  keeps the name on this machine: auto-retain, the Hermes live correction
  capture, the fallback of the correction hook, the failure reports at Stop and
  SubagentStop, and the training capture (which records names only with the three
  `ZMEM_CAPTURE_*` consent settings). They store and send nothing and give the
  reason `namespace_secret_like`: one line without the name in
  `broker-log.jsonl` for a failure report (the hook shows nothing), a message in the
  correction hook, a stderr line in the Hermes hook, one warning per session and
  the text of the checkpoint error in the Hermes provider. The training capture
  gives it only to its caller. The Hermes producers also do this in MCP mode;
  the compat hook knows that mode from `ZMEM_MCP_URL` or
  `ZMEM_HERMES_MODE=mcp`, not from the config file of the provider. An older
  `store.py` below a newer Hermes plugin captures as before, without this
  refusal in MCP mode. The namespace cache never holds such a name, also in
  local mode; after a git failure the name is then `user:global`. An entry with
  such a name that an older client queued is refused at the next flush, before
  it is sent, and the entries that depend on it are blocked. The refused entry
  stays in the local queue file until its retention ends, with the credential in
  its name masked. An entry that an older version refused keeps the name until
  then. A name that a hub
  already holds is not removed.
  The rule does not cover:
  - local mode;
  - `mine-history --queue` and `queue-add` in a shell without `ZMEM_REMOTE_URL`;
  - knowledge entries with such a name that an older client queued: the next
    knowledge flush still sends them;
  - recall, which goes directly to the hub and sends the name as it is.

  In remote mode `queue-add` refuses such a name with exit 2 and
  `namespace_secret_like` on stderr, and writes no file. Knowledge `capture` and
  `retry` refuse it before the journal and the delivery queue. The write tools of
  the Hermes provider (`zmem_add`, `zmem_update`, `zmem_session_end`) and of
  OpenCode refuse it before the call to the hub. They still send an update
  without a namespace, a supersede and an invalidate, which name a row by its
  ID. The Hermes check reads `redaction.py` from the zmem checkout. When that
  file is missing or too old, the answer is `namespace_check_unavailable`.
  `zmem_add` and `zmem_session_end` always send a namespace, so in that state
  they are always refused, also for an ordinary name; `zmem_update` is refused
  only when it names a namespace. Set `ZMEM_HOME` or update the checkout.

  The DeepSeek state file and the
  hook timeout line in `zmem-decisions.log` show such a name masked. An ordinary
  name can have that shape too, and is refused as well:
  - `sk-` and 20 or more letters, digits, `-` or `_`;
  - `glpat-` and 20 or more of these, with a digit
    (`glpat-rotation-service-2026`);
  - `xapp-<number>-` and 40 or more letters, digits or `-`, and `pypi-` and 50 or
    more letters, digits, `-` or `_`;
  - `xoxb-` and 10 or more, `github_pat_`, `ya29.` or `ATATT3x` and 20 or more;
  - a prefix such as `npm_`, `hf_` or `ghp_` and one word of 30 or more letters
    and digits, and `asia` and 16 letters and digits with a digit;
  - a commit folder directly below a label (`auth/<commit>`).

  No setting makes an exception, because the two look the same. The hook shows
  a message, the CLI exits 2, and DeepSeek writes one stderr line per session
  and sets `lastCaptureResult`. The way out is another name (memories under the
  old one move with `rekey-namespace --from <old> --to <new>` on the hub):
  `--namespace` in the CLI, `ZMEM_NAMESPACE` for DeepSeek, and the git remote
  or folder name for the hook, which does not read a `ZMEM_NAMESPACE` that you
  set. `capture-failure` and `convention-capture`
  keep their local behavior in remote mode.
- **`session-end` stays local.** The local session-end never recalls
  (delivery-clear + empty envelope) and the Codex fast path keeps
  precedence; hub-side ledger hygiene is owned by T-05 acks plus lazy
  reaping, which already shipped.
- **Query rewrite does not travel.** The local UserPromptSubmit path's
  best-effort `query-rewrite` (fail-open, 1 s budget) is not replicated —
  the remote leg passes the prompt verbatim and the hub selector owns
  relevance. The T-04 parity fixture asserts envelope equality holds for
  the recorded prompts.
- **Hub knobs do not travel.** Per-call limits, the recall-vs-recent
  choice, `--delegation-prompt`, the #428 correlation ids
  (`--delegation-agent-id`/`--consume-agent-id`: the fleet lane never
  parks, so a remote id has nothing to match), `--state-hint`, and
  per-call cross-project flags have no
  hub-tool arguments and are refused by name in remote mode; the hub
  selector's own limits and
  policy govern (the #159 selector contract: the store-side selector owns
  the relevance gate, the 1,500-token budget, and the delivery ledger).
- **Tier 0 is hub-owned.** In remote mode the broker fetches the hub's
  canonical user-level `core.md` (`tier0_get`) at SessionStart, caches it
  at `<data dir>/broker/core.md` with its revision, and injects the cached
  copy while the hub is unreachable; a local `~/.zmem/core.md` is ignored
  in remote mode. The hub serves `tier0_get` under the standing read scope
  rule (a scoped token may read user-level content only when `user:global`
  is in its allow-list), the broker never clobbers a good cache with an
  empty body, and a hub `no-core-md` answer invalidates a stale cache.
- **Kill switches travel with the moment.** The launcher re-applies the
  local consent gates BEFORE routing remote: `ZMEM_INJECT=0` keeps the
  recall verbs on the local path (which no-ops), and
  `ZMEM_REFLECT=0`/`ZMEM_CAPTURE=0` keep the reflection verbs local —
  remote mode adds reach, never overrides an operator's capture or
  injection opt-out.
- **Stop evidence fires only on failures.** A Stop/SubagentStop with zero
  extracted failures sends nothing (the local gate never emits a
  "0 failed tool call(s)" line); the hub summary carries the TRUE failure
  count with at most five redacted details, redaction applied BEFORE the
  cap. SubagentStop never injects `additionalContext` (the #204 re-loop
  hazard) — its evidence is delivered to the hub silently.

Failure observability: an unreachable hub or deadline hit fails open within
the launcher budget — every hub leg of a moment shares that moment's
REMAINING budget, so a hung hub trips the broker's own fail-open path
before the launcher watchdog — and reports the DISTINCT reason
`hub-unreachable` in one JSON line appended to
`<data_dir>/broker-log.jsonl` and in `zmem doctor`'s remote surface check
(which reports the record's age), never the honest empty-store
`empty-pool` (issue #287 claim 5). A structured hub refusal of a report
(path-shaped identity field, namespace guard, store-write failure) is logged
as `hub-refused`. HTTP 401 or 403 is `authorization_denied` (issue #700): the
hook stays silent, the broker log and `doctor --fleet` name the rejected
token, the offline snapshot is not served, and queued operations stay
pending. The cached Tier 0 `core.md` is still injected, as before. A LOCAL
misconfiguration (missing `mcp` package, malformed token file) keeps the
historical `empty-pool` — only a connect-level failure claims an outage.

Host-gate evidence (AC7, HOST_ONLY): CAPTURED 2026-10-24 — the operator
ran the T-01 harnesses against the vsan hub (http://<hub-host>:<port>/mcp,
zmem 0.120.0, schema 19). Per-harness model-visible injection at
SessionStart, UserPromptSubmit and PreToolUse for claude, codex and zcode
is recorded in `docs/host-gate-evidence/287-ac7/`: launcher-contract
captures for all three harnesses at all three moments (every capture shows
the untrusted-fence block; the UserPromptSubmit captures additionally show
the hub-seeded canary, and the SessionStart captures carry the hub-owned
Tier-0 core.md), plus a verbatim `codex exec` transcript in which the
model itself confirms the injected memories block. The frozen checks
C1-C6 prove the wired equivalence; the matrix rows for these moments are
`registered`.

## T-09 delivery: durable typed operation queue (issue #288)

The correction-capture hook appends typed operations with an ID,
arguments, an optional dependency, and a per-principal sequence to JSONL.
The queue follows the selected store. A default `store.sqlite` uses the
historical `<store parent>/queue/ops-<principal>.jsonl`. A custom store
filename uses `<store parent>/queue/stores/<filename hash>/ops-<principal>.jsonl`.
The normalized resolved filename determines the hash. Moving a store
directory with its queue keeps the relative queue path intact.

`doctor --fleet` lists earlier locations that still contain queue evidence.
An earlier queue location may also be active for a sibling default store.
Doctor reports evidence there as shared with ambiguous ownership. Keep a
backup and quiesce writers before inspecting these files. Queue ownership
and recovery require operator review.

Queue text is redacted before disk, owner-only, ASCII-escaped, and read
on JSONL line boundaries. The projected queue limit defaults to 10 MiB
and pending rows age out after seven days unless configured otherwise.
The broker flushes up to 256 operations and about 4 MiB per chunk inside the caller's
remaining monotonic deadline. The hub's `apply_ops` (MCP tool and
`store.py apply-ops --in <jsonl-or-->`) applies each batch under ONE
transaction, idempotently by `(op_id, principal)` (the schema-19
`applied_ops` primary key is the at-most-once record — ids are scoped
per principal, so one caller cannot pre-claim or disclose another's
canonical id), returning per-op receipts
`{op_id, op, status: committed|rejected|duplicate|blocked, canonical_id,
deduped, warning_codes?, procedure_retirement_error?}` — a dedup FOLD is `committed` +
`deduped: true`; `duplicate` is
only a replay. `warning_codes` names what a committed write did not store
(`tags_truncated`, `expiry_not_applied`); a `duplicate` does not repeat it. One
receipt can have both fields. `procedure_retirement_error` means the change committed but an
installed procedure built on it may still be active. That includes a procedure
built on a similar memory to which the new row added its tags. `ops-flush --local`
prints it, and a remote client keeps it in the entry's `receipt` in
`queue/ops-<principal>.jsonl` (run `store.py procedure reconcile --confirm`
on the hub). A replay retries a pending retirement and reports the result in the
same way, so a lost response does not hide it. There are seven limits:

- A replayed `add` or `capture` reports only when it folded into a memory that
  already had a procedure. One that created its row, or that found identical
  content and changed nothing, stays silent.
- A replayed `add` or `capture` that renewed an expired `state` fact with the same
  text also stays silent. It did change the memory, but the ledger does not record
  that. The replay still retries the retirement; only the first receipt reports it.
- A replay from a principal that could not apply the op now (no `mutate` for a
  mutating kind, or an unknown principal) gets its recorded verdict, with no
  retry and no report. A memory outside the principal's namespaces is skipped.
- If the text of the memory was rewritten in place later (for example by
  `consolidate`), a replayed `add` or `capture` that changed nothing can report.
- If the clock of the store's machine stepped back, a replayed `add` or
  `capture` can report wrongly or stay silent.
- A replayed `add` or `capture` that cannot be checked (text that is not valid
  Unicode, or a database error) stays silent.
- A replay does not check the similar memories that got tags from the first
  application, because the ledger does not record them. The same is true of a
  repeated `update --operation-id` and of a repeated `add --capture-op-id`.

To see every outcome, run
`store.py procedure reconcile --confirm` on the machine that holds the store
(the hub for a remote client); it retries again and prints `retired`,
`preserved` and `failed`. The value
`edited skill kept active: <name>` means a user edited that installed skill, so
it was kept and stays active. A dependent op names `id_or_dep` = an op_id, resolved
through the canonical-id map so a supersede follows the id the hub
actually assigned. An op of an earlier batch is found in `applied_ops` (issue
#772). The same is true for `depends_on`. These rules apply:

- Only a committed op of the same principal is found. An op of another
  principal answers as an unknown ID (`target_missing` or `blocked`).
- All callers without a principal map (legacy tokens, the local CLI) share one
  scope in `applied_ops`, the empty principal. One of them can name an op of
  another. The namespace check still refuses a memory outside its namespaces.
- The engine looks for an ID in this order: the ops of the same batch, the
  memories, the ops of earlier batches.
- The namespace and capability checks run on the memory that was found.
- A dependency that is not committed gives `blocked`, and the queue entry is
  retired with that receipt. It stays in the queue in three cases: its dependency
  waits for a vector, another flush committed the dependency while this flush
  ran, or the dependency itself stays in the queue for one of these reasons. The
  next flush sends it again. When the dependency was delivered before
  this flush began, for example to another store or as another principal, the
  entry is retired.
- A dependency that aged out of the queue file does not stop the flush. The hub
  looks for it in `applied_ops`.
- An op that names another op only in `id_or_dep` does not wait for it. When the
  named op is not committed, it gets `target_missing` and is not sent again.
- The queue masks a target that looks like a secret, and an op ID (32 hex
  characters) does. It keeps the ID of an op that is still in the queue file, and
  the ID in `depends_on`. A delivered op stays in the file until it ages out
  (seven days unless configured otherwise). A masked target gets `target_missing`.
- `ops-enqueue --depends-on OP_ID` gives `depends_on`. Use it when `id_or_dep`
  names an op that is not committed yet, so that the new op waits for it. The
  command answers `pending` and looks in no store. A later flush gives `blocked`
  for an unknown `--depends-on`, and `target_missing` for an unknown `id_or_dep`.
- A `depends_on` that is not text, is empty or is not valid UTF-8 (damaged queue
  file) is refused with `invalid_operation`. The engine also refuses an empty one
  from another client, and applies the rest of the batch. The ops that depend on
  that op are `blocked`. An ID that nobody knows gives `blocked`.
- A hub without this change finds only the ops of the same batch. An op that
  names an op of an earlier flush with `--depends-on` is `blocked` there.

Capabilities (#281's deferred enforcement): `update`/`supersede`/
`invalidate` require `mutate` (or `admin`) for non-legacy principals —
revoked or unknown principals deny everything, an explicitly empty
capability set denies, legacy (`capabilities` absent) keeps today's
behavior; `add` is never capability-gated. The effective principal is
the authenticated request context: the MCP tool's `principal` parameter
must name THAT principal (a mismatch is refused — no identity switch) and
is only honored unbound for no-auth-context in-process callers; the CLI
`--principal` is the local operator's assertion on their own machine.
The per-op `principal` field is advisory metadata, never an identity
switch. Namespace scope is enforced engine-side for EVERY op: a scoped
principal's declared namespace AND each mutation target row's own
namespace must be in the allow-list — an op that omits the namespace
defaults to `user:global` and is refused for a scoped principal unless
that is allow-listed (the sibling tools' #109 rule). A scoped
single-token caller (no principal map) reaches the same engine-side
enforcement through apply-ops' `--namespace-scope` flag (issue #420): a
newline-separated allow-list the hub forwards from the token config;
it can only narrow the legacy identity, refuses an explicit empty
value, and is mutually exclusive with `--principal`.

The engine reads `ZMEM_MCP_TOKENS_FILE` again for each batch of a mapped
principal (issue #712). When the file is missing, unreadable, or one that the
hub would refuse to load, the engine refuses the whole batch before it applies
an op. `apply_ops` then answers `{ok: false, reason: principal_map_unavailable,
retryable: true}`, and the client keeps every op pending until the queue age
limit (`ZMEM_OPQUEUE_MAX_AGE_DAYS`, 7 days by default). A later enqueue moves
older pending ops to the expired journal (see "Op-queue loss visibility"
below). The hub logs `zmem_mcp_principal_map_unavailable` with the kind of
fault, at most once per minute.

Reads continue with the hub's previous map, but the hub does not deny an op
finally with it. Before the hub sends a `namespace_not_allowed` receipt (issue
#702), it checks that the file can be opened and has the modification time of
the map that it loaded. If not, it answers `principal_map_unavailable` for the
whole batch. This covers a failed reload, a missing file, and a new valid file
that the hub has not loaded yet. The hub checks for a new file at most once per
second, on a request. The check does not read the file, so a change that keeps
the modification time is not seen until a SIGHUP or a restart. When the loaded
map matches the file, an op outside the scope gets its final `rejected` receipt.

The hub does not accept the token of an unknown or revoked principal (HTTP
401). When a reload removes or revokes a principal after its token was
accepted, the hub answers `capability_denied` for the whole batch. Neither
answer has receipts, so the ops stay pending as above. Only the engine gives
such a principal a final `rejected` receipt for each op: on direct use of
`apply-ops --principal`, and in the short time before the hub has loaded a map
that removes or revokes the principal.

A leading `~` in the path means the hub account's home directory, for hub and
engine. Hub, engine and doctor check the map with `fleet/principal_map.py` of
the checkout. When that file is missing or damaged, the engine refuses each
batch as `principal_map_unavailable`, doctor fails the map checks as "cannot be
checked", and the hub uses its own rules and logs
`zmem_mcp_principal_map_validator_missing` once at startup. When the validator
loads but raises, the hub refuses the map: exit 2 at startup, and the previous
map stays on a reload. The engine and doctor answer as for a damaged file.

Read-your-writes: pending ops overlay the broker's read-moment envelopes
as bounded, fence-neutralized `[PENDING]` lines — in BOTH hub states,
including while the hub is unreachable (the offline-recall scenario is
exactly when an operator needs to see their un-landed write) — and a
fire-and-forget flush sends the batch in chunks under the remaining
deadline. The local correction-queue feed reroutes to this queue in
remote mode (capture intent = `auto`), carrying the candidate's
namespace, detector class (as a tag) and confidence, and FALLS BACK to the
local correction queue when the enqueue itself fails (never a silent drop).
The fallback does not store a namespace that looks like a credential.
A repeat of a pending or applied correction is not queued again. A repeat of
a refused one is.

Capture mode is chosen by INTENT, identically on both routes (issue AC6):
explicit agent/user tool writes (`add`/`update` — CLI defaults included)
run `auto`; the operator's `ZMEM_CAPTURE_MODE` override still wins
(normalized); operator restore (`ingest-jsonl --allow-tombstones` without
`--trust`) stays `manual`. Schema 19 is purely additive. The compat gate
refuses any store whose version exceeds the client's FORWARD ceiling: a
0.116-era client (FORWARD 18) REFUSES a v19 store with the standard
`ZMEM_ALLOW_NEWER_SCHEMA=1` message — update all clients on shared-store
machines BEFORE the first v19 client opens the store (a FORWARD-15 client
refuses it the same way).

## Optional add outcome projection (issue #611)

The fleet-mode CLI queues writes and refuses this option before enqueuing. Use
the hub MCP add tool when you need the outcome in the response. A Hermes
capture that acknowledges durable queue custody returns its `queued`
result and operation ID. The outcome projection applies to a committed write.

The CLI add command keeps its historical JSON response by default. Callers
can request the versioned outcome fields with
`store.py add --json --include-outcome`. The projection is opt-in and does
not change the stored SQLite capture receipt or SQLite capture-operation
identity.

Version 1 reports `add_outcome_version: 1`,
`write_outcome: stored|folded|replayed`,
`fold_relation: normalized_equal|non_exact|null`,
`incoming_content: stored|already_present|not_stored|unavailable`, and
`next_actions`. A fresh store has no fold relation, reports its incoming
content as stored, and has no next action. A normalized-equal fold reports
`already_present`. The comparison lowercases both texts, trims their ends,
and collapses whitespace. Case-only and whitespace-only differences can
therefore fold into the existing spelling. A non-exact fold reports
`not_stored` and offers only `inspect_keeper`. If a compatible receipt
confirms a fold without its comparison details, it can report
`fold_relation: null`, `incoming_content: unavailable`, and no next action.
On a SQLite capture replay, the receipt says `replayed` and has no fold
relation or next action. The durable capture receipt distinguishes a stored
insertion from a fold, but does not retain the fold's historical exactness,
so a replayed fold reports incoming content as unavailable.

Legacy callers keep the old response. An opted-in call requires an endpoint
that understands the option. Do not send the option to an older endpoint on
a legacy call. If an older endpoint confirms a successful write without valid
outcome metadata, keep its confirmed ID and legacy result and report the
metadata as unavailable. A successful subprocess without a valid write
receipt, or a local-store subprocess that times out after launch, can leave
the commit unconfirmed. Opted-in MCP and Hermes responses report
`outcome: unknown` in those cases. An explicit rejection remains an error.
Never retry an opted-in call without its option or automatically retry a
write whose commit may have succeeded.

For an opted-in PostgreSQL internal operation, the option is part of the
operation payload digest. Reusing its key after changing the option is a
payload mismatch and must not write again. SQLite treats the option as a
response projection outside capture-operation identity, so a replay can
request the projection without changing the committed capture. PostgreSQL
replays preserve the committed fold relation and content disposition from
the receipt and set `write_outcome` to `replayed`.

### Spelling inspection (issue #644)

A normalized-equal fold keeps the stored spelling, so `/Data` can stand for
`/data`. A caller that must know this opts in: `inspect_spelling: true` on the
MCP and Hermes add tools, or `add --json --inspect-spelling` on the CLI. The
option implies the outcome projection. Send `include_outcome` too, so that an
endpoint that ignores the new option still returns version 1.

The opt-in returns `add_outcome_version: 2`. Version 2 has the version 1 fields
and one more rule: a fresh `normalized_equal` fold offers `inspect_keeper` when
the text that the caller sent differs from the stored text of the keeper. That
includes outer whitespace that an adapter trims and text that automatic capture
redacts. The stored text, keeper and `result` do not change, and the response
carries neither text.

A version 2 receipt without the action is not proof that the texts are equal.
A SQLite replay has no historical comparison and offers no action. A
PostgreSQL replay keeps the committed comparison, and the text sent is part of
that operation's payload: a retry with other text under the same key is a
payload mismatch. An adapter whose installed helper predates version 2 keeps
the confirmed ID and reports `add_outcome_status: unavailable`. Version 1
receipts are unchanged. A local `store.py` that predates the option refuses it
without a write.

## T-10 delivery: the CLI and explicit tools route through the backend (issue #289)

When `ZMEM_REMOTE_URL` is set, `store.py` gains a remote-mode gate (one
choke point after argparse, before any store access) that sorts every
subcommand into four bands — no split-brain local store on a remote box:

- **ROUTE-WRITE** (`add`, `update`, `supersede`, `invalidate`): enqueue a
  T-09 typed op (`fleet/opqueue`, principal `local`) and print one JSON
  receipt line `{ok, op_id, op, status: pending, queue, result: queued}`;
  never open a local store. The routed write carries the flags the T-09
  applier honors (`--namespace/--type/--content/--tags/--signal/
  --source-ref/--capture-mode` for add; `--id/--content` + the same
  metadata set for update; `--id/--reason` for supersede/invalidate) and,
  since 0.129.0 (issue #326), `--expiry-class/--inject-until` on add and
  update — a state add requires `--expiry-class`, and an update naming a
  non-state type while carrying expiry flags is refused. Everything else
  — `--confidence`, `--taint`, `--evidence`, `--no-dedup`,
  occurrence flags, `--expected-namespace`, `--type event` (occurrence
  semantics do not travel), and a state add without `--expiry-class` — is
  REFUSED with exit 2 naming the flag rather than silently dropped.
  `--content -` reads stdin before enqueue; capture-mode resolves the
  `ZMEM_CAPTURE_MODE` intent exactly like the local dispatch.
  Only the hub's `apply_ops` tool can empty this queue, and a PostgreSQL hub
  does not have it. When `hello` lists the hub's tools without `apply_ops`,
  these commands and `ops-enqueue` exit 2, name the missing tool, and queue
  nothing (issue #713). `add` is refused too. The hub's own `add` tool cannot
  carry the CLI's capture mode, and the CLI keeps no operation id with which
  it could resolve a lost response. The answer of the hub is kept in
  `<data dir>/queue/hub-tools.json`, for one hub URL: 1 hour when the tool is
  there, 5 minutes when it is not, and 1 minute when the hub did not answer.
  The question takes at most 3 seconds. Without a valid kept answer, a write
  to an unreachable hub queues as before. After a hub changes to PostgreSQL,
  a client can still queue writes for up to 1 hour. Ops that are already
  queued for such a hub are not deleted. They stay pending, and a later enqueue
  moves those past the age limit to the expired journal (see "Op-queue loss
  visibility" below). A refused write does not enqueue, so it moves nothing.
  Automatic captures do not ask this question. The correction hook
  (`hooks/zmem-capture-correction.sh`) and the capture entry
  (`hooks/lib/zmem-capture-entry.py`), which the DeepSeek plugin uses for
  corrections and failures, still queue directly. On a PostgreSQL hub these
  captures never arrive, and they expire into the same journal, which
  `doctor --fleet` reports. DeepSeek's explicit memory tools use
  `ops-enqueue`, so they are refused.
- **ROUTE-READ** (`recall`, `search`, `recent`, `list`, `get`): call the
  hub's MCP tools (`recall`/`search`/`recent` exist; the new
  `list_memories`/`get_memory` tools serve list/get, backed by the new
  additive `store.py list --json`). Reads print the JSON envelope — with
  or without `--json` — plus a `[PENDING]` overlay rendered BEFORE the
  best-effort queue flush, so the overlay names the ops that were pending
  when the command started (a flush inside the call may commit them
  first). Per-command envelope parity: recall/search carry `arms`; recent
  does not (its local envelope has none). `--text` is search's query
  flag. Any flag beyond each command's allow list (query/namespace/limit
  for recall/search/recent, plus --include-superseded for list and --id
  for get) is refused with exit 2.
  Failures print `{"ok": false, "reason": <r>}` and exit 1:
  `hub-unreachable` for connect-level failures ONLY,
  `authorization_denied` when the hub rejects the token,
  `hub-response-invalid` for a reachable-but-degraded hub response, and
  (the `get` route only) `hub-refused` for hub-ANSWERED refusals
  (not found / namespace-guard denial) — the transport's reason is
  preserved through every branch.
  The hub's `get_memory` tool reads the store once. It checks the namespace
  in that payload against the caller's scope after the read, and returns the
  same payload (issue #623). A local reader that must not change the store or
  use this gate calls `storelib.pure_read_memory(id, version=1)`. It changes
  no store file and leaves no `-wal` or `-shm` file. Its cost grows with the
  store, and it reads a private temporary copy when another process has the
  store open or changes it. It returns superseded, invalidated and expired
  rows, and it does not check access: its caller must check the `namespace` of
  the record. It refuses a store file that is a symbolic link. The contract is
  in `storelib/pure_read.py`.
  With `ZMEM_MCP_RESIDENT_READER=1`, the hub's `get_memory` keeps one Python
  child warm for this read (issue #634). The child opens the store for each
  read and closes it, so it answers from the current state and an idle child
  blocks no restore or purge. The access check does not change. When the child
  is absent, still starting, busy or incompatible, when less than 1 s of the
  caller's deadline remains, or when `store.py get` would first repair the store
  or the row, the hub runs `store.py get`. A read that
  the child started and did not finish is an error, and the hub does not repeat
  it. A warm read writes no store-open event and does none of the store-wide
  repairs of an ordinary open; the next `store.py` command does them. The limits
  of the child (idle time, lifetime, reads, memory) apply between reads. When a
  child hangs before a read starts, a call without `deadline_ms` can take 41 s,
  not 30 s. `recall`, `search` and `recent` stay on `store.py`, because they
  count each row that they return. The protocol and the limits are in
  `skills/memory/scripts/resident_reader.py`.
- **ALLOW-LOCAL** (verified store-independent or read-only-no-create):
  `failures`, `signals`, `corrections`, `queue-list`, `queue-clear`,
  `queue-add`, `source-exists`, `source-ref-exists`, `ops-append`,
  `retain`, `retain-adapt`, `ledger-clear`, `delivery-clear`,
  `hermes-reflect`, `hermes-context --action commit-cursor`. These keep
  every remote-mode hook consumer alive (the capture-failure dedup probe
  and nudge, the convention ring, session-end retention, the delivery
  ledger, the compat bridges). Standing divergence: `source-exists`/
  `source-ref-exists` answer from the LOCAL table when one exists
  (base-identical; the hub-side equivalent is the apply-time dedup).
- **REFUSE** (everything else): exit 2 with `this command runs on the
  hub; ZMEM_REMOTE_URL is set` before touching anything — the admin six
  (`consolidate`, `organize`, `reembed`, `purge`, `export-dataset`,
  `init`) plus every other memory-table surface (`evidence`, `backup`,
  `operation-feedback` — its caller ignores the rc, a disclosed
  telemetry gap — `apply-ops`, `prefetch`, `hermes-convention`,
  `hermes-context --action ack-failure`, `cutover`, exports, entity/episode
  tools, …). The broker-fallback family (launcher cannot route to the broker →
  local hook bodies run under remote mode) fails OPEN on the refusal:
  empty envelope, no store creation — strictly better than base, which
  created a local store on those paths.

Op-queue loss visibility (issues #702–#705): a terminal queue outcome is
never swallowed or reported at the wrong granularity.

- **Hub refusals are per-op receipts.** The hub's `apply_ops` answers a
  batch that contains out-of-scope ops with `ok: true` and one `rejected`
  `namespace_not_allowed` receipt per refused op (the engine's receipt
  shape) while the allowed ops still commit; a batch with nothing left
  returns those receipts without an engine call. Transport-failure shapes
  (deadline, `store_failure`) and `principal_map_unavailable` carry no
  receipts, so a failed call is still resent whole.
- **Expiry evidence precedes pruning.** Each aged pending row gets a
  deduplicated record in `ops-<principal>.expired.jsonl` before the queue
  drops it. When a retry finds a staged row, it syncs a new journal file,
  atomically installs it, then syncs the parent directory where supported.
  On Windows, this path syncs the file and preserves replacement order.
  Read or sync failures and projected overflow keep the queue
  unchanged. The enqueue reports its expiries in `expired_dropped`.
- **The expired journal has two limits** (issue #765). An enqueue removes the
  records that expired more than 30 days ago, and then the oldest ones until
  the journal fits `ZMEM_OPQUEUE_MAX_BYTES`. A full journal therefore does not
  refuse an enqueue. The records of one prune always stay. When they alone are
  too large, they keep the operation ID, kind and time, and lose the arguments.
  The enqueue is refused only when not even that fits. The journal counts the
  removed records in its `removed_records` row, in the same atomic replace.
  `expired_total` and `doctor --fleet` include this count, and a late receipt
  does not reduce it. To clear the history after a review, stop the clients of
  this store and delete `ops-<principal>.expired.jsonl`.
- **Recovered operations stay out of expiry totals.** A staged journal
  ID still held by the queue is excluded. A delivered operation remains
  excluded after history is pruned. A late definitive success receipt
  resolves its matching expiry. Local and remote flush results report
  `expired_total` when available. Unreadable evidence makes the total
  unknown. Broker logs and foreground stderr report positive totals from
  actual flush attempts without operation content. Idle reads keep unknown
  status visible and leave historical totals to doctor.
- **Refusals retain separate evidence.** Pruning aged rejections or
  terminal dependency blocks stores bounded metadata in
  `ops-<principal>.refused.jsonl`. The archive omits
  arguments and arbitrary error text. `ZMEM_OPQUEUE_REFUSED_MAX_BYTES`
  falls back to `ZMEM_OPQUEUE_MAX_BYTES` when missing or invalid. No
  records are automatically evicted. Reaching the cap refuses the enqueue that
  must archive more. Its error names the command that frees the archive: it
  renames the file to `ops-<principal>.refused.jsonl.<time>-<id>.old` in the
  same folder. On Windows, when a shell can expand a character of the path,
  the error gives the two names and no command. The next enqueue starts a new
  archive. The renamed file keeps every record, but `doctor --fleet` no longer
  counts them. Delete it after a review. When the new refusals alone are above the cap, the error names a
  larger value for `ZMEM_OPQUEUE_REFUSED_MAX_BYTES`.
- **An operation that cannot be sent or stored is refused alone** (issue
  #768). A text with a lone surrogate, or a number that is not finite, has no
  valid JSON form in UTF-8. `ops-enqueue` refuses it (exit 2, nothing queued).
  A remote flush marks such a queued operation `rejected` with
  `invalid_operation` and sends the others. The engine answers `bad_op` for an
  operation ID or a target ID that SQLite cannot store, and applies the rest of
  the batch. A remote flush also splits the queue below the 4 MiB request limit of
  the hub. An operation that is too large for a request of its own is refused with
  `operation_too_large` and is not queued: `ops-enqueue` and a remote write exit
  2. The correction hook keeps such a text in the local correction queue and says
  so. A flush marks one that is already in the queue `rejected`, and sends the
  others (issue #772). An operation that depends on a refused one is `blocked`.
  The hub answers `bad_op` itself when the operation ID, its kind, `depends_on`,
  the target ID, the namespace or an identity field of a `knowledge_link`
  (`target`, `key`, `locator`, `expected_row_id`) is not valid UTF-8.
  The receipt of a bad operation ID has `op_id: null`, and its `detail` gives
  the position of the operation in the batch.
- **Doctor reports what it can measure.** `doctor --fleet` warns about
  pending, refused, expired, or unreadable evidence. It also says how many
  expired records the journal limits removed. Live and archived
  refusals count once per ID. Samples can include a short live refusal
  preview. Oldest age and flush guidance apply to pending operations.
  The `[PENDING]` overlay shows the newest five plus the number hidden.
- **The local flush preserves completed chunks.** `ops-flush --local`
  splits the queue at 256 operations and at the 4 MiB input limit of
  `apply-ops`. An operation that is above that limit alone is refused with
  `operation_too_large`, and the others are applied (issue #768). It sends
  `depends_on`, and an operation finds its dependency in an earlier chunk or an
  earlier flush (issue #772). The flush
  marks each chunk's receipts before starting another. It stops at its
  total budget or a failing chunk and returns exit 1 with `ok: false`.
  Earlier receipts stay marked.
- **`ops-enqueue --principal` refuses non-local values** (exit 2, stderr
  refusal, nothing queued): every shipped flush drains
  `ops-local.jsonl` only, so the flag no longer creates an unreachable
  data sink. The broker log's read-modify-write holds the opqueue
  inter-process lock, so concurrent hook processes can no longer erase
  each other's log lines.

Configuration error: `ZMEM_STORE` set together with `ZMEM_REMOTE_URL`
exits 2 naming `ZMEM_STORE`, `ZMEM_DATA` and `ZMEM_REMOTE_URL`. `ZMEM_DATA`
ALONE is legal in remote mode — it names the local data dir (op queue,
sidecars, broker cache); the launcher itself exports it to every hook
child, so it cannot be part of the hard error. (The issue text reads the
constraint over both variables; this narrowing is the reconciliation that
keeps hooks alive and is disclosed here and in the PR.)

Hermes provider: in MCP mode (`ZMEM_MCP_URL`/`ZMEM_REMOTE_URL`) every
explicit tool routes through the transport — `zmem_add`/`zmem_supersede`/
`zmem_update`/`zmem_invalidate` to the hub's write tools, `zmem_search`
to the hub `search` tool (shared row projection with the local leg), the
session-start pull to the hub `session_start` tool (the caller's `limit`
is forwarded; the hub's include-global policy gate is the remote semantic
for the local `--include-global --global-limit 2`), and the session-end
note to the hub `add` tool. A transport failure returns a structured
agent-visible error, never a silent success. Local-maintenance legs skip
in MCP mode with a log line (session-end `organize`/`backup`; the native
and delegation evidence writes — evidence rows live in the hub's store).
The evidence writes skip whether MCP mode comes from the environment or from
the provider's config file.
The compat hooks (`zmem-hermes-reflect.py`, `zmem-hermes-convention.py`)
carry per-call remote guards: only the memory-table calls skip
(ack-failure, hermes-convention, the evidence writes, the MCP-url-less
prefetch); the sidecar calls pass through.

Hub constraint (self-enforced): the hub's `_run_store` strips
`ZMEM_REMOTE_URL` from its own `store.py` children — the hub IS the store
owner, so its tool subprocesses always run local even when the hub process
itself carries the variable (self-referential or stale operator env would
otherwise refuse every hub-side tool call; the pre-fix wedge was
reproduced and the strip pinned by
`test_hub_run_store_strips_remote_url_from_children`).

Envelope passthrough: `_parse_results` now passes the retrieval-telemetry
`arms` member (and `excluded`) through and int-normalizes the token
counts, so a remote read prints the same key set as its local twin.

## T-11 delivery: declared offline mode — the revisioned, expiring, revocable broker snapshot (issue #290)

`skills/memory/scripts/fleet/snapshot.py` owns the offline artifacts under
`<data>/broker/`: `snapshot.sqlite` + `snapshot.meta.json`. The sqlite file
also carries the metadata, and its atomic replace is the commit point: a
reader ignores a `snapshot.meta.json` whose `build_id` belongs to another
build, so it never sees a missing or mixed pair. Each build works in its own
owner-only directory below `payload-src/` and is published only when its row
count equals the payload's (zero rows is a valid payload; it is how a client
loses revoked rows). A refresh that crashes or is killed leaves its directory
there, with decoded memory text. It stays until another refresh runs, and for
good if none does (issue #714). That refresh keeps a directory younger than 10
minutes when the volume has no byte locks, and one younger than a day when its
pid is in use again. The PUBLIC build seam is
`build_snapshot` — the only `…snapshot…`-named public callable in fleet
(the T-10 probe shape); it reads a source store read-only, applies the AC5
dual scope law IN THE BUILDER (`user:global` unconditionally plus
authorized PROJECT namespaces with read-or-wrote activity in the last 30
days — authorization AND recency), writes the scoped pair atomically with
owner-only permissions, and refuses a payload over 64 MB (the old pair
survives). `_load` opens the snapshot `mode=ro` + `PRAGMA query_only=1`
with `row_factory=sqlite3.Row` (raw tuples TypeError in the selector's
row consumers); `_state(meta)` settles none | expired | valid against the
72 h default window.

Three lanes serve from it, and every one runs the SAME selector
(`select_and_budget_for_injection`) in the NEW zero-write mode
(`reserve=False` + `no_telemetry=True` — the surfaced-count bump AND both
delivery-ledger writes are skipped; offline serves are advisory, so a row
served offline may be re-delivered live after reconnect by design):

- **Broker/Inject lane** (`fleet/broker.py::_handle_read`): on the
  unreachable branch, a valid snapshot is served as the standard #158
  envelope with the `[OFFLINE SNAPSHOT r<rev>, <age> old]` label as a
  broker-emitted fence header (never row content) plus the pending T-09
  overlay; an EXPIRED snapshot serves nothing and logs the distinct
  `reason: "snapshot-expired"`; state none keeps the exact T-08 fail-open.
  Every unreachable moment writes the persisted
  `<data>/broker/hub-unreachable.stamp` — the only cross-moment memory in
  a per-moment-subprocess fleet. After a SUCCESSFUL hub read, and after
  the hook has written its answer, `broker_cli` starts a detached process
  for a best-effort refresh (issue #715). No hook waits for it. The hub has
  120 s to send the snapshot, and the process ends after 300 s at the
  latest. `refresh.lock` allows one refresh at a time per data directory.
  `refresh-backoff.json` (owner-only) holds the last failure, or
  `unfinished` while a refresh runs and after one died. `doctor --fleet`
  shows it with a bounded detail. For a refused row this is its index and at
  most the first 36 characters of its id, escaped. An id that is not a valid
  UUID can hold any text the hub sent, so treat the detail as private; the
  other columns of the row never appear in it. A refresh that ran into its
  limit is reported as `time-limit`, not as `hub-unreachable`, and is not
  retried before the next interval. `unfinished`, `start-failed`,
  `worker-error` and `storage-error` block the next refresh for 300 s only,
  the longest time a refresh can run. A payload that cannot be built waits
  300 s beside a fresh pair, else for the interval. `storage-error` is a disk
  or database error on this machine, not a bad payload.
  Refresh fires on none / stale (hourly cadence,
  `ZMEM_SNAPSHOT_REFRESH_S` override) / the persisted
  unreachable→reachable transition, and the stamp clears ONLY when a
  refresh completed (a skipped or failed refresh re-arms it for the next
  moment).
- **Hermes provider lane** (`hermes-plugin/__init__.py::pre_llm_call`): an
  McpHttp-prefetch `hub-unreachable` failure serves through
  `fleet.snapshot._serve_offline_read` (the module is loaded beside the
  checkout's scripts dir under a unique name with a scoped, restored
  `sys.path` entry — the provider never imports storelib in-process
  otherwise, and no zero-write CLI surface exists for a subprocess
  serve). The served envelope is the STANDARD #158 key set — the label
  rides inside `rendered`, no `offline_snapshot` key, and it passes the
  strict `_envelope_is_valid` unknown-key rejection; it is NOT a failure
  envelope, so the transport-failure cache never suppresses subsequent
  recall. This lane writes no stamp and runs no refresh (a hermes-only
  deployment has no refresh writer — its matrix "if none …
  hub-unreachable" degrade is the documented behavior; a broker-bearing
  machine refreshes); state expired degrades to `{}`.
- **CLI lane** (`storelib/remote_gate.py::_offline_read`): on
  hub-unreachable, a VALID snapshot answers `recall`/`search`/`recent`
  with the live envelope key set PLUS exactly one additive
  `offline_snapshot` provenance key (the label string) and a stderr note
  — stdout stays JSON-parseable; `list` prints its 3-key object plus the
  provenance key; `get` prints the row JSON plus the provenance key. An
  expired or missing snapshot keeps the CURRENT error contract — the CLI
  reports `hub-unreachable` (a deliberate asymmetry, not a bug: AC2's
  `snapshot-expired` reason belongs to the passive Inject path; this
  row's "if none" is the explicit-read contract).

The hub side is one additive prefetch-shaped MCP tool, `snapshot`
(`hermes-plugin/server/mcp_server.py`): protocol + deadline gates, a
principal-bound scope (the caller's token allow-list — unscoped operator:
all namespaces — intersected with the same 30-day activity law), one
consistent SQLite read emitting live rows (selector-relevant columns,
embedding blobs base64 for the hub's ACTIVE profile; a broker-side
profile mismatch degrades the snapshot to lexical retrieval, never fails
the serve — the payload ships embedding blobs in `memory.embedding` only,
with no vector chunks, so the vec lane finds nothing and every serve is
lexical), the revocation list (currently-superseded ids in scope —
superseded-only by the scope law: purged ids are unnamespaced post-purge,
so emitting or copying them would leak other principals' row identifiers;
a purged row's absence from the live rows IS its revocation — replacement
semantics make AC3 hold: a row purged after r1 is absent from r2), an
advisory `snapshot_revision` (live + revoked count; the broker's
receive-time `issued_at` disambiguates), and a > 64 MB structured
refusal. The transport wrapper is `McpHttp.snapshot` (best-effort like
`hello`). A hub-ANSWERED refusal (any payload without an explicit
`ok: true`) never destroys the previous pair and never clears the stamp —
the refresh retries on a later moment. Deliberate deviation from the
issue's advisory file list: there is NO separate `store.py snapshot` CLI
subcommand — the hub-side build lives in the MCP tool and
`fleet.snapshot.build_snapshot`. One disclosed degrade shape: an offline
SessionStart serves through the query-shaped selector (no query exists
for the moment), so it degrades to the fail-open envelope plus the
pending overlay rather than a recency-shaped serve.

The capability-matrix rows for the Inject and explicit-recall degrade
cells move from obligation to shipped with this delivery; the T-12
`doctor --fleet` family (issue #291) ships with the fleet-operations
release, including the snapshot-age check.

## Installing the fleet (issue #291)

Surfaces shipped with the fleet-operations release (under
`scripts/fleet/` and `skills/memory/scripts/`):

- **Hub**: `install-hub.ps1 -RepoRoot <repo> -DataDir <dir> -TokensFile
  <principal-map.json> [-Port <p>] [-TaskName <n>] [-HttpsPort <n>]` /
  `install-hub.sh REPO_ROOT DATA_DIR TOKENS_FILE [PORT [HTTPS_PORT]]`
  register the hub bound to 127.0.0.1 only, refuse a broad-ACL
  (SID-matched) / non-0600 principal map, and configure `tailscale serve
  --bg --https=<https-port> http://127.0.0.1:<port>` (issue #423: the
  serve HTTPS port defaults to 443 and is a parameter; an installer
  targeting the default :443 runs an occupancy preflight BEFORE any host
  mutation and REFUSES — leaving the host exactly as found — when the
  serve status cannot be read, or when the default-port web handler set
  is not entirely the hub's own localhost proxy, so a live operator
  service is never replaced; an all-ours default-port handler is the
  idempotent re-run. Name another port with `-HttpsPort <n>` /
  `HTTPS_PORT` instead of replacing an operator service). The Linux
  unit runs as the invoking (sudo) user with NoNewPrivileges and verifies
  the service came up before reporting success.
- **Per-machine principals**: `scripts/fleet/issue-principal.py --map
  FILE --principal ID --host H --harness X [--namespaces a,b]
  [--capabilities c1,c2] [--preset off-tailnet]` appends to the hub's map
  under a strict fail-closed lock and prints the token exactly once. An
  entry WITHOUT `--namespaces` is UNSCOPED hub-side (every namespace
  allowed; capabilities never gate add/capture) — the issuer refuses it
  unless `--allow-unscoped` is passed. `--preset off-tailnet` means
  capabilities `read,passive` AND requires `--namespaces`.
- **Broker**: `install-broker.ps1` (token piped via the PowerShell
  pipeline) / `install-broker.sh REPO_ROOT HUB_URL [NAMESPACES]` (token
  piped via stdin) write the singular per-broker credential the CLIENT
  transport reads, refuse conflicting effective config (ZMEM_HERMES_MODE
  other than unset/`mcp`, a differing `ZMEM_MCP_URL`, any plural map, any
  `ZMEM_STORE`) in BOTH the root and invoking-user scopes under sudo, and
  validate with a fresh child asserting the transport resolves mcp BEFORE
  persisting the configuration.
- **Health**: `doctor --fleet` reports seven checks (hub reachable, hello
  compatible, principal, op-queue backlog with oldest age plus refused and
  expired counts, snapshot age,
  stray local core.md, full-disk encryption while a complete snapshot
  pair exists). `ZMEM_FLEET_FDE_PROBE` (`on`/`off`) overrides the
  encryption probe for operators and tests.

## Tailscale identity facts (recorded per issue #291)

Two Tailscale facts bound the fleet design (from the issue's design
critique): Serve's `Tailscale-User-*` identity headers are ABSENT for
tagged devices, and a backend `WhoIs` lookup through Serve identifies the
Serve PROXY, not the original node. Node identity therefore cannot be
inferred naively from either — the bearer principal (per-machine, via the
principal map) remains the ONLY authorization authority, and Tailscale
identity is defence in depth at best.

## Peer ingest trust mode (issue #282)

Every machine importing rows it did not author runs
`ingest-jsonl --trust untrusted-peer --allow-namespace <ns>
--capture-mode auto` (add `--attribute-host <this box>` to stamp local
attribution; `--allow-namespace` is repeatable, one namespace per flag).
Trust claims inside the rows are clamped, namespaces are
gated, and evidence records from peers are refused; see docs/CLOUD.md.

## Migrating from a peer JSONL exchange (issue #291)

The interim topology this replaces: a laptop runs
`~/.zmem/zmem_exchange.py` hourly (scheduled task `ZMemExchange`),
exporting timestamped JSONL to a synced `exchanges/outbox/` and ingesting
`exchanges/inbox/`. The hub topology is authoritative; this runbook ends
the peer exchange WITHOUT losing a row.

1. **Quiesce the exchange.** Disable the scheduled task / cron entry on
   every machine that runs one, then let the final export finish so the
   outbox is a complete tail.
2. **Final authoritative ingest.** On the hub, ingest each machine's
   outbox ONCE with the T-03 peer-trust mode (the file goes via `--in`,
   and `--allow-namespace` is repeatable, one namespace per flag):
   `store.py ingest-jsonl --in <outbox.jsonl> --trust untrusted-peer
   --allow-namespace <ns> --capture-mode auto --attribute-host <box>`.
   Trust claims are clamped and namespaces gated (the #282 contract).
3. **Re-embed on the hub** in its local context: run `store.py reembed`
   on the hub so the ingested rows are searchable on the hub's embedding
   profile (peer-imported embeddings are not assumed compatible).
4. **Switch each former peer to broker mode.** On each machine (the
   laptop first):
   - UNSET `ZMEM_STORE` in every scope — `ZMEM_STORE` together with
     `ZMEM_REMOTE_URL` is a configuration error (the #289 rule).
   - Make `ZMEM_DATA` a writable DIRECTORY (a value naming an existing
     file is now refused with exit 2; the laptop's historical
     `ZMEM_DATA=...store.sqlite` misconfiguration is exactly this).
   - Set `ZMEM_REMOTE_URL` to the hub's full `/mcp` endpoint and install
     the per-broker credential with `scripts/fleet/install-broker.{ps1,sh}`
     (the singular token file; the hub's principal map never leaves the
     hub).
5. **Keep the old store read-only as a backup** — MOVE it OUT of the
   active data dir (e.g. `store.sqlite.pre-fleet.bak`) so the broker's
   queue/snapshot sidecars never share a directory with it.
6. **Verify**: `doctor --fleet` green on every broker machine. A stray
   local `core.md` in remote mode is flagged (the hub owns Tier 0).

## Hub backup with Litestream (issue #291)

Litestream gives the hub DISASTER RECOVERY — a point-in-time replica it
can restore after disk loss. It is NOT availability: a running hub that
is unreachable stays unreachable until the operator restores, and
replication does NOT restore the filesystem sidecars (op queue, broker
snapshots, decision logs) — only `store.sqlite`.

Reference replica (operator attachment): Litestream SFTP replica to
`r640ai` over the tailnet at `/srv/zmem-litestream/store`, snapshot
interval 24h, retention 30 days.

The restore drill (run once on the hub box and attach the output to the
PR):

```bash
litestream restore -o /tmp/zmem-restore-drill/store.sqlite sftp://r640ai/srv/zmem-litestream/store
python - <<'EOF'
import sqlite3
conn = sqlite3.connect("/tmp/zmem-restore-drill/store.sqlite")
print(conn.execute("PRAGMA integrity_check").fetchone()[0])
EOF
python skills/memory/scripts/doctor.py --store /tmp/zmem-restore-drill/store.sqlite
```

Green (`ok`, `integrity_check` = `ok`) closes the drill. The restored
store is a SCRATCH copy — the live hub keeps serving from its own disk;
see `docs/CLOUD.md` for the off-tailnet runner tiers. To replace a live
hub store from the staged copy, use `store.py restore --from <snapshot> --force`
so that the restore rotates the store incarnation and rejects pre-restore
reservation receipts. A raw database replacement keeps the old incarnation.
Upgrade the launcher, broker and SQLite store tools together before admitting
reserved deliveries.

## Discover operations and explain delivery

MCP `hello` retains its legacy fields. The additive `operations_version: 1`
and `operations` describe the selected backend's registered tools, scopes,
response forms, deadline policy, outcomes, and retry rules. Discovery does not
grant permission. SQLite can advertise `list_memories`; PostgreSQL advertises
`add` only with its writer enabled. A `safe` call can be retried. For
`same_identity`, preserve the original identity and payload. For `reconcile`,
resolve an uncertain outcome first. A null `deadline_ms` means no shared numeric
limit is advertised.

Hermes marks `zmem_prefetch_ack` conditional when it has no negotiated server
proof. Enumeration does not connect to the hub. An explicit remote ACK checks the
hub's hello within the same request budget, then sends one ACK if supported.
Version 1 operation discovery takes precedence over the legacy
`prefetch-reservations` capability. An unsupported mode returns
`unsupported_mode`; an unavailable hello does not send an ACK.

Run `doctor.py --delivery --delivery-host claude --format json` for the latest
observed delivery stage, timings, and ACK outcome. Confirmation establishes
channel emission. A nonempty authority commit list establishes credit. The
broker also recognizes a legacy status-only `committed` acknowledgment. A
duplicate ACK records confirmed handling with credit unverified. The per-host
record contains no memory or prompt content. The `selected` flag means the
remote broker path handled the event, regardless of its retrieval outcome.
An `unobserved` stage means the diagnostic has no evidence of delivery. It can
include a recorded reason, such as an unavailable provider. With no usable
receipt, doctor reports `no-observation` and a generic remedy. Doctor does not
probe the host.
Freshness is the age of the last persisted observation, not a live health
check. If writing a newer observation fails, the prior one can remain visible.
Host-ingestion evidence and per-turn receipt history remain in
[#614](https://github.com/zaxbysauce/zmem/issues/614).

## PostgreSQL passive hub

The PostgreSQL settings opt the MCP hub into scoped `prefetch`, `prefetch_ack`,
`recent`, `session_start`, and `session_end` on a shared authority. Supply `reserve=true`
for prefetch. Acknowledge a reservation after receiving the returned context.
Hermes provider tool callers use `zmem_prefetch_ack` with the reservation ID
returned by `zmem_session_start`. Automatic Hermes per-turn provider recall
requires a delivery confirmation hook. Until the provider has one, it reports
that it cannot use PostgreSQL passive recall. The Hermes reflect hook and
launcher can reserve and acknowledge after delivery.

The authenticated principal map must give each caller a harness and an explicit
namespace allowlist. Provision matching database grants through
`zmem_passive.set_grant_v1`.

Install `hermes-plugin/server/requirements-postgres.txt`. Provision a dedicated
`zmem_passive_owner` migration role, separate restricted logins
`zmem_passive_runtime` and `zmem_passive_writer`, and a restricted
`zmem_passive_grant_admin` role. Run the following migrations as the owner,
against the same database and in this order.

1. `skills/memory/scripts/storelib/postgres_passive_v1.sql`
2. `skills/memory/scripts/storelib/postgres_passive_projection_v1.sql`
3. `skills/memory/scripts/storelib/postgres_passive_session_v1.sql`
4. `skills/memory/scripts/storelib/postgres_passive_write_v1.sql`
5. `skills/memory/scripts/storelib/postgres_passive_recent_v1.sql`
6. `skills/memory/scripts/storelib/postgres_passive_add_v1.sql`
7. `skills/memory/scripts/storelib/postgres_passive_add_expiry_v1.sql`
8. `skills/memory/scripts/storelib/postgres_passive_capture_outcome_v1.sql` (optional)
9. `skills/memory/scripts/storelib/postgres_embedding_census_v1.sql` (optional)

Existing deployments with passive add installed can apply just the expiry
migration. Apply it before upgrading the gateway to preserve normal durable
deduplication throughout the rollout. An older gateway ignores the new field.
If the gateway is upgraded first, durable adds are stored separately even
when a durable duplicate exists until the migration is applied. The migration
preserves existing records and grants.

Apply each migration once, in the listed order, and record it in the database
deployment log. The scripts run in transactions. If an installation fails,
correct the failure before retrying the failed migration. Resume from that
migration after verifying the previous step committed. Restore a database
backup to roll back an already committed installation. Keep each runtime
login separate from the owner and grant-admin roles, including indirect role
memberships.

Set `ZMEM_MCP_POSTGRES_PASSIVE_CONNINFO` and
`ZMEM_MCP_POSTGRES_WRITER_CONNINFO` to the corresponding libpq service
settings. The hub verifies both roles, their database functions, TLS host
identity, and a shared authority instance at startup. Configure TLS for any
MCP listener on a non-loopback address. Keep database credentials in a protected
libpq password or service configuration.

The restricted writer role accepts prepared records and ordinary MCP captures.
Ordinary captures hold the authority scope through candidate selection and commit.
The memory, keeper updates, entity and link associations, and operation receipt
commit together. If a durable request reaches its deadline before the hub
knows the commit result, the hub reports an unknown outcome. Its worker
continues to own the operation until the database call exits. Authority close
stops admitting operations without waiting for an in-flight database call.

On a PostgreSQL hub that advertises `capture_outcome_v1` in `hello`, callers
can resolve an uncertain ordinary `add` without issuing another write:

1. Keep `hello.capture_authority_instance`, the exact capture namespace, and
   a fresh client-generated UUID before submitting `add`.
2. Pass the namespace, UUID as `operation_id`, and hub identity as
   `authority_instance` to `add`. Both UUIDs must be canonical lowercase
   strings. Omit both fields to use the legacy add contract.
3. If the reply is lost or the outcome is unknown, call `resolve_add` with
   those same three inputs and the original authorized principal. A committed
   result returns `outcome: committed`, `result: stored` or `deduped`, and
   the stable memory `id`.

An unknown result includes `retry: resolve_add`. This covers pending or
missing receipts, wrong scope or authority, and temporary lookup failure.
Repeat the status query against the original authority. A missing receipt
cannot establish rejection or justify sending another write. The query never
returns request content or executes capture, embedding, or write replay.

**Rollout, rollback, and re-enable**

For a rolling deployment, upgrade all gateways that use the writer role
before applying the optional `postgres_passive_capture_outcome_v1.sql`. After the grant is in place, restart each
compatible gateway and verify that `hello` advertises `capture_outcome_v1` before
routing opted-in captures to it. An older schema remains supported without
receipt lookup.

To return to a gateway that predates that migration:

1. Stop routing new opted-in `add` requests to every compatible gateway.
   Let in-flight captures settle and resolve outstanding handles while the
   resolver is still available. Keep any unresolved handle with its original
   authority, namespace, operation ID, and caller identity. An unknown outcome
   is never permission to resend the write.
2. Take the compatible gateways out of service before changing the grant.
   As schema owner, revoke `EXECUTE` on
   `zmem_passive.resolve_add_v1(text,text,uuid,uuid)` from
   `zmem_passive_writer`, then start the older gateways. Receipt lookup is
   unavailable during rollback. Retain unresolved handles until it is restored
   on the original authority.

To re-enable lookup, upgrade all gateways that use the writer role before
restoring the grant. As schema owner, grant access to the existing function:

```sql
GRANT EXECUTE ON FUNCTION zmem_passive.resolve_add_v1(text,text,uuid,uuid)
    TO zmem_passive_writer;
```

Restart each compatible gateway after restoring the grant. Verify in `hello`
that the capability is advertised and that `capture_authority_instance` matches
the authority recorded on outstanding handles. Resume status queries for those
handles using their original principal and namespace. The grant change leaves
existing receipts intact.

The PostgreSQL writer considers only candidates in the requested namespace.
A normalized duplicate takes precedence over a semantic match. When the best
semantic score is tied, the writer keeps the incoming memory as a separate
record. The candidate scan streams pages under the request deadline.
SQLite hubs keep their usual add planner by default. Set
`ZMEM_MCP_SCOPED_ADD=1` on a SQLite hub to opt in to the same scoped planner.
SQLite acknowledgements scrub expired rendered receipt text in bounded batches
during later delivery activity and retain compact keys for replay. Explicit
purge also removes affected rendered receipt entries from the live database
and from the backup copies it sanitizes.
An ordinary PostgreSQL capture that fails policy returns a refusal without
storing the original request. Prepared quarantine records retain the reason
and fingerprint for receipt replay. PostgreSQL clears buffered reservation text
on acknowledgement and session clear.

Schedule `SELECT zmem_passive.maintenance_v1(128);` and
`SELECT zmem_passive.maintenance_quarantine_v1(128);` every five minutes as the
schema owner through a restricted maintenance identity. Each run clears
expired reservation text across principals and removes delivery history,
ACK replay data, and quarantine telemetry after seven days. After cleanup removes a receipt, a late ACK is
refused without another credit. Monitor the cleanup backlog and use another bounded
batch or a shorter interval if needed. Retain session fences and compact write
receipts for the authority's lifetime so delayed operations cannot reuse their
identities. They have no raw request or reservation text. Set storage alerts for
`zmem_passive.session_scope` and `zmem_passive.write_receipt` using relation sizes
and the database's available capacity.

The `recent` tool prepares its response and records retrieval credit in a database
transaction. A lost commit acknowledgment returns an unknown outcome. An automatic
retry can credit the same read again.
The PostgreSQL hub advertises capabilities in `hello`. Use MCP tool discovery
to see its supported tools. It has no `apply_ops` tool, so it cannot accept
queued fleet writes: see ROUTE-WRITE above. Standalone
SQLite hubs are selected when the two PostgreSQL connection settings are absent.

### Check stored embedding coverage on PostgreSQL

Upgrade all gateways that use `zmem_passive_runtime` before applying
`postgres_embedding_census_v1.sql`. Older gateways reject unexpected routine privileges. After applying the
migration, restart the gateways and check that `hello` advertises
`embedding_census_v1`. To roll back to an older gateway, first take the
compatible gateways out of service and revoke `EXECUTE` on
`zmem_passive.embedding_census_v1(text,text,uuid,bigint,uuid,bigint)` from
`zmem_passive_runtime` as the schema owner. To re-enable census, upgrade the
gateways, restore that grant, restart them, and verify the capability.
If the census worker or connection pool cannot initialize, the hub logs
`PostgreSQL census initialization failed` and keeps serving its ordinary
operations. After correcting the startup problem, restart the gateway and
check `hello` again.

Call the MCP tool `embedding_census` with an explicit namespace, for example
`{"namespace":"project:example/repo"}`. The caller's token and its current
database grant must both allow that exact namespace.

A `ready` result includes the authority instance and generation, the expiry
cutoff, and the active rows with and without stored embedding bytes. Counts
exclude superseded rows and rows expired at the cutoff. They come from a single
read-only PostgreSQL snapshot. The expiry cutoff is the time used to classify
rows. MVCC controls which committed rows the snapshot sees. The report marks
vector index coverage as `unsupported` and embedding payload integrity as
`unchecked`.

The tool returns `unavailable` without counts if it cannot verify the scope
or primary authority or finish within its one-second server budget. A caller
deadline can shorten that budget. Each gateway runs at most one census at a
time with its own worker and PostgreSQL connection. Concurrent census requests
receive an unavailable response without taking capacity from the gateway's
delivery acknowledgment queue. The hub rechecks authority and grant before
releasing a report. During failover,
fence the old primary before promoting its standby. For automatic reconnect,
configure multi-host libpq services with `target_session_attrs=primary` and TLS
identity verification (`sslmode=verify-full`) for each endpoint. Restart any
gateway whose census pool retains a standby connection. The tool checks primary
status when reading and revalidating. The deployment owns fencing and recovery
guarantees.

### Preview a cutover and compare a restore

`store.py cutover` gives read-only advice. It never switches, migrates,
imports, deploys, or approves. SQLite stays the default backend. Run it on the
host of the hub. In remote mode it is refused.

```sh
python skills/memory/scripts/store.py cutover plan --source <store.sqlite> --target pg-service:<name>
python skills/memory/scripts/store.py cutover plan --source pg-service:<name> --manifest-out <new-file>
python skills/memory/scripts/store.py cutover compare --manifest <file> --candidate pg-service:<name> --cut <YYYY-MM-DDTHH:MM:SSZ>
```

An input is a SQLite store file or `pg-service:NAME`, a libpq service in your
service file. A connection string is refused, so no password reaches the
command line. A PostgreSQL input needs the `psycopg` driver and a separate login
that can read all of `zmem_passive`, for example a member of
`pg_read_all_data`. Do not use the hub logins and do not give them more rights.
The connection is read-only and requires `sslmode=verify-full` on TCP.

`plan` lists the steps in order, the state of each step (`found`, `missing`,
`unknown`, or `manual`), the conversions that do not exist, the queued work, and
the way back. `active_backend` comes from the two PostgreSQL connection settings
in the environment of this command. It does not prove what a running hub uses:
check `hello` for that. There is no import from SQLite to PostgreSQL, so a
SQLite source that holds any data is always blocked. `found` for a migration
means that its function exists. The hub makes the full check when it starts.

To compare a restore:

1. Stop the writers and let the queues drain.
2. Choose the cut: a UTC time after the last write.
3. Write the manifest of the source with `plan --manifest-out`. Read
   `manifest_written` in the report. The exit code can be 1 for other reasons.
4. Make the backup and restore it to a separate place.
5. Run `compare` within 24 hours.

The manifest holds record IDs, times, and digests, but no memory text. An ID
that is not a UUID is replaced by a digest, because an imported ID can be any
text. Keep the manifest private: a digest can confirm a guess of a short text.
The command gives the file mode 0600. On Windows that mode does not make the
file private, so write it to a folder that only you can read. The manifest is
not signed.

`compare` works by ID, so two records that exchanged their IDs are found when
all totals are equal. `unexpected` lists differences from before the cut.
`uncertain` lists differences that a stored time puts at or after the cut, and
the queued work of both sides. `missing` under `unexpected` is confirmed loss.
Edits that store no time of their own, such as a tag change, count as
unexpected.
Each linked row that has a time keeps it, so one memory can be in both lists: a
link, an occurrence, an episode membership, a contradiction record (the time of
its first link), and in SQLite an evidence link (the time of its evidence). An entity
link, an expiry, and in PostgreSQL an evidence link have no time of their own, so
a difference in them is always `unexpected`.

The command reads the tables and columns from the store itself. It compares each
one, unless `not_checked` in the report names it:

| Part | What it covers |
|---|---|
| `identity` | text, namespace, type, source, and creation time of a record |
| `lineage` | successors, links, entities, evidence, and episodes of a record |
| `credits` | use counts, feedback, trust, tags, revisions, and expiry of a record |
| `pending_work` | the receipts that settle retried operations, counted by table |
| `other_records` | the rows of all other tables, and the position of a PostgreSQL sequence, counted by table |
| `capabilities` | tables, columns, constraints, indexes, triggers, and functions; for PostgreSQL also row policies, owners, and the table, column and function rights of the hub roles and PUBLIC, with their grant options |

Each list shows at most 20 IDs or names, with the total. A store with more than
100,000 rows in one table is not compared, and the report is blocked.

| Exit code | Meaning |
|---|---|
| 0 | `ready`: nothing that was checked blocks the operator. It is advice, not approval. |
| 1 | `blocked`: `decision.blocking` names each condition. |
| 2 | Invalid input, or refused in remote mode. There is no report. |

A comparison is blocked when it is incomplete, when a queue cannot be read, when
two records cannot be told apart, when a PostgreSQL side is a standby, when
backend, schema, authority, or grants do not fit, when the manifest has an
older format (write a new one with `plan --manifest-out`), when it is older
than the cut or than 24 hours, when the candidate is the source itself, and when
differences or uncertain work remain. A PostgreSQL source is recognized as the
candidate only while its server has not restarted since the manifest. A dump or
restore of a drained store does not prove active failover.
`not_checked` in the report names what the command does not examine.

## Correcting a memory safely

Explicit correction is opt-in. Ordinary `get` and `update` calls keep their existing behavior.

Read the current fact from the local store. Eligible facts include an opaque `revision` field in the JSON response:

```sh
python skills/memory/scripts/store.py get --id <memory-id> --with-revision
```

If the response has no `revision` field, re-read the current fact. Proceed only after the response includes a revision. Submit a correction only with the revision you just observed and a unique operation ID:

```sh
python skills/memory/scripts/store.py update --id <memory-id> --content "<corrected fact>" \
  --expected-revision <revision> --operation-id <operation-id> --json
```

A successful correction creates one successor and preserves the prior fact's lineage. Repeating the same operation ID with the same correction returns the original successor and the original creation outcome without writing another memory revision. The replay can finish interrupted procedure retirement. Capture and embedding warnings describe the live write. Replay returns `warning_status: "not_retained_on_replay"` because the receipt does not store those warnings. Reusing that ID with different correction data is refused. If the fact changed, expired, or was invalidated after it was read, the correction is refused as stale. Read the current fact again and decide whether to submit a new correction with a new operation ID.

Conditional correction always skips deduplication. Passing `update --no-dedup` in this mode is redundant. To keep a separate fact instead of replacing the existing one, use `add --no-dedup`.

Revision-checked correction is available on a local SQLite store. Fleet mode rejects the correction flags before opening a local store or queuing a write. The successful JSON response includes `replayed`. Keep the original revision, operation ID, submitted content, and any explicit `--capture-mode` when retrying. Changes to the environment's default capture mode do not affect replay. The default applies when the correction is first written. A fresh automatic correction whose content requires redaction returns `correction_requires_sanitized_content` without writing a receipt. Remove the sensitive material and submit the correction again. A retry with a committed receipt returns the original result under the policy used when it was written. An operation ID accepts 1–128 ASCII letters, digits, hyphens, and underscores. The store retains existing receipts and returns `receipt_capacity` if it cannot admit another correction. A receipt whose successor is unavailable returns `receipt_unavailable`.

The revision identifies the observed row and its local store. Read a fresh revision after moving or restoring the store. A change to the row or a write that advances the store's mutation generation can require a fresh revision. Historical recall uses whole-second timestamps. A fractional validity start after the current whole-second timestamp becomes eligible at the next tick. A fact stamped exactly at the tick can be corrected immediately. If both writes share that timestamp, the predecessor has no distinct `--as-of` interval. Use its original memory ID to inspect it. Use it only for a correction the caller explicitly requested. This feature reuses the existing storage version and does not require a schema migration.
