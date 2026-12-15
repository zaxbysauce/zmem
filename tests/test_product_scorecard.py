"""Public-path acceptance checks for evaluation evidence (issue #621)."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "eval_inject_runner.py"
OLD = "e0000000-0000-4000-8000-000000000001"
NEW = "e0000000-0000-4000-8000-000000000002"
CACHING = "e0000000-0000-4000-8000-000000000003"
REPLAY_FIXTURES = ROOT / "tests" / "fixtures" / "replay"


class ScorecardAcceptance(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="zmem-scorecard-")
        self.addCleanup(self.scratch.cleanup)
        self.directory = Path(self.scratch.name)
        self.store = self.directory / "store.sqlite"
        self.gold = self.directory / "gold.jsonl"
        self.report = self.directory / "report.json"

    def run_command(self, args):
        self.report.unlink(missing_ok=True)
        # Files keep child output bounded by the enclosing remote test runner's
        # output and storage limits. No operator store is ever selected.
        with (self.directory / "stdout").open("wb") as out, (self.directory / "stderr").open("wb") as err:
            proc = subprocess.run(
                [sys.executable, *args, "--json-out", str(self.report)],
                cwd=ROOT, stdout=out, stderr=err, timeout=180, check=False,
            )
        with (self.directory / "stderr").open("rb") as diagnostic:
            self.diagnostic = diagnostic.read(4096).decode("utf-8", errors="replace")
        return proc.returncode, (json.loads(self.report.read_text(encoding="utf-8"))
                                 if self.report.exists() else None)

    def run_eval(self, items, *flags):
        self.gold.write_text("".join(json.dumps(item) + "\n" for item in items), encoding="utf-8")
        return self.run_command([str(RUNNER), "--store", str(self.store),
                                 "--gold", str(self.gold), *flags])

    @staticmethod
    def item(identifier, ids):
        return {"id": identifier, "bucket": "as-of", "moment": "user-prompt",
                "namespace": "project:eval-asof", "expect": "inject",
                "must_include_ids": ids,
                "query": "deploy release policy during the maintenance window",
                "as_of": "2026-01-10T00:00:00Z"}

    def test_empty(self):
        # A missing labeled memory cannot be promoted into a passing score.
        code, report = self.run_eval([self.item("missing", ["absent-evidence"])], "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        card = report["scorecard"]
        self.assertEqual(card["status"], "insufficient_evidence")
        self.assertEqual(card["cohort"]["eligible"], 0)
        self.assertGreater(card["cohort"]["missing"], 0)
        code, _ = self.run_eval([self.item("missing", ["absent-evidence"])], "--scorecard", "--require-evidence")
        self.assertEqual(code, 1, self.diagnostic)
        replay = [str(ROOT / "scripts" / "eval_replay.py"), "--store",
                  str(REPLAY_FIXTURES / "store.sqlite"), "--log",
                  str(REPLAY_FIXTURES / "decisions.log"), "--days", "30"]
        code, report = self.run_command(replay)
        self.assertEqual(code, 0, self.diagnostic)
        self.assertNotIn("scorecard", report)
        code, report = self.run_command([*replay, "--scorecard", "--require-evidence"])
        self.assertEqual(code, 1, self.diagnostic)
        self.assertEqual(report["scorecard"]["status"], "insufficient_evidence")
        self.assertEqual(report["scorecard"]["cohort"]["eligible"], 0)

    def test_support(self):
        items = [
            self.item("complete", [OLD]),
            {**self.item("partial", [OLD, CACHING]), "k": 1, "as_of": "2026-02-10T00:00:00Z",
             "query": "caching release policy during the maintenance window"},
            self.item("future", [NEW]),
            {"id": "silent", "bucket": "negative-control", "moment": "user-prompt",
             "namespace": "project:scorecard-empty", "expect": "silent", "query": "zxxyunmatchedterm"},
            {**self.item("false-injection", []), "bucket": "negative-control", "expect": "silent"},
        ]
        # Keep both partial references visible in the as-of window by using two
        # historical topics with overlapping validity (the newer deploy row).
        items[1]["must_include_ids"] = [NEW, CACHING]
        code, report = self.run_eval(items, "--scorecard")
        self.assertEqual(code, 0, self.diagnostic)
        card = report["scorecard"]
        self.assertEqual(card["schema_version"], 1)
        self.assertGreaterEqual(card["evidence"]["full_support"], 1)
        self.assertGreaterEqual(card["evidence"]["partial_hits"], 1)
        self.assertLessEqual(card["rendering"]["tokens_used"], card["rendering"]["tokens_budget"])
        partial = next(row for row in report["per_item"] if row["id"] == "partial")
        self.assertIn(CACHING, partial["rendered_ids"])
        self.assertNotIn(NEW, partial["rendered_ids"])
        self.assertFalse(partial["hit"])
        future = next(row for row in report["per_item"] if row["id"] == "future")
        self.assertNotIn(NEW, future["rendered_ids"])
        self.assertEqual(card["cohort"]["excluded"], 1)
        self.assertEqual(card["evidence"]["justified_silence"], 1)
        self.assertEqual(card["evidence"]["false_injections"], 1)

    def test_receipt(self):
        items = [self.item("complete", [OLD])]
        row_path = self.directory / "dated-row.json"
        paired_path = self.directory / "paired.json"
        paired_path.write_text(json.dumps({"schema_version": 1, "pairs": [
            {"id": "complete", "baseline_passed": False, "candidate_passed": True}
        ]}), encoding="utf-8")
        code, report = self.run_eval(items, "--scorecard", "--scorecard-row-out", str(row_path),
                                     "--scorecard-paired", str(paired_path))
        self.assertEqual(code, 0, self.diagnostic)
        card = report["scorecard"]
        self.assertEqual(card["paired"]["wins"], 1)
        self.assertEqual(card["paired"]["losses"], 0)
        self.assertTrue(row_path.is_file())
        for name in ("corpus_sha256", "source_sha256", "build", "profile"):
            self.assertTrue(card["provenance"][name])
        baseline = self.directory / "baseline.json"
        baseline.write_text(json.dumps(report), encoding="utf-8")
        code, _ = self.run_eval(items, "--scorecard", "--scorecard-baseline", str(baseline))
        self.assertEqual(code, 0, self.diagnostic)
        changed = [self.item("different-cohort", [OLD])]
        code, _ = self.run_eval(changed, "--scorecard", "--scorecard-baseline", str(baseline))
        self.assertEqual(code, 2)


# The issue's named pytest nodes and the repository's direct unittest entry
# point both execute the same checks.
def test_empty():
    assert unittest.TextTestRunner().run(ScorecardAcceptance("test_empty")).wasSuccessful()


def test_support():
    assert unittest.TextTestRunner().run(ScorecardAcceptance("test_support")).wasSuccessful()


def test_receipt():
    assert unittest.TextTestRunner().run(ScorecardAcceptance("test_receipt")).wasSuccessful()


if __name__ == "__main__":
    unittest.main()
