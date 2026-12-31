"""Read-only advice for a PostgreSQL cutover and for a restore (issue #631).

``cutover plan`` shows what is missing before a PostgreSQL hub can replace a
SQLite one. ``cutover compare`` compares a restore candidate, ID by ID, with a
manifest of the source at a stated cut. Neither command changes a store, a
database or the routing, and neither one approves a switch.

The operator names every input. A PostgreSQL input is the name of a libpq
service, so no connection string reaches the command line. Reasons are fixed
texts: the text of a driver, SQLite or argparse error can hold a path, a host
or a secret, so it is never printed. The manifest holds IDs, times and digests,
but no memory text. The report shows at most ``MAX_IDS`` IDs of each kind. An ID
that is not a UUID is replaced by a digest in the manifest and in the report,
because an import can bring any text.
"""
from __future__ import annotations

import collections
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid

MANIFEST_VERSION = 1
REPORT_VERSION = 1
MAX_IDS = 20
MAX_RECORDS = 100_000
MAX_MANIFEST_AGE_S = 24 * 3600

_DIGEST_LABEL_RE = re.compile(r"sha256:[0-9a-f]{32}")
_SERVICE_RE = re.compile(r"pg-service:([A-Za-z0-9_.-]{1,64})")
# The rule of mcp_server.main(): both settings select PostgreSQL, none SQLite.
_HUB_SETTINGS = ("ZMEM_MCP_POSTGRES_PASSIVE_CONNINFO",
                 "ZMEM_MCP_POSTGRES_WRITER_CONNINFO")
_ROLES = ("zmem_passive_grant_admin", "zmem_passive_owner",
          "zmem_passive_runtime", "zmem_passive_writer")
# Script, the function that shows it was applied, optional. The order counts.
# The expiry script only replaces a function, so its body is examined.
_MIGRATIONS = (
    ("postgres_passive_v1.sql", "reserve_v1", False),
    ("postgres_passive_projection_v1.sql", "snapshot_page_v1", False),
    ("postgres_passive_session_v1.sql", "bind_session_v1", False),
    ("postgres_passive_write_v1.sql", "create_memory_v1", False),
    ("postgres_passive_recent_v1.sql", "recent_v1", False),
    ("postgres_passive_add_v1.sql", "finish_add_v1", False),
    ("postgres_passive_add_expiry_v1.sql", "add_expiry", False),
    ("postgres_passive_capture_outcome_v1.sql", "resolve_add_v1", True),
    ("postgres_embedding_census_v1.sql", "embedding_census_v1", True),
)

_CONDITIONS = {
    "active_backend_misconfigured":
        "only one of the two PostgreSQL connection settings is set; a hub with "
        "these settings does not start",
    "authority_changed":
        "the candidate has another authority instance than the source, so it is "
        "not a restore of that source and open operation handles cannot settle",
    "backend_mismatch":
        "source and candidate use different backends; no conversion exists",
    "candidate_is_the_source":
        "the candidate is the store or database that the manifest was read from",
    "candidate_incomplete": "the candidate could not be read completely",
    "capabilities_differ":
        "source and candidate differ in schema objects, grants or roles",
    "confirmed_loss":
        "records from before the cut are missing in the candidate",
    "grants_missing": "no principal has a grant in the target database",
    "import_unavailable":
        "the source holds records, and no import from SQLite to PostgreSQL exists",
    "in_flight_work":
        "the source has queued or reserved work that is not settled",
    "in_flight_unknown": "the queued work of a store could not be counted",
    "migrations_missing": "required migrations are not found in the target",
    "postgres_driver_missing":
        "the psycopg driver is not installed for this Python",
    "roles_missing": "one or more of the four database roles do not exist",
    "schema_not_current":
        "the SQLite schema is older than this client; upgrade a copy first",
    "schema_unsupported": "the SQLite schema is newer than this client",
    "source_incomplete": "the source could not be read completely",
    "source_manifest_before_cut":
        "the manifest was made before the cut, so it does not cover the cut",
    "source_manifest_damaged":
        "the source manifest is incomplete, changed or not a manifest",
    "source_manifest_stale":
        "the manifest is more than 24 hours away from the present time",
    "source_manifest_unsupported":
        "the source manifest has another format version",
    "source_not_active":
        "the settings of this process select another backend than the source",
    "target_incomplete": "the target database could not be read completely",
    "target_is_a_standby":
        "the target database is in recovery, so it cannot take writes",
    "target_not_named": "no target database was named, so nothing was checked",
    "too_many_records":
        f"more than {MAX_RECORDS} records of one kind; the comparison is not "
        "complete",
    "uncertain_work":
        "work at or after the cut is in doubt; settle or accept it by hand",
    "unexpected_differences":
        "the candidate differs from the source before the cut",
}
_LIMITS = (
    "This report is advice. It approves nothing and changes no routing.",
    "A dump or restore of a drained store does not prove active failover.",
    "Queued work is counted only beside a named SQLite store file.",
)
_NOT_CHECKED = (
    "whether writers are stopped", "free disk space", "stored vectors",
    "entity names", "belief heads", "episode, training and page records",
    "delivery reservations of a SQLite hub", "a running hub",
)


class _Blocked(Exception):
    """One input could not be read; the argument is a key of _CONDITIONS."""


def _invalid(text: str):
    print(f"[zmem] cutover: invalid input: {text}", file=sys.stderr)
    sys.exit(2)


# -- command line -----------------------------------------------------------

def _private(parser):
    """argparse errors repeat the argument, which can be a connection string."""
    accept_all = parser.parse_known_args

    def _refuse_extras(args=None, namespace=None):
        known, extras = accept_all(args, namespace)
        if extras:
            _invalid("unknown or missing arguments; see cutover --help")
        return known, extras

    parser.parse_known_args = _refuse_extras
    parser.error = lambda _message: _invalid(
        "unknown or missing arguments; see cutover --help")
    return parser


def add_arguments(add_parser) -> None:
    group = _private(add_parser(
        "cutover", help="preview a PostgreSQL cutover or compare a restore "
                        "(read-only advice; never switches a store)"))
    actions = group.add_subparsers(dest="cutover_action", required=True)
    plan = _private(actions.add_parser(
        "plan", help="list steps, prerequisites, blockers and the way back"))
    plan.add_argument("--source", required=True, metavar="STORE|pg-service:NAME",
                      help="the store that serves now")
    plan.add_argument("--target", metavar="pg-service:NAME",
                      help="the PostgreSQL database to examine")
    plan.add_argument("--manifest-out", metavar="FILE",
                      help="also write the state manifest of the source to this "
                           "new file, for a later compare")
    compare = _private(actions.add_parser(
        "compare", help="compare a restore candidate with a source manifest"))
    compare.add_argument("--manifest", required=True, metavar="FILE",
                         help="the file that plan --manifest-out wrote")
    compare.add_argument("--candidate", required=True,
                         metavar="STORE|pg-service:NAME", help="the restored store")
    compare.add_argument("--cut", required=True, metavar="YYYY-MM-DDTHH:MM:SSZ",
                         help="the UTC time up to which the restore must be complete")


def _endpoint(value: str, name: str):
    """Return ("postgresql", service) or ("sqlite", path) for one argument."""
    service = _SERVICE_RE.fullmatch(value)
    if service:
        return "postgresql", service.group(1)
    from storelib.schema import _host

    try:
        path = Path(value).resolve(strict=True)
        if not path.is_file():
            raise ValueError
        if _host is not None:
            _host.assert_local_fs(path.parent)
    except (OSError, RuntimeError, ValueError):
        _invalid(f"{name} is not a local store file or pg-service:NAME")
    return "sqlite", path


# -- state of one store -----------------------------------------------------

def _digest(value) -> str:
    text = json.dumps(value, separators=(",", ":"), default=repr)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _label(value: str) -> str:
    """A UUID as it is, any other text as a digest. A label stays the same."""
    try:
        if str(uuid.UUID(value)) == value:
            return value
    except ValueError:
        pass
    if _DIGEST_LABEL_RE.fullmatch(value):
        return value
    return "sha256:" + hashlib.sha256(
        value.encode("utf-8", "replace")).hexdigest()[:32]


def _epoch(*values) -> float | None:
    """The latest readable time of the arguments, or None."""
    from storelib.tag_review import _created

    known = []
    for value in values:
        if isinstance(value, (int, float)):
            known.append(float(value))
        elif value and (parsed := _created(value)) is not None:
            known.append(parsed.timestamp())
    return max(known, default=None)


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bounded(rows):
    for count, row in enumerate(rows, 1):
        if count > MAX_RECORDS:
            raise _Blocked("too_many_records")
        yield row


def _queued_operations(store: Path) -> int | None:
    from fleet import opqueue

    count = 0
    try:
        for path in opqueue._store_queue_dir(store).glob("ops-*.jsonl"):  # noqa: SLF001
            if path.name.endswith((".expired.jsonl", ".refused.jsonl")):
                continue
            entries, torn = opqueue._read_file(path, strict=True)  # noqa: SLF001
            if torn:
                return None
            count += sum(entry.get("status") == "pending" for entry in entries)
    except OSError:
        return None
    return count


def _queued_captures(store: Path) -> int | None:
    """Count without capture_backlog.status(), which opens the live queue file
    and so can leave files beside it."""
    from storelib import capture_backlog, readonly

    folder = capture_backlog._queue_directory(  # noqa: SLF001
        {"path": os.path.normcase(os.path.realpath(store))})
    handle = None
    try:
        if not (folder / "queue.sqlite3").exists():
            return 0
        handle = readonly.open_readonly(
            folder / "queue.sqlite3", pin_snapshot=True, copy_quiet_wal=True)
        if not (folder / "queue.ready").exists() and not handle.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='captures'").fetchone():
            return 0  # the first open was interrupted before it took work
        return handle.conn.execute(
            "SELECT count(*) FROM captures WHERE state NOT IN "
            "('applied','discarded')").fetchone()[0]
    except (OSError, RuntimeError, sqlite3.Error):
        return None
    finally:
        if handle is not None:
            handle.close()


# Per memory: the table, its memory column, the other columns, a time column.
_SQLITE_LINEAGE = (
    ("memory_link", "src_id", "dst_id, relation", "created_at"),
    ("memory_entity", "memory_id", "entity_id, role", "NULL"),
    ("memory_evidence", "memory_id", "evidence_id", "NULL"),
    ("episode_memory", "memory_id", "episode_id", "added_at"),
    ("contradiction_authority", "a", "b, state", "NULL"),
)


def _sqlite_state(path: Path) -> dict:
    """Read one store in one snapshot, without a file beside it."""
    from storelib import readonly, schema
    from storelib.generation import INCARNATION_KEY

    captured_at = time.time()
    handle = readonly.open_readonly(path, pin_snapshot=True, copy_quiet_wal=True)
    try:
        conn = handle.conn
        conn.execute("BEGIN")
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        version = int(meta[schema.SCHEMA_VERSION_KEY])
        if version != schema.SUPPORTED_SCHEMA_VERSION:
            raise _Blocked("schema_unsupported"
                           if version > schema.SUPPORTED_SCHEMA_VERSION
                           else "schema_not_current")
        objects = conn.execute("SELECT type, name FROM sqlite_master "
                               "WHERE type IN ('table','trigger')").fetchall()
        tables = {name for kind, name in objects if kind == "table"}
        lineage = collections.defaultdict(hashlib.sha256)
        changed: dict = {}
        for table, key, columns, changed_at in _SQLITE_LINEAGE:
            if table not in tables:
                continue
            for item in conn.execute(
                    f"SELECT {key}, {changed_at}, {columns} FROM {table} "
                    f"ORDER BY {key}, {columns}"):
                lineage[item[0]].update(
                    _digest([table, *item[2:]]).encode("ascii"))
                changed[item[0]] = _epoch(changed.get(item[0]), item[1])
        records = {}
        for row in _bounded(conn.execute(
                "SELECT m.*, o.occurred_start, o.occurred_end, o.mentioned_at, "
                "e.inject_until, e.expiry_class FROM memory m "
                "LEFT JOIN memory_occurrence o ON o.memory_id = m.id "
                "LEFT JOIN memory_expiry e ON e.memory_id = m.id")):
            lineage[row["id"]].update(_digest([row[name] for name in (
                "superseded_at", "valid_until", "update_of", "merged_from",
            )]).encode("ascii"))
            records[_label(str(row["id"]))] = [
                _epoch(row["ingestion_ts"]),
                _epoch(changed.get(row["id"]), row["superseded_at"]),
                _epoch(row["last_retrieved"], row["last_surfaced"]),
                _digest([row[name] for name in (
                    "namespace", "type", "content", "source_ref", "source_hash",
                    "valid_from", "ingestion_ts", "occurred_start",
                    "occurred_end", "mentioned_at")]),
                lineage[row["id"]].hexdigest()[:32],
                _digest([row[name] for name in (
                    "retrieval_count", "surfaced_count", "applied_count",
                    "violated_count", "confidence", "signal", "tags",
                    "trust_score", "taint", "inject_until", "expiry_class")]),
            ]
        receipts = {
            _digest([row["op_id"], row["principal"]]):
                [_epoch(row["applied_at"]),
                 _digest([row["status"], row["canonical_id"]])]
            for row in _bounded(conn.execute("SELECT * FROM applied_ops"))}
        embedded = conn.execute("SELECT EXISTS(SELECT 1 FROM memory "
                                "WHERE embedding IS NOT NULL)").fetchone()[0]
    finally:
        handle.close()
    return {
        "backend": "sqlite",
        "captured_at": captured_at,
        # A restore onto the same path gets a new incarnation.
        "endpoint": _digest([str(path), meta.get(INCARNATION_KEY, "")]),
        "authority": None,
        "bytes": path.stat().st_size,
        "capabilities": {
            "schema_version": version, "embeddings": bool(embedded),
            **{f"{kind}:{name}": True for kind, name in objects}},
        "in_flight": {"fleet_operations": _queued_operations(path),
                      "captures": _queued_captures(path)},
        "records": records,
        "receipts": receipts,
    }


def _pg_digest(expression: str) -> str:
    """The server makes the digest, so no memory text leaves the database."""
    return f"left(encode(sha256(convert_to(({expression})::text, 'UTF8')), 'hex'), 32)"


def _pg_fields(names) -> str:
    return ", ".join(f"m.projection->'{name}'" for name in names)


_PG_IDENTITY = ("type", "source_ref", "source_hash", "valid_from", "ingestion_ts")
_PG_LINEAGE = ("superseded_at", "valid_until", "update_of", "merged_from")
_PG_SHAPE = """
SELECT jsonb_build_object(
  'primary', NOT pg_is_in_recovery(),
  'endpoint', """ + _pg_digest("""jsonb_build_array(pg_postmaster_start_time(),
      (SELECT oid::text FROM pg_database WHERE datname = current_database()))""") + """,
  'bytes', pg_database_size(current_database()),
  'roles', (SELECT coalesce(jsonb_agg(rolname), '[]') FROM pg_roles
            WHERE rolname = ANY(%s::text[])),
  'tables', (SELECT coalesce(jsonb_agg(c.relname), '[]') FROM pg_class c
             JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'zmem_passive' AND c.relkind = 'r'),
  'triggers', (SELECT coalesce(jsonb_agg(t.tgname), '[]') FROM pg_trigger t
               JOIN pg_class c ON c.oid = t.tgrelid
               JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE n.nspname = 'zmem_passive' AND NOT t.tgisinternal
                 AND t.tgenabled <> 'D'),
  'add_expiry', EXISTS (SELECT FROM pg_proc p
                        JOIN pg_namespace n ON n.oid = p.pronamespace
                        WHERE n.nspname = 'zmem_passive'
                          AND p.proname = 'add_candidates_v1'
                          AND position('AS expiring' IN p.prosrc) > 0),
  'routines', (SELECT coalesce(jsonb_object_agg(f.proname, f.digest), '{}') FROM (
      SELECT p.proname, """ + _pg_digest("""jsonb_agg(jsonb_build_array(
        pg_get_function_identity_arguments(p.oid), p.prosrc, p.prosecdef, (
          SELECT jsonb_agg(r.rolname ORDER BY r.rolname)
          FROM aclexplode(p.proacl) a JOIN pg_roles r ON r.oid = a.grantee
          WHERE a.privilege_type = 'EXECUTE'
            AND r.rolname = ANY(%s::text[])))
        ORDER BY pg_get_function_identity_arguments(p.oid) COLLATE "C")""") + """ AS digest
      FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
      WHERE n.nspname = 'zmem_passive' GROUP BY p.proname) f)
)"""
_PG_AUTHORITY = """
SELECT jsonb_build_object(
  'instance', (SELECT instance_id FROM zmem_passive.authority),
  'generation', (SELECT generation FROM zmem_passive.authority),
  'grant_count', (SELECT count(*) FROM zmem_passive.principal_grant
                  WHERE NOT revoked),
  'grants', (SELECT """ + _pg_digest("""coalesce(jsonb_agg(jsonb_build_array(
      principal_id, namespaces, revoked, epoch)
      ORDER BY principal_id COLLATE "C"), '[]')""") + """
             FROM zmem_passive.principal_grant),
  'embeddings', EXISTS (SELECT FROM zmem_passive.memory
                        WHERE add_embedding IS NOT NULL),
  'reservations', (SELECT count(*) FROM zmem_passive.reservation r
                   WHERE r.expires_at > now() AND NOT EXISTS (
                     SELECT FROM zmem_passive.ack_receipt a
                     WHERE a.reservation_id = r.id))
)"""
_PG_RECORDS = """
SELECT m.id::text,
  m.projection->>'ingestion_ts',
  (SELECT extract(epoch FROM max(l.created_at))::float8
     FROM zmem_passive.memory_link l WHERE l.src_id = m.id),
  m.projection->>'superseded_at',
  extract(epoch FROM m.last_surfaced)::float8,
  m.projection->>'last_retrieved',
  """ + _pg_digest("jsonb_build_array(m.namespace, m.content, "
                   + _pg_fields(_PG_IDENTITY) + ")") + """,
  """ + _pg_digest("jsonb_build_array(m.superseded, " + _pg_fields(_PG_LINEAGE) + """,
      (SELECT jsonb_agg(jsonb_build_array(l.dst_id, l.relation)
                        ORDER BY l.dst_id, l.relation COLLATE "C")
         FROM zmem_passive.memory_link l WHERE l.src_id = m.id),
      (SELECT jsonb_agg(jsonb_build_array(e.entity_id, e.role) ORDER BY e.entity_id)
         FROM zmem_passive.memory_entity e WHERE e.memory_id = m.id),
      (SELECT jsonb_agg(v.evidence_id ORDER BY v.evidence_id)
         FROM zmem_passive.memory_evidence v WHERE v.memory_id = m.id),
      (SELECT jsonb_agg(jsonb_build_array(c.b, c.state) ORDER BY c.b)
         FROM zmem_passive.contradiction_authority c WHERE c.a = m.id))""") + """,
  """ + _pg_digest("""jsonb_build_array(m.surfaced_count,
      extract(epoch FROM m.expires_at), m.projection - %s::text[])""") + """
FROM zmem_passive.memory m LIMIT %s"""
_PG_RECEIPTS = ("SELECT " + _pg_digest("jsonb_build_array(principal_id, operation_id, "
                                       "authority_instance)")
                + ", extract(epoch FROM created_at)::float8, "
                + _pg_digest("jsonb_build_array(outcome, memory_id, "
                             "encode(payload_hash, 'hex'))")
                + " FROM zmem_passive.write_receipt LIMIT %s")


def _postgres_state(service: str) -> dict:
    """Read one authority in one read-only snapshot, digests made by the server."""
    try:
        import psycopg
    except ImportError:
        raise _Blocked("postgres_driver_missing") from None

    captured_at = time.time()
    conn = psycopg.connect(
        service=service, sslmode="verify-full", gssencmode="disable",
        connect_timeout=5, application_name="zmem-cutover",
        options="-c default_transaction_read_only=on -c statement_timeout=60000 "
                "-c lock_timeout=2000 -c TimeZone=UTC -c search_path=pg_catalog")
    try:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        shape = conn.execute(_PG_SHAPE, (list(_ROLES), list(_ROLES))).fetchone()[0]
        found = {name for name, marker, _ in _MIGRATIONS
                 if marker in shape["routines"] or shape.get(marker) is True}
        state = {
            "backend": "postgresql",
            "captured_at": captured_at,
            "endpoint": shape["endpoint"],
            "authority": None,
            "bytes": shape["bytes"],
            "capabilities": {
                "primary": shape["primary"],
                **{f"role:{name}": True for name in shape["roles"]},
                **{f"table:{name}": True for name in shape["tables"]},
                **{f"trigger:{name}": True for name in shape["triggers"]},
                **{f"routine:{name}": value
                   for name, value in shape["routines"].items()}},
            "in_flight": {},
            "records": {},
            "receipts": {},
            "migrations": sorted(found),
            "grant_count": 0,
        }
        if not {name for name, _, optional in _MIGRATIONS if not optional} <= found:
            return state
        authority = conn.execute(_PG_AUTHORITY).fetchone()[0]
        left_out = [*_PG_IDENTITY, *_PG_LINEAGE, "last_retrieved",
                    "embedding", "embedding_model", "embedded_at"]
        state["authority"] = authority["instance"]
        state["grant_count"] = authority["grant_count"]
        state["in_flight"] = {"reservations": authority["reservations"]}
        state["capabilities"].update(
            generation=authority["generation"], grants=authority["grants"],
            embeddings=authority["embeddings"])
        state["records"] = {
            row[0]: [_epoch(row[1]), _epoch(row[2], row[3]), _epoch(row[4], row[5]),
                     *row[6:9]]
            for row in _bounded(conn.execute(
                _PG_RECORDS, (left_out, MAX_RECORDS + 1)).fetchall())}
        state["receipts"] = {
            row[0]: [row[1], row[2]] for row in _bounded(conn.execute(
                _PG_RECEIPTS, (MAX_RECORDS + 1,)).fetchall())}
        return state
    finally:
        conn.close()


def _state(endpoint, incomplete: str) -> dict:
    backend, where = endpoint
    try:
        return _sqlite_state(where) if backend == "sqlite" else _postgres_state(where)
    except _Blocked:
        raise
    except Exception:  # noqa: BLE001 - driver errors name hosts, users and paths
        raise _Blocked(incomplete) from None


# -- manifest ---------------------------------------------------------------

def _seal(state: dict) -> str:
    return hashlib.sha256(json.dumps(
        state, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _write_manifest(file, state: dict) -> None:
    with file:
        json.dump({"kind": "zmem-state-manifest", "version": MANIFEST_VERSION,
                   "sha256": _seal(state), "state": state}, file,
                  sort_keys=True, separators=(",", ":"))


def _read_manifest(value: str) -> dict:
    try:
        text = Path(value).read_bytes()
    except (OSError, ValueError):
        _invalid("--manifest is not a readable file")
    try:
        manifest = json.loads(text)
        if manifest["kind"] != "zmem-state-manifest":
            raise ValueError
        if manifest["version"] != MANIFEST_VERSION:
            raise _Blocked("source_manifest_unsupported")
        if manifest["sha256"] != _seal(manifest["state"]):
            raise ValueError
        return manifest["state"]
    except (KeyError, RecursionError, TypeError, ValueError):
        raise _Blocked("source_manifest_damaged") from None


# -- reports ----------------------------------------------------------------

def _listing(ids: list) -> dict:
    return {"total": len(ids), "ids": [_label(value) for value in sorted(ids)[:MAX_IDS]],
            "truncated": len(ids) > MAX_IDS}


def _summary(state: dict) -> dict:
    return {"backend": state["backend"], "captured_at": _iso(state["captured_at"]),
            "bytes": state["bytes"], "records": len(state["records"]),
            "in_flight": state["in_flight"]}


def _in_flight(state: dict) -> str | None:
    counts = state["in_flight"].values()
    if None in counts:
        return "in_flight_unknown"
    return "in_flight_work" if any(counts) else None


def _report(name: str, blocking: list, **parts) -> int:
    blocking = list(dict.fromkeys(blocking))
    print(json.dumps({
        "report": name, "report_version": REPORT_VERSION, "advisory": True,
        **parts,
        "decision": {
            "result": "blocked" if blocking else "ready",
            "blocking": [{"condition": item, "detail": _CONDITIONS[item]}
                         for item in blocking]},
        "limits": _LIMITS, "not_checked": _NOT_CHECKED,
    }, indent=2))
    return 1 if blocking else 0


def _active_backend() -> str:
    present = [bool(os.environ.get(name, "").strip()) for name in _HUB_SETTINGS]
    if all(present):
        return "postgresql"
    return "misconfigured" if any(present) else "sqlite"


def _steps(database: dict | None, active: str) -> list:
    """The supported steps in order. A manual step cannot be seen from here."""
    def _found(value):
        return "unknown" if database is None else "found" if value else "missing"

    roles = database is not None and all(
        f"role:{name}" in database["capabilities"] for name in _ROLES)
    steps = [
        ("stop_writers_and_drain_queues", "manual", False),
        ("back_up_the_source", "manual", False),
        ("create_database_roles", _found(roles), False),
        *((f"apply {name}",
           _found(database is not None and name in database["migrations"]), optional)
          for name, _, optional in _MIGRATIONS),
        ("grant_principals", _found(database is not None and database["grant_count"]),
         False),
        ("set_both_postgres_connection_settings_and_restart_the_hub",
         "found" if active == "postgresql" else "missing", False),
        ("verify_hello_and_tool_discovery", "manual", False),
    ]
    return [{"order": order, "step": step, "state": state, "optional": optional}
            for order, (step, state, optional) in enumerate(steps, 1)]


def _plan(args) -> int:
    source_at = _endpoint(args.source, "--source")
    target_at = None
    if args.target is not None:
        if source_at[0] == "postgresql":
            _invalid("--target needs a SQLite store as --source")
        target_at = _endpoint(args.target, "--target")
        if target_at[0] != "postgresql":
            _invalid("--target must be pg-service:NAME")
    if args.manifest_out is not None:
        _check_new_file(args.manifest_out)

    active = _active_backend()
    blocking = []
    if active == "misconfigured":
        blocking.append("active_backend_misconfigured")
    elif active != source_at[0]:
        blocking.append("source_not_active")
    source = target = None
    try:
        source = _state(source_at, "source_incomplete")
    except _Blocked as exc:
        blocking.append(str(exc))
    if source_at[0] == "postgresql":
        target = source
    elif target_at is None:
        blocking.append("target_not_named")
    else:
        try:
            target = _state(target_at, "target_incomplete")
        except _Blocked as exc:
            blocking.append(str(exc))

    if source is not None:
        if source["backend"] == "sqlite" and source["records"]:
            blocking.append("import_unavailable")
        if (waiting := _in_flight(source)):
            blocking.append(waiting)
    steps = _steps(target, active)
    if target is not None:
        if not target["capabilities"]["primary"]:
            blocking.append("target_is_a_standby")
        missing = {item["step"] for item in steps
                   if item["state"] == "missing" and not item["optional"]}
        if "create_database_roles" in missing:
            blocking.append("roles_missing")
        if any(step.startswith("apply ") for step in missing):
            blocking.append("migrations_missing")
        elif "grant_principals" in missing:
            blocking.append("grants_missing")

    written = False
    if args.manifest_out is not None:
        complete = source is not None and (
            source["backend"] == "sqlite" or source["authority"] is not None)
        written = complete and _save(args.manifest_out, source)
    return _report(
        "cutover-plan", blocking,
        default_backend="sqlite",
        active_backend={"backend": active, "basis": "settings of this process"},
        source=source and _summary(source),
        target=target and _summary(target),
        steps=steps,
        unavailable_conversions=[
            {"from": "sqlite", "to": "postgresql", "reason": "no import exists"},
            {"from": "postgresql", "to": "sqlite", "reason": "no export exists"}],
        reversal=[
            "before the switch: change nothing; the source keeps serving",
            "after the switch: unset both PostgreSQL connection settings and "
            "restart the hub on the unchanged SQLite store",
            "writes that PostgreSQL accepted stay there; no conversion brings "
            "them back",
            "to remove an applied migration, restore the database backup made "
            "before it"],
        manifest_written=written)


def _check_new_file(value: str) -> None:
    """Refuse a bad name before the store is read, which can take long."""
    if value.endswith(("-wal", "-shm", "-journal")):
        _invalid("--manifest-out must not have the name of a SQLite side file")
    try:
        usable = Path(value).parent.is_dir() and not os.path.lexists(value)
    except (OSError, ValueError):
        usable = False
    if not usable:
        _invalid("--manifest-out must be a new file in an existing folder")


def _save(value: str, state: dict) -> bool:
    """Write a new private file. An existing file is never replaced."""
    try:
        file = os.fdopen(os.open(
            value, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8")
    except (OSError, ValueError):
        _invalid("--manifest-out must be a new file in an existing folder")
    try:
        _write_manifest(file, state)
    except OSError:
        os.unlink(value)
        _invalid("--manifest-out could not be written")
    return True


def _differences(source: dict, candidate: dict, cut: float) -> tuple[dict, dict]:
    """Compare by ID. A difference is uncertain when a time on either side puts
    it at or after the cut (stored times have whole seconds)."""
    kinds = ("missing", "extra", "identity", "lineage", "credits", "pending_work")
    unexpected = {kind: [] for kind in kinds}
    uncertain = {kind: [] for kind in kinds}

    def _file(kind, key, *times):
        late = any(at is not None and at >= cut for at in times)
        (uncertain if late else unexpected)[kind].append(key)

    ours, theirs = source["records"], candidate["records"]
    for key in ours.keys() | theirs.keys():
        if key not in theirs:
            _file("missing", key, ours[key][0])
        elif key not in ours:
            _file("extra", key, theirs[key][0])
        else:
            for index, kind in enumerate(("identity", "lineage", "credits")):
                if ours[key][3 + index] != theirs[key][3 + index]:
                    _file(kind, key, ours[key][index], theirs[key][index])
    ours, theirs = source["receipts"], candidate["receipts"]
    for key in ours.keys() | theirs.keys():
        mine, other = ours.get(key), theirs.get(key)
        if (mine and mine[1]) != (other and other[1]):
            _file("pending_work", key, mine and mine[0], other and other[0])
    return unexpected, uncertain


def _compare(args) -> int:
    from storelib.tag_review import _parse_since

    cut = _parse_since(args.cut)
    now = time.time()
    if cut is None or cut.timestamp() > now:
        _invalid("--cut must be a past UTC time, YYYY-MM-DDTHH:MM:SSZ")
    candidate_at = _endpoint(args.candidate, "--candidate")
    blocking = []
    source = candidate = unexpected = uncertain = None
    try:
        source = _read_manifest(args.manifest)
        if source["captured_at"] < cut.timestamp():
            blocking.append("source_manifest_before_cut")
        if abs(now - source["captured_at"]) > MAX_MANIFEST_AGE_S:
            blocking.append("source_manifest_stale")
        if candidate_at[0] != source["backend"]:
            raise _Blocked("backend_mismatch")
        candidate = _state(candidate_at, "candidate_incomplete")
        if candidate["backend"] == "postgresql" and candidate["authority"] is None:
            raise _Blocked("migrations_missing")
    except _Blocked as exc:
        blocking.append(str(exc))
    else:
        if candidate["endpoint"] == source["endpoint"]:
            blocking.append("candidate_is_the_source")
        if candidate["authority"] != source["authority"]:
            blocking.append("authority_changed")
        ours, theirs = source["capabilities"], candidate["capabilities"]
        capabilities = [key for key in ours.keys() | theirs.keys()
                        if ours.get(key) != theirs.get(key)]
        records, doubtful = _differences(source, candidate, cut.timestamp())
        if records["missing"]:
            blocking.append("confirmed_loss")
        if any(ids for kind, ids in records.items() if kind != "missing"):
            blocking.append("unexpected_differences")
        if capabilities:
            blocking.append("capabilities_differ")
        waiting = {_in_flight(source), _in_flight(candidate)}
        if "in_flight_unknown" in waiting:
            blocking.append("in_flight_unknown")
        if "in_flight_work" in waiting or any(doubtful.values()):
            blocking.append("uncertain_work")
        unexpected = {kind: _listing(ids) for kind, ids in records.items()}
        unexpected["capabilities"] = {
            "total": len(capabilities),
            "names": [name if re.fullmatch(r"[a-z0-9_:]{1,80}", name) else _label(name)
                      for name in sorted(capabilities)[:MAX_IDS]],
            "truncated": len(capabilities) > MAX_IDS}
        uncertain = {kind: _listing(ids) for kind, ids in doubtful.items()}
        uncertain["in_flight"] = {"source": source["in_flight"],
                                  "candidate": candidate["in_flight"]}
    return _report(
        "cutover-compare", blocking, cut=args.cut,
        source=source and _summary(source), candidate=candidate and _summary(candidate),
        unexpected=unexpected, uncertain=uncertain)


def run(args) -> int:
    return _plan(args) if args.cutover_action == "plan" else _compare(args)
