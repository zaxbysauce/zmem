"""Only explicitly requested recall embeddings may use the worker client."""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import embeddings  # noqa: E402


class EmbeddingWorkerRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = mock.patch.dict(os.environ, {"ZMEM_EMBEDDING_WORKER": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)

    @mock.patch("embedding_client.embed", return_value=b"worker-vector")
    def test_explicit_recall_routes_to_worker(self, worker_embed) -> None:
        result = embeddings.embed_text("query", purpose="recall")
        self.assertEqual(result, b"worker-vector")
        worker_embed.assert_called_once_with("query")

    @mock.patch("embedding_client.embed")
    def test_legacy_embed_call_stays_local(self, worker_embed) -> None:
        with mock.patch.object(embeddings, "_embed_text_local", return_value=b"local") as local:
            self.assertEqual(embeddings.embed_text("write text"), b"local")
        local.assert_called_once_with("write text")
        worker_embed.assert_not_called()

    @mock.patch("embedding_client.embed")
    def test_explicit_write_purpose_stays_local(self, worker_embed) -> None:
        with mock.patch.object(embeddings, "_embed_text_local", return_value=b"local") as local:
            self.assertEqual(embeddings.embed_text("write text", purpose="write"), b"local")
        local.assert_called_once_with("write text")
        worker_embed.assert_not_called()

    @mock.patch("embedding_client.embed")
    def test_unknown_purpose_stays_local(self, worker_embed) -> None:
        with mock.patch.object(embeddings, "_embed_text_local", return_value=b"local") as local:
            self.assertEqual(embeddings.embed_text("text", purpose="unknown"), b"local")
        local.assert_called_once_with("text")
        worker_embed.assert_not_called()

    @mock.patch("embedding_client.availability_status", return_value={"available": True})
    def test_no_purpose_availability_uses_worker_diagnostics_when_opted_in(self, worker_status) -> None:
        self.assertTrue(embeddings.is_available())
        worker_status.assert_called_once_with()

    @mock.patch("embedding_client.availability_status")
    def test_write_purpose_availability_uses_local_probe(self, worker_status) -> None:
        with mock.patch.object(embeddings, "_check_available", return_value=True) as local:
            self.assertTrue(embeddings.is_available(purpose="write"))
        local.assert_called_once_with()
        worker_status.assert_not_called()

    @mock.patch("embedding_client.availability_status", return_value={"available": True})
    def test_no_purpose_status_uses_worker_diagnostics_when_opted_in(self, worker_status) -> None:
        self.assertEqual(embeddings.availability_status(), {"available": True})
        worker_status.assert_called_once_with()

    @mock.patch("embedding_client.availability_status")
    def test_write_status_uses_local_status(self, worker_status) -> None:
        with mock.patch.object(
            embeddings, "_availability_status_impl", return_value={"available": False}
        ) as local:
            status = embeddings.availability_status(purpose="write")
            self.assertFalse(status["available"])
            self.assertIn("resource_options", status)
        local.assert_called_once_with()
        worker_status.assert_not_called()

    @mock.patch("embedding_client.availability_status")
    def test_unknown_purpose_status_uses_local_status(self, worker_status) -> None:
        with mock.patch.object(
            embeddings, "_availability_status_impl", return_value={"available": False}
        ) as local:
            status = embeddings.availability_status(purpose="future")
            self.assertFalse(status["available"])
            self.assertIn("resource_options", status)
        local.assert_called_once_with()
        worker_status.assert_not_called()

    def test_availability_is_local_when_worker_mode_is_off(self) -> None:
        with mock.patch.dict(os.environ, {"ZMEM_EMBEDDING_WORKER": "0"}):
            with mock.patch.object(embeddings, "_check_available", return_value=True) as local:
                self.assertTrue(embeddings.is_available())
        local.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
