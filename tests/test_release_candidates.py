"""Exercise release selection against a real first-parent Git history."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import release_candidates
from scripts.release_publish import ReleaseError


class ReleaseCandidatesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.git_env = {
            key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG")
        }
        self.git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.git("init")
        self.git("config", "user.name", "release test")
        self.git("config", "user.email", "release@example.invalid")
        self.commit(release_candidates.BOOTSTRAP_VERSION)
        self.git("branch", "-M", "main")
        repo_patch = patch.object(release_candidates, "git", self.git)
        self.addCleanup(repo_patch.stop)
        repo_patch.start()
        # Synthetic histories do not contain retired production commits.
        retired_patch = patch.object(release_candidates, "RETIRED_CANDIDATES", ())
        self.addCleanup(retired_patch.stop)
        retired_patch.start()

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.repo, env=self.git_env, encoding="utf-8", timeout=10
        ).strip()

    def commit(self, version, *, managed=True):
        if managed:
            (self.repo / release_candidates.MANAGED_MANIFEST).write_text(
                json.dumps({".": version}), encoding="utf-8"
            )
        (self.repo / "release-manifest.json").write_text(
            json.dumps({"version": version}), encoding="utf-8"
        )
        self.git("add", ".")
        self.git("commit", "--allow-empty", "-m", version)
        return self.git("rev-parse", "HEAD")

    def test_bootstrap_and_work_merges_never_create_release_candidates(self):
        self.commit(release_candidates.BOOTSTRAP_VERSION)
        self.assertEqual(release_candidates.candidates(), [])

    def test_batched_runs_reconcile_releases_oldest_first_from_squash_commits(self):
        first = self.commit("0.166.0")
        self.commit("0.166.0")
        second = self.commit("0.167.0")
        self.commit("0.167.0")
        self.assertEqual(
            release_candidates.candidates(),
            [(first, "0.166.0"), (second, "0.167.0")],
        )

    def test_release_candidate_is_the_actual_first_parent_merge_commit(self):
        self.git("checkout", "-b", "release-pr")
        self.commit("0.166.0")
        self.git("checkout", "main")
        self.git("merge", "--no-ff", "release-pr", "-m", "Merge release PR")
        merge_commit = self.git("rev-parse", "HEAD")

        self.assertEqual(release_candidates.candidates(), [(merge_commit, "0.166.0")])

    def test_unmanaged_bump_fails_closed(self):
        self.commit("0.166.0", managed=False)
        with self.assertRaisesRegex(ReleaseError, "differs"):
            release_candidates.candidates()

    def test_retirement_only_skips_an_exact_first_parent_candidate(self):
        first = self.commit("0.166.0")
        second = self.commit("0.167.0")
        releases = release_candidates.candidates()
        with patch.object(release_candidates, "RETIRED_CANDIDATES", ((first, "0.166.0"),)):
            self.assertEqual(release_candidates.active_candidates(releases), [(second, "0.167.0")])
        with patch.object(release_candidates, "RETIRED_CANDIDATES", ((first, "0.167.0"),)):
            with self.assertRaisesRegex(ReleaseError, "unique first-parent"):
                release_candidates.active_candidates(releases)

    def test_main_refuses_untrusted_pending_candidate_without_printing_a_batch(self):
        first = self.commit("0.166.0")
        second = self.commit("0.167.0")
        with (
            patch.object(sys, "argv", ["release_candidates"]),
            patch.dict(os.environ, {
                "RELEASE_APP_BOT_ID": "123",
                "GITHUB_REPOSITORY": "owner/repo",
                "GH_TOKEN": "unused-test-token",
            }),
            patch.object(release_candidates, "pending_candidates", side_effect=lambda client, releases: releases),
            patch.object(release_candidates, "verify_origin", side_effect=[None, ReleaseError("untrusted")]) as verify,
            patch("sys.stdout") as stdout,
        ):
            self.assertEqual(release_candidates.main(), 1)
            self.assertEqual([entry.args[-1] for entry in verify.call_args_list], [first, second])
            stdout.write.assert_not_called()

    def test_pr_evidence_rejects_commit_that_would_disappear_in_squash(self):
        main = self.git("rev-parse", "HEAD")
        self.git("checkout", "-b", "future-release")
        branch_commit = self.commit("0.166.0")
        self.write_evidence("0.166.0", branch_commit)
        self.commit("0.166.0")
        self.git("checkout", "main")
        self.git("merge", "--no-ff", "future-release", "-m", "Synthetic CI merge")
        release_candidates.verify_evidence("0.166.0")
        with patch.object(sys, "argv", ["release_candidates", "--verify-pr-evidence", main]):
            self.assertEqual(release_candidates.main(), 1)

        self.write_evidence("0.166.0", main)
        self.commit("0.166.0")
        with patch.object(sys, "argv", ["release_candidates", "--verify-pr-evidence", main]):
            self.assertEqual(release_candidates.main(), 0)

    def test_version_rollback_fails_closed(self):
        self.commit("0.166.0")
        self.commit(release_candidates.BOOTSTRAP_VERSION)
        with self.assertRaisesRegex(ReleaseError, "backwards"):
            release_candidates.candidates()

    def test_candidate_must_be_the_exact_merge_of_the_release_app_pr(self):
        commit = self.commit("0.166.0")
        pr = {
            "merge_commit_sha": commit,
            "merged_at": "2026-12-03T00:00:00Z",
            "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
            "user": {"id": 1234},
        }
        client = Mock()
        client.pull_requests_for_commit.return_value = [
            {**pr, "merge_commit_sha": "a" * 40},
            pr,
        ]
        release_candidates.verify_origin(client, "owner/repo", 1234, commit)
        self.assertEqual(client.pull_requests_for_commit.call_args, call(commit))
        with self.assertRaisesRegex(ReleaseError, "release App"):
            release_candidates.verify_origin(client, "owner/repo", 5678, commit)

    def write_evidence(self, version, canary_sha):
        evidence = self.repo / "docs" / "host-gate-evidence" / "deepseek"
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / "canary-report.json").write_text(
            json.dumps({"zmem_version": version, "git_sha": canary_sha}),
            encoding="utf-8",
        )
        (evidence / "support-report.json").write_text(
            json.dumps({"zmem_version": version}), encoding="utf-8"
        )

    def test_release_evidence_requires_version_parity_and_ancestry(self):
        main = self.git("rev-parse", "HEAD")
        self.git("checkout", "-b", "squashed-away")
        discarded = self.commit("0.166.0")
        self.git("checkout", "main")
        self.write_evidence("0.166.0", discarded[:12])
        head = self.commit("0.166.0")
        with self.assertRaisesRegex(ReleaseError, "not an ancestor"):
            release_candidates.verify_evidence("0.166.0", head)
        self.write_evidence("0.166.0", main[:12])
        head = self.commit("0.166.0")
        release_candidates.verify_evidence("0.166.0", head)
        with self.assertRaisesRegex(ReleaseError, "must be regenerated"):
            release_candidates.verify_evidence("0.167.0", head)


if __name__ == "__main__":
    unittest.main()
