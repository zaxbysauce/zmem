"""The rules for the principal map, ``ZMEM_MCP_TOKENS_FILE``.

One implementation for three readers: the write engine (``storelib/ops.py``)
decides with it for each batch, the hub (``hermes-plugin/server/auth.py``)
loads no map that it refuses, and ``doctor.py`` reports its problems. The hub's
parser also checks each rule itself, for its own messages and for a checkout
without this file; tests/test_a12_principal_map_agreement.py pins that both
decide alike.

Pure stdlib and no import of zmem code at load time: the hub loads this file by
path from the selected checkout, without the scripts directory on ``sys.path``.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Callable, Optional

# tests/test_t12_fleet_ops_supp.py pins these equal to the hub's own limits.
ALLOWED_FIELDS = frozenset(
    {"principal", "host", "harness", "namespaces", "capabilities", "revoked"})
REQUIRED_FIELDS = frozenset({"principal", "host", "harness"})
MAX_PRINCIPALS = 256
MAX_NAMESPACES = 128
MAX_NS_UTF8_BYTES = 256
MAX_NS_TOTAL_UTF8_BYTES = 8192
PRINCIPAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
MAX_PRINCIPAL_ID_CHARS = 64
MAX_TAG_VALUE_CHARS = 128
ALLOWED_CAPABILITIES = frozenset(
    {"read", "passive", "write", "mutate", "admin"})
MAX_TOKEN_UTF8_BYTES = 4096


def principal_map_problems(
        raw: str,
        is_valid_namespace: Optional[Callable[[object], bool]] = None,
) -> tuple[list[str], int]:
    """Return the problems of a principal map and its number of entries.

    No problems means that the hub loads the map. A rule that is stricter than
    the hub's parser would stop every queued write. Token VALUES never leave
    this function. A token or a namespace that is not valid UTF-8 text raises
    ``UnicodeEncodeError``, a ``ValueError``.

    ``is_valid_namespace`` is the namespace grammar. The default is the one of
    ``schema_meta``.
    """
    if is_valid_namespace is None:
        from schema_meta import is_valid_namespace  # noqa: PLC0415
    problems: list[str] = []
    try:
        obj = json.loads(raw)
    except RecursionError:
        return (["map is nested too deeply to parse (the hub parser would "
                 "refuse it)"], 0)
    except ValueError as exc:
        return ([f"map is not valid JSON ({exc})"], 0)
    if not isinstance(obj, dict):
        return (["map must be a JSON object mapping tokens to principals"], 0)
    if not obj:
        return (["map is empty — a map that authenticates nobody is a "
                 "misconfiguration"], 0)
    allowed = ALLOWED_FIELDS
    required = REQUIRED_FIELDS
    seen_ids: set[str] = set()
    seen_tokens: set[str] = set()
    for token, entry in obj.items():
        if not isinstance(token, str) or not token.strip():
            problems.append("map keys must be non-empty token strings")
            continue
        if len(token.strip().encode("utf-8")) > MAX_TOKEN_UTF8_BYTES:
            problems.append(
                f"a token exceeds {MAX_TOKEN_UTF8_BYTES} UTF-8 bytes")
        norm = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
        if norm in seen_tokens:
            problems.append("duplicate normalized token")
        seen_tokens.add(norm)
        if not isinstance(entry, dict):
            problems.append("entry must be a JSON object")
            continue
        unknown = sorted(set(entry) - allowed)
        if unknown:
            problems.append(f"unknown field(s) {unknown}")
        missing = required - set(entry)
        if missing:
            problems.append(f"missing required field(s) {sorted(missing)}")
        entry_ns_bytes = 0
        pid = entry.get("principal")
        if isinstance(pid, str) and pid.strip():
            pid = pid.strip()
            if pid in seen_ids:
                problems.append(f"duplicate principal id {pid!r}")
            seen_ids.add(pid)
            if (len(pid) > MAX_PRINCIPAL_ID_CHARS
                    or not PRINCIPAL_ID_RE.match(pid)):
                problems.append(
                    f"'principal' must match [A-Za-z0-9][A-Za-z0-9._-]* and "
                    f"be at most {MAX_PRINCIPAL_ID_CHARS} characters")
        elif "principal" in entry:
            problems.append("'principal' must be a non-empty string")
        for field in ("host", "harness"):
            value = entry.get(field)
            if not isinstance(value, str):
                if field in entry:
                    problems.append(
                        f"'{field}' must be a string matching "
                        "[A-Za-z0-9][A-Za-z0-9._-]* (at most "
                        f"{MAX_TAG_VALUE_CHARS} characters)")
            else:
                value = value.strip()
                if (not value
                        or len(value) > MAX_TAG_VALUE_CHARS
                        or not PRINCIPAL_ID_RE.match(value)):
                    problems.append(
                        f"'{field}' must match "
                        "[A-Za-z0-9][A-Za-z0-9._-]* and be at most "
                        f"{MAX_TAG_VALUE_CHARS} characters")
        if not isinstance(entry.get("revoked", False), bool):
            problems.append("'revoked' must be a boolean when present")
        namespaces = entry.get("namespaces")
        if namespaces is not None:
            if (not isinstance(namespaces, list)
                    or not namespaces
                    or not all(isinstance(n, str) for n in namespaces)):
                problems.append(
                    "'namespaces' must be a NON-EMPTY list of strings")
            else:
                if any(not n.strip() for n in namespaces):
                    problems.append("'namespaces' entries must be non-empty")
                if len(namespaces) > MAX_NAMESPACES:
                    problems.append(
                        f"'namespaces' exceeds the maximum of "
                        f"{MAX_NAMESPACES} entries")
                for ns in namespaces:
                    if not is_valid_namespace(ns):
                        problems.append(
                            f"namespace {ns[:40]!r} is not a valid scoped "
                            "namespace (the hub parser would refuse it)")
                    ns_bytes = len(ns.encode("utf-8"))
                    if ns_bytes > MAX_NS_UTF8_BYTES:
                        problems.append(
                            f"a namespace exceeds {MAX_NS_UTF8_BYTES} "
                            "UTF-8 bytes")
                    # The hub counts the normalized names here.
                    entry_ns_bytes += len(ns.strip().encode("utf-8"))
        if entry_ns_bytes > MAX_NS_TOTAL_UTF8_BYTES:
            problems.append(
                f"an entry's namespaces exceed the per-entry aggregate of "
                f"{MAX_NS_TOTAL_UTF8_BYTES} UTF-8 bytes")
        capabilities = entry.get("capabilities")
        if capabilities is not None:
            if (not isinstance(capabilities, list) or not capabilities
                    or not all(isinstance(c, str) for c in capabilities)
                    or any(c not in ALLOWED_CAPABILITIES
                           for c in capabilities)):
                problems.append(
                    "'capabilities' must be a NON-EMPTY list from "
                    + ", ".join(sorted(ALLOWED_CAPABILITIES)))
    if len(obj) > MAX_PRINCIPALS:
        problems.append(
            f"map exceeds the maximum of {MAX_PRINCIPALS} principals")
    return (problems, len(obj))
