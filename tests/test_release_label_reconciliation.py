"""Release proposal label reconciliation requires exact published evidence."""

import io
import os
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import release_candidates as candidates
from scripts.release_publish import GitHubClient, ReleaseError


COMMIT = "a" * 40
LABEL = "autorelease: pending"
REPO = "owner/repo"


class FakeClient:
    def __init__(self):
        self.pr = {
            "number": 9, "state": "closed", "merged_at": "2026-12-01T00:00:00Z",
            "merge_commit_sha": COMMIT, "user": {"id": 77},
            "base": {"ref": "main", "repo": {"full_name": REPO}},
            "labels": [{"name": LABEL}, {"name": "other"}],
        }
        self.published = True
        self.graph_pages = [{"nodes": [{"number": 9}],
                             "pageInfo": {"hasNextPage": False, "endCursor": None}}]
        self.associations = [self.pr]
        self.writes = []
        self.manifest = None

    def pull_requests_for_commit(self, sha):
        assert sha == COMMIT
        return self.associations

    def is_published(self, tag, commit, asset):
        assert tag == "v0.166.0" and commit == COMMIT
        assert asset.name == "release-manifest.json"
        self.manifest = asset.read_bytes()
        return self.published

    def request(self, path, method="GET", payload=None, **kwargs):
        if path == "/graphql":
            assert method == "POST" and not kwargs
            assert payload["query"] == candidates._PENDING_RELEASE_PRS
            assert payload["variables"]["owner"] == "owner"
            assert payload["variables"]["repo"] == "repo"
            after = payload["variables"]["after"]
            index = 0 if after is None else int(after)
            return {"data": {"repository": {"pullRequests": self.graph_pages[index]}}}
        if path == f"/repos/{REPO}/pulls/9":
            return self.pr
        if path == f"/repos/{REPO}/issues/9/labels/autorelease%3A%20pending":
            assert method == "DELETE" and kwargs == {"missing_ok": True}
            self.writes.append(path)
            self.pr["labels"] = [x for x in self.pr["labels"] if x["name"] != LABEL]
            return None
        raise AssertionError((path, method))


class ReleaseLabelReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.patchers = [
            patch.object(candidates, "candidates", return_value=[(COMMIT, "0.166.0")]),
            patch.object(candidates, "RETIRED_CANDIDATES", ()),
            patch.object(candidates, "git", return_value="17"),
            patch.object(candidates.subprocess, "check_output", return_value=b"committed manifest"),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)

    def run_reconcile(self):
        return candidates.reconcile_published_labels(self.client, REPO, 77)

    def test_invalid_bot_id_names_runtime_and_actions_variables(self):
        for args in (["release_candidates"], ["release_candidates", "--reconcile-labels", COMMIT]):
            stderr = io.StringIO()
            with self.subTest(args=args), patch.object(sys, "argv", args), \
                 patch.dict(os.environ, {"RELEASE_APP_BOT_ID": "invalid"}), \
                 patch.object(candidates, "git", return_value=COMMIT), \
                 patch.object(candidates, "GitHubClient") as client, redirect_stderr(stderr):
                self.assertEqual(candidates.main(), 1)
                client.assert_not_called()
            self.assertIn("set RELEASE_APP_BOT_ID", stderr.getvalue())
            self.assertIn("ZMEM_RELEASE_APP_BOT_ID in GitHub Actions", stderr.getvalue())

    def test_verified_published_candidate_is_cleared_once(self):
        self.assertEqual(self.run_reconcile(), 1)
        self.assertEqual(self.client.manifest, b"committed manifest")
        self.assertEqual(len(self.client.writes), 1)
        self.assertEqual(self.run_reconcile(), 0)
        self.assertEqual(len(self.client.writes), 1)
        self.assertEqual(self.client.pr["labels"], [{"name": "other"}])

    def test_missing_association_does_not_modify_any_labels(self):
        self.client.associations = []
        self.client.graph_pages[0]["nodes"] = []
        self.assertEqual(self.run_reconcile(), 0)
        self.assertEqual(self.client.writes, [])

    def test_real_published_check_refuses_wrong_tag_and_asset(self):
        real = GitHubClient(REPO, "test-token")
        with patch.object(real, "resolve_tag", return_value="b" * 40):
            with self.assertRaisesRegex(ReleaseError, "does not resolve"):
                real.is_published("v0.166.0", COMMIT, "unused")
        with patch.object(real, "resolve_tag", return_value=COMMIT), \
             patch.object(real, "get_published_release", return_value=None):
            self.assertFalse(real.is_published("v0.166.0", COMMIT, "unused"))
        with patch.object(real, "resolve_tag", return_value=COMMIT), \
             patch.object(real, "get_published_release", return_value={
                 "assets": [{"name": "release-manifest.json", "state": "uploaded",
                             "digest": "sha256:" + "0" * 64}]}), \
             patch("scripts.release_publish._asset_digest", return_value="sha256:" + "1" * 64):
            with self.assertRaisesRegex(ReleaseError, "digest differs"):
                real.is_published("v0.166.0", COMMIT, "release-manifest.json")

    def test_unpublished_or_untrusted_pr_is_never_modified(self):
        for mutate in (
            lambda c: setattr(c, "published", False),
            lambda c: c.pr.update(merged_at=None),
            lambda c: c.pr.update(user={"id": 78}),
            lambda c: c.pr.update(merge_commit_sha="b" * 40),
            lambda c: c.pr["base"].update(ref="other"),
            lambda c: c.pr["base"]["repo"].update(full_name="owner/other"),
        ):
            with self.subTest(mutate=mutate):
                self.client = FakeClient()
                mutate(self.client)
                self.assertEqual(self.run_reconcile(), 0)
                self.assertEqual(self.client.writes, [])

    def test_ambiguous_origin_and_publication_errors_fail_without_write(self):
        self.client.associations = [self.client.pr, dict(self.client.pr)]
        with self.assertRaises(ReleaseError):
            self.run_reconcile()
        self.assertEqual(self.client.writes, [])
        self.client = FakeClient()
        with patch.object(self.client, "is_published", side_effect=ReleaseError("digest mismatch")):
            with self.assertRaises(ReleaseError):
                self.run_reconcile()
        self.assertEqual(self.client.writes, [])

    def test_more_than_500_historical_releases_are_supported(self):
        history = [(f"{i:040x}", "0.166.0") for i in range(501)]
        history.append((COMMIT, "0.166.0"))
        with patch.object(candidates, "candidates", return_value=history):
            self.assertEqual(self.run_reconcile(), 1)
        self.assertEqual(len(self.client.writes), 1)

    def test_graphql_lag_is_covered_by_newest_commit_association(self):
        self.client.graph_pages[0]["nodes"] = []
        history = [("b" * 40, "0.165.0"), (COMMIT, "0.166.0")]
        with patch.object(candidates, "candidates", return_value=history):
            self.assertEqual(self.run_reconcile(), 1)
        self.assertEqual(len(self.client.writes), 1)

    def test_graphql_pagination_and_duplicate_detection_precede_writes(self):
        self.client.graph_pages = [
            {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "1"}},
            {"nodes": [{"number": 9}], "pageInfo": {"hasNextPage": False, "endCursor": None}},
        ]
        self.assertEqual(self.run_reconcile(), 1)
        self.client = FakeClient()
        self.client.graph_pages = [
            {"nodes": [{"number": 9}], "pageInfo": {"hasNextPage": True, "endCursor": "1"}},
            {"nodes": [{"number": 9}], "pageInfo": {"hasNextPage": False, "endCursor": None}},
        ]
        with self.assertRaisesRegex(ReleaseError, "duplicate"):
            self.run_reconcile()
        self.assertEqual(self.client.writes, [])

    def test_graphql_errors_and_repeated_cursor_fail_before_writes(self):
        with patch.object(self.client, "request", return_value={"errors": [{"message": "denied"}]}):
            with self.assertRaisesRegex(ReleaseError, "Cannot query"):
                self.run_reconcile()
        self.assertEqual(self.client.writes, [])
        self.client.graph_pages = [
            {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "1"}},
            {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "1"}},
        ]
        with self.assertRaisesRegex(ReleaseError, "cursor"):
            self.run_reconcile()
        self.assertEqual(self.client.writes, [])

    def test_graphql_pending_page_limit_fails_before_any_write(self):
        self.client.graph_pages = [
            {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": str(i + 1)}}
            for i in range(20)
        ]
        with self.assertRaisesRegex(ReleaseError, "exceeds"):
            self.run_reconcile()
        self.assertEqual(self.client.writes, [])

    def test_changed_direct_pr_identity_never_changes_label(self):
        self.client.associations = [dict(self.client.pr)]
        self.client.pr["state"] = "open"
        self.assertEqual(self.run_reconcile(), 0)
        self.assertEqual(self.client.writes, [])

    def test_workflow_pins_checkout_and_reconciles_before_proposal(self):
        root = Path(__file__).resolve().parents[1]
        caller = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        proposal = (root / ".github/workflows/release-please.yml").read_text(encoding="utf-8")
        self.assertIn("verified_head: ${{ steps.checkout.outputs.commit }}", caller)
        self.assertIn("verified_sha: ${{ needs.release.outputs.verified_head }}", caller)
        self.assertIn("ref: ${{ inputs.verified_sha }}", proposal)
        self.assertIn("persist-credentials: false", proposal)
        self.assertIn("GH_TOKEN: ${{ steps.app-token.outputs.token }}", proposal)
        self.assertLess(proposal.index("--reconcile-labels"),
                        proposal.index("- name: Open or update the manifest release PR only"))

    def test_refuses_unverified_checkout_before_api_access(self):
        with patch.object(sys, "argv", ["release_candidates", "--reconcile-labels", COMMIT]), \
             patch.object(candidates, "git", return_value="b" * 40), \
             patch.object(candidates, "GitHubClient") as client:
            self.assertEqual(candidates.main(), 1)
            client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
