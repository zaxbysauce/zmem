"""Static contract checks for the PR-only Release Please proposal flow."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.check_release_please_pr import (
    JSON_VERSION_PATHS,
    YAML_VERSION_PATHS,
    _json_version_values,
    _release_app_authorized,
    _yaml_version,
)
from scripts import check_release_please_pr
from scripts.release_gate import discover_manifests


class ReleasePleaseConfigTests(unittest.TestCase):
    def test_proposal_workflow_is_reusable_and_cannot_publish_releases(self):
        workflow = (ROOT / ".github/workflows/release-please.yml").read_text(encoding="utf-8")
        self.assertRegex(workflow, r"(?m)^  workflow_call:")
        self.assertNotRegex(workflow, r"(?m)^  (push|workflow_dispatch|release):")
        self.assertIn("skip-github-release: true", workflow)
        self.assertRegex(
            workflow,
            r"googleapis/release-please-action@[0-9a-f]{40} # v4\.",
        )
        self.assertRegex(
            workflow,
            r"actions/create-github-app-token@[0-9a-f]{40} # v3\.",
        )

    def test_proposal_pause_is_exact_and_app_setup_fails_closed(self):
        workflow = (ROOT / ".github/workflows/release-please.yml").read_text(encoding="utf-8")
        self.assertIn("if: vars.ZMEM_RELEASE_PREP_PAUSED != 'true'", workflow)
        self.assertIn("|| vars.ZMEM_RELEASE_APP_BOT_ID != ''", workflow)
        self.assertIn('[[ -z "$APP_CLIENT_ID"', workflow)
        self.assertIn('! "$APP_BOT_ID" =~ ^[0-9]+$', workflow)
        self.assertIn('-z "$APP_PRIVATE_KEY"', workflow)
        self.assertNotIn('APP_CLIENT_ID" =~', workflow)
        for name in (
            "ZMEM_RELEASE_APP_CLIENT_ID",
            "ZMEM_RELEASE_APP_BOT_ID",
            "RELEASE_APP_PRIVATE_KEY",
        ):
            self.assertIn(name, workflow)
        self.assertIn("exit 1", workflow)

    def test_yaml_version_requires_one_top_level_key_and_accepts_quoted_key(self):
        self.assertEqual(_yaml_version('"version": "1.2.3"\nname: plugin\n'), "1.2.3")
        self.assertEqual(_yaml_version("'version': '1.2.3'\n"), "1.2.3")
        self.assertEqual(_yaml_version("version: 1.2.3#suffix\n"), "1.2.3#suffix")
        self.assertEqual(_yaml_version("version: 1.2.3 # note\n"), "1.2.3")
        for text in (
            "name: plugin\n",
            "version: # empty\n",
            "version: 1.2.3\nversion: 1.2.4\n",
            'version: 1.2.3\n"version": 1.2.4\n',
            '"version: 1.2.3\n',
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                _yaml_version(text)

    def test_manifest_config_tracks_the_single_root_package(self):
        config = json.loads((ROOT / "release-please-config.json").read_text(encoding="utf-8"))
        manifest = json.loads((ROOT / ".release-please-manifest.json").read_text(encoding="utf-8"))
        bundle = json.loads((ROOT / "release-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(set(config["packages"]), {"."})
        self.assertEqual(config["packages"]["."]["release-type"], "simple")
        self.assertEqual(manifest, {".": bundle["version"]})

    def test_updaters_cover_all_version_surfaces_and_fields(self):
        config = json.loads((ROOT / "release-please-config.json").read_text(encoding="utf-8"))
        manifest = json.loads((ROOT / ".release-please-manifest.json").read_text(encoding="utf-8"))
        entries = config["packages"]["."]["extra-files"]
        actual = {(item["type"], item["path"], item["jsonpath"]) for item in entries}
        extras = {"release-manifest.json"}
        for package in ("deepseek-plugin", "opencode-plugin"):
            extras.update((f"{package}/package.json", f"{package}/package-lock.json"))
        self.assertEqual(
            {path for _, path, _ in actual},
            set(discover_manifests(ROOT)) | extras,
        )

        fragments = {"plugins": ".plugins", 0: "[0]", "version": ".version",
                     "packages": ".packages", "": "['']"}
        expected = {
            ("json", path, "$" + "".join(fragments[key] for key in field))
            for path, fields in JSON_VERSION_PATHS.items()
            for field in fields
        } | {("yaml", path, "$.version") for path in YAML_VERSION_PATHS}
        self.assertEqual(actual, expected)
        self.assertEqual(len(entries), len(actual))

        for path, fields in JSON_VERSION_PATHS.items():
            with self.subTest(path=path):
                versions = _json_version_values((ROOT / path).read_text(encoding="utf-8"), fields)
                self.assertEqual(versions, (manifest["."],) * len(fields))
        for path in YAML_VERSION_PATHS:
            with self.subTest(path=path):
                self.assertEqual(_yaml_version((ROOT / path).read_text(encoding="utf-8")), manifest["."])

    def test_windows_pr_guards_without_configured_release_app(self):
        # Avoid Windows' WSL launcher, which can also be named bash.exe.
        search_path = None
        if os.name == "nt":
            search_path = str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git/bin")
        bash = shutil.which("bash", path=search_path)
        if not bash:
            self.skipTest("bash unavailable")
        script = (ROOT / "scripts/ci/windows-container/run-model-absent.sh").read_text(encoding="utf-8")
        # Run both real guards against HEAD without the container's network fetches.
        start = script.index("pending_label=")
        end = script.index("\n", script.index('--labels-json "$PR_LABELS_JSON"', start))
        env = dict(os.environ, PR_AUTHOR_ID="123", PR_LABELS_JSON='["autorelease: pending"]')
        env.pop("RELEASE_APP_BOT_ID", None)
        result = subprocess.run(
            [bash, "-euo", "pipefail", "-c", "BASE=HEAD\n" + script[start:end]],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[work-pr-guard] no version reservation", result.stdout)
        self.assertIn("[release-pr-guard] OK", result.stdout)

    def test_only_the_exact_pending_label_and_app_author_authorize_managed_versions(self):
        self.assertTrue(_release_app_authorized("12345", "12345", ["autorelease: pending"]))
        self.assertFalse(_release_app_authorized("12345", "12345", ["release"]))
        self.assertFalse(_release_app_authorized("12345", "12345", ["autorelease: pending extra"]))
        self.assertFalse(_release_app_authorized("12345", "67890", ["autorelease: pending"]))
        self.assertFalse(_release_app_authorized("12345", "", ["autorelease: pending"]))

    def test_check_reserves_stable_and_prerelease_changelog_headings(self):
        before = "## [Unreleased]\n\n## [1.2.2] - 2026-11-01\n"
        changed = SimpleNamespace(returncode=0, stdout="CHANGELOG.md\n")
        merge_base = SimpleNamespace(returncode=0, stdout="abcd\n")
        old = SimpleNamespace(returncode=0, stdout=before)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            changelog = root / "CHANGELOG.md"
            with patch.object(check_release_please_pr, "ROOT", root):
                for heading in ("[1.2.3]", "1.2.3", "[1.2.3-rc.1]", "1.2.3-rc.1"):
                    changelog.write_text(f"## {heading}\n" + before, encoding="utf-8")
                    for labels, expected in ((["release"], 1), (["autorelease: pending"], 0)):
                        with self.subTest(heading=heading, labels=labels), patch.object(
                            check_release_please_pr, "_git", side_effect=[merge_base, changed, old]
                        ):
                            self.assertEqual(
                                check_release_please_pr.check("base", "123", "123", labels), expected
                            )
                changelog.write_text(before.replace("[1.2.2]", "1.2.2"), encoding="utf-8")
                with patch.object(
                    check_release_please_pr, "_git", side_effect=[merge_base, changed, old]
                ):
                    self.assertEqual(check_release_please_pr.check("base", "123", "123", []), 0)
                changelog.unlink()
                with patch.object(
                    check_release_please_pr, "_git", side_effect=[merge_base, changed, old]
                ):
                    self.assertEqual(check_release_please_pr.check("base", "123", "123", []), 2)

    def test_only_first_manifest_at_the_existing_version_bootstraps(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / check_release_please_pr.MANAGED_MANIFEST
            manifest.write_text('{".":"1.2.3"}', encoding="utf-8")
            absent = SimpleNamespace(returncode=0, stdout="")
            present = SimpleNamespace(returncode=0, stdout=manifest.name)
            release = SimpleNamespace(returncode=0, stdout='{"version":"1.2.3"}')
            with patch.object(check_release_please_pr, "ROOT", root), patch.object(
                check_release_please_pr, "_git", side_effect=[absent, release, present, absent, release]
            ):
                self.assertTrue(check_release_please_pr._is_unchanged_bootstrap("base"))
                self.assertFalse(check_release_please_pr._is_unchanged_bootstrap("base"))
                manifest.write_text('{".":"1.2.4"}', encoding="utf-8")
                self.assertFalse(check_release_please_pr._is_unchanged_bootstrap("base"))

    def test_nested_package_lock_root_version_is_part_of_the_guard(self):
        before = {
            "version": "1.2.3",
            "packages": {"": {"name": "example", "version": "1.2.3"}},
        }
        after = json.loads(json.dumps(before))
        after["packages"][""]["version"] = "1.2.4"
        fields = JSON_VERSION_PATHS["deepseek-plugin/package-lock.json"]
        self.assertNotEqual(
            _json_version_values(json.dumps(before), fields),
            _json_version_values(json.dumps(after), fields),
        )

    def test_ci_reads_current_labels_and_runs_static_release_guard(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertRegex(workflow, r"(?m)^    types: \[[^\n]*\blabeled\b")
        self.assertIn("PR_LABELS_JSON: ${{ toJSON(github.event.pull_request.labels.*.name) }}", workflow)
        self.assertIn("python scripts/check_release_please_pr.py", workflow)
        self.assertIn("if: github.event_name == 'pull_request'", workflow)

    def test_publisher_keeps_fixture_and_dsh_evidence_gates_before_publish(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        required = (
            "python -m scripts.release_candidates --verify-evidence",
            "python tests/test_decision_log.py DecisionLogAttributionTest.test_five_lane_fixture",
            "python tests/test_deepseek_evidence_version_parity.py",
            "python -m scripts.release_publish --tag",
        )
        publish = workflow.index(required[-1])
        for command in required[:-1]:
            self.assertLess(workflow.index(command), publish)

    def test_candidate_reader_uses_a_separate_descriptor(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("while read -r -u 3 target version; do", workflow)
        self.assertIn('done 3< "$scratch/pending"', workflow)

    def test_candidate_gate_has_no_publisher_token_in_its_step_environment(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        gate = workflow.split("- name: Verify candidate bytes without publisher credentials", 1)[1]
        verify, publish = gate.split("- name: Reconcile verified tags and releases", 1)
        reconcile = publish.split("\n  propose:", 1)[0]
        self.assertNotRegex(verify, r"""(?i)\b(?:GH_TOKEN|GITHUB_TOKEN|secrets)\b|github\s*(?:\.\s*token\b|\[\s*['"]token)""")
        self.assertIn("GH_TOKEN: ${{ github.token }}", reconcile)

    def test_proposal_waits_for_successful_publication(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        proposal = workflow.split("\n  propose:", 1)[1]
        self.assertIn("needs: release", proposal)
        self.assertIn("needs.release.result == 'success'", proposal)


if __name__ == "__main__":
    unittest.main()
