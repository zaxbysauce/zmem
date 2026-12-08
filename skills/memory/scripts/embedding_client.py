"""Stdlib-only client for explicitly opted-in recall embedding requests."""
from __future__ import annotations

import os
from pathlib import Path
import queue
import secrets
import socket
import struct
import sys
import threading
import time

import embed_profiles
import embedding_identity
import embedding_protocol as wire
from embedding_runtime_dir import RuntimeDirectory

REQUEST_TIMEOUT = 0.5
MAX_QUERY_BYTES = 16 * 1024
_discovery_slot = threading.BoundedSemaphore(1)


class WorkerError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class WorkerManifestError(WorkerError):
    """An authenticated legacy manifest failed validation or had incompatible identity.

    ``protocol-error`` is retained as the public reason for validation failures.
    """


def runtime_path() -> Path:
    override = os.environ.get("ZMEM_EMBEDDING_WORKER_DIR")
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise WorkerError("unsafe-runtime-directory")
        return path
    return Path.home() / ".zmem-embedding-worker"


def _load_endpoint(deadline: float, directory: Path | None = None) -> tuple[int, bytes]:
    if not _discovery_slot.acquire(blocking=False):
        raise WorkerError("discovery-busy")
    result = queue.Queue(maxsize=1)

    def discover() -> None:
        try:
            with RuntimeDirectory(directory if directory is not None else runtime_path()) as runtime:
                record = runtime.read()
            if not isinstance(record, dict) or set(record) != {"port", "secret"}:
                raise WorkerError("invalid-discovery")
            port = record["port"]
            secret = record["secret"]
            if type(port) is not int or not 1 <= port <= 65535 or not wire.is_nonce(secret):
                raise WorkerError("invalid-discovery")
            discovered = (port, bytes.fromhex(secret))
        except FileNotFoundError:
            discovered = WorkerError("worker-unavailable")
        except WorkerError as exc:
            discovered = exc
        except (OSError, RuntimeError, ValueError):
            discovered = WorkerError("unsafe-runtime-directory")
        except Exception:
            discovered = WorkerError("discovery-failed")
        finally:
            _discovery_slot.release()
        result.put_nowait(discovered)

    try:
        threading.Thread(target=discover, daemon=True).start()
    except BaseException:
        _discovery_slot.release()
        raise
    try:
        record = result.get(timeout=wire.remaining(deadline))
    except queue.Empty as exc:
        raise TimeoutError("embedding worker discovery deadline") from exc
    wire.remaining(deadline)
    if isinstance(record, WorkerError):
        raise record
    return record


def request(op: str, text: str | None = None, *, endpoint: tuple[int, bytes] | None = None,
            deadline: float | None = None):
    request_deadline = time.monotonic() + REQUEST_TIMEOUT
    deadline = request_deadline if deadline is None else min(request_deadline, deadline)
    request_id = secrets.token_hex(16)
    body = {"id": request_id, "op": op}
    try:
        if op in ("embed", "status", "lifecycle-status"):
            profile = embed_profiles.resolve_active_profile()
            body["profile"] = profile
        if op == "embed":
            if not isinstance(text, str) or not text.strip():
                raise WorkerError("invalid-query")
            if len(text.encode("utf-8")) > MAX_QUERY_BYTES:
                raise WorkerError("query-too-large")
            body["text"] = text
        port, key = endpoint if endpoint is not None else _load_endpoint(deadline)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(wire.remaining(deadline))
            sock.connect(("127.0.0.1", port))
            response = wire.exchange(sock, key, body, deadline)
        if response.get("id") != request_id:
            raise WorkerError("response-id-mismatch")
        if set(response) == {"id", "error"}:
            error = response["error"]
            if error in ("busy", "incompatible", "inference-failed", "invalid-request"):
                raise WorkerError(error)
            raise WorkerError("invalid-response")
        if set(response) != {"id", "result"} or not isinstance(response["result"], dict):
            raise WorkerError("invalid-response")
        value = response["result"]
        if op == "embed":
            if set(value) != {"manifest", "vector"}:
                raise WorkerError("invalid-response")
            manifest = embedding_identity.validate_manifest(value["manifest"], profile)
            blob = embedding_identity.decode_vector(value["vector"], manifest["dim"])
            if sys.byteorder != "little" and profile != "fake":
                fmt = f"{manifest['dim']}f"
                blob = struct.pack(fmt, *struct.unpack("<" + fmt, blob))
            wire.remaining(deadline)
            return blob
        if op == "status":
            try:
                value = embedding_identity.validate_manifest(value, profile)
            except wire.ProtocolError as exc:
                raise WorkerManifestError("protocol-error") from exc
        if op == "lifecycle-status":
            if (set(value) != {"manifest", "generation", "worker_pid", "uptime_s", "active"}
                    or not isinstance(value["generation"], str)
                    or len(value["generation"]) != 32
                    or any(ch not in "0123456789abcdef" for ch in value["generation"])
                    or type(value["worker_pid"]) is not int or value["worker_pid"] <= 0
                    or type(value["uptime_s"]) not in (int, float)
                    or not 0 <= value["uptime_s"] < float("inf")
                    or type(value["active"]) is not int or value["active"] < 0):
                raise WorkerError("invalid-response")
            try:
                embedding_identity.validate_manifest(value["manifest"], profile)
            except wire.ProtocolError as exc:
                raise WorkerError("incompatible") from exc
        wire.remaining(deadline)
        return value
    except TimeoutError as exc:
        raise WorkerError("deadline") from exc
    except wire.ProtocolError as exc:
        raise WorkerError("protocol-error") from exc
    except (UnicodeError, embed_profiles.ProfileError) as exc:
        raise WorkerError("invalid-request") from exc
    except OSError as exc:
        raise WorkerError("worker-unavailable") from exc


def embed(text: str) -> bytes | None:
    try:
        blob = request("embed", text)
    except WorkerError as exc:
        print(f"[zmem] embedding-worker=fallback reason={exc.code}", file=sys.stderr)
        return None
    if os.environ.get("ZMEM_EMBEDDING_WORKER_TRACE") == "1":
        print("[zmem] embedding-worker=used", file=sys.stderr)
    return blob


def availability_status() -> dict:
    try:
        manifest = request("status")
    except WorkerError as exc:
        try:
            profile = embed_profiles.resolve_active_profile()
        except embed_profiles.ProfileError:
            profile = ""
        requested = profile or embed_profiles.get_env_raw() or "unknown"
        return {"available": False, "reason": exc.code, "backend": "worker",
                "profile": profile, "requested_profile": requested,
                "dim": embed_profiles.PROFILES.get(profile, {}).get("dim"),
                "effective_lane": "lexical", "lane_reason": exc.code, "models_dir": None}
    return {**manifest, "available": True, "reason": "ok", "models_dir": None,
            "requested_profile": manifest["profile"], "effective_lane": "unverified",
            "lane_reason": "store_not_verified"}
