"""Frozen acceptance checks for the release-please publisher contract.

Run directly with ``python tests/test_release_please_publish.py``. The fake
client keeps these checks offline and verifies the ordering of GitHub writes.
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.release_publish import ReleaseError, publish_release


TAG = "v1.2.3"
TARGET = "a" * 40
OTHER_TARGET = "b" * 40


class FakeClient:
    def __init__(self, *, tag_target=TARGET, release=None):
        self.tag_target = tag_target
        self.release = release
        self.calls = []

    def resolve_tag(self, tag):
        self.calls.append(("resolve_tag", tag))
        return self.tag_target

    def create_tag(self, tag, target):
        self.calls.append(("create_tag", tag, target))
        if self.tag_target is not None:
            raise ReleaseError("tag already exists")
        self.tag_target = target

    def get_release(self, tag):
        self.calls.append(("get_release", tag))
        return self.release

    def create_release(self, tag, title, notes_path, asset_path):
        self.calls.append(("create_release", tag, title, notes_path, asset_path))
        self.release = {"assets": [], "draft": True}

    def upload_asset(self, tag, asset_path):
        self.calls.append(("upload_asset", tag, asset_path))
        digest = hashlib.sha256(Path(asset_path).read_bytes()).hexdigest()
        self.release.setdefault("assets", []).append(
            {"name": Path(asset_path).name, "digest": f"sha256:{digest}"}
        )

    def finalize(self, tag, title, notes_path, asset_path):
        self.calls.append(("finalize", tag, title, notes_path, asset_path))
        if self.release.get("draft"):
            self.release["draft"] = False


class ReleasePublishAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.notes = root / "notes.md"
        self.notes.write_text("Release notes\n", encoding="utf-8")
        self.asset = root / "package.zip"
        self.asset.write_bytes(b"release asset bytes")
        self.asset_digest = hashlib.sha256(self.asset.read_bytes()).hexdigest()

    def tearDown(self):
        self.temp.cleanup()

    def publish(self, client):
        return publish_release(
            client,
            TAG,
            TARGET,
            "Release 1.2.3",
            str(self.notes),
            str(self.asset),
        )

    def test_existing_exact_tag_creates_release_and_uploads_asset(self):
        client = FakeClient(release=None)

        self.publish(client)

        self.assertEqual(client.calls[0], ("resolve_tag", TAG))
        self.assertEqual(
            client.calls[1],
            ("get_release", TAG),
            "release lookup must happen only after the exact tag is verified",
        )
        self.assertEqual(
            [call[0] for call in client.calls],
            ["resolve_tag", "get_release", "create_release", "upload_asset", "finalize"],
        )
        self.assertFalse(client.release["draft"])

    def test_missing_tag_is_reserved_then_reread_before_release_operations(self):
        client = FakeClient(tag_target=None)

        self.publish(client)

        names = [call[0] for call in client.calls]
        self.assertEqual(names[:3], ["resolve_tag", "create_tag", "resolve_tag"])
        self.assertEqual(names[3], "get_release")
        self.assertEqual(client.calls[1], ("create_tag", TAG, TARGET))
        self.assertEqual(client.calls[2], ("resolve_tag", TAG))

    def test_mismatched_tag_refuses_before_any_release_operation(self):
        client = FakeClient(tag_target=OTHER_TARGET)

        with self.assertRaises(ReleaseError):
            self.publish(client)

        self.assertEqual([call[0] for call in client.calls], ["resolve_tag"])

    def test_mismatched_uploaded_asset_digest_refuses_without_writes(self):
        client = FakeClient(
            release={
                "assets": [
                    {"name": self.asset.name, "digest": "sha256:" + "0" * 64}
                ]
            }
        )

        with self.assertRaises(ReleaseError):
            self.publish(client)

        self.assertEqual([call[0] for call in client.calls], ["resolve_tag", "get_release"])

    def test_matching_uploaded_asset_retry_is_a_noop(self):
        client = FakeClient(
            release={
                "assets": [
                    {"name": self.asset.name, "digest": "sha256:" + self.asset_digest}
                ]
            }
        )

        self.publish(client)

        self.assertEqual([call[0] for call in client.calls], ["resolve_tag", "get_release", "finalize"])

    def test_existing_release_without_asset_heals_by_uploading(self):
        client = FakeClient(release={"assets": []})

        self.publish(client)

        self.assertEqual(
            [call[0] for call in client.calls],
            ["resolve_tag", "get_release", "upload_asset", "finalize"],
        )


if __name__ == "__main__":
    unittest.main()
