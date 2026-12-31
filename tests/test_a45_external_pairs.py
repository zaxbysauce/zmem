"""Paired results for an external task set, and the replay's documented limit (issue #737)."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path[:0] = [str(TESTS), str(ROOT)]

import _store_guard  # noqa: E402,F401
from scripts import eval_scorecard  # noqa: E402
import test_product_scorecard  # noqa: E402

SWITCH = "--allow-model-calls"


def external_row(identifier, baseline, candidate):
    return {"id": identifier, "baseline_passed": baseline, "candidate_passed": candidate}


def external_doc(**changes):
    doc = {"schema_version": 1, "set_name": "repo-tasks", "task_ids": ["t1", "t2"],
           "pairs": [external_row("t1", False, True), external_row("t2", True, True)]}
    return {**doc, **changes}


class ExternalPairs(unittest.TestCase):
    __test__ = False  # pytest runs the functions below, not each case twice
    seed = None

    @classmethod
    def seeded_store(cls):
        # Seeding takes one child process per row, so build the fixture store once.
        if cls.seed is None:
            scratch = tempfile.TemporaryDirectory(prefix="zmem-external-pairs-")
            unittest.addModuleCleanup(scratch.cleanup)
            store = Path(scratch.name) / "store.sqlite"
            subprocess.run([sys.executable, str(TESTS / "fixtures" / "eval_store.py"), str(store)],
                           cwd=ROOT, stdout=subprocess.DEVNULL, timeout=600, check=True)
            cls.seed = store
        return cls.seed

    def runner(self):
        harness = test_product_scorecard.ScorecardAcceptance("test_receipt")
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        shutil.copyfile(self.seeded_store(), harness.store)
        return harness

    def score(self, harness, doc, *flags):
        paired = harness.directory / "paired.json"
        paired.write_text(json.dumps(doc), encoding="utf-8")
        return harness.run_eval([harness.item("complete", [test_product_scorecard.OLD])], "--scorecard",
                                "--scorecard-paired", str(paired), *flags)

    def test_external_set(self):
        harness = self.runner()
        code, plain = harness.run_eval([harness.item("complete", [test_product_scorecard.OLD])], "--scorecard")
        self.assertEqual(code, 0, harness.diagnostic)
        baseline = harness.directory / "baseline.json"
        baseline.write_text(json.dumps(plain), encoding="utf-8")
        ids = ["win-a", "win-b", "loss", "both-pass", "both-fail"]
        outcomes = [(False, True), (False, True), (True, False), (True, True), (False, False)]
        doc = external_doc(task_ids=ids, pairs=[external_row(i, *o) for i, o in zip(ids, outcomes)])
        code, report = self.score(harness, doc, "--scorecard-baseline", str(baseline))
        self.assertEqual(code, 0, harness.diagnostic)
        card = report["scorecard"]
        self.assertEqual(card["external_paired"],
                         {"set_name": "repo-tasks", "pairs": 5, "wins": 2, "losses": 1, "ties": 2})
        self.assertNotIn("paired", card)
        for key in ("status", "cohort", "denominators", "metrics", "comparability"):
            self.assertEqual(card[key], plain["scorecard"][key], key)

    def test_present_form(self):
        harness = self.runner()
        code, report = self.score(harness, {"schema_version": 1,
                                            "pairs": [external_row("complete", True, True)]})
        self.assertEqual(code, 0, harness.diagnostic)
        card = report["scorecard"]
        self.assertEqual(card["paired"], {"pairs": 1, "wins": 0, "losses": 0, "ties": 1})
        self.assertNotIn("external_paired", card)

    def refusal(self, directory, doc):
        path = directory / "paired.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        args = SimpleNamespace(scorecard_paired=str(path), scorecard_baseline=None)
        with self.assertRaises(eval_scorecard.ScorecardError) as caught:
            eval_scorecard.bind_optional_inputs({}, {"complete"}, args)
        return str(caught.exception)

    def test_bad_ids(self):
        scratch = tempfile.TemporaryDirectory(prefix="zmem-external-refusal-")
        self.addCleanup(scratch.cleanup)
        directory = Path(scratch.name)
        rows = external_doc()["pairs"]
        named = {
            "stray": external_doc(pairs=[*rows, external_row("stray", True, True)]),
            "complete": external_doc(pairs=[*rows, external_row("complete", True, True)]),
            "t1": external_doc(pairs=[*rows, rows[0]]),
            "t2": external_doc(task_ids=["t1", "t2", "t2"]),
            "unrun": external_doc(task_ids=["t1", "t2", "unrun"]),
        }
        for identifier, doc in named.items():
            with self.subTest(identifier=identifier):
                self.assertIn(repr(identifier), self.refusal(directory, doc))
        malformed = [{"set_name": ""}, {"set_name": "  "}, {"set_name": "a\nb"}, {"set_name": "\ud800"},
                     {"set_name": 7}, {"task_ids": "t1"}, {"task_ids": []}, {"task_ids": ["t1", 2]},
                     {"task_ids": ["t1", ""]}, {"extra": 1}]
        for change in malformed:
            with self.subTest(change=change):
                self.assertEqual(self.refusal(directory, external_doc(**change)), "invalid paired outcome schema")
        for missing in ("set_name", "task_ids"):
            with self.subTest(missing=missing):
                doc = external_doc()
                del doc[missing]
                self.assertEqual(self.refusal(directory, doc), "invalid paired outcome schema")
        harness = self.runner()
        code, report = self.score(harness, named["stray"])
        self.assertEqual(code, 2, harness.diagnostic)
        self.assertIsNone(report)
        self.assertIn("'stray'", harness.diagnostic)

    def test_documents_say_no_adapter(self):
        # README wraps a sentence over lines; the audit keeps one claim per table row.
        for name, separator in (("README.md", "\n\n"), ("docs/CLAIMS-AUDIT.md", "\n")):
            with self.subTest(document=name):
                text = (ROOT / name).read_text(encoding="utf-8").replace("\r\n", "\n")
                blocks = [" ".join(block.split()).lower() for block in text.split(separator) if SWITCH in block]
                self.assertTrue(blocks)
                for block in blocks:
                    self.assertIn("no adapter", block)
                    self.assertIn("measures delivery", block)


# The issue names these pytest nodes; CI runs the file directly.
def _run_external_case(name):
    assert unittest.TextTestRunner().run(ExternalPairs(name)).wasSuccessful()


def test_external_set():
    _run_external_case("test_external_set")


def test_present_form():
    _run_external_case("test_present_form")


def test_bad_ids():
    _run_external_case("test_bad_ids")


def test_documents_say_no_adapter():
    _run_external_case("test_documents_say_no_adapter")


if __name__ == "__main__":
    unittest.main()
