"""Contested-cluster (contradiction) guard for consolidate — issue #49 A.

Ported concept from claude-reflect's contradiction category: cosine/Jaccard
similarity ranks "always X" and "never X" as near-duplicates, so merging by
similarity alone absorbs a memory's own refutation into the row it
contradicts. These tests pin the guard: mixed negation-polarity clusters are
never auto-merged (not even with --force), are always reported, and
--merge-contested is the explicit override. Both clustering paths (lexical
fallback and cosine via embedded stub vectors) are covered.
"""
# The CI vec-gated/hermes steps run this module via `python -m unittest
# tests/<file>.py`, which puts the REPO ROOT on sys.path (not tests/)
# — resolve the guard by file location so both execution shapes
# import it (issue #244).
import os as _os
import sys as _sys

_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import importlib.util
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"


# storelib submodules (issue #57): the store shim cannot forward
# attribute writes, so tests that mock a mutable global patch the owning submodule.
sys.path.insert(0, str(SCRIPTS_DIR))
import importlib as _ii
_consolidate_mod = _ii.import_module("storelib.consolidate")
PYTHON = sys.executable

NS = "project:consolidate-contested-49"

# The issue's acceptance-criteria pair: identical except for the polarity word
# (Jaccard = 5/6 ~ 0.83, well above the 0.60 lexical threshold).
POS = "always run migrations before deploy"
NEG = "never run migrations before deploy"

# Same-polarity near-duplicate pair (Jaccard = 5/7 ~ 0.71, above threshold).
DUP_A = "always run migrations before deploy"
DUP_B = "always run migrations before deploy every time"

# Positive-polarity row similar to BOTH the POS and NEG rows (Jaccard 4/6 =
# 0.67 each) so a single 3-member mixed cluster forms regardless of seed order.
MIX_C = "rarely run migrations before deploy"

# Force embeddings deterministically OUT of scope for the whole module so the
# lexical-fallback assertions cannot be hijacked by a host model cache (same
# rationale as test_consolidate_lossy.py).
os.environ["ZMEM_MODELS_DIR"] = str(REPO_ROOT / "no-such-models")


def _load_store_module(store_path: Path, models_dir: Path):
    spec = importlib.util.spec_from_file_location(
        f"zmem_store_contested_{id(store_path)}", STORE_PY
    )
    env = {
        "ZMEM_STORE": str(store_path),
        "ZMEM_MODELS_DIR": str(models_dir),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
    }
    with mock.patch.dict(os.environ, env, clear=False):
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


def _make_store(prefix="zmem-contested49-"):
    tmp = tempfile.mkdtemp(prefix=prefix)
    models = Path(tmp) / "no-models"
    models.mkdir()
    mod = _load_store_module(Path(tmp) / "store.sqlite", models)
    conn = mod.connect()
    mod.init_db(conn)
    mod.migrate(conn)
    return mod, conn, tmp


def _add_raw(mod, conn, content, confidence, rc=0, signal="test", namespace=NS):
    """Insert a row DIRECTLY into memory, bypassing write-time dedup so
    near-identical rows coexist for consolidate's clustering (house pattern
    from test_consolidate_lossy.py). ``namespace`` defaults to this module's
    NS; pass an explicit one to build isolated clusters."""
    import uuid
    mid = str(uuid.uuid4())
    ts = mod.now_iso()
    conn.execute(
        """INSERT INTO memory
           (id, namespace, type, content, tags, source_ref, source_hash,
            confidence, signal, valid_from, superseded_at, ingestion_ts,
            retrieval_count, last_retrieved)
           VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?,?,NULL)""",
        (mid, namespace, "fact", content, "", "", "", confidence, signal, ts, ts, rc),
    )
    conn.commit()
    return mid


def _live_rows(conn, *ids):
    rows = conn.execute(
        "SELECT id, superseded_at FROM memory WHERE id IN (%s)"
        % ",".join("?" * len(ids)), list(ids),
    ).fetchall()
    return {r["id"]: r["superseded_at"] for r in rows}


def _run_consolidate(mod, conn, **kwargs):
    """Run consolidate capturing stdout; return (report, captured_stdout)."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        report = mod.consolidate(conn, **kwargs)
    return report, buf.getvalue()


class PolaritySignatureTest(unittest.TestCase):
    def _sig(self, content):
        mod = self._mod
        return mod._polarity_signature(content)

    @classmethod
    def setUpClass(cls):
        cls._mod, cls._conn, cls._tmp = _make_store()

    @classmethod
    def tearDownClass(cls):
        cls._conn.close()
        shutil.rmtree(cls._tmp, True)

    def test_negators_flag(self):
        for text in ("never X", "don't do this", "do not commit to main",
                     "doesn't apply", "can't rely on it", "cannot be cached",
                     "won't survive restart", "not supported here",
                     "avoid global state", "stop the server first",
                     "no longer needed"):
            self.assertTrue(self._sig(text), text)

    def test_positive_text_has_no_polarity(self):
        for text in ("always run migrations before deploy",
                     "prefer tabs in this repo",
                     "run tests before pushing"):
            self.assertFalse(self._sig(text), text)

    def test_word_boundaries_no_false_hits(self):
        # "not" inside note/annotated/cannot-adjacent words must not flag.
        self.assertFalse(self._sig("note that annotations are required"))
        self.assertFalse(self._sig("annotate the endpoint"))

    def test_code_spans_ignored(self):
        self.assertFalse(self._sig("always pass `--no-verify` (see `git push not --force`)"))

    def test_double_quoted_spans_ignored(self):
        self.assertFalse(self._sig('when tests fail with "module not found", rerun setup'))

    def test_curly_apostrophe_normalized(self):
        self.assertTrue(self._sig("don’t commit to main"))

    def test_empty(self):
        self.assertFalse(self._sig(""))
        self.assertFalse(self._sig(None))


class LexicalContestedTest(unittest.TestCase):
    def setUp(self):
        self.mod, self.conn, self.tmp = _make_store()

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, True)

    def test_opposite_polarity_not_merged_real_run(self):
        """AC1: the contradiction pair survives consolidate --force with both
        rows live and a contested report printed."""
        pos = _add_raw(self.mod, self.conn, POS, 0.9)
        neg = _add_raw(self.mod, self.conn, NEG, 0.9)
        report, out = _run_consolidate(self.mod, self.conn, force=True)

        live = _live_rows(self.conn, pos, neg)
        self.assertEqual(len(live), 2)
        self.assertIsNone(live[pos])
        self.assertIsNone(live[neg])

        self.assertEqual(report["merged"], 0)
        self.assertEqual(len(report["contested_clusters"]), 1)
        cluster = report["contested_clusters"][0]
        self.assertFalse(cluster["merged"])
        pols = {m["polarity"] for m in cluster["members"]}
        self.assertEqual(pols, {"pos", "neg"})
        previews = {m["content_preview"] for m in cluster["members"]}
        self.assertEqual(previews, {POS, NEG})

        self.assertIn("CONTESTED cluster", out)
        self.assertIn("NOT merged (contested)", out)
        self.assertIn("contested 1 cluster(s) (not merged", out)

    def test_opposite_polarity_dry_run_shows_only_contested_block(self):
        pos = _add_raw(self.mod, self.conn, POS, 0.9)
        neg = _add_raw(self.mod, self.conn, NEG, 0.9)
        report, out = _run_consolidate(self.mod, self.conn, dry_run=True, force=True)

        self.assertIn("would NOT merge (contested)", out)
        # The contested cluster must NOT be previewed as a mergeable cluster.
        self.assertNotIn("would APPEND", out)
        self.assertNotIn("DRY RUN: cluster", out)
        self.assertEqual(report["merged"], 0)
        self.assertEqual(len(report["contested_clusters"]), 1)
        # No mutation: both live, no provenance recorded.
        self.assertIsNone(self.conn.execute(
            "SELECT superseded_at FROM memory WHERE id=?", (pos,)).fetchone()[0])
        self.assertIsNone(self.conn.execute(
            "SELECT superseded_at FROM memory WHERE id=?", (neg,)).fetchone()[0])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM memory WHERE merged_from IS NOT NULL"
        ).fetchone()[0], 0)

    def test_same_polarity_near_dupes_still_merge(self):
        a = _add_raw(self.mod, self.conn, DUP_A, 0.9)
        b = _add_raw(self.mod, self.conn, DUP_B, 0.85)
        report, out = _run_consolidate(self.mod, self.conn, force=True)

        self.assertEqual(report["merged"], 1)
        self.assertEqual(report["contested_clusters"], [])
        live = _live_rows(self.conn, a, b)
        self.assertEqual(sum(1 for v in live.values() if v is None), 1)

    def test_merge_contested_overrides_and_reports_merged(self):
        pos = _add_raw(self.mod, self.conn, POS, 0.9)
        neg = _add_raw(self.mod, self.conn, NEG, 0.9)
        report, out = _run_consolidate(self.mod, self.conn, force=True,
                                     merge_contested=True)

        self.assertEqual(report["merged"], 1)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertTrue(report["contested_clusters"][0]["merged"])
        # The override must leave a human-visible trace too (PRR-001: the
        # JSON report was previously the sole — and sometimes lying — audit
        # trail).
        self.assertIn("merged CONTESTED cluster", out)
        self.assertIn("--merge-contested override", out)
        live = _live_rows(self.conn, pos, neg)
        self.assertEqual(sum(1 for v in live.values() if v is None), 1)

    def test_dry_run_merge_contested_reports_not_merged(self):
        """PRR-001: --dry-run --merge-contested must NOT claim merged:true —
        nothing happened. The report entry is a fact-claim about the store."""
        pos = _add_raw(self.mod, self.conn, POS, 0.9)
        neg = _add_raw(self.mod, self.conn, NEG, 0.9)
        report, out = _run_consolidate(self.mod, self.conn, dry_run=True,
                                       force=True, merge_contested=True)

        self.assertTrue(report["dry_run"])
        self.assertTrue(report["merge_contested"])
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertFalse(report["contested_clusters"][0]["merged"])
        # Counterfactual aggregate (would-merge) stays distinct from the
        # per-cluster fact-claim.
        self.assertEqual(report["merged"], 1)
        self.assertIn("would merge CONTESTED cluster", out)
        # Summary must AGREE with the per-cluster preview (final-critic round):
        # "would merge under --merge-contested override", never the generic
        # "would not merge … pass --merge-contested" advice for a flag already
        # passed, and never the substring "merged" (#44 discipline).
        summary = [ln for ln in out.splitlines()
                   if ln.startswith("[zmem]") and "memories" in ln][-1]
        self.assertIn("would merge under --merge-contested override", summary)
        self.assertNotIn("would not merge", summary)
        self.assertNotIn("pass --merge-contested", summary)
        self.assertNotIn("merged", summary)
        # Nothing mutated: both rows live, no provenance.
        live = _live_rows(self.conn, pos, neg)
        self.assertTrue(all(v is None for v in live.values()))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM memory WHERE merged_from IS NOT NULL"
        ).fetchone()[0], 0)

    def test_merge_contested_rollback_reports_not_merged(self):
        """PRR-001: a failed merge under --merge-contested rolls back; the
        report entry must say merged:False (and the summary must count it)."""
        pos = _add_raw(self.mod, self.conn, POS, 0.9)
        neg = _add_raw(self.mod, self.conn, NEG, 0.9)

        def _boom(conn, keeper, absorbed):
            raise RuntimeError("injected mid-merge failure")

        with mock.patch.object(_consolidate_mod, "_absorb_into_keeper", _boom):
            report, out = _run_consolidate(self.mod, self.conn, force=True,
                                           merge_contested=True)

        self.assertEqual(report["merged"], 0)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertFalse(report["contested_clusters"][0]["merged"])
        self.assertIn("contested 1 cluster(s) (not merged", out)
        self.assertIn("rolled back", out)  # override-specific summary, not the generic advice
        live = _live_rows(self.conn, pos, neg)
        self.assertTrue(all(v is None for v in live.values()))

    def test_dry_run_summary_avoids_merged_substring(self):
        """PR feedback PRR-008: the #44 discipline (assertNotIn("merged",
        summary) in six existing tests) — a dry-run summary with a contested
        cluster must use the would-verb. The full stdout check is stronger:
        no dry-run line may carry the substring (the fixtures' content does
        not contain it)."""
        _add_raw(self.mod, self.conn, POS, 0.9)
        _add_raw(self.mod, self.conn, NEG, 0.9)
        _, out = _run_consolidate(self.mod, self.conn, dry_run=True, force=True)
        summary = [ln for ln in out.splitlines()
                   if ln.startswith("[zmem]") and "memories" in ln][-1]
        self.assertIn("would not merge", summary)
        self.assertNotIn("merged", summary)
        self.assertNotIn("merged", out)

    def test_mixed_cluster_reported_once_no_mirror(self):
        """A three-row mutually-similar cluster with mixed polarity is reported
        exactly once (no mirror re-report from the parked members)."""
        a = _add_raw(self.mod, self.conn, POS, 0.9)
        b = _add_raw(self.mod, self.conn, NEG, 0.9)
        c = _add_raw(self.mod, self.conn, MIX_C, 0.8)  # pos, similar to both
        report, out = _run_consolidate(self.mod, self.conn, force=True)

        self.assertEqual(out.count("CONTESTED cluster"), 1)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertEqual(len(report["contested_clusters"][0]["members"]), 3)
        self.assertEqual(report["merged"], 0)
        live = _live_rows(self.conn, a, b, c)
        self.assertEqual(len(live), 3)
        self.assertTrue(all(v is None for v in live.values()))

    def test_cadence_gate_skip_returns_report(self):
        _add_raw(self.mod, self.conn, POS, 0.9)
        # First run passes (no prior consolidation timestamp).
        _run_consolidate(self.mod, self.conn, force=True)
        # Second run without force hits the cadence gate (fresh timestamp, no
        # growth) and must return a report saying so.
        report, out = _run_consolidate(self.mod, self.conn)
        self.assertTrue(report["skipped_by_cadence_gate"])
        self.assertIn("skipped by cadence gate", out)
        self.assertEqual(report["merged"], 0)

    def test_cadence_gate_skip_with_contested_pair(self):
        """PR feedback PRR-027: a gated second run reports the skip and does
        not populate contested_clusters (no clustering ran)."""
        _add_raw(self.mod, self.conn, POS, 0.9)
        _add_raw(self.mod, self.conn, NEG, 0.9)
        first, _ = _run_consolidate(self.mod, self.conn, force=True)
        self.assertEqual(len(first["contested_clusters"]), 1)
        second, out = _run_consolidate(self.mod, self.conn)
        self.assertTrue(second["skipped_by_cadence_gate"])
        self.assertEqual(second["contested_clusters"], [])
        self.assertIn("skipped by cadence gate", out)


class CliJsonTest(unittest.TestCase):
    """CLI --json contract (PRR-004): stdout strictly json.loads-parseable,
    human prose on stderr; --merge-contested round-trip; host-independent
    (subprocess == plain CLI == what any host session runs)."""

    def setUp(self):
        self.mod, self.conn, self.tmp = _make_store(prefix="zmem-contested49-cli-")
        self.ids = (
            _add_raw(self.mod, self.conn, POS, 0.9),
            _add_raw(self.mod, self.conn, NEG, 0.9),
        )
        self.store_path = os.path.join(self.tmp, "store.sqlite")
        self.conn.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, True)

    def _cli(self, *extra):
        env = {
            **os.environ,
            "ZMEM_STORE": self.store_path,
            "ZMEM_MODELS_DIR": os.path.join(self.tmp, "no-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "ZMEM_CONSOLIDATE_MIN_INTERVAL_DAYS": "0",
        }
        return subprocess.run(
            [PYTHON, str(STORE_PY), "consolidate", "--force", *extra],
            env=env, capture_output=True, text=True, timeout=60,
        )

    def test_json_stdout_is_pure_and_reports_contested(self):
        result = self._cli("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)  # must parse with nothing else around
        self.assertEqual(report["mode"], "lexical")
        self.assertEqual(report["merged"], 0)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertFalse(report["contested_clusters"][0]["merged"])
        # Human prose lives on stderr, never stdout.
        self.assertNotIn("[zmem]", result.stdout)
        self.assertIn("[zmem]", result.stderr)

    def test_json_with_merge_contested_round_trip(self):
        result = self._cli("--merge-contested", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["merged"], 1)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertTrue(report["contested_clusters"][0]["merged"])

    def test_json_with_prune_round_trip(self):
        """PR feedback PRR-027: --json --prune stays parseable and carries the
        prune field."""
        result = self._cli("--prune", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertIn("pruned", report)
        self.assertNotIn("[zmem]", result.stdout)

    def test_json_lock_busy_emits_parseable_error(self):
        """PR feedback PRR-011: when another consolidation holds the
        single-flight lock, --json stdout must be exactly the error object
        (never the human skip line)."""
        token = self.mod._acquire_lock(
            "consolidate", self.mod.CONSOLIDATE_LOCK_STALE_SECONDS)
        self.assertIsNotNone(token)
        try:
            result = self._cli("--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(),
                             '{"error": "consolidate lock busy"}')
            self.assertIn("[zmem]", result.stderr)  # human line went to stderr
        finally:
            self.mod._release_lock("consolidate", token)

    def test_plain_cli_both_rows_live_after_force(self):
        """AC1 host-independence: plain CLI invocation (what a CC session or a
        cron job runs) leaves both contradiction rows live."""
        result = self._cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CONTESTED cluster", result.stdout)
        conn = self.mod.connect()
        try:
            rows = conn.execute(
                "SELECT count(*) FROM memory WHERE superseded_at IS NULL"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 2)

    def test_json_failure_path_leaves_stdout_clean(self):
        """Under --json an exception inside consolidate() must never put
        non-JSON bytes on stdout: the traceback goes to stderr, stdout stays
        empty, and the exit code is nonzero (reviewer finding #3)."""
        conn = self.mod.connect()
        try:
            # TG-3(a) (the round-1 review comment): this leg must fail
            # AFTER initialization and INSIDE consolidate(), or it cannot
            # prove the failure site. Dropping a table does NOT: the CLI's
            # own _prepare_store (init_db + migrate) recreates it before
            # consolidate() runs, so the old injection produced no
            # consolidate-time failure at all. A trigger that aborts on the
            # consolidation's OWN write fails deterministically inside the
            # run, with a marker no other failure can produce.
            conn.execute(
                "CREATE TRIGGER zmem_tg3a_fail BEFORE INSERT ON meta "
                "WHEN NEW.key = 'last_consolidation' BEGIN "
                "SELECT RAISE(ABORT, 'TG3A_MARKER_inside_consolidate'); END")
            conn.commit()
        finally:
            conn.close()
        result = self._cli("--json")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "", result.stdout[:200])
        self.assertTrue(result.stderr.strip(), "expected a traceback on stderr")
        # TG-3(a) (the round-1 review comment): the assertions above cannot
        # tell WHICH site failed -- an initialization failure BEFORE
        # consolidate() would satisfy them too. The injected marker and the
        # failing frame must both be inside consolidate().
        self.assertIn("TG3A_MARKER_inside_consolidate", result.stderr,
                      "the injected marker must reach stderr: %r"
                      % (result.stderr[-600:],))
        self.assertIn("consolidate.py", result.stderr,
                      "the failure must be inside consolidate(), not in "
                      "initialization: %r" % (result.stderr[-600:],))


class CosineContestedTest(unittest.TestCase):
    """Cosine-path guard via stub embeddings + real vec0 table (skipped when
    the sqlite build lacks vec0, mirroring test_consolidate_lossy.py)."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="zmem-contested49-cos-")
        self.tmp = tmp
        models = Path(tmp) / "no-models"
        models.mkdir()
        self.mod = _load_store_module(Path(tmp) / "s.sqlite", models)
        self.conn = self.mod.connect()
        self.mod.init_db(self.conn)
        self.mod.migrate(self.conn)
        have_vec = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE name='memory_vec'"
        ).fetchone()
        if not have_vec:
            self.skipTest("memory_vec (vec0) unavailable in this sqlite build")

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, True)

    def _vec(self, *values):
        dim = 384
        vals = list(values) + [0.0] * (dim - len(values))
        return struct.pack(f"{dim}f", *vals)

    def _add_embedded(self, content, confidence, embedding, rc=0):
        mid = self.mod.add_memory(self.conn, namespace=NS, type_="fact",
                                  content=content, signal="test",
                                  confidence=confidence)
        self.conn.execute(
            "UPDATE memory SET embedding=?, embedding_model='test-stub', "
            "retrieval_count=? WHERE id=?", (embedding, rc, mid))
        self.conn.execute("DELETE FROM memory_vec WHERE memory_id=?", (mid,))
        self.conn.execute(
            "INSERT INTO memory_vec(embedding, memory_id) VALUES (?, ?)",
            (embedding, mid))
        self.conn.commit()
        return mid

    def _consolidate(self):
        stub = mock.Mock()
        stub.is_available.return_value = True
        buf = io.StringIO()
        with mock.patch.object(_consolidate_mod, "_embeddings", stub):
            with redirect_stdout(buf):
                report = self.mod.consolidate(self.conn, force=True)
        return report, buf.getvalue()

    def test_snapshot_cosine_preview_matches_the_regular_preview(self):
        import math

        a = self._add_embedded(POS, 0.9, self._vec(1.0, 0.0))
        b = self._add_embedded(NEG, 0.85, self._vec(math.cos(0.4), math.sin(0.4)))
        stub = mock.Mock()
        stub.is_available.return_value = True
        with mock.patch.object(_consolidate_mod, "_embeddings", stub):
            with redirect_stdout(io.StringIO()):
                expected = self.mod.consolidate(
                    self.conn, namespace=NS, force=True, dry_run=True,
                )
            with (
                ExitStack() as resources,
                mock.patch.object(_consolidate_mod, "_PREVIEW_MIN_SEEDS", 1),
                mock.patch.object(
                    _consolidate_mod, "_open_preview_vector_snapshot",
                    wraps=_consolidate_mod._open_preview_vector_snapshot,
                ) as open_snapshot,
                redirect_stdout(io.StringIO()),
            ):
                actual = self.mod.consolidate(
                    self.conn, namespace=NS, force=True, dry_run=True,
                    preview_resources=resources,
                )
                open_snapshot.assert_called_once()
        self.assertEqual(actual.pop("vector_ranking"), "preview_snapshot")
        self.assertEqual(actual, expected)
        self.assertTrue(all(value is None for value in _live_rows(self.conn, a, b).values()))

    def test_cosine_path_contested_not_merged(self):
        import math
        a = self._add_embedded(POS, 0.9, self._vec(1.0, 0.0), rc=0)
        b = self._add_embedded(NEG, 0.85, self._vec(math.cos(0.4), math.sin(0.4)))
        report, out = self._consolidate()

        self.assertEqual(report["mode"], "cosine")
        self.assertEqual(report["merged"], 0)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertIn("CONTESTED cluster", out)
        live = _live_rows(self.conn, a, b)
        self.assertTrue(all(v is None for v in live.values()))

    def test_cosine_fresh_seed_merges_contested_member(self):
        """Contested members stay NEIGHBOR-eligible: A(pos)/B(neg) contest and
        park; a later fresh seed D(neg), similar to B but NOT to A, still
        merges with B. Geometry: A at 0deg, B at ~23deg (cos(A,B)~0.92),
        D at ~55deg (cos(D,B)~0.87, cos(D,A)~0.57 < 0.80)."""
        import math
        a = self._add_embedded(POS, 0.95, self._vec(1.0, 0.0), rc=5)
        b = self._add_embedded(NEG, 0.9, self._vec(math.cos(0.4), math.sin(0.4)))
        d = self._add_embedded(
            "don't run migrations before deploy",
            0.8, self._vec(math.cos(0.96), math.sin(0.96)))
        report, out = self._consolidate()

        # One contested cluster {A, B} reported; D absorbed B (same polarity).
        self.assertEqual(out.count("CONTESTED cluster"), 1)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertEqual(report["merged"], 1)
        self.assertEqual(
            {m["polarity"] for m in report["contested_clusters"][0]["members"]},
            {"pos", "neg"})
        # A live; B tombstoned into D; D live holding provenance.
        self.assertIsNone(_live_rows(self.conn, a)[a])
        b_state = _live_rows(self.conn, b)[b]
        self.assertIsNotNone(b_state)
        row = self.conn.execute(
            "SELECT merged_from FROM memory WHERE id=?", (d,)).fetchone()
        self.assertEqual(row["merged_from"], b)

    def test_cosine_rollback_parking_keeps_members_neighbor_eligible(self):
        """Feedback-reviewer finding: a contested-override cluster that
        ROLLs BACK parks its members (merged:False in the report) WITHOUT
        blocking a later fresh-seed merge — same geometry as above, with the
        first absorb injected to fail."""
        import math
        a = self._add_embedded(POS, 0.95, self._vec(1.0, 0.0), rc=5)
        b = self._add_embedded(NEG, 0.9, self._vec(math.cos(0.4), math.sin(0.4)))
        d = self._add_embedded(
            "don't run migrations before deploy",
            0.8, self._vec(math.cos(0.96), math.sin(0.96)))

        real = self.mod._absorb_into_keeper
        calls = {"n": 0}

        def _flaky(conn, keeper, absorbed, *, now):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("injected first-cluster failure")
            return real(conn, keeper, absorbed, now=now)

        stub = mock.Mock()
        stub.is_available.return_value = True
        buf = io.StringIO()
        with mock.patch.object(_consolidate_mod, "_embeddings", stub):
            with mock.patch.object(_consolidate_mod, "_absorb_into_keeper", _flaky):
                with redirect_stdout(buf):
                    report = self.mod.consolidate(self.conn, force=True,
                                                  merge_contested=True)
        out = buf.getvalue()

        # The {A, B} contested-override cluster rolled back (call 1 raised):
        # reported merged:False, nothing tombstoned for it.
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertFalse(report["contested_clusters"][0]["merged"])
        self.assertEqual(report["merged"], 1)  # D's merge of B succeeded
        # A stayed live (rollback); B was merged into the fresh seed D.
        self.assertIsNone(_live_rows(self.conn, a)[a])
        self.assertIsNotNone(_live_rows(self.conn, b)[b])
        row = self.conn.execute(
            "SELECT merged_from FROM memory WHERE id=?", (d,)).fetchone()
        self.assertEqual(row["merged_from"], b)


def _write_judge(tmp: Path, verdict: str) -> str:
    """Write a fake local NLI judge that prints ``verdict`` and return a
    ZMEM_NLI_CMD argv template that invokes it. ``verdict`` may contain
    characters that are invalid in a Windows filename (e.g. '?'), so the
    script basename is sanitized while the printed verdict stays verbatim.
    The judge ignores its stdin (the two-sentence contract is truncated
    first-sentences we do not need to exercise here) and always emits the same
    verdict — enough to pin consolidate's all-entailment gate semantics."""
    import re as _re
    safe = _re.sub(r"[^A-Za-z0-9_]", "_", verdict)
    script = tmp / f"nli_fake_{safe}.py"
    script.write_text(
        "import sys\n"
        f"sys.stdout.write({verdict!r} + '\\n')\n"
    )
    return f'"{sys.executable}" "{script}"'


def _write_seq_judge(tmp: Path, name: str, verdicts: list[str]) -> str:
    """A judge whose per-CALL verdict follows a scripted sequence (F-010).

    Each judge invocation is a fresh process, so the call counter lives in a
    STATE FILE next to the script; call N returns ``verdicts[N]`` (clamped to
    the last). Call order is deterministic (consolidate is single-threaded and
    the flagged-pair list is built in member order). Returns the argv template
    exactly like ``_write_judge``."""
    script = tmp / f"nli_seq_{name}.py"
    state = tmp / f"nli_seq_{name}.count"
    script.write_text(
        "import sys\n"
        f"STATE = r'{state}'\n"
        f"VERDICTS = {verdicts!r}\n"
        "n = 0\n"
        "try:\n"
        "    n = int(open(STATE).read())\n"
        "except OSError:\n"
        "    pass\n"
        "try:\n"
        "    open(STATE, 'w').write(str(n + 1))\n"
        "except OSError:\n"
        "    pass\n"
        "for _ in sys.stdin:\n"
        "    pass\n"
        "sys.stdout.write(VERDICTS[min(n, len(VERDICTS) - 1)] + '\\n')\n"
    )
    return f'"{sys.executable}" "{script}"'


def _seq_judge_calls(tmp: Path, name: str) -> int:
    """How many times the seq judge above was invoked (for asserting the
    flagged-PAIR COUNT, pinning the all-pairs semantics of PRR-004)."""
    state = tmp / f"nli_seq_{name}.count"
    try:
        return int(state.read_text())
    except OSError:
        return 0


class NliJudgeExtensionTest(unittest.TestCase):
    """Issue #62, 7.5: the optional LOCAL NLI judge consulted for mixed-polarity
    clusters BEFORE they park contested. ONLY an ``entailment`` verdict on
    EVERY polarity-flagged pair un-parks (merges); neutral/contradiction/
    crash/non-zero/garbage all fall back to parking. The env var is read
    lazily, so each test mocks its own ZMEM_NLI_CMD."""

    def setUp(self):
        self.mod, self.conn, self.tmp = _make_store()
        self.tmp_path = Path(self.tmp)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, True)

    def _run(self, judge_cmd=None, **kwargs):
        env = {"ZMEM_NLI_CMD": judge_cmd} if judge_cmd else {}
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            with redirect_stdout(buf):
                report = self.mod.consolidate(self.conn, force=True, **kwargs)
        return report, buf.getvalue()

    def test_entailment_unparks_contested_cluster(self):
        pos = _add_raw(self.mod, self.conn, POS, 0.9)
        neg = _add_raw(self.mod, self.conn, NEG, 0.9)
        cmd = _write_judge(self.tmp_path, "entailment")
        report, out = self._run(cmd)

        # The judge resolved the flagged pair as entailment: the cluster MERGES
        # instead of parking — one row tombstoned, the merged:true entry
        # reported (transparently, so the merge is never silent).
        self.assertEqual(report["merged"], 1)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertTrue(report["contested_clusters"][0]["merged"])
        live = _live_rows(self.conn, pos, neg)
        self.assertEqual(sum(1 for v in live.values() if v is None), 1)
        self.assertIn("NLI judge", out)

    def test_entailment_dry_run_previews_merge(self):
        """A dry run consults the judge too, so the preview matches the real
        run (the judge is consulted BEFORE the dry_run split)."""
        _add_raw(self.mod, self.conn, POS, 0.9)
        _add_raw(self.mod, self.conn, NEG, 0.9)
        cmd = _write_judge(self.tmp_path, "entailment")
        report, out = self._run(cmd, dry_run=True)
        self.assertEqual(report["merged"], 1)  # would-be count, dry_run=True
        self.assertEqual(len(report["contested_clusters"]), 1)
        # PRR-001: a dry run NEVER claims merged:true — the entry's merged
        # stays False even when the judge un-parked the cluster.
        self.assertFalse(report["contested_clusters"][0]["merged"])
        self.assertIn("NLI judge", out)

    def test_neutral_verdict_parks_cluster(self):
        pos = _add_raw(self.mod, self.conn, POS, 0.9)
        neg = _add_raw(self.mod, self.conn, NEG, 0.9)
        cmd = _write_judge(self.tmp_path, "neutral")
        report, out = self._run(cmd)

        self.assertEqual(report["merged"], 0)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertFalse(report["contested_clusters"][0]["merged"])
        self.assertIn("CONTESTED cluster", out)
        self.assertIn("NOT merged (contested)", out)

    def test_garbage_stdout_parks_cluster(self):
        """A judge that prints garbage is treated exactly like neutral — an
        unreadable verdict must never auto-merge."""
        _add_raw(self.mod, self.conn, POS, 0.9)
        _add_raw(self.mod, self.conn, NEG, 0.9)
        cmd = _write_judge(self.tmp_path, "maybe?")
        report, out = self._run(cmd)
        self.assertEqual(report["merged"], 0)
        self.assertEqual(len(report["contested_clusters"]), 1)

    def test_crash_parks_cluster(self):
        """A judge argv that fails to launch (missing script => OSError) must
        degrade to park, never to merge."""
        _add_raw(self.mod, self.conn, POS, 0.9)
        _add_raw(self.mod, self.conn, NEG, 0.9)
        cmd = f'"{sys.executable}" "{self.tmp_path / "does-not-exist.py"}"'
        report, out = self._run(cmd)
        self.assertEqual(report["merged"], 0)
        self.assertEqual(len(report["contested_clusters"]), 1)

    def test_nonzero_exit_parks_cluster(self):
        """A judge that exits nonzero is treated as neutral (park)."""
        script = self.tmp_path / "nli_exit1.py"
        script.write_text("import sys; sys.exit(1)\n")
        _add_raw(self.mod, self.conn, POS, 0.9)
        _add_raw(self.mod, self.conn, NEG, 0.9)
        cmd = f'"{sys.executable}" "{script}"'
        report, out = self._run(cmd)
        self.assertEqual(report["merged"], 0)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertIn("CONTESTED cluster", out)

    def test_two_flagged_pairs_partial_entailment_parks(self):
        """REAL multi-pair all-entailment semantics (F-010/PRR-003/PRR-004).

        A 3-member mixed cluster (POS, NEG, rarely-MIX_C) has TWO
        polarity-flagged pairs: POS↔NEG and NEG↔MIX_C ('rarely' carries no
        negator, so MIX_C is positive polarity). A judge that answers
        entailment for the FIRST pair and neutral for the SECOND must PARK the
        whole cluster — all-entailment, not any-entailment. The retired test
        this replaces seeded only ONE flagged pair (its judge also never
        returned entailment), so all- and any-entailment were analytically
        indistinguishable to the suite — mutation testing could not catch a
        loop-logic regression. The call-count state file additionally pins
        that BOTH pairs were actually judged."""
        a = _add_raw(self.mod, self.conn, POS, 0.9)
        b = _add_raw(self.mod, self.conn, NEG, 0.9)
        c = _add_raw(self.mod, self.conn, MIX_C, 0.8)
        cmd = _write_seq_judge(self.tmp_path, "partial", ["entailment", "neutral"])
        report, out = self._run(cmd)
        self.assertEqual(report["merged"], 0)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertFalse(report["contested_clusters"][0]["merged"])
        # BOTH flagged pairs were judged (the all-pairs fix, PRR-004): one
        # entailment was not enough to stop judging the second.
        self.assertEqual(_seq_judge_calls(self.tmp_path, "partial"), 2)
        # The whole cluster parked: every member stays live.
        for mid in (a, b, c):
            self.assertIsNone(_live_rows(self.conn, mid)[mid])

    def test_two_flagged_pairs_all_entailment_merges(self):
        """The mirror of the partial case: when EVERY flagged pair (both of
        them) is judged entailment, the cluster un-parks and merges — proving
        the park above was the all-entailment gate refusing, not a broken
        judge plumbing."""
        _add_raw(self.mod, self.conn, POS, 0.9)
        _add_raw(self.mod, self.conn, NEG, 0.9)
        _add_raw(self.mod, self.conn, MIX_C, 0.8)
        cmd = _write_seq_judge(self.tmp_path, "allentail", ["entailment", "entailment"])
        report, out = self._run(cmd)
        self.assertEqual(_seq_judge_calls(self.tmp_path, "allentail"), 2)
        self.assertEqual(report["merged"], 2, report)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertTrue(report["contested_clusters"][0]["merged"])


    def test_nli_call_budget_stops_pair_loop(self):
        """Issue #77: ZMEM_NLI_MAX_CALLS=1 stops the flagged-pair loop after
        one judge invocation and leaves the contested cluster unmerged."""
        _add_raw(self.mod, self.conn, POS, 0.9)
        _add_raw(self.mod, self.conn, NEG, 0.9)
        _add_raw(self.mod, self.conn, MIX_C, 0.8)
        cmd = _write_seq_judge(self.tmp_path, "budget1", ["entailment"])
        env = {"ZMEM_NLI_CMD": cmd, "ZMEM_NLI_MAX_CALLS": "1"}
        buf = io.StringIO()
        err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            with redirect_stdout(buf), redirect_stderr(err):
                report = self.mod.consolidate(self.conn, force=True)
        self.assertEqual(_seq_judge_calls(self.tmp_path, "budget1"), 1)  # PRR-009: exactly one call
        self.assertEqual(report["merged"], 0, report)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertFalse(report["contested_clusters"][0]["merged"])
        live = self.conn.execute(
            "SELECT count(*) FROM memory WHERE superseded_at IS NULL"
        ).fetchone()[0]
        self.assertEqual(live, 3)
        self.assertIn("budget exhausted", err.getvalue())

    def test_nli_call_budget_invalid_value_falls_back_to_default(self):
        """Issue #77: ZMEM_NLI_MAX_CALLS=not-an-integer falls back to
        NLI_DEFAULT_MAX_CALLS=64 — the judge still runs (no accidental
        zero-cap), the constants exist with the contract values, and the
        all-entailment cluster merges exactly as without the knob."""
        self.assertEqual(self.mod.NLI_DEFAULT_MAX_CALLS, 64)
        self.assertEqual(self.mod.NLI_DEFAULT_MAX_SECONDS, 30.0)
        _add_raw(self.mod, self.conn, POS, 0.9)
        _add_raw(self.mod, self.conn, NEG, 0.9)
        _add_raw(self.mod, self.conn, MIX_C, 0.8)
        cmd = _write_seq_judge(self.tmp_path, "budgetbad", ["entailment"])
        env = {"ZMEM_NLI_CMD": cmd, "ZMEM_NLI_MAX_CALLS": "not-an-integer"}
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            with redirect_stdout(buf):
                report = self.mod.consolidate(self.conn, force=True)
        self.assertGreaterEqual(_seq_judge_calls(self.tmp_path, "budgetbad"), 2)
        self.assertEqual(report["merged"], 2, report)

    def test_nli_time_budget_uses_fake_clock(self):
        """Issue #77: the injected clock drives the run-wide time budget — a
        clock past the deadline denies every judge call and the cluster parks
        with the time-limit reason on stderr."""
        _add_raw(self.mod, self.conn, POS, 0.9)
        _add_raw(self.mod, self.conn, NEG, 0.9)
        _add_raw(self.mod, self.conn, MIX_C, 0.8)
        cmd = _write_seq_judge(self.tmp_path, "timebudget", ["entailment"])
        env = {"ZMEM_NLI_CMD": cmd}
        fake_now = [0.0]

        def fake_clock():
            fake_now[0] += 1000.0
            return fake_now[0]

        buf = io.StringIO()
        err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(self.mod.time, "monotonic", fake_clock):
                with redirect_stdout(buf), redirect_stderr(err):
                    report = self.mod.consolidate(self.conn, force=True)
        self.assertEqual(_seq_judge_calls(self.tmp_path, "timebudget"), 0)
        self.assertEqual(report["merged"], 0, report)
        self.assertEqual(len(report["contested_clusters"]), 1)
        self.assertFalse(report["contested_clusters"][0]["merged"])
        self.assertIn("time limit", err.getvalue())

    def test_nli_budget_warning_emitted_once_per_run(self):
        """Issue #77 (final-critic round): the exhaustion warning is ONE PER
        consolidate() RUN — a run-wide budget shared across several contested
        clusters prints the reason exactly once, and every post-exhaustion
        cluster stays parked even under --merge-contested."""
        clusters = []
        for i, ns in enumerate(("project:budget-warn-1",
                                "project:budget-warn-2",
                                "project:budget-warn-3")):
            pos_id = _add_raw(self.mod, self.conn,
                              POS + f" variant {i}", 0.9, namespace=ns)
            neg_id = _add_raw(self.mod, self.conn,
                              NEG + f" variant {i}", 0.9, namespace=ns)
            clusters.append((ns, pos_id, neg_id))
        cmd = _write_seq_judge(self.tmp_path, "warnonce", ["entailment"])
        env = {"ZMEM_NLI_CMD": cmd, "ZMEM_NLI_MAX_CALLS": "1"}
        buf = io.StringIO()
        err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            with redirect_stdout(buf), redirect_stderr(err):
                report = self.mod.consolidate(self.conn, force=True,
                                              merge_contested=True)
        self.assertEqual(err.getvalue().count("budget exhausted"), 1,
                         f"warning must be once per run; stderr={err.getvalue()!r}")
        # PRR-002: budget-denied parks are id-only on stdout — no content
        # previews (the 'neg:'/'pos:' content listing is reserved for genuine
        # contested parks where the judge ran out of budget was NOT the cause).
        self.assertNotIn("always run migrations before deploy", buf.getvalue())
        self.assertNotIn("never run migrations before deploy", buf.getvalue())
        self.assertIn("NLI judge budget exhausted", buf.getvalue())
        # Exactly ONE cluster gets the single budgeted call (entailment ->
        # merged); the other two are denied by the exhausted budget and stay
        # parked despite --merge-contested. WHICH cluster merges depends on
        # consolidate's row ordering, so assert the aggregate shape: one
        # merged entry, two parked entries, and within every cluster both
        # members share the same fate (merged cluster: one absorbed; parked
        # clusters: both live).
        merged = [c for c in report["contested_clusters"] if c["merged"]]
        parked = [c for c in report["contested_clusters"] if not c["merged"]]
        self.assertEqual(len(merged), 1, report)
        self.assertEqual(len(parked), 2, report)
        absorbed = [mid for ns, pos_id, neg_id in clusters
                    for mid in (pos_id, neg_id)
                    if _live_rows(self.conn, mid)[mid] is not None]
        self.assertEqual(len(absorbed), 1,
                         "exactly the merged cluster's absorbed member is "
                         "superseded; parked clusters keep both members live")

    def test_nli_diagnostics_contain_ids_not_content(self):
        """Issue #77: judge diagnostics carry member ids, pair indexes, and
        the verdict — never member content, on either stream."""
        pos_id = _add_raw(self.mod, self.conn,
                          "release train always deploys after staging canary "
                          "passes checks NLI_SECRET_7f2b", 0.9)
        neg_id = _add_raw(self.mod, self.conn,
                          "release train never deploys after staging canary "
                          "passes checks", 0.9)
        cmd = _write_judge(self.tmp_path, "entailment")
        env = {"ZMEM_NLI_CMD": cmd}
        buf = io.StringIO()
        err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            with redirect_stdout(buf), redirect_stderr(err):
                report = self.mod.consolidate(self.conn, force=True)
        out = buf.getvalue()
        self.assertEqual(report["merged"], 1, report)
        self.assertNotIn("always deploys after the staging", out)
        self.assertNotIn("never deploys after the staging", out)
        self.assertNotIn("NLI_SECRET_7f2b", out)
        self.assertNotIn("NLI_SECRET_7f2b", err.getvalue())
        self.assertIn(pos_id, out)
        self.assertIn(neg_id, out)
        self.assertIn("pair 0", out)
        # PRR-006: the committed nli-sensitive fixture drives the same
        # matcher — its secret-like rows must appear by ID only, and the
        # expected-ids/content-present contract must hold.
        fixture = json.loads(
            (REPO_ROOT / "tests" / "fixtures" / "consolidate"
             / "nli-sensitive.json").read_text(encoding="utf-8"))
        expected = json.loads(
            (REPO_ROOT / "tests" / "fixtures" / "consolidate"
             / "nli-sensitive.expected.json").read_text(encoding="utf-8"))
        self.assertEqual(expected["content_present"], False)
        import importlib as _ii
        _cmod = _ii.import_module("storelib.consolidate")
        fx_members = [
            (fixture["left"]["id"], fixture["left"]["text"],
             _cmod._polarity_signature(fixture["left"]["text"])),
            (fixture["right"]["id"], fixture["right"]["text"],
             _cmod._polarity_signature(fixture["right"]["text"])),
        ]
        if fx_members[0][2] == fx_members[1][2]:
            flipped = "never " + fx_members[1][1]
            fx_members[1] = (fx_members[1][0], flipped,
                             _cmod._polarity_signature(flipped))
        buf2, err2 = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            with redirect_stdout(buf2), redirect_stderr(err2):
                fx_verdict = _cmod._nli_judge_all_entail(fx_members)
        fx_out = buf2.getvalue() + err2.getvalue()
        self.assertEqual(fx_verdict, True)
        for mid in expected["expected_ids"]:
            self.assertIn(mid, fx_out)
        self.assertNotIn("NLI_SECRET_LEFT_7f2b", fx_out)
        self.assertNotIn("NLI_SECRET_RIGHT_91ac", fx_out)


class ConsolidatedIdsGrowthTest(unittest.TestCase):
    """Issue #62, 7.4 + c76 (Claude Code round 4 coverage list):
    ``report["consolidated_ids"]`` — organize's compression candidate list —
    must contain ONLY keepers whose content this run actually GREW. A cluster
    that merged purely already-represented content (a strict-substring
    absorbed row) appended nothing, and compressing such a keeper would
    truncate content consolidation never touched AND churn the summary member
    ids for nothing (F-002 blast radius)."""

    def setUp(self):
        self.mod, self.conn, self.tmp = _make_store(prefix="zmem-consids-")

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, True)

    def test_noop_absorb_is_not_scheduled_for_compression(self):
        ns_noop = "project:consids-noop"
        ns_grow = "project:consids-grow"
        # No-op cluster (same namespace): the ABSORBED row is a strict
        # substring of the keeper -> "already-represented", nothing appended.
        keeper_noop = _add_raw(self.mod, self.conn,
                               "always run migrations before deploy every time", 0.95)
        _add_raw(self.mod, self.conn, "always run migrations before deploy", 0.85)
        # Growth cluster (other namespace): the ABSORBED row carries a unique
        # tail the keeper lacks -> appended, keeper grew.
        keeper_grow = _add_raw(self.mod, self.conn,
                               "orion deploy checks the rollout dashboard", 0.95)
        _add_raw(self.mod, self.conn,
                 "orion deploy checks the rollout dashboard hourly for trends", 0.85)

        buf = io.StringIO()
        with redirect_stdout(buf):
            report = self.mod.consolidate(self.conn, force=True,
                                          collect_run_ids=True)

        self.assertEqual(report["merged"], 2, report)
        run_ids = report.get("consolidated_ids")
        self.assertIsNotNone(run_ids, "collect_run_ids=True must populate the key")
        self.assertIn(keeper_grow, run_ids,
                      "a keeper that GREW must be scheduled for compression")
        self.assertNotIn(keeper_noop, run_ids,
                         "a no-op absorb (already-represented) must NOT be "
                         "scheduled: this run did not grow that keeper")
        # The no-op keeper's content is unchanged (nothing was appended).
        row = self.conn.execute(
            "SELECT content FROM memory WHERE id=?", (keeper_noop,)).fetchone()
        self.assertEqual(row["content"],
                         "always run migrations before deploy every time")
        # The growth keeper's content DID grow (unique tail preserved).
        grown = self.conn.execute(
            "SELECT content FROM memory WHERE id=?", (keeper_grow,)).fetchone()
        self.assertIn("hourly for trends", grown["content"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
