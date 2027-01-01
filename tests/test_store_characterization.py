"""CLI characterization suite for the store.py → storelib split (issue #57, 2.1).

Freezes two kinds of pre-split behavior so the refactor MUST stay green:

1. Public CLI surface — structural assertions on `store.py --help` and each
   subcommand's `--help`: KNOWN_SUBCMDS must all appear in root help; each
   subcommand's --help must mention its name, include `usage:` and
   `options:` sections, and expose at least one flag. If a subparser
   disappears, gets renamed, or a flag/required-arg changes, the assertion
   fires. (We do NOT hash rendered help text: argparse HelpFormatter's
   wrap/blank-line placement differs across Windows/Linux Python 3.11
   runners even at a fixed COLUMNS=100 and cannot be normalized into a
   stable cross-platform hash. The structural surface IS the CLI
   contract; the rendered text is presentation.)

2. Deterministic data output — on a fixed, seeded fixture store (rebuilt by
   `tests/fixtures/store_builder.py`, model-absent), the stdout of `stats`,
   `list`, `recall --json` and `export-jsonl` is hashed. `stats` embeds the
   resolved store path, models dir, and embedding-availability reason (all
   env-dependent), which are normalized to sentinels before hashing;
   `list/recall/export` carry only stored data, which the builder pins to
   fixed timestamps.

Run: `python tests/test_store_characterization.py` (no pytest required).
Model-absent by construction.

Rebasing (only when behaviour intentionally changes): set ZMEM_CHAR_RECORD=1
and the test prints the current data_sha snapshot JSON to stderr instead of
asserting. Help-surface hashes are no longer frozen (see note above).
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import store_builder as builder  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
PYTHON = sys.executable

sys.path.insert(0, str(SCRIPTS_DIR))
from schema_meta import SUPPORTED_SCHEMA_VERSION  # noqa: E402

RECORD = os.environ.get("ZMEM_CHAR_RECORD") == "1"

# Width-insensitive whitespace / time / path normalizers used by _norm and
# _norm_stats. Compiled at import so the freeze is deterministic across
# argparse HelpFormatter widths (which read shutil.get_terminal_size()),
# wall-clock relative durations, and OS path separators in `models_dir=...`.
_WS_RE = __import__("re").compile(r"  +")          # 2+ spaces -> single space
_RE_AGO = __import__("re").compile(r"\b\d+[dhs] ago\b")
_RE_MODELS_DIR = __import__("re").compile(r"models_dir=[^\s)]+")
_RE_EMBED_STATUS = __import__("re").compile(r"embeddings=[^\n]+")

# Frozen pre-split snapshots. Compute via ZMEM_CHAR_RECORD=1 (see RECORD mode).
# Captured from the behavior-identical split (verified byte-identical to
# pre-split `ddce432` store.py) on 2026-08-22.
#
# "recall" and "export_jsonl" were RE-CAPTURED on 2026-08-24 for issue #59
# (schema v9) — twice: once when the shipped surfaces gained the v9 lineage
# fields (recall --json result dicts and export-jsonl rows now carry
# `valid_until` / `update_of` / `taint`, plan S3), and again after the
# swarm-pr-review round fixed the fixture (PRR-Q: `_pin_timestamps` used to
# stamp a past `valid_until` onto LIVE rows, whose "never expires" marker is
# the empty string; live rows now keep `''` per the live <=> empty-valid_until
# invariant). `stats` and `list` are byte-identical to their pre-v9 freeze.
#
# "recall" was RE-CAPTURED AGAIN on 2026-08-24 for issue #60 (schema v10):
# every recall row now carries the `entities` card list, and the pinned query
# ("python insertion") legitimately fires the new third RRF lane + MMR
# re-order on the fixture's tagged rows (the fixture builder adds
# `python,language`-tagged rows, so alias `python` matches). Fixture
# invariants re-checked before this freeze: live rows keep valid_until=''
# (the PRR-Q invariant), and the fixture rows/timestamps are unchanged —
# only the shipped recall surface changed. `stats`, `list`, and
# `export_jsonl` are byte-identical to their pre-v10 freeze (entities are
# deliberately NOT part of the export contract).
#
# NOTE on help surfaces: the argparse HelpFormatter renders wrapping, blank-line
# placement, and indentation from a combination of terminal width and
# Python-platform internals that we cannot fully normalize across Windows /
# Linux runners (multiple normalization strategies — CRLF collapse, COLUMNS
# pinning, block-collapse, line-collapse, whitespace runs — still produce
# platform-divergent bytes for `argparse --help`). The CLI contract is the
# *structural* surface (which subcommands exist, which flags each takes, that
# `--help` exits 0 and mentions the subcommand), not the rendered text. The
# help tests below therefore use structural assertions on KNOWN_SUBCMDS +
# per-subcommand flag presence, NOT a text hash. Data surfaces (stats/list/
# recall/export-jsonl) ARE stable across platforms with the normalizers in
# this file and keep their hash freeze.
DATA_SHA = {
    # RE-FROZEN 2026-09-21 for issue #124 (release 0.58.0): stats gains the
    # "feedback (live):" section (AC8) and recall --json row dicts gain
    # integer applied_count/violated_count (AC7). Dual-tree strip-compare
    # proved SHAPE_ONLY_DRIFT (base 7923101 sha 641ee074/11ac804e anchors
    # reproduced; bodies equal after stripping the two new keys).
    # RE-FROZEN for issue #558 (PR #600): stats gains the "embedding revisions
    # (live):" per-revision census. Only the stats pin moved.
    "stats": "4387ab6e0a57f3fdd2be9c93c71fd93b3c9c98b0504ad98f38c5066f78f88db3",
    "list": "c2e285928d3ee75154a12e4a61947d6793d3bc8f55edb0b3319e73ff4b75a598",
    # RE-CAPTURED for v10 (issue #60): recall rows gained the `entities`
    # card key (see freeze note above). RE-CAPTURED AGAIN on 2026-08-25 for
    # the scoring-clock seam: composite `_score` embeds wall-clock recency,
    # so the 4-decimal rounded value drifted past its rounding boundary
    # ~every few days and flipped this hash on a DAY boundary with zero code
    # change (a latent time bomb since the freeze's inception — not a v10
    # regression). The suite now pins ZMEM_TEST_NOW to the fixture sentinel
    # (_run_env), making the surface time-invariant; stats/list/export_jsonl
    # are clock-independent and stay byte-identical to their prior freezes.
        # v13 (issue #65, 10.8): recall --json re-captured for the read
    # ENVELOPE ({"results", "count", "omitted", "injection_risk",
    # "tokens_used", "tokens_budget"}); the rows inside are unchanged.
    # issue #113: relevance composition changed scores -> hash updated.
    # Recall relevance is now the lane-max (lexical coverage-x-rank-ratio /
    # cosine / entity) feeding compute_score directly instead of the
    # saturating ar/(1+ar) back-solve, so the fixture rows' `_score` values
    # (and their order at the top-5 boundary) legitimately moved.
    # stats/list/export_jsonl are byte-identical to their prior freezes.
    # issue #171 (release 0.71.0): non-injection recall --json rows gained
    # `evidence_ids` for the new association read surface. A dual-tree capture
    # at #170 head 6223a42 and #171 head 38ec242 proved that removing exactly
    # `evidence_ids` from the parsed #171 envelope reproduces the #170 parsed
    # envelope; both compact sorted-key JSON documents hash to
    # 450880a08e8636732bfaa0e2a75d69bbbb46fb475e647d7049ca9dc856995f65.
    # Feedback pagination adds an explicit `evidence_ids_truncated` boolean to
    # every row (false unless the bounded lookup found a 257th association).
    # The new raw recall hash is 2c59b0f4...; stripping only that key from the
    # current parsed output reproduces the prior #171 freeze b0625e5b...,
    # proving recall content, score, order, and all #183 fields are unchanged.
    # stats/list/export_jsonl remain unchanged.
    # issue #115: recall rows gained the `trust_score` key — the row data
    # the inject gate and compute_score now read. RE-CAPTURED 2026-09-07 via
    # ZMEM_CHAR_RECORD=1: ONLY the recall surface moved; stats/list/
    # export_jsonl are byte-identical to their prior freezes. The fixture
    # rows are uncontradicted (trust_score = 1.0 schema default), so the
    # `_score` values and ordering are unchanged — compute_score's trust
    # factor is the identity at 1.0 (pinned by tests/test_trust_recall.py);
    # the hash moved because the rows carry the new key.
    # issue #136 (review round, 2026-09-09): recall rows gained TWO keys —
    # `_rel_graph` (the graph arm's measured lane, None for every row the
    # arm did not contribute; now ALWAYS present so the lane schema is
    # uniform) and `_graph_arrival_only` (the telemetry-exclusion marker
    # behind the #114 law for graph-only rows). VERIFIED before this
    # re-capture: capturing the same surface at the PR head (2195fdb) and
    # stripping exactly these two keys from the new output reproduces the
    # prior freeze's parsed rows byte-for-byte (old == new_after_strip) —
    # no `_score`, ordering, or content change on this link-free fixture
    # (the graph lane joins the lane-max at None, which max() ignores).
    # stats/list/export_jsonl are byte-identical to their prior freezes.
    # v17 (issue #178, 2026-10-18): the NON-for-injection recall --json
    # envelope gained the additive top-level `arms` map (the per-arm
    # pre/post/cap accounting the for-injection and explain envelopes
    # already carried; issue Design 6 "Normal recall and explain JSON arm
    # maps always contain temporal:..."). VERIFIED before this re-capture:
    # capturing the same surface at base a3e7517 (hash 2c59b0f4…) and at
    # this head, then stripping exactly the `arms` key from the head's
    # PARSED envelope, reproduces the base parsed document exactly (same
    # envelope keys, same scalars, every row identical) — no `_score`,
    # ordering, or content change. stats/list/export_jsonl are
    # byte-identical to their prior freezes.
    # 2026-10-18 (issue #178 round-5): recall rows gained the additive
    # _temporal_arrival_only key -> b1913cd1 (head minus that key
    # reproduces the round-2 aeab5282 pin; reviewer strip-probe).
    "recall": "b1913cd1b6ba8eab0f46a91c68b2a69f079f2457649e699958e13a98573df047",
    # v11 (issue #61): export-jsonl re-captured ONLY for the two new row keys
    # (`trust_score`, `links`) — stripping exactly those keys from the new
    # output reproduces the v10 freeze 8552767c… byte-for-byte (verified at
    # re-capture time). recall/list/stats are UNCHANGED: the fixture builder
    # disables auto-linking (ZMEM_LINK_THRESHOLD=1.01), so the frozen
    # surfaces stay pre-v11-identical.
    # v12 (issue #64): re-captured ONLY for the two new row keys
    # (`applied_count`, `violated_count`) — stripping exactly those keys from
    # the new output reproduces the v11 freeze 2239fcd9… byte-for-byte
    # (verified at re-capture time). The recall SELECT lists DID gain the two
    # columns (recall.py _fetch_by_ids / _recall_one_tier), but the recall
    # --json OUTPUT dict is a hand-built literal that does not emit them
    # (only get --json's SELECT * does, by design) — so the recall hash is
    # unchanged. list never selected the counters and stats never aggregated
    # them, so their hashes are unchanged too.
        # v13 (issue #65, 10.7): re-captured for the `kind` discriminator on
    # memory rows (the fixture store has no episodes, so no episode
    # records are emitted) — stripping exactly `kind` reproduces the
    # v12 freeze 744a906c… byte-for-byte (pinned by the drift test).
    # v20: memory rows gained `state_rev`; this output hash is re-derived
    # from the current deterministic fixture export after that additive field.
    "export_jsonl": "6c8a4be2a2cbb081c94827074fb77e148f3af0531e5e29bc010215ca8eb73dd7",
}
KNOWN_SUBCMDS = [
    "init", "add", "invalidate", "recall", "recent", "search", "supersede",
    "update", "renew", "get", "list",
    "stats", "path", "session-cadence", "rebuild-fts", "reembed", "consolidate",
    "promote", "promote-store", "rekey-namespace", "backup", "restore",
    "export-pack",
    "export-jsonl", "ingest-jsonl", "failures", "corrections", "queue-list",
    "queue-clear", "queue-add", "convention-drift", "mine-history", "sweep",
    # Issue #135: governed capture adapters and the read-only training view.
    "capture-training-delivery", "capture-training-acknowledge",
    "capture-training-completion", "capture-training-review",
    "capture-training-revoke", "purge-training-captures",
    "export-training",
    # v10 (issue #60): the entity identity inspection/reconciliation surface.
    # Issue #179 (PR #385 review F-7/PRR-009, 2026-10-18): entity-card
    # build|refresh joins the surface (real --json flag on both actions).
    "entity-list", "entity-merge", "entity-card",
    # Issue #176 (Workstream K PR 5): deterministic other-row reclassification
    # (early-dispatched; --dry-run/--apply/--json are real flags).
    "reclassify-entities",
    "reconcile-entity-aliases",
    # v11 (issue #61): the associative-link inspection/curation surface.
    "links", "contradict",
    # issue #62 (schema v11): the sleep-time organization job (keep the flag
    # allowlist honest — organize exposes real flags, so it must NOT be dumped
    # into FLAGLESS_SUBCMDS).
    "organize",
    # v12 (issue #64): explicit usage-feedback + dry-run weight tuning.
    "feedback", "tune-weights",
    # Issue #134 (Workstream E): the governed dataset artifact surface.
    # Issue #139: read-only evidence-backed provenance inspection.
    "export-dataset", "publish-dataset", "import-dataset", "source",
    # Issue #138: explicit curated page filesystem commands.
    "page",
    # Issue #258: the Stop-hook signal-change gate's read command (reads a
    # transcript JSONL, never the store — dispatched beside `failures`).
    "signals",
    # Issue #181 (Workstream L PR 2): live secret rescan/remediation through
    # the shared capture policy (--dry-run/--apply are real flags).
    "rescan-secrets",
    # Issue #249: the decision-log repeat/composition report read command.
    "report",
    # Issue #131: the embedding lane health read command (--json is a real
    # flag; dispatched early, read-only against the store).
    "embedding-health",
    # Issue #174: the state classifier dry-run command.
    "classify-state",
    # Issue #727: the read-only review of one writer's tagged memories.
    "writes-by-tag",
    # Issue #631: the read-only cutover preview and restore comparison.
    "cutover",
]

# Subcommands whose argparse parser exposes ONLY the universal -h/--help
# option (no custom flags). These pass the "exposes at least one flag" check
# by definition; they are tracked here so the per-subcommand assertion is
# NON-vacuous (a regression that drops a real flag must trip the test).
# Adding a subcommand here without removing its real flags from the CLI is
# the only way this allowlist grows, so it forces a conscious decision.
# reembed left the flagless set (issue #63, 8.3): it now exposes
# --all/--profile/--batch/--dry-run; its help surface is structurally pinned.
# Issue #71 C: --no-auto-rekey (a shared parent parser) is on EVERY
# subcommand by design, so NO subcommand is flagless anymore — init/stats/
# path/rebuild-fts left the set the same way reembed did (conscious freeze
# update, not a weakening: their surfaces still hash-freeze WITH the flag).
FLAGLESS_SUBCMDS = frozenset()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _norm_help(text: str) -> str:
    """Width-insensitive normalization for argparse help surfaces.

    Argparse HelpFormatter wraps long descriptions at the runner's terminal
    width (shutil.get_terminal_size()), so the same help text produces
    different line breaks across hosts even with COLUMNS pinned. Splitting on
    blank lines and collapsing all whitespace within each block makes the
    result a width-stable canonical form (block content is preserved; only
    the wrap point changes).
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    blocks = text.split("\n\n")
    norm_blocks = [" ".join(b.split()) for b in blocks]
    return "\n\n".join(norm_blocks)


def _norm(text: str) -> str:
    """Normalization for data surfaces (list/recall/export). LF + time only;
    whitespace is preserved because JSON has structural spaces that must not
    be collapsed (the help surfaces use _norm_help instead)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _RE_AGO.sub("X ago", text)
    return text


def _norm_stats(text: str) -> str:
    lines = []
    for ln in text.splitlines():
        ln = ln.replace(builder.BASE_ENV["ZMEM_MODELS_DIR"], "__MODELS_DIR__")
        if ln.startswith("store: "):
            ln = "store: __STORE__"
        lines.append(ln)
    normed = "\n".join(lines)
    # The `models_dir=<path>)` token value differs by OS (Windows backslash
    # vs POSIX slash); the replace above matches the captured env value, but
    # also normalize the literal token form to a sentinel so a re-capture on
    # a different OS cannot leave a divergent path.
    normed = _RE_MODELS_DIR.sub("models_dir=__MODELS_DIR__", normed)
    # The whole `embeddings=... (reason=..., models_dir=..., ...)` line varies
    # with the embedding availability probe (reason can be model_file_missing,
    # checksum_mismatch, or others depending on env). Collapse the entire line
    # to a sentinel so the freeze does not depend on which probe branch runs.
    normed = _RE_EMBED_STATUS.sub("embeddings=__EMBED_STATUS__", normed)
    # Now run the LF + time normalizer (no WS collapse: stats output is
    # human-aligned, not JSON, and preserving single-space alignment is fine
    # as long as the content tokens are deterministic).
    return _norm(normed)


def _run_env(tmp: str) -> dict:
    env = {**os.environ, **builder.BASE_ENV, "ZMEM_STORE": os.path.join(tmp, "store.sqlite")}
    for k in ("ZMEM_DATA", "ZMEM_BACKUP_DIR", "ZMEM_BACKUP_INTERVAL_DAYS", "ZMEM_EMBED_PROFILE", "ZMEM_CROSS_ENCODER", "ZMEM_CROSS_ENCODER_MODEL", "ZMEM_MODELS_DIR"):
        env.pop(k, None)
    # Pin the scoring clock to the fixture's timestamp sentinel. Composite
    # scores embed wall-clock recency, so a rounded `_score` drifts past its
    # 4th decimal every few days and flips the frozen recall hash on a DAY
    # boundary even with zero code change (observed 2026-08-25). With the
    # clock pinned to PIN_TS the frozen surface is time-invariant forever.
    env["ZMEM_TEST_NOW"] = builder.PIN_TS
    return env


def _run_cli(env: dict, *args: str) -> subprocess.CompletedProcess:
    # Pin COLUMNS so argparse HelpFormatter wraps at a deterministic width
    # regardless of the runner's terminal size. Without this, the same help
    # text wraps at different line breaks on different hosts, which is the
    # single biggest source of cross-platform hash drift after CRLF.
    env = {**env, "COLUMNS": "100"}
    r = subprocess.run([PYTHON, str(STORE_PY), *args], env=env,
                       capture_output=True, timeout=90)
    # Child runs with PYTHONIOENCODING=utf-8 (see builder.BASE_ENV), so bytes
    # decode deterministically. errors="replace" guards an edge case but should
    # never trigger under the forced encoding.
    r.stdout = r.stdout.decode("utf-8", errors="replace")
    r.stderr = r.stderr.decode("utf-8", errors="replace")
    return r


def _capture_snapshot() -> dict:
    """Re-capture the data-surface hashes (help surfaces use structural
    assertions, not hashes — see the freeze note above)."""
    snap: dict = {}
    tmp = tempfile.mkdtemp(prefix="zmem-char-snap-")
    store = builder.build_store(tmp)
    env = _run_env(tmp)
    # Read-only surfaces first. `recall` bumps telemetry (writes a fresh now
    # to last_retrieved/last_surfaced), so it runs LAST so its now-write can't
    # leak into an earlier target. recall's own printed rows are read at fetch
    # time (pinned sentinels) so its hash stays stable.
    for label, argv in [
        ("stats", ("stats",)),
        ("list", ("list",)),
        ("export_jsonl", ("export-jsonl",)),
    ]:
        h = _run_cli(env, *argv)
        out = _norm_stats(h.stdout) if label == "stats" else _norm(h.stdout)
        snap.setdefault("data_sha", {})[label] = _sha(out)
    builder._pin_timestamps(store)  # clear any prior telemetry before recall
    h = _run_cli(env, "recall", "--query", "python insertion",
                 "--namespace", "project:char", "--json", "--limit", "5")
    snap.setdefault("data_sha", {})["recall"] = _sha(_norm(h.stdout))
    return snap


class CharacterizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="zmem-char-")
        cls.store = builder.build_store(cls.tmp)
        cls.env = _run_env(cls.tmp)

    def _assert_sha(self, label: str, actual: str, expected: str):
        self.assertEqual(
            actual, expected,
            f"\n\n### {label} hash drifted ###\n  actual   = {actual}\n  expected = {expected}\n"
            "The storelib split must be behavior-identical. If this change is "
            "intentional, rebase via ZMEM_CHAR_RECORD=1.\n",
        )

    def test_direct_additive_migration_race_rechecks_after_write_barrier(self):
        """Two old-schema direct openers both succeed without a duplicate ALTER."""
        sys.path.insert(0, str(SCRIPTS_DIR))
        from storelib import schema  # noqa: E402

        with tempfile.TemporaryDirectory(prefix="zmem-capture-ddl-race-") as tmp:
            path = Path(tmp) / "store.sqlite"
            seed = sqlite3.connect(path, isolation_level=None)
            try:
                schema._ensure_training_capture_tables(seed)
                seed.execute(
                    "ALTER TABLE training_capture_observation DROP COLUMN payload_sha256"
                )
            finally:
                seed.close()

            barrier = threading.Barrier(2)

            class GatedConnection(sqlite3.Connection):
                def execute(self, sql, *args, **kwargs):
                    if sql == "BEGIN IMMEDIATE":
                        barrier.wait(timeout=10)
                    return super().execute(sql, *args, **kwargs)

            def upgrade() -> Exception | None:
                conn = sqlite3.connect(
                    path, isolation_level=None, timeout=10, factory=GatedConnection,
                )
                try:
                    schema._ensure_training_capture_tables(conn)
                    return None
                except Exception as exc:  # Test reports the precise unexpected DDL failure.
                    return exc
                finally:
                    conn.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(lambda _unused: upgrade(), range(2)))
            self.assertEqual(outcomes, [None, None])
            verify = sqlite3.connect(path)
            try:
                columns = [row[1] for row in verify.execute(
                    "PRAGMA table_info(training_capture_observation)"
                )]
            finally:
                verify.close()
            self.assertEqual(columns.count("payload_sha256"), 1)

    def test_memory_table_info_is_unchanged_after_v15(self):
        """Issue #173 AC1 (additive-only guard).

        The v15 `state` type + `memory_expiry` side table are ADDITIVE: the
        `memory` table's own columns, types, NOT NULL flags, defaults and
        primary-key positions must be byte-for-byte what a v14 store had. A
        drift here would silently break every v14 maintenance client that runs
        ordinary `INSERT INTO memory (...)` against a v15 store (the
        additive-window contract AC4 pins), so this asserts the exact column
        list rather than a count -- a rename or a type change is a real break,
        not a reordering.
        """
        path = self.store
        conn = sqlite3.connect(path)
        try:
            ver = conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()[0]
            self.assertEqual(ver, str(SUPPORTED_SCHEMA_VERSION),
                             "the characterization fixture must sit at the "
                             "current shipped version")
            rows = list(conn.execute("PRAGMA table_info(memory)"))
        finally:
            conn.close()
        self.assertEqual(
            [r[1] for r in rows],
            ["id", "namespace", "type", "content", "tags", "source_ref",
             "source_hash", "confidence", "signal", "valid_from",
             "superseded_at", "ingestion_ts", "retrieval_count", "last_retrieved",
             "surfaced_count", "last_surfaced", "merged_from", "content_norm",
             "valid_until", "update_of", "taint", "trust_score", "applied_count",
             "violated_count", "state_rev", "path_pattern", "embedding",
             "embedding_model", "embedded_at", "consolidated_at", "supersede_reason"],
            "v15 must not add/drop/reorder/rename a memory column (AC1), apart "
            "from the sanctioned v20 state_rev and v21 path_pattern columns")
        # cid, name, type, notnull, dflt_value, pk -- pin the whole shape.
        # #318: the DEFAULT column (dflt_value) joins the pin — the #173
        # contract's Tests item 4 prescribes names, types, not-null flags,
        # defaults, and primary-key positions, and a future additive-DDL
        # mistake that alters a default must turn this red.
        self.assertEqual(
            [(r[2], r[3], r[4], r[5]) for r in rows],
            [('TEXT', 0, None, 1), ('TEXT', 1, None, 0),
             ('TEXT', 1, None, 0), ('TEXT', 1, None, 0),
             ('TEXT', 1, "''", 0), ('TEXT', 1, "''", 0),
             ('TEXT', 1, "''", 0), ('REAL', 1, '0.5', 0),
             ('TEXT', 1, "'none'", 0), ('TEXT', 1, "''", 0),
             ('TEXT', 0, None, 0), ('TEXT', 1, None, 0),
             ('INTEGER', 1, '0', 0), ('TEXT', 0, None, 0),
             ('INTEGER', 1, '0', 0), ('TEXT', 0, None, 0),
             ('TEXT', 0, None, 0), ('TEXT', 0, None, 0),
             ('TEXT', 1, "''", 0), ('TEXT', 1, "''", 0),
             ('TEXT', 1, "'trusted_internal'", 0), ('REAL', 1, '1.0', 0),
             ('INTEGER', 1, '0', 0), ('INTEGER', 1, '0', 0),
             ('INTEGER', 1, '0', 0), ('TEXT', 1, "''", 0),
             ('BLOB', 0, None, 0), ('TEXT', 0, "''", 0),
             ('TEXT', 0, None, 0), ('TEXT', 0, None, 0),
             ('TEXT', 0, "''", 0)],
            "memory column types/NOT-NULL/default/pk drifted -- the "
            "additive v15 migration must leave this table alone")

    def test_root_help_surface(self):
        r = _run_cli({}, "--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        # Every known subcommand must still appear in the root help.
        for cmd in KNOWN_SUBCMDS:
            self.assertIn(cmd, r.stdout,
                f"root --help no longer lists subcommand {cmd!r} — argparse "
                f"subparser wiring changed and the CLI surface drifted")
        # Structural sanity: argparse emits 'usage:' and 'options:' sections.
        self.assertIn("usage:", r.stdout)
        self.assertIn("options:", r.stdout)
        # Top-level 'store.py' invocation appears in the usage line.
        self.assertIn("store.py", r.stdout)

    def test_each_subcommand_help_surface(self):
        for cmd in KNOWN_SUBCMDS:
            r = _run_cli({}, cmd, "--help")
            self.assertEqual(r.returncode, 0, f"{cmd} --help rc={r.returncode}")
            out = r.stdout
            # Structural assertions (CLI contract, not rendered text — argparse
            # HelpFormatter's wrap/blanks differ across Windows/Linux even at
            # fixed COLUMNS=100 and cannot be normalized into a stable hash).
            self.assertIn(cmd, out,
                f"{cmd} --help must reference the subcommand name in its "
                f"usage line")
            self.assertIn("usage:", out)
            self.assertIn("options:", out)
            # Every subcommand in the `options:` section exposes at least one
            # CUSTOM flag (argparse always renders `-h, --help` too — exclude
            # those, otherwise the assertion is vacuous on flag-less
            # subcommands like `init` or `path` and cannot detect a regression
            # that drops a real flag). Subcommands that legitimately have only
            # the universal help option must be in FLAGLESS_SUBCMDS.
            in_options = False
            custom_flags = []
            for ln in out.splitlines():
                if ln.startswith("options:"):
                    in_options = True
                    continue
                if not in_options or not ln.strip():
                    continue
                stripped = ln.lstrip()
                if not stripped.startswith("-"):
                    continue
                token = stripped.split()[0].rstrip(",")
                if token in ("-h", "--help"):
                    continue
                custom_flags.append(token)
            if cmd in FLAGLESS_SUBCMDS:
                self.assertEqual(
                    custom_flags, [],
                    f"{cmd} is in FLAGLESS_SUBCMDS but its --help now exposes "
                    f"custom flags {custom_flags!r} — remove it from the "
                    f"allowlist (or the flag was added, update the freeze).",
                )
            else:
                self.assertGreater(
                    len(custom_flags), 0,
                    f"{cmd} --help exposes no custom flags (only -h/--help) — "
                    f"either this subcommand lost its real flags (regression), "
                    f"or it has always been flag-less and was missed when "
                    f"FLAGLESS_SUBCMDS was last reviewed.",
                )

    def test_data_stats(self):
        r = _run_cli(self.env, "stats")
        self.assertEqual(r.returncode, 0, r.stderr)
        self._assert_sha("stats", _sha(_norm_stats(r.stdout)), DATA_SHA["stats"])

    def test_data_list(self):
        r = _run_cli(self.env, "list")
        self.assertEqual(r.returncode, 0, r.stderr)
        # NOTE: `list` has no `--json` flag today (issue #57 said "list --json",
        # but the real CLI emits a human format). Characterize the real surface.
        self.assertTrue(r.stdout.strip(), "list emitted no output")
        self._assert_sha("list", _sha(_norm(r.stdout)), DATA_SHA["list"])

    def test_data_recall_json(self):
        r = _run_cli(self.env, "recall", "--query", "python insertion",
                     "--namespace", "project:char", "--json", "--limit", "5")
        self.assertEqual(r.returncode, 0, r.stderr)
        self._assert_sha("recall --json", _sha(_norm(r.stdout)), DATA_SHA["recall"])

    def test_recall_help_exposes_issue82_flags(self):
        # Issue #82: the recall subcommand grows --explain/--target/--no-unfold
        # as FLAGS (never a new subcommand — KNOWN_SUBCMDS above stays frozen).
        r = _run_cli({}, "recall", "--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        for flag in ("--explain", "--target", "--no-unfold"):
            self.assertIn(flag, r.stdout,
                          f"recall --help must expose {flag} (issue #82)")

    def test_recent_and_search_help_omit_issue82_flags(self):
        # recent/search are unchanged surfaces: --no-unfold is a recall-only
        # operator opt-out, and --explain/--target are recall diagnostics.
        for cmd in ("recent", "search"):
            r = _run_cli({}, cmd, "--help")
            self.assertEqual(r.returncode, 0, r.stderr)
            for flag in ("--no-unfold", "--explain", "--target"):
                self.assertNotIn(flag, r.stdout,
                                 f"{cmd} --help must not expose {flag}")

    def test_known_subcmds_frozen_against_issue82(self):
        # --explain is a recall FLAG, not a subcommand: no issue-#82-shaped
        # subcommand may join the surface, and the count pins the pre-#82
        # surface without duplicating the live list verbatim (a verbatim copy
        # would be self-referential -- cubic review round 1).
        # 36 -> 37: promote-store joined the surface (issue #71 E).
        # 37 -> 40: the governed dataset commands joined (issue #134).
        # 40 -> 45: governed training capture/export commands joined (issue #135).
        # 45 -> 47: independent review and trusted terminal revoke joined.
        # 47 -> 48: curated page filesystem commands joined (issue #138).
        # 48 -> 49: read-only provenance inspection joined (issue #139).
        # 49 -> 50: the signals read command joined (issue #258).
        # 50 -> 51: the queue-add write command joined (issue #260).
        # 51 -> 52: the convention-drift read command joined (issue #261).
        # 52 -> 53: the rescan-secrets command joined (issue #181).
        # 53 -> 54: the decision-log report read command joined (issue #249).
        # 54 -> 55: the embedding lane health command joined (issue #131).
        # 55 -> 56: the state classifier dry-run command joined (issue #174).
        # 56 -> 57: the entity reclassification command joined (issue #176).
        # 57 -> 58: the entity-card build/refresh command joined (issue #179,
        # PR #385 review F-7/PRR-009, 2026-10-18 — the PR shipped it off the
        # frozen ledger; re-pinned with the dated history line).
        # 58 -> 59: the reconcile-entity-aliases command joined (issue #358,
        # 2026-11-10).
        # 59 -> 60: the renew command joined (issue #721).
        # 60 -> 61: the read-only writes-by-tag command joined (issue #727).
        # 61 -> 62: the read-only cutover command joined (issue #631).
        self.assertEqual(len(KNOWN_SUBCMDS), 62)
        for banned in ("explain", "why-not", "unfold"):
            self.assertNotIn(banned, KNOWN_SUBCMDS)

    def test_organize_and_consolidate_expose_belief_flags(self):
        # Issue #137: --belief-heads and --llm-local are FLAGS on the two
        # maintenance subcommands, never new subcommands. KNOWN_SUBCMDS is the
        # FULL CLI surface (every subcommand, not just the two whose flag
        # surface is asserted below), so the point is that adding these flags
        # left that count unchanged.
        for cmd in ("organize", "consolidate"):
            r = _run_cli({}, cmd, "--help")
            self.assertEqual(r.returncode, 0, f"{cmd} --help rc={r.returncode}")
            for flag in ("--belief-heads", "--llm-local"):
                self.assertIn(flag, r.stdout,
                              f"{cmd} --help must expose {flag} (issue #137)")
        # 55 -> 56: the state classifier dry-run command joined (issue #174).
        # 56 -> 57: the entity reclassification command joined (issue #176).
        # 57 -> 58: the entity-card build/refresh command joined (issue #179).
        # 58 -> 59: the reconcile-entity-aliases command joined (issue #358).
        # 59 -> 60: the renew command joined (issue #721).
        # 60 -> 61: the read-only writes-by-tag command joined (issue #727).
        # 61 -> 62: the read-only cutover command joined (issue #631).
        self.assertEqual(len(KNOWN_SUBCMDS), 62)

    def test_embedding_health_help_surface(self):
        """Issue #131: `embedding-health` joined the CLI surface with a
        single real flag (--json, dest as_json) whose help text documents
        the JSON output; the subcommand references itself in its usage
        line like every other subcommand."""
        r = _run_cli({}, "embedding-health", "--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("embedding-health", r.stdout)
        self.assertIn("usage:", r.stdout)
        self.assertIn("--json", r.stdout)
        # The flag's semantics (dest as_json): the help line documents the
        # JSON output contract.
        self.assertIn("print embedding lane health as JSON", r.stdout)

    def test_page_help_surface(self):
        """Pin the nested issue #138 grammar and operator-facing help text."""
        expected = {
            "read": (
                "--id", "page slug", "--version", "historical version id",
            ),
            "refresh": (
                "--id", "page slug", "--query", "page source query",
                "--namespace", "page namespace", "--tag",
                "include a source tag; repeatable", "--llm-local",
                "enable the maintenance patch adapter",
            ),
            "list": (
                "--namespace", "filter page metadata by namespace",
            ),
        }
        for subcmd, needles in expected.items():
            r = _run_cli({}, "page", subcmd, "--help")
            self.assertEqual(r.returncode, 0,
                             f"page {subcmd} --help rc={r.returncode}")
            self.assertIn("usage:", r.stdout)
            self.assertIn("options:", r.stdout)
            for needle in needles:
                self.assertIn(needle, r.stdout,
                              f"page {subcmd} --help missing {needle!r}")

    def test_recall_clock_seam_is_honored_and_deterministic(self):
        """ZMEM_TEST_NOW pins the scoring clock (see _run_env). Two pins of
        the seam contract: (1) HONORED — a different pinned clock changes
        the recency term and therefore the printed _score; (2) DETERMINISTIC
        — the same pinned clock on two identical fresh builds is
        byte-identical, which is exactly the property that keeps the frozen
        hash stable (every suite run rebuilds the store from scratch). Each
        invocation runs against a FRESH build because explicit recall bumps
        retrieval_count on the shared store — a deliberate write, not
        nondeterminism (the 2026-08-25 failure mode was day-boundary _score
        drift, not telemetry)."""
        import shutil
        args = ("recall", "--query", "python insertion", "--namespace",
                "project:char", "--json", "--limit", "5")

        def run_fresh(test_now: str) -> str:
            tmp = tempfile.mkdtemp(prefix="zmem-char-seam-")
            self.addCleanup(shutil.rmtree, tmp, True)
            builder.build_store(tmp)
            env = {**_run_env(tmp), "ZMEM_TEST_NOW": test_now}
            return _run_cli(env, *args).stdout

        out_pin = run_fresh(builder.PIN_TS)
        out_day_later = run_fresh("2026-02-04T04:05:06Z")
        out_pin_again = run_fresh(builder.PIN_TS)
        def _first_score(out: str) -> float:
            parsed = json.loads(out)
            # v13 (issue #65, 10.8): read --json emits the envelope.
            rows = parsed["results"] if isinstance(parsed, dict) else parsed
            return rows[0]["_score"]

        self.assertNotEqual(
            _first_score(out_pin), _first_score(out_day_later),
            "ZMEM_TEST_NOW must control the scoring clock (recency decay)")
        self.assertEqual(
            out_pin, out_pin_again,
            "a pinned clock must be byte-deterministic across fresh builds")

    def test_data_export_jsonl(self):
        r = _run_cli(self.env, "export-jsonl")
        self.assertEqual(r.returncode, 0, r.stderr)
        self._assert_sha("export-jsonl", _sha(_norm(r.stdout)), DATA_SHA["export_jsonl"])

    def test_export_drift_is_exactly_the_v12_v13_plus_v20_keys(self):
        """Encodes the v12 re-capture claim (previously comment-only): the
        v12 export must differ from the v11 freeze by EXACTLY the two new
        row keys. v13 added `kind`; the sanctioned v20 migration added
        `state_rev`. Stripping applied_count/violated_count/kind/state_rev
        from the live export and re-serializing must reproduce the v11 freeze
        hash byte-for-byte — any OTHER change to the export surface fails
        here with a precise cause, not just a hash mismatch."""
        r = _run_cli(self.env, "export-jsonl")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.replace("\r\n", "\n")
        stripped = []
        for line in out.splitlines():
            if not line.strip():
                continue
            obj = dict(json.loads(line))
            obj.pop("applied_count", None)
            obj.pop("violated_count", None)
            # v13 (issue #65, 10.7): every memory row gained the `kind`
            # discriminator ("memory"; the fixture store has no episodes,
            # so no episode records are emitted).
            obj.pop("kind", None)
            # v20: the sanctioned additive state_rev column also appears in
            # every memory export row; strip it to keep the exact-drift proof.
            obj.pop("state_rev", None)
            stripped.append(json.dumps(obj, ensure_ascii=False))
        stripped_hash = hashlib.sha256(
            ("\n".join(stripped) + "\n").encode("utf-8")).hexdigest()
        self.assertEqual(
            stripped_hash,
            "2239fcd95efc4e2e6c86f8e742e4715814283a36db253d8bbeb0333907550399",
            "export-jsonl drifted beyond the v12 counter keys PLUS the v13 "
            "kind key and v20 state_rev key: stripping all four no longer "
            "reproduces the v11 freeze — update the freeze comment AND this "
            "assertion together (all four keys are stripped here)")


class StateClassifierTest(unittest.TestCase):
    """Issue #174 AC7: `store.py classify-state --dry-run --json` proposes
    expiry classes for unclassed live state rows by content pattern.

    Seeds a REAL v15 store from tests/fixtures/state/classify.json (the
    records direct-INSERTed as 29-column memory rows, NO memory_expiry side
    rows), runs the real CLI subprocess in an isolated env, and byte-compares
    stdout with the committed classify-expected.json.

    Isolation contract (store-test discipline): the four isolation vars are
    pinned to a fresh nonexistent scratch BEFORE any storelib import
    (sys.modules purge on setUp, the tests/test_as_of_recall.py pattern) and
    restored in teardown. The command is read-only by contract; the
    store-sha test proves it.
    """

    FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "state"
    REQUIRED_MSG = "the following arguments are required: --dry-run"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmem-classify-174-")
        self.store_path = Path(self.tmp) / "store.sqlite"
        self._saved_env = os.environ.copy()
        for key in list(os.environ):
            if key.startswith("ZMEM_"):
                os.environ.pop(key)
        os.environ.update({
            "ZMEM_STORE": str(self.store_path),
            "ZMEM_DATA": self.tmp,
            "ZMEM_MODELS_DIR": str(Path(self.tmp) / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        })
        for mod in list(sys.modules.keys()):
            if mod == "store" or mod.startswith("storelib"):
                del sys.modules[mod]
        self._seed_classify_store()

    def tearDown(self):
        import shutil

        os.environ.clear()
        os.environ.update(self._saved_env)
        shutil.rmtree(self.tmp, ignore_errors=True)
        for mod in list(sys.modules.keys()):
            if mod == "store" or mod.startswith("storelib"):
                del sys.modules[mod]

    def _seed_classify_store(self) -> None:
        """init_db+migrate a fresh v15 store, direct-INSERT the four
        classify.json rows as 29-column memory rows, NO side rows."""
        sys.path.insert(0, str(SCRIPTS_DIR))
        import storelib.schema as schema  # imported AFTER the env pin

        import json as _json

        conn = sqlite3.connect(str(self.store_path))
        conn.row_factory = sqlite3.Row
        schema.init_db(conn)
        schema.migrate(conn)
        try:
            for line in (self.FIXTURE_DIR / "classify.json").read_text(
                    encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = _json.loads(line)
                conn.execute(
                    "INSERT INTO memory (id, namespace, type, content, tags, "
                    "source_ref, source_hash, confidence, signal, valid_from, "
                    "superseded_at, ingestion_ts, retrieval_count, "
                    "last_retrieved, surfaced_count, last_surfaced, "
                    "merged_from, content_norm, valid_until, update_of, "
                    "taint, trust_score, applied_count, violated_count, "
                    "embedding, embedding_model, embedded_at, consolidated_at, "
                    "supersede_reason) "
                    "VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, NULL, ?, "
                    "0, NULL, 0, NULL, NULL, '', '', '', 'trusted_internal', "
                    "1.0, 0, 0, NULL, '', NULL, NULL, '')",
                    (rec["id"], rec["namespace"], rec["type"], rec["content"],
                     rec.get("tags", ""), rec.get("source_ref", ""),
                     rec.get("confidence", 0.9), rec.get("signal", "grounded"),
                     rec.get("valid_from", rec["ingestion_ts"]),
                     rec["ingestion_ts"]),
                )
            conn.commit()
        finally:
            conn.close()

    def _run_classify(self, *args) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ZMEM_")
               and k not in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")}
        env.update({
            "ZMEM_STORE": str(self.store_path),
            "ZMEM_DATA": self.tmp,
            "ZMEM_MODELS_DIR": str(Path(self.tmp) / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        })
        return subprocess.run(
            [PYTHON, str(STORE_PY), "classify-state", *args],
            capture_output=True, text=True, timeout=120, env=env,
        )

    def test_classify_state_dry_run_is_exactly_four_rows(self):
        import hashlib
        import json as _json

        sha_before = hashlib.sha256(
            self.store_path.read_bytes()).hexdigest()
        r = self._run_classify("--dry-run", "--json")
        self.assertEqual(
            r.returncode, 0,
            f"classify-state --dry-run --json exited {r.returncode}: "
            f"{r.stderr.strip()[:300]}")
        # text=True reads with universal newlines, so a CRLF-writing child
        # normalizes back to the fixture's LF bytes (the frozen-check
        # discipline): stdout bytes == classify-expected.json bytes.
        expected = (self.FIXTURE_DIR / "classify-expected.json").read_bytes()
        self.assertEqual(
            r.stdout.encode("utf-8"), expected,
            f"classify-state stdout is not byte-identical to "
            f"classify-expected.json; stdout head={r.stdout[:200]!r}")
        payload = _json.loads(r.stdout)
        self.assertEqual(payload.get("count"), 4,
                         f"expected count==4, got {payload.get('count')!r}")
        self.assertEqual(payload.get("scanned"), 4,
                         f"expected scanned==4, got {payload.get('scanned')!r}")
        self.assertEqual(payload.get("changed"), 3,
                         f"expected changed==3, got {payload.get('changed')!r}")
        # PR #341 review (PRR-019): the byte-compare above is a CHANGE
        # detector, not a correctness oracle — the golden is generated by
        # the same classifier under test, so a lockstep classifier+golden
        # edit would pass it. Pin the per-row mapping INDEPENDENTLY: each
        # fixture row's content determines its rule, written out here from
        # the fixture, not read back from the implementation.
        expected_rules = {
            "00000000-0000-4000-8000-000000000001": ("endpoint", "endpoint"),
            "00000000-0000-4000-8000-000000000002": ("metric", "metric"),
            "00000000-0000-4000-8000-000000000003": ("setting", "setting"),
            "00000000-0000-4000-8000-000000000004": (None, "none"),
        }
        got = {p["id"]: (p["proposed_expiry_class"], p["matched_rule"])
               for p in payload["proposals"]}
        self.assertEqual(got, expected_rules,
                         "per-row rule/expiry-class mapping drifted from the "
                         "fixture's documented expectations")
        # The dry run is read-only (the sha pin also lives in the sibling
        # test; asserted here so the byte-compare and the no-write proof
        # travel together).
        self.assertEqual(
            hashlib.sha256(self.store_path.read_bytes()).hexdigest(),
            sha_before,
            "classify-state --dry-run changed the store file")

    def test_classify_state_does_not_change_store_sha(self):
        import hashlib

        sha_before = hashlib.sha256(
            self.store_path.read_bytes()).hexdigest()
        r = self._run_classify("--dry-run", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            hashlib.sha256(self.store_path.read_bytes()).hexdigest(),
            sha_before,
            "classify-state --dry-run changed the store file (dry-run must "
            "be read-only)")
        # The command refuses to run without --dry-run: argparse's
        # required-argument error, exit 2, still no store mutation.
        r2 = self._run_classify("--json")
        self.assertEqual(
            r2.returncode, 2,
            f"classify-state without --dry-run must exit 2, got "
            f"{r2.returncode}")
        self.assertIn(
            self.REQUIRED_MSG, r2.stderr,
            f"stderr must contain {self.REQUIRED_MSG!r}, got "
            f"{r2.stderr.strip()[:300]!r}")
        self.assertEqual(
            hashlib.sha256(self.store_path.read_bytes()).hexdigest(),
            sha_before,
            "the refused classify-state invocation changed the store file")


if __name__ == "__main__":
    if RECORD:
        snap = _capture_snapshot()
        print("\nZMEM_CHAR_RECORD snapshot (paste into constants):")
        print(json.dumps(snap, indent=2))
        sys.exit(0)
    unittest.main(verbosity=2)
