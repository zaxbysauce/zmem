"""Acceptance checks for issue #654 (release prep reproducible and fail-closed).

Every check in this file is RED at base (commit
71cb352658bc31a66646312b4b1d2d7f865975d4) and GREEN after the fix for its
acceptance criterion lands.  The checks are hermetic: no network, no
credentials, no real store access, and no writes outside pytest's
``tmp_path``.

House style follows the repo's structural-workflow-test convention
(tests/test_release_please_config.py): workflow and documentation files are
asserted as TEXT.  PyYAML is deliberately NOT used (the repo carries no yaml
dependency and ``grep -r "import yaml" tests/`` is empty by convention).

Check map (issue #654):

* AC1  test_release_guard_failure_does_not_starve_installs_and_python_suite
* AC2  test_release_validation_recipe_names_the_strict_provenance_guards
* AC3  test_release_pr_lane_runs_provenance_guards_in_strict_mode
* AC4  test_canary_seed_ignores_ambient_managed_embedding_profile
* AC5  test_canary_removes_its_temp_directory
* AC6  test_canary_records_full_commit_sha
* AC7  test_release_prep_command_produces_a_guard_passing_state
* AC8  test_release_please_refresh_refuses_to_overwrite_prepared_commits
* AC9  test_miss_rate_docstring_compiles_without_warning
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
CI_WORKFLOW = WORKFLOWS / "ci.yml"
RELEASE_PLEASE_WORKFLOW = WORKFLOWS / "release-please.yml"
RELEASE_DOC = ROOT / "docs" / "release-please.md"
CANARY = ROOT / "deepseek-plugin" / "canary.mjs"
MISS_RATE_REL = "skills/memory/scripts/storelib/miss_rate.py"
MISS_RATE = ROOT / MISS_RATE_REL
GUARDS_FILE = "tests/test_deepseek_evidence_parity_guards.py"
RELEASE_APPLE_ACTION = "googleapis/release-please-action"

# The steps that the failing release-evidence guard currently starves
# (issue #654 claim 1): the five dependency installs and the Python suite.
STARVED_STEPS = (
    "Install MCP server requirements",
    "Install pyarrow",
    "Install huggingface_hub",
    "Install sqlite-vec",
    "Install pinned dsh runtime",
    "Run Python test suites",
)

# Ambient operator configuration the canary must not hand to its children.
# The values are distinctive so a check can name the LEAKED VALUE rather than
# the key: a fix that pins its own value for a key is hermetic too.
POISON_ENV = {
    "ZMEM_EMBED_PROFILE": "managed",
    "ZMEM_TEST_NOW": "2099-12-31T23:59:59Z",
    "ZMEM_CAPTURE_MODE": "canary-poison",
    "ZMEM_CANARY_GIT_SHA": "deadbeef",
}

# The pins the canary itself owns; they must survive into every child.
CANARY_PINS = (
    "ZMEM_ROOT",
    "ZMEM_STORE",
    "ZMEM_DATA",
    "ZMEM_MODELS_DIR",
    "ZMEM_NAMESPACE",
    "ZMEM_MODEL_AUTODOWNLOAD",
    "PYTHONIOENCODING",
)


# --------------------------------------------------------------------------
# small helpers (workflow / documentation text, no yaml dependency)
# --------------------------------------------------------------------------

def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _line_offsets(lines: list[str]) -> list[int]:
    offsets: list[int] = []
    cursor = 0
    for line in lines:
        offsets.append(cursor)
        cursor += len(line)
    return offsets


def _steps(text: str) -> list[dict]:
    """Split a job body into its steps.

    A step starts at a ``- name:`` (or an unnamed ``- key:``) list item and
    runs to the next step.  Block scalars (``run: |``) are skipped, so a
    shell line inside a run block can never be mistaken for a step.  Each
    entry carries the step name, its body and the character offset of its
    header so a check can compare ORDER without depending on line numbers.
    """
    lines = text.splitlines(keepends=True)
    offsets = _line_offsets(lines)
    headers: list[tuple[int, str]] = []
    in_block = False
    block_indent = -1
    for index, line in enumerate(lines):
        raw = line.rstrip("\n")
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip())
        if in_block:
            if stripped == "" or indent > block_indent:
                continue
            in_block = False
        named = re.match(r"^(?P<indent>\s*)-\s+name:\s*(?P<name>.*?)\s*$", raw)
        if named:
            headers.append((index, named.group("name")))
            continue
        if re.match(r"^\s*-\s+[A-Za-z_][\w-]*\s*:", raw):
            headers.append((index, "<unnamed step>"))
            continue
        block = re.match(r"^(?P<indent>\s*)(?:-\s+)?run:\s*[|>]", raw)
        if block:
            in_block = True
            block_indent = len(block.group("indent"))
    out = []
    for position, (index, name) in enumerate(headers):
        end = headers[position + 1][0] if position + 1 < len(headers) else len(lines)
        out.append({
            "name": name,
            "body": "".join(lines[index:end]),
            "start": offsets[index],
            "line": index + 1,
        })
    return out


def _jobs(text: str) -> list[dict]:
    """Split a workflow into its jobs (the blocks under the ``jobs:`` key)."""
    lines = text.splitlines(keepends=True)
    offsets = _line_offsets(lines)
    headers = []
    inside = False
    for index, line in enumerate(lines):
        if line.rstrip() == "jobs:":
            inside = True
            continue
        if not inside:
            continue
        match = re.match(r"^  (?P<name>[A-Za-z0-9_.-]+):\s*$", line)
        if match:
            headers.append((index, match))
    out = []
    for position, (index, match) in enumerate(headers):
        end = headers[position + 1][0] if position + 1 < len(headers) else len(lines)
        out.append({
            "name": match.group("name"),
            "body": "".join(lines[index:end]),
            "start": offsets[index],
            "line": index + 1,
        })
    return out


def _step_if(step: dict) -> str:
    """The step-level ``if:`` expression (empty when the step carries none).

    Only the YAML keys that precede the step's ``run:``/``uses:`` block are
    considered, so a shell line inside a run block can never be mistaken for
    the step condition.
    """
    for line in step["body"].splitlines()[1:]:
        stripped = line.strip()
        if stripped.startswith(("run:", "uses:", "env:", "with:", "name:")):
            break
        match = re.match(r"^if:\s*(?P<value>.*)$", stripped)
        if match:
            return match.group("value").strip()
    return ""


def _code_lines(block: str) -> list[str]:
    """The lines of a workflow block that are not comments.

    A comment that mentions a command (``# git fetch --unshallow``) or a
    key (``# release.yml keeps its own fetch-depth: 0``) must never be
    read as the workflow's real content.
    """
    return [
        line for line in block.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _with_value(step: dict, key: str) -> str:
    """The value of a ``with:`` key of a step (empty when absent).

    Only real YAML keys count: the checkout step's own comment says
    "release.yml keeps its own fetch-depth: 0", which must never be read
    as this step's value.
    """
    in_with = False
    with_indent = 0
    for line in step["body"].splitlines()[1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if in_with:
            if indent <= with_indent:
                in_with = False
            else:
                match = re.match(
                    rf"^{re.escape(key)}\s*:\s*(?P<value>.*)$", stripped)
                if match:
                    return match.group("value").strip().strip("'\"")
        if stripped == "with:":
            in_with = True
            with_indent = indent
    return ""


def _uses_checkout(step: dict) -> bool:
    """True when the step checks the repository out."""
    return any(
        re.search(r"uses:\s*actions/checkout", line)
        for line in _code_lines(step["body"])
    )


def _fenced_blocks(text: str) -> list[str]:
    """Every fenced code block in a markdown document."""
    blocks: list[str] = []
    inside = False
    current: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            if inside:
                blocks.append("\n".join(current))
                current = []
            inside = not inside
            continue
        if inside:
            current.append(line)
    return blocks


# --------------------------------------------------------------------------
# AC1 -- a failing release-evidence guard must not starve the installs and
#         the Python suite.
# --------------------------------------------------------------------------

def test_release_guard_failure_does_not_starve_installs_and_python_suite():
    """AC1: the release-evidence guard's failure must not remove the
    dependency installs or the Python test suites from the PR job.

    Both sanctioned fix shapes pass:

    * annotate -- the install steps and ``Run Python test suites`` carry an
      ``if:`` that contains ``!cancelled()`` (the idiom the Node suite
      already uses), so they still run after the guard fails; or
    * move -- ``python -m scripts.release_candidates --verify-pr-evidence``
      is relocated into a step that runs AFTER the installs and the Python
      suite, so its failure can no longer cancel them.

    GitHub Actions cancels the remaining steps of a job when a step fails
    and the later steps carry no ``if:``; that is the starvation this
    check freezes.
    """
    text = _read(CI_WORKFLOW)
    jobs = _jobs(text)
    assert jobs, "ci.yml has no jobs: key"

    guards = []
    for job in jobs:
        for step in _steps(job["body"]):
            if "--verify-pr-evidence" in step["body"]:
                guards.append((job, step))
    assert guards, (
        "no step in .github/workflows/ci.yml runs "
        "`python -m scripts.release_candidates --verify-pr-evidence` -- the "
        "release-evidence guard must keep running (issue #654 AC1)"
    )
    guard_job, guard_step = guards[0]

    for wanted in STARVED_STEPS:
        found = None
        for job in jobs:
            for step in _steps(job["body"]):
                if step["name"].startswith(wanted):
                    found = (job, step)
                    break
            if found:
                break
        assert found is not None, (
            f"ci.yml no longer contains the step {wanted!r} -- the install "
            "steps and the Python suite must keep running (issue #654 AC1)"
        )
        job, step = found
        condition = _step_if(step)
        if "!cancelled()" in condition:
            continue
        if job is guard_job and guard_step["start"] > step["start"]:
            # The guard now runs AFTER this step: its failure can no longer
            # cancel the step (the "move" fix shape).
            continue
        if job is not guard_job and not _needs_job(job, guard_job["name"]):
            # A different job that does not depend on the guard's job cannot
            # be cancelled by the guard's failure.
            continue
        raise AssertionError(
            f"ci.yml step {step['name']!r} runs BEFORE the release-evidence "
            "guard and carries no `if:` that survives the guard's failure, so "
            "GitHub Actions skips it when the guard fails (issue #654 AC1). "
            "Give the install steps and `Run Python test suites` an "
            "`if: ${{ !cancelled() }}`, or move the evidence check into a step "
            "that already carries `!cancelled()` AFTER the suites."
        )


def _needs_job(job: dict, other: str) -> bool:
    """True when `job` declares a dependency on the job named `other`."""
    match = re.search(r"^\s*needs:\s*(?P<value>.*)$", job["body"], re.MULTILINE)
    if not match:
        return False
    return other in re.split(r"[,\s]+", match.group("value"))


# --------------------------------------------------------------------------
# AC2 -- the documented local recipe must name the strict provenance guards.
# --------------------------------------------------------------------------

def test_release_validation_recipe_names_the_strict_provenance_guards():
    """AC2: docs/release-please.md's local validation recipe must name
    ``tests/test_deepseek_evidence_parity_guards.py``.

    That file is the only check that failed on PR #642's head; the recipe
    listed four commands and omitted it, so the strict provenance laws were
    never enforced locally.
    """
    text = _read(RELEASE_DOC)
    blocks = _fenced_blocks(text)
    recipes = [
        block for block in blocks
        if "release_candidates" in block and "--verify-evidence" in block
    ]
    assert recipes, (
        "docs/release-please.md no longer carries the local validation recipe "
        "(the fenced block with the release-candidates verification commands) "
        "-- issue #654 AC2 binds that recipe"
    )
    assert any(GUARDS_FILE in block for block in recipes), (
        f"the local release-validation recipe in docs/release-please.md does "
        f"not name {GUARDS_FILE}: the strict evidence-provenance guards "
        "would never run locally (issue #654 AC2)"
    )
    commands = [
        line.strip()
        for block in recipes
        for line in block.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert any(GUARDS_FILE in line for line in commands), (
        f"the local release-validation recipe in docs/release-please.md only "
        f"MENTIONS {GUARDS_FILE} outside a command line: the recipe must run "
        "the strict evidence-provenance guards as one of its commands "
        "(issue #654 AC2)"
    )


# --------------------------------------------------------------------------
# AC3 -- the strict provenance guards must run in a merge-gating lane.
# --------------------------------------------------------------------------

def test_release_pr_lane_runs_provenance_guards_in_strict_mode():
    """AC3: a pull-request-triggered lane must run the strict provenance
    guards with the provenance objects actually available.

    The guards select SKIP mode on a shallow checkout, so a lane that runs
    them without a full history (or without failing closed when the objects
    are missing) enforces nothing.  The lane must name the guards file
    explicitly -- the generic ``for f in tests/test_*.py`` loop in ci.yml
    runs it in skip mode and does not satisfy this contract.
    """
    failures: list[str] = []
    candidates: list[str] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = _read(path)
        triggered = _workflow_is_pr_triggered(text)
        for job in _jobs(text):
            steps = _steps(job["body"])
            runners = [step for step in steps if GUARDS_FILE in step["body"]]
            if not runners:
                continue
            candidates.append(f"{path.name}:{job['name']}")
            if not triggered and "pull_request" not in job["body"]:
                failures.append(
                    f"{path.name}: job {job['name']!r} runs {GUARDS_FILE} but "
                    "is not pull-request triggered (no merge-gating lane)"
                )
                continue
            runner = runners[0]
            if _provenance_objects_available(job, steps, runner):
                return
            failures.append(
                f"{path.name}: job {job['name']!r} runs {GUARDS_FILE} without "
                "full-history provenance objects (no fetch-depth: 0 checkout, "
                "no unshallow before the guards run, no fail-closed check) -- "
                "the guards would select SKIP mode"
            )
    assert candidates, (
        f"no lane in .github/workflows runs {GUARDS_FILE} by name: the strict "
        "evidence-provenance guards never run in a merge-gating lane "
        "(issue #654 AC3)"
    )
    assert not failures, (
        "no merge-gating lane runs the strict evidence-provenance guards: "
        + "; ".join(failures)
        + f" (issue #654 AC3 -- {GUARDS_FILE} must run where the provenance "
        "objects exist)"
    )


def _workflow_is_pr_triggered(text: str) -> bool:
    """True when the workflow's ``on:`` block subscribes to pull requests."""
    match = re.search(r"^on:\s*$", text, re.MULTILINE)
    if not match:
        return False
    tail = text[match.end():]
    stop = re.search(r"^\S", tail, re.MULTILINE)
    block = tail[: stop.start()] if stop else tail
    return bool(re.search(r"^\s*pull_request:", block, re.MULTILINE))


def _provenance_objects_available(job: dict, steps: list[dict], runner: dict) -> bool:
    """True when the objects the strict guards need are present.

    Accepted shapes:

    * the job's checkout is a full-history checkout (``fetch-depth: 0``);
    * an earlier step of the same job unshallows the repository (or fetches
      the full history) BEFORE the guards run;
    * the guards step itself unshallows/fetches BEFORE it invokes the
      guards; or
    * the lane fails closed when the checkout is shallow (it probes
      ``--is-shallow-repository`` and errors out instead of skipping).
    """
    for step in steps:
        if step["start"] > runner["start"]:
            break
        if _uses_checkout(step) and _with_value(step, "fetch-depth") == "0":
            return True
        if any("--unshallow" in line for line in _code_lines(step["body"])):
            return True
    body = runner["body"]
    code = _code_lines(body)
    invocation = body.find(GUARDS_FILE)
    unshallow = next(
        (index for index, line in enumerate(code) if "--unshallow" in line), -1
    )
    if unshallow != -1:
        first_call = next(
            (index for index, line in enumerate(code) if GUARDS_FILE in line), -1
        )
        if first_call == -1 or unshallow < first_call:
            return True
    if "--is-shallow-repository" in body and (
        "exit 1" in body or "::error::" in body
    ):
        return True
    return False


# --------------------------------------------------------------------------
# AC4 / AC5 -- canary hermeticity and temp-directory cleanup.
#
# The canary resolves its repository root from its own location, so the
# check copies the tree-under-test canary into a scratch tree whose
# ``skills/memory/scripts/store.py`` is a stub that records the environment
# the seed child received and exits 1.  The canary therefore stops at the
# seed step: fast, hermetic, no store access, and the child environment is
# directly observable.  The canary SOURCE under test is the copy, so the
# fix is exercised.
# --------------------------------------------------------------------------

_STUB_SEED_CLI = '''\
"""Stub for the canary's seed CLI (issue #654 acceptance check).

Records the environment the canary handed to its seed child and exits 1 so
the canary stops at the seed step.  It never opens a store.
"""
import json
import os
import sys
from pathlib import Path

dump = Path(__file__).resolve().parents[3] / "child-env.json"
try:
    dump.write_text(json.dumps(dict(os.environ)), encoding="utf-8")
except OSError:
    pass
sys.stderr.write("stub seed cli: recorded the child environment\\n")
sys.exit(1)
'''


def _canary_scratch_tree(tmp_path: Path) -> Path:
    """Materialize a scratch tree that mirrors the repository layout."""
    scratch = tmp_path / "canary-root"
    plugin = scratch / "deepseek-plugin"
    plugin.mkdir(parents=True)
    shutil.copytree(
        ROOT / "deepseek-plugin",
        plugin,
        ignore=shutil.ignore_patterns("node_modules"),
        dirs_exist_ok=True,
    )
    scripts = scratch / "skills" / "memory" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "store.py").write_text(_STUB_SEED_CLI, encoding="utf-8")
    return scratch


def _run_canary_seed(tmp_path: Path) -> tuple[dict, subprocess.CompletedProcess]:
    """Run the tree-under-test canary against the stubbed seed CLI.

    Returns the environment the seed child received plus the completed
    process.  The ambient environment is deliberately poisoned with the
    operator's ZMEM_* configuration.
    """
    scratch = _canary_scratch_tree(tmp_path)
    tmpdir = tmp_path / "canary-tmp"
    tmpdir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({
        "PYTHON": sys.executable,
        "TEMP": str(tmpdir),
        "TMP": str(tmpdir),
        "TMPDIR": str(tmpdir),
        "ZMEM_STORE": str(tmp_path / "scratch-store.sqlite"),
        "ZMEM_DATA": str(tmp_path / "scratch-data"),
    })
    env.update(POISON_ENV)
    node = shutil.which("node")
    assert node, (
        "node is not on PATH -- the canary checks cannot drive the canary "
        "runtime (issue #654 AC4/AC5)"
    )
    argv = [
        node,
        str(scratch / "deepseek-plugin" / "canary.mjs"),
        "--out",
        str(tmp_path / "canary-report.json"),
    ]
    try:
        proc = subprocess.run(
            argv,
            cwd=str(scratch),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:  # pragma: no cover - hang guard
        raise AssertionError(
            "the canary did not stop after the stubbed seed failure -- it "
            "kept running past the seed step (issue #654 AC4/AC5)"
        ) from exc
    dump = scratch / "child-env.json"
    assert dump.is_file(), (
        "the canary's seed child never ran the stubbed seed CLI (no "
        "child-env.json): the seed path changed, or the canary failed before "
        "seeding. stderr tail: " + (proc.stderr or "")[-500:]
    )
    child = json.loads(dump.read_text(encoding="utf-8"))
    return child, proc


def test_canary_seed_ignores_ambient_managed_embedding_profile(tmp_path):
    """AC4: the canary's seed child must not inherit the operator's ambient
    ZMEM_* configuration.

    With ``ZMEM_EMBED_PROFILE=managed`` exported, the ambient profile
    reaches a marker-less scratch store and the store's fail-closed
    ``require_space`` guard aborts the seed with "embedding space does not
    match the managed index" (issue #654 claim 4).

    The check drives the canary with a poisoned environment and asserts
    (a) structurally that the child environment is no longer built by
    spreading ``...process.env`` without scrubbing the ambient ZMEM_* keys,
    and (b) behaviorally that the environment the seed child actually
    received carries none of the ambient values while still carrying the
    canary's own pins.

    The published AC4 wording ("the check drives that environment and
    asserts the canary passes") is exercised in the env-inspection variant:
    a full eight-lane run needs the pinned dsh runtime and a live backend,
    so the check stops the canary at the seed step and inspects the child
    environment it built.
    """
    text = _read(CANARY)
    spreads = [match.start() for match in re.finditer(r"\.\.\.\s*process\.env", text)]
    if spreads:
        tail = text[spreads[-1]:]
        scrub = re.search(r"startsWith\(\s*[\"']ZMEM_[\"']\s*\)", tail) or re.search(
            r"delete\s+[A-Za-z_$][\w$]*\s*\[\s*[A-Za-z_$][\w$]*\s*\]", tail
        )
        assert scrub, (
            "deepseek-plugin/canary.mjs still spreads `...process.env` into "
            "the child environment without scrubbing the ambient ZMEM_* keys: "
            "the operator's ZMEM_EMBED_PROFILE=managed reaches the seed child "
            "and breaks the marker-less scratch store (issue #654 AC4). Build "
            "the child environment from an allowlist, or delete every ZMEM_* "
            "key the run does not set."
        )

    child, _proc = _run_canary_seed(tmp_path)
    for key, poisoned in POISON_ENV.items():
        assert child.get(key) != poisoned, (
            f"the canary's seed child inherited the ambient {key}="
            f"{poisoned!r} from the operator's environment (issue #654 AC4): "
            "the canary must not drive its children with ambient ZMEM_* "
            "configuration"
        )
    for pin in CANARY_PINS:
        assert pin in child, (
            f"the canary's seed child is missing the canary's own pin {pin}: "
            "the hermetic environment must keep the values the canary sets "
            "(issue #654 AC4)"
        )
    assert child.get("ZMEM_MODEL_AUTODOWNLOAD") == "0", (
        "the canary must pin ZMEM_MODEL_AUTODOWNLOAD=0 for its children "
        "(issue #654 AC4)"
    )
    assert child.get("ZMEM_NAMESPACE") == "user:global", (
        "the canary must pin ZMEM_NAMESPACE=user:global for its children "
        "(issue #654 AC4)"
    )


def test_canary_removes_its_temp_directory(tmp_path):
    """AC5: the canary must remove its ``zmem-ds-canary-*`` scratch directory
    when it finishes -- for a pass AND for a failure.

    The check forces the cheapest deterministic failure (the seed step
    fails), then asserts that no scratch directory is left behind.
    """
    text = _read(CANARY)
    mkdtemp = text.find("mkdtempSync")
    assert mkdtemp != -1, (
        "deepseek-plugin/canary.mjs no longer creates a zmem-ds-canary-* "
        "scratch directory (issue #654 AC5)"
    )
    removals = []
    for match in re.finditer(r"fs\.rm(?:Sync)?\s*\(", text):
        window = text[match.start(): match.start() + 240]
        if "recursive" in window and "force" in window:
            removals.append(match.start())
    assert removals, (
        "deepseek-plugin/canary.mjs never removes its zmem-ds-canary-* "
        "scratch directory with a recursive+force removal (issue #654 AC5): "
        "wrap the run in try/finally and call "
        "fs.rmSync(tmp, { recursive: true, force: true })"
    )
    assert any(position > mkdtemp for position in removals), (
        "the scratch-directory removal in deepseek-plugin/canary.mjs runs "
        "BEFORE the directory is created (issue #654 AC5)"
    )

    system_tmp = Path(tempfile.gettempdir())
    before = set(system_tmp.glob("zmem-ds-canary-*"))
    _child, proc = _run_canary_seed(tmp_path)
    scratch_tmp = tmp_path / "canary-tmp"
    leftovers = sorted(path.name for path in scratch_tmp.glob("zmem-ds-canary-*"))
    assert not leftovers, (
        "the canary left its scratch directory behind after a failed run: "
        f"{leftovers} (issue #654 AC5: the zmem-ds-canary-* directory must "
        "be removed for a pass AND for a failure)"
    )
    after = set(system_tmp.glob("zmem-ds-canary-*"))
    assert not (after - before), (
        "the canary left a new zmem-ds-canary-* directory in the system "
        f"temporary directory: {sorted(path.name for path in after - before)} "
        "(issue #654 AC5)"
    )
    assert proc.returncode != 0, (
        "the stubbed seed CLI must exit non-zero so the canary exercises its "
        "failure path (issue #654 AC5) -- the canary exited 0"
    )


# --------------------------------------------------------------------------
# AC6 -- the recorded git_sha must be the full 40-hex commit SHA.
# --------------------------------------------------------------------------

def test_canary_records_full_commit_sha():
    """AC6: the canary must record the full 40-hex commit SHA.

    ``git rev-parse --short=12 HEAD`` records a 12-char token that the
    evidence chain must expand by hand; the parity guards derive the
    current-segment SHA from the recorded value, so it must be the full
    SHA.  The ambient ``ZMEM_CANARY_GIT_SHA`` override must either be gone
    or validated to a full 40-hex SHA.
    """
    text = _read(CANARY)
    assert "--short" not in text, (
        "deepseek-plugin/canary.mjs still records a shortened commit SHA "
        "(`git rev-parse --short=12 HEAD`): the evidence chain needs the "
        "full 40-hex SHA (issue #654 AC6)"
    )
    assert "rev-parse" in text, (
        "deepseek-plugin/canary.mjs no longer resolves its commit SHA with "
        "git rev-parse (issue #654 AC6)"
    )
    literal = re.search(r"[\"'](git rev-parse[^\"']*)[\"']", text)
    if literal:
        completed = subprocess.run(
            literal.group(1),
            cwd=str(ROOT),
            shell=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        sha = completed.stdout.strip()
    else:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=60,
        )
        sha = completed.stdout.strip()
    assert re.fullmatch(r"[0-9a-f]{40}", sha), (
        f"the canary's recorded git_sha must be 40 lowercase hex characters, "
        f"got {sha!r} (issue #654 AC6)"
    )
    if "ZMEM_CANARY_GIT_SHA" in text:
        assert re.search(r"\{40\}", text), (
            "deepseek-plugin/canary.mjs still accepts an ambient "
            "ZMEM_CANARY_GIT_SHA without validating it to a full 40-hex SHA: "
            "a forged or short override would be recorded as the evidence "
            "identity (issue #654 AC6)"
        )


# --------------------------------------------------------------------------
# AC7 -- one deterministic release-prep command.
# --------------------------------------------------------------------------

def test_release_prep_command_produces_a_guard_passing_state():
    """AC7: one command must regenerate the manifest and the five-lane
    fixtures, verify the evidence version and report the remaining manual
    steps.

    Two shapes are accepted (the issue's design section permits both): a
    new ``scripts/release_prep.py`` entry point, or a ``--prepare`` mode on
    ``scripts/release_gate.py``.  The command is only probed with ``--help``
    -- running it for real rewrites tracked files (the manifest and the
    fixtures), which a check must never do.
    """
    prep = ROOT / "scripts" / "release_prep.py"
    gate = ROOT / "scripts" / "release_gate.py"
    shapes = []
    if prep.is_file():
        shapes.append(("scripts/release_prep.py", [sys.executable, "-X", "utf8", str(prep), "--help"]))
    shapes.append((
        "scripts/release_gate.py --prepare",
        [sys.executable, "-X", "utf8", str(gate), "--prepare", "--help"],
    ))
    working = []
    for label, argv in shapes:
        try:
            completed = subprocess.run(
                argv,
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired:  # pragma: no cover - hang guard
            continue
        output = (completed.stdout or "") + (completed.stderr or "")
        if completed.returncode != 0:
            continue
        if "release_prep.py" in label and "prep" not in output.lower():
            continue
        if "release_gate.py" in label and "prepare" not in output.lower():
            continue
        working.append(label)
    assert working, (
        "no deterministic release-prep entry point exists: expected "
        "`python -X utf8 scripts/release_prep.py --help` or "
        "`python -X utf8 scripts/release_gate.py --prepare --help` to exit 0 "
        "(issue #654 AC7)"
    )

    surface_parts = []
    if prep.is_file():
        surface_parts.append(_read(prep))
    else:
        # The --prepare mode lives inside release_gate.py; that file already
        # carried the manifest emitter before the fix, so only the prep
        # branch can be asserted on here.
        surface_parts.append(_read(gate))
    for extra in sorted((ROOT / "scripts").glob("*prep*.py")):
        surface_parts.append(_read(extra))
    surface = "\n".join(surface_parts)

    manifest_emit = (
        re.search(r"(?<!def )emit_manifest\s*\(", surface)
        or re.search(r"--emit-manifest", surface)
        or re.search(
            r"(?is)(write_text|json\.dump|open\([^\n]{0,80}[\"']w)"
            r"[\s\S]{0,200}release-manifest\.json",
            surface,
        )
        or re.search(
            r"(?is)release-manifest\.json[\s\S]{0,200}"
            r"(write_text|json\.dump|open\([^\n]{0,80}[\"']w)",
            surface,
        )
    )
    assert manifest_emit, (
        "the release-prep command never re-emits release-manifest.json "
        "(issue #654 AC7)"
    )
    assert re.search(r"five[-_]lanes|generate_five_lanes", surface), (
        "the release-prep command never regenerates the five-lane fixtures "
        "(tests/fixtures/decisions/generate_five_lanes.py) (issue #654 AC7)"
    )
    invokes = (
        re.search(
            r"(?is)(subprocess|runpy|os\.system|Popen|check_call|check_output)"
            r"[^\n]{0,200}five[-_]lanes",
            surface,
        )
        or re.search(
            r"(?is)five[-_]lanes[^\n]{0,200}"
            r"(subprocess|runpy|\.main\s*\(|generate\s*\()",
            surface,
        )
        or re.search(r"(?is)from[^\n]*generate_five_lanes[^\n]*import", surface)
        or re.search(r"(?is)\bgenerate_five_lanes\s*\(", surface)
    )
    assert invokes, (
        "the release-prep command names the five-lane fixture generator but "
        "never INVOKES it: the prep must regenerate the five-lane fixtures "
        "(tests/fixtures/decisions/generate_five_lanes.py) (issue #654 AC7)"
    )
    assert re.search(r"zmem_version|verify[-_]evidence", surface), (
        "the release-prep command never verifies that the dsh evidence "
        "version matches the release version (issue #654 AC7)"
    )
    lowered = surface.lower()
    assert "notes" in lowered and "canary" in lowered, (
        "the release-prep command does not report the remaining manual steps "
        "(the curated notes move and the dsh canary regeneration) "
        "(issue #654 AC7)"
    )


# --------------------------------------------------------------------------
# AC8 -- Release Please must refuse a refresh over prepared commits.
# --------------------------------------------------------------------------

def test_release_please_refresh_refuses_to_overwrite_prepared_commits():
    """AC8: the proposal workflow must refuse (or at least name) the
    ZMEM_RELEASE_PREP_PAUSED variable when the pending release PR already
    carries prepared, non-bot commits.

    The check requires a guard that inspects the pending PR's commits and
    refuses, and that it runs BEFORE the release-please action can refresh
    the PR.
    """
    text = _read(RELEASE_PLEASE_WORKFLOW)
    action = text.find(RELEASE_APPLE_ACTION)
    assert action != -1, (
        f"{RELEASE_PLEASE_WORKFLOW.name} no longer uses {RELEASE_APPLE_ACTION} "
        "-- issue #654 AC8 binds the proposal workflow"
    )
    jobs = _jobs(text)
    propose = None
    for job in jobs:
        if RELEASE_APPLE_ACTION in job["body"]:
            propose = job
            break
    assert propose is not None, (
        f"{RELEASE_PLEASE_WORKFLOW.name} has no job using "
        f"{RELEASE_APPLE_ACTION} (issue #654 AC8)"
    )

    def is_guard(block: str) -> bool:
        """A guard names the variable, inspects the pending PR's commits
        against the release App identity, and refuses."""
        code = "\n".join(_code_lines(block))
        if "ZMEM_RELEASE_PREP_PAUSED" not in code:
            return False
        inspects_commits = any(
            token in code
            for token in ("gh pr", "gh api", "--json", "commits")
        )
        knows_the_bot = any(
            token in code
            for token in ("BOT_ID", "bot", "APP_BOT", "app_id")
        )
        refuses = ("exit 1" in code) or ("::error::" in code)
        return inspects_commits and knows_the_bot and refuses

    for job in jobs:
        for step in _steps(job["body"]):
            if not is_guard(step["body"]):
                continue
            if job is propose:
                # Inside the proposal job the guard must run BEFORE the
                # release-please action can refresh the PR.
                if step["start"] < action:
                    return
                continue
            # A separate gating job only protects the proposal when the
            # proposal job depends on it.
            if _needs_job(propose, job["name"]):
                return
    for job in jobs:
        if job is propose:
            continue
        if is_guard(job["body"]) and _needs_job(propose, job["name"]):
            return
    raise AssertionError(
        f"{RELEASE_PLEASE_WORKFLOW.name} has no guard that refuses a refresh "
        "over prepared, non-bot commits while ZMEM_RELEASE_PREP_PAUSED is not "
        "'true': the workflow must inspect the pending PR's commits, name the "
        "variable and stop BEFORE "
        f"{RELEASE_APPLE_ACTION} runs (issue #654 AC8)"
    )


# --------------------------------------------------------------------------
# AC9 -- miss_rate.py must compile without a SyntaxWarning.
# --------------------------------------------------------------------------

def test_miss_rate_docstring_compiles_without_warning(tmp_path):
    """AC9: ``skills/memory/scripts/storelib/miss_rate.py`` must compile
    with no ``SyntaxWarning``.

    The published command escalates only ``SyntaxWarning``; on the repo's
    pinned Python 3.11 an invalid escape sequence is a
    ``DeprecationWarning``, so the check escalates BOTH categories and
    therefore witnesses the defect on 3.11 and on 3.12+ alike.
    """
    env = dict(os.environ)
    env["PYTHONPYCACHEPREFIX"] = str(tmp_path / "pycache")
    argv = [
        sys.executable,
        "-X",
        "utf8",
        "-W",
        "error::SyntaxWarning",
        "-W",
        "error::DeprecationWarning",
        "-m",
        "py_compile",
        MISS_RATE_REL,
    ]
    completed = subprocess.run(
        argv,
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    assert completed.returncode == 0, (
        f"{MISS_RATE_REL} must compile with no SyntaxWarning (exit "
        f"{completed.returncode}):\n{output[-1500:]}"
    )
    assert "invalid escape sequence" not in output, (
        f"{MISS_RATE_REL} emits an invalid escape sequence warning "
        "(issue #654 AC9):\n" + output[-1500:]
    )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", *sys.argv[1:]]))
