"""Issue #771: purge error paths and deny-list stamps of an old format.

    python tests/test_a12_purge_error_paths.py
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import sys

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import purge_store, run_checks

FLAG = "--allow-cross-namespace"
A, B = "project:a", "project:b"
PEER = ("--trust", "untrusted-peer", "--allow-namespace", A)
TARGET = "quibbleflux marzipane wording of the target row"
EVIDENCE = "eeeeeeee-0000-4000-8000-000000000001"
# SQL literals: each is a value that no version of purge writes.
BAD_STAMPS = (
    "X'00ff'",
    # A BLOB that looks like an evidence entry is still not one.
    "CAST('2026-01-01T00:00:00Z evidence' AS BLOB)",
    "CAST(X'ff2065766964656e6365' AS TEXT)",
    "NULL", "5", "1.5", "''", "'garbage evidence'",
    "'2026-01-01 00:00:00'", "'2026-01-01 evidence'",
)


def _backups(box):
    return ["--scrub-backups", "--out-dir", str(box.backups)]


def _set_stamp(box, mid, literal, path=None):
    """Put ``literal`` into purged_at, also NULL: the column loses NOT NULL."""
    with contextlib.closing(sqlite3.connect(path or box.store)) as conn:
        rows = conn.execute("SELECT id, purged_at FROM purged_id").fetchall()
        conn.execute("DROP TABLE purged_id")
        conn.execute("CREATE TABLE purged_id (id TEXT PRIMARY KEY, purged_at)")
        conn.executemany("INSERT INTO purged_id VALUES (?, ?)", rows)
        conn.execute("UPDATE purged_id SET purged_at=%s WHERE id=?" % literal,
                     (mid,))
        conn.commit()


def _clean(result, *secrets):
    text = result.stdout + result.stderr
    assert "Traceback" not in text, text
    for secret in secrets:
        assert secret not in text, text


def _zmem_lines(result):
    return [line for line in result.stderr.splitlines()
            if line.startswith("[zmem]")]


# -- item 1: a purged_at value that cannot be read ---------------------------

def test_bad_stamp_gives_one_line_and_blocks_an_import():
    for literal in BAD_STAMPS:
        with purge_store() as box:
            target = box.add(TARGET, ns=A)
            other = box.add("gribblenock snorkelwump other row", ns=A)
            assert box.purge(target).returncode == 0
            _set_stamp(box, target, literal)

            result = box.purge(target)
            assert result.returncode == 0, (literal, result.stderr)
            _clean(result, "quibbleflux")
            (line,) = _zmem_lines(result)
            assert "purged_at" in line and "1 " in line, (literal, line)

            path = box.root / "peer.jsonl"
            path.write_text(json.dumps({
                "id": target, "namespace": A, "type": "lesson",
                "content": TARGET, "tags": "", "source_ref": "",
                "confidence": 0.9, "signal": "none",
                "ingestion_ts": "2026-09-29T00:00:00Z"}) + "\n",
                encoding="utf-8")
            for options in ((), PEER):
                done = box.run("ingest-jsonl", "--in", str(path), *options)
                _clean(done)
                assert done.returncode == 0, (literal, options, done.stderr)
                assert target not in box.ids(), (literal, options)

            # The next purge writes its own stamp beside the bad one.
            result = box.purge(other)
            assert result.returncode == 0, (literal, result.stderr)
            _clean(result)


def test_bad_stamp_in_a_backup_does_not_skip_the_compaction():
    for literal in BAD_STAMPS:
        with purge_store() as box:
            target = box.add(TARGET)
            snapshot = box.backup("store-1.sqlite")
            assert box.purge(target).returncode == 0
            box.sql("DELETE FROM memory WHERE id=?", (target,), path=snapshot)
            box.sql("INSERT INTO purged_id VALUES (?, 'x')", (target,),
                    path=snapshot)
            _set_stamp(box, target, literal, path=snapshot)
            result = box.purge(target, extra=_backups(box))
            # Compacted, not skipped. An unreadable entry records no search.
            assert result.returncode == 6, (literal, result.stderr)
            _clean(result)
            assert "not verified store-1.sqlite" in result.stderr, (
                literal, result.stderr)


# -- item 3: an entry of an old format is never part of a run ----------------

def _two_purged(box, first_stamp, second_stamp):
    x = box.add("quibbleflux wording of the first row")
    y = box.add("gribblenock wording of the second row")
    snapshot = box.backup("store-1.sqlite")
    for mid, stamp in ((x, first_stamp), (y, second_stamp)):
        assert box.purge(mid).returncode == 0
        box.sql("UPDATE purged_id SET purged_at=? WHERE id=?", (stamp, mid))
    return x, y, snapshot


def test_old_date_and_time_stamps_of_one_day_are_not_one_run():
    with purge_store() as box:
        x, y, snapshot = _two_purged(
            box, "2026-12-27 10:00:00", "2026-12-27 11:00:00")
        result = box.purge(x, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        assert box.ids(snapshot) == {y}


def test_old_stamps_of_one_second_are_not_one_run_and_are_named():
    """An older client wrote only the time, so two runs can share it."""
    with purge_store() as box:
        x, y, snapshot = _two_purged(
            box, "2026-12-27T10:00:00Z", "2026-12-27T10:00:00Z")
        result = box.purge(x, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        assert box.ids(snapshot) == {y}
        (line,) = [text for text in result.stderr.splitlines() if y in text]
        assert "WARNING" in line, line
        # Naming the id too removes it.
        result = box.purge(x, y, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        assert box.ids(snapshot) == set()


# -- item 2: a sqlite3.Error before the deletion -----------------------------

def _refused(result, *secrets):
    assert result.returncode == 4, (result.returncode, result.stderr)
    _clean(result, *secrets)
    (line,) = [text for text in result.stderr.splitlines()
               if "REFUSED" in text]
    assert "Nothing was deleted" in line, line


def test_locked_store_is_a_refusal():
    with purge_store() as box:
        target = box.add(TARGET)
        with contextlib.closing(sqlite3.connect(box.store)) as holder:
            holder.execute("PRAGMA locking_mode=EXCLUSIVE")
            holder.execute("CREATE TABLE IF NOT EXISTS held (x)")
            holder.execute("INSERT INTO held VALUES (1)")
            holder.commit()
            _refused(box.purge(target), "quibbleflux")
        assert target in box.ids()


def test_store_that_another_writer_holds_is_a_refusal():
    with purge_store() as box:
        target = box.add(TARGET)
        with contextlib.closing(sqlite3.connect(
                box.store, isolation_level=None)) as holder:
            holder.execute("BEGIN IMMEDIATE")
            _refused(box.purge(target), "quibbleflux")
            holder.execute("ROLLBACK")
        assert target in box.ids()


def test_schema_version_that_cannot_be_used_is_a_refusal():
    for version in ("garbage", "99999"):
        with purge_store() as box:
            target = box.add(TARGET)
            box.sql("UPDATE meta SET value=? WHERE key='schema_version'",
                    (version,))
            _refused(box.purge(target), "quibbleflux")
            assert target in box.ids()


def test_error_after_the_deletion_says_that_it_was_committed():
    with purge_store() as box:
        target = box.add(TARGET)
        fault = ("import sqlite3\n"
                 "def broken(applied):\n"
                 "    raise sqlite3.OperationalError('injected')\n"
                 "purge._purged_contents = broken")
        result = box.purge_with_fault(fault, target)
        assert result.returncode == 6, (result.returncode, result.stderr)
        _clean(result, "quibbleflux")
        assert "was committed" in result.stderr, result.stderr
        assert target not in box.ids()


def test_file_that_is_no_database_is_a_refusal():
    with purge_store() as box:
        target = box.add(TARGET)
        for side in ("-wal", "-shm"):
            (box.root / ("store.sqlite" + side)).unlink(missing_ok=True)
        box.store.write_bytes(b"this is not a database " * 512)
        _refused(box.purge(target), "quibbleflux")


def test_damaged_page_is_a_refusal():
    with purge_store() as box:
        target = box.add(TARGET)
        with contextlib.closing(sqlite3.connect(box.store)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            (size,) = conn.execute("PRAGMA page_size").fetchone()
            (page,) = conn.execute("SELECT rootpage FROM sqlite_master "
                                   "WHERE name='memory'").fetchone()
        with box.store.open("r+b") as handle:
            handle.seek((page - 1) * size)
            handle.write(b"\xa5" * size)
        _refused(box.purge(target), "quibbleflux")


def test_error_that_quotes_a_cell_is_not_printed():
    """The sqlite3 decode error holds the text of the cell."""
    with purge_store() as box:
        target = box.add(TARGET)
        box.sql("UPDATE memory SET content="
                "CAST(CAST('zebraquux secret ' AS BLOB) || X'ff' AS TEXT)")
        _refused(box.purge(target), "zebraquux")


# -- item 4: evidence that only a deleted episode summary cites --------------

def _summary_evidence(box, *also_cited_by):
    member = box.add(TARGET, ns=A)
    summary = box.add("episode summary: quibbleflux and so on", ns=A)
    box.sql("INSERT INTO episode (id, namespace, started_at, "
            "summary_memory_id) VALUES ('ep', ?, 'x', ?)", (A, summary))
    box.sql("INSERT INTO episode_memory (episode_id, memory_id) "
            "VALUES ('ep', ?)", (member,))
    box.share_evidence(EVIDENCE, "excerpt: " + TARGET, summary, *also_cited_by)
    return member, summary


def _evidence_ids(box, path=None):
    return box.sql("SELECT id FROM evidence", path=path)


def test_evidence_of_a_deleted_summary_is_removed():
    with purge_store() as box:
        member, summary = _summary_evidence(box)
        snapshot = box.backup("store-1.sqlite")
        result = box.purge(member, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        assert summary not in box.ids() | box.ids(snapshot)
        assert _evidence_ids(box) == []
        assert _evidence_ids(box, snapshot) == []


def test_evidence_that_a_live_row_also_cites_is_kept():
    with purge_store() as box:
        kept = box.add("an unrelated note", ns=A)
        member, _ = _summary_evidence(box, kept)
        result = box.purge(member)
        # The kept excerpt quotes the whole text of the member.
        assert result.returncode == 5, (result.returncode, result.stderr)
        assert EVIDENCE in result.stderr, result.stderr
        _clean(result)
        assert _evidence_ids(box) == [(EVIDENCE,)]
        assert box.ids() == {kept}


def test_summary_evidence_of_another_namespace_needs_the_flag():
    with purge_store() as box:
        member, summary = _summary_evidence(box)
        box.sql("INSERT INTO episode (id, namespace, started_at) "
                "VALUES ('other', ?, 'x')", (B,))
        box.sql("INSERT INTO episode_evidence (episode_id, evidence_id) "
                "VALUES ('other', ?)", (EVIDENCE,))
        result = box.purge(member)
        assert result.returncode == 4, (result.returncode, result.stderr)
        assert EVIDENCE in result.stderr and B in result.stderr
        assert box.ids() == {member, summary}
        result = box.purge(member, extra=[FLAG])
        assert result.returncode == 0, result.stderr
        assert _evidence_ids(box) == []


# -- item 5: an unreadable backup beside a row of another namespace ----------

def test_unreadable_backup_does_not_hide_a_foreign_row():
    """Bytes that are no database: file modes do not block root or Windows."""
    with purge_store() as box:
        older = box.add("gribblenock wording of the old version", ns=B)
        box.update(older, "snorkelwump wording of the new version")
        target = box.add(TARGET, ns=A)
        snapshot = box.backup("store-2.sqlite")
        box.sql("UPDATE memory SET update_of=? WHERE id=?", (older, target),
                path=snapshot)
        bad = box.backups / "store-1.sqlite"
        bad.write_bytes(b"this is not a database " * 512)
        before = bad.read_bytes(), snapshot.read_bytes()

        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 4, (result.returncode, result.stderr)
        _clean(result)
        assert older in result.stderr and B in result.stderr
        assert target in box.ids()
        assert (bad.read_bytes(), snapshot.read_bytes()) == before

        result = box.purge(target, extra=[FLAG, *_backups(box)])
        assert result.returncode == 6, (result.returncode, result.stderr)
        _clean(result)
        assert "backup scrub failed (store-1.sqlite" in result.stderr
        assert not box.ids(snapshot) & {older, target}


if __name__ == "__main__":
    sys.exit(run_checks(dict(globals())))
