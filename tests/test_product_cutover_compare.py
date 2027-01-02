"""What ``store.py cutover`` compares, and what it must not call equal (#772).

The helpers and the ``psycopg`` stand-in come from test_product_cutover. The
stand-in returns canned rows and runs no SQL. check_cutover in
tests/frozen/run_557_pg_gateway.py runs the statements on a real server.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import _store_guard  # noqa: F401

from test_product_cutover import (
    AFTER, BEFORE, CUT, NOW, STAND_IN, _case, _id, _pg, _totals,
)


def _connect(side):
    """Run _postgres_state on the stand-in; return (state, statements, options)."""
    from storelib import cutover

    driver, sent, options = {}, [], {}
    exec(STAND_IN, driver)
    server = driver["_Connection"](side)

    def _execute(statement):
        sent.append(statement)
        return server.execute(statement)

    def _open(**given):
        options.update(given)
        return SimpleNamespace(execute=_execute, close=server.close)

    with mock.patch.dict(sys.modules, psycopg=SimpleNamespace(connect=_open)):
        state = cutover._postgres_state("any")
    return state, sent, options["options"]


def test_server_settings_that_change_a_digest_are_pinned():
    options = _connect(_pg())[2]
    for setting in ("extra_float_digits=1", "bytea_output=hex",
                    "quote_all_identifiers=off", "DateStyle=ISO",
                    "IntervalStyle=postgres"):
        assert f"-c {setting} " in options + " ", (setting, options)


def test_rights_that_are_not_compared_are_named():
    with _case() as case:
        report, _ = case.report("plan", "--source", case.store("source"))
    named = " | ".join(report["not_checked"])
    for part in ("rights on the database itself", "who granted a right",
                 "views", "outside schema zmem_passive"):
        assert part in named, (part, named)


def test_only_a_known_status_is_settled():
    with _case() as case:
        source = case.store("source", 1)
        manifest = case.manifest(source)
        expected = {
            **dict.fromkeys(("committed", "duplicate", "rejected", "blocked"), set()),
            **dict.fromkeys(("pending",), {"uncertain_work"}),
            **dict.fromkeys(("Pending", "expired", "in_progress", ""),
                            {"in_flight_unknown"}),
        }
        found = {}
        for number, status in enumerate(expected):
            candidate = case.copy(source, f"candidate-{number}")
            case.queue(candidate, json.dumps({"op_id": "q1", "status": status}) + "\n")
            found[status] = case.compare(manifest, candidate)[1]
        assert found == expected, found


def test_an_old_lost_link_is_not_hidden_by_a_newer_one():
    link = "INSERT INTO memory_link VALUES (?, ?, 'related', 0.5, ?)"
    with _case() as case:
        source = case.store("source", 3)
        case.change(source, (link, (_id(1), _id(2), BEFORE)),
                    (link, (_id(1), _id(3), AFTER)))
        manifest = case.manifest(source)
        found = {}
        for name, statement in {
                "old": f"DELETE FROM memory_link WHERE dst_id='{_id(2)}'",
                "new": f"DELETE FROM memory_link WHERE dst_id='{_id(3)}'",
                "changed_new": f"UPDATE memory_link SET score=0.4 WHERE dst_id='{_id(3)}'",
                "both": "DELETE FROM memory_link"}.items():
            report, blocked = case.compare(manifest, case.copy(source, name, statement))
            found[name] = (blocked, _totals(report["unexpected"]),
                           _totals(report["uncertain"]))
            for part in ("unexpected", "uncertain"):
                ids = report[part]["lineage"]["ids"]
                assert ids in ([], [_id(1)]), ids
        one = {"lineage": 1}
        assert found == {
            "old": ({"unexpected_differences"}, one, {}),
            "new": ({"uncertain_work"}, {}, one),
            "changed_new": ({"uncertain_work"}, {}, one),
            "both": ({"unexpected_differences", "uncertain_work"}, one, one)}, found


def test_a_row_without_a_primary_key_is_paired_by_its_unique_columns():
    """A changed row is one row, so the later of its two times counts."""
    with _case() as case:
        source = case.store("source", 2)
        case.change(
            source,
            ("INSERT INTO memory_link VALUES (?, ?, 'related', 0.5, ?)",
             (_id(1), _id(2), BEFORE)),
            ("INSERT INTO entity VALUES ('e1', 'tool', 'one', ?, ?)", (BEFORE, BEFORE)),
            ("INSERT INTO entity VALUES ('e2', 'tool', 'two', ?, ?)", (BEFORE, AFTER)),
            "INSERT INTO entity_alias VALUES ('e1', 'alias')")
        manifest = case.manifest(source)
        found = {}
        for name, statement in {
                "link": f"UPDATE memory_link SET score=0.4, created_at='{AFTER}'",
                "alias": "UPDATE entity_alias SET entity_id='e2'"}.items():
            report, blocked = case.compare(manifest, case.copy(source, name, statement))
            found[name] = (blocked, _totals(report["unexpected"]),
                           _totals(report["uncertain"]))
        assert found == {
            "link": ({"uncertain_work"}, {}, {"lineage": 1}),
            "alias": ({"uncertain_work"}, {}, {"other_records": 1})}, found


def test_postgres_links_keep_their_own_time():
    from storelib import cutover

    def _side(*links):
        side = _pg()
        side["shape"]["columns"]["memory_link"] = [
            ["created_at", True, False], ["dst_id", False, True],
            ["relation", False, True], ["src_id", False, True]]
        side["rows"]["memory"] = [[_id(1), BEFORE, None, None, None, "i", "l", "c"]]
        side["rows"]["memory_link"] = [[_id(1), NOW + offset, part, part]
                                       for offset, part in links]
        return side

    old, new = (-7200, "to-2"), (-1800, "to-3")
    state, sent, _ = _connect(_side(old, new))
    statement = next(text for text in sent if 'zmem_passive."memory_link" t' in text)
    assert statement.count('t."dst_id"') == 2, statement  # row digest and row key
    cut = NOW - 3600
    for candidate, expected in ((_side(new), ([_id(1)], [])),
                                (_side(old), ([], [_id(1)]))):
        unexpected, uncertain = cutover._differences(state, _connect(candidate)[0], cut)
        assert (unexpected["lineage"], uncertain["lineage"]) == expected


def test_a_manifest_of_the_first_format_is_not_compared():
    with _case() as case:
        source = case.store("source", 1)
        manifest = case.manifest(source)
        whole = json.loads(manifest.read_text(encoding="utf-8"))
        whole["version"] = 1
        manifest.write_text(json.dumps(whole), encoding="utf-8")
        report, blocked = case.compare(manifest, case.copy(source, "good"), CUT)
        assert blocked == {"source_manifest_unsupported"}, blocked
        assert report["unexpected"] is None
        detail = report["decision"]["blocking"][0]["detail"]
        assert "cutover plan --manifest-out" in detail, detail


def test_work_after_the_cut_is_not_a_difference_from_before_it():
    """A row without a time column takes the time of the row that made it."""
    from storelib import links

    def _late_contradiction(path, first, second):
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.row_factory = sqlite3.Row
            links.add_link_pair(conn, first, second, "contradicts",
                                inferred=True, apply_trust=False)
            conn.commit()

    evidence = ("INSERT INTO evidence(id, session_id, moment, kind, ts, hash, excerpt, "
                "ref_path) VALUES ('ev', 's', 'm', 'edit', ?, 'h', 'x', 'p')")
    link = "INSERT INTO memory_link VALUES (?, ?, ?, 0.5, ?)"
    with _case() as case:
        base = case.store("source", 4)
        with contextlib.closing(sqlite3.connect(base)) as conn:
            links._ensure_contradiction_authority(conn)
            conn.commit()
        # A contradiction from before the cut.
        case.change(base, *((link, (_id(a), _id(b), "contradicts", BEFORE))
                            for a, b in ((3, 4), (4, 3))),
                    ("INSERT INTO contradiction_authority VALUES (?, ?, 'pending')",
                     (_id(3), _id(4))))

        def _between_old(path):
            _late_contradiction(path, _id(1), _id(2))

        def _new_memory(path):
            with contextlib.closing(sqlite3.connect(path)) as conn:
                case.add(conn, _id(5), created=AFTER)
                conn.commit()
            _late_contradiction(path, _id(5), _id(1))

        def _evidence_and_link(path):
            case.change(path, (evidence, (AFTER,)),
                        ("INSERT INTO memory_evidence VALUES (?, 'ev')", (_id(1),)),
                        (link, (_id(1), _id(2), "related", AFTER)))

        found = {}
        for number, work in enumerate((_between_old, _new_memory, _evidence_and_link)):
            source = case.copy(base, f"worked-{number}")
            work(source)
            report, blocked = case.compare(case.manifest(source),
                                           case.copy(base, f"restored-{number}"))
            found[work.__name__] = (blocked, _totals(report["unexpected"]),
                                    _totals(report["uncertain"]))
        lost = case.copy(base, "lost", "DELETE FROM contradiction_authority",
                         "DELETE FROM memory_link")
        report, blocked = case.compare(case.manifest(base), lost)
        found["old"] = (blocked, _totals(report["unexpected"]), _totals(report["uncertain"]))
        late = {"uncertain_work"}
        assert found == {
            "_between_old": (late, {}, {"lineage": 2}),
            "_new_memory": (late, {}, {"missing": 1, "lineage": 1}),
            "_evidence_and_link": (late, {}, {"lineage": 1, "other_records": 1}),
            "old": ({"unexpected_differences"}, {"lineage": 2}, {})}, found


def test_a_late_second_link_does_not_hide_a_lost_contradiction():
    """An import can leave a contradiction with one direction. Its record is as
    old as its first link, also when a time has an offset."""
    from storelib import links

    def _at(text, hours):
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return moment.astimezone(timezone(timedelta(hours=hours))).isoformat()

    link = "INSERT INTO memory_link VALUES (?, ?, 'contradicts', 0.5, ?)"
    found = []
    # With these offsets, the older time sorts last as text.
    for first, second in ((BEFORE, AFTER), (_at(BEFORE, 14), _at(AFTER, -12))):
        with _case() as case:
            base = case.store("source", 2)
            with contextlib.closing(sqlite3.connect(base)) as conn:
                links._ensure_contradiction_authority(conn)
                conn.commit()
            case.change(base, (link, (_id(2), _id(1), first)),
                        ("INSERT INTO contradiction_authority VALUES (?, ?, 'pending')",
                         (_id(1), _id(2))))
            lost = case.copy(base, "lost", "DELETE FROM contradiction_authority")
            case.change(base, (link, (_id(1), _id(2), second)))
            report, _ = case.compare(case.manifest(base), lost)
            found.append((_totals(report["unexpected"]), _totals(report["uncertain"])))
    assert found == [({"lineage": 1}, {"lineage": 1})] * 2, found


if __name__ == "__main__":
    checks = [check for name, check in list(globals().items()) if name.startswith("test_")]
    failed = 0
    for check in checks:
        try:
            check()
            print(f"{check.__name__}: ok", flush=True)
        except Exception as exc:  # noqa: BLE001 - report each check
            failed += 1
            print(f"{check.__name__}: FAIL {type(exc).__name__}: {str(exc)[:600]}",
                  flush=True)
    print(f"Ran {len(checks)} tests, {failed} failed")
    sys.exit(1 if failed else 0)
