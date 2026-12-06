"""Manual foreground service for local recall embeddings."""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import secrets
import socket
import struct
import sys
import threading
import time

import embedding_client as client
import embedding_identity
import embedding_protocol as wire
from embedding_runtime import load_backend
from embedding_runtime_dir import RuntimeDirectory

MAX_CONNECTIONS = 5
MAX_CONNECTION_SECONDS = 2.0


def _encode_vector(infer, text: str, manifest: dict) -> str:
    dimension = manifest["dim"]
    blob = infer(text)
    if not isinstance(blob, bytes) or len(blob) != dimension * 4:
        raise wire.ProtocolError("inference returned invalid dimensions")
    if sys.byteorder != "little" and manifest["profile"] != "fake":
        fmt = f"{dimension}f"
        blob = struct.pack("<" + fmt, *struct.unpack(fmt, blob))
    vector = base64.b64encode(blob).decode("ascii")
    embedding_identity.decode_vector(vector, dimension)
    return vector


class Worker:
    def __init__(self, manifest, infer, key: bytes):
        self.manifest = manifest
        self.infer = infer
        self.key = key
        self.stop = threading.Event()
        self.inference = threading.Lock()
        self.connections = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def _response(self, request, deadline):
        op = request.get("op")
        rid = request.get("id")
        if not isinstance(rid, str) or not 0 < len(rid) <= 64:
            raise wire.ProtocolError("invalid request ID")
        fields = {"id", "op", "deadline"}
        response = {"id": rid}
        if op == "stop" and set(request) == fields:
            return {**response, "result": {"stopping": True}}
        if op == "status" and set(request) == fields | {"profile"}:
            if request["profile"] != self.manifest["profile"]:
                return {**response, "error": "incompatible"}
            return {**response, "result": self.manifest}
        text = request.get("text")
        if (op != "embed" or set(request) != fields | {"profile", "text"}
                or not isinstance(text, str) or not text.strip()
                or len(text.encode("utf-8")) > client.MAX_QUERY_BYTES):
            return {**response, "error": "invalid-request"}
        if request["profile"] != self.manifest["profile"]:
            return {**response, "error": "incompatible"}
        if self.stop.is_set() or not self.inference.acquire(timeout=wire.remaining(deadline)):
            return {**response, "error": "busy"}
        try:
            wire.remaining(deadline)
            if self.stop.is_set():
                return {**response, "error": "busy"}
            try:
                vector = _encode_vector(self.infer, text, self.manifest)
            except Exception:
                return {**response, "error": "inference-failed"}
            wire.remaining(deadline)
            return {**response, "result": {"manifest": self.manifest, "vector": vector}}
        finally:
            # Native inference may finish after a client has departed. The
            # lock stays held until the computation actually returns.
            self.inference.release()

    def _serve_connection(self, sock, deadline):
        try:
            with sock:
                request, session, deadline = wire.receive_request(sock, self.key, deadline)
                response = self._response(request, deadline)
                if request.get("op") == "stop" and "result" in response:
                    self.stop.set()
                wire.send_response(sock, session, response, deadline)
        except (OSError, wire.ProtocolError, UnicodeError):
            # Per-peer failures close only this connection. Query text,
            # vectors, and credentials are never included in diagnostics.
            pass
        finally:
            self.connections.release()

    def run(self, listener):
        listener.settimeout(0.1)
        with ThreadPoolExecutor(max_workers=MAX_CONNECTIONS) as pool:
            while not self.stop.is_set():
                try:
                    sock, _ = listener.accept()
                except TimeoutError:
                    continue
                if not self.connections.acquire(blocking=False):
                    sock.close()
                    continue
                try:
                    pool.submit(self._serve_connection, sock,
                                time.monotonic() + MAX_CONNECTION_SECONDS)
                except BaseException:
                    self.connections.release()
                    sock.close()
                    raise


def serve():
    with RuntimeDirectory(client.runtime_path(), create=True) as runtime:
        manifest, infer = load_backend()
        embedding_identity.validate_manifest(manifest, manifest["profile"])
        key = secrets.token_bytes(32)
        worker = Worker(manifest, infer, key)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(MAX_CONNECTIONS)
            runtime.publish({"port": listener.getsockname()[1], "secret": key.hex()})
            try:
                worker.run(listener)
            finally:
                runtime.remove()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("serve", "status", "stop"))
    action = parser.parse_args(argv).action
    try:
        if action == "serve":
            serve()
        else:
            print(json.dumps(client.request(action), sort_keys=True))
    except KeyboardInterrupt:
        return 130
    except client.WorkerError as exc:
        print(f"[zmem] embedding-worker={exc.code}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        print(f"[zmem] embedding-worker=startup-failed type={type(exc).__name__}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
