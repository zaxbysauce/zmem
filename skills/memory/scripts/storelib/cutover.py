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

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid

MANIFEST_VERSION = 2
REPORT_VERSION = 1
MAX_IDS = 20
MAX_RECORDS = 100_000
MAX_MANIFEST_AGE_S = 24 * 3600

_DIGEST_LABEL_RE = re.compile(r"sha256:[0-9a-f]{32}")
_NAME_RE = re.compile(r"[a-z0-9_:.]{1,120}")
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
        "source and candidate differ in schema objects, rights or roles",
    "confirmed_loss":
        "records from before the cut are missing in the candidate",
    "database_is_a_standby":
        "a PostgreSQL side is in recovery, so it cannot take writes",
    "duplicate_ids":
        "two records of one store have the same or no ID, so they cannot be told "
        "apart",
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
        "the source manifest has another format version; write a new one with "
        "cutover plan --manifest-out",
    "source_not_active":
        "the settings of this process select another backend than the source",
    "target_incomplete": "the target database could not be read completely",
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
    "A PostgreSQL source is recognized as its own candidate only while its "
    "server has not restarted since the manifest.",
)
_NOT_CHECKED = (
    "whether writers are stopped", "free disk space", "a running hub",
    "files outside the database, such as sidecars and installed procedures",
    "attributes and memberships of database roles, rights of other logins, who "
    "granted a right, and default privileges; the hub checks its own role when it "
    "starts",
    "rights on the database itself, storage options, sequence parameters, and the "
    "definitions of types, views, rules and other objects that the shipped "
    "migrations do not make; nothing outside schema zmem_passive is examined in "
    "PostgreSQL",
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
#
# The tables and columns come from the store itself, not from a list here. Each
# one is digested, also one that a later schema adds, unless _NOT_COMPARED names
# it. The report prints those names in ``not_checked``.

_CLASSES = ("identity", "lineage", "credits", "pending_work", "other_records")
_NOT_COMPARED = {
    "sqlite": {
        "columns": ("memory.content_norm", "memory.embedded_at",
                    "memory.embedding", "memory.embedding_model"),
        "tables": ("memory_content_norm_dirty", "memory_fts", "memory_vec",
                   "sqlite_*"),
        "meta keys": (
            "content_norm_*", "last_backup", "last_consolidation",
            "last_consolidation_count", "last_successful_index",
            "mutation_generation", "schema_shape_cookie", "store_incarnation"),
    },
    "postgresql": {
        "columns": ("memory.add_embedding", "memory.add_embedding_space",
                    "memory.projection.embedded_at", "memory.projection.embedding",
                    "memory.projection.embedding_model"),
    },
}
# A column of ``memory`` (or a projection key) that is in neither set counts as
# a credit.
_IDENTITY = {"id", "namespace", "type", "content", "source_ref", "source_hash",
             "valid_from", "ingestion_ts"}
_LINEAGE = {"superseded", "superseded_at", "valid_until", "update_of",
            "merged_from", "consolidated_at", "supersede_reason"}
# Tables that describe one memory: the class, and the column with its ID.
_LINKED = {
    "memory_link": ("lineage", "src_id"),
    "memory_entity": ("lineage", "memory_id"),
    "memory_evidence": ("lineage", "memory_id"),
    "memory_occurrence": ("lineage", "memory_id"),
    "episode_memory": ("lineage", "memory_id"),
    "contradiction_authority": ("lineage", "a"),
    "memory_expiry": ("credits", "memory_id"),
}
_PENDING = {"applied_ops", "reservation_receipt_v1", "reservation_scope_fence_v1",
            "write_receipt"}
# Rows without a time of their own: the table that has it, its column, the ID.
_TIME_OF = {
    "entity_alias": ("entity", "updated_at", "entity_id"),
    "episode_evidence": ("evidence", "ts", "evidence_id"),
    "reservation_row": ("reservation", "expires_at", "reservation_id"),
}
_TIME_COLUMN_RE = re.compile(r"(.+_)?(at|ts)")
# A contradiction record is made with the first link of its pair, in either
# direction, so it has the time of that link. The other linked rows without a
# time stay without one: the latest time of the memory would hide an old loss
# behind newer work.
_CONTRADICTION_LINKS = (
    "l.relation = 'contradicts' AND (l.src_id = t.a AND l.dst_id = t.b "
    "OR l.src_id = t.b AND l.dst_id = t.a)")
_META_RECEIPTS = ("capture_backlog_receipt:", "correction_receipt:")


def _not_checked() -> list:
    return [*_NOT_CHECKED, *(
        f"{backend} {kind}: {', '.join(names)}"
        for backend, kinds in _NOT_COMPARED.items() for kind, names in kinds.items())]


def _digest(value) -> str:
    text = json.dumps(value, separators=(",", ":"), default=repr)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _is_uuid(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _label(value: str) -> str:
    """A UUID as it is, any other text as a digest."""
    return value if _is_uuid(value) else "sha256:" + hashlib.sha256(
        value.encode("utf-8", "replace")).hexdigest()[:32]


def _epoch(*values) -> float | None:
    """The latest readable time of the arguments, or None."""
    from storelib.tag_review import _created

    known = []
    for value in values:
        if isinstance(value, (int, float)):
            known.append(float(value))
        elif value:
            # purged_id has more text after the time.
            parsed = _created(value) or _created(str(value)[:20])
            if parsed is not None:
                known.append(parsed.timestamp())
    return max(filter(math.isfinite, known), default=None)


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _bounded(rows):
    for count, row in enumerate(rows, 1):
        if count > MAX_RECORDS:
            raise _Blocked("too_many_records")
        yield row


class _Rows:
    """Digests by class and key. Rows that share a key are digested together."""

    def __init__(self):
        self.found = {name: {} for name in _CLASSES}
        self.other = 0

    def memory(self, key: str, times, digests) -> None:
        if key in self.found["identity"]:
            raise _Blocked("duplicate_ids")
        for kind, at, digest in zip(_CLASSES, times, digests):
            self.add(kind, key, at, digest)

    def row(self, table: str, key: str, at, digest: str, part: str = "") -> None:
        """One row of another table. For a linked table ``key`` is a memory ID
        and ``part`` names the row, so that each row keeps its own time."""
        self.other += 1
        if table in _LINKED:
            self.add(_LINKED[table][0], f"{_label(key)}/{part}", at, digest)
        else:
            self.add("pending_work" if table in _PENDING else "other_records",
                      f"{table}:{key}", at, digest)

    def add(self, kind, key, at, digest) -> None:
        entry = self.found[kind].setdefault(key, [None, []])
        entry[0] = _epoch(entry[0], at)
        entry[1].append(digest)

    def classes(self) -> dict:
        return {kind: {key: [at, _digest(sorted(digests))]
                       for key, (at, digests) in found.items()}
                for kind, found in self.found.items()}


def _present(path: Path) -> bool:
    """Only a missing file is absent. Any other error means: not known."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _queued_operations(store: Path) -> int | None:
    from fleet import opqueue

    # The receipt statuses after which the hub needs nothing more (ops.py).
    settled = {"committed", "duplicate", *opqueue.REFUSAL_STATUSES}
    folder = opqueue._store_queue_dir(store)  # noqa: SLF001
    count = 0
    try:
        if not _present(folder):
            return 0
        for name in os.listdir(folder):
            if (not name.startswith("ops-") or not name.endswith(".jsonl")
                    or name.endswith((".expired.jsonl", ".refused.jsonl"))):
                continue
            for line in (folder / name).read_text(encoding="utf-8").split("\n"):
                if line.strip():
                    status = json.loads(line)["status"]
                    if status != "pending" and status not in settled:
                        return None
                    count += status == "pending"
    except (KeyError, OSError, RecursionError, TypeError, ValueError):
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
        if not _present(folder):
            return 0
        ready = _present(folder / "queue.ready")
        if not _present(folder / "queue.sqlite3"):
            return None if ready else 0
        handle = readonly.open_readonly(
            folder / "queue.sqlite3", pin_snapshot=True, copy_quiet_wal=True)
        if not ready and not handle.conn.execute(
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


def _queued(store: Path) -> dict:
    return {"fleet_operations": _queued_operations(store),
            "captures": _queued_captures(store)}


def _meta_compared(key: str) -> bool:
    return not any(key == name or (name.endswith("*") and key.startswith(name[:-1]))
                   for name in _NOT_COMPARED["sqlite"]["meta keys"])


def _meta_time(key: str, value: str, created: dict) -> float | None:
    """A receipt has the time of its operation and of the memory it made."""
    for prefix in _META_RECEIPTS:
        if key.startswith(prefix):
            try:
                operation = uuid.UUID(key[len(prefix):])
                asked = (operation.int >> 80) / 1000 if operation.version == 7 else None
            except ValueError:
                asked = None
            try:
                stored = created.get(_label(str(json.loads(value)[1])), [None])[0]
            except (IndexError, KeyError, RecursionError, TypeError, ValueError):
                stored = None
            return _epoch(asked, stored)
    return None


def _unique_key(conn, table: str, usable: set) -> list:
    """The columns that name one row of a table without a primary key: those of
    a unique index that is not partial. A NULL does not name a row, so each
    column must be in ``usable``, the compared NOT NULL columns."""
    found = []
    for index in conn.execute(f"PRAGMA index_list({_quoted(table)})").fetchall():
        if index[2] and not index[4]:
            columns = [item[2] for item in
                       conn.execute(f"PRAGMA index_info({_quoted(index[1])})")]
            if usable.issuperset(columns):
                found.append(columns)
    return min(found, key=lambda columns: (len(columns), columns), default=[])


def _read_sqlite_table(conn, table: str, tables: set, rows: _Rows) -> None:
    from storelib.purge import _FIXED_META_KEYS

    left_out = _NOT_COMPARED["sqlite"]["columns"]
    info = [(item[1], item[5], item[3]) for item in
            conn.execute(f"PRAGMA table_xinfo({_quoted(table)})")
            if f"{table}.{item[1]}" not in left_out]
    names = [name for name, _, _ in info]
    selected = ", ".join(f"t.{_quoted(name)}" for name in names)
    # PostgreSQL has no evidence table, so this is not in _TIME_OF.
    parent = (("evidence", "ts", "evidence_id") if table == "memory_evidence"
              else _TIME_OF.get(table))
    if table == "contradiction_authority" and "memory_link" in tables:
        # An imported time can have an offset, so text order is not time order.
        selected += (", (SELECT l.created_at FROM memory_link l "
                     f"WHERE {_CONTRADICTION_LINKS} "
                     "ORDER BY julianday(l.created_at) IS NULL, "
                     "julianday(l.created_at) LIMIT 1)")
    elif parent is not None and parent[0] in tables:
        selected += (f", (SELECT max(p.{parent[1]}) FROM {parent[0]} p "
                     f"WHERE p.id = t.{parent[2]})")
    else:
        selected += ", NULL"
    keys = [index for index, (_, primary, _) in enumerate(info) if primary]
    if not keys:
        keys = [names.index(name) for name in _unique_key(
            conn, table, {name for name, _, required in info if required})]
    times = [index for index, name in enumerate(names) if _TIME_COLUMN_RE.fullmatch(name)]
    for item in _bounded(conn.execute(f"SELECT {selected} FROM {_quoted(table)} t")):
        values = tuple(item)[:-1]
        named = dict(zip(names, values))
        if table == "memory":
            rows.memory(_label(str(named["id"])), (
                named["ingestion_ts"],
                _epoch(named["superseded_at"], named.get("consolidated_at")),
                _epoch(named["last_retrieved"], named["last_surfaced"]),
            ), (
                _digest([value for value in named.items() if value[0] in _IDENTITY]),
                _digest([value for value in named.items() if value[0] in _LINEAGE]),
                _digest([value for value in named.items()
                         if value[0] not in _IDENTITY | _LINEAGE]),
            ))
            continue
        at = _epoch(item[len(names)], *(values[index] for index in times))
        row_key = [values[index] for index in keys] or list(values)
        if table == "meta":
            key, value = str(named["key"]), str(named["value"])
            if not _meta_compared(key):
                continue
            receipt = key.startswith(_META_RECEIPTS)
            rows.add("pending_work" if receipt else "other_records",
                     f"meta:{_digest(key)}",
                     _meta_time(key, value, rows.found["identity"]), _digest(value))
            rows.other += key not in _FIXED_META_KEYS
        elif table in _LINKED:
            rows.row(table, str(named[_LINKED[table][1]]), at,
                     _digest([table, list(named.items())]), _digest([table, row_key]))
        else:
            rows.row(table, _digest(row_key), at, _digest(list(named.items())))


def _sqlite_state(path: Path) -> dict:
    """Read one store in one snapshot, without a file beside it."""
    from storelib import readonly, schema
    from storelib.generation import INCARNATION_KEY

    captured_at = time.time()
    # An operation can move from a queue to the store while this runs.
    queued = _queued(path)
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
        objects = conn.execute("SELECT type, name, sql FROM sqlite_master "
                               "WHERE name NOT LIKE 'sqlite^_%' ESCAPE '^'").fetchall()
        # The search indexes keep their data in tables with the same prefix.
        tables = {name for kind, name, _ in objects
                  if kind == "table" and not any(
                      name == skipped or name.startswith(skipped + "_")
                      for skipped in _NOT_COMPARED["sqlite"]["tables"])}
        rows = _Rows()
        # memory first: the receipts in meta take a time from it.
        for table in ("memory", *sorted(tables - {"memory"})):
            _read_sqlite_table(conn, table, tables, rows)
        embedded = conn.execute("SELECT EXISTS(SELECT 1 FROM memory "
                                "WHERE embedding IS NOT NULL)").fetchone()[0]
    finally:
        handle.close()
    after = _queued(path)
    file = path.stat()
    # A restore onto the same path gets a new incarnation.
    incarnation = meta.get(INCARNATION_KEY, "")
    return {
        "backend": "sqlite",
        "captured_at": captured_at,
        # One equal item is enough: a hard link is the same file by another name.
        "endpoint": [_digest([str(path), incarnation]),
                     _digest([file.st_dev, file.st_ino, incarnation])],
        "authority": None,
        "bytes": file.st_size,
        "capabilities": {
            "schema_version": version, "embeddings": bool(embedded),
            **{f"{kind}:{name}": _digest(" ".join((sql or "").split()))
               for kind, name, sql in objects}},
        "in_flight": {name: None if None in (count, after[name])
                      else max(count, after[name]) for name, count in queued.items()},
        "classes": rows.classes(),
        "other_rows": rows.other,
    }


def _pg_digest(expression: str) -> str:
    """The server makes the digest, so no memory text leaves the database."""
    return f"left(encode(sha256(convert_to(({expression})::text, 'UTF8')), 'hex'), 32)"


def _pg_acl(column: str, kind: str, owner: str) -> str:
    """Rights of the hub roles and of PUBLIC. Other logins may differ. A dump
    leaves out rights that equal the default, and a restore then stores NULL."""
    return f"""(SELECT jsonb_agg(
        jsonb_build_array(coalesce(r.rolname, 'PUBLIC'), x.privilege_type,
                          x.is_grantable)
        ORDER BY r.rolname, x.privilege_type, x.is_grantable)
      FROM aclexplode(coalesce({column}, acldefault({kind}, {owner}))) x
      LEFT JOIN pg_roles r ON r.oid = x.grantee
      WHERE x.grantee = 0 OR r.rolname = ANY('{{{",".join(_ROLES)}}}'::text[]))"""


_PG_SHAPE = """
WITH ns AS (SELECT * FROM pg_namespace WHERE nspname = 'zmem_passive'),
rel AS (SELECT c.* FROM pg_class c JOIN ns ON ns.oid = c.relnamespace),
objects(name, digest) AS (
  SELECT 'schema:' || nspname, """ + _pg_digest(
    "jsonb_build_array(pg_get_userbyid(nspowner), " + _pg_acl("nspacl", "'n'", "nspowner") + ")") + """
    FROM ns
  UNION ALL
  SELECT CASE relkind WHEN 'r' THEN 'table:' WHEN 'S' THEN 'sequence:'
      ELSE 'relation:' END || relname, """ + _pg_digest(
    "jsonb_build_array(relkind, relpersistence, relrowsecurity, relforcerowsecurity, "
    "pg_get_userbyid(relowner), " + _pg_acl(
        "relacl", """CASE relkind WHEN 'S' THEN 's' ELSE 'r' END::"char\"""",
        "relowner") + ")") + """
    FROM rel WHERE relkind NOT IN ('i', 'I')
  UNION ALL
  SELECT 'column:' || rel.relname || '.' || a.attname, """ + _pg_digest(
    "jsonb_build_array(format_type(a.atttypid, a.atttypmod), a.attnotnull, "
    "a.attidentity, a.attgenerated, pg_get_expr(d.adbin, d.adrelid), "
    "(SELECT l.collname FROM pg_collation l WHERE l.oid = a.attcollation), "
    + _pg_acl("a.attacl", "'c'", "rel.relowner") + ")") + """
    FROM rel JOIN pg_attribute a ON a.attrelid = rel.oid
    LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    WHERE rel.relkind IN ('r', 'p', 'v', 'm', 'f')
      AND a.attnum > 0 AND NOT a.attisdropped
  UNION ALL
  SELECT 'policy:' || rel.relname || '.' || y.polname, """ + _pg_digest(
    "jsonb_build_array(y.polcmd, y.polpermissive, "
    "(SELECT jsonb_agg(coalesce(r.rolname, 'PUBLIC') ORDER BY r.rolname) "
    "FROM unnest(y.polroles) AS m(id) LEFT JOIN pg_roles r ON r.oid = m.id), "
    "pg_get_expr(y.polqual, y.polrelid), pg_get_expr(y.polwithcheck, y.polrelid))") + """
    FROM rel JOIN pg_policy y ON y.polrelid = rel.oid
  UNION ALL
  SELECT 'constraint:' || rel.relname || '.' || k.conname, """ + _pg_digest(
    "jsonb_build_array(pg_get_constraintdef(k.oid), k.convalidated)") + """
    FROM rel JOIN pg_constraint k ON k.conrelid = rel.oid
  UNION ALL
  SELECT 'index:' || rel.relname, """ + _pg_digest(
    "jsonb_build_array(pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisready)") + """
    FROM rel JOIN pg_index i ON i.indexrelid = rel.oid
  UNION ALL
  SELECT 'trigger:' || rel.relname || '.' || g.tgname, """ + _pg_digest(
    "jsonb_build_array(pg_get_triggerdef(g.oid), g.tgenabled)") + """
    FROM rel JOIN pg_trigger g ON g.tgrelid = rel.oid WHERE NOT g.tgisinternal
  UNION ALL
  SELECT 'routine:' || p.proname, """ + _pg_digest(
    """jsonb_agg(jsonb_build_array(pg_get_functiondef(p.oid),
      pg_get_userbyid(p.proowner), """ + _pg_acl("p.proacl", "'f'", "p.proowner") + """)
      ORDER BY pg_get_function_identity_arguments(p.oid) COLLATE "C")""") + """
    FROM pg_proc p JOIN ns ON ns.oid = p.pronamespace GROUP BY p.proname
)
SELECT jsonb_build_object(
  'primary', NOT pg_is_in_recovery(),
  'endpoint', """ + _pg_digest("""jsonb_build_array(pg_postmaster_start_time(),
      (SELECT oid::text FROM pg_database WHERE datname = current_database()))""") + """,
  'bytes', pg_database_size(current_database()),
  'roles', (SELECT coalesce(jsonb_agg(rolname), '[]') FROM pg_roles
            WHERE rolname = ANY('{""" + ",".join(_ROLES) + """}'::text[])),
  'add_expiry', EXISTS (SELECT FROM pg_proc p JOIN ns ON ns.oid = p.pronamespace
                        WHERE p.proname = 'add_candidates_v1'
                          AND position('AS expiring' IN p.prosrc) > 0),
  'objects', (SELECT coalesce(jsonb_object_agg(name, digest), '{}') FROM objects),
  'sequences', (SELECT coalesce(jsonb_agg(relname ORDER BY relname), '[]')
                FROM rel WHERE relkind = 'S'),
  'columns', (SELECT coalesce(jsonb_object_agg(t.relname, t.listed), '{}') FROM (
      SELECT rel.relname, jsonb_agg(jsonb_build_array(
          a.attname,
          a.atttypid IN ('timestamptz'::regtype, 'timestamp'::regtype),
          EXISTS (SELECT FROM pg_index i WHERE i.indrelid = rel.oid
                  AND i.indisprimary AND a.attnum = ANY(i.indkey)))
        ORDER BY a.attname) AS listed
      FROM rel JOIN pg_attribute a ON a.attrelid = rel.oid
      WHERE rel.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped
      GROUP BY rel.relname) t)
)"""
_PG_AUTHORITY = """
SELECT jsonb_build_object(
  'instance', (SELECT instance_id FROM zmem_passive.authority),
  'grant_count', (SELECT count(*) FROM zmem_passive.principal_grant
                  WHERE NOT revoked),
  'embeddings', EXISTS (SELECT FROM zmem_passive.memory
                        WHERE add_embedding IS NOT NULL),
  'reservations', (SELECT count(*) FROM zmem_passive.reservation r
                   WHERE r.expires_at > now() AND NOT EXISTS (
                     SELECT FROM zmem_passive.ack_receipt a
                     WHERE a.reservation_id = r.id))
)"""


def _pg_table(table: str, columns: list) -> str:
    """Select key, time and digest of each row, or the three digests of a
    memory. ``columns`` holds [name, is a time, is in the primary key]."""
    left_out = _NOT_COMPARED["postgresql"]["columns"]
    kept = [item for item in columns if f"{table}.{item[0]}" not in left_out]

    def _row(names) -> str:
        return _pg_digest("jsonb_build_array(" + ", ".join(names) + ")")

    def _names(items) -> list:
        return [f"t.{_quoted(item[0])}" for item in items]

    if table == "memory":
        inside = {name.rpartition(".")[2] for name in left_out
                  if name.startswith("memory.projection.")}
        plain = {item[0] for item in kept} - {"projection"}

        def _part(known) -> list:
            return [*(f"t.{_quoted(name)}" for name in sorted(plain & known)),
                    *(f"t.projection->'{name}'" for name in sorted(known - plain))]

        rest = ",".join(sorted((_IDENTITY | _LINEAGE) - plain | inside))
        chosen = ", ".join([
            "t.id::text", "t.projection->>'ingestion_ts'",
            "t.projection->>'superseded_at'",
            "extract(epoch FROM t.last_surfaced)::float8",
            "t.projection->>'last_retrieved'",
            _row(_part(_IDENTITY)), _row(_part(_LINEAGE)),
            _row([*(f"t.{_quoted(name)}"
                    for name in sorted(plain - _IDENTITY - _LINEAGE)),
                  f"t.projection - '{{{rest}}}'::text[]"])])
    else:
        times = _names(item for item in kept if item[1])
        if times:
            at = f"extract(epoch FROM greatest({', '.join(times)}))::float8"
        elif table == "contradiction_authority":
            at = ("(SELECT extract(epoch FROM min(l.created_at))::float8 "
                  f"FROM zmem_passive.memory_link l WHERE {_CONTRADICTION_LINKS})")
        elif table in _TIME_OF:
            parent, column, key = _TIME_OF[table]
            at = (f"(SELECT extract(epoch FROM p.{column})::float8 "
                  f"FROM zmem_passive.{parent} p WHERE p.id = t.{key})")
        else:
            at = "NULL::float8"
        named = _names([item for item in kept if item[2]] or kept)
        if table in _LINKED:
            head = [f"'{table}'::text"]
            chosen = ", ".join([f"t.{_LINKED[table][1]}::text", at,
                                _row(head + _names(kept)), _row(head + named)])
        else:
            chosen = ", ".join([_row(named), at, _row(_names(kept))])
    return (f"SELECT {chosen} FROM zmem_passive.{_quoted(table)} t "
            f"LIMIT {MAX_RECORDS + 1}")


def _postgres_state(service: str) -> dict:
    """Read one authority in one read-only snapshot, digests made by the server."""
    try:
        import psycopg
    except ImportError:
        raise _Blocked("postgres_driver_missing") from None

    captured_at = time.time()
    # row_security=off: a policy that would hide rows makes the read fail.
    conn = psycopg.connect(
        service=service, sslmode="verify-full", gssencmode="disable",
        connect_timeout=5, application_name="zmem-cutover",
        options="-c default_transaction_read_only=on -c statement_timeout=60000 "
                "-c lock_timeout=2000 -c row_security=off -c TimeZone=UTC "
                "-c search_path=pg_catalog "
                # A server or database setting must not change the text of a value.
                "-c extra_float_digits=1 -c bytea_output=hex "
                "-c quote_all_identifiers=off -c DateStyle=ISO "
                "-c IntervalStyle=postgres")
    try:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        shape = conn.execute(_PG_SHAPE).fetchone()[0]
        found = {name for name, marker, _ in _MIGRATIONS
                 if f"routine:{marker}" in shape["objects"] or shape.get(marker) is True}
        state = {
            "backend": "postgresql",
            "captured_at": captured_at,
            "endpoint": [shape["endpoint"]],
            "authority": None,
            "bytes": shape["bytes"],
            "capabilities": {
                "primary": shape["primary"],
                **{f"role:{name}": True for name in shape["roles"]},
                **shape["objects"]},
            "in_flight": {},
            "classes": _Rows().classes(),
            "other_rows": 0,
            "migrations": sorted(found),
            "grant_count": 0,
        }
        if not {name for name, _, optional in _MIGRATIONS if not optional} <= found:
            return state
        authority = conn.execute(_PG_AUTHORITY).fetchone()[0]
        state["authority"] = authority["instance"]
        state["grant_count"] = authority["grant_count"]
        state["in_flight"] = {"reservations": authority["reservations"]}
        state["capabilities"]["embeddings"] = authority["embeddings"]
        rows = _Rows()
        for table, columns in sorted(shape["columns"].items()):
            for item in _bounded(conn.execute(_pg_table(table, columns)).fetchall()):
                if table == "memory":
                    # A tombstone also moves the revisions, which are credits.
                    rows.memory(_label(item[0]),
                                (item[1], item[2], _epoch(*item[2:5])), item[5:8])
                else:
                    rows.row(table, *item)
        # Each write takes a number and leaves a receipt, so the position has
        # the time of the last receipt.
        last = _epoch(*(at for at, _ in rows.found["pending_work"].values()))
        for name in shape["sequences"]:
            rows.row(name, "position", last, _digest(list(conn.execute(
                "SELECT last_value, is_called FROM zmem_passive."
                + _quoted(name)).fetchone())))
        state["classes"] = rows.classes()
        state["other_rows"] = rows.other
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


def _well_formed(state: dict) -> bool:
    """A seal only shows that nothing changed after it was made."""
    def _number(value) -> bool:
        return type(value) in (int, float) and math.isfinite(value)

    postgres = state["backend"] == "postgresql"
    waiting = {"reservations"} if postgres else {"fleet_operations", "captures"}
    _iso(state["captured_at"])
    return (state["backend"] in ("sqlite", "postgresql")
            and _number(state["captured_at"]) and type(state["bytes"]) is int
            and type(state["other_rows"]) is int
            and isinstance(state["endpoint"], list) and len(state["endpoint"]) > 0
            and all(isinstance(item, str) for item in state["endpoint"])
            and isinstance(state["authority"], str if postgres else type(None))
            and isinstance(state["capabilities"], dict)
            and (not postgres or "primary" in state["capabilities"])
            and state["in_flight"].keys() == waiting
            and all(count is None or type(count) is int
                    for count in state["in_flight"].values())
            and set(state["classes"]) == set(_CLASSES)
            and all((at is None or _number(at)) and isinstance(digest, str)
                    for found in state["classes"].values()
                    for at, digest in found.values()))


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
    except (KeyError, RecursionError, TypeError, ValueError):
        raise _Blocked("source_manifest_damaged") from None
    try:
        usable = _well_formed(manifest["state"])
    except (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError):
        usable = False
    if not usable:
        _invalid("--manifest does not have the fields that plan --manifest-out writes")
    return manifest["state"]


# -- reports ----------------------------------------------------------------

def _listing(ids: list) -> dict:
    return {"total": len(ids),
            "ids": [value if _DIGEST_LABEL_RE.fullmatch(value) else _label(value)
                    for value in sorted(ids)[:MAX_IDS]],
            "truncated": len(ids) > MAX_IDS}


def _name(value: str) -> str:
    return value if _NAME_RE.fullmatch(value) else _label(value)


def _by_table(keys: list) -> dict:
    counts: dict = {}
    for key in keys:
        table = key.partition(":")[0]
        counts[table] = counts.get(table, 0) + 1
    return {"total": len(keys),
            "tables": {_name(table): counts[table] for table in sorted(counts)[:MAX_IDS]},
            "truncated": len(counts) > MAX_IDS}


def _listings(found: dict) -> dict:
    return {kind: (_by_table if kind in ("pending_work", "other_records")
                   else _listing)(keys) for kind, keys in found.items()}


def _summary(state: dict) -> dict:
    return {"backend": state["backend"], "captured_at": _iso(state["captured_at"]),
            "bytes": state["bytes"], "records": len(state["classes"]["identity"]),
            "other_rows": state["other_rows"], "in_flight": state["in_flight"]}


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
        "limits": _LIMITS, "not_checked": _not_checked(),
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
        if source["backend"] == "sqlite" and (
                source["classes"]["identity"] or source["other_rows"]):
            blocking.append("import_unavailable")
        if (waiting := _in_flight(source)):
            blocking.append(waiting)
    steps = _steps(target, active)
    if target is not None:
        if not target["capabilities"]["primary"]:
            blocking.append("database_is_a_standby")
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
    # Windows ignores the case and a dot or space at the end, and a colon opens
    # a stream of another file.
    name = os.path.basename(value).rstrip(". ").lower()
    if name.endswith(("-wal", "-shm", "-journal")) or ":" in name:
        _invalid("--manifest-out must not have the name of a SQLite side file "
                 "or a colon")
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
    kinds = ("missing", "extra", *_CLASSES)
    unexpected = {kind: [] for kind in kinds}
    uncertain = {kind: [] for kind in kinds}
    known = [side["classes"]["identity"].keys() for side in (source, candidate)]
    for kind in _CLASSES:
        ours, theirs = source["classes"][kind], candidate["classes"][kind]
        for key in ours.keys() | theirs.keys():
            mine, other = ours.get(key), theirs.get(key)
            if mine and other and mine[1] == other[1]:
                continue
            # A memory has one key for itself and one for each linked row.
            owner = key.partition("/")[0] if kind in ("lineage", "credits") else key
            reported = kind
            if (owner in known[0]) != (owner in known[1]):
                if kind != "identity":
                    continue  # its links and credits are missing with it
                reported = "extra" if mine is None else "missing"
            late = any(side is not None and side[0] is not None and side[0] >= cut
                       for side in (mine, other))
            (uncertain if late else unexpected)[reported].append(owner)
    return ({kind: list(set(found)) for kind, found in unexpected.items()},
            {kind: list(set(found)) for kind, found in uncertain.items()})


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
        if set(candidate["endpoint"]) & set(source["endpoint"]):
            blocking.append("candidate_is_the_source")
        if any(side["capabilities"].get("primary") is False
               for side in (source, candidate)):
            blocking.append("database_is_a_standby")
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
        unexpected = _listings(records)
        unexpected["capabilities"] = {
            "total": len(capabilities),
            "names": [_name(name) for name in sorted(capabilities)[:MAX_IDS]],
            "truncated": len(capabilities) > MAX_IDS}
        uncertain = _listings(doubtful)
        uncertain["in_flight"] = {"source": source["in_flight"],
                                  "candidate": candidate["in_flight"]}
    return _report(
        "cutover-compare", blocking, cut=args.cut,
        source=source and _summary(source), candidate=candidate and _summary(candidate),
        unexpected=unexpected, uncertain=uncertain)


def run(args) -> int:
    return _plan(args) if args.cutover_action == "plan" else _compare(args)
