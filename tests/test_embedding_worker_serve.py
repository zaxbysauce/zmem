"""Drive the foreground worker through its real local protocol."""
from pathlib import Path
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/memory/scripts"))
import embedding_client
import embedding_worker
import embedding_runtime
import embedding_protocol
import embeddings


class ServeTests(unittest.TestCase):
    def test_worker_probe_does_not_consume_local_degradation_notice(self):
        with tempfile.TemporaryDirectory(prefix="zmem-worker-notice-") as temp, \
                patch.dict(os.environ, {"ZMEM_EMBED_PROFILE": "minilm", "ZMEM_DATA": temp}), \
                patch.dict(sys.modules, {"onnxruntime": object()}), \
                patch.object(embeddings, "_session", None), \
                patch.object(embeddings, "_check_available", return_value=False), \
                patch.object(embeddings, "availability_status", return_value={"reason": "model_file_missing"}):
            with self.assertRaisesRegex(RuntimeError, "verified embedding artifacts unavailable"):
                embedding_runtime.load_backend()
            notice = Path(temp) / embeddings.DEGRADED_NOTICE_NAME
            self.assertFalse(notice.exists())
            embeddings._ensure_loaded()
            self.assertTrue(notice.is_file())
            self.assertIn("reason=model_file_missing\n", notice.read_text())

    def test_authenticated_stop_survives_response_delivery_failure(self):
        worker = embedding_worker.Worker({}, None, b"s" * 32)
        self.assertTrue(worker.connections.acquire(blocking=False))
        class Socket:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        request = {"id": "stop", "op": "stop", "deadline": time.monotonic() + 1}
        with patch.object(embedding_protocol, "receive_request", return_value=(request, None, request["deadline"])), \
                patch.object(embedding_protocol, "send_response", side_effect=OSError("closed")):
            worker._serve_connection(Socket(), request["deadline"])
        self.assertTrue(worker.stop.is_set())
        acquired = 0
        try:
            for _ in range(embedding_worker.MAX_CONNECTIONS):
                self.assertTrue(worker.connections.acquire(blocking=False))
                acquired += 1
            self.assertFalse(
                worker.connections.acquire(blocking=False),
                "the bounded semaphore must reject an extra permit")
        finally:
            for _ in range(acquired):
                worker.connections.release()

    def test_worker_inference_and_authenticated_stop(self):
        with tempfile.TemporaryDirectory(prefix="zmem-worker-serve-") as temp:
            runtime = Path(temp) / "runtime"
            env = {"ZMEM_EMBED_PROFILE": "fake", "ZMEM_EMBEDDING_WORKER_DIR": str(runtime),
                   "ZMEM_EMBEDDING_WORKER": "1", "ZMEM_MODEL_AUTODOWNLOAD": "0"}
            with patch.dict(os.environ, env):
                problems = []

                def serve():
                    try:
                        embedding_worker.serve()
                    except Exception as exc:
                        problems.append(exc)

                worker = threading.Thread(target=serve, daemon=True)
                worker.start()
                stop = time.monotonic() + 4
                while not (runtime / "endpoint.json").exists() and time.monotonic() < stop:
                    time.sleep(0.01)
                try:
                    self.assertFalse(problems, repr(problems))
                    self.assertTrue((runtime / "endpoint.json").exists())
                    status = embedding_client.request("status")
                    self.assertEqual(status["profile"], "fake")
                    self.assertEqual(status["dim"], 16)
                    self.assertEqual(status["backend"], "hash")
                    duplicate = []

                    def second_start():
                        try:
                            embedding_worker.serve()
                        except (OSError, RuntimeError) as exc:
                            duplicate.append(exc)

                    second = threading.Thread(target=second_start, daemon=True)
                    second.start()
                    second.join(timeout=1)
                    self.assertFalse(second.is_alive(), "second worker acquired ownership")
                    self.assertEqual(len(duplicate), 1)

                    with patch.dict(os.environ, {"ZMEM_EMBED_PROFILE": "minilm"}):
                        with self.assertRaises(embedding_client.WorkerError):
                            embedding_client.request("status")

                    self.assertEqual(
                        embedding_client.embed("repeatable query"),
                        embeddings.embed_text("repeatable query"),
                    )
                finally:
                    if worker.is_alive():
                        embedding_client.request("stop")
                        worker.join(timeout=4)
                self.assertFalse(worker.is_alive())
                self.assertEqual(problems, [])
                self.assertFalse((runtime / "endpoint.json").exists())


if __name__ == "__main__":
    unittest.main()
