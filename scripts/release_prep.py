#!/usr/bin/env python3
"""Prepare release fixtures and manifest, then report remaining evidence work."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


def _load_candidates():
    # Running this file directly (`python scripts/release_prep.py`) puts
    # scripts/ -- not the repository root -- first on sys.path.  Make the
    # documented standalone invocation work without an ambient PYTHONPATH.
    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from scripts import release_candidates

    return release_candidates


FIVE_LANES_FIXTURE = (Path("tests") / "fixtures" / "decisions"
                      / "five-lanes.expected.json")


def _fixture_versions(value):
    """Every ``ver`` string in the generated five-lane fixture."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "ver" and isinstance(item, str):
                yield item
            else:
                yield from _fixture_versions(item)
    elif isinstance(value, list):
        for item in value:
            yield from _fixture_versions(item)


def five_lane_version_problems(repo_root: Path) -> list[str]:
    """Read-only parity check for the generated five-lane fixture.

    The release workflow regenerates and byte-compares this fixture, and its
    generator reads the version from release-manifest.json. A release that
    bumps the manifest but not the fixture therefore fails only at publish
    time - report it at preparation time instead.
    """
    try:
        version = json.loads(
            (repo_root / "release-manifest.json").read_text(encoding="utf-8")
        )["version"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"release-manifest.json is unavailable or invalid: {exc}"]
    try:
        data = json.loads(
            (repo_root / FIVE_LANES_FIXTURE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"the five-lane fixture is unavailable: {exc}"]
    stale = sorted({value for value in _fixture_versions(data)
                    if value != version})
    if not stale:
        return []
    return ["the five-lane fixture carries stale version(s) "
            f"{', '.join(stale)} (release-manifest.json says {version}); "
            "re-run `python tests/fixtures/decisions/generate_five_lanes.py` "
            "after refreshing the manifest and commit the fixture"]


def regenerate_five_lanes(repo_root: Path) -> None:
    # subprocess invocation of tests/fixtures/decisions/generate_five_lanes.py
    generator = repo_root / "tests" / "fixtures" / "decisions" / "generate_five_lanes.py"
    if not generator.is_file():
        raise RuntimeError(f"five-lane generator missing: {generator.relative_to(repo_root)}")
    subprocess.run(
        [sys.executable, "-X", "utf8", str(generator)],
        cwd=repo_root, check=True, timeout=120,
    )  # invokes the five-lane generator subprocess


def emit_manifest(repo_root: Path) -> None:
    script = repo_root / "scripts" / "release_gate.py"
    subprocess.run(
        [sys.executable, "-X", "utf8", str(script), "--emit-manifest", "--repo-root", str(repo_root)],
        cwd=repo_root, check=True, timeout=120,
    )


def evidence_report(repo_root: Path) -> list[str]:
    manifest_path = repo_root / "release-manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"release-manifest.json is unavailable or invalid: {exc}"]
    version = manifest.get("version") if isinstance(manifest, dict) else None
    # evidence_problems checks the canary/support zmem_version parity.
    if not isinstance(version, str):
        return ["release-manifest.json has no version"]
    candidates = _load_candidates()
    return (candidates.evidence_problems(version, "HEAD", repo_root=repo_root,
                                         working_tree=True)
            + five_lane_version_problems(repo_root))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path("."),
                        help="working tree to prepare (default: current directory)")
    parser.add_argument("--check-only", action="store_true",
                        help="only report evidence readiness without writing fixtures or manifest")
    args = parser.parse_args(argv)
    root = args.repo_root.resolve()
    if not root.is_dir():
        print(f"release prep: repository root is not a directory: {root}", file=sys.stderr)
        return 1
    if not args.check_only:
        try:
            regenerate_five_lanes(root)
            emit_manifest(root)
        except (OSError, RuntimeError, subprocess.CalledProcessError,
                subprocess.TimeoutExpired) as exc:
            print(f"release prep: preparation failed: {exc}", file=sys.stderr)
            return 1
    problems = evidence_report(root)
    if problems:
        print("release prep: evidence requires attention:", file=sys.stderr)
        for problem in problems:
            print(f"- {problem}", file=sys.stderr)
        print("", file=sys.stderr)
        print("Regeneration commands (run on the release branch, then commit):", file=sys.stderr)
        print("  1. python scripts/release_gate.py --emit-manifest --repo-root .", file=sys.stderr)
        print("  2. python tests/fixtures/decisions/generate_five_lanes.py  (after step 1)", file=sys.stderr)
        print("  3. native DeepSeek canary -> docs/host-gate-evidence/deepseek/canary-report.json", file=sys.stderr)
        print("     required fields: zmem_version=<release version>, generated_at (UTC, after the run)", file=sys.stderr)
        print("  4. regenerate docs/host-gate-evidence/deepseek/support-report.json with a", file=sys.stderr)
        print("     notes provenance segment naming v<release version> and the 40-hex tested SHA", file=sys.stderr)
    else:
        print("release prep: evidence versions and provenance are consistent")
    print("Remaining manual steps:")
    print("- Move curated notes into the generated release section and retain the remaining notes under [Unreleased].")
    print("- Run the native DeepSeek canary and regenerate the support report for this version.")
    print("- Record tested_checkout_provenance (checkout SHA, reachable base SHA, version, relationship, and run URL) when testing a separate prepared checkout.")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
