"""Bounded, credential-safe JSON transport for managed inference providers.

The network operation runs in an owned child: the parent can terminate DNS,
TLS, header and body reads together at a single deadline, without lingering
resolver threads. This module deliberately does not use ambient proxy settings.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import ssl
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

MAX_REQUEST_BYTES = 1_048_576
MAX_RESPONSE_BYTES = 8_388_608
MAX_URL_BYTES = 8192
MAX_TOKEN_BYTES = 8192
MAX_TIMEOUT_MS = 300_000
_MAX_LIVE_REQUESTS = 4
_request_slots = threading.BoundedSemaphore(_MAX_LIVE_REQUESTS)


class RemoteProviderError(RuntimeError):
    """A sanitized transport failure; its message is a fixed category only."""


def _fail(category: str) -> None:
    raise RemoteProviderError(category) from None


def _pairs(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _constant(_value: str) -> None:
    raise ValueError("non-finite number")


def _decode(data: bytes) -> dict:
    value = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs,
                       parse_constant=_constant, parse_float=_finite_float)
    if not isinstance(value, dict):
        raise ValueError("object required")
    return value


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _private_literal(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    networks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                "127.0.0.0/8", "169.254.0.0/16", "::1/128",
                "fc00::/7", "fe80::/10")
    return any(address in ipaddress.ip_network(n) for n in networks)


def _url_parts(url: str, allow_private_http: bool):
    if (not isinstance(url, str) or not url or len(url.encode("utf-8")) > MAX_URL_BYTES
            or any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url):
        raise ValueError("invalid URL")
    parts = urlsplit(url)
    if (parts.scheme not in ("https", "http") or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.fragment or not parts.netloc):
        raise ValueError("invalid URL")
    port = parts.port  # Validate malformed and out-of-range ports.
    if parts.scheme == "http" and (allow_private_http is not True or not _private_literal(parts.hostname)):
        raise ValueError("HTTP not allowed")
    return parts, port


def _exchange(args: dict) -> dict:
    conn = None
    try:
        parts, port = _url_parts(args["url"], args["allow_private_http"])
        if parts.scheme == "https":
            context = ssl.create_default_context(cafile=args["ca_file"])
            conn = http.client.HTTPSConnection(parts.hostname, port=port, context=context)
        else:
            conn = http.client.HTTPConnection(parts.hostname, port=port)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        body = args["body"].encode("utf-8")
        conn.request("POST", path, body=body, headers={
            "Authorization": "Bearer " + args["token"],
            "Content-Type": "application/json", "Accept": "application/json",
            "Accept-Encoding": "identity", "Connection": "close",
        })
        response = conn.getresponse()
        if response.status < 200 or response.status >= 300:
            return {"error": "http_status"}
        lengths = response.headers.get_all("Content-Length", [])
        if len(lengths) > 1:
            return {"error": "invalid_response"}
        if lengths:
            if not lengths[0].isascii() or not lengths[0].isdigit():
                return {"error": "invalid_response"}
            if int(lengths[0]) > MAX_RESPONSE_BYTES:
                return {"error": "response_too_large"}
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            return {"error": "invalid_response"}
        data = response.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            return {"error": "response_too_large"}
        if lengths and len(data) != int(lengths[0]):
            return {"error": "invalid_response"}
        try:
            value = _decode(data)
        except (ValueError, UnicodeError, RecursionError, OverflowError):
            return {"error": "invalid_response"}
        return {"value": value}
    except (OSError, ssl.SSLError, http.client.HTTPException, ValueError, UnicodeError, OverflowError):
        return {"error": "transport_error"}
    finally:
        if conn is not None:
            conn.close()


def request_json(*, url: str, token_env: str, ca_file: str | None,
                 allow_private_http: bool, timeout_ms: int, payload: dict) -> dict:
    """POST one JSON object and return one JSON object, or a safe error category."""
    if not _request_slots.acquire(blocking=False):
        _fail("busy")
    try:
        return _request_json(url=url, token_env=token_env, ca_file=ca_file,
                             allow_private_http=allow_private_http, timeout_ms=timeout_ms,
                             payload=payload)
    finally:
        _request_slots.release()


def _request_json(*, url: str, token_env: str, ca_file: str | None,
                  allow_private_http: bool, timeout_ms: int, payload: dict) -> dict:
    started = time.monotonic()
    try:
        if (type(timeout_ms) is not int or not 1 <= timeout_ms <= MAX_TIMEOUT_MS
                or type(allow_private_http) is not bool
                or not isinstance(token_env, str) or not token_env or len(token_env) > 256
                or (ca_file is not None and (not isinstance(ca_file, str) or not ca_file
                                             or len(ca_file) > 8192))
                or not isinstance(payload, dict)):
            _fail("invalid_request")
        _url_parts(url, allow_private_http)
        token = os.environ.get(token_env)
        if (not token or len(token.encode("utf-8")) > MAX_TOKEN_BYTES
                or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            _fail("invalid_credentials")
        body = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        if len(body.encode("ascii")) > MAX_REQUEST_BYTES:
            _fail("request_too_large")
        _decode(body.encode("ascii"))  # Reject keys that collide after JSON encoding.
        args = json.dumps({"url": url, "token": token, "ca_file": ca_file,
                           "allow_private_http": allow_private_http, "body": body},
                          ensure_ascii=True, separators=(",", ":")).encode("ascii")
    except RemoteProviderError:
        raise
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        _fail("invalid_request")

    deadline = started + timeout_ms / 1000
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        _fail("timeout")
    child = None
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        child = subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "--worker"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, creationflags=flags)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("worker", 0)
        output, _ = child.communicate(args, timeout=remaining)
        if time.monotonic() > deadline:
            _fail("timeout")
        if child.returncode != 0 or len(output) > MAX_RESPONSE_BYTES * 6 + 1024:
            _fail("transport_error")
        result = _decode(output)
        if set(result) == {"value"} and isinstance(result["value"], dict):
            return result["value"]
        if set(result) == {"error"} and result["error"] in {
            "http_status", "transport_error", "invalid_response", "response_too_large"
        }:
            _fail(result["error"])
        _fail("transport_error")
    except subprocess.TimeoutExpired:
        _fail("timeout")
    except RemoteProviderError:
        raise
    except (OSError, ValueError, UnicodeError, RecursionError, OverflowError):
        _fail("transport_error")
    finally:
        if child is not None:
            if child.poll() is None:
                child.kill()
            child.communicate()


def _worker() -> None:
    try:
        data = sys.stdin.buffer.read(MAX_REQUEST_BYTES * 2 + 262144)
        args = _decode(data)
        result = _exchange(args)
        encoded = json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
        sys.stdout.buffer.write(encoded)
    except BaseException:
        sys.stdout.buffer.write(b'{"error":"transport_error"}')


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    _worker()
