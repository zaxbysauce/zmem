"""Public CLI acceptance checks for scorecard output transactions (#663)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "replay"
INJECT = ROOT / "scripts" / "eval_inject_runner.py"
REPLAY = ROOT / "scripts" / "eval_replay.py"

# Fail once at the second publication destination, not while backing up or
# staging. The same hook catches the old sequential row/report implementation.
FAULT_DRIVER = r'''
import os, runpy, sys
from pathlib import Path
script, marker, first, second, *args = sys.argv[1:]
def entry_key(value):
    path = Path(os.fsdecode(value))
    return os.path.normcase(os.fspath(path.parent.resolve() / path.name))
targets = {entry_key(first), entry_key(second)}
seen = set()
real_replace = os.replace
def replace(src, dst, *a, **kw):
    dest = entry_key(dst)
    if dest in targets and dest not in seen:
        seen.add(dest)
        if len(seen) == 2:
            with open(marker, "w", encoding="utf-8") as f:
                f.write("injected")
            raise OSError("injected second publication failure")
    return real_replace(src, dst, *a, **kw)
os.replace = replace
sys.argv = [script, *args]
runpy.run_path(script, run_name="__main__")
'''


class OutputTransactionAcceptance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zmem-output-transaction-")
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.gold = self.d / "gold.jsonl"
        item = {"id": "missing", "bucket": "as-of", "moment": "user-prompt",
                "namespace": "project:eval-asof", "expect": "inject",
                "must_include_ids": ["absent-evidence"],
                "query": "deploy release policy during the maintenance window",
                "as_of": "2026-01-10T00:00:00Z"}
        self.gold.write_text(json.dumps(item) + "\n", encoding="utf-8")
        self.env = os.environ.copy()
        for key in ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE",
                    "ZMEM_HOST", "ZMEM_SESSION", "ZMEM_QUERY_CONTEXT",
                    "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA", "ZMEM_MODELS_DIR"):
            self.env.pop(key, None)
        self.env.update(ZMEM_STORE=str(self.d / "ambient.sqlite"), ZMEM_DATA=str(self.d),
                        ZMEM_HOME=str(self.d / "home"), ZMEM_MODELS_DIR=str(self.d / "models"),
                        ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_EMBED_PROFILE="fake", PYTHONUTF8="1")

    def args(self, kind):
        if kind == "inject":
            return [str(INJECT), "--store", str(self.d / "store.sqlite"), "--gold", str(self.gold)]
        return [str(REPLAY), "--store", str(FIXTURES / "store.sqlite"),
                "--log", str(FIXTURES / "decisions.log"), "--days", "30"]

    def run_cli(self, args, driver=None):
        command = [sys.executable, *args] if driver is None else [sys.executable, "-c", FAULT_DRIVER, args[0], *map(str, driver), *args[1:]]
        with (self.d / "stdout").open("wb") as out, (self.d / "stderr").open("wb") as err:
            proc = subprocess.run(command, cwd=ROOT, env=self.env, stdout=out, stderr=err,
                                  timeout=180, check=False)
        with (self.d / "stderr").open("rb") as err:
            self.diag = err.read(4096).decode("utf-8", errors="replace")
        return proc.returncode

    def test_injection_directory_report_does_not_publish_new_row(self):
        row = self.d / "row.json"
        report = self.d / "report-dir"
        report.mkdir()
        code = self.run_cli(self.args("inject") + ["--scorecard", "--scorecard-row-out", str(row), "--json-out", str(report)])
        self.assertEqual(code, 2, self.diag)
        self.assertFalse(row.exists())
        self.assertTrue(report.is_dir())
        self.assertEqual(list(report.iterdir()), [])

    def test_injection_bad_profile_preserves_existing_outputs(self):
        row, report, profile = (self.d / name for name in ("row.json", "report.json", "profile-dir"))
        row.write_bytes(b"old row\n")
        report.write_bytes(b"old report\n")
        profile.mkdir()
        code = self.run_cli(self.args("inject") + ["--scorecard", "--scorecard-row-out", str(row), "--json-out", str(report), "--profile-json-out", str(profile)])
        self.assertEqual(code, 2, self.diag)
        self.assertEqual(row.read_bytes(), b"old row\n")
        self.assertEqual(report.read_bytes(), b"old report\n")
        self.assertTrue(profile.is_dir())

    def test_replay_missing_report_parent_does_not_publish_row(self):
        row = self.d / "row.json"
        report = self.d / "missing" / "report.json"
        code = self.run_cli(self.args("replay") + ["--scorecard", "--scorecard-row-out", str(row), "--json-out", str(report)])
        self.assertEqual(code, 2, self.diag)
        self.assertFalse(row.exists())
        self.assertFalse(report.exists())
        self.assertFalse(report.parent.exists())

    def test_replay_second_replacement_failure_rolls_back(self):
        row, report, marker = (self.d / name for name in ("row.json", "report.json", "fault-fired"))
        row.write_bytes(b"old row\n")
        report.write_bytes(b"old report\n")
        before = {p.name for p in self.d.iterdir()}
        code = self.run_cli(self.args("replay") + ["--scorecard", "--scorecard-row-out", str(row), "--json-out", str(report)], (marker, row, report))
        self.assertTrue(marker.is_file(), "fault did not reach second output replacement")
        self.assertEqual(code, 2, self.diag)
        self.assertEqual(row.read_bytes(), b"old row\n")
        self.assertEqual(report.read_bytes(), b"old report\n")
        self.assertEqual({p.name for p in self.d.iterdir()} - before, {"stdout", "stderr", "fault-fired"})

    def test_success_and_insufficient_evidence_preserve_contract(self):
        for kind in ("inject", "replay"):
            for required, expected in ((False, 0), (True, 1)):
                with self.subTest(kind=kind, required=required):
                    row, report = self.d / "row.json", self.d / "report.json"
                    args = self.args(kind) + ["--scorecard", "--scorecard-row-out", str(row), "--json-out", str(report)]
                    profile = self.d / "profile.json"
                    if kind == "inject":
                        args += ["--profile-json-out", str(profile)]
                    if required:
                        args += ["--require-evidence"]
                    self.assertEqual(self.run_cli(args), expected, self.diag)
                    data = json.loads(report.read_text(encoding="utf-8"))
                    card = json.loads(row.read_text(encoding="utf-8"))
                    self.assertEqual(card, data["scorecard"])
                    self.assertEqual(card["schema_version"], 1)
                    self.assertEqual(card["status"], "insufficient_evidence")
                    self.assertIn("cohort", card)
                    self.assertIn("metrics" if kind == "inject" else "rows", data)
                    if kind == "inject":
                        projection = json.loads(profile.read_text(encoding="utf-8"))
                        for key in ("gold_sha256", "profile", "clock", "lane", "profiles", "metrics", "per_moment"):
                            self.assertEqual(projection[key], data[key])
                        self.assertIn("runtime_moments", projection)
                    row.write_bytes(b"untouched row")
                    report.write_bytes(b"untouched report")
                    profile = self.d / "profile.json"
                    profile.write_bytes(b"untouched profile")
                    self.assertEqual(self.run_cli(self.args(kind) + ["--scorecard"]), 0, self.diag)
                    self.assertEqual(row.read_bytes(), b"untouched row")
                    self.assertEqual(report.read_bytes(), b"untouched report")
                    self.assertEqual(profile.read_bytes(), b"untouched profile")


        # The committed historical fixture supplies an eligible labeled memory.
        eligible = {"id": "complete", "bucket": "as-of", "moment": "user-prompt",
                    "namespace": "project:eval-asof", "expect": "inject",
                    "must_include_ids": ["e0000000-0000-4000-8000-000000000001"],
                    "query": "deploy release policy during the maintenance window",
                    "as_of": "2026-01-10T00:00:00Z"}
        self.gold.write_text(json.dumps(eligible) + "\n", encoding="utf-8")
        row, report, profile = (self.d / name for name in ("eligible-row.json", "eligible-report.json", "eligible-profile.json"))
        args = self.args("inject") + ["--scorecard", "--scorecard-row-out", str(row),
                                       "--json-out", str(report), "--profile-json-out", str(profile)]
        self.assertEqual(self.run_cli(args), 0, self.diag)
        data = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(row.read_text(encoding="utf-8")), data["scorecard"])
        self.assertGreater(data["scorecard"]["cohort"]["eligible"], 0)
        self.assertEqual(json.loads(profile.read_text(encoding="utf-8"))["metrics"], data["metrics"])


# Explicit issue selectors also run under pytest; direct-file CI uses unittest.
def _run_case(name):
    result = unittest.TextTestRunner().run(OutputTransactionAcceptance(name))
    assert result.wasSuccessful()


def test_injection_report_failure_keeps_row_absent():
    _run_case("test_injection_directory_report_does_not_publish_new_row")


def test_injection_profile_failure_preserves_prior_outputs():
    _run_case("test_injection_bad_profile_preserves_existing_outputs")


def test_replay_report_failure_keeps_row_absent():
    _run_case("test_replay_missing_report_parent_does_not_publish_row")


def test_late_replace_failure_restores_existing_set():
    _run_case("test_replay_second_replacement_failure_rolls_back")


def test_completed_evaluations_publish_consistent_files():
    _run_case("test_success_and_insufficient_evidence_preserve_contract")


if __name__ == "__main__":
    unittest.main()
