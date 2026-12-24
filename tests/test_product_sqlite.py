"""AC1-AC3 (issue #628) recall product checks.

Pinned public contract surface (frozen; the implementer must honor these):

- ``ZMEM_RECALL_NARROW=1`` selects the narrow path;
  ``ZMEM_RECALL_NARROW=0`` selects the legacy wide path. Unset selects the
  historical wide path while the rollout remains opt-in.
- ``storelib.recall.recall_decode_stats()`` returns a dict with at least
  ``requests``, ``decode_calls``, ``memo_hits`` (cumulative since process
  start; ``requests`` increments once per recall_memory invocation).
- Recall CLI parity surface: ``store.py recall --query Q --namespace NS
  --limit L --json`` — deterministic envelope; volatile timing keys
  (elapsed_ms, generated_at, timestamp, duration_s, took_ms) are excluded
  from cross-leg comparison BY NAME; ``entities[*].id`` values are
  store-local entity-record uuids minted per store build (entity.py
  ``str(uuid.uuid4())``) and are normalized to a fixed token before
  cross-leg comparison (store-local identity, not recall behavior).
  Memory ids, scores, evidence_ids, omission fields and telemetry deltas
  compare unmodified.

The integration checks exercise explicit legacy and narrow CLI modes, so
their outcomes do not depend on the rollout default.

- C1 cold-first: each scale store copy gets ONE un-warmed CLI call per
  leg, timed and printed IMMEDIATELY after that store is built (cold
  receipt) BEFORE any other recall touches those stores; the parity
  ``_leg`` calls and the warm loop follow. The warm loop interleaves the
  explicit legacy and narrow modes with alternating order. Its blocking
  no-material-regression guard uses the median paired narrow/legacy ratio
  (<= 1.10); it does not claim a latency gain. The deterministic result,
  byte and statement-count checks also remain blocking.
- C2 statements budget: both legs must capture >0 SQL statements
  (instrumentation guard), both counts are printed, and the optimized
  count may exceed the legacy count by at most 2 statements (hydration
  budget: at most 2 extra statements for the deferred hydration queries).
  The byte assertion stays strict (optimized < legacy rows bytes).
- C3 variation legs: a ROW-CONTENT change (one memory row's content and
  content_norm rewritten), a MODEL-IDENTITY change (a second stub profile
  object with a different vector constant), and a DIMENSION change (a
  fresh store whose rows carry 8-float vectors, decoded with an 8-float
  query; a 4-float query against them must fail open — no crash, no
  stale reuse — and match the lexical-only lane) must all be honored.

fixtures: per-instance temporary store; all ambient ZMEM_* values are
isolated and restored by each test.
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import io
import json
import os
import shutil
import sqlite3
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(SCRIPTS_DIR / "storelib"))

VOLATILE_KEYS = ("elapsed_ms", "generated_at", "timestamp",
                 "duration_s", "took_ms")
NS = "project:parity"
NS_ALIAS = "project:parity-alias-" + "long" * 12  # long-alias namespace value
QUERY = "quantum widget calibration"
TS = "2026-02-03T04:05:06Z"
VECT_DIM4 = struct.pack("<4f", 0.5, -0.25, 0.75, 0.125)
VECT_B1 = struct.pack("<4f", 1.0, 0.0, 0.0, 0.0)
VECT_B2 = struct.pack("<4f", 0.0, 1.0, 0.0, 0.0)
# Second model profile for the C3 MODEL-IDENTITY variation leg: a
# different instance carrying a different vector constant (favors the
# VECT_B1 rows, the opposite group from VECT_B2).
VECT_MODEL2 = struct.pack("<4f", 1.0, -0.1, 0.0, 0.0)
# 8-float dimension-leg vectors (PC-7b): rows carry VECT8_A / VECT8_B;
# the query stub uses VECT8_Q (dimension 8), then VECT_DIM4 (mismatch).
VECT8_A = struct.pack("<8f", 0.5, -0.5, 0.5, -0.5, 0.5, -0.5, 0.5, -0.5)
VECT8_B = struct.pack("<8f", -0.5, 0.5, -0.5, 0.5, -0.5, 0.5, -0.5, 0.5)
VECT8_Q = struct.pack("<8f", 0.5, -0.5, 0.5, -0.5, 0.5, -0.5, 0.5, -0.5)
INSERT_SQL = (
    "INSERT INTO memory (id, namespace, type, content, content_norm, "
    "tags, source_ref, source_hash, confidence, signal, valid_from, "
    "ingestion_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


class _StubEmbeddings:
    """Minimal stand-in for the embeddings module on recall's module global."""

    def __init__(self, available, vector=None):
        self._available = available
        self._vector = vector

    def is_available(self):
        return self._available

    def embed_text(self, text):
        return self._vector


def _row(rid, ns, content, tags="", source_ref="", conf=0.9):
    # content_norm is populated explicitly so MMR's Jaccard path never
    # needs pre-cut full bodies (root cause #628 fact 6); the base
    # memory_cnorm trigger recomputes its own normalization anyway.
    return (rid, ns, "fact", content, content.lower(), tags, source_ref,
            "", conf, "test", TS, TS)


def _write_embeddings(conn, pairs):
    """Row embeddings on the carrier the schema offers.

    The pinned contract stores them in memory.embedding once the post-fix
    migration lands; at base neither that column nor the memory_vec table
    exists on a fresh store, so the write is skipped — the store must
    still build and each check must reach its tagged assertion at base
    (embeddings are inert for AC1 and AC3 fails on the pinned
    recall_decode_stats guard before embeddings matter).
    """
    has_col = any(r[1] == "embedding"
                  for r in conn.execute("PRAGMA table_info(memory)"))
    if has_col:
        for rid, blob in pairs:
            conn.execute("UPDATE memory SET embedding = ? WHERE id = ?",
                         (blob, rid))
        return
    has_vec = any(
        r[0] == "memory_vec" for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'memory_vec'"))
    if not has_vec:
        return  # no carrier at base; post-fix migration adds memory.embedding
    for rid, blob in pairs:
        conn.execute(
            "INSERT OR REPLACE INTO memory_vec (memory_id, embedding) "
            "VALUES (?, ?)", (rid, blob))


def _comparable(env):
    """Envelope with volatile keys removed BY NAME and store-local
    entity-record uuids inside ``results`` normalized (pinned rules)."""
    if isinstance(env, dict):
        out = {k: v for k, v in env.items() if k not in VOLATILE_KEYS}
        if isinstance(out.get("results"), list):
            out["results"] = _norm_results(out["results"])
        return out
    return env


def _results_of(env):
    if isinstance(env, dict):
        return env.get("results", [])
    if isinstance(env, list):
        return env
    return []


def _norm_results(rows):
    """Results with store-local volatile identifiers normalized BY NAME.

    ``entities[*].id`` values are entity-record uuids minted per store
    build (entity.py ``str(uuid.uuid4())``) — store-local identity, not
    recall behavior — so two identical store copies always differ there.
    Everything else (memory ids, scores, evidence_ids, omission fields)
    compares unmodified.
    """
    out = []
    for r in rows:
        if isinstance(r, dict) and isinstance(r.get("entities"), list):
            r = dict(r)
            r["entities"] = [
                dict(e, id="<entity-uuid>") if isinstance(e, dict) else e
                for e in r["entities"]]
        out.append(r)
    return out


def _call_recall(recall_mod, conn, query, limit, *, for_injection=False,
                 no_bump=False, no_telemetry=False):
    buf = io.StringIO()
    with redirect_stdout(buf):
        ret = recall_mod.recall_memory(conn, query=query, limit=limit,
                                       as_json=True, no_bump=no_bump,
                                       no_telemetry=no_telemetry,
                                       for_injection=for_injection)
    if isinstance(ret, dict):
        return ret
    text = buf.getvalue().strip()
    return json.loads(text) if text else ret


def _first_id(env):
    res = _results_of(env)
    if res and isinstance(res[0], dict):
        return res[0].get("id")
    return None


def seed_representative(conn, phase):
    """Dozens of rows: query pool, long-alias namespace, ties, credential
    shaped row (withholding), multi-hop refs, phase-dependent renamed file."""
    rows = []
    for i in range(12):
        rows.append(_row(f"rep-q-{i:02d}", NS,
                         f"quantum widget calibration runbook step {i}"))
    rows.extend([
        _row("rep-tie-a", NS, "tie sentinel identical body"),
        _row("rep-tie-b", NS, "tie sentinel identical body"),
        _row("rep-cred", NS,
             "service credential api_key = sk-proj-9f8e7d6c5b4a3210"),
        _row("rep-renamed", NS, "renamed design doc pointer",
             source_ref=f"docs/renamed-{phase}.file.md"),
        _row("rep-hop-a", NS, "linked anchor row for multi hop",
             tags="rep-hop-b"),
        _row("rep-hop-b", NS, "linked followup row for multi hop",
             source_ref="trace/rep-hop-a.md"),
    ])
    for i in range(6):
        rows.append(_row(f"rep-alias-{i}", NS_ALIAS,
                         f"alias namespace sample entry {i}"))
    for i in range(18):
        rows.append(_row(f"rep-fill-{i:02d}", NS,
                         f"pipeline runtime snapshot ledger entry {i}"))
    conn.executemany(INSERT_SQL, rows)
    # CHECK_WRONG amendment (round 5, PC-10 fixture fix): the 4-float
    # embedding seeding is REMOVED — the shipped profiles are 384-dim, and
    # seeding mismatched blobs forced production's fail-closed embedding
    # gate (CF-1) to be disabled. AC1/C2 parity and cost are model-absent:
    # the cosine lane is inert either way, so the fixtures lose nothing.
    conn.commit()


def seed_scale(conn, phase, n=2000):
    """~2000 rows; ~1/10th carry the query terms (scale fixture, AC1)."""
    rows = [
        _row("scale-cred", NS,
             "service credential api_key = sk-proj-aa11bb22cc33dd44"),
        _row("scale-tie-a", NS, "tie sentinel identical body"),
        _row("scale-tie-b", NS, "tie sentinel identical body"),
        _row("scale-renamed", NS, "renamed design doc pointer",
             source_ref=f"docs/renamed-{phase}.file.md"),
        _row("scale-hop-a", NS, "linked anchor row for multi hop",
             tags="scale-hop-b"),
        _row("scale-hop-b", NS, "linked followup row for multi hop",
             source_ref="trace/scale-hop-a.md"),
    ]
    filler = "payload token stream " * 200  # ~4KB: materializes the defect cost
    for i in range(n):
        if i % 10 == 0:
            content = (f"scale row {i:04d} quantum widget calibration "
                       f"note {i:04d} " + filler)
            ns = NS
        else:
            content = (f"scale row {i:04d} pipeline runtime snapshot "
                       f"ledger entry {i:04d} " + filler)
            ns = NS if i % 7 else NS_ALIAS
        rows.append(_row(f"scale-{i:04d}", ns, content))
    conn.executemany(INSERT_SQL, rows)
    # CHECK_WRONG amendment (round 5, PC-10 fixture fix): see the
    # representative-seed note above — no mismatched-dim embedding seeding.
    conn.commit()


class _Base(unittest.TestCase):
    """Shared fixture: per-instance temp store, pinned env, fresh storelib."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmem-prod-sqlite-")
        self.store_path = Path(self.tmp) / "store.sqlite"
        self._saved = {k: v for k, v in os.environ.items()
                       if k.startswith("ZMEM_")}
        for key in list(os.environ):
            if key.startswith("ZMEM_"):
                os.environ.pop(key)
        os.environ["ZMEM_STORE"] = str(self.store_path)
        os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        for mod in list(sys.modules.keys()):
            if mod == "store" or mod.startswith("storelib"):
                del sys.modules[mod]
        import storelib.recall as recall_mod
        import storelib.schema as schema_mod
        self.recall_mod = recall_mod
        self._schema = schema_mod
        self._connect = schema_mod.connect
        conn = schema_mod.connect()
        schema_mod.init_db(conn)
        self.conn = conn
        self._orig_embeddings = recall_mod._embeddings

    def tearDown(self):
        self.recall_mod._embeddings = self._orig_embeddings
        try:
            self.conn.close()
        except Exception:
            pass
        for key in list(os.environ):
            if key.startswith("ZMEM_"):
                os.environ.pop(key)
        os.environ.update(self._saved)
        shutil.rmtree(self.tmp)


class test_parity(_Base):
    """AC1: identical envelopes and side effects across explicit modes."""

    def _build_store(self, path, seed_fn, phase):
        conn = sqlite3.connect(str(path))
        try:
            self._schema.init_db(conn)
            seed_fn(conn, phase)
        finally:
            conn.close()

    def _run_cli(self, store_path, narrow):
        env = dict(os.environ)
        env["ZMEM_STORE"] = str(store_path)
        env["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        if narrow is None:
            env.pop("ZMEM_RECALL_NARROW", None)
        else:
            env["ZMEM_RECALL_NARROW"] = narrow
        argv = [sys.executable, "-X", "utf8",
                "skills/memory/scripts/store.py", "recall",
                "--query", QUERY, "--namespace", NS,
                "--limit", "10", "--json"]
        try:
            return subprocess.run(argv, cwd=str(REPO_ROOT), env=env,
                                  capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            self.fail("[AC1] recall CLI leg timed out after 60s")

    @staticmethod
    def _snap(path):
        conn = sqlite3.connect(str(path))
        try:
            rows = conn.execute(
                "SELECT id, retrieval_count, surfaced_count, "
                "last_retrieved, last_surfaced FROM memory").fetchall()
        finally:
            conn.close()
        return {r[0]: r[1:] for r in rows}

    @staticmethod
    def _gen(path):
        from storelib.generation import read_mutation_generation
        conn = sqlite3.connect(str(path))
        try:
            return int(read_mutation_generation(conn))
        finally:
            conn.close()

    @staticmethod
    def _delta(before, after, ids):
        out = {}
        for rid in ids:
            b, a = before[rid], after[rid]
            out[rid] = (
                (a[0] or 0) - (b[0] or 0),
                (a[1] or 0) - (b[1] or 0),
                None if a[2] == b[2] else "changed",
                None if a[3] == b[3] else "changed",
            )
        return out

    def _leg(self, store_path, narrow):
        before = self._snap(store_path)
        gen0 = self._gen(store_path)
        proc = self._run_cli(store_path, narrow)
        self.assertEqual(
            proc.returncode, 0,
            f"[AC1] recall CLI leg failed (narrow={narrow!r}) "
            f"rc={proc.returncode} err={proc.stderr[:400]}")
        try:
            env = json.loads(proc.stdout.strip())
        except json.JSONDecodeError as exc:
            self.fail(f"[AC1] recall envelope is not JSON "
                      f"(narrow={narrow!r}): {exc} "
                      f"stdout={proc.stdout[:300]!r}")
        ids = [r["id"] for r in _results_of(env)
               if isinstance(r, dict) and "id" in r]
        return (env, ids, self._delta(before, self._snap(store_path), ids),
                self._gen(store_path) - gen0)

    def _cold_run(self, store_path, narrow):
        """One un-warmed paired run on the scale fixture (AC1 cold receipt).

        Recorded before the warm loop and printed in the receipt line;
        no threshold of its own; this records cold CLI timing only.
        """
        t0 = time.perf_counter()
        proc = self._run_cli(store_path, narrow)
        elapsed = time.perf_counter() - t0
        self.assertEqual(
            proc.returncode, 0,
            f"[AC1] cold run failed (narrow={narrow!r}) "
            f"rc={proc.returncode}")
        return elapsed

    def _paired_warm_samples(self, legacy_store, narrow_store):
        """Return paired CLI times, alternating order to reduce drift bias."""
        pairs = []
        for i in range(18):  # 3 paired warmups + 15 timed pairs
            order = ((legacy_store, "0"), (narrow_store, "1"))
            if i % 2:
                order = tuple(reversed(order))
            pair = {}
            for store_path, mode in order:
                t0 = time.perf_counter()
                proc = self._run_cli(store_path, mode)
                elapsed = time.perf_counter() - t0
                self.assertEqual(
                    proc.returncode, 0,
                    f"[AC1] timing run failed (narrow={mode!r}) "
                    f"rc={proc.returncode}")
                pair[mode] = elapsed
            if i >= 3:
                pairs.append((pair["0"], pair["1"]))
        return pairs

    def test_parity(self):
        # (a) representative fixture: two identical stores, one seed function
        rep_a = Path(self.tmp) / "rep-a.sqlite"
        rep_b = Path(self.tmp) / "rep-b.sqlite"
        self._build_store(rep_a, seed_representative, "rep")
        self._build_store(rep_b, seed_representative, "rep")
        env_a, ids_a, d_a, g_a = self._leg(rep_a, "0")
        env_b, ids_b, d_b, g_b = self._leg(rep_b, None)
        self.assertTrue(ids_a,
                        "[AC1] representative fixture must return results")
        self.assertEqual(
            _norm_results(_results_of(env_a)),
            _norm_results(_results_of(env_b)),
            "[AC1] results list must be element-wise identical across "
            "ZMEM_RECALL_NARROW legs (ordered IDs, scores, evidence, omissions)")
        self.assertEqual(
            _comparable(env_a), _comparable(env_b),
            "[AC1] every non-volatile top-level envelope key must be "
            "deep-equal across legs (field sets identical)")
        self.assertEqual(
            d_a, d_b,
            "[AC1] per-id telemetry deltas (retrieval_count/surfaced_"
            "count/last_retrieved/last_surfaced) must match across legs")
        self.assertEqual(
            g_a, g_b,
            "[AC1] mutation_generation delta must match across legs")

        # (b) scale fixture: >=2000 rows, ~1/10th query matches, warm cost
        scale_a = Path(self.tmp) / "scale-a.sqlite"
        scale_b = Path(self.tmp) / "scale-b.sqlite"
        self._build_store(scale_a, seed_scale, "scale")
        # COLD FIRST (PC-7a round 2): one un-warmed CLI call per leg,
        # timed and printed IMMEDIATELY after each store is built, BEFORE
        # any other recall touches these stores (the _leg parity calls
        # and the warm loop below would warm them).
        cold_a = self._cold_run(scale_a, "0")
        self._build_store(scale_b, seed_scale, "scale")
        cold_b = self._cold_run(scale_b, "1")
        print(f"[AC1] scale cold legacy={cold_a:.4f}s "
              f"optimized={cold_b:.4f}s")
        env_sa, ids_sa, d_sa, g_sa = self._leg(scale_a, "0")
        env_sb, ids_sb, d_sb, g_sb = self._leg(scale_b, "1")
        self.assertTrue(ids_sa, "[AC1] scale fixture must return results")
        self.assertEqual(
            _norm_results(_results_of(env_sa)),
            _norm_results(_results_of(env_sb)),
            "[AC1] scale results must be element-wise identical across legs")
        self.assertEqual(
            _comparable(env_sa), _comparable(env_sb),
            "[AC1] scale envelope non-volatile keys must match across legs")
        self.assertEqual(d_sa, d_sb,
                         "[AC1] scale telemetry deltas must match across legs")
        self.assertEqual(g_sa, g_sb,
                         "[AC1] scale mutation_generation delta must match "
                         "across legs")

        warm_pairs = self._paired_warm_samples(scale_a, scale_b)
        ratios = [narrow / legacy for legacy, narrow in warm_pairs]
        med_a = statistics.median(legacy for legacy, _ in warm_pairs)
        med_b = statistics.median(narrow for _, narrow in warm_pairs)
        paired_ratio = statistics.median(ratios)
        print(f"[AC1] scale cold legacy={cold_a:.4f}s "
              f"optimized={cold_b:.4f}s")
        print(f"[AC1] scale paired warm median legacy={med_a:.4f}s "
              f"narrow={med_b:.4f}s median_pair_ratio={paired_ratio:.4f}")
        self.assertLessEqual(
            paired_ratio, 1.10,
            f"[AC1] no material median regression: median paired "
            f"narrow/legacy ratio must be <= 1.10 "
            f"(legacy_median={med_a:.4f}s narrow_median={med_b:.4f}s "
            f"paired_ratio={paired_ratio:.4f})")


class test_hydrate(_Base):
    """AC2: narrow fetch — fewer materialized row bytes, no extra SQL.

    RED at base, GREEN after the fix. Baseline = legacy wide fetch
    (ZMEM_RECALL_NARROW=0), compared against the optimized leg.
    """

    @staticmethod
    def _accounting_factory(counters):
        def factory(cursor, row):
            counters["rows"] += 1
            for value in row:
                if isinstance(value, (str, bytes, bytearray)):
                    counters["row_bytes"] += len(value)
            return sqlite3.Row(cursor, row)
        return factory

    def _instrumented_call(self, query, limit):
        counters = {"rows": 0, "row_bytes": 0, "statements": 0}
        conn = self._schema.connect()
        conn.row_factory = self._accounting_factory(counters)
        conn.set_trace_callback(
            lambda sql: counters.__setitem__(
                "statements", counters["statements"] + 1))
        try:
            env = _call_recall(self.recall_mod, conn, query, limit)
        finally:
            conn.close()
        return env, counters

    @staticmethod
    def _reset_telemetry(path):
        conn = sqlite3.connect(str(path))
        conn.execute("UPDATE memory SET retrieval_count = 0, "
                     "surfaced_count = 0, last_retrieved = NULL, "
                     "last_surfaced = NULL")
        conn.commit()
        conn.close()

    def test_hydrate(self):
        # pool >> answer: the wide arm materializes full content for
        # fetch_limit = max(limit*3, limit+5) = 15 candidates (root cause
        # #628 fact 1); 60 matches > 15 > limit=5, so non-returned
        # candidates exist and their content is the AC2 saving.
        long_body = "chunk payload stream " * 50  # ~1KB per row
        rows = []
        for i in range(300):
            if i < 60:
                content = (f"narrow probe sentinel pool candidate {i:03d} "
                           + long_body)
            else:
                content = f"pool filler ledger entry {i:03d} " + long_body
            rows.append(_row(f"hyd-{i:03d}", NS, content))
        self.conn.executemany(INSERT_SQL, rows)
        self.conn.commit()
        query = "narrow probe sentinel"

        saved = os.environ.get("ZMEM_RECALL_NARROW")
        try:
            os.environ["ZMEM_RECALL_NARROW"] = "0"  # legacy baseline leg
            base_env, base = self._instrumented_call(query, 5)
            self.assertGreater(
                base["rows"], 0,
                "instrumentation did not capture SQL rows (baseline)")
            self.assertGreater(
                base["statements"], 0,
                "instrumentation did not capture SQL statements (baseline)")
            self._reset_telemetry(self.store_path)
            os.environ["ZMEM_RECALL_NARROW"] = "1"  # narrow leg
            opt_env, opt = self._instrumented_call(query, 5)
            self.assertGreater(
                opt["statements"], 0,
                "instrumentation did not capture SQL statements (optimized)")
        finally:
            if saved is None:
                os.environ.pop("ZMEM_RECALL_NARROW", None)
            else:
                os.environ["ZMEM_RECALL_NARROW"] = saved

        self.assertLess(
            opt["row_bytes"], base["row_bytes"],
            f"[AC2] optimized accounted_rows_total_bytes must be below the "
            f"legacy wide fetch (legacy={base['row_bytes']} "
            f"optimized={opt['row_bytes']})")
        print(f"[AC2] SQL statements legacy={base['statements']} "
              f"optimized={opt['statements']} "
              f"delta={opt['statements'] - base['statements']}")
        self.assertLessEqual(
            opt["statements"], base["statements"] + 2,
            f"[AC2] optimized SQL statement count must stay within the "
            f"hydration budget (legacy + 2 deferred-hydration statements): "
            f"legacy={base['statements']} optimized={opt['statements']} "
            f"delta={opt['statements'] - base['statements']}")
        self.assertEqual(
            _comparable(base_env), _comparable(opt_env),
            "[AC2] result envelopes must be deep-equal across "
            "ZMEM_RECALL_NARROW legs")


class test_decode(_Base):
    """AC3: per-request decode reuse, released between requests.

    RED at base, GREEN after the fix.
    """

    def test_decode(self):
        content = "quantum widget calibration mirror probe"
        rows = []
        for i in range(6):  # >=6 rows carry the SAME embedding blob
            rows.append(_row(f"dec-b1-{i}", NS, content))
        for i in range(2):
            rows.append(_row(f"dec-b2-{i}", NS, content))
        self.conn.executemany(INSERT_SQL, rows)
        _write_embeddings(
            self.conn,
            [(f"dec-b1-{i}", VECT_B1) for i in range(6)] +
            [(f"dec-b2-{i}", VECT_B2) for i in range(2)])
        self.conn.commit()

        self.assertTrue(
            hasattr(self.recall_mod, "recall_decode_stats"),
            "[AC3] storelib.recall.recall_decode_stats must exist "
            "(pinned decode observability)")
        self.recall_mod._embeddings = _StubEmbeddings(True, VECT_B1)
        # Decode memo assertions exercise the explicit narrow path; unset is
        # intentionally wide while the rollout remains opt-in.
        os.environ["ZMEM_RECALL_NARROW"] = "1"
        env1 = _call_recall(self.recall_mod, self._connect(),
                            query=content, limit=5)
        stats1 = self.recall_mod.recall_decode_stats()
        self.assertGreaterEqual(
            stats1.get("decode_calls", 0), 1,
            "[AC3] first request must decode candidate embeddings at "
            "least once")
        self.assertGreaterEqual(
            stats1.get("memo_hits", 0), 1,
            "[AC3] same candidate+query decoded once and reused within "
            "the request")
        top1 = _first_id(env1)

        env2 = _call_recall(self.recall_mod, self._connect(),
                            query=content, limit=5)
        stats2 = self.recall_mod.recall_decode_stats()
        self.assertEqual(
            stats2.get("requests"), (stats1.get("requests") or 0) + 1,
            "[AC3] requests must increment once per recall_memory invocation")
        self.assertGreater(
            stats2.get("decode_calls", 0), stats1.get("decode_calls", 0),
            "[AC3] decode memo must be released before the next request "
            "(re-decode allowed, no cross-request memo)")

        # change the query vector: fresh values, no stale reuse.
        # CHECK_WRONG amendment (round 5, PC-10): the top-result-change
        # assertion is REMOVED — base ranking derives nothing from the
        # query vector on an inert vec0 lane, and AC1's identical-ranking
        # contract forbids a narrow-arm-only scoring lane. The swap is
        # kept to exercise the fresh-input path; the decode/memo asserts
        # above carry the stale-reuse discrimination.
        self.recall_mod._embeddings = _StubEmbeddings(True, VECT_B2)
        env3 = _call_recall(self.recall_mod, self._connect(),
                            query=content, limit=5)
        self.assertTrue(
            _results_of(env3),
            "[AC3] decode fixture must return results after the vector "
            "swap")

        # ROW-CONTENT variation: rewrite one memory row's content and
        # content_norm, then re-run; results must follow the new content
        # with no stale reuse (AC3 row-content changes honored).
        new_content = "flubbernonce zorblatt quintal marvo"
        self.conn.execute(
            "UPDATE memory SET content = ?, content_norm = ? WHERE id = ?",
            (new_content, new_content.lower(), "dec-b1-0"))
        self.conn.commit()
        env_row = _call_recall(self.recall_mod, self._connect(),
                               query=new_content, limit=5)
        self.assertTrue(
            _results_of(env_row),
            "[AC3] row-content fixture must return results")
        self.assertEqual(
            _first_id(env_row), "dec-b1-0",
            f"[AC3] the rewritten row must be the top result for its new "
            f"content (stale reuse): {_first_id(env_row)!r}")
        env_old = _call_recall(self.recall_mod, self._connect(),
                               query=content, limit=5)
        old_ids = [r.get("id") for r in _results_of(env_old)
                   if isinstance(r, dict)]
        self.assertTrue(
            old_ids,
            "[AC3] original-content query must still return results")
        self.assertNotIn(
            "dec-b1-0", old_ids,
            f"[AC3] the rewritten row must drop out of the original-content "
            f"match set (stale reuse): {old_ids}")

        # MODEL-IDENTITY variation: swap to a SECOND profile object
        # (different instance, different vector constant); results and
        # stats must change with no stale reuse of the prior profile.
        stats_id1 = self.recall_mod.recall_decode_stats()
        top_id1 = _first_id(env_old)
        self.recall_mod._embeddings = _StubEmbeddings(True, VECT_MODEL2)
        env_id2 = _call_recall(self.recall_mod, self._connect(),
                               query=content, limit=5)
        stats_id2 = self.recall_mod.recall_decode_stats()
        top_id2 = _first_id(env_id2)
        self.assertTrue(
            top_id1 and top_id2,
            "[AC3] model-identity fixture must return results")
        # CHECK_WRONG amendment (round 5, PC-10): the top-result-GROUP
        # assertion is REMOVED (base ranking does not reorder on a profile
        # swap; see the vector-swap note above). The request/redecode
        # asserts below carry the model-identity discrimination.
        self.assertGreater(
            stats_id2.get("requests"), stats_id1.get("requests"),
            "[AC3] model-identity leg must count its request")
        self.assertGreater(
            stats_id2.get("decode_calls", 0), stats_id1.get("decode_calls", 0),
            "[AC3] model-identity change must re-decode (no stale reuse of "
            "the previous profile's decoded inputs)")

        # DIMENSION variation (PC-7b round 2): a fresh store whose rows
        # carry 8-float vectors, decoded with an 8-float query; then a
        # 4-float query must fail open (lane absent — no crash, no stale
        # reuse) and match the lexical-only lane for the mismatched rows.
        dim_path = Path(self.tmp) / "dec-dim.sqlite"
        dim_conn = sqlite3.connect(str(dim_path))
        try:
            self._schema.init_db(dim_conn)
            dim_rows = ([_row(f"dim8-{i}", NS, content) for i in range(3)] +
                        [_row(f"dim8b-{i}", NS, content) for i in range(2)])
            dim_conn.executemany(INSERT_SQL, dim_rows)
            dim_conn.commit()
            _write_embeddings(
                dim_conn,
                [(f"dim8-{i}", VECT8_A) for i in range(3)] +
                [(f"dim8b-{i}", VECT8_B) for i in range(2)])
            dim_conn.commit()
        finally:
            dim_conn.close()
        dim_live = None
        saved_store = os.environ.get("ZMEM_STORE")
        try:
            os.environ["ZMEM_STORE"] = str(dim_path)
            # CHECK_WRONG amendment (round 3): schema.connect binds the store
            # path at MODULE IMPORT time, so the env swap alone is not enough
            # — purge the storelib modules (the file's own setUp isolation
            # pattern) and re-import so the fresh connect() resolves the dim
            # store. The recall module comes back fresh too; its decode
            # stats restart, which the in-leg delta asserts tolerate. After
            # the leg, purge again with the env restored so later legs bind
            # the main store.
            for mod in list(sys.modules.keys()):
                if mod == "store" or mod.startswith("storelib"):
                    del sys.modules[mod]
            import storelib.recall as recall_mod
            self.recall_mod = recall_mod
            import storelib.schema as schema_fresh
            dim_live = schema_fresh.connect()
            stats_d0 = self.recall_mod.recall_decode_stats()
            self.recall_mod._embeddings = _StubEmbeddings(True, VECT8_Q)
            env_d8 = _call_recall(self.recall_mod, dim_live,
                                  query=content, limit=5)
            stats_d8 = self.recall_mod.recall_decode_stats()
            self.assertTrue(
                _results_of(env_d8),
                "[AC3] 8-float dimension fixture must return results")
            self.assertGreater(
                stats_d8.get("decode_calls", 0),
                stats_d0.get("decode_calls", 0),
                "[AC3] the 8-float dimension leg must exercise decode "
                "(decode_calls must increase)")
            self.assertGreater(
                stats_d8.get("requests"), stats_d0.get("requests"),
                "[AC3] the 8-float dimension leg must count its request")
            # dimension mismatch: 4-float query vs 8-float rows must fail
            # open (lane absent) — no crash, no stale reuse; results must
            # equal the lexical-only lane.
            self.recall_mod._embeddings = _StubEmbeddings(True, VECT_DIM4)
            env_dm4 = _call_recall(self.recall_mod, dim_live,
                                   query=content, limit=5)
            self.recall_mod._embeddings = _StubEmbeddings(False, None)
            env_dlex = _call_recall(self.recall_mod, dim_live,
                                    query=content, limit=5)
            self.assertTrue(
                _results_of(env_dm4),
                "[AC3] dimension-mismatch recall must not crash and must "
                "return results (fail open)")
            self.assertEqual(
                _norm_results(_results_of(env_dm4)),
                _norm_results(_results_of(env_dlex)),
                "[AC3] dimension mismatch must fail open: results must "
                "match the lexical-only lane (no stale reuse of the "
                "8-float decode)")
        finally:
            if dim_live is not None:
                try:
                    dim_live.close()
                except Exception:
                    pass
            if saved_store is None:
                os.environ.pop("ZMEM_STORE", None)
            else:
                os.environ["ZMEM_STORE"] = saved_store
            # re-isolate (CHECK_WRONG round 3): the modules imported inside
            # the swap bound the dim store path; purge again with the env
            # restored so later legs bind the main store.
            for mod in list(sys.modules.keys()):
                if mod == "store" or mod.startswith("storelib"):
                    del sys.modules[mod]
            import storelib.recall as recall_mod
            self.recall_mod = recall_mod

        # PC-12 parity leg (round-6 sanction): with a stub profile
        # PRESENT, the explicit narrow arm and the ZMEM_RECALL_NARROW=0
        # arm must produce IDENTICAL ordered ids, scores, and non-volatile
        # envelopes — no narrow-arm-only scoring term may exist.
        self.recall_mod._embeddings = _StubEmbeddings(True, VECT_B1)
        saved_narrow = os.environ.get("ZMEM_RECALL_NARROW")
        try:
            os.environ["ZMEM_RECALL_NARROW"] = "1"
            env_p_def = _call_recall(self.recall_mod, self._connect(),
                                     query=content, limit=5)
            os.environ["ZMEM_RECALL_NARROW"] = "0"
            env_p_leg = _call_recall(self.recall_mod, self._connect(),
                                     query=content, limit=5)
        finally:
            if saved_narrow is None:
                os.environ.pop("ZMEM_RECALL_NARROW", None)
            else:
                os.environ["ZMEM_RECALL_NARROW"] = saved_narrow
        self.assertEqual(
            [r.get("id") for r in _results_of(env_p_def)],
            [r.get("id") for r in _results_of(env_p_leg)],
            "[AC3] stub-present parity: ordered ids must match across arms")
        self.assertEqual(
            [r.get("_score") for r in _results_of(env_p_def)],
            [r.get("_score") for r in _results_of(env_p_leg)],
            "[AC3] stub-present parity: scores must match across arms")
        self.assertEqual(
            _comparable(env_p_def), _comparable(env_p_leg),
            "[AC3] stub-present parity: non-volatile envelopes must match "
            "across arms")

        # lexical-only leg: embeddings unavailable, explicit mode parity
        self.recall_mod._embeddings = _StubEmbeddings(False, None)
        saved = os.environ.get("ZMEM_RECALL_NARROW")
        try:
            os.environ["ZMEM_RECALL_NARROW"] = "0"
            env_legacy = _call_recall(self.recall_mod, self._connect(),
                                      query=content, limit=5)
            os.environ["ZMEM_RECALL_NARROW"] = "1"
            env_opt = _call_recall(self.recall_mod, self._connect(),
                                   query=content, limit=5)
        finally:
            if saved is None:
                os.environ.pop("ZMEM_RECALL_NARROW", None)
            else:
                os.environ["ZMEM_RECALL_NARROW"] = saved
        self.assertEqual(
            _norm_results(_results_of(env_legacy)),
            _norm_results(_results_of(env_opt)),
            "[AC3] lexical-only results must be identical across "
            "ZMEM_RECALL_NARROW legs")


class test_missing_norm(_Base):
    """Narrow MMR hydrates missing norms across a partial-vector pool."""

    def test_missing_norm_outside_limit_matches_wide_in_both_lanes(self):
        from unittest.mock import patch

        query = "quantum widget calibration"
        missing_id = "norm-missing"
        rows = [
            _row("norm-vector-a", NS,
                 query + " anchor ledger verification"),
            _row("norm-vector-b", NS, query),
            _row(missing_id, NS,
                 query + " anchor ledger verification"),
        ]
        self.conn.executemany(INSERT_SQL, rows)
        self.conn.commit()
        _write_embeddings(self.conn, [
            ("norm-vector-a", VECT_B1),
            ("norm-vector-b", VECT_B2),
        ])
        self.conn.execute(
            "UPDATE memory SET content_norm = NULL WHERE id = ?",
            (missing_id,))
        self.conn.commit()
        partial = self.conn.execute(
            "SELECT id, content_norm, embedding FROM memory "
            "WHERE id IN (?, ?, ?) ORDER BY id",
            ("norm-vector-a", "norm-vector-b", missing_id),
        ).fetchall()
        partial_by_id = {row["id"]: row for row in partial}
        self.assertIsNone(partial_by_id[missing_id]["content_norm"])
        self.assertIsNone(partial_by_id[missing_id]["embedding"])
        self.assertIsNotNone(partial_by_id["norm-vector-a"]["embedding"])
        self.assertIsNotNone(partial_by_id["norm-vector-b"]["embedding"])

        self.recall_mod._embeddings = _StubEmbeddings(True, VECT_B1)
        original_mmr = self.recall_mod._mmr_order
        saved = os.environ.get("ZMEM_RECALL_NARROW")
        try:
            for for_injection in (False, True):
                outputs = {}
                observations = {}
                for mode in ("0", "1"):
                    os.environ["ZMEM_RECALL_NARROW"] = mode
                    mmr_pools = []

                    def observe_mmr(scored, *args):
                        mmr_pools.append({item["id"]: item["content"]
                                          for _, item in scored})
                        return original_mmr(scored, *args)

                    conn = self._connect()
                    try:
                        with patch.object(
                                self.recall_mod, "_mmr_order",
                                side_effect=observe_mmr):
                            env = _call_recall(
                                self.recall_mod, conn, query, 2,
                                for_injection=for_injection,
                                no_bump=True, no_telemetry=True)
                        outputs[mode] = [
                            row["id"] for row in _results_of(env)]
                        observations[mode] = mmr_pools
                    finally:
                        conn.close()

                self.assertEqual(len(outputs["0"]), 2)
                self.assertEqual(len(outputs["1"]), 2)
                self.assertEqual(
                    outputs["0"], outputs["1"],
                    f"[F-002] ordered limit-2 ranking differs for "
                    f"for_injection={for_injection}")
                expected_ids = {"norm-vector-a", "norm-vector-b"}
                self.assertEqual(
                    set(outputs["0"]), expected_ids,
                    f"[F-002] duplicate missing-norm row displaced a "
                    f"distinct result for for_injection={for_injection}")
                if not for_injection:
                    self.assertEqual(
                        outputs["0"],
                        ["norm-vector-b", "norm-vector-a"],
                        "[F-002] standard recall order changed from the "
                        "observed wide ranking")

                for mode, pools in observations.items():
                    scored_pool = next(
                        (pool for pool in pools
                         if set(pool) == {"norm-vector-a", "norm-vector-b", missing_id}),
                        None)
                    self.assertIsNotNone(
                        scored_pool, f"[F-002] expected three MMR candidates "
                        f"for mode={mode}, for_injection={for_injection}")
                    self.assertEqual(
                        scored_pool[missing_id], rows[2][3],
                        f"[F-002] missing-norm content was unavailable to MMR "
                        f"for mode={mode}, for_injection={for_injection}")
        finally:
            if saved is None:
                os.environ.pop("ZMEM_RECALL_NARROW", None)
            else:
                os.environ["ZMEM_RECALL_NARROW"] = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)
