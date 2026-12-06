"""Boundary regressions for worker protocol requests with valid large text."""

from pathlib import Path
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/memory/scripts"))
import embedding_protocol as wire


class WorkerProtocolEdgeCaseTests(unittest.TestCase):
    def test_full_16k_control_text_fits_authenticated_frame_over_loopback(self) -> None:
        text = "\x00" * (16 * 1024 - 1) + "x"
        self.assertEqual(len(text), 16 * 1024)
        self.assertTrue(text[-1].strip())

        request = {"id": "boundary", "op": "embed", "text": text}
        deadline = time.monotonic() + 2
        signed_body = {**request, "deadline": deadline}
        envelope = {"body": signed_body, "auth": "0" * 64}
        encoded_envelope = wire._json_bytes(envelope)
        # This request's escaped JSON envelope exceeded the original 64 KiB
        # limit while remaining within the finite 128 KiB framing cap.
        self.assertGreater(len(encoded_envelope), 64 * 1024)
        self.assertLessEqual(len(encoded_envelope), wire.MAX_FRAME)

        server_errors = []
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)

            def serve() -> None:
                try:
                    conn, _ = listener.accept()
                    with conn:
                        received, session, bound = wire.receive_request(
                            conn, b"s" * 32, time.monotonic() + 2
                        )
                        self.assertEqual(received["text"], text)
                        wire.send_response(
                            conn, session, {"id": received["id"]}, bound
                        )
                except Exception as exc:
                    server_errors.append(exc)

            thread = threading.Thread(target=serve)
            thread.start()
            try:
                with socket.create_connection(listener.getsockname(), timeout=2) as client:
                    response = wire.exchange(client, b"s" * 32, request, deadline)
            finally:
                thread.join(timeout=3)

        self.assertFalse(thread.is_alive())
        self.assertEqual(server_errors, [])
        self.assertEqual(response, {"id": "boundary"})


if __name__ == "__main__":
    unittest.main()
