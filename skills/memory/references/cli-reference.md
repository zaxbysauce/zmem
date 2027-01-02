# ZMem command-line reference

The runtime command reference is `skills/memory/scripts/store.py`; its parser
is implemented in `storelib/cli.py`. `doctor.py` is a separate read-only
diagnostic entry point. Let the SessionStart hook provide the interpreter and
absolute script paths.

## Recall controls

Use an explicit query for explanations, target selection, time scoping, and
global-memory controls. Recall records usage and may update access metadata.
Use `--no-bump` to skip `retrieval_count` and `last_retrieved` updates. Passive
recall may still record that a memory was surfaced (`surfaced_count` and
`last_surfaced`), including accounting writes associated with that event.

```sh
<interpreter> <store.py> recall --query "current project architecture" --explain --target project
<interpreter> <store.py> recall --query "recent deployment decision" --as-of 2026-12-02T12:00:00Z --min-confidence 0.7
<interpreter> <store.py> recall --query "shared convention" --include-global --global-limit 3
<interpreter> <store.py> recall --query "deployment decision" --json --diagnostics --max-response-bytes 8192
<interpreter> <store.py> recall --query "landing train timeout" --json --expand
```

`--explain` and `--target` belong to `store.py recall`; `--as-of`,
`--min-confidence`, `--include-global`, and `--global-limit` are also recall
options. `--unscoped-global-limit` is for the hub: it bounds the `user:global`
rows inside `--limit` in a search of all namespaces, and other searches refuse
it. The contract test validates these examples against the `recall`
subparser and its inherited common options.

With local `recall --json --diagnostics`, `diagnostics.lanes` describes
lexical, vector, and graph retrieval. A lane can be `searched_with_results`,
`searched_without_hits`, `disabled`, `deferred`, `unavailable`, or `failed`.
For example, graph retrieval is deferred when it lacks eligible seeds. A failed
scope takes precedence over successful scopes in the summary. The existing
`--explain --json` debugger also includes the lane summary.

Rows report `support.kind` as `direct`, `prior_only`, `linked_context`, or
`unmeasured`. With `--expand`, `support.kind` can also be `reviewed_term`.
These annotations describe retrieval evidence. The `provenance` object separates
a recorded source reference from observed source availability. An unchecked
reference has `unknown` availability. It also reports live file integrity where
observed, linked evidence limitations, and a next step. Even a matching live
source hash does not verify the claim in a memory.

SQLite Hermes `recall` and `recall_preview` accept `diagnostics: true`.
Hermes omits observations from cross-project candidate searches and reports
live source availability as unknown.
Preview diagnostics count toward the response budget. An IDs-only preview
keeps the lane summary and its usual narrow rows. The remote CLI and a
PostgreSQL-only Hermes server do not expose these diagnostics.

### Reviewed terms and one bridge (`--expand`)

`recall --json --expand` is an opt-in for a question that uses other words than
the memory. It implies `--diagnostics`. Without it, recall does not change.
Automatic injection, the hub and the remote CLI do not have it. It does not
combine with `--for-injection`, `--explain`, `--as-of` or
`--unscoped-global-limit`.

Reviewed terms are the aliases of one entity. An ordinary write gives an entity
one alias. Join two names of the same kind with `entity-list`, then
`entity-merge --from <entity-id> --to <entity-id> --confirm`. A merge has no
undo. Recall uses an alias only if a live memory of the searched namespaces names
the entity and one holds that alias. It learns nothing from queries.

- At most two rows that hold a reviewed term move up or join the answer. The
  row limits do not change. A row moves down, and can leave the answer, only if
  it holds no identifier and no reviewed phrase of the query, and fewer of its
  words. That includes a row that only the vector search found.
- If the query has identifiers such as `RFC-418` or `parse_config`, such a row
  must hold each of them. A reviewed name replaces an identifier only if it is
  another name of exactly that identifier (`parse_config`, now `load_config`).
  If the identifier is one word of a longer reviewed phrase (`RFC-418 landing
  train`, now `merge queue`), the row must still hold it. Each word of three or
  more characters with a digit counts as an identifier, so `landing train timeout
  2026` recovers nothing if no such row holds `2026`.
- With `--include-global` or without `--namespace`, these rows and the aliases
  come only from the project, and its row limit stays. Other namespaces keep
  their rows, so a `user:global` memory is not found by a reviewed name.
  `--legacy-unscoped` uses all namespaces as one.
- If no row holds some word of the query, at most one linked memory that holds
  it joins the answer, in addition to the two rows above. It takes one of the
  `--link-budget` rows. Its link can have any relation except `contradicts`, so
  also `updates`, `extends` and `derives`. The memory must be live, valid, in
  the namespace of its parent, above the confidence floor, and not contradicted.
- A row holds a word by the rule of ordinary recall: a word of three or more
  letters also matches a longer word that starts with it (`deploy` matches
  `deployment`, not the reverse). An identifier must be there literally.
- If a belief head replaces the parent of the bridge, a bridge that is also an
  ordinary row of the answer keeps its ordinary place.

These checks are only for the rows that the option adds. Ordinary linked rows do
not pass them, so a memory that the bridge refuses can still be in the answer, as
it is without `--expand`.

`diagnostics.expansion` reports `terms`, `recovered`, `not_shown`,
`added_tokens` and `bridge`. If a row was recovered, `original_ranks` gives the
rank of each row without `--expand`, or null. A preview page also has
`page_rows`, its `--limit`. The report of a page lists the recovered rows and the
ranks of that page. For `not_shown` and `bridge`, the rows of the earlier pages
count as shown.

Bridge `status` is `not_needed`, `added` with the stored `edge`, or `incomplete`
with a `reason`: `row_budget`, `deadline`, `no_eligible_bridge`,
`not_in_response` or `search_failed`. `incomplete` means that the answer does not
cover `missing_terms`; a row that is withheld for a credential covers nothing. An
`added` bridge covers `found_terms`, and the other `missing_terms` stay open.
`only_in_other_rows` names the missing words that an ordinary linked row, or
another row without the checks of a bridge, holds.

`terms_cut` says that the searched memories hold more aliases than recall used
(8). `error` says that the extra search stopped (`deadline` or `search_failed`).
The report counts toward the response budget: each page is measured with its own
report. The extra work has a limit of 0.5 seconds. Recall checks it before the
search for reviewed terms and before the search for a bridge. It does not stop a
search that runs.

## Automatic capture backlog

Local producers can submit an automatic add with a stable UUID in
`--capture-op-id`. Set `--capture-mode auto` on the add command; keep the
UUID and the same payload across delivery retries. When the originating event
has a stable UTC timestamp, pass it as `--capture-source-ts`. For example:

```sh
<interpreter> <store.py> add --namespace <namespace> --type fact --content "<capture text>" --capture-mode auto --capture-op-id <operation-uuid> --json
```

A JSON result of `queued` carries the operation UUID
and means the private SQLite sidecar has committed custody. A `stored` or
`deduped` result carries the canonical memory ID. Queued payloads become
searchable after successful replay. Resubmitting an operation quarantined
for the current store returns `quarantined` and exits 2. Use `status` to
inspect its state and `retry` after addressing the underlying condition.
An operation bound to a replaced store is refused as an identity conflict.

```sh
<interpreter> <store.py> capture-backlog status --json
<interpreter> <store.py> capture-backlog replay --limit 8 --json
<interpreter> <store.py> capture-backlog retry --op-id <operation-uuid>
<interpreter> <store.py> capture-backlog discard-stranded --op-id <operation-uuid> --confirm
```

Replay processes eligible operations against the same local store, using its
current embedding profile and ordinary deduplication. After addressing the
reported condition, `retry` makes an operation quarantined for that store
eligible again. Retry refusals and status reports expose operation metadata
without capture text. Retryable admission failures leave delivery with the
producer. A successful replay command reports a completed batch; use
`applied`, `deferred`, `quarantined`, and `lost_lease` to check outcomes.

The sidecar bounds active custody by payload and database-page quotas. After
replay commits the effect and target receipt, the queue drops the payload and
keeps a short history of applied IDs and fingerprints. Older WAL frames
can retain prior payload bytes until SQLite can checkpoint them. An active SQLite
reader may temporarily pin those pages. Store row purge does not remove
independently queued operations or their WAL history. A pinned WAL can defer admission
or replay transitions. Status can also report a temporary refusal while
another process holds the sidecar lock.

Time-bound UUIDv7 operations have a 30-day new-delivery window based on their
embedded event time. A key outside that window can return an existing receipt
or continue accepted custody. It cannot start a new write. At receipt capacity,
retirement reclaims expired receipts together with a durable cutoff, protecting
operations still pending, leased or quarantined. Older UUID formats have a
separate fixed quota because they carry no proven retry deadline. Status shows
both receipt limits.

Each pending item is permanently bound to the original store incarnation.
After a store replacement, status marks operations from the prior incarnation
with the boolean field `target_matches`. Replay quarantines those operations for
investigation. A retry cannot move them into the replacement store. They
continue to count against the queue limits. Preserve the complete private
sidecar alongside its original store if you need to recover that custody.
Use `discard-stranded --confirm` only when intentionally abandoning the
original capture. It releases capacity for one quarantined operation from a
replaced store and cannot remove pending or current-store custody. The sidecar
retains up to 4,096 operator discard receipts so delayed deliveries cannot
recreate discarded operations. When that limit is reached, further discard
requests leave the quarantine record intact.
A client without backlog support will leave these operations pending.
Fleet writes use the configured hub and its receipt path.

## Add outcome and spelling inspection

`add --json --include-outcome` adds versioned write and fold details to the
receipt. `add --json --inspect-spelling` returns version 2 of those details.
It offers `inspect_keeper` when a normalized-equal fold kept other text than
the caller sent. An adapter that changes the text before the CLI passes the
SHA-256 of the text it received as the option value. Without a value, text from
stdin (`--content -`) is compared after CRLF becomes LF. Neither option works in
fleet mode. See `docs/FLEET.md` for the fields.

## Diagnostics

Run general install diagnostics or the opt-in miss-rate join against an
explicit store snapshot:

```sh
<interpreter> <doctor.py> --project <repo> --repo-root <zmem-repo> --format json
<interpreter> <doctor.py> --miss-rate --store <snapshot-store.sqlite> --miss-db <misses.sqlite> --miss-limit 25
```

`capture-receipts` warns when receipts for operation IDs without a timestamp
reach 80% of their limit. Queued captures with such IDs count too, because each
one reserves a receipt. At the limit, new captures with such IDs are refused.

Doctor can identify lexical fallback from missing dependencies or model files.
When Doctor reports an unverified effective lane, run the deep embedding health
check against the same store and runtime with `ZMEM_EMBEDDING_HEALTH_SHALLOW`
unset:

```sh
<interpreter> <store.py> embedding-health --json
```

A write that needs local inference takes a per-user lease in
`~/.zmem-write-embedding-lease`. `vector_preparation_retry` with exit 75 means
the lease was busy or inference failed; retry. `embedding_lease_denied` with
exit 77 means the folder cannot be used (permission or ownership, not a folder,
symlink loop, read-only file system). The message names the path that refused,
which can be a parent of the lease folder; a retry cannot succeed until you fix
it.

`vector_status` reports `active` or `degraded`, `profile` identifies the active
embedding profile, and `reason` explains degradation. The health report covers
that diagnostic process. A configured managed provider reports `degraded`
with `effective_lane` set to `unverified`. This passive check does not load the
legacy model, contact the provider, create a degradation notice, or emit the
usual degraded-lane warning. To verify inference, configure the managed profile
on a disposable hub store with a live test memory and run
`store.py reembed --all --profile managed --confirm`. The rebuild must enroll
an eligible backend against the pinned reference and write a complete index.
The command can use an enrolled CPU fallback. A Codex hook decision records
what was delivered on a particular prompt.

`--miss-rate` refuses the host-default store. Take a snapshot and pass it with
`--store`; the join is read-only. `--miss-db` selects the episodic database
and `--miss-limit` bounds the result count. Exact defaults and accepted values
are available from `doctor.py --help`.

Do not infer a command's write behavior from its name: consult the relevant
workflow in the [historical overlay](historical-overlay.md) and use read-only
diagnostics before store mutations. Remote mode routes store operations to the
configured backend; it does not make local maintenance commands available
remotely.

## Path patterns

A memory can name the files that it is about. When a tool is about to change
such a file, the pre-tool recall delivers the memory, also when its text does
not match the query. Use it for a rule about a folder or a file type:
`add --path-pattern 'migrations/**'` or `update --id ID --content TEXT
--path-pattern '**/*.tsx'`. An update without the option keeps the pattern of
the old row, and `--clear-path-pattern` removes it. Nothing sets a pattern
automatically.

The pattern is relative to the project folder: the nearest folder with a `.git`
entry at or above the project folder of the host, or that folder itself when
there is none. The pattern must cover the whole path.

| Part | Meaning |
|---|---|
| `*` | any text inside one folder or file name |
| `?` | one character inside one folder or file name |
| `**` | any number of folders, also none; it must stand alone between two `/` |
| `**` or `/` at the end | everything below the folder |
| `\` | the same as `/` |

`*.tsx` is a file in the project folder itself, `**/*.tsx` a file at any depth.
Other characters have no special meaning, also not `[`, `{`, and `!`. Upper and
lower case are the same on Windows and different on all other systems. Links
and `..` in the path of the edited file are resolved first, so a file outside
the project never matches.

`add` and `update` refuse a pattern that is empty, absolute, longer than 256
characters, has `..` or a control character, looks like a credential, or matches
every file (`*`, `**`, `**/*.*`), because a rule for every file is noise (exit 2,
nothing written). The message does not repeat the pattern.

A match replaces only the relevance check. The row must still pass the
confidence and trust checks, and it is not delivered when it is superseded,
expired, `untrusted_web`, from another project, unsafe, or already delivered in
the session. The token budget stays. At most two rows for each call come from a
pattern: the highest confidence first, then the newest, then the lowest id.

This works in local mode, for tools that name one `file_path`. In remote mode
`add` and `update` refuse the options. A keyed automatic capture
(`--capture-op-id`) refuses `--path-pattern` too.

Two rows with different patterns are never merged by `update`, `consolidate`,
`ingest-jsonl`, or `promote-store`; a row without a pattern differs from a row
with one. `add` is the exception, because it does not replace a row of its own
and a repeated capture must not store a copy each time. When `add` finds an
equal memory, it does not apply the supplied pattern: that memory stays as it
is, with its own pattern or with none. The command prints a note, and `--json`
has a `path_pattern_not_applied` warning. `get --json` shows `path_pattern`;
`search --json` and `recall --json` show it on rows that have one. A bounded `recall` (`--max-response-bytes`, `--max-total-rows`,
`--max-render-tokens`, `--ids-only`, `--cursor`) does not show it.

`export-jsonl` writes a pattern as its own `memory_path_pattern` record, and
`ingest-jsonl` gives it to a row that the file adds. A row that is already in
the store keeps its own pattern, and a file without the record clears nothing.
With `--trust untrusted-peer` no row gets a pattern, because a match skips the
relevance check. `import-dataset`, `promote-store` and `import-store.py` copy
the patterns of their source, like its confidence and trust, so use them only
with a source that you trust.
An older client reports the record as a malformed line, and with `--strict` it
refuses the file. `export-dataset` uses dataset version 2 when a row has a
pattern, which an older `import-dataset` refuses.

## Operator actions

`store.py fts-maintenance --preview --json` reports FTS size, free-page,
journal, and reader-lock information from a read-only snapshot.
`store.py fts-maintenance --status --json` reports structural convergence.
On a WAL store, both commands inspect a temporary private copy and leave
the live database and its sidecars untouched.

Use `store.py fts-maintenance --confirm --budget-pages N --json` with a
positive `N` to run one bounded merge slice. The response reports pending work
from the FTS segment structure, including after ordinary writes between
slices. A typed store-lock conflict returns `busy: true`,
`work_remaining: "unknown"`, and exit status 0; other runtime errors return a
JSON error envelope and exit status 2.

`store.py reembed --relink` repairs an index that lost the key of a memory
while the memory still has its vector. It does not load a model. This form
prints a plan, writes nothing, and leaves out what only `reembed` can repair.
`store.py reembed --relink --token TOKEN` applies the plan.

- The plan is one JSON object with the store `generation`, the `space`, the
  `eligible` memories (`id`, `revision` and the SHA-256 of the vector) and the
  counts in `excluded`: `text_only`, `dimension_mismatch`, `model_mismatch` and
  `invalid_blob`. Expired memories are eligible, because the index keeps them.
  Superseded memories are not. `token` is `null` when there is nothing to
  restore.
- The token applies exactly that plan. The command first makes and verifies a
  snapshot in the backup directory (`prerestore-relink-*.sqlite`) and prints its
  path. Then it adds the missing keys in one transaction. Other writers wait
  for up to five seconds and then fail as busy, so use a quiet time for a
  large store. Backup retention does not delete this snapshot, so delete it
  yourself when you no longer need it. `purge --scrub-backups` includes it.
- A token works once and only for the same store file. After a later change
  to a memory, or after a restore, make a new plan. A recall that only updates
  usage counters does not end the token. If the answer was lost, make a
  new plan: it shows which keys are still missing. If you copy the old file
  over the same file without `restore`, the old token is valid again, because
  the store is then the planned one.
- To go back, use `restore --from SNAPSHOT --force`. This also removes every
  write after the snapshot, so save those first.
- Exit status: 0 for a plan or an applied repair, 1 for a refused token, 2 when
  the repair cannot run. The store does not change on 1 or 2. In remote mode
  the command is refused; run it on the hub, with the embedding profile of
  the hub.

`store.py update` accepts exactly one of `--content TEXT`, `--content -`
for stdin, and `--content-file FILE`. Use `--source-ref-file FILE` instead
of `--source-ref TEXT` when passing a reference that contains shell syntax.
File inputs must be UTF-8. File carriage preserves the supplied text and
line endings. Content files are limited to 65,536 characters and source
reference files to 1,048,576 characters. Stdin normalizes CRLF to LF. An
invalid input is refused before the store is changed.

`store.py renew --id ID` keeps a `state` fact that is still true. It writes a
normal successor with the same text and a new expiry: the default of the row's
class, or `--expiry-class` and `--inject-until`. The successor keeps the taint,
trust score, usage counters (feedback, retrieved, and surfaced), evidence, and
open contradictions. Links never cross namespaces: when `rekey-namespace --map`
moved the other memory of a contradiction, that link stays on the old row, and
`contradiction_not_carried` in the `warnings` and a stderr line name it. The command
refuses other types, superseded or unknown rows, a date in the past, and a
default date that is not later than the current one (exit 2, nothing written).
In remote mode it is refused; run it on the hub. `doctor.py --expiring` without
a value lists the state facts that are due in 7 days or expired in the last 30.

`add` of an expired state fact with the same text and a later expiry renews
the stored row. A row that is still active keeps its own expiry, and
`add --json` then returns an `expiry_not_applied` warning.

`ingest-jsonl` of your own export follows such a renewal: when the file has the
same row, a live deadline replaces an expired local one, and an expired deadline
in the file is skipped. Two different live deadlines for one row stay a
conflict: `--strict` and a file with evidence records refuse the whole file,
other files count the record as malformed. `--trust untrusted-peer` can never
change the deadline of an existing row.

One row holds at most 4,096 characters of tags. Safety markers stay first, then
structure markers, then the tags of the kept row, then the new ones. In each row the
task, capture, and source tags (`task:`, `zmem:captured:`, `claimed_signal:`,
`host:`, `agent:`) go before its ordinary tags. The stored order decides the
rest. That is usually alphabetical, so it does not show which tag is older; an
import of a larger row keeps its alphabetically first ordinary tags. A
stderr line, and `tags_truncated` in the `warnings` of `--json`, give the
number left out, also when a marker of the capture policy took the place.
Two imports can still copy longer tags. `import-store.py` bounds a row only when
the import changes its text or tags, and copies any other row as it is.
`import-dataset` copies the tags of every row as they are.

An `apply-ops` receipt can have `warning_codes`: `tags_truncated` when tags were
left out, and `expiry_not_applied` when an active row kept its own expiry. The
status stays `committed`. A `duplicate` receipt does not repeat the codes.

`store.py ops-enqueue --op KIND --args JSON [--depends-on OP_ID] [--dedup-key
KEY]` puts one operation in the write queue and prints its `op_id` with the status
`pending`. It looks in no store, so it accepts an ID that nobody knows. A later
flush (`ops-flush --local`, or the flush to the hub) applies the operation and
records the result. With `--depends-on`, it is applied only after the operation
with that ID was committed. The flush gives `blocked` for an unknown
`--depends-on`, and `target_missing` for an `id_or_dep` that is unknown or not
committed yet. Both are final. The command exits with 2 and queues nothing when
the operation is too large for one request to a hub (4 MiB). See `docs/FLEET.md`.

`store.py purge --scrub-backups` uses the same default backup directory as
`backup` and `restore` when `--out-dir` is omitted. The resolved directory
is printed before scrubbing. An explicit directory must be an existing local
directory.

`store.py purge` returns 4 and deletes nothing if it would also change another
namespace than that of the `--id` row that leads there: delete an older version,
an episode summary or the evidence of an episode, or remove merged text from a
kept row. This covers the store, and the backups with `--scrub-backups`. It also
returns 4 if a backup has another row with the id, in another namespace. The
message names the ids and the namespaces. An import can make such a link, so
check the rows. Then add `--allow-cross-namespace` to purge them too.

Hygiene reports label commands for the shell that can run them. These
commands read the target row's own content and proof reference from UTF-8
sidecar files. The files contain plaintext. Keep them private and remove them
after the proposed action is used or discarded.

`store.py writes-by-tag --tag TAG --since YYYY-MM-DDTHH:MM:SSZ [--json]` lists
the memories that carry TAG and were created at or after that UTC time, live or
superseded. A row whose state expiry has passed shows as `expired`. It is
read-only, and it is refused in remote mode, so run it on the store that holds
the rows. It reads a SQLite store only: for a PostgreSQL hub it cannot find the
rows. Each row shows the ID, namespace, taint, state,
creation time, and successor. It does not print content. Use each ID with
`get`, `supersede`, or `invalidate --id`.

Tags are claims by the writer, not proof of who wrote a memory. The list can
be incomplete:

- The match is exact and case-sensitive on one whole tag.
- Writes sent through `apply-ops` (the offline queue) get no `host:` or
  `agent:` tag, so those tags do not find a queued add or capture. Direct
  writes to a hub without a principal map get none either.
- A queued update that sends no tags of its own keeps the tags of the row it
  replaced, including the `host:` and `agent:` tags of the earlier writer. It
  is then listed under that writer.
- A row that the writer only superseded or invalidated is not listed. A
  tombstone adds no tag.
- A write that was folded into an older row is not a row created since the
  start time.
- A superseded row shows `-` when the store records no successor.
- A row with an unreadable creation time is listed.
- An imported row keeps its original creation time. If that is older than
  the start time, the row is not listed, even when it was imported later.

`store.py cutover plan --source STORE|pg-service:NAME [--target
pg-service:NAME] [--manifest-out FILE]` shows what is missing before a
PostgreSQL hub can replace a SQLite hub. `store.py cutover compare --manifest
FILE --candidate STORE|pg-service:NAME --cut YYYY-MM-DDTHH:MM:SSZ` compares a
restored store with the manifest of its source. Both print JSON and change no
store and no routing. The only file written is the new manifest. The exit code
is 0 for ready (advice only), 1 for blocked, and 2 for invalid input. Both are
refused in remote mode. See "Preview a cutover and compare a restore" in
`docs/FLEET.md`.

An older store must be upgraded with `store.py init` first. Stop all zmem
sessions and copy the store file and its `-wal` file before that: every command
that opens the store for writing upgrades it, `backup` included.

## Knowledge reconcile

`knowledge reconcile` names the state of one published note (local profile
only). It is a read-only preview without `--confirm`:

`knowledge reconcile --target <target> --key <key> [--namespace <ns>]
[--confirm <token>] [--json]`

`state` is `current`, `edited`, `absent`, `interrupted`, `retired`, `restored`
or `unlinked`. The reply also has `note` (the file: `current`, `edited`,
`absent` or null), `pointer`, `journal`, `action`, `confirm` and
`next_actions`. It never has note text.

The only action is `restore-pointer`: it brings a retired pointer back. Repeat
the command with `--confirm` and the token from the preview. A wrong, stale or
used token gives `"error": "stale_confirmation"`, exit 1, and no change. The
note file is never changed. If a record fails after the pointer is live, the
reply has `applied: true` and a `warning`; capture the same text once to complete
the records. Exit codes: 0 for a preview or a restored pointer,
1 for a refused token, 2 for a refusal (unknown target, remote profile,
`ZMEM_CAPTURE=0` with `--confirm`, unavailable store or target).

`knowledge capture` and `knowledge retry` report `pointer.status` `conflict`
with a `conflict` object and `next_actions` when the current note file was
edited outside zmem. `actual_digest` is null when the edited file is above the
size limit. `pointer.status` `retired` means that a secret rescan withdrew this
text; `reconcile` can restore the newest withdrawal only. See
[the companion guide](../../../docs/KNOWLEDGE-COMPANION.md#notes-that-change-outside-zmem).

## Knowledge batch read

`knowledge read-many` reads 1 to 32 notes over one read-only store handle:

`knowledge read-many --note <target>:<key> [--note <target>:<key|locator> ...]
[--max-response-bytes <n>] [--namespace <ns>] [--json]`

The reply is always one JSON line, `{"ok", "operation", "namespace",
"entries"}`, with one entry per `--note` in input order. Each entry has
`target`, `key` and `status`; only `ok` has `digest` and `content`, and every
other status has a `reason`. `locator` is on `ok` and `digest-mismatch` entries:

| `status` | `reason` | Meaning |
|---|---|---|
| `ok` | - | Verified body of the current pointer |
| `stale` | `digest-mismatch` | The file differs from the pointer (`locator` and both digests are given) |
| `stale` | `pointer-advanced` | The given locator is no longer the current version |
| `retired` | `pointer-retired` | `rescan-secrets` withdrew the pointer |
| `missing` | `no-pointer`, `no-version` | No live pointer, or no file at the pointed version |
| `unavailable` | `pointer-refused`, `target-error`, `not-utf8`, `read-error`, `store-unavailable`, `store-changed` | This note could not be read or confirmed |
| `unprocessed` | `byte-ceiling`, `cancelled` | Not delivered; request it again. A `byte-ceiling` note can need a larger `--max-response-bytes` |

`--max-response-bytes` (default 1048576) bounds the complete UTF-8 reply. A
body is complete or absent: at the first entry that does not fit, it and all
later ones are `unprocessed`. SIGINT, SIGTERM or SIGBREAK marks the remaining
entries `cancelled` and removes the staged store copy. A hard kill can leave a
copy, which a later read removes after one hour.

The command has no total time limit. A target time limit (`timeout_s`) applies
to each HTTP operation.

Exit 0 means every entry is `ok`; exit 1 means at least one is not; exit 2
refuses the whole request before any note is read (no `--note` or more than 32,
a repeated note, a malformed item, an unknown target, an invalid namespace, an
invalid or disabled knowledge configuration, a ceiling too small for the
bodyless reply, an unopenable store, or remote profile). Read-many has no
intent or journal fallback: a publication whose pointer is not yet in the local
store is `missing`; use `knowledge read` for it.

## Entity pages

`store.py entity-list --json` prints the full catalog. Any of `--limit N`,
`--fields LIST`, `--cursor C`, or `--max-response-bytes N` returns one bounded
page instead, from a read-only snapshot. These options require `--json`.

- Order is kind, then canonical name, then ID. `--kind` narrows the catalog.
- `--limit` is 1 to 1000 entities (default 50). `--max-response-bytes` is 512 to
  1048576 (default 65536) and bounds the whole UTF-8 reply.
- `--fields` takes `kind`, `name`, `aliases`, `links` (default
  `kind,name,links`). Every row has `id` and `alias_count`.
- The reply is `results`, `revision`, `omitted_count`, and `next_cursor`.
  `next_cursor` is null on the last page.
- A cursor is refused with `stale_cursor` after any entity insert, delete,
  rename, merge, kind change, or alias change, and when `--kind` or `--fields`
  differ. Links and memories do not change the revision. Restart without
  `--cursor`.
- A cursor expires 15 minutes after the request for its page started.
- An entity larger than the byte cap returns `minimum_budget` with
  `minimum_required_bytes`. Raise the cap or omit `aliases`.

Each page reads at most one page of entities into the reply, but it scans all
entity names and aliases to compute `revision`. Remote mode refuses
`entity-list`.

## Compact entity cards

Cards keep the full legacy format unless you opt in. `store.py entity-card
build|refresh ENTITY --compact` renders a compact card.

- `--card-bytes` (512-65536, default 2048) bounds the whole card in UTF-8
  bytes. `--excerpt-bytes` (32-4096, default 240) bounds each mention excerpt.
- The first line records the format and budgets. A later `refresh` without
  options, and the `organize` sweep, keep that format. `refresh --legacy`
  restores the full format.
- `Citations: N of M` counts the excerpts shown and the live sources. Each
  mention has `cite=<id>@<rev>`. Source memories are never shortened.

`entity-card expand ENTITY [--citation ID@REV ...]` reads only and prints JSON.
Repeat `--citation` for each one. Each citation is `current`, `historical`, or `unavailable` with a reason:
`retired`, `changed` (text or namespace), `moved` (no longer linked to the
entity), or `missing`. `--include-historical` returns retired text at the cited
revision. Expanded text is masked like card text, so a secret-shaped token
shows as `[REDACTED_SECRET]`; `get --id` returns the stored text. With no `--citation`, it lists every alias and live source citation.
That list has no byte cap.

`entity-card rebuild --compact|--legacy` previews one page of entities and
writes nothing. Add `--confirm` to replace the live cards on that page. Pages,
`--limit`, `--kind`, `--cursor`, and `stale_cursor` work as for `entity-list`.
A rebuild does not create or remove cards, and keeps the replaced rows as
history. Rerun an interrupted page with the same cursor. A card that cannot be
rendered or written is reported as `failed` and stays unchanged; a confirmed
page then exits 1, and the walk continues.

An older zmem client that shares the store renders the legacy format, so its
own sweep turns compact cards back to legacy.

A compact card cites fewer sources than a legacy card can. Recall still hides
every source linked to a selected card.

## Ingest and derived lanes

`ingest-jsonl` accepts exported `state_rev` values. A newer authoritative
revision can update an existing row with matching identity. Equal or older
revisions preserve the local state. A peer-supplied revision does not
establish authority. See [cloud sync and peer trust](../../../docs/CLOUD.md)
for the merge and refusal rules.

Expired and `untrusted_web` rows are excluded before selection for
`export-pack`, page refresh, training capture, and skill promotion. An
explicit `promote --id` still enforces those exclusions. Backups and
round-trip exports retain expired rows and their expiry records.

The examples in this file are checked against the literal long options on the
owning `argparse` subparser. When parser options change, update this reference
and `tests/test_memory_skill_contract.py` in the same change. The historical
overlay preserves the former full workflow guide and is not the source of
current option syntax.
