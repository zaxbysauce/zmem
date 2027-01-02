# Knowledge companion (optional, off by default)

The knowledge companion is an **explicit, operator-driven** workflow for
publishing durable notes into an external knowledge target — a local
Markdown vault or a configured fleet knowledge-base HTTP endpoint — and
recording a *pointer* to each published note inside the zmem store so it can
be found, re-read, and integrity-checked later.

It is OFF BY DEFAULT. With no `knowledge` object in the store's
`config.json`, `capture`, `flush`, `read`, and `check` refuse with the
operator hint (exit 2; the flush refusal preserves any pending queue
entries), `status` reports `enabled=false`, and nothing is captured,
published, or sent — no journal entry or queue entry is ever written.
Nothing happens unless a `store.py knowledge ...` command is invoked
explicitly — by you, or by an agent acting on your explicit instruction;
there is no automatic, conditional, or injected trigger anywhere in PR1.
One code-level override exists: the operator kill switch. Setting the
environment variable `ZMEM_CAPTURE=0` (the same switch the core capture
and auto-retain lanes honor) makes `knowledge capture` and
`knowledge flush` refuse immediately — before any sidecar, store, target,
or network access — with exit `2`; pending queue state is never deleted by
the refusal. `read`, `check`, and `status` are not gated: verification
stays available with capture switched off. A disabled `knowledge` config
object refuses capture AND flush the same way (before any store or hub
access, preserving pending entries).

Scope of this guide (PR1, approved plan 2026-11-13):

- What ships here: the explicit capture/read/check/status/flush workflow,
  local Markdown and KB HTTP targets, immutable content-addressed versions,
  readback verification, crash-recovery journal, reserved store pointers,
  and the separate capability-gated fleet delivery lane.
- What does NOT ship here: any passive remote fetch or vault sync. The
  PR2 routing policy ships separately
  ([KNOWLEDGE-ROUTING.md](KNOWLEDGE-ROUTING.md)): it is display-only —
  it names the lane and its target ids and never injects knowledge
  content into sessions; capture stays explicit-command-only (the one
  standing opt-in: a closeout the user actually requested, run with the
  companion enabled, authorizes evaluating and capturing that session's
  worthwhile notes — the closeout skill defines this; the capture bar
  still decides). (A native
  OpenCode HOST adapter now ships on main from #66/#351; the knowledge
  policy is not wired into it — see KNOWLEDGE-ROUTING's OpenCode note.)
- All commands and example outputs below are **illustrative** — they
  document the contract, they are not transcripts of live runs. Substitute
  your own hosts, paths, and token locations; never commit production
  hostnames or credential values.

## What it is — and is not

- **Curated documents, not raw transcripts.** The companion publishes a
  note you explicitly author and pass to `knowledge capture`. It never
  sweeps session transcripts, hooks, or the memory store into a target.
- **Provider-neutral, no Obsidian dependency.** The two target kinds are a
  plain filesystem directory of Markdown files and a small custom JSON API
  (`kb-http`, defined below). The `kb-http` kind is **not** the official
  Obsidian API (or any vendor API) — it is the minimal create/read contract
  this client speaks, which a self-hosted fleet KB implements. Obsidian or
  any other editor opening the same files is your business; nothing here
  depends on it.
- **Memory fails independently.** The knowledge lane has its own queue,
  sidecars, and op kind; it never rides the core `add`/`update` operation
  queue. A knowledge failure (old hub, unreachable hub, refused publication)
  is a feature-only failure — core memory keeps working. The separation is
  enforced CLIENT-side by this helper: knowledge pointer ops go through a
  dedicated transport method that refuses a mixed core/knowledge batch and
  carries only `knowledge_link` envelopes, and the core queue's route-write
  band never maps a knowledge op. The hub engine, in turn, admits each op
  individually by type, capability, and namespace — the queue split is the
  helper's contract, not a server-side law about batch composition.
- **Backend read/create only, immutable versions.** Targets only ever
  create and read immutable, content-addressed versions. The client never
  PUTs, PATCHes, renames, or deletes: an existing byte-identical version is
  success (`existed_match`), existing *different* content under the same
  locator is a hard conflict, and a version, once written, is never
  rewritten.

## Opt-in configuration (default off)

Opt in by adding one strict `knowledge` object to the store-side config file
— the same `<store_dir>/config.json` that already gates `auto_retain`
(issue #177). `<store_dir>` is the directory holding `store.sqlite`,
resolved through the usual `ZMEM_STORE` / `ZMEM_DATA` / default chain. In
remote mode (no local store) the sidecars land in the data dir, exactly like
the other fleet sidecars.

A concrete two-provider configuration (generic placeholder host and paths —
use your own):

```json
{
  "knowledge": {
    "enabled": true,
    "targets": {
      "notes": {
        "kind": "markdown",
        "root": "D:/notes-vault"
      },
      "fleet": {
        "kind": "kb-http",
        "endpoint": "https://kb.example.invalid/api/notes",
        "credential_env": "ZMEM_KB_FLEET_TOKEN",
        "timeout_s": 10,
        "max_response_bytes": 1048576
      }
    }
  }
}
```

Rules (enforced at load; a present-but-invalid `knowledge` object is a hard
config error, exit 2 — never silently half-enabled):

- Loading rides the shared `storelib.config.load_config`, whose own
  contract fails OPEN to `{}` when the WHOLE `config.json` is malformed
  (invalid JSON, non-object top level, over its size bound). In that
  whole-file-corruption case the knowledge companion therefore reads as
  disabled — an availability/validation-masking behavior inherited from
  the pre-existing shared loader (it can never ENABLE anything or bypass
  target validation); only a well-formed file with an invalid
  `knowledge` object fails closed with the error above.
- `enabled` must be a JSON boolean (`true`/`false`) — anything else is an
  error, not silently-off.
- Unknown keys anywhere in the `knowledge` object are errors: a typo'd field
  fails loudly at load.
- Target ids are slugs: 1..24 chars, lowercase `[a-z0-9-]`, no leading or
  trailing hyphen, unique (JSON object keys).
- Exactly two kinds exist today.

### `markdown` target

| Field  | Required | Meaning |
|--------|----------|---------|
| `kind` | yes | the literal `markdown` |
| `root` | yes | ONE absolute path to the vault root (no `..` components) |
| `description` | no | optional operator note, 1..200 codepoints, single-line (no CR/LF/TAB/C0); shown on policy roster and knowledge status. Rejected by pre-0.161.0 clients under the strict unknown-key law |

The root must **already exist and be a real directory** — the companion
never creates the vault root, only note files (and the locator's
subdirectories) under it. Symlinks/junctions (reparse points) on the note
path, any ancestor, or the root itself are refused. Path validity is
checked with the HOST's path rules (`Path.is_absolute`, host separators):
an absolute root that is valid on one platform (e.g. `D:/notes` on
Windows) is simply an invalid path on another — a config file is not
portable across operating systems (CMP-011).

### `kb-http` target

| Field | Required | Meaning |
|-------|----------|---------|
| `kind` | yes | the literal `kb-http` |
| `endpoint` | yes | ONE exact URL: `http`/`https`, non-empty host, path starting `/` and not ending `/`, **no** query, fragment, or userinfo |
| `allow_http` | no | plain `http://` endpoints require explicit `"allow_http": true` — a disclosed opt-in, not an enforced restriction: the client does NOT verify the endpoint is on your LAN, so the operator is responsible for where they point it. `https` is the default |
| `credential_env` | exactly one of `credential_env` / `token_file` | name of the environment variable holding the bearer token |
| `token_file` | (see above) | absolute path to a file holding the bearer token (≤ 4096 bytes) |
| `timeout_s` | no | timeout per individual socket operation, 0.1..120 s (default 10) — NOT an overall request deadline: one create or read is a multi-step exchange (connect, send, receive), so a single exchange can legitimately take longer than one `timeout_s` |
| `max_response_bytes` | no | response body cap, 256..16777216 (default 1048576) |
| `description` | no | optional operator note, 1..200 codepoints, single-line (no CR/LF/TAB/C0); shown on policy roster and knowledge status. Rejected by pre-0.161.0 clients under the strict unknown-key law |

Credentials are explicit by design: exactly one named location per target,
and the token **value** is read only at request time — it is never written
to config, logs, sidecars, or error messages. Redirects are never followed
(the configured endpoint string is the only URL the client will ever touch)
and proxy environment variables are ignored for these requests.

### The `kb-http` wire contract (custom, minimal)

The client appends only the percent-encoded note locator to the configured
endpoint path and sends `Authorization: Bearer <token>`:

- `POST {endpoint}/{locator}` with JSON body
  `{"mode": "create", "content": "<canonical note text>"}` — 200/201 means
  accepted (the client then verifies by reading back); 409 means the locator
  exists (the client recovers via GET-and-compare); 401/403 is an
  authorization refusal; anything else is a transport error.
- `GET {endpoint}/{locator}` must answer 200 with a JSON object containing a
  string `content` field (the canonical note text), 404 when no such version
  exists, or 401/403.
- The server must implement create-only semantics: it never overwrites an
  existing locator. The client relies on that and never sends an update.

## CLI: capture / read / check / status / flush

Run through the store CLI like every other subcommand
(`<interpreter> <store.py> knowledge ...`); `py -3` on Windows. The command
dispatches early and owns its own store handling:

- **local profile** (no `ZMEM_REMOTE_URL`): `capture` opens the *existing*
  store under the same writer lease and schema gates as every other write;
  `read`/`check`/`status` open the STORE CONNECTION read-only (their
  journal/delivery sidecars may still take advisory locks and create their
  dirs — sidecar bookkeeping, not a store write).
- **remote profile** (`ZMEM_REMOTE_URL` set): the knowledge command runs as
  a helper sidecar and **never opens or creates a local store** — pointer
  ops go to the capability-gated delivery queue (below).

There is no separate knowledge mode flag: the existing local/remote profile
authority (`ZMEM_REMOTE_URL`, the same gate as every other subcommand)
decides the mode.

```
<interpreter> <store.py> knowledge capture --target notes \
  --key recipes/sourdough --content - [--summary "…"] \
  [--namespace user:global] [--json]

<interpreter> <store.py> knowledge read --target notes \
  --key recipes/sourdough [--locator <key>/<digest>.md] \
  [--namespace user:global] [--json]

<interpreter> <store.py> knowledge check --target notes \
  --key recipes/sourdough [--locator <locator>] \
  [--namespace user:global] [--json]

<interpreter> <store.py> knowledge read-many --note notes:recipes/sourdough \
  [--note notes:<key|locator> ...] [--max-response-bytes <n>] \
  [--namespace user:global] [--json]

<interpreter> <store.py> knowledge status [--target notes] \
  [--key recipes/sourdough] [--namespace user:global] [--json]

<interpreter> <store.py> knowledge retry --target <id> --key <key> \
  [--namespace <ns>] [--json]

<interpreter> <store.py> knowledge reconcile --target <id> --key <key> \
  [--namespace <ns>] [--confirm <token>] [--json]

<interpreter> <store.py> knowledge flush [--json]
```

Argument notes:

- `--content` is required; the literal `-` reads the note body from stdin
  as UTF-8. Bodies are screened (below) before anything is written.
- `--key` is the logical key: 1..8 `/`-separated segments, each a 1..31
  char lowercase slug `[a-z0-9-]` or a dashed lowercase UUID (the one
  documented exception — a UUID's longest contiguous hex run is 12, so it
  is scanner-safe); total length ≤ 128 chars. Slug segments are kept
  below 32 chars precisely so no key segment can collide with the
  32+-hex/alnum secret shapes the advisory scanner rejects; the scan
  itself may still reject note bodies or summaries that merely MENTION
  such a shape (advisory, below).
- `--locator` on `read`/`check` addresses one explicit immutable version;
  in remote mode (where pointer state lives on the hub) it is how you read
  a version that was captured on another machine.
- `--summary` defaults to the FIXED placeholder `knowledge note <key>`
  (the logical key, bounded to the 512-char pointer cap) — the default is
  never derived from the note body. A summary you supply is authored text
  that rides the pointer row and the delivery sidecar verbatim (nothing
  downstream re-scans it), so it is screened with the SAME secret-like
  pattern source as the content in the admission step — any detection
  refuses the publication (exit 2) BEFORE the journal intent, the create,
  or any enqueue — and length-validated in that same step (≤ 512 chars,
  the pointer payload cap): an oversized summary is a clean refusal
  before anything is written, not a late payload error. The
  advisory-scan caveat below applies to it too: a summary that merely
  mentions a secret-shaped string can be rejected.
- `--namespace` scopes the pointer row exactly like every memory row
  (default `user:global`).
- Under `--json`, stdout is exactly one JSON line (human progress goes to
  stderr). Without `--json`, `read` prints the note content, `check`
  prints an `OK`/`MISMATCH` verdict, and `status` prints a human summary.

### Exit codes

- `0` — completed: the operation's own outcome is ok (for `capture`, the
  pointer landed; for `status`, no pointer-store corruption was found).
- `1` — a reported failure/conflict: pointer `cas_stale`/`conflict`, a
  `rejected` delivery, a `check` digest mismatch, a `read` digest
  mismatch (the refusal below), or a `status` that found pointer-store
  corruption (duplicate live verified rows: the JSON envelope carries
  `"ok": false` plus a per-identity, content-free `corruption` entry, and
  no winner is silently picked), or a retry typed refusal (quarantine
  cause not a stale CAS, or the original stake still stale), a capture that
  found an outside edit or a retired pointer, or a refused `reconcile`
  confirmation (`stale_confirmation`).
- `2` — a refusal: usage errors, an invalid `knowledge` config object, a
  disabled companion (this refuses `capture` AND `flush`, before any
  store or hub access, preserving pending queue entries), the
  `ZMEM_CAPTURE=0` kill switch (same scope), a screening refusal
  (secret-like content), a malformed `--locator`, an unknown target, an
  unavailable store (`read`/`check`/`status` open the store read-only and
  a missing/unopenable store is this clean refusal, never a traceback),
  or undecodable target bytes on a digest-matching `read`.
- `3` — pending: a `capture` whose immutable version IS published but
  whose pointer is `pending` or merely `queued`, or a `flush` that left
  entries pending (including local-mode leftovers that need remote mode),
  or a retry in remote mode kept pending by an unreachable hub (nothing
  enqueued). Distinct from both `0` and `1` on purpose.

`queued` and `pending` are **states**, not success. When the distinction
matters, read `pointer.status` (`created` / `advanced` / `noop` /
`applied` / `queued` / `pending` / `rejected` / `cas_stale` / `conflict` /
`retired`)
rather than relying on the exit code alone. (An earlier build reported
`pending`/`queued` captures as exit `0` with top-level `"ok": true`; that
known discrepancy is fixed — exit `3` is the contract, frozen by tests.)

## The capture pipeline and crash recovery

Capture order is frozen; each step is durable before the next touches
anything:

1. **Admission/screening** — the secret scan runs FIRST. Any detection
   (count > 0, including already-redacted markers) REJECTS the publication
   before a journal entry, a target file, or a pointer row exists. The
   companion never silently publishes altered content. A supplied
   `--summary` is screened with the same single pattern source in this
   same step, before anything is recorded. Survivors are normalized
   (CRLF/CR → LF, exactly one terminal newline) and hashed.
2. **Journal intent** — a metadata-only intent is recorded durably BEFORE
   the create.
3. **Predecessor observation** — the current pointer is observed BEFORE the
   create; its row id becomes the CAS stake (`expected_row_id`) and the next
   version number is derived from it.
4. **Immutable create** — exclusive create at the target, verified by
   readback (`doc_verified`).
5. **Pointer link** — the atomic compare-and-swap on the authoritative
   store (local SQLite, or the hub's ops engine in remote mode — the SAME
   handler either way).
6. **Idempotence** — retrying with the SAME screened content is a no-op
   everywhere: the journal re-records nothing, the create answers
   `existed_match`, and the link answers `noop`.

The journal lives at `<store_dir>/knowledge/journal.json` (remote mode:
the data dir). It records identity, locator, digest, and a state — **never
the note body** — bounded to 1000 entries / 4 MiB, written atomically
(tmp + fsync + replace) under a cross-process OS byte lock. The journal
format version stays 1; entries written by 0.161.0+ carry retry
provenance (op_id/retry_ref/summary/staked_at) as OPTIONAL fields, so
a pre-0.161.0 client accepts the journal — but its writer does not
know the fields, so any rewrite silently strips them. The consequence:
an in-flight `pointer_queued` retry loses its recovery identity
(retry_ref), and a repeat `knowledge retry` refuses with "(not
quarantined)" until an operator re-queues the work. No note content or
pointer row is lost. A pre-0.161.0 client also rejects a
config carrying description at load (strict unknown-key refusal); do
not mix client versions on one store.

Journal states:

| State | Meaning |
|-------|---------|
| `doc_pending` | intent recorded, target create not yet attempted |
| `doc_verified` | immutable version exists at the target, read back and digested |
| `pointer_queued` | pointer op handed to the store / delivery queue |
| `applied` | pointer landed (terminal) |
| `quarantined` | terminal rejection state; see the recovery note below |

Recovery rules (from the code): after a crash at any point, re-running
`capture` with the same screened input resumes idempotently from the
recorded state — the pointer outcome is a CHECKED reconciliation against
the live row (same version+digest is a `noop`; a pointer another writer
already advanced goes through the CAS/version law, never a blind noop).
While an identity's latest intent is still ACTIVE
(non-terminal), a capture with a DIFFERENT digest is refused before the
create (drive it to a terminal state first); once the
latest intent is terminal, a new digest records a fresh `doc_pending`
entry — the next version of the same note.

**Quarantine recovery is scoped by cause (#480 FB-008).** A
quarantined entry is terminal, and the recovery surface is
`knowledge retry`: a stale-CAS quarantine (the pointer moved after the
stake) is recoverable — retry re-runs the ORIGINAL stake (a still-stale
stake refuses typed, mutating nothing) and lands a fresh applied entry
with the original preserved verbatim. Every other cause (an operator
pull, a non-CAS hub rejection, a conflict) stays terminal: retry refuses with
the cause named, and recovery is a deliberate operator action.
Re-publishing the SAME digest under a quarantined identity is refused
by capture (exit 2, pointing at retry); recovery of a stale-CAS
quarantine routes through knowledge retry (0 applied / 1 typed
refusal / 3 remote-pending), and publishing NEW content (different
digest) records a fresh intent normally. The quarantined history is
always retained for inspection via `knowledge status`.

### When the text of a stopped publication is lost

A publication that stopped keeps its key until the same text is captured again.
`knowledge reconcile` then reports `interrupted`. If nobody has the text any
more, free the key with these steps. Name the namespace each time: without
`--namespace`, a command uses `user:global`. In the remote profile,
`reconcile` is not available: run `knowledge flush` first, and continue only
when `status` in step 1 shows no queued entry for the key.

1. Run one of these commands, and read the `locator` and the `digest` of the
   newest journal entry. `status` lists the entries of all namespaces: take the
   one with your `namespace` and the highest `seq`.
   - `knowledge reconcile --target <target> --key <key> --namespace <namespace> --json`
   - `knowledge status --target <target> --key <key> --namespace <namespace> --json`
2. Run
   `knowledge read --target <target> --key <key> --namespace <namespace> --locator <locator>`.
   If it prints the note, capture that text again in the same namespace. The
   publication is then complete, and you can stop here.
3. Stop every other zmem command that uses this store.
4. Save this text as a Python file, replace each name in angle brackets, and
   run it with the interpreter that runs `store.py`. `<scripts-dir>` is the
   folder of `store.py`. `<store-dir>` is the folder that holds the
   `knowledge` folder with `journal.json`.

```python
import sys
sys.path.insert(0, r"<scripts-dir>")
from knowledge.journal import KnowledgeJournal, journal_path_for_store

note = {"target_id": "<target>", "logical_key": "<key>",
        "namespace": "<namespace>"}
path = journal_path_for_store(r"<store-dir>")
if not path.is_file():
    sys.exit(f"no journal file at {path}: check the store folder")
journal = KnowledgeJournal(path)
entry = journal.entry_for(**note)
if entry is None:
    sys.exit(f"no journal entry for {note}: check the three names")
if entry.digest != "<digest>":
    sys.exit("the newest entry is for another text: start again at step 1")
journal.mark(**note, digest="<digest>", state="quarantined")
```

5. Capture a new text under the key, in the same namespace.

If the lost text turns up after step 4, its capture and `knowledge retry` are
refused until another text is published under the key.

The script changes one journal entry to `quarantined`. It stops with an error
and changes nothing when a name or the folder is wrong, when the newest entry
of the key is not the one from step 1, or when that entry has already ended.
It does not change the store or a note file. Do not edit `journal.json` by
hand: the script takes the lock of the journal and writes the file in one step.

## Notes that change outside zmem

This section applies to the local profile. Edit comparison applies to
`markdown` targets only.

A published note file is never overwritten: the create fails when the file
exists, on every platform. `capture` also compares three values: the digest of
the live pointer, the file as it is now, and the new text. It does this before
the first write and again just before the pointer link. `knowledge retry` does
the second comparison too.

| File at the live pointer | Result of `capture` |
|---|---|
| Unchanged, same text, same pointer row and version as recorded | `noop` with `"unchanged": true`; nothing is written |
| Unchanged, new text | The new version is published |
| Edited, and the new text is the edited text | The new version is published |
| Edited, only line ends changed or a byte order mark was added or removed, new text | The new version is published |
| Edited in any other way | `pointer.status` is `conflict`, exit 1. The pointer does not move |
| Edited, and larger than 4 MiB | The same conflict, with `actual_digest` null. The file must be shortened before its text can be captured |
| Absent (deleted or renamed) | The publication continues; `previous_note` is `absent` |
| Cannot be checked | Refusal, exit 2. It is never reported as absent |

A conflict reply has `conflict` (the locator, the expected and the actual
digest, and the `pending` version) and `next_actions`. It has no note text.
`doc_published` tells whether the pending file is already in the vault.

The size limit is 4,194,304 bytes, and a byte order mark counts. So a note of
exactly that size is larger than the limit when an editor adds a mark to it.

An edit in the short time between the last comparison and the pointer commit
stays in the file, but that capture does not report it. `knowledge check
--locator` and the file itself still show it.

When a capture of other text for the same note starts during a capture, the
delivery record belongs to that one. The first capture leaves the record as it
is, reports the true state of its own pointer, and adds a `warning` and
`next_actions`. `journal_state` is the state of the captured text. It is null
when the newest journal entry is for another text. Two local captures of the
same text at the same time both succeed: one links the version, and the other
one reports `noop`. When the pointer was withdrawn or restored
between their starts, one of them can stop and ask you to repeat it. It does
not change the records of the other one. A local `knowledge retry` that lands
adds the same `warning` and `next_actions` when a capture of other text owns
the delivery record. Its `journal_state` stays `applied`: it is the state of the
entry that the retry wrote.

`knowledge reconcile` names the state of one note. It writes nothing without
`--confirm`:

| `state` | Meaning |
|---|---|
| `current` | Live pointer, and the file has the recorded bytes |
| `edited` | Live pointer, other bytes in the file |
| `absent` | Live pointer, no file. This is not a retirement |
| `interrupted` | A publication started and did not finish |
| `retired` | `rescan-secrets` withdrew the pointer, and no verified pointer is live |
| `restored` | Live pointer that was retired before |
| `unlinked` | No live pointer, and no withdrawal. A capture links the text |

A repeated capture of a retired text does not bring the pointer back. It
reports `retired` with exit 1, and puts a missing file back. To reverse a
retirement, run `reconcile`, read the preview, and repeat it with
`--confirm <token>`. The token is offered only when the original file has the
recorded bytes and still passes the content screen. It is bound to the store,
the retired row, the version, the digest and the journal entry. A missing token
gives a preview; a wrong, stale or used token gives `stale_confirmation` and
changes nothing. The restored pointer has the version it had before and the
default summary, because a rescan retires a pointer for its summary. The note
file is not touched. New text for a retired key is published with the next
version number; an unfinished journal entry of the retired text is then
quarantined and does not block it.

This rule holds for every withdrawn version of a key, also when other text was
published after it. Only the newest withdrawal can be restored, and only while
no pointer is live. A capture of an older withdrawn text reports `retired` and
writes no file, and there is no token for it. To publish that content again,
capture a changed text. A version that was restored with a token is not
withdrawn any more.

The record of a withdrawal is the retired pointer row, in its store and its
namespace. After these steps the withdrawal is not known any more, and a
capture publishes the old text again as an ordinary text:

- **A namespace move.** It moves live rows only, so the withdrawal stays in the
  old namespace.
- **An export and an import into another store.** Each imported pointer row is
  marked as not verified, and such a row does not count as a withdrawal.
- **`purge` of the retired row.** It deletes the row.

When a pointer is restored while a capture of new text runs, the restored
pointer stays. The capture ends with `cas_stale`, and `knowledge retry` cannot
land it. Capture the text of the live version once, then the new text.

The link transaction checks once more for a withdrawal that the local `capture`,
`knowledge retry` or the restore did not see. The same text then gets the
`retired` reply. New text gets `cas_stale`, and `knowledge retry` then publishes
it with the version number that this capture recorded, which is the next one. A
retry of an older lost first create also links with its recorded version, and
that number can be the same as the number of the withdrawn version. The hub does
not make this check for a remote capture or a remote retry.

A restore writes its journal entry and its stake before the pointer. If a later
record fails, the reply is still `applied` and has a `warning`. After a crash,
run the preview again. When the pointer is already live, capture the same text
once: that completes the records.

`reconcile` refuses the remote profile. `ZMEM_CAPTURE=0` refuses `--confirm`
and permits the preview.

## The pointer contract (namespace, payload, CAS)

Each logical note has one authoritative pointer per namespace: an ordinary
`fact` row (no new table, column, type, or schema version) addressed by the
reserved source ref `knowledge:<target>:<key>`, tagged `knowledge`, taint
`untrusted_tool` (local and remote knowledge are tool-sourced — no trust
bonus for being local). The row's `content` is a closed, versioned JSON
payload:

```json
{"date": "<ISO-Z>", "fullhash": ["8hex", "x8"], "logical_id": "knowledge:notes:recipes/sourdough",
 "locator": "recipes/sourdough/<16hex>-<16hex>-<16hex>-<16hex>.md", "summary": "…",
 "verified": true, "version": 1}
```

- **Full digest, chunked for the scanner.** The digest is the FULL SHA-256
  over the canonical bytes. It is stored as eight 8-hex chunks (`fullhash`)
  and appears in the locator as four 16-hex groups — so no ≥32-hex run
  exists anywhere the generic secret scanner could trip on (or "redact").
  The locator is deterministic: `<logical-key>/<segmented-digest>.md`,
  derived from (key, digest) only; a caller-supplied locator must match it
  byte-for-byte.
- **CAS, not read-then-write.** Advancing a pointer is a single atomic
  SQLite compare-and-swap on the authoritative store (`expected_row_id`),
  never a KB API call. The predecessor read is mode-authoritative:
  locally, this process reads the store it holds; in remote mode the
  AUTHORITATIVE predecessor comes from the hub's capability-gated
  `knowledge_pointer` read route, so a second host stakes the pointer the
  hub actually holds (namespace identity is checked hub-side, before any
  pointer-existence lookup). `expected_row_id: null` means initial create and is
  refused if a verified pointer already exists; a wrong or stale stake is
  rejected with nothing written (`cas_stale`). More than one live verified
  row sharing a ref is treated as store corruption and refused — a winner
  is never silently picked.
- **Version law.** The same version with the same digest is an idempotent
  `noop`; the same version with a different digest is a `conflict` (an
  immutable version is bound to one digest); a version below the live one
  is a stale advance; a version above advances (tombstone + fresh row, one
  transaction). Statuses: `created` / `advanced` / `noop`.
- **Unforgeable reservation.** `knowledge:` joins the reserved source-ref
  set. Only the knowledge handler can mint a `verified: true` pointer row —
  the exemption is an identity-compared private object in the handler, not
  a flag any CLI argument, ops payload, or JSONL row can carry. Ordinary
  `add`/`update` claiming a `knowledge:` ref are refused; `supersede`/
  `invalidate` of a pointer row are refused (a pointer tombstone is a
  pointer state transition and happens only inside the handler's CAS).
  Scope of that guarantee: it is an integrity boundary over the SERIALIZED
  writer surfaces (CLI arguments, ops payloads, import/JSONL rows), not a
  security sandbox. It carries no assurance against in-process malicious
  Python — code already running inside the store's process could call the
  handler or write the database directly; nothing here defends against
  that threat model.
- **Namespace scoping.** Pointer rows are namespace-scoped like every
  memory row; lookups never leak across namespaces.

## Local and remote profiles

The mode follows the existing local/remote profile authority
(`ZMEM_REMOTE_URL`), with one law: **remote mode NEVER opens or creates a
local store.**

- **Local profile:** the pointer CAS runs in this process against the local
  SQLite store (under the CLI writer lease). `status` additionally shows
  the authoritative pointer rows.
- **Remote profile (`ZMEM_REMOTE_URL` set):** the pointer op is enqueued on
  the separate knowledge delivery queue (below) and applied by the hub's
  ops engine through the SAME handler — identical grammar, taint, and
  immutability semantics. The hub transport is the existing fleet resolver:
  URL from `ZMEM_REMOTE_URL`, bearer token from the transport's own chain
  (`ZMEM_MCP_TOKEN` / `ZMEM_MCP_TOKEN_FILE`), deadline from
  `ZMEM_HERMES_DEADLINE_S` (default 6 s) — no new auth surface.

### Capability negotiation and the old-hub law

Nothing is enqueued until the configured hub answers `hello` advertising
the `knowledge_link_v1` capability (the hub advertises it only because its
ops engine implements the `knowledge_link` op — additive, never a protocol
bump). Consequences, all explicit:

- **Old hub** (reachable, no capability): pointer status `pending`
  (`hub-unsupported`), nothing enqueued, no core-queue fallback.
- **Unreachable hub:** pointer status `pending` (`hub-unreachable`),
  nothing enqueued.
- **Rollback:** `flush` re-checks the capability before EVERY batch —
  including between the batches of one flush (batches of 64), not before
  every individual op; a hub that lost it pauses every entry `queued` —
  nothing sent, nothing dropped.
- In every case the immutable version was still published to its target;
  re-run `capture` (same content → idempotent) or `knowledge flush` once
  the hub advertises the capability. Core memory is unaffected throughout.

### The delivery queue and flush

The queue is a separate, bounded, metadata-only sidecar at
`<store_dir>/knowledge/delivery.json` (remote mode: the data dir) — queue
entries carry identity/locator/digest-chunks/summary, **never the note
body**; the summary they carry is either the fixed `knowledge note <key>`
placeholder or text you explicitly passed to `--summary` (screened at
admission). Bounded to 256 queued entries / 512 receipts / 1024 intents /
2 MiB, atomic and locked like the journal. It is not the core op queue —
the helper keeps the two lanes separate and its knowledge transport
refuses a mixed batch (see "Memory fails independently" above).

- `capture` in remote mode: capability check, enqueue (`state: queued` with
  a fresh `kl-<uuid>` op id), then one best-effort immediate delivery; the
  result reports `applied`, `rejected`, or still-`queued`.
- `knowledge flush` (remote profile): drains the queue to the hub in
  batches of 64, re-checking the capability before each batch. Applied entries
  (`committed` / `duplicate` receipts) leave the queue; rejected entries
  leave the queue with their receipt KEPT — the hub recorded the rejection
  against that op id, so a resend would replay it forever; the operator
  resolves the cause and records a new intent. Paused entries stay queued
  with an attempt counter and a content-free last error.
- `knowledge flush` (local profile): local capture applies pointers
  directly, so there is normally nothing to flush; leftover queued entries
  (remote-mode leftovers) are reported and exit `3` (pending, not failure)
  — flushing them requires the remote profile.

**Receipts are not success.** A `queued` entry is distinct from an `applied`
one in every JSON surface, and the journal is reconciled only for op ids
the hub actually applied (`pointer_queued` → `applied`).

## Integrity model

- Every create is verified by reading the version back and comparing the
  digest (`IntegrityError` on mismatch — the publication is not claimed).
- `knowledge read` VERIFIES: the actual digest of the bytes just read is
  compared with the expected digest BEFORE any decode or output. A
  mismatch is a refusal — `ok: false`, `reason: "digest-mismatch"`, both
  digests, and NO content field; the CLI exits `1` without writing note
  bytes to any stream. Only a matching digest returns content (and a
  digest-matching read whose bytes are not valid UTF-8 is a typed,
  content-free error, never a traceback).
- `knowledge check` re-reads the recorded version and compares the full
  SHA-256: exit `0` / `"matches": true` when the target still holds the
  exact canonical bytes, exit `1` on drift — where `check` REPORTS the
  drift (both digests, `matches: false`), `read` refuses to emit it.
  Readback ≠ semantic truth: a matching digest proves the bytes, not that
  the note is correct.
- `knowledge read` resolves the version in this order: an explicit
  `--locator` (`provenance` `locator-arg`), then the AUTHORITATIVE pointer
  — the local store's in local profile (`pointer`), or the hub's
  capability-gated `knowledge_pointer` read in remote profile
  (`hub-pointer`, so a second host with empty local sidecars reads the
  version the hub actually holds). Only when the authoritative pointer is
  unavailable does resolution fall back to the delivery intent sidecar
  (`intent`) and then the journal entry (`journal`) — pending/unapplied
  local publications — and the fallback is labeled: `provenance` carries
  an `-stale` suffix (`intent-stale` / `journal-stale`). A hub read that
  is DENIED (authorization or namespace guard) never falls back — it is an
  honest error, because a local fallback would bypass the hub's access
  decision; an UNAVAILABLE hub (old hub, unreachable, or a transport
  without the read route) is what falls back, labeled stale.
  `provenance` in the JSON output names which one was used.

## Reading several notes

`knowledge read-many` reads an ordered list of notes in one call, local
profile only. It applies the same target, path and digest checks as
`knowledge read`, with these differences:

- It serves only the version that the live verified pointer names. There is no
  intent or journal fallback, so a retired or unlinked note has no body.
- It holds one read-only store handle. Before and after each note it compares
  the state of the store file, `-wal` and `-journal`. After a change it opens a
  new handle and checks the pointer again. This also covers a private snapshot
  of the store, which cannot show a later commit.
- The check relies on file size and modification time for the main file. A
  filesystem that does not update them can hide a change.
- The pointer and the digest are checked at the time of each note's read. A
  change after that check does not change the reply.

Statuses, reason codes, the byte ceiling and exit codes are in
[the CLI reference](../skills/memory/references/cli-reference.md#knowledge-batch-read).

## Content rules and limits

- **Screening is advisory, not a guarantee.** The scan reuses the store's
  secret-like pattern detector (regex + entropy heuristic). It rejects on
  any detection — but a determined or novel secret format can evade any
  heuristic. Do not treat a passed scan as proof of no secrets.
- Normalization: CRLF and lone CR become LF; the canonical form ends with
  exactly one terminal newline; UTF-8; note content ≤ 4 MiB.
- Every failure surface is a TYPED, content-free error with a nonzero
  exit — a malformed `--locator`, a non-UTF-8 or hostile target read, a
  corrupt sidecar, a corrupt pointer store, a capture against corrupt
  duplicate verified rows (one clean `{"ok": false, "error": …}` JSON
  object under `--json`, never a raw exception traceback). No module
  logs, and no error message or traceback embeds note content or a token
  value — errors name target ids, keys, digests, statuses, and paths
  only.

## Security posture (truths, not promises)

- The secret scan is an advisory pre-publication gate (see above), not a
  guarantee. If it detects something, publication is refused rather than
  silently altered — that is the whole of the claim.
- The journal, delivery sidecar, receipts, queue entries, and pointer
  payloads carry metadata only — never note bodies, never token values.
  The one human-authored field is an explicit `--summary` (screened at
  admission); without it even the summary is the fixed
  `knowledge note <key>` placeholder.
- The companion publishes curated documents you author; it has no
  transcript-harvesting path and never publishes raw session logs.
- KB credentials live in a named env var or token file, read only at
  request time, sent only as a bearer header to the exact configured
  endpoint (no redirects, no proxies, response bodies capped).
- Imported pointer rows are preserved but demoted (below); trust is never
  minted by transport — but note the write-principal caveat (SEC-004):
  `verified: true` means THE HANDLER'S admission ran (grammar, CAS,
  secret-screened summary), not that a human authored the note. On a hub,
  any principal the operator grants `write`/`mutate` capability to can
  drive the handler and thereby mint or advance verified pointers; the
  marker is an integrity boundary over serialized writer surfaces, not an
  authentication of authorship.
- Pointer rows are `untrusted_tool`-tainted on arrival at recall surfaces,
  local and remote alike.

## Imports, exports, and consolidation

- **Imports demote pointers.** `export-jsonl` → `ingest-jsonl` and
  `import-store.py` preserve a `knowledge:` source ref but force the
  payload's `verified` to `false` before it lands — an imported pointer is
  an inert copy, never authoritative. Re-verification requires an explicit
  relink/readback: re-running `capture` with the same screened content (or
  the handler's link path) tombstones the unverified copies in the same
  transaction and mints the verified row. Unparseable payloads pass through
  byte-identical; they can never be authoritative.
- **No remote tombstones of pointers.** A sync file asking to tombstone a
  pointer row is refused (`tombstone_refused`) — pointer state advances
  only through the handler's CAS.
- **Consolidation protects refs — in this client only.** Pointer rows are
  excluded from every near-duplicate selection surface in both directions:
  write-time exact and semantic dedup, the ops-lane identical-content
  replay fold, consolidate seeds/keepers/neighbors, organize working
  sets, and write-time link neighbors. A normal fact never folds into a
  pointer; a pointer never absorbs or gets absorbed; its tags never
  propagate onto neighbors.
- **Mixed-version writer rule (FB-009).** The prune exclusion above (and
  the other pointer predicates) exist only in post-feature clients. A
  PRE-feature client running `consolidate --prune` against the same
  shared store has no pointer predicate and will supersede live pointer
  rows. Do not mix client versions on one store once the knowledge
  companion is in use; drain old clients first.
- **Namespace rekey refuses pointer collisions (documented refusal).**
  Every namespace-move surface (`rekey-namespace` map or `--from`/
  `--near-miss`, and the schema migration's namespace pass) refuses —
  before mutating anything — a plan that would place two LIVE VERIFIED
  pointer rows for the same reserved ref into one namespace (the state
  `get_pointer` treats as unrecoverable corruption). Two verified rows
  may legitimately coexist in DIFFERENT namespaces; a move that would
  concentrate them is rejected with nothing written, and nothing is
  auto-remapped or auto-tombstoned around it.
- **Namespace rekey coordination (FB-031).** Every namespace-move
  surface — `rekey-namespace --from/--near-miss-global`
  (`storelib.write.rekey_namespace`), `rekey-namespace --map --confirm`
  (`storelib.rekey.apply_namespace_map`), and the automatic v5
  namespace-migration/retry lane (`storelib.schema._rekey_namespaces`) —
  coordinates with the knowledge sidecars before moving rows. The guard
  takes the journal lock and then the delivery lock (the sidecars' own
  persistent OS byte-lock files, created on first use when knowledge is
  enabled so a first-ever capture cannot interleave), reads both sidecars
  under those locks, and REFUSES the move — before any SQLite or sidecar
  mutation — while a source or destination namespace carries a durably
  in-flight publication (a non-terminal journal entry, a queued delivery
  op, or a not-yet-settled delivery intent). Corrupt or unreadable
  sidecars, a busy coordination lock, and an invalid knowledge config all
  refuse (fail closed); terminal-only history and unrelated namespaces
  never block; sidecars are never auto-remapped and orphaned pointers are
  never auto-tombstoned. With knowledge disabled and no existing sidecars
  or lock files, a rekey creates nothing (`<store_dir>/knowledge/` stays
  absent). This is LOCAL coordination only: the hub cannot see remote
  clients' `journal.json`/`delivery.json`, so before any namespace rekey
  a FLEET-WIDE CLIENT DRAIN is mandatory — every client must flush or
  quiesce its in-flight knowledge publications first; already-stranded
  FB-031 states (a quarantined old-namespace identity, an orphaned
  first-create pointer, an eternal pending entry) are governed by the
  stranded state remediation ruling of 2026-11-15 (the section below):
  remediation for each is explicit operator action only — not a rekey,
  never automatic.

## Concurrency and known limitations

Stated from the code — no stronger claim is made:

- **The CLI writer lease does not serialize local captures.** It only keeps
  store maintenance, such as a restore, away from a running writer.
  Concurrent `knowledge capture` processes on one box are ordered by the
  journal intent and the pointer CAS below.
- **Same identity, different digests, simultaneously:** the journal allows
  one ACTIVE intent per identity — a concurrent different-digest capture
  while one is in flight fails honestly BEFORE the create.
- **Same identity, same digest, simultaneously:** both captures share one
  intent and one note file, and the pointer is linked once. The second capture
  can end with exit 2, because the first one changed a record meanwhile. Run it
  again.
- **Concurrent pointer advances:** CAS makes exactly one winner; the loser
  gets `cas_stale` with nothing written and must re-read the pointer and
  retry. The immutable version itself may already exist at the target
  (create is exclusive and idempotent), which is fine.
- **Journal locking** is a cross-process OS byte lock (kernel-released when
  the holder exits), acquired non-blocking with a bounded retry (default
  5 s); a busy journal delays writers rather than corrupting.
- **The delivery sidecar is locked with the same OS byte-lock discipline**
  (msvcrt/fcntl on a persistent `.lock` file): a live lock is never
  deleted and never taken over by age — the kernel releases it when its
  holder exits. (An earlier design broke locks held >30 s by age; that
  takeover no longer exists — the `stale_lock_s` constructor argument is
  retained for signature compatibility and is ignored.) A holder stalled
  mid-write delays other writers until it exits; the atomic
  tmp + fsync + replace keeps the file consistent throughout.
- **Markdown reparse checks narrow, not eliminate, the TOCTOU window**
  between the path check and the exclusive create (the code re-verifies
  the chain immediately before creating; that is the whole of the claim).
- **No multi-host vault coordination.** Two machines publishing into one
  shared Markdown root rely solely on exclusive create; there is no
  cross-machine locking. Pointer state is per-store (and, in fleet remote
  mode, on the hub).
- **KB create races** are resolved by the endpoint's own create-exclusivity
  plus GET-and-compare recovery (409 or a lost POST → compare digests:
  identical = `existed_match`, different = conflict, absent = explicit
  "outcome unknown" transport error).
- Bounded queues refuse loudly: a full delivery queue (256) or a
  shape-unrecognized sidecar is an operator-review error, never a silent
  drop or reset. A corrupt (invalid-JSON or shape-unrecognized) journal
  or delivery sidecar surfaces as an honest operator-facing refusal —
  exit `2`, and under `--json` exactly one `{"ok": false, "error": …}`
  object naming the sidecar — never a traceback.

## The hub side (remote pointer ops)

Remote pointer ops are typed `knowledge_link` operations applied by the
hub's ops engine (the bundled MCP server advertises `knowledge_link_v1` in
`hello` only because it implements them). The op args are a closed
whitelist — `namespace`, `target`, `key`, `version`, `locator`, `fullhash`
(eight 8-hex chunks, reassembled and validated engine-side), `summary`,
`date`, `expected_row_id` — no note content, no writer flags, and no
server-filesystem path access: path-shaped values (absolute/drive-rooted,
backslash, or `..` traversal forms) in the routing fields `target`,
`key`, `locator`, and `expected_row_id` are refused outright — only the
prose `summary` may legitimately cite a path, and no file is ever opened
from it. The `locator` that survives is a relative slug the hub records
as metadata but never resolves against its filesystem. The op bypasses the add/capture
identical-content replay lane (its "content" is the server-minted pointer
payload).

Authorization (the existing hub principal capability model — no new auth
surface):

| Op | Required capability |
|----|---------------------|
| first create — `expected_row_id: null`, no existing verified pointer | `write` (or `mutate`/`admin`) |
| any op supplying a non-null `expected_row_id` stake — an advance, or a would-be idempotent noop (same version AND digest) | `mutate` (or `admin`) |

A null stake against an existing verified pointer is refused by the
handler CAS, so there is no write-only idempotent-noop workflow — an
idempotent retry re-sends its recorded stake and needs `mutate`.

Namespace scope is checked BEFORE any pointer-existence lookup — a
capability verdict can never become a cross-namespace oracle. Revoked and
explicitly-empty-capability principals are denied; a principal with
`capabilities: null` is legacy-allowed (existing fleet semantics). Receipts
are content-free: `committed`/`duplicate` with `link_status` (`created`/
`advanced`/`noop`), or rejected with `pointer_cas_stale`,
`pointer_conflict`, `capability_denied`, `namespace_not_allowed`, or
`bad_op`.

## Namespace maintenance for knowledge pointers (drain-first)

Before ANY namespace rekey that may touch a namespace holding knowledge
pointers, run the drain-first procedure IN ORDER:

1. Quiesce knowledge capture on every client that publishes into the
   namespace (the explicit-command law means this is an operator pause,
   not a flag).
2. Drain the delivery queue: every client runs `knowledge flush` (remote
   mode) or lets its local capture complete; the sidecars must show no
   `queued` entries for the namespace.
3. Confirm the journal is idle: no non-terminal (`doc_pending`,
   `doc_verified`, `pointer_queued`) entry for the namespace, in every
   client's journal.
4. Rekey (`rekey-namespace --from/--near-miss-global`, `--map --confirm`,
   or the automatic v5 migration lane — the guard covers all three and
   refuses, before any mutation, while any in-flight publication remains).

In short, the ordered procedure is: quiesce, then drain, then confirm
the journal is idle, then rekey.

The local guard **does not see remote** namespace moves: it coordinates
only the sidecars on the machine performing the rekey, so a
fleet-wide drain is mandatory before any rekey of a knowledge-bearing
namespace — a remote client's in-flight publication is invisible to the
guard until it strands.

### Stranded-state remediation — owner ruling 2026-11-15

The stranded-state remediation ruling is recorded for each known
stranded state, and in every case the decision is remediation by
explicit operator action only:

- quarantined old-namespace identity: ruled 2026-11-15 — recovery is
  `knowledge retry` on a stale-CAS quarantine (explicit operator
  action); non-CAS causes stay quarantined until the operator clears
  them deliberately.
- orphaned first-create pointer: ruled 2026-11-15 — the orphan is left
  as-is (dead rows never surface in recall); re-linking is an explicit
  operator action (`knowledge capture` of the same content re-stakes),
  never automatic.
- eternal pending entry: ruled 2026-11-15 — the pending queue entry is
  preserved for operator inspection; resolution is an
  explicit operator action (`knowledge flush` against a capable hub, or
  deliberate clearing), never a background reaper.

No automatic remediation, remap, or tombstone of stranded pointers
ships: a completed namespace move never silently rewrites them.

The ruling stays in force for orphaned pointers. In the local profile, a capture
of the same content links them again. In the remote profile, it can still get
`cas_stale`, when the delivery sidecar of that host names the dead row as the
predecessor. A version that a secret rescan withdrew (#632, local profile) is
not linked again by a capture: the newest one needs the token of `knowledge
reconcile`, and an older one stays withdrawn
([Notes that change outside zmem](#notes-that-change-outside-zmem)).

## The server-side publication contract (kb-http targets)

A server backing a `kb-http` target must implement exactly the wire
contract above, with these server-side laws:

- Create-only: `POST` of an existing locator answers 409 and leaves the
  stored bytes untouched (including mtime); concurrent creators resolve
  to exactly one winner via an atomic create (O_EXCL or equivalent).
- Readback: `GET` answers the stored canonical bytes as the `content`
  string.
- Authorization: bearer-token scopes (read vs write); write required for
  publication, read for `GET` (401 missing/invalid, 403 wrong scope).
- Locator safety: the bounded note-locator grammar only (logical key +
  four 8-hex digest groups + `.md`); traversal segments, encoded
  variants, over-length segments/keys, and symlinks/junctions that
  escape the vault are refused BEFORE any filesystem effect.

CORRECTED fleet note (2026-11-16): the currently deployed fleet KB
server does NOT yet implement the bounded locator grammar (its resolver
accepts non-hex and over-deep locators). The deployed-server work is
tracked in issue #482 (AC4-AC6) and stays open there; the in-repo
reference suite (`tests/test_kb_server_publication_contract.py`) pins
the contract a conforming server must satisfy.

## Not in this feature

- No passive injection: knowledge documents are never injected into
  sessions. The PR2 routing policy
  ([KNOWLEDGE-ROUTING.md](KNOWLEDGE-ROUTING.md)) is display-only — it
  names the lane and its target ids, never note content, and capture
  stays explicit-command-only (same standing opt-in as above: a
  user-requested closeout with the companion enabled authorizes
  capturing that session's worthwhile notes; the capture bar still
  decides).
- No passive remote fetch, no vault sync, no vendor API (Obsidian or
  otherwise), no autonomous writes, and no knowledge wiring into the
  OpenCode adapter (the host adapter itself ships separately from
  #66/#351; this feature adds no knowledge surface to it).
- No new schema surface: pointer rows are ordinary fact rows; no new
  table, metadata column, type, or schema version.
