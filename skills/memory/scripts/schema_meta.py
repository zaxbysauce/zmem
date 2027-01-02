"""Single source of truth for the memory-store schema version and the small set
of write-path constants that every write surface must agree on.

Both ``store.py`` (the writer/migrator) and ``doctor.py`` (the health gate)
must agree on which schema version is "current". A stale copy in doctor.py
once caused every healthy v7 store to FAIL doctor's schema-version check
(issue #36, M11) because doctor hardcoded v5 while store shipped v7.

The same drift problem applies to the content cap and the allowed type/signal
enums: the CLI (``store.py``), the MCP server (``hermes-plugin/server``), and
the local Hermes provider (``hermes-plugin/__init__.py``) all validate against
these, and a hard-coded literal in any one path creates the asymmetries logged
in issue #37 (L7/L8). Keep them here so every consumer imports the same value
rather than re-typing it.

Keep this module dependency-free (stdlib only) and tiny so importing it has
no side effects — doctor.py and the hermes provider can import it without
pulling in store.py's 253 KB of writer logic, host-path resolution, or
env-var parsing.
"""

from __future__ import annotations

import json
import re
import time


# Namespace admission grammar (issue #166). Project and user values preserve
# legacy resolver keys, including later colons and internal spaces in local
# paths. The new fleet/host/agent/domain scopes are deliberately strict: one
# non-empty, whitespace-free, colon-free value after their prefix. Keep this
# dependency-free module as the sole source for writer, MCP, auth, and doctor
# validation so their admission rules cannot drift.
NAMESPACE_RE = re.compile(
    r"^(?:(?:project|user):.+|(?:fleet|host|agent|domain):[^\s:]+)$"
)

NAMESPACE_NEAR_MISS_RE = re.compile(
    r"^(global|userglobal|users:global|user\.global|global:user|user-global)$",
    re.IGNORECASE,
)


def has_namespace_control(namespace: str) -> bool:
    """Return whether a namespace contains C0 or DEL characters."""
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in namespace)


# ---------------------------------------------------------------------------
# Per-session convention counter value (issue #128, release 0.144.0)
#
# The ``meta`` rows ``hermes_convention_count_<session>`` (the live writer:
# storelib/cli.py cmd_hermes_convention; the live reader:
# hermes-plugin/hooks/zmem-hermes-verify.py) carry a canonical JSON value
# ``{"count": <int>, "last_seen": "<YYYY-MM-DDTHH:MM:SSZ>"}`` so the sweep
# can age-prune stale sessions. Pre-0.144.0 rows are bare decimal integers;
# they stay readable (legacy shape) and are upgraded in place on the next
# increment / retained-current-session sweep. Everything else is MALFORMED
# (parses as 0, retained by the pruner and counted ``unparseable``).
#
# hermes-plugin/hooks/zmem-hermes-verify.py keeps a LOCAL twin of
# ``parse_convention_count`` (``_parse_convention_count``) because the hook
# must run on a box where this module is not importable; a lockstep test
# (tests/test_meta_table_bound.py VerifyHookParityTest) pins the two equal
# over a value matrix. Change them together.
# ---------------------------------------------------------------------------

CONVENTION_COUNT_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _valid_convention_last_seen(value: object) -> bool:
    """True when last_seen is an exact canonical UTC timestamp string that the
    epoch parser can resolve. A JSON counter with a corrupt timestamp has no
    age evidence and must classify MALFORMED (retained by the pruner, counted
    unparseable) rather than parse as epoch 0 and be deleted as ancient —
    _parse_iso_to_epoch is total and cannot signal failure (impl-review
    rounds 1+2 finding 3: strptime alone ACCEPTS second=60, e.g.
    2026-11-06T18:00:60Z, which the epoch parser then resolves as 0.0 — the
    strftime round-trip catches every shape strptime normalizes)."""
    if not isinstance(value, str) or not value:
        return False
    import re as _re
    import time as _time
    if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        return False
    try:
        parsed = _time.strptime(value, CONVENTION_COUNT_TS_FORMAT)
    except ValueError:
        return False
    # strptime is POSIX-lenient: it accepts tm_sec 60/61 (leap seconds) and
    # normalizes overflow, and strftime renders them back verbatim — so the
    # round-trip alone cannot catch them, and _parse_iso_to_epoch resolves
    # such shapes to its 0.0 failure sentinel. Explicit range gates.
    if not (0 <= parsed.tm_hour <= 23 and 0 <= parsed.tm_min <= 59
            and 0 <= parsed.tm_sec <= 59):
        return False
    return _time.strftime(CONVENTION_COUNT_TS_FORMAT, parsed) == value


_ASCII_DIGITS_RE = re.compile(r"[0-9]+")


def classify_convention_count(value: object) -> str:
    """Classify a counter value: ``"json"`` (canonical shape), ``"legacy"``
    (bare non-negative ASCII decimal integer), or ``"malformed"`` (anything
    else, including JSON with a missing/wrong-typed ``count`` or a
    ``last_seen`` that is not an exact canonical timestamp).

    The legacy predicate is an explicit ASCII-decimal match, NOT
    ``str.isdigit()``: isdigit also admits non-decimal digit characters
    (e.g. ``'²'``) and over-limit digit strings whose ``int()`` raises
    (review round: a misclassification here made the pruner DELETE
    digit-shaped malformed rows the retention law protects)."""
    if value is None:
        return "malformed"
    text = value if isinstance(value, str) else str(value)
    stripped = text.strip()
    if _ASCII_DIGITS_RE.fullmatch(stripped):
        try:
            int(stripped)
        except ValueError:
            # ASCII digits but over CPython's int-string conversion limit:
            # malformed (retained), NOT legacy — the pruner deletes
            # non-current legacy rows, so anything classify calls legacy
            # must be int-parseable (review round).
            return "malformed"
        return "legacy"
    try:
        obj = json.loads(stripped)
    except (ValueError, TypeError, RecursionError):
        # RecursionError: a deeply nested JSON blob must degrade to
        # malformed, not escape the caller (review round).
        return "malformed"
    if not isinstance(obj, dict):
        return "malformed"
    count = obj.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return "malformed"
    if not _valid_convention_last_seen(obj.get("last_seen")):
        return "malformed"
    return "json"


def parse_convention_count(value: object) -> int:
    """The counter's integer count: canonical JSON ``count``, a legacy bare
    integer, or 0 for a malformed value. Twin: zmem-hermes-verify.py
    ``_parse_convention_count`` (keep byte-equivalent in behaviour)."""
    try:
        kind = classify_convention_count(value)
        if kind == "legacy":
            return int(str(value).strip())
        if kind == "json":
            return int(json.loads(str(value).strip())["count"])
    except (ValueError, TypeError, RecursionError):
        # Defensive: classify admits only values int()/json.loads can
        # resolve; a violation degrades to 0 rather than escaping into the
        # increment/sweep/hook callers (the documented malformed law).
        return 0
    return 0


def convention_count_last_seen(value: object) -> str | None:
    """The canonical JSON value's ``last_seen`` string, or None for legacy/
    malformed shapes (which carry no age evidence)."""
    if classify_convention_count(value) != "json":
        return None
    return str(json.loads(str(value).strip())["last_seen"])


def convention_count_value(count: int, now_iso: str | None = None) -> str:
    """Render the canonical JSON counter value (sorted keys, compact
    separators -- byte-stable for the sweep's byte-identity pins)."""
    if now_iso is None:
        now_iso = time.strftime(CONVENTION_COUNT_TS_FORMAT, time.gmtime())
    return json.dumps({"count": int(count), "last_seen": now_iso},
                      sort_keys=True, separators=(",", ":"))


def is_valid_namespace(namespace: object) -> bool:
    """Apply the common trimming, near-miss, control, and grammar rules."""
    if not isinstance(namespace, str):
        return False
    value = namespace.strip()
    if (not value or value == "*" or NAMESPACE_NEAR_MISS_RE.fullmatch(value)
            or has_namespace_control(value)):
        return False
    return bool(NAMESPACE_RE.fullmatch(value))


def normalize_content(s: str) -> str:
    """Canonical content form for exact-match dedup (#39 E4).

    Moved here (issue #63 review round) from ``storelib/schema._normalize_content``
    so the write path, the content_norm backfills, AND the ``fake`` embedding
    profile (``embed_profiles.fake_embed``, which hashes the canonical form of a
    text without importing the writer stack) all share ONE implementation instead
    of drifting copies of the same regex. Mirrors the former inline
    ``re.sub(r"\\s+", " ", s.strip().lower())`` at the dedup call sites.
    NOT a SQL GENERATED ALWAYS AS column — SQLite cannot replicate Python's
    Unicode-aware ``.lower()`` + ``\\s+`` collapse, so a DB-generated column
    would silently diverge and cause false-negative dedup misses.
    """
    return re.sub(r"\s+", " ", (s or "").strip().lower())


# Bumped by store.py's migration machinery; doctor.py reads it to decide
# pass/warn/fail. Edit HERE and both consumers stay in sync.
# v11 (issue #61): associative links (A-MEM lite) — the `memory_link` edge
# table + the `trust_score` column on `memory` (contradict −0.10 / corroborate
# +0.05, clamped [0,1]). Links are generated on every add/update, walked one
# hop at recall, inspectable via `links`/`contradict`, and round-tripped by
# export/ingest — not a dormant schema artifact.
# v12 (issue #64): Voyager-style usage-feedback counters — `applied_count` and
# `violated_count` on `memory` (both INTEGER NOT NULL DEFAULT 0). They are
# written ONLY by the explicit `store.py feedback --id --applied|--violated`
# CLI (storelib/write.py::feedback_memory); hooks, --no-bump recall, PreCompact,
# and Hermes prefetch never touch them (source-scan ratcheted by
# tests/test_feedback_promote.py). Ladder (SKILL.md, promote.py): applied>=3
# with violated==0 -> promote-eligible; a violated_count crossing to 2 applies
# a ONE-TIME TRUST_VIOLATION_FLOOR_DROP to trust_score (signal is never
# auto-changed). Round-tripped by export/ingest; doctor checks them.
# v13 (issue #65, 10.7): episodes as real storage — the `episode` container
# table (id, namespace, started_at, ended_at, summary_memory_id, token_count)
# plus the `episode_memory` membership table (composite PK). CLI: episode-open /
# episode-add / episode-close [--summary] / episode-list. Purely ADDITIVE to
# `memory` (no column changes). `episode` is NOT a member of ALLOWED_TYPES —
# it is a container, not a memory type. Round-tripped by export/ingest (kind
# discriminator); doctor reports counts (episode-tables check).
# v14 (issue #169 / #183 Wave A): additive evidence provenance side tables
# (`evidence`, `episode_evidence`, and `memory_evidence`). Their migration
# creates all three tables and advances the version in one transaction;
# init_db() deliberately does not pre-create them on an existing v13 store.
# v15 (issue #173): additive `memory_expiry` side table plus the `state`
# memory type. Same discipline — the DDL lives only in the versioned
# `_migrate_v15` branch so opening an existing v14 store cannot pre-create the
# table outside that transaction (see storelib/schema.py `_migrate_v15`).
# v16 (issue #175): entity kinds v2 — the `entity` table's CHECK widens from
# five to the twelve v2 kinds via a constrained-table rebuild (entity_v16
# copy/drop/recreate in `_migrate_v16`). NOT additive: a changed SQL constraint
# is not covered by the forward-compat window, so FORWARD stayed at 15 and a
# v15 client refused a v16 store until it upgraded (ZMEM_ALLOW_NEWER_SCHEMA=1
# is the operator override).
# v18 (issue #178, PR #382): the additive `event` memory type plus the
# `memory_occurrence` side table and range index — no `memory` column or
# constraint change.
#
# RENUMBERED 17 -> 18 at rebase time, and this is load-bearing rather than
# cosmetic. Sibling #385 (issue #179) merged first and already owns schema
# 17, but its `_migrate_v17` is STAMP-ONLY — it writes `meta.schema_version`
# and creates no table. Had this PR kept the number 17, its `if ver < 17`
# guard would be FALSE on every store a released 0.107/0.108 client had
# already stamped, so `memory_occurrence` would never be created while
# `ALLOWED_TYPES` accepted `event`, and the first `add --type event` would
# die on `no such table`. It is worse under the other resolution: had this
# PR's `_migrate_v17` lost the conflict, the table would be absent from
# FRESH inits too, making the crash universal. Two incompatible meanings for
# one integer is the exact hazard the version gate exists to prevent.
# main's own note on this file anticipated it: "if it merges first, this
# PR's stamp renumbers to 18 at rebase time".
#
# The v17 STAMP (PR #385, issue #179) keeps its own rationale: old clients
# cannot be fixed from that PR and would POISON themselves on `entity_card`
# rows (executed at base: an old client's type_preference raises and its
# hooks fail SILENT — a fleet-wide memory blackout once any newer host runs
# a cadence sweep), so SUPPORTED advanced while FORWARD deliberately STAYED
# at 15 to make those clients refuse loudly instead. ZMEM_ALLOW_NEWER_SCHEMA=1
# is the operator stopgap. This v18 bump follows the same discipline: it is
# ADDITIVE, so FORWARD_COMPAT reopens to 18 and a maintenance client that
# raises only its FORWARD keeps working with a one-time NOTICE, while every
# deployed client still on FORWARD 15 refuses the migrated store until it is
# updated — see the CHANGELOG operator note.
# v21 (issue #738) adds memory.path_pattern and applied_ops.changed. An older
# client that writes would lose a pattern on update, export and import, so the
# deployed clients must refuse a v21 store; only a maintenance release that
# keeps the column may raise its FORWARD ceiling.
SUPPORTED_SCHEMA_VERSION = 21

# Forward-compat window (issue #65 follow-up): a client refuses a store whose
# schema_version exceeds its SUPPORTED_SCHEMA_VERSION. For ADDITIVE-ONLY bumps
# (new side tables/indexes, no `memory` column or constraint changes) an older
# client's SQL is fully valid on the newer store, so refusing just bricks it
# until it updates. A maintenance release of an older line may therefore raise
# THIS constant (never SUPPORTED) to the additive version: memory read/write
# keeps working and only the newer-only features are unavailable. Between
# SUPPORTED and FORWARD_COMPAT the client prints a one-time stderr NOTICE and
# proceeds; above FORWARD_COMPAT it still refuses (ZMEM_ALLOW_NEWER_SCHEMA=1
# overrides, at the operator's own risk).
# v20 adds a defaulted memory column and trigger. A maintenance client must
# independently verify its own SQL before raising its ceiling; deployed v19
# clients still refuse v20 stores.
FORWARD_COMPAT_SCHEMA_VERSION = 21
# (PR #385 review F-1, 2026-10-18) held FORWARD at 15 across the v17 bump
# because that bump was STAMP-ONLY, not additive: there was nothing an older
# client could safely do with a v17 store, so it had to refuse loudly. This
# v18 bump IS additive (a new side table plus a new enum member that the
# old clients never select), so the forward-compat window reopens to 18 and a
# maintenance client that raises only FORWARD keeps reading and writing with
# a one-time NOTICE. Clients still on FORWARD 15 — every 0.10x-era install —
# refuse the migrated store until updated, which is the intended loud
# upgrade-required outcome.

# v12 (issue #64): one-time trust_score reduction applied when a row's
# violated_count crosses to 2 (the promote ladder's "violated" tier). Clamped
# at 0.0 like every trust delta; signal is deliberately untouched (feedback is
# a usage signal, not a provenance change). Documented in SKILL.md §promote.
TRUST_VIOLATION_FLOOR_DROP = 0.15

# The meta-table key under which the version is stored in the store.
SCHEMA_VERSION_KEY = "schema_version"

# Maximum content length accepted by every write path (CLI add, MCP add, local
# Hermes add, ingest). All surfaces reject content over this cap rather than
# silently truncating it (#36 M17 unified the cap; #37 L8 made the local Hermes
# path enforce it). Edit HERE and every consumer stays in sync.
MAX_CONTENT_CHARS = 65536
MANAGED_EMBEDDING_MARKER_PREFIX = "zmem-space-v1:"

# Largest per-row state revision (`memory.state_rev`, schema v20) any lane
# accepts. A revision is stored in a SQLite INTEGER column, so a larger value
# cannot be stored: the JSONL wire validator and the dataset import both
# refuse it as malformed here rather than letting it overflow at bind time.
STATE_REV_MAX = (1 << 63) - 1

# Issue #98 cross-project hazard tier. The tier is precision-gated: a foreign
# project:* row is admitted only when its grounded signal is one of these four
# (signals that saw the lesson actually work or actually fail), and the running
# operation's derived ops tokens whole-token-intersect the hazard-verb set
# (ops_tokens._HAZARDOUS_SUBS by default; override via CROSS_PROJECT_HAZARD_VERBS_ENV).
# CROSS_PROJECT_MAX is the hard per-call cap — cross rows never consume project or
# global slots and the tier ships NO data copy (the store row is rendered in place
# with its source namespace). Surface policy lives in recall.cross_project_surface_enabled.
CROSS_PROJECT_SIGNALS = ("test", "compile", "lint", "reviewer")
CROSS_PROJECT_MAX = 2
CROSS_PROJECT_ENV = "ZMEM_CROSS_PROJECT"
CROSS_PROJECT_HAZARD_VERBS_ENV = "ZMEM_CROSS_PROJECT_HAZARD_VERBS"

# Memory `type` enum. All write surfaces validate against this tuple.
# v9 (#59): `decision` and `constraint` are first-class shipped types.
# v15 (#173): `state` carries injection-expiry metadata in the `memory_expiry`
# side table. It rides in the BASE tuple unconditionally (not via the #137
# `allowed_types()` observation seam) — its gate is the taxonomy decision,
# already resolved, so `allowed_types()` returns it on both branches.
# #179 (Workstream K PR 8): `entity_card` joins as the 8th type — the #172
# taxonomy decision REJECTED it, and the #179 workstream contract reverses
# that decision (the #175 kinds precedent: the RFC map is a frozen record,
# not a veto). It is a CARD-REFRESH-ONLY type: no interactive add surface
# (CLI `add --type`, Hermes/MCP add tools, jsonl ingest) may create it —
# card rows are born only through `refresh_entity_card` (the
# `entity-card build|refresh` CLI and the organize cadence sweep). A card is
# an ordinary `memory` row keyed by `source_ref=card:<entity_id>`; the v17
# STAMP (PR #385 review F-1/PRR-006, 2026-10-18) exists purely so pre-0.107
# clients refuse the store loudly instead of silently blacking out on the
# new type — see SUPPORTED_SCHEMA_VERSION above.
# `event` joins as the 9th type (#178) — the two sides of this merge each
# claimed the 8th slot, and resolving either way alone would have deleted a
# SHIPPED type from the write vocabulary (and, on the read side, made every
# older client's `type_preference` raise). The union is the only resolution
# that leaves both features working.
ALLOWED_TYPES = ("fact", "lesson", "convention", "preference", "decision", "constraint", "state", "entity_card", "event")

# #179: the reserved card watermark tag prefix. The card refresh path stores
# `entity_card_sha256=<hex>` (SHA-256 over the card's exact UTF-8 content
# bytes) as the card row's tag; every ordinary write path rejects any tag
# carrying this prefix BEFORE mutation (write.py), so a watermark can only
# be minted by the refresh path that recomputed it.
ENTITY_CARD_WATERMARK_PREFIX = "entity_card_sha256="

# #179: card sweep configuration (entity.py card_config_from_env). Defaults
# for the qualifying threshold and the per-card provenance cap; the env vars
# are the operator overrides (a present empty/non-integer/zero/negative
# value is refused before any card write starts).
CARD_MIN_MENTIONS_DEFAULT = 5
CARD_TOP_N_DEFAULT = 8
CARD_MIN_MENTIONS_ENV = "ZMEM_CARD_MIN_MENTIONS"
CARD_TOP_N_ENV = "ZMEM_CARD_TOP_N"

# v18 (#178): `event` rows carry occurrence time in the
# `memory_occurrence` side table (occurred_start/occurred_end/mentioned_at);
# the temporal recall arm selects by occurrence overlap. The Hermes/MCP add
# surfaces deliberately do NOT advertise it (they take no occurrence
# endpoints — the #173 `state` precedent; see hermes _ADDABLE_TYPES).
# v15 (#173): `state` rows declare HOW they expire (class) and WHEN
# (inject_until, stored in `memory_expiry`). Three classes, each a default TTL
# in days and an operator env override. The env var NAME is what the validation
# error names (state_expiry.state_expiry_days reads it); a missing variable
# falls back to the default, a non-positive or non-decimal value is refused.
STATE_EXPIRY_CLASSES = ("endpoint", "setting", "metric")
STATE_EXPIRY_TTL_DAYS = {"endpoint": 30, "setting": 90, "metric": 14}
STATE_EXPIRY_ENV = {
    "endpoint": "ZMEM_STATE_ENDPOINT_DAYS",
    "setting": "ZMEM_STATE_SETTING_DAYS",
    "metric": "ZMEM_STATE_METRIC_DAYS",
}

# Types the token-budget admission policy PROTECTS from dropping (issue #65,
# 10.9): decision/constraint rows are never dropped to stay under
# ZMEM_INJECT_TOKEN_BUDGET — they are the store's commitments, not trivia.
# Read by storelib/inject.py (soft import) so the policy has one source.
PROTECTED_INJECT_TYPES = ("decision", "constraint")

# Score-margin admission control (issue #182, Workstream M PR 1).  The
# threshold is deliberately opt-in: zero preserves the pre-margin injection
# behavior, while operators can roll out the documented 0.05 threshold via
# ``ZMEM_INJECT_MARGIN`` without changing the schema.
INJECT_MARGIN_ENV = "ZMEM_INJECT_MARGIN"
INJECT_ABSTAIN_ENV = "ZMEM_INJECT_ABSTAIN"
INJECT_RECEIPT_WEIGHTING_ENV = "ZMEM_INJECT_RECEIPT_WEIGHTING"
INJECT_MARGIN_DEFAULT = 0.0

# Memory `signal` enum. All write surfaces validate against this tuple. Ordered
# roughly by trustworthiness (test/compile/lint > reviewer/user > none).
ALLOWED_SIGNALS = ("test", "compile", "lint", "reviewer", "user", "none")

# Memory `taint` enum (issue #59, 4.7). The provenance/trust rank of a row's
# ORIGIN. There is deliberately NO fourth rank: an unknown taint value is
# refused at every write surface rather than coerced. Rank order is
# trusted_internal < untrusted_tool < untrusted_web (see TAINT_RANK). A row's
# taint is worst-of'd forward through lineage (update re-creation, consolidate
# absorb); a tombstone (supersede/invalidate) preserves the row's taint — a
# tombstone creates no new row, so there is no incoming taint to merge.
ALLOWED_TAINTS = ("trusted_internal", "untrusted_tool", "untrusted_web")

# Numeric rank for worst-of propagation. A worse taint strictly dominates a
# better one when two line items meet (update re-creation, consolidate absorb).
TAINT_RANK = {"trusted_internal": 0, "untrusted_tool": 1, "untrusted_web": 2}

# Entity `kind` enum (issue #60, 5.1; v2 expansion issue #175). Deliberately
# small and deterministic — no LLM in the extraction path. The v2 vocabulary
# keeps the five original kinds in place and order, then adds the seven kinds
# the taxonomy RFC measured (host, service, model, repo, file, command,
# error_class) before the `other` fallback. `person` is NEVER auto-DETECTED —
# it can only be created via an explicit `entity:person:Name` tag, and no
# write path auto-merges entities as a side effect (review PRR-014, PR #454:
# the EXPLICIT merge surfaces are entity-merge — manual, --confirm-gated,
# kind-mismatch-refusing — and reconcile-entity-aliases --apply, whose
# dry-run previews every merge; a legacy `other:person:Name` row can merge
# into a person entity through that explicit reconcile). Deterministic
# classification rules for the new kinds belong to issue #176; this tuple is
# only the shared vocabulary.
ENTITY_KINDS = (
    "person", "project", "tool", "preference",
    "host", "service", "model", "repo", "file",
    "command", "error_class", "other",
)

# Signals that make a NEW write default to trusted_internal (human-authored /
# closeout / grounded evidence). Any other signal (`none` — an agent's
# self-opinion) defaults the new row to untrusted_tool. This is the single
# store-side derivation stored in storelib/write._default_taint_for_signal —
# the CLI and ingest surfaces share it directly. The REMOTE agent surfaces
# (Hermes/MCP) deliberately do NOT: plan M5 pins their default to an explicit
# untrusted_tool (an agent write is ungrounded self-opinion unless the caller
# claims more), and they pass an explicit --taint only when marking e.g. a
# web fetch (PR-review PRR-N wording fix).
TAINT_TRUSTED_SIGNALS = frozenset({"test", "compile", "lint", "reviewer", "user"})


def validate_taint(value: str) -> str:
    """Return `value` if it is a known taint rank, else raise ValueError.

    Every writer that accepts a user/remote-supplied taint must call this (or
    constrain to ALLOWED_TAINTS via argparse choices) FIRST — an unknown taint
    value is refused, never silently coerced (issue #59, 4.7).
    """
    if value not in TAINT_RANK:
        raise ValueError(
            f"taint must be one of: {', '.join(ALLOWED_TAINTS)}"
        )
    return value


def worse_taint(a: str, b: str) -> str:
    """The worse of two taint ranks (the least trustworthy provenance).

    A row's provenance is only as good as its least-trustworthy contributor:
    on update re-creation and consolidate absorb, the surviving row's taint is
    the worst of the two merged sources (issue #59, 4.7). Unknown inputs are
    impossible by construction (every writer validates first), but an unknown
    value degrades to the WORST rank for fail-closed safety rather than
    silently upgrading trust.
    """
    ra = TAINT_RANK.get(a, 2)
    rb = TAINT_RANK.get(b, 2)
    return a if ra >= rb else b

# Inject-floor constants for hook surfaces (issue #58, 3.8). These
# thresholds are intentionally distinct: each reflects a different surface's
# precision-vs-coverage tradeoff. They are env-overridable; see
# storelib/cli.py for the env names. Document each in SKILL.md so
# operators understand which floor their hook currently applies (the
# recall-path floors including the #115 trust floor live in the block
# below; SKILL.md's floor table covers all of them).
#
#  - PROMPT (0.25): `recall` default. The default confidence floor for
#    FTS/vec recall. Anything below this is dropped before scoring.
#  - RECENT (0.5): `recent` default. The admin-pull floor for
#    SessionStart / subagent recall. Tighter because the surface is
#    "high-confidence recent material", not "query-best match".
#  - GATE_NONE (0.4): hook selective-inject gate. signal=none rows must
#    clear this floor to ride along with a high-signal match. The gate has no
#    type-relax branch (issue #59 ships `decision`/`constraint` as ordinary
#    types; they are judged only by signal/confidence like every other type).
INJECT_FLOOR_PROMPT_DEFAULT = 0.25
INJECT_FLOOR_RECENT_DEFAULT = 0.5
INJECT_FLOOR_GATE_NONE_DEFAULT = 0.4

# Per-lane relevance floors (issue #113, Workstream C PR 2): the injection
# gate now also judges WHETHER A ROW IS RELEVANT, not only whether it is
# trusted. Recall attaches one value per lane to every query-matched row:
#   lex — (matched normalized terms / total) x (row |bm25| / pool-best |bm25|),
#         counted ONLY when the row matches >= 2 distinct terms or covers all
#         of them (one shared generic token is not relevance — the measured
#         "git status" failure shape)
#   cos — embedding cosine of the query vs the row (0..1), when a lane value
#         exists
#   ent — entity-lane relevance proxy (matched / total matched entities)
# A lane with a present value must clear its floor; an ABSENT lane (None)
# is exempt (query-less surfaces, link-expansion rows, model-absent cos).
# Calibrated on the committed injection gold (fake-embedder profile):
# 0.30 / 0.50 / 0.50 separates every labeled positive from every negative.
INJECT_FLOOR_LEX_DEFAULT = 0.30
INJECT_FLOOR_COS_DEFAULT = 0.50
INJECT_FLOOR_ENT_DEFAULT = 0.5
# Issue #136: the graph-seed arm's relevance lane is the best entry-edge
# score, so its floor mirrors LINK_THRESHOLD (0.75) — the same bar the write
# path already requires before it will call two rows "related". Auto-generated
# edges clear it by construction; a curated sub-threshold edge measures below.
INJECT_FLOOR_GRAPH_DEFAULT = 0.75

# user:global tier floor (issue #235): on gated passive moments (pretool and
# subagent — hooks' posttoolbatch maps to pretool store-side) a global-tier
# injection candidate whose MAX measured lane sits below this floor is
# withheld and its slot returns empty rather than being backfilled. The
# generic per-lane floors above judge EVERY tier; a generic-token-overlap
# global row can clear the 0.30 lex floor while being irrelevant to the
# operation, so the reserved global slot gets its own, higher bar. A global
# candidate with NO measured lane (query-less recent pulls) keeps the
# relevance gate's not-measured exemption — never withheld by this floor.
# 0.0 disables (relevance values are >= 0, so nothing is ever below it).
INJECT_FLOOR_USER_GLOBAL_DEFAULT = 0.5

# Trust floor (issue #115, Workstream C-4): the v11 contradiction ledger
# (links.py adjust_trust: one distinct `contradicts` event = -0.10, clamped
# to [0.0, 1.0]) was invisible at recall — a row contradicted ten times kept
# injecting on its original confidence. The selective-inject gate now
# hard-drops rows whose trust_score sits below this floor, and compute_score
# multiplies the composite by trust_score above it (identity at the schema
# default 1.0, so uncontradicted rankings are byte-identical). Conservative
# start: 0.2 means EIGHT distinct contradicts (1.0 - 8x0.10) still inject;
# nine or more (trust <= 0.1) hard-drop from the passive lane. A single
# contradiction (0.9) only discounts ranking — the row stays retrievable by
# explicit recall/search, which never run the gate.
#
# violated_count participation (decided for E-5, issue #124): trust_score is
# the SINGLE read-side ledger input. violated_count participates only
# THROUGH trust_score — today via feedback_memory's one-time
# TRUST_VIOLATION_FLOOR_DROP at violated_count==2; when #124 starts
# recording violations automatically it must apply trust DELTAS to this same
# column (weights stated and gold-tested there), never become a second
# independent ranking/gate input.
INJECT_FLOOR_TRUST_DEFAULT = 0.2

# Signals considered GROUNDED (trusted) by the hook selective-inject
# gate (issue #58, 3.8): rows with these signals clear the PROMPT floor
# (0.25); rows with any other signal — in practice only `none`, the
# agent's self-opinion — must clear the tighter GATE_NONE floor (0.4).
# Matches the signal hierarchy: test/compile/lint > reviewer/user > none.
INJECT_GROUNDED_SIGNALS = frozenset({"test", "compile", "lint", "reviewer", "user"})

# Env var names for the floors above. Centralised so the helper and the
# doc reference the same string.
INJECT_FLOOR_PROMPT_ENV = "ZMEM_INJECT_FLOOR_PROMPT"
INJECT_FLOOR_RECENT_ENV = "ZMEM_INJECT_FLOOR_RECENT"
INJECT_FLOOR_GATE_NONE_ENV = "ZMEM_INJECT_FLOOR_GATE_NONE"
INJECT_FLOOR_LEX_ENV = "ZMEM_INJECT_FLOOR_LEX"
INJECT_FLOOR_COS_ENV = "ZMEM_INJECT_FLOOR_COS"
INJECT_FLOOR_ENT_ENV = "ZMEM_INJECT_FLOOR_ENT"
INJECT_FLOOR_GRAPH_ENV = "ZMEM_INJECT_FLOOR_GRAPH"
INJECT_FLOOR_TRUST_ENV = "ZMEM_INJECT_FLOOR_TRUST"
INJECT_FLOOR_USER_GLOBAL_ENV = "ZMEM_INJECT_FLOOR_USER_GLOBAL"

# Closed reason set for silent inject decisions (issue #87 / #85 direction 1).
# When a passive surface (--no-bump) injects nothing, it names WHICH gate fired
# instead of always blaming "the inject bar":
#   empty-pool  — retrieval returned zero candidate rows (query construction /
#                 corpus coverage; the #85 field failure mode)
#   omitted     — rows existed but every one was dropped by the passive
#                 injection-risk/untrusted_web filter (envelope omitted > 0)
#   below-bar   — rows reached the hook selective-inject gate and none passed
#                 the TRUST gate (signal/confidence)
#   budget-drop — the gate passed rows but the inject token budget emptied
#   below-relevance (issue #113) — at least one row passed the trust gate but
#                 EVERY query-matched candidate failed a per-lane relevance
#                 floor: "nothing relevant", distinct from below-bar's
#                 "nothing trusted" so the #94 report can separate the two.
#   hub-unreachable / snapshot-expired (issue #290, T-11) — the remote-mode
#                 degrade pair: the hub could not be contacted and no valid
#                 snapshot existed (hub-unreachable, the T-08 transport
#                 token joined to the closed tally), or a snapshot existed
#                 but its 72 h window had passed (snapshot-expired, the AC2
#                 broker-log reason). Remote-mode producers only; the
#                 classifier never emits either.
# The hook body, Hermes session_start, and the MCP twin import this tuple as
# the single source (PRR-017 discipline). Do not invent extra reasons.
# Closed attribution vocabularies for passive injection decisions (issue #153,
# Workstream G).  These are wire values, not presentation labels: every
# producer, parser, and report must use the same order and spelling.  ``expired``
# names an eligible pool drained by the live-expiry gate (issue #174).
INJECT_LANES = ("claude", "codex", "zcode", "deepseek",
                "hermes-provider", "hermes-compat")
INJECT_MOMENTS = ("session_start", "user_prompt", "pretool", "subagent",
                  "precompact")
INJECT_SILENT_REASONS = (
    "empty-pool", "omitted", "below-bar", "budget-drop", "below-relevance",
    "already-delivered", "expired", "hub-unreachable", "snapshot-expired",
)

# Success-line reason (not a silent reason): logged alongside status=injected
# so every zmem-hook log line carries a reason= field.
INJECT_REASON_INJECTED = "injected"

# Kill-switch reason (issue #110 / P0-5), also not a silent reason: written
# ONLY by the ZMEM_INJECT=0 short-circuit on a passive surface, never by
# silent-reason classification — it names an operator choice, not a
# retrieval/gate/budget fact. Deliberately kept OUT of
# INJECT_SILENT_REASONS so the classifier's closed set stays untouched.
INJECT_REASON_DISABLED = "disabled"

# Pretool admission shortcut. No retrieval or silent-pool classification ran.
INJECT_REASON_CHEAP_READ = "cheap-read"

# Vec0 KNN over-fetch factor (issue #58, 3.1). Default 8; the recall path
# over-fetches by this factor before namespace-filtering so a foreign
# namespace cannot dominate same-namespace slots. Consolidate uses its
# own escalation loop with a 500-row cap and is unaffected by this knob.
ZMEM_VEC_NS_OVERFETCH_DEFAULT = 8
ZMEM_VEC_NS_OVERFETCH_ENV = "ZMEM_VEC_NS_OVERFETCH"

# ---------------------------------------------------------------------------
# #172 observation-type gate (consumed by issue #137's belief heads).
# ---------------------------------------------------------------------------
# The recorded #172 decision lives in evidence/gates/172-observation.json as
# EXACTLY one of these two byte strings. Any other content — missing file,
# malformed JSON, an unknown value — reads as "reject", the conservative
# branch: virtual belief heads exist, ALLOWED_TYPES is unchanged. The
# decision itself belongs to the #172 taxonomy RFC; flipping it is a one-line
# artifact edit plus this module's accept branch, both covered by
# tests/test_belief_heads.py::test_observation_type_follows_gate_decision.
OBSERVATION_GATE_ACCEPT = b'{"observation":"accept"}\n'
OBSERVATION_GATE_REJECT = b'{"observation":"reject"}\n'
OBSERVATION_GATE_PATH = ("evidence", "gates", "172-observation.json")


def _observation_gate_default_path():
    # parents[3] reaches the repository/plugin root from
    # <root>/skills/memory/scripts/schema_meta.py — the same convention the
    # sibling operator scripts use (doctor.py, drift.py). parents[2] stops
    # at skills/ and misses evidence/gates/ entirely (Copilot review round).
    from pathlib import Path

    return Path(__file__).resolve().parents[3].joinpath(*OBSERVATION_GATE_PATH)


def observation_gate_decision(path=None) -> str:
    """Read the recorded #172 decision: "accept" or "reject".

    The reader is a PURE per-call function (no caching) so tests can patch
    the decision seam. The committed artifact carries exact LF bytes; the
    reader also tolerates a CRLF-terminated copy (any file written through a
    Windows text-mode translation) — anything that is not exactly this
    decision payload is "reject".
    """
    gate = path if path is not None else _observation_gate_default_path()
    try:
        data = gate.read_bytes()
    except OSError:
        return "reject"
    text = data.decode("utf-8", errors="replace").strip()
    if text == '{"observation":"accept"}':
        return "accept"
    return "reject"


def allowed_types() -> tuple:
    """Effective memory-type vocabulary: ALLOWED_TYPES plus `observation`
    ONLY when the recorded #172 decision is accept. ALLOWED_TYPES itself is
    never mutated, so the reject branch (the recorded decision) keeps every
    sync/write surface byte-identical to pre-#137 behavior."""
    if observation_gate_decision() == "accept":
        return ALLOWED_TYPES + ("observation",)
    return ALLOWED_TYPES
