# ZMem Cutover Checklist

This is the supported operator cutover path for moving to one shared zmem
store. It is intentionally generic. Historical one-off workstation commands are
not part of the main flow.

## 1. Pick one canonical physical store path

- Choose one local, non-OneDrive, non-UNC path for the shared store.
- Keep that same physical path across ZCode, Claude Code, and Codex.
- Phase 1 is **single-machine only**. Do not let different hosts on the same
  box silently fan out to different stores.

Default:

```bash
~/.zmem/store.sqlite
~/.zmem/core.md
```

## 2. Run the read-only doctor first

```bash
python skills/memory/scripts/doctor.py --project <repo> --format human
```

`doctor.py` never repairs anything. It only inspects:
- store-path resolution and split-brain env/config risk
- local/non-OneDrive path safety
- Python, SQLite FTS5, Node, and Windows shell prerequisites
- best-effort read/write access to the target path
- schema compatibility against current v21
- `embeddings_health` check: active profile vs stored vector dimension,
  rows with/without embeddings, shipped-profile inventory, and warnings
  when a non-temporary store runs `ZMEM_EMBED_PROFILE=fake` (issue #63)
- v9 append-only lineage columns present (`valid_until`/`update_of`/`taint`)
- v10 entity identity tables present and non-vacuous (`entity`/`entity_alias`/
  `memory_entity` — inspect deeper with `store.py entity-list`)
- v11 link surface present (`memory_link` table + `memory.trust_score` in
  range [0,1] — inspect deeper with `store.py links --id <uuid>`)
- v13 episode storage present with counts, and the MCP token scope advisory
  (`mcp-token`: warns `unscoped_token: true` on full-access operator tokens;
  in principal-map mode (`ZMEM_MCP_TOKENS_FILE`) reports scoped/unscoped/
  revoked counts instead — never a token value) (issues #65 #369)
- Claude and Codex native-memory conflicts
- ZCode native memory (`memoryEnabled` in `~/.zcode/v2/setting.json`; true
  fails cutover, false passes) (issue #185)
- host install-skew: duplicate enabled zmem installs (fail), installed-cache
  vs marketplace version skew (warn), project pins behind the user-scope
  install (warn) (issue #185)
- plugin-registry hygiene (issue #127): every Claude/ZCode registry entry is
  validated for name, version, and install path — a DANGLING install path
  (the registry names an install directory that no longer exists) warns with
  the exact registry path, plugin name, version, and missing path; the
  warning never fails the report
- Codex checks read the config of the Codex home (`$CODEX_HOME` when set and
  non-empty, else `~/.codex`) and the report names it; a damaged config or
  manifest warns
- Codex manifest hook trust: the manifest registers nine events (SessionStart,
  UserPromptSubmit, PreToolUse `Bash|apply_patch`, PostToolUse
  `Edit|Write|MultiEdit|NotebookEdit|Bash|apply_patch`, Stop, SubagentStart,
  SubagentStop, PreCompact, SessionEnd); doctor compares the PRE-APPROVAL
  subset (SessionStart, PreToolUse, and those two only) against the config's
  per-handler `hooks.state` entries for the `zmem` plugin or this repo's hook
  file. Each plugin needs the handlers of its own cached manifest (the version
  Codex loads); without one, doctor uses the repo manifest and says so —
  unapproved or disabled pre-approval events warn
  `untrusted-hook <ids>`; the approval hash itself is not verified, so
  reapprove hooks manually after an upgrade (issue #185)
- orphan-store inventory: non-canonical SQLite stores with schema and row
  counts; merge with `promote-store --from <path>`, never auto-deleted
  (issue #185)
- canonical namespace derivation for the target project
- required host surfaces: the Claude, Codex, and ZCode plugin surfaces plus
  the memory skill are ALL required (a missing Codex plugin file fails
  `host-surfaces`; the repo never shipped repo-local Codex adapter files)

Do not proceed on a failing doctor run until the blockers are understood.

If a store has already migrated ahead of some installed clients
(schema_version newer than a client's ceiling), those clients fail closed.
For ADDITIVE-ONLY bumps a maintenance release of the older line may extend
`FORWARD_COMPAT_SCHEMA_VERSION` so those clients keep storing memories until
they update; `ZMEM_ALLOW_NEWER_SCHEMA=1` is the explicit manual override
(issue #65 follow-up).

Schema v13 (issue #65) is purely ADDITIVE: two new container tables
(`episode`, `episode_memory`) and one index, created idempotently on the
first writable command after upgrade — no `memory` column changes, no data
rewrite, safe on large production stores. Older-schema clients keep working
against an un-migrated store until they pull this version; a pre-v13 client
that opens an already-migrated v13 store refuses it (the standard
newer-schema guard), so do not roll back after the first v13 write.

**Schema 16 (issue #175) is the first UPGRADE-REQUIRED bump.** The entity
kind vocabulary widened, so `entity` was rebuilt with a new SQL CHECK. A
constraint change is not additive, so `FORWARD_COMPAT_SCHEMA_VERSION` stays
at 15 and every client older than the v16 release **refuses** a migrated v16
store. Update every client that shares a store BEFORE the first v16 client
opens it; `ZMEM_ALLOW_NEWER_SCHEMA=1` proceeds at the operator's own risk and
never migrates or downgrades the store.

**Schema 17 (issue #179, 0.107.0) is a STAMP-ONLY upgrade-required bump.**
No DDL and no data change — a card is an ordinary `memory` row — but the new
`entity_card` type poisons older binaries (their type preference raises and
their hooks fail SILENT, a fleet-wide memory blackout executed during the
PR #385 review round), so `FORWARD_COMPAT_SCHEMA_VERSION` deliberately stays
at 15 and every pre-0.107 client **refuses** a store the first 0.107 client
migrates to 17. Update every client that shares a store BEFORE the first
0.107 host opens it; `ZMEM_ALLOW_NEWER_SCHEMA=1` is the stopgap (at the
operator's own risk; it never downgrades the store).

## 3. Disable native memory explicitly

zmem should not auto-edit host config. Disable native memory yourself before
cutover.

### Claude Code

Set either:

```json
{ "autoMemoryEnabled": false }
```

in `~/.claude/settings.json` or `~/.claude/settings.local.json`, or set:

```bash
CLAUDE_CODE_DISABLE_AUTO_MEMORY=1
```

### Codex

Disable the current Codex memory knobs in `~/.codex/config.toml` (or
`$CODEX_HOME/config.toml` when `CODEX_HOME` is set):

```toml
[features]
memories = false

[memories]
use_memories = false
generate_memories = false
```

Target shape for Claude Code and Codex cutover is `ZMEM_TIER0=native`: keep the
host's native project-instruction surface, and let zmem own the shared Tier 2
store.

## 4. Make the canonical path reachable from every host

- **ZCode / Claude Code:** use the plugin install surface and point both hosts
  at the same canonical directory. Claude's `storeDirectory` option is wired at
  runtime; `ZMEM_DATA` still wins if both are set.
- **Codex:** do not assume Codex can write `~/.zmem`. If the canonical path is
  outside Codex's writable roots, add a writable root or use a small local
  broker that owns the store and exposes read/write actions.
- Never "solve" a writable-root problem by giving Codex a different physical
  store path. That creates split-brain memory on the same machine.

## 5. Install and trust the host surfaces

Required surfaces in this repo today:
- Claude Code plugin surface
- Codex plugin surface (`.codex-plugin/plugin.json` +
  `hooks/hooks.codex.json` — SHIPPED, and required since 0.18.0; doctor
  fails `host-surfaces` when either is missing)
- ZCode plugin surface
- Memory skill surface

The repo never shipped repo-local Codex adapter files (`.codex/hooks.json`,
`.codex/AGENTS.md`); the optional-Codex framing is retired (issue #127).

Envelope budgets after cutover: `ZMEM_CTX_BUDGET` defaults to 25000 on the
ZCode launcher path and 9000 on the Claude Code path and the ZCode
non-launcher path; Codex envelopes are capped at 8000 encoded bytes by the
launcher regardless.

After any hook-surface change:
- trust the project again if your host requires it
- reapprove hooks if your host tracks per-hook trust

This matters most for Codex cutover, where repo-local hook files may arrive
after the plugin surfaces.

## 6. Import or migrate legacy data once

If you still have a legacy store, import it into the canonical shared path:

```bash
python skills/memory/scripts/import-store.py --source <legacy-store.sqlite> --dest-dir <canonical-dir> --force
```

Before opening a v4 store with a newer runtime, provide every legacy project
namespace that must be re-keyed (this is the historical v4→v5 namespace
migration mechanism; the current runtime still honors it):

```powershell
$env:ZMEM_NS_MIGRATION_MAP='{"project:oldname":"C:/src/owner/repo"}'
```

The value is a JSON object of `{old_namespace: live_checkout_path}`. ZMem reads
the checkout's current Git remote to derive the canonical namespace. Omitted
entries are retried on later opens, but they remain under their old namespace
until the map is supplied, so verify each expected project before cutover.

Then re-run:

```bash
python skills/memory/scripts/doctor.py --project <repo> --format human
python skills/memory/scripts/store.py stats
```

The goal is one canonical store, one canonical namespace key per project, and
no fallback to host-specific plugin data directories.

## 7. Verify first live use

Check at least:

```bash
python skills/memory/scripts/store.py recall --query "<known phrase>" --namespace "<canonical namespace>" --json
python skills/memory/scripts/store.py stats
```

On Windows plugin hosts, also confirm a usable Git Bash/Cygwin shell is the one
running hooks, not the WSL `bash.exe` shim.

## 8. Keep maintenance explicit

- Back up regularly:
  ```bash
  python skills/memory/scripts/store.py backup
  ```
- Restore only when no session is actively writing:
  ```bash
  python skills/memory/scripts/store.py restore --from <snapshot.sqlite> --force
  ```
  A crashed writer lease is deliberately treated as live for up to 300 seconds
  (`ZMEM_WRITER_LEASE_STALE_SECONDS`) because deleting a merely slow writer's
  lease could let restore overwrite an active store. Wait for that bounded
  fail-safe window rather than lowering it casually.
- `store.py cutover compare` checks a restore against a manifest of the source
  (see `docs/FLEET.md`). For PostgreSQL it compares column rights, grant
  options and row policies in `zmem_passive`. A queued operation with an
  unknown status blocks. A manifest from an earlier format is refused: write
  it again with `plan --manifest-out`. `not_checked` in the report names what
  is not compared.
- Treat promotion as a reviewed step. `promote --confirm` writes into the host
  skill surfaces and should not be made an unattended background action.

## 9. Respect the trust and plaintext risks

- The store is a **local plaintext SQLite file**. Do not put secrets, creds, or
  PII in it.
- Remote harvests, sync repos, and any broker-fed content are **untrusted until
  reviewed**.
- If a sync repo or broker is compromised, treat that as a memory-store content
  compromise, not a minor metadata issue.

## 10. Hermes hosts (local and remote) — dual mode by default (issue #71)

Hermes cutover is **dual-mode**: Hindsight stays the conversational extractor
(`memory.provider: hindsight`) and zmem runs BESIDE it as the shared,
high-precision store — MCP tools plus the `pre_llm_call` passive prefetch
hook. `memory.provider: zmem` is the **local-only exclusive path**: it
displaces Hindsight and is documented as such in the README (single-provider
rule: builtin + one external provider).

- Local Hermes: symlink/junction (or copy + `ZMEM_HOME`) the adapter into the
  Hermes plugin dir and wire the shell hooks — see README "Hermes Agent —
  local".
- Remote Hermes: point it at the store host's MCP server (`mcp_servers.zmem`
  in the remote `config.yaml`), then add the `pre_llm_call` hook +
  `ZMEM_MCP_URL`/`ZMEM_MCP_TOKEN` for the passive `--no-bump` prefetch
  (issue #71 A). `pip install -r hermes-plugin/server/requirements.txt` on
  the remote box — without the `mcp` lib, prefetch fails open (no injection,
  nothing surfaced to the agent). Verify with `hermes mcp test zmem`.
- Gateway note: a running Hermes gateway loads MCP servers at startup — if
  you change the config, restart the gateway once (Hermes runtime behavior,
  not zmem's).
- Leftover second store: doctor's `second-stores` check FAILS when canonical
  is missing live rows that exist outside it (rows already tombstoned in
  canonical are only a WARN — nothing to promote); merge it once with
  `store.py promote-store --from <path>` (idempotent — source ids are kept)
  and retire the old file.
- Near-miss namespaces (`global`, `userglobal`, …): rows stranded by pre-guard
  writes are rekeyed to `user:global` automatically the next time any current
  client opens the store (issue #71 C; `ZMEM_AUTO_REKEY=0` opts out).

## Historical notes

Any personal workstation paths, branch names, and one-time remediation commands
from earlier development are intentionally excluded from this checklist. Keep
them in issue notes or rollout logs, not in the supported operator path.

## Schema 18 — `event` + `memory_occurrence` (issue #178, additive)

`SUPPORTED_SCHEMA_VERSION` 18, `FORWARD_COMPAT_SCHEMA_VERSION` 18: the
forward-compat window REOPENS (v16 held it at 15 because its
constrained-table rebuild is not additive; #179's v17 stamp held it there
because a stamp-only bump gives an older client nothing safe to do; v18
changes no `memory` column or constraint). Fresh stores and the
`ver < 18` migration both create `memory_occurrence` +
`idx_memory_occurrence_range` in one transaction, version advanced only
after both statements succeed. A v16 maintenance client raised to
FORWARD 18 reads/writes a v18 store with one NOTICE. Schema 19 (issue #288,
applied_ops) reopened FORWARD to 19. The compat gate refuses any store
newer than the client's FORWARD ceiling: clients still at FORWARD 18
(every 0.116-era install) REFUSE a migrated v19 store with the standard
`ZMEM_ALLOW_NEWER_SCHEMA=1` message — update ALL zmem clients on
shared-store machines before the first v19 client opens the store
(a FORWARD-15 client refuses it the same way). Schema 20 (issue #503, the
per-row `state_rev` column and its trigger) moved FORWARD to 20 the same
way: a client still at FORWARD 19 REFUSES a v20 store — update ALL zmem
clients on shared-store machines before the first v20 client opens the
store. Schema 21 (issue #738) adds `memory.path_pattern` and
`applied_ops.changed` and moved FORWARD to 21 the same way: an older client
would lose a path pattern when it updates or exports a row, so it REFUSES a
v21 store. There is no downgrade: back up the v20 store first, with the older
version, because `backup` of a v21 client upgrades the store before it copies
it. Keep that file outside the backup folder, where the retention can delete it.
To return to v20 (`restore` of an older client refuses a v21 destination, also with
`--force`):

1. Stop every client and the hub, and install the older version everywhere.
2. Move `store.sqlite` out of the store folder, together with
   `store.sqlite-wal` and `store.sqlite-shm` if they exist. Keep these files:
   only they have what was written after the upgrade.
3. Run `store.py restore --from <v20 backup>` with the older version.
4. Purge again every memory that was purged after this backup was made. The
   backup still has its text, because `purge --scrub-backups` searches only the
   backup folder. The restored store does not know these purges either. The ids
   are in the table `purged_id` of the store from step 2, with the time in
   `purged_at`; leave out the entries that say `evidence`. Read the table with
   an SQLite tool in read-only mode, because the older version refuses that
   store. Run `store.py purge --id <id>` with the older version, one command for
   each id. The refusal `unknown id(s)` means that the backup does not have that
   row. If the purge refuses because of another namespace, check the rows that it
   names and repeat it with `--allow-cross-namespace`.
5. Only then start the clients and the hub. The backup file still has the purged
   text: delete it when you do not need it any more.

NUMBERING: #179's `entity_card` bump owns 17 as a STAMP-ONLY step; this
PR's occurrence DDL renumbered 17 -> 18 at rebase because one integer can
never carry two schema definitions (a `ver < 17` guard would skip the DDL
on every store a released 0.107/0.108 client had already stamped).
The `event` type writes occurrence endpoints at add time only
(`--occurred-start/--occurred-end/--mentioned-at`); recall resolves
relative phrases via `--prompt-timestamp` and fuses the capped temporal
arm (`ZMEM_ARM_CAP_TEMPORAL`, default 4); `--as-of` semantics unchanged.
The Hermes/MCP add surfaces do not advertise `event` (the #173 `state`
precedent).

