import hashlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.release_candidates import pending_candidates
from scripts.release_publish import GitHubClient, ReleaseError


class PublishedBatchTests(unittest.TestCase):
    def setUp(self):
        self.client = GitHubClient("owner/repo", "token")
        self.commits = ["a" * 40, "b" * 40, "c" * 40]
        self.candidates = list(zip(self.commits, ["1.0.0", "1.1.0", "1.2.0"]))
        self.data = b'{"version":"1.0.0"}\n'
        self.digest = "sha256:" + hashlib.sha256(self.data).hexdigest()

    def release(self, tag):
        return {"tag_name": tag, "draft": False, "assets": [
            {"name": "release-manifest.json", "state": "uploaded", "digest": self.digest}
        ]}

    def snapshot(self):
        releases = {f"v{version}": self.release(f"v{version}") for _, version in self.candidates}
        refs = {f"v{version}": {"type": "commit", "sha": commit} for commit, version in self.candidates}
        return releases, refs, set()

    def pending(self, snapshot):
        with patch.object(self.client, "published_snapshot", return_value=snapshot), \
             patch("scripts.release_candidates.git", return_value=str(len(self.data))), \
             patch("scripts.release_candidates.subprocess.check_output", return_value=self.data):
            return pending_candidates(self.client, self.candidates)

    def test_missing_intermediate_is_not_hidden_by_later_release(self):
        snapshot = self.snapshot()
        del snapshot[0]["v1.1.0"]
        self.assertEqual(self.pending(snapshot), [self.candidates[1]])

    def test_uncertain_evidence_is_never_skipped(self):
        for mutate in (
            lambda s: s[1]["v1.0.0"].update(type="tag"),
            lambda s: s[1]["v1.0.0"].update(sha="f" * 40),
            lambda s: s[0]["v1.0.0"].update(draft=True),
            lambda s: s[0]["v1.0.0"]["assets"][0].update(digest="sha256:bad"),
            lambda s: s[0]["v1.0.0"]["assets"][0].update(digest="sha256:" + "0" * 64),
            lambda s: s[0]["v1.0.0"]["assets"].append(s[0]["v1.0.0"]["assets"][0]),
            lambda s: s[2].add("v1.0.0"),
        ):
            with self.subTest(mutate=mutate):
                snapshot = self.snapshot()
                mutate(snapshot)
                self.assertEqual(self.pending(snapshot), [self.candidates[0]])

    def test_snapshot_failure_falls_back_for_all(self):
        with patch.object(self.client, "published_snapshot", side_effect=ReleaseError("unavailable")):
            self.assertEqual(pending_candidates(self.client, self.candidates), self.candidates)

    def test_snapshot_fetches_pages_and_exact_refs(self):
        pages = [[self.release(f"v{i}.0.0") for i in range(100)], [self.release("v100.0.0")]]
        refs = [{"ref": "refs/tags/v100.0.0", "object": {"type": "commit", "sha": self.commits[0]}}]
        with patch.object(self.client, "request", side_effect=[*pages, refs]) as request:
            snapshot = self.client.published_snapshot()
        self.assertEqual(request.call_count, 3)
        self.assertEqual(self.client.published_manifest_digest(snapshot, "v100.0.0", self.commits[0]), self.digest)
        self.assertIsNone(self.client.published_manifest_digest(snapshot, "v100.0", self.commits[0]))


if __name__ == "__main__":
    unittest.main()
