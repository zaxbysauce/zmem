"""Issue #772 items 49 and 50: a retry does not trust an old or copied record.

    python tests/test_a12_purge_copied_record.py
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import holds, purge_store, run_checks

TARGET = "quibbleflux marzipane wording of the target row"
WORD = "quibbleflux"
EVIDENCE = "eeeeeeee-0000-4000-8000-000000000004"


def _scrub(box, directory=None):
    return ["--scrub-backups", "--out-dir", str(directory or box.backups)]


def _forget_evidence(box):
    for table in ("memory_evidence", "evidence"):
        box.sql("DELETE FROM %s" % table)


def _clean(result):
    assert result.returncode == 0, (result.returncode, result.stdout,
                                    result.stderr)
    return result


def _line(result, name):
    """What an exit 0 says about one backup."""
    _clean(result)
    assert WORD not in result.stdout + result.stderr, result.stdout
    (line,) = [part for part in result.stdout.splitlines() if name in part]
    return line


def _dirty_copy(box, kept, name):
    """The text comes back, a backup copies it with the clean record, and the
    store loses it again."""
    box.share_evidence(EVIDENCE, TARGET, kept)
    snapshot = box.backup(name)
    _forget_evidence(box)
    return snapshot


def _live_stamp(box, mid):
    return box.sql("SELECT purged_at FROM purged_id WHERE id=?", (mid,))[0][0]


# -- item 49: a record that the backup copied from the store ----------------

def test_a_run_on_an_empty_directory_does_not_hide_a_dirty_backup():
    with purge_store() as box:
        kept = box.add("an unrelated note")
        target = box.add(TARGET)
        box.backup("store-1.sqlite")  # has the row, so it gives the text
        _clean(box.purge(target))
        dirty = _dirty_copy(box, kept, "store-2.sqlite")
        first = box.purge_with_fault(
            "real = purge._scrub_snapshot\n"
            "def fail(path, *a, **k):\n"
            "    if path.name == 'store-2.sqlite':\n"
            "        raise RuntimeError('locked')\n"
            "    return real(path, *a, **k)\n"
            "purge._scrub_snapshot = fail",
            target, options=", scrub_backups=True")
        assert first.returncode == 6, (first.returncode, first.stderr)
        assert " partial" in _live_stamp(box, target)
        empty = box.root / "empty"
        empty.mkdir()
        # The normal way out after the last backup was deleted: it must stay.
        _clean(box.purge(target, extra=_scrub(box, empty)))
        assert " partial" not in _live_stamp(box, target)

        result = box.purge(target, extra=_scrub(box))
        assert holds(dirty, WORD), "precondition"
        line = _line(result, "store-2.sqlite")
        assert "WARNING: not searched for %s" % target in line, line
        # The record that the scrub itself wrote in store-1 is a proof.
        assert "WARNING" not in _line(result, "store-1.sqlite"), result.stdout


def test_a_copy_that_is_older_than_the_live_entry_warns():
    """A restored store that is purged again has a newer entry."""
    with purge_store() as box:
        kept = box.add("an unrelated note")
        target = box.add(TARGET)
        saved = box.root / "before.sqlite"
        box.backup("store-0.sqlite").replace(saved)
        _clean(box.purge(target))
        dirty = _dirty_copy(box, kept, "store-1.sqlite")
        copied = _live_stamp(box, target)
        for suffix in ("-wal", "-shm"):
            Path(str(box.store) + suffix).unlink(missing_ok=True)
        shutil.copyfile(saved, box.store)
        # A purge in the same second would get the time of the first one.
        box.sql("INSERT INTO purged_id VALUES ('other', ?)", (copied,))
        _clean(box.purge(target))
        assert copied < _live_stamp(box, target)
        line = _line(box.purge(target, extra=_scrub(box)), "store-1.sqlite")
        assert holds(dirty, WORD), "precondition"
        assert "WARNING: not searched for %s" % target in line, line


def test_a_copy_warns_when_the_live_entry_cannot_be_read():
    with purge_store() as box:
        kept = box.add("an unrelated note")
        target = box.add(TARGET)
        _clean(box.purge(target))
        _dirty_copy(box, kept, "store-1.sqlite")
        box.sql("UPDATE purged_id SET purged_at='garbage'")
        line = _line(box.purge(target, extra=_scrub(box)), "store-1.sqlite")
        assert "WARNING: not searched for %s" % target in line, line


def test_a_record_of_the_scrub_itself_does_not_warn():
    with purge_store() as box:
        target = box.add(TARGET)
        box.backup("store-1.sqlite")
        _clean(box.purge(target, extra=_scrub(box)))
        for _ in range(2):
            result = _clean(box.purge(target, extra=_scrub(box)))
            assert "WARNING" not in result.stdout, result.stdout


# A clock that stands still: every run is in the same second.
_FROZEN = "purge.now_iso = lambda: '2026-10-01T00:00:00Z'"


def _frozen(box, mid, options=""):
    return _clean(box.purge_with_fault(_FROZEN, mid, options=options))


def test_the_record_of_a_scrub_is_later_than_a_live_entry_of_that_second():
    with purge_store() as box:
        other = box.add("gribblenock snorkelwump")
        target = box.add(TARGET)
        box.backup("store-1.sqlite")
        _frozen(box, other)
        _frozen(box, target)  # gets the next second, so the clock is behind
        _frozen(box, target, ", scrub_backups=True")
        result = box.purge(target, extra=_scrub(box))
        assert "WARNING" not in _line(result, "store-1.sqlite"), result.stdout


def test_an_entry_that_the_scrub_adds_is_later_than_the_live_entry():
    with purge_store() as box:
        box.add("a kept note that also says quibbleflux")
        never = box.backup("store-1.sqlite")  # never had the row
        target = box.add(TARGET)
        box.backup("store-2.sqlite")
        _frozen(box, target)
        _frozen(box, target, ", scrub_backups=True")
        ((added,),) = box.sql("SELECT purged_at FROM purged_id WHERE id=?",
                              (target,), path=never)
        assert " quoted" in added, added
        assert added[:20] > _live_stamp(box, target)[:20], added
        line = _line(box.purge(target, extra=_scrub(box)), "store-1.sqlite")
        assert "an earlier search found" in line, line
        assert "not searched" not in line, line


def test_a_live_time_without_a_next_second_does_not_stop_the_scrub():
    for when in ("9999-12-31T23:59:59Z", "2999-99-99T99:99:99Z"):
        with purge_store() as box:
            target = box.add(TARGET)
            snapshot = box.backup("store-1.sqlite")
            _clean(box.purge(target))
            box.sql("UPDATE purged_id SET purged_at=? || substr(purged_at, "
                    "21)", (when,))
            _clean(box.purge(target, extra=_scrub(box)))
            assert target not in box.ids(snapshot), when


# -- item 50: a write that fails must not leave an old clean record ----------

_LOCKED = """
import sqlite3
real = purge._set_stamp
left = [%d]
def locked(path, ids, *a, **k):
    if path == purge.STORE_PATH and k.get('record') == '' and left[0]:
        left[0] -= 1
        raise sqlite3.OperationalError('database is locked')
    return real(path, ids, *a, **k)
purge._set_stamp = locked
"""


def _text_came_back(box):
    """A clean live record, a live store with the text, and a backup that
    still has the row."""
    kept = box.add("an unrelated note")
    target = box.add(TARGET)
    snapshot = box.backup("store-1.sqlite")
    _clean(box.purge(target))
    box.share_evidence(EVIDENCE, TARGET, kept)
    return target, snapshot


def test_a_lock_that_ends_does_not_keep_the_old_record():
    with purge_store() as box:
        target, _ = _text_came_back(box)
        first = box.purge_with_fault(
            _LOCKED % 1, target, options=", scrub_backups=True")
        assert first.returncode == 5, (first.returncode, first.stderr)
        assert "could not record the search" in first.stderr, first.stderr
        report = json.loads(_clean(box.purge(target, extra=["--json"])).stdout)
        assert report["retry_ids_without_record"] == [target], report


def test_a_lock_that_stays_keeps_the_text_of_the_backups():
    with purge_store() as box:
        target, snapshot = _text_came_back(box)
        first = box.purge_with_fault(
            _LOCKED % 99, target, options=", scrub_backups=True")
        assert first.returncode == 5, (first.returncode, first.stderr)
        assert target in box.ids(snapshot), "the only text to search for"
        assert "store.sqlite still holds" in first.stderr, first.stderr
        assert "backups were not scrubbed" in first.stderr, first.stderr
        assert "same --scrub-backups directory" in first.stderr, first.stderr
        assert "can still say" in first.stderr, first.stderr
        assert "every other clean-up step ran" not in first.stderr
        again = box.purge(target, extra=_scrub(box))
        assert again.returncode == 5, (again.returncode, again.stderr)
        assert "store.sqlite still holds" in again.stderr, again.stderr


def test_a_lock_that_stays_is_reported_without_backups_too():
    with purge_store() as box:
        target = box.add(TARGET)
        _clean(box.purge(target))
        first = box.purge_with_fault(
            _LOCKED % 99
            + "purge._verify_ledgers_clean = lambda *a: {'ledger': 1}", target)
        assert first.returncode == 5, (first.returncode, first.stderr)
        assert " verified" in _live_stamp(box, target), "precondition"
        assert "can still say" in first.stderr, first.stderr
        assert target in first.stderr, first.stderr
        assert "backups were not scrubbed" not in first.stderr, first.stderr
        assert "every other clean-up step ran" not in first.stderr


def test_a_failed_write_for_a_new_id_keeps_the_record_of_a_retry_id():
    with purge_store() as box:
        old = box.add(TARGET)
        _clean(box.purge(old))
        before = _live_stamp(box, old)
        assert " verified" in before, before
        fresh = box.add("gribblenock snorkelwump")
        first = box.purge_with_fault(
            "import sqlite3\n"
            "real = purge._set_stamp\n"
            "def fail_once(*a, **k):\n"
            "    purge._set_stamp = real\n"
            "    raise sqlite3.OperationalError('database is locked')\n"
            "purge._set_stamp = fail_once", fresh, old)
        assert first.returncode == 6, (first.returncode, first.stderr)
        assert "could not record the search" in first.stderr, first.stderr
        assert _live_stamp(box, old) == before
        assert " verified" not in _live_stamp(box, fresh)


def test_residue_of_one_id_does_not_clear_partial_of_another():
    with purge_store() as box:
        kept = box.add("an unrelated note")
        empty = box.add("a row that loses its text")
        box.sql("UPDATE memory SET content='', content_norm='' WHERE id=?",
                (empty,))
        target = box.add(TARGET)
        snapshot = _dirty_copy(box, kept, "store-1.sqlite")
        box.sql("DELETE FROM memory WHERE id=?", (empty,), path=snapshot)
        box.sql("INSERT INTO purged_id (id, purged_at) VALUES (?, "
                "'2026-01-01T00:00:00Z memory 0123456789abcdef')", (empty,),
                path=snapshot)
        result = box.purge(empty, target, extra=_scrub(box))
        assert result.returncode == 6, (result.returncode, result.stderr)
        assert "store-1.sqlite holds" in result.stderr, result.stderr
        assert " partial" in _live_stamp(box, empty)
        assert " partial" not in _live_stamp(box, target)


if __name__ == "__main__":
    sys.exit(run_checks(dict(globals())))
