"""The parts of the CI `test` job together run every Python test file once.

The Windows leg runs its file loop in parallel parts. A split that loses a file
is worse than a slow job, so these checks take the matrix, the environment and
the shell of the loop from .github/workflows/ci.yml, run that shell, and compare
the result with the real files. Nothing here repeats the split rule.

Run: python -X utf8 tests/test_ci_test_parts.py
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tests" / "support"))

import ci_workflow as ci  # noqa: E402

LOOP_STEP = "Run Python test suites"
LOOP_HEAD = 'for f in "${part_files[@]}"; do\n'
# These steps prepare a part. Every other step must run once for each system.
EVERY_PART = {
    "Checkout",
    "Hydrate only the pinned tokenizer (keep MiniLM absent)",
    "Set up Python",
    "Install report schema validator",
    "Fetch the history of the pull request",
    "Install MCP server requirements",
    "Install pyarrow",
    "Install huggingface_hub",
    "Install sqlite-vec",
    "Install pinned dsh runtime (npm ci)",
    "Set up Node",
    "Confirm model is absent (sanity check for the degraded-mode guarantee)",
    "Fetch pinned provenance base (knowledge policy hooks)",
    LOOP_STEP,
}


def _job(text: str) -> dict:
    return ci.parse(text)["jobs"]["test"]


def _rows(job: dict) -> dict[str, list[dict]]:
    """The matrix rows for each system."""
    matrix = job["strategy"]["matrix"]
    assert set(matrix) == {"include"}, "only explicit rows can be counted"
    rows: dict[str, list[dict]] = {}
    for row in matrix["include"]:
        rows.setdefault(row["os"], []).append(row)
    return rows


def _run(job: dict, row: dict, root: Path, before: str, cut: bool) -> subprocess.CompletedProcess:
    """Run the loop step of one matrix row, up to the loop when `cut` is set."""
    step, = [step for step in job["steps"] if step.get("name") == LOOP_STEP]
    assert step["shell"] == "bash"
    script = step["run"]
    if cut:
        head, *tail = script.split(LOOP_HEAD)
        assert len(tail) == 1, "the loop over the files of the part has changed"
        script = head + "printf 'file %s\\n' \"${part_files[@]}\"\n"
    env = {**os.environ, "RUNNER_OS": "Windows"}  # Linux adds only the paired set-up
    for key, value in step["env"].items():
        name = re.fullmatch(r"\$\{\{ matrix\.(\w+) \}\}", value)[1]
        env[key] = row[name]
    with tempfile.TemporaryDirectory(prefix="zmem-parts-") as tmp:
        path = Path(tmp, "step.sh")
        path.write_text(before + script, encoding="utf-8", newline="\n")
        # The command that GitHub uses for `shell: bash`.
        return subprocess.run(
            [ci.bash(), "--noprofile", "--norc", "-eo", "pipefail", path.as_posix()],
            cwd=root, env=env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)


def _problems(text: str, root: Path) -> list[str]:
    """What is wrong with the parts that this workflow text gives."""
    job = _job(text)
    want = {f"tests/{path.name}" for path in (root / "tests").glob("test_*.py")}
    assert want
    problems = []
    for system, rows in _rows(job).items():
        seen: Counter[str] = Counter()
        for row in rows:
            result = _run(job, row, root, "", cut=True)
            if result.returncode:
                problems.append(f"{system} part {row['part']}: exit {result.returncode}")
            seen.update(re.findall(r"^file (.+?)\r?$", result.stdout, re.M))
        problems += [f"{system}: no part runs {path}" for path in sorted(want - set(seen))]
        problems += [f"{system}: unknown file {path}" for path in sorted(set(seen) - want)]
        problems += [f"{system}: {count} parts run {path}"
                     for path, count in sorted(seen.items()) if count > 1]
    return problems


def _tree(names) -> Path:
    root = Path(tempfile.mkdtemp(prefix="zmem-parts-"))
    (root / "tests").mkdir()
    for name in names:
        (root / "tests" / name).touch()
    return root


class PartsTest(unittest.TestCase):
    def setUp(self):
        self.text = ci.CI_YML.read_text(encoding="utf-8")

    def tree(self, names) -> Path:
        root = _tree(names)
        self.addCleanup(shutil.rmtree, root, True)
        return root

    def test_every_file_is_in_exactly_one_part(self):
        self.assertEqual(_problems(self.text, REPO_ROOT), [])
        rows = _rows(_job(self.text))
        self.assertEqual(set(rows), {"windows-latest", "ubuntu-latest"})
        self.assertGreaterEqual(len(rows["windows-latest"]), 2)
        self.assertEqual(len(rows["ubuntu-latest"]), 1)

    def test_a_new_file_gets_a_part_without_an_edit(self):
        names = [path.name for path in (REPO_ROOT / "tests").glob("test_*.py")]
        for new in ("test_0_first.py", "test_mm_New.py", "test_zz_last.py"):
            with self.subTest(new=new):
                self.assertEqual(_problems(self.text, self.tree([*names, new])), [])

    def test_a_wrong_split_is_found(self):
        root = self.tree(f"test_{letter}.py" for letter in "abcdefgh")
        self.assertEqual(_problems(self.text, root), [])
        row = "          - os: windows-latest\n            part: {}\n            parts: 3\n"
        for name, old, new in (
                ("a part is missing", row.format(2) + "            once: false\n", ""),
                ("a part is there twice", row.format(2), row.format(1)),
                ("a row counts the parts wrong", row.format(2), row.format(2).replace("3", "2")),
                ("the rule loses part one", "== TEST_PART - 1", "== TEST_PART"),
                ("the rule skips the first file", "(( i % TEST_PARTS", "(( i && i % TEST_PARTS"),
                ("the rule ignores the part", "i % TEST_PARTS == TEST_PART - 1", "1"),
                ("the glob is too narrow", "all_files=(tests/test_*.py)",
                 "all_files=(tests/test_[a-g]*.py)"),
                ("the step swaps its inputs", "TEST_PART: ${{ matrix.part }}",
                 "TEST_PART: ${{ matrix.parts }}")):
            with self.subTest(name):
                self.assertEqual(self.text.count(old), 1, old)
                self.assertNotEqual(_problems(self.text.replace(old, new), root), [])

    def test_the_loop_runs_its_part_and_keeps_the_gates(self):
        """The whole step, with a `python` that only writes down its call."""
        job = _job(self.text)
        python = ("python() { printf '%s\\n' \"$*\" >> calls; case \"$*\" in "
                  "*test_bad.py*) return 1 ;; *test_none.py*) echo 'Ran 0 tests in 0.001s' ;; "
                  "*test_knowledge_policy.py*) printf 'Ran 2 tests in 0.001s\\n\\nOK (skipped=1)\\n' ;; "
                  "*) printf 'Ran 1 test in 0.001s\\n\\nOK\\n' ;; esac; }\n")
        elsewhere = "test_embeddings_ci.py"
        good = [f"test_{letter}.py" for letter in "abcdefgh"]
        for bad in (None, "test_bad.py", "test_none.py", "test_knowledge_policy.py"):
            with self.subTest(bad=bad):
                names = [*good, *([bad] if bad else [])]
                root = self.tree([*names, elsewhere])
                results = [_run(job, row, root, python, cut=False)
                           for row in _rows(job)["windows-latest"]]
                calls = re.findall(r"tests/(test_\w+\.py)",
                                   (root / "calls").read_text(encoding="utf-8"))
                self.assertEqual(sorted(calls), sorted(names))
                self.assertEqual(sum(result.returncode != 0 for result in results),
                                 1 if bad else 0, [result.stdout for result in results])

    def test_the_other_steps_run_once_for_each_system(self):
        job = _job(self.text)
        for system, rows in _rows(job).items():
            self.assertEqual([row["once"] for row in rows].count("true"), 1, system)
            self.assertLessEqual({row["once"] for row in rows}, {"true", "false"}, system)
        names = [step.get("name") for step in job["steps"]]
        self.assertEqual(len(names), len(set(names)), "two steps have the same name")
        self.assertLessEqual(EVERY_PART, set(names))
        for step in job["steps"]:
            condition = step.get("if") or ""
            with self.subTest(step=step.get("name")):
                if step["name"] in EVERY_PART:
                    self.assertNotIn("matrix.", condition)
                    self.assertNotIn("upload-artifact", step.get("uses") or "")
                else:
                    self.assertRegex(condition, r"(^|&& )matrix\.once( \}\}$|$)|"
                                                r"&& runner\.os == 'Linux'$")
                    self.assertNotIn("||", condition)

    def test_each_part_has_its_own_job_name(self):
        # Two jobs with one name are one line in the checks of a pull request.
        self.assertIn("matrix.part, matrix.parts", _job(self.text)["name"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
