"""Issue #771 (review findings 6, 8 and 9): what a purge retry can claim.

    python tests/test_a12_purge_retry_proof.py
"""
from __future__ import annotations

import contextlib
import sqlite3
import sys

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import holds, purge_store, run_checks

A = "project:a"
TARGET = "quibbleflux marzipane wording of the target row"
WORD = "quibbleflux"
EVIDENCE = "eeeeeeee-0000-4000-8000-000000000001"


def _backups(box):
    return ["--scrub-backups", "--out-dir", str(box.backups)]


def _drop_evidence(box, path=None):
    for table in ("memory_evidence", "evidence"):
        box.sql("DELETE FROM %s" % table, path=path)


def _not_verified(result, name):
    assert result.returncode == 6, (result.returncode, result.stderr)
    text = result.stdout + result.stderr
    assert "Traceback" not in text and WORD not in text, text
    (line,) = [part for part in result.stderr.splitlines()
               if "NOT verified" in part and "FAILED" in part]
    assert name in line, line


# -- finding 8: a retry without the row -------------------------------------

def test_retry_does_not_call_a_dirty_backup_clean():
    """The first run removed the row, but the backup keeps the text."""
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, TARGET, target, kept)
        snapshot = box.backup("store-1.sqlite")
        _drop_evidence(box)
        first = box.purge(target, extra=_backups(box))
        assert first.returncode == 6, (first.returncode, first.stderr)
        for _ in range(2):
            _not_verified(box.purge(target, extra=_backups(box)),
                          "store-1.sqlite")
        assert holds(snapshot, WORD)


def test_retry_does_not_clear_a_backup_of_a_dirty_store():
    """The store failed its own check, so its backup has no proof."""
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, TARGET, target, kept)
        first = box.purge(target)
        assert first.returncode == 5, (first.returncode, first.stderr)
        box.backup("store-1.sqlite")
        _not_verified(box.purge(target, extra=_backups(box)),
                      "store-1.sqlite")


def test_repeated_purge_of_clean_backups_succeeds():
    with purge_store() as box:
        target = box.add(TARGET)
        older = box.backup("store-1.sqlite")
        assert box.purge(target, extra=_backups(box)).returncode == 0
        newer = box.backup("store-2.sqlite")  # made after the purge
        for _ in range(2):
            result = box.purge(target, extra=_backups(box))
            assert result.returncode == 0, result.stderr
        assert not holds(older, WORD) and not holds(newer, WORD)
        # A version that did not record the search leaves no proof.
        box.sql("UPDATE purged_id SET purged_at="
                "replace(purged_at, ' verified', '')", path=newer)
        _not_verified(box.purge(target, extra=_backups(box)),
                      "store-2.sqlite")


def _half_scrubbed(box, dirty):
    """store-1 lost the row without a search; store-2 still has it."""
    target = box.add(TARGET)
    kept = box.add("an unrelated note")
    if dirty:
        box.share_evidence(EVIDENCE, TARGET, target, kept)
    half = box.backup("store-1.sqlite")
    if dirty:
        _drop_evidence(box)
    box.backup("store-2.sqlite")
    assert box.purge(target).returncode == 0
    if dirty:
        _drop_evidence(box, box.backups / "store-2.sqlite")
    box.sql("DELETE FROM memory WHERE id=?", (target,), path=half)
    box.sql("INSERT INTO purged_id VALUES (?, "
            "'2026-01-01T00:00:00Z memory 0000000000000000')", (target,),
            path=half)
    return target


def test_text_of_another_backup_searches_the_one_without_the_row():
    with purge_store() as box:
        target = _half_scrubbed(box, dirty=True)
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 6, (result.returncode, result.stderr)
        assert "store-1.sqlite holds" in result.stderr, result.stderr
    with purge_store() as box:
        target = _half_scrubbed(box, dirty=False)
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        assert "another snapshot" in result.stdout, result.stdout
        # A borrowed text can be an older one: it is not recorded.
        _not_verified(box.purge(target, extra=_backups(box)),
                      "store-1.sqlite")


# -- finding 6: a retry has the scope of the first run ----------------------

def _summary_with_history(box):
    member = box.add(TARGET, ns=A)
    earlier = box.add("gribblenock earlier digest wording", ns=A)
    summary = box.update(earlier, "episode summary: quibbleflux and so on")
    box.sql("INSERT INTO episode (id, namespace, started_at, "
            "summary_memory_id) VALUES ('ep', ?, 'x', ?)", (A, summary))
    box.sql("INSERT INTO episode_memory (episode_id, memory_id) "
            "VALUES ('ep', ?)", (member,))
    return member, earlier, summary


def test_retry_keeps_the_earlier_version_of_a_deleted_summary():
    # The second form is an entry that does not say "summary".
    for forget in (False, True):
        with purge_store() as box:
            member, earlier, summary = _summary_with_history(box)
            snapshot = box.backup("store-1.sqlite")
            assert box.purge(member).returncode == 0
            assert earlier in box.ids() and summary not in box.ids()
            if forget:
                box.sql("UPDATE purged_id SET purged_at="
                        "replace(purged_at, ' summary', '')")
            result = box.purge(member, extra=_backups(box))
            assert result.returncode == 0, (forget, result.stderr)
            assert box.ids(snapshot) == box.ids(), forget


def test_text_of_a_summary_is_searched_before_it_is_recorded():
    text = "episode summary: quibbleflux zorblatting appendix"
    for only_backup in (False, True):
        with purge_store() as box:
            member = box.add(TARGET, ns=A)
            summary = box.add(text, ns=A)
            kept = box.add("an unrelated note", ns=A)
            box.sql("INSERT INTO episode (id, namespace, started_at, "
                    "summary_memory_id) VALUES ('ep', ?, 'x', ?)",
                    (A, summary))
            box.sql("INSERT INTO episode_memory (episode_id, memory_id) "
                    "VALUES ('ep', ?)", (member,))
            box.share_evidence(EVIDENCE, text, kept)
            snapshot = box.backup("store-1.sqlite")
            if only_backup:
                _drop_evidence(box)
            result = box.purge(member, extra=_backups(box))
            assert result.returncode == (6 if only_backup else 5), (
                only_backup, result.returncode, result.stderr)
            path = snapshot if only_backup else box.store
            stamps = box.sql("SELECT purged_at FROM purged_id", path=path)
            assert stamps and not any(
                "verified" in stamp for (stamp,) in stamps), stamps


# -- the record is for each id ------------------------------------------------

def test_one_id_without_proof_fails_a_snapshot_that_has_another():
    with purge_store() as box:
        first = box.add(TARGET)
        second = box.add("gribblenock snorkelwump other row")
        snapshot = box.backup("store-1.sqlite")
        assert box.purge(second).returncode == 0
        box.sql("DELETE FROM memory WHERE id=?", (second,), path=snapshot)
        box.sql("INSERT INTO purged_id VALUES (?, "
                "'2026-01-01T00:00:00Z memory 0000000000000000')", (second,),
                path=snapshot)
        _not_verified(box.purge(first, second, extra=_backups(box)),
                      "store-1.sqlite")
        assert first not in box.ids(snapshot)


def test_snapshot_without_a_deny_list_cannot_keep_the_record():
    with purge_store() as box:
        target = box.add(TARGET)
        snapshot = box.backup("store-1.sqlite")
        box.sql("DROP TABLE IF EXISTS purged_id", path=snapshot)
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        _not_verified(box.purge(target, extra=_backups(box)),
                      "store-1.sqlite")


# -- finding 9: a word that is also a part of the schema SQL -----------------

def _plant(box, path=None):
    """Leave copies of the word, between two marks, in free pages."""
    with contextlib.closing(sqlite3.connect(path or box.store)) as conn:
        conn.execute("PRAGMA secure_delete=OFF")
        conn.execute("CREATE TABLE zq (x)")
        conn.execute("INSERT INTO zq VALUES (?)",
                     ("zqxmark ingestion zqxmark " * 2000,))
        conn.commit()
        conn.execute("DROP TABLE zq")
        conn.commit()
    assert holds(path or box.store, "zqxmark"), "precondition"


def test_schema_word_in_free_pages_does_not_survive():
    with purge_store() as box:
        target = box.add("ingestion")
        snapshot = box.backup("store-1.sqlite")
        _plant(box)
        _plant(box, snapshot)
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        assert not holds(box.store, "zqxmark")
        assert not holds(snapshot, "zqxmark")


def test_schema_word_in_a_cell_is_residue():
    for only_backup in (False, True):
        with purge_store() as box:
            target = box.add("ingestion")
            kept = box.add("an unrelated note")
            box.share_evidence(EVIDENCE, "ingestion", target, kept)
            box.backup("store-1.sqlite")
            if only_backup:
                _drop_evidence(box)
            result = box.purge(target, extra=_backups(box))
            assert result.returncode == (6 if only_backup else 5), (
                only_backup, result.returncode, result.stderr)


if __name__ == "__main__":
    sys.exit(run_checks(dict(globals())))
