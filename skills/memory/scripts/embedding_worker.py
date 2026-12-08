"""Manual foreground service for local recall embeddings."""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
import re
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
OWNER_EOF_DRAIN_SECONDS = 4.0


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
    def __init__(self, manifest, infer, key: bytes, generation=None, idle_seconds=None, stop=None, admission=None):
        self.manifest = manifest
        self.infer = infer
        self.key = key
        self.stop = stop if stop is not None else threading.Event()
        self.generation = generation or secrets.token_hex(16)
        self.idle_seconds = idle_seconds
        self.started = time.monotonic()
        self.last_activity = self.started
        self.active = 0
        self.admission = admission if admission is not None else threading.Lock()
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
        if op == "lifecycle-status" and set(request) == fields | {"profile"}:
            if request["profile"] != self.manifest["profile"]:
                return {**response, "error": "incompatible"}
            with self.admission:
                result = {"manifest": self.manifest, "generation": self.generation,
                          "worker_pid": os.getpid(), "uptime_s": time.monotonic() - self.started,
                          "active": self.active}
            return {**response, "result": result}
        text = request.get("text")
        if (op != "embed" or set(request) != fields | {"profile", "text"}
                or not isinstance(text, str) or not text.strip()
                or len(text.encode("utf-8")) > client.MAX_QUERY_BYTES):
            return {**response, "error": "invalid-request"}
        if request["profile"] != self.manifest["profile"]:
            return {**response, "error": "incompatible"}
        with self.admission:
            if (self.idle_seconds is not None and not self.active
                    and time.monotonic() - self.last_activity >= self.idle_seconds):
                self.stop.set()
            if self.stop.is_set():
                return {**response, "error": "busy"}
            self.active += 1
        acquired = False
        useful = False
        try:
            acquired = self.inference.acquire(timeout=wire.remaining(deadline))
            if not acquired:
                return {**response, "error": "busy"}
            wire.remaining(deadline)
            try:
                vector = _encode_vector(self.infer, text, self.manifest)
            except Exception:
                return {**response, "error": "inference-failed"}
            wire.remaining(deadline)
            useful = True
            return {**response, "result": {"manifest": self.manifest, "vector": vector}}
        finally:
            if acquired:
                self.inference.release()
            with self.admission:
                self.active -= 1
                if useful:
                    self.last_activity = time.monotonic()

    def drain(self):
        with self.admission:
            self.stop.set()

    def _serve_connection(self, sock, deadline):
        try:
            with sock:
                request, session, deadline = wire.receive_request(sock, self.key, deadline)
                response = self._response(request, deadline)
                if request.get("op") == "stop" and "result" in response:
                    self.drain()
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
                with self.admission:
                    if (self.idle_seconds is not None and not self.active
                            and time.monotonic() - self.last_activity >= self.idle_seconds):
                        self.stop.set()
                        break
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


def _wait_for_owner(pipe_fd):
    if os.name != "nt":
        while os.read(pipe_fd, 4096):
            pass
        return

    # A pending synchronous read on stdin can stall native backend
    # initialization on Windows. Check pipe state without consuming it.
    import ctypes
    from ctypes import wintypes
    import msvcrt

    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    peek.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                     ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    peek.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(pipe_fd)
    while peek(handle, None, 0, None, None, None):
        time.sleep(0.1)


def serve(idle_seconds=None, generation=None, owned_stdin=False):
    stop = threading.Event()
    admission = threading.Lock()
    finished = threading.Event()

    def watch_stdin(lifeline):
        try:
            _wait_for_owner(lifeline)
        finally:
            # The supervisor may already be gone. Let active native work
            # drain when possible, then release this process's OS locks
            # even if its main thread cannot return from the backend.
            deadline = time.monotonic() + OWNER_EOF_DRAIN_SECONDS
            if not admission.acquire(timeout=OWNER_EOF_DRAIN_SECONDS):
                os._exit(0)
            try:
                stop.set()
            finally:
                admission.release()
            if not finished.wait(max(0.0, deadline - time.monotonic())):
                os._exit(0)

    if owned_stdin:
        threading.Thread(
            target=watch_stdin, args=(sys.stdin.fileno(),), daemon=True,
        ).start()
    try:
        with RuntimeDirectory(client.runtime_path(), create=True) as runtime:
            manifest, infer = load_backend()
            embedding_identity.validate_manifest(manifest, manifest["profile"])
            key = secrets.token_bytes(32)
            worker = Worker(manifest, infer, key, generation, idle_seconds, stop, admission)
            if stop.is_set():
                return
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(MAX_CONNECTIONS)
                # Serialize publication against EOF so an observed EOF cannot publish.
                with worker.admission:
                    if stop.is_set():
                        return
                    runtime.publish({"port": listener.getsockname()[1], "secret": key.hex()})
                try:
                    worker.run(listener)
                finally:
                    runtime.remove()
    finally:
        finished.set()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("serve", "status", "stop"))
    parser.add_argument("--idle-seconds", type=float)
    parser.add_argument("--generation")
    parser.add_argument("--owned-stdin", action="store_true")
    args = parser.parse_args(argv)
    action = args.action
    if action != "serve" and (args.idle_seconds is not None or args.generation is not None or args.owned_stdin):
        parser.error("lifecycle options require serve")
    if args.idle_seconds is not None and (not math.isfinite(args.idle_seconds) or args.idle_seconds <= 0):
        parser.error("--idle-seconds must be finite and positive")
    if args.generation is not None and re.fullmatch(r"[0-9a-f]{32}", args.generation) is None:
        parser.error("--generation must be 32 lowercase hexadecimal characters")
    try:
        if action == "serve":
            serve(args.idle_seconds, args.generation, args.owned_stdin)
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
