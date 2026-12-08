"""Adversarial result validation and wall-clock budget regression tests."""
from contextlib import closing
from pathlib import Path
import base64
import os
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import _store_guard  # noqa: F401 (issue #244 isolation guard)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/memory/scripts"))
import embedding_client as client
import embedding_identity as identity
import embedding_protocol as wire
import embedding_service as service
from embedding_runtime_dir import RuntimeDirectory
from embedding_worker import Worker


class WorkerValidationTests(unittest.TestCase):
    def _signed_result(self, reply, *, call=None, requests=1, profile="fake"):
        with tempfile.TemporaryDirectory(prefix="zmem-worker-response-") as temp:
            directory = Path(temp) / "runtime"
            key = b"v" * 32
            with RuntimeDirectory(directory, create=True) as runtime, socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                runtime.publish({"port": listener.getsockname()[1], "secret": key.hex()})
                server_errors = []

                def respond():
                    try:
                        for _ in range(requests):
                            conn, _ = listener.accept()
                            with conn:
                                body, context, end = wire.receive_request(conn, key, time.monotonic() + 2)
                                wire.send_response(conn, context, reply(body), end)
                    except Exception as exc:
                        server_errors.append(exc)

                listener.settimeout(2)
                thread = threading.Thread(target=respond)
                thread.start()
                env = {"ZMEM_EMBED_PROFILE": profile, "ZMEM_EMBEDDING_WORKER_DIR": str(directory)}
                try:
                    with patch.dict(os.environ, env):
                        if call is None:
                            return client.request("embed", "synthetic query")
                        return call()
                finally:
                    thread.join(timeout=3)
                    runtime.remove()
                    self.assertFalse(thread.is_alive())
                    self.assertFalse(server_errors, repr(server_errors))

    @staticmethod
    def _response(body, blob=None, **override):
        manifest = {**identity.expected_manifest("fake"), "runtime": "3.11.9"}
        result = {
            "manifest": {**manifest, **override},
            "vector": base64.b64encode(blob if blob is not None else struct.pack("<16f", *([1.0] * 16))).decode(),
        }
        return {"id": body["id"], "result": result}

    def test_legacy_worker_identity_status(self):
        for runtime, expected in (("1.26.0", "incompatible"), ("1.27.0", "manual")):
            with self.subTest(runtime=runtime):
                def reply(body):
                    if body["op"] == "lifecycle-status":
                        return {"id": body["id"], "error": "invalid-request"}
                    self.assertEqual(body["op"], "status")
                    manifest = {**identity.expected_manifest("minilm"), "runtime": runtime}
                    return {"id": body["id"], "result": manifest}

                with patch.object(identity.metadata, "version", return_value="1.27.0"):
                    result = self._signed_result(reply, call=service.status, requests=2, profile="minilm")
                self.assertEqual(result["status"], expected)

    def test_signed_wrong_request_id_refused(self):
        def wrong_id(body):
            return {**self._response(body), "id": "different"}
        with self.assertRaisesRegex(client.WorkerError, "response-id-mismatch"):
            self._signed_result(wrong_id)

    def test_signed_wrong_dimension_nonfinite_and_manifest_refused(self):
        cases = (
            lambda body: self._response(body, b"\0" * 60),
            lambda body: self._response(body, struct.pack("<16f", float("nan"), *([0.] * 15))),
            lambda body: self._response(body, provider="unexpected"),
        )
        for make_reply in cases:
            with self.subTest(make_reply=make_reply):
                with self.assertRaisesRegex(client.WorkerError, "protocol-error"):
                    self._signed_result(make_reply)

    def test_explicit_write_persists_local_vector_when_worker_unavailable(self):
        with tempfile.TemporaryDirectory(prefix="zmem-worker-write-control-") as temp:
            root = Path(temp)
            env = {
                key: value for key, value in os.environ.items()
                if not key.startswith(("ZMEM_REMOTE_", "ZMEM_MCP_")) and key != "MCP_ZMEM_API_KEY"
            }
            env.update(
                ZMEM_EMBED_PROFILE="fake",
                ZMEM_EMBEDDING_WORKER="1",
                ZMEM_EMBEDDING_WORKER_DIR=str(root / "absent"),
                ZMEM_MODEL_AUTODOWNLOAD="0",
                ZMEM_STORE=str(root / "store.sqlite"),
                ZMEM_DATA=temp,
                ZMEM_CORE_MD=str(root / "core.md"),
                ZCODE_PLUGIN_DATA=temp,
            )
            entry = Path(__file__).resolve().parents[1] / "skills/memory/scripts/store.py"
            subprocess.run(
                [sys.executable, str(entry), "add", "--namespace", "project:worker-test",
                 "--type", "fact", "--content", "Synthetic local write continuity",
                 "--confidence", "0.95", "--json"],
                env=env, check=True, timeout=20,
            )
            with closing(sqlite3.connect((root / "store.sqlite").as_uri() + "?mode=ro",
                                         uri=True)) as db:
                stored = db.execute(
                    "SELECT length(embedding), embedding_model FROM memory WHERE namespace = ?",
                    ("project:worker-test",),
                ).fetchone()
            self.assertEqual(stored, (64, "fake"))

    @unittest.skipUnless(os.name == "nt", "Win32 deletion-pending semantics")
    def test_restart_waits_for_previous_endpoint_reader_then_publishes(self):
        from embedding_runtime_dir import _GENERIC_READ, _READ_CONTROL, _SHARE_READ_WRITE_DELETE

        with tempfile.TemporaryDirectory(prefix="zmem-worker-restart-") as temp:
            path = Path(temp) / "runtime"
            with RuntimeDirectory(path, create=True) as original:
                original.publish({"port": 1234, "secret": "a" * 64})
                impl = original._impl
                held = impl._open(
                    path / "endpoint.json", _GENERIC_READ | _READ_CONTROL,
                    secure=True, share=_SHARE_READ_WRITE_DELETE,
                )
                original.remove()

            started = threading.Event()
            finished = threading.Event()
            errors = []
            replacement_record = {"port": 4321, "secret": "b" * 64}

            def replace():
                started.set()
                try:
                    with RuntimeDirectory(path, create=True) as owner:
                        owner.publish(replacement_record)
                        self.assertEqual(owner.read(), replacement_record)
                        owner.remove()
                except Exception as exc:
                    errors.append(exc)
                finally:
                    finished.set()

            thread = threading.Thread(target=replace, daemon=True)
            thread.start()
            try:
                self.assertTrue(started.wait(1))
                self.assertFalse(finished.wait(0.05), repr(errors))
            finally:
                impl.k.CloseHandle(held)
                thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])

    def test_recall_scopes_memoize_failed_worker_query_only_for_that_call(self):
        from storelib import recall

        with patch.dict(os.environ, {"ZMEM_EMBEDDING_WORKER": "1"}), \
                patch.object(client, "embed", return_value=None) as worker:
            @recall._memoize_worker_recall_embeddings
            def nested():
                return recall._worker_recall_embedding("same query")

            @recall._memoize_worker_recall_embeddings
            def one_recall():
                return recall._worker_recall_embedding("same query"), nested()

            self.assertEqual(one_recall(), (None, None))
            self.assertIsNone(recall._worker_recall_embedding_cache.get())
            worker.assert_called_once_with("same query")
            self.assertEqual(one_recall(), (None, None))
            self.assertEqual(worker.call_count, 2)

    def test_expired_inference_retains_single_lane_until_finish(self):
        entered = threading.Event()
        released = threading.Event()
        calls = []
        first_outcome = []

        def blocked_inference(text):
            calls.append(text)
            entered.set()
            if not released.wait(2):
                raise RuntimeError("test did not release inference")
            return struct.pack("<16f", *([0.25] * 16))

        manifest = {**identity.expected_manifest("fake"), "runtime": "3.11.9"}
        worker = Worker(manifest, blocked_inference, b"s" * 32)

        def infer_first():
            end = time.monotonic() + 0.2
            body = {"id": "first", "op": "embed", "profile": "fake",
                    "text": "synthetic first", "deadline": end}
            try:
                first_outcome.append(worker._response(body, end))
            except TimeoutError:
                first_outcome.append("deadline")

        thread = threading.Thread(target=infer_first, daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            end = time.monotonic() + 0.25
            body = {"id": "second", "op": "embed", "profile": "fake",
                    "text": "synthetic second", "deadline": end}
            self.assertEqual(worker._response(body, end), {"id": "second", "error": "busy"})
            self.assertEqual(calls, ["synthetic first"])
        finally:
            released.set()
            thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(first_outcome, ["deadline"])

    def test_unexpected_discovery_error_returns_a_diagnostic(self):
        with (
            patch.dict(os.environ, {"ZMEM_EMBED_PROFILE": "fake"}),
            patch.object(client, "RuntimeDirectory", side_effect=TypeError("fixture error")),
            patch.object(client.socket, "socket") as connect,
        ):
            with self.assertRaisesRegex(client.WorkerError, "^discovery-failed$"):
                client.request("status")
            connect.assert_not_called()

    def test_slow_discovery_uses_one_slot_and_never_connects_late(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockedDirectory:
            def __init__(self, _path):
                pass

            def __enter__(self):
                entered.set()
                if not release.wait(2):
                    raise RuntimeError("test did not release discovery")
                return self

            def __exit__(self, *_exc):
                return False

            def read(self):
                return {"port": 1234, "secret": "a" * 64}

        with (
            tempfile.TemporaryDirectory(prefix="zmem-worker-discovery-") as scratch,
            patch.dict(os.environ, {"ZMEM_EMBED_PROFILE": "fake",
                                    "ZMEM_EMBEDDING_WORKER_DIR": scratch}),
            patch.object(client, "RuntimeDirectory", BlockedDirectory),
            patch.object(client, "REQUEST_TIMEOUT", 0.075),
            patch.object(client.socket, "socket") as connect,
        ):
            start = time.monotonic()
            try:
                with self.assertRaisesRegex(client.WorkerError, "deadline"):
                    client.request("status")
                self.assertTrue(entered.is_set())
                self.assertLess(time.monotonic() - start, 0.5)
                with self.assertRaisesRegex(client.WorkerError, "discovery-busy"):
                    client.request("status")
            finally:
                release.set()
                self.assertTrue(client._discovery_slot.acquire(timeout=1))
                client._discovery_slot.release()
            connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
