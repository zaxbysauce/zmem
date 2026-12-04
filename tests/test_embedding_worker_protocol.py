"""Real loopback tests for the embedding worker wire boundary."""
from pathlib import Path
import socket
import struct
import sys
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/memory/scripts"))
import embedding_protocol as wire


class ProtocolTests(unittest.TestCase):
    def exchange(self, action, secret=b"s" * 32, server_secret=b"s" * 32,
                 server_error=None):
        errors = []
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(2)

            def serve():
                try:
                    conn, _ = listener.accept()
                    with conn:
                        request, session, bound = wire.receive_request(
                            conn, server_secret, time.monotonic() + 1
                        )
                        wire.send_response(conn, session, {"id": request["id"]}, bound)
                except (OSError, wire.ProtocolError) as exc:
                    errors.append(exc)

            thread = threading.Thread(target=serve)
            thread.start()
            try:
                with socket.create_connection(listener.getsockname(), timeout=1) as client:
                    return action(client, secret)
            finally:
                thread.join(timeout=2)
                self.assertFalse(thread.is_alive())
                if server_error is None:
                    self.assertEqual(errors, [])
                else:
                    self.assertEqual(len(errors), 1)
                    self.assertIsInstance(errors[0], wire.ProtocolError)
                    self.assertEqual(str(errors[0]), server_error)

    def test_authenticated_response(self):
        result = self.exchange(lambda conn, key: wire.exchange(
            conn, key, {"id": "test", "op": "status"}, time.monotonic() + 1
        ))
        self.assertEqual(result, {"id": "test"})

    def test_client_refuses_wrong_worker_secret(self):
        with self.assertRaisesRegex(wire.ProtocolError, "^worker authentication failed$"):
            self.exchange(lambda conn, key: wire.exchange(
                conn, key, {"id": "test", "op": "status"}, time.monotonic() + 1
            ), secret=b"x" * 32, server_error="incomplete frame")

    def test_size_bound_before_body_and_trickle_deadline(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            with socket.create_connection(listener.getsockname(), timeout=1) as peer:
                conn, _ = listener.accept()
                with conn:
                    peer.sendall(struct.pack("!I", wire.MAX_FRAME + 1))
                    with self.assertRaises(wire.ProtocolError):
                        wire.read_frame(conn, time.monotonic() + 1)
                    peer.sendall(b"\x00")
                    start = time.monotonic()
                    with self.assertRaises((TimeoutError, wire.ProtocolError)):
                        wire.read_frame(conn, start + 0.06)
                    self.assertLess(time.monotonic() - start, 0.5)

    def test_replayed_request_is_rejected_on_fresh_challenge(self):
        nonce = "a" * 64
        captured = {}

        def first(conn, key):
            end = time.monotonic() + 1
            wire.write_frame(conn, {"nonce": nonce}, end)
            challenge = wire.read_frame(conn, end)
            body = {"id": "original", "op": "status", "deadline": end}
            captured.update(
                nonce=challenge["nonce"],
                message={"body": body, "auth": wire.tag(
                    key, "request", nonce, challenge["nonce"], body
                )},
            )
            wire.write_frame(conn, captured["message"], end)
            self.assertEqual(wire.read_frame(conn, end)["body"], {"id": "original"})

        def replay(conn, _key):
            end = time.monotonic() + 1
            wire.write_frame(conn, {"nonce": nonce}, end)
            challenge = wire.read_frame(conn, end)
            self.assertNotEqual(challenge["nonce"], captured["nonce"])
            wire.write_frame(conn, captured["message"], end)
            with self.assertRaises((OSError, wire.ProtocolError)):
                wire.read_frame(conn, end)

        self.exchange(first)
        self.exchange(replay, server_error="authentication failed")

    def test_response_mac_and_request_mac_are_role_separated(self):
        self.assertNotEqual(
            wire.tag(b"s" * 32, "request", "c", "s", {"id": "test"}),
            wire.tag(b"s" * 32, "response", "c", "s", {"id": "test"}),
        )


if __name__ == "__main__":
    unittest.main()
