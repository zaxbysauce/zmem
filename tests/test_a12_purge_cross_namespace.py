"""Issue #710: purge deletes rows of another namespace only with a flag.

An imported row can name a superseded row of another namespace as its older
version. Without --allow-cross-namespace, purge refuses and changes nothing.

    python tests/test_a12_purge_cross_namespace.py
"""
from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import sys

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import holds, purge_store, run_checks

FLAG = "--allow-cross-namespace"
CRAFTED = "cccccccc-0000-4000-8000-000000000001"
A, B = "project:a", "project:b"
PEER = ("--trust", "untrusted-peer", "--allow-namespace", A,
        "--allow-namespace", B)
WORDS = ("quibbleflux", "marzipane", "gribblenock", "snorkelwump")


def _summary(box, member, ns):
    """An episode of ``ns`` with ``member`` and a summary that quotes it."""
    summary = box.add("episode summary: quibbleflux and so on", ns=ns)
    box.sql("INSERT INTO episode (id, namespace, started_at, "
            "summary_memory_id) VALUES ('ep', ?, 'x', ?)", (ns, summary))
    box.sql("INSERT INTO episode_memory (episode_id, memory_id) "
            "VALUES ('ep', ?)", (member,))
    return summary


def _attack(box, options=PEER):
    """Import a row of A that names a superseded row of B as its older
    version. Return the row of B, its live successor and the summary."""
    victim = box.add("quibbleflux wording of the old version", ns=B)
    successor = box.update(victim, "marzipane wording of the new version")
    summary = _summary(box, victim, B)
    path = box.root / "peer.jsonl"
    path.write_text(json.dumps({
        "id": CRAFTED, "namespace": A, "type": "lesson",
        "content": "gribblenock snorkelwump crafted peer note", "tags": "",
        "source_ref": "", "confidence": 0.9, "signal": "none",
        "ingestion_ts": "2026-09-29T00:00:00Z", "update_of": victim}) + "\n",
        encoding="utf-8")
    box.ok("ingest-jsonl", "--in", str(path), *options)
    assert box.sql("SELECT update_of FROM memory WHERE id=?", (CRAFTED,)) == [
        (victim,)], "precondition: the import kept the link"
    return victim, successor, summary


def _state(box):
    """Every row of every table, and the bytes of every backup file."""
    with contextlib.closing(sqlite3.connect(box.store)) as conn:
        names = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'memory_vec%' ORDER BY name")]
        assert {"memory", "memory_fts", "episode", "purged_id"} <= set(names)
        tables = {name: sorted(map(repr, conn.execute(
            'SELECT * FROM "%s"' % name))) for name in names}
    files = {path.name: path.read_bytes() for path in box.backups.glob("*")}
    return tables, files


def _refused(box, before, result, ids, namespaces):
    """Exit 4, one message with the ids, the namespaces and the flag, and
    not one changed row or backup byte."""
    assert result.returncode == 4, (result.returncode, result.stderr)
    (line,) = [text for text in result.stderr.splitlines()
               if "REFUSED" in text]
    for part in (FLAG, *ids, *namespaces):
        assert part in line, (part, line)
    for word in WORDS:
        assert word not in result.stderr + result.stdout, word
    tables, files = _state(box)
    assert set(tables) == set(before[0])
    for name, rows in before[0].items():
        assert tables[name] == rows, name
    assert files == before[1], sorted(files)


def _scrub(box):
    return ["--scrub-backups", "--out-dir", str(box.backups)]


def test_crafted_chain_is_refused_by_default():
    for options in (PEER, ()):
        for scrub in (False, True):
            with purge_store() as box:
                victim, _, summary = _attack(box, options)
                box.backup("store-1.sqlite")
                before = _state(box)
                result = box.purge(CRAFTED, extra=_scrub(box) if scrub else ())
                _refused(box, before, result, (victim, summary), (B,))
                assert result.stdout == "", result.stdout


def test_flag_purges_the_whole_chain():
    with purge_store() as box:
        victim, successor, summary = _attack(box)
        snapshot = box.backup("store-1.sqlite")
        result = box.purge(CRAFTED, extra=[FLAG, "--json", *_scrub(box)])
        assert result.returncode == 0, result.stderr
        assert box.ids() == box.ids(snapshot) == {successor}
        payload = json.loads(result.stdout)
        assert set(payload["purged"]) == {CRAFTED, victim}
        assert payload["deleted_summaries"] == [summary]
        assert payload["namespaces"] == [A, B]
        for part in (CRAFTED, victim, summary, A, B):
            assert part in result.stderr, (part, result.stderr)
        assert not holds(box.store, "quibbleflux")


def test_one_namespace_needs_no_flag():
    with purge_store() as box:
        first = box.add("quibbleflux wording of the old version", ns=A)
        second = box.update(first, "marzipane wording of the new version")
        _summary(box, first, A)
        other = box.add("an unrelated note that stays", ns=B)
        snapshot = box.backup("store-1.sqlite")
        result = box.purge(second, extra=_scrub(box))
        assert result.returncode == 0, result.stderr
        assert box.ids() == box.ids(snapshot) == {other}
        assert FLAG not in result.stderr and "REFUSED" not in result.stderr


def test_an_id_of_the_other_namespace_does_not_authorise_the_chain():
    """The operator purges the crafted row and an unrelated row of B."""
    with purge_store() as box:
        victim, _, summary = _attack(box)
        unrelated = box.add("an unrelated note", ns=B)
        before = _state(box)
        for ids in ((CRAFTED, unrelated), (unrelated, CRAFTED)):
            _refused(box, before, box.purge(*ids), (victim, summary), (B,))


def test_a_named_row_needs_no_flag():
    """The operator typed the id of the row of B, so its chain may go too."""
    with purge_store() as box:
        victim, successor, _ = _attack(box)
        result = box.purge(CRAFTED, victim)
        assert result.returncode == 0, result.stderr
        assert box.ids() == {successor}


def test_chains_of_two_namespaces_need_no_flag():
    with purge_store() as box:
        ends = []
        for ns in (A, B):
            first = box.add("quibbleflux wording for " + ns, ns=ns)
            ends.append(box.update(first, "marzipane wording for " + ns))
        result = box.purge(*ends)
        assert result.returncode == 0, result.stderr
        assert box.ids() == set()


def _allow_null_namespace(box):
    """A damaged store: column namespace without its NOT NULL."""
    with contextlib.closing(sqlite3.connect(box.store)) as conn:
        (ddl,) = conn.execute("SELECT sql FROM sqlite_master WHERE "
                              "type='table' AND name='memory'").fetchone()
        loose = re.sub(r"(namespace\s+TEXT)\s+NOT NULL", r"\1", ddl, count=1)
        assert loose != ddl
        conn.execute("PRAGMA writable_schema=ON")
        conn.execute("UPDATE sqlite_master SET sql=? WHERE type='table' "
                     "AND name='memory'", (loose,))
        conn.commit()


def test_namespaces_are_compared_exactly():
    # (namespace of the older version, of the named row, in the message)
    differ = [("", A, "''"), (A, "", A), ("Project:A", A, "Project:A"),
              (A + " ", A, "'project:a '"), (A, A + "\u200b", A),
              (None, A, "NULL"), (A, None, A), (None, "", "NULL"),
              ("", None, "''")]
    wrong = {}
    for old, new, shown in differ + [(ns, ns, None) for ns in (
            "", None, "Project:A")]:
        with purge_store() as box:
            first = box.add("quibbleflux wording of the old version", ns=A)
            second = box.update(first, "marzipane wording of the new version")
            _allow_null_namespace(box)
            for mid, ns in ((first, old), (second, new)):
                box.sql("UPDATE memory SET namespace=? WHERE id=?", (ns, mid))
            before = _state(box)
            result = box.purge(second)
            try:
                if shown is None:
                    assert result.returncode == 0, result.stderr
                    assert box.ids() == set()
                else:
                    _refused(box, before, result, (first,), (shown,))
            except AssertionError as exc:
                wrong[old, new] = str(exc)[-400:]
    assert not wrong, wrong


def test_json_reports_the_refusal():
    with purge_store() as box:
        victim, _, summary = _attack(box)
        before = _state(box)
        result = box.purge(CRAFTED, extra=["--json"])
        _refused(box, before, result, (victim, summary), (B,))
        payload = json.loads(result.stdout)
        rows = {row["id"]: row for row in payload.pop("cross_namespace_rows")}
        assert payload == {
            "result": "refused", "reason": "cross_namespace", "exit_code": 4,
            "purged": [], "override_flag": FLAG}, payload
        assert rows == {
            mid: {"id": mid, "namespace": B, "kind": "deletion",
                  "found_in": "store.sqlite"}
            for mid in (victim, summary)}, rows


def test_summary_of_another_namespace_is_refused():
    """No chain: the named row is a member of an episode of B."""
    with purge_store() as box:
        member = box.add("quibbleflux wording of a shared note", ns=A)
        summary = _summary(box, member, B)
        before = _state(box)
        _refused(box, before, box.purge(member), (summary,), (B,))
        result = box.purge(member, extra=[FLAG])
        assert result.returncode == 0, result.stderr
        assert box.ids() == set()


def test_link_from_another_namespace_is_only_cleared():
    """No row of B is deleted, so the flag is not needed."""
    with purge_store() as box:
        first = box.add("quibbleflux wording of the old version", ns=A)
        second = box.update(first, "marzipane wording", "--namespace", B)
        result = box.purge(first)
        assert result.returncode == 0, result.stderr
        assert box.sql("SELECT id, update_of FROM memory") == [(second, "")]


# -- backups -----------------------------------------------------------------

def _attack_only_in_backup(box):
    """Only the backup still has the link to the row of B."""
    found = _attack(box)
    box.backup("store-1.sqlite")
    box.sql("UPDATE memory SET update_of='' WHERE id=?", (CRAFTED,))
    return found


def test_chain_in_a_backup_is_refused_before_the_live_purge():
    with purge_store() as box:
        victim, _, summary = _attack_only_in_backup(box)
        box.backup("store-2.sqlite")
        before = _state(box)
        result = box.purge(CRAFTED, extra=["--json", *_scrub(box)])
        _refused(box, before, result, (victim, summary, "store-1.sqlite"),
                 (B,))
        assert {row["found_in"] for row in json.loads(result.stdout)[
            "cross_namespace_rows"]} == {"store-1.sqlite"}


def test_flag_purges_the_chain_in_a_backup():
    with purge_store() as box:
        victim, successor, summary = _attack_only_in_backup(box)
        result = box.purge(CRAFTED, extra=[FLAG, *_scrub(box)])
        assert result.returncode == 0, result.stderr
        assert box.ids() == {victim, successor, summary}
        assert box.ids(box.backups / "store-1.sqlite") == {successor}
        for part in (victim, summary, B):
            assert part in result.stderr, (part, result.stderr)


def test_backup_that_the_first_check_missed_is_not_changed():
    """For example, another store saved it after the check."""
    with purge_store() as box:
        victim, _, _ = _attack_only_in_backup(box)
        before = _state(box)[1]
        result = box.purge_with_fault(
            "purge._cross_namespace_in_backups = lambda *a, **k: []", CRAFTED,
            options=", scrub_backups=True, out_dir=%r" % str(box.backups))
        assert result.returncode == 6, result.stderr
        assert FLAG in result.stderr and victim in result.stderr
        assert _state(box)[1] == before


def test_backup_from_before_a_rename_needs_no_flag():
    """The backup has the older version under the old name of the namespace.
    The live store shows that it belongs to the namespace of the named row."""
    with purge_store() as box:
        first = box.add("quibbleflux wording of the old version", ns=A)
        snapshot = box.backup("store-1.sqlite")
        box.ok("rekey-namespace", "--from", A, "--to", B, "--confirm")
        second = box.update(first, "marzipane wording of the new version")
        result = box.purge(second, extra=_scrub(box))
        assert result.returncode == 0, result.stderr
        assert box.ids() == box.ids(snapshot) == set()


def test_second_run_needs_no_flag_for_the_rows_of_the_first():
    """The first run had the flag and already removed these ids."""
    with purge_store() as box:
        _, successor, _ = _attack(box)
        snapshot = box.backup("store-1.sqlite")
        first = box.purge(CRAFTED, extra=[FLAG])
        assert first.returncode == 0, first.stderr
        result = box.purge(CRAFTED, extra=_scrub(box))
        assert result.returncode == 0, result.stderr
        assert box.ids(snapshot) == {successor}


if __name__ == "__main__":
    sys.exit(run_checks(globals()))
