"""Public CLI guardrails for the issue 621 evidence scorecard."""

import hashlib
import json
import os
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

import test_product_scorecard
from test_product_scorecard import CACHING, NEW, OLD, REPLAY_FIXTURES, ROOT, RUNNER


class ScorecardEdges(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix="zmem-scorecard-edges-")
        cls.directory = Path(cls.scratch.name)
        cls.store = cls.directory / "store.sqlite"
        cls.gold = cls.directory / "gold.jsonl"
        cls.output = cls.directory / "report.json"
        cls.row = cls.directory / "row.json"
        cls.baseline = cls.directory / "baseline.json"
        cls.pairs = cls.directory / "pairs.json"

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    def run_eval(self, items, *flags, report=True, cwd=ROOT):
        self.gold.write_text("".join(json.dumps(item) + "\n" for item in items), encoding="utf-8")
        self.output.unlink(missing_ok=True)
        args = [sys.executable, str(RUNNER), "--store", str(self.store), "--gold", str(self.gold)]
        if report:
            args.extend(["--json-out", str(self.output)])
        args.extend(flags)
        with (self.directory / "stdout").open("wb") as out, (self.directory / "stderr").open("wb") as err:
            result = subprocess.run(args, cwd=cwd, stdout=out, stderr=err, timeout=180, check=False)
        with (self.directory / "stderr").open("rb") as err:
            self.diagnostic = err.read(4096).decode("utf-8", errors="replace")
        parsed = json.loads(self.output.read_text(encoding="utf-8")) if self.output.exists() else None
        return result.returncode, parsed

    @staticmethod
    def positive(identifier="positive", ids=None):
        return test_product_scorecard.ScorecardAcceptance.item(identifier, [OLD] if ids is None else ids)

    @staticmethod
    def negative():
        return {"id": "silent", "bucket": "negative-control", "moment": "user-prompt",
                "namespace": "project:scorecard-empty", "expect": "silent", "query": "zxxyunmatchedterm"}

    def test_empty_and_one_sided_denominators(self):
        code, report = self.run_eval([], "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        card = report["scorecard"]
        self.assertEqual(card["status"], "insufficient_evidence")
        self.assertEqual(card["denominators"]["positive"], 0)
        self.assertEqual(card["denominators"]["negative"], 0)
        self.assertIsNone(card["metrics"]["hit_at_k"])
        self.assertIsNone(card["metrics"]["false_injection_rate"])
        code, report = self.run_eval([self.negative()], "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        card = report["scorecard"]
        self.assertEqual(card["denominators"]["positive"], 0)
        self.assertEqual(card["denominators"]["negative"], 1)
        self.assertIsNone(card["metrics"]["hit_at_k"])
        self.assertEqual(card["metrics"]["false_injection_rate"], 0.0)
        self.assertIsInstance(card["metrics"]["false_injection_rate"], float)
        code, report = self.run_eval([self.positive()], "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        self.assertEqual(report["scorecard"]["denominators"]["negative"], 0)
        self.assertIsNone(report["scorecard"]["metrics"]["false_injection_rate"])

    def test_reasons_time_and_rendered_cost(self):
        items = [self.positive(), self.positive("future", [NEW]),
                 self.positive("missing", ["absent-evidence"])]
        code, report = self.run_eval(items, "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        card = report["scorecard"]
        self.assertEqual(card["reason_counts"]["missing_reference"], 1)
        self.assertEqual(card["reason_counts"]["future_reference"], 1)
        self.assertEqual(card["denominators"]["positive"], 1)
        self.assertEqual(card["evidence"]["misses"], 0)
        row = next(item for item in report["per_item"] if item["id"] == "positive")
        self.assertGreater(card["rendering"]["tokens_used"], 0)
        self.assertEqual(card["rendering"]["tokens_used"], row["tokens_used"])
        self.assertEqual(card["rendering"]["tokens_budget"], row["tokens_budget"])
        self.assertNotIn(NEW, next(item for item in report["per_item"] if item["id"] == "future")["rendered_ids"])

    def test_provenance_summary_and_comparison(self):
        code, report = self.run_eval([self.positive()], "--scorecard", "--scorecard-row-out", str(self.row))
        self.assertEqual(code, 0, self.diagnostic)
        card = report["scorecard"]
        self.assertEqual(card["provenance"]["corpus_sha256"], hashlib.sha256(self.gold.read_bytes()).hexdigest())
        self.assertEqual(json.loads(self.row.read_text(encoding="utf-8")), card)
        card["provenance"]["build"] = "0" * 64
        self.baseline.write_text(json.dumps(report), encoding="utf-8")
        code, _ = self.run_eval([self.positive()], "--scorecard", "--scorecard-baseline", str(self.baseline))
        self.assertEqual(code, 0, self.diagnostic)
        card["comparability"]["eligible_sha256"] = "f" * 64
        self.baseline.write_text(json.dumps(report), encoding="utf-8")
        self.row.write_text("existing row", encoding="utf-8")
        code, result = self.run_eval([self.positive()], "--scorecard", "--scorecard-baseline", str(self.baseline),
                                     "--scorecard-row-out", str(self.row))
        self.assertEqual(code, 2, self.diagnostic)
        self.assertIsNone(result)
        self.assertEqual(self.row.read_text(encoding="utf-8"), "existing row")

    def test_admission_settings_change_baseline_compatibility(self):
        with patch.dict(os.environ, {"ZMEM_INJECT_FLOOR_PROMPT": "0.25"}):
            code, _ = self.run_eval([self.positive()], "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        shutil.copyfile(self.output, self.baseline)
        with patch.dict(os.environ, {"ZMEM_INJECT_FLOOR_PROMPT": "0.75"}):
            code, _ = self.run_eval([self.positive()], "--scorecard", "--scorecard-baseline", str(self.baseline))
        self.assertEqual(code, 2, self.diagnostic)
        self.assertIn("settings differ", self.diagnostic)

    def test_precision_gate_uses_only_eligible_positives(self):
        items = [
            {**self.positive("miss", [NEW]), "k": 1, "as_of": "2026-02-10T00:00:00Z",
             "query": "caching release policy during the maintenance window"},
            {**self.positive("unmeasured", [OLD, "absent-evidence"]), "k": 1},
        ]
        flags = ("--fail-under-precision", "0.25")
        code, report = self.run_eval(items, "--scorecard", *flags)
        self.assertEqual(code, 1, self.diagnostic)
        self.assertEqual(report["metrics"]["precision_at_k"], 0.5)
        self.assertEqual(report["scorecard"]["metrics"]["precision_at_k"], 0.0)
        if (ROOT / ".git").exists():
            code, _ = self.run_eval(items, *flags)
            self.assertEqual(code, 0, self.diagnostic)

    def test_outputs_use_expanded_home(self):
        current = self.directory / "cwd"
        home = self.directory / "home"
        (current / "~").mkdir(parents=True)
        home.mkdir()
        row = current / "~" / "combined.json"
        profile_row = current / "~" / "profile.json"
        with patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            code, _ = self.run_eval([self.positive()], "--scorecard", "--json-out", "~/combined.json",
                                    "--profile-json-out", "~/profile.json", "--scorecard-row-out",
                                    str(row), report=False, cwd=current)
        self.assertEqual(code, 0, self.diagnostic)
        self.assertEqual(json.loads(row.read_text(encoding="utf-8"))["kind"], "injection")
        self.assertIn("scorecard", json.loads((home / row.name).read_text(encoding="utf-8")))
        self.assertTrue((home / profile_row.name).is_file())
        self.assertFalse(profile_row.exists())

    def test_invalid_pairs_refused_before_outputs(self):
        pair = {"id": "positive", "baseline_passed": False, "candidate_passed": True}
        bad_docs = [
            {"schema_version": 1, "pairs": [pair, pair]},
            {"schema_version": 1, "pairs": [{**pair, "id": "unknown"}]},
            {"schema_version": 2, "pairs": [pair]},
            {"schema_version": 1, "pairs": [{**pair, "answer": "private"}]},
            {"schema_version": 1, "pairs": [{**pair, "candidate_passed": 1}]},
        ]
        for doc in bad_docs:
            with self.subTest(doc=doc):
                self.pairs.write_text(json.dumps(doc), encoding="utf-8")
                self.row.unlink(missing_ok=True)
                code, report = self.run_eval([self.positive()], "--scorecard", "--scorecard-paired", str(self.pairs),
                                             "--scorecard-row-out", str(self.row))
                self.assertEqual(code, 2, self.diagnostic)
                self.assertIsNone(report)
                self.assertFalse(self.row.exists())
        self.pairs.write_bytes(b" " * (33 * 1024 * 1024))
        code, report = self.run_eval([self.positive()], "--scorecard", "--scorecard-paired", str(self.pairs))
        self.assertEqual(code, 2, self.diagnostic)
        self.assertIsNone(report)

    def test_selector_and_output_aliases(self):
        for flag, value in (("--require-evidence", None), ("--scorecard-row-out", self.row),
                            ("--scorecard-paired", self.pairs), ("--scorecard-baseline", self.baseline)):
            args = [flag] if value is None else [flag, str(value)]
            with self.subTest(flag=flag):
                code, _ = self.run_eval([self.positive()], *args)
                self.assertEqual(code, 2, self.diagnostic)
        # Alias input paths only after preparing the fixture. Refusal must not
        # replace any named input with a report.
        code, _ = self.run_eval([self.positive()], "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        for target in (self.gold, self.store, self.output):
            with self.subTest(target=target.name):
                before = target.read_bytes() if target.exists() else None
                code, _ = self.run_eval([self.positive()], "--scorecard", "--scorecard-row-out", str(target))
                self.assertEqual(code, 2, self.diagnostic)
                if target != self.output:
                    self.assertEqual(target.read_bytes(), before)

    def test_replay_unavailable_reason(self):
        args = [sys.executable, str(ROOT / "scripts" / "eval_replay.py"), "--store",
                str(REPLAY_FIXTURES / "store.sqlite"), "--log", str(REPLAY_FIXTURES / "decisions.log"),
                "--days", "30", "--scorecard", "--json-out", str(self.output)]
        self.output.unlink(missing_ok=True)
        with (self.directory / "stdout").open("wb") as out, (self.directory / "stderr").open("wb") as err:
            result = subprocess.run(args, cwd=ROOT, stdout=out, stderr=err, timeout=180, check=False)
        self.assertEqual(result.returncode, 0)
        card = json.loads(self.output.read_text(encoding="utf-8"))["scorecard"]
        self.assertGreater(card["reason_counts"]["observation_unavailable"], 0)
        self.assertEqual(card["cohort"]["eligible"], 0)

    def test_replay_ratchet_refuses_unmeasured_legacy_baseline(self):
        args = [sys.executable, str(ROOT / "scripts" / "eval_replay.py"), "--store",
                str(REPLAY_FIXTURES / "store.sqlite"), "--log", str(REPLAY_FIXTURES / "decisions.log"),
                "--days", "30", "--scorecard", "--compare-baseline", str(REPLAY_FIXTURES / "expected.json"),
                "--fail-under", "precision_delta=0", "--json-out", str(self.output)]
        self.output.unlink(missing_ok=True)
        with (self.directory / "stdout").open("wb") as out, (self.directory / "stderr").open("wb") as err:
            result = subprocess.run(args, cwd=ROOT, stdout=out, stderr=err, timeout=180, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"--fail-under requires --scorecard-baseline", (self.directory / "stderr").read_bytes())
        self.assertFalse(self.output.exists())

    def test_replay_default_value_error_remains_unhandled(self):
        with patch.object(sys, "path", [str(ROOT), *sys.path]):
            from scripts import eval_replay
        argv = [str(ROOT / "scripts" / "eval_replay.py"), "--store", "unused",
                "--log", "unused", "--days", "1"]
        with patch.object(eval_replay, "_operator_store_candidates", side_effect=ValueError("sentinel")):
            with patch.object(sys, "argv", argv), self.assertRaisesRegex(ValueError, "^sentinel$"):
                eval_replay.main()

    def test_replay_gate_uses_measured_deltas(self):
        with patch.object(sys, "path", [str(ROOT), *sys.path]):
            from scripts.eval_replay import _scorecard_gate
        thresholds = {"precision_delta": -0.1, "miss_delta": 0.1}
        card = {"status": "usable", "comparison": {"metric_deltas": {}}}
        for precision, miss, expected in (
            (-0.1, 0.1, (False, False)),
            (-0.2, 0.0, (False, True)),
            (0.0, 0.2, (False, True)),
            (None, 0.0, (True, False)),
            (0.0, None, (True, False)),
        ):
            with self.subTest(precision=precision, miss=miss):
                card["comparison"]["metric_deltas"] = {"reference_precision": precision, "miss_rate": miss}
                self.assertEqual(_scorecard_gate(card, thresholds, False), expected)

    def test_hard_link_alias(self):
        self.pairs.write_text('{"schema_version":1,"pairs":[]}', encoding="utf-8")
        alias = self.directory / "paired-alias.json"
        try:
            os.link(self.pairs, alias)
        except OSError as exc:
            self.skipTest(f"hard links unavailable: {exc}")
        before = self.pairs.read_bytes()
        code, _ = self.run_eval([self.positive()], "--scorecard", "--scorecard-paired", str(self.pairs),
                                 "--scorecard-row-out", str(alias))
        self.assertEqual(code, 2, self.diagnostic)
        self.assertEqual(self.pairs.read_bytes(), before)

    @unittest.skipUnless(os.name == "nt", "requires Windows path rules")
    def test_windows_case_variant_alias(self):
        code, _ = self.run_eval([self.positive()], "--scorecard", "--scorecard-row-out",
                                 str(self.gold.with_name(self.gold.name.upper())))
        self.assertEqual(code, 2, self.diagnostic)

    def test_future_render_invariant(self):
        # Simulate a regression in the renderer by passing a rendered row whose
        # valid_from falls after the decision. The scorecard must reject it even
        # when the gold label itself would be excluded.
        sys.path[:0] = [str(ROOT), str(ROOT / "skills" / "memory" / "scripts")]
        try:
            from scripts.eval_inject_runner import _scorecard
            from scripts.eval_scorecard import ScorecardError
        finally:
            del sys.path[:2]
        self.addCleanup(lambda: sys.path.remove(str(ROOT / "skills" / "memory" / "scripts")))
        sys.path.insert(0, str(ROOT / "skills" / "memory" / "scripts"))
        with sqlite3.connect(":memory:") as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE memory(id TEXT, ingestion_ts TEXT, valid_from TEXT, "
                         "valid_until TEXT, namespace TEXT, superseded_at TEXT)")
            conn.execute("INSERT INTO memory VALUES (?, ?, ?, '', 'project:eval-asof', NULL)",
                         (NEW, "2026-01-15T00:00:00Z", "2026-01-01T00:00:00Z"))
            item = SimpleNamespace(must_include_ids=[NEW], namespace=None)
            row = {"rendered_ids": [NEW], "as_of": "2026-01-10T00:00:00Z"}
            with self.assertRaisesRegex(ScorecardError, "^future_evidence_leak$"):
                _scorecard(conn, None, [item], [row], None, None)

    def test_temporal_boundaries_and_incomplete_render(self):
        scripts = ROOT / "skills" / "memory" / "scripts"
        with patch.object(sys, "path", [str(ROOT), str(scripts), *sys.path]):
            from scripts.eval_inject_runner import _scorecard
            from scripts.eval_scorecard import ScorecardError
            cutoff = "2026-01-10T00:00:00Z"
            args = SimpleNamespace(k=1, moment_weights_neutral=False, scorecard_paired=None,
                                   scorecard_baseline=None)
            item = SimpleNamespace(id="case", must_include_ids=[OLD], must_exclude_ids=[],
                                   namespace=None, expect="inject")
            row = {"rendered_ids": [OLD], "incomplete_delivery_ids": [OLD], "as_of": cutoff,
                   "tokens_used": 9, "tokens_budget": 9, "precision": 1.0}
            with sqlite3.connect(":memory:") as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("CREATE TABLE memory(id TEXT, ingestion_ts TEXT, valid_from TEXT, "
                             "valid_until TEXT, namespace TEXT, superseded_at TEXT)")
                conn.execute("INSERT INTO memory VALUES (?, ?, ?, '', 'user:global', NULL)",
                             (OLD, cutoff, cutoff))
                card = _scorecard(conn, args, [item], [row], None, None)
                self.assertEqual(card["cohort"]["eligible"], 1)
                self.assertEqual(card["evidence"]["partial_hits"], 1)
                self.assertEqual(card["evidence"]["full_support"], 0)
                conn.execute("UPDATE memory SET valid_until = ?", (cutoff,))
                card = _scorecard(conn, args, [item], [row], None, None)
                self.assertEqual(card["reason_counts"]["expired_reference"], 1)
                conn.execute("UPDATE memory SET ingestion_ts = 'invalid'")
                with self.assertRaisesRegex(ScorecardError, "^unknown_rendered_evidence_time$"):
                    _scorecard(conn, args, [item], [row], None, None)
                with self.assertRaisesRegex(ScorecardError, "^unknown_decision_time$"):
                    _scorecard(conn, args, [item], [{**row, "as_of": "invalid"}], None, None)
                item.must_include_ids = []
                card = _scorecard(conn, args, [item], [{**row, "rendered_ids": []}], None, None)
                self.assertEqual(card["reason_counts"]["unlabeled"], 1)

    def test_out_of_scope_label_is_excluded(self):
        item = {**self.positive(), "namespace": "project:eval-injection"}
        code, report = self.run_eval([item], "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        card = report["scorecard"]
        self.assertEqual(card["cohort"]["eligible"], 0)
        self.assertEqual(card["reason_counts"]["out_of_scope"], 1)

    def test_public_path_refuses_backdated_render(self):
        code, _ = self.run_eval([self.positive()], "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        staged = self.directory / "late-ingestion.sqlite"
        shutil.copyfile(self.store, staged)
        with sqlite3.connect(staged) as conn:
            conn.execute("UPDATE memory SET ingestion_ts = ? WHERE id = ?",
                         ("2026-01-20T00:00:00Z", OLD))
        conn.close()
        original = self.store
        self.store = staged
        try:
            code, report = self.run_eval([self.positive()], "--scorecard")
        finally:
            self.store = original
        self.assertEqual(code, 2, self.diagnostic)
        self.assertIn("future_evidence_leak", self.diagnostic)
        self.assertIsNone(report)

    def test_refuses_a_live_rollback_journal(self):
        code, _ = self.run_eval([self.positive()], "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        staged = self.directory / "in-use.sqlite"
        shutil.copyfile(self.store, staged)
        connection = sqlite3.connect(staged)
        self.addCleanup(connection.close)
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE memory SET ingestion_ts = ? WHERE id = ?",
                           ("2026-01-20T00:00:00Z", OLD))
        self.store = staged
        try:
            code, report = self.run_eval([self.positive()], "--scorecard")
        finally:
            connection.rollback()
        self.assertEqual(code, 2, self.diagnostic)
        self.assertIn("standalone SQLite snapshot", self.diagnostic)
        self.assertIsNone(report)

    def test_snapshot_stays_consistent_if_writer_starts_during_backup(self):
        from contextlib import closing
        from unittest.mock import patch

        sys.path.insert(0, str(ROOT))
        try:
            from scripts import eval_scorecard
        finally:
            sys.path.pop(0)
        source = self.directory / "stable-source.sqlite"
        target = self.directory / "stable-snapshot.sqlite"
        connect = sqlite3.connect
        with closing(connect(source)) as writer:
            writer.execute("CREATE TABLE example(value TEXT)")
            writer.execute("INSERT INTO example VALUES ('before')")
            writer.commit()

            class SourceConnection(sqlite3.Connection):
                def backup(self, destination, **kwargs):
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute("UPDATE example SET value = 'after'")
                    return super().backup(destination, **kwargs)

            def instrumented_connect(path, **kwargs):
                if kwargs.get("uri"):
                    kwargs["factory"] = SourceConnection
                return connect(path, **kwargs)

            with patch.object(eval_scorecard.sqlite3, "connect", instrumented_connect):
                digest = eval_scorecard.stage_store(source, target)
            writer.commit()
            self.assertEqual(writer.execute("SELECT value FROM example").fetchone(), ("after",))
        with closing(connect(target)) as snapshot:
            self.assertEqual(snapshot.execute("SELECT value FROM example").fetchone(), ("before",))
        self.assertEqual(digest, hashlib.sha256(target.read_bytes()).hexdigest())

    @unittest.skipUnless((ROOT / ".git").exists(), "legacy runner needs Git metadata")
    def test_legacy_report_has_no_scorecard(self):
        code, report = self.run_eval([self.positive()])
        self.assertEqual(code, 0, self.diagnostic)
        self.assertNotIn("scorecard", report)
        self.baseline.write_text(json.dumps(report), encoding="utf-8")
        code, _ = self.run_eval([self.positive()], "--compare-baseline", str(self.baseline))
        self.assertEqual(code, 0, self.diagnostic)
        code, report = self.run_eval([self.positive()], "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        self.assertIn("scorecard", report)
        self.baseline.write_text(json.dumps(report), encoding="utf-8")
        code, _ = self.run_eval([self.positive()], "--compare-baseline", str(self.baseline))
        self.assertEqual(code, 0, self.diagnostic)


if __name__ == "__main__":
    unittest.main()
