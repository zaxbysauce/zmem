"""Bounded authenticated framing for the local embedding worker."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import struct
import time

MAX_FRAME = 128 * 1024
VERSION = 1


class ProtocolError(RuntimeError):
    """The peer failed a framing, deadline, or authentication check."""


def remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0 or not math.isfinite(left):
        raise TimeoutError("embedding worker deadline")
    return left


def _json_bytes(value) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False,
                          sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ProtocolError("invalid JSON value") from exc


def _object_pairs(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ProtocolError("duplicate JSON key")
    return obj


def _invalid_constant(_value):
    raise ProtocolError("non-finite JSON constant")


def _receive(sock, size: int, deadline: float) -> bytes:
    data = bytearray()
    while len(data) < size:
        sock.settimeout(remaining(deadline))
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ProtocolError("incomplete frame")
        data.extend(chunk)
    return bytes(data)


def read_frame(sock, deadline: float) -> dict:
    (size,) = struct.unpack("!I", _receive(sock, 4, deadline))
    if not 0 < size <= MAX_FRAME:
        raise ProtocolError("invalid frame size")
    try:
        frame = json.loads(_receive(sock, size, deadline).decode("utf-8"),
                           object_pairs_hook=_object_pairs,
                           parse_constant=_invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("invalid JSON frame") from exc
    if not isinstance(frame, dict):
        raise ProtocolError("expected object frame")
    return frame


def write_frame(sock, frame: dict, deadline: float) -> None:
    payload = _json_bytes(frame)
    if not 0 < len(payload) <= MAX_FRAME:
        raise ProtocolError("invalid frame size")
    sock.settimeout(remaining(deadline))
    sock.sendall(struct.pack("!I", len(payload)) + payload)


def is_nonce(value) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(ch in "0123456789abcdef" for ch in value))


def tag(key: bytes, role: str, client_nonce: str, server_nonce: str, body) -> str:
    signed = _json_bytes([VERSION, role, client_nonce, server_nonce, body])
    return hmac.new(key, signed, hashlib.sha256).hexdigest()


def _authenticated(frame, key, role, client_nonce, server_nonce):
    body = frame.get("body")
    auth = frame.get("auth")
    if (set(frame) != {"body", "auth"} or not isinstance(body, dict)
            or not is_nonce(auth)
            or not hmac.compare_digest(tag(key, role, client_nonce, server_nonce, body), auth)):
        raise ProtocolError("authentication failed")
    return body


def exchange(sock, key: bytes, request: dict, deadline: float) -> dict:
    client_nonce = secrets.token_hex(32)
    write_frame(sock, {"nonce": client_nonce}, deadline)
    challenge = read_frame(sock, deadline)
    server_nonce = challenge.get("nonce")
    proof = challenge.get("auth")
    if (set(challenge) != {"nonce", "auth"} or not is_nonce(server_nonce)
            or not is_nonce(proof) or not hmac.compare_digest(
                tag(key, "server", client_nonce, server_nonce, None), proof)):
        raise ProtocolError("worker authentication failed")
    request = {**request, "deadline": deadline}
    write_frame(sock, {"body": request,
                       "auth": tag(key, "request", client_nonce, server_nonce, request)}, deadline)
    response = _authenticated(read_frame(sock, deadline), key, "response",
                              client_nonce, server_nonce)
    remaining(deadline)
    return response


def receive_request(sock, key: bytes, deadline: float):
    hello = read_frame(sock, deadline)
    client_nonce = hello.get("nonce")
    if set(hello) != {"nonce"} or not is_nonce(client_nonce):
        raise ProtocolError("invalid client challenge")
    server_nonce = secrets.token_hex(32)
    write_frame(sock, {"nonce": server_nonce,
                       "auth": tag(key, "server", client_nonce, server_nonce, None)}, deadline)
    request = _authenticated(read_frame(sock, deadline), key, "request",
                             client_nonce, server_nonce)
    requested = request.get("deadline")
    if type(requested) not in (float, int) or requested <= 0:
        raise ProtocolError("invalid request deadline")
    deadline = min(requested, deadline)
    remaining(deadline)
    return request, (key, client_nonce, server_nonce), deadline


def send_response(sock, session, body: dict, deadline: float) -> None:
    key, client_nonce, server_nonce = session
    write_frame(sock, {"body": body,
                       "auth": tag(key, "response", client_nonce, server_nonce, body)}, deadline)
