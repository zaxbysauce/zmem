"""Issue #630 (E1): opt-in bounded ``entity-list`` summary pages.

AC1 test_page    -- small stable page, byte cap, bounded materialization (25k)
AC2 test_aliases -- aliases loaded in bounded page batches, order preserved
AC3 test_resume  -- joined pages equal the legacy export; catalog changes are
                    reported as a stale cursor

The legacy expectations are literals taken from the base output format.

Run: python -X utf8 tests/test_product_entities.py
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from contextlib import closing
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS / "store.py"
TS = "2026-01-01T00:00:00Z"
CLOCK = "2026-09-10T00:00:00Z"


class Catalog:
    """A throwaway store driven through the real ``store.py``."""

    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="zmem-entity-page-")
        self.path = str(Path(self.root) / "store.sqlite")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("ZMEM_")}
        self.env.update(ZMEM_STORE=self.path, ZMEM_DATA=self.root,
                        ZMEM_MODELS_DIR=str(Path(self.root) / "models"),
                        ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_TEST_NOW=CLOCK,
                        PYTHONUTF8="1")
        self.ok("entity-list", "--json")  # mints the schema

    def close(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run(self, *args, **env):
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(STORE_PY), *args],
            env={**self.env, **env}, capture_output=True, timeout=300)

    def ok(self, *args, **env):
        proc = self.run(*args, **env)
        assert proc.returncode == 0, (args, proc.returncode, proc.stdout[-2000:],
                                      proc.stderr[-2000:])
        return proc.stdout

    def page(self, *args, **env):
        return json.loads(self.ok("entity-list", "--json", *args, **env))

    def refused(self, *args, **env):
        proc = self.run("entity-list", "--json", *args, **env)
        assert proc.returncode == 2, (args, proc.returncode, proc.stdout[-500:],
                                      proc.stderr[-500:])
        return json.loads(proc.stdout)

    def sql(self, statement, params=(), many=False):
        with closing(sqlite3.connect(self.path)) as conn:
            with conn:
                if many:
                    conn.executemany(statement, params)
                else:
                    conn.execute(statement, params)

    def add(self, rows, aliases=()):
        self.sql("INSERT INTO entity(id, kind, canonical_name, created_at, "
                 "updated_at) VALUES (?,?,?,?,?)",
                 [(i, k, n, TS, TS) for i, k, n in rows], many=True)
        self.sql("INSERT INTO entity_alias(entity_id, alias_norm) VALUES (?,?)",
                 list(aliases), many=True)


def _order(items):
    return sorted(items, key=lambda it: (it["kind"], it["name"], it["id"]))


def _all_pages(cat, *args):
    items, revisions, cursor = [], set(), None
    for _ in range(1000):
        page = cat.page(*args, *(["--cursor", cursor] if cursor else []))
        items.extend(page["results"])
        revisions.add(page["revision"])
        cursor = page["next_cursor"]
        if cursor is None:
            assert page["omitted_count"] == 0
            return items, revisions
        assert page["results"], "a continuation must make progress"
    raise AssertionError("pagination did not terminate")


def _library():
    sys.path.insert(0, str(SCRIPTS))
    from storelib import entity
    return entity


def _traced_page(cat, **kwargs):
    """Run one page in process; return (payload, SQL statements, peak bytes)."""
    entity = _library()
    statements: list[str] = []
    previous = os.environ.get("ZMEM_TEST_NOW")
    os.environ["ZMEM_TEST_NOW"] = CLOCK
    try:
        with closing(sqlite3.connect(cat.path)) as conn:
            conn.row_factory = sqlite3.Row
            conn.set_trace_callback(statements.append)
            tracemalloc.start()
            try:
                payload = entity.entity_list_page(conn, **kwargs)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
    finally:
        if previous is None:
            os.environ.pop("ZMEM_TEST_NOW", None)
        else:
            os.environ["ZMEM_TEST_NOW"] = previous
    return payload, statements, peak


def test_page():
    cat = Catalog()
    try:
        # Legacy byte identity, pinned as literals.
        cat.add([("e1", "tool", "Alpha"), ("e2", "host", "bet\u00e1")],
                [("e1", "alpha"), ("e1", "al"), ("e2", "bet\u00e1")])
        human = cat.ok("entity-list").decode("utf-8").replace("\r\n", "\n")
        assert human == (
            "[e2] kind=host links=0 :: bet\u00e1 aliases[bet\u00e1]\n"
            "[e1] kind=tool links=0 :: Alpha aliases[al,alpha]\n"), human
        legacy = cat.ok("entity-list", "--json").decode("utf-8")
        expected = [
            {"id": "e2", "kind": "host", "name": "bet\u00e1",
             "aliases": ["bet\u00e1"], "links": 0},
            {"id": "e1", "kind": "tool", "name": "Alpha",
             "aliases": ["al", "alpha"], "links": 0},
        ]
        assert legacy.replace("\r\n", "\n") == json.dumps(expected, indent=2) + "\n"
        cat.sql("DELETE FROM entity")
        cat.sql("DELETE FROM entity_alias")

        # The 25k-scale fixture, with multibyte names at the front of the order.
        rows = [("e%05d" % i, "tool" if i % 2 else "other",
                 ("\u00e9\U0001f600-%05d" if i < 200 else "n-%05d") % i)
                for i in range(25000)]
        cat.add(rows, [(r[0], "alias-" + r[0]) for r in rows])
        full_bytes = cat.ok("entity-list", "--json")
        full = _order(json.loads(full_bytes))

        raw = cat.ok("entity-list", "--json", "--limit", "50")
        page = json.loads(raw)
        assert sorted(page) == ["next_cursor", "omitted_count", "results", "revision"]
        assert len(page["results"]) == 50 and page["omitted_count"] == 24950
        assert page["next_cursor"]
        assert all(sorted(r) == ["alias_count", "id", "kind", "links", "name"]
                   for r in page["results"])
        assert [r["id"] for r in page["results"]] == [r["id"] for r in full[:50]]
        assert [r["name"] for r in page["results"]] == [r["name"] for r in full[:50]]
        assert all(r["alias_count"] == 1 and r["links"] == 0 for r in page["results"])
        assert len(raw) < 16384 < len(full_bytes) // 100

        only = cat.page("--limit", "2", "--fields", "name")
        assert all(sorted(r) == ["alias_count", "id", "name"] for r in only["results"])

        # Byte cap: exact UTF-8 size of the whole reply, never a cut code point.
        args = ("entity-list", "--json", "--limit", "50", "--max-response-bytes")
        capped = cat.ok(*args, "2048")
        assert len(capped) <= 2048
        first = json.loads(capped.decode("utf-8"))
        count = len(first["results"])
        assert 0 < count < 50 and first["omitted_count"] == 25000 - count
        exact = cat.ok(*args, str(len(capped)))
        assert exact == capped
        below = cat.ok(*args, str(len(capped) - 1))
        assert len(below) < len(capped)
        assert len(json.loads(below)["results"]) == count - 1
        resumed = cat.page("--limit", "3", "--cursor", first["next_cursor"])
        assert [r["id"] for r in resumed["results"]] == [
            r["id"] for r in full[count:count + 3]]

        # One entity larger than the cap is an explicit error, not an empty page.
        cat.add([("big", "command", "big")],
                [("big", "big-%04d" % i) for i in range(2000)])
        error = cat.refused("--limit", "5", "--fields", "aliases",
                            "--max-response-bytes", "1024")
        assert error["code"] == "minimum_budget", error
        assert error["action"] == "increase_budget_or_reduce_fields", error
        assert error["minimum_required_bytes"] > 1024

        assert cat.refused("--limit", "0")["code"] == "invalid_budget"
        assert cat.refused("--limit", "1001")["code"] == "invalid_budget"
        assert cat.refused("--fields", "nope")["code"] == "invalid_fields"
        assert b"json_required" in cat.run("entity-list", "--limit", "5").stdout
        remote = cat.run("entity-list", "--limit", "5", "--json",
                         ZMEM_REMOTE_URL="http://127.0.0.1:9", ZMEM_STORE="")
        assert remote.returncode == 2
        assert b"this command runs on the hub" in remote.stderr, remote.stderr

        # Materialization: one page must not build the catalog in memory.
        _payload, _statements, peak = _traced_page(cat, limit=50)
        assert peak < 4 * 1024 * 1024, peak
    finally:
        cat.close()


def test_aliases():
    cat = Catalog()
    try:
        rows = [("e%04d" % i, "tool", "n-%04d" % i) for i in range(1000)]
        aliases = [("e0001", "one")]
        aliases += [("e0002", a) for a in ("zeta", "\u00e9", "Beta", "alpha")]
        aliases += [(r[0], "bulk-" + r[0]) for r in rows[3:]]
        cat.add(rows, aliases)
        legacy = {it["id"]: it["aliases"]
                  for it in json.loads(cat.ok("entity-list", "--json"))}
        page = cat.page("--limit", "3", "--fields", "aliases")["results"]
        assert [r["aliases"] for r in page] == [
            [], ["one"], ["Beta", "alpha", "zeta", "\u00e9"]]
        assert [r["alias_count"] for r in page] == [0, 1, 4]
        assert all(r["aliases"] == legacy[r["id"]] for r in page)
        counts = cat.page("--limit", "3", "--fields", "name")["results"]
        assert [r["alias_count"] for r in counts] == [0, 1, 4]
        assert all("aliases" not in r for r in counts)

        entity = _library()
        for limit, batches in ((50, 1), (1000, -(-1000 // entity.ENTITY_PAGE_BATCH))):
            payload, statements, _peak = _traced_page(
                cat, limit=limit, fields="aliases,links",
                max_response_bytes=1048576)
            assert len(payload["results"]) == limit
            alias_reads = [s for s in statements
                           if "FROM entity_alias WHERE" in s]
            link_reads = [s for s in statements if "FROM memory_entity" in s]
            assert len(alias_reads) == batches, (limit, len(alias_reads))
            assert len(link_reads) == batches, (limit, len(link_reads))
            assert len(statements) <= 6 + 2 * batches, len(statements)
        assert entity.ENTITY_PAGE_BATCH <= 999
    finally:
        cat.close()


def test_resume():
    cat = Catalog()
    try:
        rows = [("t%02d" % i, "tool", "same" if i % 3 == 0 else "n-%02d" % i)
                for i in range(11)]
        rows += [("h1", "host", "same"), ("h2", "host", "same")]
        cat.add(rows, [(r[0], "a-" + r[0]) for r in rows])
        legacy = json.loads(cat.ok("entity-list", "--json"))
        items, revisions = _all_pages(cat, "--limit", "3")
        assert [i["id"] for i in items] == [i["id"] for i in _order(legacy)]
        assert len(revisions) == 1
        tools, _ = _all_pages(cat, "--limit", "4", "--kind", "tool")
        assert [i["id"] for i in tools] == [
            i["id"] for i in _order(legacy) if i["kind"] == "tool"]

        def issue():
            return cat.page("--limit", "3")["next_cursor"]

        def stale(cursor, *args):
            error = cat.refused("--limit", "3", "--cursor", cursor, *args)
            assert error == {"code": "stale_cursor", "action": "restart"}, error

        # Negative control: links and memories do not change the catalog.
        cursor = issue()
        cat.sql("INSERT INTO memory_entity(memory_id, entity_id, role) "
                "VALUES ('m1','t01','mentions')")
        assert cat.page("--limit", "3", "--cursor", cursor)["results"]

        def insert():
            cat.add([("new", "tool", "a-first")])

        def delete():
            cat.sql("DELETE FROM entity WHERE id='new'")

        def rename():
            cat.sql("UPDATE entity SET canonical_name='renamed' WHERE id='t10'")

        def add_alias():
            cat.sql("INSERT INTO entity_alias VALUES ('t10','extra')")

        def swap_alias():
            cat.sql("UPDATE entity_alias SET alias_norm='swapped' "
                    "WHERE alias_norm='extra'")

        def substitute():
            cat.sql("DELETE FROM entity WHERE id='t08'")
            cat.add([("t08b", "tool", "n-08")])

        def merge():
            cat.ok("entity-merge", "--from", "t05", "--to", "t04", "--confirm")

        for change in (insert, delete, rename, add_alias, swap_alias,
                       substitute, merge):
            cursor = issue()
            before = cat.page("--limit", "3")["revision"]
            change()
            assert cat.page("--limit", "3")["revision"] != before, change.__name__
            stale(cursor)

        stale(issue(), "--kind", "tool")
        stale(issue(), "--fields", "name")
        assert cat.refused("--limit", "3", "--cursor", "junk!")["code"] == "invalid_cursor"

        # Each page renews the cursor: the 15 minute limit is idle time.
        at = lambda minute: {"ZMEM_TEST_NOW": "2026-09-10T00:%02d:00Z" % minute}
        first = cat.page("--limit", "3", **at(0))["next_cursor"]
        second = cat.page("--limit", "3", "--cursor", first, **at(14))["next_cursor"]
        assert cat.page("--limit", "3", "--cursor", second, **at(28))["results"]
        assert cat.refused("--limit", "3", "--cursor", second,
                           **at(30))["code"] == "stale_cursor"
    finally:
        cat.close()


if __name__ == "__main__":
    suite = unittest.TestSuite(
        unittest.FunctionTestCase(case)
        for case in (test_page, test_aliases, test_resume))
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
