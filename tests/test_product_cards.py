"""Issue #636 (E2): opt-in compact entity cards.

AC1 test_render -- byte budgets, citation count, expansion route
AC2 test_expand -- citations resolve or are marked unavailable
AC3 test_revert -- paged preview, confirmed rebuild, interruption, reversal

Run: python -X utf8 tests/test_product_cards.py
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import contextlib
import importlib
import io
import json
import os
import re
import sqlite3
import sys
import unittest
import uuid
from contextlib import closing
from unittest import mock

from test_product_entities import SCRIPTS, Catalog

SECRET = "password:SUPERSECRET12345"
CITE = re.compile(r"^- cite=(\S+@[0-9a-f]{16}) .*? text=(.*)$", re.MULTILINE)


def _mentions(cat, eid, contents, *, conf=0.6, taint=None, prefix=None):
    """Seed live memories linked to ``eid``; returns their ids in card order."""
    ids = []
    for i, content in enumerate(contents):
        mid = "%s-%02d" % (prefix or "m-" + eid, i)
        ids.append(mid)
        cat.sql(
            "INSERT INTO memory(id, namespace, type, content, tags, source_ref, "
            "signal, confidence, valid_from, ingestion_ts) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mid, "user:cards", "fact", content, "", "probe", "user",
             conf - i / 1000, "2026-01-01T00:00:00Z",
             "2026-01-01T00:00:%02dZ" % i))
        if taint:
            cat.sql("UPDATE memory SET taint=? WHERE id=?", (taint, mid))
        cat.sql("INSERT INTO memory_entity(memory_id, entity_id) VALUES (?,?)",
                (mid, eid))
    return ids


def _rows(cat, statement, params=()):
    with closing(sqlite3.connect(cat.path)) as conn:
        return conn.execute(statement, params).fetchall()


def _live_cards(cat):
    return dict(_rows(
        cat, "SELECT substr(source_ref, 6), content FROM memory "
             "WHERE type='entity_card' AND superseded_at IS NULL"))


def _sources(cat):
    # Every column but content_norm: raw test inserts leave it NULL and the
    # next writable open fills it (schema._heal_content_norms_incremental).
    columns = ", ".join(r[1] for r in _rows(cat, "PRAGMA table_info(memory)")
                        if r[1] != "content_norm")
    return _rows(cat, "SELECT %s FROM memory WHERE type != 'entity_card' "
                      "ORDER BY id" % columns)


def _dump(cat):
    with closing(sqlite3.connect(cat.path)) as conn:
        return [list(conn.execute("SELECT * FROM %s ORDER BY 1, 2" % table))
                for table in ("memory", "entity", "entity_alias",
                              "memory_entity", "meta")]


def _card(cat, *args):
    if args[0] in ("build", "refresh") and "--json" not in args:
        args = (*args, "--json")
    return json.loads(cat.ok("entity-card", *args))


def _refused(cat, *args):
    proc = cat.run("entity-card", *args)
    assert proc.returncode == 2, (args, proc.returncode, proc.stdout, proc.stderr)
    return proc


def _legacy_oracle(name, aliases, ids, contents):
    """The pre-#636 card format, written out by hand."""
    lines = ["Entity: " + name, "Kind: tool", "Aliases: " + aliases, "Mentions:"]
    lines += [
        "- score=%.6f last_seen=2026-01-01T00:00:%02dZ id=%s source_ref=probe "
        "text=%s" % (0.6 - i / 1000, i, mid, text)
        for i, (mid, text) in enumerate(zip(ids, contents))]
    lines += ["Last seen: 2026-01-01T00:00:%02dZ" % (len(ids) - 1), "Sources:"]
    lines += ["- " + mid for mid in ids]
    return "\n".join(lines) + "\n"


def test_render():
    cat = Catalog()
    try:
        family = ["al-%03d-\u00e9\U0001f600" % i for i in range(300)]
        cat.add([("e1", "tool", "Acme"), ("e2", "tool", "Beta")],
                [("e1", a) for a in family + [SECRET]] + [("e2", "beta")])
        long_text = "\u00e9\U0001f600 " * 15700  # about 47k characters
        contents = [long_text, "x" * 100 + " " + SECRET + " tail",
                    "three", "four", "five"]
        ids = _mentions(cat, "e1", contents)
        ids += _mentions(cat, "e1", ["from the web"], conf=0.1,
                         taint="untrusted_web", prefix="web")
        plain = ["beta note %d" % i for i in range(5)]
        beta_ids = _mentions(cat, "e2", plain)
        before = _sources(cat)

        # No new option: the legacy bytes are unchanged.
        _card(cat, "build", "e2", "--json")
        assert _live_cards(cat)["e2"] == _legacy_oracle("Beta", "beta", beta_ids, plain)

        _refused(cat, "build", "e1", "--compact", "--card-bytes", "100")
        _refused(cat, "build", "e1", "--compact", "--excerpt-bytes", "1")
        _refused(cat, "build", "e1", "--card-bytes", "2048")
        huge = "ab-" * 200
        cat.add([(huge, "tool", "Huge")])
        _mentions(cat, huge, ["h%d" % i for i in range(5)], prefix="huge")
        refused = _refused(cat, "build", huge, "--compact", "--card-bytes", "512")
        assert b"does not fit" in refused.stderr, refused.stderr
        cat.sql("DELETE FROM entity WHERE id=?", (huge,))
        cat.sql("DELETE FROM memory_entity WHERE entity_id=?", (huge,))
        cat.sql("DELETE FROM memory WHERE id LIKE 'huge-%'")

        _card(cat, "build", "e1", "--compact", "--card-bytes", "2048",
              "--excerpt-bytes", "120", "--json")
        text = _live_cards(cat)["e1"]
        assert len(text.encode("utf-8")) <= 2048, len(text.encode("utf-8"))
        assert text.startswith("Card: compact v1 card_bytes=2048 excerpt_bytes=120\n"
                               "Entity: Acme\n"), text[:200]
        cites = CITE.findall(text)
        assert [c.split("@")[0] for c, _ in cites] == ids[:len(cites)] and cites
        assert "Citations: %d of 6\n" % len(cites) in text
        assert re.search(r"^Aliases: .* \(\+\d+ more\)$", text, re.MULTILINE)
        assert "\nExpand: entity-card expand e1\n" in text
        excerpt = cites[0][1]
        assert len(excerpt.encode("utf-8")) <= 120 and excerpt.endswith("\u2026")
        assert long_text.startswith(excerpt[:-1]) and len(excerpt) > 10
        assert "SUPERSE" not in text and "\ufffd" not in text
        assert _sources(cat) == before, "display must not shorten memories"

        # Taint covers every selected source, shown or not.
        _card(cat, "refresh", "e1", "--compact", "--card-bytes", "900")
        text = _live_cards(cat)["e1"]
        assert len(text.encode("utf-8")) <= 900 and "web-00" not in text
        taint = _rows(cat, "SELECT taint FROM memory WHERE type='entity_card' "
                           "AND source_ref='card:e1' AND superseded_at IS NULL")
        assert taint == [("untrusted_web",)], taint

        # --legacy restores the old rendering.
        _card(cat, "refresh", "e2", "--compact")
        assert _live_cards(cat)["e2"].startswith("Card: compact v1 ")
        _card(cat, "refresh", "e2", "--legacy")
        assert _live_cards(cat)["e2"] == _legacy_oracle("Beta", "beta", beta_ids, plain)

        # The format is sticky, including through the cadence sweep.
        assert _card(cat, "refresh", "e1", "--json")["result"] == "unchanged"
        _mentions(cat, "e1", ["a newer mention"], conf=0.9, prefix="new")
        cat.ok("organize", "--force")
        updated = _live_cards(cat)["e1"]
        assert updated != text and updated.startswith(
            "Card: compact v1 card_bytes=900 excerpt_bytes=240\n"), updated
        assert "cite=new-00@" in updated
    finally:
        cat.close()


def test_expand():
    cat = Catalog()
    try:
        cat.add([("e1", "tool", "Acme"), ("e2", "tool", "Other")],
                [("e1", "acme"), ("e1", SECRET), ("e2", "other")])
        contents = ["long " + "y " * 23500, "uses " + SECRET, "retire me",
                    "supersede me", "move my namespace", "move my link",
                    "delete me", "edit me"]
        _mentions(cat, "e1", contents)
        _card(cat, "build", "e1", "--compact", "--card-bytes", "4096")
        cites = [c for c, _ in CITE.findall(_live_cards(cat)["e1"])]
        assert len(cites) == 8, cites

        def expand(*cited, historical=False):
            args = [a for cite in cited for a in ("--citation", cite)]
            if historical:
                args.insert(0, "--include-historical")
            return _card(cat, "expand", "e1", *args)["citations"]

        before = _dump(cat)
        first = expand(cites[0], cites[1])
        assert [c["status"] for c in first] == ["current", "current"]
        assert first[0]["content"] == contents[0]
        assert "SUPERSECRET" not in first[1]["content"]
        listing = _card(cat, "expand", "e1")
        assert [c["citation"] for c in listing["citations"]] == cites
        assert listing["aliases"] == ["acme", "[REDACTED_SECRET]"]
        assert _dump(cat) == before, "expansion is read-only"

        cat.sql("UPDATE memory SET valid_until='2026-02-01T00:00:00Z' "
                "WHERE id='m-e1-02'")
        cat.sql("UPDATE memory SET superseded_at='2026-02-01T00:00:00Z' "
                "WHERE id='m-e1-03'")
        cat.sql("UPDATE memory SET namespace='user:elsewhere' WHERE id='m-e1-04'")
        cat.sql("UPDATE memory_entity SET entity_id='e2' WHERE memory_id='m-e1-05'")
        cat.sql("DELETE FROM memory WHERE id='m-e1-06'")
        cat.sql("UPDATE memory SET content='edited' WHERE id='m-e1-07'")
        forged = "nope@" + "0" * 16
        results = expand(*cites[2:], forged)
        assert [(c["status"], c.get("reason")) for c in results] == [
            ("unavailable", "retired"), ("unavailable", "retired"),
            ("unavailable", "changed"), ("unavailable", "moved"),
            ("unavailable", "missing"), ("unavailable", "changed"),
            ("unavailable", "missing")], results
        assert all("content" not in c for c in results)

        history = expand(cites[2], cites[3], cites[4], historical=True)
        assert [c["status"] for c in history] == [
            "historical", "historical", "unavailable"]
        assert [c.get("content") for c in history] == [
            "retire me", "supersede me", None]
        assert history[1]["superseded_at"] == "2026-02-01T00:00:00Z"

        _refused(cat, "expand", "e1", "--citation", "no-revision")
        _refused(cat, "expand", "nobody")
        # Real ids are UUIDs: the secret mask must leave them usable.
        real = str(uuid.uuid4())
        cat.add([(real, "tool", "Real")])
        for mid in _mentions(cat, real, ["r%d" % i for i in range(5)], prefix="r"):
            new = str(uuid.uuid4())
            cat.sql("UPDATE memory SET id=? WHERE id=?", (new, mid))
            cat.sql("UPDATE memory_entity SET memory_id=? WHERE memory_id=?",
                    (new, mid))
        _card(cat, "build", real, "--compact")
        text = _live_cards(cat)[real]
        assert "\nExpand: entity-card expand %s\n" % real in text, text
        cited = [c for c, _ in CITE.findall(text)]
        assert len(cited) == 5, text
        followed = _card(cat, "expand", real,
                         *[a for c in cited for a in ("--citation", c)])
        assert {c["status"] for c in followed["citations"]} == {"current"}

        cat.ok("entity-merge", "--from", "e1", "--to", "e2", "--confirm")
        merged = expand(cites[0])
        assert [(c["status"], c["reason"]) for c in merged] == [
            ("unavailable", "moved")], merged

        # A broken store is a bounded reply, not a traceback.
        cat.sql("ALTER TABLE entity_alias RENAME TO entity_alias_gone")
        for args in (("expand", "e2"), ("rebuild", "--compact")):
            broken = _refused(cat, *args)
            assert b"Traceback" not in broken.stderr, broken.stderr
            assert json.loads(broken.stdout) == {
                "code": "unavailable", "action": "retry"}, broken.stdout
    finally:
        cat.close()


def test_revert():
    cat = Catalog()
    try:
        names = ["Same", "Same", "Alpha", "Zeta", "Mid", "Kappa", "Nocard"]
        rows = [("e%d" % i, "tool", name) for i, name in enumerate(names)]
        cat.add(rows, [(r[0], "a-" + r[0]) for r in rows])
        for eid, _kind, name in rows:
            if name != "Nocard":
                _mentions(cat, eid, ["%s note %d " % (eid, i) + "z" * 400
                                     for i in range(5)])
                _card(cat, "build", eid, "--json")
        legacy = _live_cards(cat)
        sources = _sources(cat)
        history = len(_rows(cat, "SELECT id FROM memory WHERE type='entity_card'"))
        expected = [r[0] for r in sorted(rows, key=lambda r: (r[1], r[2], r[0]))]

        def walk(*args, cursor=None):
            seen, actions = [], {}
            while True:
                page = _card(cat, "rebuild", "--limit", "3", *args,
                             *(["--cursor", cursor] if cursor else []))
                seen += [r["entity_id"] for r in page["results"]]
                actions.update((r["entity_id"], r["action"]) for r in page["results"])
                cursor = page["next_cursor"]
                if cursor is None:
                    return seen, actions

        _refused(cat, "rebuild")
        _refused(cat, "rebuild", "--compact", "--legacy")

        before = _dump(cat)
        seen, actions = walk("--compact")
        assert seen == expected, seen
        assert actions.pop("e6") == "skipped"
        assert set(actions.values()) == {"rebuild"}
        assert _dump(cat) == before, "preview must not write"

        # A same-count substitution invalidates the cursor, before any write.
        first = _card(cat, "rebuild", "--compact", "--limit", "3")
        assert first["confirmed"] is False
        cat.sql("UPDATE entity_alias SET alias_norm='swapped' WHERE entity_id='e6'")
        before = _dump(cat)
        stale = _refused(cat, "rebuild", "--compact", "--limit", "3", "--confirm",
                         "--cursor", first["next_cursor"])
        assert json.loads(stale.stdout)["code"] == "stale_cursor", stale.stdout
        assert _dump(cat) == before

        # Cancel inside a page, then rerun the same page.
        env = {k: v for k, v in cat.env.items() if k.startswith("ZMEM_")}
        with mock.patch.dict(os.environ, env):
            sys.path.insert(0, str(SCRIPTS))
            from storelib import entity
            real, calls = entity.refresh_entity_card, []

            def interrupted(conn, **kwargs):
                calls.append(kwargs["entity_id"])
                if len(calls) == 2:
                    raise KeyboardInterrupt
                return real(conn, **kwargs)

            with mock.patch.object(entity, "refresh_entity_card", interrupted), \
                    closing(sqlite3.connect(cat.path)) as conn:
                conn.row_factory = sqlite3.Row
                try:
                    entity.entity_card_rebuild(
                        conn, compact=(2048, 240), confirm=True, limit=3)
                except KeyboardInterrupt:
                    pass
                else:
                    raise AssertionError("the interruption did not propagate")
        live = _live_cards(cat)
        assert sorted(live) == sorted(legacy), "no card lost or duplicated"
        assert sum(t.startswith("Card: compact") for t in live.values()) == 1

        page = _card(cat, "rebuild", "--compact", "--limit", "3", "--confirm")
        assert [r["action"] for r in page["results"]] == [
            "unchanged", "rebuilt", "rebuilt"], page["results"]
        seen, _actions = walk("--compact", "--confirm", cursor=page["next_cursor"])
        assert [r["entity_id"] for r in page["results"]] + seen == expected
        assert all(t.startswith("Card: compact") for t in _live_cards(cat).values())

        seen, _actions = walk("--legacy", "--confirm")
        assert seen == expected
        assert _live_cards(cat) == legacy
        assert _sources(cat) == sources
        assert len(_rows(cat, "SELECT id FROM memory WHERE type='entity_card'")) \
            == history + 2 * len(legacy)

        # A card too large for the legacy format stays compact and is reported.
        cat.add([("big", "tool", "Big")], [("big", "big")])
        _mentions(cat, "big", ["b%d " % i + "w " * 20000 for i in range(5)])
        _card(cat, "build", "big", "--compact")
        compact = _live_cards(cat)["big"]
        proc = cat.run("entity-card", "rebuild", "--legacy", "--confirm",
                       "--limit", "20")
        assert proc.returncode == 1, (proc.returncode, proc.stderr)
        failed = {r["entity_id"]: r["action"]
                  for r in json.loads(proc.stdout)["results"]}
        assert failed["big"] == "failed" and failed["e2"] == "unchanged", failed
        assert _live_cards(cat)["big"] == compact

        # A header that outgrows its card budget fails that entity alone.
        wide = "wi-" * 83
        cat.add([(wide, "tool", "Wide")])
        _mentions(cat, wide, ["w%d" % i for i in range(5)], prefix="wide")
        _card(cat, "build", wide, "--compact", "--card-bytes", "512")
        stuck = _live_cards(cat)[wide]
        cat.add([], [(wide, "wide-alias-%02d" % i) for i in range(40)])
        _mentions(cat, "e2", ["fresh"], conf=0.9, prefix="fresh")
        sweep = cat.run("organize", "--force")
        assert sweep.returncode == 0, (sweep.returncode, sweep.stderr)
        assert b"does not fit" in sweep.stderr, sweep.stderr
        assert _live_cards(cat)[wide] == stuck
        assert "fresh-00" in _live_cards(cat)["e2"]
        page = _card(cat, "rebuild", "--compact", "--card-bytes", "512",
                     "--limit", "20")
        actions = {r["entity_id"]: r["action"] for r in page["results"]}
        assert actions[wide] == "failed" and actions["big"] == "rebuild", actions
    finally:
        cat.close()


@contextlib.contextmanager
def _in_process(cat):
    """The product library on ``cat``'s store, for calls that need injection."""
    env = {k: v for k, v in cat.env.items() if k.startswith("ZMEM_")}
    with mock.patch.dict(os.environ, env):
        sys.path.insert(0, str(SCRIPTS))
        with closing(sqlite3.connect(cat.path)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn


def test_edited_header():
    cat = Catalog()
    try:
        cat.add([("e1", "tool", "Acme")], [("e1", "acme")])
        notes = ["alpha", "bravo two", "charlie three", "delta", "echo five"]
        ids = _mentions(cat, "e1", notes)
        _card(cat, "build", "e1")
        legacy = _legacy_oracle("Acme", "acme", ids, notes)
        assert _live_cards(cat)["e1"] == legacy

        for card_bytes, excerpt_bytes in (
                (1, 32), (0, 240), (2048, 2), (2048, 0),
                (99999999999, 240), (2048, 99999999999)):
            head = "Card: compact v1 card_bytes=%d excerpt_bytes=%d\n" % (
                card_bytes, excerpt_bytes)
            cat.sql("UPDATE memory SET content=? WHERE type='entity_card' "
                    "AND superseded_at IS NULL", (head + legacy,))
            with _in_process(cat) as conn:
                organize = importlib.import_module("storelib.organize")
                counts = organize.refresh_entity_cards(conn)
            assert counts["refreshed"] == 1, (head, counts)
            assert _live_cards(cat)["e1"] == legacy, head
    finally:
        cat.close()


def test_embedding_failure():
    cat = Catalog()
    try:
        for eid, name in (("e1", "Alpha"), ("e2", "Mid"), ("e3", "Zeta")):
            cat.add([(eid, "tool", name)])
            _mentions(cat, eid, ["%s note %d" % (name, i) for i in range(5)])
            _card(cat, "build", eid)
        legacy = _live_cards(cat)

        with _in_process(cat) as conn:
            from storelib import entity, write
            from storelib.prepared_embedding import VectorPreparationUnavailable
            real = write.prepare_add_embedding

            def failing(connection, **kwargs):
                if "Entity: Mid" in kwargs["content"]:
                    raise VectorPreparationUnavailable("provider is down")
                return real(connection, **kwargs)

            out = io.StringIO()
            with mock.patch.object(write, "prepare_add_embedding", failing), \
                    contextlib.redirect_stdout(out):
                code, wrote = entity.cmd_entity_card_rebuild(
                    conn, compact=(2048, 240), confirm=True)

        assert (code, wrote) == (1, True)
        results = json.loads(out.getvalue())["results"]
        assert [(r["entity_id"], r["action"]) for r in results] == [
            ("e1", "rebuilt"), ("e2", "failed"), ("e3", "rebuilt")], results
        live = _live_cards(cat)
        assert live["e2"] == legacy["e2"]
        assert all(live[e].startswith("Card: compact") for e in ("e1", "e3"))
    finally:
        cat.close()


if __name__ == "__main__":
    suite = unittest.TestSuite(
        unittest.FunctionTestCase(case)
        for case in (test_render, test_expand, test_revert,
                     test_edited_header, test_embedding_failure))
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
