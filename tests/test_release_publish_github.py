"""Offline contract checks for the concrete GitHub release workflow client."""

import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.release_publish import GitHubAPIError, GitHubClient, ReleaseError, publish_release

REPO = "/repos/owner/repo"
TAG = "v1.2.3"
TARGET = "a" * 40
ANNOTATED = "b" * 40
REF = f"{REPO}/git/ref/tags/{TAG}"
PUBLISHED = f"{REPO}/releases/tags/{TAG}"
DRAFTS = f"{REPO}/releases?per_page=100&page=1"
ASSETS = f"{REPO}/releases/12/assets?per_page=100"
RELEASE_BY_ID = f"{REPO}/releases/12"
UPLOAD_ASSET = f"{REPO}/releases/12/assets?name=release-manifest.json"


class ReleasePublishGitHubTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.asset = Path(tmp.name) / "release-manifest.json"
        self.asset.write_bytes(b'{"version":"1.2.3"}')
        self.notes = Path(tmp.name) / "notes.md"
        self.notes.write_text("Release notes", encoding="utf-8")
        self.client = GitHubClient("owner/repo", "test-placeholder")
        self.request = Mock()
        self.client.request = self.request
        self.ref = {"object": {"type": "commit", "sha": TARGET}}
        self.published = {"id": 12, "draft": False, "tag_name": TAG}
        self.uploaded = {
            "name": self.asset.name,
            "state": "uploaded",
            "digest": "sha256:" + hashlib.sha256(self.asset.read_bytes()).hexdigest(),
        }

    def test_published_fast_path_requires_exact_tag_and_asset(self):
        self.request.side_effect = [self.ref, self.published.copy(), [self.uploaded]]
        self.assertTrue(self.client.is_published(TAG, TARGET, self.asset))
        self.assertEqual(
            self.request.call_args_list,
            [call(REF, missing_ok=True), call(PUBLISHED, missing_ok=True), call(ASSETS)],
        )

    def test_only_reads_retry_short_transient_errors(self):
        for status, headers, delay in ((503, {}, 1), (429, {"Retry-After": "3"}, 3)):
            with self.subTest(status=status), patch("scripts.release_publish.time.sleep") as sleep:
                client = GitHubClient("owner/repo", "test-placeholder")
                client.opener.open = Mock(side_effect=[
                    HTTPError("https://api.github.com" + REF, status, "retry", headers, None),
                    io.BytesIO(b"{}"),
                ])
                self.assertEqual(client.request(REF), {})
                sleep.assert_called_once_with(delay)

        for method, status, headers in (("POST", 503, {}), ("GET", 429, {"Retry-After": "60"})):
            with self.subTest(method=method), patch("scripts.release_publish.time.sleep") as sleep:
                client = GitHubClient("owner/repo", "test-placeholder")
                client.opener.open = Mock(side_effect=HTTPError(
                    "https://api.github.com" + REF, status, "fail fast", headers, None
                ))
                with self.assertRaises(GitHubAPIError):
                    client.request(REF, method)
                client.opener.open.assert_called_once()
                sleep.assert_not_called()

    def test_published_fast_path_refuses_a_different_target(self):
        self.request.return_value = {"object": {"type": "commit", "sha": ANNOTATED}}
        with self.assertRaisesRegex(ReleaseError, "does not resolve"):
            self.client.is_published(TAG, TARGET, self.asset)
        self.request.assert_called_once_with(REF, missing_ok=True)

    def test_published_fast_path_refuses_invalid_asset_state_or_digest(self):
        for changes, error in (
            ({"digest": "sha256:" + "0" * 64}, "digest differs"),
            ({"state": "starter"}, "not uploaded"),
        ):
            with self.subTest(changes=changes):
                self.request.side_effect = [
                    self.ref, self.published.copy(), [{**self.uploaded, **changes}],
                ]
                with self.assertRaisesRegex(ReleaseError, error):
                    self.client.is_published(TAG, TARGET, self.asset)

    def test_annotated_tag_is_peeled_to_commit(self):
        self.request.side_effect = [
            {"object": {"type": "tag", "sha": ANNOTATED}}, self.ref
        ]
        self.assertEqual(self.client.resolve_tag(TAG), TARGET)
        self.request.assert_called_with(f"{REPO}/git/tags/{ANNOTATED}")

    def test_new_draft_publishes_by_create_response_id_when_listing_lags(self):
        created_id = 9071
        release_by_id = f"{REPO}/releases/{created_id}"
        assets_by_id = f"{release_by_id}/assets?per_page=100"
        upload_by_id = f"{release_by_id}/assets?name={self.asset.name}"
        created = {
            "id": created_id,
            "tag_name": TAG,
            "draft": True,
            "target_commitish": "main",
            "name": "Release",
            "body": "Release notes",
        }
        assets = []
        by_id_calls = 0

        def github(path, method="GET", payload=None, **kwargs):
            nonlocal by_id_calls
            if path == REF:
                return self.ref
            # The repository listing and tag lookup lag behind the create.
            if path == PUBLISHED:
                return None
            if path == DRAFTS:
                return []
            if path == f"{REPO}/releases" and method == "POST":
                return created.copy()
            if path == release_by_id and method == "GET":
                by_id_calls += 1
                self.assertTrue(kwargs["missing_ok"])
                return None if by_id_calls == 1 else created.copy()
            if path == assets_by_id and method == "GET":
                return assets.copy()
            if path == upload_by_id and method == "POST":
                self.assertEqual(payload, self.asset.read_bytes())
                self.assertTrue(kwargs["upload"])
                assets.append(self.uploaded)
                return self.uploaded
            if path == release_by_id and method == "PATCH":
                self.assertEqual(payload, {"draft": False, "target_commitish": TARGET})
                return {**self.published, "id": created_id}
            self.fail(f"Unexpected GitHub request: {method} {path}")

        self.request.side_effect = github

        with patch("scripts.release_publish.time.sleep") as sleep:
            publish_release(self.client, TAG, TARGET, "Release", self.notes, self.asset)
        sleep.assert_called_once_with(1)

        paths = [request.args[0] for request in self.request.call_args_list]
        self.assertEqual(paths.count(DRAFTS), 1)
        self.assertEqual(paths.count(PUBLISHED), 1)
        self.assertEqual(paths.count(assets_by_id), 2)
        self.assertEqual(paths.count(upload_by_id), 1)
        self.request.assert_any_call(
            release_by_id, "PATCH", {"draft": False, "target_commitish": TARGET},
        )

    def test_invalid_create_response_refuses_before_upload(self):
        draft = {
            "id": 12, "tag_name": TAG, "draft": True,
            "target_commitish": TARGET, "name": "Release", "body": "Release notes",
        }
        for changes in ({"id": True}, {"id": 0}, {"tag_name": "v9.9.9"},
                        {"draft": False},
                        {"body": "Other notes"}):
            with self.subTest(changes=changes):
                self.client.bind_target(TARGET)
                self.request.side_effect = [self.ref, {**draft, **changes}]
                with self.assertRaisesRegex(ReleaseError, "confirm the intended release draft"):
                    self.client.create_release(TAG, "Release", self.notes, self.asset)
                self.assertEqual(self.request.call_count, 2)
                self.request.reset_mock()

    def test_new_draft_missing_after_all_id_reads_reports_unavailability(self):
        draft = {
            "id": 12, "tag_name": TAG, "draft": True,
            "target_commitish": TARGET, "name": "Release", "body": "Release notes",
        }
        self.client.bind_target(TARGET)
        self.request.side_effect = [self.ref, draft, self.ref, None, None, None]

        self.client.create_release(TAG, "Release", self.notes, self.asset)
        with patch("scripts.release_publish.time.sleep") as sleep:
            with self.assertRaisesRegex(ReleaseError, "Could not verify created release by ID"):
                self.client.upload_asset(TAG, self.asset)

        self.assertEqual(sleep.call_args_list, [call(1), call(1)])
        self.assertEqual(self.request.call_args_list[-3:], [call(RELEASE_BY_ID, missing_ok=True)] * 3)
        self.assertEqual(self.request.call_count, 6)

    def test_new_draft_promoted_externally_refuses_before_asset_upload(self):
        draft = {
            "id": 12, "tag_name": TAG, "draft": True,
            "target_commitish": TARGET, "name": "Release", "body": "Release notes",
        }
        self.client.bind_target(TARGET)
        self.request.side_effect = [self.ref, draft, self.ref, {**draft, "draft": False}]

        self.client.create_release(TAG, "Release", self.notes, self.asset)
        with self.assertRaisesRegex(ReleaseError, "Created release is no longer a draft"):
            self.client.upload_asset(TAG, self.asset)

        self.assertEqual(self.request.call_count, 4)

    def test_422_on_tag_creation_requires_exact_fresh_target(self):
        self.request.side_effect = [GitHubAPIError("already exists", 422), self.ref]
        self.client.create_tag(TAG, TARGET)
        self.assertEqual(
            self.request.call_args_list,
            [
                call(f"{REPO}/git/refs", "POST", {"ref": f"refs/tags/{TAG}", "sha": TARGET}),
                call(REF, missing_ok=True),
            ],
        )
        self.request.side_effect = [GitHubAPIError("already exists", 422), None]
        with self.assertRaises(GitHubAPIError):
            self.client.create_tag(TAG, TARGET)

    def test_resume_already_uploaded_draft_promotes_without_uploading_again(self):
        draft = {**self.published, "draft": True, "name": "Release", "body": "Release notes"}
        self.request.side_effect = [
            self.ref, None, [draft.copy()], [self.uploaded],
            None, [draft.copy()], [self.uploaded], self.ref, self.published, self.ref,
        ]
        publish_release(self.client, TAG, TARGET, "Release", self.notes, self.asset)
        writes = [c for c in self.request.call_args_list if len(c.args) > 1]
        self.assertEqual(
            writes,
            [call(f"{REPO}/releases/12", "PATCH", {"draft": False, "target_commitish": TARGET})],
        )
        self.assertEqual(self.request.call_args_list[2], call(DRAFTS))

    def test_resume_draft_refuses_a_different_title_or_body_before_mutation(self):
        for changes in ({"name": "Unexpected title"}, {"body": "Unexpected body"}):
            with self.subTest(changes=changes):
                draft = {
                    **self.published,
                    "draft": True,
                    "name": "Release",
                    "body": "Release notes",
                    **changes,
                }
                self.request.side_effect = [self.ref, None, [draft], []]
                with self.assertRaisesRegex(ReleaseError, "title or body differs"):
                    publish_release(self.client, TAG, TARGET, "Release", self.notes, self.asset)
                self.assertTrue(all(len(c.args) == 1 for c in self.request.call_args_list))
                self.request.reset_mock()

    def test_starter_asset_refuses_promotion_without_mutation(self):
        self.request.side_effect = [
            self.ref, None, [{**self.published, "draft": True, "name": "Release", "body": "Release notes"}],
            [{**self.uploaded, "state": "starter"}],
        ]
        with self.assertRaisesRegex(ReleaseError, "not uploaded"):
            publish_release(self.client, TAG, TARGET, "Release", self.notes, self.asset)
        self.assertTrue(all(len(c.args) == 1 for c in self.request.call_args_list))


if __name__ == "__main__":
    unittest.main()
