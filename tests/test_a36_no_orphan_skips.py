"""Issue #735: the known model-dependent tests run in a CI lane that has the model.

The main loop has no embedding model, so it leaves out some files and skips
some tests. These checks read the workflow as data and compare the two sides:

- a file that the main loop leaves out has a step of its own;
- a file that needs the model or its runtime is in the job that has them, and
  that job does not permit a skip. The list of such files is hand-written, so
  add a new one to test_model_files_are_in_a_model_lane;
- the column-absent fixture of tests/test_content_norm_backfill.py can be built.

Run: python -X utf8 tests/test_a36_no_orphan_skips.py
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import ast
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO_ROOT / "tests" / "support"), str(REPO_ROOT / "scripts" / "ci")]

import ci_workflow as ci  # noqa: E402

LOOP = "Run Python test suites"
PROVISION = "scripts/ci/paired_models.py"


def _loop_script(jobs: dict) -> str:
    script, = [step["run"] for step in jobs["test"]["steps"] if step.get("name") == LOOP]
    return script


def _left_out(script: str) -> set[str]:
    """The files that the main loop does not run. Any other way to leave a
    file out would pass unseen, so an unknown `continue` is an error."""
    named = re.findall(
        r'^ *if \[ "\$f" = "(tests/test_\w+\.py)" \]; then\n'
        r"(?: *echo [^\n]*\n)* *continue\n *fi$", script, re.M)
    if len(named) != len(re.findall(r"^ *continue\b", script, re.M)):
        raise AssertionError("the main loop leaves a file out in an unknown way")
    return set(named)


def _orphans(jobs: dict) -> set[str]:
    """The left-out files that no other step runs completely."""
    left_out = _left_out(_loop_script(jobs))
    whole: set[str] = set()
    nodes: dict[str, set[str]] = {}
    for job in jobs.values():
        for step in job.get("steps") or []:
            if step.get("name") == LOOP:
                continue
            whole |= ci.python_test_files(step)
            for path, names in ci.python_test_nodes(step).items():
                nodes.setdefault(path, set()).update(names)
    orphans = set()
    for path in left_out - whole:
        tree = ast.parse((REPO_ROOT / path).read_text(encoding="utf-8"))
        tests = {item.name for item in ast.walk(tree)
                 if isinstance(item, ast.FunctionDef) and item.name.startswith("test_")}
        if not tests or tests - nodes.get(path, set()):
            orphans.add(path)
    return orphans


def test_every_file_left_out_of_the_main_loop_has_a_step():
    jobs = ci.ci_jobs()
    left_out = _left_out(_loop_script(jobs))
    assert len(left_out) >= 7, left_out
    missing = [path for path in left_out if not (REPO_ROOT / path).is_file()]
    assert not missing, f"the main loop leaves out files that do not exist: {missing}"
    orphans = _orphans(jobs)
    assert not orphans, f"no CI step runs {sorted(orphans)}"


def test_an_orphan_is_found_and_a_comment_does_not_hide_it():
    text = ci.CI_YML.read_text(encoding="utf-8")
    victim = "tests/test_embeddings_ci.py"
    command = f"python -m unittest -v {victim}"
    assert text.count(command) == 1
    for planted in ("true", f"# {command}", f"echo {command}", f"{command[:-3]}x.py"):
        jobs = ci.parse(text.replace(command, planted))["jobs"]
        assert _orphans(jobs) == {victim}, planted
    node = "tests/test_subject_dedup_contract.py::test_metadata_integrity"
    assert text.count(node) == 1
    jobs = ci.parse(text.replace(node, node.replace("integrity", "x")))["jobs"]
    assert _orphans(jobs) == {"tests/test_subject_dedup_contract.py"}


def test_model_files_are_in_a_model_lane():
    needs_model = {"tests/test_global_union.py", "tests/test_subject_dedup_supp.py",
                   "tests/test_final_critic_fixes.py",
                   # Its skip message names this lane.
                   "tests/test_embedding_resource_caps.py"}
    # The paired skip comparison has its own hand-written list of such files.
    paired = (REPO_ROOT / "scripts/ci/paired.sh").read_text(encoding="utf-8")
    arm, = re.findall(r"^ *(tests/test_[^)\n]+)\)\n(?:(?!.*;;).*\n)*?.*"
                      + re.escape(PROVISION), paired, re.M)
    needs_model.update(arm.split("|"))

    lanes = {name: job["steps"] for name, job in ci.ci_jobs().items()
             if any("releases/download/model-minilm-" in line
                    for step in job.get("steps") or [] for line in ci.commands(step))}
    assert lanes, "no job provisions the model"
    # paired_models.py refuses a skip, so only its runs count.
    guarded = set()
    for steps in lanes.values():
        for step in steps:
            for line in ci.commands(step):
                if line.startswith(f"python {PROVISION} "):
                    guarded |= ci.python_test_files({"run": line})
    missing = needs_model - guarded
    assert not missing, (f"no job that has the model ({sorted(lanes)}) runs "
                         f"{sorted(missing)} with skips refused")


def test_the_model_lane_refuses_a_skip():
    import paired_models

    suite = "tests/test_embedding_resource_caps.py"
    row = "test_it (__main__.Case.test_it) ... {}\n\n" + "-" * 70 + "\nRan 1 test in 0.001s\n\n{}\n"
    tmp = Path(tempfile.mkdtemp(prefix="zmem-a36-"))
    try:
        for index, (result, footer, refused) in enumerate((
                ("ok", "OK", False),
                ("skipped 'no runtime'", "OK (skipped=1)", True))):
            receipt = tmp / f"receipt-{index}"

            def write_receipt(command, **_kwargs):
                Path(command[2]).write_text(row.format(result, footer), encoding="utf-8")
                return 0

            with mock.patch.object(paired_models.subprocess, "call", write_receipt):
                try:
                    status = paired_models.main(str(receipt), suite)
                except RuntimeError as error:
                    assert refused and "must not skip" in str(error), error
                else:
                    assert status == 0 and not refused, "a skipped test passed the lane"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_column_absent_fixture_builds():
    if sqlite3.sqlite_version_info < (3, 35):
        raise unittest.SkipTest("sqlite before 3.35 has no DROP COLUMN")
    import test_content_norm_backfill as backfill

    tmp = Path(tempfile.mkdtemp(prefix="zmem-a36-"))
    try:
        content = "a36 column absent keeper quebec romeo"
        store, keeper = backfill._build_source_store(tmp, "project:a36", content, "")
        conn = sqlite3.connect(str(store))
        try:
            conn.execute("DROP INDEX IF EXISTS idx_memory_content_norm")
            try:
                conn.execute("ALTER TABLE memory DROP COLUMN content_norm")
            except sqlite3.OperationalError as error:
                assert "memory_cnorm_" in str(error), error
            else:
                raise AssertionError("no trigger names the column any more; "
                                     "the fixture step is not necessary")
            conn.rollback()
        finally:
            conn.close()

        backfill._drop_content_norm_column(store)
        left = backfill._q(store, "SELECT name FROM sqlite_master WHERE "
                                  "type='trigger' AND name GLOB 'memory_cnorm_*'")
        assert not left, left
        columns = [row[1] for row in backfill._q(store, "PRAGMA table_info(memory)")]
        assert "content" in columns and "content_norm" not in columns, columns

        result = backfill._run_import_store(store, tmp / "dest" / "zmem")
        assert result.returncode == 0, (result.stdout, result.stderr)
        row = backfill._row_dump(tmp / "dest" / "zmem" / "store.sqlite", keeper)
        assert row["content"] == content and row["content_norm"], row
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _suite() -> unittest.TestSuite:
    return unittest.TestSuite(
        unittest.FunctionTestCase(function, description=name)
        for name, function in sorted(globals().items())
        if name.startswith("test_") and callable(function))


if __name__ == "__main__":
    outcome = unittest.TextTestRunner(verbosity=2).run(_suite())
    raise SystemExit(0 if outcome.wasSuccessful() and outcome.testsRun else 1)
