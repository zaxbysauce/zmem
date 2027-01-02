"""Public checks of ``store.py cutover`` (#631): plan, comparison, decision.

Every check runs the real command in a new process. The SQLite sides are real
stores. PostgreSQL is a stand-in at the driver boundary: a ``psycopg`` module
that answers the queries of the command from a file. It proves the report and
the read-only session, not the SQL. The SQL runs against a real server in
tests/frozen/run_557_pg_gateway.py.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest import mock

import _store_guard  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS / "store.py"
sys.path.insert(0, str(SCRIPTS))

from storelib import schema

HUB_ENV = ("ZMEM_MCP_POSTGRES_PASSIVE_CONNINFO", "ZMEM_MCP_POSTGRES_WRITER_CONNINFO")
PRIVATE = "zq-private-text"  # in every content, namespace, path and driver error
CONNINFO = f"postgresql://{PRIVATE}@db.invalid/zmem"
ACTIVE_FAILOVER = "does not prove active failover"
NOW = time.time()


def _at(offset: int) -> str:
    return datetime.fromtimestamp(NOW + offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


BEFORE, CUT, AFTER = _at(-7200), _at(-3600), _at(-1800)


def _id(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


# The order and the names are those of the list in docs/FLEET.md.
REQUIRED = [f"postgres_passive_{name}v1.sql" for name in (
    "", "projection_", "session_", "write_", "recent_", "add_", "add_expiry_")]
OPTIONAL = ["postgres_passive_capture_outcome_v1.sql", "postgres_embedding_census_v1.sql"]
ROUTINES = {name: "same" for name in (
    "reserve_v1", "snapshot_page_v1", "bind_session_v1", "create_memory_v1",
    "recent_v1", "finish_add_v1", "add_candidates_v1", "resolve_add_v1",
    "embedding_census_v1")}

STAND_IN = '''
import json, os, re
class Error(Exception):
    pass
class _Rows:
    def __init__(self, rows): self.rows = rows
    def fetchone(self): return self.rows[0]
    def fetchall(self): return self.rows
class _Connection:
    def __init__(self, state): self.state, self.begun = state, False
    def execute(self, statement, params=None):
        if not self.begun:
            if statement != "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY":
                raise Error("the first statement must make the transaction read-only")
            self.begun = True
            return _Rows([])
        if not statement.lstrip().startswith(("SELECT", "WITH")) or params is not None:
            raise Error("not a plain read")
        for mark, name in (("'objects'", "shape"), ("'grant_count'", "authority")):
            if mark in statement:
                return _Rows([(self.state[name],)])
        table = re.search(r'FROM zmem_passive\\."(\\w+)"', statement).group(1)
        return _Rows([tuple(row) for row in self.state["rows"].get(table, [])])
    def close(self): pass
def connect(conninfo="", **options):
    if options["sslmode"] != "verify-full" or not all(
            f"-c {setting}=" + value in options["options"] for setting, value in (
                ("default_transaction_read_only", "on"), ("row_security", "off"))):
        raise Error("unsafe session")
    with open(os.environ["ZMEM_TEST_PG"], encoding="utf-8") as file:
        services = json.load(file)
    if options["service"] not in services:
        raise Error("cannot reach " + os.environ["ZMEM_TEST_PG_SECRET"])
    return _Connection(services[options["service"]])
'''


def _pg(endpoint="a", *, routines=ROUTINES, records=(), receipts=(), position=5,
        objects=("index:memory_add_scope", "constraint:memory.add_embedding_pair"),
        primary=True, **authority):
    return {
        "shape": {"primary": primary, "endpoint": endpoint, "bytes": 4096,
                  "roles": ["zmem_passive_grant_admin", "zmem_passive_owner",
                            "zmem_passive_runtime", "zmem_passive_writer"],
                  "add_expiry": "add_candidates_v1" in routines,
                  "objects": {**{f"routine:{name}": value for name, value in routines.items()},
                              **dict.fromkeys(objects, "same")},
                  "sequences": ["memory_add_order_seq"],
                  "columns": {"memory": [["id", False, True]],
                              "write_receipt": [["operation_id", False, True]]}},
        "authority": {"instance": _id(900), "grant_count": 1, "embeddings": True,
                      "reservations": 0, **authority},
        "rows": {"memory": records, "write_receipt": receipts,
                 "memory_add_order_seq": [[position, True]]}}


class Case:
    def __init__(self, root: Path):
        self.root = root / PRIVATE
        self.root.mkdir()
        (self.root / "driver").mkdir()
        (self.root / "driver" / "psycopg.py").write_text(STAND_IN, encoding="utf-8")
        self.services = self.root / "services.json"
        self.services.write_text("{}", encoding="utf-8")
        self.manifests = 0

    def store(self, name: str, count: int = 0) -> Path:
        """A real WAL store with ``count`` records from before the cut."""
        path = self.root / name / "store.sqlite"
        path.parent.mkdir()
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.row_factory = sqlite3.Row
            schema.init_db(conn)
            schema.migrate(conn)
            conn.execute("PRAGMA journal_mode=WAL")
            for number in range(1, count + 1):
                self.add(conn, _id(number))
            conn.commit()
        return path

    @staticmethod
    def add(conn, key: str, created: str = BEFORE, **fields) -> None:
        row = {"id": key, "namespace": f"project:{PRIVATE}", "type": "fact",
               "content": f"{PRIVATE} {key}", "valid_from": created,
               "ingestion_ts": created, **fields}
        conn.execute(f"INSERT INTO memory({','.join(row)}) "
                     f"VALUES ({','.join('?' * len(row))})", list(row.values()))

    def copy(self, source: Path, name: str, *statements) -> Path:
        path = self.root / name / "store.sqlite"
        path.parent.mkdir()
        shutil.copyfile(source, path)
        self.change(path, *statements)
        return path

    @staticmethod
    def change(path: Path, *statements) -> None:
        with contextlib.closing(sqlite3.connect(path)) as conn:
            for statement in statements:
                conn.execute(*([statement] if isinstance(statement, str) else statement))
            conn.commit()

    def queue(self, store: Path, text: str = '{"op_id": "q1", "status": "pending"}\n') -> None:
        (store.parent / "queue").mkdir()
        (store.parent / "queue" / "ops-local.jsonl").write_text(text, encoding="utf-8")

    def run(self, *argv, data: Path | None = None, **extra):
        env = {key: value for key, value in os.environ.items()
               if key not in ("ZMEM_STORE", "ZMEM_REMOTE_URL", *HUB_ENV)}
        env.update(ZMEM_DATA=str(data or self.root / "unused"), PYTHONUTF8="1",
                   PYTHONDONTWRITEBYTECODE="1",
                   ZMEM_MODELS_DIR=str(self.root / "no-models"),
                   ZMEM_MODEL_AUTODOWNLOAD="0", PYTHONPATH=str(self.root / "driver"),
                   ZMEM_TEST_PG=str(self.services), ZMEM_TEST_PG_SECRET=CONNINFO, **extra)
        return subprocess.run([sys.executable, str(STORE_PY), *map(str, argv)], env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)

    def files(self) -> dict:
        """Names, times and bytes of every file, to prove that nothing changed."""
        return {str(path): (path.stat().st_mtime_ns, path.read_bytes())
                if path.is_file() else None for path in sorted(self.root.rglob("*"))}

    def report(self, *argv, new_files=(), **extra):
        """Run one valid command; check the common promises; return its report."""
        before = self.files()
        done = self.run("cutover", *argv, **extra)
        assert done.returncode in (0, 1), (done.returncode, done.stderr)
        after = self.files()
        for path in new_files:
            assert str(path) in after, path
            del after[str(path)]
        assert after == before, "an input or its folder changed"
        assert PRIVATE not in done.stdout + done.stderr, done.stdout + done.stderr
        report = json.loads(done.stdout)
        assert report["advisory"] is True and report["report_version"] == 1
        assert any(ACTIVE_FAILOVER in text for text in report["limits"]), report["limits"]
        conditions = [item["condition"] for item in report["decision"]["blocking"]]
        assert all(item["detail"] for item in report["decision"]["blocking"])
        assert report["decision"]["result"] == ("blocked" if conditions else "ready")
        assert done.returncode == (1 if conditions else 0), conditions
        return report, set(conditions)

    def invalid(self, *argv) -> None:
        before = self.files()
        done = self.run("cutover", *argv)
        assert (done.returncode, done.stdout) == (2, ""), done
        assert done.stderr.startswith("[zmem] cutover: invalid input: "), done.stderr
        assert PRIVATE not in done.stderr, done.stderr
        assert self.files() == before

    def manifest(self, source) -> Path:
        self.manifests += 1
        path = self.root / f"manifest-{self.manifests}.json"
        report, _ = self.report("plan", "--source", source, "--manifest-out", path,
                                new_files=[path])
        assert report["manifest_written"] is True, report
        if os.name != "nt":
            assert path.stat().st_mode & 0o077 == 0
        assert PRIVATE not in path.read_text(encoding="utf-8")
        return path

    def compare(self, manifest, candidate, cut=CUT):
        return self.report("compare", "--manifest", manifest, "--candidate", candidate,
                           "--cut", cut)

    def reseal(self, manifest: Path, seal=True, **changes) -> Path:
        """Change a manifest, with a seal computed apart from the product code."""
        whole = json.loads(manifest.read_text(encoding="utf-8"))
        whole["state"].update(changes)
        if seal:
            whole["sha256"] = hashlib.sha256(json.dumps(
                whole["state"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.manifests += 1
        path = self.root / f"manifest-{self.manifests}.json"
        path.write_text(json.dumps(whole), encoding="utf-8")
        return path


@contextlib.contextmanager
def _case():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        yield Case(Path(temp).resolve())


def _totals(part: dict) -> dict:
    return {kind: value["total"] for kind, value in part.items()
            if "total" in value and value["total"]}


def test_plan():
    with _case() as case:
        full, empty = case.store("full", 3), case.store("empty")
        case.services.write_text(json.dumps({
            "ready": _pg(), "blank": _pg(routines={}),
            "gap": _pg(routines={key: value for key, value in ROUTINES.items()
                                 if key != "finish_add_v1"}),
            "nogrant": _pg(grant_count=0),
            "standby": _pg(primary=False),
        }), encoding="utf-8")

        # A default installation: SQLite is active and nothing else is set up.
        report, blocked = case.report("plan", "--source", full)
        assert blocked == {"import_unavailable", "target_not_named"}
        assert report["default_backend"] == report["active_backend"]["backend"] == "sqlite"
        assert report["source"]["records"] == 3 and report["target"] is None
        assert report["manifest_written"] is False
        applied = [f"apply {name}" for name in REQUIRED + OPTIONAL]
        assert [step["order"] for step in report["steps"]] == list(range(1, 16))
        assert [step["step"] for step in report["steps"]] == [
            "stop_writers_and_drain_queues", "back_up_the_source", "create_database_roles",
            *applied, "grant_principals",
            "set_both_postgres_connection_settings_and_restart_the_hub",
            "verify_hello_and_tool_discovery"]
        assert [step["step"] for step in report["steps"] if step["optional"]] == [
            f"apply {name}" for name in OPTIONAL]
        assert {step["state"] for step in report["steps"][2:13]} == {"unknown"}
        assert {(item["from"], item["to"]) for item in report["unavailable_conversions"]} == {
            ("sqlite", "postgresql"), ("postgresql", "sqlite")}
        assert any("unset both PostgreSQL connection settings" in text
                   for text in report["reversal"])
        documented = re.findall(r"^\d+\. `skills/memory/scripts/storelib/(\S+\.sql)`",
                                (ROOT / "docs" / "FLEET.md").read_text(encoding="utf-8"), re.M)
        assert documented == REQUIRED + OPTIONAL

        # Control: with no records and a complete target, nothing blocks.
        report, blocked = case.report("plan", "--source", empty,
                                      "--target", "pg-service:ready")
        assert blocked == set(), blocked
        states = {step["step"]: step["state"] for step in report["steps"]}
        assert {states[name] for name in applied} == {"found"}
        assert states["set_both_postgres_connection_settings_and_restart_the_hub"] == "missing"

        # The same target does not make a store with records ready.
        _, blocked = case.report("plan", "--source", full, "--target", "pg-service:ready")
        assert blocked == {"import_unavailable"}
        report, blocked = case.report("plan", "--source", empty, "--target", "pg-service:gap")
        assert blocked == {"migrations_missing"}
        assert [step["step"] for step in report["steps"] if step["state"] == "missing"
                and step["step"].startswith("apply ")] == ["apply postgres_passive_add_v1.sql"]
        report, blocked = case.report("plan", "--source", empty,
                                      "--target", "pg-service:blank")
        assert blocked == {"migrations_missing"}
        assert [step["step"] for step in report["steps"]
                if step["step"].startswith("apply ") and step["state"] == "missing"] == applied
        _, blocked = case.report("plan", "--source", empty, "--target", "pg-service:nogrant")
        assert blocked == {"grants_missing"}
        _, blocked = case.report("plan", "--source", empty, "--target", "pg-service:standby")
        assert blocked == {"database_is_a_standby"}
        _, blocked = case.report("plan", "--source", empty, "--target", "pg-service:away")
        assert blocked == {"target_incomplete"}

        # The two settings select the hub's backend, as in mcp_server.main().
        for present, backend, expected in (
                (HUB_ENV, "postgresql", {"source_not_active"}),
                (HUB_ENV[:1], "misconfigured", {"active_backend_misconfigured"}),
                (HUB_ENV[1:], "misconfigured", {"active_backend_misconfigured"})):
            report, blocked = case.report("plan", "--source", empty, "--target",
                                          "pg-service:ready",
                                          **{name: CONNINFO for name in present})
            assert (report["active_backend"]["backend"], blocked) == (backend, expected)

        # A PostgreSQL hub has no apply_ops tool, so queued operations are work.
        case.queue(empty)
        report, blocked = case.report("plan", "--source", empty,
                                      "--target", "pg-service:ready")
        assert blocked == {"in_flight_work"}
        assert report["source"]["in_flight"] == {"fleet_operations": 1, "captures": 0}
        torn = case.store("torn")
        case.queue(torn, '{"op_id": "q1", "sta')
        _, blocked = case.report("plan", "--source", torn, "--target", "pg-service:ready")
        assert blocked == {"in_flight_unknown"}


def test_diff():
    with _case() as case:
        source = case.store("source", 9)
        case.change(
            source,
            ("INSERT INTO applied_ops(op_id, principal, status, canonical_id, "
             "applied_at) VALUES ('op-old', ?, 'committed', ?, ?)",
             (PRIVATE, _id(1), BEFORE)),
            ("INSERT INTO applied_ops(op_id, principal, status, canonical_id, "
             "applied_at) VALUES ('op-new', ?, 'committed', ?, ?)",
             (PRIVATE, _id(1), AFTER)),
            ("INSERT INTO memory_link VALUES (?, ?, 'related', 0.5, ?)",
             (_id(6), _id(7), BEFORE)))
        with contextlib.closing(sqlite3.connect(source)) as conn:
            case.add(conn, _id(50), AFTER)
            case.add(conn, PRIVATE)  # an imported ID can be any text
            conn.commit()

        # Control, in the documented order: manifest, backup, restore, compare.
        # The first backup makes it a store that the command line has opened.
        done = case.run("backup", "--out-dir", case.root / "first", data=source.parent)
        assert done.returncode == 0, done.stderr
        manifest = case.manifest(source)
        done = case.run("backup", "--out-dir", case.root / "backups", data=source.parent)
        assert done.returncode == 0, done.stderr
        (snapshot,) = (case.root / "backups").glob("store-*.sqlite")
        restored = case.root / "restored"
        restored.mkdir()
        done = case.run("restore", "--from", snapshot, data=restored)
        assert done.returncode == 0, done.stderr
        report, blocked = case.compare(manifest, restored / "store.sqlite")
        assert blocked == set(), report
        assert report["source"]["records"] == report["candidate"]["records"] == 11
        assert _totals(report["unexpected"]) == _totals(report["uncertain"]) == {}

        # Two records exchange their IDs: every total stays equal.
        swapped = case.copy(
            source, "swapped",
            ("UPDATE memory SET id='x' WHERE id=?", (_id(1),)),
            ("UPDATE memory SET id=? WHERE id=?", (_id(1), _id(2))),
            ("UPDATE memory SET id=? WHERE id='x'", (_id(2),)))
        report, blocked = case.compare(manifest, swapped)
        assert blocked == {"unexpected_differences"}
        assert report["source"]["records"] == report["candidate"]["records"]
        assert _totals(report["unexpected"]) == {"identity": 2}
        assert report["unexpected"]["identity"]["ids"] == [_id(1), _id(2)]
        assert _totals(report["uncertain"]) == {}

        # One change of each kind, before the cut and after it.
        changed = case.copy(
            source, "changed",
            ("DELETE FROM memory WHERE id IN (?,?)", (_id(3), PRIVATE)),
            ("DELETE FROM memory WHERE id=?", (_id(50),)),
            ("UPDATE memory SET superseded_at=? WHERE id=?", (BEFORE, _id(4))),
            ("UPDATE memory SET superseded_at=? WHERE id=?", (AFTER, _id(5))),
            "DELETE FROM memory_link",
            ("UPDATE memory SET retrieval_count=7, last_retrieved=? WHERE id=?",
             (BEFORE, _id(8))),
            ("UPDATE memory SET surfaced_count=7, last_surfaced=? WHERE id=?",
             (AFTER, _id(9))),
            "DELETE FROM applied_ops",
            "DROP TRIGGER memory_state_rev_au")
        with contextlib.closing(sqlite3.connect(changed)) as conn:
            case.add(conn, _id(60))
            case.add(conn, _id(61), AFTER)
            conn.commit()
        report, blocked = case.compare(manifest, changed)
        assert blocked == {"confirmed_loss", "unexpected_differences",
                           "capabilities_differ", "uncertain_work"}
        unexpected, uncertain = report["unexpected"], report["uncertain"]
        hidden = "sha256:" + hashlib.sha256(PRIVATE.encode()).hexdigest()[:32]
        assert sorted(unexpected["missing"]["ids"]) == [_id(3), hidden]
        assert unexpected["extra"]["ids"] == [_id(60)]
        assert unexpected["lineage"]["ids"] == [_id(4), _id(6)]
        assert unexpected["credits"]["ids"] == [_id(8)]
        assert unexpected["identity"]["total"] == 0
        assert unexpected["pending_work"]["total"] == 1
        assert unexpected["capabilities"]["names"] == ["trigger:memory_state_rev_au"]
        assert uncertain["missing"]["ids"] == [_id(50)]
        assert uncertain["extra"]["ids"] == [_id(61)]
        assert uncertain["lineage"]["ids"] == [_id(5)]
        assert uncertain["credits"]["ids"] == [_id(9)]
        assert uncertain["pending_work"]["total"] == 1

        # Only late work: it is in doubt, and no loss is claimed.
        late = case.copy(source, "late", ("DELETE FROM memory WHERE id=?", (_id(50),)))
        report, blocked = case.compare(manifest, late)
        assert blocked == {"uncertain_work"}
        assert _totals(report["unexpected"]) == {}
        assert _totals(report["uncertain"]) == {"missing": 1}
        # The same record is a loss when the cut is after its creation.
        _, blocked = case.compare(manifest, late, cut=_at(-60))
        assert blocked == {"confirmed_loss"}

        # Queued work is in doubt too, on each side.
        queued = case.copy(source, "queued")
        case.queue(queued)
        report, blocked = case.compare(case.manifest(queued), restored / "store.sqlite")
        assert blocked == {"uncertain_work"}
        one = {"fleet_operations": 1, "captures": 0}
        idle = {"fleet_operations": 0, "captures": 0}
        assert report["uncertain"]["in_flight"] == {"source": one, "candidate": idle}
        report, blocked = case.compare(manifest, queued)
        assert blocked == {"uncertain_work"}
        assert report["uncertain"]["in_flight"] == {"source": idle, "candidate": one}

        # The list of IDs is bounded, the total is not.
        many, none = case.store("many", 25), case.store("none")
        report, _ = case.compare(case.manifest(many), none)
        assert report["unexpected"]["missing"] == {
            "total": 25, "ids": [_id(number) for number in range(1, 21)], "truncated": True}

        # PostgreSQL against PostgreSQL (stand-in): records, receipts, grants.
        def _row(number, identity="i", lineage="l", credit="c", created=BEFORE):
            return [_id(number), created, None, None, None, identity, lineage, credit]

        whole = [_row(1, "one"), _row(2, "two"), _row(3), _row(4, created=AFTER)]
        old = NOW - 7200
        case.services.write_text(json.dumps({
            "source": _pg("a", records=whole, receipts=[["r1", old, "s"], ["r2", old, "s"]]),
            "same": _pg("b", records=whole, receipts=[["r1", old, "s"], ["r2", old, "s"]]),
            "other": _pg("c", records=[_row(1, "two"), _row(2, "one"), _row(3, credit="d")],
                         receipts=[["r1", old, "s"]],
                         position=1, objects=("index:memory_add_scope",),
                         routines={**ROUTINES, "recent_v1": "no grant"}),
        }), encoding="utf-8")
        manifest = case.manifest("pg-service:source")
        _, blocked = case.compare(manifest, "pg-service:same")
        assert blocked == set(), blocked
        report, blocked = case.compare(manifest, "pg-service:other")
        assert blocked == {"unexpected_differences", "capabilities_differ", "uncertain_work"}
        assert _totals(report["unexpected"]) == {
            "identity": 2, "credits": 1, "pending_work": 1, "other_records": 1,
            "capabilities": 2}
        assert report["unexpected"]["capabilities"]["names"] == [
            "constraint:memory.add_embedding_pair", "routine:recent_v1"]
        assert report["unexpected"]["other_records"]["tables"] == {"memory_add_order_seq": 1}
        assert report["uncertain"]["missing"]["ids"] == [_id(4)]


def test_decision():
    with _case() as case:
        source = case.store("source", 2)
        manifest = case.manifest(source)
        good = case.copy(source, "good")
        report, blocked = case.compare(manifest, good)  # control: this pair is ready
        assert blocked == set(), report

        def _blocked(expected, *, using=manifest, candidate=good, cut=CUT, compared=False):
            report, conditions = case.compare(using, candidate, cut)
            assert conditions == set(expected.split()), (expected, conditions)
            # No difference is reported as "none" when nothing was compared.
            assert (report["unexpected"] is not None) is compared, expected

        # Stale: the manifest is older than the cut, or than one day.
        _blocked("source_manifest_before_cut", compared=True,
                 using=case.reseal(manifest, captured_at=NOW - 7000))
        _blocked("source_manifest_stale", compared=True, cut=_at(-9 * 86400),
                 using=case.reseal(manifest, captured_at=NOW - 2 * 86400))
        # Incomplete: a changed or cut off manifest, or a damaged candidate.
        _blocked("source_manifest_damaged",
                 using=case.reseal(manifest, seal=False, classes={}))
        short = case.root / "short.json"
        short.write_bytes(manifest.read_bytes()[:-40])
        _blocked("source_manifest_damaged", using=short)
        damaged = case.copy(source, "damaged")
        damaged.write_bytes(damaged.read_bytes()[:5000])
        _blocked("candidate_incomplete", candidate=damaged)
        torn = case.copy(source, "torn")
        case.queue(torn, "{")
        _blocked("in_flight_unknown", using=case.manifest(torn), compared=True)
        _blocked("in_flight_unknown", candidate=torn, compared=True)
        # Incompatible: format, schema, backend, authority.
        other = json.loads(manifest.read_text(encoding="utf-8"))
        other["version"] += 1
        newer = case.root / "newer.json"
        newer.write_text(json.dumps(other), encoding="utf-8")
        _blocked("source_manifest_unsupported", using=newer)
        for name, version, expected in (("old", 20, "schema_not_current"),
                                        ("new", 22, "schema_unsupported")):
            _blocked(expected, candidate=case.copy(
                source, name, f"UPDATE meta SET value='{version}' WHERE key='schema_version'"))
        case.services.write_text(json.dumps({
            "a": _pg("a"), "moved": _pg("b", instance=_id(901)), "blank": _pg(routines={}),
            "standby": _pg("c", primary=False), "standby2": _pg("d", primary=False),
        }), encoding="utf-8")
        _blocked("backend_mismatch", candidate="pg-service:a")
        authority = case.manifest("pg-service:a")
        _blocked("authority_changed", using=authority, candidate="pg-service:moved",
                 compared=True)
        _blocked("migrations_missing", using=authority, candidate="pg-service:blank")
        _blocked("capabilities_differ database_is_a_standby", using=authority,
                 candidate="pg-service:standby", compared=True)
        _blocked("database_is_a_standby", using=case.manifest("pg-service:standby"),
                 candidate="pg-service:standby2", compared=True)
        # The driver's error text names the server; the report does not.
        _blocked("candidate_incomplete", using=authority, candidate="pg-service:away")
        # A source that is compared with itself always looks complete.
        _blocked("candidate_is_the_source", candidate=source, compared=True)
        _blocked("candidate_is_the_source", using=authority, candidate="pg-service:a",
                 compared=True)

        # Invalid input: exit 2, no report, and no echo of the argument.
        pair = ("--manifest", manifest, "--candidate", good)
        for cut in (_at(3600), "2026-01-02", CONNINFO):
            case.invalid("compare", *pair, "--cut", cut)
        case.invalid("compare", "--manifest", manifest, "--candidate", CONNINFO, "--cut", CUT)
        case.invalid("compare", "--manifest", CONNINFO, "--candidate", good, "--cut", CUT)
        case.invalid("compare", *pair, "--cut", CUT, CONNINFO)
        case.invalid("compare", *pair, "--cut", CUT, "--password", PRIVATE)
        case.invalid("compare", *pair)
        case.invalid(CONNINFO)
        case.invalid()
        case.invalid("plan", "--source", CONNINFO)
        case.invalid("plan", "--source", source, "--target", CONNINFO)
        case.invalid("plan", "--source", source, "--target", good)
        case.invalid("plan", "--source", "pg-service:a", "--target", "pg-service:a")
        case.invalid("plan", "--source", source, "--manifest-out", good)
        case.invalid("plan", "--source", source, "--manifest-out", f"{source}-wal")

        # On a client of a hub the command is refused, and it opens nothing.
        before = case.files()
        done = case.run("cutover", "plan", "--source", source,
                        ZMEM_REMOTE_URL="http://127.0.0.1:9/mcp")
        assert done.returncode == 2 and "this command runs on the hub" in done.stderr
        assert case.files() == before


def test_unknown_queue_blocks():
    """Only a queue that never existed is empty."""
    from storelib import capture_backlog

    with _case() as case:
        source = case.store("source", 1)
        manifest = case.manifest(source)
        candidates = {name: case.copy(source, name) for name in (
            "never_used", "not_a_folder", "not_an_object", "no_status", "lost_database")}
        (candidates["not_a_folder"].parent / "queue").write_text("", encoding="utf-8")
        case.queue(candidates["not_an_object"], '["op"]\n')
        case.queue(candidates["no_status"], '{"op_id": "q1"}\n')
        lost = capture_backlog._queue_directory({"path": os.path.normcase(
            os.path.realpath(candidates["lost_database"]))})
        lost.mkdir()
        (lost / "queue.ready").write_text("", encoding="utf-8")
        found = {name: case.compare(manifest, path)[1] for name, path in candidates.items()}
        assert found == {**dict.fromkeys(candidates, {"in_flight_unknown"}),
                         "never_used": set()}, found


def test_queues_are_counted_before_and_after_the_snapshot():
    """An operation that is stored while the command reads is still in doubt."""
    from storelib import cutover, readonly

    with _case() as case:
        store = case.store("source", 1)
        case.queue(store)
        opened = readonly.open_readonly

        def _drain_then_open(path, **options):
            (store.parent / "queue" / "ops-local.jsonl").unlink(missing_ok=True)
            return opened(path, **options)

        with mock.patch.object(readonly, "open_readonly", _drain_then_open):
            state = cutover._sqlite_state(store)
        assert state["in_flight"] == {"fleet_operations": 1, "captures": 0}


def test_lost_rows_outside_memory_block():
    receipt = "correction_receipt:00000000-0000-4000-8000-000000000001"
    with _case() as case:
        source = case.store("source", 2)
        case.change(
            source,
            ("INSERT INTO evidence(id, session_id, moment, kind, ts, hash, excerpt, ref_path) "
             "VALUES ('e1', 's', 'm', 'edit', ?, 'h', ?, 'p')", (BEFORE, PRIVATE)),
            ("INSERT INTO evidence(id, session_id, moment, kind, ts, hash, excerpt, ref_path) "
             "VALUES ('e2', 's', 'm', 'edit', ?, 'h', ?, 'p')", (AFTER, PRIVATE)),
            ("INSERT INTO memory_link VALUES (?, ?, 'related', 0.5, ?)",
             (_id(1), _id(2), BEFORE)),
            ("INSERT INTO memory_expiry VALUES (?, ?, 'day')", (_id(2), _at(86400))),
            ("INSERT INTO meta VALUES (?, ?)", (receipt, json.dumps(["f", _id(1)]))))
        manifest = case.manifest(source)
        found = {}
        for name, statement in {
                "old_evidence": "DELETE FROM evidence WHERE id='e1'",
                "new_evidence": "DELETE FROM evidence WHERE id='e2'",
                "reason": "UPDATE memory SET supersede_reason='x' WHERE id LIKE '%1'",
                "score": "UPDATE memory_link SET score=0.4",
                "expiry": "DELETE FROM memory_expiry",
                "receipt": "DELETE FROM meta WHERE key LIKE 'correction%'",
                "index": "DROP INDEX idx_memory_live"}.items():
            report, blocked = case.compare(manifest, case.copy(source, name, statement))
            found[name] = (blocked, {**_totals(report["unexpected"]),
                                     **_totals(report["uncertain"])})
        differ = {"unexpected_differences"}
        assert found == {
            "old_evidence": (differ, {"other_records": 1}),
            "new_evidence": ({"uncertain_work"}, {"other_records": 1}),
            "reason": (differ, {"lineage": 1}), "score": (differ, {"lineage": 1}),
            # A limit in the future is not a time of late work.
            "expiry": (differ, {"credits": 1}),
            "receipt": (differ, {"pending_work": 1}),
            "index": ({"capabilities_differ"}, {"capabilities": 1})}, found


def _open_unchecked(path, **_options):
    # Filler rows break CHECK rules, and the usual open refuses that.
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return SimpleNamespace(conn=conn, close=conn.close)


def _named(report: dict, start: str) -> set:
    """The names that one line of not_checked lists."""
    return {name for line in report["not_checked"] if line.startswith(f"{start}: ")
            for name in line.partition(": ")[2].split(", ")}


def test_every_sqlite_column_is_compared_or_named():
    """The tables and columns come from the store, so a new one that is
    neither compared nor named in the report fails here."""
    from storelib import cutover, links, procedures, readonly, reservation_receipt

    values = {"INTEGER": (1, 2), "REAL": (1.0, 2.0), "BLOB": (b"1", b"2")}
    with _case() as case, mock.patch.object(readonly, "open_readonly", _open_unchecked):
        store = case.store("source")
        report, _ = case.report("plan", "--source", store)
        columns, tables = _named(report, "sqlite columns"), _named(report, "sqlite tables")
        with contextlib.closing(sqlite3.connect(store)) as conn:
            links._ensure_contradiction_authority(conn)
            reservation_receipt.ensure_table(conn)
            procedures.ensure_procedure_schema(conn)
            for (name,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
                conn.execute(f"DROP TRIGGER {name}")
            found = conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table' "
                                 "AND name NOT LIKE 'sqlite%'").fetchall()
            virtual = [name for name, sql in found if sql.startswith("CREATE VIRTUAL")]
            assert set(virtual) <= tables, virtual
            conn.execute("PRAGMA ignore_check_constraints=1")
            checked = {}
            for table, _sql in found:
                if table in tables or table.startswith(tuple(f"{name}_" for name in virtual)):
                    continue
                checked[table] = {item[1]: values.get(item[2].upper(), ("1", "2"))
                                  for item in conn.execute(f"PRAGMA table_xinfo({table})")}
                conn.execute(
                    f"INSERT INTO {table}({','.join(checked[table])}) "
                    f"VALUES ({','.join('?' * len(checked[table]))})",
                    [first for first, _ in checked[table].values()])
            conn.commit()
            assert {"memory", "evidence", "applied_ops", "procedure_approval",
                    "training_capture", "reservation_receipt_v1"} <= checked.keys()
            before = cutover._sqlite_state(store)
            missed = set()
            for table, kinds in checked.items():
                where = " WHERE key IN ('1','2')" if table == "meta" else ""
                for column, (first, second) in kinds.items():
                    conn.execute(f"UPDATE {table} SET {column}=?{where}", (second,))
                    conn.commit()
                    unexpected, uncertain = cutover._differences(
                        before, cutover._sqlite_state(store), NOW)
                    if not any(unexpected.values()) and not any(uncertain.values()):
                        missed.add(f"{table}.{column}")
                    conn.execute(f"UPDATE {table} SET {column}=?{where}", (first,))
                    conn.commit()
        assert missed == columns, sorted(missed ^ columns)


def test_every_meta_key_is_compared_or_named():
    """A receipt or a fence in ``meta`` that a restore lost must be seen."""
    from storelib import backup, beliefs, capture_write, correction, cutover, purge, readonly

    families = (capture_write._RECEIPT_PREFIX, correction._RECEIPT_PREFIX,
                beliefs.RETRACTED_META_PREFIX, *backup.CONVENTION_META_PREFIXES)
    keys = {*purge._FIXED_META_KEYS, *(f"{family}x" for family in families), "a_new_key"}
    assert capture_write._RECEIPT_FLOOR in keys
    with _case() as case, mock.patch.object(readonly, "open_readonly", _open_unchecked):
        store = case.store("source")
        report, _ = case.report("plan", "--source", store)
        named = _named(report, "sqlite meta keys")
        missed = set()
        with contextlib.closing(sqlite3.connect(store)) as conn:
            conn.executemany("INSERT OR IGNORE INTO meta VALUES (?, '1')",
                             [(key,) for key in keys])
            conn.commit()
            before = cutover._sqlite_state(store)
            for key in keys:
                row = conn.execute(
                    "SELECT key, value FROM meta WHERE key=?", (key,)).fetchone()
                conn.execute("DELETE FROM meta WHERE key=?", (key,))
                conn.commit()
                try:
                    unexpected, _ = cutover._differences(
                        before, cutover._sqlite_state(store), NOW)
                except KeyError:  # without a schema version the read is incomplete
                    assert key == "schema_version"
                else:
                    if not any(unexpected.values()):
                        missed.add(key)
                conn.execute("INSERT INTO meta VALUES (?, ?)", row)
                conn.commit()
    expected = {key for key in keys if any(fnmatchcase(key, name) for name in named)}
    assert missed == expected, sorted(missed ^ expected)


def test_a_hard_link_is_the_source():
    with _case() as case:
        source = case.store("source", 1)
        link = case.root / "link" / "store.sqlite"
        link.parent.mkdir()
        os.link(source, link)
        _, blocked = case.compare(case.manifest(source), link)
        assert blocked == {"candidate_is_the_source"}, blocked


def _migration_columns() -> dict:
    """The tables and columns that the shipped migrations make."""
    found = {}
    for name in REQUIRED + OPTIONAL:
        text = (SCRIPTS / "storelib" / name).read_text(encoding="utf-8")
        for table, body in re.findall(
                r"^CREATE TABLE zmem_passive\.(\w+) \((.*?)\);$", text, re.M | re.S):
            found[table] = re.findall(
                r"^\s*([a-z][a-z_]*) (?:uuid|text|bigint|smallint|integer|boolean|bytea|jsonb"
                r"|timestamptz|double)", body, re.M)
        for table, body in re.findall(
                r"^ALTER TABLE zmem_passive\.(\w+)(.*?);$", text, re.M | re.S):
            found[table] += re.findall(r"ADD COLUMN (\w+)", body)
    return found


def test_every_postgres_column_is_read_or_named():
    """The command takes the columns from the catalog. This checks the
    statements that it makes from the columns of the shipped migrations."""
    from storelib import cutover

    tables = _migration_columns()
    assert len(tables) == 17 and "add_response" in tables["write_receipt"], sorted(tables)
    assert {"projection", "add_embedding"} <= set(tables["memory"])
    with _case() as case:
        report, _ = case.report("plan", "--source", case.store("source"))
    named = _named(report, "postgresql columns")
    driver, sent = {}, []
    exec(STAND_IN, driver)
    side = _pg()
    side["shape"]["columns"] = {table: [[name, False, False] for name in columns]
                                for table, columns in tables.items()}
    server = driver["_Connection"](side)

    def _execute(statement):
        sent.append(statement)
        return server.execute(statement)

    session = SimpleNamespace(execute=_execute, close=server.close)
    with mock.patch.dict(sys.modules, psycopg=SimpleNamespace(connect=lambda **_: session)):
        cutover._postgres_state("any")
    missed = set()
    for table, columns in tables.items():
        statement = "".join(text for text in sent if f'FROM zmem_passive."{table}" t' in text)
        missed |= {f"{table}.{name}" for name in columns
                   if f't."{name}"' not in statement and f"t.{name} -" not in statement}
        if table == "memory" and statement:
            removed = re.search(r"t\.projection - '\{(.*?)\}'", statement).group(1).split(",")
            missed |= {f"memory.projection.{name}" for name in removed
                       if f"t.projection->'{name}'" not in statement}
    assert missed == named, sorted(missed ^ named)


def test_more_rows_than_the_limit_block():
    """A table that is larger than the limit is never compared in part."""
    from storelib import cutover

    limit, driver = 60, {}
    exec(STAND_IN, driver)

    def _receipts(count):
        side = _pg(receipts=[[f"r{number}", 0, "s"] for number in range(count)])
        session = driver["_Connection"](side)
        return mock.patch.dict(sys.modules, psycopg=SimpleNamespace(
            connect=lambda **_: session))

    def _blocked(endpoint):
        try:
            cutover._state(endpoint, "candidate_incomplete")
        except cutover._Blocked as exc:
            return str(exc)
        return None

    with _case() as case, mock.patch.object(cutover, "MAX_RECORDS", limit):
        # The server must send one row more than the limit, or nobody sees it.
        assert cutover._pg_table("memory", [["id", False, True]]).endswith(
            f" LIMIT {limit + 1}")
        for count, expected in ((limit, None), (limit + 1, "too_many_records")):
            store = case.store(f"rows-{count}", count)
            assert _blocked(("sqlite", store)) == expected, count
            with _receipts(count):
                assert _blocked(("postgresql", "any")) == expected, count


def test_ids_that_cannot_be_told_apart():
    shown = "sha256:" + hashlib.sha256(PRIVATE.encode()).hexdigest()[:32]
    with _case() as case:
        source, twice = case.store("source"), case.store("twice")
        for path, contents in ((source, ["same"]), (twice, ["lost", "same"])):
            with contextlib.closing(sqlite3.connect(path)) as conn:
                for content in contents:
                    case.add(conn, None, content=content)  # an import can bring this
                conn.commit()
        _, blocked = case.compare(case.manifest(source), twice)
        assert blocked == {"duplicate_ids"}, blocked
        # An ID that looks like the shown digest of another ID is not that ID.
        source, other = case.store("text"), case.store("digest")
        for path, key in ((source, PRIVATE), (other, shown)):
            with contextlib.closing(sqlite3.connect(path)) as conn:
                case.add(conn, key, content="same")
                conn.commit()
        _, blocked = case.compare(case.manifest(source), other)
        assert blocked == {"confirmed_loss", "unexpected_differences"}, blocked


def test_import_is_blocked_by_rows_outside_memory():
    with _case() as case:
        store = case.store("source")
        case.change(store, ("INSERT INTO entity VALUES ('e', 'tool', ?, ?, ?)",
                            (PRIVATE, BEFORE, BEFORE)))
        report, blocked = case.report("plan", "--source", store)
        assert report["source"]["records"] == 0
        assert blocked == {"import_unavailable", "target_not_named"}, blocked


def test_manifest_file_names():
    with _case() as case:
        store = case.store("source")
        for name in ("store.sqlite-WAL", "store.sqlite-Shm.", "store.sqlite:x"):
            case.invalid("plan", "--source", store, "--manifest-out", store.parent / name)


def test_restart_limit_is_in_the_report():
    with _case() as case:
        report, _ = case.report("plan", "--source", case.store("source"))
        assert any("not restarted since the manifest" in text for text in report["limits"])


def test_manifest_with_missing_fields_is_invalid():
    with _case() as case:
        source = case.store("source", 1)
        manifest, good = case.manifest(source), case.copy(source, "good")
        for change in ({"in_flight": {}}, {"classes": {}}, {"captured_at": float("nan")},
                       {"captured_at": None}, {"capabilities": None}, {"authority": 1}):
            case.invalid("compare", "--manifest", case.reseal(manifest, **change),
                         "--candidate", good, "--cut", CUT)


if __name__ == "__main__":
    checks = [check for name, check in list(globals().items()) if name.startswith("test_")]
    for check in checks:
        check()
        print(f"{check.__name__}: ok", flush=True)
    print(f"Ran {len(checks)} tests")
