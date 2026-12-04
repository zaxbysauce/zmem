"""Only explicitly requested recall embeddings may use the worker client."""

from __future__ import annotations
import _store_guard  # noqa: F401 (issue #244 isolation guard)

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

    def test_worker_status_preserves_invalid_raw_requested_profile(self) -> None:
        import embedding_client

        with mock.patch.dict(os.environ, {"ZMEM_EMBED_PROFILE": " Invalid PROFILE "}):
            status = embedding_client.availability_status()
        self.assertEqual(status["requested_profile"], " Invalid PROFILE ")
        self.assertEqual(status["reason"], "invalid-request")

    def test_worker_status_preserves_protocol_failure(self) -> None:
        import embedding_client

        with mock.patch("embedding_client.request", side_effect=embedding_client.WorkerError("protocol-error")):
            status = embedding_client.availability_status()
        self.assertEqual(status["reason"], "protocol-error")

    def test_shallow_worker_health_never_writes_local_sentinel(self) -> None:
        import contextlib
        import io
        import sqlite3
        import tempfile
        from types import SimpleNamespace
        from storelib import cli

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        ro = SimpleNamespace(conn=conn, close=conn.close)
        with tempfile.TemporaryDirectory() as temp, \
             mock.patch.dict(os.environ, {"ZMEM_EMBEDDING_HEALTH_SHALLOW": "1"}), \
             mock.patch.object(cli, "_connect_existing_store_readonly", return_value=ro), \
             mock.patch.object(embeddings, "availability_status", return_value={
                 "available": False, "reason": "imports_missing"}) as probe, \
             mock.patch.object(embeddings, "degraded_notice") as notice, \
             mock.patch.object(embeddings, "degraded_notice_dir", return_value=Path(temp)), \
             contextlib.redirect_stdout(io.StringIO()) as out, \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_embedding_health(), 0)
        probe.assert_called_once_with()
        notice.assert_not_called()
        self.assertIn("scope=recall_worker", out.getvalue())


if __name__ == "__main__":
    unittest.main()
