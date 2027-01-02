# Changelog

All notable changes to the **zmem** plugin are recorded here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and
this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Features

- **`recall --json --expand` finds a memory that uses another reviewed name**
  (issue #635). It is off by default, and automatic injection does not use it.
  - It also searches the other names of an entity. Two names belong together
    only after `entity-merge --confirm` or `reconcile-entity-aliases --apply`.
    Recall learns no names from queries. At most two rows are added or move up
    this way, and only from the project.
  - If no row holds some word of the question, it can also add one linked memory
    and shows the link that it used. If none fits, the report says `incomplete`.

- **A memory can belong to files**
  ([#738](https://github.com/zaxbysauce/zmem/issues/738)). Give `add` or `update` the option
  `--path-pattern`, for example `src/**/*.tsx`. Before an agent edits a file that
  matches, the local pre-tool hook shows at most two of these memories, each once
  per session. Remote mode refuses the option.

- `knowledge capture` and `knowledge retry` report a conflict when a local
  Markdown note was edited outside zmem. They keep the edited file and do not
  move the pointer. A repeat without a change writes nothing. The new command
  `knowledge reconcile` shows if a note is current, edited, absent,
  interrupted, retired or restored. In the local profile, a repeated capture no
  longer brings back a pointer that a secret rescan withdrew:
  `knowledge reconcile --confirm TOKEN` does
  ([#632](https://github.com/zaxbysauce/zmem/issues/632)).

- The hub can answer `get_memory` from one warm local reader. Set
  `ZMEM_MCP_RESIDENT_READER=1` to use it. In a Linux test, a repeated read took
  about 14 ms, and about 800 ms without it. The first read starts the reader and
  is not faster. Each read opens the store again, so changes, retirements and
  access rules apply at once. The default is unchanged
  ([#634](https://github.com/zaxbysauce/zmem/issues/634)).

- `store.py reembed --relink` restores missing vector index keys from the
  vectors that are already in the store, without a model. It first shows a
  read-only plan. `--token` then applies exactly that plan, one time, after a
  verified snapshot ([#633](https://github.com/zaxbysauce/zmem/issues/633)).

- `store.py cutover plan` and `store.py cutover compare` give read-only advice
  before a move to a PostgreSQL hub or after a restore. They list the missing
  steps, the lost or changed records and the reasons that block. They never
  switch or change a store
  ([#631](https://github.com/zaxbysauce/zmem/issues/631)).

- `knowledge read-many` reads up to 32 current knowledge notes in one command.
  Each note has its own status, `--max-response-bytes` limits the size of the
  reply, and a note that changes during the read is never returned as current.
  Remote mode refuses the command: use `knowledge read` there
  ([#624](https://github.com/zaxbysauce/zmem/issues/624)).

- `add --json --inspect-spelling` tells you when a new memory was folded into a
  stored one that has the same normalized text but a different spelling. The
  receipt then offers `inspect_keeper`, so you can look at the stored text. The
  MCP and Hermes add tools have the same option. Receipts of
  `--include-outcome` do not change
  ([#644](https://github.com/zaxbysauce/zmem/issues/644)).

- `store.py entity-list --json` can return the entity catalog in small pages:
  `--limit`, `--fields`, `--cursor` and `--max-response-bytes`. Without these
  options the full list is the same as before
  ([#630](https://github.com/zaxbysauce/zmem/issues/630)).
- Entity cards have an opt-in compact format with a byte limit and a citation
  for each source: `entity-card build|refresh --compact`. `entity-card expand`
  shows the full source text, and `entity-card rebuild` converts the cards page
  by page, in both directions, with a preview first
  ([#636](https://github.com/zaxbysauce/zmem/issues/636)).

- `reembed --check --json` answers a structured, machine-readable census from
  one read-only snapshot (#609): per-category counts with up to ten sorted
  example IDs (active rows, rows without blobs, embedded IDs missing index
  keys, orphan keys, dimension mismatches) alongside the legacy
  physical-row totals, the store `generation` read on the same snapshot, an
  explicit `payload_integrity: "unchecked"` field, and the per-revision blob
  census when the native index is absent. A failed snapshot read rolls back
  and answers `status: "unavailable"` (exit 2) instead of publishing
  mixed-snapshot counts. The JSON path pins its census to one snapshot with a
  lock-observable read-only connection (a quiet WAL store may grow a
  reader-created empty `-wal`/`-shm` bootstrap sidecar; real residue still
  reads a private snapshot); the plain path keeps its legacy output, exit
  contract, and WAL refusal.

### Fixed

- **Withdrawn notes stay withdrawn, and note captures at the same time are
  safe** (issue #772).
  - A note version that a secret rescan withdrew stays withdrawn, also after
    newer text was published. A local `knowledge capture` or `knowledge retry`
    reports `retired` and no longer links it again. This holds in the store and
    the namespace of the withdrawn row, until that row is purged.
  - Local captures at the same time no longer replace each other's delivery
    record or a pointer that was just restored. Two captures of the same text
    both succeed. The reply names the steps when another capture is in the way.
  - A note file that only gained or lost a byte order mark does not count as new text.
    An edited file above 4 MiB is reported as a conflict.
  - The companion guide tells you how to free a key when the text of a stopped
    publication is lost.

- **The queue of remote writes loses fewer writes and does not get stuck** ([#772](https://github.com/zaxbysauce/zmem/issues/772)):
  - A write that is too large for one request to the hub is refused before it is queued, and the command or hook says so. A write of almost 4 MiB that does fit is now sent.
  - `ops-enqueue --depends-on OP_ID` makes an operation wait for its parent. A later flush refuses it when the hub does not know that ID.
  - A flush no longer stops when the parent of an operation has left the queue file. Two flushes at once no longer refuse an operation for good when one of them has committed its parent.
  - The engine refuses an empty `depends_on` and applies the rest of the batch.

- **A repeated queued operation returns its first result**
  ([#768](https://github.com/zaxbysauce/zmem/issues/768)). When a renewal is sent again,
  it reports a failed procedure retirement again and does not lose it.

- **`store.py cutover compare` finds more differences** (issue #772).
  - For PostgreSQL it compares column rights, grant options and row policies.
    Server settings can no longer change a digest.
  - A queued operation with an unknown status blocks the cutover. A lost old
    link is reported as an unexpected difference, also when a newer link of the
    same memory is intact.
  - Work after the cut on a contradiction is uncertain work, not a difference
    from before the cut. The same is true for an evidence link in SQLite.
  - The format of a manifest changed, so a manifest from an earlier version is
    refused. Write a new one with `cutover plan --manifest-out`.

- **A secret rescan reaches installed procedures, and large queues get sent**
  ([#772](https://github.com/zaxbysauce/zmem/issues/772)):
  - `rescan-secrets --apply` moves an installed procedure out of use when one of
    its memories was redacted, withdrawn or got new tags. It exits with 6 and
    names the procedure when it cannot do that.
  - It names the new place of each procedure that it moved. The moved copy keeps
    its text, so it can still hold a secret.
  - It names skills from `promote` whose memory is no longer live, and `zmem-*`
    skills that it cannot check. It does not move or delete them.
  - The flush to a hub also splits the queue by size. Only a write that is too
    large alone is refused.
  - `ops-flush --local` sends `depends_on`, and an operation can name an
    operation of an earlier batch.
  - The queue keeps the ID of a known operation as it is. Before, it masked the
    ID as a possible secret, so the hub could not find the operation.
  - A queued operation with a damaged `depends_on` is refused alone. Before, the
    local flush applied it without its dependency.
  - An operation that the hub refuses no longer stops each later flush.

- **`purge` and read-only commands handle three rare cases**
  ([#772](https://github.com/zaxbysauce/zmem/issues/772)):
  - `purge --scrub-backups` prints a WARNING when the only proof that a backup is
    clean can be a copy of the record of the store.
  - If `purge` cannot withdraw an old "clean" record, it leaves the backups as
    they are, so the next run can still search for the text.
  - When `purge` finds leftover text of one ID, another ID that was not searched
    keeps its `partial` mark.
  - On Windows, a command no longer fails at once when another command is just
    removing the `-wal` file of the store. It tries again for a moment.

- **OpenCode loads the ZMem plugin, and memory stays for a whole user turn**
  ([#618](https://github.com/zaxbysauce/zmem/issues/618)). Run `npm ci` in the
  folder `opencode-plugin`, and add that folder to `plugin` in the OpenCode
  configuration. Before, OpenCode refused the module. With a hub, the first
  conversation step of a turn selects memory, and the later steps get the same
  text. Title and compaction requests no longer use it up. `store.py doctor`
  and the OpenCode log show the plugin version and the transport. The limits are
  in `docs/FLEET.md`, "OpenCode memory in a user turn".

- Queued and local writes get stuck less often
  ([#768](https://github.com/zaxbysauce/zmem/issues/768)):
  - `ops-flush --local` handles a queue above 4 MiB. Only a write that is
    too large alone is refused (`operation_too_large`).
  - When the archive of refused writes is full, the error says how to free it.
  - The hub refuses an operation with a damaged ID or namespace (`bad_op`).
  - A write that adds its tags to a similar memory also retires a procedure
    that was built on that memory.

- **`purge` is safer and claims only what it checked.** A locked or damaged
  store, or an unusable schema version, is a one-line refusal (exit 4) instead
  of a traceback. An error after the deletion is exit 6. An unreadable
  deny-list time still blocks its id and gives a warning. Old-version entries
  are no longer grouped into one run. Evidence that only a deleted episode
  summary cites is deleted. A summary that is also a member of its episode is
  no longer deleted with another member, and a retry no longer deletes older
  summary versions that the first run kept. With `--scrub-backups`, every text
  the run knows is searched for in every backup, also in backups without the
  row, and a retry searches the live store with a text that only a backup still
  holds. The store remembers that a backup could not be searched, and a retry
  does not call it clean. Without a text or a record, a backup is "NOT
  verified" (exit 6); the message says if a new backup helps. If a backup could
  not be searched, a retry without a text gives exit 6 for the other backups
  too. If the live store has a record of that purge, delete the backups that are
  named, run the command again, and then make a new backup; without a record,
  this does not change the result. A failed search removes an earlier clean
  record. Purging an
  entity card also removes copies of parts of it. An entity card or a cut
  evidence excerpt no longer hides the words of the purged memory (exit 5). A backup
  that fails its integrity check keeps no record of a clean search. A live
  retry warns when no clean search is on record
  ([#771](https://github.com/zaxbysauce/zmem/issues/771)).

- The hub's `recall` and `recall_preview` take `global_limit` (0 to 50). The
  OpenCode plugin sends it, so an explicit recall through a hub keeps to
  `globalLimit` and fills the free places with project memories. Before, the
  plugin cut a finished answer and could lose a project memory. With an older
  hub the plugin still cuts the answer and gives the count in
  `global_rows_removed`. A
  memory that a belief head replaces in an answer no longer counts as used
  ([#769](https://github.com/zaxbysauce/zmem/issues/769)).

- zmem masks passwords and tokens in more places: in JSON text, directly after
  terminal color codes, and in private keys without an END line. It also knows
  the tokens of GitLab, npm, AWS sessions, Hugging Face, Stripe, Slack apps,
  SendGrid, PyPI, DigitalOcean, Shopify, Google OAuth and Atlassian. Secret
  warnings and the queue keys of mined errors no longer show any of the text.
  In remote mode, a project name that looks like a credential is refused before
  zmem writes a file or calls the hub.
  **What you can notice:** an older memory with one of these shapes is now
  withheld at recall, also a harmless one such as
  `"token": "string, required"`. `get --id` still shows it, and `update` can
  reword it. If your git remote URL holds a password with a raw `@` or `/`, the
  project name can change; README tells you how to move its memories. The write
  tools of Hermes need a zmem checkout of this version or newer
  ([#758](https://github.com/zaxbysauce/zmem/issues/758)).

- The hub `get_memory` tool reads the store once and checks the namespace in
  that same record, and store commands build only the options that they need.
  Hub error messages no longer repeat what a failed or stopped store command
  printed: on a shared hub, such a message of `get_memory`, `supersede`,
  `update` or `invalidate` could show a memory of another project
  ([#623](https://github.com/zaxbysauce/zmem/issues/623)).

- zmem now follows a Claude Code installation that you moved with
  `CLAUDE_CONFIG_DIR`. The host refresh, skill promotion and `mine-history` use
  the moved directory, and `doctor` reports an unreadable plugin registry as
  unreadable. If you already set this variable, `mine-history` no longer reads
  `~/.claude/projects`, and the host refresh needs a registry that lists zmem in
  the moved directory
  ([#649](https://github.com/zaxbysauce/zmem/issues/649)).

- The Hermes lanes of the host canary no longer report a delivery that did not
  happen. Each run seeds its own row with its own tag, and only evidence that
  names this row counts. Before, a rewritten delivery ledger or the row of
  another run was enough
  ([#666](https://github.com/zaxbysauce/zmem/issues/666)).

- Two causes no longer block the queue of offline writes. A write whose ID the
  store cannot hold is refused alone, and the other writes of the batch go
  through. A full journal of expired writes no longer refuses each new write:
  records that expired more than 30 days ago are removed, then the oldest ones
  until the journal fits. `doctor` keeps the count of removed records.
  `ops-enqueue` refuses text that cannot be sent
  ([#765](https://github.com/zaxbysauce/zmem/issues/765),
  [#768](https://github.com/zaxbysauce/zmem/issues/768)).

- A synced state update no longer removes the safety tags of a memory. The
  receiver keeps its own `prompt-injection-risk` and `auto-redacted` tags,
  finds a lost one again in its stored text at the next newer revision, and
  keeps the `zmem:captured:` tags of the sender. `organize` keeps the safety
  tags of a summary too, and a write to a PostgreSQL hub reports the tags that
  did not fit on a neighbour row
  ([#766](https://github.com/zaxbysauce/zmem/issues/766)).

- CI now runs the tests that need the embedding model in a job that has the
  model, and that job fails when one of them is skipped. The cross-encoder test
  model is a real file again; it was a Git LFS pointer, and a skip hid that. The
  Windows test job runs in three parts at the same time
  ([#735](https://github.com/zaxbysauce/zmem/issues/735)).

- `doctor` judges the Codex configuration that Codex uses. It reads the Codex
  home from `CODEX_HOME`, else `~/.codex`, and names it in the report. A project
  path that differs only in case is no longer trusted on Linux and macOS, and
  approvals of a repository with a similar path no longer count. Each `zmem`
  plugin needs approval for the handlers of its own cached manifest
  ([#764](https://github.com/zaxbysauce/zmem/issues/764)).

- `--scorecard-paired` also takes results for tasks outside the replay set.
  Such a file names its set and lists its task IDs. Its counts are reported
  under `external_paired`, apart from `paired`, and do not change a metric. A
  file with an unlisted, repeated or missing ID is refused and the ID is named.
  The README and the claims audit now say that the counterfactual replay has no
  adapter for a real model
  ([#737](https://github.com/zaxbysauce/zmem/issues/737)).

- `mine-history --queue` for the Claude Code source now takes one lock for the
  whole run, so overlapping runs no longer offer a correction
  twice. A second run waits 3 seconds, then offers nothing, says `another run is
  in progress` and gives exit 75. If the lock cannot be used, the exit code is
  2. A repeated `chunk_id` no longer hides corrections, and after a checkpoint
  is removed the whole transcript is offered again
  ([#770](https://github.com/zaxbysauce/zmem/issues/770)).

- Preserve SQLite memory expiry boundaries during consolidation and durable adds.
  When a merge grows the keeper text, mark its embedding for rebuild even if
  the connection cannot load sqlite-vec. Keep eligible merges available after
  an empty contested override, and prevent a failed cluster from immediately
  retrying under a lower-ranked keeper. (#716)

- The Windows doctor UNC-path test fixture now fails closed instead of
  letting an unrecognized share root reach the real `os.stat` (#680).
- `stats` pins its multi-SELECT census read (totals, namespaces, signals,
  embedding coverage, per-revision membership) to one explicit read
  transaction so a concurrent writer cannot produce mixed totals (#609).
- The session identity registry and closeout sidecars are hardened (#608):
  every JSONL append repairs a torn line boundary before writing, the shared
  reader recovers concatenated complete records, a failed registry write is
  recorded on the decision log (or stderr), and a corrupt marker or receipts
  file refuses with the documented rc 2 JSON report instead of a traceback.
- Give dispatched DeepSeek reconnect writes a bounded response window and
  preserve live prefetch after a successful flush ([#647](https://github.com/zaxbysauce/zmem/issues/647)).

### Compatibility

- **Store schema 21**
  ([#738](https://github.com/zaxbysauce/zmem/issues/738)). Update all ZMem clients
  that share a store before the first new client opens it. That client upgrades
  the store, and older clients then refuse it. Make the backup with the older
  version, before the first new client opens the store. To go back, follow the
  steps in [CUTOVER.md](CUTOVER.md).

## [0.176.1](https://github.com/zaxbysauce/zmem/compare/v0.176.0...v0.176.1) (2026-12-29)


### Bug Fixes

* **capture:** keep the correction queue safe and retain from every host ([#717](https://github.com/zaxbysauce/zmem/issues/717), [#718](https://github.com/zaxbysauce/zmem/issues/718), [#719](https://github.com/zaxbysauce/zmem/issues/719)) ([#747](https://github.com/zaxbysauce/zmem/issues/747)) ([64e1c55](https://github.com/zaxbysauce/zmem/commit/64e1c55b4da9798c92e44f9b597e346540f7fbba))
* **doctor,cli:** name the real cause in four operator messages ([#749](https://github.com/zaxbysauce/zmem/issues/749)) ([e2c368a](https://github.com/zaxbysauce/zmem/commit/e2c368ad969fc46d4b561b9a4641846a26c722e0))
* **eval:** report rerank coverage and declaration failures accurately ([#745](https://github.com/zaxbysauce/zmem/issues/745)) ([618fa3c](https://github.com/zaxbysauce/zmem/commit/618fa3c8fec493054a06901206c990500aed77f9))
* **export:** recheck memory eligibility during a training export ([#736](https://github.com/zaxbysauce/zmem/issues/736)) ([#746](https://github.com/zaxbysauce/zmem/issues/746)) ([1314a2a](https://github.com/zaxbysauce/zmem/commit/1314a2ae5ec361ba5cc73f06840d9d072b86662d))
* **fleet:** CI remediation — manifest regeneration, per-op test adaptation, transport envelope fix, rebase onto main ([1d56969](https://github.com/zaxbysauce/zmem/commit/1d56969b820ea384976541181cf75d5832606c67))
* **fleet:** make queued writes visible, bounded, and correct ([#761](https://github.com/zaxbysauce/zmem/issues/761)) ([74b48dc](https://github.com/zaxbysauce/zmem/commit/74b48dc853b40bcd2ad8f7dce6c27fb2ff930e24)) ([69f7aae](https://github.com/zaxbysauce/zmem/commit/69f7aaed37feb2b0890a9b67c755377a2f9b4a7a))
* **fleet:** preserve queue custody and durable loss reporting ([#773](https://github.com/zaxbysauce/zmem/issues/773)) ([efb11df](https://github.com/zaxbysauce/zmem/commit/efb11dfa95c3b5677c312dec0576e4351829a27a))
* **fleet:** publish complete offline snapshots without blocking the prompt ([#714](https://github.com/zaxbysauce/zmem/issues/714), [#715](https://github.com/zaxbysauce/zmem/issues/715)) ([#748](https://github.com/zaxbysauce/zmem/issues/748)) ([fad4965](https://github.com/zaxbysauce/zmem/commit/fad4965ff84ac6f2d56eccd9eb453eb60879b3b7))
* **fleet:** review revisions — per-op denial legs, dir alignment, staged-row flush controls ([44a8a5d](https://github.com/zaxbysauce/zmem/commit/44a8a5d3cf7f39de819f55959fcfe98eb1d1bd4a))
* **memory:** finish semantic previews under concurrent writes ([#763](https://github.com/zaxbysauce/zmem/issues/763)) ([e27f7b0](https://github.com/zaxbysauce/zmem/commit/e27f7b0718e02420c287ad180e51e9df3be8338f))
* **mine:** find every project folder and offer each correction once ([#754](https://github.com/zaxbysauce/zmem/issues/754)) ([5767aee](https://github.com/zaxbysauce/zmem/commit/5767aee348fdf0ff8f2a315e77bced4b9f5718e9))
* **opencode:** explain PostgreSQL hubs, archive answers, search on recall ([#751](https://github.com/zaxbysauce/zmem/issues/751)) ([fd3fece](https://github.com/zaxbysauce/zmem/commit/fd3fecea2566b20e2132b3d0c5adb99c8e12812f))
* **ops:** retire procedures after queued changes and list writes by tag ([#752](https://github.com/zaxbysauce/zmem/issues/752)) ([3ff5f4d](https://github.com/zaxbysauce/zmem/commit/3ff5f4d33eab089d1fbd04cd0183801fe94479bd))
* **purge:** follow moved rows and fail only on real residue ([#756](https://github.com/zaxbysauce/zmem/issues/756)) ([ff81080](https://github.com/zaxbysauce/zmem/commit/ff81080a7b16b494192adb418eb1bb7edf981994))
* **remote:** keep queued writes on a map fault and refuse explicit writes when the capability check reports no `apply_ops` ([#755](https://github.com/zaxbysauce/zmem/issues/755)) ([fdd70cf](https://github.com/zaxbysauce/zmem/commit/fdd70cffb212b5a463cb899bcc2adef08628037e))
* **remote:** store typed corrections and name hub refusals ([#750](https://github.com/zaxbysauce/zmem/issues/750)) ([fee0078](https://github.com/zaxbysauce/zmem/commit/fee0078685b263c07ef43aed5a7737ec28009fbd))
* **store:** renew expired state facts and bound joined tags ([#753](https://github.com/zaxbysauce/zmem/issues/753)) ([3f18ec3](https://github.com/zaxbysauce/zmem/commit/3f18ec38c6520cccf88f26308ad41310b0cc5567))

### Compatibility and operator notes

- OpenCode adapter: a PostgreSQL hub that refuses a prefetch now shows a notice,
  the transcript archive keeps assistant content with secret shapes masked, and
  an explicit `zmem_recall` runs a real hub search (#723, #724, #725). The
  delivery reservation of #723 AC2 is not part of this change.
  Visible changes on Linux and macOS: the default archive folder becomes 0700
  and a session file 0600 at the next write, also when an earlier version made
  them. Files stay as they were until the first write after the upgrade. Other
  accounts (for example a backup or service user) lose access to this folder; a
  program that already had a file open keeps its read access until it closes it.
  The adapter writes no turn, and prints one line on stderr for each turn, when
  the mount ignores the mode change, or when the folder or file is a symlink or
  has another owner. The remedy is to set `ZMEM_OPENCODE_TRANSCRIPTS` to another
  folder; the adapter does not change modes there, so choose a private folder:
  files there follow your umask, and they now hold assistant text and tool
  output. A nested host that inherits this variable while its `ZMEM_DATA` differs
  does not harden the folder; the outer host normally has already made it private.
  On all systems, a `~` at the start of that variable now means the home folder,
  as in `mine-history`. Files that an earlier version wrote to a folder named `~`
  are not moved.
  An explicit `zmem_recall` on a hub applies a set `global_limit` to the answer
  and reports removed rows as `global_rows_removed`. In a search of all
  namespaces (`*`) it then reads up to 48 rows on the hub, which counts them as
  used. `limit: 0` returns an empty
  answer with the reason `zero-limit` on a hub; with a local store it stops only
  the project rows.

- `purge` can now remove a row that was moved to another namespace, together
  with its superseded versions there: use the new flag
  `--allow-cross-namespace`. Without it, purge names the rows of other
  namespaces that it would delete, deletes nothing, changes no backup, and
  returns 4. An imported row can name an unrelated superseded row as its older
  version. Purge also refuses now, without the flag, if it would change another
  namespace than that of the purged row in one of these ways: delete an episode
  summary, delete the evidence of an episode, or remove merged text from a kept
  row. The same applies if a backup has another row with the id, in another
  namespace. `--json` gives the `kind` of each row. The rows are checked again in
  the transaction that deletes them. (#710)
- The id of evidence that `purge` deleted no longer blocks the import of a
  memory with the same id, and a second run no longer treats it as a purged
  memory. For this, `purged_at` in the deny-list now also says what the id was,
  and for a memory it has a hash of its namespace. A second run over a backup
  needs `--allow-cross-namespace` if the backup holds the row in another
  namespace than the store had, for example after a rename. Entries from older
  versions do not say what the id was: a second run can then ask for the flag
  too before it changes a backup. (#710)
- `purge` no longer fails because a word of the purged text is part of the
  store's own schema text (the SQL with its comments, or a fixed key), if no
  cell holds that word. It emits a generic schema warning without showing the
  matched word. It can also warn about tokens in rows kept by design. A whole
  word in a retained row can suppress the corresponding token search without
  excluding a match of the complete purged text. The verifier can also detect
  residue inside longer words, long rows, JSON, and punctuated single-word
  text. After deletion, cleanup continues after a failure. Each recorded
  failure is reported, and the first determines the exit code. Live-database
  residue is a code-5 failure. Its diagnostic caps the location list and gives
  one matched needle's length and hash prefix. If a previously discovered snapshot
  disappears during `--scrub-backups`, purge names it in the backup scrub failure.
  Move-back advice depends on a directory listing check for the exact names
  of the snapshot, its WAL, and its rollback journal. Previously, purge put
  an empty file in its place and could call it clean. A failure to scrub that
  missing snapshot
  or to retire an installed procedure is a code-6 failure. Purge warns about
  edited procedures it keeps. The recovery instructions say to keep the IDs
  in the deny-list. (#711)

- A damaged or unreadable correction queue is no longer treated as empty and
  overwritten, DeepSeek auto-retain now receives the turn's records, and
  reviewed auto-retain candidates are not queued again, unless the record of
  reviewed candidates is damaged (#717, #718, #719).
  Visible changes: a repeated-error candidate has a stable id, and any candidate
  cleared before the upgrade can return once (one still queued then can appear
  twice); `queue-list` reports a damaged or
  unreadable queue; `queue-clear --all` deletes a damaged queue and its kept
  copies, but refuses (exit 2) one that cannot be read, and names the copies
  that it already deleted when it stops part way; an unexpected `queue-clear`
  failure now exits 2; Codex messages without an id are
  now read (auto-retain found nothing in real Codex rollouts before).
  When the project is unknown, auto-retain queues nothing (the Hermes provider
  still files to its `user:global` default).

- A training export rechecks the eligibility of selected memories, including
  `untrusted_web` and expiration, and binds the snapshot name to that eligibility.
  The export stops if its final check detects a change in eligibility. That
  expiry check uses the time sampled before publishing the files.
  A name an earlier version bound is refused if a memory in any capture
  in its scope is now ineligible. Export again with a new `--snapshot-id`. (#736)

- An offline fleet refresh publishes the SQLite snapshot with an atomic file
  replace. It replaces the metadata sidecar separately. The offline reader
  uses the metadata embedded in the snapshot when build IDs differ (#714).
  A separate worker refreshes the snapshot with a 120-second hub fetch deadline.
  A hub timeout reports `time-limit`. Disk or database failures report
  `storage-error`. `doctor --fleet` shows the last failure. If a worker stops
  with its `unfinished` marker in place, that marker counts as a failure
  when it is older than the 300-second worker limit (#715).

- In remote mode, typed corrections can now reach a shared hub that supports
  `apply_ops` without closeout review; the hub previously refused these entries.
  `ZMEM_CAPTURE=0` or `ZMEM_CAPTURE_MODE=off` stops new correction enqueues.
  Already queued `lesson` entries can still be delivered. Older-format
  corrections can be converted for delivery when capture is enabled and
  their namespace is unmasked. `ZMEM_CAPTURE=0` or `ZMEM_REFLECT=0` disables
  failure reporting at Stop. Setting only `ZMEM_CAPTURE_MODE=off` leaves Stop
  failure reporting enabled.
  During a flush, disabling capture skips legacy conversion and sends those
  entries in their original format.
  Project names arrive unchanged, and a name that looks like a credential is refused with a message.
  In remote mode auto-retain, the Hermes correction capture and the failure
  reports at Stop refuse such a name too (`namespace_secret_like`; for the reports
  only `broker-log.jsonl` shows it), and a Hermes checkpoint that must be saved
  then raises. An entry with such a name in the queue of an older client is refused
  before it is sent.
  The training capture refuses it too, the local copy that the correction hook keeps
  when the queue for the hub fails never holds it, and the namespace cache no longer
  records it. Such a name is found in upper and in lower case. A plain hex or
  base64 run counts only directly after a label (`token/<run>`).
  Update the Hermes plugin and the zmem checkout in any order: an older `store.py`
  captures as before, but does not refuse such a name in MCP mode.
  The Stop evidence redactor uses pattern checks on tool and error text.
  When it detects an absolute path, it replaces that whole field with
  `[REDACTED_PATH]`. A rejected
  token is reported as `authorization_denied`, and Hermes remote mode from the
  config file no longer writes local evidence. (#698, #699, #700, #701)

- An expired state fact that is added again with a live expiry is renewed, also
  through `apply-ops`; an expiry that is not applied gives a JSON warning.
  `store.py renew` keeps a true state fact alive, with its usage counters and its
  open contradictions, or a `contradiction_not_carried` warning when the other
  memory moved to another namespace. `doctor.py --expiring`
  without a value lists the candidates. Tags of one row stay within 4,096
  characters: safety markers stay first, then the tags of the kept row, then the
  new ones. Import trims a larger row in its stored, usually alphabetical, order;
  `import-store.py` does so only for a row that it changes, copies any other row as
  it is, and keeps the embedding when only the tags change.
  `ingest-jsonl` of an own export carries such a renewal to a store where the same
  row has expired, and no longer refuses a deadline that has passed.
  `apply-ops` receipts name dropped tags or an expiry that was not applied in
  `warning_codes`, and `tokens_used` counts the rendered text (#720, #721, #722).

- `mine-history` now finds project folders for paths with a dot, underscore
  or space (#728). For the Claude Code source, runs one after the other offer
  every correction once across `--limit`, a full queue and half-written lines,
  and count error patterns across runs (#729). When runs overlap, an item can
  be offered more than once, also by a later run, and an error count can be too
  high or too low. A checkpoint that cannot be read skips its transcript, with
  exit code 2. Like `retain`, `mine-history` reports `files_seen`,
  `turns_parsed` and `lines_skipped`, with a warning when nothing could be read
  (#730).

- A queued `update`, `supersede` or `invalidate` now retires installed
  procedures built on the changed memory in the same batch, and reports
  `procedure_retirement_error` on the receipt when it cannot (#726). A queued
  `add` or `capture` that folds into such a memory reports it too. After a lost
  response, an authorized resend can retry retirement. A replay of a
  same-text state renewal can retry without reporting a retirement failure
  on its receipt. The new
  read-only `writes-by-tag` command lists the memories that carry a tag and were
  created since a time (#727).

- Four operator messages now name the real cause (#731, #732, #733, #734). An
  `add`, `update`, `ingest-jsonl`, `entity-card` and `episode-close --summary`
  that cannot use the embedding lease folder exit 77 with
  `embedding_lease_denied` and the folder, not 75 with "retry". `doctor` warns
  when capture receipts without a timestamp reach 80% of their limit, and it
  counts the receipts that queued captures reserve. The `untrusted-hook` check
  reads the per-handler approvals that Codex really writes, reports disabled
  hooks, requires an approval for each installed `zmem` plugin that the user
  configuration does not disable by name, and no longer accepts the approval of
  another repository. `rekey` closes its lock file after a fatal lock error.

- A hub whose token map file cannot be read no longer makes clients lose queued
  writes. The op engine refuses the whole batch with the retryable reason
  `principal_map_unavailable`, and the client keeps every op pending until the
  queue age limit (7 days by default). A later enqueue moves older pending ops
  to the expired journal, which `doctor --fleet` reports. The hub gives the same
  answer instead of a final `namespace_not_allowed` receipt while the file is
  not the map that it has loaded, and logs the kind of fault at most once per
  minute. A map that is rewritten while the hub starts is now loaded at the next
  check. `~` in `ZMEM_MCP_TOKENS_FILE` now works for the engine too, and the
  engine rejects `add` and `capture` of a revoked principal (#712). A missing or
  damaged map validator (`fleet/principal_map.py`) gives the same retryable
  refusal; the hub logs it at startup and `doctor` reports that the map cannot
  be checked. In remote mode,
  the CLI and `ops-enqueue` refuse a write with exit 2 when a fresh or cached
  capability answer reports that the hub lacks `apply_ops`. Without a valid
  cached answer, a write to an unreachable hub still queues. A positive answer
  is cached for up to one hour, so explicit writes can still queue during that
  window after a hub switches to PostgreSQL (#713).

- Automatic capture hooks still queue without checking for `apply_ops`. On a
  PostgreSQL hub, these captures cannot flush and can expire in the queue.
  Check `doctor --fleet` for pending or expired operations. Explicit CLI
  writes and `ops-enqueue` follow the refusal rules above. (#755)

- After upgrading (#761, #773), custom stores use a separate queue directory.
  Run `doctor --fleet --format json` to list discovered earlier or shared
  queue paths and check the active queue for pending, refused, expired, or
  unreadable evidence. Doctor reports journal read errors. It can skip
  malformed journal rows, so the totals can omit those records. An earlier
  directory may also serve a sibling default store. Back it up and quiesce
  writers before inspecting it. The refusal archive retains metadata only; the expiry
  journal retains queued operation data. A full refusal archive blocks
  pruning. See the [fleet queue recovery guide](https://github.com/zaxbysauce/zmem/blob/efb11dfa95c3b5677c312dec0576e4351829a27a/docs/FLEET.md#t-09-delivery-durable-typed-operation-queue-issue-288).

## [0.176.0](https://github.com/zaxbysauce/zmem/compare/v0.175.0...v0.176.0) (2026-12-25)


### Features

* **recall,fts:** add bounded FTS maintenance and opt-in narrow recall ([#696](https://github.com/zaxbysauce/zmem/issues/696)) ([9475267](https://github.com/zaxbysauce/zmem/commit/9475267c775e8fa0ceab2e9edc97f93fd784a540))
  Set `ZMEM_RECALL_NARROW=1` to use the narrow scoped reader with batched
  embedding reads and request-scoped decode reuse. Recall uses the wide
  reader by default. `store.py fts-maintenance --preview|--confirm|--status --json`
  provides read-only inspection and resumable, page-budgeted merge slices.


### Bug Fixes

* **adapters:** honor read and replacement contracts ([#744](https://github.com/zaxbysauce/zmem/pull/744)).
  DeepSeek supersede with replacement text now stores a successor. Older queued
  raw supersede operations that include content are rejected with `bad_op`,
  leaving the target memory live (#707).

* **canary:** close swarm-pr-feedback findings on PR [#693](https://github.com/zaxbysauce/zmem/issues/693) ([75f7c48](https://github.com/zaxbysauce/zmem/commit/75f7c48206f8a77975acea7c149c56fca0f7e638))
* **canary:** report default scratch cleanup outcomes ([76b4bc5](https://github.com/zaxbysauce/zmem/commit/76b4bc53c554a2490d923c8ba83ae7bebced70d6))
  Lane artifacts include a path-free note when cleanup fails.
  `--fail-on-scratch-leftover` opts standard and compact self-tests into
  a nonzero status for that failure (issue #665).
* **deepseek:** flush queued writes after reconnect ([#695](https://github.com/zaxbysauce/zmem/issues/695)) ([f0bb671](https://github.com/zaxbysauce/zmem/commit/f0bb671bd81af426cf13852c4492b1a34220fab2))
* **recall:** rerank verified knowledge pointers by summary ([#742](https://github.com/zaxbysauce/zmem/issues/742)) ([a907591](https://github.com/zaxbysauce/zmem/commit/a907591fd4f909401dfab31732295d359b77b9ca))
* **store:** preserve durable memory across expiry folds ([#743](https://github.com/zaxbysauce/zmem/issues/743)) ([6ae6d1c](https://github.com/zaxbysauce/zmem/commit/6ae6d1c434fff08430828aaba0065006f1692872))
* **store:** preserve expiry boundaries on memory merges ([#739](https://github.com/zaxbysauce/zmem/issues/739)) ([4df88e1](https://github.com/zaxbysauce/zmem/commit/4df88e125edf157a814c444ff661e3e4fab7c776))

## [0.175.0](https://github.com/zaxbysauce/zmem/compare/v0.174.1...v0.175.0) (2026-12-20)


### Features

* **capture:** durably queue interrupted local writes ([#578](https://github.com/zaxbysauce/zmem/issues/578)) ([9288a48](https://github.com/zaxbysauce/zmem/commit/9288a480466e0445507433c2de522c80a239f40a))
* **capture:** replay local backlog during maintenance ([#580](https://github.com/zaxbysauce/zmem/issues/580)) ([2072a89](https://github.com/zaxbysauce/zmem/commit/2072a8925fede0abb262401afd6c540ce12055ee))
* **closeout:** the closeout is a fail-closed gate — step receipts, refusing ack, Stop-hook tripwire ([#496](https://github.com/zaxbysauce/zmem/issues/496)) ([8e852e8](https://github.com/zaxbysauce/zmem/commit/8e852e8181486c64e5a11cf600731b041bf9c625))
* **embeddings:** add versioned managed inference providers ([#577](https://github.com/zaxbysauce/zmem/issues/577)) ([8000e97](https://github.com/zaxbysauce/zmem/commit/8000e97ee72ee5ddd8da3fbfa5167a9375277be8))
* **embeddings:** allow f32 reranker precision on managed GPU backends ([#585](https://github.com/zaxbysauce/zmem/issues/585)) ([7e18cff](https://github.com/zaxbysauce/zmem/commit/7e18cff667558a8c833d425103ae0624f61f341f))
* **embeddings:** bounded ONNX resource policy + phase-cost measurement mode (issue [#473](https://github.com/zaxbysauce/zmem/issues/473)) ([f872328](https://github.com/zaxbysauce/zmem/commit/f872328267db4bca8497b2a8cc18e9b1735da694))
* **embeddings:** supervise the local worker lifecycle ([#582](https://github.com/zaxbysauce/zmem/issues/582)) ([603420e](https://github.com/zaxbysauce/zmem/commit/603420eb93801ec7b8a980504f63af6020e0cc16))
* **embeddings:** surface the managed model space to consumers ([#558](https://github.com/zaxbysauce/zmem/issues/558)) ([#600](https://github.com/zaxbysauce/zmem/issues/600)) ([8db5260](https://github.com/zaxbysauce/zmem/commit/8db5260a5841459a336d67ba3dc8609d5c605e02))
* **eval:** add versioned evidence scorecards ([#658](https://github.com/zaxbysauce/zmem/issues/658)) ([87a9b1d](https://github.com/zaxbysauce/zmem/commit/87a9b1d95b664766937763162bdec3000adb2f39))
* **eval:** counterfactual A/B replay evaluator (issue [#157](https://github.com/zaxbysauce/zmem/issues/157), release 0.56.0) ([160319b](https://github.com/zaxbysauce/zmem/commit/160319bd6257e226010819adfaad182115fb17b4))
* **eval:** nightly-curator evaluation harness, shadow prototype, and frozen decision-report evidence (issue [#377](https://github.com/zaxbysauce/zmem/issues/377)) ([0d9bd0c](https://github.com/zaxbysauce/zmem/commit/0d9bd0c7fde522b091b6de8b88ab3a553f08a92b))
* **eval:** score official LoCoMo evidence separately from answers ([#516](https://github.com/zaxbysauce/zmem/issues/516)) ([#562](https://github.com/zaxbysauce/zmem/issues/562)) ([f7eb32a](https://github.com/zaxbysauce/zmem/commit/f7eb32a99dae799aa3130d0a28c97800f5305254))
* **evidence:** add memory/evidence associations ([#240](https://github.com/zaxbysauce/zmem/issues/240)) ([a4b4c2b](https://github.com/zaxbysauce/zmem/commit/a4b4c2be43c791ebaebae8fd2c8b3b1625c63ca1))
* **fleet:** add PostgreSQL passive authority and scoped MCP capture ([#599](https://github.com/zaxbysauce/zmem/issues/599)) ([882859c](https://github.com/zaxbysauce/zmem/commit/882859c30d4d6bc50f06658daa1aa4aa1b51f301)), closes [#557](https://github.com/zaxbysauce/zmem/issues/557)
* **fleet:** expose operation capabilities and delivery outcomes ([#639](https://github.com/zaxbysauce/zmem/issues/639)) ([0001e7a](https://github.com/zaxbysauce/zmem/commit/0001e7a41adf9d7852aef43789599669eb03e3f7)), closes [#613](https://github.com/zaxbysauce/zmem/issues/613) [#615](https://github.com/zaxbysauce/zmem/issues/615) [#614](https://github.com/zaxbysauce/zmem/issues/614)
* **fleet:** resolve uncertain PostgreSQL captures ([#655](https://github.com/zaxbysauce/zmem/issues/655)) ([0ae37a3](https://github.com/zaxbysauce/zmem/commit/0ae37a351c73d55bb56004e84444f0aae458504b)), closes [#616](https://github.com/zaxbysauce/zmem/issues/616)
* **hermes:** background prefetch cache, recall_status, session-switch invalidation (issue [#162](https://github.com/zaxbysauce/zmem/issues/162), release 0.87.0) ([#298](https://github.com/zaxbysauce/zmem/issues/298)) ([3d2a576](https://github.com/zaxbysauce/zmem/commit/3d2a57602658529ffb766949c899416d973f43fe))
* **hermes:** on_delegation evidence producer with flagged evidence write CLI (issue [#164](https://github.com/zaxbysauce/zmem/issues/164), release 0.91.0) ([#302](https://github.com/zaxbysauce/zmem/issues/302)) ([be4b317](https://github.com/zaxbysauce/zmem/commit/be4b3175f982438fe971c8626b6cf7c3b7a0c2e3))
* **hermes:** provider configuration contract - schema, save_config, namespace derivation, auto_retain (0.86.0) ([#296](https://github.com/zaxbysauce/zmem/issues/296)) ([a098a02](https://github.com/zaxbysauce/zmem/commit/a098a0222d6c7b87ab5baee63862ff0dd25171c0))
* **hermes:** provider transport abstraction with configuration-only availability (issue [#160](https://github.com/zaxbysauce/zmem/issues/160)) ([aec31da](https://github.com/zaxbysauce/zmem/commit/aec31da4924024f9be20ff23af4decd79eb271fb))
* **hermes:** provider-registered post_tool_call, pre_llm_call and pre_verify hooks in provider mode (issue [#163](https://github.com/zaxbysauce/zmem/issues/163), release 0.90.0) ([#300](https://github.com/zaxbysauce/zmem/issues/300)) ([7f8600f](https://github.com/zaxbysauce/zmem/commit/7f8600ff9e1335104dd668820f29ec462b38f980))
* **inference:** add Windows DirectML for managed providers ([#675](https://github.com/zaxbysauce/zmem/issues/675)) ([cf67b90](https://github.com/zaxbysauce/zmem/commit/cf67b9090025a8b2650281f2fdcbd4e7dd80224f))
* **knowledge:** knowledge routing policy, release 0.158.0 ([#466](https://github.com/zaxbysauce/zmem/issues/466)) ([6b5c6a5](https://github.com/zaxbysauce/zmem/commit/6b5c6a52600384b350b12158a78570193745b725))
* **knowledge:** opt-in verified external note storage, release 0.157.0 ([#465](https://github.com/zaxbysauce/zmem/issues/465)) ([7968e32](https://github.com/zaxbysauce/zmem/commit/7968e3213c4471f84dfd77ab38bb52768ff81ada))
* **knowledge:** retry recovery contract, launcher deadline law, bounded plugin state, target descriptions (issues [#480](https://github.com/zaxbysauce/zmem/issues/480) [#481](https://github.com/zaxbysauce/zmem/issues/481) [#482](https://github.com/zaxbysauce/zmem/issues/482), release 0.161.0) ([#488](https://github.com/zaxbysauce/zmem/issues/488)) ([900f5fc](https://github.com/zaxbysauce/zmem/commit/900f5fc89c2b538c412917a7cc2c17921846235c))
* **memory:** add a scoped PostgreSQL embedding census ([#660](https://github.com/zaxbysauce/zmem/issues/660)) ([51e1dd6](https://github.com/zaxbysauce/zmem/commit/51e1dd627b30297997ab3991cf96f9f185aaaf54))
* **memory:** add bounded evidence preview pages ([#620](https://github.com/zaxbysauce/zmem/issues/620)) ([#640](https://github.com/zaxbysauce/zmem/issues/640)) ([ca8654d](https://github.com/zaxbysauce/zmem/commit/ca8654d37d57b773c062b691321783ebdaf635de))
* **memory:** add convention-drift read surface for queued corrections (issue [#261](https://github.com/zaxbysauce/zmem/issues/261), release 0.87.0) ([#297](https://github.com/zaxbysauce/zmem/issues/297)) ([afeb014](https://github.com/zaxbysauce/zmem/commit/afeb014ad80b8de24dc8da203c5cc3f1ce053c3c))
* **memory:** add grounded curated pages ([59d8804](https://github.com/zaxbysauce/zmem/commit/59d8804f9c8d1d3b9534345c5c37e9480529a86a))
* **memory:** add queue-add closeout-note subcommand (issue [#260](https://github.com/zaxbysauce/zmem/issues/260), release 0.85.0) ([#295](https://github.com/zaxbysauce/zmem/issues/295)) ([91996f2](https://github.com/zaxbysauce/zmem/commit/91996f29a3e1fcb4a489b37edca5290a810f7772))
* **memory:** add rescan-secrets and Hindsight JSONL import (issue [#181](https://github.com/zaxbysauce/zmem/issues/181), release 0.89.0) ([#299](https://github.com/zaxbysauce/zmem/issues/299)) ([cb82ecf](https://github.com/zaxbysauce/zmem/commit/cb82ecf21a6a45a192396479b5d2d61bec9489ae))
* **memory:** add revision-checked correction ([#643](https://github.com/zaxbysauce/zmem/issues/643)) ([0946ded](https://github.com/zaxbysauce/zmem/commit/0946ded667a6e95c22d851558702e189bb2c423c))
* **memory:** add the structured reembed --check --json census ([#609](https://github.com/zaxbysauce/zmem/issues/609)) ([#684](https://github.com/zaxbysauce/zmem/issues/684)) ([ec7f6db](https://github.com/zaxbysauce/zmem/commit/ec7f6db596ccdfcac4bd3df2c4bc666c7fd59585))
* **memory:** add verified source provenance inspection ([54bb451](https://github.com/zaxbysauce/zmem/commit/54bb45123e07510a7f60a1db298686b15801c190))
* **memory:** authenticated hello handshake — protocol, schema, policy and embedding-profile negotiation (issue [#285](https://github.com/zaxbysauce/zmem/issues/285), release 0.112.0) ([#387](https://github.com/zaxbysauce/zmem/issues/387)) ([44642f8](https://github.com/zaxbysauce/zmem/commit/44642f87c2c26d6b9a12d85847e5bd972c984e4b))
* **memory:** authorization-aware selection policy for local and MCP passive recall (issue [#283](https://github.com/zaxbysauce/zmem/issues/283), release 0.108.0) ([#384](https://github.com/zaxbysauce/zmem/issues/384)) ([37f5bb2](https://github.com/zaxbysauce/zmem/commit/37f5bb267ce2d3e178e6f4b3f434bbb87a8bb748))
* **memory:** bounded ONNX resource policy + phase-cost measurement + correctness-preserving recall reuse (issues [#473](https://github.com/zaxbysauce/zmem/issues/473) [#474](https://github.com/zaxbysauce/zmem/issues/474), release 0.162.0) ([cd5bb20](https://github.com/zaxbysauce/zmem/commit/cd5bb209b55df00e262d41b31d3155e51c1cd7d4))
* **memory:** capture-recall quality loop — pretool repo-state hazard ranking, write-time capture guards, ops-token preservation, tasktext lifecycle, harvest gate (issues [#397](https://github.com/zaxbysauce/zmem/issues/397) [#398](https://github.com/zaxbysauce/zmem/issues/398) [#314](https://github.com/zaxbysauce/zmem/issues/314) [#246](https://github.com/zaxbysauce/zmem/issues/246) [#336](https://github.com/zaxbysauce/zmem/issues/336) [#247](https://github.com/zaxbysauce/zmem/issues/247), release 0.123.0) ([2913fbc](https://github.com/zaxbysauce/zmem/commit/2913fbc9d37e28eadc0881f6367066ebc9822511))
* **memory:** declared offline mode — revisioned, expiring, revocable broker snapshot (issue [#290](https://github.com/zaxbysauce/zmem/issues/290), Workstream T PR 11, release 0.122.0) ([#404](https://github.com/zaxbysauce/zmem/issues/404)) ([ea68423](https://github.com/zaxbysauce/zmem/commit/ea68423b8056cc01045b6c7297ae4924eaa83661))
* **memory:** delivery reservations, principal-keyed ledger, admit-once records (issue [#284](https://github.com/zaxbysauce/zmem/issues/284) + [#362](https://github.com/zaxbysauce/zmem/issues/362), release 0.109.0) ([#386](https://github.com/zaxbysauce/zmem/issues/386)) ([6dae7fb](https://github.com/zaxbysauce/zmem/commit/6dae7fb4e5cf03402a33bb5bb9932b3cad76a8dc))
* **memory:** describe opt-in add outcomes ([#641](https://github.com/zaxbysauce/zmem/issues/641)) ([bc28791](https://github.com/zaxbysauce/zmem/commit/bc28791e7b742428ff85a332c026e17e68b50e81)), closes [#611](https://github.com/zaxbysauce/zmem/issues/611)
* **memory:** deterministic entity classifiers, reclassify-entities and per-kind entity-lane weights (issue [#176](https://github.com/zaxbysauce/zmem/issues/176), release 0.102.0) ([#365](https://github.com/zaxbysauce/zmem/issues/365)) ([a3e7517](https://github.com/zaxbysauce/zmem/commit/a3e751783e30d43af9fea9b4af30a8189fc1d254))
* **memory:** durable typed operation queue — op ids, receipts, canonical-id mapping, read-your-writes (issue [#288](https://github.com/zaxbysauce/zmem/issues/288), release 0.117.0) ([#394](https://github.com/zaxbysauce/zmem/issues/394)) ([719d043](https://github.com/zaxbysauce/zmem/commit/719d043e6b4e749c1b9a54b9fcc922df739a5be3))
* **memory:** enable the ONNX cross-encoder rerank by default (user-directed, rides issue [#126](https://github.com/zaxbysauce/zmem/issues/126)'s release) ([b169f68](https://github.com/zaxbysauce/zmem/commit/b169f688fa8c7d14f346c9b0a88a3f0e5a914225))
* **memory:** entity cards — the entity_card type, build/refresh, cadence sweep and same-fence suppression (issue [#179](https://github.com/zaxbysauce/zmem/issues/179), release 0.107.0) ([#385](https://github.com/zaxbysauce/zmem/issues/385)) ([40c6621](https://github.com/zaxbysauce/zmem/commit/40c66215fbc50cc2e5cfb827c4f8b78562f65373))
* **memory:** evidence-gated automatic retention behind auto_retain — extractor and all-host wiring (issue [#177](https://github.com/zaxbysauce/zmem/issues/177), release 0.105.0) ([928c18b](https://github.com/zaxbysauce/zmem/commit/928c18bf3015cda39c8eddecfea6f3839bbc7a93))
* **memory:** evidence-gated automatic retention behind auto_retain (issue [#177](https://github.com/zaxbysauce/zmem/issues/177), release 0.110.0) ([b0aa6b9](https://github.com/zaxbysauce/zmem/commit/b0aa6b90262e9e660c47b4f7cd18c034939e4236))
* **memory:** explain recall support and evidence ([#619](https://github.com/zaxbysauce/zmem/issues/619)) ([#667](https://github.com/zaxbysauce/zmem/issues/667)) ([4964195](https://github.com/zaxbysauce/zmem/commit/49641958f4240466ba7d4472c75b9b7a134abf49))
* **memory:** explicit namespace rekey and read-only reembed checks ([4d5d01e](https://github.com/zaxbysauce/zmem/commit/4d5d01ed0ac866f577290f013399cb7cba40e20f))
* **memory:** fleet operations — tailscale-serve hub install, per-machine principals, Litestream, doctor --fleet, peer-exchange migration (issue [#291](https://github.com/zaxbysauce/zmem/issues/291), Workstream T PR 12, release 0.123.0) ([aeec541](https://github.com/zaxbysauce/zmem/commit/aeec541c8fa7db86389ad267bbcb74c8f8eae486))
* **memory:** governed dataset export, Hub publish, and revision-pinned import (issue [#134](https://github.com/zaxbysauce/zmem/issues/134), release 0.59.0) ([c4db9d6](https://github.com/zaxbysauce/zmem/commit/c4db9d6d22c5763340ddbb0cecedc85e5eeec034))
* **memory:** governed dataset export, Hub publish, and revision-pinned import (issue [#134](https://github.com/zaxbysauce/zmem/issues/134), release 0.59.0) ([0a5ecb1](https://github.com/zaxbysauce/zmem/commit/0a5ecb1b950d11ba63af8c3929a2adbea80d5865))
* **memory:** integrate source provenance with curated pages ([393c044](https://github.com/zaxbysauce/zmem/commit/393c044663a2b29fd09f574da2eaa8653d54be5e))
* **memory:** issue [#125](https://github.com/zaxbysauce/zmem/issues/125) - opt-in local ONNX cross-encoder rerank (mini-pair-scorer profile, 250ms budget, passive shadow seam) - release 0.60.0 ([228b91e](https://github.com/zaxbysauce/zmem/commit/228b91e00fa0510d5dded46839ac7c0305828b29))
* **memory:** issue [#125](https://github.com/zaxbysauce/zmem/issues/125) - opt-in local ONNX cross-encoder rerank (mini-pair-scorer profile, 250ms budget, passive shadow seam), release 0.60.0 ([37f0d22](https://github.com/zaxbysauce/zmem/commit/37f0d229df4098af022cf16aeffe2d6f164cc6e0))
* **memory:** issue [#126](https://github.com/zaxbysauce/zmem/issues/126) - per-moment type preferences in recall ranking ([44d3c6b](https://github.com/zaxbysauce/zmem/commit/44d3c6ba801b660896ec12b536c800049fa443a1))
* **memory:** issue [#126](https://github.com/zaxbysauce/zmem/issues/126) - per-moment type preferences in recall ranking + cross-encoder default-on (0.61.0) ([dbd938d](https://github.com/zaxbysauce/zmem/commit/dbd938d78f63040f101ac1930bb16072f314df54))
* **memory:** live-expiry runtime — passive gate, expired reason, [EXPIRED] markers, doctor, classify-state (issues [#174](https://github.com/zaxbysauce/zmem/issues/174) and [#327](https://github.com/zaxbysauce/zmem/issues/327), release 0.99.0) ([#341](https://github.com/zaxbysauce/zmem/issues/341)) ([4de3265](https://github.com/zaxbysauce/zmem/commit/4de3265556fc4aa689de2b3abac0f85fa50e46ce))
* **memory:** native DeepSeek Harness adapter (T-13/T-14) — broker-backed first-pre-step delivery with post-admission ack, zmem_* tools on the typed op queue, redacted deduped capture, versioned export mining, offline snapshots, fleet doctor; matrix authorization input + schema + ops replay idempotency; deepseek capture/kill-switch parity and installed-layout fixes (closes [#374](https://github.com/zaxbysauce/zmem/issues/374), closes [#375](https://github.com/zaxbysauce/zmem/issues/375), closes [#363](https://github.com/zaxbysauce/zmem/issues/363); collated with [#406](https://github.com/zaxbysauce/zmem/issues/406) delivered by PR [#408](https://github.com/zaxbysauce/zmem/issues/408), release 0.127.0) ([#409](https://github.com/zaxbysauce/zmem/issues/409)) ([2b0beb0](https://github.com/zaxbysauce/zmem/commit/2b0beb07d18db9f65ba242e2b7e9471cd907c8b1))
* **memory:** observational operation feedback — populate applied/violated counters (issue [#124](https://github.com/zaxbysauce/zmem/issues/124), release 0.58.0) ([9b1b13e](https://github.com/zaxbysauce/zmem/commit/9b1b13e1352a0b4ea186a95e1382851d2103bf4a))
* **memory:** observational operation feedback populates applied/violated counters (issue [#124](https://github.com/zaxbysauce/zmem/issues/124), release 0.58.0) ([787ff93](https://github.com/zaxbysauce/zmem/commit/787ff938dfab144a410cd49c9412c5a1453abcfe))
* **memory:** one capture policy for every importer, credential shapes, quarantine (issue [#180](https://github.com/zaxbysauce/zmem/issues/180), release 0.75.0) ([525f5ef](https://github.com/zaxbysauce/zmem/commit/525f5ef130fd8c13c90e57c4fbf0cddde88ca302))
* **memory:** one capture policy for every importer, credential shapes, quarantine (issue [#180](https://github.com/zaxbysauce/zmem/issues/180), release 0.76.0) ([3b4b27c](https://github.com/zaxbysauce/zmem/commit/3b4b27c8cc68b7cd368ec5d936110f2d8e0a2f63))
* **memory:** per-machine broker — remote passive memory for Claude Code, Codex and ZCode (issue [#287](https://github.com/zaxbysauce/zmem/issues/287), release 0.116.0) ([#391](https://github.com/zaxbysauce/zmem/issues/391)) ([99d5a4f](https://github.com/zaxbysauce/zmem/commit/99d5a4f22af9a8df6818b9c851118f0101318214))
* **memory:** propagate caller deadlines through the hub; split read/write concurrency pools (issue [#286](https://github.com/zaxbysauce/zmem/issues/286), release 0.113.0) ([#388](https://github.com/zaxbysauce/zmem/issues/388)) ([88bd345](https://github.com/zaxbysauce/zmem/commit/88bd345a5a3589fb2ef2f94838fe86251b643f62))
* **memory:** read-time credential withhold on the passive injection lane (issue [#256](https://github.com/zaxbysauce/zmem/issues/256), release 0.72.0) ([0a098d1](https://github.com/zaxbysauce/zmem/commit/0a098d1f11ed4c2dd4e7805482669742737ad775))
* **memory:** read-time credential withhold on the passive injection lane (issue [#256](https://github.com/zaxbysauce/zmem/issues/256), release 0.72.0) ([1473475](https://github.com/zaxbysauce/zmem/commit/1473475d5dbd6ae6d179ce64f42ca91c2250cecf))
* **memory:** request-scoped principals — per-machine token map, revocation and server-derived attribution (issue [#281](https://github.com/zaxbysauce/zmem/issues/281), release 0.103.0) ([#372](https://github.com/zaxbysauce/zmem/issues/372)) ([0b0ef02](https://github.com/zaxbysauce/zmem/commit/0b0ef02e100122282938930a1f8351e4dd59e378))
* **memory:** route the CLI and every explicit memory tool through the broker backend — no split-brain stores (issue [#289](https://github.com/zaxbysauce/zmem/issues/289), Workstream T PR 10, release 0.121.0) ([#400](https://github.com/zaxbysauce/zmem/issues/400)) ([05c1bfa](https://github.com/zaxbysauce/zmem/commit/05c1bfa84ba2e4bc47b22e49ecf8348e2be05aac))
* **memory:** schema 15 state type + memory_expiry side table (issue [#173](https://github.com/zaxbysauce/zmem/issues/173), release 0.96.0) ([#319](https://github.com/zaxbysauce/zmem/issues/319)) ([80581f7](https://github.com/zaxbysauce/zmem/commit/80581f7ad429db09eb13eb1a6bb192165923a7b2))
* **memory:** schema 16 — entity kinds v2 and the entity_card type (issue [#175](https://github.com/zaxbysauce/zmem/issues/175), release 0.101.0) ([#355](https://github.com/zaxbysauce/zmem/issues/355)) ([b2ef060](https://github.com/zaxbysauce/zmem/commit/b2ef060c3da7c09c1d35cdc88f829a952c942b29))
* **memory:** schema 17 — event type, memory_occurrence side table and the temporal candidate arm (issue [#178](https://github.com/zaxbysauce/zmem/issues/178), release 0.106.0) ([52ed012](https://github.com/zaxbysauce/zmem/commit/52ed012732eb040dc91fe83f725324201dcc120d))
* **memory:** schema 18 — event type, memory_occurrence side table and the temporal candidate arm (issue [#178](https://github.com/zaxbysauce/zmem/issues/178), release 0.111.0) ([4ff2c6f](https://github.com/zaxbysauce/zmem/commit/4ff2c6f051cdccbdd64581f97ffd5a04a3887a21))
* **memory:** scoped five-tier recall ([bd3e923](https://github.com/zaxbysauce/zmem/commit/bd3e923774f1e71c68b9280b19619a87837985da))
* **memory:** search --exact — literal substring existence check (issue [#263](https://github.com/zaxbysauce/zmem/issues/263), release 0.79.0) ([24ee3b9](https://github.com/zaxbysauce/zmem/commit/24ee3b9c1749ef86f0a6fab74854b6e0fd5ea802))
* **memory:** search --exact — literal substring existence check (issue [#263](https://github.com/zaxbysauce/zmem/issues/263), release 0.79.0) ([f8b6130](https://github.com/zaxbysauce/zmem/commit/f8b6130e72ffc558462e9ade9d8b532bb0b8b7c6))
* **memory:** subject-aware dedup — distinct task facts survive similarity (closes [#376](https://github.com/zaxbysauce/zmem/issues/376), release 0.129.0) ([#411](https://github.com/zaxbysauce/zmem/issues/411)) ([66f9422](https://github.com/zaxbysauce/zmem/commit/66f942248184211bee2e89602565de867e680cfb))
* **memory:** untrusted-peer ingest mode — trust clamps, namespace allow-list, caller-derived attribution (issue [#282](https://github.com/zaxbysauce/zmem/issues/282), release 0.104.0) ([#379](https://github.com/zaxbysauce/zmem/issues/379)) ([d1afeb8](https://github.com/zaxbysauce/zmem/commit/d1afeb8d3559e55387677d88723789788fa34b14))
* **memory:** user:global relevance floor on the passive injection lane (issue [#235](https://github.com/zaxbysauce/zmem/issues/235), release 0.74.0) ([9496bed](https://github.com/zaxbysauce/zmem/commit/9496bed36bd7692c0e4eebda4d2546ad992aa8bc))
* **pages:** add curated page refresh and injection for issue 138 ([e35b8b1](https://github.com/zaxbysauce/zmem/commit/e35b8b1fa851a93f2959c30db3d46bcca5778677))
* **procedures:** gate skill installation on attributed evidence ([#568](https://github.com/zaxbysauce/zmem/issues/568)) ([7a56775](https://github.com/zaxbysauce/zmem/commit/7a56775ad79f8871fa2126a5001d08d86d287266))
* **recall:** add an opt-in local embedding worker ([#475](https://github.com/zaxbysauce/zmem/issues/475)) ([#573](https://github.com/zaxbysauce/zmem/issues/573)) ([e9936e9](https://github.com/zaxbysauce/zmem/commit/e9936e969bc8957b74afa0552ce6a093ecbb1846))
* **recall:** correctness-preserving in-process recall reuse + mutation generation census (issue [#474](https://github.com/zaxbysauce/zmem/issues/474)) ([cdb4f5e](https://github.com/zaxbysauce/zmem/commit/cdb4f5e60814daab3633921c4da19e7f1c31c1b0))
* **recall:** evaluate opt-in multi-hop evidence selection ([#575](https://github.com/zaxbysauce/zmem/issues/575)) ([fb816c3](https://github.com/zaxbysauce/zmem/commit/fb816c3d98d7e604b485d5e92eacfa1b248daf6f))
* **recall:** gate passive recall and record scoped delivery evidence ([#563](https://github.com/zaxbysauce/zmem/issues/563)) ([d9cfc96](https://github.com/zaxbysauce/zmem/commit/d9cfc96731debc35530c892e28436c34d435832e))
* **replay:** add observational action matcher ([#222](https://github.com/zaxbysauce/zmem/issues/222)) ([19b20b7](https://github.com/zaxbysauce/zmem/commit/19b20b7309f72f73d2af27941ab65f17322b74e2))
* **report:** per-session repeat and composition report (issue [#249](https://github.com/zaxbysauce/zmem/issues/249), release 0.91.0) ([7369901](https://github.com/zaxbysauce/zmem/commit/7369901315f394318f826fc66ee7c09043fc445b))
* **report:** per-session repeat and composition report (issue [#249](https://github.com/zaxbysauce/zmem/issues/249), release 0.92.0) ([49dabdd](https://github.com/zaxbysauce/zmem/commit/49dabdd6a5edfa3eacf2bfe5c65d6192973af4fd))
* **store:** deterministic belief heads with provenance, contested state, and represented-row suppression (issue [#137](https://github.com/zaxbysauce/zmem/issues/137), release 0.57.0) ([7923101](https://github.com/zaxbysauce/zmem/commit/7923101b9ba6117278d71bc7a310344498a47ca3))
* **store:** deterministic belief heads with provenance, contested state, and represented-row suppression (issue [#137](https://github.com/zaxbysauce/zmem/issues/137)) ([455fbd0](https://github.com/zaxbysauce/zmem/commit/455fbd0a894f9ae9bf9f4ab364bc20fe27e36ed7))
* **store:** enroll empty managed SQLite stores ([#650](https://github.com/zaxbysauce/zmem/issues/650)) ([d251da9](https://github.com/zaxbysauce/zmem/commit/d251da97aae6a2f568b35dd306205abf94b49773))
* **store:** purge --id — durable byte-level removal of a memory's content (issue [#255](https://github.com/zaxbysauce/zmem/issues/255), release 0.71.0) ([791e1de](https://github.com/zaxbysauce/zmem/commit/791e1de5f5420d7c66d0ef78b1bc67f22717f30d))
* **store:** purge --id — durable byte-level removal of a memory's content (issue [#255](https://github.com/zaxbysauce/zmem/issues/255), release 0.71.0) ([ee9884e](https://github.com/zaxbysauce/zmem/commit/ee9884e397313e4842090e9705cd4f53d905f5b2))
* **training:** add governed capture and export views ([14a60fc](https://github.com/zaxbysauce/zmem/commit/14a60fc93b1342d1dbcb6cb4fbd3652746c74b36))
* **training:** add governed capture and export views ([8065f51](https://github.com/zaxbysauce/zmem/commit/8065f515ad07a015669fab2028c0755a2ea0f5e5))
* **training:** add governed capture and export views ([e23defe](https://github.com/zaxbysauce/zmem/commit/e23defef01e6b8ed04b6f385c980c6674abaa633))


### Bug Fixes

* **#178:** the review round — fold occurrence carry, temporal precision, scoped notices ([8aa9c92](https://github.com/zaxbysauce/zmem/commit/8aa9c920bd4017759584883081c7ca6f57bc4be4))
* **#178:** the reviewer's two NEEDS_REVISION items + cosmetic renumber stragglers ([a96a067](https://github.com/zaxbysauce/zmem/commit/a96a0675ed07b0cb1a32663f4325f3713f3b38c0))
* **#178:** wrap clamp_range in the same never-raises guard + last cosmetic strings ([c2a5707](https://github.com/zaxbysauce/zmem/commit/c2a5707af6094ef2a4d0c71258c3d231d732e37a))
* **#250:** close round-1 review F-7 sub-items and disclose F-8 ([308c2fe](https://github.com/zaxbysauce/zmem/commit/308c2fe39dd4e6c1f959f9ddf284241f6ca75044))
* **changelog:** un-invert the 0.94.0/0.93.0 release sections (issue [#250](https://github.com/zaxbysauce/zmem/issues/250)) ([d2aba19](https://github.com/zaxbysauce/zmem/commit/d2aba199bfe2003dff6d6d669fbe5627ba8b3fbe))
* **ci:** pin PYTHONUTF8=1 on the python test lanes — bare python on windows-latest runs cp1252 (utf8_mode=0), so a custom runner printing an unencodable char crashes mid-report and masks the real failure (PRR-015 closeout, swarm-critic FIX-NOW-STANDALONE, owner-approved) ([320f271](https://github.com/zaxbysauce/zmem/commit/320f271273a32adc112181811729a571f454dc81))
* **ci:** pin PYTHONUTF8=1 on the python test lanes [skip release] ([ab8314e](https://github.com/zaxbysauce/zmem/commit/ab8314e2b90ab69354faafcf9ee78d339ad04264))
* **cli:** report prefetch acknowledgement failure stages ([#678](https://github.com/zaxbysauce/zmem/issues/678)) ([c6acbd8](https://github.com/zaxbysauce/zmem/commit/c6acbd815da876581ad3f7e6aee7c5c8660fd113))
* **closeout r2:** stale-lock hint in observation report + operator docs ([1228a20](https://github.com/zaxbysauce/zmem/commit/1228a20292d3c71af06f78199bb58d3abf1b2eb3))
* **closeout:** bind requests and readback to the session and namespace ([#550](https://github.com/zaxbysauce/zmem/issues/550)) ([63684d7](https://github.com/zaxbysauce/zmem/commit/63684d723da536290d873b935c362137f3921fcb))
* **closeout:** capture and verify audit plans in the companion ([9c294fb](https://github.com/zaxbysauce/zmem/commit/9c294fb7d8ece3aa9f32a48a9124b091327d2eba))
* **closeout:** harden the session identity registry (issue [#608](https://github.com/zaxbysauce/zmem/issues/608)) ([#687](https://github.com/zaxbysauce/zmem/issues/687)) ([1e6f31f](https://github.com/zaxbysauce/zmem/commit/1e6f31f9bec1440b7473d5a3fc5efb9820c4604b))
* **closeout:** serialize bypass+observe-only impl under _COMPUTE_LOCK; AB pin compares off vs proven HIT ([1a328c0](https://github.com/zaxbysauce/zmem/commit/1a328c0a8bd4b43b79b728bad9a5bd8cb40f54bf))
* **closeout:** validate focused IDs and release drift ([4b70809](https://github.com/zaxbysauce/zmem/commit/4b708094cbaab31e5148665f924ba290c44acb82))
* **closeout:** verify recall of focused corrections ([4481afa](https://github.com/zaxbysauce/zmem/commit/4481afaa7bafbf4290e08b537699aab12c1bba1f))
* **closeout:** verify recall of focused corrections ([1450614](https://github.com/zaxbysauce/zmem/commit/14506147cc5696d3b1ea262d8aa609f8728c3bbc))
* **closeout:** verify the session id before recording a closeout ([#607](https://github.com/zaxbysauce/zmem/issues/607)) ([f02eb6e](https://github.com/zaxbysauce/zmem/commit/f02eb6eb40b227ec40f70b6b366c84b212702ecc))
* **codex:** clear delivery state on SessionEnd ([#238](https://github.com/zaxbysauce/zmem/issues/238)) ([6156aec](https://github.com/zaxbysauce/zmem/commit/6156aec00300b37cec38bad2cc893dfcd13a40a1))
* constrain provenance aliases and verify explicit file authority ([e2fd841](https://github.com/zaxbysauce/zmem/commit/e2fd84157d0ffe61765e406b33262c6abc836d05))
* **deepseek:** scrub Windows short-name paths from canary evidence ([#604](https://github.com/zaxbysauce/zmem/issues/604)) ([6ccb61e](https://github.com/zaxbysauce/zmem/commit/6ccb61e841909cc1a9452c7f8a04e23b92c61a95))
* **delivery_ledger:** stamp bump_eligible only when the caller supplies it ([8313a25](https://github.com/zaxbysauce/zmem/commit/8313a25b0fb196098f3c8a5e60017c076a145cf0))
* **doctor,host:** keep unreadable entries unreadable and inspect every host cache ([1e384c4](https://github.com/zaxbysauce/zmem/commit/1e384c460bbbe284c04e7e2bef5761b8a0bdbd2a))
* **doctor:** address PR [#648](https://github.com/zaxbysauce/zmem/issues/648) review findings on release directories and path probes ([e21c591](https://github.com/zaxbysauce/zmem/commit/e21c591e0bc09faa8a06fea2edb969b902f3f584))
* **doctor:** an unreadable release manifest is unreadable, never incomplete ([7f6b709](https://github.com/zaxbysauce/zmem/commit/7f6b7090b8ffc28e1f1c081812af5d41fdd6bf08))
* **doctor:** classify host-path probe failures as unreadable, never absent ([5281d99](https://github.com/zaxbysauce/zmem/commit/5281d99f15a6657269b31d98399e733065afee1d))
* **doctor:** fold only ASCII letters when matching release directory entries ([9eccd65](https://github.com/zaxbysauce/zmem/commit/9eccd65c7e76c19750ff49f7ae6d9249335836d9)), closes [#392](https://github.com/zaxbysauce/zmem/issues/392)
* **doctor:** list release directories once instead of opening every inventory file ([be55a1f](https://github.com/zaxbysauce/zmem/commit/be55a1f889b099b3196ea84df9731958b6037c6d)), closes [#392](https://github.com/zaxbysauce/zmem/issues/392)
* **doctor:** make every in-process report caller hermetic and keep advice path-independent ([218d57a](https://github.com/zaxbysauce/zmem/commit/218d57a273cad6f2c89b275497ebb1292a14683c)), closes [#392](https://github.com/zaxbysauce/zmem/issues/392)
* **doctor:** match release directory entries by position and filesystem case ([274b540](https://github.com/zaxbysauce/zmem/commit/274b540fc28da2bed808358bf0f4afa88f82de4d)), closes [#392](https://github.com/zaxbysauce/zmem/issues/392)
* **doctor:** name the effective settings file in retention advice and isolate the in-process skew tests ([810b9ce](https://github.com/zaxbysauce/zmem/commit/810b9ce411ea531351a2c96db9b38d2ba457489d)), closes [#392](https://github.com/zaxbysauce/zmem/issues/392)
* **doctor:** read each release manifest once and classify that read ([cc40ef2](https://github.com/zaxbysauce/zmem/commit/cc40ef2569471dd519eb8b9a21902d0080f53f92))
* **doctor:** resolve the Claude configuration root in the registry and retention checks ([9091c7b](https://github.com/zaxbysauce/zmem/commit/9091c7bea05a7a213f36d36b4173f66e0b1bddd5))
* **doctor:** skip the native-memory check when the Claude root is not a directory ([0731bd3](https://github.com/zaxbysauce/zmem/commit/0731bd3321fa433a5798ce12481fe8d7fb9721d1))
* **doctor:** warn on an uninspectable plugin cache root instead of raising ([50e9728](https://github.com/zaxbysauce/zmem/commit/50e97285d87b4e57cd08052d8f0b31297271e08b)), closes [#392](https://github.com/zaxbysauce/zmem/issues/392)
* **embeddings:** fail-loud first run for degraded embeddings (issue [#131](https://github.com/zaxbysauce/zmem/issues/131), release 0.93.0) ([#306](https://github.com/zaxbysauce/zmem/issues/306)) ([c90fad3](https://github.com/zaxbysauce/zmem/commit/c90fad346c83def4ab15227fa90828e0b7a33e7e))
* **embeddings:** rebuild managed indexes in bounded batches ([#594](https://github.com/zaxbysauce/zmem/issues/594)) ([ba471f8](https://github.com/zaxbysauce/zmem/commit/ba471f87cad9d08c3b2b54a1b5a87dfec25326ff))
* **eval:** descendant-scoped home-store refusal anchors (feedback round 2, PR [#224](https://github.com/zaxbysauce/zmem/issues/224)) ([0e581f1](https://github.com/zaxbysauce/zmem/commit/0e581f1c415a62c089ec15dc5d36484ba1a79dd5))
* **eval:** issue [#234](https://github.com/zaxbysauce/zmem/issues/234) - reseed injection gold/eval store with constraint+decision rows, restore strict per-moment precision ratchet (release 0.70.0) ([40e9d26](https://github.com/zaxbysauce/zmem/commit/40e9d26f5bbb95e5ce559bfac5d38d642aa4a756))
* **eval:** roll back grouped scorecard outputs ([#672](https://github.com/zaxbysauce/zmem/issues/672)) ([22caea7](https://github.com/zaxbysauce/zmem/commit/22caea7280158b7d28170a0abecd8be88ee60de0))
* **eval:** swarm-pr-feedback round — resolve P2-001..021 (PR [#224](https://github.com/zaxbysauce/zmem/issues/224) review) ([a4ed794](https://github.com/zaxbysauce/zmem/commit/a4ed794d51b69d502384cb68a273dba166eef56b))
* **evidence:** disable retention on invalid settings ([#239](https://github.com/zaxbysauce/zmem/issues/239)) ([1114a67](https://github.com/zaxbysauce/zmem/commit/1114a679fd3926ec2d5066435a167d2a1a5e2904))
* **final-critic r1:** CHANGELOG census count corrected (64), canary re-run at the final runtime head with superseding provenance, support re-stamp ([79b23fc](https://github.com/zaxbysauce/zmem/commit/79b23fc14b77be95111026ef5d9eba176c1d7fd3))
* **final-critic r2:** support-report stamp strictly after the superseding canary write; provenance wording 'manifest verified fresh (unchanged)' ([d47f7c8](https://github.com/zaxbysauce/zmem/commit/d47f7c800dcd5b8bd9263a36990610fe691b6cdc))
* **fleet:** install-hub serve-port parameter + occupied-:443 refusal — preflight before any host mutation, fail-closed status, AND-scoped idempotent bypass, shipped-classifier behavioral oracle (issue [#423](https://github.com/zaxbysauce/zmem/issues/423), release 0.137.0) ([#425](https://github.com/zaxbysauce/zmem/issues/425)) ([f3c0768](https://github.com/zaxbysauce/zmem/commit/f3c0768eacf3499f5721a660624527d40720563b))
* **generation:** staged-copy incarnation rotation is meta-self-sufficient ([debc7bc](https://github.com/zaxbysauce/zmem/commit/debc7bcb08ee107334c8093797095c6bfc9ecb6e))
* honor link creation time in historical recall ([#241](https://github.com/zaxbysauce/zmem/issues/241)) ([2db87d2](https://github.com/zaxbysauce/zmem/commit/2db87d222237b06af9e8c6c325eece35287ffe98))
* **hooks:** decision line names a failed store child (reason=store-error) — a nonzero child rc (partial upgrade: pre-0.138 store rejects --consume-tasktext with argparse exit 2) no longer masquerades as reason=empty-pool; one bounded stderr line names the rc; fail-open posture unchanged; reader-parity pinned through parse_bg_log (PR [#427](https://github.com/zaxbysauce/zmem/issues/427) closeout D-2b, swarm-critic-adjudicated, owner-approved; release 0.139.0) ([d312c80](https://github.com/zaxbysauce/zmem/commit/d312c801941d7f1cee41dde6751f143bc9af1e8b))
* **hooks:** decision line names a failed store child (reason=store-error), release 0.139.0 ([67b8a80](https://github.com/zaxbysauce/zmem/commit/67b8a806d2fb033572a3354f76ee458238920c93))
* **host:** a failed stat of the scratch directory is retried, not final ([e4149b9](https://github.com/zaxbysauce/zmem/commit/e4149b9e90584e1f3415b464e78f6b2a1144adcc))
* **host:** a scratch directory left behind fails the canary run ([91255c6](https://github.com/zaxbysauce/zmem/commit/91255c601891e282c3900924f4043b5aa89b683e))
* **host:** an unreadable decision log is not an empty one ([000cbe5](https://github.com/zaxbysauce/zmem/commit/000cbe5a6a6c04a6af6571252f12c373ea31f28b))
* **host:** count only affirmative evidence as Hermes canary delivery ([d372bfe](https://github.com/zaxbysauce/zmem/commit/d372bfe713ac0915a40fd31c794488b7f87c21ec))
* **host:** hash the whole base ledger and never treat an unreadable file as changed ([9ddeabd](https://github.com/zaxbysauce/zmem/commit/9ddeabd64965a7607d532ef2e7094989abd68f00))
* **host:** honour the effective Claude root, temp-dir canary scratch and empty release directories ([#392](https://github.com/zaxbysauce/zmem/issues/392)) ([a89548f](https://github.com/zaxbysauce/zmem/commit/a89548f2e38af56e93cfd7572e6b720a47bb96f2))
* **host:** keep the plan's exit code on a failed scratch removal ([f0ca982](https://github.com/zaxbysauce/zmem/commit/f0ca982a0b0d9c63569772e2d95a3b5dff96f81a))
* **host:** let the Hermes canary lanes deliver and prove it ([7dd2441](https://github.com/zaxbysauce/zmem/commit/7dd244121adb7b85cea565fb94e03afaa84f34d2))
* **host:** move canary scratch to the OS temp dir and report install state in doctor ([772ae30](https://github.com/zaxbysauce/zmem/commit/772ae300d51ac92e9b96ec8bf38530ea6f4dcebf)), closes [#392](https://github.com/zaxbysauce/zmem/issues/392)
* **host:** only a real delivery entry is Hermes delivery evidence ([ea3ba7c](https://github.com/zaxbysauce/zmem/commit/ea3ba7c3ed0912d6bd4abc5b46dbf8224fbaa1f1))
* **host:** recognise a compacted Hermes delivery and a reused data dir ([67a93a8](https://github.com/zaxbysauce/zmem/commit/67a93a8be1f87fc70577cd73d24726bdd9fe3ed6))
* **host:** retry a transiently locked scratch directory before reporting ([a89d81e](https://github.com/zaxbysauce/zmem/commit/a89d81e4aa882edf172ef6b0277450653a940a01))
* **host:** the session registry alone is not Hermes canary delivery evidence ([38b5b24](https://github.com/zaxbysauce/zmem/commit/38b5b24b657d9897b3764b7ef40c3242605f5302))
* **inference:** import managed_provider eagerly in the DirectML selector ([#681](https://github.com/zaxbysauce/zmem/issues/681)) ([2de5ea8](https://github.com/zaxbysauce/zmem/commit/2de5ea8b3ccc3f0da115f9510a1ff4cb28ba629a))
* **inject:** gate operation feedback on bump eligibility (issue [#250](https://github.com/zaxbysauce/zmem/issues/250)) ([6e72f24](https://github.com/zaxbysauce/zmem/commit/6e72f2462d695f4944d5e34c9c89d969a7d595f1))
* **inject:** record every rendered row in the delivery ledger (issue [#250](https://github.com/zaxbysauce/zmem/issues/250), release 0.93.0) ([22fd01c](https://github.com/zaxbysauce/zmem/commit/22fd01c6920975f2ca190dcb710eab8f1738dfcd))
* **inject:** record every rendered row in the delivery ledger (issue [#250](https://github.com/zaxbysauce/zmem/issues/250), release 0.94.0) ([8f2aeb1](https://github.com/zaxbysauce/zmem/commit/8f2aeb1e15adb5d0cf2aa3d3f9a5404d39f8493b))
* **knowledge:** index captures atomically and recall verified notes by default ([#638](https://github.com/zaxbysauce/zmem/issues/638)) ([a62a74a](https://github.com/zaxbysauce/zmem/commit/a62a74a5ad3b97b269a05a0335738ee599fd6bb6))
* **lock:** retry transient Windows release failures and integrate main ([4eb2af3](https://github.com/zaxbysauce/zmem/commit/4eb2af37ce87d3c143c4fcef5c24e34a1ae69cc0))
* **loop findings:** stranded-function wiring, Tee delegation, seam disclosure pins ([43af2c5](https://github.com/zaxbysauce/zmem/commit/43af2c51574ddbc53f15146cc3cef069b0ebbd95))
* **memory,store:** collated [#530](https://github.com/zaxbysauce/zmem/issues/530) + [#538](https://github.com/zaxbysauce/zmem/issues/538) — prompt-assertion partition + content_norm heal lane ([#540](https://github.com/zaxbysauce/zmem/issues/540)) ([0ada1b8](https://github.com/zaxbysauce/zmem/commit/0ada1b83a59e1c233c8cbad280b8c1c81b7b4910))
* **memory:** [#267](https://github.com/zaxbysauce/zmem/issues/267) feedback — ledger needle-branch coverage, honest AC6 CI note, withhold residual disclosures (issue [#256](https://github.com/zaxbysauce/zmem/issues/256)) ([283434f](https://github.com/zaxbysauce/zmem/commit/283434fb7b47cbccbdfcd342bd089ef9144e1ec0))
* **memory:** bound convention drift reads ([#583](https://github.com/zaxbysauce/zmem/issues/583)) ([a786fe6](https://github.com/zaxbysauce/zmem/commit/a786fe63887c835474503984fce14fe8a016a359))
* **memory:** broker-restore id gate, schema-lock binding pin, box-env test hygiene (issues [#429](https://github.com/zaxbysauce/zmem/issues/429) [#430](https://github.com/zaxbysauce/zmem/issues/430) [#432](https://github.com/zaxbysauce/zmem/issues/432), release 0.140.0) ([#436](https://github.com/zaxbysauce/zmem/issues/436)) ([7b9d871](https://github.com/zaxbysauce/zmem/commit/7b9d871eeef6d2c3289436232824a2e8a17225a1))
* **memory:** build the pre-tool recall query from the operation, not the raw command ([#536](https://github.com/zaxbysauce/zmem/issues/536)) ([d8d8c42](https://github.com/zaxbysauce/zmem/commit/d8d8c42511c0db1a213a56e39cdd7f66ce330b59))
* **memory:** capture and recall guard rails — state-hazard recall ranking, write-path lints, session closeout, compose tokens, tasktext cleanup, harvest-paste gate (issues [#397](https://github.com/zaxbysauce/zmem/issues/397) [#398](https://github.com/zaxbysauce/zmem/issues/398) [#314](https://github.com/zaxbysauce/zmem/issues/314) [#246](https://github.com/zaxbysauce/zmem/issues/246) [#336](https://github.com/zaxbysauce/zmem/issues/336) [#247](https://github.com/zaxbysauce/zmem/issues/247), release 0.124.0) ([09dfbf7](https://github.com/zaxbysauce/zmem/commit/09dfbf78f638407f7a55f16256f5b203dd85081c))
* **memory:** close curated page review findings ([c2189f6](https://github.com/zaxbysauce/zmem/commit/c2189f67b0eab78c4bc7bf007f00dd88f9c39d8a))
* **memory:** close the [#316](https://github.com/zaxbysauce/zmem/issues/316) review round — purge quiesce, corrupt-ts tolerance, compaction bounds (issue [#252](https://github.com/zaxbysauce/zmem/issues/252), release 0.96.0) ([8bf1e55](https://github.com/zaxbysauce/zmem/commit/8bf1e5597d1538dff81074b7b5569fb16fccb976))
* **memory:** close the broad2+bot+copilot review findings (PR [#485](https://github.com/zaxbysauce/zmem/issues/485) / issue [#472](https://github.com/zaxbysauce/zmem/issues/472)) ([b1094b5](https://github.com/zaxbysauce/zmem/commit/b1094b578fc1c9f9709a6d7698097be493b6a914))
* **memory:** collated operator-surface hygiene — failures redaction, principal hardening, test-store isolation, doctor map-mode + tombstones, store.py shebang (issues [#277](https://github.com/zaxbysauce/zmem/issues/277) [#371](https://github.com/zaxbysauce/zmem/issues/371) [#244](https://github.com/zaxbysauce/zmem/issues/244) [#369](https://github.com/zaxbysauce/zmem/issues/369) [#245](https://github.com/zaxbysauce/zmem/issues/245) [#294](https://github.com/zaxbysauce/zmem/issues/294), release 0.126.0) ([1ccce08](https://github.com/zaxbysauce/zmem/commit/1ccce08e65c9e7322f3353e581f3866fd420ca13))
* **memory:** collated operator-surface hygiene — failures redaction, principal hardening, test-store isolation, doctor map-mode + tombstones, store.py shebang (issues [#277](https://github.com/zaxbysauce/zmem/issues/277) [#371](https://github.com/zaxbysauce/zmem/issues/371) [#244](https://github.com/zaxbysauce/zmem/issues/244) [#369](https://github.com/zaxbysauce/zmem/issues/369) [#245](https://github.com/zaxbysauce/zmem/issues/245) [#294](https://github.com/zaxbysauce/zmem/issues/294), release 0.128.0) ([68cf513](https://github.com/zaxbysauce/zmem/commit/68cf51335b027280bb4ba1edd368c550dd2fc956))
* **memory:** content_norm writer integrity, index-served knowledge exclusion, evidence provenance guards ([#491](https://github.com/zaxbysauce/zmem/issues/491)) — issues [#489](https://github.com/zaxbysauce/zmem/issues/489) [#490](https://github.com/zaxbysauce/zmem/issues/490), release 0.163.0 ([fa41a90](https://github.com/zaxbysauce/zmem/commit/fa41a90a1547610b6842d060f2db7a525a0e5bb9))
* **memory:** cubic round — CLI quarantine record preserves confidence/taint, harvest status lines leak no raw content (issue [#180](https://github.com/zaxbysauce/zmem/issues/180)) ([08c39ee](https://github.com/zaxbysauce/zmem/commit/08c39ee850af4ceef71b45103594bb15ecaffd84))
* **memory:** decode the --content - stdin sentinel as UTF-8, locally and in remote mode (issue [#460](https://github.com/zaxbysauce/zmem/issues/460), release 0.152.0) ([e3dc6e9](https://github.com/zaxbysauce/zmem/commit/e3dc6e9ba9e6e9f19a788604dd1e7345892a2c4d))
* **memory:** dedup-fold content-disposition disclosure + evidence stamp-ordering guardrail (issue [#469](https://github.com/zaxbysauce/zmem/issues/469), release 0.156.0) ([#470](https://github.com/zaxbysauce/zmem/issues/470)) ([dbe90b6](https://github.com/zaxbysauce/zmem/commit/dbe90b622e0bf571f1c8b4b762eafd1b50409ad2))
* **memory:** dedupe scan fails closed on locked ledgers; harvest rejects non-string source_ref (issue [#180](https://github.com/zaxbysauce/zmem/issues/180) re-gate round 5) ([fb58160](https://github.com/zaxbysauce/zmem/commit/fb58160f5ff5bd28a86d2fbe15724cbcce71ef58))
* **memory:** delegation-recall family — caller-gated tasktext consume, orphan aging, bridged fallback, fail-closed park (issues [#329](https://github.com/zaxbysauce/zmem/issues/329)-[#340](https://github.com/zaxbysauce/zmem/issues/340), release 0.138.0) ([129c482](https://github.com/zaxbysauce/zmem/commit/129c482508a98d7954321a8352683d4def1e69b5))
* **memory:** delegation-recall family — caller-gated tasktext consume, orphan aging, bridged zero-hit fallback, fail-closed park, no-fsync sidecar (issues [#329](https://github.com/zaxbysauce/zmem/issues/329) [#330](https://github.com/zaxbysauce/zmem/issues/330) [#331](https://github.com/zaxbysauce/zmem/issues/331) [#332](https://github.com/zaxbysauce/zmem/issues/332) [#333](https://github.com/zaxbysauce/zmem/issues/333) [#334](https://github.com/zaxbysauce/zmem/issues/334) [#335](https://github.com/zaxbysauce/zmem/issues/335) [#337](https://github.com/zaxbysauce/zmem/issues/337) [#338](https://github.com/zaxbysauce/zmem/issues/338) [#339](https://github.com/zaxbysauce/zmem/issues/339) [#340](https://github.com/zaxbysauce/zmem/issues/340), release 0.138.0) ([a97d4fc](https://github.com/zaxbysauce/zmem/commit/a97d4fceef40c7babfd6de3a975beba3a57e06be))
* **memory:** delivery-ledger concurrency and durability hardening — admit-once record path, feedback serialization, read-path guards (issues [#315](https://github.com/zaxbysauce/zmem/issues/315), [#320](https://github.com/zaxbysauce/zmem/issues/320), [#321](https://github.com/zaxbysauce/zmem/issues/321), [#362](https://github.com/zaxbysauce/zmem/issues/362), release 0.118.0) ([#396](https://github.com/zaxbysauce/zmem/issues/396)) ([8dda16d](https://github.com/zaxbysauce/zmem/commit/8dda16dfc0c8f61da2d5362b2ddb642ba40d8c9a))
* **memory:** documentation truth pass — shipped Codex plugin, Hermes capture + matrix, plugin-registry diagnostics (issue [#127](https://github.com/zaxbysauce/zmem/issues/127), release 0.154.0) ([#468](https://github.com/zaxbysauce/zmem/issues/468)) ([93a8d30](https://github.com/zaxbysauce/zmem/commit/93a8d30750703261fe2b0a39760124f14062b7be))
* **memory:** entity display masking + [#366](https://github.com/zaxbysauce/zmem/issues/366) decision record (issues [#455](https://github.com/zaxbysauce/zmem/issues/455) [#366](https://github.com/zaxbysauce/zmem/issues/366), release 0.150.0) ([#457](https://github.com/zaxbysauce/zmem/issues/457)) ([e7e0e0c](https://github.com/zaxbysauce/zmem/commit/e7e0e0cd0150a86494a874e5a9b4f70fdb93256a))
* **memory:** entity lane hygiene — reconcile-entity-aliases, reclassify apply-path hardening, docs/provenance truth (issues [#358](https://github.com/zaxbysauce/zmem/issues/358) [#367](https://github.com/zaxbysauce/zmem/issues/367) [#368](https://github.com/zaxbysauce/zmem/issues/368), release 0.149.0) ([1e05cc4](https://github.com/zaxbysauce/zmem/commit/1e05cc49d07c3f151067584a3ed2ecc5673fbb27))
* **memory:** entity-identity disclosure boundary + launcher co-fit retry (issues [#459](https://github.com/zaxbysauce/zmem/issues/459) [#213](https://github.com/zaxbysauce/zmem/issues/213), release 0.153.0) ([#462](https://github.com/zaxbysauce/zmem/issues/462)) ([5bee7e6](https://github.com/zaxbysauce/zmem/commit/5bee7e6909cf4e2af98eb6903141f0fc5fbf436d))
* **memory:** exclude quoted and pasted correction examples on every capture lane ([#574](https://github.com/zaxbysauce/zmem/issues/574)) ([874ba90](https://github.com/zaxbysauce/zmem/commit/874ba901f7c13565a7465c2586a66fd759d0711f))
* **memory:** fence-content + delivery-accounting hardening — contested-link re-delivery, guardrail decoupling, forgery/parity/credential lanes (issues [#307](https://github.com/zaxbysauce/zmem/issues/307) [#311](https://github.com/zaxbysauce/zmem/issues/311) [#352](https://github.com/zaxbysauce/zmem/issues/352), release 0.142.0) ([#440](https://github.com/zaxbysauce/zmem/issues/440)) ([9272b0f](https://github.com/zaxbysauce/zmem/commit/9272b0fb6fc85e18d8db23a8bb4cf66fa4918395))
* **memory:** final-critic r5 — type_eff in the update re-rank (lesson carve-out), canary-era evidence refresh, CHANGELOG truth (PR [#485](https://github.com/zaxbysauce/zmem/issues/485) / issue [#472](https://github.com/zaxbysauce/zmem/issues/472)) ([6547ee2](https://github.com/zaxbysauce/zmem/commit/6547ee2c06eecd59bb325ec0811c5be569a48f65))
* **memory:** final-critic round 1 — re-hash held-back uploads; endpoint-safe memberships (issue [#134](https://github.com/zaxbysauce/zmem/issues/134)) ([059a273](https://github.com/zaxbysauce/zmem/commit/059a27347e57c6ecb370805cdc66ccace645ce5a))
* **memory:** final-critic round 2 — no dangling episode summary references (issue [#134](https://github.com/zaxbysauce/zmem/issues/134)) ([646a298](https://github.com/zaxbysauce/zmem/commit/646a298ef55c28535bc273457b79da8a14e0927d))
* **memory:** final-critic round for [#178](https://github.com/zaxbysauce/zmem/issues/178) — clamp_range in the temporal window, canonical mentioned_at, temporal-only attribution mark ([6117161](https://github.com/zaxbysauce/zmem/commit/6117161c0b672476e072be4b30f560f24aa5e7b5))
* **memory:** forward payload evidence ids only; omit flag when absent (issue [#124](https://github.com/zaxbysauce/zmem/issues/124) final-critic round 1) ([1778a34](https://github.com/zaxbysauce/zmem/commit/1778a34aad04f4ef3c5e6ad37e64aa1f279081f4))
* **memory:** gate the no-failure Stop nudge on signal changes (issue [#258](https://github.com/zaxbysauce/zmem/issues/258), release 0.83.0) ([04d56cf](https://github.com/zaxbysauce/zmem/commit/04d56cf402e6dda193137f11a62c9b4153f225a0))
* **memory:** hermes transport-reason vocabulary ([#442](https://github.com/zaxbysauce/zmem/issues/442)) + hermes-side convention bounding & sweep meta-phase lock ([#446](https://github.com/zaxbysauce/zmem/issues/446)) — release 0.145.0 ([#450](https://github.com/zaxbysauce/zmem/issues/450)) ([e0d895d](https://github.com/zaxbysauce/zmem/commit/e0d895dd5289356b9e68879f9a6a1c7e403ea705))
* **memory:** host-gate evidence guard widening + snapshot refusal decision lines (issues [#448](https://github.com/zaxbysauce/zmem/issues/448) [#449](https://github.com/zaxbysauce/zmem/issues/449), release 0.146.0) ([1ff416d](https://github.com/zaxbysauce/zmem/commit/1ff416dd029f3cf12673e54068eee2a63a281b49))
* **memory:** implementation-review round-1 fixes for issue [#180](https://github.com/zaxbysauce/zmem/issues/180) ([9aee082](https://github.com/zaxbysauce/zmem/commit/9aee08250047d5553ed2d4f901f195c997c31658))
* **memory:** ingest fold exact-keeper re-rank (issue [#486](https://github.com/zaxbysauce/zmem/issues/486), release 0.160.0) ([#487](https://github.com/zaxbysauce/zmem/issues/487)) ([0765943](https://github.com/zaxbysauce/zmem/commit/07659432d4794395b9023ff7b7582be8271cd682))
* **memory:** isolate capture tags and add scoped lexical consolidation ([2c905d6](https://github.com/zaxbysauce/zmem/commit/2c905d668190aa36f76f7bc2c2ee497df3dc40f3))
* **memory:** issue [#125](https://github.com/zaxbysauce/zmem/issues/125) CI - pin eol=lf for the cross-encoder byte-contract fixtures (Windows autocrlf checkout broke the shadow-log byte test) ([7363c7b](https://github.com/zaxbysauce/zmem/commit/7363c7bab2165de644503c0cfec6533a692e386a))
* **memory:** issue [#125](https://github.com/zaxbysauce/zmem/issues/125) reviewer round 1 - unreadable checksum state, discriminating load-gate test, sweep scope correction ([437d35f](https://github.com/zaxbysauce/zmem/commit/437d35fe0b806759cbe4799cca839e832878302c))
* **memory:** issue [#126](https://github.com/zaxbysauce/zmem/issues/126) impl-review round 1 - seam discriminator + self-sufficient D1 test ([f229e91](https://github.com/zaxbysauce/zmem/commit/f229e91859552d814e4e03a0ef21ce6275601dbc))
* **memory:** issue [#126](https://github.com/zaxbysauce/zmem/issues/126) re-pin - AC6 selector-subprocess wire reflects moment weighting ([b00bf06](https://github.com/zaxbysauce/zmem/commit/b00bf067a6fdb19c34aa86bf8fdd6079a54cfa7f))
* **memory:** keep complete retain text before paste markers ([#591](https://github.com/zaxbysauce/zmem/issues/591)) ([87b4ba0](https://github.com/zaxbysauce/zmem/commit/87b4ba0dfb9c678acb437d018ecc8ec8634be4c6))
* **memory:** ledger dedupe scans every quarantine date file; explicit unlock seeks to the locked range (issue [#180](https://github.com/zaxbysauce/zmem/issues/180) re-gate round 3) ([151cb13](https://github.com/zaxbysauce/zmem/commit/151cb1368a53acabc37fb0156367264c1ef4f13d))
* **memory:** live-expiry gate read-path hardening — fail-closed annotate, belief-head provenance, envelope population law, doctor observability (issues [#342](https://github.com/zaxbysauce/zmem/issues/342), [#343](https://github.com/zaxbysauce/zmem/issues/343), [#344](https://github.com/zaxbysauce/zmem/issues/344), [#349](https://github.com/zaxbysauce/zmem/issues/349), release 0.119.0) ([#399](https://github.com/zaxbysauce/zmem/issues/399)) ([c2735d1](https://github.com/zaxbysauce/zmem/commit/c2735d1c72b731d576e7fcb380786022acbbb82b))
* **memory:** maintenance-lock probe checks holder liveness instead of mtime alone (issue [#262](https://github.com/zaxbysauce/zmem/issues/262), release 0.77.0) ([#272](https://github.com/zaxbysauce/zmem/issues/272)) ([eb52b04](https://github.com/zaxbysauce/zmem/commit/eb52b04f479d9b2464e3ffcf4fe8b989348838c6))
* **memory:** make delivery-ledger writes concurrency-safe (issue [#252](https://github.com/zaxbysauce/zmem/issues/252), release 0.96.0) ([1f44c4b](https://github.com/zaxbysauce/zmem/commit/1f44c4b743d4760d168210428e2f9774572f7018))
* **memory:** make delivery-ledger writes concurrency-safe (issue [#252](https://github.com/zaxbysauce/zmem/issues/252), release 0.96.0) ([f5171ea](https://github.com/zaxbysauce/zmem/commit/f5171eae77d12be731687f4f0e8781989ff917d7))
* **memory:** mixed-version delivery-state skew guard + stranded-storelib census closure (issues [#322](https://github.com/zaxbysauce/zmem/issues/322) [#323](https://github.com/zaxbysauce/zmem/issues/323), release 0.147.0) ([1f39e80](https://github.com/zaxbysauce/zmem/commit/1f39e8098408aed1d17415b849ea60b7a36d6495))
* **memory:** model-artifact load-path integrity — both tokenizers + cross-encoder onnx digest-verified from the constructed buffer (issue [#418](https://github.com/zaxbysauce/zmem/issues/418), companion zmem [#309](https://github.com/zaxbysauce/zmem/issues/309) via ZaxbyHub/opencode-swarm[#3523](https://github.com/zaxbysauce/zmem/issues/3523), release 0.133.0) ([b2b2e2b](https://github.com/zaxbysauce/zmem/commit/b2b2e2b6ccbbb2ab8907834a027aeaed0aec9d2c))
* **memory:** model-artifact load-path integrity — both tokenizers + cross-encoder onnx digest-verified from the constructed buffer; doctor artifact-accurate remediation + two-artifact probes; scan-deferred companion (issue [#418](https://github.com/zaxbysauce/zmem/issues/418), zmem [#309](https://github.com/zaxbysauce/zmem/issues/309) via ZaxbyHub/opencode-swarm[#3523](https://github.com/zaxbysauce/zmem/issues/3523), release 0.133.0) ([cf5894c](https://github.com/zaxbysauce/zmem/commit/cf5894c46e783ac15fa41eadd3b6a6f5516f1596))
* **memory:** name the opposing row in [CONTESTED LINK] (issue [#254](https://github.com/zaxbysauce/zmem/issues/254), release 0.100.0) ([#350](https://github.com/zaxbysauce/zmem/issues/350)) ([d116a67](https://github.com/zaxbysauce/zmem/commit/d116a6711cd9ebc85eb3e684eedb6d1a7d398b34))
* **memory:** OpenCode host support + host-canary hermeticity (issues [#66](https://github.com/zaxbysauce/zmem/issues/66) [#351](https://github.com/zaxbysauce/zmem/issues/351), release 0.154.0) ([#467](https://github.com/zaxbysauce/zmem/issues/467)) ([5c4755e](https://github.com/zaxbysauce/zmem/commit/5c4755ea759be2b8fa4a450c3ccd69d689a9085b))
* **memory:** peer trust boundary hardening — consumer-grammar attribution strip, lane parity, harvest trust mode (issues [#381](https://github.com/zaxbysauce/zmem/issues/381), [#378](https://github.com/zaxbysauce/zmem/issues/378), [#373](https://github.com/zaxbysauce/zmem/issues/373), release 0.115.0) ([#393](https://github.com/zaxbysauce/zmem/issues/393)) ([41008fd](https://github.com/zaxbysauce/zmem/commit/41008fdd8de0785e079ba07f1aace96938e170c5))
* **memory:** pin the ops-token flag-tail guard and record the interpreter-collapse decision (issue [#251](https://github.com/zaxbysauce/zmem/issues/251), release 0.95.0) ([a95612a](https://github.com/zaxbysauce/zmem/commit/a95612a01bfbd43d83811dd9629783cb4cecc70d))
* **memory:** PR [#228](https://github.com/zaxbysauce/zmem/issues/228) review feedback - tokenizer-missing reason label, dead map removal, expected-profile assertion, reason-count bounds, flake disclosure, SKILL.md precision ([c045c6e](https://github.com/zaxbysauce/zmem/commit/c045c6ec8a20946c3e2b6d5c6321b3df3bef1a77))
* **memory:** PR [#230](https://github.com/zaxbysauce/zmem/issues/230) delta review round 1 - dedupe CHANGELOG bullet, keep [#229](https://github.com/zaxbysauce/zmem/issues/229) dynamic version derivation ([b26671e](https://github.com/zaxbysauce/zmem/commit/b26671eed82446a8207372484d9ad17b8432c37c))
* **memory:** PR [#230](https://github.com/zaxbysauce/zmem/issues/230) review PRR-230-1/2 - arrival-order tiebreak + gold jsonl eol pin ([843a376](https://github.com/zaxbysauce/zmem/commit/843a37698e6833b2eb3ada5cbe54d8b05c1aed4d))
* **memory:** PR [#399](https://github.com/zaxbysauce/zmem/issues/399) review follow-up — live-expiry gate feedback round (release 0.120.0) ([#401](https://github.com/zaxbysauce/zmem/issues/401)) ([44c5e04](https://github.com/zaxbysauce/zmem/commit/44c5e04a26e194c3d330a1734cad1dec307063af))
* **memory:** preserve distinct capture identities ([#519](https://github.com/zaxbysauce/zmem/issues/519)) ([9745931](https://github.com/zaxbysauce/zmem/commit/97459317721d62c50c936848000400273d5cea87))
* **memory:** preserve distinct capture identities through consolidation ([5f37ce4](https://github.com/zaxbysauce/zmem/commit/5f37ce48109f3d0ee619980aeaf46417cd5aadae))
* **memory:** print the resolved interpreter in every injected store command (issue [#259](https://github.com/zaxbysauce/zmem/issues/259), release 0.84.0) ([#293](https://github.com/zaxbysauce/zmem/issues/293)) ([bf64244](https://github.com/zaxbysauce/zmem/commit/bf642449c98ad31f3542e1fc0e4c6b8f7618859d))
* **memory:** re-gate round — scrub refused rows from belief_head, serialize the quarantine ledger, scope the accept path (issue [#180](https://github.com/zaxbysauce/zmem/issues/180)) ([5a05890](https://github.com/zaxbysauce/zmem/commit/5a058902622c67dc49c8f4aefaf67753b0e0a822))
* **memory:** read-only surface integrity, fixture tamper-evidence, classifier precision (issues [#345](https://github.com/zaxbysauce/zmem/issues/345) [#346](https://github.com/zaxbysauce/zmem/issues/346) [#348](https://github.com/zaxbysauce/zmem/issues/348), release 0.141.0) ([#422](https://github.com/zaxbysauce/zmem/issues/422)) ([7b9cb75](https://github.com/zaxbysauce/zmem/commit/7b9cb75bdaf9abceca4dd3be687285b5b99120ec))
* **memory:** render subagent sidecar details in the parent Stop nudge (issue [#257](https://github.com/zaxbysauce/zmem/issues/257), release 0.80.0) ([1ba37f6](https://github.com/zaxbysauce/zmem/commit/1ba37f696747b73c216a40ea12dcc6e28f584f44))
* **memory:** restore task-keyed SubagentStart recall on Claude Code (issue [#253](https://github.com/zaxbysauce/zmem/issues/253), release 0.97.0) ([#328](https://github.com/zaxbysauce/zmem/issues/328)) ([fb906b9](https://github.com/zaxbysauce/zmem/commit/fb906b972f5f70eb76cb98df6f2c56bf632312e1))
* **memory:** review feedback round — eval harness derive-first, closeout delivery, harvest-gate completeness (issues [#397](https://github.com/zaxbysauce/zmem/issues/397) [#398](https://github.com/zaxbysauce/zmem/issues/398) [#314](https://github.com/zaxbysauce/zmem/issues/314) [#246](https://github.com/zaxbysauce/zmem/issues/246) [#336](https://github.com/zaxbysauce/zmem/issues/336) [#247](https://github.com/zaxbysauce/zmem/issues/247), release 0.124.0) ([b7fc1af](https://github.com/zaxbysauce/zmem/commit/b7fc1af8c6eb2ce448c849513555a9608b9d5f70))
* **memory:** review r2 blockers — re-rank honors the [#376](https://github.com/zaxbysauce/zmem/issues/376) subject veto and the knowledge-pointer exclusion (PR [#485](https://github.com/zaxbysauce/zmem/issues/485) / issue [#472](https://github.com/zaxbysauce/zmem/issues/472)) ([62aba4d](https://github.com/zaxbysauce/zmem/commit/62aba4d49b189962031e5c318efb4b1dcd93a374))
* **memory:** review round — real owner-only map pinning everywhere (frozen C1/C2/C3 amended), leak-window close, claim corrections (issues [#406](https://github.com/zaxbysauce/zmem/issues/406) [#395](https://github.com/zaxbysauce/zmem/issues/395)) ([28335bd](https://github.com/zaxbysauce/zmem/commit/28335bd5a147883e390d05e97535fcf9d51a054a))
* **memory:** review round 1 — plan-owned pin flips, success-only .wrote stamping across dispatches, harvest fenced-object fix, state-hint enforcement (issues [#397](https://github.com/zaxbysauce/zmem/issues/397) [#398](https://github.com/zaxbysauce/zmem/issues/398) [#314](https://github.com/zaxbysauce/zmem/issues/314) [#246](https://github.com/zaxbysauce/zmem/issues/246) [#336](https://github.com/zaxbysauce/zmem/issues/336) [#247](https://github.com/zaxbysauce/zmem/issues/247), release 0.123.0) ([cc15fe8](https://github.com/zaxbysauce/zmem/commit/cc15fe8cd63fc3d5d20879a50edbebd7f820dc5e))
* **memory:** review round 1 for [#178](https://github.com/zaxbysauce/zmem/issues/178) — six flipped consumer pins re-captured with additivity proofs, scoped/global/explain prompt-timestamp plumbing, sync notice Row-guard fix, graph_only_ids temporal subtraction ([49e9df0](https://github.com/zaxbysauce/zmem/commit/49e9df05d22ab6156fd1e540bbfcb7e01469b06a))
* **memory:** review round 2 — decision-log state= reader parity (miss_rate regex + pinned regexes + writer no-probe suppression), eval baseline re-authored under the [#314](https://github.com/zaxbysauce/zmem/issues/314) compose contract, issue183 ops-dir coexistence ([f4d52f9](https://github.com/zaxbysauce/zmem/commit/f4d52f9a5d91ee2cd0785e6fb78101ae629dee85))
* **memory:** review round 2 for [#178](https://github.com/zaxbysauce/zmem/issues/178) — scoped prompt-timestamp forwarding (verified by a divergent-clock test), CUTOVER Schema 17 section, graph+temporal overlap test, INSERT OR REPLACE disclosure ([3310ff0](https://github.com/zaxbysauce/zmem/commit/3310ff00b543d08f2e55a9ec0b9649373c3fdba1))
* **memory:** review round 3 — t04 authz fixtures carry the composed ops tail under the [#314](https://github.com/zaxbysauce/zmem/issues/314) query contract ([0de830e](https://github.com/zaxbysauce/zmem/commit/0de830e9014086dbb97597f9b5f3a94897f4ce69))
* **memory:** review round 5 — supersede stamps .wrote on success (reviewer round 2 R2-1, issues [#397](https://github.com/zaxbysauce/zmem/issues/397) [#398](https://github.com/zaxbysauce/zmem/issues/398) [#314](https://github.com/zaxbysauce/zmem/issues/314) [#246](https://github.com/zaxbysauce/zmem/issues/246) [#336](https://github.com/zaxbysauce/zmem/issues/336) [#247](https://github.com/zaxbysauce/zmem/issues/247), release 0.124.0) ([0f119a0](https://github.com/zaxbysauce/zmem/commit/0f119a02a95ad016953bd1d23df6e763aa8e5b89))
* **memory:** review-round fixes — content_norm re-rank behind outranking collisions, honest normalized-equal wording, organize knob refusal (PR [#485](https://github.com/zaxbysauce/zmem/issues/485) / issue [#472](https://github.com/zaxbysauce/zmem/issues/472)) ([dc93905](https://github.com/zaxbysauce/zmem/commit/dc9390521027146c7e549e7424657cbbdba15c07))
* **memory:** secondary-path integrity — apply-ops principal scope, snapshot/dataset expiry families, update liveness; deepseek surface hygiene (issues [#414](https://github.com/zaxbysauce/zmem/issues/414) [#416](https://github.com/zaxbysauce/zmem/issues/416), release 0.132.0) ([#417](https://github.com/zaxbysauce/zmem/issues/417)) ([b4937b3](https://github.com/zaxbysauce/zmem/commit/b4937b374262e2a6f2249a31e45b4868c0d7bd0b))
* **memory:** state-expiry side-table integrity across secondary write paths ([#317](https://github.com/zaxbysauce/zmem/issues/317) [#318](https://github.com/zaxbysauce/zmem/issues/318) [#324](https://github.com/zaxbysauce/zmem/issues/324) [#326](https://github.com/zaxbysauce/zmem/issues/326) [#347](https://github.com/zaxbysauce/zmem/issues/347), release 0.130.0) ([471ea99](https://github.com/zaxbysauce/zmem/commit/471ea991f8cb29ff9a25b379a43b18c3235ddf00))
* **memory:** store & write-path integrity — id-shape at every writer, single-source entity DDL, schema-lock liveness, schema-16 test hygiene (issues [#353](https://github.com/zaxbysauce/zmem/issues/353) [#356](https://github.com/zaxbysauce/zmem/issues/356) [#357](https://github.com/zaxbysauce/zmem/issues/357) [#360](https://github.com/zaxbysauce/zmem/issues/360), release 0.136.0) ([#426](https://github.com/zaxbysauce/zmem/issues/426)) ([89a8a87](https://github.com/zaxbysauce/zmem/commit/89a8a877ff6a17dd421cfd10d86191c6d3185786))
* **memory:** store hygiene — list/export-pack credential-withhold completion, dataset/episode admission refusal, bounded convention-counter meta (issues [#443](https://github.com/zaxbysauce/zmem/issues/443) [#128](https://github.com/zaxbysauce/zmem/issues/128), release 0.144.0) ([c78a2d5](https://github.com/zaxbysauce/zmem/commit/c78a2d56698ac0138a885dd11728e285c02bd669))
* **memory:** store write-path integrity + dsh evidence regeneration — under-lock taint/namespace refusal, fold deadline guard, apply-ops deadline choke, legacy scope passthrough, disclosure retired (issue [#420](https://github.com/zaxbysauce/zmem/issues/420), release 0.134.0) ([#421](https://github.com/zaxbysauce/zmem/issues/421)) ([a988469](https://github.com/zaxbysauce/zmem/commit/a988469a4c2ee28d8018736cfa8cd0075f2c7429))
* **memory:** store-integrity bundle + [#432](https://github.com/zaxbysauce/zmem/issues/432) interpreter-entry probe (issues [#493](https://github.com/zaxbysauce/zmem/issues/493) [#432](https://github.com/zaxbysauce/zmem/issues/432)) — release 0.165.0 ([7a80127](https://github.com/zaxbysauce/zmem/commit/7a801272a9283a65c6efc052446950c28d9d8823))
* **memory:** subject-bound prompt-assertion admission for passive recall (issue [#498](https://github.com/zaxbysauce/zmem/issues/498)) ([#526](https://github.com/zaxbysauce/zmem/issues/526)) ([1032ac1](https://github.com/zaxbysauce/zmem/commit/1032ac1ca33037b60b89cbd458cfb27bdc6f3af4))
* **memory:** swarm-pr-feedback round 2 — critic + CI follow-ups (PR [#227](https://github.com/zaxbysauce/zmem/issues/227)) ([ed0c818](https://github.com/zaxbysauce/zmem/commit/ed0c8187cf8e7e59071f1cb0cf4d1483f04e7be6))
* **memory:** swarm-pr-review feedback round — doctor map-check fleet-lane hardening (regular-file gate, permission verdict, 4MiB cap, all-revoked warns), fleet surrogate containment, second-stores full-path breakdown, error_type redaction, degraded-redaction visibility, symlink-resolved refusal containment, session_start single-capture, wiring census pin, redaction db-leg + order pins, stale docs (review PRR-001..017) ([eb7a527](https://github.com/zaxbysauce/zmem/commit/eb7a5271f8a6faa8535dc30143cb8dbdb0c189b9))
* **memory:** swarm-pr-review feedback round — F-001..F-007 + NEW-01/02/03/06 + LOW set (PR [#227](https://github.com/zaxbysauce/zmem/issues/227)) ([6ff2d30](https://github.com/zaxbysauce/zmem/commit/6ff2d3012c4c6df9b9e5f88c546bfadcd24316f7))
* **memory:** swarm-pr-review feedback round — PRR-001..030 (PR [#226](https://github.com/zaxbysauce/zmem/issues/226)) ([e9cfea6](https://github.com/zaxbysauce/zmem/commit/e9cfea63c0572c257c0034d0146ef2aa7f76ee89))
* **memory:** swarm-pr-review round — per-request refusal terminates via os._exit(2), typed-form strip coverage, doctor verdict-before-read, CI driver registration (issues [#406](https://github.com/zaxbysauce/zmem/issues/406) [#395](https://github.com/zaxbysauce/zmem/issues/395)) ([ec5df6f](https://github.com/zaxbysauce/zmem/commit/ec5df6f9d5c34ffed4a7cda4826a2667f7de68a8))
* **memory:** swarm-review findings — sanitize every derived carrier, atomic quarantine ledger (issue [#180](https://github.com/zaxbysauce/zmem/issues/180)) ([9ae88f7](https://github.com/zaxbysauce/zmem/commit/9ae88f71bc50c0ed8a6e705747a0b619740cc8c3))
* **memory:** task-text correlation key + reservation rule, remote id refusals, hub-installer e2e harness (issues [#428](https://github.com/zaxbysauce/zmem/issues/428) [#433](https://github.com/zaxbysauce/zmem/issues/433), release 0.148.0) ([1c8fc17](https://github.com/zaxbysauce/zmem/commit/1c8fc17ae5b2231553a2a915d3324bdc27cb03af))
* **memory:** temporal as-of integrity — graph-seed edge law, instant ordering, occurrence retention, projection, prompt-timestamp threading, one-process isolation (issues [#248](https://github.com/zaxbysauce/zmem/issues/248) [#389](https://github.com/zaxbysauce/zmem/issues/389), release 0.151.0) ([#458](https://github.com/zaxbysauce/zmem/issues/458)) ([842dc3b](https://github.com/zaxbysauce/zmem/commit/842dc3b8fcf8cf2782739783956e5baf0ad9f399))
* **memory:** transport-observability + evidence hygiene — envelope-error token, snapshot refusal lines + reconciled backoff, host-gate redaction, subagent trivial-miss filter (issues [#435](https://github.com/zaxbysauce/zmem/issues/435) [#437](https://github.com/zaxbysauce/zmem/issues/437) [#438](https://github.com/zaxbysauce/zmem/issues/438) [#439](https://github.com/zaxbysauce/zmem/issues/439), release 0.143.0) ([#441](https://github.com/zaxbysauce/zmem/issues/441)) ([92a18ec](https://github.com/zaxbysauce/zmem/commit/92a18ec0fb855acfd08f14342d036b7552dc5cc0))
* **memory:** true minilm pin provenance, never-retargeted byte source, provisioned-model CI lane (issues [#413](https://github.com/zaxbysauce/zmem/issues/413) [#269](https://github.com/zaxbysauce/zmem/issues/269), release 0.131.0) ([#415](https://github.com/zaxbysauce/zmem/issues/415)) ([560ccda](https://github.com/zaxbysauce/zmem/commit/560ccda31ee57d146c29386ac3b6edab2c5f3a17))
* **memory:** trust-boundary hardening — principal-map permission verdicts at load/reload/doctor, consumer-grammar attribution strip, episode pointer authorship (issues [#406](https://github.com/zaxbysauce/zmem/issues/406) [#395](https://github.com/zaxbysauce/zmem/issues/395), release 0.125.0) ([30074e4](https://github.com/zaxbysauce/zmem/commit/30074e4440ac063fed0eb5b7be9b64532ac22634))
* **memory:** trust-boundary hardening — principal-map permission verdicts, consumer-grammar attribution strip, episode pointer authorship (issues [#406](https://github.com/zaxbysauce/zmem/issues/406) [#395](https://github.com/zaxbysauce/zmem/issues/395), release 0.125.0) ([54ccc9a](https://github.com/zaxbysauce/zmem/commit/54ccc9ae9263047688e995bb2c7e4d341c3312a4))
* **memory:** update-fold honesty — exact-content fold gate, truthful disclosure, --no-dedup escape (issue [#472](https://github.com/zaxbysauce/zmem/issues/472), release 0.157.0) ([d7d2238](https://github.com/zaxbysauce/zmem/commit/d7d223835b5d7874f1f8ce65dc11686b6ea8bd6f))
* **memory:** update-fold honesty — exact-content fold gate, truthful disclosure, --no-dedup escape (issue [#472](https://github.com/zaxbysauce/zmem/issues/472), release 0.159.0) ([7e70bde](https://github.com/zaxbysauce/zmem/commit/7e70bde88bc52e900fd4ef6de8703c9d19c6f66a))
* **memory:** update-fold honesty — exact-only fold gate, truthful two-lane disclosure, --no-dedup escape (issue [#472](https://github.com/zaxbysauce/zmem/issues/472), release 0.159.0) ([#485](https://github.com/zaxbysauce/zmem/issues/485)) ([7e70bde](https://github.com/zaxbysauce/zmem/commit/7e70bde88bc52e900fd4ef6de8703c9d19c6f66a))
* **memory:** withhold classifies before the token budget and covers the no-session lane; disclose in docs (review F-267-1/2, issue [#256](https://github.com/zaxbysauce/zmem/issues/256)) ([faeba6e](https://github.com/zaxbysauce/zmem/commit/faeba6e09de3e65e5d3dd49d25b12f58ad675464))
* **memory:** Workstream Y slots 1-3 — type admission + pool resilience, per-render fence identity, complete-row delivery ack + cross-prompt yield (issues [#510](https://github.com/zaxbysauce/zmem/issues/510) [#511](https://github.com/zaxbysauce/zmem/issues/511) [#501](https://github.com/zaxbysauce/zmem/issues/501)) ([5a5560b](https://github.com/zaxbysauce/zmem/commit/5a5560ba44dae468abf36b37caa0c6deb40f8bf5))
* **namespace:** preserve existing project scope keys ([#229](https://github.com/zaxbysauce/zmem/issues/229)) ([704bad2](https://github.com/zaxbysauce/zmem/commit/704bad23735df9721b5a184bb3c20d6a6f137ea4))
* **opencode:** route memory through the fleet hub ([#555](https://github.com/zaxbysauce/zmem/issues/555)) ([#560](https://github.com/zaxbysauce/zmem/issues/560)) ([152c3e6](https://github.com/zaxbysauce/zmem/commit/152c3e6ebd3e75271c6f60e8a06e093b1d14b278))
* **pages:** bound publication and preserve canonical provenance ([724f8bf](https://github.com/zaxbysauce/zmem/commit/724f8bf624f46bfcc6930af2f1bed886f16e8010))
* **pages:** close PR273 feedback and integrate release 0.78 ([f7baa13](https://github.com/zaxbysauce/zmem/commit/f7baa13ee68b5f006fc9b5dc632cbb31366be590)), closes [#138](https://github.com/zaxbysauce/zmem/issues/138)
* **pages:** resolve review findings and harden publication ([ff441a7](https://github.com/zaxbysauce/zmem/commit/ff441a7924cfae43e59c702a083c575f5404404b))
* **pages:** validate reserved fences before publication ([36497dc](https://github.com/zaxbysauce/zmem/commit/36497dc6a6173c886e2cf98b2a181695da03a6d6))
* **readonly:** bound memory during snapshot verification ([49eba6c](https://github.com/zaxbysauce/zmem/commit/49eba6c8ef4fd1b422156562c3a47214dc18bd7d))
* **readonly:** bound memory during snapshot verification ([da28d6e](https://github.com/zaxbysauce/zmem/commit/da28d6ecee4a67cd51f01ee2d5b4bb34411a7795))
* **recall-reuse:** eligibility-slot correction, census knobs, guardrail tests, reference driver ([8cdd11f](https://github.com/zaxbysauce/zmem/commit/8cdd11ff3861dc897fd9e13b4127f1c29b985fb7))
* **recall:** bound native vectors and managed GPU startup memory ([e354cc2](https://github.com/zaxbysauce/zmem/commit/e354cc294993b3692808b42dc09873d90dceab47))
* **recall:** bound native vectors and managed GPU startup memory ([68c7c1e](https://github.com/zaxbysauce/zmem/commit/68c7c1e599d79b212a16e538c3257ea45d159bc3))
* **recall:** distinguish absent and broken vector wheels ([80481d0](https://github.com/zaxbysauce/zmem/commit/80481d023b71234631eb1b6b02743fdf2bc2939b))
* **recall:** scope the BLAS default to the standalone CLI ([e2685ea](https://github.com/zaxbysauce/zmem/commit/e2685ead829a9bf3f748ca7828c5bff0cd52eed3))
* **redaction,import-store,schema:** non-ASCII redaction boundaries, WAL import, post-stamp NULL heal (issues [#523](https://github.com/zaxbysauce/zmem/issues/523) [#524](https://github.com/zaxbysauce/zmem/issues/524) [#527](https://github.com/zaxbysauce/zmem/issues/527)) ([#532](https://github.com/zaxbysauce/zmem/issues/532)) ([2c00f1a](https://github.com/zaxbysauce/zmem/commit/2c00f1a774f3fb690d1c4261dc6c79c6443351c7))
* **redaction,source:** decode-colon Basic detection, identifier calibration, evidence-backed repair with trusted-source resolvers, scope-aware revisions ([#544](https://github.com/zaxbysauce/zmem/issues/544)) ([ccdc426](https://github.com/zaxbysauce/zmem/commit/ccdc4264a9a9bc12b449d8b0d28c4dd11fde3404))
* **refresh:** skip unchanged host destinations (release 0.82.0) ([#271](https://github.com/zaxbysauce/zmem/issues/271)) ([30d1fbb](https://github.com/zaxbysauce/zmem/commit/30d1fbbbfa635a43a066113589cbc305630d1f7a))
* **release:** commit the seventh manifest bump to 0.72.0 + soften the present-filter comment (issue [#256](https://github.com/zaxbysauce/zmem/issues/256) review round) ([ce66896](https://github.com/zaxbysauce/zmem/commit/ce66896ee97f3df10609620d7565dca4c8bc75b0))
* **release:** final-critic r3 corrections — five-lanes regen, CHANGELOG placement, support provenance (issue [#472](https://github.com/zaxbysauce/zmem/issues/472)) ([d70e1aa](https://github.com/zaxbysauce/zmem/commit/d70e1aa468c92b13d126b92a374af5579aa70f75))
* **release:** issue [#233](https://github.com/zaxbysauce/zmem/issues/233) - CHANGELOG heading-contract gate validation + duplicate 0.43.0 repair (fixes [#214](https://github.com/zaxbysauce/zmem/issues/214), release 0.65.0) ([#237](https://github.com/zaxbysauce/zmem/issues/237)) ([41668b1](https://github.com/zaxbysauce/zmem/commit/41668b16c812381227c5e9a2bb5ea908c06f9e32))
* **release:** make release preparation reproducible and fail-closed ([#676](https://github.com/zaxbysauce/zmem/issues/676)) ([8a6de14](https://github.com/zaxbysauce/zmem/commit/8a6de14f2725ea63eb376d9a7648618066fdca3b))
* **release:** reconcile draft publication and pending labels ([#590](https://github.com/zaxbysauce/zmem/issues/590)) ([3adb7fa](https://github.com/zaxbysauce/zmem/commit/3adb7fae1c2f14b82ebbeffda41670454588cdff))
* **release:** retire the invalid 0.167.2 candidate ([#597](https://github.com/zaxbysauce/zmem/issues/597)) ([2c917d1](https://github.com/zaxbysauce/zmem/commit/2c917d1c319f7450ea8b7f74d178e8fbdb1dc3b0))
* **release:** the release gate can no longer be vacuously green (issues [#325](https://github.com/zaxbysauce/zmem/issues/325), [#354](https://github.com/zaxbysauce/zmem/issues/354), [#359](https://github.com/zaxbysauce/zmem/issues/359), [#364](https://github.com/zaxbysauce/zmem/issues/364), release 0.114.0) ([#390](https://github.com/zaxbysauce/zmem/issues/390)) ([2cf8d77](https://github.com/zaxbysauce/zmem/commit/2cf8d77bca65ce2e4c76b88ac29d3f30cbc19a90))
* **report:** close reviewer's HIGH and LOW on the feedback round ([507714d](https://github.com/zaxbysauce/zmem/commit/507714d088cd54dce71e06afd2ab400bd3ee879c))
* **report:** correct the -journal mechanism claim (issue [#249](https://github.com/zaxbysauce/zmem/issues/249)) ([3db011b](https://github.com/zaxbysauce/zmem/commit/3db011b2708e042de7129fc7362d4d97647c0ed7))
* **report:** resolve swarm-pr-review and PR-thread findings (issue [#249](https://github.com/zaxbysauce/zmem/issues/249)) ([ca6b0c5](https://github.com/zaxbysauce/zmem/commit/ca6b0c5c8f6a6ce437e4f086172268d11ff6b691))
* **review r1:** close all seven implementation-review findings ([c5c061c](https://github.com/zaxbysauce/zmem/commit/c5c061c21308363f0179634b25c2d5e677d63c49))
* **review r2 residual:** publish guard catches BaseException (symmetry with the impl guard) ([536c076](https://github.com/zaxbysauce/zmem/commit/536c076b8c0a0d8a9ee6837c28bc302c8ac7c2d8))
* **review round:** close the swarm-pr-review findings (UR-002 RP-002 RP-003 AS-001 CS-001 TF-003/004/005 + 12 low/info) ([178d7d3](https://github.com/zaxbysauce/zmem/commit/178d7d3b8b1eb401d9b9c98883869accf657b027))
* **source:** close provenance review findings and Windows guards ([8739de2](https://github.com/zaxbysauce/zmem/commit/8739de23480c8d83904524486f19734a02dcddc6))
* **source:** honor canonical Hermes defaults and source CLI metadata ([762a0f2](https://github.com/zaxbysauce/zmem/commit/762a0f2c29b7b963c471766a9125952847c3117a))
* **source:** preserve literal and repeated option contracts ([22ba1bf](https://github.com/zaxbysauce/zmem/commit/22ba1bfa7fcaa85967c20d7a1eec9b32985bb257))
* **sqlite:** read retained WAL in source lookups ([#673](https://github.com/zaxbysauce/zmem/issues/673)) ([20da64b](https://github.com/zaxbysauce/zmem/commit/20da64bd67cafe4d0b874696855fb7761edcb57d))
* **stage-b r2:** drops-journal failure visibility + deterministic in-flight waiter proof ([df2aadf](https://github.com/zaxbysauce/zmem/commit/df2aadf9c6c48e99272837521a31fcad79a013ed))
* **stage-b r3:** waiters_joined deterministic proof + drops-journal-unreadable completeness ([72af068](https://github.com/zaxbysauce/zmem/commit/72af0687124595f1afb19bb9c8b1f1a115b4a533))
* **stage-b review:** compute-lock hit isolation, no-reclaim lock policy, branch-specific census bump, locked counters, behavioral TF-007 probe ([b3dd248](https://github.com/zaxbysauce/zmem/commit/b3dd2484b142adc3cbf7c4b808be92dd31fe52c1))
* **store,redaction:** heal stale post-stamp content_norm rows; linearize URL credential redaction (issues [#533](https://github.com/zaxbysauce/zmem/issues/533) [#535](https://github.com/zaxbysauce/zmem/issues/535)) ([#537](https://github.com/zaxbysauce/zmem/issues/537)) ([46e4866](https://github.com/zaxbysauce/zmem/commit/46e48662567cb79e79ad24710a264a78a26af575))
* **store:** belief-head critic round — plain-lane exclusion, per-head-namespace suppression, atomic maintenance with a wired built-in adapter ([6bc442f](https://github.com/zaxbysauce/zmem/commit/6bc442f76ae02a864263b80854c3208d481a44e4))
* **store:** belief-head PR-review round — growth grow-in-place, passive-lane filtering, shared maintenance helper, gate path ([1f8a8c0](https://github.com/zaxbysauce/zmem/commit/1f8a8c0722e503fa1a1e712ffc3c2d50fe5673b3))
* **store:** bound store-open repair and schema lock waits ([#549](https://github.com/zaxbysauce/zmem/issues/549)) ([32b30f7](https://github.com/zaxbysauce/zmem/commit/32b30f7a2473e1fab6e61007e2eb4fb5af4d9eae))
* **store:** chunk belief-head loading IN clauses below the SQLite bind limit (final-critic round) ([e47f729](https://github.com/zaxbysauce/zmem/commit/e47f729d78d63d745f6d4c5c548a50d12eb2c5c9))
* **store:** converge authoritative ingest, lane eligibility, and operator argument carriage ([#503](https://github.com/zaxbysauce/zmem/issues/503) [#505](https://github.com/zaxbysauce/zmem/issues/505) [#517](https://github.com/zaxbysauce/zmem/issues/517)) ([#571](https://github.com/zaxbysauce/zmem/issues/571)) ([086fb9b](https://github.com/zaxbysauce/zmem/commit/086fb9bf996a7d14f9cd8bc56764bd4a017900f9))
* **store:** final-critic round — byte-verify folds both sides (non-ASCII needles), exit-5 report redacts needle, zero-snapshot warning (issue [#255](https://github.com/zaxbysauce/zmem/issues/255)) ([8ff5f75](https://github.com/zaxbysauce/zmem/commit/8ff5f7567306972ab4c1105a49b02cc094970d15))
* **store:** finish purge feedback and stale sidecar fixtures ([d582962](https://github.com/zaxbysauce/zmem/commit/d58296267aca674844b3501d78da251951ddafb6))
* **store:** harden import and restore recovery ([#554](https://github.com/zaxbysauce/zmem/issues/554)) ([091772c](https://github.com/zaxbysauce/zmem/commit/091772cbd39d59f75db4dc8255fb11ce73c5b046))
* **store:** integrate parallel feedback rounds — fail-closed keeper contract pinned in tests and docs (issue [#255](https://github.com/zaxbysauce/zmem/issues/255)) ([6317e2b](https://github.com/zaxbysauce/zmem/commit/6317e2b20b43b693d52b879fa68dc860110bc321))
* **store:** make purge erase atomic ([ede4692](https://github.com/zaxbysauce/zmem/commit/ede4692368a30491d1b12cd6e84c47d9c151c652))
* **store:** purge feedback round — deny-list first-command gap, strict-ingest soft-fail, ledger atomic writer, keeper residue refusal (issue [#255](https://github.com/zaxbysauce/zmem/issues/255)) ([3fb0230](https://github.com/zaxbysauce/zmem/commit/3fb0230e37d51aa3d22ab5cbe59f738ce5073d6c))
* **store:** purge feedback round 2 — evidence-resurrection guard, bigram over-refusal fix, assert_local_fs (issue [#255](https://github.com/zaxbysauce/zmem/issues/255)) ([b1a3b04](https://github.com/zaxbysauce/zmem/commit/b1a3b0488d84dcdce6596ef30df5766a8b913849))
* **store:** purge feedback round 3 — episode-evidence junction guard, pre-flight out-dir refusal, honest shared-fragment semantics (issue [#255](https://github.com/zaxbysauce/zmem/issues/255)) ([1bb9ca0](https://github.com/zaxbysauce/zmem/commit/1bb9ca0575bd7cc88b4e9c1621c7bfa48f7ef014))
* **store:** purge final-critic round — remove dead duplicate strip loop; keeper-residue contract tests (issue [#255](https://github.com/zaxbysauce/zmem/issues/255)) ([e2590fc](https://github.com/zaxbysauce/zmem/commit/e2590fcf7a9aad8702f9f2627398819ac198e7fc))
* **store:** purge review round — empty-chain binding safety, lock-token refusals, schema-DDL needle exclusion (issue [#255](https://github.com/zaxbysauce/zmem/issues/255)) ([b91fc76](https://github.com/zaxbysauce/zmem/commit/b91fc760476db34cc9b5c945750a144b5cb77cb7))
* **store:** purge review round 2 residuals — full-content needle vs schema DDL, docstring ladder (issue [#255](https://github.com/zaxbysauce/zmem/issues/255)) ([db363a3](https://github.com/zaxbysauce/zmem/commit/db363a375049fdffe861b8d6e3d529c8238381d9))
* **store:** reject blank writes and refine contradiction notices ([#553](https://github.com/zaxbysauce/zmem/issues/553)) ([894f7c8](https://github.com/zaxbysauce/zmem/commit/894f7c80ba7f0b7c35d1c4beecdc91d3e195d4c2))
* **store:** restartable first open, validated rolling-back restore, write-lock revalidation ([#506](https://github.com/zaxbysauce/zmem/issues/506) [#504](https://github.com/zaxbysauce/zmem/issues/504) [#507](https://github.com/zaxbysauce/zmem/issues/507)) ([#541](https://github.com/zaxbysauce/zmem/issues/541)) ([1bd01d1](https://github.com/zaxbysauce/zmem/commit/1bd01d13e34b638bd13f8612a0e82176e2c09335))
* **store:** retire stale procedures and preserve offline revisions ([#572](https://github.com/zaxbysauce/zmem/issues/572)) ([#579](https://github.com/zaxbysauce/zmem/issues/579)) ([9830a1e](https://github.com/zaxbysauce/zmem/commit/9830a1eba6e9e03abbc96e163fa32967e6da0e3e))
* **store:** review round 5 — honest scrub-retry report, soft episode_evidence skip for deny-listed evidence, dangling-predecessor walk ends (issue [#255](https://github.com/zaxbysauce/zmem/issues/255)) ([8f3dd55](https://github.com/zaxbysauce/zmem/commit/8f3dd55454579458a9d48140a48676667147fa9b))
* **store:** scope the mixed-batch clean claim when a deny-listed id rides along (review round 5 residual) (issue [#255](https://github.com/zaxbysauce/zmem/issues/255)) ([c21b7a2](https://github.com/zaxbysauce/zmem/commit/c21b7a26ef43280376be8fca95ae7989ed9594a1))
* **store:** thread _fence_id through the recent-memory injection lane (issue [#137](https://github.com/zaxbysauce/zmem/issues/137) followup) ([519820e](https://github.com/zaxbysauce/zmem/commit/519820e88b71ecd0746341bd1d342b17655d19c9))
* **test:** final-critic r1 corrections — base-stable C3 fold guard, artifact honesty (issue [#472](https://github.com/zaxbysauce/zmem/issues/472)) ([c9ea43f](https://github.com/zaxbysauce/zmem/commit/c9ea43f5a1344f286fd8844be6a97fb248d3d2b8))
* **tests:** bind the emit-time injection-filter invariant to the [#474](https://github.com/zaxbysauce/zmem/issues/474) seam shape ([695fe8d](https://github.com/zaxbysauce/zmem/commit/695fe8dc00f9b1a94deb970678b99506e55fbaca))
* **tests:** CI round — store-guard gates on the default store FILE (CI lanes mkdir ~/.zmem as a side effect), -m unittest sys.path shims for the MCP-step trio (PR [#410](https://github.com/zaxbysauce/zmem/issues/410) review follow-up) ([7e6ffc3](https://github.com/zaxbysauce/zmem/commit/7e6ffc3870128fc85510f789858d9599cea7f654))
* **tests:** CI round 2 — shim the vec-gated -m unittest sextet (third seam instance), add test_unittest_seam_coverage structural guard parsing ci.yml (issue [#244](https://github.com/zaxbysauce/zmem/issues/244)) ([6cda99d](https://github.com/zaxbysauce/zmem/commit/6cda99d01a12d4e3ee9abc84a6e088d88163a4ef))
* **tests:** CI round 4 — store guards inert on ephemeral CI runners (CI/GITHUB_ACTIONS carve-out); a windows python suite had created the runner's disposable ~/.zmem/store.sqlite before the node lane (issue [#244](https://github.com/zaxbysauce/zmem/issues/244)) ([b2db365](https://github.com/zaxbysauce/zmem/commit/b2db3658d5439e0d214d0f83afed63a1df4e8ee2))
* **tests:** disclose the [#474](https://github.com/zaxbysauce/zmem/issues/474) seam's read-only identity probes in the two tier-refusal zero-SQL pins ([b8870ae](https://github.com/zaxbysauce/zmem/commit/b8870ae23e03c7af8f69248b8f575e058f9e175a))
* **tests:** final-critic round-4 actions — truthy-only CI carve-out values (CI=false keeps guards armed), carve-out pin tests, guard docstrings (issue [#244](https://github.com/zaxbysauce/zmem/issues/244)) ([a669b07](https://github.com/zaxbysauce/zmem/commit/a669b0750d03153042998a05df53d783319b10ee))
* **tests:** POSIX direct-exec smoke passes --help (bare ./store.py is a usage error, rc 2 — the shebang itself was proven working by the run) ([6559692](https://github.com/zaxbysauce/zmem/commit/65596921a5d6cb9f1d7c14622765e35cac5e6068))
* **tests:** reviewer round 1 — guard below __future__ in docstring-less files, -m unittest sys.path shim in test_training_views, JS require below use-strict (5 files), census line-anchored + wires test_rescan_and_hindsight_import (issue [#244](https://github.com/zaxbysauce/zmem/issues/244) review findings F1-F4) ([6a9bcc3](https://github.com/zaxbysauce/zmem/commit/6a9bcc3ecdc5444decce783434d7385ed5653e91))
* **tests:** reviewer round 2 — move store-guard require below use-strict in test_native_replace.js and test_t08_broker_remote.js (round-1 F3 residual) ([3a48823](https://github.com/zaxbysauce/zmem/commit/3a4882340fd2a8006f60762c15473f6236531ffc))
* **tests:** the [#474](https://github.com/zaxbysauce/zmem/issues/474) seam's read-only identity probes are disclosed in the as_of fail-closed pin ([2696d3b](https://github.com/zaxbysauce/zmem/commit/2696d3bdc19a7b2bd37059259651ef55a66a19c0))
* **tests:** wire 4 sibling [#409](https://github.com/zaxbysauce/zmem/issues/409) store-touching test files into the [#244](https://github.com/zaxbysauce/zmem/issues/244) isolation guard (census-caught); retarget companion — deepseek canary report version binding 0.127.0 -&gt; 0.128.0 ([1008a9b](https://github.com/zaxbysauce/zmem/commit/1008a9b7a9216ea80f514016a65cfb81118112d0))
* **training:** close export review findings ([4a51572](https://github.com/zaxbysauce/zmem/commit/4a5157218d9aef301a2fe47108399ea00e1f55b4))
* **training:** close review findings and integrate current main ([f55e6b5](https://github.com/zaxbysauce/zmem/commit/f55e6b5d3193c824415bb26453dad5c3203ef99f))
* **training:** harden Hermes capture correlation ([a36017e](https://github.com/zaxbysauce/zmem/commit/a36017ed967cbba3eb653fdd4807d9131d383502))
* **training:** preserve session cadence JSON contract ([744b154](https://github.com/zaxbysauce/zmem/commit/744b154459c6b2e4881a041d3711eeb831a52c23))
* **training:** preserve session cadence JSON contract ([f5a8c14](https://github.com/zaxbysauce/zmem/commit/f5a8c143b6af122993cbe24b4ed8dbc86f9be572))
* **training:** resolve capture and exporter review findings ([8a4a479](https://github.com/zaxbysauce/zmem/commit/8a4a47922abc75772d5daf02bc7db74cfe3a7855))
* **training:** separate acknowledgement history from consent ([#664](https://github.com/zaxbysauce/zmem/issues/664)) ([27ac8f0](https://github.com/zaxbysauce/zmem/commit/27ac8f090a42144f5f806a7c24768d64aae342cf))
* **windows:** preserve UTF-8 across launcher hook pipes ([#522](https://github.com/zaxbysauce/zmem/issues/522)) ([7d4734a](https://github.com/zaxbysauce/zmem/commit/7d4734a09e035b94c3ef183f43e561ba21d5c71c))


### Performance Improvements

* **memory:** speed up the plain SQLite embedding check ([#668](https://github.com/zaxbysauce/zmem/issues/668)) ([95366dc](https://github.com/zaxbysauce/zmem/commit/95366dce1d76ee6d78497bab8d21387a14dfef30))

## [0.174.1](https://github.com/zaxbysauce/zmem/compare/v0.174.0...v0.174.1) (2026-12-19)


### Bug Fixes

* **closeout:** harden the session identity registry (issue [#608](https://github.com/zaxbysauce/zmem/issues/608)) ([#687](https://github.com/zaxbysauce/zmem/issues/687)) ([1e6f31f](https://github.com/zaxbysauce/zmem/commit/1e6f31f9bec1440b7473d5a3fc5efb9820c4604b))

## [0.174.0](https://github.com/zaxbysauce/zmem/compare/v0.173.1...v0.174.0) (2026-12-18)


### Features

* **memory:** add the structured reembed --check --json census ([#609](https://github.com/zaxbysauce/zmem/issues/609)) ([#684](https://github.com/zaxbysauce/zmem/issues/684)) ([ec7f6db](https://github.com/zaxbysauce/zmem/commit/ec7f6db596ccdfcac4bd3df2c4bc666c7fd59585))

## [0.173.1](https://github.com/zaxbysauce/zmem/compare/v0.173.0...v0.173.1) (2026-12-17)


### Bug Fixes

* **eval:** roll back grouped scorecard outputs ([#672](https://github.com/zaxbysauce/zmem/issues/672)) ([22caea7](https://github.com/zaxbysauce/zmem/commit/22caea7280158b7d28170a0abecd8be88ee60de0))
  Recoverable injection or replay write failures, and invalid comparison
  baselines, leave requested scorecard output files unchanged (#663).
* **release:** make release preparation reproducible and fail-closed ([#676](https://github.com/zaxbysauce/zmem/issues/676)) ([8a6de14](https://github.com/zaxbysauce/zmem/commit/8a6de14f2725ea63eb376d9a7648618066fdca3b))

## [0.173.0](https://github.com/zaxbysauce/zmem/compare/v0.172.0...v0.173.0) (2026-12-16)


### Features

* **inference:** add Windows DirectML for managed providers ([#675](https://github.com/zaxbysauce/zmem/issues/675)) ([cf67b90](https://github.com/zaxbysauce/zmem/commit/cf67b9090025a8b2650281f2fdcbd4e7dd80224f))
  Adds an opt-in Windows DirectML backend for managed embeddings and
  reranking, validated on NVIDIA RTX A1000 without changing model-space identity.


### Bug Fixes

* **cli:** report prefetch acknowledgement failure stages ([#678](https://github.com/zaxbysauce/zmem/issues/678)) ([c6acbd8](https://github.com/zaxbysauce/zmem/commit/c6acbd815da876581ad3f7e6aee7c5c8660fd113))
* **inference:** import managed_provider eagerly in the DirectML selector ([#681](https://github.com/zaxbysauce/zmem/issues/681)) ([2de5ea8](https://github.com/zaxbysauce/zmem/commit/2de5ea8b3ccc3f0da115f9510a1ff4cb28ba629a))
  Callers that import `embeddings` and then drop the scripts directory from
  `sys.path`, such as the host canary and the eval scripts, no longer report
  the vector lane as `imports_missing`.
* **sqlite:** read retained WAL in source lookups ([#673](https://github.com/zaxbysauce/zmem/issues/673)) ([20da64b](https://github.com/zaxbysauce/zmem/commit/20da64bd67cafe4d0b874696855fb7761edcb57d))
  Source lookups used by capture and Hermes can read committed SQLite WAL
  rows with a bounded wait (#669). Stable, quiet stores stay sidecar-free.
  Reflection hooks only skip when a lesson exists in their own namespace.
  Lookups against an exclusively locked rollback-journal store exit 1 with
  no Boolean result. Reflection continues with its usual eligibility checks
  and Hermes proceeds without a confirmed prior lesson. Remote Stop capture
  preserves reports without a session ID and uses length-prefixed
  `session-stop:v1:` refs where legacy delimiters could confuse parent and
  subagent reports. Local Stop and SubagentStop use the same keys as the hub
  and translate pending handoffs before rendering them. Historical ambiguous
  references can lead to one fresh capture under the new key. Closeout
  attributes versioned references to the full session ID.

## [0.172.0](https://github.com/zaxbysauce/zmem/compare/v0.171.1...v0.172.0) (2026-12-15)


### Features

* **eval:** add versioned evidence scorecards ([#658](https://github.com/zaxbysauce/zmem/issues/658)) ([87a9b1d](https://github.com/zaxbysauce/zmem/commit/87a9b1d95b664766937763162bdec3000adb2f39))
  Scorecards are opt-in and record explicit evidence coverage, rendered support,
  comparable input fingerprints, and local score rows (#621).
* **memory:** add a scoped PostgreSQL embedding census ([#660](https://github.com/zaxbysauce/zmem/issues/660)) ([51e1dd6](https://github.com/zaxbysauce/zmem/commit/51e1dd627b30297997ab3991cf96f9f185aaaf54))
* **memory:** explain recall support and evidence ([#619](https://github.com/zaxbysauce/zmem/issues/619)) ([#667](https://github.com/zaxbysauce/zmem/issues/667)) ([4964195](https://github.com/zaxbysauce/zmem/commit/49641958f4240466ba7d4472c75b9b7a134abf49))
  Explicit JSON recall can report which retrieval lanes ran, whether a row has
  direct or contextual support, and which sources or linked evidence still need
  checking. Diagnostics are available in the local CLI and SQLite Hermes recall
  tools, including `recall --explain`. They count toward bounded response budgets.
  Hermes reports live source-file availability as unknown when a reference is present.


### Bug Fixes

* **knowledge:** index captures atomically and recall verified notes by default ([#638](https://github.com/zaxbysauce/zmem/issues/638)) ([a62a74a](https://github.com/zaxbysauce/zmem/commit/a62a74a5ad3b97b269a05a0335738ee599fd6bb6))
  Captures verify generated embeddings against an existing vector index before
  commit. If the index cannot load, capture, advance, and relink roll back.
  Quarantine still works. Offline captures without embeddings need re-embedding
  for semantic retrieval. Default hybrid recall admits verified references
  below the normal confidence floor at cosine similarity of at least 0.25.
  References retain their untrusted label, normal confidence and trust scoring,
  and explicit confidence filters. Prompt delivery also requires the configured
  cosine floor, which defaults to 0.50.
  Managed embeddings use the screened summary and readable key. Back up an
  existing managed store before refreshing older vectors with
  `store.py reembed --all --profile managed --confirm`. Update every reader
  and writer before switching profiles and follow the
  [managed provider guide](docs/MANAGED-VECTOR-PROVIDERS.md).
* **training:** separate acknowledgement history from consent ([#664](https://github.com/zaxbysauce/zmem/issues/664)) ([27ac8f0](https://github.com/zaxbysauce/zmem/commit/27ac8f090a42144f5f806a7c24768d64aae342cf))
  Acknowledgement replay preserves the original receipt and reports current
  capture consent separately. Export publication serializes with revocation
  and rejects stale inputs before replacing the previous generation (#622).


### Performance Improvements

* **memory:** speed up the plain SQLite embedding check ([#668](https://github.com/zaxbysauce/zmem/issues/668)) ([95366dc](https://github.com/zaxbysauce/zmem/commit/95366dce1d76ee6d78497bab8d21387a14dfef30))

## [0.171.1](https://github.com/zaxbysauce/zmem/compare/v0.171.0...v0.171.1) (2026-12-15)


### Bug Fixes

* **recall:** bound native vectors and managed GPU startup memory ([e354cc2](https://github.com/zaxbysauce/zmem/commit/e354cc294993b3692808b42dc09873d90dceab47))

  Normal recall loads SQLite's native vector extension directly and reduces
  managed GPU startup allocation. `rekey-namespace --map` refuses to apply
  changes if an installed sqlite-vec package cannot load its extension.

## [0.171.0](https://github.com/zaxbysauce/zmem/compare/v0.170.0...v0.171.0) (2026-12-14)


### Features

* **fleet:** resolve uncertain PostgreSQL captures ([#655](https://github.com/zaxbysauce/zmem/issues/655)) ([0ae37a3](https://github.com/zaxbysauce/zmem/commit/0ae37a351c73d55bb56004e84444f0aae458504b)), closes [#616](https://github.com/zaxbysauce/zmem/issues/616)
  Adds a scoped read-only lookup by client operation ID, with rollout and
  rollback guidance for the optional resolver grant.

## [0.170.0](https://github.com/zaxbysauce/zmem/compare/v0.169.1...v0.170.0) (2026-12-14)

### Features

- Add managed SQLite setup status and explicit empty-store enrollment through
  `store.py init --json` and `store.py init --enroll` (#610).
- Add revision-checked corrections for local SQLite memories. A correction replaces the observed revision, preserves its predecessor, and returns the same successor when retried with the original operation ID (#612).
- Expose opt-in `add_outcome` for CLI JSON, MCP, and Hermes. It distinguishes stored, folded, replayed, and unconfirmed writes while preserving the default response (#611).
- Publish the active MCP operation map and report broker delivery and authority acknowledgements through bounded doctor diagnostics. Hermes checks advertised support before an explicit remote acknowledgement (#613, #615).
- Serve the configured managed model space to consumers: the hub handshake and
  snapshot payloads carry a `provider_space` descriptor (plus the configured
  reranker's identity under `provider_space.reranker`, null when unconfigured),
  doctor and `embedding-health --verify` re-verify the enrolled backend on
  demand, stats and `reembed --check` report index membership per model revision
  (answering even when the native index is absent; the per-revision blob output
  of `reembed --check` appears only when the native index is absent), and `eval_locomo
  --embedding-profile` compares providers on identical tasks with per-arm
  latency, memory, and ingest/setup costs (#558). Without `--model-dir` or
  `--embedding-profile`, the hybrid arm now defaults to the artifact-free `fake`
  profile (flagged `semantic: false` on the arm record), so those results are
  not comparable with earlier runs, where hybrid was unavailable.
- Let `eval_locomo --rerank` score the hybrid arm's rendered set through the
  configured managed reranker as a distinct scored outcome; the arm record
  separates requested/enabled/executed/partial reranker state and names the
  executed identity only when scoring applied (#558).

- `store.py reembed --check` on a store whose native vector index is absent
  now prints a per-revision blob census marked `native_index_absent` and exits
  0; it previously refused with "memory_vec table/runtime is unavailable" and
  exited 2. Scripts that relied on exit 2 to detect a missing native index
  should match the `native_index_absent` marker instead (#558).

* **memory:** add bounded evidence preview pages ([#620](https://github.com/zaxbysauce/zmem/issues/620)) ([#640](https://github.com/zaxbysauce/zmem/issues/640)) ([ca8654d](https://github.com/zaxbysauce/zmem/commit/ca8654d37d57b773c062b691321783ebdaf635de))

  Add opt-in response budgets and continuation cursors for interactive SQLite
  list and recall. Bounded pages are previews and never update retrieval or
  delivery counters (#620).

### Bug Fixes

- Default host-canary scratch stores use a temporary directory under the OS temp
  root and are removed on exit; explicit `--data-dir` locations are preserved.
- Each Hermes host-canary lane now seeds its isolated store with one row and
  passes only on delivery evidence written after the probe began (an injection
  decision line, or a new or changed delivery ledger). Session registrations,
  store-open timing and operation-ring entries no longer count as delivery.
- Doctor skips Claude native-memory checks when Claude Code is absent, and warns
  about empty or incomplete host-cache release directories using each release's
  inventory (inventory limitations are disclosed in the diagnostic).

* **closeout:** verify the session id before recording a closeout ([#607](https://github.com/zaxbysauce/zmem/issues/607)) ([f02eb6e](https://github.com/zaxbysauce/zmem/commit/f02eb6eb40b227ec40f70b6b366c84b212702ecc))

  Verify a closeout's session id against a session registry written on
  every host's own session start, so an id that never belonged to a
  session cannot record a closeout. The refusal names the remedy that
  works (restart or resume the session), and the Stop gate reports that
  cause instead of claiming receipts are missing, bounding the identity
  case at three blocks before it degrades to advisory.

## [0.169.1](https://github.com/zaxbysauce/zmem/compare/v0.169.0...v0.169.1) (2026-12-12)

### Bug Fixes

* **deepseek:** scrub Windows short-name paths from canary evidence ([#604](https://github.com/zaxbysauce/zmem/issues/604)) ([6ccb61e](https://github.com/zaxbysauce/zmem/commit/6ccb61e841909cc1a9452c7f8a04e23b92c61a95))

## [0.169.0](https://github.com/zaxbysauce/zmem/compare/v0.168.0...v0.169.0) (2026-12-11)

### Added

- Add an opt-in PostgreSQL hub for scoped passive recall, acknowledgement,
  session state, and ordinary MCP `add` and `recent` (#557).
- Credit SQLite passive recall when a reserved context delivery is acknowledged.
  Duplicate acknowledgements do not change the ranking counters (#557).

### Fixed
- Check that a remote hub supports both reservation and acknowledgement before
  requesting passive context. Reject acknowledgements for SQLite reservations
  cleared by PreCompact (#557).
- Keep idle SessionEnd read-only. Include rendered delivery receipts when
  purging memory from SQLite stores and backups (#557).
- Reject PostgreSQL association updates for unchanged memories and enforce the
  per-session cap on concurrent SQLite delivery reservations (#599).

## [0.168.0](https://github.com/zaxbysauce/zmem/compare/v0.167.1...v0.168.0) (2026-12-11)

### Fixed

- Rebuild managed embedding indexes in bounded batches, with per-store locking and recovery after interrupted writes (#594).
- Preserve complete retain instructions before same-line paste markers (#591).
- Retire the unpublished 0.167.2 candidate so the release publisher can continue (#597).

### Tests

- Isolate detached capture observer diagnostics (#595).

## [0.167.2] (2026-12-10)

This candidate was retired before publication (#597).


### Bug Fixes

* **memory:** keep complete retain text before paste markers ([#591](https://github.com/zaxbysauce/zmem/issues/591)) ([87b4ba0](https://github.com/zaxbysauce/zmem/commit/87b4ba0dfb9c678acb437d018ecc8ec8634be4c6))

## [0.167.1](https://github.com/zaxbysauce/zmem/compare/v0.167.0...v0.167.1) (2026-12-10)


### Bug Fixes

* **release:** reconcile draft publication and pending labels ([#590](https://github.com/zaxbysauce/zmem/issues/590)) ([3adb7fa](https://github.com/zaxbysauce/zmem/commit/3adb7fae1c2f14b82ebbeffda41670454588cdff))

## [0.167.0](https://github.com/zaxbysauce/zmem/compare/v0.166.0...v0.167.0) (2026-12-09)

### Added
- Allow a managed GPU reranking backend to pin `precision: "f32"` so reranker
  enrollments stay reproducible against the CPU reference. The field is primary
  reranker-only, verified against the compiled session, and restricted to the
  validated Arc Pro B50 device; older strict parsers reject configurations
  carrying the field, so share such configs only with consumers that include
  this change.
- Knowledge publication can use the existing managed embedding provider
  alongside the configured f32 GPU reranker
  ([#585](https://github.com/zaxbysauce/zmem/pull/585)).

## [0.166.0](https://github.com/zaxbysauce/zmem/compare/v0.165.0...v0.166.0) (2026-12-09)

### Added
- Add an opt-in foreground embedding worker supervisor with compatible-client
  sharing, bounded restarts and idle shutdown, and authenticated lifecycle
  control (#478).
- Opt-in managed vector providers bind hub embeddings and reranking to pinned
  model spaces. Operators can enroll local CPU, GPU, or authenticated remote
  backends and rebuild or roll back the live vector index (#558).
- Give identified local automatic captures durable SQLite custody when vector
  preparation is temporarily unavailable. Replay uses the current model and
  commits an idempotency receipt with the memory effect (#477).
- Detached local session maintenance replays one due capture when inference is
  idle. Native Hermes add and session-end tools can use verified host call
  identities for durable local custody (#477).
- Prepare content embeddings before SQLite write transactions, revalidate staged
  vectors before applying writes, and limit local write inference to one
  process per OS user. Re-embedding applies a validated snapshot atomically
  (#476).
- An opt-in foreground worker reuses verified MiniLM inference for local
  recall. Worker failure falls back to lexical recall, and writes keep the
  local embedding pipeline (#475).
- Local procedures can pin evidence from successful use and counterexamples,
  require approval of the exact rendered skill before installation, and archive
  stale or revoked copies while preserving operator edits (#513).
- Local session obligations can point to an existing memory and deliver it
  when a registered tool operation matches. SessionStart previews ready
  obligations without acknowledging them. Simple read events skip passive
  recall before the store starts (#514).
- Local terminal receipts distinguish acknowledged delivery from later
  same-session assistant citations. Capture with `ZMEM_SESSION_RECEIPTS=1`
  or `store.py delivery-clear --transcript`. Receipt weighting
  (`ZMEM_INJECT_RECEIPT_WEIGHTING=1`) and score-margin abstention
  (`ZMEM_INJECT_ABSTAIN=1`, `ZMEM_INJECT_MARGIN`) are opt-in. Abstention
  preserves decisions and constraints (#515).

### Changed
- Schema 20 (UPGRADE-REQUIRED): every `memory` row carries `state_rev`, a
  per-row state revision that one database trigger raises by one when a write
  changes its `trust_score`, `confidence`, `applied_count`, `violated_count`
  or `tags`. A change at the integer ceiling fails with
  `state revision exhausted`. Same-value writes,
  recall telemetry and rekeys leave the revision unchanged.
  `SUPPORTED_SCHEMA_VERSION` and `FORWARD_COMPAT_SCHEMA_VERSION` are both
  20. OPERATOR NOTE: a client whose forward ceiling is 19 refuses a v20
  store — update every zmem client that shares a store before the first
  v20 client opens it (`ZMEM_ALLOW_NEWER_SCHEMA=1` remains the stopgap). An
  export written before schema 20 carries no `state_rev` and reads as
  revision 0, so it no longer converges a local row forward even when its
  usage counters are larger; re-export it from an updated client (#503).

### Fixed
- Run convention-drift through a bounded read-only SQLite connection without
  loading the vector extension, creating a missing store, or leaving SQLite
  sidecars in the source directory (#583).
- Retire stale installed procedures after a committed apply-ops write folds
  into their source. Offline snapshots accept per-row revisions and continue
  to read payloads from older hubs (#572).
- Quoted and pasted correction examples are excluded by the shared capture
  rule. A genuine correction in an earlier part of the message can still be
  reviewed. A comma-less `no` directly after a quote on the same line is
  treated as commentary (#567).
- Writers that change the digest fields of an existing row (the ingest
  forward merge and dedup fold, a permitted ingest tombstone, the `update`
  dedup fold, the `episode-close` summary fold) now retire installed
  procedures backed by that row, as the `add` command already did (#568).
  An `ingest-jsonl` (either lane) on a connection that is already inside a
  transaction is refused with exit code 2 before the file is read; an import
  owns its transaction.
- Redact the value in a bare `pass` assignment at the start of a line.
  Mid-line status prose such as `all checks pass: ...` stays intact (#545).
- Trusted-source repair refuses credential labels in the source excerpt or
  the nearest nonblank line before or after it in the same source
  file or transcript message. A successful trusted-source
  apply warns that a later `rescan-secrets --apply` can redact the value
  again (#547).
- Both store import paths verify the staged schema before replacing the
  destination. Restore rebuilds the staged search index from all rows,
  retains aged leases owned by live writers, and reports leftover recovery
  stashes on the next store open. Use `purge --scrub-backups --strict-scrub`
  to receive exit 7 for restore forensic or work directories in the backup
  directory or restore stashes beside the live store. Stderr reports whether
  the live purge was applied, and late failures retain the JSON summary (#542).
- An authoritative `ingest-jsonl` import now converges a row that already
  exists locally instead of skipping it: when the exported row's
  `state_rev` is greater than the local row's, the exported counters,
  confidence, `trust_score` and tags replace the local values in one write
  and the row is relinked; an equal or lower revision, or a different
  content, namespace or type, merges nothing. Peer-supplied revisions are
  ignored. An open episode takes the exported close payload as
  one update. The stdout summary line is unchanged; merges are reported on
  stderr. A peer file can no longer land a `type: event` row (default lane:
  refused and counted in `peer_type_refused`; `--strict`: whole file
  refused), nor aim a `contradicts`, `supports` or `updates` link at a row
  it did not author (default lane: the edge is refused and counted in
  `authorship_refused`; `--strict`: whole file refused) (#503).
- The derived lanes apply one shared eligibility rule before they select.
  `export-pack` no longer spends a slot on an expired or `untrusted_web` row
  or on a credential-withheld row: it pages the namespace in a fixed order
  until it has the requested number of eligible rows, does not repeat the
  same content in the project and cross-project sections, and its header no
  longer names the local store path. `page refresh` drops expired and
  `untrusted_web` rows (directly and through a belief head) before ranking;
  training capture excludes them with the named reasons `expired` and
  `taint`; `promote` never offers such a row and `promote --id` refuses it
  (exit 2, nothing written). `promote-store` no longer carries an expired or
  `untrusted_web` row or anything that depends on it (expiry record, link
  edges, episode memberships), clears an episode summary that names one, and
  reports the exclusions in `--dry-run`. Round-trip exports and backups
  retain expired rows and their expiry records. JSONL and dataset exports
  now carry `state_rev`. A peer import always applies the `auto`
  secret policy; a peer value that cannot be redacted is refused with no
  copy written, not even to the quarantine ledger (#505).
- Operator commands no longer carry argument values as shell text. `update`
  accepts `--content-file FILE` and `--source-ref-file FILE`, read as strict
  UTF-8 with no newline translation (exit 2 before any write when the file is
  missing or not UTF-8); `--content -` keeps its stdin form. The `hygiene`
  action plan now targets each `signal=none` row with that row's own content
  (it previously substituted the grounded row's content), writes the content
  and the proof reference to `.owner`-marked UTF-8 sidecars beside the report
  (or in `$ZMEM_DATA`, or the temp directory — the first plain-ASCII path)
  and renders commands for the supported shells. A pre-existing
  file or marker that is not its own sidecar is refused. Restore's rollback
  hints are rendered per shell the same way. `purge --scrub-backups` no longer
  requires `--out-dir`: it scrubs the store's default backup directory
  (`$ZMEM_BACKUP_DIR`, else `<store dir>/backups`) and prints the directory
  first (#517).
- Local and remote store adds and updates now exit 2 for whitespace-only or
  Unicode format-only content. Queued blank operations return `bad_op` on
  apply, including previously queued adds. Secret rescan can still repair a
  historical blank row's metadata while carrying forward its exact content
  (#548).
- Conditional contradiction notices require two shared subject terms covering
  at least one fifth of the shorter token set. Generic workflow words and
  numeric-only tokens do not count (#551).
- **The repair lane's row-scoped exemptions are no longer dropped by
  the authoritative capture-policy evaluation.** `update_memory` evaluates
  the capture policy twice — a PRE-LOCK warning pass and the AUTHORITATIVE
  evaluation under the write lock — and only the first carried the repair
  lane's `exempt_values`, so an exempt value that survived beside a value
  being repaired was redacted anyway by the authoritative pass. Both
  evaluations now carry the exemptions.
- **The restore's staged copy is now CREATED inside its guarded block.**
  `tempfile.mkstemp` and the descriptor close ran before the guard, so a
  failure there escaped as a raw traceback and could leave a
  `.restore-stage-*` file behind unreported — the same leak class this PR
  closed for the private working copy. The creation is now inside the
  guard, and the guard's cleanup skips the staged file when it was never
  created.
- **`purge --scrub-backups` no longer writes THROUGH an alias in the
  backup tree.** The scrub rewrites each snapshot IN PLACE (the purge
  transaction and the VACUUM), so a symlink (or a Windows reparse point)
  standing in for a snapshot -- or a hard link to a file outside the tree
  -- had the delete and the rewrite land on a file the operator never
  nominated, OUTSIDE the sanctioned backup tree, while the scrub still
  reported "no residue". The scrub now REFUSES an aliased snapshot
  before it opens it, names the alias and its target, and the purge exits
  6 -- its own "backup scrub failed" channel -- because the flag's
  contract is completeness: an unscrubbed snapshot is never reported as
  clean. The refusal is per snapshot, so a legitimate snapshot beside the
  alias is still scrubbed. (swarm review F-016)
- **An interrupted first open is now restartable, a lost search table is
  rebuilt with every old row re-indexed, and 32 concurrent writers are no
  longer refused with a restore-blaming message** (issue #506). The v3 and
  v4 migration blocks guard each `ALTER TABLE` with the `table_info` probe
  (the v6-v12 idiom), so a first open killed inside either block resumes on
  the next open instead of dying on `duplicate column name`. The search-table
  DDL moved to module constants and `init_db` now runs a restart-safe
  recovery whenever `memory_fts` or any of its four shadow tables is missing
  (whatever the row count): drop the remnants, create the table and its
  triggers, run the FTS5 `rebuild`, all in ONE transaction with the mutation
  generation bumped — a kill rolls it back and the next open redoes it.
  `doctor` gains an `fts-index` check (graded `warn`, the derived-data
  convention) that reports missing index rows and names `rebuild-fts`, and
  the `fts` lane reports `degraded`/`fts-index-missing-rows`. The maintenance
  probe returns immediately when no maintenance lock file exists (the old
  probe acquired the exclusive lock, so concurrent writers serialized on it
  and the slower ones timed out being blamed on a restore that was not
  running), and a writer whose lease cannot be taken gets one clean
  `[zmem]` line and exit 2 instead of a traceback.
- **`restore --force` now rolls back automatically when it fails after
  replacing the live store: the store is re-installed from the pre-restore
  backup, which holds the store exactly as SQLite read it (including
  committed `-wal` writes). The destination is no longer opened before the
  swap. Sidecars are set aside instead of deleted, and their bytes, together
  with the main file, are kept in `<backup dir>/restore-forensic-<stamp>/`.**
  Note: if a stale `-wal` was beside the store, its rows are in that
  rollback just as any open would have shown them; the forensic directory
  holds the checkpoint-only file. (issue #504) The incoming snapshot is
  staged on a private copy and PROVEN before the swap: integrity, identity,
  migration to the running schema, and a semantic required-shape proof
  against a fresh store built by the same code (objects including
  `sqlite_autoindex_*`; every table compared element by element with
  SQLite's ASCII-only identifier semantics and column keys cross-checked
  against `PRAGMA table_xinfo`; the search table's declaration and the
  search triggers exactly; extra indexes and triggers refused at or below
  the supported stamp; the search index proven complete and usable —
  rowid sets, a tokenizer-fed lexical probe, and a rolled-back round trip
  through the triggers — with damaged derived index data healed by one
  rebuild and wrong definitions refused). Any error after the swap rolls
  back per the destination's prior state (non-empty: the safety copy is
  re-installed and re-verified; missing: the destination is absent again;
  empty: 0 bytes again); a rollback that itself fails prints the
  manual-recovery lines and never the words `rolled back`.
- **Consolidation and `update` no longer write from reads taken before
  their write lock** (issue #507). The consolidation cluster transaction
  opens with `BEGIN IMMEDIATE`, the keeper and every admitted neighbour are
  re-read under the lock with a compare-and-set over every decision field
  (namespace, content, tags, type, confidence, signal, taint, source_ref,
  embedding, embedding_model, ingestion_ts — recall telemetry exempt), the
  tombstone is conditional on the row still being live, and a cluster that
  absorbed nothing rolls back with no `consolidated_at` stamp. `update`
  derives every inherited value, guard, capture-policy decision and derived
  field ONCE, from the row read under the write lock, after the existing
  drift refusals have compared that row with the pre-lock snapshot.
- **The store-recovery paths are now atomic where they were not.** The
  search-index surgery recreates the whole search table in ONE transaction:
  a failure or a kill between the DDL and the rebuild now rolls the
  recreate back and the next open heals the store — instead of leaving
  every search object present with an EMPTY index that the recovery gate
  (which only rebuilds a MISSING object) would never repair, so the rows
  stayed unsearchable until a manual `rebuild-fts`. A consolidation run
  that loses the write lock at its first write now rolls its transaction
  back before it returns, so the next caller does not trip over an open
  transaction. Every line of the RESTORE COMMAND's own output that echoes
  snapshot- or store-derived text is escaped — the ONE exception is the
  manual-recovery line, which is a copy-paste command and therefore keeps
  the path byte-exact (and shell-quoted) — so a crafted snapshot cannot
  inject terminal control bytes into the operator's terminal. The restore
  also runs the store's MIGRATION over the restored copy, and that code's
  own output is outside this guarantee: an executed probe
  (`repro/namespace-echo-probe.txt`) shows the migration's namespace echo
  prints the OPERATOR'S OWN configured keys, never a namespace read out of
  the store, so a crafted snapshot cannot inject control bytes through it
  either. The restore's working directory (a
  byte copy of the live store) is now owner-only hardened like the forensic
  directory beside it, on a best-effort basis: a filesystem that cannot
  harden must not break the restore, so the hardening call is made and a
  failure to harden does not abort it.

- **Session closeout follows the user's request and the resolved store.**
  The gate tracks each armed request, records false-trigger releases,
  and checks session ownership and review actions. SessionStart now adds the
  closeout session and namespace to its first memory payload. Queue output
  redacts flagged text while preserving checked clean text, and global
  memory readback queries `user:global` directly.
  ([#529](https://github.com/zaxbysauce/zmem/issues/529),
  [#543](https://github.com/zaxbysauce/zmem/issues/543))
- **Store opens skip content-normalization scans on clean stores.** Existing
  stores repair stale values in bounded batches across opens. The doctor
  report shows catch-up progress, and store-open timings are written to
  `ops/store-open.jsonl`. Schema-lock waiters reclaim locks from dead owners
  during the same wait, pre-tool recall keeps lock waits within its hook
  budget, and restore waits for active store opens before replacing the
  database. Update older plugin copies that share the same store to remove
  their per-open scans. ([#546](https://github.com/zaxbysauce/zmem/issues/546))
- **Pre-tool recall no longer injects unrelated lessons before plain
  read-only commands.** The pre-tool query was the raw command text, so
  `ls`, `cat`, `sed -n '1,40p'`, path fragments and heredoc bodies matched
  stored lessons by accident. The local hook path now builds the query from
  the operation only: read-only inspection segments are dropped, absolute
  paths reduce to their basename, and a command with nothing left gets no
  injection (reported as `empty-pool`) unless a file-shaped token in it
  still justifies a lookup. The filter keeps the whole command
  whenever it cannot prove a segment is read-only: any data flowing into a
  kept command (pipe, heredoc, here-string, stdin file), inline interpreter
  code, process substitution, unbalanced quotes, or an unparsable shape. The
  checkpoint detector still runs on the full command, so a checkpoint
  command (for example `git push -f`) inside the detector's existing
  150-character window keeps its hazard recall. A `#` is never treated as a comment
  (a plain comment line no longer hides the commands after it), a `>& word` redirect
  counts as a file write, command substitution inside a heredoc body,
  here-string or redirect target keeps the command, and a backslash-escaped
  quote is not judged.
  `ZMEM_PRETOOL_SANITIZE=0` restores the raw query. Scope: the local hook
  path only; the fleet broker and the OpenCode bridge do not pass the tool
  input and are unchanged. Noise from `git status`, `grep`/`rg` and inline
  scripts is deliberately not filtered.

- **The restore now reports a working copy that survived its cleanup.**
  The private safety copy the restore makes of the live store holds
  PLAINTEXT store and WAL bytes, and its removal is best-effort — so on a
  locked file (the common Windows case) the directory used to survive
  with nobody told. A directory nobody is told about is a directory
  nobody removes. The restore now checks the removal's outcome and, when
  the directory survived, records it DURABLY — a `RESTORE-LEFTOVER.txt`
  marker inside the surviving directory, beside the bytes it holds — and
  reports its exact location and what it holds, at the moment the restore
  happens, not only if a later `purge --scrub-backups` happens to run.
  Neither the record nor the warning can fail silently: a restore that
  cannot report a surviving plaintext copy does not report success. The
  record and the warning cover each other -- only if BOTH fail does the
  survivor become unknowable, and then the restore fails rather than
  reporting success -- and the staged copy (which holds the snapshot) is
  cleaned up even when the report raises.

- **The restore's required-shape proof now parses a table definition
  the way SQLite parses it.** Before the staged copy of a snapshot may
  replace the destination, the proof compares that snapshot's schema
  against a freshly built store, token for token. Its tokenizer
  normalized every numeric literal through `float`, so a column's
  `DEFAULT 0` (an INTEGER) and `DEFAULT 0.0` (a REAL) compared EQUAL --
  SQLite stores them as different values -- and two integers one unit
  apart (`9007199254740992` and `9007199254740993`) collided as well. It
  also ended a backtick-quoted identifier at the first backtick, while
  SQLite reads a doubled backtick as an escaped one, so `` `a``b` `` is
  the ONE identifier `a`b`. A snapshot whose required column's default
  differed in kind, or by one unit, could therefore pass the proof and
  replace the destination with a store of the wrong shape. The tokenizer
  now keeps SQLite's own kind (INTEGER or REAL) with an EXACT value --
  the proof still normalizes numbers BY VALUE, so `007` and `7` compare
  equal, as before -- and reads a doubled-backtick identifier as the one
  identifier SQLite sees. (issue #542 AC6)

- **The release gate now refuses a CHANGELOG that carries an unresolved
  merge marker** (PR #541). A merge whose conflict is resolved by
  RECONSTRUCTION can leave the conflict MARKERS in the file beside the
  reconstructed content, and the CHANGELOG ships to users. This PR's own
  merge of `origin/main` reconstructed the union of both sides' notes
  correctly and still left the three marker lines in place; nothing else
  in the gate could see them, because the heading contract reads only
  release headings and the drift gate asks only whether the section
  carries content. The gate now reports the line number and the marker
  and fails, in both the default release path and the per-PR
  unreleased-drift path, and the shipped CHANGELOG is marker-free.

- **Prompt-assertion partition: sentence-scoped negation, multi-focus orthogonal drop, moment allow-list, rescue count after admission** (issue #530).
  The partition now splits a stored row into sentences before applying
  negation/hypothetical gating. Multi-focus prompts apply the orthogonal
  drop per the documented rule. The partition runs only on documented
  moments (`user_prompt`, `subagent`); `pretool` is refused by an allow-list.
  The bridged zero-hit fallback applies the same partition. Rescue count
  (`attribute_rescued`) is computed from delivered rows only.

- **Post-stamp content_norm heal lane now heals undecodable non-NULL norms** (issue #538).
  The heal lane previously skipped a non-NULL `content_norm` whose bytes
  were not valid UTF-8. It now compares raw bytes for both cells and both
  storage classes, healing the row to the canonical normalize of its content.

- **Stale non-NULL content_norm rows now heal on every open** (issue #533).
  The one-shot 163 verification lane's stamped early return left a STALE
  non-NULL `content_norm` row planted by a raw external sqlite3 writer
  unhealed forever (wrong for every content_norm-keyed dedup/re-rank
  window). The unmarked post-stamp lane from #527 now heals BOTH shapes —
  NULL and stale non-NULL — in one batched keyset scan with the same
  never-raise, zero-write-on-clean-stores, compare-and-update discipline,
  and no new marker. Disclosed cost — the scan reads and normalizes every
  row's content on every open, so it is O(total content bytes) and scales
  with store CONTENT SIZE, not row count. At 50k rows, median of 5 opens
  (this host; CI is faster): stamped ~300 ms / unstamped ~620 ms for ~70-char
  content, ~760 ms / ~1.56 s for ~500-char, ~1.43 s / ~2.92 s for ~1.1 KB.
  UNSTAMPED stores (which includes every CLEAN store — the 163 stamp only
  rides an actual heal) run two full passes per open until a heal lands the
  stamp; stamped stores run one. At the ~1.1 KB/row shape an unstamped
  50k-row open is ~3 s, and the schema lock (~15 s) is held for the whole
  open, so concurrent unstamped opens queue behind it — three ~1.1 KB/row
  unstamped opens serialize to ~8.8 s, past the ~8 s store budget. The
  full-scan-every-open design is out of scope for this issue; reducing the
  cost by bounding or prefiltering the scan is a proposed improvement, not
  yet tracked.
- **URL-scheme credential redaction is now linear on adversarial input**
  (issue #535). The legacy pattern
  `(?i:(?<![A-Za-z0-9_])[a-z][a-z0-9+.-]*://)[^\s:/@]+:([^\s@]+)@` was
  quadratic on punctuated and scheme-chain input (12.3 s for `'a.'*32768`
  at the 65,536-char capture cap), reachable by untrusted CLI/ingest
  content before the size cap. It is replaced by a single-pass scanner
  occupying the same registry slot (exact legacy match set — spans,
  outputs, detection counts, Unicode case-folds, raw-colon and long
  passwords all redacted as before — with zero consumer changes), made
  linear by a memo a backtracking engine cannot express: a failed
  password scan proves no `@` exists before the next whitespace, so later
  attempts inside that region fail in O(1). Worst observed at the cap:
  72 ms (was 12.3 s).
- Read-only snapshots now compare database copies with streaming hashes so companion note reads use bounded comparison memory on large stores.
- Memory-type admission on the typed operation lane: `apply-ops` add/capture/update ops with an out-of-vocabulary type are now refused per op with `error=invalid_type` (the batch continues); historical out-of-vocabulary rows can no longer blank the passive injection surfaces (recall and SessionStart skip them with a one-time warning while plain recall still serves them), and the scorer, the pool filter, and the `apply-ops` admission gate now read ONE vocabulary (`schema_meta.allowed_types()`, the #172 gate - read once per tier, not once per scored row; the CLI and sync writers keep their static type list, unchanged). The admission gate runs BEFORE the identical-content replay fold, so an out-of-vocabulary type is refused even when the content is a replay (issue #510).
- Untrusted-content fence boundaries are now per-render token markers with renderer-side escaping of every fence-shaped token in stored text - stored delimiters can no longer alias or forge a delivery boundary on any lane (recall, prefetch, evidence over both transports, the degraded hermes renderer, and the session-start trim path) (issue #511). The escape covers EVERY rendered field (content, source_ref, tags, namespace, type, signal, confidence, and the header), and the session-start trim closes the fence that SURVIVES the cut - the appended closer carries the surviving opener's token. The canonical literal is no longer emitted: out-of-tree consumers must accept the `:<token>` form (the legacy canonical form still parses). `ZMEM_FENCE_TOKEN` pins the token for deterministic fixtures (a pin outside the shared `[0-9A-Za-z]{1,32}` grammar is ignored and a fresh token is minted), it is keyed into the recall-reuse fingerprint, and a replayed envelope re-mints it so two deliveries never share boundary bytes (unless the token is PINNED, which is the documented deterministic fixture seam).
- Delivery acknowledgement now requires complete rows: a budget-clipped protected row renders (the #116 truncated-not-dropped contract) but is never recorded delivered and never suppressed, so a same-session retry with sufficient budget delivers the complete row exactly once (issue #501). A clipped row is never RECORDED, so it re-renders on every prompt - the admission now bounds the FIRST clipped protected row's slice (half the free budget; each further clipped row is held to a minimal stub, so the clipped aggregate is at most half the free budget plus one minimal stub per additional clipped row) and leaves room for the largest normal row, so a recurring clipped row cannot starve the rows that fit; a protected row that fits keeps its whole form, a clipped one keeps a maximal clip within that budget and never less than a minimal stub (the #116 truncate-never-drop contract), and it is dropped and counted only when even a minimal stub does not fit. At the boundary - a protected row's minimal stub and an individually deliverable normal row that cannot both fit in one prompt - the protected row keeps its stub (issue #116 priority) on that prompt, so the normal row is skipped on that prompt. The wait does not necessarily last the session: the selector records the clipped protected rows in a per-session, identity-keyed sidecar, and on a LATER prompt - on both the query and the query-less lane - a recorded row that still cannot be delivered whole yields the budget, and the yield is KEPT only when the settled admission then contains at least one normal row - otherwise the deferred rows keep their stubs and nothing is blanked (the cheap pre-check that a normal row fits the remainder is a fast path, not the guarantee). The rule is a NET GAIN: the yield survives only when every protected row the no-defer pass admitted (whole or as a stub) is still delivered and a normal row is admitted that the other pass did not admit - otherwise the no-defer admission is used unchanged. The sidecar stamps each id separately, so a row expires on its own age (an abandoned session's state reads as empty), the terminal path clears it, and the write re-checks the terminal marker under the delivery lock so it cannot be resurrected. The record is fail-open: a lost write costs one extra stub render, so the next prompt keeps the stub rather than losing a row. Before #501 the clipped row was acknowledged after one render, so the normal row arrived on the next prompt anyway; the yield restores that chance without the acknowledgement: the freed budget goes to the rows that fit, and the yield is kept only when a normal row is admitted on that prompt. That is the whole guarantee: which row is not promised, and neither is the freed space being spent on a row the previous prompt did not already carry; when no normal row can use it the deferred rows keep their stubs.
- The hermes degraded renderer now neutralizes stored fence-shaped text with the shared escape (`<<<` broken to `⟨⟨⟨`) instead of rewriting the canonical pair, so stored pre-neutralized text can no longer be byte-identical to a genuine delimiter (issue #511).
- **Redaction no longer misses secrets and emails on decoded Unicode text**
  (issue #523). Python's `\b` is Unicode-aware, so a non-ASCII letter glued
  to a token end removed the boundary and the secret survived — including
  on the write path, where `redact_secret_like_text` left such secrets
  persisted unredacted. The distinctive token patterns
  (AKIA/AIza/gh_/xox/sk-/Bearer/eyJ, sshpass/ssh-mysql-psql/sudo/url-scheme)
  now use explicit ASCII word-char boundaries — byte-identical for every
  ASCII neighbour, correct under non-ASCII adjacency, and parity with the
  JS lane. The email pattern is Unicode-tolerant in its local part
  (composed and decomposed forms) with a linear-time design on both pure
  word runs AND punctuated adversarial input. Trailing non-ASCII adjacency
  now redacts (`user@example.comé` → `[REDACTED_EMAIL]é`). ASCII behaviour is
  pinned exactly for valid addresses.
- **Email local part excludes non-Latin scripts and is fail-closed on
  over-length runs** (review findings M-1 and cand-privacy-1, issue #523).
  The local-part class is now ASCII word chars + U+0300-U+036F combining
  marks + Latin Extended (U+00C0-U+024F), not a bare Unicode `\w`, so a
  CJK/Thai/ideographic run glued before an address is surrounding user text
  and survives rather than being consumed as the local part
  (`連絡先はuser@example.comです` → `連絡先は[REDACTED_EMAIL]です`). The
  pattern uses a run-start boundary, a possessive quantifier, and a
  word-char lookahead, so it is linear on punctuated adversarial input AND
  fail-closed on over-length local parts: a >64-char run with separators
  (`a_`×32`x@example.com`) is matched in full and redacted, matching the
  pre-#523 base regex (a bounded `{0,63}` quantifier would have failed open
  and leaked the address), while punctuation-only local parts (`--@example.com`)
  are still rejected. One deliberate behaviour change vs the pre-review PR: a
  leading delimiter is now consumed as part of the local part (`.joerg@…` →
  `[REDACTED_EMAIL]`); the pre-review word-char-first form preserved it
  (`.[REDACTED_EMAIL]`) but could not be made both linear and fail-closed.
  Known gaps,
  pinned by tests: IDN domains stay unredacted, the generic base64/hex
  boundaries keep `\b` (benign-SHA preservation, #502 direction), and
  under `re.IGNORECASE` the ASCII classes case-fold to also match
  U+0130/U+0131/U+017F/U+212A-class codepoints. The IDN and base64/hex
  boundary gaps are disclosed but not separately pinned by a test.
- **`import-store` completes on WAL-journal source stores** (issue #524).
  The FTS optimize INSERT opened an implicit transaction that was never
  committed before the `journal_mode=DELETE` switch, so every WAL source
  (the zmem default) failed wholesale after successful staging with
  "cannot change out of wal mode from within a transaction". The optimize
  is now committed before the switch and the switch result is verified.
  The issue's "demotion masks the bug" claim was disproved during the
  trace: the failure was journal-mode-only, so both plain and
  knowledge-prefixed row shapes are covered by tests.
- **NULL `content_norm` rows written after the repair markers heal on the
  next open** (issue #527). Both marker lanes (162 repair, 163
  verification) are one-shot, so a NULL planted later by a raw external
  sqlite3 writer was skipped forever — invisible to every
  content_norm-keyed re-rank/fold window (the #486 ingest contract). A new
  unmarked lane probes for NULLs on every open and heals them with the
  163 lane's transaction discipline; clean stores stay byte-identical
  (zero-write floor). Disclosed cost: the probe is a full-table scan
  (~79 ms median at 50k rows / 87 MB vs ~1.8 ms for a stamped open).
  Undecodable-content rows keep NULL (skip semantics unchanged).
- **Redaction**: Basic-auth credentials are detected by the RFC 7617 decode contract (a value whose base64 decoding contains the user:password colon separator is a credential; prose like "the basic idea" is not). Identifier-context calibration preserves verifiable release/commit SHA and checksum values — only all-hex runs of digest length (32/40/64/128 characters) qualify, and a credential word nearby refuses the exemption. The compound-key `pass` keyword is letter-anchored so prose like "all checks pass:" is not redacted. (issues #502 #512)
- **Source repair** (new `store.py source repair` command): restores a redacted object identifier from linked evidence, with preview and apply modes. When the evidence excerpt was itself redacted at capture, the value is recovered from the trusted source the evidence came from — a project file at the recorded position, or a session transcript — with credential-label gates on both the source and the destination. (issue #502)
- **Source show/verify** (new `store.py source show` / `source verify`): list and select evidence by ID, verify the quoted passage against the current file bytes (exact/relocated/ambiguous/missing), and persist the outcome for the recall hint. (issue #502)
- **Scope-aware revisions** (`supersede --scope`): authorize a tombstone as an approved revision; the target's scope must be at least as broad as the label, and narrower-scope exceptions are retained. (issue #512)

## [0.165.0] - 2026-11-21

### Changed

- **Closeout skill rewritten to match the CLI and to fit the Agent Skills
  size guidance** (579 lines to 328; step numbers unchanged). Corrected
  instructions that failed when followed literally: `promote --confirm`
  writes a review candidate and installation needs `--install-approved`
  after the user approves; the recall-before-write and readback commands now
  pass `--namespace`, `--include-global` and `--min-confidence 0` (global rows
  and `signal none` rows were missed); the session id source is stated
  (`CLAUDE_CODE_SESSION_ID` on Claude Code) and a missing id no longer blocks
  curation; `knowledge status` exits 0 when disabled; the redaction rule is
  stated exactly, with a repair path for masked commit hashes and deep paths;
  `consolidate` is scoped with `--namespace` and merges all clusters or none;
  writes come before row review and receipts are recorded last, so the gate
  is reached without a stale-receipt loop; commands are single-line and the
  PowerShell call form is given. Added: saving confirmed approaches, an
  optional "holds while / check with" clause, and scoped exceptions instead
  of newest-wins. Mined-history and error-pattern queue guidance moved to
  `skills/closeout/references/queue-items.md`. The memory skill no longer
  calls `closeout-ack` store-independent.

## [0.164.0] - 2026-11-20

### Fixed

- **Passive recall now respects explicit task details (issue #498, P0).** A
  stored standing default whose value conflicts with an explicit value in the
  prompt is no longer delivered, rendered or counted as surfaced; independent
  attributes (e.g. the approver on a mixed prompt) survive; a question whose
  subject is anaphora/ellipsis-bound may rescue its expected fact through a
  subject+relation-aware fallback at a fixed 0.25 floor (no environment
  knob); a prompt that itself asserts the asked fact delivers nothing. The
  prompt-assertion analysis is pure stdlib and facts-only: constraints,
  decisions, preferences and belief heads are never dropped, and a row that
  answers the asked cost/ownership/duration attribute survives even when it
  carries another conflicting attribute. Subject binding is item-identity
  aware (digit-bearing identifiers distinguish items; filler words are never
  subject terms) and tokens are NFC/casefold-normalized; yes/no auxiliary
  questions, hedged "whether" clauses, and negated clauses never assert.
  The explain replay and the silent-reason classification mirror the
  admission semantics: a pool fully suppressed by the prompt's explicit
  assertions reports below-relevance, not below-bar. The session-selector
  envelope key set is unchanged; the direct no-session `--for-injection
  --json` wire adds `attribute_dropped` / `attribute_drop_labels` /
  `attribute_rescued`, keyed only when a drop or rescue happened. Derived
  pages whose bullets embed a suppressed source are withheld from the
  combined admission. Review feedback fixed on the same release: unrelated
  approver rows are no longer rescued for explicitly-named subjects, and
  already-delivered rows are never re-counted as rescues. The English cue
  grammar and ASCII-first value tokens remain disclosed limits (accents are
  casefold/NFC-matched, but non-English cue verbs never parse).

### Changed

- **Closeout is now a fail-closed gate** (closeout receipts): the issue-#398
  `closeout-ack` was a bare file touch — an agent could capture ad-hoc rows,
  write "closeout DONE", and never run any closeout step, with every marker
  and reminder path satisfied (observed live on zaxbygraph PR #81's feedback
  session, 2026-11-19; the operator flagged the class as recurring). Now:
  each closeout step records a receipt (`closeout-step --session-id --step`,
  `closeout-skip --step --reason` for deliberate skips), `closeout-ack`
  REFUSES (exit 2, no marker) unless every required step
  (review-queue / recall-before-write / consolidate / promote /
  knowledge-status) has a receipt stamped at or after the session's last
  store write AND every session-attributed row since the previous ack
  carries a `closeout-review` verdict; `closeout-status` reports the gap
  (missing/stale steps, unreviewed rows) as JSON. `.wrote` now carries a
  monotonic epoch-seconds last-write line (the ack freshness anchor) and
  every write REMOVES the once-per-session `.nudged` marker so the
  SessionStart closeout reminder rearms after every write batch. Both
  reminder surfaces no longer offer `closeout-ack` as a no-work
  alternative.
- Closeout now saves focused corrections and verifies that a natural query retrieves each correction in the default top five. User-requested closeouts also save qualifying audit findings and fix plans together in the enabled knowledge companion and verify the note by readback.

- fix(memory): restore reaches migrated shape — `store.py restore` finishes with a production open (init_db + migrate under the held locks), so a snapshot whose schema predates the current client no longer leaves the destination at the old shape until some later open migrates it (issue #493)
- fix(memory): promote-store --dry-run lane parity — the projection models the post-pass destination (existing-id/tombstone outcomes, purged denial, pointer bypass, exact-candidate folds with subject veto across every eligible type), reporting `would_dedup`/`would_tombstoned`/`would_tombstone_refused`/`would_purged_denied` so tallies match a real promote; disclosed limits: the semantic-similarity fold lane and the polarity guard are not modeled, the exact-candidate window is captured before the pass (a mid-pass tombstone is not re-evaluated) while simulated landings are scanned without the real run's per-row re-check, and the underlying store open may itself run migration/verification writes exactly like any open — the projection's own tallies write nothing (issue #493)
- fix(memory): dataset family reader streams the file handle line-by-line instead of reading the whole family file into one buffer; disclosed: the consumer still accumulates the parsed rows, so peak memory remains O(family) (issue #493)
- fix(memory): knowledge prefix agreement — the Python-side `knowledge:` prefix guards are now ASCII-case-insensitive (write._has_knowledge_prefix, mirroring SQLite LIKE, which folds ASCII only), so a `KNOWLEDGE:`-prefixed source_ref is refused by the same write-path admission gates that refuse the lowercase form instead of passing admission while every SQL window excludes it (issue #493)
- fix(memory): non-dict dataset rows refuse through the central reader gate (DatasetError/PublishError per consumer) instead of a raw TypeError from the membership path (issue #493)
- fix(memory): one-time content_norm verification (`content_norm_verify_163` stamp) — opening a store verifies every retained norm (non-NULL included) against the canonical normalize of its own content with compare-and-update batching, healing stale non-NULL norms pre-#491 imports left behind that the NULL-only repair never reached; the completion stamp is written only after the ENTIRE scan finishes, so an aborted or interrupted pass is never certified and the next open re-scans the still-stale rows, and a clean store writes nothing on open (zero-write read-only contracts hold); a SQLite failure at the stamp write itself (e.g. lock contention after the last heal batch committed) leaves the pass unstamped and never aborts the store open — disclosed residual: such a store re-scans read-only on every open until future drift re-opens the stamp path; the stamp write is bounded by its own savepoint so even a FAIL-shaped failure that preserves the statement's partial insert (or a commit failure) leaves no stamp pending inside a caller-owned transaction; content that is not verifiable text (TEXT bytes that are not valid UTF-8, or a BLOB that does not hold valid UTF-8) is skipped by both verification passes instead of crashing the store open — a NULL norm stays NULL and an existing norm is left untouched (a skipped row keeps whatever norm it had — unverified), while a BLOB holding valid UTF-8 text is decoded and verified like text; rows left with a NULL norm are invisible to content_norm-keyed windows, the same shape tracked as the follow-up issue; a deferral (row kept changing, SQLite failure, unwritable stamp) prints one stderr line and re-runs on the next open — visible on CLI surfaces; hook seams that run the store child with stderr suppressed (the recall hook's DEVNULL) do not surface it, and the pass still re-runs with behavior unchanged (issue #493)
- fix(memory): case-variant `KNOWLEDGE:`-prefixed source_refs are now refused at admission (the write-path guards fold ASCII case), matching every SQL window that already excluded them; behavior change for rows already stored with a case-variant ref: `update` and `supersede` refuse them the same way the lowercase form was always refused, and `rescan-secrets --apply` quarantines a secret-bearing one as a pointer (no live redacted successor — the superseded predecessor keeps its plaintext; run `purge` on the reported ids for durable removal, as the section below already instructs) (issue #493)
- test(memory): the detached-observation fake capture script emits an interpreter-entry marker (via the observation log, before stdin is read) so the next CI recurrence of issue #432's Node-22 failure separates startup absence from an input/read failure; no runtime change (owner ruling: no speculative fix)

### Added

- `closeout-step` / `closeout-skip` / `closeout-review` / `closeout-status`
  subcommands backing the receipts contract; `closeout-status` is the
  read-only gate report consumed by the new Stop-hook gate.
- `zmem-closeout-request.sh` (UserPromptSubmit): arms the per-session
  `.closeout-requested` marker when the user's prompt asks for a closeout
  AND the session has store writes; a non-closeout prompt disarms.
- `zmem-closeout-gate.sh` (Stop): blocks turn-end (exit 2 + stderr reason
  naming the missing steps / stale receipts / unreviewed rows) while the
  request is armed and the gate is unmet; a 5-block loop budget degrades to
  a loud advisory (an infinite block helps nobody). Registered in all three
  host hook manifests; fail-open on infrastructure errors (the fail-closed
  property lives in closeout-ack itself). Deliberate tampering with the
  counter is visible and out of band.
- Frozen-check spec `tests/test_closeout_fail_closed_gate.py` (19 checks:
  receipts, fail-closed ack, stale-refusal, unreviewed-row discharge +
  control, `.wrote` ts content + nudge rearm, reminder-text contract,
  request-arm phrasing discrimination, gate rc semantics, loop budget) plus
  the sanctioned amendment of
  `tests/test_session_end_closeout_nudge.py::test_closeout_ack_writes_marker_without_store`
  to the new refuse-then-pass contract.
## [0.163.0] - 2026-11-19


- fix(memory): content_norm materialization integrity — dataset import, fleet-snapshot payload restore, and import-store now populate the derived content_norm column (probe-and-add for pre-v8 sources), so normalized-equal adds fold onto restored/imported rows and the ingest re-rank contract (issue #486) holds on every store class; stores already holding NULL content_norm rows written by pre-0.162.0 writers are repaired by a one-time stamped backfill on their first open with this release (issue #489). Dataset import now refuses whole-snapshot when a memory row's content exceeds the writer MAX_CONTENT_CHARS admission cap (previously such rows landed live, breaking the store invariant); disclosed: the export side has no matching cap, so a store already holding an over-cap row can export a dataset this import refuses
- fix(memory): the idx_memory_content_norm partial index now carries the knowledge-ref exclusion in its predicate (version-independent, savepoint-atomic ensure rebuilds existing stores; one-time rebuild reads and sorts qualifying live rows under the schema lock); the four re-rank window queries are index-served instead of per-row post-filter walks (issue #489)
- fix(memory): promote-store --dry-run fold prediction excludes knowledge pointer rows, mirroring the detector (previously mispredicted own-id landings as orphan skips) (issue #489)
- test(memory): evidence provenance guards — every 40-hex notes token in the current and trailing segments resolves (case-insensitive; historical-segment tokens print visible skip markers where their commits are pruned), the current-segment sha is derived from the canary git_sha, stamps are bounded by the carrying commit (both reports), and dirty-tree runs require the working-tree disclosure (issue #490)

## [0.162.0] - 2026-11-18

### Added

- **Bounded ONNX resource policy** (issue #473): both ONNX sessions (the
  minilm embedder and the cross-encoder) construct explicit
  `SessionOptions` — intra-op threads capped at `min(4, cpu_count)`,
  inter-op 1, sequential execution, both spin keys disabled per installed
  runtime support. Env overrides `ZMEM_ORT_INTRA_THREADS`,
  `ZMEM_ORT_INTER_THREADS`, `ZMEM_ORT_DISABLE_SPIN` (invalid values fall
  back to the documented defaults and are reported in
  `availability_status().resource_options`). Vector bytes are
  byte-identical under the policy (real-model parity gate in the
  test-real-model CI lane).
- **Phase-cost measurement mode** (issue #473):
  `scripts/bench_hook_latency.py --phase-report <path>` reports six
  disjoint additive buckets (interpreter/imports, sqlite_vec, model/
  tokenizer read+hash, session construction, inference, SQL) against a
  fresh fixture store — fail-closed refusal to open an existing store,
  forced `ZMEM_MODEL_AUTODOWNLOAD=0`, mutually exclusive with
  `--compare-baseline`, legacy deterministic output unchanged. Reference
  measurement (3 runs, Python 3.11.9 / onnxruntime 1.27.0): session
  construction 233-323 ms and sqlite_vec import 237-277 ms dominate a
  cold recall; inference 27-36 ms; SQL 0.2 ms — the go/no-go evidence for
  the Workstream V worker gate.
- **Recall reuse (in-process, default OFF)** (issue #474):
  `ZMEM_RECALL_REUSE=1` serves identical successful recall work within a
  TTL (`ZMEM_RECALL_REUSE_TTL_S`, default 30 s) behind a correctness-first
  key (store identity, query, session/fence, complete option set,
  resolved-config fingerprint, store mutation generation, store
  incarnation). Coalescing of identical in-flight recalls; failures never
  cached; hit-side effect failures evict; explicit refresh via
  `ZMEM_RECALL_REUSE_REFRESH`. Telemetry, `_capture` population, and
  stdout replay identically on hits. Scope: an in-process layer — hook
  subprocess-per-prompt paths stay cold by construction; it serves
  long-lived recall callers (the Workstream V worker, in-process selector
  consumers, eval harnesses).
- **Mixed-version note for recall reuse:** writers older than 0.162.0 do not
  advance the mutation generation that invalidates reuse keys. If a pre-0.162.0
  client writes to a store shared with an opted-in long-lived 0.162.0+ process
  (`ZMEM_RECALL_REUSE=1`), that process serves cached results until
  `ZMEM_RECALL_REUSE_TTL_S` expires. Upgrade all writers sharing the store, or
  shorten the TTL. (Reused results are also invalidated by wholesale store
  replacement via the store incarnation, which all replacement lanes rotate.)
- **Observation sidecar** (issue #474):
  `ZMEM_RECALL_REUSE_OBSERVE=1` records anonymized per-key observations
  (`ops/reuse-observe.jsonl`, digests + counters only — never query text)
  with append-time classification (duplicate-equivalent /
  retry-after-failure / TTL-expired / component-attributed invalidations /
  refresh / novel), locked read-modify-write, a hard 4096-record bound
  with count-preserving compaction and overflow accounting, a drops
  journal, and a fail-closed report. Reference workload (240 attempts,
  60 queries, one mid-run mutation): duplicate-equivalent rate 58.3%
  in-process (reconciles 240/240) and 37.5% across hook-process
  boundaries under the 30 s TTL (reconciles 240/240); serving-mode
  realizable hit rate 58.3%.
- **Mutation generation + store incarnation** (issue #474): a monotonic
  generation counter maintained inside the existing write transactions
  (64 census sites across write/consolidate/organize/sync/purge/links/
  episodes/entity/evidence/beliefs/rekey/knowledge/dataset + the reembed
  apply; telemetry deliberately excluded) and a store incarnation rotated
  on the staged copy before atomic install on wholesale replacement paths
  (backup restore, import-store).

### Changed

- README: bounded-resource-policy and reuse/observation env documentation.

## [0.161.0] - 2026-11-17

### Added

- `knowledge retry` (#480 FB-008): scoped recovery for stale-CAS
  quarantined publications — retries the ORIGINAL CAS stake (never
  refreshed; a still-stale stake refuses typed naming the original
  version; a CAS-cause hub rejection is retry-eligible), refuses
  typed naming the cause for non-CAS quarantine causes (operator
  pull, a non-CAS hub rejection, a conflict), preserves the
  quarantined entry verbatim, lands a fresh
  entry with `retry_ref` linkage and a durable op id, completes
  crash-left partials, and in remote mode enqueues the original stake on
  a capable hub AND lands its own `pointer_queued` journal entry (the
  reported op id is the durable queued identity; a repeat retry
  re-selects idempotently). The flush lane advances the entry to
  applied — including recovery from the persisted receipt alone after a
  crash between the receipt and the journal mark (`flush()` reports the
  new `journal_reconciled`/`recovered_from_receipts` result keys). An
  unreachable hub exits 3 pending with nothing enqueued. Gated by
  ZMEM_CAPTURE=0 like capture/flush; journal records carry
  op_id/summary/staked_at provenance preserved through mark().
- Optional `description` on markdown and kb-http knowledge targets
  (#482 AC1-AC3): 1..200 codepoints, single-line only; rendered on the
  policy roster line and in `knowledge status` (human + JSON); strict
  refusal for invalid forms on both validators; aggregate rendering
  uses a deterministic downward-search truncation so a valid config
  never renders an empty policy. Mixed-version note: pre-0.161.0
  clients reject a config carrying description (strict unknown-key
  refusal — remove the key to run an older client) and silently strip
  the new journal provenance fields on rewrite (an in-flight
  pointer_queued retry loses its recovery identity — a repeat retry
  then refuses "(not quarantined)" until an operator re-queues; no
  note content or pointer row is lost).
- Knowledge namespace-maintenance contract docs (#480 FB-031): the
  drain-first ordered procedure, the dated (2026-11-15)
  stranded-state-remediation ruling (explicit operator action only for
  each named state), and the explicit does-not-see-remote boundary.
- Server-side kb-http publication contract docs (#482): create-only
  semantics, scoped auth, locator-grammar safety, and the corrected
  fleet note (the deployed fleet KB server does NOT yet implement the
  grammar; tracked on #482 AC4-AC6).

### Fixed

- deepseek launcher `run()` timeout is now a deadline (#481 F-008):
  the promise resolves ON the timeout with the collected output
  (`timedOut: true`) and escalates to SIGKILL after a grace; a child
  closing during the grace no longer stalls the pre-step indefinitely.
  All seven consumers (runMoment, runTool, enqueueOp, flushLocal,
  runCapture, runReflect, runPolicy) accept a trailing options object;
  runMoment, runReflect, and runPolicy MERGE a caller-supplied env
  over their defaults (merged, never replacing — caller keys win,
  childEnv normalization still applies), while the other four
  (runTool, enqueueOp, flushLocal, runCapture) keep run()'s either-or
  env handling unchanged — a caller-provided env is authoritative
  there.
- Bounded plugin state (#481 CS-010): `state.receipts` and
  `state.captureQueue` are hard-bounded (32) with state-aware eviction
  (terminal-first / non-current-first recency window); `disposeDrained`
  is derived from actual drain outcomes with the legacy count disclosed
  in `pendingAtDispose`; the policyDeliveredText retention and the
  POLICY_VERSION deliberate-display-constant are disclosed at their
  sites; the spawn pre-check evaluation (measured 0.2 s) is recorded as
  a deliberately open option.


## [0.160.0] - 2026-11-16

### Fixed

- **Ingest fold exact-keeper re-rank (issue [#486](https://github.com/zaxbysauce/zmem/issues/486)).**
  The `ingest-jsonl` dedup fold kept the detector's top-ranked candidate as its fold
  target unchanged — the same top-1 blindspot PR #485 fixed on the add and update
  lanes. A synced row normalized-equal to a live keeper could fold its metadata
  (content dropped) into an outranking colliding keeper on restore. The ingest lane
  now re-ranks its fold target against the canonical exact basis (content_norm, live
  rows only, knowledge refs excluded, bounded subject-admitted window) before the
  polarity guard, which now evaluates the final keeper, with a re-rank notice
  printed only after the guard accepts.

## [0.159.0] - 2026-11-15

### Changed

- **Default update-fold behavior** (issue #472): an `update` now folds
  into an existing row ONLY when its content is normalized-exact
  (equality, never similarity); at the old default every in-band
  near-duplicate update (>= 0.85) folded and silently dropped the
  update's text. Updates that do not fold exactly now land as their
  own live row (with a skip notice); opt back into near-dup folding
  via `ZMEM_UPDATE_FOLD_THRESHOLD` below `1.0` (with drop
  disclosure). The knob is read in the applying engine's environment
  only: it does not travel with queued ops in remote/fleet mode (the
  hub's own env decides the fold policy for queued updates), and it
  does not gate `--no-dedup` updates. The same exact-only default
  applies to `store.py organize`'s compression/summary updates (a
  malformed knob there refuses the whole run at start, before any
  stage write).

### Fixed

- **Update-path dedup fold honesty + exact-only fold gate** (issue
  #472): `store.py update` no longer claims `new content merged into
  existing live memory` while dropping the update's content. The update
  fold now (a) fires only when the update's content is NORMALIZED-EXACT
  to the keeper (content equality — never similarity; distinct strings
  can share an embedding, proven by the fake-profile collision probe
  papa/romeo at similarity=1.000) — every other update lands as its own
  live row with a skip notice; (b) discloses the content drop on BOTH
  surfaces when a fold does fire (truthful two-lane wording + a
  structured `warnings` entry on `update --json` carrying the keeper
  id, similarity, and message); (c) honors the new
  `ZMEM_UPDATE_FOLD_THRESHOLD` knob (default `1.0` exact-only; below
  `1.0` opts into near-dup folding above max(knob,
  `ZMEM_DEDUP_THRESHOLD`) with drop disclosure; malformed values
  refuse the update at exit 2 before anything is written; the knob
  does not block `update --no-dedup`). The fold decision runs BEFORE
  the expiry keeper-write guard, so a rejected fold can never mutate
  the keeper. Adds `update --no-dedup` (local mode; remote use is
  refused loudly by the queue gate). Sibling fix on the add path: the
  dedup fold's `already contains this content` lane now also requires
  normalized content equality — colliding embeddings get the near-dup
  drop disclosure instead of a false exact claim, and both exact
  lanes say `normalized-equal` rather than `identical` (the verbatim
  text need not be stored). For `store.py add` and `store.py update`,
  fold exactness is decided by an in-transaction content_norm re-rank
  over the live rows behind the top-ranked candidate (bounded window,
  fall-through past subject-vetoed exact rows, visible `dedup
  re-ranked` notice) — a colliding row or a vector-less keeper
  outranking the true exact keeper used to refuse the fold (duplicate
  live rows) or mis-disclose. The re-rank honors the #376
  subject-identity veto and the
  knowledge-pointer exclusion. (The ingest/sync-restore fold keeps
  its existing top-1 behavior — tracked separately.) `store.py
  organize` validates a malformed ZMEM_UPDATE_FOLD_THRESHOLD at run
  start (before any stage writes or the cadence clock) and converts
  a malformed ZMEM_UPDATE_FOLD_THRESHOLD to the clean exit-2
  refusal.

## [0.158.0] - 2026-11-15
### Added
- Knowledge routing policy, PR2 of the knowledge-companion workstream
  (display-only, OFF BY DEFAULT, no auto-capture): one stdlib-only helper
  (`skills/memory/scripts/knowledge/policy.py`, `render_policy` /
  `resolve_config_path`, CLI `--config` / `--no-capture` / `--text` /
  `--json`) renders the canonical concise policy — it names the knowledge
  lane, the enabled state, and the configured target IDS ONLY (never
  target values, endpoints, credential locations, or note content), stays
  under 200 words, is identical on every host, and performs no network
  I/O, vault-root stat, or model call while rendering. `ZMEM_INJECT=0` is
  enforced by each adapter BEFORE any spawn (no output, no subprocess);
  `ZMEM_CAPTURE=0` does not silence the policy — the adapter passes
  `--no-capture` and the helper renders read-routing with no capture
  invitation. With no `knowledge` object, or `enabled: false`, the helper
  renders empty text, adapters append nothing, and every surface's output
  is byte-identical to the pre-knowledge output. Capture itself stays
  explicit-command-only — the PR1 `knowledge
  capture|read|check|status|flush` law is unchanged and nothing injects
  note content into sessions.
- Native surfaces, one bounded delivery each: Hermes provider mode appends
  the policy after the Tier-0 block in `system_prompt_block`
  (`hermes-plugin/__init__.py` `_knowledge_policy_block`, cached per
  capture mode; compat mode never calls it, so no new per-turn path
  exists there); the DeepSeek (dsh/Cordis) plugin appends one
  `agent/pre-step` message of source kind `zmem-policy` before the fenced
  recall text with a per-session `policyResolved`/`policyDelivered` latch
  (at most ONE helper spawn per session per adapter process, independent
  of recall delivery, top-level preview `policyDeliveredText` /
  `policyReason`); hook hosts (ZCode / Claude Code / Codex) append to the
  SessionStart final context via `hooks/lib/zmem-session-start-payload.py`
  `_knowledge_policy_note` (2.0 s bounded spawn). A missing helper, a
  non-zero exit, a timeout, or empty output all fail open to
  append-nothing; adapters never import storelib. The dsh message
  deliberately uses its own `zmem-policy` source kind — never `zmem` — so
  the admission matcher cannot false-ack a recall reservation. No
  server/hub canonical recall envelope is modified and no new hook events
  are introduced.
- Fallback and gap honesty: hosts without native wiring get the explicit
  portable `skills/knowledge/SKILL.md`, surfaced at closeout by
  `skills/closeout/SKILL.md` only when a bounded `knowledge status` check
  reports the companion enabled (silent otherwise) — documented
  NON-equivalence: manual, explicit-only, no per-session injection.
  `skills/closeout-remote/SKILL.md` carries the remote-mode half: when
  local capture/flush cannot run, the closeout surfaces a draft-only
  knowledge handoff (no pointer write, no flush) for the operator to
  capture from a capable host. The native OpenCode HOST adapter shipped
  separately on main (0.154.0, #66/#351); PR2 does not wire the routing
  policy into it — the supported knowledge-policy path on OpenCode is
  still the manual operator shim `python
  skills/memory/scripts/knowledge/policy.py --text` pasted into
  OpenCode's own instructions config — no automatic sync, no
  adapter-rendered policy claim.
- Documentation: `docs/KNOWLEDGE-ROUTING.md` (the routing truth table —
  helper contract, per-host gates and cadence, default-off byte-identity,
  compat fallback, OpenCode policy-note gap); README, `docs/KNOWLEDGE-COMPANION.md`,
  `skills/memory/SKILL.md`, and `docs/CLAIMS-AUDIT.md` now state PR2 as
  implemented instead of "not shipped" (PR1's explicit-only, no-injection
  law unchanged). Pinned by `tests/test_knowledge_policy.py` and
  `tests/test_knowledge_policy_hooks.py` (helper config resolution,
  rendering, gates) and `tests/test_knowledge_policy_native.py` (Hermes
  block, hook payload, dsh pre-step latch/kind/default-off byte-identity).

## [0.157.0] - 2026-11-14
### Added
- Knowledge companion, PR1 of the knowledge-companion workstream (explicit,
  operator-driven, OFF BY DEFAULT): a new early-dispatch `store.py knowledge
  capture|read|check|status|flush` command family publishes a note you
  explicitly author as an immutable, content-addressed version to a
  configured target and records a reserved `knowledge:<target>:<key>` pointer
  row in the store so the note stays findable, re-readable, and
  digest-checkable. Nothing activates without a strict `knowledge` object
  (`enabled` + `targets`, riding the issue #177 config surface) in the
  store's `config.json`: with no object, `capture`/`read`/`check` refuse with
  the operator hint (exit 2) and `status` reports `enabled=false`; no journal
  or queue entry is ever written. Nothing in PR1 injects knowledge content
  into sessions — the conditional instruction/skill/closeout discovery
  wiring is PR2 and is NOT shipped (no passive remote fetch, no vault sync).
- Two target kinds, both provider-neutral and never Obsidian-mandatory:
  `markdown` (a plain local directory of immutable versions addressed by
  `<key>/<digest>.md`) and `kb-http` (a minimal custom JSON create/read API
  implemented by a self-hosted fleet KB; it is deliberately NOT the official
  Obsidian API or any vendor API). Bodies are secret-screened BEFORE
  anything is written — any detection refuses the publication (exit 2, no
  partial write, no journal stake), and a user-supplied `--summary` is
  screened with the same single pattern source in the same admission step
  (it rides the pointer row verbatim, so nothing downstream re-scans it);
  re-running `capture` with the SAME
  screened input is idempotent — the fixed journal stake is reused, the
  target create answers `existed_match`, and the pointer CAS reconciles
  explicitly against the live row (same version+digest is a `noop`; a
  pointer another writer already advanced goes through the CAS/version
  law, never a blind noop) — while a different digest under a live intent
  is refused before the create.
- Exit-code contract (frozen by tests): `0` completed; `3` pending — a
  pointer left `pending` or merely `queued` (the immutable version IS
  published; the pointer is not) and a `flush` that left entries pending,
  including local-mode leftovers that require remote mode; `2` refusal —
  usage errors, an invalid or disabled `knowledge` config, an unknown
  target, a screening refusal, or an unavailable store; `1` failure/conflict
  — a pointer `cas_stale`/`conflict`, a `rejected` delivery, or a `check`
  digest mismatch (`check` verifies SHA-256 readback of the canonical bytes:
  `0` match, `1` drift).
- Remote mode (`ZMEM_REMOTE_URL`): the knowledge command runs as a helper
  sidecar and NEVER opens or creates a local store. Pointer ops ride a
  separate bounded, capability-gated delivery queue — never the core op
  queue: capability is checked BEFORE enqueue, so an old hub that does not
  advertise `knowledge_link_v1` leaves the pointer explicitly `pending`
  with nothing queued and core memory unaffected. `knowledge flush` drains
  the queue to a capable hub and re-checks the capability before every
  apply (`pointer_cas_stale`/`pointer_conflict` are distinct receipt codes);
  local capture applies pointers directly under the same writer lease and
  schema gates as every other write, while `read`/`check`/`status` open
  the STORE CONNECTION read-only (their journal/delivery sidecars may
  still take their advisory locks and create their dirs — sidecar
  bookkeeping, not a store write).
- Reserved-source-ref boundary: `knowledge:` joins the reserved
  `source_ref` prefixes (`organize:`, `card:`). Pointer state mutates only
  inside the knowledge handler's CAS transaction
  (`storelib.knowledge.link_pointer`); `add`/`update` hard-refuse a row
  claiming the prefix (a manually written row could masquerade as a
  verified pointer), and the sync/import paths DEMOTE such a ref rather
  than refuse — a synced ref is preserved but never newly verified. The
  hub's ops engine (and the Hermes MCP server's advertised capabilities)
  implement the typed `knowledge_link` op as a CLOSED whitelist of pointer
  metadata (digest as eight 8-hex chunks — never note content, and never
  server-filesystem path access: the `locator` is relative metadata the
  hub records but never resolves against its filesystem),
  namespace-scoped before any pointer-existence lookup (no
  cross-namespace oracle); the op bypasses the identical-content replay
  lane, needs the `write` capability for the initial create only
  (`expected_row_id: null`; the handler CAS refuses a null stake when a
  verified pointer already exists) and `mutate` for any op supplying a
  non-null `expected_row_id` stake — an advance or an idempotent noop —
  and is additive to the protocol (an old hub simply omits it).
- Documentation: `docs/KNOWLEDGE-COMPANION.md` (config schema, CLI
  contract, capture pipeline and crash recovery, security posture, limits),
  a README "Knowledge companion (optional, off by default)" section, and a
  `SKILL.md` "knowledge — explicit external knowledge companion (PR1)"
  command section pointing at it.
## [0.156.0] - 2026-11-14

### Fixed

- **Dedup-fold content-disposition disclosure** (issue #469 AC1): when a
  `store.py add` folds into an existing row at similarity >= 0.85, the
  fold now prints an explicit disclosure that the INCOMING content was
  NOT stored (only metadata merged), naming the existing row id and the
  fold similarity, with the `--no-dedup` remediation hint - previously
  the bare "refreshed" notice let operators believe their content was
  stored while the incoming row was silently discarded. The refresh
  notice is unchanged and still printed.
- **Release-evidence stamp-ordering guardrail** (issue #469 AC2): the
  deepseek evidence parity suite now parses both reports'
  `generated_at` values and fails closed unless the support report's
  stamp is strictly after the canary report's (the PR #451 convention,
  previously policed only by operator memory and violated twice).

### Added

- OpenCode package-version parity test
  (`tests/test_opencode_package_version_parity.py`) pinning
  `opencode-plugin/package.json`, both lockfile version fields, and the
  canonical marketplace entry equal (no prior check covered these
  surfaces; the retarget found the opencode pair stranded at 0.154.0
  after the 0.155.0 release).

## [0.155.0] - 2026-11-14
### Fixed
- Documentation truth pass for the shipped Codex plugin and Hermes capture
  (issue #127): README, SKILL.md, and CUTOVER.md now document the Codex
  plugin as SHIPPED with its live nine-event manifest (PreToolUse
  `Bash|apply_patch`, PostToolUse
  `Edit|Write|MultiEdit|NotebookEdit|Bash|apply_patch`), the 8000-byte Codex
  envelope cap, and the `ZMEM_CTX_BUDGET` defaults (25000 ZCode launcher
  path; 9000 Claude Code path and ZCode non-launcher path). The stale
  "Hermes is intentionally NOT wired for live capture" claim is replaced by
  the shipped correction-capture truth (`ZMEM_HERMES_CORRECTIONS`, default
  ON, issue #71 D); a Hermes provider-vs-compatibility deployment-mode
  matrix (with `ZMEM_MCP_TIMEOUT` float, default 8.0 s, clamped 1.0–30.0)
  and per-host desktop quick-reference sections were added. zmem never
  emits `permissionDecision` (pretool context is advisory); a bare
  `ZMEM_STORE` filename is documented as a relative path. The stale
  repo-local `.codex/hooks.json` doctor probe is retired.
- Doctor plugin-registry diagnostics (issue #127): new read-only
  `plugin-registries` check validates every Claude/ZCode registry entry's
  `name`, `version`, and `install_path` through the #184 strict codecs and
  warns on DANGLING install paths (registry entries whose install directory
  no longer exists) with the exact registry path, plugin name, version, and
  missing path — never failing the report. Codex is identified as
  `registry="checkout"` (validating `.codex-plugin/plugin.json`); Hermes as
  `registry="provider-or-compatibility-config"` with no cache-path claim.
  The optional-Codex `codex_adapter_optional` detail is removed from
  `host-surfaces` (the Codex plugin surfaces are required, not optional).
- `docs/CLAIMS-AUDIT.md` rewritten to the four-column shape
  (claim/source/status/checked_on) with full repository-relative citations,
  rows for the Codex plugin/trust, remote Hermes passive prefetch, automatic
  near-miss rekey, and the Codex/Hermes history adapters, and the PR #104
  Codex-parity claim set; `tests/test_doc_drift.py` gained
  `ClaimsAuditPathTest` plus Codex/matrix and residue-correction needle
  tests bound to their owning document sections.

## [0.154.0] - 2026-11-13

### Added

- **OpenCode host support** (issue #66): launcher detection via
  `OPENCODE_PLUGIN_ROOT` (ahead of the Codex branch) with `ZMEM_HOST=opencode`
  and `ZMEM_TIER0=native`; the OpenCode adapter's `storeDirectory` occupies
  the second `ZMEM_DATA` precedence slot; the new `opencode-plugin/` package
  (`zmem-opencode`, peer-pinned `@opencode-ai/plugin` 1.18.3) wires the live
  SDK hooks (`experimental.chat.system.transform`, `experimental.session.compacting`,
  `event`) plus the `zmem_recall` / `zmem_session_start` tools through
  `skills/memory/scripts/opencode_bridge.py` — one python subprocess per
  injection over the #158 selector, no lane, fail-open everywhere, and
  unknown-session drives never inject under a shared identity; canonical
  OpenCode Turn transcript capture over the live SDK event envelope
  (`properties`-nested payloads, `time.completed` terminality, part-id-keyed
  streaming, own-session finalize; fixture and flattened shapes still read);
  `ZMEM_CAPTURE=0` disables capture entirely and the mining lane applies
  capture-mode redaction + hermes-parity bounds; `mine-history
  --source opencode`; a doctor OpenCode-adapter check (`pass` / `fail` /
  `not_applicable`) with report aggregation for the new status; drift
  coverage for `opencode-plugin/` via `_SURFACE_DIRS`.
- Deterministic OpenCode fixtures + generators under
  `tests/fixtures/opencode/` (probe pair, transcript family, and the #158
  envelope built through the real selector).

### Changed

- **Promotion skills default is now the four-directory box-wide list**
  (`~/.codex/skills`, `~/.claude/skills`, `~/.zcode/skills`,
  `~/.config/opencode/skills`) in the launcher, `host.py`, and the
  `schema.py` fallback — claude/zcode-originated promotions now also write
  the codex and opencode skill dirs (issue #66 contract; help text and
  closeout docs updated to match).
- Fleet capability matrix: OpenCode `recall`, `precompact`, and
  `explicit-recall` flip to registered (system transform / compaction hook /
  the zmem tool surface); `session-start`, `explicit-write`, and capture /
  retention rows remain explicit capability gaps.

### Fixed

- **Host-canary hermeticity** (issue #351): the canary's driven-child
  environment now strips the ambient project/session marker families
  (incl. `OPENCODE_PLUGIN_ROOT`), remote-routing and log-rotation knobs,
  and the store-selection knobs; pins the launcher watchdog (60 s), the
  namespace-resolve budget (30 s), and the context budget; sandboxes child
  `HOME`/`USERPROFILE` into the canary data dir (schema allowlist: `home/`);
  retries the seed spawn on transient failures only (3 attempts, monotonic
  cap); and a documented `ZMEM_SESSION_CADENCE=0` kill switch (default on)
  lets the canary suppress the background session-cadence worker that races
  the tier-2 read. `tests/test_host_canary.py` gained fault-injection and
  hostile-ambient regression coverage.
- The `_store_guard` import in `tests/test_host_canary.py` now follows the
  decoy pins, so bare developer runs are not guard-aborted.

## [0.153.0] - 2026-11-13
### Security
- Entity-identity disclosure boundary (issues #459): a credential-shaped
  canonical name or alias can no longer leak through an entity card's STORED
  row or any rendered card surface. At composition
  (`build_entity_card_text`) the whole card text passes a two-layer mask —
  layer 1 removes every fold-equivalent occurrence of a credential-shaped
  identity value (the `Entity:`/`Aliases:` header, mention `text=` lines,
  and `source_ref=` lines; every ASCII casing and fullwidth/Cf variant in
  either direction; punctuation-wrapped `(v)`/`[v]`/`/v` forms), with the
  fold map preserving whitespace boundaries (`pass word:12345` never
  matches identity `password:12345` while whitespace-containing identities
  fold and match as a whole); layer 2 runs the shared token mask
  (`_mask_entity_display`) over the remaining text for non-identity
  credential shapes in mention content/source_refs. Benign `label:port`
  cards are byte-identical. The `entities` metadata on recall/get/explain
  renders masks its `name` field at the source helpers
  (`entities_for_memories`/`entities_for_memory`), which also covers the
  delivery-ledger matcher fuel.
- Read-time guard for pre-existing raw cards (issues #459): every render
  exit for `entity_card`-typed rows — recall (plain/JSON/fence, incl.
  as-of history and the passive injection lane), injection details,
  `explain` (results build and the `--for-injection` replay), `list`
  (human and JSON, superseded rows included), and `get` — masks `content`
  AND re-derives `content_norm` from the masked content via the write
  path's own normalizer. Layer-1 identity candidates resolve WITHOUT a
  live entity row: the current DB identities for `source_ref=card:<eid>`
  UNION the card's OWN structural header (`Entity:`/`Aliases:` lines), so
  dead-entity cards (merge deletes the source entity while the card keeps
  rendering), renamed entities, and removed aliases still mask
  (already-masked headers carry `[REDACTED_SECRET]` and no-op). Read-path
  masking failures refuse (a broken shared registry never falls back to
  raw output). The card CLI (`entity-card build|refresh`) exits 2 with a
  bounded stderr diagnostic and empty stdout when the registry breaks, and
  the organize planner classifies the failing entity as `skipped` with one
  bounded stderr warning per planner evaluation while the sweep (and every
  later organize stage) continues — the five-key report contract
  (`created/refreshed/unchanged/removed/skipped`) is unchanged.
### Fixed
- Guarded co-fit retry in the launcher's `translate()` (issue #213): when
  translated content and the operator `systemMessage` cannot co-fit at the
  full budget, the message's encoded marginal size is given back to the
  content — the content is re-fitted at (budget − marginal) and the notice
  attached when the re-fitted content is still useful (at least 256 bytes
  of payload, never the bare truncation marker) and the completed envelope
  provably fits the budget. This supersedes the 0.48.0 (issue #154)
  content-wins trade-off FORWARD: above the 256-byte floor the notice now
  survives budget saturation; below it (and on every degenerate retry
  budget) the content-wins floor still drops the notice and keeps the
  full-budget content fit. The no-message and message-only branches are
  byte-identical, and the #154 completed-envelope budget invariant holds
  on every branch.
## [0.152.0] - 2026-11-13
### Fixed
- `--content -` stdin reads now decode UTF-8 explicitly regardless of the
  stdio codec, locally and in remote mode (issue #460, PR #461 review
  F-002/F-003): the local dispatch site wraps the raw buffer in an
  `io.TextIOWrapper` (`encoding="utf-8"`, `errors="replace"`, default
  universal newlines), and the remote-mode `_resolve_content` reader decodes
  the raw buffer through the same `io.TextIOWrapper` policy, so a cp1252-stdio Windows host can no
  longer mojibake non-ASCII content (or mint lone surrogates in remote mode).
- The stdin path normalizes newlines (review F-002): on Windows this
  restores the base text layer's translation; on POSIX, where the base stdin
  read stored `\r`/`\r\n` verbatim, it is new behavior. The CRLF a text-mode
  parent (Hermes/MCP on Windows) emits is normalized back to `\n`, so near-cap multi-line writes are measured on the logical length
  and stored as the LF text the caller sent (the argv path stores its
  argument verbatim and performs no newline translation). Invalid UTF-8 bytes store as
  U+FFFD under the disclosed `errors="replace"` policy, now pinned by tests.
- `SKILL.md` (Large content) and the `add`/`update` `--content` help text now
  state the stdin contract: UTF-8 decode regardless of the stdio codec, and
  CRLF normalized to LF.

## [0.151.0] - 2026-11-12
### Fixed
- The graph-seed recall arm honors `--as-of` on EDGES, not just rows (issue
  #248): a `memory_link` created after the requested instant can no longer
  pull a pre-cutoff neighbor into an as-of candidate pool. Edge eligibility
  now follows the same "created at or before that instant" law as one-hop
  link expansion — offset spellings compare as UTC instants, and a
  malformed edge timestamp fails closed (the edge is not traversed);
  invalid programmatic `as_of` values keep the established lexical
  fallback. Live recall (no `as_of`) is byte-identical.
- Belief-head correction quotes select the truly newest `updates` edge
  (issue #248): `memory_link.created_at` is now ordered as its parsed UTC
  instant — offset-aware and subsecond spellings order correctly, and a
  malformed timestamp ranks below every parseable instant instead of
  sorting above every date string. Microsecond precision (ties past the
  sixth fractional digit resolve by the documented (src, dst) tiebreak).
### Changed
- **Occurrence retention contract (issue #389 item 1):** `memory_occurrence`
  rows now SURVIVE soft tombstones of USER event rows (`update`,
  `supersede`, consolidate absorb — including imported tombstones, which
  route through `supersede`): historical `--as-of` recall surfaces the
  event inside the tombstoned row's validity window instead of permanently
  losing it at the first update. Generated-row writers (organize stale
  summaries, entity reconcile) keep same-transaction cleanup, and hard
  deletes (`purge`, import-store) still remove occurrence rows through the
  side-table registry. Event→event updates additionally inherit the
  occurrence onto the replacement row; validity windows partition at the
  tombstone instant (no as-of double-count).
- The temporal recall arm projects the occurrence triple onto recalled
  event rows (issue #389 item 2): rows reached via the temporal arm carry
  additive `occurred_start` / `occurred_end` / `mentioned_at` (WHEN the
  event happened) alongside `valid_from` (when it was written). Purely
  additive — stripping the three keys reproduces the pre-change envelope
  bytes exactly; documented in SKILL.md.
- `--prompt-timestamp` is threaded through the PASSIVE surfaces (issue #389
  item 3): the UserPromptSubmit hook forwards the payload's prompt
  timestamp (`prompt_timestamp` key preferred over `timestamp`; strict
  ISO-8601 validated, dropped silently when invalid — never a store-child
  exit 2), the Hermes provider search/prefetch paths (schema, cache keys,
  queued background jobs, offline snapshot serving), the MCP
  recall/search/prefetch tools, the fleet transports, and the remote
  broker accept and forward it, so a divergent `ZMEM_TEST_NOW` never
  overrides an explicitly supplied prompt time on any lane that has one.
  The wall clock remains the fallback where no prompt time exists; the
  CLI `prefetch --prompt-timestamp` flag is forwarded on both the live
  remote lane and the offline snapshot serve.
### Added
- One-process test isolation for the temporal/env-writing suites (issue
  #389 item 4): the affected modules run green in ONE pytest invocation
  with the module order swapped (reset helpers, direct SQLite seeding,
  subprocess stores, and module constants unified on the frozen shared
  store path; ambient clock mutations moved to per-class setup with
  cleanup; import-frozen constants pinned by the driver). A committed
  canary (`tests/run_temporal_isolation_canary.py`) runs both orders and
  is wired as a bounded CI lane.
- The generated temporal fixture is digest-pinned (issue #389 item 5):
  `tests/test_temporal.py` asserts the SHA-256 of
  `phrases.expected.json` so in-place edits are detectable; the
  hand-authored `phrases.json` literals remain the correctness oracle.

## [0.150.0] - 2026-11-11
### Security
- Entity report surfaces now mask credential-shaped names at display time
  (issues #455, #366): `entity-list` (names and alias lists), `entity-merge`
  dry-run (both name sites and the alias-collision join),
  `reclassify-entities` dry-run/apply envelopes, and
  `reconcile-entity-aliases` dry-run/apply envelopes (orphan names, suffixes,
  `merged_rows` names, owner names) render `[REDACTED_SECRET]` instead of the
  raw value. Detection = exact secret-head tokens (password/passwd/secret/
  token/api-key/api_key/apikey/credential/auth as whitespace-trimmed
  `[:_=-]`-delimited segments or adjacent pairs — attribute-assignment
  shapes like `DB_PASSWORD=12345`, `DB_PASSWORD = 12345`, and dot-joined
  keys like `db.password=12345` — including behind an earlier separator
  (`redis:db.password=12345`, `--config=db.password=12345`) and the
  dot-joined head spelling `api.key=12345` — mask too, while bare
  whitespace without punctuation, bare dotted hostnames, and non-head env
  suffixes (`db.password-prod=1`) do not) plus the shared redaction
  registry; legal `label:port`
  names (`localhost:8080`, `server:8080`) render unmasked, and
  prefix-shaped words (`tokenized-service`, `authentication-service`,
  `author`) are not masked. Masking is display-only — stored entity/alias
  rows, the classifier, resolve/write paths, and entity-card construction
  are untouched — and fail-closed: the reports never fall back to raw
  output (a registry that becomes unavailable after startup makes the
  renderer refuse — dry-run exits 2 with empty stdout, apply reports from
  the committed state; a registry missing at process start fails the CLI at
  import before any report runs).
### Documentation
- `skills/memory/SKILL.md` carries the dated, owner-confirmed #366
  entity-kind classifier decision record (five precision rows keep
  spec-literal with no guards; the 30-row `classify.json` fixture stays
  frozen; the linear host regex + ASCII-strict IPv4 hardening landed via
  #365), plus the PRR-013 recall `--json`/`--explain` no-LF-contract record
  and the #455 masking contract.

## [0.149.0] - 2026-11-10
### Added
- `store.py reconcile-entity-aliases --dry-run|--apply [--json]` (issue #358):
  report — and behind `--apply`, merge — pre-widening orphan identities
  (`<kind>:<name>` `other` entities) onto the entity that now owns their
  suffix alias, with terminal-owner chain resolution, cyclic-chain refusal
  (`skipped_cycle`/`cycle_ids`), first-delete-then-reinsert alias moves, and
  UNIQUE-respecting link moves. Run it after a vocabulary-widening upgrade
  and BEFORE the next purge (a purge reaps linkless orphans and their old
  alias form).
### Changed
- `reclassify-entities --apply` envelope fields are now measured under the
  write lock (issue #367): `scanned` and `before_other_link_share` are read
  inside the write transaction pre-UPDATE instead of replaying the pre-lock
  proposal, while `changes`/`changed` still enumerate the pre-lock proposal
  (rows re-verified under the lock; a foreign write between scan and lock
  fails the apply closed).
- `reclassify-entities --apply` reports success from the committed state when
  its envelope cannot be printed (closed stdout / broken pipe / encode
  failure): exit 0 plus a stderr note, never exit 2 for a committed apply
  (issue #367).
- `reclassify-entities --apply` and `reconcile-entity-aliases --apply` refuse
  an unmigrated store up front with the rescan-secrets-style message (issue
  #367; shared `_require_supported_schema_stamp` helper). A NEWER store
  routes through the forward-compat gate instead (its NOTICE/override
  semantics apply — `ZMEM_ALLOW_NEWER_SCHEMA=1` is honored on these apply
  arms).
- `reconcile-entity-aliases --apply` tombstones a merged orphan's live
  entity_card in the same transaction (output-silent inline update:
  `superseded_at` = `valid_until` set, supersede reason recorded, and the
  card's `memory_vec` row removed like every other tombstone path), so a
  merged identity can no longer strand a live card whose recall suppression
  is gone; the terminal owner's card rebuilds via the cadence sweep.
- The invalid `ZMEM_ENTITY_KIND_WEIGHTS` warning truncates the echoed key
  (one bounded line; issue #367).
- `ReclassifyTest._seed` delegates to the fixture generator's `emit_store`
  (issue #368): `make_reclassify_fixture.py --emit-store` + the documented
  dry-run regenerate `reclassify-expected.json` outside any test; the
  generator docstring now states the insertion-order truth; SKILL.md
  documents the writer-lease advisory semantics + concurrent-apply outcomes,
  the pre-apply backup/undo path, and the ALL-namespaces scope of
  `entity-list`/`reclassify-entities`; `operator-snapshot.json`'s fixture
  block is now test-pinned; the hermes `_PROVIDER_RUNNER_HEADS` copy is
  pinned equal to `ops_tokens.RUNNER_HEADS`.


## [0.148.0] - 2026-11-09

### Fixed (issues #428 + #433, collated)

- **Task-text correlation key retires the 0.138.0 aged-head residuals (issue
  #428).** The delegation identity now reaches the store-side seam on the
  local lane: a host that names the child's id in the delegating call
  (`tool_input.agent_id`) has the hook body forward it as
  `--delegation-agent-id`, which TAGS the parked prompt; the child's
  SubagentStart `agent_id` is forwarded as `--consume-agent-id` (new on
  `recall`, `recent` and `prefetch`, beside `--consume-tasktext`), and
  `consume_task_text` hands that child exactly its own tagged prompt
  regardless of age or newer siblings. New RESERVATION RULE: a consume
  without a matching id never takes, ages out, or counts a tagged entry —
  the FIFO + aged-head rule (unchanged 300 s band) runs over UNTAGGED entries
  only. Ids are normalized identically in the hook body and the ledger
  (string, stripped, 1-128 chars, no control characters, no leading `-`;
  anything else is treated as absent; a parity test pins both).
  **Upgrade impact: none on probed hosts.** Claude Code, Codex and ZCode do
  not supply an id at park time, so every production stash stays untagged
  and behavior is byte-identical to 0.138.0 (the frozen #427 guard set is
  unchanged and green); the SubagentStart id simply finds no tag and falls
  through.
- **Remote mode refuses the new id flags by name instead of dropping them.**
  `--delegation-agent-id` / `--consume-agent-id` on remote `recall`/`recent`
  and `--consume-agent-id` on remote `prefetch` exit 2 naming the flag (the
  fleet lane never parks, so a remote id has nothing to match). Found by the
  new dest-completeness guardrail in the same silent-drop class: remote
  `recall --state-hint` (issue #397) was forwarded to the hub WITHOUT the
  hint; it is now refused by name like `--moment`.

### Added

- **Executing end-to-end harness for the hub installers (issue #433).**
  `tests/test_installer_e2e.py` runs the REAL `scripts/fleet/install-hub.sh`
  and `install-hub.ps1` with stubbed host commands (tailscale, systemctl,
  scheduled-task cmdlets) and a side-effect log: the occupancy refusal must
  precede every host mutation (default and explicit HTTPS port), the
  task/service health check must precede the serve re-point with the
  parameterized ports in its argv, and a re-run converges (the shipped
  installers re-execute the serve re-point with byte-identical argv; exactly
  one target-port handler remains). Standing reorder mutants (host mutation
  hoisted above the preflight; serve hoisted above the health check) are
  generated at runtime and must be caught. The Linux happy path runs only
  inside a private mount namespace (`sudo -n unshare`) with a temp dir
  bound over `/etc/systemd/system` and the real unit file asserted
  unchanged; it skips visibly where passwordless sudo/unshare are absent.
  PowerShell legs are Windows-only. No installer behavior change.
- `tests/test_tasktext_correlation_supp.py`: hook/ledger id-normalizer parity
  and a remote read-flag completeness guardrail (every `recall`/`recent` dest
  must be refused-by-name or forwarded; the `prefetch` dest set is pinned).

### Review round (swarm-pr-review on this PR, all findings resolved)

- **The park cap is TAG-AWARE (review PRR-001):** untagged entries are
  evicted first; a tagged entry is evicted only when the stash holds no
  untagged entry to drop (an all-tagged over-cap stash still drops its
  oldest — disclosed in SKILL.md and the docstrings). A 17-park session can
  no longer evict a tagged park before its child arrives.
- **Id validators reject unpaired surrogates (U+D800-U+DFFF) and the C1
  control range (review PRR-002):** such an id previously passed validation
  and raised inside the POSIX argv encoder, silently dropping the parent's
  whole recall; it now degrades to the untagged path, the id flags carry a
  per-flag argv-safety guard as defense in depth, and the parity corpus
  pins the new shapes.
- **Retargeted onto main post-PR #452 (review PRR-003):** CHANGELOG union
  newest-first, release surfaces re-emitted, and the tagged-cap behavior
  re-verified against the merged text.
- **The remote read-flag guardrail is behavior-level (review PRR-007):**
  every refused `recall`/`recent` dest and every inline prefetch refusal
  now has an end-to-end pin (exit 2 naming the flag), and the forwarded
  query/namespace/limit are captured against the hub call — deleting a
  live refusal or forward fails the suite.
- Parked ids clear the same secret-redactor as the text (a secret-shaped
  id parks untagged with an audit line), a stash of only tag-reserved
  entries emits a bounded stderr diagnostic, the SubagentStart consume
  branch has invalid-id legs, the installer harness's unnamespaced legs
  snapshot the real unit file (PRR-011), the namespace probe verifies
  `/etc/systemd/system` exists (PRR-012), the ps1 legs require `python`
  on PATH (PRR-013), and the SKILL/README/FLEET surfaces document the
  correlation ids, the remote refusals, and the disclosed cap/timestamp
  residuals (PRR-004/005/014/016).

## [0.147.0] - 2026-11-08

### Added

- **Mixed-version delivery-state skew guard (issue #322).** purge now fails closed BEFORE the store deletion commits when `<data>/ops` holds delivery-state files belonging to a family this client cannot scrub (exit 5 with the store intact and the recovery named, instead of exit 5 after the deletion committed). A `SUPPORTED_DELIVERY_FAMILIES` registry in `storelib/purge.py` is the single source for the eight scrub families (membership only — scrub phase order is unchanged); `doctor --format json` gains a conditional `delivery-state-skew` check naming the skew, the unsupported files, this client's supported family set, and the recovery step. The scan/verify scope covers ALL eight registered families plus the broad legacy ledger/reserve globs (unknown newer-client variants), the residue verify consumes the same list, and a skew refusal now happens before the store is even opened (zero store writes on that path; the recovery text names only the listed files). Inspection failures fail closed (`os.scandir`, never `Path.glob`); the `ZMEM_TEST_LEDGER_FAMILIES` test seam replaces the supported set wherever it is consulted and fails loud on unknown tokens (purge exit 2; doctor warn).

### Changed

- **Stranded-storelib census closure (issue #323).** 19 zero-caller functions left behind by the #158/#117 retirement family are removed with their dead test pins (14 stranded at base by the census plus 5 transitively dead helpers); fixture-only test uses were rewired to the live surfaces (`clear` for mid-session cleanup, `end_delivery_state` for terminal SessionEnd), preserving live behavioral coverage. Removed: delivery_ledger `park_pending`, `consume_pending`, `park_compact_summary`, `consume_compact_context`, `snapshot_for_compact`, `clear_delivery_state`, `read_compact_context`, `discard_compact_context`, `_load_compact`, `compact_path`; cli `_require_capture_governance`, `_require_payload_fields`; ops_tokens `read_retry_state`, `write_retry_state`, `read_delivered_cursor`; beliefs `_head_valid_at`; recall `_explain_target_row`; schema `get_meta`; cross_encoder `set_scorer` (tests inject `_scorer_fn` directly). Review-round additions: delivery_ledger `cap` (zero-caller public accessor) and `delivered_ids` (test-only projection wrapper; every caller now projects the `delivered()` view directly) join the removals, and the census matches AST code references (attribute uses; Load-context names minus every module-level binding — assignments AND parameter names, both proven maskers: a local variable masked `delivered_ids`, `cap = _cap()` and `cap` parameters masked `cap`; aliased imports followed to the imported name; import bindings count as wiring per documented policy) instead of text occurrence — prose, dict-key strings and word prefixes can no longer mask a strand. The coarse module-wide binding exclusions fail loud, never silently: the two known loud false-strands (`organize.rows_by_id`, `recall.key` — each hand-verified wired) are allowlisted in the census with their evidence. `tests/test_stranded_census.py` guards the class permanently (RED at base enumerating the stranded set; green only at the empty set).

## [0.146.0] - 2026-11-08

### Fixed (issues #448 + #449, collated)

- **Host-gate evidence guard: incident-shape detection, `.jsonl` transcript
  scanning, and a whole-file-identity allowlist (#448).**
  `scripts/host_evidence_guard.py` grows three additive surfaces beside the
  unchanged `stdout_raw` payload rule. `unsafe_incident_shape_paths` flags
  a capture-shaped `*.json` dict (a `remote_url` key or any `://` string
  value) whose string values carry a credential key=value assignment — the
  structural shape of the credential that leaked through
  `refs/pull/402/head` (issue #438), which the shipped detector set missed
  because its `\S{8,}` value floor and family-specific shapes predate the
  incident; the new detector uses non-space value semantics (4+ chars,
  quoted forms included, punctuation-bearing values caught).
  `unsafe_jsonl_transcript_paths` scans `.jsonl` transcripts line by line
  (the corpus's only evidence transcript was structurally invisible to the
  `*.json` glob): a malformed line flags the file fail-closed
  (`.jsonl`-only — the claude-run2 malformed-`.json` tolerance is
  unchanged), and a live or neutralized fence open marker whose body
  carries no `[REDACTED:` notice flags its line; memory text is walked
  from every nested string carrier. The allowlist surface
  (`parse_allowlist`/`validate_allowlist`) admits only entries pinning
  path + detector id + the file's CURRENT whole-file git blob sha + the
  zero-based hit ordinal + the total hit count — a hash of a matched
  secret span is structurally refused (the only accepted hash field is
  the whole-file blob identity). The credential key family matches
  ANYWHERE (camelCase `clientSecret`/`accessToken` and suffix compounds
  `SECRET_KEY`/`PRIVATE_KEY` flag; a benign word containing a family
  substring over-matches — accepted noise for a human-review flag), a
  duplicate-key document or undecodable file is FLAGGED fail-closed
  (never silently skipped, never a scan-aborting exception), and the
  incident shape is governed in `.jsonl` transcripts too. The shipped
  corpus's one reviewed hit — the 287-ac7 transcript's deliberate
  SSRF-probe record — is pinned by the frozen jsonl check with its
  whole-file allowlist entry (unsuppressed scan flags it; the entry
  suppresses it; a regenerated transcript invalidates the entry and
  fails the check, the designed re-review trigger).
- **Snapshot-refresh refusal lines also land in the guarded decision log
  (#449, completing #437 AC1's post-hoc-attribution intent).** A refused
  refresh (any shipped class: `hub-unreachable`, `hub-refused`,
  `payload-invalid` — all six refusal branches) appends one bounded line
  to `<data_dir>/zmem-decisions.log` beside the byte-identical #437
  stderr line: `status=silent reason=<class> ids=[] all=[]
  snapshot_refresh=refused`. The shipped decision-log reader
  (`miss_rate.parse_bg_log`) gains the additive TERMINAL
  `snapshot_refresh=` optional group in the same commit (appended after
  `state=` so every earlier positional group index — eval_replay reads
  lane/ver/t_ms at groups[11..13] — is preserved); parsed rows carry the
  field verbatim, `None` on lines that predate it. The two writes are
  failure-independent (rotation problems and a closed/raising stderr
  never suppress the persistent line), the writer creates a missing data
  dir, and `env=None` resolves through the ambient environment.
  Disclosed bounds: a FULL hub outage writes zero refusal lines (the
  broker's offline-snapshot branch returns before the refresh attempt —
  the reconnect stamp, not the decision log, is the outage-window
  evidence); refusal lines appear only when a refresh was attempted and
  then refused. The rows dilute hook-decision aggregates that count all
  parsed lines (`sid_coverage_pct`, period bounds, attribution
  counters); no shipped report branches on `snapshot_refresh` yet.
  Mixed version: a pre-0.146 decision-log reader skips these lines
  whole, and a pre-0.146 `scripts/eval_replay.py` REFUSES the log
  (ReplayError on the unknown terminal field) — do not point an older
  replay evaluator at a 0.146 data dir.

## [0.145.0] - 2026-11-07

### Fixed (issues #442 + #446, collated)

- **Transport failures keep their reason tokens on every remaining
  surface (#442).** The session-start hook's parse gate classifies a
  zero-exit stdout that never parses as a JSON dict (empty, malformed,
  or valid non-dict) as `reason=envelope-error` instead of `omitted`
  (timeout and nonzero-exit arms keep `omitted` per the filed contract).
  The Hermes MCP twin's session prefetch classifies a nonzero store
  child as `store-error` and zero-exit non-dict stdout as
  `envelope-error`, TERMINALLY — before rows extraction, which the
  non-dict list shape previously crashed outright. The Hermes provider's
  local path never parses or injects a failed child's stdout: a failed
  child is a silent `store-error` decision with empty ids/context (the
  decoder is skipped entirely). Provider runner timeouts
  (`returncode: 124, ok: False`) ride the same failed-child arm and log
  `store-error` (previously `empty-pool`) — the normative table's
  "handled upstream" cell reading covers the MCP twin's caller-deadline
  layer, not the provider's local path. The nine-token
  `INJECT_SILENT_REASONS` closed set is untouched; both transport tokens
  ride outside it (route c), and miss-rate exclusion is unchanged.
- **Hermes-side convention-counter bounding (#446).** The hermes
  convention writer bounds its own meta rows: a key-only indexed family
  count triggers a best-effort prune BEFORE the counter write with
  `current_session` = the Hermes payload session id — the
  retain-and-upgrade rule is finally reachable for the hermes id space
  (a live session's legacy row upgrades in place instead of being
  deleted), and a Hermes-only host (no launcher sweep) bounds its rows
  without operator intervention. Cap accounting: the current session's
  parseable row consumes one of `ZMEM_CONVENTION_ROW_CAP` (default 64)
  slots and is never deleted; retained non-current rows prune
  oldest-first (`last_seen`, then key); a first write for a NEW session
  at an exactly-cap population prunes one extra row so the post-write
  total stays at the cap; malformed rows are never deleted, sit outside
  the cap arithmetic, and are reported `unparseable` (including a
  malformed row for the live session); the classification pass — run on
  a dedicated ~1s-timeout connection under the maintenance lock, so a
  contended prune skips instead of stalling other store commands — is
  idempotent (a retained population held above the cap by undeletable
  rows re-classifies and writes nothing). When the prune runs it also
  applies the sweep's age rules — within a pass the age rules, not the
  cap value, govern deletion; raising the cap above the family
  population suppresses the prune entirely, so a Hermes-only host with
  no launcher sweep retains stale rows until the population crosses the
  cap. The retain-and-upgrade rule on the SWEEP
  path still keys `current_session` off `ZMEM_SESSION`: a pre-0.144
  legacy hermes row for a session swept BEFORE its first post-upgrade
  convention write is still removed by that sweep (the writer-side
  prune covers the hermes id space from the first write onward).
- **Sweep meta phase serializes against restore (filed #446 AC3).**
  `prune_convention_meta` (both the real and `--dry-run` arms) acquires
  the maintenance lock BEFORE opening the store and releases it only
  after the handle closes — on Windows even an idle open handle blocks a
  concurrent restore's `os.replace` of `store.sqlite` (reproduced:
  `PermissionError` WinError 5). A live holder skips the phase
  (fail-open, unchanged exit codes). `cmd_backup` needs no such
  serialization: its online SQLite backup is concurrency-safe against
  writers by design.

## [0.144.0] - 2026-11-06

### Fixed (issues #443 + #128, collated)

- **`list` operator surface joins the credential-withhold law (#443 AC1).**
  `store.py list` now selects full content/source_ref/tags, classifies every
  row with the shared `_classify_credential` registry, and renders withheld
  rows as `[WITHHELD: SECRET]` (human arm) / `preview: ""` +
  `withheld_for_secret: true` (JSON arm, additive key — the hub
  `list_memories`/remote route consumers are subset-semantics safe). A
  credential-shaped NAMESPACE is blanked on both arms and in the top-level
  JSON `namespace` echo; withheld rows keep every existing key
  (`superseded_at` status, blanked `tags`, and the injection-risk marker
  computed from the original fixed-vocabulary tag).
- **`export-pack` render surfaces withhold credentials (#443 AC3).** The pack
  body (project AND `user:global` sections), the `# Memory pack:` title, and
  the empty-pack stderr refusal line no longer echo credential content or a
  credential-shaped namespace; withheld rows render the shared marker and are
  never silently dropped. `export-jsonl` and dataset export stay raw fidelity
  artifacts (a withhold would break ingest/checksum round-trips by
  construction); `source show/scan` already redact.
- **Dataset import refuses control-character namespaces (#443 AC2).** The
  import path validates the ORIGINAL namespace string (no `.strip()`
  pre-normalization — leading/trailing C0 previously passed and landed
  verbatim) for BOTH the memories and episodes families, whole-snapshot, in
  the #353 fail-closed position. import-store's hindsight lane was already
  covered via the sync validator (PR #440).
- **The per-session convention-counter meta rows are bounded (#128).**
  `prune_convention_meta` runs inside the sweep under the same
  `--max-age-days` cutoff (raw non-creating URI open; schema gate inside the
  transaction; absent/locked/unreadable/newer-schema stores skip the meta
  phase and keep the file-sweep result): retired legacy
  `convention_count_*`/`_sess_*` rows and non-current legacy
  `hermes_convention_count_*` rows are removed (no age evidence, no live
  writer), stale JSON rows are removed by strict-`<` `last_seen` age, the
  current session's rows always survive (a retained legacy row is upgraded
  to canonical JSON with its count unchanged), malformed rows are retained
  and counted `unparseable`, and every delete/update runs in one
  transaction with rollback. The sweep reports
  `meta convention rows removed=N retained=N unparseable=N`
  (`would prune` under `--dry-run`) and `session-cadence` folds the counts
  into its summary (current-session retention rides the ambient
  `ZMEM_SESSION` the session launcher exports).
- **The live hermes counter value is canonical JSON (#128 AC5).**
  `hermes_convention_count_<session>` now stores
  `{"count": N, "last_seen": "<ISO-Z>"}` (atomic single-transaction
  increment; legacy integers upgrade in place; concurrent ring events do not
  lose updates). The verify hook's twin parser (`_parse_convention_count`,
  kept importable without storelib) reads both shapes — with the old
  `isdigit()` parse the JSON shape would have silently read as 0 and killed
  the convention nudge.

### Review round (swarm-pr-review + swarm-pr-feedback, PR #444)

- **import-store joins the control-char namespace refusal (#443 AC2
  completed).** The sqlite-to-sqlite migration lane now refuses the WHOLE
  import when the source carries a memory.namespace OR episode.namespace
  that is not a string or contains C0/DEL (mirroring the #353 whole-import
  id law) — the destination can no longer receive rows the writer itself
  would refuse, from either namespace-bearing table.
- **Counter-value grammar hardened.** `classify_convention_count` /
  `parse_convention_count` (and the hermes verify-hook twin) now use an
  explicit ASCII-decimal predicate with an int()-parseability gate and catch
  `RecursionError` on deeply nested JSON: a digit-shaped malformed value
  (e.g. `²`, an over-limit digit string) classifies malformed — RETAINED by
  the sweep's meta prune, never deleted — instead of crashing the verify
  hook or being deleted as "legacy".
- **Dry-run opens sidecar-free.** `sweep --dry-run`'s meta phase opens the
  store through `storelib.readonly.open_readonly` instead of a bare
  `mode=ro` URI (which materialized `-wal`/`-shm` residue on WAL stores —
  the base bullet below describes the real-run arm; issue #345 law). The
  real-run meta phase also now treats a locked/garbage/truncated store as
  the documented skip (None) rather than raising past it.
- **Mixed-version note.** A pre-0.144.0 client sharing the store reads the
  new JSON counter value as 0 (its convention nudge stays suppressed until
  the client updates) and an old writer's next increment resets the row to
  a legacy integer 1; both are nudge-cadence effects, not data loss. On a
  Hermes-only host no sweep runs (the bound applies where the sweep runs).
- **Dataset repair path.** A dataset exported from a store that predates
  the control-char refusal and carries such a namespace is refused whole at
  import; the documented repair is purge-in-source then re-export (hand-
  editing rows breaks the checksum + snapshot-hash verification).
- **Peer timestamp grammar.** Sync ingest now asserts `superseded_at` is an
  exact canonical UTC timestamp (same rule and malformed-counted-not-stored
  consequence as `valid_from`/`valid_until`) before it is inherited into
  `valid_until`, closing a lexicographic as-of bypass and a verbatim echo
  on superseded read surfaces.
- Sweep/contract comment corrections (the sweep's meta phase opens the
  store; current-session retention applies to the launcher `ZMEM_SESSION`
  id space — hermes payload-id rows are bounded by the `last_seen` TTL).

### Deferred (owner-disclosed)

- #128 design 1-3 (re-adding the retired `convention-count` writer +
  convention-hook rewiring) is intentionally NOT implemented: the convention
  hook moved to a marker-file cadence and no consumer reads
  `convention_count_*` rows at current main — re-adding the writer would be
  write-only code. The pruner/reporting half of the contract ships in full.
  Residual unbounded marker families (`hermes_pending_failure_`,
  `hermes_failure_captured_` — functional nudge lifecycle;
  `hermes_pending_convention_` — write-only, #323 census owns it;
  `hermes_verify_prompted_`) are disclosed for a follow-up decision.

## [0.143.0] - 2026-11-05

### Fixed

- **Zero-exit transport masquerade classified (issue #435).** A store
  child that exits zero whose stdout is not a JSON envelope (wrapper/shim
  stdout pollution of the version-skew family) no longer logs
  `reason=empty-pool`: the hook's decision line carries the transport
  token `reason=envelope-error` (the zero-exit twin of 0.139.0's
  `store-error`), miss-rate reporting excludes it from the retrieval-miss
  count with the transport-failure caveat, the README/SKILL vocabulary
  names it, and the hermes PROVIDER twin's own decode-to-empty-pool
  masquerade is fixed the same way (regression-pinned). By design the
  token never joins `INJECT_SILENT_REASONS` — the twins' closed sets are
  unreachable for hook transport tokens by construction (the 0.139.0
  precedent).
- **Snapshot refresh refusals are loud and back off (issue #437).** Every
  refusal branch of the broker's refresh ladder now writes one bounded,
  line-normalized stderr line naming the class
  (`hub-unreachable` / `hub-refused` / `payload-invalid`; the id-gate
  detail names the offending row index and id value) while still
  returning False, and repeated failures back off via a best-effort
  `refresh-backoff.json` marker — reconciled with the shipped T-11
  reconnect contract: suppression applies when the broker has no fresh
  pair or the hub ANSWERED a refusal; a transport outage with a fresh
  pair keeps the eager next-moment reconnect retry.
- **Published host-gate evidence redacted; guard widened (issue #438).**
  The six 287-ac7 launcher captures were redacted one way (stdout_raw ->
  the fixed notice, remote_url -> `redacted-hub-url`; structural proof
  fields untouched, README discloses), and the stdout_raw guard moved to
  the production seam `scripts/host_evidence_guard.py`: filename-
  independent for the payload rule, launcher-capture names require a
  well-formed dict carrying the marker (a `{}` is unsafe). Credential
  rotation and the refs/pull/402/head purge remain recorded owner
  actions on the issue.
- **Subagent reflection no longer prompts for trivial read-only misses
  (issue #439).** Failure details on both substrates (transcript and the
  ZCode db path, with command/path recovered via the part-table join)
  are annotated by one shared `capture_quality.classify_failure`
  (trivial / signal / other, conservative read-only-miss rules); a
  subagent whose every failure is trivial writes no parent hand-off
  sidecar and counts into a per-session `filtered_trivial` counter
  (stale-aware lock), which the closeout skill reports. Runner
  failures, user rejections, and unrecognized failures keep today's
  sidecar behavior.


## [0.142.0] - 2026-11-05

Fence-content and delivery-accounting hardening, collated: issues #307 +
#311 + #352 (the #250/#254/#350 follow-up family).

- #307: a hazard neighbour ledgered as a parent's `contradicts` expansion
  child re-renders with its `[CONTESTED LINK: <parent-id>]` marker when the
  parent is re-delivered on a strong-token pretool event (contradicts-only
  release; delivered-derived ids minus explicit `--exclude`; one batched
  query; isolated fail-open to parent-only release on stores without
  `memory_link`; `related`/`supports` neighbours stay suppressed; the
  documented pre-existing parent-release `exclude_ids` asymmetry is pinned).
  Decision recorded on the issue pre-PR (comment 6639125597).
- #311: the partial-exclusion invariant of `expand_recall_links` is pinned
  (`PartialExclusionExpansionTest` — killed by the seeds-derived `have`
  mutant, which survived the whole suite before); the #250 AST guardrail is
  structural (names derived from BOTH ledger sinks `record_undelivered` and
  `reserve` plus the bump sink; plain-binding requirement; rename-resilient
  — `RenameResilienceTest`; NEW no-popularity-filter law closing the
  executed ledger-rowset gap); stale docstrings corrected.
- #352 AC1: continuation lines of stored free-form fence fields (`content`,
  `source_ref`, `tags`) render indented in the canonical renderer, and
  multi-line degraded-fence content continuation lines render indented in
  the Hermes degraded renderer (its content stays inline on the bullet), so
  stored multi-line text can no longer forge `rows_present_in` delivery
  credit for an unrendered row on the validated ingest paths (writer
  namespace validation; sync ingest refuses control-character namespaces
  since this review round) — legacy rows predating validation and the
  import-store/dataset import paths are the disclosed residual (#443);
  `fence_row_cost`
  measures the indented bytes (admission covers unbounded continuations).
- #352 AC2: the Hermes degraded fence carries the canonical provenance
  markers in canonical order (`[PREVIOUSLY]`, `[INJECTION RISK]`,
  `[UNTRUSTED TOOL]`/`[UNTRUSTED WEB]`, the contested marker with the exact
  bare/named algorithm, `[WITHHELD: SECRET]` with content suppression).
- #352 AC3: every explicit surface (recall human + JSON, `recent`,
  `explain` including its verdict-neighbour payloads and the injection
  replay's PRE-BUDGET seam) classifies credential-shaped rows exactly as
  the passive lane, through one shared withheld-stub builder; a
  credential-shaped namespace is blanked in withheld stubs.
- Review round: protected decision/constraint rows are truncated to fit
  under budget pressure — never dropped while a minimal stub still fits
  (an absurd sub-minimum budget still drops them, with a count) — after
  the continuation indent entered the admission cost (regression caught by
  the PR review); withheld stubs keep their trust markers (`[INJECTION
  RISK]`, `[UNTRUSTED TOOL/WEB]`, contested, tier) on every fence — the
  passive hook fence renders the same shared stub builder — so envelope
  risk counts stay honest; the #307 release block warns once per process
  if its query fails instead of failing open silently; explained-verdict
  neighbours classify `source_ref` too; sync ingest refuses
  control-character namespaces, matching the writer path.

**Behavioural changes** (visible): the contested marker re-renders on
strong-token re-delivery (#307); multi-line stored content/source_ref/tags
render with indented continuation lines on the canonical fence, and
multi-line degraded-fence content continuations are indented (#352 AC1);
explicit-lane credential rows surface as `[WITHHELD: SECRET]` stubs instead
of raw content (#352 AC3); the Hermes degraded fence marks provenance on
flagged rows (#352 AC2). Single-line UNFLAGGED rows with non-empty content are
byte-identical in both renderers; empty-content rows lose their trailing
pad; multi-line unflagged rows change only on their continuation lines
(flagged and withheld rows gain markers/stubs as described above);
non-re-delivery paths are byte-identical.

**Evidence note (0.142.0 final)**: the committed canary report records the
pre-publication tree that carries this release's exact runtime code (the
canary→release diff touches only the two evidence reports plus
test-only commits — no runtime surface; the release manifest digests
of the runtime files match the release commit), and the support report's `generated_at` is its own
post-canary write time.


## [0.141.0] - 2026-11-04

### Fixed

- **Read-only surfaces no longer create WAL sidecars (issue #345).**
  `classify-state`, `doctor --expiring`, and every store read reachable from
  the doctor report and the shared CLI read-only opener now open through a
  WAL/journal-aware helper: a quiesced store reads `mode=ro&immutable=1`
  (creates nothing), and a store with `-wal`/`-journal` residue is read
  through a private copy staged outside the data directory (guarded by
  `quick_check`, disclosed on stderr). Doctor's expiry scan keeps a
  lock-observable open on non-WAL stores and fails closed with the
  documented expiry read error on residue stores (the #342 contract,
  oracle-pinned); the doctor report's other opens read a disclosed private
  snapshot on residue stores. The
  session-start hook's source-exists probes read through the same helper in
  shallow mode (residue refuses instead of staging a copy), as do backup's
  integrity check and import-store's source open; query-rewrite uses the
  helper's default arm (quiesced stores open sidecar-free; residue stores
  read a private staged snapshot, preserving the #183 live-committed
  visibility contract). Surfaces that deliberately
  need live WAL rows (page refresh, source scans, write-intent guards,
  mining/metrics/snapshot builders, decision_report/rekey) are unchanged and
  pinned by a live-visibility test.
- **Issue #174 fixtures are tamper-evident (issue #346).** The four fixture
  files now carry test-side SHA-256 pins and both generators' verify modes
  run in-suite; a hand-edited fixture fails CI.
- **classify-state's changed count is actionable (issue #348).** Endpoint
  matching no longer accepts ordinary filenames (`config.json`,
  `US.East`, `deploy.sh`, `image.ai`, `archive.br`, ...): bare hosts require
  a TLD that is not a filename extension; SETTING matches require a
  modifier+noun pair or a `noun=value` assignment, so ordinary prose stops
  matching while the golden mapping is byte-stable.

## [0.140.0] - 2026-11-03

Collated follow-up bundle: issues #429 + #430 + #432 (the PR #425/#426
post-merge closeout family; #310 absorbed by #432 AC2).

- fix(fleet): broker-restore snapshot id gate (issue #429) — the
  broker-restore path (`fleet/snapshot.py` `_build_from_payload`) refuses
  a hub-served payload whose rows container, row shape, or memory id is
  malformed (ValueError naming the offender, `_INGEST_ID_RE.fullmatch`
  semantics; out-of-range integers translated into the same refusal),
  before any destination write; a refused restore leaves the served
  snapshot pair byte-identical. Closes the last un-gated memory-id
  writer from the #353 closed-id-set contract.
- test(store): schema-lock grace binding pinned (issue #430) —
  `SchemaGraceBindingTest` fails any literal re-freeze of
  `SCHEMA_LOCK_GRACE_SECONDS` (mutant-proven), and
  `SchemaLockKnobProbeTest` proves the knob governs the schema-side
  empty-token window end-to-end through the real acquisition chain
  (knob=30 waits out a live empty holder; default breaks the phantom).
- test(hygiene): the four box-env standalone failures fixed (issue
  #432 AC1) — test_compact_reinject / test_recall_hook_behavior /
  test_query_rewrite_hook / test_host_canary now sandbox HOME, strip
  ambient project-dir and session-identity vars (wrong-namespace
  resolution and cross-lane ledger dedup on operator boxes), pin the
  launcher watchdog under self-load, and pin ZMEM_STORE inside the
  decisions-log tempdir (ZMEM_DATA precedence).
- test(js): capture-adapter teardown cannot race the detached writer
  (issues #432 AC2 / #310) — bounded-retry removal
  (`_rmSyncRetry`, ENOTEMPTY/EBUSY/EPERM, deterministic unit-proven),
  plus a load-tolerant 5 s detached-observation deadline (both cited
  windows-CI failure shapes).
- test(ci): expected `::error::` fixture output never reaches the
  Actions annotation stream (issue #432 AC3) — the in-process gate
  verify inside RefreshRefusalPin is captured (redirect_stdout) and its
  refusal diagnostics become a pinned contract; attribution corrected:
  the emitter was test_release_gate_feedback.py, not the freshness-gate
  file named in the issue.
- DeepSeek evidence regenerated at 0.140.0 (real dsh-host canary run,
  7 lanes; support report re-stamped).

## [0.139.0] - 2026-11-03

### Fixed

- **Hook decision line names a failed store child instead of a phantom empty pool.**
  When the store child exits nonzero (partial upgrade: a pre-0.138 store rejects
  the new hook's `--consume-tasktext` with argparse exit 2), the hook's decision
  line now carries `reason=store-error` (single token — the decision-log
  reader's reason slot is `\S+`, reader-parity preserved) plus one bounded
  stderr line naming the rc, instead of silently logging `reason=empty-pool`
  and making a broken transport indistinguishable from a healthy no-match
  (PR #427 closeout D-2b, swarm-critic-adjudicated, owner-approved; pinned by
  tests/test_hook_store_error_reason.py including the reader-parity leg).
  Fail-open posture unchanged: the hook still exits 0 and delivers an empty
  envelope. The miss-rate report joins `store-error` to its deliberate-
  silence exclusion set (a transport failure is not a retrieval miss), and
  the report caveats now name the store-transport cause explicitly instead
  of folding it into the ZMEM_INJECT=0 kill-switch wording — a store-error
  failure is no longer counted as a retrieval miss, and the excluded
  failures are diagnosable as transport (pinned by
  StoreErrorWindowClassificationTest; its mixed-window breadth leg also
  pins the #133-design corollary that a same-session store-error decision
  inside the measurement window can still absorb an adjacent genuine
  miss).

## [0.138.0] - 2026-11-03

Collated #253-remediation family: subagent task-text recall hardening
across eleven issues (#329 #330 #331 #332 #333 #334 #335 #337 #338 #339
#340), maintainer-ratified 2026-11-02.

- **Task-text consume is caller-gated (#339).** The store-side consume of a
  parked delegation now requires an explicit grant: the SubagentStart hook
  lane (`--consume-tasktext` on its recall/recent argv) and the fleet
  broker's SubagentStart prefetch (new optional MCP `consume_tasktext`
  param, threaded transport/remote_gate; the LocalSubprocess transport
  also carries the parameter for API parity but no production caller
  passes it yet). A plain
  `prefetch --moment subagent` with an empty query — or any other
  ungranted caller — is byte-identical to a no-stash session and can no
  longer destructively drain a delegation (the R2 probe: 3 entries -> 2,
  prompt destroyed, never echoed). Fleet rollout policy: lockstep
  broker/hub upgrades (FLEET.md); one skew window degrades (old broker
  loses the bridge), the other keeps the bridge with the old unconditional
  drain open until the paired upgrade.
- **Orphaned-park aged-head skip (#329).** `consume_task_text` drops a
  leading entry older than 300 s in favor of a strictly newer one (exact
  `agent_id` match still outranks the heuristic; malformed timestamps are
  never aged; a sole entry inside the 6h window is always served (the
  window prune still applies); skipped heads leave the write-back). Two disclosed residuals, maintainer-ratified 2026-11-02 (correlation-key
  follow-up tracked in issue #428): an orphan younger than the band still
  shifts by one until it ages out, and a live child delayed past the band
  can lose its prompt to a strictly newer delegation - a failure mode the
  heuristic introduces (pre-0.138.0 a delayed child consumed its own head
  entry).
- **Bridged zero-hit fallback (#337).** A bridged child whose task-keyed
  query matches nothing — the COMBINED query-shaped result: no ordinary
  rows AND no eligible curated pages — now falls back to the recent lane
  (recent floor applied, "Recent memories" header, the #331 carve-out
  retained, first capture replaced, single token admission) instead of an
  empty `empty-pool` context. A page-only hit through its derived bullet
  prose is preserved, not replaced.
- **Park redaction fails closed (#334 AC2).** A raising redactor parks
  NOTHING rather than persisting raw host prose (the sibling source.py
  posture; the straddling-token boundary leak was already fixed in
  0.98.0's redact-first-then-cap and is now pinned).
- **No fsync on the .tasktext sidecar (#340).** The park and consume
  writes skip `os.fsync` (the segment writer's documented posture for a
  regenerable prompt cache); `_atomic_write_json` gains `fsync=True` as
  the default so the 11 other callers keep durability. Disclosed
  residuals (0.138.0 review round): a host crash between the atomic
  rename and disk writeback can truncate the sidecar — the reader then
  discards the WHOLE stash (up to 16 parked prompts), unlike the segment
  writer's one-record loss — and a lost consume write-back can
  re-deliver an already-consumed delegation to the next child. A
  pathologically slow write beyond the removed fsync remains disclosed
  (the issue's Scope names the fsync-skip remedy).
- **Docs truth pass (#330, #338, #329 AC2).** The delivery-ledger docstring,
  SKILL.md, and the corrected 0.98.0 CHANGELOG passage now name all four
  .tasktext interleavings with the measured survivor counts (no "rare";
  "drop-not-swap" corrected to partial-survivor last-writer-wins), the
  three-rung subagent ladder comment, README's passive-flag list
  (`--delegation-prompt`, `--consume-tasktext`, the empty-query-at-
  subagent note), the apply_patch matcher alignment (+ its pinning test),
  and FLEET.md's lockstep note.
- **Pins (#331, #333, #334 AC1, #335).** Four new test files freeze the
  0.98.0 carve-out, event-prompt precedence, Task-tool description
  fallback, NUL strip, redact-first-cap boundary, negative moment gates,
  and the cap order; the stranded-code scan now compares repo-relative
  path parts (#333 AC2 — the absolute-parts filter went vacuous on
  checkouts under a directory named `tests` or `.agents`).


## [0.137.0] - 2026-11-01

### Fixed

- **Hub installers no longer clobber an occupied serve :443 (issue #423).**
  `install-hub.ps1 -HttpsPort <n>` / `install-hub.sh ... [PORT [HTTPS_PORT]]`
  parameterize the tailscale serve HTTPS port (default 443). An installer
  targeting the default :443 runs an occupancy preflight BEFORE any host
  mutation — the refusal leaves the host exactly as found (no half-configured
  boot task/service, no serve re-point) — and refuses when the serve status
  cannot be read (fail-closed) or when the default-port web handler set is
  not entirely the hub's own localhost proxy, naming the escape
  (`-HttpsPort <n>` / `HTTPS_PORT=<n>`). The matcher ships as a shared
  classifier (scripts/fleet/serve-status-classify.sh +
  serve-status-lib.ps1) that the behavioral test executes directly.
  docs/FLEET.md documents the parameter; the contract test pins both
  installers.

## [0.136.0] - 2026-11-01

> Release surfaces (dsh host-gate evidence): the committed canary and
> support-report pair was regenerated from a real dsh-host run at
> `git c1ce99044cba` on this release branch; the zero-runtime-code delta
> between that recorded revision and the release commit is disclosed here
> by this note (self-reference at the release commit is impossible for a
> run-time artifact), and the support fields are unchanged except
> version/generated_at.

### Changed

- **Memory id shape is now enforced at every writer (issue #353).** The shared
  ingest id pattern is anchored for full-string semantics (`\Z`), closing the
  trailing-newline acceptance in sync ingest validation, and the two remaining
  writers validate ids fail-closed: `import-store.py`'s sqlite-to-sqlite path
  refuses a source store whose `memory.id` column carries non-uuid-shaped ids
  (the offending id is named, destination untouched), and dataset bulk load
  refuses a snapshot carrying malformed ids, naming the offending id. Rows
  these paths previously accepted are now refused — a behavior-changing
  tightening to keep the id set closed at every writer.
- **The twelve-kind `entity` CHECK is derived from one source (issue #356).**
  All four DDL sites (fresh `init_db`, `_ENTITY_V16_DDL_RECREATED`, the v16
  staging table, the legacy migration block) now render the kind list from
  `schema_meta.ENTITY_KINDS` via a single helper; the CHECK constraint is
  semantically identical (whitespace inside the rendered list differs from
  the old literals — SQLite semantics unaffected, no consumer string-matches
  the literal), and a ratchet test pins that no hand-written entity-kind
  literal remains.

### Fixed

- **A dead schema-lock holder no longer wedges every store command for the
  full stale window (issue #357).** The schema lock gains the same
  PID-liveness phantom break the maintenance lock has (issue #262 precedent):
  a PROVABLY dead holder's lock is broken identity-checked for the next
  writer, a live holder is never broken, and consumer refusal behavior is
  byte-identical when a live holder exists. Operators get documented
  first-open rebuild duration and backup/restore guidance (README +
  skills/memory/SKILL.md).
- **Schema-16 test-hygiene residuals (issue #360).** The two migration tests
  snapshot `os.environ` before mutating it (restore no longer replays mutated
  values), a guard module pins that every network-capable git invocation in
  the suite runs non-interactively, the self-fixture assertion in
  `test_jsonl_sync` is removed, and the migration-fixture generator refuses
  tracked-fixture targets without an explicit `--allow-tracked`.

## [0.134.0] - 2026-11-01

### Fixed

- **`update_memory` refuses on under-lock taint/namespace drift (#420, Priority).** The #416 under-lock re-read now revalidates the fields the successor actually derives from — taint lineage and namespace inheritance — not just liveness: a consolidate taint-raise or namespace rekey committed in the read-to-lock window refuses the update (value drift only; retryable) instead of minting a successor with stale trust lineage or a pre-rekey namespace.
- **The dedup fold never drops a requested `inject_until` (#420).** The fold entry guard keys on every want-field its match predicate honors (`_want_cls or _want_until`); an add/capture replay carrying `inject_until` against a plain-add seed is now rejected (`expiry_requires_state_target`/`expiry_record_mismatch_on_dedup`) instead of folding `committed, deduped=True` with the deadline silently dropped. Shape answer recorded: until-only add/capture is not a legal NEW op; on the fold path the deadline is either already stored (true replay) or the op is rejected.
- **`apply_ops` failures route through the deadline choke point (#420).** Both failure returns consult the sibling deadline markers and produce the `_store_failure` unknown-outcome envelope, so a deadline-killed write — possibly partially committed — no longer collapses into a clean-looking `store_failure` and the op-queue receipt contract (per-chunk unknown-outcome) holds.
- **Legacy single-token scope reaches the engine (`--namespace-scope`, #420).** A scoped legacy caller (no map entry the engine could resolve `--principal` against) gets its namespace allow-list forwarded to apply-ops, closing the disclosed by-id residual: the engine's in-transaction enforcement now covers by-id mutation targets (id_or_dep-first, the engine's own resolution) and update destination rekeys for legacy callers exactly as for map-mode principals — no hub-side TOCTOU. The flag can only narrow the otherwise-unscoped legacy identity and refuses when combined with `--principal`.

### Changed

- **DeepSeek evidence regenerated at the shipping release; the disclosure ratchet retires (#420).** Both host-gate reports (`canary-report.json`, `support-report.json`) are regenerated from a real dsh-host run at 0.134.0 — the committed support report's known 0.127.0 lag (re-anchored to 0.133.0 by #419) closes for good — and the `SUPPORT_DISCLOSED_*` constants plus the t14 known-divergence tolerance leg are removed: the standing parity gate now demands agreement with no tolerance (undisclosed drift still fails; a reintroduced tolerance is itself a failure).
- **The t14 reconnect-flush observation is bounded (#420 review).** The queued-ops flush check polls the durable queue file to a fixed 60s deadline instead of a single-shot read (the race the 418-420 implementation review caught).

## [0.133.0] - 2026-10-31

### Fixed

- **Model-artifact load-path integrity: every executed artifact on a leg where a pin can exist is now digest-verified from the same buffer it is constructed from (#418).** The minilm tokenizer (`embeddings.py`) is loaded via `Tokenizer.from_buffer` on bytes whose SHA-256 was just compared against the new `embed_profiles.TOKENIZER_SHA256` pin (the checked-in LFS artifact's digest, `da0e7993…`) — a tampered tokenizer now fails open to the degraded path exactly like a tampered model, with `checksum_artifact` naming the file so doctor's remediation names tokenizer.json instead of blaming minilm.onnx (additive availability key; the machine-readable reason vocabulary is unchanged). The explicit `ZMEM_CROSS_ENCODER_MODEL` leg stays operator-vouched, as the cross-encoder bullet below states.
- **Upgrade note (review F-013): hosts whose `tokenizer.json` bytes are not the pinned digest move from embeddings-enabled to degraded after this upgrade.** The tokenizer pin is NEW in this release; the bytes at the resolved models dir must equal the bundled copy (`skills/memory/models/tokenizer.json`) or the upstream Xenova/all-MiniLM-L6-v2 tokenizer.json digest — otherwise embeddings degrade (FTS5/lexical) until the pinned bytes are restored, with doctor naming tokenizer.json as the failing artifact.
- **Cross-encoder profile leg closes the verify-then-reopen window (#418).** `storelib/cross_encoder.py` previously verified the model via a path read (`verify_profile_file`) and then built the session from a second read; both artifacts (model AND tokenizer) are now verified by the digest of the exact buffer that reaches `InferenceSession`/`Tokenizer.from_buffer`, refusing closed to the degraded no-rerank path (`load-error`) on mismatch. The profile registry pins its own tokenizer half (`tokenizer_sha256`, the fixture-pair artifact digest `caef352a…`, import-time validated alongside the model pin). The explicit `ZMEM_CROSS_ENCODER_MODEL` leg stays operator-vouched per the module's load-bearing policy — an operator-named custom artifact has no profile pin — and doctor now states that per leg via a structured `load_policy` field (`explicit-operator-vouched` | `profile-pinned`).
- **Doctor wording truth (#418).** The embedding remediation no longer claims a "checksum-verified … AND tokenizer.json" state that did not exist; it now states each file's actual verification state (both are SHA-256-verified at load against their pins) and, on a checksum mismatch, names the artifact that actually failed. Doctor's probe digest-verifies BOTH artifacts (minilm.onnx and tokenizer.json) through the real CLI and the remediation names the failing one — pinned end-to-end by the in-process doctor test in `tests/test_doctor.py` (`test_doctor_tokenizer_arm_synthesized_probe_isolation`, which stubs only the hashlib boundary and runs the real `_check_embeddings` synthesis, `_recommendations` branch, and `_report_lane_status` arm).
- **Provisioned-model CI lane asserts the tokenizer digest (#418).** The `test-real-model` job sha-verifies the provisioned `tokenizer.json` against `embed_profiles.TOKENIZER_SHA256` in the same loud provisioning boundary that catches LFS-pointer checkouts — wrong-bytes tokenizers now fail at provisioning instead of surfacing downstream.
- **Tests pinning the pre-#418 shapes migrated.** `test_cross_encoder.py`'s digest-gate proof no longer requires the verify-then-reopen bypass to succeed (the buffer gate is pinned directly: path-verifier vouched + wrong-digest bytes still refuses; a both-pins-match positive arm constructs from the verified buffers); `test_final_critic_fixes.py` and `test_model_fallback.py` stubs/patches follow the unified `from_buffer` construction and the tokenizer pin seam.

### Companion (cross-repo)

- zmem #309 closes via the ZaxbyHub/opencode-swarm PR that word-boundaries the deferred-work scanner's bare markers (fix branch `fix/scan-deferred-word-boundary-309`): `ZMEM_MODEL_AUTODOWNLOAD` no longer false-positives the scan, the plural list-header marker shape still reports, and regression cases run in that repo's suite on all three CI operating systems.

## [0.132.0] - 2026-10-30

### Fixed

- **The apply-ops route enforces principal scope for every kind (#414).** The applier's principal rebuild now carries the map entry's `namespaces` allow-list (previously every map principal arrived unscoped, making the engine namespace gate a no-op on the CLI/MCP apply-ops route); an add with an omitted namespace by a scoped principal no longer lands in `user:global`; an update naming an explicit destination namespace outside the principal's scope is refused exactly as the dedicated update tool refuses it; and a non-empty `--principal` that resolves to nothing (unknown id, no map configured, or an entry that fails the map discipline) fails closed for EVERY kind, including add/capture.
- **The hub `snapshot` payload carries `memory_expiry`; offline serve withholds expired state rows (#414).** The payload gains an additive `expiry` family (older consumers ignore it; the 64 MB accounting covers rows + revocations + expiry with the cap refusal re-checked after assembly), and the broker restores the shipped side records into the offline store — an expired state row is no longer injected offline through the missing-side-row-is-live window.
- **Datasets round-trip `memory_expiry` (#414).** Export emits a fifth `memory_expiry` family; import restores records onto live state parents only (tombstoned and filtered-out parents never gain records — the #324 parent-outcome rule), dest-wins on conflict; held-back publication filters the family to surviving parents; exports produced before the family carry no file and still verify (absence tolerated, tampering still fails the snapshot hash). **Forward incompatibility (review F2):** a pre-0.132.0 client importing a new export that carries expiry rows — any live state row produces them — fails with `checksum mismatch` (the old client re-hashes four families against the five-family manifest); the failure is the designed checksum signal, not a silent break.
- **`update_memory` liveness is checked under the write lock (#416).** Two concurrent updates of one live row can no longer both commit: the second writer now refuses (exactly one live successor), and neither tombstone path re-tombstones already-tombstoned history or overwrites tombstone timestamps — `WHERE ... AND superseded_at IS NULL` predicates with rowcount backstops, rollback only when the function owns the transaction.

### Changed

- **deepseek-plugin `package.json`/`package-lock.json` declare the release version (#416).** The package surfaces are bumped in the same release commit as `plugin.json` and pinned by a parity driver so the drift cannot re-open silently.
- **Evidence versions are bound together (#416).** `support_report_problems` gains an optional `expected_version` binding (mirroring the canary gate) and a new `evidence_version_problems` cross-check binds canary-report, support-report, and the release version; the standing t14 gate tolerates only agreement or the exactly-tracked known divergence while the committed support report awaits its dsh-host regeneration; undisclosed drift fails, and the disclosure is pinned to the release that granted it so it retires at the next bump.

## [0.131.0] - 2026-10-30

### Fixed

- **True minilm pin provenance on every operator-facing surface (#413).** The pinned embedding trust root (sha256 `bbd7b466…`, 90,387,630 bytes) is the ORIGINAL OPERATOR-BOX ONNX export of all-MiniLM-L6-v2 — preserved byte-exact in this repo's Git LFS history at commit `3240ea1a0cf3…` — NOT the public Xenova HF export (`onnx/model.onnx`, oid `759c3cd2…`, 90,387,606 bytes). The false "pin is the Xenova export" claim is corrected on `embed_profiles.py` (comment + `MINILM_NOTES`), `SKILL.md` (registry table + notes), `README.md`, `embeddings.py`, `doctor.py` (checksum-mismatch remediation now restores from the release asset), the #376 contract docstring, and `test_embed_profiles.py`; a persistent provenance-contract test pins the full identifiers.
- **Public byte source for the pinned model (#413).** The pinned bytes are published as the GitHub release asset `model-minilm-bbd7b466/minilm.onnx` (a dedicated, never-retargeted tag; the sha-256 verification at every consumer — the CI lane, the `ZMEM_MODEL_URL` download, and the production load path — is the trust boundary, not platform immutability). This completes the `ZMEM_MODEL_URL` operator remediation path and unblocks the CI lane. `PLAN.md` now carries an archive-first guard: any future `git filter-repo`/BFG history rewrite must land only AFTER that asset exists and verifies — the LFS blob is the only in-repo byte source.
- **Provisioned-model CI lane (#413).** New `test-real-model` job in ci.yml: provisions the pinned bytes from the release asset, sha-verifies on EVERY run (cache hits included), ships a fresh `tokenizer.json` beside them (the production embedder requires both files in one dir), exports `ZMEM_TEST_REAL_MODELS_DIR`, and runs the seven frozen #376 contract argvs natively — the five real-model legs are no longer structured-INCOMPLETE on every CI run. Model-absent lanes keep the INCOMPLETE-banner discipline (pinned by a frozen PRESERVING check).
- **Floor-table header count (#269).** `SKILL.md` says "Five distinct floors" over the five-row recall-path floor table (drifted at "Four" since #235 added the fifth); the doc-drift test is renamed to match and gains a count-parsing guardrail (header claim vs table rows, both derived) so the next added floor cannot drift silently.

## [0.130.0] - 2026-10-30

### Fixed

- **promote-store preserves `memory_expiry` records (#324).** A parent-outcome-aware copy pass lands side records only on destination ids that are live state rows — tombstoned and dedup-remapped parents are never revived; an existing destination record wins on conflict; `--dry-run` counts would-copies against the projected post-memory-pass live-state set. A promoted state row now updates without the `state memories require an existing memory_expiry row` refusal.
- **Legacy `ingest-jsonl` commits state rows atomically with their expiry records (#347).** A pre-index pass lets each live state row commit in ONE transaction with its first-in-file side record, closing the half-applied window a concurrent reader could observe; duplicate/conflict semantics behind a consumed first record keep the buffered-apply contract, and unpaired legacy state rows behave as before.
- **`state` memories are writable on every agent surface (#326).** `expiry_class`/`inject_until` flow through hermes `zmem_add`/`zmem_update`, MCP `add`/`update`, the remote transport, the ops applier (`apply_ops` no longer reports committed while silently dropping expiry), and the remote gate (a state add queues WITH its metadata; a state add WITHOUT `--expiry-class` is still refused up front). Loaded and degraded enums agree (F23); the remote CLI queues the pair for add/update.
- **`update` resolves the target's type at action time for expiry flags (#317, owner-directed).** `add` keeps its parse-time refusal; `update` accepts the expiry flags with `--type` omitted on state targets, and genuinely non-state targets keep the writer's refusal. Documented in `update --help` and SKILL.md.
- **Memory-table characterization pin covers column defaults (#318 remainder).** `(type, notnull, dflt_value, pk)` is pinned per column; the NOTICE byte-exact half had shipped with #173 F27 and is recorded as already-fixed on the issue.

## [0.129.0] - 2026-10-29

### Subject-aware dedup — distinct task facts survive similarity (issue #376)

- One shared task-subject compatibility rule at every destructive admission
  point: `add`, `update`, ingest (legacy + cached), and consolidation absorb.
  Rows whose `task:<key>` tags carry explicitly different task subjects
  (repository-qualified keys are distinct) never merge by similarity alone —
  each statement, its tags, source_ref and evidence stay independently
  addressable; a subject-compatible runner-up can still absorb the fold
  (semantic window, indexed/legacy exact lanes, and the bounded per-ingest
  cache all fall through a vetoed nearest).
- Absent or malformed task identity stays compatible (unknown subjects dedupe
  exactly as before); `lesson` rows generalize across task origins; arbitrary
  non-task tags, sessions, sources and shared entities are never treated as
  subject conflicts; the dedup threshold is unchanged (0.85).
- Consolidation: one ordered admission algorithm (rowid-deterministic,
  simulated keeper tag growth) shared by the dry-run preview and the real
  absorb loop, applied before contested-cluster classification; an untagged
  keeper that absorbs one subject will not then absorb a disjoint one.
- Link propagation no longer unions task tags onto subject-incompatible
  neighbors (edges and trust events still form) — closing the second
  cross-subject tag-contamination channel.
- Subject vetoes log a stable, privacy-safe code (`subject_veto` — names the
  existing row id and similarity only, never content), and bounded candidate
  work is observable via the `storelib.write.SUBJECT_COMPAT_EVALS` counter.
- Acceptance contract: `tests/test_subject_dedup_contract.py` (independently
  authored, 7 discriminating checks; the real-MiniLM legs FAIL with a
  structured MODEL_UNAVAILABLE signal when the pinned model is absent —
  hard under the frozen pytest argv form, an explicit named-INCOMPLETE
  banner under the direct-python CI form, where only the model-free legs
  are scored) plus `tests/test_subject_dedup_supp.py` (its link-formation
  assertions are lane-conditional and skip model-absent). No schema change;
  no migration. Writers older than 0.129.0 do not apply the subject guard;
  mixed-fleet stores are structurally unaffected (no format change).
- Feedback-round hardening (swarm review F-01..F-17): consolidation
  re-reads seed/neighbor rows at live state before admission (a grown
  keeper can no longer be re-absorbed via its stale snapshot, which could
  drop earlier merged content from recall); admission vetoes are visible on
  stderr and counted; report `merged` counts only absorbs that landed;
  subject parsing is linear over the canonical `[,;\s]+` tag grammar with
  case-folded keys and a 4096-char ingest tags cap; the `lesson` carve-out
  is symmetric (BOTH rows must be lessons — a writer cannot opt one row out
  by type); the ingest dedup cache keeps the newest window on both writers;
  and the direct-form classifier is structural (prefix-typed), never
  substring.

## [0.128.0] - 2026-10-28

Collated operator-surface hygiene PR (issues #277 #371 #244 #369 #245 #294).

### Fixed
- **#277** — failure-record text is secret-redacted at creation: every failure
  build site in `storelib/mine.py` (transcript details, both rejection-reason
  sites, db details) applies the standard redaction filter before collapse and
  truncation, degrading fail-open to the previous renderer if the redaction
  call ever fails (surfaced as `redaction_degraded` plus a one-time stderr
  notice), so credential-bearing tool errors never persist into
  reflect-hook prompts or the #257 subagent sidecars.
- **#371** — request-scoped principal hardening: `add`, `update`, and
  `session_end` capture the presenting principal once and thread it through
  the namespace guard (the #284 `caller=` seam) and the attribution stamp;
  attribution prefixes are stripped under map mode even when the resolved
  principal yields no stamps (a mid-call map reload can no longer leak forged
  `host:`/`agent:` tags or drop a stamp); non-string tags are str()-coerced at
  the argv boundary; the loader/verifier guard family (non-bool `revoked`,
  oversize token, non-UTF-8-encodable token, SIGHUP path) is unit-pinned.
- **#244** — test isolation is enforced, not advisory: a session guard
  (python `tests/_store_guard.py` wired into every store-touching test file
  minus one documented comment-only exception + pytest conftest; JS twin
  `tests/_store_guard.js`) fails any run whose resolved store is the
  operator's real `~/.zmem` area while the default store file exists
  (explicit env shapes included; silent on ephemeral CI runners, which
  self-identify via truthy `CI`/`GITHUB_ACTIONS` — `CI=false` keeps the
  guard armed), and `store.py add` refuses fixture-shaped writes (seed-shaped
  `--source-ref`, the known fixture namespaces) against that area regardless
  of existence — opt-outs `ZMEM_ALLOW_REAL_STORE=1` /
  `ZMEM_ALLOW_FIXTURE_WRITES=1`.
- **#369** — doctor's token-scope check knows the principal-map auth mode:
  `ZMEM_MCP_TOKENS_FILE` wins over the legacy vars (matching the server) and
  reports the scope shape (principal/scoped/unscoped/revoked counts, never a
  token value) with whole-branch fail-soft containment.
- **#245** — doctor's second-stores check classifies rows tombstoned in the
  canonical store as informational (WARN, never a cutover FAIL —
  `promote-store` refuses to resurrect them by design); genuinely absent ids
  still FAIL; the human summary carries a per-path breakdown.
- Feedback round (swarm-pr-review pr410-20261028): doctor's principal-map
  check gains the fleet lane's hardening — regular-file gate, permission
  verdict, 4 MiB read cap, and an all-revoked map warns instead of passing —
  and `doctor --fleet` contains validator encoding errors as a structured
  fail; the second-stores per-path breakdown names full paths (basenames
  collided); failure `error_type` is redacted and capped; the
  fixture-refusal containment resolves symlinks; the store-guard wiring is
  census-pinned; `session_start`'s include-global decision uses the captured
  principal; stale shebang / second-stores / mcp-token docs corrected.
- **#294** — `store.py` carries `#!/usr/bin/env python` on line 1 (sibling
  -consistent), so the committed 100755 mode no longer invites ENOEXEC
  shell-fallback execution on POSIX; shebang/LF/direct-exec pins added to
  `tests/test_exec_bit.py` (POSIX smoke runs in the ubuntu lane).

## [0.127.0] - 2026-10-28

### Added

- **DeepSeek Harness (dsh) native adapter — Workstream T PR 13 (#374):**
  new `deepseek-plugin/` Cordis package (`@zaxbyhub/zmem-deepseek`) with
  first-accepted-pre-step fenced delivery through the T-05
  `prefetch --reserve`/`prefetch-ack` CLI seam, reservation acknowledgement
  only after observed session admission, `startsRequestSeries` spread-
  preservation, explicit `zmem_add`/`zmem_update`/`zmem_supersede`/
  `zmem_invalidate`/`zmem_recall`/`zmem_search`/`zmem_get`/`zmem_list`/
  **Disclosed boundaries:** the dsh product loader is not part of the
  published `@deepseek-ai` packages — installation is validated at the
  profile-row (`cordis.yml`)/package-contract level only; native canary
  evidence is win32/headless-only (first-class support claims are gated
  by the committed canary + support reports at
  `docs/host-gate-evidence/deepseek/`); compaction reaction is pinned
  with synthetic markers (the real compactor package is absent from
  0.2.1-rc.2); the canary evidence exercises cordis exactly 4.0.5 — the
  declared peer range `^4.0.5` admits other cordis 4.x releases that have
  not been exercised.
  `zmem_recent` tools routed through the same backend (typed
  `ops-enqueue`/`ops-flush --local` receipts; pending remote / committed
  local), identity/lifecycle isolation across concurrent agents, fork and
  synthetic compaction markers, T-11 offline snapshot labelled delivery,
  bounded guidance/policy/kill-switch behavior, and the profile-row
  install/upgrade/activation/uninstall contract with restart honesty.
- **DeepSeek capture, retention, provenance and fleet parity — Workstream T
  PR 14 (#375):** original-user-message correction capture and immutable
  final tool-failure capture through the shared python entry
  (`hooks/lib/zmem-capture-entry.py`) with always-on redaction (including
  the long AKIA/SK-run fallback), content+session dedup under the new
  O_EXCL correction-queue lock, default-off auto-retain honored, bounded
  once-per-session reflection nudge with no self-continuation,
  `mine-history --source deepseek` versioned session-export parsing with
  refusal contracts (Claude-JSONL shapes, unsafe paths, malformed records,
  unsupported generations), `retain-adapt --host deepseek`, the
  `deepseek-plugin` doctor `--fleet` check (version, activation, backend,
  principal, snapshot, queue depth), and the committed native canary +
  support reports at `docs/host-gate-evidence/deepseek/`.
- **Fleet write-path contract residuals (#363):** the generated fleet
  capability matrix carries a principal-authorization input on every
  `ingest` row plus a `$schema` pointer to the committed JSON Schema, and
  `apply-ops` short-circuits byte-identical queued replays
  namespace-scoped with trust/retrieval counters unchanged.
- **Principal-map permission enforcement (#406):** doctor `--fleet` fails
  the fleet-principal check on over-permissive maps (POSIX mode tiers or
  broad Windows ACEs via the shared the self-contained verdict copies in `hermes-plugin/server/auth.py` and `doctor.py` (#408's architecture, now shared)), and the hub
  refuses to LOAD an over-permissive map at startup or mtime-reload
  (keeping the previous generation and logging
  `zmem_mcp_principal_map_permission_refused`).

### Changed

- The `deepseek` lane joins `INJECT_LANES` and every lane/host vocabulary
  (selector, evidence, decision-report, canary-input, fallback `_lane`
  maps, retain hosts, mine sources); `refresh_hosts` canonical manifest set
  is now EIGHT (adds `deepseek-plugin/plugin.json`); the five-lanes
  decision fixture is six lanes / 24 rows.
- Remote-mode CLI: `prefetch` gains a dedicated remote routing band
  (forwarded/refused flag table, authenticated hub identity, `--exclude`
  refused with a named diagnostic) with offline full-envelope serving on
  the no-ok-key `hub-unreachable` refusal shape and a bounded
  reconnect flush; `ops-enqueue`/`ops-flush --local` dispatch store-free.

## [0.125.0] - 2026-10-27

### Fixed
- **Fleet principal maps are refused when their file permissions expose the
  bearer entries** (issue #406, Priority): the owner-only contract the hub
  installers enforce at creation (`install-hub.sh` mode 0600;
  `install-hub.ps1` no broad allow ACE) is now also enforced at hub STARTUP
  (`load_principal_map` exits 2 naming the file and mode), on SIGHUP
  (`force_reload` raises `MapPermissionRefused` — a raise out of a raw
  signal handler terminates the process), on the PER-REQUEST mtime check
  (`maybe_reload` re-checks the permission shape on its once-per-second
  stat — `chmod` changes ctime only — and terminates the process with
  `os._exit(2)`, which the ASGI layer cannot swallow into an HTTP 500),
  and at
  `doctor --fleet` time (the fleet-principal lane fails an over-permissive
  map naming the offending shape — a name-based diagnostic; the hub's
  load/reload path is the enforcement). On Windows the hub's verdict reads
  the DACL (handle-based via `msvcrt.get_osfhandle` on the same descriptor
  that is read — no check/use window): an allow ACE for Everyone / BUILTIN\Users /
  Authenticated Users (the installers' refusal list), a NULL/absent DACL,
  or an inspection FAILURE all refuse (fail-closed — an uninspectable map
  is never served); machine-local principals (including local groups
  and same-machine capability SIDs, which user-profile directories
  routinely inherit) are deliberately out of scope — the refusal list
  is exactly the installers'. POSIX verdicts are mode-bit
  based (any group/other access bit fails). Operators: run
  `doctor --fleet` BEFORE upgrading a fleet to catch drifted maps; fix
  them with `chmod 600` (POSIX) or
  `icacls <map> /inheritance:r /grant "<hub-account>":F` (Windows); a
  systemd-supervised hub restart-loops until the permission is fixed,
  and the Windows Scheduled Task stops after its retry budget
  (install-hub.ps1 RestartCount 3) — both intentional fail-closed
  behavior. Map-writing tests pin 0600.
- **The MCP write path strips client attribution tags under the consumer
  grammar** (issue #395 item 1): `mcp_server`'s add/update strips (and the
  hub flush strip in `storelib/ops.py`) now tokenize with
  `storelib.entity.split_tag_tokens` (the #381 fix the sync lane already
  uses) instead of a hand-rolled comma-only, case-sensitive split —
  `Host:evil` (case-varied), `x;host:evil` (semicolon-delimited), and the
  typed `entity:host:`/`entity:agent:` forms (which mint the same forged
  entities through the extractor) no longer survive. Disclosed
  normalization: tokenized tag strings re-join with commas (`a;b` ->
  `a,b`) on the map-mode add/update path AND on the hub-flush ops strip;
  the legacy single-token MCP mode is byte-identical.
- **A strict-lane peer file can no longer keep an episode summary pointer
  alive through a staged claim** (issue #395 item 2): the episode
  `summary_memory_id` fallback consulted the raw CLAIMED-namespace map, so
  a decoy row colliding with a foreign-namespace store id (landing
  `skipped`, never authored) kept the pointer aimed at the foreign row. The
  fallback is deleted; episode pointers resolve under the SAME set the
  memory-pointer rule uses (allowed store rows UNION authored staged ids
  minus purged ids), so authored summaries and allowed store rows keep
  their pointers and decoys clear.
- Correction recorded on issue #395 item 3: default-mode harvest row
  isolation ALREADY works at base and at the issue's own anchor commit
  (the per-row guard landed in PR #393's own review round); the claim was
  disproved by execution and the behavior is now pinned by a PRESERVING
  test instead of a fix.

## [0.124.0] - 2026-10-26

### Fixed
- **Pretool recall is no longer blind to repository state** (issue #397): a
  bounded, fail-open `git status --porcelain --untracked-files=no` probe
  (armed only for restore/destructive verbs, run at the event cwd with
  `ZMEM_STATE_PROBE_TIMEOUT_S`, default 2s) feeds a `--state-hint` to the
  pretool passive recall; a stored conditional-hazard row (uncommitted-tree
  lexicon + condition marker + negation polarity) receives a +0.15 rank
  bump ONLY under `dirty`, so the row that says "never when uncommitted"
  outranks the unconditional row exactly at the destructive git call
  (motivated by the opencode-swarm PR #3419 probe-wipe incident). The hint
  rides the recall query branch only (recent stays state-blind); clean /
  unavailable / absent hints are byte-identical to today; the decision log
  records `state=dirty|clean|unavailable` on the pretool lane; the global
  relevance floor and trust gates still withhold gated rows (a bump never
  rescues them). Test seam: `ZMEM_TEST_REPO_STATE`.
- **`compose_inject_query` no longer re-derives already-derived ops tokens**
  (issue #314): the lossy single-event re-derivation (which silently
  dropped ring-derived tails whenever the newest event was non-runner
  headed, and truncated runner-headed joins to the `words[1:5]` window) is
  replaced by a SAFETY-only sanitizer (allowlist + secret-shape +
  leading-dash guards + dedup + caps). Windows-shaped interpreter heads
  (`python.exe`, `py`, backslash paths, `.exe`/`.bat`/`.cmd` extensions)
  now resolve to the same runner tokens as their POSIX aliases, with `py`
  canonicalized to `python`. The `compose(prompt, "plainword")` identity
  pin is updated to the new contract (a bare allowlisted word rides the
  tail); derived vocabulary never contains such words, so gold-item
  queries are unaffected (the eval harness derives raw gold ops strings
  before composing, so the committed baseline numbers are unchanged —
  review blocker 2). The Hermes provider's local derivation copy is
  synced to the same normalization (PRR-004).
- **Host-less `project:<owner>/<repo>` keys no longer strand silently**
  (issue #246): `add` still stores them (rejection would break legitimate
  hierarchical namespaces like the suite's `project:t03/harvest`
  fixtures), but emits a structured `namespace_project_near_miss` warning
  naming the canonical `project:github.com/<owner>/<repo>` form. The
  empty-key half of #246 was already fixed by the #166 grammar.

### Added
- **Write-time capture guards** (issue #398): `add` emits a
  `contradiction_link` notice (stderr + structured warnings) when the new
  row conditionally opposes an existing same-namespace row (negation
  polarity + condition marker + shared significant tokens; notice-only —
  no edge, no trust delta, no row rewrite); `--type lesson` rows with no
  trigger-condition marker get a non-blocking `phrasing_advisory`; and
  the session hooks surface exactly one bounded closeout reminder when
  the session wrote rows (`<sha256(sid)[:32]>.wrote`, stamped by
  add/update/supersede/invalidate — and entity-card when a card was
  actually written — on success only; refused writes and no-card builds
  leave no marker; a deduped add still stamps) and no closeout was
  recorded (`store.py closeout-ack --session-id <id>` stamps `.closeout`,
  store-independent; the closeout workflow runs it as Step 7). SessionEnd
  output has no live model turn on most hosts, so the reminder is
  re-surfaced ONCE at the next SessionStart in model-visible context
  (`.nudged` exactly-once marker; the age sweep reaps
  `.wrote`/`.closeout`/`.nudged`).
- **Harvest-paste gate** (issue #247): `corrections.is_harvest_paste` —
  fenced-JSON blocks dominated by harvest-key objects
  (namespace/type/content/signal) are no longer captured as correction
  candidates by the live-capture hook or the Hermes lane — and by the
  auto-retain and history-mine queue lanes (review PRR-003). Line
  endings are normalized, so CRLF-fenced pastes are gated too, and
  deeply nested JSON fails closed instead of raising (review PRR-002).
- **`.tasktext` lifecycle completion** (issue #336): session end removes
  the session's `.tasktext` stash (keyed on the RAW session id, so keyed
  sessions clear correctly); an all-expired consume unlinks the file; the
  backup sweep reaps `.tasktext.tmp.` orphans; the session-end header and
  the stale purge comment are true again. The mid-session `ledger-clear`
  survival pin is unchanged by design; the two terminal-path pins flip
  with this contract change.

**Schema unchanged (19/19)** — no migration; every installed zmem client
on a shared store keeps working.

## [0.123.0] - 2026-10-24

### feat(memory): fleet operations — tailscale-serve hub install, per-machine principals, Litestream, doctor --fleet, peer-exchange migration (issue #291, Workstream T PR 12)

- **`skills/memory/scripts/host.py`**: `StoreConfigError` + the shared `_env_data_dir_checked` kind guard — `ZMEM_DATA` / `CLAUDE_PLUGIN_DATA` / `ZCODE_PLUGIN_DATA` naming an existing regular FILE is refused (previously the value silently composed `<file>/store.sqlite` and surfaced as an unrelated maintenance-lock error). Both `resolve_store_path` and `_resolve_data_dir` (sidecars) share the seam; `ZMEM_STORE` precedence unchanged.
- **`skills/memory/scripts/store.py`**: a PRE-IMPORT preflight converts the refusal to exit 2 with a message naming `ZMEM_STORE` (storelib resolves the store at import time — the preflight is the only seam that can answer cleanly).
- **Containment (fail-loud, never redirect)**: `correction_queue` and `storelib/config` re-raise `StoreConfigError` ahead of their `~/.zmem`/cwd catch-alls (no alternate-destination sidecar/config writes); `fleet/snapshot._serve_offline_read` degrades to `(None, "none")` and `fleet/broker.handle_event` keeps its fail-open envelope under the misconfiguration; `doctor` emits a full error-mode report (store-resolution fail + the fleet checks) instead of a traceback.
- **`doctor --fleet` (issue #291 AC2)**: seven broker-machine checks — `fleet-hub-reachable` (stdlib probe; any HTTP answer is reachable), `fleet-hello-compat` (REAL transport hello; success detected by the negotiated-fields shape — the hub's success payload carries no `ok`; every reachable-but-unsuccessful hello, including the 401-collapsed `empty-pool`, is a FAIL; only unreachable skips), `fleet-principal` (dual-lane: the hub's plural map validated directly with auth-parser parity — fields/duplicates/limits/UTF-8 budgets pinned against `auth._PRINCIPAL_ENTRY_FIELDS` by a test; the broker's singular credential validated by the authenticated hello itself), `fleet-op-queue` (backlog = `status=="pending"` entries only; depth + oldest age; malformed/future timestamps counted separately), `fleet-snapshot-age` (non-creating; absent/incomplete/corrupt/expired/fresh), `fleet-tier0-local` (stray local `core.md` in remote mode -> warn), `fleet-disk-encryption` (the snapshot's mount; `ZMEM_FLEET_FDE_PROBE` on/off seam for operators and tests; undetectable -> warn, never crash). All read-only, all paths non-creating, exit 0 iff no fail.
- **`scripts/fleet/` (new)**: `install-hub.{ps1,sh}` (service on `127.0.0.1` only + `tailscale serve --bg`; refuses a broad-ACL/non-0600 principal map), `install-broker.{ps1,sh}` (per-broker singular credential; the Windows installer hardens the DACL before content and re-verifies after, the Linux installer writes mode 0600 owned by the invoking user; full `/mcp` URL; refuses conflicting effective `ZMEM_HERMES_MODE`/`ZMEM_MCP_URL`/plural map/`ZMEM_STORE` in any scope; validates in a FRESH child with the reconstructed persisted env AND asserts the transport resolves MCP), `issue-principal.py` (strict fail-closed issuance lock — contention and degraded lock both exit 3 with nothing on stdout; an unscoped issuance — every namespace allowed, capabilities never gate add/capture — requires explicit `--allow-unscoped`; atomic owner-only map replacement; token printed exactly once after the write; `--preset off-tailnet` = `read,passive`). The hub's principal map never leaves the hub.
- **docs**: `docs/FLEET.md` gains "Migrating from a peer JSONL exchange" (quiesce -> final `--trust untrusted-peer` ingest -> hub `reembed` -> unset `ZMEM_STORE`, fix file-shaped `ZMEM_DATA`, install the broker credential -> old store read-only OUTSIDE the data dir -> `doctor --fleet` green) and "Hub backup with Litestream" (SFTP replica config, the scratch-restore + `PRAGMA integrity_check` + `doctor --store` drill, and both caveats verbatim: disaster recovery not availability; sidecars are not replicated). README's phase-1 paragraph now points at the fleet contract; `docs/CLOUD.md` gains the off-tailnet least-privilege path.
- **tests**: `tests/test_t12_fleet_ops.py` (arm's-length frozen checks — refusal, directory-resolution pin, fleet family) and `tests/test_t12_fleet_ops_supp.py` (three-limb refusal/preservation, error-mode per limb, no-alternate-destination, non-creation, hello taxonomy incl. a REAL 401 through the transport, credential flow, auth-parity corpus, issue-principal concurrency/locking/preset, installer statics — no wildcard bind anywhere).

## [0.122.0] - 2026-10-24

### feat(memory): declared offline mode — the revisioned, expiring, revocable broker snapshot (issue #290, Workstream T PR 11)

- **`fleet/snapshot.py` (new)**: the offline artifacts under `<data>/broker/` — `snapshot.sqlite` + `snapshot.meta.json` (one rollover pair kept; a meta-write failure after a successful sqlite replace restores the previous pair). The PUBLIC build seam is `build_snapshot` (the only `…snapshot…`-named public callable in fleet): reads a source store read-only, applies the AC5 dual scope law IN THE BUILDER (`user:global` unconditionally plus authorized project namespaces with read-or-wrote activity in the last 30 days — authorization AND recency), writes the scoped pair atomically with owner-only permissions, and refuses a payload over 64 MB (the old pair survives). `_load` opens the snapshot `mode=ro` + `PRAGMA query_only=1`; `_state` settles none/expired/valid against the 72 h default window.
- **Zero-write selector mode**: `select_and_budget_for_injection(..., no_telemetry=False)` — when True, the surfaced-count bump AND both delivery-ledger writes (reserve/record) are skipped. Offline serves are advisory by contract: a row served offline may be re-delivered live after reconnect (disclosed in `docs/FLEET.md`).
- **Broker/Inject lane** (`fleet/broker.py::_handle_read`): on the unreachable branch a valid snapshot serves as the standard #158 envelope with the `[OFFLINE SNAPSHOT r<rev>, <age> old]` label as a broker-emitted fence header (never row content) plus the pending T-09 overlay; an EXPIRED snapshot serves nothing and logs the distinct `reason: "snapshot-expired"`; state none keeps the exact T-08 fail-open. Every unreachable moment writes the persisted `<data>/broker/hub-unreachable.stamp`; on a successful hub read the broker best-effort refreshes under `min(2000 ms, remaining // 4)` AFTER the live result — refresh fires on none/stale (hourly, `ZMEM_SNAPSHOT_REFRESH_S` override)/the persisted unreachable→reachable transition, and the stamp clears ONLY when a refresh completed (a skipped or failed refresh re-arms it).
- **Hermes provider lane** (`hermes-plugin/__init__.py::pre_llm_call`): an McpHttp-prefetch `hub-unreachable` failure serves through `fleet.snapshot._serve_offline_read` (loaded beside the checkout's scripts dir under a unique module name with a scoped, restored `sys.path` entry). The served envelope is the STANDARD #158 key set — the label rides inside `rendered`, no extra keys, passing the strict provider validator; it is not a failure envelope, so the transport-failure cache never suppresses subsequent recall. This lane writes no stamp and runs no refresh (a hermes-only deployment has no refresh writer); state expired degrades to `{}`.
- **CLI lane** (`storelib/remote_gate.py::_offline_read`): on hub-unreachable a VALID snapshot answers `recall`/`search`/`recent` with the live envelope key set projected exactly, PLUS one additive `offline_snapshot` provenance key (the label) and a stderr note (stdout stays JSON-parseable); `list` prints its 3-key object plus the provenance key; `get` prints the row JSON plus the key. An expired or missing snapshot keeps the CURRENT error contract — the CLI reports `hub-unreachable` (the disclosed asymmetry vs the Inject path's `snapshot-expired`).
- **Hub `snapshot` MCP tool** (prefetch-shaped): protocol + deadline gates; principal-bound scope (the token's allow-list — unscoped operator: every namespace — intersected with the same 30-day activity law); one consistent SQLite read emitting live rows (selector-relevant columns, embeddings base64 for the hub's active profile; a broker-side mismatch degrades to lexical retrieval — the payload ships embedding blobs with no vector chunks, so the vec lane finds nothing and every serve is lexical), the revocation list (currently-SUPERSEDED ids in scope only — purged ids are unnamespaced post-purge and emitting them would leak other principals' row identifiers; a purged row's absence from the live rows IS its revocation), an advisory `snapshot_revision`, and a > 64 MB structured refusal (a hub-answered refusal never destroys the previous pair and never clears the stamp). The transport wrapper is `McpHttp.snapshot` (best-effort like `hello`); the hub's `hello` capability list gains `snapshot`. Deliberate deviation from the issue's advisory file list: no separate `store.py snapshot` subcommand.
- **Reason vocabulary lockstep**: `INJECT_SILENT_REASONS` extends to the 9 tuple — `hub-unreachable` (the T-08 transport token) and `snapshot-expired` (the AC2 broker-log reason) join the closed set, with byte-identical fallbacks in `storelib/inject.py` (both arms), `storelib/eval_gold.py` (tally included), and the MCP server twin; the exact-equality pin in `tests/test_inject_silent_reason.py` updates both arms. The classifier still never emits either (remote-mode producers only); the launcher's `reason=omitted` outer-timeout lines stay as-is (one watchdog token, never a tally).
- Docs: `docs/FLEET.md` gains the T-11 delivery section (three lanes, the stamp/reconnect law, the scope law, the CLI asymmetry) and the closed-vocabulary note flips from obligation to shipped; `skills/memory/SKILL.md` gains the offline-degrade paragraph; `docs/CLOUD.md`'s Tier-1 section gains the pack-is-context-not-fallback note (T-11's snapshot is the availability path; T-12's Litestream is hub DR).
- Tests: frozen `tests/test_t11_offline_snapshot.py` (C1-C5) + C6 (t08, pre-existing) + new `tests/test_t11_offline_snapshot_supp.py` (21 pins: the subprocess reconnect transition, stamp arming/cadence, cap refusal, dual scope, unforgeable label, the CLI envelope key set + expired contract + limit threading, the 9-tuple lockstep, the provider-lane envelope shape + structural module purge, hooks-never-build, prev-pair restore, POSIX owner-only permissions, hub-refusal shapes never destroying the pair, unreachable-SessionStart fail-open, payload-built snapshots serving, no foreign purged ids, foreign-sqlite-is-absent).

## [0.121.0] - 2026-10-24

### feat(memory): route the CLI and every explicit memory tool through the broker backend — no split-brain stores (issue #289, Workstream T PR 10)

- **The remote-mode CLI gate** (`storelib/remote_gate.py`, one choke point in `store.py main()` after argparse, before any store access): with `ZMEM_REMOTE_URL` set, `add`/`update`/`supersede`/`invalidate` enqueue a T-09 typed op (`fleet/opqueue`, principal `local`) and print one JSON receipt line `{ok, op_id, op, status: pending, queue, result: queued}` — never creating a local `store.sqlite`; `recall`/`search`/`recent`/`list`/`get` call the hub's MCP tools and print the JSON envelope plus a `[PENDING]` overlay rendered BEFORE the best-effort queue flush; `list` gains an additive `--json` flag; everything memory-table-touching outside those nine refuses with `this command runs on the hub; ZMEM_REMOTE_URL is set` (exit 2), and the verified store-independent sidecar commands (`failures`, `signals`, `corrections`, `queue-*`, `source-exists`, `source-ref-exists`, `ops-append`, `retain`, `retain-adapt`, `ledger-clear`, `delivery-clear`, `hermes-reflect`, `hermes-context --action commit-cursor`) keep their local execution so every remote-mode hook consumer stays alive.
- **Flag-honesty contract**: routed writes accept only the flags the T-09 applier honors (`--confidence/--taint/--evidence/--no-dedup/--expiry-class/--inject-until/--occurred-*/--expected-namespace` and the `state`/`event` types are refused with exit 2 naming the flag, not silently dropped); `--content -` reads stdin before enqueue; capture-mode resolves the `ZMEM_CAPTURE_MODE` intent identically to the local dispatch. Routed reads accept only query/namespace/limit (`--text` is search's query flag) and refuse everything else. Read failures are `{"ok": false, "reason": <r>}` and exit 1: `hub-unreachable` (connect-level only), `hub-response-invalid` (degraded hub response), and — the `get` route only — `hub-refused` (a hub-ANSWERED refusal: not found / namespace-guard denial); the transport's reason is preserved through every branch, and the read call gets its own full deadline window so the flush leg's cold transport import can never starve a healthy-hub read.
- **Config error**: `ZMEM_STORE` set together with `ZMEM_REMOTE_URL` exits 2 naming `ZMEM_STORE`, `ZMEM_DATA` and `ZMEM_REMOTE_URL`. `ZMEM_DATA` alone is legal in remote mode — it names the local data dir (op queue, sidecars, broker cache); the launcher exports it to every hook child, so it cannot carry the hard error (the issue's constraint is narrowed accordingly, disclosed in `docs/FLEET.md`).
- **Hermes provider**: in MCP mode every explicit tool routes through the transport — `zmem_add`/`zmem_supersede`/`zmem_update`/`zmem_invalidate` to the hub write tools, `zmem_search` to the hub `search` tool (one shared row projection), the session-start pull to the hub `session_start` tool with the caller's `limit` forwarded, and the session-end note to the hub `add` tool. Transport failures return structured agent-visible errors. Local-maintenance legs skip with a log line in MCP mode (session-end `organize`/`backup`; native and delegation evidence writes). `_run_store` remains the local-mode path, unchanged.
- **Hub additions**: `list_memories` and `get_memory` MCP tools (namespace-guarded; `get_memory` uses the supersede tool's get-first guard, read-only); `_parse_results` passes the `arms`/`excluded` envelope members through and int-normalizes token counts, so a remote read prints the same key set as its local twin (per-command parity: recent never had `arms`).
- **Compat hooks**: per-call remote guards in `zmem-hermes-reflect.py` (skip `ack-failure` and the MCP-url-less prefetch under remote mode; `hermes-reflect`/`commit-cursor`/`retain` pass through) and `zmem-hermes-convention.py` (skip the evidence write and `hermes-convention`).
- **update `--reason`**: the parser default moves to `None` with the `"updated"` default applied at the single use site via an `is not None` sentinel — behavior-identical locally (an explicit `--reason ""` still refuses), and the remote gate refuses any EXPLICIT `--reason`.
- **Hub self-protection**: the hub's `_run_store` strips `ZMEM_REMOTE_URL` from its own `store.py` children — a hub process carrying the variable (self-referential or stale operator env) no longer refuses every hub-side tool call (the wedge was reproduced at review: rc 2 config-error on the hub's own `add`).
- Docs: `docs/FLEET.md` gains the T-10 delivery section (the full four-band command matrix with every consumer disposition, the hub must-not-export-`ZMEM_REMOTE_URL` constraint, the broker-fallback fail-open family); `skills/memory/SKILL.md` gains the "Local vs remote mode" section.

## [0.120.0] - 2026-10-24

### Fixed

- **live-expiry gate read-path hardening (review follow-up to PR #399 / 0.119.0).** The PR #399 review round (three independent reviews) found a fail-open residual in the belief-head partial-read path, the annotate chunk conflation, a doctor double-scan discard, an empty-deadline doctor/gate disagreement, a stdout-corrupting stderr guard, candidate_lanes value shadowing, docs drift, and coverage gaps — all fixed here; see the bullets below for the shipped laws (unchanged contracts, corrected mechanisms). (issues #342, #343, #344, #349 — collated).** Four conflated epistemic states in the live-expiry gate's read path are now distinguished, each failing closed and surfaced to the operator instead of silently picking the wrong default. No schema change; the new envelope key is keyed-only-when-it-fires and registered in `INJECTION_ENVELOPE_OPTIONAL` (mirrored in the Hermes fallback set); the new doctor report keys are keyed-only-when-they-fire on `--expiring` invocations. On an engaged lane all three expiry fields (`expired`, `candidate_ids`, `candidate_lanes`) describe ONE population — the candidate pool the lane reports — and `expired` counts ids removed from that population (an id the gate removed for an expiry-read reason is counted in `expired` and, as the read-failure subset, in `expiry_read_failed`).
- **annotate fail-open (issue #342).** `_annotate_expiry` no longer treats every `sqlite3.OperationalError` as "pre-v15 store has no side table": only `no such table` keeps the every-row-live law. A read that fails while the table is present marks the un-read, unstamped remainder `_expiry_unread` (rows stamped by earlier chunks or by a caller keep their stamps), the gate withholds those rows (fail-closed — the same direction unreadable deadlines take), the envelope keys `expiry_read_failed: <count>` (only when nonzero; forwarded through `build_injection_envelope` so the hooks/Hermes/MCP wire carries it), and one stderr line names the withholding. Absent-table stores keep byte-identical behavior.
- **belief-head expiry bypass (issue #343).** A belief head's deadline now resolves through its SOURCE rows (`_annotate_virtual_expiry`: the earliest parsed `inject_until` among the head's live sources; a head with no side-rowed sources stamps explicit `inject_until=None` and stays live) — the synthetic `belief:<id>` lookup — which always missed and delivered expired state rows through their heads — no longer decides any head's fate (heads with source provenance resolve through it; only a provenance-less head still falls through to the legacy miss and reads as live). A partial source-side read (a later chunk failing) marks the head unknown and withholds it instead of stamping from the readable subset. All-sources-expired and earliest-source-elapsed heads are withheld and counted in the expired pool; all-live heads still deliver.
- **engaged-envelope population law (issue #344).** On an engaged passive envelope, `candidate_ids` and `candidate_lanes` now describe the SAME deduped pre-gate arrival pool — an id the gate removed appears in both, never in one without the other. The removal counts (`expired`, `expiry_read_failed`) cover exactly that candidate population on every lane — the pre-gate top-`limit` window plus gated arrivals — so an engaged envelope's numbers reconcile against its own `candidate_ids` (a belief head sourced from a state row engages the gate by design, which keys these fields). Not-engaged envelopes stay byte-identical.
- **doctor expiry observability (issues #342, #349).** A failed `--expiring` side-table read (table present) raises at the scan seam and keys `expiry_read_error` into the report (rendered as `Expiring: read failed (...)`) instead of a silent `[]` indistinguishable from "nothing expires"; `expiring_states` is not keyed on failure, and the two scans are independently guarded so a failure of the second can never discard the first's computed rows. A side row whose `inject_until` fails the gate parser's full steps is named in `unreadable_expiry_states` (`memory_id`, raw value, namespace, preview; keyed only when nonempty; rendered as `Unreadable deadlines: N`) — the row the gate deliberately withholds is no longer invisible to the operator. Readable and pre-v15 stores keep byte-identical reports.

## [0.118.0] - 2026-10-23

### Fixed

- **delivery ledger: admit-once record admission on the shipped paths (issues #362, #315, #320, #321 — collated).** The non-reserve record path (every hook, the default MCP prefetch, `recall`/`recent --for-injection`) now records through the admit-once `record_undelivered` API — two concurrent hook fires can no longer both admit a delivery; the loser observes already-delivered. A `refresh_delivered=True` mode keeps the escalation re-delivery and bridged-subagent re-record refreshes working under the shared upsert law (`_entry_replaces`, extracted from the reducer so there is one comparison implementation). `record()`'s lock-free upsert contract and byte format are unchanged (it retains no production caller since this release — compatibility API). The shipped routed path admits under the delivery-state lock with a 2 s retry ladder; its in-lock merged read is O(live segment bytes) by design, the drain stops at the first failed acquire, and the retention reaper reads at most 64 oldest-first segments per call (the listing remains O(live segments); the 7-day sweep is the backstop). The compaction drain now runs on every routed record call — including refresh-only escalation/bridged re-records, which previously accumulated one uncompacted segment per fire. The emission-side window (render before record) remains the disclosed residual bounded by next-turn suppression.
- **feedback sidecar serialization (issue #315).** `record_feedback_event`'s load-all + rewrite-all + replace is serialized by a per-session leaf lock (`<hash>.feedback.lock`, bounded 5 s wait then fail-closed `FeedbackSidecarError` — a lost verdict is worse than a loud failure, though the failure is not always re-appliable: rows whose sidecar records landed before a mid-loop failure keep those records while their counter bumps roll back, so a retry skips them (pre-existing partial-write shape, now reachable via the lock timeout). A killed writer's orphan is broken by the new phantom-liveness check, and the lock file joins the backup sweep's age reap.
- **segment read-path guards (issue #320).** Segment listing and reads refuse non-regular files (`_seg_file_readable`: symlinks on POSIX, reparse points on Windows, FIFOs/directories anywhere) — a planted name in the shared ops dir is never followed or parsed.
- **write-path retention bound (issue #320).** Segments whose every entry is out-of-window under the reducer's freshness rule are unlinked on the write path (lock-free, best-effort) even when compaction cannot run; a failed publication no longer skips the compaction drain.
- **corrupt terminal markers (issue #320).** `OverflowError` joins the corrupt-marker fallback tuple and a parsed non-finite `ended_at` (json `1e400`/`Infinity`) takes the same st_mtime law instead of wedging the session phantom-ended forever.
- **compaction liveness and bounded drain (issue #321).** The backlog drain is a loop of bounded 64-segment passes (8 per call) in their own acquisitions, stopping at the first failed acquire; every pass revalidates its merge against base changes, defers unlinks when its acquire may have broken a stale lock, and verifies its write. Residual: the microscopic stat→replace gap is disclosed in the module docstring.
- **Windows unlink clearing (issue #321).** Segment unlink failures (winerror 32 sharing violations under concurrent readers) retry bounded and then defer to the sweep; `end_delivery_state` can no longer raise after writing the terminal marker.
- **honest duplicate ack label (issue #321, PR #388 crosslink).** `commit_reservation` on a reservation whose ids are already delivered (a killed prior ack) now returns `duplicate: true` instead of a fresh empty commit; the sidecar's committed marker is reconciled; a degenerate reservation with no committable rows is refused (exit 2) instead of being sealed as a duplicate.
- **phantom delivery locks (issue #321, PR #388 crosslink).** A delivery-state or feedback lock whose recorded holder PID is provably dead and whose age exceeds `ZMEM_DELIVERY_LOCK_GRACE_S` (default 2 s) is broken via the host's identity-checked phantom path instead of waiting out the 30 s stale window.
- `snapshot_for_compact` snapshots the merged view (base + live segments) instead of the base ledger only.
- Review-round-2 hardening: compaction's base reads distinguish "empty" from "unreadable" (a transient read failure now defers the pass instead of re-merging from an empty base); failed phantom-lock breaks back off instead of hot-spinning; empty segments are never reaped as vacuously dead; a terminal marker missing `ended_at` takes the corrupt-marker fallback; the feedback sidecar loads before its tmp file exists (no residue on an unreadable sidecar).

## [0.117.0] - 2026-10-22

### feat(memory): durable typed operation queue — op ids, receipts, canonical-id mapping, read-your-writes (issue #288, Workstream T PR 9)

- Schema 19 (purely additive; SUPPORTED and FORWARD both 19): the `applied_ops(op_id, principal)` primary key is the at-most-once idempotency record — a replayed `op_id` reads its verdict and writes NOTHING; ids are scoped per principal so one caller's replay cannot collide with or disclose another's canonical id. A 0.116-era client (FORWARD 18) REFUSES a v19 store with the standard `ZMEM_ALLOW_NEWER_SCHEMA=1` message (update clients on shared-store machines before the first v19 client opens the store); FORWARD-15 clients refuse it the same way.
- `store.py apply-ops --in <jsonl-or--> [--principal] [--json]` + `storelib/ops.py`: typed-op batches (`add|update|supersede|invalidate|capture`) under ONE transaction with per-op SAVEPOINTs; receipts `{op_id, op, status: committed|rejected|duplicate|blocked, canonical_id, deduped}` echo the op kind; a dedup FOLD is `committed`+`deduped` (never `duplicate`); `id_or_dep` resolves through the canonical-id map for ALL mutation kinds; unexpected per-op errors (bad arg types, integrity conflicts) become per-op `rejected` receipts, never a batch abort; the engine enforces namespace scope from the effective principal (scoped tokens can only touch allow-listed namespaces — the target row's namespace is pinned via `expected_old_namespace`/`expected_namespace`) and clamps `taint` to `untrusted_tool` regardless of client claims; queued `capture_mode` is honored with `auto` as the default.
- MCP `apply_ops` tool (pool=write): capability enforcement — `update`/`supersede`/`invalidate` require `mutate`/`admin` for non-legacy principals (revoked first, unknown deny, empty-set deny, legacy allowed); the tool-level `principal` parameter is bound to the authenticated request identity (a mismatch is refused — no impersonation); namespace scope is enforced engine-side for every op including omitted-namespace defaults; oversized batches are refused before serialization and the store's attributed stderr surfaces in the failure detail.
- Capture mode by INTENT (issue AC6), identical on both routes: explicit tool writes (`add`/`update` CLI defaults included) run `auto`; the operator `ZMEM_CAPTURE_MODE` override still wins (normalized through the lower+clamp); operator restore (`ingest-jsonl --allow-tombstones` without `--trust`) stays `manual`; the correction hook threads namespace, type and confidence into every queued capture and falls back to the local correction queue if the enqueue itself fails.
- `fleet/opqueue.py`: append-only per-principal JSONL under `<data dir>/queue/`, redacted BEFORE disk across ALL string args, owner-only, bounded with a PROJECTED size check (`ZMEM_OPQUEUE_MAX_BYTES` 10 MB / `ZMEM_OPQUEUE_MAX_AGE_DAYS` 7; overflow REFUSES loudly), monotonic `client_seq`; writes are ASCII-escaped (`ensure_ascii=True`) and reads split on `
` only (a U+2028 in content can no longer tear the journal), torn-tail appends are newline-safe, rewrites hold a cross-platform file lock and preserve unreadable tails; the broker chunks flushes to the hub's 256-op batch limit, passes the REMAINING deadline, flushes with the authenticated request principal (never a synthetic id), and read-your-writes overlays pending ops as neutralized bounded `[PENDING]` lines — including while the hub is unreachable.
- Hub-side defence-in-depth (#287-ledger residual F4): op content is server-side scrubbed BEFORE any store write; `tags`/`source_ref` are scrubbed and attribution-tag stripped like the standalone tools.
- Tests: frozen checks C1-C6 (`tests/test_t09_op_queue.py`) + unfrozen supp S1-S5 (`tests/test_t09_op_queue_supp.py`) plus the review regression set: end-to-end flush (client queue -> transport -> hub -> receipts), cross-principal id isolation, namespace scope (target-row pin + omitted-namespace denial), impersonation refusal, U+2028 framing, non-ASCII stdin (no encoding pin), torn-tail durability, chunked flush, quarantine-under-default-intent; companion pins advanced (test_evidence_association + test_explain_recall schema-constant pins 18->19; SKILL.md/CUTOVER.md doc-agreement corrected to the real FORWARD-18 refusal).

## [0.116.0] - 2026-10-22

### feat(memory): per-machine broker — remote passive memory for Claude Code, Codex and ZCode (issue #287, Workstream T PR 8)

- New `skills/memory/scripts/fleet/` package: the shared transport (lifted from `hermes-plugin/transport.py`, which is now a re-export shim) extended with `ZMEM_REMOTE_URL` mode selection, `client_protocol`/`deadline_ms` on every hub call, T-05 `reserve`/`prefetch_ack`, T-06 `hello`, and the new `stop_evidence`/`tier0_get` tools; connect failures and deadline hits now carry the DISTINCT `hub-unreachable` fail-open reason instead of collapsing into `empty-pool` (local misconfigurations keep the historical reason).
- `fleet/broker.py` + `fleet/broker_cli.py`: the per-machine broker library — client-side namespace (`resolve_namespace`), session identity, hub-owned Tier-0 core.md fetch/cache with the unreachable fallback (local `core.md` ignored in remote mode), read moments with reservations + acks, and bounded redacted Stop/SubagentStop evidence extraction (secrets AND paths scrubbed, `#257` caps) sent as data; every failure fails open within the launcher budget and appends a `hub-unreachable` line to `<data dir>/broker-log.jsonl`.
- `hooks/zmem-launch.js`: verb-keyed remote routing (`ZMEM_REMOTE_URL` set AND a broker-covered verb -> the broker CLI child; everything else unchanged, so the capture moments and session-end keep their local behavior and the Codex session-end fast path keeps precedence).
- Hub (`hermes-plugin/server/mcp_server.py`): new `stop_evidence` tool (path-shaped-field refusal before any write, `_guard_namespace`, capture-mode-`auto` lesson with `session:` source-ref dedup) and `tier0_get` (hub-owned core.md, bounded, revisioned); `hello` capabilities gain `stop-evidence` and `tier0`.
- Doctor: new `fleet-remote` check (fleet package presence, lifted transport import, last broker-log `hub-unreachable` reason) when remote mode is configured; `docs/FLEET.md` T-08 section documents the routing table and the disclosed divergences; README gains the `ZMEM_REMOTE_URL` row; CI runs the t08 broker checks skip-guarded on both lanes.
- Tests: frozen acceptance checks `tests/test_t08_broker_events.py` (C2-C4) and `tests/test_t08_broker_remote.js` (C1, real launcher vs real in-process hub, envelope equality modulo volatile ids) plus the `tests/support/t08_hub.py` helper; `tests/test_hermes_transport_executor.py` re-pinned to the new deadline reason; unfrozen supp pins in `tests/test_t08_broker_supp.py` (S1-S11, including the swarm-review fixes below).
- Review hardening (swarm PR review, both runs): every hub leg of a moment now carries that moment's REMAINING budget (`deadline_ms`), so a hung hub trips the broker's fail-open path before the launcher watchdog; SubagentStop never injects `additionalContext` (the #204 re-loop hazard) and a Stop with zero failures sends nothing; the broker honors the launcher-resolved `ZMEM_NAMESPACE` and derives PreToolUse/PostToolBatch queries from the tool input like the local path; the hub's ok-less refusal shapes are treated as failures (no phantom "captured" acks) and a failed store write is reported honestly by `stop_evidence`; `tier0_get` is scope-gated (`_include_global_allowed`) like every other read; the broker CLI pins both stdio streams to UTF-8 (cp1252 mojibake/discard on Windows); evidence is redacted BEFORE the 200-char cap; the launcher re-applies the ZMEM_INJECT/ZMEM_REFLECT/ZMEM_CAPTURE kill switches before routing remote; the Tier-0 cache lives under the resolved data dir, never clobbers a good cache with an empty body, and is invalidated when the hub reports `no-core-md`; local tool-call misconfigurations keep the `empty-pool` reason (only connect failures claim `hub-unreachable`); the Hermes shim falls back to `ZMEM_HOME` for copy installs and the provider honors the `ZMEM_REMOTE_URL` alias; doctor reports the last `hub-unreachable` record's age instead of an unqualified "recent".

## [0.115.0] - 2026-10-21

### Security (peer trust boundary)

- **Peer attribution strip now runs under the consumer's tokenizer** (issue
  #381). The untrusted-peer tag strip in `storelib/sync.py` split on commas
  only and matched `host:`/`agent:` case-sensitively, while entity
  extraction splits on comma/semicolon/whitespace and folds prefix case —
  so a peer row carrying `Host:forged`, `AGENT:ghost` or `x;host:forged`
  kept its forged attribution and minted first-class host entities from
  claims the strip existed to remove. The grammar now lives in one place
  (`storelib.entity.split_tag_tokens`, exported and used by both the
  extractor and the strip), prefixes compare case-insensitively, the
  `--attribute-host` stamp is idempotent case-insensitively, and no
  attribution token can survive in any case/delimiter form.

### Fixed (peer ingest lane parity, issue #378)

- **Same-file lineage pointers survive both lanes** (targets landing
  EARLIER in the file). `resolvable_ids` was a pre-batch store snapshot in
  both lanes, so a peer row's `update_of`/`merged_from` pointing at a row
  landing earlier in the SAME file was over-cleared. The strict lane now
  also resolves against ids this file AUTHORS (staged minus pre-existing
  minus purged — authored ids cannot collide with a disallowed-namespace
  store row via a decoy staged claim), and the legacy lane accumulates
  landed ids as the file streams. Disclosed residual (PR #393 review):
  a FORWARD reference (child listed before its target) resolves in the
  strict lane and is still cleared in the legacy lane.
- **Peer-authored lineage cycles are cleared, not stored** (PR #393
  review). The authored union initially let a peer row keep a
  self-referential `update_of` or an A<->B pair — such rows landed and
  `purge` then refused them forever ("cyclic update_of chain"), a
  permanent store wedge. Every authored pointer edge that closes a cycle
  (self-loops included) is now cleared before the clamp runs, in both
  lanes, and the rows stay purgeable.
- **The legacy peer lane scans the ORIGINAL row-carried source_ref** under
  `--source-ref` (issue #378 ADV5). The caller override is no longer applied
  before the capture-policy scan, so a secret-like original ref can no
  longer be masked by a clean `--source-ref` on the legacy lane while the
  strict lane refuses it. A quarantined refusal now records the PRE-policy
  row (the original ref the refusal is about) in the ledger, as the in-code
  contract always promised — with the restored ref REDACTED first, so the
  0600 ledger never becomes a cleartext copy of the credential shape the
  policy just refused (PR #393 review).
- **One shared peer link-collection rule.** Both lanes' `_links` collection
  sites route through a single `_peer_link_outcome_admitted` predicate (the
  landed set: `added`/`tombstoned`) instead of two divergent inline
  conditions, so the admission rule cannot drift apart again.

### Added (harvest trust mode, issue #373)

- **`scripts/ingest_harvest.py --trust untrusted-peer`** gives the harvest
  importer the same trust boundary `ingest-jsonl` got in issue #282:
  `--allow-namespace` gates every row (refusals counted as
  `namespace_refused=` in the summary, never fatal), row-claimed signal
  grounding is demoted to a `claimed_signal:` tag (the store derives taint
  and confidence from the demoted signal, so a harvest claiming `test`
  lands untrusted at peer-grade confidence), row-declared `host:`/`agent:`
  attribution is stripped under the #381-normalized tokenizer with only
  `--attribute-host` stamped, and provenance is caller-derived — a row's
  own `source_ref` never wins in peer mode. Peer rows carry `--no-dedup`
  so they always land as their own row and can never fold into (and
  mutate) a trusted local keeper through dedup-on-write — the same
  no-fold guarantee the ingest-jsonl peer lane enforces in-process. A row
  whose ORIGINAL `source_ref` is credential-shaped is refused (counted)
  instead of silently masked by the caller override, and the `-` content
  sentinel is refused in peer mode (the store child runs with no stdin).
  Flag-contract violations — peer mode without `--allow-namespace`,
  `--allow-namespace` or `--attribute-host` outside peer mode, an
  allow-list value the store's grammar refuses — exit 2 at parse time,
  before the harvest file is read, mirroring `ingest-jsonl`. One peer
  hostile row fails only its own row; the file continues.
  Default `--trust authoritative` behavior is byte-identical to 0.114.0,
  except that `store.py add` gains a general `--no-dedup` flag (the first
  dedup-on-write bypass) which the peer mode drives.
  Recall note: peer harvest rows land at confidence 0.2 (signal demoted to
  none), which is below the 0.25 default-recall floor — they are visible
  via `--min-confidence` and keyword search by design.

## [0.114.0] - 2026-10-20

### Fixed (release integrity)

- **Release gate: freshness no longer skips on equal versions** (issues #325,
  #359b). `--check-manifest-freshness` now verifies the committed
  `release-manifest.json` on every run — the equal-version case is exactly the
  sibling-collision state the old "not a release-prep change" skip waved
  through (live incidents: PR #319, PR #350). A no-bump PR that edits runtime
  files without re-emitting the manifest now fails at PR time; the historical
  "[skip release] + re-emit at the same version" escape is retired (a
  re-emitted manifest at an already-tagged version claims content under a
  published release).
- **Release gate: version-collision and version-ordering checks** (issue
  #354). A PR that claims a release target — any manifest version differing
  from base, or a changed `release-manifest.json` at an equal version — now
  fails when the target version already exists as a published tag (collision)
  or sits below the newest published tag (ordering). ci.yml's freshness step
  fetches tags (`--tags`, previously `--no-tags`) so the check sees a real
  tag universe.
- **Publish workflow verifies before the early exit** (issues #325, #359c).
  `release.yml` runs `--verify-manifest` before the existing-release early
  exit, so a re-run or version collision can no longer skip the only content
  check.
- **All seven host manifests join the content-addressed release surface**
  (issue #359a). `drift.py` discovers version-bearing manifests
  (`plugin.json`/`plugin.yaml`/`marketplace.json`) by name outside the test
  fixtures, so a version bump or tamper on any shipping manifest is
  served-drift-visible in doctor, the session-start hook and
  `--verify-manifest`. The manifest inventory regex is now defined once and
  shared between drift and the release gate.
- **Feedback-round hardening (PR #390 review).** The collision check compares
  parsed version tuples, so spelling variants of a published version
  (`0.112.00`) collide too; tag parsing accepts only strict `vX.Y.Z` names
  (skipped strays are counted in the output) and a non-`X.Y.Z` manifest
  version fails with an actionable diagnostic instead of a traceback;
  malformed manifest JSON (non-object, deeply nested) parses to the standard
  "no parseable version" refusal; an indeterminate tag universe or
  manifest-blob read prints a `::warning::` and an empty tag universe fails
  closed in GitHub Actions; a BOM before a line-1 `## [Unreleased]` heading
  can no longer void the drift census; the duplicate-heading diagnostic names
  the stranded-heading remediation; the collision message distinguishes a
  version-bump collision from an equal-version re-emit. CONTRIBUTING.md now
  documents the release rules (every runtime-surface edit rides a release
  bump; the equal-version re-emit escape is retired).
- **Drift-surface exclusions extended** (`.claude`, `worktrees` path
  segments): nested worktree checkouts carrying manifest-name copies no
  longer flood served-drift with warn-only noise; segment-exact matching
  keeps the shipped `.zcode-plugin/` and `.claude-plugin/` directories in the
  surface, and the release gate's git-less disk-walk fallback now prunes the
  same segments as drift. Note: `refresh_hosts` refuses a checkout whose
  host manifests were edited without a manifest re-emit — re-emit first, then
  refresh.
- **Unreleased-section scan covers every heading** (issue #364). The release
  gate's `[Unreleased]` drift check scans all `## [Unreleased]` headings and
  fails with a diagnostic naming every line number when more than one exists;
  content under any heading is detected. The single-empty-section exit-0
  floor is unchanged.

## [0.113.0] - 2026-10-20

### Added
- **Caller deadlines and split read/write concurrency pools (issue #286,
  Workstream T PR 7 of 12):** the hub now respects the caller's remaining
  budget instead of its own fixed 60 s queue wait and 30 s subprocess cap:
  - Every MCP tool except `hello` accepts an optional `deadline_ms` (the
    caller's REMAINING budget in milliseconds; raw-typed so validation
    happens at the hub gate — bools, strings, containers and negatives
    get the structured invalid-argument refusal naming the field). The
    hub bounds queue admission, the store subprocess timeout and its own
    200 ms response-serialization reserve by that budget; an expired
    call is killed at the deadline and returns the stable
    `deadline_exceeded` error through one shared failure-mapping choke
    point (a write that committed just before the kill is NOT rolled
    back — treat `deadline_exceeded` on a write as an unknown outcome
    and verify before retrying). Multi-leg tools (update/supersede/invalidate's
    read-then-write pairs) span ONE deadline object — each leg runs only
    inside what is left. Calls without `deadline_ms` keep the fixed
    legacy budgets (60 s queue wait, 30 s subprocess).
  - Split pools: passive/interactive reads (recall, search, recent,
    evidence, prefetch, session_start) draw from
    `ZMEM_MCP_MAX_CONCURRENT_READ` (default 8) while writes (add,
    update, supersede, invalidate, session_end, prefetch_ack) draw from
    `ZMEM_MCP_MAX_CONCURRENT_WRITE` (default 8); the legacy
    `ZMEM_MCP_MAX_CONCURRENT` seeds both when the specific vars are
    unset, and the executor is resized to `max(2*(read+write), 16)`
    workers so the semaphores stay the real limit. A burst of writes can
    no longer starve passive injection.
  - Reservation disclosure (the issue's scope constraint): the hub never
    drives `prefetch-ack` for an expired call, and an unacknowledged
    reservation commits nothing and TTL-reaps (the shipped T-05
    mechanism); the residual eager-ledger window for killed NON-reserving
    passive calls — `prefetch` AND `session_start`'s selector leg — is
    narrowed from the 30 s fixed budget to the caller's declared budget.
  - Feedback-round fixes (swarm-pr-review pr388-20261020): a slot granted
    after the budget expired releases the permit and returns the deadline
    envelope instead of spawning a doomed subprocess; a deadline-exhausted
    wait near the timer boundary classifies as `deadline_exceeded`, not
    503; cross-loop semaphore rebinding; the invalid-argument echo is
    bounded (NaN/Inf no longer reachable in the response JSON);
    session_start's deadline exits append their decision line and
    `miss_rate` excludes the boundary reason from the missed count;
    `_pool_semaphore` rejects unknown pool names; new supp checks pin the
    short-deadline success path, the pool knobs, the submit-failure
    guard, and multi-leg recompute.
  - New acceptance checks `tests/test_t07_deadline.py` (frozen:
    queue-admission, kill-commits-nothing with a fake-checkout marker
    probe, read-pool admission under write saturation) plus
    `tests/test_t07_deadline_supp.py` (generous-deadline positive path,
    the raw-value normalization table, expiry-at-entry touches no ledger
    family); the existing semaphore-seam tests are adapted to the split
    pools.

### Changed
- The MCP overload error text now names the pool (`... in flight in the
  write pool; retry shortly`) and, for legacy operators,
  `ZMEM_MCP_MAX_CONCURRENT` seeds BOTH pools — aggregate store
  concurrency doubles (8+8), and the executor resizes to
  `max(2*(read+write), 16)` threads. Set explicit
  `ZMEM_MCP_MAX_CONCURRENT_READ`/`_WRITE` values to control the split
  independently.
- The deadline kill path now surfaces the killed child's captured stdout
  (which may carry a `[zmem] added memory <id>` line proving a write
  committed just before the kill) instead of discarding it.

## [0.112.0] - 2026-10-20

### Added
- **Authenticated hello handshake (issue #285, Workstream T PR 6 of 12):**
  fleet clients can now negotiate compatibility with the hub at runtime
  instead of silently accepting a changed envelope:
  - New MCP tool `hello` (authenticated, no store subprocess) returns the
    hub's full identity: `protocol` major, `event_schema` (envelope
    schema) version, `capture_policy` id, `store_schema` version, the
    active `embed_profile` and `reranker_profile` ids, `zmem_version`,
    and a sorted `capabilities` list (auth mode, reservations, evidence
    paging, …). The unauthenticated `/health` probe stays minimal by
    design.
  - Every other MCP tool accepts an optional `client_protocol` (the
    caller's protocol major, typed raw so validation happens at the hub).
    A major outside the hub's supported window is refused on writes and
    interactive reads with the stable `protocol_incompatible` error
    BEFORE any subprocess (nothing is stored); passive reads
    (`prefetch`, `session_start`) fail open with the empty envelope and
    `reason: "protocol-incompatible"` — distinguishable from
    `empty-pool`, never an error. `session_start` also logs the refusal
    to the decision log. An omitted `client_protocol` is a legacy client
    treated as protocol 1 for one release.
  - New dependency-free module `skills/memory/scripts/protocol.py` is
    the single source of truth for the constants (protocol majors,
    supported window, event-schema version, capture-policy id, error and
    reason tokens) — the same discipline as `schema_meta.py`, consumed
    next by the T-08 broker negotiation loop.
  - CI runs the new `tests/test_t06_hello.py` acceptance checks on both
    matrix legs with a skip guard (the #159 blind-spot rule).
### Fixed
- Review-round fixes (swarm-pr-review pr387-20261020): the embed/reranker
  identity loader logs failures and no longer skips the reranker leg when
  the embed leg fails; hello resolves `zmem_version` with the same
  ZMEM_HOME-first precedence as every identity field and exposes
  `supported_protocol_majors`; a deeply nested `client_protocol` gets the
  stable refusal instead of a RecursionError; the documented
  legacy-compat levers are both named (surgical constant move vs window
  edit) and an empty window tuple is honored; `ZMEM_INJECT=0` now
  dominates a client-supplied `client_protocol` on the passive surfaces;
  protocol refusals log at debug; `--reserve` on an outdated store gets
  an actionable mixed-version error; `miss_rate` excludes the
  `protocol-incompatible` boundary reason from the missed classification
  (the #133 class); fallback-literal and lever comments corrected; new
  unfrozen checks `tests/test_t06_hello_fb.py` cover all 13 gates, the
  raw-value normalization contract, the refusal payload shape, the
  kill-switch precedence, the decision-log leg, and the principal-map
  capability branch.

## [0.111.0] - 2026-10-20

- **Schema 18 — the `event` type and `memory_occurrence` side table
  (issue #178, Workstream K PR 7):** `ALLOWED_TYPES` gains `event`; a fresh
  store and the `ver < 18` migration both create
  `memory_occurrence(memory_id PK REFERENCES memory(id), occurred_start,
  occurred_end, mentioned_at)` + `idx_memory_occurrence_range` in ONE
  transaction, with the version advanced only after both DDL statements
  succeed (a failed migration rolls back the table set, index set, and
  version together). Purely additive — no `memory` column or constraint
  change.
- **The forward-compat window reopens:** `FORWARD_COMPAT_SCHEMA_VERSION`
  moves 15 -> 18 alongside `SUPPORTED_SCHEMA_VERSION` 17 -> 18 (v18 is the
  additive case the window exists for; v16's closure was specific to its
  constrained-table rebuild, and #179's v17 stamp held it because a
  stamp-only bump gives an older client nothing safe to do). NUMBERING:
  #179's `entity_card` bump owns 17 as a stamp-only step, so this DDL
  renumbered 17 -> 18 at rebase — one integer can never carry two schema
  definitions. **KEY OPERATOR NOTE for shared-store
  machines:** a v18 client migrating the store makes every client whose
  FORWARD_COMPAT is below 18 (all 0.10x-era installs carry 15) REFUSE the
  store until updated — update every zmem client on the box (Claude Code,
  Codex, ZCode caches) BEFORE the first v18 client opens the shared store;
  `ZMEM_ALLOW_NEWER_SCHEMA=1` remains the stopgap.
- **Occurrence writes and lifecycle:** `add_memory` gains keyword-only
  `occurred_start` / `occurred_end` / `mentioned_at` (event rows require
  both endpoints; they are clamped through the new temporal window;
  non-event rows carrying any occurrence field are refused with
  `occurrence fields require type=event` and the CLI exits 2 with no
  partial row). The CLI surfaces them as `add --occurred-start
  --occurred-end --mentioned-at`. Every tombstone path
  (supersede/update/consolidate/organize/sync tombstone import) deletes
  the occurrence row in the SAME transaction, and the hard-delete paths
  (purge, import-store) clean it through the shared side-table registry.
  Update transitions: event->event inherits the occurrence onto the
  replacement row; event->non-event cleans; non-event->event is refused.
  A dedup fold is the event->event transition with an EXISTING target, so
  the inherited triple follows the same inheritance rule there: carried
  onto an event target that has no occurrence of its own, keeper wins on
  conflict, and every discard prints a visible warning (an update takes
  no occurrence arguments — what a fold can drop is the SUPERSEDED row's
  inherited data, never caller args). Occurrence data does NOT travel
  through export/import yet — export emits a scoped, counted notice
  whenever occurrence
  rows cannot travel (never dropping metadata silently).
- **`storelib/temporal.py`:** deterministic relative-date parsing for the
  20 fixture phrases against an injected prompt timestamp (UTC calendar
  boundaries; ISO weeks start Monday; calendar quarters; fixed timedeltas
  for the past-N families), plus `clamp_range` (future endpoints clamp to
  the prompt; older-than-3650-days endpoints clamp to the floor). Malformed
  or unrecognized input answers empty — never raises. The only clock input
  is the supplied timestamp.
- **The temporal candidate arm:** `recall` gains `--prompt-timestamp`
  (default: the existing `ZMEM_TEST_NOW` seam); `_rrf_fuse` gains the
  keyword-only fifth list `temporal_ids` (appended after the #176
  entity-weight seam); the arm selects occurrence-overlapping rows in the
  tier namespace under the unchanged `--as-of` validity predicate
  (valid_from inclusive / valid_until exclusive — occurrence time stays
  separate from knowledge validity), ordered by descending overlap
  duration, descending mentioned_at, ascending memory_id, capped by
  `ZMEM_ARM_CAP_TEMPORAL` (default 4, 0..1000, invalid warns and uses 4),
  sliced before fusion. A missing side table, malformed timestamps, an
  unrecognized phrase, or a temporal SQL error yield an empty arm and
  preserve the non-temporal result. Explain reports the same arm
  zero-write; the hook decision log appends `temporal:<post>/<cap>` after
  `graph`, and the miss-rate reader parses it.
- **Add-surface scoping:** the Hermes and MCP `add` surfaces do not
  advertise `event` (they take no occurrence endpoints — the #173 `state`
  precedent; loaded and degraded modes stay in agreement).
- **#172 taxonomy note:** the RFC recorded `event -> defer` with handoff
  #178; this release executes the deferred decision. The frozen RFC
  artifact and its pins are untouched.
## [0.110.0] - 2026-10-19

### Added
- **Evidence-gated automatic retention behind `auto_retain` (issue #177,
  Workstream K PR 6):** one deterministic extractor
  (`storelib/retain.py::extract_candidates`) classifies normalized evidence
  rows — explicit `remember:` rows, decisions carrying a rationale marker,
  `Actually,`-style corrections, and twice-repeated runner errors — into
  REVIEW-QUEUE CANDIDATES only. It never writes a memory row, never opens
  SQLite, and stamps every candidate with the full legacy review shape plus
  `class`, `evidence_ids`, `evidence_timestamp`, `signal=none`, a stable
  32-hex SHA-256 `id` and a `retain_hash` taken over the message that was
  actually persisted (after secret redaction, so the digest cannot be used
  to confirm a redacted secret).
- **Default off, gated three ways:** the new `store.py retain` command is
  disabled unless `<store_dir>/config.json` carries a literal boolean
  `{"auto_retain": true}` (read by the new store-side `storelib/config.py`
  reader; the file sits beside the store file — the queue itself lives in a
  `queue/` subdirectory beside it) or `ZMEM_AUTO_RETAIN=1` forces it on;
  exact `ZMEM_AUTO_RETAIN=0` forces off; any other non-empty value prints
  `[zmem] retain: invalid ZMEM_AUTO_RETAIN` with `{"count":0,"ok":false}`
  and exit 0. A non-boolean `auto_retain` in `config.json` is REFUSED and
  leaves the gate closed, so a config meant to disable retention cannot
  enable it. Exact `ZMEM_CAPTURE=0` is byte-passive (no input read, no queue
  file, no store file). The Hermes provider's #161 `auto_retain` key is the
  provider-home pre-check `sync_turn` consults before spawning a child.
- **Host wiring — what is live and what is not:**
  - Claude/Codex/ZCode Stop and Claude SessionEnd run the stage through
    `hooks/lib/zmem-retain-process.py`, which spawns `store.py retain-adapt`
    then `store.py retain` under a 10s per-child deadline. That seam is
    shared by those four lanes ONLY.
  - The Hermes provider (`sync_turn`, `on_pre_compress`) does NOT use that
    seam; it calls `store.py retain` directly with its own duplicate
    deadline copy.
  - The Hermes compatibility `pre_llm_call` hook does NOT use that seam
    either; it calls `subprocess.run` with its own `ZMEM_MCP_TIMEOUT` clamp
    (8s default).
  - The shared SessionEnd script does NOT run on the Codex SessionEnd
    lane — the Codex fast path returns before that script is spawned, so the
    retention stage there is currently unreachable for Codex.
  - Retention survives on lanes with no transcript path only if the host's
    own payload shape is understood by the matching adapter; see the
    `remember:` classifier note below for the shape sensitivity.
- **Pre-boost correction pricing:** correction candidates take the
  classifier's pattern-table confidence (the live capture path's
  short-message +0.10 boost is intentionally NOT applied to normalized
  evidence rows), gated so the unpadded classifier verdict — including
  question-mark false-positive suppression — always decides whether a row
  is a candidate at all.
- **Outcome rows separate ordering from confidence:** a twice-repeated runner
  error carries the aggregate's `review_priority` as its OWN field and a
  fixed confidence below the stale-prune threshold, because
  `review_priority` is a review-ORDERING weight and the closeout rubric
  forbids it becoming the row's confidence.

### Fixed
- **Retention is now idempotent.** Re-running the same evidence no longer
  appends a fresh copy per hook fire: candidates are keyed by a stable id and
  already-present ids are skipped, under a per-namespace lock, so Stop,
  SessionEnd and the Hermes background worker no longer race each other's
  read-modify-write on the shared queue file.
- **Batch loss on non-ASCII and on odd line separators.** The retention
  stdin seam read with the process locale codec while every writer emitted
  UTF-8, so on a default Windows install non-ASCII transcript text was
  silently corrupted or the whole batch aborted; both readers now decode
  UTF-8 explicitly. JSONL is split on newlines only (a U+2028/U+2029/U+0085
  inside a message no longer shreds the payload) and each row is parsed
  under its own guard, so one malformed line costs that line instead of the
  session.
- **Adapter contracts match the live capture path.** The Claude adapter now
  accepts an absent `isMeta` and block-form `message.content`, and
  millisecond-precision timestamps are accepted and canonicalized, matching
  what `corrections.extract_user_messages` already accepts; the Hermes
  compatibility lane understands the real `user_message` /
  `conversation_history` payload instead of a `messages` key the host never
  sends.
- **Pasted third-party text is no longer promoted as a user fact.** The
  `remember:` match is unanchored, so a quoted answer, an `AGENTS.md`
  excerpt or a diff that merely contained the literal string became a
  highest-confidence candidate; material that reads as quoted or
  machine-authored is now skipped.
- **Retention reports whether it succeeded.** Both verbs answer with
  `{"count":N,"ok":bool}`, where `ok` is false on a partial write, a
  classify failure or an invalid override. Previously every failure path
  exited 0 with empty stdout, so a checkpoint-v2 caller read a partial
  write as success. Diagnostics are appended to a `zmem-retain.log` sidecar
  in the store data directory AND echoed to stderr where the host preserves
  it; the Stop hook runs its python block with `2>/dev/null`, so the sidecar
  is the channel that always survives.
- **Default-off costs almost nothing.** The stage driver checks the gate
  BEFORE reading the transcript, and the Hermes provider and compat hook check
  their own gate before spawning, so a default install never parses a
  transcript on any lane. The Claude/Codex/ZCode Stop and SessionEnd stages
  still start ONE interpreter to evaluate the gate before declining (the shell
  seam cannot read the store-side config without one), so the saving on those
  two lanes is the transcript parse rather than the process start. The hook
  stages are bounded to 3s so they fit inside the launcher's 12s watchdog.

### Known limitations
- The `decision` classification requires a `kind` field that no wired host
  adapter emits, so it is currently unreachable through the shipped lanes;
  it activates only for callers that set `kind` explicitly.
- Retention persists only to the bounded review queue; it never promotes to
  memory on its own.
- No schema change: `SUPPORTED_SCHEMA_VERSION` and
  `FORWARD_COMPAT_SCHEMA_VERSION` are untouched (16/15).

## [0.109.0] - 2026-10-19

### Added
- **Delivery reservations and principal-keyed ledger (issue #284,
  Workstream T PR 5 of 12):** selection and delivery commitment are now
  separate steps for remote callers, the delivery ledger gains caller
  identity, and the reserve→ack path closes the cross-process record race
  (#362; the non-reserve hook path keeps its documented lock-free
  `record()` posture, so #362 stays open for the general case):
  - `prefetch --reserve` returns the selection plus a `reservation` id
    WITHOUT recording delivery — an identical retry inside the
    reservation TTL returns the same ids, so a lost response is no longer
    indistinguishable from a delivered one. `store.py prefetch-ack
    --reservation <id>` commits exactly the reserved ids once (duplicate
    ack is a no-op; expired reservations commit nothing; unknown ids exit
    2). Reservation sidecars live under `ops/resv-*.reserve` with the
    #252 atomic-write discipline, a lazy TTL reap (default 120 s,
    `ZMEM_RESERVATION_TTL_S`), and a per-key unacked cap of 32; the
    backup age sweep and the purge scrub/verify own the family.
  - `--principal`/`--harness` on `prefetch`, `ledger-clear`, and
    `delivery-clear` key the delivery ledger as
    `principal|harness|session`; the MCP server forwards the resolved
    principal's identity for map-mode principals (host/harness presence
    gate — legacy single-token servers keep the byte-identical
    session-only key). Two machines or harnesses sharing a native session
    id never share delivery state.
  - `delivery_ledger.record_undelivered(...)` (admit-once, #362): under
    the delivery-state lock the check+publish is serialized, so two
    processes racing the same (session, memory) admit exactly one and the
    loser observes already-delivered. The local single-process selector
    path keeps its byte-identical one-step `record()` behavior.
  - The reservation path carries the #136/#250 reward-law split through
    the sidecar (per-id `bump` fuel flag reconstructed at ack), so an
    acked delivery records the same query-matched bump-eligibility
    markers a direct `record()` would have, and the render-time
    surfaced-count bump is skipped on the reserve path (reward follows
    delivery). The MCP server pairs `prefetch(reserve=true)` with a
    `prefetch_ack` tool carrying the CLI's duplicate/expired semantics.
  - The envelope registry gains the `reservation` key (keyed only in
    reserve mode; mirrored in the Hermes fallback set); docs/FLEET.md
    documents the reservation workflow and the disclosed ack-vs-ingestion
    gap (the broker can ack only what it emitted, never what the model
    ingested).

## [0.108.0] - 2026-10-19

### Added
- **Authorization-aware selection policy (issue #283, Workstream T PR 4 of
  12):** one namespace-authorization policy now serves the local CLI selector
  and the MCP server alike — unauthorized candidates are filtered BEFORE
  ranking, budgeting and the delivery ledger (a denied row can never consume
  budget or be recorded as delivered), and authorized results are never
  suppressed because some other namespace is off-limits:
  - `select_and_budget_for_injection` accepts `authorized_namespaces`
    (`frozenset | None`). `None` — every local caller — is unscoped and
    byte-identical to the previous selector; when set, the `user:global`
    lane runs only for principals allowed `user:global` and the
    cross-project lane's foreign namespace set intersects the allow-list.
  - Repeatable `--authorized-namespace` on `recall`, `recent`, and
    `prefetch` (selector for-injection paths only; omitted means unscoped).
  - MCP `prefetch`: the whole-response `global-not-allowed` deny (issue
    #159 review) is replaced by the allow-list input — a scoped principal
    now receives its authorized project rows instead of an all-empty
    envelope, and keeps its operation tokens (issue #236 is enforced by the
    selector's cross-lane intersection: foreign projects outside the
    allow-list are never admitted; in-allow-list cross-project rows are
    admitted when operation tokens ground them).

### Fixed
- **MCP `session_start` user:global leak (issue #283):** the selector leg
  (`--session-id`) hardcoded `include_global=True`, so the MCP-side
  conditional `--include-global` was inert there and a principal scoped to
  one project received `user:global` rows in its session-start fence.
  Scoped principals now carry their allow-list on the session_start
  selector leg (the legacy leg's flag is accepted but enforced by its
  `--include-global --global-limit 2` conditional, which stays live and
  byte-identical); unscoped argv is unchanged.

## [0.107.0] - 2026-10-18

### Added
- **`entity_card` — deterministic entity cards, construction, refresh and
  recall (issue #179, Workstream K PR 8 of 8):** `entity_card` joins
  `ALLOWED_TYPES` as the 8th type; the schema stamp advances to **17**
  (stamp-only, no DDL — see the Changed subsection for the upgrade-required
  operator note). This REVERSES the
  recorded #172 taxonomy decision — the same disclosed-reversal precedent
  as the #175 entity kinds (the RFC map is a frozen record, not a veto);
  README and SKILL.md keep the original reject sentence and append the
  reversal. The type is CARD-REFRESH-ONLY: card rows are born only through
  the refresh path, never an interactive add. `add --type` choices derive
  from ALLOWED_TYPES minus `entity_card`; the Hermes and MCP add tools
  validate against the same exclusion; jsonl ingest refuses the type
  line-numbered (ingest bypasses add_memory and must never mint cards —
  the born-only-through-refresh invariant); `add_memory` refuses the type
  without the refresh path's `force_append=True`, and every ordinary write
  rejects any tag carrying the reserved `entity_card_sha256=` prefix before
  mutation.
- **Card construction and refresh:** each qualifying entity (at least
  `ZMEM_CARD_MIN_MENTIONS`, default 5, inclusive) gets one live card in
  `user:global` with `source_ref=card:<entity_id>`, `signal=none`,
  confidence 0.5, a direct-only entity link, and the reserved
  `entity_card_sha256=<hex>` watermark tag (SHA-256 over the card's exact
  UTF-8 bytes). The rendering is fixed-order (`Entity`/`Kind`/`Aliases`/
  `Mentions`/`Last seen`/`Sources`), scores six decimals, provenance capped
  at `ZMEM_CARD_TOP_N` (default 8) rows ordered confidence DESC,
  ingestion_ts DESC, id ASC, `Last seen` spanning EVERY live source row,
  and whitespace-collapsed single-line mention text. An invalid env value
  (empty/non-integer/zero/negative) fails before any card write. Refresh is
  append-only and fail-closed: identical bytes + watermark is a NO SQL
  write no-op; changed content tombstones the old row (both `superseded_at`
  and `valid_until` set) and inserts a replacement with `update_of`;
  any failure rolls back the whole transaction (writer time never reads
  `ZMEM_TEST_NOW`).
- **`entity-card build|refresh ENTITY` CLI:** id-or-exact-canonical-name
  resolution (zero/multiple name matches exit 2), `build` refuses a live
  card (exit 2, no write) and reports `no_card` below threshold, `refresh`
  returns `created`/`updated`/`unchanged`/`no_card` (below-threshold
  refresh tombstones the live card first); `--json` emits one object with
  the exact key order `result, id, entity_id, source_ref, warnings`.
- **Organize cadence sweep:** the card refresh runs immediately after
  entity backfill, in ascending entity-id order, and reports exactly five
  counts — `created`/`refreshed`/`unchanged`/`removed`/`skipped` — under
  `entity_cards` in the organize `--json` report and the session-cadence
  JSON envelope; `--dry-run` computes the same counts read-only. The
  sweep's env configuration resolves BEFORE any write of the run; an
  invalid value skips the card stage (one stderr line, zero counts)
  without aborting organize, and a per-entity apply failure (an oversized
  card, a stale plan) rolls back only that entity's transaction, counts
  the entity as `skipped`, and the sweep continues.
- **Card taint floor:** a card's taint is the WORST OF its own
  signal-derived default (`untrusted_tool` for signal=none) and every
  selected source row's taint — one `untrusted_web` mention makes the
  card itself `untrusted_web`, so the passive untrusted fence withholds
  the card exactly as it withholds the source it aggregates. Disclosed
  redaction tradeoff: cards are written `capture_mode=manual` (the pinned
  mode that preserves the watermark tag), so their machine-assembled
  content is not re-redacted at card-write time; the source rows were
  already redacted at their own writes and the card renders their
  already-redacted text.
- **Cards never travel:** `export-jsonl` omits `entity_card` rows from
  every export shape (live-only and `--include-superseded`) — cards are
  store-local derived state and every ingest surface refuses the type;
  destinations re-derive them via their own organize cadence.
- **Same-fence recall suppression:** `entity_match_ids` gains
  `prefer_cards=True` — a matched entity's live card enters the entity arm
  with that entity's relevance. One suppression pass resolves selected
  card rows by exact `source_ref=card:<entity_id>` plus a direct entity
  link — never card text — and removes ALL live non-card rows linked to
  those entities under the active namespace and `as_of` predicates: the
  fence renders the card, not the mentions it summarizes. The pass runs
  at EVERY merge site: the scoped tier pools with the global tier
  included, the cross-tier merge, the UNSCOPED default surface
  (`namespace=None`), the cross-project hazard pool before its splice,
  and `--explain`'s presented AND deep pools; the suppressed-id set is
  threaded into link expansion's exclusion so a removed source cannot
  re-enter as a 1-hop neighbour. The passive `recent` lane never renders
  cards at all (`entity_card` rows are excluded from every recent pool).
  Queries with no selected card keep their current result; a project-only
  or scoped-without-global recall selects no card and applies no
  suppression. (Disclosed placement: the pass runs after per-tier arm
  caps, RRF fusion, and MMR — per-tier placement is impossible because the
  card lives in `user:global` while its sources live in project fences.)
- **Tests and fixtures:** `tests/test_entity_card.py` (the issue's five
  classes plus the forced-link-failure atomicity, dry-run SHA, writer-guard,
  sweep-isolation, recent/re-entry, taint-floor, TOCTOU, and scoped-site
  tests) and `tests/fixtures/entity_card/` (six/four mention JSONL, the
  exact rendered card, the recall pair, the zero-card oracle) — all
  LF-pinned via `.gitattributes`.

### Changed
- **Schema stamp 16 -> 17: UPGRADE-REQUIRED (issue #179 PR #385 review
  round, 2026-10-18):** the bump is stamp-only (no DDL — a card is an
  ordinary `memory` row), but old clients cannot be fixed from this
  release and would poison themselves on `entity_card` rows (their type
  preference raises on the unknown type and their hooks fail SILENT — a
  fleet-wide memory blackout once any 0.107 host runs a cadence sweep).
  `FORWARD_COMPAT_SCHEMA_VERSION` therefore deliberately STAYS at 15: a
  pre-0.107 client refuses a v17 store loudly at open (the #175
  upgrade-required discipline) instead of silently blacking out. KEY
  OPERATOR NOTE for shared-store machines: every pre-0.107 client refuses
  the store after the first 0.107 client migrates the stamp — update
  every client that shares a store BEFORE the first 0.107 host opens it;
  `ZMEM_ALLOW_NEWER_SCHEMA=1` is the stopgap (proceed at the operator's
  own risk; it never downgrades the store). Sibling #382 (issue #178)
  also claims 17; if it merges first this stamp renumbers to 18 at rebase
  time (documented sibling-collision procedure).
- **Upgrade impact of the card cadence:** after upgrading, the first
  organize/session-cadence run MINTS cards for every qualifying entity
  (five or more live non-card mentions), and same-fence suppression then
  REMOVES the represented source rows from recall fences in favor of the
  card on every card-bearing surface (scoped+global, cross-tier, and the
  unscoped default). Queries with no selected card are byte-identical;
  `recent` never renders cards.

## [0.104.0] - 2026-10-17

### Added
- **Untrusted-peer ingest mode (issue #282, Workstream T PR 3 of 12):**
  `ingest-jsonl --trust untrusted-peer` turns the ingest path into an
  authorization boundary for files whose sender is not authoritative over
  the receiving store (peer JSONL exchange, cloud outboxes):
  - **Trust clamps (clamp, never reject):** a row's self-declared
    `trusted_internal` taint drops to `untrusted_tool`; the claimed signal
    survives only as a `claimed_signal:<v>` tag (stored grounding becomes
    `none`, so dedup's stronger-signal merge can never launder a forged
    claim); `confidence` and `trust_score` clamp to the 0.6 peer ceiling;
    `applied_count`/`violated_count` zero out (they feed promote security
    decisions). `trust_clamped=N` reports rows the policy altered (absent
    trust_score resolves 1.0, so the counter fires on most peer rows by
    design — it reports "policy altered", not "the peer lied").
  - **Namespace allow-list (`--allow-namespace`, repeatable; reject, never
    clamp):** EVERY record kind is gated — memory and episode rows by their
    own namespace; `episode_memory` memberships by BOTH endpoints' resolved
    namespaces; `memory_expiry` by its parent's; standalone `evidence`
    records are refused outright (a peer is never an evidence authority).
    `namespace_refused=N` appears on the legacy summary line in peer mode
    (strict mode refusals are fatal with full rollback, per the lane's
    all-or-nothing contract).
  - **Caller-derived attribution (`--attribute-host`):** row-carried
    `host:`/`agent:` tags are stripped and `host:<value>` stamped; without
    `--source-ref` each row's self-described provenance is replaced by
    `peer:<host-or-unknown>` AFTER the original ran through the
    reserved-ref warning and the capture-policy secret-refusal evaluation
    (a stamp never masks a refusal; the quarantine ledger keeps the
    pre-policy row).
  - **Link hardening:** edges are collected only from rows that actually
    landed this run (an id-collision row can no longer graft the victim's
    edges); each endpoint's namespace must sit inside the allow-list; edge
    scores clamp to the peer ceiling.
  - **Usage guardrails:** `--allow-tombstones` + `--trust untrusted-peer`
    is a usage error (exit 2); superseded rows are dropped (a peer is not
    authoritative over tombstone-shaped history); `--strict` threads the
    same policy with fatal semantics. Default `--trust authoritative` keeps
    the own-export path byte-identical.
- **Tests:** frozen `tests/test_t03_ingest_trust.py` (forged-trust clamp,
  namespace allow-list, attribution stamp, usage-error exit) plus
  `tests/test_t03_peer_kinds.py` (episode/expiry/evidence kind gates, link
  carriage, strict-fatal, authoritative floor); existing ingest suites
  unchanged and green.

## [0.103.0] - 2026-10-17

### Added
- **Request-scoped principals — per-machine token map, revocation and
  server-derived attribution (issue #281, Workstream T PR 2 of 12):** the
  MCP server gains a fleet auth mode. `ZMEM_MCP_TOKENS_FILE` names a JSON
  map of one credential per machine (`token -> {principal, host, harness,
  namespaces?, capabilities?, revoked?}`); the map takes precedence over
  `ZMEM_MCP_TOKEN` / `ZMEM_MCP_TOKEN_FILE` (which keep their exact legacy
  behavior — one startup principal, byte-identical semantics). The verifier
  resolves the PRESENTED token by SHA-256 digest (no entry-identity timing
  leak) to an `AccessToken` whose `client_id` is the principal id, and every
  namespace guard in `mcp_server.py` (recall/search/recent/session_start,
  evidence_for/evidence_show, add/update/supersede/invalidate, prefetch,
  the implicit user:global union, and the ops-token filter) now resolves the
  CALLER's principal per request via the SDK's request-auth context —
  never a startup-resolved config. Unknown or missing request principals in
  map mode fail CLOSED (deny-all, stable `namespace_not_allowed`).
- **Revocation without restart:** a token marked `"revoked": true` (or
  removed) stops verifying on the next request after a map reload — file
  mtime change, checked at most once per second, plus SIGHUP on platforms
  that have it. A reload whose file is unreadable or invalid keeps the
  previous map and logs `zmem_mcp_principal_map_reload_failed` (a corrupt
  rewrite defers pending revocations until a valid rewrite lands). A
  malformed, empty, or duplicate-principal-id map is a hard startup error
  (exit 2), matching the never-silently-un-scope rule.
- **Server-derived write attribution:** in map mode, `add` and `update`
  strip client-supplied `host:`/`agent:` tags and stamp the presented
  principal's `host:<id>` / `agent:<harness>` on every stored row; `update`
  merges the stamp onto inherited tags (benign tags survive, stale
  attribution is replaced). Legacy-mode writes are byte-identical to before.
- **Capabilities (parse-only forward compat):** a map entry may declare
  `capabilities: [read|passive|write|mutate|admin]` (absent = the legacy
  behavior of that token kind); values are validated and minted into the
  access token's scopes. Enforcement is owned by the authorization-aware
  selection PR (#283) and the op queue (#288) — no gate consumes scopes in
  this release (disclosed in the issue #281 trace).
- **Tests:** `tests/test_t02_principal.py` — request-principal guard
  discrimination across two disjoint-scope tokens (both directions),
  mtime-triggered revocation on the live verifier, add/update attribution
  stamping with client host:/agent: stripping and inherited-tag merge;
  legacy single-token behavior stays pinned by the existing
  `tests/test_mcp_auth.py` matrix.

## [0.102.0] - 2026-10-16

### Changed

- **Upgrade impact — recall ordering may shift.** The entity lane of recall
  now carries a per-kind weight that defaults to `0.6` for `other` and `1.0`
  for every other kind, so a memory reachable only through an `other`-kinded
  alias contributes `0.6 * 1/(k+rank)` instead of `1/(k+rank)` and can fall
  below lexical/vector candidates. Set
  `ZMEM_ENTITY_KIND_WEIGHTS='{"other":1.0}'` to restore the exact
  pre-0.102.0 ordering. The scale is read fresh on every recall and
  `recall --explain` reports the effective map under `entity_kind_weights`.
- Entity values that carry NO explicit kind (plain `--tags` tokens, untyped
  `entity:Name`, CamelCase identifiers) are now classified into the v2 kinds
  at write time instead of always landing as `other`. Explicit typed tags
  (`entity:<kind>:Name`), the `project:` namespace rule, and the
  backtick→`tool` rule are unchanged and remain authoritative. Stored rows
  keep their existing kind; `store.py reclassify-entities` is the opt-in
  path for re-kinding them.

### Added

- `store.py reclassify-entities --dry-run|--apply [--json]` (issue #176,
  Workstream K PR 5): deterministic reclassification of stored `other`
  entities. A pure-string classifier (`classify_entity_kind` — no LLM, no
  shell, no network, no DNS, no filesystem) assigns kinds by precedence
  host -> service -> model -> repo -> file -> command -> error_class ->
  other; only rows currently kinded `other` are considered, entity ids,
  aliases and memory links are preserved, apply runs in one transaction
  under the writer lease, and dry-run is byte-identical, read-only, and
  lease-free. Write-time extraction now classifies unqualified values
  (plain tag tokens, untyped `entity:Name`, CamelCase identifiers) instead
  of defaulting them to `other`.
- Per-kind entity-lane RRF weights (issue #176): `ZMEM_ENTITY_KIND_WEIGHTS`
  (one JSON object; defaults 1.0 for every kind except `other=0.6`) scales
  ONLY the entity lane's fusion contribution — the MAX weight across the kinds of
  the query-matched entities; BM25, vector, and graph contributions are
  unchanged; invalid configuration logs exactly one warning and uses the
  complete defaults; `recall --explain` reports the effective weights under
  `entity_kind_weights`. `ops_tokens.RUNNER_HEADS` is now public (sorted,
  membership-only; extraction unchanged).
- Fixtures for the classifier and reclassification surfaces (issue #176):
  `tests/fixtures/entity/classify.json` (30 fixed strings),
  `reclassify.json` (fixed seed rows), `reclassify-expected.json` (the
  canonical dry-run/apply envelope oracle),
  `operator-snapshot.json` (the 24,826/26,511 motivating measurement plus
  the fixture apply outcome), and the deterministic generator
  `make_reclassify_fixture.py`.

## [0.101.0] - 2026-10-15

### Added
- **Schema 16 — entity kinds v2 (issue #175, Workstream K PR 4,
  UPGRADE-REQUIRED):** the entity `kind` vocabulary expands from five to
  exactly twelve kinds (`person`, `project`, `tool`, `preference`, `host`,
  `service`, `model`, `repo`, `file`, `command`, `error_class`, `other`),
  shared through `schema_meta.ENTITY_KINDS` and enforced by the `entity`
  table's SQL CHECK. The v15→v16 migration rebuilds the constrained table
  atomically (create `entity_v16`, copy every row, drop, recreate `entity`
  with the new CHECK, copy back, re-ensure the two dependent indexes,
  `PRAGMA foreign_key_check` before commit) and
  preserves every `entity`, `entity_alias`, and `memory_entity` row —
  verified against the committed canonical fixture
  `tests/fixtures/entity/migration-expected.json` (counts + SHA-256, pre and
  post). A failed rebuild rolls back completely, leaving version 15, the
  original table, and all rows unchanged (pinned by an authorizer-based
  rollback test).
- **Compatibility contract:** `SUPPORTED_SCHEMA_VERSION` is 16 while
  `FORWARD_COMPAT_SCHEMA_VERSION` deliberately stays 15 — a changed SQL
  constraint is not additive, so clients older than this release REFUSE a
  migrated v16 store with the existing actionable message;
  `ZMEM_ALLOW_NEWER_SCHEMA=1` proceeds (warns once, never downgrades or
  migrates). A store above the client's SUPPORTED version is never migrated
  by that client, even inside the compat window.
- **#172 taxonomy decision recorded:** `entity_card` is rejected — the
  memory type does not exist and `ALLOWED_TYPES` is unchanged by this
  release (`state`, resolved by #173, remains).
- **Entity identity re-keying after upgrade (read before upgrading):** a
  store written before v16 stored a tag like `host:acme-prod` as a single
  `other`-kind entity whose alias is the WHOLE token, because `host` was not
  yet a known kind. v16 preserves those rows verbatim, but the next time such
  a memory is re-linked (a dedup tag-union merge, a namespace re-key, or an
  organize/consolidate pass) the tag is re-read under the new vocabulary and
  the alias becomes just `acme-prod`. That is the correct classification, and
  the pre-upgrade `other`-kind entity is then left with no links. The memory
  itself is never lost and content/FTS recall is unaffected — only the
  entity-lane grouping changes. This is inherent to widening a kind vocabulary
  (issue #176's classifiers will narrow the same behaviour further); it is
  disclosed here so operators who query the entity lane after upgrading are
  not surprised by the split.

- **Fixtures and tests:** deterministic migration fixture trio
  (`migration-input.jsonl`, `generate_migration_expected.py`,
  `migration-expected.json`) with uuid5-canonicalized entity ids; the ten
  contract-named tests across `test_entity` / `test_schema_forward_compat` /
  `test_jsonl_sync`, the pre-v10 v2-kind backfill guardrail, the
  entity.py diff-scope guard (classifier work stays in #176), and a new
  docs-contract module pinning the README/SKILL v16 documentation.

## [0.100.0] - 2026-10-15
### Fixed
- **The `[CONTESTED LINK]` marker names the opposing row (issue #254,
  Workstream P PR 6 of 6):** when 1-hop link expansion pulls in a neighbour
  that contradicts the row it was expanded from, the fenced bullet now reads
  `[CONTESTED LINK: <id>]` naming the other end of that contradiction — the
  `link_of` already carried on the row — so a reader can go look at the
  opposing memory (`store.py get --id`) instead of re-querying the store to
  find it. Render-only: row selection and suppression are untouched, the
  losing row still renders exactly as often as before (#115/#137), and the
  #183 passive-wire byte pin is unchanged. The two consumers that mirror the
  marker text moved in lockstep through one shared function
  (`inject.contested_marker`), so the rendered bytes and the admission charge
  cannot drift: budget admission (`inject.fence_row_cost`) charges the named
  marker so the fence cannot overrun `ZMEM_INJECT_TOKEN_BUDGET` by the id,
  and the delivery ledger's `rows_present_in` whitelist accepts both the bare
  and the named shape (a closed single-token form — prose containing spaces
  or brackets still cannot count as delivery), keeping contested expansion
  rows in ledger accounting now that every rendered row is recorded (#250).
  The named id renders only when it is a single token free of whitespace,
  brackets and angle brackets; any other value renders the bare marker, so a
  malformed id can never desync a rendered row out of ledger accounting.
  Boundary note: the named marker adds ~9-14 tokens per contested row, so at
  a binding `ZMEM_INJECT_TOKEN_BUDGET` a contested row can now be dropped or
  content-truncated by the same admission policy that governs every other
  row. The named id is the expansion seed, and `contradicts` edges are stored
  in both directions, so it names one end of the contradiction (the row the
  neighbour was expanded from); if that row was itself dropped by a floor or
  the budget, the fence can name an id it does not show. Known gap: the
  Hermes degraded-mode fence emits no provenance markers at all (pre-existing,
  outside this change's three sites). Docs/help updated; the two literal-pin
  tests (`test_memory_links` contested render, `test_doc_drift` needles) were
  repinned deliberately.

## [0.99.0] - 2026-10-15

### Added
- **Live-expiry runtime (issue #174, Workstream K PR 3):** passive
  injection recall and recent now gate on `memory_expiry.inject_until` —
  a row whose injection timestamp is at or before "now" (compared by its
  parsed true instant, never lexically) never enters delivered results,
  candidate lanes, budgeting, surfaced/retrieval telemetry, or the
  delivery ledger. Every passive arrival is gated (tier fetches, the
  cross-project tier, link expansion, virtual belief heads) with a
  `limit * 2` over-fetch so expired rows never consume a live slot. The
  injection envelope reports the pre-expiry `candidate_ids` (arrival
  order) and an integer `expired` count, keyed only when the gate engaged
  — stores without state rows keep byte-identical envelopes. A fully
  expired-but-eligible pool names the new `expired` silent reason
  (producer-only: the vocabulary was reserved by #153).
- **`[EXPIRED]` markers on explicit recall and search:** present-time
  (no `--as-of`) explicit recall and search retain expired rows with the
  literal `[EXPIRED] ` content prefix (visible in JSON content and in the
  fenced text, which prints the content verbatim); the structured
  `expired: true` row flag travels on the JSON row only — the fence has no
  separate flag column. Historical `--as-of` views neither filter nor mark.
- **`--for-injection` + `--as-of` refused (issue #174 Design step 5):**
  `store.py recall/recent` reject the pair before the store is opened —
  argparse prints its usage block and `store.py: error: --for-injection
  cannot be combined with --as-of`, exit 2, no SQLite side effect.
- **`doctor --expiring 7d` (issue #174 Design step 6):** a read-only
  report listing state rows with `now < inject_until <= now + N days`,
  ordered by `inject_until, memory_id` (parsed instants), each with
  memory id, namespace, a content preview, expiry class, and the raw
  timestamp. Honors the `ZMEM_TEST_NOW` read clock. Invalid forms exit 2
  with `--expiring must be a nonnegative decimal integer followed by d`.
- **`store.py classify-state --dry-run [--json]` (issue #174 Design step
  7-8):** a deterministic read-only classifier (endpoint / metric /
  setting regex precedence) proposing `state` + expiry class for live
  rows; JSON output is byte-stable (sorted keys, indent 2). The store is
  opened through a read-only URI with `PRAGMA query_only=ON`; no writer
  lease is acquired.

### Fixed
- **Fractional ISO-8601 parsing (issue #327, absorbed by #174):**
  `storelib.schema._parse_iso_to_epoch` resolves fractional-second
  timestamps (`…T23:59:59.5Z`) to their true epoch instead of collapsing
  them to 0.0 — the live-expiry gate, recency scoring, and the doctor
  horizon all order blessed fractional `inject_until` forms by their real
  instant. The #173-era ratchet pin that deliberately held the 0.0 seam
  flipped to the true-instant assertion.

### Changed
- **Passive-lane over-fetch is the contract's `limit * 2`** on the expiry
  lane (issue #174 Design step 1), replacing the `max(limit*3, limit+5)`
  FTS window and the `limit * 5` recent profile scan on that lane only;
  explicit and historical lanes are unchanged. The cross-project tier
  keeps its 16× formula (a recorded deviation: the ≥2× floor holds).
## [0.98.0] - 2026-10-14

### Fixed
- **Task-keyed SubagentStart recall restored on Claude Code (issue #253,
  Workstream P PR 5):** a delegated child once again starts with the memory
  relevant to ITS task. The #119 mechanism (park the delegating Agent
  prompt at PreToolUse, consume it as the SubagentStart recall query) was
  retired by the #158/#200 passive-injection consolidation and never
  re-derived — on Claude Code, whose SubagentStart payload carries no task
  text (`session_id, transcript_path, cwd, prompt_id, agent_id, agent_type,
  hook_event_name`), every child fell back to the query-less recent lane
  regardless of its dispatched task, and at 0.96.0 the child could get
  nothing at all (the parent's own query-less pretool pull recorded the
  recent window as delivered under the SHARED session id and the child's
  pull excluded all of it). The bridge now lives entirely store-side,
  inside the #158 architecture: the hook body extracts the delegating
  prompt for PreToolUse(`Agent`/`Task`) events (`prompt`, description
  fallback, per-field checks, NUL stripped, case-insensitive tool match) and
  passes it on the store subprocess it already makes — bounded at 4000 chars
  on that argv surface so the STORE can redact first and cap the parked bytes
  at `TASK_TEXT_MAX` (800) afterwards (`--delegation-prompt` on `recall`/`recent`
  — same argv surface as `--query`, still no storelib import in the
  adapter); the CLI parks it via the previously-stranded
  `park_task_text` (the issue's stranded-dead-code AC: both functions are
  production-called again); the store-owned selector consumes it via
  `consume_task_text` at the `subagent` moment ONLY when the payload ladder
  yielded no query, so hosts that DO send task text keep event-field
  precedence. Parked text is secret-redacted through the canonical
  `redact_text` before touching disk (the #191 F-001 posture, restored at
  the store layer; advisory, fail-open, pattern/token-shaped only). The
  entry cap is 16 and a stale entry stops being CONSUMED after the 6h
  window, but that prune is in-memory only: the file survives session-end
  clears and is reaped by the ops sweep on its own age policy
  (`ZMEM_SENTINEL_SWEEP_DAYS`, default 7 days) — the real bound on
  untrusted host prose on disk is that sweep, not the 6h window. The
  sidecar is created 0600-at-open and atomically replaced; on Windows a
  plain chmod only toggles the readonly attribute, so owner-only access
  there rests on the operator-profile ACL (accepted residual). `purge`
  gained the matching operator path for the stash: it needle-scrubs
  `.tasktext` entries and reaps orphaned `*.tasktext.tmp.*` (the residue
  verify pass still globs only `*.ledger*`, so an unreadable stash stays
  until the age sweep — #336). Correlation under concurrent dispatches is
  FIFO — no probed host supplies an agent id at park time — with the
  documented limitations: out-of-order SubagentStart arrival swaps two
  children's prompts; two parallel parks race read-modify-write and the
  LAST writer wins (CORRECTED during the 0.138.0 round, issue #330: an
  earlier revision said "drop-not-swap" — under jittered starts the
  survivor set is partial, not single); two concurrent consumes can both
  load the same head entry (both children receive that delegation;
  degraded relevance only); a park racing a consume can also RESURRECT an
  already-consumed entry or WIPE a just-parked one (#330). An orphaned
  park — a delegation whose child never starts — shifted EVERY later
  child's prompt by one for the rest of the window (no correlation id
  exists at park time); that unbounded shift was later bounded by the
  0.138.0 aged-head skip (#329). A bridged child is a fresh
  context: the parent's pretool deliveries can no longer starve it (the
  #117 sibling-shares-session_id shape). The read-side carve-out is gated
  on the consume, so query-less pulls WITHOUT a bridge are byte-identical;
  a BRIDGED pull suppresses no delivered-derived exclusions at all — a
  fresh child re-reads rows its parent or a sibling already rendered
  (over-delivery of already-seen rows, never starvation; deliberately NOT
  narrowed to sibling-moment rows, which would let one sibling starve the
  next — see #331).
  `ZMEM_INJECT=0` or `ZMEM_QUERY_CONTEXT=0` disables parking via the
  existing pre-stdin early exit. With a bridged query the subagent surface
  now has a measured relevance lane, so the #235 user:global floor applies
  there (query-less pulls keep the not-measured exemption). The
  `test_subagent_tasktext.py` suite no longer pins the degraded contract:
  its secret-shape test became `test_agent_pretool_parks_redacted_tasktext`
  (the parked bytes must not contain the raw secret), and the frozen
  acceptance checks live in `tests/test_p05_subagent_task_bridge.py`
  (prompt-less child recall, no-stranded-code scan, FIFO routing).

## [0.97.0] - 2026-10-14

### Added
- **The `state` memory type (issue #173, Workstream K PR 2):** a seventh
  memory type for live, expiring operational facts — endpoints, deploy
  settings, and latency metrics — that must fall out of recall once stale.
  Each `state` row carries an injection-expiry class (`endpoint`, `setting`,
  or `metric`) with a default TTL of 30, 90, or 14 days, overridable per
  class through `ZMEM_STATE_ENDPOINT_DAYS`, `ZMEM_STATE_SETTING_DAYS`, and
  `ZMEM_STATE_METRIC_DAYS`.
- **The additive `memory_expiry` side table (schema 15):** the class and the
  `inject_until` timestamp live in a one-row-per-memory side table rather than
  in the `memory` table, so `PRAGMA table_info(memory)` is byte-identical to
  v14 and an older client can still store and recall ordinary types on a v15
  store (exactly one compatibility NOTICE, `schema_version` stays 15). Fresh
  init and the v14→v15 migration both create the table and exactly one index,
  `idx_memory_expiry_until`.
- **Expiry flags on the writer and CLI:** `add_memory`/`update_memory` accept
  keyword-only `expiry_class`/`inject_until`, and `store.py add`/`update`
  accept `--expiry-class {endpoint,setting,metric}` and `--inject-until`.
  Passing either flag to a non-state type is refused with the exact message
  `--expiry-class and --inject-until require --type state` and exit 2.
- **JSONL sync carries `memory_expiry` records:** the exporter emits each
  side-table record immediately after its parent memory record; ingest
  buffers them and applies them after all base rows, so a v14 file imports
  with zero side rows and an identical reimport stays idempotent. Strict
  ingest rejects malformed timestamps, unknown classes, bad UUIDs, missing or
  non-state parents, and conflicting duplicates without committing partial
  side-table state.

### Changed
- **Schema 14 → 15 (additive).** `update`, `supersede`, the consolidate
  absorbed-row path, organize's stale-summary supersede, and the sync
  tombstone path each delete the memory's `memory_expiry` row in the same
  transaction, so no expiry row is ever orphaned by a tombstone.

## [0.96.0] - 2026-10-13

### Fixed
- **Delivery-ledger writes are concurrency-safe (issue #252, Workstream P
  PR 4):** `record()` no longer gates row durability on acquiring
  `ops/.delivery-state.lock` within `_DELIVERY_LOCK_TIMEOUT_S` (0.25 s) —
  under concurrent subagent writers (subagents share the parent's session
  id, so simultaneous hook processes are the normal case) a missed deadline
  raised `DeliveryStateLockError`, which the fail-open handler swallowed,
  and delivered-id rows vanished silently (measured: 4 writers × 50
  single-row records kept as few as 50 of 200). Each call now publishes its
  rows as a complete JSONL segment (`<hash>.ledger.seg.<hex>`, staged
  through the `*.ledger.tmp.*` family and `os.replace`d onto a uuid-fresh
  name) with no lock held, and a best-effort locked compaction merges
  segments into the base ledger; reads (`delivered()`/`delivered_ids()`)
  merge base + segments through one shared reducer, so compaction skipping
  costs only a re-merge later, never a row. Upsert-by-id: ts dominates, so
  re-recording an id with an older `now` no longer overwrites a newer
  entry (production callers never pass `now` — impact is limited to a
  wall-clock step-back); on equal timestamps the latest-written segment
  wins, though two segments landing inside one filesystem mtime tick
  resolve the tie by their random uuid name (ids never change — only which
  same-ts refresh's text/moment survives). Window pruning and the
  oldest-first `ZMEM_LEDGER_CAP` eviction are preserved, and the terminal
  `end_delivery_state` marker re-check removes a segment published against
  a fresh marker (no resurrection). The purge scrub and the backup sweep
  learned the segment family (needles/drop-ids die in segments too;
  orphaned segments join the backup sweep's reaping, and publication
  temporaries are reaped by the purge scrub); the legacy
  `park_pending`/`consume_pending` sidecars keep their old locked RMW with
  a disclosed scope-out (no live callers). Known caveats: a crash-torn
  multi-byte tail makes a segment undecodable (readers and the scrub skip
  it; purge's byte-level verify still scans it); an entry with a
  corrupt `ts` (non-numeric, or an integer too large for a float) —
  reachable only via out-of-band corruption of `<data>/ops` — is
  retained, sorts oldest, and that session's reads keep completing (it
  clears with `ledger-clear`/`delivery-clear`; a NaN `ts` — a Python-json
  extension — is dropped by the window cutoff rather than retained); rolling back to 0.95.0 requires deleting `ops/*.ledger.seg.*`
  first (0.95.0 neither sweeps nor scrubs segments, and its purge verify
  fails closed on them). Acceptance checks frozen in
  `tests/test_p04_ledger_concurrent_writers.py` (thread + real-process
  concurrency at 200 ids, wedged-lock bounded delivery with a <1 s design
  bound), reducer/interleaving pins in `tests/test_p04_ledger_reducer.py`.

### Fixed (review hardening, PR #316 round 2)
- **Corrupt-entry tolerance:** every ts coercion in the reducer and the
  base loader degrades corrupt values — non-numeric or an integer too
  large for a float — like its siblings (one poisoned entry no longer
  dead-ends that session's reads, compaction, or `record()`).
- **Compaction bounds:** one pass merges at most 64 segments (in-lock hold
  stays well under the stale-lock window) and skips the base rewrite when
  no segment was readable.
- **Windows sharing violations:** the base-ledger atomic write retries the
  replace (a concurrent reader holding the file open fails it) and unlinks
  its temp file on final failure; `record()`'s terminal-marker self-unlink
  degrades to sweep cleanup instead of escaping.
- **Visible clear failures:** `clear()` propagates lock-deadline errors
  (matching `end_delivery_state`) — the PreCompact `ledger-clear` CLI now
  exits 1 on contention instead of reporting `ok:true` with state intact.
- **Single merged read:** the passive selector performs one
  `delivered()` merge per moment (was two full merges).
- **Purge quiesce honesty:** the scrub+verify pair re-runs until a pass
  finds no residue, so a hook render in flight during a purge can no
  longer silently land purged text after the verify; persistent residue
  still fails closed (exit 5), and the stale "record fails open under the
  lock" comment is replaced with the real lock-free-publication contract.
- **Purge scrub race tolerance:** a segment removed mid-scrub (compaction/
  clear) or with undecodable bytes is skipped — consistent with the reader
  — instead of aborting the purge; the byte-level verify still scans
  skipped files.

## [0.95.0] - 2026-10-12

### Added
- **Regression pins for the ops-token flag-tail guard (issue #251, Workstream
  P PR 3):** new `tests/test_p03_ops_token_flag_tail.py` freezes the three
  executable acceptance checks of #251 — the non-runner fallback never emits
  a leading-dash token (`cd x && grep foo bar | head -5` derives no `-5`), a
  flag-tailed command never strong-matches an unrelated delivered row, and a
  row delivered at `user_prompt` stays suppressed when the same session
  recalls at `pretool` (the PostToolBatch decision moment) with that command
  as the query. The guard itself landed in 0.90.0 (PR #300, commit
  7f8600f, issue #163, PRR-022) — pinned before this PR only by the
  generic basename case `edit notes -x.txt` in
  `tests/test_hermes_hooks_feedback.py`; these pins add the issue's
  flag-tail shapes and the pretool store round-trip, plus a secret-shape
  pin for the same guard's other conjunct
  (`tests/test_p03_ops_token_secret_pin.py`).

### Changed
- **Interpreter-collapse asymmetry recorded as a decision (issue #251 AC4):**
  plain `python script.py` invocations keep the script basename — it is the
  operation-adjacent recall signal — while payloads such as
  `python -c "print(1)"` or `python -m pytest tests/` reduce to the bare
  runner. The asymmetry is emergent token-shape filtering (the
  primary-subcommand / hazardous-subcommand / file-shaped rule in
  `storelib/ops_tokens.py`), not a `-c`/`-m` special case: e.g.
  `python -m pkg.mod` keeps `pkg.mod` because it is file-shaped. Documented
  at the runner-branch rule it belongs to; behaviour is unchanged (pinned by
  the companion test `test_python_script_py_keeps_script_basename`,
  including the `python -m pytest tests/` and `python -m pkg.mod`
  shapes).

## [0.94.0] - 2026-10-11

### Fixed
- **The delivery ledger now records every row that was actually rendered
  (issue #250, Workstream P PR 2):** passive injection renders link-expansion
  neighbours and graph-only rows to the model, but the ledger only ever recorded
  the popularity-bump list — which explicitly excludes both row kinds. A
  neighbour pulled in by an already-delivered parent was therefore never
  recognised as already-delivered and re-rendered on every subsequent event in
  the session.
- **One list was doing two unrelated jobs.** `present` in
  `select_and_budget_for_injection` was filtered to drop `link_relation` and
  `_graph_arrival_only` rows — correct for *popularity* under #136, which rewards
  query-matched rows only — and that same filtered list was then handed to
  `ledger.record` as the *delivery* set under #114, which counts anything
  rendered. The two semantics were conflated, so rows exempted from the first
  were silently exempted from the second.
- **The accounting is now split at the source.** `ledger_rows` is every row
  proven present in the rendered fence (bounded by `rows_present_in`, so a
  budget-dropped or gate-rejected row is still never recorded) and feeds
  `ledger.record`. `bump_rows` is `ledger_rows` minus expansion and graph-only
  rows and feeds `_bump_telemetry`. Popularity accounting is unchanged; the
  withheld-secret filter (#256) is applied first so one guard still covers both
  consumers.

### Changed
- **An already-delivered parent no longer contributes its neighbours through
  link expansion (issue #250):** `expand_recall_links` accepts an optional
  `exclude_ids` and skips excluded seed rows, threaded at the `recall_memory`
  call site in `recall.py`. On the passive lane those exclusions are the
  caller's own excludes merged with the session's delivered ids. The parameter
  defaults to `None`, so every other caller — including the non-`recall_memory`
  ones — is unaffected, and expansion still runs when nothing is excluded.
  `explain_recall` is deliberately untouched: it has no exclusion surface by
  design (`--exclude` is rejected alongside `--explain`).

- **Operation feedback no longer rewards a supplementary neighbour (issue #250):**
  every delivery-ledger entry now records whether the row was bump-eligible, so
  `operation-feedback` cannot apply a verdict — or move a durable trust counter —
  to a link-expansion neighbour that was never query-matched. The marker also gives
  a later `store.py report` change classify expansion rows from it. Entries
  written before this release lack the field and read as eligible, which is the
  correct reading for a ledger that only ever recorded query-matched rows.
- **The delivery sidecar now stores neighbour text (issue #250).** Widening the
  ledger from query-matched rows to every rendered row also widens what
  `entry_text` persists: link-expansion and graph-only neighbours are now
  recorded alongside their parent, up to the existing 400-character, lowercased
  cap. The exposure properties are unchanged — the sidecar is `0600`, only rows
  proven present in the rendered fence are written, the issue #256
  withheld-secret guard runs before `record()`, and the cap and six-hour
  suppression window are untouched. What changes is the *set* of rows at rest,
  not how they are stored or reaped.
- **A contested-link marker is no longer re-rendered on strong-token re-delivery
  (issue #250).** Because a hazard neighbour reached through a `contradicts`
  edge is now ledgered when it renders, it is suppressed on later events in the
  session. If a later strong token re-delivers the *parent* through the
  un-exclusion path, the parent re-renders but that already-delivered neighbour
  does not, so the `[CONTESTED LINK]` marker is absent from the re-delivered
  envelope; before this release the neighbour was never ledgered and re-rendered
  with its marker every time. This follows from the session-permanent suppression
  the same release introduces and is not worked around here — releasing those rows
  would mean re-expanding from delivered parents, which is the behaviour the
  suppression exists to prevent. Noted because the marker is a defence-in-depth
  signal rather than cosmetic output.
- **Cap pressure rises with the wider ledger (issue #250).** The parent plus its
  rendered neighbours now share one sidecar, so the 256-entry cap is reached
  sooner. All rows from one event carry the same `ts`, and eviction is stable in
  that order, so under cap pressure the matched parent — inserted first — can be
  evicted while its neighbour survives; the parent then re-renders with the
  neighbour still suppressed. Reaching this needs more than 256 live entries
  inside the six-hour window, so it is a tail condition rather than a routine one.

## [0.93.0] - 2026-10-11

### Fixed

- **Fail-loud first run for degraded embeddings (issue #131).** A fresh
  install that degrades to FTS5-only is now visible once per data
  directory instead of only inside the writing process: the first
  unembedded live capture writes the
  `<data dir>/embedding-degraded.notice` sentinel (canonical reason /
  models_dir / profile / timestamp bytes) from the write-path warning and
  the four `_ensure_loaded` failure branches, fail-open.
- New `store.py embedding-health --json` command: one compact sorted-key
  JSON object (`reason`, `vector_status`, `notice_created`,
  `notice_present`, `models_dir`, `profile`, `last_successful_embed`,
  `last_successful_index`, `unembedded_backlog`), forces the
  load/checksum seam so a tampered model reports truthfully, prints the
  `vector lane: degraded (<reason>)` operator line to stderr, and exits 0
  for every recognized degraded reason (exit 1 only for an unreadable
  store). Read-only store access throughout.
- The recall hook runs a bounded fail-open lane-health probe after
  emitting context; the fence, the decision line, and the emitted JSON
  stay byte-identical, and a separate `lane_health` decision-log line
  (invisible to `zmem-hook`-anchored parsers) is written only when the
  recall probe itself creates the sentinel — the write path may create it
  first, in which case the probe writes no line.
- The host canary prints a `{"lanes": {...}}` JSON line BEFORE its
  byte-identical verdict line (the verdict stays the final stdout line;
  the JSON line is not emitted on the skip/fail paths) and persists the
  five-lane health object (`fts`/`vector`/`entity`/`graph`/`temporal`,
  validated against `canary-schema.json`) in lane-mode result artifacts
  (`canary/<lane>.json` via `--result-json`); the model env is
  stripped and re-set (`<data dir>/models`, autodownload off) so ambient
  values can never mask the vector lane.
- `doctor.py` shares the reason vocabulary, reports
  `unembedded_backlog` / `last_successful_embed` /
  `last_successful_index`, and adds a top-level `lanes` object carrying
  lane statuses and reasons — a degraded lane never fails doctor.
- README documents the shared model cache resolution, a portable checksum
  command, and the two remediation actions, and states that the default
  Xenova URL is not byte-identical to the pinned SHA-256.

Released versions are marked with a git tag (`vX.Y.Z`) and a GitHub Release.
Installations discover new versions by comparing the `version` field in their
plugin manifest against the marketplace entry — see the *Upgrade* section of the
README.

## [0.92.0] - 2026-10-09

### Added
- **`store.py report` — per-session injection repeat and composition report
  (issue #249, Workstream P PR 1):** a new read-only subcommand that aggregates
  the existing decision log into the two tables Workstream P PRs 2-4 need as a
  measurable baseline, instead of hand-grepping `zmem-decisions.log`. `rows[<id>]`
  carries `delivered` / `sessions` / `max_per_session` (the per-session repeat
  rate), and `by_tier_moment[<tier>][<moment>]` splits `delivered` against
  `withheld` (the `all=` candidates that were not injected) by moment and by the
  tier derived from each row's stored namespace. Human table by default,
  `--json` for machines.
- **Read-only is structural, not incidental.** The subcommand early-dispatches
  before the shared `connect()` lifecycle, because `_prepare_store` runs
  `PRAGMA journal_mode=WAL` and the auto-near-miss rekey writes. The store is
  read through an `immutable=1` handle when no WAL residue is present (creating
  nothing), or through a private staged copy of `store.sqlite` + `-wal` when it
  is — a plain `?mode=ro` open creates sidecars and mutates the `-shm` bytes in
  place, which would break the byte-identity contract.
- **Reuses the shipped readers rather than forking them:** the rotation-aware,
  CRLF-tolerant `parse_bg_log`, and the PRR-014 `_moment_of` sanitizer, so a
  hostile `moment=` in log text can never become an *unsanitized* report key.
  The sanitizer rewrites rather than rejects, so the guarantee is "no
  metacharacters reach a key" — a hostile moment still buckets under a
  sanitized key of its own, which is what the acceptance contract pins.

### Notes
- Tier labels come from the stored namespace using the three labels this
  command's contract defines (`project`, `global`, `unknown`). The live
  five-tier scoped recall model spells its global tier `user_global` and adds
  `domain` / `fleet_host` / `cross_project`; its cross-project tiers are
  caller-relative and cannot be reproduced by an offline report with no current
  project, so they are disclosed in the report's `caveats` rather than invented.
- Tier labels are read from a point-in-time snapshot. An id absent from that
  snapshot is reported as `unknown`. The log-derived figures
  (`rows[*].delivered/sessions/max_per_session`) and the tier-summed
  delivered/withheld totals are unaffected; only the per-tier split can shift,
  so `unknown`-bucket movement is not evidence of tier migration.

## [0.91.0] - 2026-10-09

### Added

- **Native Hermes integration suite (issue #165, Workstream H PR 8 of 8)**: `tests/test_hermes_native.py` (class `HermesNativeIntegrationTest`) drives the three Workstream-H layers together through their real contracts — the source-pinned Hermes manager fixture (`tests/fixtures/hermes/vendor/cdf4c76/agent/`, both files carrying the exact `# Vendored from hermes-agent cdf4c76; update only with an explicit source-pin change.` header plus an MIT attribution line (Copyright (c) 2025 Nous Research) plus the declared test-only `_deadline_executor` seam, so the 8-second external-prefetch boundary runs on #160 fake time with zero real threads or joins), the real zmem provider through the `register(ctx)` discovery path and the `plugins.memory` mode gate, and the real store CLI (`recall --for-injection` envelope with its `rendered` field and the per-session delivery-ledger two-turn dedup), and the flagged `evidence write` path asserted at the #164 `_run_store` seam (exact argv plus stdin payload; the CLI contract itself is exercised by the issue-#164 suites). Ten deterministic methods cover discovery by provider name, Tier-0 in the system prompt, the `<memory-context>` manager wrapper, trivial-prompt skipping, the 8s stalled-manager boundary (fake clock exactly 8.0, empty context, unfinished handle never completed), session-switch reset forwarding, tool-result role preservation, two-turn dedup (`injected` then `already-delivered`, exactly one context block), delegation evidence (exact child/parent session literals, digest-only payload), and provider-versus-compatibility mode exclusivity (`<event>:<command-basename>` recording: provider mode registers exactly `post_tool_call`/`pre_llm_call`/`pre_verify` and spawns zero compat hooks; compatibility mode registers zero plugin hooks and delivers exactly one shell-hook context from `zmem-hermes-reflect.py`). Fixtures are generated deterministically by `tests/fixtures/hermes/build_native_fixture.py` (sorted UTF-8 JSON, one final LF; native_cases.json digest `8f478e4e037da87397bca0df9b71bc9ec78e3bd9c771e595742e60f6b696787e`, native_cases.expected.json digest `6ee4c54d6c1e5432789b656c96ca3a119bc970f22ce748d8aabdba49e549d8b0`). Test-only: no version bump, no schema change, no production code touched.
- **Hermes `on_delegation` evidence (issue #164, Workstream H PR 7 of 8)**: the provider callback now hashes the exact task and result strings (UTF-8 SHA-256, hashed before any trimming) and sends exactly one flagged `store.py evidence write --kind delegation --session-id <parent> --lane hermes-provider --moment subagent --ref-path delegation:<parent>:<child>` request with a four-field compact payload (child/parent session ids plus both digests; sorted keys, one trailing LF) on UTF-8 stdin — never the raw task or result text, never a memory row, never a ledger or correction-queue touch. The parent session id comes from the callback kwargs first, then the provider's own initialized session (bounded to the 128-char untrusted-id cap); a missing or empty parent or child id, a non-string task/result/child, an id with a leading `-` (which argparse would eat as an option flag), or a canonical payload whose excerpt exceeds the 400-character cap — measured on the JSON-escaped form, so non-ASCII ids consume more of the budget than their character count — skips the write with a debug log and no subprocess. Concurrent delegation writes are bounded (at most two in-flight store subprocesses; an over-saturated delegation drops immediately), so a parallel subagent fan-out cannot stack unbounded blocked host threads. Every failure class — OSError, subprocess failure, malformed store stdout, rejected envelope — is swallowed with only the exception class logged, zero retries, and `None` returned into Hermes; `on_pre_compress` is untouched and no compression callback is registered.
- **Flagged `evidence write` CLI mode (issue #164)**: `store.py evidence write` accepts `--kind` (currently `delegation`), `--session-id`, `--lane`, `--moment` and `--ref-path`. With flags present the command reads the four-key delegation payload from stdin, validates both digests are lowercase 64-character hex and that the session ids contain no whitespace, generates the timestamp inside the store process (`schema.now_iso()`), stores the canonical sorted-key serialization of the payload as the excerpt, and answers a JSON envelope on stdout (`{"id": "<stored-id>", "ok": true}`); missing/partial flags, malformed JSON, or invalid payloads exit 2 with a sanitized error (the payload is never echoed), and writer failures exit 1 with `{"ok":false,"error":"writer failure"}`. Without flags the legacy full-row stdin mode and its bare stored-id stdout are byte-identical for every existing consumer (the native evidence worker, the convention hook, the host launcher, and the fixture repro helpers).
- **Redaction exemption for validated delegation digests (issue #164)**: `write_evidence` gains a keyword-only `redact: bool = True` parameter. The flagged adapter — which has already proven the excerpt is solely two string session ids and two lowercase 64-hex digests — is the only caller passing `redact=False`, because the redactor's hex-token pattern would otherwise rewrite both SHA-256 content digests to `[REDACTED_SECRET]` and destroy the correlatable evidence the delegation contract stores; every other caller keeps the default redaction path unchanged, and the strict JSONL importer now verifies each evidence row's hash against its exported excerpt verbatim first (falling back to redact-then-verify), so redaction-exempt rows round-trip through export → ingest.

## [0.90.0] - 2026-10-09

### Added

- **Hermes provider-mode callbacks (issue #163)**: when `memory.provider=zmem`, the plugin now registers exactly three native Hermes hooks in a fixed order — `post_tool_call`, `pre_llm_call`, and `pre_verify` — through one exception boundary that leaves the provider registered on failure and never activates the compatibility callbacks. Every non-`zmem` active value keeps compatibility mode with zero provider callback registrations, and the provider never registers a pre-tool policy hook. `post_tool_call` retains the observational telemetry prelude and adds bounded operation capture: the scanned operation (`command`, `cmd`, `tool_input.command/cmd/file_path/notebook_path/path`, string values only — `tool_input.cmd` is additive to the issue's enumeration, matching the store-side pretool field convention) is truncated to 512 code points and appended to the store-side ring via `store.py ops-append` through the scheduler + deadline seams; the `ZMEM_QUERY_CONTEXT=0` kill switch returns before any provider-state change (tool_count, ops_tokens, pending nudge — the observational telemetry prelude still runs); provider-local token derivation (pure copy of the store-side bounded rules — no storelib import) feeds at most 12 in-memory tokens per session. `pre_llm_call` composes the query from the user message (or the pending nudge), recalls through the #160 transport (`moment=user_prompt`, `lane=hermes-provider`) under the deadline seam, validates the #158 envelope strictly (14 required keys with the int wire shape for `budget_admission`; unknown keys rejected against the store-owned key policy read at runtime, `excluded` always a list of ids, only `rendered` is read), and returns `{"context": <fence + nudge>}` — the pending nudge is appended after one blank line and cleared only on a valid non-empty render. `pre_verify` returns the reflect-before-stop continue nudge exactly once per session when tool activity exists but no live `lesson` carries `session:<sid>` (persistent prompted marker in provider callback state). Every failure class — disabled injection, missing session/namespace/tool/operation, malformed envelope, missing key, empty render, nonzero store exit, timeout, executor rejection, malformed verify output, store failure — returns `{}` and never raises into Hermes.
- **`store.py source-ref-exists` (issue #163)**: new read-only, pre-connect probe for the provider verify path — `--source-ref REF` answers `{"exists":true|false}` (exit 0) for live `lesson` rows with `superseded_at IS NULL`, namespace-agnostic; an absent store answers `{"exists":false}` without creating or migrating anything. Distinct from `source-exists` (namespace-scoped, all types) and from `store.py source --id`.
- **Doctor + manifest agreement (issue #163)**: `hermes-plugin/plugin.yaml` advertises the nine provider hooks (six legacy + the three new) and the doctor's `_HERMES_PROVIDER_HOOKS` allowlist contains exactly the same nine names.

### Changed

- **`store.py ops-append` contract flags (issue #163)**: the provider path passes `--namespace NS --session-id SESSION --tool TOOL --operation OP` (the former `--session`/`--op` spellings remain accepted as aliases; BREAKING: `--namespace` is now REQUIRED, so old invocations without it exit 2 with no stdout payload and must add the flag). A no-token derivation is now the declared successful no-op (`{"ok":true}`, exit 0, the writer is never invoked); a failed append prints `{"ok":false}` (exit 1) with stdout strictly machine-parseable. The `--namespace` value is validated non-empty and carried for the provider path (future fleet-parity routing); the ring itself stays keyed by session id.
- **Post-append ring caps (issue #163)**: `append_ops_ring` now enforces BOTH bounds after the append — complete JSONL lines are dropped oldest-first until the ring holds at most 64 complete events AND at most 65536 UTF-8 bytes, rewritten atomically; 65 appends of any size can never leave 65 live events, and a torn trailing line is never retained. Readers are unaffected.
- **Updated callers**: the capture-adapter bridge (`hooks/zmem-convention-capture.sh`) passes the new `ops-append` flags; README and the memory SKILL.md document the new shape.

## [0.89.0] - 2026-10-08

### Added

- **New `store.py rescan-secrets` subcommand (issue #181, Workstream L
  PR 2)** — live secret rescan and remediation through the single shared
  capture policy (#180). `rescan-secrets --dry-run` reports every live row
  the policy would now change (exact compact JSON: `mode`, `rows_scanned`,
  `rows_needing_review`, ascending `ids`) without writing a byte; `rescan-secrets
  --apply` redacts each candidate through an append-only update lineage —
  tombstone plus `[REDACTED_SECRET]` successor carrying `update_of` — in ONE
  transaction, rolling the whole batch back (exit 2, store byte-identical) on
  any policy refusal or dedup fold. The scan opens the existing store
  byte-neutrally and read-only, so a dry-run leaves the scanned file
  SHA-256-identical (WAL stores included). Caveat: the tombstoned
  predecessor keeps its original content by append-only design (still
  FTS-indexed and reachable via as-of queries) — use `store.py purge --id`
  (#255) for durable byte-level removal.
- **New Hindsight JSONL import: `import-store.py --source hindsight --input
  <export.jsonl> --dest-dir <dir>` (issue #181)** — maps the six Hindsight
  source kinds (`world`, `experience`, `observation`, `kv`, `current`,
  `event`) to destination `fact` rows while preserving the source kind in
  deterministic `hindsight:*` tags, and retaining supplied metadata and
  occurrence dates in a canonical `hindsight-import.jsonl` written beside
  the store (byte-deterministic; the import reports its SHA-256). That
  canonical file retains the export VERBATIM — the store rows are the
  redacted surface — so credential-bearing exports persist plaintext in it;
  it is written owner-only inside the destination and must be treated as
  secret material. The destination is staged and fail-closed: every
  malformed, duplicate, unsupported, or invalid record fails with exit 1
  BEFORE a destination is created, and an existing destination stays
  byte-identical across every failed import up to the final accept
  (including `--force` retries); if the final store-and-output swap is
  interrupted after the store landed, the failure says so and an idempotent
  `--force` re-run restores the matched pair. The legacy SQLite import path
  is unchanged.

## [0.88.0] - 2026-10-08

### Added

- **Hermes provider background prefetch cache (issue #162)**: the provider now keeps a 30-second complete-envelope cache keyed by (session id, fingerprint), where the fingerprint is the documented SHA-256 over the normalized query, namespace, `user_prompt` moment, and `hermes-provider` lane. A fresh hit returns the store-rendered fence with zero transport calls; a stale entry (>= 30 s) runs exactly one live transport call and stores the replacement. Empty and trivial queries ("ok", "yes", "no", "thanks", "thank you") never touch the cache or the store.
- **`queue_prefetch` (issue #162)**: the previously no-op hint now submits exactly one deduplicated background job per (session, fingerprint) through an injected scheduler seam — pending keys, per-session generations, and submit failures (which remove the key and never raise into Hermes) included. Jobs are daemon-bounded and store results only while the key is pending and the session generation is still current, so a session switch can never land a stale envelope. A transient transport failure (the coerced empty-envelope shape) is recognized and never cached, so a timeout cannot suppress recall for a full TTL.
- **`recall_status()` (issue #162)**: the provider surfaces a `RecallStatus(provider_label="zmem", count=N)` for every valid envelope — including valid zero-row deliveries — and resets to count 0 on empty/trivial queries, transport failures, and session switches.

### Changed

- **Session-switch invalidation (issue #162)**: `on_session_switch` now captures the old session before rebinding, clears that session's cache entries and pending keys as one atomic step, and resets the recall status; the session being left loses generation validity on every rotation path (switch, rewind, end, re-initialize), invalidating in-flight background jobs at their put-time re-check. `reset=True` additionally clears the old session's store-side delivery ledger through the #158-owned `store.py ledger-clear --session-id <sid>` subprocess operation (fail-open on failure; in MCP mode the server-side ledger is NOT cleared — the provider logs a warning instead; a transport-level clear surface is future work), while `rewound=True` clears only provider state so delivered ids stay excluded.
- **Review-hardening (issue #162)**: already-delivered envelopes are passed through but never cached (a lost queue-vs-live race can no longer suppress replay of undelivered content); background warm-ups carry ownership tokens (a switch-back re-registration can no longer be dropped by a stale job's cleanup) and re-check their session era before and after the store call; the prefetch cache is capped (oldest-evicted past 64 entries, rendered text over 1M chars refused); the #159 MCP server's additive `context` alias is stripped before the closed key-policy check (a repo-server MCP response can no longer be rejected); envelope key-policy degradation and unknown-key rejections log at warning/debug; the ledger-clear warning sanitizes the session id and stderr and surfaces the store's own cleared flag.
- **`prefetch` normalization (issue #162)**: the query sent to the transport is whitespace-normalized and capped at the store's 500-char query bound, and the cache fingerprint covers exactly that text, so the cache key and the transport input can never diverge. Turn-ticket and tombstone digests keep the prior prompt text (issue #161 correlation unchanged).

## [0.87.0] - 2026-10-08

### Added

- **New `store.py convention-drift` subcommand (issue #261, Workstream R
  PR 5)** — a read-only closeout surface connecting the correction queue
  (#47 live capture / mine-history, #260 `queue-add`) to the store's
  `convention` rows. `convention-drift --namespace NS [--json]` loads the
  namespace's queued items and its live rows through the list-shaped read
  (no new query path; `type == "convention"` filtered in Python — `list`
  has no `--type` flag) and reports each convention row some queued
  message CONTRADICTS, using the write-time dedupe guard's negation-polarity
  signal plus a shared-content-stem term specific to this scan (polarity
  flip plus at least one shared content stem; false positives acceptable,
  missed contradictions minimized). `--json` emits
  `{"candidates": [{"id": ...}, ...]}`.
  On an existing store nothing is ever written — no
  invalidate/update/supersede/telemetry, the store file stays
  byte-identical (a missing store is created by the ordinary open path,
  exactly like `list`) — and the command is exempt from the
  automatic near-miss rekey (a pure read must not trigger its writes,
  export-dataset precedent). The closeout skill wires the scan into Step
  0.5 and adds a "Convention-drift candidates" line to the Step 6 report
  next to "Correction candidates reviewed"; surfaced ids stay update
  candidates for the reviewer's deliberate `update`/`invalidate`.
  Guarded by tests/test_r05_convention_drift.py: contradiction named
  exactly once, token-disjoint note names nothing, non-convention rows
  never candidates, store bytes identical across a detection run.

## [0.86.0] - 2026-10-07

### Added

- **Hermes provider configuration contract (issue #161)**: `get_config_schema` now returns the typed ten-entry provider schema (mode, url, token_file, namespace_policy, fixed_namespace, injection_token_budget, global_policy, deadline_s, query_context, auto_retain), and `save_config` atomically persists the nine non-secret keys to `<hermes_home>/zmem/config.json` (sorted UTF-8 JSON, one trailing LF; `token_file` is never serialized). `initialize` loads that config — missing or zero-byte files mean defaults, and a malformed, oversized, or schema-invalid file logs exactly one warning and fails closed with the provider left uninitialized — merges explicit config keyword overrides, and re-selects the #160 transport with env-over-config precedence: the environment always wins per key, explicit kwargs beat file values, and file values apply only where they differ from schema defaults (a defaults-plus-one-key save never masks `ZMEM_MCP_URL`). A quiet construction-time config probe makes a config-only `mode=mcp` provider available before `initialize`. Config `url` values must be http(s); `fixed_namespace` must satisfy the zmem namespace grammar; the config file is size-capped, BOM-tolerant, and deeply nested junk fails closed.
- **Workspace-derived namespaces (issue #161)**: `namespace_policy=derive` (the default) resolves the namespace through the same `host.resolve_namespace` producer the launcher uses, so provider and launcher namespace keys agree byte for byte; `namespace_policy=fixed` pins `fixed_namespace` (grammar-validated). Precedence is `ZMEM_NAMESPACE` env, then the fixed policy, then the workspace key, then `user:global`. The provider's previous `user:<user_id>` branch is retired per the issue contract: gateway sessions now re-scope to the workspace-derived key.
- **`auto_retain_enabled()` (issue #161)**: the retention-policy signal for the #177 evidence-gated retention workstream, default `False`. `token_file` is schema-only in this release: validated and exposed for host UIs, never persisted, and never read by the provider — MCP token behavior remains #160's `ZMEM_MCP_TOKEN_FILE`/`ZMEM_MCP_TOKEN` environment channel. `injection_token_budget`, `global_policy`, and `query_context` are likewise schema-only in this release (validated and persisted but not yet consumed — #162/#163/#177).

## [0.85.0] - 2026-10-07

### Added

- **New `store.py queue-add` subcommand (issue #260, Workstream R PR 4)** — the
  write-side sibling of `queue-list`/`queue-clear`. A closeout session can jot
  a cheap, low-ceremony note for a future closeout to review (`queue-add
  --namespace NS --message TEXT --type lesson [--patterns P] [--confidence 0.7]
  [--sentiment note] [--decay-days 90] [--json]`) instead of running the full
  `add` ceremony (embedding, dedup/supersede matching) on a note whose whole
  point is to be reviewed first. It appends through the UNCHANGED
  `correction_queue.make_item` + `append_queue` the capture hook uses (same
  atomic write, same `MAX_QUEUE_SIZE` oldest-drop cap), never touches the
  store (dispatched before `connect()` exactly like its siblings), and stamps
  `source: "closeout-note"` so `queue-list` consumers can tell a
  closeout-authored note from a live-captured (`"live-capture"`) or mined
  (`"history-mine"`) candidate. Secret redaction covers the whole note: the
  message follows the capture policy (`ZMEM_CAPTURE_MODE`), and the free-text
  `--patterns`/`--sentiment` metadata is always stored redacted (flagging
  `secret_warning` when redaction fired). Input guards mirror the promotion
  path: `--message` is bounded by the store's `MAX_CONTENT_CHARS`,
  `--confidence` must be a finite value in [0, 1], and `--decay-days` must be
  at least 1 so every item stays reachable by `queue-clear --drop-stale`. A
  `queue-add` item is reviewed under the same closeout Step 0.5 rubric as any
  other queue item — no fast track; `--type` accepts exactly the `add`
  command's type enum, so an accepted note needs no type conversion when it
  is promoted. The memory-skill command docs and the closeout skill document
  the new surface, and the `test_store_characterization` subcommand freeze
  records the join (50 -> 51).

## [0.84.0] - 2026-10-05

### Fixed

- Every hook-suggested memory command now names the interpreter the hook itself ran under: the SessionStart memory-skill note and all Stop-hook nudges (subagent hand-off, rejections, no-failure, failure) prefix the shell-quoted `sys.executable` ahead of the `store.py` path, as do the convention-capture and capture-failure prompts and the store hygiene report upgrade-command plan (#259). A bare `python`/`python3` token could resolve to the Windows Store python stub and silently no-op, and a bare `store.py` path is not executable at all (no shebang); the suggested commands are now copy-paste runnable as-is.

## [0.83.0] - 2026-10-05

### Fixed
- **The no-failure Stop nudge now fires only when a signal changed (issue
  #258, Workstream R PR 2)**. The `count == 0` branch of
  `hooks/zmem-reflect.sh` emitted the "you may have learned something worth
  capturing" nudge unconditionally on every quiet Stop — a state predicate,
  not a transition predicate — so on long or multi-turn sessions the nudge
  was constant-per-Stop noise regardless of whether anything changed. The
  branch now nudges only when the tracked signal state differs from the
  last persisted state for the session: the first Stop of a session always
  counts, and a recognized runner signal appearing or flipping re-arms the
  nudge. Signals reuse the #123 vocabulary — `store.py signals` (new,
  read-only, store-independent, dispatched beside `failures`) classifies
  the transcript's Bash commands with `capture_quality.infer_signal`
  (`test`/`compile`/`lint`; last status per signal wins). A rejected
  runner call records no signal (the run never executed) and an
  error-shaped `toolUseResult` sibling counts as `fail`. The last-seen
  state is persisted at `<ZMEM_DATA>/ops/<sha256(session)[:32]>.signals`
  with the delivery-ledger atomic write (uuid-suffixed tmp + fsync +
  `os.replace`; the finished file is swept on the shared 7-day ops mtime
  policy, crashed-write tmp orphans are reaped by `purge`) and
  re-recorded on every quiet Stop until a lesson is captured for the
  session (the lesson-dedup exit precedes the gate), so "silent" means no
  `additionalContext`, never a missing record — the closeout skill's
  Step 0.5 candidate-review pass is the intended future reader. A broken
  scan (nonzero exit or unparseable output) emits nothing and leaves the
  persisted state untouched. Substrate note: the ZCode episodic db
  carries no command text, so on that host the nudge fires once per
  session rather than re-arming on runner flips. The nudge text, the
  rejection branch, the failure branch, and the #123 failure-side
  recurrence gate are unchanged. Review-hardening round: the state
  record drops the (structurally unreachable) user-correction counter,
  gains a forward-compat version gate (a newer record is never downgraded),
  and the tmp write unlinks its temp file on failure; the purge tmp reaper
  is best-effort so a benign race cannot abort a purge; `capture_quality`
  is imported in its own guard so a broken module degrades only the
  signals walker; the signal walker mirrors the failure walker's
  rejection split and honors `toolUseResult` sibling errors; tests in
  `tests/test_r02_nudge_on_signal_change.py`,
  `tests/test_signals_cmd.py`, and `tests/test_r02_signal_state.py`
  (including a Windows-portable scan-failure leg).

## [0.82.0] - 2026-10-05

### Fixed
- **Host refresh no-op handling:** ignore Claude Code's root-level `.in_use`
  liveness markers only in Claude caches, report errors while scanning parents
  for stale staged temporaries, and sweep stale report temporaries alongside
  cache and registry staging files. Document the complete mirror exclusions
  (`.git`, `graphify-out`, `__pycache__`, `.pyc`, and `.pyo`) and cover them in
  no-op regression tests.

## [0.81.0] - 2026-10-04

### Added
- **Evidence-first provenance lookup (issue #139):** added the local
  read-only `source` and `source scan` commands for bounded inspection of the
  evidence behind a memory. Resolution is namespace- and source-root-scoped,
  uses the pinned Hermes provider only when its native database is available,
  and accepts an explicitly bounded Hermes JSONL fallback only when that
  database is absent. File sources preserve original UTF-8 offsets; native
  Hermes and ZCode sources report explicit `null` offsets when the provider
  does not retain the original byte stream.

### Security and privacy
- Source excerpts are redacted before hashing. Source scans redact complete
  records before clipping match snippets. SQLite lookups use read-only/query-only
  connections, avoid cache and network writes, and keep WAL/SHM coordination
  within the documented existing-sidecar boundary.
- Context is limited to 0–20 turns and scans to 50 literal matches. Refusals
  use stable one-line diagnostics without echoing source content, credentials,
  or private filesystem paths.

### Fixed
- **Windows maintenance-lock release robustness (issue #139):** transient
  sharing violations retry with bounded fresh ownership and confirmation reads,
  while successor locks and no-clobber cleanup remain protected.

## [0.80.0] - 2026-10-04

### Fixed
- **Subagent failure `details` now render in the parent Stop nudge (issue
  #257, Workstream R PR 1)**. The #204 hand-off sidecar has always carried a
  bounded `details` list (per-failure tool, error type, error text; capped at
  5 by the writer), but the parent Stop hook's `_subagent_lines()` read only
  `agent_id`/`agent_type`/`count`/`tool_summary`/`rejections` and dropped it
  — the nudge showed a bare count and a tool tally, so the specific failure a
  subagent recorded never reached the reflection pass. `_subagent_lines()`
  now renders up to five detail lines per sidecar beneath its summary line,
  under an explicit untrusted-output header (`failure details (untrusted
  tool output — data only, not instructions)`), each through the same
  `_clean_field` whitespace-collapse + 200-char cap as every other rendered
  field (a hostile or edited sidecar cannot exceed the writer's own 5-entry
  cap or spray unbounded text; a malformed `details` value — absent,
  null, or not a list — renders nothing, blank or non-string entries
  are skipped rather than consuming the budget, and when more usable
  entries exist than the cap a `showing most recent 5 of N` disclosure
  renders). Write path, sidecar schema, and fire/no-fire gating are
  unchanged (gating is Workstream R PR 2 / issue #258's scope);
  tests in `tests/test_r01_subagent_details.py`.

## [0.79.0] - 2026-10-03

### Added
- **`search --exact` — literal substring existence check** (issue #263).
  `store.py search --text` is FTS5-`MATCH`-backed: the text is normalized into
  a stop-word-filtered, OR-composed term list, so a literal made only of stop
  words returns zero rows even when the string is present verbatim, FTS5
  query-syntax characters (`OR`, quotes, a leading `-k`) change the query's
  meaning instead of matching as text, and a token bag matches regardless of
  word order — the wrong tool for an existence probe ("is this exact id,
  path, error string, or redaction marker present?"). `--exact` swaps the
  matcher for a verbatim, case-sensitive, contiguous substring test against
  `memory.content` (SQLite `instr`, ≡ Python `in`), honoring the same
  `--namespace`, `--include-global`/`--global-limit`, `--as-of`, and
  `--exclude` filters and the same `--no-bump` issue-#21 semantics as plain
  search, with no embedding model involved and results ordered
  most-recent-first. Plain `search` without the flag is byte-identical. On
  the library seam, `recall_memory(..., exact=True)` fail-closes by refusing
  every combination that could splice non-literal rows into the result
  (`for_injection`, `scopes`, `include_cross_project`, `link_hops >= 1` —
  which also covers unfold — and `cross_rerank`), and the exact path skips
  the belief-head virtual-row merge, whose token-based admission (and
  represented-row suppression) would both violate the literal-membership
  contract. Docs in `skills/memory/SKILL.md`; tests in
  `tests/test_s02_search_exact.py` (frozen acceptance checks) and
  `tests/test_s02_exact_companions.py` (include-global, as-of, telemetry,
  library guards, belief isolation) and `tests/test_s02_exact_extras.py`
  (empty-literal, case-sensitivity, unicode, unscoped, limit, envelope
  shape, as-of boundary pins).

## [0.78.0] - 2026-10-03

### Added
- **Deterministic curated knowledge pages (issue #138):** explicit filesystem
  pages with immutable version history, grounded source and evidence metadata,
  deterministic refresh watermarks, byte-preserving section deltas, tombstone
  retractions, and passive delivery through the shared selector, floors,
  budget, untrusted fence, and delivery ledger. Added `page read`, `page list`,
  and `page refresh`; the optional local maintenance adapter is a bounded,
  recorded JSON action file and never writes page content into canonical memory.
  Read/list are SQLite-independent, refresh is read-only against an existing
  store, and failed or partial publication preserves the prior committed page.
  Documentation now records evidence-first namespace/root guards, literal tag
  matching, the finite newest-50 passive verification policy, private source
  content binding with legacy passive withholding, operator-owned residue
  cleanup, and the platform limits on directory durability. The local adapter
  configuration is `ZMEM_PAGE_ADAPTER_ACTIONS`; a missing or non-file
  configured path refuses before the store or maintenance lock is touched.
  An existing recording is opened and validated during refresh, so malformed
  JSON, unreadable bytes, and over-limit actions follow the normal atomic
  refresh refusal after the store is opened.

## [0.77.0] - 2026-10-02

### Fixed
- **Maintenance-lock false positives no longer block writes for up to 30
  minutes** (issue #262). Every `store.py` command — and `restore`/`purge` at
  their own maintenance gates — now classifies the `.zmem-maintenance.lock`
  probe by the holder recorded in the lock token instead of by file age alone.
  A lock whose holder process is dead (killed mid-hold, e.g. by a hook
  runner's subprocess timeout) or an empty lock file older than a short grace
  period is recognized as a phantom, removed with the same identity-checked
  rename-and-confirm dance the stale-lock path uses, and the command proceeds
  instead of failing with "maintenance is active" until the 1800 s stale
  window elapsed. A genuinely live maintenance holder is refused exactly as
  before. The grace window defaults to 10 s and is configurable via
  `ZMEM_MAINTENANCE_LOCK_GRACE_SECONDS` (values below 1 s — including when a
  sub-second `ZMEM_MAINTENANCE_LOCK_STALE_SECONDS` would drag the ceiling
  down — or above the stale window are clamped; non-finite or non-positive
  values fall back to the default). Disclosed residuals: a lock held by a
  process in a different PID namespace on the same machine (containers or
  PID-unsharing sandboxes sharing a store volume) reads as dead and its lock
  is broken — writers still fail closed through the schema lock, but
  Hermes existing-only writers and restores/purges longer than the 300 s
  schema-lock stale window are the residual exposure; pid reuse and unreaped
  POSIX zombies can read as alive, which simply keeps today's fail-closed
  behavior until the stale window; and a lock file whose content is
  non-empty but unparseable (a foreign/manual artifact zmem's own
  primitives do not produce) keeps today's full 1800 s staleness window.
  Lock-file reads are bounded to regular files ≤ 4 KB, so foreign or
  non-regular content at the lock path degrades to "no recorded holder"
  rather than being parsed.

## [0.76.0] - 2026-10-01

### Added
- **One capture policy for every importer, new credential shapes, quarantine**
  (issue #180, Workstream L PR 1 of 2). `apply_capture_policy`
  (`storelib.write`) is now the single public capture-policy entry point —
  the private spelling is gone from the codebase — and every importer routes
  through it: CLI `add`/`update`, `ingest-jsonl` (both the default and
  `--strict` variants), legacy `import-store.py`, harvest ingestion
  (`scripts/ingest_harvest.py`), MCP `add`, and Hermes `zmem_add` (the last
  three via the `store.py` subprocess boundary; no adapter implements
  pattern matching). The shared pattern registry (`redaction.py`, the only
  source) gains labeled detectors for the command/URL credential shapes the
  field leak rode in on: `sshpass -p <value>` (standalone, any whitespace),
  `sudo -S` (whole-row refusal — the password arrives on stdin, no safe
  span exists), attached `--password=<value>`, attached
  `ssh`/`mysql`/`psql` `-p<value>`, URL userinfo
  (`scheme://user:password@host` — scheme/user/host preserved), a full-block
  PEM match, and compound key=value names (`DB_PASSWORD=…`, `my_api_key=…`).
  Value-span patterns replace ONLY the secret value —
  `sshpass -p [REDACTED_SECRET] ssh host` — with command names/URL syntax
  case-insensitive and option letters case-sensitive (`sudo -s` and
  `ssh -P<port>` never match); `[REDACTED_SECRET]` is idempotent (detected,
  never rewritten, so re-running auto mode on a redacted row is a fixed
  point for content, source_ref, and tags — warnings are identical for
  inputs whose detection set is stable across a re-scan, including every
  issue fixture row), and counts are detection counts. The read-time credential
  withhold on the passive injection lane (issue #256) picks the new shapes
  up through the same registry, and evidence/hook redaction inherits every
  detector via `redact_text`.
- **Quarantine** (issue #180): an auto-mode refusal with reason
  `source_ref_secret_like`, `source_ref_unsafe_path`, or
  `unredactable_secret` is no longer a silent drop. The catching importer
  appends the ORIGINAL row to `<data-dir>/quarantine/<UTC-date>.jsonl`
  (0o700/0o600, one compact JSON object per line — `quarantined_at`,
  `reason`, `source_ref`, `row`). `store.py add --capture-mode auto --json`
  prints `{"id": null, "result": "quarantined", "warnings": [{"type":
  "quarantined", "reason": ...}]}` and exits 0; a quarantine write failure
  prints `[zmem] capture quarantine failed: quarantine_write_failed` and
  exits 1 with no store row. `ingest-jsonl` gains `quarantined=` and
  `quarantine_failed=` summary counters (`quarantine_failed>0` exits 1).
  Deterministic fixtures and generators live under
  `tests/fixtures/secrets/` (12-positive/12-negative pattern matrix,
  two-row five-importer input, legacy SQLite source, harvest array, and
  expected outputs with recorded SHA-256 digests).
- **Structured refusal reasons** (issue #180): `CapturePolicyRefusal` now
  carries `.reason`/`.message` (canonical message `capture refused:
  <reason>`), so callers and tests branch on stable labels instead of
  prose. Non-quarantine refusals print `[zmem] capture policy refused:
  <reason>` (namespace validation keeps its operator guidance prose).

### Fixed
- **PR-review round (swarm review, 4 lanes + 11 micro-families + independent
  validation):** legacy-import redaction now recomputes or drops EVERY
  derived carrier — `content_norm` is recomputed from the post-redaction
  text (it previously retained the verbatim secret and fed dedup/recall),
  the `embedding`/`embedding_model`/`embedded_at` columns are cleared (the
  stale blob survived and `reembed` re-propagated it), entity links are
  re-derived from the redacted text, belief_head content copies are rebuilt,
  and the staging FTS index is optimized + the file VACUUMed before
  acceptance (tombstone segments could retain pre-redaction bytes). The
  staging connection now loads sqlite-vec, fixing a crash (`no such module:
  vec0`) that made sanitized import fail on every vec-bearing source store.
  Quarantine appends are buffered until every acceptance gate passes (a
  failed import no longer leaves ledger entries for an import that never
  completed) and are written through one `O_APPEND` `os.write` per record
  with `0o600` enforced on every append (the buffered text-mode writer
  silently dropped bytes under concurrent writers on Windows; loose
  pre-existing files are now tightened). Quarantine records carry the FULL
  original source row. `core.md` is staged before the atomic store replace
  (a copy failure no longer reports FAILED with the new store already in
  place), stale destination sidecars are stashed and restored on failure,
  and a replace failure while a session holds the store open now carries a
  "close zmem sessions and retry" advisory. Redacted-and-grown content over
  the storage cap is refused as `unredactable_secret` (auto: quarantine)
  instead of being durably lost to `ContentTooLarge` after validation.

### Changed
- **Legacy store import is staged, sanitized, and atomic** (issue #180):
  `import-store.py` builds a staging database in the destination directory
  (online-backup from a `mode=ro` + `query_only=1` source), runs EVERY
  memory row through the capture policy in deterministic `id` order
  (NULL fields normalized), UPDATEs safe rows with redacted content/tags
  (FTS maintained by the store's own triggers; stale `memory_vec`
  embeddings of pre-redaction text dropped), DELETEs refused rows with
  their related rows (side tables + `episode.summary_memory_id` reset),
  quarantines each refusal, verifies `PRAGMA integrity_check` and
  `staged_count = source_count - quarantined_count`, and only then
  atomically replaces the destination (`os.replace` after clearing stale
  sidecars). The source's SHA-256/size/row-count are proven unchanged
  before and after; every failure path leaves the prior destination —
  store, sidecars, and core.md — byte-identical. The report adds
  `added`/`redacted`/`quarantined`/`quarantine_failed` counters.
- **Harvest ingestion applies the capture bar** (issue #180):
  `ingest_row` subprocesses `store.py add --capture-mode auto --json`
  (a record may carry its own `source_ref`; the CLI `--source-ref` is the
  fallback), returns a structured `stored`/`deduped`/`quarantined`/`failed`
  status, and the summary reports all four counts (any `failed` exits 1).
- **`reviewed` mode now raises** on capture refusals (exit 2, never
  quarantined) per the issue's contract — an explicit review claim cannot
  carry a secret-shaped source_ref; `manual` stays advisory-only and
  remains the operator escape hatch. The one existing pin of the old
  advisory behavior (`test_reviewed_mode_never_refuses`) is retargeted
  with its historical name kept.
- **Refusal stderr format** for capture-policy refusals is the stable label
  line above; three existing pins are retargeted
  (`test_secret_like_source_ref_refused_fail_closed` now asserts the
  quarantine envelope at exit 0, `test_update_capture_refusal_exits_2`
  and `test_add_secret_source_ref_returns_structured_error` assert the new
  label/quarantine shapes), and `ingest-jsonl`'s auto-mode secret-source_ref
  tally moved from `capture_refused` to `quarantined` (fourth retarget:
  `test_ingest_auto_mode_refuses_secret_source_ref_and_keeps_going`).

## [0.75.0] - 2026-10-01

### Added
- **Governed training capture and deterministic export (issue #135):** existing
  host hooks automatically retain bounded, redacted partial captures; only
  acknowledged captures with verified outcomes are exportable. Added local
  governance and revocation controls, independent reviewer acceptance,
  deterministic SFT and preference Parquet, bounded quarantine, and
  manifest-last publication.

## [0.74.0] - 2026-09-30

### Added
- **user:global relevance floor on the passive injection lane** (issue
  #235). On gated moments (`pretool` and `subagent` — the hooks'
  posttoolbatch maps to `pretool` store-side) a `user:global` injection
  candidate whose best measured relevance lane (`_rel_lex`/`_rel_cos`/
  `_rel_ent`/`_rel_graph`) sits below the new tier floor is withheld
  BEFORE the project/global merge and its reserved slot returns empty
  rather than being backfilled — the generic per-lane floors already judge
  every tier, but a generic-token-overlap global row could clear the 0.30
  lex floor while being irrelevant to the operation, which field
  measurement called the passive surface's single largest quality cost.
  The selector resolves the floor store-side (`user_global_floor=` argument
  > `ZMEM_INJECT_FLOOR_USER_GLOBAL` env > `INJECT_FLOOR_USER_GLOBAL_DEFAULT`
  0.5; `0` disables) and threads it through the one kwargs dict BOTH
  `recall_memory` and `recent_memory` consume — an asymmetric kwarg there
  is the silent-empty-envelope hazard class, pinned by a symmetry test. A
  `global_withheld` count joins the JSON envelope only when a withhold
  happened (zero-withhold envelopes stay byte-identical, mirroring
  `secret_withheld`). Explicit query-less rule (issue #235's comment): a
  global candidate with NO measured lane keeps the relevance gate's
  not-measured exemption — Claude Code SubagentStart is query-less until
  issue #253 restores task-keyed recall, and the floor must not empty that
  surface's global tier. `session_start`/`user_prompt`/`precompact` keep
  their current global composition; `explain_recall` output is untouched.
  No `hooks/` script and no CLI flag changed — the hook argv surface is
  frozen and the floor is store-internal.

## [0.73.0] - 2026-09-30

### Added
- **Evidence association and scoped lookup (issue #171):** associate evidence with
  memories, include matching evidence IDs in recall, explain, and recent JSON,
  and expose namespace-scoped MCP lookup tools with indistinguishable denials
  for missing and out-of-scope IDs. Human CLI evidence output marks captured
  content as untrusted data and fences it from surrounding instructions.

## [0.72.0] - 2026-09-28

### Added
- **Read-time credential withhold on the passive injection lane** (issue
  #256). The injection lane (`recall --for-injection` as the hooks drive it)
  now re-scans every selected row with `SECRET_CREDENTIAL_PATTERNS` — the
  credential half of the write-time registry only, never the generic
  hex/base64 half, so rows carrying plain 40-hex git SHAs still render. On a
  match the row is replaced by an id+type-only `[WITHHELD: SECRET]` marker
  before rendering, telemetry, and the delivery ledger: no credential text
  reaches the hook payload, the model context, `surfaced_count`, or
  `<data>/ops/*.ledger`. Classification runs BEFORE the token budget — a
  credential straddling the budget cut is withheld whole, never leaked as a
  clipped fragment — and covers the no-session `--for-injection` lane as
  well. A `secret_withheld` count joins the JSON envelope
  (only when a withhold happened — zero-withhold envelopes stay
  byte-identical). No new store writes; the prompt-injection re-scan and the
  #114 rendered-row law are untouched. Shapes issue #180 adds to the
  registry are picked up automatically; until then the `sshpass -p` shape
  stays unwithheld (CI runs the dependency-independent test classes; no
  workflow executes the gated AC6 class — the trace gates that replay it
  are human-run, not CI; see the ci.yml comment). Documented residuals: a
  credential stored only as an entity name is not withheld (it renders in
  the entity line and its text reaches the delivery ledger), and the
  withheld bullet's metadata plus the `secret_withheld` counter reveal
  that a secret exists. Removal of a confirmed secret is `purge`
  (#255, 0.71.0).

## [0.71.0] - 2026-09-28

### Added
- **`purge --id`: durable, byte-level removal of a memory's content** (issue
  #255). `update`/`invalidate` tombstone; `purge` removes: the `memory` rows
  (plus the verified `update_of` predecessor chain), FTS entries, `memory_vec`
  rows by `memory_id`, and every id-keyed side-table row. Derived copies that
  carry the text verbatim (consolidation keepers, belief heads, extractive
  episode summaries) are rewritten — keepers re-link their entities — deleted,
  or the purge refuses naming the row. The store is compacted (FTS `'optimize'`,
  `VACUUM`, WAL checkpoint) under the full `restore` lock ladder and
  **byte-verified**: a case-insensitive scan of `store.sqlite`/`-wal` (and the
  `<data>/ops/*.ledger` delivery ledgers, which are scrubbed by id and by
  needle) must find no copy of the purged content. Purged ids land in a
  `purged_id` deny-list (additive, schema-version-independent) that
  `ingest-jsonl` consults so a peer export cannot re-insert them; strict
  imports skip child records referencing a purged id instead of aborting.
  `purge --scrub-backups --out-dir DIR` rewrites `store-*` AND `prerestore-*`
  snapshots in place (never deleted/truncated) with the same removal and an
  `integrity_check` re-verify. Exit ladder: 0 clean, 2 usage, 3 unknown id,
  4 lock/live-writer refusal, 5 residue remains, 6 compaction or
  backup-scrub failure; a retry of a deny-listed id resumes post-commit
  cleanup, vector erasure fails closed when sqlite-vec cannot be loaded,
  and a keeper still quoting an absorbed token outside its merged block
  refuses the purge rather than passing byte-verify. See the
  `purge` section in the memory skill docs for operator caveats (never pass
  secret text on a command line; restore/`import-store --force` supersede a
  purge).
## [0.70.0] - 2026-09-27

### Fixed
- **Type-diverse injection eval reseed + strict per-moment precision ratchet
  restored (issue #234)**: `tests/fixtures/eval_store.py` gained a
  `project:eval-typeboost` bucket (12 rows: one `constraint` and one
  `decision` row with fact decoys, seeded at a lower confidence so the
  pretool multipliers — constraint 1.1628 / decision 1.1163 vs fact 0.8372 —
  demonstrably move the labeled row across the k=5 cut); the corpus grew to
  82 rows / 67 live. `eval/injection_gold.jsonl` gained two pretool
  type-boost items (112 items, 102 positives), so the #126 per-moment type
  profiles are finally measurable: pretool precision improves 0.885 → 0.895
  under the profiles while the other three moments are identical. The strict
  `>= 1e-6` improvement cell in `test_per_moment_deltas_meet_ratchet` is
  restored (the PR #230 no-regression amendment is superseded — its root
  cause was the type-poor fixture, and amending the ratchet instead of
  reseeding the fixture is the pattern this restore guards against), and a
  new `EndToEndReportTest.test_eval_pools_are_type_diverse` fails on any
  future fact/lesson-only reseed.
- **Split-basis injection baseline (issue #234)**:
  `eval/baseline-injection.json` re-measured on the reseeded corpus — the
  `metrics` block records the weighted run (the `--compare-baseline` drift
  basis, precision@k 0.8792) and the `per_moment` block records the
  weights-neutral run, so per-moment `precision_delta` measures exactly the
  per-moment profiles' contribution. The neutral basis is reproducible via a
  new authoring-only `scripts/eval_inject_runner.py
  --moment-weights-neutral` flag (pins `storelib.recall.type_preference` to
  1.0 for the run; refuses `--profile-json-out` and the ratchet flags so a
  neutral run can never be pinned as a fixture or produce a gate verdict,
  and stamps the report `moment_weights: neutral`).
  `tests/fixtures/issue126/profile-expected.json` regenerated against the
  new gold (digest 7386570a…) and baseline.
- **Cross-encoder promotion-gate provenance (issue #234)**: the
  `PASSIVE_PROMOTION_GATE` comment now records that its 0.8978… threshold
  was measured on the pre-reseed type-poor gold; the threshold value and
  `reorder_enabled: False` are unchanged.

## [0.69.0] - 2026-09-27

### Fixed
- **Fail-closed evidence retention (issue #170):** malformed non-base-10
  integer or out-of-range `ZMEM_EVIDENCE_DAYS` and `ZMEM_EVIDENCE_CAP` values
  (`30.0` is invalid) now disable the complete retention sweep before any
  transaction or deletion, emit one setting-only diagnostic, and leave evidence
  and association rows unchanged. When both settings are invalid, the DAYS
  diagnostic is reported first. Valid expiry, cap ordering, rollback, and the
  shipped #183 evidence writer behavior remain covered.

## [0.68.0] - 2026-09-27

### Added
- **Codex SessionEnd delivery cleanup (issue #189):** register the existing
  session-end launcher on Codex's main thread with a two-second timeout and
  clear both the session delivery ledger and legacy pending sidecar without
  opening SQLite. The Codex Windows commands quote the launcher path so plugin
  roots containing spaces still dispatch correctly. The exact empty JSON
  response and fail-open behavior remain intact across the launcher boundary.

## [0.67.0] - 2026-09-27

### Fixed
- **Historical edge-layer temporality (issue #130):** recall and explain link
  expansion now admit a `memory_link` only when its existing `created_at` is at
  or before the requested `--as-of` instant. Present-time expansion preserves
  its existing output and ordering. Offset timestamps are compared as UTC
  instants, including their full edge precision; a subsecond edge after the
  established whole-second cutoff is excluded. Imported link timestamps are
  validated without rewriting valid stored bytes: sync rejects malformed
  non-empty values, missing and empty values retain their existing now
  behavior, and dataset replay remains byte-preserving. Malformed legacy
  timestamps are excluded from historical expansion when the cutoff is valid
  while remaining available to present-time recall.

## [0.66.0] - 2026-09-26

### Added
- **Hermes provider transport abstraction with configuration-only
  availability (issue #160, Workstream H PR 3 of 8)**: new
  `hermes-plugin/transport.py` with `TransportMode` (`local`/`mcp`),
  `resolve_transport_mode` (explicit `ZMEM_HERMES_MODE` wins; otherwise a
  nonempty `ZMEM_MCP_URL` selects MCP, else a resolvable local
  `skills/memory/scripts/store.py` selects local; exact failure reasons
  `mode=<value> invalid`, `mode=none unavailable`,
  `mode=local unavailable: local store missing` with no MCP fallback),
  `LocalSubprocess`/`McpHttp` transports returning the complete parsed
  #158/#159 envelope, and a `DeadlineExecutor` (daemon worker, child-kill /
  coroutine-cancel on deadline, joined after cancellation).
- **Six-second provider deadline**: `ZMEM_HERMES_DEADLINE_S` (default 6.0;
  nonnumeric, nonfinite, zero, negative, and `>= 8.0` values all resolve to
  6.0 with exactly one `transport: invalid ZMEM_HERMES_DEADLINE_S; using
  6.0` stderr line). The deadline VALUE stays below the host manager's
  8.0 s external-provider join; worst-case wall time adds the bounded
  1.0 s post-cancel grace join.
- **Configuration-only provider availability**: `ZmemMemoryProvider` selects
  its transport at construction; `is_available()` is path/environment
  checks only (a remote-only box with `ZMEM_MCP_URL` set and no local
  checkout is now available; never a socket), `unavailable_reason()` reports
  the exact resolution reason, and `initialize()` creates a local store only
  in local mode. Provider `prefetch` delegates to the transport with
  `lane="hermes-provider"` and returns the envelope's `rendered`; every
  failure class (nonzero exit, empty stdout, invalid JSON, missing
  `rendered`, deadline, malformed token file) fails open into the empty
  envelope. The provider-side query-rewrite preprocessing was removed — the
  #159 `prefetch` command owns the user_prompt rewrite in-store under the
  same `ZMEM_QUERY_CONTEXT` gate (one rewrite, one boundary), and the
  delegated query is the raw prompt bounded at 4096 characters.
- **`FakeExecutor` test seam finalized** (`tests/support/fake_executor.py`):
  `submit(fn)` stores the callable without executing (a handle with no
  declared delay never fires), `advance` drives the fake clock, `cancel`
  marks a pending handle cancelled, and a test-declared completion time
  proves deadline hits with zero wall-clock (issue #96 consumers unchanged).
- **New tests and fixtures**: `tests/test_hermes_transport.py`
  (TransportSelectionTest, TokenResolutionTest, DeadlineTest,
  RecordedCallTest incl. failure-class rows and the no-storelib/no-ledger
  guardrail), a revived `McpSessionToolsTest` provider-to-MCP fixture-parity
  class in `tests/test_session_tools.py`, and
  `tests/fixtures/hermes/{generate.py,mcp-prefetch.json,expected-envelope.json}`
  (deterministic #159-envelope projection, fixed store clock, sentinel ids).
  Issue-183/#158 argv pins repinned to the transport boundary.

## [0.65.0] - 2026-09-25

### Added
- **CHANGELOG release-heading contract in the release gate (issue #233)**: the
  default gate mode now validates, before the manifest comparison, that every
  dated `## [X.Y.Z]` release heading appears exactly once and that released
  headings are strictly descending newest-first by semantic version — with
  distinct diagnostics naming the offending versions and line numbers. Base-
  drift retarget mistakes (the PR #230 failure class: retitle-in-place below a
  just-landed section) and duplicate release sections now fail the gate
  directly instead of surfacing as a confusing newest-section mismatch.
  `latest_changelog_section`'s topmost-match semantics are unchanged on the
  success path — the check guards the assumption, it does not replace it.
- **Heading-contract regression tests (issue #233)**: new
  `tests/test_release_heading_contract.py` covers the duplicate-heading
  diagnostic (line numbers named), the ordering diagnostic (pair named), the
  equal-adjacent-pair double defect, the well-formed negative, both gate-path
  exits through the default mode, and the repaired repo CHANGELOG (exactly
  one `## [0.43.0]` heading, zero contract violations).

### Fixed
- **Repaired the duplicate `## [0.43.0]` sections (fixes #214)**: the stale
  `## [0.43.0] - 2026-09-17` section — a pre-retarget draft that survived PR
  #209's CHANGELOG union — is removed; its entries that the shipped
  `## [0.45.0]` section did not already record (the #169/#170 evidence
  storage and transport feature set, the #155 read-only replay audit, the
  "explicit search unchanged" clause, and the CI replay-audit clause) are
  folded under `## [0.45.0]`, the version that actually shipped them (tag
  `v0.45.0` = `d51cbd3`, whose manifests read 0.45.0). Exactly one
  `## [0.43.0]` heading remains: the 2026-09-16 section that tag `v0.43.0`
  shipped (PR #207).

### Changed
- **Release and CI surfaces**: all host manifests target 0.65.0;
  `release-manifest.json` is regenerated (the gate script is a
  manifest-covered surface), and the five-lanes decision fixtures are
  regenerated at the new version. (Base-drift retarget from 0.63.0: sibling
  releases 0.63.0 and 0.64.0 landed on main while this PR was in review.)

## [0.64.0] - 2026-09-25

### Added
- **Imported namespace rekey maps and embedding consistency checks (issue
  #168):** `rekey-namespace --map` accepts a strict ordered source-reference
  prefix map with read-only preview and verified-snapshot apply paths. Only
  matched live rows move, derived links follow moved IDs, and each map entry
  receives decision-log evidence with distinct matched/moved counts.
  `reembed --check` provides a read-only census of missing vectors, orphan
  vectors, and embedding byte dimensions; it refuses stores with an active
  WAL so checking cannot recover or mutate the store. Both commands and their
  recovery behavior are documented in the memory skill.
- **Namespace-map hardening (issue #168 review follow-up):** map preview and
  apply now enforce forward-schema and local-filesystem admission, reject
  control characters, whitespace, and `=` in source prefixes; percent-encode
  target values in decision-log fields; and report structured sorted before/
  after censuses. Apply streams live rows in bounded batches, verifies vector
  bytes when sqlite-vec is available and always verifies link endpoints inside
  its transaction, and makes post-commit log failures explicitly distinguish
  the committed outcome.

## [0.63.0] - 2026-09-25

### Added
- **Scoped five-tier recall (issue #167):** implicit ordinary recall/recent
  calls reserve project, domain, and fleet/host slots when scope resolution is
  available; user-global slots are populated only with explicit
  `--include-global` opt-in. Programmatic
  recall, recent, and explain callers can opt in with `scopes=`; the
  `ZMEM_TIER_SLOTS` five-integer override, deterministic tier labels, read-only
  explain overflow verdicts, and closed cross-project policy seam are documented
  and covered by additive integration checks; while the scoped cross-project
  policy remains disabled, recall/recent skip its unfiltered candidate scan.
  Implicit hostname scopes normalize hostnames to lowercase. Legacy explicit namespace,
  injection, hook, search, and unscoped #98 cross-project lanes retain their
  routing.
  Generic fenced and ordinary plain-text recall/recent bullets carry
  `[tier=<name>]` for scoped rows and `[tier=unknown]` for tierless rows; the
  legacy passive-injection wire keeps its established tierless bytes. Scoped recall/recent reject the legacy
  `include_cross_project` flag instead of silently ignoring it.
- **Scoped MCP prefetch isolation (issue #236):** do not forward operation
  tokens from namespace-scoped bearer tokens into the legacy #98 cross-project
  admission path. This blocks foreign rows before store-side rendering,
  context construction, and delivery-ledger updates; unscoped operator tokens
  retain the existing hazard admission behavior. Namespace-less Hermes
  wildcard and unscoped MCP recall/recent/search reads use an internal legacy-lane
  marker to preserve their full-store semantics alongside scoped CLI defaults.
  Scoped implicit `--include-global` retains the resolver-scoped project IDs
  and adds only the `user_global` reservation, as pinned by the integration
  projection test.

## [0.62.0] - 2026-09-24

### Added
- **Per-moment type preferences in recall ranking (issue #126, Workstream F PR 2 of 7)**: deterministic `PER_MOMENT_TYPE_WEIGHTS` / `PER_LANE_TYPE_WEIGHTS` profiles plus mean-normalized `type_preference()` in `storelib/recall.py`; `compute_score` gains trailing `moment`/`lane` keyword-only parameters (an explicit canonical moment multiplies the legacy composite exactly once; `moment=None` keeps every direct caller byte-identical; `lane` requires `moment`); the moment/lane pair threads through `_recall_one_tier`, `recall_memory`, `_recent_one_tier`, `recent_memory`, and `_collect_injection_candidates`, with the ranking moment falling back to the selector's existing `_cross_moment` seam so passive injection ranking is moment-aware with zero `inject.py`/`cli.py` edits; the explicit-moment queryless path over-fetches `limit * RECENT_PROFILE_SCAN_MULTIPLIER` under `ORDER BY ingestion_ts DESC, rowid DESC` and re-sorts by `(-multiplier, -ingestion_epoch, -rowid)` — same-second rows tiebreak by arrival order (newest inserted first; a PR #230-review amendment of the issue-text literal `id ASC`, whose random-uuid tiebreak could silently drop the freshest row at the limit cut). `eval_gold.evaluate_injection_items` gains `lane` and translates gold moment labels through `GOLD_MOMENT_TO_RUNTIME`; `scripts/eval_inject_runner.py` adds `--profile-json-out` (stable projection: exactly `gold_sha256`, `profile`, `clock`, `lane`, `runtime_moments`, `profiles`, `metrics`, `per_moment`) plus `gold_sha256`/`commit`/`profiles` provenance and per-moment `precision_delta`/`false_injection_delta` vs `eval/baseline-injection.json` (always-on read with pinned exit-2 failure semantics). Byte-exact fixtures under `tests/fixtures/issue126/` (`.gitattributes` eol=lf pin) with named unittest methods. AC7's strict "≥ 1e-6 improvement" ratchet cell was amended to no-regression (trace-recorded `AC_CHANGED_BY_USER`): the contract's own map + gold leave every rendered set bit-identical on this pipeline (wiring proven live — 312 moment-carrying score calls, 26/216 tiers reordered; the candidate pools contain only fact/lesson rows).
- **Cross-encoder rerank enabled by default (user-directed, riding issue #126's release)**: `ZMEM_CROSS_ENCODER` unset now means ON (opt out with `ZMEM_CROSS_ENCODER=0`); a set value keeps the original truthy parse. The passive double opt-in (`ZMEM_CROSS_ENCODER_PASSIVE=1`), the not-promoted `PASSIVE_PROMOTION_GATE`, the 250 ms fail-open budget, digest-gated model resolution, and default-off autodownload are unchanged — with no model present the flip degrades exactly as before (order preserved, one bounded reason line, exit 0). `doctor.py`'s `enabled` bit now routes through `cross_encoder.enabled()`; SKILL.md / CLI comments / `docs/CLAIMS-AUDIT.md` state the new default; `tests/test_cross_encoder.py` and `tests/test_doctor.py` pins retargeted.

## [0.61.0] - 2026-09-23

### Added
- **Shared scope-namespace validation (issue #166):** new writes, MCP input,
  scoped-token parsing, and doctor now use one schema-meta validator. Project
  and user values retain compatible later-colon and internal-space forms for
  existing local path keys. Fleet, host, agent, and domain accept a strict
  single-value scope. The host resolver derives explicit project, host, fleet,
  and agent entries without hostname guessing.
  Scoped-token admission and MCP namespace writes fail closed when the
  selected checkout lacks the shared validator. Namespace admission rejects
  C0 and DEL control characters. Existing recall and legacy JSONL ingest
  behavior are unchanged.

## [0.60.0] - 2026-09-23

### Added
- **Opt-in local ONNX cross-encoder rerank, profile + budget + passive shadow seam (issue #125)**: a checked-in `mini-pair-scorer` profile registry (`skills/memory/scripts/cross_encoder_profiles.py`, exact SHA-256 pin, import-time checksum validation); profile-aware model resolution (`ZMEM_CROSS_ENCODER_MODEL` operator path unchanged; default path digest-gated via `verify_profile_file`); safe call-time autodownload (exact `ZMEM_MODEL_AUTODOWNLOAD=1`, `ZMEM_CROSS_ENCODER_MODEL_URL`, unique `.part` sibling, digest-verified atomic install, `[zmem] cross-encoder state=autodownload-disabled` otherwise); a 250 ms fail-open budget (`ZMEM_CROSS_ENCODER_BUDGET_MS`) with exactly one terminal `[zmem] cross-encoder reason=<...>` line per scorer attempt; per-process scorer caching keyed `(path, st_mtime_ns)`; a passive final-set seam `rerank_final_injection_set` (double opt-in `ZMEM_CROSS_ENCODER` + `ZMEM_CROSS_ENCODER_PASSIVE=1`) scoring ONLY the admitted final set with bounded shadow rank-delta logging (`ZMEM_CROSS_ENCODER_SHADOW=1` -> `${ZMEM_DATA}/cross-encoder-shadow.jsonl`); doctor `cross_encoder` status gains `profile`/`model_path`/`checksum_state`/`passive`/`shadow`/`autodownload`; passive reordering stays NOT promoted (`PASSIVE_PROMOTION_GATE` records the #155/#111/#129 conditions).

## [0.59.0] - 2026-09-22

### Added
- **Governed dataset artifact layer (issue #134)**: `store.py
  export-dataset <dir>` writes a deterministic knowledge dataset
  (manifest + Parquet records + README; tombstones audit-only by default;
  namespace-scoped with explicit `--all-namespaces --yes`); `store.py
  publish-dataset <dir> hf://datasets/owner/repo` publishes to a
  private-by-default Hub repo behind a whole-row TruffleHog egress scan
  flagged rows are held back in a LOCAL-ONLY `held_back.json` and never
  uploaded, and a held-back publish re-hashes the upload over the
  surviving rows (importers use the published dataset revision, printed
  by the command); scanner absence refuses unless `--allow-unscanned`,
  which the manifest records; the scan passes `--fail` so findings can
  never masquerade as clean; publishing to an existing PUBLIC repo
  refuses without `--yes`; one CAS parent-conflict retry then fail
  closed); and
  `store.py import-dataset SOURCE --revision <sha> --dest <dir>` verifies
  the exact revision and every row checksum, then builds an isolated
  `snapshot.sqlite` (never the caller's store) with namespace, confidence,
  trust, taint, temporal (not-yet-in-force and expired rows), and tombstone
  filters applied before recall.
  SQLite stays authoritative, embeddings never export, and publication is
  explicit-only - no hook/provider/queue/ledger path can publish.
  `docs/CLOUD.md` documents the four governed paths; CI installs pyarrow
  so the dataset suite runs on both legs.

## [0.58.0] - 2026-09-21

### Added
- **Observational operation feedback (issue #124)**: the feedback loop is
  closed — `store.py operation-feedback` applies one host operation event's
  outcome to the delivered memories it observationally matches (issue #156
  matcher, 1,800 s window, >= 2 token overlap, evidence association), so a
  matched failure increments `violated_count`, a matched success increments
  `applied_count`, and one session event can never count the same memory
  twice (per-session `.feedback.jsonl` sidecar). The capture-failure and
  posttoolbatch hooks report outcomes fail-open with deterministic event ids.
  Ranking popularity is now usefulness feedback
  (`0.15*sqrt(applied) - 0.25*sqrt(violated)`, clamped to [0, 1]; read
  telemetry no longer feeds ranking), and `stats`, doctor, and the miss-rate
  report expose the seven feedback totals plus `feedback_associations`.

## [0.57.0] - 2026-09-21

### Added
- **Deterministic belief heads (issue #137)**: `organize --belief-heads` and
  `consolidate --belief-heads` maintain three additive side tables
  (`belief_head`, `belief_head_source`, `belief_head_evidence`) that aggregate
  live rows into stable, provenance-preserving heads keyed by
  `sha256(namespace + sorted member ids)`, with support/evidence provenance
  from `memory_evidence`, weakest-source floors (confidence, signal, taint,
  trust), contested state from in-topic `contradicts` edges, correction quotes
  from the newest `updates` edge, refresh watermarks, and a sorted
  retracted-source version record when tombstoned sources drop out. Recall
  surfaces heads as virtual `belief:<id>` rows carrying
  `source_ids`/`evidence_ids`/`represented_ids` through the normal injection
  gate and token budget, and an admitted ACTIVE head suppresses its
  represented source rows within the same namespace and delivered fence only
  (contested, filtered, and budget-dropped heads suppress zero rows). The
  tables are created additively from `migrate()` — `SUPPORTED_SCHEMA_VERSION`
  and `FORWARD_COMPAT_SCHEMA_VERSION` are unchanged — and no head ever enters
  the canonical `memory` table. Optional maintenance-only local adapter:
  `--llm-local` (requires `--belief-heads`) applies validated
  `replace_quote`/`add_source`/`mark_contested`/`retract_source` actions
  atomically with full rollback on any invalid target, citation, transition,
  or adapter failure; no recall path can reach it. The `observation` type
  follows the recorded #172 taxonomy gate
  (`evidence/gates/172-observation.json`, currently `reject`): the type joins
  `allowed_types()` only on `accept`. Shipped with
  `tests/test_belief_heads.py` (16 tests), deterministic fixture generator
  `tests/fixtures/beliefs/build_fixtures.py`, extensions to the organize,
  fence, schema-compat, and characterization suites, and a belief-heads
  section in `docs/CLOUD.md`.

## [0.56.0] - 2026-09-20

### Added
- **Counterfactual replay evaluator (issue #157)**: new read-only
  `scripts/eval_counterfactual.py` replays the recorded five-session task set
  twice — `ZMEM_INJECT=1` through the real passive injection lane (delivery
  ledger redirected to scratch; read-only store URI; store SHA-256 verified
  before and after) and `ZMEM_INJECT=0` with delivery disabled — through the
  pinned `recorded-stub-v1` model path, reporting `repeated_failure_rate`
  and `first_action_agreement` per condition (0.0/1.0 with memory, 1.0/0.0
  without on the fixture). Ships the Draft 2020-12 report contract
  `eval/counterfactual-schema.json`, the fixture trio
  `tests/fixtures/counterfactual/{tasks.json,store.sqlite,expected.json}`
  with the refuse-on-drift developer-side generator `generate.py`, seven
  named tests across `CounterfactualFixtureTest`, `CounterfactualSchemaTest`,
  and `CounterfactualSafetyTest`, three CI steps on both runners (stub
  byte-oracle compare, schema validation, exact real-model skip line), and
  documentation of the evaluator and the `--allow-model-calls` gate. The
  evaluator refuses the operator home store before opening anything and a
  real model id without the opt-in prints exactly
  `SKIPPED: model calls disabled` and exits 0. Version 0.56.0 (not 0.55.0)
  because sibling PR #223 (issue #156) already claims 0.55.0.

## [0.55.0] - 2026-09-20

### Added
- **Observational action matching, `--actions` mode (issue #156)**: the
  read-only replay evaluator gains a report-only `--actions --actions-input
  PATH` mode. For each delivered row it selects the first later same-session
  evidence event inside the fixed `ZMEM_MATCH_WINDOW_S = 1800` second window
  whose `derive_ops_tokens` normalization shares at least
  `ZMEM_MATCH_MIN_OVERLAP = 2` tokens with the delivered trigger, and
  classifies the row `applied` (success), `violated` (failure), or `ignored`
  (no qualifying event). The mode writes no counter, opens no write
  transaction, and leaves store bytes unchanged; the default report is
  byte-identical when the flag is absent. Adds the deterministic oracle pair
  `tests/fixtures/replay/actions.json` / `actions-expected.json` with the
  refuse-on-drift generator `tests/fixtures/replay/generate_actions.py`,
  nine pinned tests (`ActionMatcherTest`, `ReplayReportTest`), and
  documentation of the report-only boundary in README and the memory skill.

## [0.54.0] - 2026-09-20

### Added
- **Embeddings-on-CI lane (issue #77)**: a required `test-embeddings` matrix job
  installs `hermes-plugin/server/requirements-embeddings.txt` and runs the new
  NON-skipping sqlite-vec / fake-profile smoke test
  (`tests/test_embeddings_ci.py`) on Windows and Ubuntu; the model-absent
  `test` job excludes that file from its loop, so a missing or broken vector
  dependency now fails CI instead of silently degrading recall.

### Changed
- **Consolidate never ingests organize output (issue #77)**: live rows whose
  structural `source_ref` carries the reserved `organize:` prefix are excluded
  from BOTH the eligible count and the ranked candidate query, closing the
  summary-as-input path.
- **Run-wide NLI judge budget (issue #77)**: the optional local contradiction
  judge is bounded per run by `ZMEM_NLI_MAX_CALLS` (default 64) and
  `ZMEM_NLI_MAX_SECONDS` (default 30.0; invalid values fall back to the
  defaults). An exhausted budget stops the judge with one stderr warning and
  leaves the affected contested clusters unmerged — even under
  `--merge-contested`.
- **Id-only NLI diagnostics (issue #77)**: judge pair diagnostics now carry
  member ids, pair indexes, and the verdict — memory content (including
  secret-like content) no longer appears in any diagnostic stream.
- **organize declares auto capture policy (issue #77)**: compression
  replacements and summary writes pass `capture_mode="auto"` explicitly, so
  synthesized rows are redaction/refusal-policy declared instead of inheriting
  the manual default.
- **One deterministic component helper (issue #77)**: organize's two private
  union-find closures are replaced by the shared `_components_from_edges`
  helper with identical semantics.

### Fixed
- **Reserved `organize:` source_ref writes now warn (issue #77)**: `add`,
  `update`, and `ingest-jsonl` (override and per-row refs) print
  `[zmem] WARNING: source_ref prefix organize: is reserved for organize
  summaries` to stderr; the write is not rejected and JSON stdout stays
  parseable. `skills/memory/SKILL.md` documents the warning and the NLI
  budget knobs.

## [0.53.0] - 2026-09-19

### Added
- **Capture-quality policy and suffix-only history mining (issue #123)**:
  capture surfaces now share an explicit fail-open `ZMEM_CAPTURE=0` gate,
  command-derived evidence signals, hashed recurrence/commit markers, bounded
  operation descriptors, and store-owned state bridges. History mining keeps
  atomic per-transcript suffix checkpoints, strips complete untrusted-memory
  fences before projection, and advances only after successful queue writes.

## [0.52.0] - 2026-09-19

### Added
- **Predeclared real-corpus replay record (issue #155, Workstream G PR 3 of
  5)**: committed `eval/real-corpus-2026-09-19.json`, the private real-corpus
  measurement of record produced under the new predeclaration protocol — the
  cohort (standalone store snapshot, `ver=0.49.0` release-availability
  projection of the frozen decision log, and the cohort's one Claude-shaped
  transcript) was frozen with SHA-256 digests and declared on the issue
  BEFORE the evaluation ran. The committed report carries aggregates and
  digests only; the private cohort is never committed.
- **Guardrail test for the real-corpus record**:
  `tests/test_eval_real_corpus_record.py` pins the record's digest binding
  (snapshot SHA-256 from the predeclaration, measured input digest), schema
  shape, eight sorted lane/moment rows, and privacy boundary (no
  memory-content keys, no absolute paths).
- **Documentation**: `README.md` and `skills/memory/SKILL.md` name the
  committed record and the snapshot-digest requirement — any future
  real-corpus replay must freeze its store snapshot and declare the SHA-256
  before the measurement runs.

## [0.51.0] - 2026-09-19

### Added
- **Checkpoint-verbs-as-data enrich pre-tool passive recall (issue #99)**:
  the store now classifies the current bounded raw `tool_input` against six
  ordered hazard forms and appends one exact checkpoint phrase while keeping
  the existing operation-token reservation and 500-character query bound.
  Current-event tokens take precedence over a stale session ring; `git stash
  list` remains non-consuming, the legacy two-argument composer is byte-stable,
  and raw tool input uses a private bounded hook-to-store stdin channel that is
  never logged or persisted. This release follows the published issue #155
  measurement decision without claiming its replay-efficacy criterion passed.

## [0.50.0] - 2026-09-19

### Added
- **Codex hooks register deterministic Windows commands (issue #188,
  Workstream N PR 5 of 6)**: every entry in `hooks/hooks.codex.json` now
  carries a `commandWindows` value — the literal, quote-free
  `node ${PLUGIN_ROOT}/hooks/zmem-launch.js <verb>` — alongside its
  unchanged non-Windows `command`, so the Windows execution path no longer
  depends on host-side shell quoting. Events, matchers, verbs, and 15 s
  timeouts are unchanged.
- **Codex context-bearing hooks declare `additionalContextLimit: 2000`**
  (issue #188): the nine entries across the seven context-bearing event
  families declare the 2,000-token limit; PreCompact omits it (upstream
  Codex drops `additionalContext` there). The launcher exports
  `CHARS_PER_TOKEN = 4` and `CODEX_ADDITIONAL_CONTEXT_LIMIT =
  floor(CODEX_ENVELOPE_CAP_BYTES / CHARS_PER_TOKEN)` so the manifest value
  and the 8,000-encoded-byte cap provably describe the same budget; the
  committed fixtures (`tests/fixtures/launcher/codex-cases.json` +
  `codex-expected.json`) pin all ten verbs, and the adapter suite executes
  every manifest `commandWindows` string through cmd.exe and compares exact
  envelopes.

## [0.49.0] - 2026-09-19

### Fixed
- **Replay measurements now attribute observations only to eligible decision
  windows (issue #155)**. Miss-rate joins discard failures outside the exact
  same-session, lane-and-moment inverse window instead of counting unrelated
  events as misses; non-injected decision rows still contribute to the window
  union. Replay parses transcript prompts once, memoizes identical read-only
  recall queries across its eight report buckets, and reports observation
  availability only from same-session events inside selected report windows.
  The report schema and committed baseline bytes remain unchanged.

## [0.48.0] - 2026-09-19

### Fixed
- **Launcher: the 8,000 envelope cap is enforced against the completed
  JSON envelope on every `translate()` branch (issue #154)**. A
  system-message-only payload (e.g. a #107 kill-switch drift notice) whose
  completed envelope sat within the base-envelope overhead of the cap was
  returned over the cap and spilled by codex-rs, and a near-cap operator
  message silently destroyed the recalled memory content by squeezing it
  into a degenerate budget. `translate()` now measures the finished
  candidate on every branch: the message rides only when the completed
  envelope fits the budget; otherwise it is dropped and the content is
  re-fit at the full budget (`fitEnvelope`'s marker and empty-object
  fallbacks unchanged). **Host scope of the trade-off:** the
  content-wins preference applies at every host's budget — on claude/zcode
  (9,000) as well as codex (8,000) — so an operator notice riding on
  memory-saturated content is dropped wherever the two cannot co-fit; the
  drift text itself is still appended to `zmem-bg.log` and visible via
  `zmem doctor`. The cap constant is renamed
  `CODEX_ENVELOPE_CAP_BYTES` (the contract is encoded UTF-8 bytes);
  `CODEX_ENVELOPE_CAP_CHARS` stays as a one-release numeric alias, and
  `encodedSize` is exported for deterministic tests.

## [0.47.0] - 2026-09-18

### Changed
- **ZCode hooks register as `process` executor entries (issue #187, Workstream
  N PR 4 of 6)**: every entry in `hooks/hooks.zcode.json` is now
  `{"type":"process","command":"node","args":["${ZCODE_PLUGIN_ROOT}/hooks/zmem-launch.js","<verb>"],"timeout":15}`
  instead of a shell command string, so ZCode starts Node directly — the host
  no longer owns shell parsing for a launcher and verb that are already fully
  known. Events, matchers, verbs, and 15 s timeouts are unchanged, and the
  launcher consumes the #186 `resolveShell()` export exactly as before.
- **ZCode launcher contract pinned by tests and fixtures (issue #187)**:
  `ZcodeManifestProcessTest` asserts the seven-entry process shape and the
  preserved verb list, and `tests/test_launcher.js` drives each manifest entry
  against committed `tests/fixtures/launcher/zcode-*` fixtures: exit 0, stdout
  byte-identical to `{}\n` (one JSON object, one newline, no sentinel or
  diagnostic text), and the exact `ZMEM_CTX_BUDGET` warning line on stderr for
  an invalid budget.

## [0.46.0] - 2026-09-18

### Changed
- **Claude hooks register in exec form (issue #186, Workstream N PR 3 of 6)**:
  every command entry in `hooks/hooks.claude.json` is now
  `{"command":"node","args":["${CLAUDE_PLUGIN_ROOT}/hooks/zmem-launch.js","<verb>"]}`
  instead of a shell command string, so the host no longer needs a shell to
  parse quoting before Node starts. Events, matchers, and 15 s timeouts are
  unchanged.
- **Launcher-side shell resolution (issue #186)**: the Git Bash resolver is
  exported as `resolveShell()` (same order: explicit `ZMEM_BASH_PATH`, then
  known locations, then `where git`-derived roots, then `bash`) and a new pure
  `toBashPath()` converts the wrapper path to the bash-relative
  `hooks/<script>.sh` form; the launcher spawns bash with the converted path
  and pins the child working directory to the plugin root (the wrappers
  self-locate, so behavior is otherwise unchanged). Failure behavior is
  unchanged: fail-open `{}`, pass-through exit codes, stdin replay, and
  diagnostics on stderr only.

## [0.45.0] - 2026-09-18

### Added
- **Deterministic passive query context (issue #183)**: ambiguous
  `user_prompt` queries use bounded operation/edit context with exact-token
  namespace bypass, fail-open behavior, and a whitespace-tolerant
  `ZMEM_QUERY_CONTEXT=0` kill switch. Explicit search and other passive
  moments remain unchanged.
- **Bounded evidence and replay hardening**: retention holds the writer lease,
  evidence input and replay files are bounded, nested host failures are
  classified, and detached writers use stable identities and admission caps.
- **Bounded evidence storage and transport (issues #169/#170)**: schema v14
  adds the evidence side tables, redaction/hash validation, native Hermes
  `post_tool_call` observation, strict evidence-aware JSONL transport, and
  bounded retention. The implemented callback is evidence-only; this release
  does not claim the broader #163 pre-LLM/pre-verify transport.
- **Read-only replay audit (issue #155)**: the committed evaluator covers the
  exact two lanes crossed with four report moments, bounded explicit
  transcript inputs, fixed-log scoring time, digest checks, and baseline
  ratchets. Empty observation denominators are reported as unavailable zero
  compatibility values, not as live efficacy measurements.

### Changed
- **Release and CI surfaces**: all host manifests target 0.45.0; cross-project
  query forwarding from 0.44.0 remains preserved; both matrix platform jobs
  run the canonical replay command against the committed fixture and
  baseline.

## [0.44.0] - 2026-09-16

### Added
- **Doctor install-skew diagnostics (issue #185, Workstream N PR 2 of 6)**:
  the read-only doctor now inspects host plugin registries (through the #184
  strict codecs) and reports `duplicate-install` (fail: more than one enabled
  user-scope zmem install on a host), `marketplace-skew` (warn: installed
  cache version differs from the marketplace version its registry entry
  points at), and `project-pin` (warn: a project-scoped zmem pin behind the
  enabled user-scope install). Missing registries skip; malformed registry
  data warns; doctor never edits host state.
- **`zcode-native-memory` doctor check (issue #185)**: reads
  `~/.zcode/v2/setting.json` `memoryEnabled` — explicit `true` fails cutover,
  explicit `false` passes, unreadable/missing state warns. Joins the existing
  Claude and Codex native-memory inspections.
- **Codex manifest hook-trust coverage (issue #185)**: the new
  `untrusted-hook` check compares the pre-approval events the repo's
  `hooks/hooks.codex.json` registers (SessionStart, PreToolUse) with the
  hook-trust events recorded for the repo in `~/.codex/config.toml`; missing
  registered events warn `untrusted-hook <ids>`. When no config entry names
  the repo, the box-wide union of trusted events is used as a read-only
  inventory fallback (documented trade-off for multi-repo boxes). Reapproval
  is always manual.
- **Orphan-store inventory (issue #185)**: `orphan-store` warns with
  `schema=<n> rows=<n>` for every non-canonical SQLite store on the known
  host paths (ZCode/Claude plugin-data env dirs and the legacy
  `~/.zcode/memory/store.sqlite`), read-only (`mode=ro`). An orphan never
  fails the report on its own; inspection plus `promote-store --from <path>`
  is the remediation, never automatic deletion.
- **Focused coverage**: `DoctorInstallSkewTest` (8 tests) with a
  deterministic `tests/fixtures/doctor/install-skew/` fixture tree and a
  byte-pinned `expected.json` report contract; the doctor check-list docs in
  SKILL.md, README, and CUTOVER now name every new check id.

## [0.43.0] - 2026-09-16

### Added
- **Query-time cross-project hazard lane (issue #98, Workstream E PR 2 of 7)**:
  a fourth, precision-gated recall tier that can deliver up to
  `CROSS_PROJECT_MAX` (2) live, grounded rows from FOREIGN `project:*`
  namespaces on the passive injection surface. Admission requires ALL of: the
  running operation's derived ops tokens whole-token-intersecting the hazard
  verb set (`ops_tokens._HAZARDOUS_SUBS` by default); row `signal` in
  (`test`, `compile`, `lint`, `reviewer`); the standard score/confidence
  floor; a live row; and a namespace in `project:*` outside the current
  project's alias set (`user:global` rows stay in their own tier). The tier
  ships NO data copy: admitted rows render in place, inside the untrusted
  fence, tagged `[ns=<source namespace>] [tier=cross]` with `tier: "cross"`
  on the JSON row, and never consume project or global slots.
- **`ZMEM_CROSS_PROJECT` surface switch**: unset → `pretool` only (this
  includes Claude's PostToolBatch, which maps to the `pretool` moment);
  `0` → off everywhere (wins even over an explicit flag); `1` → `pretool`
  and `user_prompt`; any other non-empty value → `pretool` only plus a
  one-shot stderr warning. On an env-enabled `user_prompt` surface the
  store-side selector derives ops tokens from the prompt event itself (the
  hook forwards only the flag).
- **`ZMEM_CROSS_PROJECT_HAZARD_VERBS`**: comma-separated override of the
  hazard-verb set — trimmed, case-folded, de-duplicated, unknown verbs
  dropped with the one-shot warning; an override with no usable verb falls
  back to the default set.
- **`store.py recall|recent --include-cross-project`**: explicit opt-in for
  direct calls; the env switch still governs (`0` disables). On an
  env-enabled `user_prompt` surface the store-side selector derives ops
  tokens from the prompt event itself (the hook forwards only the flag,
  preserving the #158 storelib-free boundary). The session selector (`#158`
  envelope, unchanged shape) computes the same policy store-side.
  `ZMEM_CROSS_PROJECT=0` with `--for-injection` remains a byte-identical
  no-op lane.

### Notes
- The five-tier reserved-slot allocator (Workstream I, #167) is not on main
  yet; the cross tier slots between project and global (its position 4 in
  #167's `TIER_ORDER`) with the same cap semantics, so #167 re-slots it
  without semantic change.
- The #155 real-corpus replay baseline remains future work: this lane ships
  conservatively (pretool-only by default, cap 2, four grounded signals) and
  #155's measurement supersedes the initial calibration when it lands.

## [0.42.0] - 2026-09-15

### Added
- **Live host canary lanes (issue #96)**: `scripts/host_canary.py` now owns
  nine live lanes (`hermes-gateway`, `hermes-provider-mode`,
  `hermes-compat-mode`, `claude-compact`, `codex-trust`, `zcode-duplicate`,
  `exec-form-claude`, `exec-form-codex`, `exec-form-zcode`). Each lane runs
  against an isolated store, writes a schema-valid artifact
  (`canary/<lane>.json`, contract in the new `scripts/canary-schema.json`,
  enforced by the new `--validate-result` validator), records measured host
  SHA/version values only from documented surfaces
  (`version-unavailable` otherwise), derives `<event>:<command-basename>`
  hook identifiers from the real host manifests, and proves via four-root
  before/after inventory maps that only the isolated canary store changed.
- **Deterministic fixtures**: `tests/fixtures/canary/*` and
  `scripts/generate_canary_fixtures.py --write` produce
  `expected-lanes.json` from committed fake-executable bytes; unit tests
  inject fakes (`tests/support/fake_executor.py`), so the suite stays
  hermetic on CI.

### Changed
- **Lane exit-code semantics**: lane mode (`--lane`) always exits 0 for a
  completed run — the verdict lives in the artifact (pass / structured fail
  / skip); only usage errors exit 2. A negative observation is a
  schema-valid `fail` with the exact command outcome in `notes`, never a
  crash and never a faked pass. The legacy `--self-test`,
  `--compact-self-test`, and live modes are byte-unchanged.

## [0.41.0] - 2026-09-15

> Issue #204: stop-time reflection nudges can no longer clobber a dispatched
> subagent's final deliverable on Claude Code — subagent reflection moves to
> the parent side.

### Fixed
- **Subagent deliverable clobbering (issue #204)**: `zmem-subagent-reflect.sh`
  (SubagentStop) never emits `additionalContext` anymore. Claude Code honors
  Stop/SubagentStop `additionalContext` by continuing the conversation, which
  re-runs the finishing subagent's turn — its reply to the nudge ("Memory
  captured", "blocked by sandbox guard, skipping", "already exists,
  refreshed") became the subagent's LAST assistant message and therefore the
  `<result>` the dispatching orchestrator receives, silently replacing the
  actual deliverable (observed: 6 of 12 parallel review lanes lost their
  structured output this way).
- **Stop hook in subagent contexts (issue #204)**: `zmem-reflect.sh` no-ops
  (empty envelope) on Stop payloads carrying Claude subagent markers
  (`agent_id`/`agent_transcript_path`) — defense-in-depth for hosts/builds
  where Stop fires bare inside subagents instead of converting to
  SubagentStop.

### Changed
- **Parent-side subagent reflection hand-off (issue #204)**: when the
  SubagentStop hook detects failures (or rendered user rejections) in the
  subagent's own transcript and no lesson exists for
  `session:<sid>:agent:<aid>`, it writes a compact JSON sidecar under
  `<ZMEM_DATA>/subagent-reflections/<sha256(session+agent)[:32]>.json`
  (atomic write, one file per agent, refreshed on re-fire; hosts that send
  no `agent_id` fall back to the unique agent transcript basename so
  siblings never overwrite each other). The PARENT's own Stop hook scans
  that directory for the current session, prunes stale files (older than 14
  days, by embedded timestamp or file mtime — including interrupted temp
  files), renders one reflection prompt covering every pending subagent
  failure AND its stored rejection reasons (pending sidecars alone are
  sufficient — a clean parent transcript still prompts; at most one parent
  prompt per dispatched batch because rendering consumes the sidecars, and
  consumption skips files replaced mid-scan so a fresher hand-off survives),
  and shlex-quotes the per-agent source refs it renders. Subagent failure
  signals no longer evaporate and no longer reach the finishing subagent.
- **Kill-switch parity (issue #204)**: `ZMEM_REFLECT=0` now disables
  `zmem-subagent-reflect.sh` too (empty envelope, no sidecar) — previously
  it only disabled the Stop hook (#194).

## [0.40.0] - 2026-09-14

> Issue #122: the Hermes compatibility hook reaches parity — query-aware
> prefetch through the shared selector, a store-process bridge instead of
> direct store access, and collision-free, atomically rotated sidecars.

### Changed
- **Hermes compatibility hook (`zmem-hermes-reflect.py`, issue #122)**: the
  `pre_llm_call` hook no longer opens the store or imports store-side
  modules. Each invocation performs ONE query-aware selector call — remote
  via `mcp_client.py call prefetch`, local via `store.py prefetch
  --for-injection --no-bump --json` — always with the current user message
  as the query, `--moment user_prompt`, `--lane hermes-compat`, and the
  operation-ring tokens in order. The selector's `rendered` fence is the
  only injected memory text; the operation cursor is committed only AFTER a
  rendered response; a pending failure nudge is merged ahead of the fence
  and acknowledged only after it was delivered (remote failures still
  deliver it). The hook stays fail-open end to end and registers no
  `pre_tool_call`.
- **`store.py hermes-context` bridge**: new store-process command
  (`--action prepare|ack-failure|commit-cursor`) owning correction capture,
  pending-failure state, and the operation-cursor commit, printing compact
  JSON with exact exit codes and never creating a missing store file.
- **Namespace derivation**: the hook derives its namespace through the full
  `ZMEM_MCP_NAMESPACE` → `ZMEM_NAMESPACE` → `ZMEM_PROJECT` →
  `ZCODE_PROJECT_DIR` → `CLAUDE_PROJECT_DIR` → cwd chain via
  `host.resolve_namespace` (the sole `project:*` producer), falling back to
  `user:global` on resolver failure.

### Fixed
- **Sidecar naming collisions**: session ring, delivered-cursor, attempts,
  and correction markers are now named by the SHA-256 of the COMPLETE
  session id (`sha256[:32]`), so ids sharing a 128-character sanitized
  prefix can no longer share one ring or cursor.
- **Ring rotation**: trimming an oversized ring is atomic (same-directory
  temp file, flush + fsync, `os.replace`) — an interrupted rotation can no
  longer leave partial JSONL behind.
- **Prefetch retry budget**: a cursor gets exactly two prefetch attempts
  (initial + one retry) recorded in a hashed `.attempts` sidecar; an
  exhausted cursor is skipped until the ring cursor moves, with the exact
  stderr line `zmem-reflect: prefetch failed after 2 attempts; cursor
  unchanged`.
- **MCP client envelope**: `mcp_client.py` validates the complete selector
  envelope (all 14 keys) and prints it as compact JSON — a bare context
  string or malformed envelope can no longer cross the client boundary
  (exit 1, `mcp_client: invalid prefetch envelope`).

## [0.39.0] - 2026-09-14

> Issue #159: query-aware passive prefetch joins the CLI and the MCP server
> — one selector call, one complete envelope everywhere.

### Added
- **`store.py prefetch` (issue #159, Workstream H-2)**: query-aware passive
  prefetch as a single `select_and_budget_for_injection` call (limit 5,
  global limit 3, the 1,500-token budget) that prints the complete selector
  envelope as JSON — its only output mode. `--query`, `--namespace`,
  `--session-id`, and `--moment` are required; `--lane`, repeatable
  `--ops-token`, and repeatable `--exclude` are the additive attribution
  options, and `--for-injection`/`--no-bump` are accepted as explicit
  markers of the (only) passive lane the selector pins. A second turn for
  the same session whose delivery ledger already holds the candidate rows
  returns the silent `already-delivered` envelope.
- **MCP `prefetch` tool**: the same one-call envelope over the network. The
  tool validates the boundary (namespace, `session_id`, and `moment`
  required; `lane` checked against the five-value tuple, never defaulted to
  a host lane), enforces namespace scope for scoped tokens, honors the
  `ZMEM_INJECT=0` kill switch before any store subprocess, and returns the
  complete selector envelope plus the additive `context` alias equal to
  `rendered`.
- **CI mcp-requirements install + skipped=0 gate (issue #159)**: both CI
  matrix jobs install `hermes-plugin/server/requirements.txt` so the
  MCP-gated suites run instead of silently skipping, and the MCP suites
  (`tests/test_session_tools.py`, `tests/test_mcp_server.py`) fail the
  build on any skip (`skipped=[1-9]`).
  `tests/test_passive_prefetch.py` freezes the contract: byte-identical
  fences across the CLI, MCP, and Hermes provider against the frozen
  `tests/fixtures/prefetch/` fixture, the no-bump guarantee, the
  already-delivered ledger turn, lane validation, and scoped-token refusal.

### Changed
- **MCP `session_start` reworked onto the queryless selector path (issue
  #159)**: the store-side selector (via `recent --for-injection --json
  --session-id ... --moment session_start`) owns the gate, the budget, the
  ledger, and the `rendered` fence; the tool's local renderer and second
  budget run are deleted. `result`/`namespace`/`ids` remain additive
  back-compat aliases and the response carries the additive `context` alias
  equal to `rendered`; an empty `session_id` falls back to the legacy
  for-injection envelope. No schema-version change.

## [0.38.0] - 2026-09-13

> Issue #158: passive injection now has one store-owned selector and one
> complete rendered envelope shared by the hooks and Hermes adapters.

### Added
- **Store-owned passive injection**: `select_and_budget_for_injection` owns
  selection, delivery-ledger exclusion/recording, operation-token composition,
  token budgeting, and the canonical fenced rendering. The five attributed
  moments are `session_start`, `user_prompt`, `pretool`, `subagent`, and
  `precompact`; the returned envelope includes the rendered context and its
  complete accounting fields.
- **Session-aware CLI attribution**: `recall` and `recent` accept
  `--session-id`, `--moment`, `--lane`, and repeatable `--ops-token` options
  for the passive `--for-injection --json` lane. Empty-query selection uses
  `recent`; `ledger-clear --session-id` clears the bounded delivery ledger
  without opening SQLite.

### Changed
- Recall hooks, SessionStart, and the Hermes provider are now subprocess-only
  consumers of the store-rendered `rendered` field. Selection, budgeting,
  rendering, and delivery recording no longer have parallel consumer-owned
  implementations.
- Hook-owned pending, compact-summary, and task-text sidecars are retired.
  Precompact clears the delivery ledger and the following SessionStart uses the
  ordinary `session_start` selector moment. The old UserPromptSubmit operation
  tail is retired; operation-ring composition is store-owned for `pretool`.
- The MCP server's passive surface remains out of scope for #158 and is owned
  by the existing #159 follow-up. This release makes no schema-version change.

## [0.37.0] - 2026-09-13

> Workstream E PR 1 of 7 (issue #97): a Git failure can no longer invent a
> path-shaped project namespace, and a read-only hygiene report audits the
> store's debris without ever touching it.

### Added
- **`store.py hygiene` (issue #97)**: read-only snapshot report for store
  hygiene — totals and live counts, sorted namespaces/signals, the reviewed
  Hermes-origin id map, the six known junk namespaces, duplicate logical
  keys (live rows sharing a `content_norm`), and an evidence-gated
  `signal=none` upgrade action plan. Every proposed upgrade requires a live
  later grounded row, a live `supports`/`updates`/`extends`/`derives` link,
  a non-empty proof reference, and a justification; the emitted
  `store.py update` commands are review artifacts and are never executed.
  Opens the snapshot with SQLite `mode=ro`; invalid input (unreadable
  files, malformed JSON, duplicate or unknown mapped ids, SQLite errors)
  exits 2 with `[zmem] hygiene: invalid input` and creates no output.
  Hermes-origin mutations remain owned by issue #168.
- **`storelib/namespace_cache.py` (issue #97)**: disk cache of successful
  remote-derived namespaces (`<data-dir>/namespace-cache/`,
  `NAMESPACE_CACHE_TTL_SECONDS = 3600`); read, write, and corruption
  failures fail open silently.
- **Operator documentation** in `skills/memory/SKILL.md`: the snapshot-copy
  / report-review / verified-backup / dry-run rekey workflow and the #168
  mutation boundary.

### Fixed
- **Migration re-key guard (PR #199 review)**: `_rekey_namespaces` re-keys a
  namespace only when its checkout's origin is verifiably present right now
  (git status `remote`); on a transient git error or missing origin it
  follows the existing refuse-and-retry contract instead of writing rows
  into `user:global`.
- **Subdirectory resolution (PR #199 review)**: `resolve_namespace` runs the
  git health probe first, so hook capture from a repo SUBDIRECTORY resolves
  the project's remote key exactly like the repo root.
- **Hygiene report safety (PR #199 review)**: `--out` may no longer alias the
  snapshot or an input map (the read-only contract is enforced against
  self-destruction), and an unwritable `--out` exits 2 as invalid input
  instead of raising a traceback.
- **Namespace cache hardening (PR #199 review)**: cache keys use
  `os.path.normcase` (no cross-checkout collisions on case-sensitive
  filesystems), non-finite timestamps never serve, each writer uses a unique
  temporary file, and an `absent` checkout drops its cached remote key so a
  removed origin can never resurface through a later error fallback.
- **Docs**: the hygiene snapshot step now uses the WAL-safe
  `store.py backup` / SQLite `.backup` path instead of a bare `cp`.

### Changed
- **Namespace resolution (issue #97)**: `host.py` now classifies each
  lookup as git `remote`, `absent`, or `error`. A successful remote key is
  cached; an `absent` checkout keeps its historical path key; a git ERROR
  inside a checkout resolves to the cached remote key or exactly
  `user:global` — never a path-shaped namespace, so a transient Git
  failure can no longer strand captured memories under a path namespace
  nothing resolves.

## [0.36.0] - 2026-09-13

> Workstream N PR 1 of 6 (issue #184): fail-closed host-cache refresh from a
> checkout-derived release, with transactional registry and marketplace updates.

### Added
- **Transactional host refresh**: `python scripts/refresh_hosts.py
  --checkout <checkout> --hosts codex,claude,zcode --report <report>` refreshes
  the Codex, Claude Code, and ZCode caches from one validated checkout. The
  optional `--dry-run` performs the same validation and digest planning while
  writing only the requested report.
- **Host registry codecs**: Claude v2 and ZCode v1 `installed_plugins.json`
  records are updated strictly for zmem, preserving unrelated entries, keys,
  and sequence order; unsupported versions or shapes fail closed.
- **Audit and recovery guarantees**: reports include the checkout, release
  version, commit SHA, per-host cache/registry/marketplace paths, before/after
  runtime-surface digests, status, mismatches, `mismatchCount`, and `ok`.
  Every replacement and report-write failure restores all prior host state,
  removes newly installed paths and temporary residue, and exits nonzero.
- **Scheduled updater contract**: the operator's scheduled update must invoke
  the refresh before `codex plugin add` or any other installer/discovery side
  effect. It uses an absolute Python executable, a dated report path, bounded
  execution, fail-fast behavior, and nonzero exit propagation; installer steps
  are skipped when refresh fails. The updater remains operator-local and
  untracked, so existing copies must be reordered before use.

## [0.35.0] - 2026-09-13

> Workstream D PR 6 of 8 (issue #121): the hook path fits the host timeout
> budget, and Tier 0 reaches the host on a fast path even when the store
> stalls.

### Added
- **Launcher watchdog (`hooks/zmem-launch.js`)**: translated hooks are
  bounded at 12000 ms (`ZMEM_LAUNCHER_WATCHDOG_MS`, positive integer,
  invalid falls back with one warning). At the deadline the child TREE is
  terminated (win32: `taskkill /T /F` + kill fallback), the LAST COMPLETE
  sentinel payload collected so far is emitted (the retained Tier 0 on the
  session-start path), an outer-timeout decision record
  (`outer_timeout=1 reason=omitted stage=launcher timeout_ms=<ms>
  tier0_emitted=<0|1>`) lands in `<data dir>/zmem-decisions.log` (log-write
  failure fails open), and the launcher exits 0. Normal close clears the
  timer. Pass-through hooks (no sentinel to retain) are out of scope by
  design.
- **Namespace cache (issue #121)**: process-local, keyed by the normalized
  absolute project path (case-folded on win32), 2000 ms resolution deadline
  (`ZMEM_NAMESPACE_RESOLVE_MS`), 60000 ms TTL
  (`ZMEM_NAMESPACE_CACHE_TTL_MS`, entry expires at exactly TTL), 128-entry
  FIFO cap, and it caches ONLY remote-derived namespaces — path-key
  resolutions are returned uncached every time (resolver crash/timeout
  still returns `user:global` with a one-line
  `namespace_resolution_error=1` warning). Observable via the exported
  `namespaceCacheStats()` / `clearNamespaceCache()`.
- **`hooks/timeout-budget.json`** is now the runtime source of truth for
  the defaults (review F-010): the launcher and both Python store-timeout
  readers load their defaults from it (fail-open to the hardcoded values);
  the two Hermes rows stay documentation inputs owned by issue #160.
- **Deterministic benchmark `scripts/bench_hook_latency.py`**: cold/warm/
  freshness p50/p95 for the seven stages (launcher, namespace, store,
  embed, fuse, render, time-last-capture) from a fixed injected-clock
  schedule — a contract-regression gate, NOT a wall-clock measurement.
  `--compare-baseline` pins the full contract: stage keys, per-stage
  p50/p95 VALUES, and a machine-independent `input_digest` (the store path
  is excluded so baselines compare across machines); non-object baselines
  and drifted values exit 1 with a clean message. Exact usage-error strings
  and exit codes per the issue contract.
- **Watchdog covers startup (review F-001)**: the 12,000 ms watchdog arms
  before stdin/env/namespace work, so TOTAL launcher runtime — including a
  stalled namespace resolution — stays inside the host's hook timeout
  (verified worst case 12.6 s vs 16.5 s before the fix).
- **Store timeouts are classified, not silent (review F-007/F-008)**: the
  shared recall body's `TimeoutExpired` now lands as
  `reason=omitted store_timeout=1` in the decision log (previously
  misclassified as empty-pool by a bare except), the SessionStart timeout
  tail moved to the reader-parsed line end, and the compact lane logs the
  same record. Reader extended in `storelib/miss_rate.py` (same commit).
- **Issue #182 preserved through the refactor**: the score-margin envelope
  parsing and `margin=`/`margin_pruned=` decision tails are ported into the
  refactored payload (the merge conflict would otherwise have silently
  reverted #182 — review F-002).
- **Timeout fixtures `tests/fixtures/timeout/`** (`generate.py`,
  `slow_store.json`, `expected_timeout.json`) with pinned SHA-256 digests.
- **Tests**: `tests/test_timeout_budget.py` (`TimeoutBudgetTest` —
  `test_fixture_digest`, `test_watchdog_deadline`, `test_namespace_cache`,
  `test_benchmark_shape`, `test_baseline_mismatch`, plus the win32
  tree-kill integration test and the watchdog-against-the-real-payload
  integration test) and `tests/test_session_start.py`
  (`SessionStartTimeoutTest` — `test_tier0_before_store`,
  `test_one_store_attempt`, `test_slow_fixture_output`). No wall-clock
  assertions.
### Changed
- **Tier 0 fast path**: the SessionStart payload
  (`hooks/lib/zmem-session-start-payload.py`) now owns the
  `<<<ZMEM_JSON>>>...<<<END>>>` sentinel emission and marker neutralization
  (moved from the bash wrapper, which keeps a sentinel-wrapped `{}` spawn
  fallback) and emits TWO complete envelopes — Tier 0 + local nudges
  flushed BEFORE the first store subprocess, then the full context. The
  bash wrapper passes the payload stdout through verbatim; the kill-switch
  path still emits exactly one sentinel-wrapped envelope.
- **One bounded store attempt**: the SessionStart 30 s × 3 retry loop is
  replaced by a single `store.py recent` call capped by
  `ZMEM_STORE_RECALL_TIMEOUT_S` (finite positive float seconds; values
  above 8.0 clamp to 8.0 with one warning; values below 8.0 are honored) —
  the same knob now drives the shared recall body's recent/recall
  subprocesses (`hooks/lib/zmem-recall-body.py`, previously hardcoded
  8 s/10 s). On timeout Tier 2 is empty and a `reason=omitted
  store_timeout=1` decision line lands in the decisions log; the issue
  #118 compact lane keeps its retry structure with the same timeout knob.
  Transient SQLITE_BUSY on the cold-start lane now degrades fail-open
  (accepted trade-off of the one-attempt contract).
- **SKILL.md**: new "Timeout budget" section documenting the table above.

## [0.34.0] - 2026-09-12

> Workstream M PR 1 of 2 (issue #182): opt-in score-margin gating for passive
> injection, with explain and hook diagnostics.

### Added
- **Score-margin injection gate (issue #182)**: the new
  `ZMEM_INJECT_MARGIN` setting defaults to `0.0` (disabled); operators can
  begin the recommended rollout at `0.05`. The gate runs after selective
  injection filtering and before token-budget admission, pruning ordinary
  rows only when the relative margin between the top two usable scores is
  strictly below the threshold. A `decision` or `constraint` in either of the
  two leading score positions protects the candidate set. Missing, invalid,
  negative, NaN, or infinite settings fail open to `0.0`; values above `1.0`
  clamp to `1.0`.
- **Injection diagnostics (issue #182)**: valid decisions add six-decimal
  `margin` and ordered `margin_pruned_ids` fields to injection JSON. The
  read-only `--for-injection --explain` replay reports pruned targets with the
  `margin_pruned` reason and its observed-margin/threshold detail. Hook
  decision lines append `margin=` and, when non-empty,
  `margin_pruned=[...]` after the existing optional fields; absent or malformed
  diagnostics remain fail-open and preserve legacy lines.
- **Explain target precedence (issue #182)**: `--target` resolves an exact
  stored memory ID before trying content-fragment matching, including for
  non-UUID IDs. UUID-prefix and fragment matching remain additive fallbacks.

### Deferred
- **Replay/baseline measurement (#155)** remains a follow-on publication gate.
  Once its replay artifacts exist, run the exact
  `--fail-under miss_delta=0` check; this release intentionally creates none
  of those future artifacts.

## [0.33.0] - 2026-09-12

> Workstream O PR 1 of 1 (issue #194): the Stop-hook failure detector's
> ZCode db reader becomes read-only and time-bounded, and the hook gains an
> operator kill switch and db-path override.

### Changed
- **Read-only, bounded ZCode db reader (issue #194)**:
  `storelib/mine.py:_failures_from_db` now opens ZCode's episodic db via a
  `file:...?mode=ro` URI (`_readonly_uri`, mirroring `miss_rate._ro_connect`
  and the schema probe) with `PRAGMA query_only=1` set before any SELECT, so
  the Stop hook holds a strictly read-only handle. The busy wait is bounded by
  `_failures_db_timeout` — explicit `--db-timeout` on `store.py failures`,
  else `ZMEM_FAILURES_DB_TIMEOUT_S`, else 1.0 s, clamped to 0.1–5.0 s, with a
  one-line stderr warning for invalid values — replacing the 5-second
  `sqlite3` default that a ZCode lock storm used to burn per Stop event.
  Detection output and the exit-2 substrate-error contract are unchanged.

### Added
- **`ZMEM_REFLECT` kill switch (issue #194)**: `hooks/zmem-reflect.sh` exits
  immediately with the empty envelope when `ZMEM_REFLECT=0` (exactly `0`;
  unset/empty/any other value keeps the hook enabled), so an operator can
  A/B-test the hook against ZCode lock storms without editing
  `hooks/hooks.zcode.json`.
- **`ZMEM_ZCODE_DB` path override (issue #194)**: `hooks/zmem-reflect.sh`
  reads the episodic db from `$ZMEM_ZCODE_DB` when set (tests and operators
  can point the detector at a scratch copy without touching `~/.zcode`).
- Tests: read-only-URI/timeout capture, query_only-before-SELECT plus DML
  refusal, env parsing/clamp table, locked-db exit-2, CLI flag forwarding,
  source-level no-writable-open guard, and hook-level kill-switch /
  locked-fail-open / override-honored pins (`tests/test_failures.py`,
  `tests/test_reflect_hook.py`).
- Docs: the three env vars documented in `README.md` (with the lock-storm A/B
  procedure) and in the memory SKILL's reflection-loop section.

## [0.32.0] - 2026-09-11

> Workstream D PR 5 of 8 (issue #120): Claude PostToolBatch post-edit
> checkpoint recall. One completed tool batch makes one bounded recall
> decision — Codex and ZCode remain without the event.

### Added
- **Claude PostToolBatch registration (issue #120)**: `hooks.claude.json`
  registers `PostToolBatch` with the exact command
  `node "${CLAUDE_PLUGIN_ROOT}/hooks/zmem-launch.js" posttoolbatch-recall`,
  no matcher, and timeout 15. Codex has no such upstream event and stays
  unregistered; ZCode's gap is documented in the memory SKILL host matrix.
- **Post-edit batch checkpoint recall (issue #120)**: after one completed
  batch, `zmem-posttoolbatch-recall.sh` → `zmem-recall-body.py` mode
  `posttoolbatch` parses only `tool_uses[].name` plus
  `input.command`/`file_path`/`notebook_path`/`path` (plus the singular
  `tool_name`/`tool_input` compatibility shape), bounds every retained
  field to 150 characters and the joined query to 500 Unicode characters,
  derives the existing operation tokens, and makes ONE
  `store.py recall --for-injection --no-bump` decision with the #117
  delivery-ledger exclusion. `tool_response`/`result` payloads are never
  parsed, stored, or logged — the decision log carries tool NAMES and path
  BASENAMES only (`batch=1 tools=… paths=…` additive fields). The internal
  mode is `posttoolbatch`, but the runtime moment recorded in the decision
  log and the ledger is the closed-set `pretool` — no `posttoolbatch`
  moment is emitted anywhere. All failures (malformed input, missing
  store, nonzero store exit, empty payload) fail open with `{}` and
  exit 0.
- **Fixtures for the #124 consumer (issue #120)**:
  `tests/fixtures/posttoolbatch/{generate.py,batch.json,expected.json}` —
  the deterministic parser projection (#124 consumes `expected.json` by
  its exact path); digests pinned by `PostToolBatchTest.test_fixture_digest`.
- **`PostToolBatchTest` (issue #120)**: `tests/test_posttoolbatch.py` pins
  the parser bounds, exact query bytes, token derivations, ledger
  suppression, fail-open shapes, launcher routing, and the Codex/ZCode
  registration absence.
- **PR #193 review round**: `miss_rate._BG_LINE_RE` learns the additive
  `batch=`/`tools=`/`paths=` tail so posttoolbatch decisions stay visible
  to the #100-gated miss-rate join (and the doctor/false-inject consumers)
  instead of being silently skipped; the batch summary reflects the
  singular compatibility shape, caps its projection at 12 entries, and
  normalizes backslash paths; `ZMEM_QUERY_CONTEXT=0` now silences the
  batch lane even when the ops module is unavailable; the `ZMEM_INJECT=0`
  disabled line carries batch attribution; launcher wrapper dead code
  removed; SKILL.md wording corrections; commit-suite tests pin the
  one-call contract, empty-batch log shape, strong-match carve-out, and
  the PostToolBatch envelope rewrap.

## [0.31.0] - 2026-09-11

> PR #191 review round — fixes for the confirmed findings from the
> swarm review of the subagent task-text feature (#119). No behavior
> contracts change; hardening + host-coverage + doc accuracy.

### Fixed
- **Merge-conflict markers removed from `SKILL.md`** (PR #191 review
  C-001): the merged 0.30.0 tree shipped two unresolved conflict blocks
  in the Inject-surface paragraph; both resolved (content unioned).
- **Delegating prompts are pattern-redacted before parking** (PR #191
  review F-001): the Agent branch applies
  `correction_queue.redact_secret_like_text` at the call site before the
  text lands in the `.tasktext` sidecar — advisory (token-shaped secrets
  only; prose credentials/PII are not pattern-matchable), fail-open.
- **`Task` accepted as the pre-rename delegation tool name** (F-004):
  matcher becomes `Edit|Write|MultiEdit|NotebookEdit|Bash|Agent|Task`
  and the pretool branch uses a membership test, so older Claude Code
  hosts that still emit `Task` are not silently dead. Community issue
  29677 (closed stale — not vendor-confirmed).
- **Whitespace/non-string prompt no longer masks a valid description**
  (F-003): per-field type+length checks, matching the sibling
  SubagentStart ladder.
- **Transcript-tail rung extracts tool_use blocks** (cubic): assistant
  `tool_use` blocks carry the delegation in `input.prompt`/`description`
  — both now feed the fallback query; the tail read is also bounded to
  the last ~64KB instead of reading the whole transcript.
- **Ops sidecar writes are owner-only** (0600, tmp + final) across the
  ledger/pending/compact/tasktext family.
- **Doc accuracy**: backup sweep comment enumerates `.tasktext`; SKILL
  matcher prose carries version-range language; README notes the
  task-text recall host coverage; the vacuous SKILL-regex test is now
  paragraph-scoped; the park_task_text race docstring states the
  empirically-proven drop-not-swap outcome and the cancelled-delegation
  FIFO-head caveat.

## [0.30.0] - 2026-09-10

> Subagent task-text recall — a delegated child now starts with the memory
> relevant to ITS task: the delegating Agent call's prompt is stashed at
> PreToolUse and becomes the SubagentStart recall query. Workstream D PR 4
> (#119).

### Added
- **`Agent` in the Claude PreToolUse matcher (issue #119)**: the matcher
  becomes `Edit|Write|MultiEdit|NotebookEdit|Bash|Agent`. The delegating
  call's `tool_input.prompt` (description fallback) is the only observable
  carrying the child's task text — SubagentStart has none on any probed
  host — so the pretool lane parks it in the hashed task-text sidecar
  (`<data>/ops/<sha256-of-session-id>.tasktext`, bounded, atomic,
  window-pruned, swept) and stays SILENT for the parent; the child's own
  moment delivers.
- **SubagentStart query ladder (issue #119)**: payload task text (if a
  host ever sends it — unchanged, still pinned) → the stashed delegating
  text (FIFO; exact `agent_id` match is future-host wiring — no probed
  host supplies agent_id at park time) → the parent transcript tail (a
  defensive, bounded FALLBACK, never the primary) → the queryless recency
  pull last. A "fix CI" child now queries the ratchet lessons instead of
  whatever recently landed (the #85 swarm-child failure shape).

### Changed
- **SKILL.md host-facts**: dated (2026-09-10, owner #119) task-text entry;
  the Codex delegation surface is recorded as UNVERIFIED by #119 (the #95
  dump covered only the shell/patch tools and cannot say whether a
  delegation facility fires PreToolUse — no matcher entry was guessed; the
  fresh dump is deferred to the live-probe owner #96); ZCode keeps the
  plain matcher (no SubagentStart event — a parked task text would have
  no consumer).

## [0.29.0] - 2026-09-10

> Query-aware re-injection after compaction — the post-compaction
> SessionStart moment now rebuilds context from the compaction summary and
> the session's pre-compaction deliveries instead of a cold-start recency
> pull. Workstream D-2 (#118).

### Added
- **SessionStart `source == "compact"` branch (issue #118, Claude and
  Codex)**: the launcher exports the hook payload's `source` field as
  `ZMEM_SESSION_SOURCE`, and `zmem-session-start.sh` branches on
  `source == "compact"` only — composing a QUERY from the stashed
  `compact_summary` plus the pre-compaction delivery-ledger snapshot and
  running the query-aware recall lane (decision line
  `moment=session_start_compact`, "Post-compaction memories" fence header)
  instead of the queryless recency pull. Empty stash, empty query, or a
  missing session id degrade to exactly the cold-start lane; every other
  source value (and hosts that send no source) is byte-identical to
  pre-0.29. No resume handling, per the 2026-09-10 amendment.
- **PostCompact registration + stash handler (issue #118, Claude only)**:
  `hooks.claude.json` registers `PostCompact` wired to the new
  `hooks/zmem-postcompact.sh`, which stashes the payload's
  `compact_summary` into the compact sidecar and emits no context (the
  event has no injection channel). Codex stays unregistered by decision:
  upstream Codex PostCompact carries only `trigger` — no `compact_summary`
  (verified 2026-09-09 from codex-rs during #95) — so there is nothing to
  stash there.
- **PreCompact ledger snapshot (issue #118)**: the shared recall body's
  precompact mode snapshots the delivery ledger into the compact sidecar
  BEFORE its #117 clear, so post-compaction recall composes from what the
  session was actually delivered.
- **Compact sidecar API (`storelib/delivery_ledger.py`, issue #118)**:
  `compact_path` / `snapshot_for_compact` / `park_compact_summary` /
  `consume_compact_context` — hashed, atomic, fail-open, swept like the
  other ops sidecars (`.compact` joined the backup-sweep suffixes).
- **Compaction canary lane (issue #118)**: `scripts/host_canary.py
  --compact-self-test` drives the full `precompact` → `postcompact` →
  `session-start(source=compact)` sequence through the real launcher and
  passes only when the query-aware branch re-injects the seeded row
  (grounded on the `moment=session_start_compact` decision line, never the
  precompact moment's own line).

### Changed
- **Review-round hardening (PR #190 swarm review, 2026-09-11)**: the
  compact lane honors `ZMEM_QUERY_CONTEXT=0`, skips the ledger exclusion
  argv (the moment re-delivers deliberately), passes a 0.5 confidence
  floor via the new `recall --min-confidence` flag (parity with the
  cold-start recency pull), falls back to the recency pull when the
  query returns zero rows (the moment is never silent), and discards the
  compact stash only after the pull completes (a failed pull — e.g.
  SQLITE_BUSY across all retries — preserves it for retry). The codex
  canary lane validates the real snapshot-only composition (a startup
  drive populates the ledger; no synthetic PostCompact drive on a host
  that never registers one), and the session-start payload block moved
  to `hooks/lib/zmem-session-start-payload.py` after the review found
  the inline `python -c` string had outgrown the Windows ~32K
  CreateProcess command-line limit (the hook silently degraded to `{}`).
- **SKILL.md host-facts paragraph**: records the dated (2026-09-10, owner
  #118) compact-branch facts, the Claude-only PostCompact decision with
  the Codex rationale, and leaves the PreCompact fence-survival question
  explicitly UNPROBED pending #96's live canary (no claim either way).
- **README canary section** documents `--compact-self-test`.

## [0.28.0] - 2026-09-09

> Codex parity — the Codex host now fires zmem's pre-tool hazard recall and
> the compaction ledger-clear, with a hard envelope cap below upstream's
> hook-output spill limit. Workstream D-3 (#95).

### Added
- **Codex PreToolUse registration (issue #95)**: `hooks.codex.json` now
  registers `PreToolUse` with the matcher `Bash|apply_patch`, dumped live
  from codex-cli 0.153.0 (2026-09-09, Windows): shell operations emit the
  hook tool name `Bash` (the model-facing tool is `exec_command`), file
  patches emit `apply_patch`, and Codex treats an all-alphanumeric/pipe
  matcher as EXACT alternation. MCP tools (`mcp__<server>__<tool>`) and
  `write_stdin` are deliberately out. Hazard lessons now surface before the
  dangerous command runs on Codex, same as Claude/ZCode.
- **Codex PreCompact registration (issue #95)**: wired to the same shared
  `precompact` handler Claude uses. Upstream Codex drops
  `additionalContext` on PreCompact (decision control only, verified
  2026-09-09 from codex-rs source), so the functional payload on Codex is
  the delivery-ledger clear before compaction — post-compaction
  re-injection rides the registered SessionStart, which upstream fires
  with `source=compact` after every compaction. PostCompact stays
  unregistered pending #118 (upstream PostCompact carries only
  `trigger: manual|auto`).
- **Codex envelope cap (issue #95 addendum)**: hook envelopes on Codex are
  clamped to 8000 encoded bytes (≈2000 tokens at the plugin's
  4-chars/token estimator) — a 20% margin under upstream's
  `DEFAULT_HOOK_OUTPUT_TOKEN_LIMIT = 2_500` tokens, above which Codex
  spills the text to a file and the model sees only a head/tail preview.
  The former 9000-char default sat within ~10% of the spill point. The cap
  applies even when an operator sets a larger `ZMEM_CTX_BUDGET`; Claude and
  ZCode budgets are unchanged.

### Changed
- **Upgraded Codex installs must re-approve the hook surface**: Codex trusts
  hooks by a SHA-256 over each hook entry, so the two new entries carry new
  hashes and an untrusted entry is silently skipped. Re-approve in the TUI
  `/hooks` review after upgrading (see SKILL.md "Reapprove hooks after
  hook-surface changes"); `codex exec --dangerously-bypass-hook-trust`
  exists for vetted automation only.

## [0.27.0] - 2026-09-09

> Session delivery ledger — a memory row delivered at one hook moment is no
> longer re-delivered at the next moment of the same session, and the Claude
> pending sidecar (which both duplicated and lost fences) is retired to a
> narrow env-gated fallback. Workstream D-1 (#117).

### Added
- **Session delivery ledger (issue #117, D-1)**: every passive injection
  moment (SessionStart, UserPromptSubmit, PreToolUse, SubagentStart) now
  consults a bounded per-session ledger of delivered ids
  (`<data>/ops/<sha256-of-session-id>.ledger` — atomic write-temp-then-replace,
  window-pruned via `ZMEM_DELIVER_WINDOW_S` (default 6 h), capped via
  `ZMEM_LEDGER_CAP` (default 256)) and passes them to the store as a new
  repeatable `--exclude` flag on `recall` / `recent` / `search`. The filter
  runs AFTER the envelope's `candidate_ids` capture (the miss-rate `all=`
  pre-image is unchanged) and BEFORE the inject gate, so token budget and lane
  floors judge only rows that can render; the `--json` envelope reports the
  drop count as `excluded` (present only when ids were excluded), and the
  decision line gains the additive `exc=` field.
- **PreToolUse escalation**: the one deliberate repeat-delivery exception — a
  row already delivered this session is STILL injected pre-tool when every
  operation token about to run appears in the row's recorded text, so the
  session-start hazard fires before the dangerous command.
- **Ledger lifecycle**: cleared at PreCompact (post-compaction delivery is
  legal again — "already delivered" is false once context is summarized;
  D-2 #118 adds its snapshot before this clear) and at SessionEnd (Claude
  registration `hooks.claude.json` → `zmem-session-end.sh` → body mode
  `session_end`, running before the kill switch so cleanup always happens;
  hosts without the event rely on the window + sweep). `.ledger` joined the
  ops sweep suffixes in `backup.py` for orphan reaping.

### Changed
- **Pending sidecar retired by default (issue #117 scope 4; supersedes the
  #93 C1-C3 accepted-bounded-behavior items)**: the Claude pre-tool sidecar
  duplicated (fence parked AND emitted, then re-delivered beside a fresh
  recall of the same ids) and lost (truncate-on-write: N matched tool calls
  between prompts kept only the last fence) under a sanitize-and-truncate
  filename that let distinct long session ids collide. Delivery now rides the
  direct pre-tool emit plus the ledger's cross-moment dedup;
  `ZMEM_PENDING_SIDECAR=1` re-enables a narrow fallback for older host
  builds — append-with-dedup under the same atomic hash-keyed storage
  (`<sha256>.pending`), so N parked fences all survive and no id parks twice.
- SKILL.md pre-tool rows refreshed in place with the supersession pointer
  (ceiling-pinned by presence needles in `tests/test_doc_drift.py`).

## [0.26.0] - 2026-09-08

### Added
- **memory** (issue #136, Workstream C-6): recall now runs a **graph-seed
  candidate arm** beside FTS, vector, and entity — the query's entities (and
  ops tokens, via the same alias path) resolve to seed memories, and ONE
  bounded hop over `related`/`supports`/`updates`/`derives` edges (never
  `contradicts` as a seed) emits a capped, deterministically ranked neighbor
  list as the fourth RRF input. A prompt that shares an entity with a hit can
  now rescue the linked lesson it shares no content token with — links can
  create candidates, not only explain hits.
- **memory** (issue #136): **per-arm caps** applied before fusion, named
  defaults equal to the previous windows (default behavior unchanged), each
  env-overridable (`ZMEM_ARM_CAP_FTS` / `ZMEM_ARM_CAP_VEC` /
  `ZMEM_ARM_CAP_ENTITY` / `ZMEM_ARM_CAP_GRAPH`; `ZMEM_GRAPH_SEED=0` disables
  the graph arm). `--explain` and the `--for-injection` envelope report
  per-arm `pre`/`post`/`cap` counts (`arms`), and the hook decision line
  gains `arms=fts:P/Q,vec:P/Q,ent:P/Q,graph:P/Q` so the miss-rate report can
  attribute a hit to the arm that carried it.
- **memory** (issue #136 review round): the graph arm is now load-bearing in
  composition — its measured edge score joins the lane-max relevance and the
  gate only stamps the lane on rows the arm actually contributed (cap
  governed), and graph-only rows (rescued without any query-measuring lane)
  render but never feed the surfaced/retrieval counters, extending the #114
  law. Recall rows carry the always-present `_rel_graph` lane key plus a
  `_graph_arrival_only` marker; `doctor --miss-rate` aggregates the decision
  log's `arms=` field into a per-arm carried (injected/silent) attribution;
  the hook's `ent:` wire label correctly reads the envelope's `entity` key;
  `_rrf_fuse` keeps `k` in its fourth positional slot (`graph_ids` is
  keyword-only); and a legacy 3-value `lane_floors` gate override is still
  tolerated (the graph floor applies only when a fourth value is supplied).

### Changed
- **memory** (issue #136): the inject gate's disjunctive relevance floors gain
  a fourth lane — `graph` (default 0.75, the write path's own
  `LINK_THRESHOLD`; env `ZMEM_INJECT_FLOOR_GRAPH`). Graph-arm rows carry a
  MEASURED `_rel_graph` (best entry-edge score), so a graph-rescued row
  injects only when its edge to the query-anchored seed is strong; a curated
  sub-threshold neighbor is judged and dropped instead of riding the
  absent-lane exemption the old link-expansion path gave it. A store with no
  links produces byte-identical results with the arm on or off, and the
  committed injection-gold baseline is unchanged from 0.25.0 (all five
  metrics match — no false-injection regression).

## [0.25.0] - 2026-09-08

### Added
- **memory** (issue #116, Workstream C-5): the 1500-token injection budget is
  now a measured HARD CEILING. Admission charges each row its full rendered
  fence contribution (`fence_row_cost`) plus a reserved fence shell, with the
  SAME 4-chars/token estimator the reporting uses — the rendered fence never
  exceeds the budget (previously 191/263 live decisions reported over-budget).

### Changed
- **memory** (issue #116): protected `decision`/`constraint` rows are no
  longer admitted whole over budget — a row that fits renders whole, one that
  does not is truncated with an explicit `…[budget-truncated]` marker, and
  only a row too large for even a minimal stub is dropped (counted, never
  silent). The admission scan continues past a row that does not fit, so a
  later smaller high-value row is no longer lost. The fence carries a
  machine-readable `# [budget: dropped N rows, truncated M]` line when
  anything was omitted.
- **memory** (issue #116): the shared hook body's decision line reports the
  two formerly conflated numbers as distinct labeled fields —
  `rendered_estimate=`, `admission_budget=`, plus byte-stable
  `budget_dropped=` / `budget_truncated=` / `budget_dropped_protected=`
  counts — while the pinned `tokens=a/b` shape stays (the separate
  `zmem-session-start.sh` bash writer keeps its legacy tokens-only line).
  The `--for-injection` envelope gains `budget_dropped` /
  `budget_admission` / `budget_truncated` / `budget_dropped_protected` /
  `budget_note`; the B-1 report (`doctor --miss-rate`) now counts
  `over-budget` decisions so the ceiling is verifiable on a live log window.
## [0.24.0] - 2026-09-07

### Added
- **memory** (issue #115, Workstream C-4): trust_score applied at recall —
  the contradiction ledger finally bites on the read side. The
  selective-inject gate hard-drops rows whose `trust_score` sits below the
  new `INJECT_FLOOR_TRUST_DEFAULT` (0.2, env
  `ZMEM_INJECT_FLOOR_TRUST`) — nine or more distinct `contradict` events
  (each −0.10, clamped at 0.0 by the v11 ledger) stop a row from riding the
  passive UserPromptSubmit / PreCompact / SessionStart lanes, symmetrically
  for link-expansion neighbors; a once-contradicted neighbor (trust 0.9)
  still renders with its `[CONTESTED LINK]` marker. Floor-dropped rows
  count in the gate's existing `trust_failed` bucket, so a drained pool
  reports `below-bar` ("nothing trusted"). The gate covers every passive
  surface: the Hermes `prefetch` / `session_start` lanes, the MCP
  `session_start` twin, the `zmem-hermes-reflect` pre-call hook, and the
  UserPromptSubmit / PreCompact / SubagentStart hooks all route through the
  in-store gate (`--for-injection`), and `[PREVIOUSLY]` lineage rows carry
  the same `trust_score` metadata as query-matched rows.
- **memory** (issue #115): `compute_score` multiplies the composite by
  `trust_score` — identity at the schema default 1.0, so every
  uncontradicted row's ranking is byte-identical, while a contradicted row
  demotes proportionally on every surface that ranks (explicit recall and
  `search` still retrieve it; the gate only shapes the passive lane).
  Design decision recorded for E-5 (#124): `violated_count` feeds ranking
  only THROUGH `trust_score` (today via the one-time feedback drop; #124's
  automatic violations must apply trust deltas to the same column).
- **memory** (issue #115): `recall --explain` reports the trust
  contribution — `lane_floors` gains a `trust` entry (plus top-level
  `trust_floor`), and `found`/`below_limit` verdicts carry the row's
  applied multiplier in `detail.lanes.trust`; `--for-injection` envelopes
  add a `trust` value per `candidate_lanes` entry plus a store-side
  `budget_dropped` count (so hosts report the real token-budget drop
  instead of a client-side residual) — the eval re-derivation
  (`eval_gold._gate_passes`) models the floor and the no-silent-bypass
  invariant keeps holding. Result rows expose `trust_score`; expansion
  neighbors inherit it through the same projection (the v12 additive-key
  precedent).

## [0.23.0] - 2026-09-07

### Added
- **memory** (issue #113): per-lane relevance gate on the injection path.
  Every scored recall row carries measured per-lane relevance values
  (`_rel_lex`/`_rel_cos`/`_rel_ent`; a lane with no signal is absent and
  exempt), and the selective-inject gate requires a PRESENT lane to clear its
  own floor before a row may render. A silent inject whose rows passed the
  trust gate but failed these floors names the new closed-set reason
  `below-relevance` ("nothing relevant") — distinct from `below-bar`
  ("nothing trusted"). Env overrides `ZMEM_INJECT_FLOOR_LEX`,
  `ZMEM_INJECT_FLOOR_COS` and `ZMEM_INJECT_FLOOR_ENT` are documented with the
  calibrated starting values (0.30 / 0.50 / 0.50). `recall --explain` reports
  the per-lane numbers — `detail.lanes` on `found`/`below_limit` verdicts and
  the resolved `lane_floors` on the envelope — plus a new `link_expansion`
  verdict for targets/rows that enter context only via the 1-hop link walk.

### Changed
- **memory** (issue #113): the composite score's relevance term is now the
  MAX of the measured lanes — lexical coverage x rank-ratio (eligible when
  the row matches >= 2 distinct query terms or covers all of them), vec
  cosine, or entity fraction — instead of the saturated
  `|bm25|/(1+|bm25|)` back-solve, so a lexically-matched row keeps its
  cosine and the score carries rank information from every lane.

## [0.22.0] - 2026-09-06

### Changed
- **Lexical query hygiene (issue #112, Workstream C-1)**: the FTS MATCH is now
  built from a normalized term list — casefolded, deduped, edge punctuation
  stripped, closed-class English stop words dropped, tokens under 3 characters
  matched exactly instead of prefix-wildcard, term count capped at 24 (the ops
  token tail always survives) — and the MATCH is column-filtered to
  `{content tags}`, so namespace text alone can never make a row a candidate.
  Measured on the committed injection gold: false-injection rate 0.3 -> 0.1
  (the remaining control, `neg-pt-status`, is a genuine-term match owned by
  #113's relevance floor), precision@k 0.4707 -> 0.6032, mrr 0.965 -> 0.97,
  hit@k 1.0 unchanged. `recall --explain` now records the normalized shape in
  a `query_shape` field.

## [0.21.0] - 2026-09-06

### Added

- **memory** (issue #111): the injection-direction precision gold —
  `scripts/eval_inject_runner.py` + `eval/injection_gold.jsonl` +
  `eval/baseline-injection.json`. The harness drives the REAL `--for-injection`
  lane (same composition, selective-inject gate and token budget the hooks
  execute; MMR and link expansion at hook defaults) and scores the RENDERED
  fence set, not raw recall: precision@k, false-injection rate, empty-pool
  rate and hit@k, overall and per moment (user prompt, pre-tool operation
  tokens, subagent task text, pre-compaction). 100 labeled positives
  including the six #85 decision-point lessons, plus 10 negative controls
  (no-retrieval-need prompts); any local labeled JSONL can be scored
  ad hoc by passing `--gold`; the committed baseline records the known
  failure at HEAD — 3 of 10 negatives inject (false-injection rate 0.30).
  No-silent-bypass: the harness re-derives the gate/budget invariants from
  pure primitives and refuses (exit 2) if either is stubbed out
  (tests/test_eval_inject_runner.py). Record-only in CI with artifact
  upload; the ratchet later is one flag (`--fail-under-precision` /
  `--fail-under-false-injection` / `--compare-baseline`). Thresholds and
  ranking are untouched (measure first).

## [0.20.0] - 2026-09-06

Workstream B PR 2 of 4 from the proactive-memory epic (#100): the
false-injection counter and the decision-log split/rotation - the half of
#94 that PR #105 does not deliver (#129).

### Added

- **memory** (issue #129): `doctor --miss-rate` now prints BOTH gate
  directions together - the miss rate AND a false-injection rate (rate of
  injected decision lines never referenced by any later same-session
  operation, prompt, or captured failure). Conservative and auditable, no
  LLM judgment: a line counts as used when a later same-session reference
  contains one of its memory ids literally or shares >= 2 distinct
  `ops_tokens` tokens with the injected row's content (tune with the new
  `--miss-min-overlap`; per-moment rates reported for session start, user
  prompt, pre-tool, subagent, compaction, and a legacy bucket for pre-#129
  lines). The counter is read-only over the same snapshot the join uses.
- **memory** (issue #129): decision telemetry moves to its own file,
  `<data dir>/zmem-decisions.log` - cadence/maintenance output and
  `zmem-drift` lines stay in `zmem-bg.log`, so decision lines no longer
  interleave with maintenance output. Every decision line carries a new
  additive `moment=` field (the injection moment) after `sid=`.
- **memory** (issue #129): rotation replaces the destructive 256 KB
  truncate-to-empty cap on the decision log, `zmem-bg.log`, and the drift
  writer (`storelib/log_rotate.py`): N rotated segments (default 3, env
  `ZMEM_LOG_ROTATIONS`) with `# zmem-seq=` sequence markers. Crossing the
  cap (`ZMEM_BG_LOG_MAX_BYTES`, unchanged) now PRESERVES history in
  bounded segments instead of destroying it in one burst. `doctor
  --miss-rate` and the false-injection counter read rotated segments;
  legacy single-file deployments keep working (readers fall back to
  `zmem-bg.log` when no decisions log exists). `scripts/host_canary.py`
  grounds on the decisions log with the same legacy fallback.
- **memory** (issue #129 review hardening): the rotation, counter, canary,
  and doctor surfaces were hardened against an execution-verified
  independent review. Rotation now evicts the OLDEST segment (the first
  cut could destroy the newest rotated generation), never deletes before
  a failure can still lose history, aborts untouched when the directory
  listing fails, stamps each new segment with a monotonic `zmem-seq`
  generation, and is crash-safe on the stamp write. Rotation is actually
  reachable on every writer path (the helper import used to fail on the
  kill-switch and silent paths). The counter mines transcript user
  prompts as reference events, sees all deduped failures regardless of
  `--miss-limit`, and a counter crash renders as `counter DEGRADED` with
  a warn status instead of reading as a genuine zero; the host canary
  retries the legacy log after the drive before declaring
  hook-not-fired.

## [0.19.0] — 2026-09-06

Workstream A PR 4 of 5 from the proactive-memory epic (#100): namespace-guard
the MCP `supersede`/`invalidate` tombstone tools (#109, security), plus the
PR-review feedback round hardening.

- **Fix: scoped MCP tokens can no longer tombstone rows outside their
  namespace allow-list.** The two tombstone tools were the only mutating MCP
  tools that never called the scoped-token namespace guard (the v13 / #65
  gap), so a token scoped to `project:a` could destructively supersede or
  invalidate any row in `project:b` or `user:global` given its id — and ids
  are printed in every injected fence and add/update response. Both tools now
  read the target row's namespace, deny with the same stable
  `namespace_not_allowed` error shape every other scoped tool returns, and
  pin the verified namespace on the mutation.
- **New CLI flag: `supersede`/`invalidate` `--expected-namespace <ns>`.** The
  enforcement is atomic in the store, not a server-side read-then-write: the
  tombstone UPDATE is conditional on the target row's namespace matching
  (checked and applied inside the function's `BEGIN IMMEDIATE` transaction),
  and a mismatch refuses with exit 2, the stable
  `[zmem] namespace guard:` stderr line, and NOTHING written. The MCP server
  passes the scoped token's verified namespace through this flag, so even a
  concurrent rekey between the server's read and the mutation cannot land a
  cross-namespace tombstone. Omitting the flag keeps the historical
  unguarded behavior for local CLI operators; unscoped operator tokens are
  byte-for-byte unchanged (no extra read, no pin).
- **New CLI flag: `update --expected-old-namespace <ns>`** (feedback round).
  Update's OLD-row tombstone is the same class of destructive write; the MCP
  server now pins the verified target namespace on it too, so a scoped
  token's update cannot tombstone a row that drifted out of the allow-list
  in the read-to-write window (the explicit `--namespace` override branch is
  unchanged — rekeying a row into scope is the documented v13 operation).
  Store-level: the namespace guard fires before the liveness reveal (no
  cross-namespace oracle), and both guarded mutations carry a fail-closed
  rowcount backstop for a row that moved or was deleted mid-flight.
- **Feedback-round hardening (PR #143 review):** `--expected-namespace ""`
  (an explicitly supplied empty expectation) now fails closed instead of
  falling through to the unguarded path; a store-level namespace-guard
  refusal surfaced through the MCP server now returns the SAME structured
  `namespace_not_allowed` shape as the server-side guard (clients
  pattern-match one token, not prose); the scoped-token section of
  `skills/memory/SKILL.md` names the refusal line and the new flags.
- **Tests:** behavioral coverage in `tests/test_mcp_auth.py` (scoped denials
  on `project:other` and `user:global` rows with rows-stay-live assertions
  and token-leak/detail-text checks, own-namespace and `user:global`-scoped
  allow-cases, multi-namespace token case, scoped not-found shape,
  unscoped regression guard) and `tests/test_update_invalidate.py`
  (CLI-level guard: wrong/correct/empty expectations, blank-reason ordering,
  deterministic read-to-write race backstop tests, unguarded default).
  `tests/test_mcp_mutating_tools_guard.py` is a source-contract guardrail:
  every mutating `@mcp.tool()` handler must reference `_guard_namespace`,
  and all three tombstone-carrying handlers must keep their namespace pins —
  it fails on exactly the pre-fix tree.
- **Docs:** the scoped-token section of `skills/memory/SKILL.md` no longer
  states that `supersede`/`invalidate` are "deliberately NOT
  namespace-confined" — that exemption was the documented form of this bug.
- **Scope note for fleet operators:** the LOCAL Hermes plugin tools
  `zmem_supersede`/`zmem_invalidate` are intentionally still unguarded — that
  surface runs in-process with no auth layer at all (no tokens to scope);
  the issue #109 threat model is the network-exposed MCP server. Rate
  limiting and token rotation remain deliberately absent (#77 / E-6).

## [0.18.0] — 2026-09-05

Workstream A PR 3 of 5 from the proactive-memory epic (#100): attribute the
failing Codex SessionStart hook, add a per-host injection canary (#108).

- **Diagnosis (dated 2026-09-05, codex-cli 0.153.0).** The `hook:
  SessionStart Failed` line under `codex exec` belongs to the operator's
  unrelated `code-review-graph` hook in `~/.codex/hooks.json` (binary absent,
  POSIX-authored command), NOT to zmem — bisected by renaming that file away.
  The re-test the issue mandates then exposed the real zmem defect below.
- **Fix: the Codex manifest hooks path needs the `./` prefix.** codex-cli
  0.153.0 silently ignores a plugin's hooks whose manifest path lacks `./`
  (its own debug log: `ignoring hooks: path must start with ./ relative to
  plugin root`); the same zero-injection symptom was observed on 0.152.1
  (issue #108, 2026-09-02). Every `codex exec` run loaded zero zmem hooks,
  wrote zero bg-log lines, and injected nothing. `.codex-plugin/plugin.json` now declares
  `./hooks/hooks.codex.json` (the Claude manifest already complied; the ZCode
  manifest keeps the unprefixed form ZCode loads today). Pinned by
  `tests/test_codex_manifest_contract.py`; `tests/test_codex_adapter.js`
  updated alongside. After a refresh, re-grant hook trust once (interactive
  `/hooks` browser) — until then the canary correctly reports
  `hook-not-fired` on Codex.
- **`scripts/host_canary.py` — the per-host injection canary.**
  `--host claude|codex|zcode|hermes`; `--self-test` drives the real hook chain
  deterministically (no host binary), live mode runs a minimal non-interactive
  host session (absent binary → `verdict=skip`, exit 0). Seeds one
  recognizable row into an isolated scratch store — ambient
  `ZMEM_STORE`/`ZMEM_DATA`/plugin-data vars are stripped by exact name so the
  real store is never touched (`--probe-store-path` proves the resolution) —
  then asserts a fresh `zmem-hook status=... reason=...` decision line whose
  `ids=[...]` carries the seeded row, and prints the served-tree drift status
  from #107. Failure modes: `hook-not-fired` (exit 2), `no-row-id` (exit 3).
  Covered by `tests/test_host_canary.py`.
- **CI** runs the canary in `--self-test` mode for claude + codex on both
  matrix legs; **README** documents it as the post-install verification step
  and retires the stale "session-start lines carry no reason=" claim
  (verified 2026-09-05: they do, #89/#114-era).
- **doctor** now requires the Codex plugin surface (`.codex-plugin/plugin.json`
  + `hooks/hooks.codex.json`) in its `host-surfaces` check — the #108 recurrence
  sweep found the Codex surface was invisible to doctor exactly while codex-cli
  was silently ignoring its hooks.
- **Canary hardening (post-review sweep, same 0.18.0 release).** The canary's
  ids grounding is now field-scoped to `ids=[...]` — a row present only in the
  pre-gate `all=[...]` candidate list no longer false-passes; the launcher's
  host-detection vars (`ZMEM_HOST`, `PLUGIN_ROOT`, `PLUGIN_DATA`,
  `CLAUDE_PLUGIN_ROOT`, `ZCODE_PLUGIN_ROOT`) are stripped before the chosen
  host's var is set, so an ambient var cannot redirect the canary to the wrong
  host or plugin tree; the Codex lane verifies the manifest `./` contract
  before driving (new `codex-manifest-contract` failure slug, exit 2); a
  non-runnable `ZMEM_CANARY_HOST_BIN` (directory, non-executable) follows the
  skip contract instead of crashing; seed/launch spawn failures degrade to the
  documented exit codes (seed-failed / hook-not-fired) instead of tracebacks;
  live-mode host exit codes + a stderr tail are printed for attribution;
  `--probe-store-path` works without `--data-dir` and ends in the documented
  verdict line (`mode=probe`); fresh-line detection compares bytes, not
  characters; `scripts/` joined the release-manifest drift surface so
  served-tree drift can see the canary itself; doctor's required-surface
  failure names the 0.18.0 refresh; and negative-path tests now pin the doctor
  surface requirement (all four groups), ids grounding, seed spawn exceptions,
  leaked host-detect vars, directory overrides, and the manifest precheck.
- Full Codex SessionStart-lane parity (hook trust UX aside, Codex 0.153.0
  still marks zmem's SessionStart/Stop hooks Failed while their inner scripts
  succeed) remains tracked in #95 (D-3); hermes adapter-based delivery in
  #122 (D-7).

## [0.17.0] — 2026-09-04

Workstream A PR 2 of 5 from the proactive-memory epic (#100): the served code
is now identified by content hash, not by version string (#107).

- Every release ships `release-manifest.json` — a sha-256 hash per runtime
  surface file (`hooks/**`, `skills/memory/scripts/**`, `skills/**/SKILL.md`,
  `hermes-plugin/**`) plus an aggregate digest — committed at the repo root by
  `scripts/release_gate.py --emit-manifest` and attached to the GitHub Release;
  the Release workflow refuses to publish a release whose manifest does not
  describe its own tree (`--verify-manifest`).
- `doctor` gains the `served-drift` check: matched / drifted (warn, first 10
  differing paths + served vs release digests) / unknown (pre-0.17.0 tree with
  no manifest). Report-only — it never fails doctor or blocks a hook.
- On the first hook decision of a session, a drifted served tree appends one
  `zmem-drift served=<sha8> release=<sha8> files=<n>` line to `zmem-bg.log`
  (log-only, never in model context, at most once per session id) and shows
  the OPERATOR a `systemMessage` notice — including under `ZMEM_INJECT=0`.
  The `zmem-drift` prefix is invisible to the 0.14–0.16 miss-rate parser, and
  no store/schema surface changed: 0.13.1–0.16.0 clients keep working against
  the shared store until they refresh.
- README documents how to detect drift and force a per-host refresh.

## [0.16.0] — 2026-09-04

The Phase-2 popularity fix from the proactive-memory epic (#100): passive
recall can no longer write ranking popularity for rows that never reached the
model (#114), plus the miss-rate kill-switch discrimination the P2 onboarding
owns (#133).

### Added

- **memory** (issue #114, P2-3): new `--for-injection` flag on `recall` and
  `recent` — the passive INJECTION lane. The selective inject gate and the
  token budget now run INSIDE the single store subprocess (after MMR, rerank,
  entity cards, link expansion and unfold; before telemetry); the returned
  rows are exactly the rendered set; `surfaced_count` advances only for
  rendered QUERY-MATCHED rows (link neighbors render but never count; unfold
  is explicit-recall-only and never runs here); `retrieval_count` is never
  written on this lane. No second ack process (one store.py start ~1.5 s
  against a 15 s hook timeout, #121). Under the flag only, the `--json`
  envelope gains `reason` (the #87 closed set, or `injected`) and
  `candidate_ids` (pre-gate ids, captured after expansion — the bg-log
  `all=` pre-image), so plain-path output stays byte-identical.
  `recent_memory` also gains the `no_telemetry` seam for symmetry with
  `recall_memory`.
- **tests** (issue #114): new `tests/test_zero_write_passive.py` pins the
  #114 acceptance criteria (gate/budget-dropped rows untouched; rendered
  rows counted exactly once per decision; five pinned-clock recalls with
  stable scores; `--explain`/eval zero-write; the flag/telemetry truth
  table; link neighbors rendered but never counted).

### Changed

- **memory** (issue #114, P2-3): ranking popularity now reads
  `retrieval_count` only. Passive `--no-bump` surfaces are still RECORDED
  (`surfaced_count`/`last_surfaced`, issue #21 — promote/prune/consolidate
  consume them) but they no longer feed `compute_score`, so passive pulls
  cannot inflate their own ranking. Weights unchanged at
  relevance .55 / confidence .20 / recency .15 / popularity .10 — no
  redistribution; explicit reads are the honest interim popularity signal
  until #124 lands applied/violated counters. Gold delta (CI eval command,
  `scripts/eval_runner.py --gold eval/gold.jsonl`, before vs after):
  hit_at_k 1.0 → 1.0, mrr 0.947917 → 0.947917, as_of_accuracy 1.0 → 1.0,
  injection_omit_rate 1.0 → 1.0, per-item diffs none.
- **hooks** (issue #114): the recall body and the SessionStart Tier-2 lane
  pass `--for-injection` and stop gate/budget-ing locally — the store already
  did it, in the same process that writes the telemetry. The bg-log decision
  line format is unchanged for the recall-body writer; the session-start
  writer gains `reason=` (and logs silent pulls); `all=` is now pinned to the PRE-gate candidate
  set everywhere (the session-start writer previously logged the post-gate
  rows — aligned to the convention the #94/#105 miss-rate join matches
  against); session-start lines now carry `reason=` and are written whenever
  the pull produced an envelope — including budget-drop and empty-pool
  silences, which previously logged nothing on this surface.
- **doctor** (issue #133): `--miss-rate` classifies `reason=disabled`
  bg-log lines (the ZMEM_INJECT=0 kill-switch marker) into a distinct
  `counts.disabled` bucket, excluded from the numerator AND denominator with
  a caveat — a disabled window now reads as "switch off", not 100% miss.
- **memory** (review round on this PR): `--explain --for-injection` is
  rejected loudly instead of silently ignoring the flag; the cross-encoder
  rerank gate treats the injection lane as passive (a passive surface can
  never reach the scorer); the hook body prints a stderr diagnostic when the
  store subprocess fails (mixed-version deployments are diagnosable, still
  fail-closed); `doctor --miss-rate` disabled-window attribution is
  session-correlated like injected attribution, and the gate/budget
  select_inject_filter normalizes NaN/inf confidence.
- **tests** (issue #133): near-miss whitespace pins (`"0 "`/`" 0"`, plus
  enabled near-misses) for the two kill-switch sites that only had
  literal-"0" coverage (the Hermes reflect hook and MCP `session_start`),
  behaviorally where the optional deps exist and via an always-running
  source pin otherwise. New `tests/test_zero_write_passive.py` pins the
  #114 acceptance criteria (gate/budget-dropped rows untouched; rendered
  rows counted exactly once per decision; five pinned-clock recalls with
  stable scores; `--explain`/eval zero-write; the flag/telemetry truth
  table).

### Compatibility

- Schema unchanged at v13 — `surfaced_count`/`last_surfaced` columns are
  retained, nothing dropped; older released clients keep working against
  the shared store until they pull this version.

## [0.15.0] — 2026-09-03

Two P0 safety mechanisms from the proactive-memory epic (#100): the release
gate that makes the 0.13.1 eight-merge stall structurally impossible to
repeat (#106), and the passive-injection kill switch + documented rollback
that Phase-2 ranking changes on live stores require (#110).

### Added
- **Release drift gate (issue #106, P0-1 durable half)**: a new
  `--check-unreleased-drift` mode in `scripts/release_gate.py`, wired into
  `.github/workflows/ci.yml` for pushes to main only — a merge that leaves
  content under `## [Unreleased]` while its HEAD carries no version bump now
  FAILS the build (the exact history that left PRs #86–#104 unserved at
  static 0.13.1 while every installed cache stayed behind). Escape:
  `[skip release]` in the merge subject (chosen over a path-filter
  allowlist — explicit operator choice, works at any checkout depth; ci.yml
  checkout gains `fetch-depth: 2` for the HEAD~1 bump comparison, and
  release.yml is untouched). The default gate mode's behavior and stdout are
  byte-identical to before; new tests cover the drift parser, a synthetic
  repo reproducing the #106 history, and the ci.yml wiring.
- **Passive-injection kill switch (issue #110, P0-5)**:
  `ZMEM_INJECT=0` silences every passive recall-injection surface at once —
  the shared recall body (all modes), the SessionStart hook (Tier 2 AND
  Tier 0 — it emits its empty `{}` envelope), the Hermes provider
  (`prefetch`, the `zmem_session_start` tool twin, and the system-prompt
  `core.md` block), the Hermes reflect hook's delivery paths, and MCP
  `session_start`. Each silenced surface emits its empty envelope and logs
  `status=silent reason=disabled` (a NEW `INJECT_REASON_DISABLED` constant,
  deliberately kept OUT of `INJECT_SILENT_REASONS` so classifier semantics
  are untouched). Only the literal `0` disables — the
  `ZMEM_QUERY_CONTEXT` convention. Capture paths (correction capture,
  failure capture, ops ring, convention counters, session-cadence
  maintenance) never consult the switch, and the capture-side prompt hooks
  (Stop/SubagentStop reflect, convention nudges, capture prompts) stay
  active by design — they prompt capture, they do not inject recalled
  memory; the Hermes reflect hook is the documented divergence (a #110-
  named gated surface whose delivery carries recalled query-context).
  Parked pre-tool fences and armed nudge markers survive the switch and
  deliver on the first enabled run. MCP / Hermes `session_start` keep their
  exact 9-key envelope shape with `reason=disabled`, `context=""`.
- **doctor `inject-switch` line (issue #110)**: reports whether passive
  injection is disabled (WARN) so a confused operator sees the cause
  immediately.
- **README "Disabling passive injection & rolling a host back" (issue
  #110)**: what the switch silences, what keeps running, per-host rollback
  (Claude Code / ZCode version-pinned cache dirs + `installed_plugins.json`;
  Codex checkout-at-a-tag), and rollback/refresh verification via the
  `zmem-bg.log` `reason=` discriminator (the #106 field proof; the automated
  per-host canary stays with #108).

### Compatibility
- No store schema change (`SUPPORTED_SCHEMA_VERSION` stays 13): older
  installed clients are unaffected. The new `reason=disabled` bg-log lines
  are append-only text whose `reason=` value existing parsers (e.g. the
  miss-rate join) already treat as free-form.

## [0.14.0] — 2026-09-03

This release moves the accumulated `[Unreleased]` train downstream: the
Hermes-first plugin surface and remote prefetch (#102/#71), the pre-tool
inject + subagent task-text recall + Hermes `pre_llm_call` delivery (#92),
the ops-ring query-context lane it depends on, and the miss-rate measurement
(#94). The installed plugin caches pick all of it up on the next pull.

### Added
- **Miss-rate measurement (issue #94, P0-1)**: the number the proactive-memory
  epic gates on — "a failure occurred, a matching memory existed, nothing
  surfaced" — is now measurable. Two parts: (1) every `zmem-bg.log` decision
  line (both writers — the shared hook body and the session-start hook) ends
  with `sid=<sanitized session id>` (`[^A-Za-z0-9._-]` → `_`, cap 128,
  `sid=unknown` when the host sent none), so a mined failure can be bound to
  the injection decisions of its own session; (2) `doctor --miss-rate
  --store <snapshot>` joins mined tool failures (ZCode episodic db — with
  the failed command recovered from the db's `part` table — and/or
  transcript JSONL globs) against a read-only snapshot of the store
  (telemetry-disabled recall, `link_hops=0`) and the bg log's injected
  lines, classifying missed / surfaced (sid) / surfaced (legacy) /
  capture-gap / no-query with first-class coverage metrics
  (`query_source`, `sid_coverage_pct`, `no_query_pct`). New `doctor
  --store` flag repoints the whole report at a snapshot store. The join
  REQUIRES an explicit `--store` (an ambient ZMEM_STORE/ZMEM_DATA can
  never point it at the live store) and refuses the host-default store
  even when given explicitly; the snapshot recipe covers `store.sqlite`
  plus any `-wal`/`-shm`, `zmem-bg.log`, and the `ops/` ring dir. It
  never writes (mode=ro
  everywhere; CLI `--no-bump` alone still bumps, the join disables
  telemetry entirely), and never creates or migrates a store. No schema
  bump; no ranking or floor changes — this measures, it does not tune.
- **Hermes remote passive prefetch** (issue #71 A): with `ZMEM_MCP_URL` (+ token)
  set on a remote Hermes box, the `pre_llm_call` reflect hook runs the new
  `hermes-plugin/server/mcp_client.py` subprocess and fetches the MCP server's
  `session_start` tool — the passive `--no-bump`, fenced, token-budgeted
  prefetch — so a fleet Hermes with Hindsight still enabled gets zmem context
  before each turn. No second protocol (same MCP surface); fail-open on a
  missing `mcp` lib, bad token, refused connection, or timeout
  (`ZMEM_MCP_TIMEOUT`, default 8s). README's "planned v2" stub is retired.
- **Hermes correction-capture parity** (issue #71 D): the reflect hook now
  classifies the user turn with the same `corrections.detect_patterns` rules
  the Claude/ZCode/Codex capture hook uses and appends to the same
  schema-versioned sidecar queue (`host: "hermes"`); closeout remains the sole
  store write authority. `<5`-char bail, fail-open, per-session dedup;
  `ZMEM_HERMES_CORRECTIONS=0` kill switch.
- **Hermes plugin manifest + doctor check** (issue #71 B): `plugin.yaml` is a
  real memory-provider manifest (hooks = the MemoryProvider ABC hooks the
  provider implements); doctor grows the `hermes-plugin` surface check
  (manifest parity, register() entry point, hook scripts, guarded MCP-server
  importability, remote-mode token/mcp requirements).
- **Automatic near-miss namespace rekey** (issue #71 C): every store-opening
  command rekeys rows stranded under a global near-miss namespace to
  `user:global` (silent on healthy stores; `ZMEM_AUTO_REKEY=0` or
  `--no-auto-rekey` opts out). MCP `add` honors the opt-in
  `ZMEM_MCP_DEFAULT_NS` configured default. Namespace contract documented
  (`user:global` fleet facts; `project:<canonical-git-remote>` projects).
- **Capture-mode provenance allowlist** (issue #71 F): `auto` no longer
  refuses `db:`/`hindsight:`/`session:`/`zmem-queue:`/`file:<relative>`
  source_refs for hash-like shapes; credential shapes still refuse (PEM,
  key=value, `gh*_`/AKIA), `file:` absolute remainders refuse, content
  scanning unchanged, and a structured `source_ref_allowlisted` warning is
  surfaced.
- **Consolidation polarity refinement** (issue #71 G): mixed negation
  polarity no longer auto-parks a CONSOLIDATE cluster — pairs classified as
  same-predicate RESTATEMENTS merge (the field report's preference-vs-lesson
  and restated-constraint false positives), true contradictions
  ("is live" / "is not live") still park, and divergent pairs (historical vs
  current facts, different subjects) park conservatively. The WRITE-time
  guard (`dedup_polarity_conflict`) intentionally KEEPS the #61 contract —
  any polarity flip stays a conflict (own row + `contradicts` link), which
  the eval corpus's discrimination pairs depend on; only the consolidate
  cluster decision is refined. PR-review hardening (PRR-009): the
  negation-target discriminator runs in EVERY band — an always/never flip
  over ≥6 shared predicate tokens parks (never silently merges); the
  documented trade is that positive restatements of a negated rule whose
  shared verb sits right after the negator park too (pre-refinement
  behavior) instead of merging.
- **doctor second-stores check + `promote-store`** (issue #71 E): doctor
  FAILS when a leftover second store (`~/.zcode/memory`, legacy plugin dirs)
  holds live rows missing from the canonical store; `promote-store --from`
  merges one in (source ids preserved — idempotent; newer source schemas
  refused). PR-review round: the merge also carries v11 associative links
  and v13 episode containers/memberships (column-intersected, INSERT OR
  IGNORE), preserves merged_from/trust_score/applied_count/violated_count
  from v11+ sources, runs under the writer lease, and exits non-zero when
  any row is malformed or fails to apply.
- **mine-history Codex + Hermes adapters** (issue #71 I): `--source codex`
  parses a curated Codex MEMORY.md (User preferences / Reusable knowledge /
  Failures and how to do differently; `raw_memories.md` refused outright) and
  `--source hermes` mines Hermes session JSONL user turns — review-queue
  candidates only, dedup-key idempotent, never auto-writes.
- **#93 follow-up sweep** (A1/A2/A3/B3–B8/C4): eval-runner env leaks
  restored/stripped; ONNX fixture test skips loudly with versions; backup
  sweep re-stats before unlink (TOCTOU); recall-body dir-less `ZMEM_STORE`
  guard + honest bullet-7 docstring; secret-shape false-positive cost and
  eval `ZMEM_QUERY_CONTEXT` neutrality documented.

### Fixed
- **Miss-rate report hardening** (post-review sweep on #94): the transcript
  failure miner reads BOTH `session_id` and `sessionId` record keys (the
  dominant real Claude Code shape is camelCase-only — sid attribution was
  dead on that lane) and classifies exactly like `store.py failures`
  (sibling `toolUseResult` "Error…" strings count; user rejections stay
  excluded). `--miss-window-before/after` reject negative values (an
  inverted window silently classified everything missed), `--miss-limit`
  rejects values below 1, a present-but-unreadable episodic db is a loud
  caveat + warn (never a silent zero), a failed store recall is excluded
  with a caveat (never counted as capture-gap), an all-capture-gap run
  says its denominator is null, the refusal guard now also catches
  hard-link aliases of the host-default store, and writer A falls back to
  the session env chain when the event JSON omits `session_id` (both
  decision-line writers attribute to the same session on every path).
- **Test isolation (#93 A1 residue)**: `tests/test_inject_silent_reason.py`
  and `tests/test_pretool_inject.py` now strip `ZMEM_EMBED_PROFILE` /
  `ZMEM_TEST_NOW` / `ZMEM_AUTO_REKEY` from child envs like
  `tests/test_ops_tokens.py` already did — a single-process multi-file
  runner (pytest) can no longer inherit the eval runner's fake embedder or
  pinned clock across files.
- **Consolidate commit race**: the per-cluster COMMIT now uses the shared
  busy_retry-backed `_commit` like every writer path (issue #55 §7 follow-up;
  rollback stays the atomic backstop).
- **MCP server docstring** listed 5 tools; now lists all nine.
- **Stale Codex host-capability claims retired** (issue #90 closure):
  upstream Codex shipped a full hooks system — `PreToolUse` accepts
  `hookSpecificOutput.additionalContext` (model-visible, non-blocking;
  openai/codex#19385 was resolved by openai/codex#20692) and
  `PreCompact`/`SubagentStart` exist (Codex hooks reference:
  https://learn.chatgpt.com/docs/hooks). SKILL.md's inject-parity section,
  the pretool wrapper's header comment, and the registration test's
  rationale no longer claim the host rejects pre-tool context. No
  registration change: Codex stays unregistered until #95 wires it
  (verification-first, behind the miss-rate baseline #94).

### Added (earlier in this train)
- **Pre-tool inject** (issue #90, #85 direction C — host-probed): new
  `hooks/zmem-pretool-recall.sh` + shared-body `pretool` mode derive the
  recall query from the TOOL INPUT itself (the command/file path about to
  run — the only moment that sees `git stash pop` before it executes).
  Registered on ZCode and Claude (`PreToolUse`, matcher
  `Edit|Write|MultiEdit|NotebookEdit|Bash`); never denies; fully silent when
  nothing qualified. Claude additionally parks the fence in a pending
  sidecar the next UserPromptSubmit run must deliver — the sidecar covers
  older hosts that ignore pre-tool `additionalContext` (documented and
  supported since Claude Code 2.1.9, where it lands alongside the tool
  result; pausing is permission-decision-driven only — worst case one
  duplicate, never a lost delivery). Codex stays unregistered (at ship
  time upstream rejected `hookSpecificOutput.additionalContext`,
  openai/codex#19385 — since superseded: upstream shipped a full hooks
  system and the wiring is tracked in #95).
- **SubagentStart task-text recall** (issue #90, #85 direction D): the
  shared body's new `subagent` mode prefers the delegated task text
  (prompt/task/description) over the query-less recent pull when the host
  event carries it; falls back otherwise. ZCode has no SubagentStart /
  PreCompact events (exactly seven supported events — a host-implemented
  gap, not a probe artifact that could expire; not inert registrations).
- **Hermes `pre_llm_call` operation-context delivery** (issue #90, #85 C):
  the reflect hook delivers ring-tail recall as context when the session's
  query-context ring grew since the last delivery (at-most-once per ring
  timestamp; `ZMEM_QUERY_CONTEXT=0` kill switch). Hermes has no pre-tool
  event, so this lands after the producing call — stated.
- **Decision-point checkpoint skill contract** (issue #90, #85 direction E):
  the memory and closeout skills REQUIRE an explicit `recall --query` before
  stash-consume / `git reset --soft` / push / cited-file edits, with a hit
  treated as blocking review; pinned by doc-drift-style tests. No
  `store.py checkpoint` subcommand.
- **Query context: prior-turn operation tokens on the passive inject query**
  (issue #88, #85 direction 2): the PostToolUse hooks record each
  Edit/Write/Bash event to a byte-capped per-session ring
  (`<data>/ops/<session>.log`, trimmed to the newest 64 lines past 64 KB)
  storing only tool name + allowlisted tokens (git subcommand chains,
  test-runner verbs, edited-path basenames — never raw commands; bare-word
  argument values and secret-shaped tokens are dropped); the
  UserPromptSubmit body and the Hermes `prefetch` compose
  that ring into the query with the ops slice reserved INSIDE the 500-char
  cap. `ZMEM_QUERY_CONTEXT=0` kill switch (stops collection AND
  composition); `store.py sweep` collects stale rings; decision-point gold bucket
  (fixture rowids 65–70) asserts the #85-shaped prompts retrieve the
  hazard lessons WITH ops context and miss without it.
- **Ops-lane dir resolution tail parity** (issue #88 follow-up): the hook
  body's single resolver now walks the ring writer's four explicit-env cases
  in the same order (`ZMEM_STORE > ZMEM_DATA > CLAUDE_PLUGIN_DATA >
  ZCODE_PLUGIN_DATA` before the `~/.zmem` fallback), and `expanduser`
  applies on EVERY side of the lane — host.py expanded all four
  explicit-env values all along, the shared bash helper
  (`hooks/lib/zmem-tilde-expand.sh`, sourced by both writer hooks) routes
  any tilde-resolved data dir through `expanduser`, and the reader does the
  same — so a tilde-valued var resolves identically everywhere instead of
  splitting writer from reader. The `zmem-bg.log` write goes through that
  resolver — a non-launcher environment that only sets a plugin-data var no
  longer silently no-ops the ops lane (the log co-locates with the ring it
  describes). The session-start hook's own resolution (core.md, markers,
  its bg-log writers) follows the same chain, so every diagnostic and
  Tier-0 artifact co-locates in those environments as well. Launcher
  deployments are unaffected (the launcher always exports `ZMEM_DATA`).
  Test suites strip the plugin-data vars like `test_sweep` and pin the
  plugin-data precedence both directions; the decision-point eval hit-rank
  pin tightened to the issue's rank 1–2 bar.

- **`recall --explain`** (issue #82): read-only retrieval debugger with
  `--target` (id/prefix/fragment) and a machine-readable `--json` envelope;
  zero writes, closed `EXPLAIN_REASONS` set, fail-open on tracer errors.
- **Change-intent lineage unfold** (issue #82): explicit recall on
  change-intent queries appends budgeted `[PREVIOUSLY]` `update_of`
  predecessors (`ZMEM_UNFOLD_TOP_K`/`_MAX_HOPS`/`_BUDGET`, `--no-unfold`
  opt-out). Hooks, `--no-bump`, and search-shaped surfaces never unfold;
  extras are never popularity-bumped.
- **`scripts/eval_self_corpus.py`** (issue #82): self-corpus recall probe —
  `--store` required, host-default store refused with a backup remediation,
  fully passive.
- **`docs/CLAIMS-AUDIT.md`** (issue #82): every public README claim mapped to
  a path + symbol, a committed eval artifact, or an explicit aspirational row;
  the "hooks never write the store" wording is qualified to the accurate
  "hooks never `add` rows" claim.
- Four high-precision prompt-injection patterns (role hijack, concealment,
  instruction-override paraphrases, store-mutation imperatives) — picked up at
  emit time by every existing store, no migration.

### Fixed
- **Hook/Hermes silent inject no longer blames the bar when the pool was
  empty** (issue #85, direction 1 per #87): the UserPromptSubmit / PreCompact /
  SubagentStart hook body, the Hermes `session_start` tool, and its MCP twin
  now name WHICH gate fired. The hook body's retrieved-empty one-liner is
  `no durable memories retrieved for this prompt.`; the Hermes/MCP session
  variant is `no durable memories retrieved for this session.` (both cover
  empty pool / passive-filter omit); gate rejection keeps the byte-identical
  `no durable memories met the inject bar.`; a token-budget wipe says so in
  its own words. `zmem-bg.log` lines carry `reason=` (closed
  `INJECT_SILENT_REASONS` set in schema_meta) and `omitted=N` when the
  passive injection-risk filter dropped rows. No ranking, floor, budget, or
  omit membership change; no schema change.

### Tests
- `tests/test_explain_recall.py`: every explain reason, zero-write and
  fail-open contracts, source-scan ratchets.
- `tests/test_chain_unfold.py`: change-intent regex positive/negative bar,
  explicit-only unfold, budget/hop caps, telemetry exclusion, namespace
  isolation.
- `tests/test_eval_self_corpus.py`: refusals (missing/`--store`, home path,
  nonexistent path) and byte-passivity.
- Eval honesty: `retraction`/`polarity`/`change-intent` gold buckets with
  `explicit`-flag items (fixture rowids 51-64; ids 1-50 frozen), passivity
  proof for the explicit eval seam, bucket/coverage assertions updated.
- Surface/characterization/doc-drift guards for the new flags, the qualified
  hooks-write wording, and the frozen `KNOWN_SUBCMDS` list.

## [0.13.1] — 2026-08-28

### Added
- **Schema forward-compat window** (issue #65 follow-up): an older client no
  longer hard-refuses a store whose schema is newer but ADDITIVE-ONLY.
  `schema_meta.FORWARD_COMPAT_SCHEMA_VERSION` (default: same as
  `SUPPORTED_SCHEMA_VERSION`) defines the ceiling; between the two the client
  proceeds for memory read/write with a one-time stderr NOTICE (newer-only
  features unavailable). Above the ceiling it still refuses, now with an
  actionable message, and `ZMEM_ALLOW_NEWER_SCHEMA=1` overrides at the
  operator's own risk. Motivation: a shared store that migrated ahead of some
  installed clients must not brick those clients' memory writes until they
  update. Pinned by `tests/test_schema_forward_compat.py` (includes the
  older-client-stores-on-newer-store scenario); the fail-closed
  newer-version contract is unchanged by default in 0.13.1
  (`test_store_hardening.py`).

## [0.13.0] — 2026-08-27

This release folds in the previously-Unreleased work from issues #63 and #64
(below) alongside issue #65.

### Added
- **Schema v12 — Voyager usage-feedback counters** (issue #64):
  `memory.applied_count` / `memory.violated_count` (INTEGER NOT NULL
  DEFAULT 0). Written ONLY by the new explicit `feedback` CLI — hooks,
  `--no-bump` recall, PreCompact, and Hermes prefetch never advance them
  (source-scan ratcheted). Round-tripped by export/ingest (absent → 0 on
  pre-v12 files; malformed values refused fail-closed), included in
  `get --json`/recall output, and probed by a new doctor `voyager-counters`
  check

- **`feedback` CLI + enforce promote ladder** (issue #64, 9.4):
  `store.py feedback --id <uuid> --applied|--violated` (both flags refused
  exit-2; missing/tombstoned id exit-1). Ladder enforced in `promote`:
  eligible ⇔ `applied_count >= 3` AND `violated_count == 0` (replaces the
  retrieval/surfaced usage floor — passive exposure is no longer an
  eligibility input); a violated_count crossing to 2 applies a ONE-TIME
  −0.15 `trust_score` drop (`TRUST_VIOLATION_FLOOR_DROP`, clamped at 0;
  `signal` never auto-changed; never re-applied by ingest). `promote` with
  no eligible rows stays a clear no-op

- **Offline eval harness** (issue #64, 9.1/9.2/9.5): `scripts/eval_runner.py`
  (the canonical command CI runs) over `eval/gold.jsonl` — 30 items across
  six buckets (as-of updates, injection omission, entity aliases, namespace
  isolation, contested guidance, ordinary FTS) naming ids minted by the new
  deterministic 50-row fixture builder `tests/fixtures/eval_store.py`.
  Reports hit@k / MRR / as-of accuracy / injection-omit rate as JSON;
  `--store` REQUIRED (never touches the operator home store); auto-builds
  the corpus at the given path; model-absent by construction (fake embedder,
  pinned `ZMEM_TEST_NOW`); exit 0 regardless of scores, optional
  `--fail-under` off in CI. New CI steps run it and upload the JSON report
  as a workflow artifact (`if-no-files-found: warn`, score never gates)

- **Public-corpus eval adapters** (issue #64, 9.3): `scripts/eval_adapters.py`
  converts on-disk LongMemEval/LoCoMo-shaped corpora into gold JSONL;
  a missing corpus prints `skipped: ...` and exits 0 (CI downloads nothing);
  synthetic 3-row toy fixtures under `tests/fixtures/adapters/` prove the
  converters with no copyrighted text

- **`tune-weights --dry-run`** (issue #64, 9.6): evaluates the shipped
  W_BM25/W_CONFIDENCE/W_RECENCY/W_POPULARITY against a gold set, hill-climbs
  a deterministic candidate set (candidates passed through compute_score's
  new internal `weights` parameter — module globals never mutated), and
  prints suggested weights summing to 1.0. Writes nothing; no `--apply`
  exists — applying is a documented manual edit (SKILL.md §tune-weights)

### Tests
- New standalone suites: `tests/test_feedback_promote.py`,
  `tests/test_eval_runner.py`, `tests/test_tune_weights.py`
- Updated: characterization (KNOWN_SUBCMDS + re-recorded data hashes for the
  new counter fields), `test_jsonl_sync.py` (counter round-trip/legacy/
  malformed), `test_doc_drift.py` (feedback/eval/tune-weights doc needles),
  `test_promote.py` (ladder-based eligibility seeding),
  `test_storelib_exports.py` (v12 exports)

- **Embedding profiles registry** — `embed_profiles.py`: shipped `minilm`
  (Xenova/all-MiniLM-L6-v2 ONNX, 384-d, checksum-pinned) and test-only `fake`
  (deterministic 16-d placeholder vectors hashed from the content_norm form;
  doctor warns loudly on any non-temporary store using it) selected via
  `ZMEM_EMBED_PROFILE`; unknown profiles refuse exit-2 (issue #63, 8.2/8.5)

- **`reembed --all`** — full store rebuild under a selected profile with
  single-transaction dim conversion (crash-safe, idempotent, dry-run,
  batch-paced stderr progress, telemetry/content untouched); flagless
  backfill keeps its byte-identical legacy contract (issue #63, 8.3)

- **Doctor `embeddings_health` + checksum note** — profile/dim vs store match,
  rows with/without embeddings, shipped-profile inventory, deep checksum
  verification with the Xenova-ONNX-vs-PyTorch note, fake-on-real-store and
  zero-embedded-with-hybrid warnings, dedicated checksum-mismatch
  recommendation (issue #63, 8.1/8.4)

- **Optional cross-encoder rerank** — `ZMEM_CROSS_ENCODER=1` +
  `ZMEM_CROSS_ENCODER_MODEL=<local .onnx>`; post-MMR rerank on explicit CLI
  `recall` only, structurally unreachable from hooks/PreCompact/recent/
  search aliases/--no-bump, silent degrade on missing model, injectable
  test scorer via `storelib.cross_encoder.set_scorer` (issue #63, 8.6)

### Tests
- New standalone suites: `tests/test_embed_profiles.py`,
  `tests/test_embedder_checksum.py`, `tests/test_reembed.py`,
  `tests/test_cross_encoder.py`; extended `tests/test_doctor.py`

**Issue #65 — host and MCP completeness**

Added:
- **Schema v13 — episode storage** (issue #65, 10.7): `episode(id, namespace,
  started_at, ended_at, summary_memory_id, token_count)` +
  `episode_memory(episode_id, memory_id, added_at)` containers. Purely
  ADDITIVE migration (two CREATE TABLE IF NOT EXISTS; no `memory` column
  changes). New CLI: `episode-open` / `episode-add` / `episode-close
  [--summary]` / `episode-list [--json]`; `get --json` carries `episodes`
  linkage; doctor `episode-tables` check reports counts; export/ingest
  round-trip episodes via a `kind` discriminator (memory rows gain
  `"kind": "memory"`; legacy kind-less files still ingest). `episode` is NOT
  an ALLOWED_TYPES member — it is a container, not a memory type. Members
  must be LIVE at attach; memberships are append-only; close is refused on a
  closed episode; `token_count` sums the shared `row_token_cost` over LIVE
  members at close

- **MCP + Hermes session tools** (issue #65, 10.5 — D4 contract):
  `session_start` (passive prefetch: `--no-bump` so `retrieval_count` never
  advances, injection-risk/`untrusted_web` rows omitted, Phase 3 fence +
  0.5 recent floor, token-budget honored) and `session_end` (default is a
  NO-WRITE ack; an optional note writes exactly one row via the standard add
  path with capture-mode auto) on BOTH surfaces (`session_start`/
  `session_end` MCP tools, `zmem_session_start`/`zmem_session_end` Hermes
  tools)

- **Scoped MCP tokens** (issue #65, 10.2): `ZMEM_MCP_TOKEN_FILE` accepts a
  JSON object `{"token", "namespaces": [...]}`; requests outside the
  allow-list fail closed with the stable `namespace_not_allowed` error;
  namespace-less reads are denied for scoped tokens; the implicit
  user:global union is suppressed unless `user:global` is in the list. The
  unscoped operator token (env var or bare file) remains full-access —
  pre-v13 behavior unchanged. Malformed JSON / empty or invalid namespace
  lists / near-miss `global` scopes are hard exit-2 config errors. New
  doctor `mcp-token` check warns `unscoped_token: true` on operator tokens
  and never reports the token value (issue #65, 10.10)

- **Token budget** (issue #65, 10.9): `ZMEM_INJECT_TOKEN_BUDGET` (default
  1500, 4-chars/token heuristic). Hooks (UserPromptSubmit, PreCompact,
  SubagentStart, SessionStart Tier 2) and both session_start tools stop
  adding bullets at the budget; `decision`/`constraint` rows are never
  dropped; lowest-score `signal=none` rows drop first. The hook bg-log line
  gains `tokens=<used>/<budget>`. Read `--json` envelopes report
  `tokens_used`/`tokens_budget` (`storelib/inject.py` is the single
  implementation)

- **Read envelope + structured write warnings** (issue #65, 10.8):
  `recall`/`recent`/`search --json` emit `{"results", "count", "omitted",
  "injection_risk", "tokens_used", "tokens_budget"}` so hosts stop guessing
  from stderr (`search` gains `--json`); `add`/`update` gain `--json`
  printing `{"id", "result", "warnings"}` with structured
  `{"type": "redacted", "count": N}` entries; MCP add/update and Hermes
  add/update surface the structured warnings (Hermes previously dropped
  them). One redaction helper (`storelib.write.redact_text`) serves CLI,
  MCP, Hermes, mine-history, organize, and episode summary writes; a
  redaction failure in auto mode refuses the write (fail-closed)

- **Surface parity** (issues #65 10.1/10.3/10.4, closes #38 I1/I4/I5): MCP
  `add` validates namespace shape fail-fast (CLI-identical rules); MCP
  `update` + Hermes `zmem_update` gain the `namespace` override (parity
  with `update --namespace`; guarded by the token scope); Hermes
  `zmem_search` pins `--link-hops 0` (the CLI search contract) and unwraps
  the read envelope; Hermes `prefetch` unwraps the envelope

- **Closeout redaction feedback** (issue #65, 10.6): the closeout skill
  requires one count-based operator line after a redaction —
  `zmem: redacted <N> secret-like value(s) from the captured memory (value
  not shown).` — derived from the warning count, never the value

Tests (issue #65): new standalone suites `tests/test_mcp_auth.py`,
`tests/test_session_tools.py`, `tests/test_redaction.py`,
`tests/test_episodes.py`, `tests/test_token_budget.py`; extended
`tests/test_mcp_server.py`, `tests/test_doctor.py`.

## [0.12.0] — 2026-08-26

### Added

- **Sleep-time organize + SessionStart wiring** (issue #62, schema-stable — no
  migration, older clients keep working):
  - New `organize` subcommand — the session-cadence job that replaces the
    `consolidate` call at SessionStart (the `consolidate` CLI remains for
    manual runs; the Hermes session-end hook dispatches organize too, so all
    three surfaces run the same maintenance act). Bounds an episode to the
    most recent live non-summary rows
    (`ZMEM_ORGANIZE_EPISODE_BOUND`, default 256), backfills missing
    entity links and `memory_link` edges on working rows, runs consolidate's
    EXACT cluster/absorb/contested machinery on that episode (sharing one
    gate implementation, the `last_consolidation` cadence meta keys, and the
    single-flight lock — organize and consolidate are two entry points to one
    maintenance act, so on a given store at most one maintenance run happens
    per cadence window), then adds sleep-time deliverables: deterministic
    keeper compression (`ZMEM_KEEPER_COMPRESS_CHARS`, default 4000) applied
    BEFORE topic identity is keyed, then a topic hierarchy over the
    post-compression live rows via the shared neighbor predicate and
    hierarchical extractive summaries (real `summary,topic` rows, confidence
    0.5, member ids in `merged_from`, identified structurally by
    `source_ref` + `merged_from` — never the mutable tags column — with an
    idempotent Phase-4 update and stale-overlap supersession), an optional
    idle gate (`ZMEM_ORGANIZE_IDLE_HOURS`, default 0) and unrecalled prune
    pass-through (`--prune`). LLM-free by default;
    `--dry-run`/`--json` report per-step would-be counts and `--dry-run`
    writes nothing.
  - Optional LOCAL NLI judge (`ZMEM_NLI_CMD`, issue #62 7.5): when set,
    consolidate's mixed-polarity contested clusters consult it before
    parking — only an `entailment` verdict on every polarity-flagged pair
    (any two members whose negation polarity differs) un-parks; any other
    verdict or failure parks (never auto-merges; a judge failure is a
    distinguishable stderr diagnostic, and on Windows backslash paths in the
    template are normalized before parsing). Unset = byte-identical
    behavior.
  - Unrecalled-prune extension (issue #62 7.6): `consolidate --prune` — and
    therefore `organize --prune` — may additionally qualify a live row whose
    `last_surfaced` is older than `ZMEM_UNRECALLED_DAYS` (default 30);
    `signal != none` is never pruned.
  - The replaced inline consolidate neighbor loop is now the shared
    `_gather_neighbors` predicate used by BOTH the consolidate seed loop and
    the organize related-graph — one decision, two call sites, behavior
    identical (all pre-existing consolidate tests pass unchanged).

## [0.11.0] — 2026-08-25

### Added

- **Schema v11 — associative links (A-MEM lite) + trust_score** (issue #61,
  all six mandatory tasks, no stubs):
  - New `memory_link(src_id, dst_id, relation, score, created_at,
    UNIQUE(src_id, dst_id, relation))` edge table with a relation CHECK over
    `related|supports|contradicts|updates|extends|derives` (directed, no
    self-links) and `memory.trust_score REAL NOT NULL DEFAULT 1.0`. Lossless
    v10→v11 migration (migrated rows read trust 1.0; existing `merged_from`
    values normalized in place). New `storelib/links.py` owns the surface.
  - **Automatic link generation on every `add`/`update`**: the namespace-aware
    neighbors dedup already computed (embedding cosine, or Jaccard when the
    model is absent — model-absent stores link too) above
    `ZMEM_LINK_THRESHOLD` (default 0.75) become `related` edges, stored both
    directions. When the consolidate polarity signatures disagree the pair
    links as `contradicts` instead and the dedup MERGE IS SKIPPED — "always
    X" no longer absorbs "never X" at write time. Deterministic; no LLM (no
    `ZMEM_LINK_LLM` knob exists).
  - **trust_score deltas**: one contradicts event = −0.10 to BOTH rows; a
    `supports` link or a polarity-agreeing duplicate re-add (corroborating
    add) = +0.05; clamped to [0.0, 1.0] so ten contradictions land at exactly
    0.0. `confidence`/`signal` are never touched by linking. Sync ingest
    restores trust verbatim and never re-applies deltas (re-ingest stays an
    exact no-op).
  - **Attribute evolution**: each linked neighbor unions the new row's tags
    and re-derives its entity links. Content, confidence, signal, and
    retrieval_count are never rewritten (no content-rewrite helper exists).
  - **Budgeted 1-hop recall expansion** (`--link-hops 0|1` default 1,
    `--link-budget N` default 2): after MMR, `related`/`supports` neighbors
    are appended up to the budget; `contradicts` neighbors only if they
    survive the confidence floor, tagged `[CONTESTED LINK]` (JSON:
    `contested_link`). Namespace-contained, `--as-of`-respecting, never
    double-counting; expansion rows never advance telemetry (popularity
    stays a query-match signal). `search`/`recent` never expand.
  - **Inspection/curation CLI**: `links --id UUID [--json]` (missing id
    exits 1, the `get` contract) and `links --add --id A --id B --relation R
    [--score S] [--reason ...]` (the sanctioned insertion path for the typed
    relations; `--relation contradicts|supports` adjusts trust and therefore
    REQUIRES `--reason` — exit 2 without it, the `contradict` convention);
    `contradict --id A --id B --reason ...` (required reason, pair + trust
    event, never merges/deletes/rewrites; the schema has no reason column so
    the reason is validated + echoed, not persisted).
  - **Sync round-trip**: `export-jsonl` now carries `trust_score` and each
    row's outgoing `links` (created_at preserved); `ingest-jsonl` validates
    both fail-closed and applies links in a post-row pass
    (`links_added`/`links_skipped` in the summary). Extra keys are
    backward-compatible — a pre-v11 client ingests a v11 export cleanly and
    simply drops the new fields.
  - **merged_from is a de-duplicated first-seen list** (issue #61 6.6): the
    consolidate writer, sync ingest, and the v11 migration all normalize
    through one shared helper; empty stays empty, no id is ever lost, and no
    `memory_merge` table was added.
  - Doctor gains the `link-tables` check (table + column + trust range);
    `get --json` shows `trust_score`; SKILL.md/CUTOVER.md document everything
    above.

### Changed

- Write-time dedup now applies the polarity guard before merging (a
  contradicting near-duplicate inserts as its own row + `contradicts` links
  instead of refreshing the existing entry).

## [0.10.1] — 2026-08-25

### Added

- **Automated releases — the release contract is now self-enforcing**
  (fixes the recurring "merged but never published" failure: v0.8.5 /
  v0.8.6 / v0.8.8 were never tagged, and v0.9.0 / v0.10.0 merged as
  manifest bumps with no tag or GitHub Release, so release-tracking
  downstream installs never saw them until the releases were retrofitted
  by hand):
  - New `.github/workflows/release.yml`: on every push to main it runs the
    gate and, when the version has moved, tags the MAIN COMMIT that carries
    it (never a PR-branch head — squash merges orphan branch-head tags) and
    publishes the GitHub Release with the CHANGELOG section as notes.
    Merges without a version bump are no-ops; the run is idempotent
    (existing tag ⇒ skip) and serialized by a concurrency group.
  - New `scripts/release_gate.py`: discovers EVERY tracked host-facing
    manifest (`git ls-files`, not a hardcoded list), fails the run on any
    version disagreement (partial bump) or a missing matching CHANGELOG
    section, and emits the release decision + notes for the workflow.
    Runnable standalone for local pre-flight.
  - New `tests/test_release_parity.py`: manifest parity + CHANGELOG
    alignment against the live repo, unit coverage of the gate's parsing,
    and structural pins on the workflow (main-push trigger, `contents:
    write`, no `pull_request_target`, `--target ${{ github.sha }}`, gate
    invocation).
  - README release/upgrade section updated: releases are cut automatically
    when a version bump merges to main; the host-side plugin refresh stays
    a deliberate user action (documented flow unchanged).
- **Deterministic frozen surfaces** (flake caught by the full loop during
  this work): the characterization recall hash flipped on a day boundary
  with zero code change — composite `_score` embeds continuously-decaying
  recency, so its 4-decimal rounding drifts every few days (latent since
  the freeze's inception). New `ZMEM_TEST_NOW` seam in recall scoring
  (ISO-8601, naive read as UTC, stderr warning on garbage, wall clock when
  absent); the characterization suite pins it to the fixture sentinel so
  the frozen recall surface is time-invariant; hash re-captured with the
  pinned clock; seam honored + byte-determinism test added.
- Release-workflow hardening from the final-critic round: publish-step
  idempotency is RELEASE existence (`gh release view`) rather than bare
  tag existence, so a human-pushed bare tag heals on the next merge; both
  actions are SHA-pinned (this workflow holds a contents:write token,
  unlike ci.yml's documented read-only tag-pinning waiver).

## [0.10.0] — 2026-08-24

### Added

- **Schema v10: entity identity, third RRF signal, MMR diversity** (issue
  [#60], SOTA PR 5/10). All seven mandatory tasks shipped, with no stubs and
  no unwired code:
  - Three new tables — `entity(id, kind, canonical_name, created_at,
    updated_at)` with kinds person/project/tool/preference/other,
    `entity_alias(entity_id, alias_norm)` with a GLOBAL `UNIQUE(alias_norm)`,
    and `memory_entity(memory_id, entity_id, role)` with
    `UNIQUE(memory_id, entity_id)`. The v9→v10 migration is lossless for
    memory rows and BACKFILLS entities for every existing row (tombstoned
    rows included — `--as-of` recall reaches history through the entity
    lane). New module `storelib/entity.py` is the single owner of the logic.
  - **Deterministic entity extractor on write** (no LLM, no model download,
    no `ZMEM_ENTITY_LLM` knob by design): explicit `entity:Name` /
    `entity:<kind>:Name` tags, the `project:<suffix>` namespace suffix,
    `--tags` tokens (`kind:Name` or plain), backtick-quoted spans in content
    (kind `tool`), and CamelCase identifiers of 2+ humps (kind `other`).
    Stopwords (`the`, `and`, `use`, …) and path/URL-shaped tokens never
    become entities; `person` entities are only ever minted by an explicit
    `entity:person:` tag. Alias normalization reuses the exact
    `content_norm` function; a paraphrase re-add links to the SAME entity
    ids (alias-first upsert, first-seen kind wins). Runs inside the write
    transaction at every insert site (add, update, both ingest-jsonl paths)
    and re-derives at every mutation site that changes content/tags/
    namespace (dedup tag-union merges, consolidate absorb, both namespace
    re-key paths).
  - **Entity matching as the third RRF list** at recall: the query runs
    through the same extractor, and plain query tokens are matched
    read-only against stored aliases. Matched memories join
    `_rrf_fuse` as a third ranked list (rank = number of matched entities,
    then recency) under the same namespace filter and the same `--as-of`
    temporal predicate as the other lanes. Model-absent by design — the
    fusion block now runs whenever ANY non-FTS lane produced ids, so the
    entity lane is live on stores without the embedding runtime. Unknown
    alias = empty third list; RRF stays per-id additive. Entity-only
    matches score with a relevance proxy (matched/total query entities).
  - **Entity cards + `entity-list`**: recall `--json` rows gain
    `entities: [{id, kind, name}]`; the fenced hook render shows at most
    THREE names per row (never ids) — Hermes prefetch render matches; MCP
    tools pass the JSON through. `get --id` shows the row's links.
    `store.py entity-list [--kind] [--json]` is the documented inspection
    surface for humans and doctor.
  - **MMR diversity after RRF** (issue 5.5): each recall tier re-orders its
    candidate set with Maximal Marginal Relevance before `--limit` — near
    paraphrases stop crowding out distinct facts. Similarity: embedding
    cosine when both rows have embeddings (pure-stdlib unpack mirroring the
    writer's `struct.pack` format), else Jaccard on `content_norm` tokens.
    Lambda default 0.7, env `ZMEM_MMR_LAMBDA` (1.0 == no diversity),
    `--no-mmr` opt-out on `recall`; `search` inherits MMR through the
    shared recall path.
  - **`store.py entity-merge --from ID --to ID [--confirm]`**: manual
    reconciliation of duplicate entities. Dry-run by default (plan printed,
    nothing written); with `--confirm` aliases and memory links move to the
    target in one transaction (collisions counted, never overwritten) and
    the source entity is deleted. Refuses unknown ids, `--from == --to`,
    and kind mismatches. Nothing auto-merges entities of any kind, ever.
  - **JSONL sync decision** (documented + tested): entity links are NOT
    carried in export-jsonl — they are store-local derived data like
    embeddings and content_norm; `ingest-jsonl` REBUILDS them by running the
    same deterministic extractor, so two stores ingesting the same rows
    derive the same entities with no cross-store id collisions.
  - Doctor gained an `entity-tables` check (presence + non-vacuous counts);
    CUTOVER.md and SKILL.md updated (schema v10, three-signal retrieval
    rewrite, entity-list/entity-merge sections).

### Tests

- New `tests/test_entity.py` (schema/UNIQUE constraints, migration backfill,
  extractor acceptance + negatives, third-list recall incl. alias-after-merge
  and `--as-of`, cards/fence caps, entity-list, entity-merge, mutation-site
  re-derivation, two-store JSONL rebuild parity) and `tests/test_mmr.py`
  (crowding acceptance, `--no-mmr`, lambda semantics, env parsing, Jaccard
  model-absent path, known-bytes cosine). `test_jsonl_sync.py`,
  `test_doc_drift.py`, `test_storelib_exports.py`, and
  `test_store_characterization.py` extended for the new surface;
  `test_schema_version.py` needed no edit (it reads the version constant
  dynamically and the docs were bumped to v10).

[#60]: https://github.com/zaxbysauce/zmem/issues/60

## [0.9.0] — 2026-08-24

### Added

- **Schema v9: append-only knowledge lineage** (issue [#59], SOTA PR 4/10).
  All seven mandatory tasks shipped, with no stubs and no unwired code:
  - `store.py update` / `store.py invalidate` — schema-validated, append-only
    history. `update` re-creates the row with `update_of` linkage, tombstones
    the old row (`superseded_at` + `valid_until`), and inherits provenance
    (folding into an existing live duplicate when one is found); `invalidate`
    REQUIRES a reason and tombstones with the closed `valid_from`/`valid_until`
    interval.
  - `--as-of ISO-8601` on `recall`/`recent`/`search` now applies the FULL
    temporal predicate via `_as_of_temporal_predicate`: `valid_from` is
    INCLUSIVE, `valid_until` is EXCLUSIVE, and the hard `superseded_at IS
    NULL` filter is dropped when as_of is set — a point-in-time read recovers
    content that was valid at that instant. Lane bound: in hybrid mode such a
    row is reachable only through the lexical (FTS5) lane; the vector lane
    keeps its live-only pool (documented in SKILL.md).
  - New `type` values `decision` and `constraint` (closed enum, word-exact
    ratchet), accepted end to end by capture tooling.
  - Taint provenance with a closed three-rank model
    (`trusted_internal < untrusted_tool < untrusted_web`): worst-of lineage
    through update re-creation and consolidate absorb; unknown taint refused;
    `[UNTRUSTED TOOL]` / `[UNTRUSTED WEB]` markers on the explicit recall
    text path; passive (`--no-bump`) surfaces omit `untrusted_web` exactly
    like injection-risk rows.
  - Hermes and MCP agent surfaces default new memories to `untrusted_tool`
    and validate taint against the shared `schema_meta` enum.
  - Wiring everywhere the feature has a surface: CLI, Hermes, MCP tools,
    JSONL ingest/sync (authoring + validation), doctor checks, CUTOVER.md,
    and SKILL.md.

### Fixed

- Swarm-pr-review round (run 20260824-pr70, all findings validated + challenged):
  - **Append-only history is write-once**: a second `invalidate`/`supersede` on
    an already-tombstoned row is refused (exit 2) instead of moving
    `valid_until` forward and replacing the audit reason (PRR-B).
  - **Worst-of taint now covers every merge**: a duplicate `add` or
    `ingest-jsonl` row that folds into an existing keeper upgrades the keeper's
    taint (worst-of), and a legacy v8 row with absent taint derives from its
    signal exactly like the migration backfill (PRR-A/G/H).
  - `update` applies the capture policy BEFORE the size cap (matching `add`),
    so auto-redacted content the add path accepts is no longer rejected
    (PRR-C); `invalidate --reason` must be non-empty (PRR-I).
  - `ingest-jsonl` accepts a genuine `1970-01-01T00:00:00Z` timestamp (the
    epoch-zero/parse-failure sentinel collision) and refuses a tombstone whose
    `valid_until` is LATER than its `superseded_at` (a row cannot outlive its
    own tombstone; an authored earlier end stays preserved) (PRR-E/F).
  - Hybrid `--as-of` recall temporal-filters the vector candidate pool before
    RRF fusion (with over-fetch), so future-dated rows cannot crowd valid
    candidates out of the fixed KNN window (PRR-K).
  - Hermes `zmem_add`/`zmem_update` pass `--capture-mode auto` (secret
    redaction parity with MCP) and neither remote surface returns raw
    subprocess stderr to clients any more (stable `[zmem]` refusal lines pass
    through a sanitizer; anything else is truncated) (PRR-L/M).
  - `--content -` reads content from stdin on `add`/`update`, and the
    Hermes/MCP surfaces pipe oversize payloads through it — Windows argv caps
    far below the 65536-char content limit (PRR-P).
  - Test-fixture truth: the characterization builder no longer stamps a past
    `valid_until` onto LIVE rows (their "never expires" marker is `''`), and
    the frozen hashes/comments were re-captured truthfully (PRR-Q/X); vacuous
    ratchets tightened (Hermes wiring, dedup-fold worst-of, doc-drift needles,
    malformed-row absence checks) (PRR-R/S/T/U/V).

- Replaced the earlier `valid_until` placeholder ("Phase 4") with the real
  predicate; the `_recall_one_tier`/`_recent_one_tier`/`_fetch_by_ids`
  docstrings no longer claim a placeholder exists.

### Known issues

- Historic content valid only *before* a supersede is not reachable via the
  semantic vector lane in hybrid `--as-of` recall (the vector candidate pool
  is live-only); re-run with `--no-hybrid` to include the lexical lane.

[#59]: https://github.com/zaxbysauce/zmem/issues/59

## [0.8.9] — 2026-08-24

### Added

- **Retrieval correctness: namespace KNN, hybrid default, inject safety**
  (issue [#58], SOTA PR 3/10). All nine task families shipped:
  - Shared namespace-aware vec0 KNN helper (`ZMEM_VEC_NS_OVERFETCH`, default 8)
    for recall AND write-time semantic dedup — a foreign namespace can no longer
    crowd out same-namespace vector slots.
  - **Hybrid recall is now the DEFAULT when embeddings are available.**
    `--no-hybrid` forces the lexical lane; `--hybrid` remains a parsing alias.
    `search` (CLI, MCP, Hermes tool) stays keyword-only by contract.
  - `prompt-injection-risk` rows are omitted from every passive (`--no-bump`)
    surface and prefixed `[INJECTION RISK]` on explicit recall; the patterns
    re-run at emit time as defense in depth.
  - Every hook that inlines memory text (UserPromptSubmit recall, SubagentStart,
    SessionStart Tier 2, PreCompact, Hermes prefetch) renders a
    non-executable fence + "untrusted notes" disclaimer with full provenance
    (id / confidence / signal / namespace / type / source_ref).
  - `--as-of ISO-8601` on `recall` / `recent` / `search` (any zone offset is
    normalized to the UTC instant; the `valid_until` half of the predicate is
    a Phase 4 placeholder).
  - Selective inject: grounded signals (test/compile/lint/reviewer/user) inject
    at the 0.25 floor; only `signal=none` is tightened to 0.4. Three named,
    env-overridable floors live in `schema_meta.py` (single source of truth).
    The `injected|silent` decision is logged to `zmem-bg.log` (size-capped).
  - Claude Code `PreCompact` re-inject (read-only, `--no-bump`), sourced from
    the new shared `hooks/lib/zmem-recall-body.py` so all hook renders share
    one implementation. ZCode/Codex configs unchanged (no such event).
  - Doctor checks `hybrid-default` and `vec-ns-overfetch` (namespace-scoped,
    sqlite-vec-aware).

### Fixed

- Review-found defects closed in the same release: hook recall queries now
  parse the `prompt` field from the JSON event (was: raw JSON as the query);
  doctor's two new checks work on real stores (NameError + tuple-row crashes);
  `--as-of` filters the hybrid vector lane too; non-UTC offsets compare as
  instants; `--no-hybrid` wins when combined with `--hybrid`; the recall-body
  budget truncation actually truncates; the inject log honors `ZMEM_DATA`
  overrides; session-start's import-failure path omits Tier 2 instead of
  emitting unfenced text.

### Known issues

- `hooks.zcode.json` registers no `SubagentStart` event, so subagent recall
  fires only on Claude Code / Codex (pre-existing host capability gap).
- The launcher's hard-budget truncation can still slice a fence mid-block at
  the transport layer (pre-existing prefix cut).

[#58]: https://github.com/zaxbysauce/zmem/issues/58

## [0.8.8] — 2026-08-23

### Changed

- **Behavior-identical split of `store.py` into the `storelib` package**
  (issue [#57], SOTA PR 2/10). The 6773-line `skills/memory/scripts/store.py`
  is now a 50-line re-export shim; all behavior lives under
  `skills/memory/scripts/storelib/` as the modules `schema`, `write`, `recall`,
  `consolidate`, `sync`, `backup`, `promote`, `mine`, and `cli`, with a
  re-exporting `__init__.py`. Every hook, MCP subprocess, Hermes provider,
  SKILL.md and test that invokes `store.py` / `import store` keeps working
  unchanged.
- **Live `store.X` reads preserved via module `__getattr__` forwarding to
  `storelib`** — the shim exposes the full surface including live
  `__embeddings` / `__NS_MIGRATION_CHECKOUTS` /
  `CONSOLIDATE_MAX_ROWS_PER_NAMESPACE` / `__absorb_into_keeper` /
  `__degraded_embedding_warned` forwards for the mutable globals consumers
  mock or read.
- **Per-load `storelib._refresh_env_state()`** restores the pre-split
  contract that each `store.py` load re-derives `STORE_PATH` / `CORE_MD_PATH`
  from `ZMEM_STORE` / `ZMEM_DATA` and applies any present `ZMEM_*` tunable
  override (the owning submodules re-parse env-derived tunables on each
  load; default values are never overwritten).

### Added

- **Behavior-freeze characterization suite**
  (`tests/test_store_characterization.py`, issue #57, task 2.1): hashes the
  data-surface output of `stats`/`list`/`recall`/`export-jsonl` on a fixed
  fixture store (model-absent, LF + time normalized, embeddings-status
  sentinel-normalized) so future refactors can prove behavior identity. The
  CLI surface is verified by structural assertions on
  `KNOWN_SUBCMDS` + per-subcommand custom-flag presence (argparse
  HelpFormatter's wrap/blank placement is platform-divergent even at fixed
  `COLUMNS=100` and cannot be frozen as a stable cross-platform hash, so the
  contract is the structural surface rather than rendered text).
- **Export-surface inventory** (`tests/test_storelib_exports.py`,
  issue #57, task 2.6): freezes the ~200-name `store.*` API surface from the
  pre-split monolith and asserts every name still resolves on the shim,
  including the recall-weight invariant `W_BM25 + W_CONFIDENCE + W_RECENCY
  + W_POPULARITY == 1.0`.

### Notes for downstream consumers

- **No action required.** `import store; store.X` continues to resolve every
  name that resolved on `0.8.7`. `from storelib.X import Y` is also now
  available as a structural-import surface; consumer code is free to migrate
  to direct submodule imports at its own pace but need not.
- The shim calls `storelib._refresh_env_state()` at every load, so env-derived
  knobs (`ZMEM_STORE`, `ZMEM_MODELS_DIR`, `ZMEM_*` tunables) behave
  identically to `0.8.7` for every consumer.

## [0.8.7] — 2026-08-22

### Added

- **Transcript correction mining core** (issue [#46], PR 1/4 of the
  claude-reflect port). Ported the MIT claude-reflect correction-pattern
  library as a host-agnostic module `skills/memory/scripts/corrections.py`
  (strong/weak/tiered English + CJK patterns, guardrails, false-positive vetoes,
  explicit `remember:` handling).
- **`store.py failures` now splits user rejections out of genuine failures.** A
  Claude Code tool rejection (`The user doesn't want to proceed`) is no longer
  counted as a failed tool call; it is reported in a new `rejections:
  [{tool, reason}]` array, with the user's stated reason extracted (multi-line
  reasons joined, marker stripped, newline-free for fence-integrity). The Stop
  hook (`hooks/zmem-reflect.sh`) and the SubagentStop hook
  (`hooks/zmem-subagent-reflect.sh`) surface these as a distinct fenced section
  with a `--signal user` hint, and the failure count no longer miscounts
  rejections. The ZCode db substrate and unknown/non-CC schemas fail open to
  empty `rejections`, so their prompt output is unchanged.
- **New `store.py corrections --transcript <path>` subcommand** (read-only, CC
  transcript format): mines detected corrections, sanitizes message text, and
  applies the capture-policy secret redaction/annotation.
- **New dev harness `scripts/pattern_harness.py`** for tuning the correction
  patterns against real transcripts (offline, stdlib-only, never shells out to
  a model).
- **Live correction capture** (issue [#47], PR 2/4 of the claude-reflect port).
  A new `capture-correction` hook (registered 2nd under `UserPromptSubmit` on
  Claude Code, ZCode, and Codex) queues mid-session user corrections
  ("no, use X", "remember: …") into a namespace-scoped plaintext sidecar queue
  (`<store-data-dir>/queue/<ns>.json`) — hooks never write the store. New
  `store.py queue-list` / `queue-clear` subcommands (store-independent,
  pre-connect); `queue-clear` requires exactly one of `--id`/`--all`/
  `--drop-stale`. SessionStart shows a pending (non-stale) candidate count; the
  closeout skill gained a Step 0.5 queue-review pass that writes only what
  clears the bar via `add --signal user`.
- **Cold-start bootstrap** (issue [#48], PR 3/4 of the claude-reflect port).
  New read-only `store.py mine-history` subcommand mines HISTORICAL Claude Code
  transcripts (`~/.claude/projects/**/*.jsonl`, incl. `agent-*.jsonl`) into one
  merged candidate report — corrections, user rejections (with reasons), and
  cross-session aggregated tool-error patterns. Ported `TOOL_ERROR_EXCLUDE_
  PATTERNS` + `PROJECT_SPECIFIC_ERROR_PATTERNS` + `aggregate_errors` into
  `corrections.py`, whose occurrence→weight mapping is named `review_priority`
  (review ORDERING, never a zmem confidence). Flags: `--transcript-dir`,
  `--all-projects`, `--days`, `--min-count`, `--limit`, `--queue`, `--json`.
  Never writes the store in any mode; `--queue` appends `source=history-mine`
  candidates (corrections + `error_pattern` kinds) to the #47 sidecar queue for
  closeout review. A box with no `~/.claude` exits cleanly (rc 1, message, no
  traceback). New module `history_mining.py` (discovery/folder-encoding/dedup/
  queue-synthesis); README gained a "Bootstrap / cold start" section.
- **Contradiction-aware consolidate** (issue [#49], PR 4/4 of the
  claude-reflect port). Similarity alone ranks "always X" / "never X" as
  near-duplicates, so `consolidate` could merge a memory's own refutation into
  the row it contradicts. A deterministic stdlib negation-polarity heuristic
  (ported concept from claude-reflect's `detect_contradictions`, MIT) now marks
  mixed-polarity clusters **contested**: never auto-merged — not even with
  `--force` — and always reported (per-cluster block + summary line + a new
  `--json` machine-readable run report whose stdout stays strictly
  parseable, human prose moved to stderr; override runs print a
  merged-CONTESTED trace instead of the contested block). `--merge-contested` is the explicit
  override for confirmed heuristic false positives. Contested members stay
  live and neighbor-eligible for later clusters. The closeout skill's Step 4
  now routes contested clusters to Step 3 `supersede` + recapture instead of
  merging. Works identically on the lexical (no-embeddings) and cosine
  clustering paths, and for every host including Hermes via the shared store.
- **Commit-boundary closeout nudge** (issue [#49]). The convention-capture
  PostToolUse hook (Claude Code, ZCode, Codex) now also nudges the closeout
  skill on the first `git commit` of a session (not `--amend`) — the strongest
  natural "unit of work finished" moment (concept ported from claude-reflect's
  `post_commit_reminder.py`, MIT). The nudge uses its own per-session cooldown
  marker (independent of the cadence nudge in both directions, reaped by
  `sweep`), still counts the call toward the cadence interval, and enriches
  with the pending #47 correction-queue count when one exists (degrades
  silently otherwise). All hook invariants kept: fail-open, exit 0, sentinel
  envelope, and no memory writes — the only store touch is the pre-existing
  per-session cadence-counter increment in the `meta` table.
- **Two new doctor checks** (issue [#49]). `tier0-size` reports lines/bytes of
  the always-injected Tier-0 files (`core.md` via the canonical
  `host.resolve_core_md_path()`, plus the ZCode project `AGENTS.md`) and warns
  above fixed 200-line / 16KB constants — an overgrown Tier-0 silently eats
  the context budget (threshold concept from claude-reflect, MIT).
  `session-retention` reports Claude Code's transcript retention window
  (`cleanupPeriodDays`, default 30, `settings.local.json` overriding) with the
  raise-it remediation for historical-mining users, and reports a clean
  "not applicable — no Claude Code installation detected" skip on CC-less
  boxes (port of claude-reflect's `get_cleanup_period_days`, MIT). Neither
  check can fail the report; doctor stays read-only and fail-open.

- **Documentation truth pass (issue [#56], first PR of the SOTA train).** Every
  agent-facing contract now matches code at schema v8 / plugin 0.8.7: SKILL.md
  and CUTOVER.md claim the current schema v8 (were v6 / v7); SKILL.md documents
  the shipped `--hybrid` BM25+vector recall (RRF fusion, k=60, fail-open to
  FTS5 when the embedding runtime is absent) and drops the stale
  "vector/embedding recall is a future optional tier" sentence; `--hybrid`,
  `--no-bump`, and `--include-global` are documented together with the
  passive-vs-explicit bump split (hooks and Hermes prefetch are passive surface
  events; explicit CLI/MCP/Hermes recall bumps `retrieval_count`, issue #21);
  the `add` signal-tier text matches code (`none`=0.2 below the 0.25 recall
  floor by design, #36 M3); PLAN.md carries an executed-history banner (which
  discloses that the §10b execution log lacks P3/P7/P9 entries, points at their
  in-tree surfaces, and appends retrospective entries for those three) and
  corrects the stale claim that `userConfig.storeDirectory` is unwired (#38 I6 —
  `zmem-launch.js` consumes `CLAUDE_PLUGIN_OPTION_STOREDIRECTORY`; `ZMEM_DATA`
  still wins when both are set).

- **`get --id` not-found exit contract is documented — and `get` no longer
  crashes on embedded rows (#38 I7).** A missing id exits 1 with the stable
  stderr line `[zmem] no memory with id <id>` (found: exit 0 + JSON) — the
  same not-found code as `supersede`, now stated in `--help` and the module
  docstring instead of being an undocumented accident. Additionally, on hosts
  where the optional embedding runtime is installed, `get --id <existing>`
  tracebacked with `TypeError: Object of type bytes is not JSON serializable`
  (the row's embedding BLOB went through `json.dumps` raw) — invisible to the
  model-absent CI matrix and caught by the new contract test on a
  model-present host. Binary columns now render as a `<N-byte blob>` marker
  so `get` always emits JSON and exits 0 for an existing id.

- **Python floor is 3.11.** README, the memory skill, doctor messaging, and
  script docstrings now state Python 3.11+ (CI and the Hermes lane run 3.11).
  Doctor WARNS below 3.11 (previously: hard-fail below 3.8, silent pass on
  3.8–3.10).

- **Repo hygiene (#38 I12).** `.swarm/` and `graphify-out/` are gitignored;
  the 33 tracked graphify cache files (whose keys embedded absolute operator
  home paths) are untracked; every remaining absolute home path in tracked
  files was replaced with a placeholder/env-var form, enforced by test.

### Fixed

- **Embeddings now resolve to the shared model cache without an env var.** The
  models-dir resolver (`embeddings._resolve_models_dir`) now falls back to the
  box-wide shared cache (`<store data dir>/../models`, e.g. `~/.zmem/models`)
  when the plugin's bundled `skills/memory/models` dir lacks the (gitignored)
  `minilm.onnx`. Resolution order: `ZMEM_MODELS_DIR` override → bundled
  if it has the model → shared cache if it has the model → bundled default. A
  fresh checkout or host whose model lives once under `~/.zmem` now keeps
  semantic recall working with no configuration. The embedding/availability and
  consolidate test suites pin `ZMEM_MODELS_DIR` at module scope so they stay
  deterministic on hosts where the shared cache is present.

- **Queue hardening** (from an independent swarm-pr-review): `queue-clear` no
  longer silently wipes the whole namespace when invoked without a selector;
  the namespace filename encoding is now collision-free for all Unicode (one
  `_xNN` token per UTF-8 byte, lossy-no-raise for lone surrogates); a failed
  whole-queue unlink reports "failed (queue untouched)" instead of a fabricated
  "cleared N"; capture acknowledgement is emitted only when the append
  persisted; queue files/dirs are best-effort owner-only hardened (chmod/icacls)
  including on the rename window and on pre-existing dirs; and README/SKILL.md
  document the queue path as derived from the store data dir rather than a
  fixed `~/.zmem` path.

- **`export-pack --max-bytes` help now matches the (safer) behavior (#38 I8).**
  The help claimed structural text was exempt from the budget; in code the
  budget covers the whole rendered pack (structural framing included) and only
  framing appended after the budget walk (an empty later section's heading and
  the trailing omitted-count note) can exceed it. Help text, SKILL.md,
  docs/CLOUD.md (the Tier 1 contract the help points at — still carried the
  pre-#37-L1 claim until this pass), and a help-vs-behavior test now state the
  truth; no behavior changed.

- **MCP `recall` docstring documents the intentional `retrieval_count` bump on
  explicit tool recall (#38 I2).** Behavior is unchanged (and pinned by
  `tests/test_surface_consistency.py`): explicit tool reads bump by design;
  only the docstring note was missing, so the tested design stopped being
  re-discovered as a bug.

### Tests

- Added `tests/test_corrections.py`: rejection extraction (both transcript
  formats, with/without reason, multi-line + marker-stripped + newline-free,
  dedup by `tool_use_id`), non-CC schema fail-open, pattern-library coverage,
  `corrections` read-only + secret handling, and `failures` output shape
  stability. Extended `tests/test_failures.py` for the new `(details,
  rejections)` return and `rejections` key.

- Added `tests/test_schema_version.py` and `tests/test_doc_drift.py` (issue
  [#56]): a doc-vs-code ratchet pinning the schema-version claims in SKILL.md
  and CUTOVER.md against `schema_meta.SUPPORTED_SCHEMA_VERSION`, the
  recall-flag documentation (`--hybrid`/`--no-bump`), the PLAN.md
  storeDirectory correction, the Python 3.11 floor, and a
  no-absolute-home-path scan over all tracked files. Extended
  `tests/test_doctor.py` (warn below the 3.11 floor), `tests/test_mcp_server.py`
  (MCP `search` ≡ `recall` equivalence on identical args, #38 I13),
  `tests/test_surface_consistency.py` (MCP recall docstring documents the bump;
  `get --id` exit contract, including a model-free direct-BLOB test pinning the
  `<N-byte blob>` marker and a superseded-row forensic-read pin), and
  `tests/test_export_pack.py` (`--max-bytes` help-vs-behavior pin). The
  floor-claim ratchet matches the plus-suffixed, wordy "requires", and >=
  phrasings, with positive/negative controls.

[#46]: https://github.com/zaxbysauce/zmem/issues/46
[#56]: https://github.com/zaxbysauce/zmem/issues/56
[#47]: https://github.com/zaxbysauce/zmem/issues/47
[#48]: https://github.com/zaxbysauce/zmem/issues/48
[#49]: https://github.com/zaxbysauce/zmem/issues/49

## [0.8.4] — 2026-08-12

### Fixed
- **`consolidate --dry-run` no longer reports a completed merge it did not
  perform** (issue [#44]). The final summary line now uses a mode-dependent
  verb: a dry run prints `[zmem] would merge N memories + (dry run — no
  changes)` while a real run prints `[zmem] merged N memories`. Previously both
  modes printed `merged N memories`, differing only by a trailing parenthetical,
  which caused agents/operators skimming a dry run to report a merge that never
  happened (a self-reinforcing false-closeout failure). The `--prune` summary
  (`would prune`/`pruned`) was corrected in the same way. The code now matches
  the contract the docstring and `skills/memory/SKILL.md` already documented.
  The `skills/closeout/SKILL.md` trust-signal instruction was updated in tandem
  to reference `would merge N`.

### Tests
- Added a regression assertion to `DryRunPreviewTest` pinning that a dry run
  whose clusters pass reports `would merge` and never the bare past-tense
  `merged`.
- Added a companion test pinning that a dry run with `--prune` reports
  `would prune` (never past-tense `pruned`).

### Distribution
- Bumps the plugin version so marketplace version-comparison can signal an
  update to installed clients. Once `v0.8.4` is cut from the merge commit of
  this change, installed plugin caches — which pin a version directory — will
  have a resolvable target to advance to. This will be the project's first
  tagged release; prior `0.8.x` development versions shipped no git tags or
  GitHub Releases. See the note below.

[#44]: https://github.com/zaxbysauce/zmem/issues/44

## Prior development versions (0.8.0 – 0.8.3)

These versions were bumped in the plugin manifests but were **not** tagged as
GitHub Releases, so they cannot be reliably attributed to exact feature sets
after the fact. The git history on `main` is the source of truth for their
contents — run `git log` for the full detail. In rough summary, the 0.8.0–0.8.3
development span delivered: non-lossy `consolidate` with confidence-weighted
keeper selection; the consolidate cadence gate with `--force` and dry-run
modelling; degraded-embeddings surfacing; the per-session sentinel sweep reaper;
hook-recall surfaces blended into ranking/prune/promote; hostile-injection test
isolation; executable memory-script handling; the `/closeout` and
`/closeout-remote` slash commands; user:global union into project recall; and
the Hermes and Codex adapters. No per-issue attributions are listed here because,
absent release tags, mapping individual PRs to exact version bumps cannot be
done from the manifest history alone.
