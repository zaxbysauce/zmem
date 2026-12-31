"""Read-only list of the memories that carry one tag (issue #727).

A review tool for cleaning up after a bad writer. It never opens the store for
writing, records no access telemetry, and prints no memory content.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import sqlite3
import sys
import unicodedata

from redaction import mask_namespace
from storelib import readonly
from storelib.entity import split_tag_tokens
from storelib.schema import _parse_iso_to_epoch

DISCLAIMER = (
    "Tags are claims by the writer, not proof of who wrote a memory. This list "
    "can be incomplete: queued writes, and writes to a hub without a principal "
    "map, get no host or agent tag; a queued update can keep the tags of the "
    "row it replaced; and a writer that only changed, removed or repeated older "
    "rows is not listed.")
_SINCE_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _tags(value: str) -> list[str]:
    return [token.strip() for token in split_tag_tokens(value)]


def _parse_since(value: str) -> datetime | None:
    """Exactly ``YYYY-MM-DDTHH:MM:SSZ``; strptime alone accepts ``2026-3-1``."""
    try:
        parsed = datetime.strptime(value, _SINCE_FORMAT)
    except ValueError:
        return None
    if parsed.strftime(_SINCE_FORMAT) != value:
        return None
    return parsed.replace(tzinfo=timezone.utc)


def _created(value: object) -> datetime | None:
    """A stored creation time; imported rows may hold other ISO-8601 forms."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _printable(value: object) -> str:
    """Escape control, format (bidi) and line-separator characters."""
    return "".join(
        char.encode("unicode_escape").decode("ascii")
        if unicodedata.category(char)[0] == "C"
        or unicodedata.category(char) in ("Zl", "Zp")
        else char
        for char in str(value))


def writes_by_tag(conn: sqlite3.Connection, tag: str, since: datetime) -> list[dict]:
    """Live and superseded rows with exactly ``tag``, created at or after
    ``since``. A row whose creation time is unreadable is listed, not hidden."""
    stored = conn.execute(
        "SELECT id, namespace, tags, taint, ingestion_ts, superseded_at, "
        "update_of, merged_from, source_ref FROM memory ORDER BY ingestion_ts, id").fetchall()
    until: dict[str, str] = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_expiry'").fetchone():
        until = dict(conn.execute("SELECT memory_id, inject_until FROM memory_expiry"))
    now = datetime.now(timezone.utc).timestamp()
    replaced_by: dict[str, str] = {}
    absorbed_by: dict[str, str] = {}
    for row in stored:
        if row["update_of"]:
            replaced_by[row["update_of"]] = row["id"]
        # An organize summary lists its topic members there; they stay live.
        if (row["source_ref"] or "").startswith("organize:"):
            continue
        for token in (row["merged_from"] or "").split(","):
            absorbed_by[token.strip().removesuffix(":truncated")] = row["id"]
    rows = []
    for row in stored:
        created = _created(row["ingestion_ts"])
        if tag not in _tags(row["tags"]) or (created is not None and created < since):
            continue
        superseded = row["superseded_at"] is not None
        state = "superseded" if superseded else "live"
        # The injection gate's rule: inject_until <= now has lapsed.
        if not superseded and until.get(row["id"]) and (
                _parse_iso_to_epoch(until[row["id"]]) <= now):
            state = "expired"
        rows.append({
            "id": row["id"],
            "namespace": mask_namespace(row["namespace"]),
            "taint": row["taint"],
            "tainted": row["taint"] != "trusted_internal",
            "state": state,
            "created": row["ingestion_ts"],
            "successor": (replaced_by.get(row["id"]) or absorbed_by.get(row["id"])
                          if superseded else None),
        })
    return rows


def _print_text(tag: str, since: str, rows: list[dict]) -> None:
    print(DISCLAIMER)
    print(f"{len(rows)} memories tagged {_printable(tag)} created since {since}")
    print("id\tnamespace\ttaint\tstate\tcreated\tsuccessor")
    for row in rows:
        taint = f"TAINTED:{row['taint']}" if row["tainted"] else row["taint"]
        print("\t".join(_printable(value) for value in (
            row["id"], row["namespace"], taint, row["state"], row["created"],
            row["successor"] or "-")))
    # One per line: get, supersede and invalidate each take one --id.
    print("IDs:")
    for row in rows:
        print(_printable(row["id"]))


def run(args, store_path, assert_compatible, host) -> int:
    since = _parse_since(args.since)
    if since is None:
        print("[zmem] writes-by-tag: --since must be UTC in the form "
              "YYYY-MM-DDTHH:MM:SSZ", file=sys.stderr)
        return 2
    if _tags(args.tag) != [args.tag]:
        print("[zmem] writes-by-tag: --tag must be exactly one tag",
              file=sys.stderr)
        return 2
    handle = None
    try:
        if host is not None:
            host.assert_local_fs(store_path.parent)
        handle = readonly.open_readonly(store_path)
        assert_compatible(handle.conn, store_path)
        rows = writes_by_tag(handle.conn, args.tag, since)
    except FileNotFoundError:
        print(f"[zmem] writes-by-tag: store not found: {store_path}",
              file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        if str(exc).startswith("no such column"):
            exc = (f"{exc}: this store has an older schema and must be "
                   "upgraded first: stop all zmem sessions, copy the store "
                   "file and its -wal file, then run `store.py init`")
        print(f"[zmem] writes-by-tag: {exc}", file=sys.stderr)
        return 2
    finally:
        if handle is not None:
            handle.close()
    if args.json:
        print(json.dumps({"disclaimer": DISCLAIMER, "tag": args.tag,
                          "since": args.since, "rows": rows,
                          "ids": [row["id"] for row in rows]}))
    else:
        _print_text(args.tag, args.since, rows)
    return 0
