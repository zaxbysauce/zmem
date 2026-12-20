"""Companion regression and defect-class checks for issue #654."""

from __future__ import annotations

import _store_guard  # noqa: F401

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# CI runs this file as `python tests/test_*.py`, so sys.path[0] is the tests
# directory, not the repository root. Make the repo-root imports used below
# (`scripts.*`, `tests.*`) importable exactly as they are under pytest.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LEAK_VARS = {
    "ZMEM_PROVIDER_CONFIG", "ZMEM_MULTI_HOP_EVIDENCE",
    "ZMEM_ALLOW_NEWER_SCHEMA", "ZMEM_EMBEDDING_WORKER",
    "ZMEM_WRITE_EMBEDDING_WORKER", "ZMEM_CANARY_GIT_SHA",
    "ZMEM_MODEL_URL", "ZMEM_EMBEDDING_WORKER_DIR",
    "ZMEM_EMBEDDING_WORKER_TRACE", "ZMEM_HERMES_CORRECTIONS",
    "ZMEM_UPDATE_FOLD_THRESHOLD", "ZMEM_NS_MIGRATION_MAP",
    "ZMEM_CORE_MD", "ZMEM_SKILLS_DIRS", "ZMEM_TEST_NOW",
    "ZMEM_CAPTURE_MODE", "ZMEM_AUTO_REKEY",
}


def _scratch_env(root: Path) -> dict[str, str]:
    scratch = root / "runtime-scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    for key in tuple(env):
        if key.startswith("ZMEM_"):
            env.pop(key)
    env.update({
        "GIT_LFS_SKIP_SMUDGE": "1",
        "ZMEM_STORE": str(scratch / "store.sqlite"),
        "ZMEM_DATA": str(scratch),
        "CI": "true",
        "PYTHONUTF8": "1",
        "PYTHONPATH": os.pathsep.join((str(root / "tests"), str(root))),
        "TEMP": str(scratch),
        "TMP": str(scratch),
        "TMPDIR": str(scratch),
    })
    return env


def _run(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int = 90):
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True,
                          text=True, timeout=timeout, check=False)


def _bash() -> str | None:
    """Resolve a bash interpreter on both CI matrix OSes (and this host)."""
    found = shutil.which("bash")
    if found:
        return found
    fallback = r"C:\Program Files\Git\bin\bash.exe"
    return fallback if Path(fallback).is_file() else None


def _hash_tree(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*")) if path.is_file() and ".git" not in path.parts
    }


def _hash_outside(root: Path) -> dict[str, str]:
    parent = root.parent
    return {
        path.relative_to(parent).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(parent.rglob("*"))
        if path.is_file() and root not in path.parents and ".git" not in path.parts
    }


def _prep_script() -> Path:
    path = ROOT / "scripts" / "release_prep.py"
    assert path.is_file(), "scripts/release_prep.py must be wired as the prep entry point"
    return path


def test_host_canary_strips_every_release_evidence_leak():
    from scripts.host_canary import STRIP_VARS

    assert LEAK_VARS <= set(STRIP_VARS)


def test_provenance_mode_truth_table_and_real_full_clone(tmp_path):
    from tests.test_deepseek_evidence_parity_guards import _select_provenance_mode

    assert _select_provenance_mode(False, False)[0] == "strict"
    assert _select_provenance_mode(True, False)[0] == "skip"
    assert _select_provenance_mode(False, True)[0] == "skip"
    assert _select_provenance_mode(True, True)[0] == "skip"

    probe = _run(["git", "rev-parse", "--is-shallow-repository"], cwd=ROOT,
                 env=_scratch_env(tmp_path), timeout=15)
    if probe.stdout.strip() == "true":
        pytest.skip("checkout is shallow (non-PR CI event); the PR lane unshallows "
                    "and exercises the full-clone legs")

    clone = tmp_path / "full-clone"
    proc = _run(["git", "clone", "--no-hardlinks", str(ROOT), str(clone)],
                cwd=ROOT, env=_scratch_env(tmp_path), timeout=90)
    assert proc.returncode == 0, proc.stderr
    assert (clone / ".git" / "shallow").exists() is False
    env = _scratch_env(tmp_path)
    env["PYTHONPATH"] = os.pathsep.join((str(clone / "tests"), str(clone)))
    guards = _run([sys.executable, "-X", "utf8",
                   "tests/test_deepseek_evidence_parity_guards.py"],
                  cwd=clone, env=env, timeout=120)
    assert guards.returncode == 0, (guards.stdout + guards.stderr)[-3000:]
    assert "Ran 17 tests" in guards.stderr and "OK" in guards.stderr


def test_ci_guards_skip_handler_is_fail_closed_for_evidence_changes(tmp_path):
    text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    start = text.index("if grep -q PROVENANCE-GUARDS-SKIPPED guards.log; then")
    lines = text[start:].splitlines()
    depth = 0
    handler = []
    for line in lines:
        stripped = line.strip()
        handler.append(line)
        if stripped.startswith("if ") and stripped.endswith("; then"):
            depth += 1
        elif stripped == "fi":
            depth -= 1
            if depth == 0:
                break
    assert handler and depth == 0, "SKIP handling must have a complete shell block"
    script = "\n".join(handler)
    assert "|" not in script, "the SKIP gate must not introduce a pipefail/SIGPIPE pipeline"
    for changed, expected, annotation in (
        ("1", 1, "::error::"), ("0", 0, "::warning::"),
    ):
        case = tmp_path / ("changed" if changed == "1" else "unchanged")
        case.mkdir()
        log = case / "guards.log"
        log.write_text("PROVENANCE-GUARDS-SKIPPED: synthetic\n", encoding="utf-8")
        harness = case / "harness.sh"
        harness.write_text(
            f"EVIDENCE_CHANGED={changed}\ncat '{log.as_posix()}' >/dev/null\n"
            + script + "\n", encoding="utf-8")
        bash = _bash()
        if not bash:
            pytest.skip("bash is unavailable on this host")
        run = _run([bash, str(harness)], cwd=case, env=_scratch_env(case), timeout=15)
        assert run.returncode == expected, run.stdout + run.stderr
        assert annotation in run.stdout or annotation in run.stderr
    no_skip = tmp_path / "no-skip"
    no_skip.mkdir()
    (no_skip / "guards.log").write_text("all guards passed\n", encoding="utf-8")
    harness = no_skip / "harness.sh"
    harness.write_text("EVIDENCE_CHANGED=1\n" + script + "\n", encoding="utf-8")
    bash = _bash()
    if not bash:
        pytest.skip("bash is unavailable on this host")
    run = _run([bash, str(harness)], cwd=no_skip, env=_scratch_env(no_skip), timeout=15)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "error" not in run.stdout.lower() and "warning" not in run.stdout.lower()


def test_release_prep_disposable_repo_is_idempotent_and_contained(tmp_path):
    root = tmp_path / "copied-repo"
    clone = _run(["git", "clone", "--no-hardlinks", str(ROOT), str(root)],
                 cwd=ROOT, env=_scratch_env(tmp_path), timeout=90)
    assert clone.returncode == 0, clone.stderr
    changed_surfaces = (
        "deepseek-plugin/canary.mjs",
        "scripts/host_canary.py",
        "scripts/release_candidates.py",
        "skills/memory/scripts/storelib/miss_rate.py",
    )
    for relative in changed_surfaces:
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, destination)
    shutil.copy2(ROOT / "scripts/release_prep.py", root / "scripts/release_prep.py")
    prep = root / "scripts" / "release_prep.py"
    assert prep.is_file()
    env = _scratch_env(root)
    before_outside = _hash_outside(root)
    evidence = root / "docs/host-gate-evidence/deepseek"
    canary_path = evidence / "canary-report.json"
    support_path = evidence / "support-report.json"
    canary = json.loads(canary_path.read_text(encoding="utf-8"))
    support = json.loads(support_path.read_text(encoding="utf-8"))
    version = json.loads((root / "release-manifest.json").read_text(encoding="utf-8"))["version"]
    head = _run(["git", "rev-parse", "HEAD"], cwd=root, env=env, timeout=15).stdout.strip()
    canary["zmem_version"] = version
    canary["git_sha"] = head
    support["zmem_version"] = version
    support["notes"] = f"{version} synthetic {head}"
    canary_path.write_text(json.dumps(canary), encoding="utf-8")
    support_path.write_text(json.dumps(support), encoding="utf-8")
    first = _run([sys.executable, "-X", "utf8", str(prep), "--repo-root", str(root)],
                 cwd=root, env=env, timeout=120)
    assert first.returncode == 0, (first.stdout + first.stderr)[-4000:]
    first_bytes = {
        "manifest": (root / "release-manifest.json").read_bytes(),
        "lanes_log": (root / "tests/fixtures/decisions/five-lanes.log").read_bytes(),
        "lanes_expected": (root / "tests/fixtures/decisions/five-lanes.expected.json").read_bytes(),
    }
    second = _run([sys.executable, "-X", "utf8", str(prep), "--repo-root", str(root)],
                  cwd=root, env=env, timeout=120)
    assert second.returncode == 0, (second.stdout + second.stderr)[-4000:]
    assert first_bytes == {
        "manifest": (root / "release-manifest.json").read_bytes(),
        "lanes_log": (root / "tests/fixtures/decisions/five-lanes.log").read_bytes(),
        "lanes_expected": (root / "tests/fixtures/decisions/five-lanes.expected.json").read_bytes(),
    }
    assert _hash_outside(root) == before_outside

    broken = json.loads(canary_path.read_text(encoding="utf-8"))
    broken["zmem_version"] = "0.0.0"
    canary_path.write_text(json.dumps(broken), encoding="utf-8")
    fail = _run([sys.executable, "-X", "utf8", str(prep), "--check-only",
                 "--repo-root", str(root)], cwd=root, env=env, timeout=45)
    assert fail.returncode != 0
    assert "canary report" in (fail.stdout + fail.stderr).lower()
    canary_path.write_text(json.dumps(canary), encoding="utf-8")

    generator = root / "tests/fixtures/decisions/generate_five_lanes.py"
    generator.rename(generator.with_suffix(".disabled"))
    fail = _run([sys.executable, "-X", "utf8", str(prep), "--repo-root", str(root)],
                cwd=root, env=env, timeout=45)
    assert fail.returncode != 0
    assert "generate_five_lanes" in (fail.stdout + fail.stderr)


def test_release_prep_check_only_help_and_working_tree_contract():
    prep = _prep_script()
    help_run = _run([sys.executable, "-X", "utf8", str(prep), "--help"],
                    cwd=ROOT, env=_scratch_env(Path(tempfile.mkdtemp(prefix="zmem-prep-help-"))),
                    timeout=15)
    assert help_run.returncode == 0
    assert "check-only" in help_run.stdout and "repo-root" in help_run.stdout


def test_release_prep_standalone_invocation_without_pythonpath(tmp_path):
    """R4: the documented `python scripts/release_prep.py` invocation must
    resolve repository modules without an ambient PYTHONPATH.  `-I -S`
    (isolated, no site) removes PYTHONPATH, the implicit script-root import
    path and any site-packages path injection, so the child proves the script
    inserts the repository root itself."""
    env = _scratch_env(tmp_path)
    env.pop("PYTHONPATH", None)
    prep = ROOT / "scripts" / "release_prep.py"
    run = _run([sys.executable, "-I", "-S", "-X", "utf8", str(prep), "--check-only"],
               cwd=ROOT, env=env, timeout=120)
    combined = (run.stdout or "") + (run.stderr or "")
    assert "ModuleNotFoundError" not in combined and "ImportError: cannot import name" not in combined, combined[-2000:]
    assert "Remaining manual steps:" in combined, combined[-2000:]
    assert "release prep:" in combined, combined[-2000:]


def test_canary_child_env_ignores_decoys_and_pins_resolved_runtime(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    scratch = tmp_path / "canary-tree"
    plugin = scratch / "deepseek-plugin"
    plugin.mkdir(parents=True)
    shutil.copytree(ROOT / "deepseek-plugin", plugin,
                    ignore=shutil.ignore_patterns("node_modules"), dirs_exist_ok=True)
    store_dir = scratch / "skills/memory/scripts"
    store_dir.mkdir(parents=True)
    (store_dir / "store.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(__file__).resolve().parents[3].joinpath('child-env.json').write_text(json.dumps(dict(os.environ)))\n"
        "sys.exit(1)\n", encoding="utf-8")
    temp = tmp_path / "canary-tmp"
    temp.mkdir()
    relative_runtime = "relative-runtime"
    env = _scratch_env(tmp_path)
    env.update({
        "PYTHON": sys.executable, "TEMP": str(temp), "TMP": str(temp),
        "TMPDIR": str(temp), "ZMEM_EMBED_PROFILE": "managed",
        "ZMEM_DEEPSEEK_PLUGIN": "ambient-decoy-plugin.mjs",
        "ZMEM_DEEPSEEK_RUNTIME": "runtime-from-cwd",
        "ZMEM_DEEPSEEK_STATE": "ambient-state.json",
        "EXPECTED_RUNTIME": str((scratch / "runtime-from-cwd").resolve()),
        "ZMEM_CANARY_GIT_SHA": "deadbeef", "ZMEM_TEST_NOW": "poison",
    })
    run = _run([node, str(plugin / "canary.mjs"), "--out", str(tmp_path / "report.json")],
               cwd=scratch, env=env, timeout=35)
    assert run.returncode == 1
    child = json.loads((scratch / "child-env.json").read_text(encoding="utf-8"))
    assert child.get("ZMEM_EMBED_PROFILE") != "managed"
    assert child.get("ZMEM_TEST_NOW") != "poison"
    assert child.get("ZMEM_DEEPSEEK_STATE") != "ambient-state.json"
    assert child["ZMEM_DEEPSEEK_RUNTIME"] == env["EXPECTED_RUNTIME"]
    assert child["ZMEM_DEEPSEEK_PLUGIN"] == str(plugin / "index.mjs")
    assert not list(temp.glob("zmem-ds-canary-*"))


def test_canary_cleanup_failure_seam_forces_failure_and_preserves_failure_code(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    canary_url = (ROOT / "deepseek-plugin" / "canary.mjs").as_uri()
    source = (
        f'import {{ runWithCleanup }} from "{canary_url}";\n'
        'const success = await runWithCleanup(async () => 0, () => { throw new Error("injected cleanup"); }, "tmp-success");\n'
        'const failure = await runWithCleanup(async () => 7, () => { throw new Error("injected cleanup"); }, "tmp-failure");\n'
        'if (success !== 1 || failure !== 7) process.exit(9);\n'
        'console.log("cleanup seam: success=>1 failure=>7");\n'
    )
    run = _run([node, "--input-type=module", "-e", source], cwd=ROOT,
               env=_scratch_env(tmp_path), timeout=15)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "success=>1 failure=>7" in run.stdout


def test_refresh_safety_author_classifier_covers_bot_human_and_unresolved_cases():
    module = importlib.util.spec_from_file_location("release_candidates", ROOT / "scripts/release_candidates.py")
    assert module and module.loader
    candidates = importlib.util.module_from_spec(module)
    module.loader.exec_module(candidates)
    classify = getattr(candidates, "refresh_commit_problems", None)
    assert callable(classify), "refresh-safety author classifier must be reusable and testable"
    bot = {
        "sha": "a" * 40,
        "author": {"id": 367012912, "login": "zaxbysauce-zmem-release[bot]", "type": "Bot"},
        "committer": {"id": 19864447, "login": "web-flow"},
        "commit": {"verification": {"verified": True}},
    }
    other_bot = dict(bot, author={"id": 9, "login": "dependabot[bot]", "type": "Bot"})
    unsigned = dict(bot, commit={"verification": {"verified": False}})
    human = {"sha": "b" * 40, "author": {"id": 9, "login": "maintainer", "type": "User"}}
    empty = {"sha": "c" * 40, "author": {"id": 9, "login": "", "type": "User"}}
    unresolved = {"sha": "d" * 40, "author": None}
    assert classify([bot], 367012912) == []
    assert classify([], 367012912) == []
    assert classify([human], 367012912)
    assert classify([bot, human], 367012912)
    assert classify([other_bot], 367012912)
    assert classify([unsigned], 367012912)
    assert classify([empty], 367012912)
    assert classify([unresolved], 367012912)


def test_real_canary_success_and_seed_failure_are_bounded_and_residue_free(tmp_path):
    node = shutil.which("node")
    runtime = ROOT / "deepseek-plugin" / "node_modules"
    if not node or not runtime.is_dir():
        pytest.skip("pinned DeepSeek node_modules runtime is absent")
    temp = tmp_path / "real-canary-tmp"
    temp.mkdir()
    env = _scratch_env(tmp_path)
    env.update({"TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp),
                "ZMEM_EMBED_PROFILE": "managed"})
    report_path = tmp_path / "canary-report.json"
    run = _run([node, str(ROOT / "deepseek-plugin/canary.mjs"), "--out", str(report_path)],
               cwd=ROOT, env=env, timeout=240)
    assert run.returncode == 0, (run.stdout + run.stderr)[-4000:]
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert len(report["lanes"]) == 8
    assert all(lane["status"] == "pass" for lane in report["lanes"].values())
    head = _run(["git", "rev-parse", "HEAD"], cwd=ROOT, env=env, timeout=15).stdout.strip()
    assert report["git_sha"] == head and len(head) == 40
    assert not list(temp.glob("zmem-ds-canary-*"))

    failed_env = dict(env, PYTHON=str(tmp_path / "missing-python.exe"))
    failed = _run([node, str(ROOT / "deepseek-plugin/canary.mjs"), "--out",
                   str(tmp_path / "failed-report.json")], cwd=ROOT,
                  env=failed_env, timeout=45)
    assert failed.returncode == 1
    assert not list(temp.glob("zmem-ds-canary-*"))


def test_release_please_refresh_guard_fails_the_job_on_refusal(tmp_path):
    """PC-8 behavioral discharge: an annotation without a nonzero exit is not
    a refusal. The actual workflow guard shell block must exit nonzero when
    the safety check refuses, and it must sit before the release-please
    action inside the same proposal job."""
    text = (ROOT / ".github/workflows/release-please.yml").read_text(encoding="utf-8")
    lines = text.splitlines()
    guard_line = next(i for i, line in enumerate(lines) if "--check-refresh-safety" in line)
    run_line = next(i for i in range(guard_line, -1, -1) if lines[i].strip() == "run: |")
    indent = len(lines[run_line]) - len(lines[run_line].lstrip())
    body = []
    for line in lines[run_line + 1:]:
        if line.strip() and (len(line) - len(line.lstrip())) <= indent:
            break
        body.append(line[indent + 2:] if len(line) >= indent + 2 else "")
    script = "\n".join(body).rstrip("\n") + "\n"
    assert "--check-refresh-safety" in script
    action_line = next(i for i, line in enumerate(lines)
                       if "googleapis/release-please-action@" in line)
    assert run_line < action_line, "the refresh guard must run before the release-please action"
    bash = _bash()
    if not bash:
        pytest.skip("bash is unavailable on this host")
    harness = tmp_path / "refresh-guard.sh"
    harness.write_text(script, encoding="utf-8")
    env = _scratch_env(tmp_path)
    env.pop("ZMEM_RELEASE_APP_BOT_ID", None)
    run = _run([bash, str(harness)], cwd=ROOT, env=env, timeout=60)
    combined = (run.stdout or "") + (run.stderr or "")
    assert run.returncode != 0, (
        "the refresh guard let the job continue after the safety check refused; "
        "an error annotation without a nonzero exit is not a refusal\n" + combined)
    assert "::error::" in combined and "ZMEM_RELEASE_PREP_PAUSED" in combined


def test_committed_state_evidence_rejects_empty_support_report(tmp_path, monkeypatch):
    """R2: an empty support-report object must not skip the version check in
    the committed-state evidence regime."""
    spec = importlib.util.spec_from_file_location(
        "release_candidates_empty_support", ROOT / "scripts/release_candidates.py")
    assert spec and spec.loader
    candidates = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(candidates)
    repo = tmp_path / "committed-repo"
    evidence = repo / "docs" / "host-gate-evidence" / "deepseek"
    evidence.mkdir(parents=True)
    env = _scratch_env(tmp_path)
    commit_env = dict(env, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                      GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    init = _run(["git", "init", "-q", str(repo)], cwd=tmp_path, env=env, timeout=30)
    assert init.returncode == 0, init.stderr
    (evidence / "support-report.json").write_text("{}\n", encoding="utf-8")
    (evidence / "canary-report.json").write_text(
        json.dumps({"zmem_version": "9.9.9", "git_sha": "0" * 40}), encoding="utf-8")
    for argv in (["git", "add", "."], ["git", "commit", "-q", "-m", "seed"]):
        step = _run(argv, cwd=repo, env=commit_env, timeout=30)
        assert step.returncode == 0, step.stderr
    head = _run(["git", "rev-parse", "HEAD"], cwd=repo, env=env, timeout=15).stdout.strip()
    (evidence / "canary-report.json").write_text(
        json.dumps({"zmem_version": "9.9.9", "git_sha": head}), encoding="utf-8")
    for argv in (["git", "add", "."], ["git", "commit", "-q", "-m", "canary"]):
        step = _run(argv, cwd=repo, env=commit_env, timeout=30)
        assert step.returncode == 0, step.stderr
    monkeypatch.chdir(repo)
    problems = candidates.evidence_problems("9.9.9", "HEAD", repo_root=repo, working_tree=False)
    assert any("support report" in problem for problem in problems), problems


def test_refresh_safety_refuses_a_full_commits_page_and_accepts_a_short_bot_page(monkeypatch):
    """R1 (fresh reviewer, round 6): a 100-entry commits page may be truncated.
    The guard must fail closed on a full page instead of examining only page 1."""
    spec = importlib.util.spec_from_file_location(
        "release_candidates_full_page", ROOT / "scripts" / "release_candidates.py")
    assert spec and spec.loader
    candidates = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(candidates)
    bot = {"sha": "a" * 40,
           "author": {"id": 367012912, "login": "zaxbysauce-zmem-release[bot]", "type": "Bot"},
           "committer": {"id": 19864447, "login": "web-flow"},
           "commit": {"verification": {"verified": True}}}

    class FakeClient:
        def __init__(self, repo, token):
            self.repo = repo

        def request(self, path):
            if "/pulls?" in path:
                assert "base=main&head=zaxbysauce%3Arelease-please--branches--main" in path
                return [
                    {"number": 8, "head": {"ref": "release-please--branches--main",
                                           "repo": {"full_name": "another-owner/zmem"}},
                     "base": {"ref": "main"}},
                    {"number": 7, "head": {"ref": "release-please--branches--main",
                                           "repo": {"full_name": self.repo}},
                     "base": {"ref": "main"}, "user": {"id": 367012912}},
                ]
            if "/commits" in path:
                assert "/pulls/7/commits" in path
                return [dict(bot) for _ in range(FakeClient.page)]
            raise AssertionError(path)

    monkeypatch.setattr(candidates, "GitHubClient", FakeClient)
    monkeypatch.setenv("ZMEM_RELEASE_APP_BOT_ID", "367012912")
    monkeypatch.setenv("GITHUB_REPOSITORY", "zaxbysauce/zmem")
    monkeypatch.setenv("GH_TOKEN", "test-token")

    FakeClient.page = 100
    with pytest.raises(candidates.ReleaseError):
        candidates.check_refresh_safety("release-please--branches--main")
    FakeClient.page = 2
    assert candidates.check_refresh_safety("release-please--branches--main") == 0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", *sys.argv[1:]]))


def test_five_lane_byte_parity_is_reported(tmp_path, monkeypatch):
    """A stale generated fixture is a finding, and the check never writes the repo."""
    from scripts import release_prep

    root = tmp_path
    fixture = root / release_prep.FIVE_LANES_FIXTURE
    log = root / release_prep.FIVE_LANES_LOG
    fixture.parent.mkdir(parents=True)
    fixture.write_text("expected\n", encoding="utf-8")
    log.write_text("log\n", encoding="utf-8")
    fake = root / "fake_gen.py"
    fake.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "a = sys.argv\n"
        "Path(a[a.index('--expected') + 1]).write_text('different\\n')\n"
        "Path(a[a.index('--log') + 1]).write_text('log\\n')\n",
        encoding="utf-8")
    monkeypatch.setattr(release_prep, "FIVE_LANES_GENERATOR", Path("fake_gen.py"))

    problems = release_prep.five_lane_problems(root)
    assert any("five-lanes.expected.json is stale" in p for p in problems)
    assert fixture.read_text(encoding="utf-8") == "expected\n"


def test_evidence_report_forwards_the_pr_base(tmp_path, monkeypatch):
    """--pr-base reaches the publisher's canary-ancestry check."""
    from scripts import release_prep

    seen = {}

    class _FakeCandidates:
        @staticmethod
        def evidence_problems(version, head="HEAD", *, ancestor_of=None,
                              repo_root=None, working_tree=False):
            seen["ancestor_of"] = ancestor_of
            return []

    (tmp_path / "release-manifest.json").write_text(
        '{"version": "1.2.3"}', encoding="utf-8")
    monkeypatch.setattr(release_prep, "_load_candidates", lambda: _FakeCandidates)
    monkeypatch.setattr(release_prep, "five_lane_problems", lambda root: [])

    assert release_prep.evidence_report(tmp_path, "abc123") == []
    assert seen["ancestor_of"] == "abc123"
