"""Issue #771 re-check: what a purge keeps of a search that it did not make.

    python tests/test_a12_purge_unsearched.py
"""
from __future__ import annotations

import json
import sys

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import holds, purge_store, run_checks

A = "project:a"
B = "project:b"
TARGET = "quibbleflux marzipane wording of the target row"
EVIDENCE = "eeeeeeee-0000-4000-8000-000000000003"
CARDED = "note " + " ".join("zorblat%03dword" % n for n in range(40))


def _scrub(box):
    return ["--scrub-backups", "--out-dir", str(box.backups)]


def _forget_evidence(box, path=None):
    for table in ("memory_evidence", "evidence"):
        box.sql("DELETE FROM %s" % table, path=path)


def _purge_with_a_locked_backup(box, target, name):
    return box.purge_with_fault(
        "real = purge._scrub_snapshot\n"
        "def fail(path, *a, **k):\n"
        "    if path.name == %r:\n"
        "        raise RuntimeError('locked')\n"
        "    return real(path, *a, **k)\n"
        "purge._scrub_snapshot = fail" % name,
        target, options=", scrub_backups=True")


def _clean(result):
    assert result.returncode == 0, (result.returncode, result.stderr)


def _unproven(result, name):
    assert result.returncode == 6, (result.returncode, result.stderr)
    lines = [part for part in result.stderr.splitlines()
             if "FAILED" in part and "NOT verified" in part]
    assert lines and name in lines[0], (result.stdout, result.stderr)
    return lines[0]


def _excerpt_only_backup(box, name):
    """A backup that has the text in evidence and never had the row."""
    kept = box.add("an unrelated note")
    box.share_evidence(EVIDENCE, TARGET, kept)
    snapshot = box.backup(name)
    _forget_evidence(box)
    return snapshot


# -- N1: a backup that a run could not clear, or could not search -----------

def test_a_locked_backup_without_the_row_is_not_cleared_later():
    with purge_store() as box:
        _excerpt_only_backup(box, "store-1.sqlite")
        target = box.add(TARGET)
        first = _purge_with_a_locked_backup(box, target, "store-1.sqlite")
        assert first.returncode == 6, (first.returncode, first.stderr)
        for _ in range(2):
            line = _unproven(box.purge(target, extra=_scrub(box)),
                             "store-1.sqlite")
            assert "new one" in line, line  # the live entry has a record


def test_a_locked_backup_with_the_row_ends_clean():
    with purge_store() as box:
        box.add("an unrelated note")
        box.backup("store-1.sqlite")  # older than the row
        target = box.add(TARGET)
        box.backup("store-2.sqlite")
        first = _purge_with_a_locked_backup(box, target, "store-2.sqlite")
        assert first.returncode == 6, (first.returncode, first.stderr)
        _clean(box.purge(target, extra=_scrub(box)))
        _clean(box.purge(target, extra=_scrub(box)))


def test_a_backup_that_no_run_could_search_is_named():
    """After a plain purge no stamp says whether a backup was searched."""
    with purge_store() as box:
        _excerpt_only_backup(box, "store-1.sqlite")
        target = box.add(TARGET)
        _clean(box.purge(target))
        result = box.purge(target, extra=_scrub(box))
        _clean(result)
        assert "not searched" in result.stdout, result.stdout


def test_a_run_that_stops_before_the_backups_leaves_the_fact():
    with purge_store() as box:
        _excerpt_only_backup(box, "store-1.sqlite")
        target = box.add(TARGET)
        first = box.purge_with_fault(
            "real = purge._set_stamp\n"
            "def stop(*a, **k):\n"
            "    if k.get('partial'):\n"
            "        raise RuntimeError('stopped')\n"
            "    return real(*a, **k)\n"
            "purge._set_stamp = stop", target,
            options=", scrub_backups=True")
        assert first.returncode == 6, (first.returncode, first.stderr)
        _unproven(box.purge(target, extra=_scrub(box)), "store-1.sqlite")


# -- N2: a text from a backup is searched for in the live store -------------

def test_a_retry_searches_the_live_store_with_a_backup_text():
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, TARGET, target, kept)
        snapshot = box.backup("store-1.sqlite")
        _forget_evidence(box, snapshot)
        first = box.purge(target)
        assert first.returncode == 5, (first.returncode, first.stderr)
        result = box.purge(target, extra=_scrub(box))
        assert result.returncode == 5, (result.returncode, result.stdout,
                                        result.stderr)
        assert "store.sqlite still holds" in result.stderr, result.stderr
        assert "no copy found" not in result.stdout, result.stdout


def test_a_retry_with_a_text_does_not_say_that_none_can_be_derived():
    with purge_store() as box:
        target = box.add(TARGET)
        box.backup("store-1.sqlite")
        _clean(box.purge(target))
        result = box.purge(target, extra=_scrub(box))
        _clean(result)
        assert "no live needles" not in result.stdout, result.stdout
        assert "live store: searched" in result.stdout, result.stdout


# -- N3: ledger residue leaves no record ------------------------------------

def test_ledger_residue_withdraws_the_live_record():
    with purge_store() as box:
        target = box.add(TARGET)
        first = box.purge_with_fault(
            "purge._verify_ledgers_clean = lambda *a: {'x.ledger': 1}",
            target)
        assert first.returncode == 5, (first.returncode, first.stderr)
        report = json.loads(box.purge(target, extra=["--json"]).stdout)
        assert report["retry_ids_without_record"] == [target], report


# -- A: the words of a purged card ------------------------------------------

def _card(box, content):
    card = box.add("placeholder for a card")
    box.sql("UPDATE memory SET type='entity_card', content=?, content_norm=? "
            "WHERE id=?", (content, content.lower(), card))
    return card


def _compact(mid):
    return "\n".join([
        "Card: compact v1 card_bytes=2048 excerpt_bytes=240",
        "Entity: Widget", "Kind: technology", "Aliases: ",
        "Citations: 1 of 1", "Mentions:",
        "- cite=%s@0123456789abcdef score=0.900000 "
        "last_seen=2026-09-10T00:00:00Z text=%s\u2026" % (mid, CARDED[:236]),
        "Last seen: 2026-09-10T00:00:00Z",
        "Expand: entity-card expand 12345678-1234-4234-8234-123456789012",
    ]) + "\n"


def _legacy(mid):
    return "\n".join([
        "Entity: Widget", "Kind: technology", "Aliases: ", "Mentions:",
        "- score=0.900000 last_seen=2026-09-10T00:00:00Z id=%s "
        "source_ref=session:abcdefgh text=%s" % (mid, CARDED),
        "Last seen: 2026-09-10T00:00:00Z", "Sources:", "- %s" % mid,
    ]) + "\n"


def test_a_purged_card_takes_its_partial_copies_with_it():
    for form in (_compact, _legacy):
        with purge_store() as box:
            card = _card(box, form(box.add("an unrelated note")))
            stash = box.ops / "abc.tasktext"
            stash.parent.mkdir(exist_ok=True)
            stash.write_text(json.dumps({"entries": [{
                "agent_id": "a", "text": "see zorblat003word", "ts": 1}]}),
                encoding="utf-8")
            _clean(box.purge(card))
            assert not stash.exists() or not holds(stash, "zorblat")


def test_a_purged_card_has_no_false_residue():
    """Its ids, times, fields and labels stay in other cells."""
    for form in (_compact, _legacy):
        with purge_store() as box:
            source = box.add("an unrelated note about Mentions: Citations:")
            other = box.add("a second note")
            _card(box, form(other).replace("zorblat", "snorkel"))
            _clean(box.purge(_card(box, form(source))))


# -- C: the text of a foreign row that the run deletes from a backup --------

def test_the_text_of_a_foreign_row_is_searched_in_other_backups():
    other = "gribblenock wording of another namespace"
    with purge_store() as box:
        target = box.add(TARGET, ns=A)
        kept = box.add("an unrelated note", ns=A)
        moved = box.backup("store-1.sqlite")
        box.sql("UPDATE memory SET namespace=?, content=?, content_norm=? "
                "WHERE id=?", (B, other, other, target), path=moved)
        box.share_evidence(EVIDENCE, other, kept)
        box.backup("store-2.sqlite")
        _forget_evidence(box)
        result = box.purge(target, extra=_scrub(box) + [
            "--allow-cross-namespace"])
        assert result.returncode == 6, (result.returncode, result.stderr)
        assert "store-2.sqlite holds" in result.stderr, result.stderr


def test_a_foreign_row_that_the_live_store_keeps_is_not_residue():
    digest = "digest that says quibbleflux zorblatting"
    with purge_store() as box:
        target = box.add(TARGET, ns=A)
        summary = box.add(digest, ns=B)
        snapshot = box.backup("store-1.sqlite")
        box.sql("INSERT INTO episode (id, namespace, started_at, "
                "summary_memory_id) VALUES ('ep', ?, 'x', ?)", (A, summary),
                path=snapshot)
        box.sql("INSERT INTO episode_memory (episode_id, memory_id) "
                "VALUES ('ep', ?)", (target,), path=snapshot)
        box.backup("store-2.sqlite")
        _clean(box.purge(target, extra=_scrub(box) + [
            "--allow-cross-namespace"]))
        assert summary in box.ids()


# -- D: a named retry id of a derived summary -------------------------------

def _summary_with_history(box):
    member = box.add(TARGET, ns=A)
    earlier = box.add("gribblenock earlier digest wording", ns=A)
    summary = box.update(earlier, "episode summary: quibbleflux and so on")
    box.sql("INSERT INTO episode (id, namespace, started_at, "
            "summary_memory_id) VALUES ('ep', ?, 'x', ?)", (A, summary))
    box.sql("INSERT INTO episode_memory (episode_id, memory_id) "
            "VALUES ('ep', ?)", (member,))
    return member, earlier, summary


def test_a_named_derived_summary_keeps_its_older_versions():
    with purge_store() as box:
        member, earlier, summary = _summary_with_history(box)
        snapshot = box.backup("store-1.sqlite")
        _clean(box.purge(member))
        _clean(box.purge(summary, extra=_scrub(box)))
        assert earlier in box.ids(snapshot)
        assert summary not in box.ids(snapshot)


def test_a_summary_named_in_both_runs_loses_its_older_versions():
    with purge_store() as box:
        member, earlier, summary = _summary_with_history(box)
        snapshot = box.backup("store-1.sqlite")
        _clean(box.purge(member, summary))
        _clean(box.purge(member, summary, extra=_scrub(box)))
        assert earlier not in box.ids(snapshot)


def test_an_entry_of_the_released_form_keeps_the_versions():
    """``<time> memory <hash>``: it cannot say that the id was derived."""
    with purge_store() as box:
        member, earlier, summary = _summary_with_history(box)
        snapshot = box.backup("store-1.sqlite")
        _clean(box.purge(member))
        box.sql("UPDATE purged_id SET purged_at=replace(replace(purged_at, "
                "' summary', ''), ' verified', '') WHERE id=?", (summary,))
        result = box.purge(summary, extra=_scrub(box))
        _clean(result)
        assert earlier in box.ids(snapshot)
        assert "older versions" in result.stdout, result.stdout


def test_an_old_entry_of_a_summary_keeps_its_versions_and_says_so():
    with purge_store() as box:
        member, earlier, summary = _summary_with_history(box)
        snapshot = box.backup("store-1.sqlite")
        _clean(box.purge(member))
        box.sql("UPDATE purged_id SET purged_at='2026-01-01T00:00:00Z' "
                "WHERE id=?", (summary,))
        result = box.purge(summary, extra=_scrub(box))
        _clean(result)
        assert earlier in box.ids(snapshot)
        assert "older versions" in result.stdout, result.stdout


# -- E: no record for a file that fails its integrity check -----------------

_BROKEN_STORE_1 = """
real = purge._open_existing
class Broken:
    def __init__(self, c): self.__dict__['c'] = c
    def __getattr__(self, n): return getattr(self.c, n)
    def __setattr__(self, n, v): setattr(self.c, n, v)
    def __enter__(self): return self.c.__enter__()
    def __exit__(self, *a): return self.c.__exit__(*a)
    def execute(self, sql, *a):
        name = self.c.execute('PRAGMA database_list').fetchone()[2]
        if 'integrity_check' in sql and name.endswith('store-1.sqlite'):
            return self.c.execute("SELECT 'broken'")
        return self.c.execute(sql, *a)
purge._open_existing = lambda path: Broken(real(path))
"""


def test_a_failed_integrity_check_leaves_no_record():
    with purge_store() as box:
        target = box.add(TARGET)
        _clean(box.purge(target))
        snapshot = box.backup("store-1.sqlite")  # copies the record
        first = box.purge_with_fault(
            _BROKEN_STORE_1, target, options=", scrub_backups=True")
        assert first.returncode == 6, (first.returncode, first.stderr)
        assert "integrity_check" in first.stderr, first.stderr
        (stamp,) = box.sql("SELECT purged_at FROM purged_id", path=snapshot)[0]
        assert "verified" not in stamp, stamp
        _unproven(box.purge(target, extra=_scrub(box)), "store-1.sqlite")


# -- one rule: no clean answer without a search or a record that holds -------

def test_a_copied_record_does_not_beat_partial():
    with purge_store() as box:
        kept = box.add("an unrelated note")
        target = box.add(TARGET)
        box.backup("store-1.sqlite")  # has the row, so it gives the text
        _clean(box.purge(target))
        box.share_evidence(EVIDENCE, TARGET, kept)  # the text comes again
        box.backup("store-2.sqlite")  # copies the record
        first = _purge_with_a_locked_backup(box, target, "store-2.sqlite")
        assert "locked" in first.stderr, (first.returncode, first.stderr)
        _forget_evidence(box)
        _unproven(box.purge(target, extra=_scrub(box)), "store-2.sqlite")


def test_a_failed_live_search_withdraws_the_live_record():
    with purge_store() as box:
        target = box.add(TARGET)
        box.backup("store-1.sqlite")
        _clean(box.purge(target))
        first = box.purge_with_fault(
            "real = purge.compact_and_verify\n"
            "def fail(path, *a):\n"
            "    if path == purge.STORE_PATH:\n"
            "        raise RuntimeError('no compaction')\n"
            "    return real(path, *a)\n"
            "purge.compact_and_verify = fail", target,
            options=", scrub_backups=True")
        assert first.returncode == 6, (first.returncode, first.stderr)
        report = json.loads(box.purge(target, extra=["--json"]).stdout)
        assert report["retry_ids_without_record"] == [target], report


def test_the_text_of_one_id_does_not_answer_for_another():
    with purge_store() as box:
        first = box.add(TARGET)
        box.backup("store-1.sqlite")  # older than the second row
        second = box.add("gribblenock wording of the second row")
        _clean(box.purge(first, second))
        result = box.purge(first, second, extra=_scrub(box))
        _clean(result)
        assert any("not searched" in line and second in line
                   for line in result.stdout.splitlines()), result.stdout


def test_a_backup_value_that_differs_from_the_deleted_row_is_searched():
    with purge_store() as box:
        kept = box.add("an unrelated note")
        target = box.add(TARGET)
        snapshot = box.backup("store-1.sqlite")  # has the raw value
        box.share_evidence(EVIDENCE, TARGET, kept)
        box.sql("UPDATE memory SET content=?, content_norm=? WHERE id=?",
                ("a redacted row", "a redacted row", target))
        assert snapshot.exists()
        result = box.purge(target, extra=_scrub(box))
        assert result.returncode == 5, (result.returncode, result.stdout,
                                        result.stderr)
        assert "store.sqlite still holds" in result.stderr, result.stderr


def test_a_failed_word_list_withdraws_the_live_record():
    """The whole texts are searched and are clean: no record of that."""
    with purge_store() as box:
        target = box.add(TARGET)
        box.backup("store-1.sqlite")
        _clean(box.purge(target))
        first = box.purge_with_fault(
            "real = purge._needles\n"
            "def fail(conn, applied):\n"
            "    if applied['chain'] and isinstance(applied['chain'][0], int):\n"
            "        raise RuntimeError('no word list')\n"
            "    return real(conn, applied)\n"
            "purge._needles = fail", target, options=", scrub_backups=True")
        assert first.returncode == 6, (first.returncode, first.stderr)
        assert "only whole texts" in first.stderr, first.stderr
        report = json.loads(box.purge(target, extra=["--json"]).stdout)
        assert report["retry_ids_without_record"] == [target], report


def test_a_not_verified_backup_keeps_partial_for_its_ids_only():
    with purge_store() as box:
        empty = box.add("a row that loses its text")
        box.sql("UPDATE memory SET content='', content_norm='' WHERE id=?",
                (empty,))
        target = box.add(TARGET)
        snapshot = box.backup("store-1.sqlite")
        box.sql("DELETE FROM memory WHERE id=?", (empty,), path=snapshot)
        box.sql("INSERT INTO purged_id (id, purged_at) VALUES (?, "
                "'2026-01-01T00:00:00Z memory 0123456789abcdef')", (empty,),
                path=snapshot)
        _unproven(box.purge(empty, target, extra=_scrub(box)),
                  "store-1.sqlite")
        stamps = dict(box.sql("SELECT id, purged_at FROM purged_id"))
        assert " partial" in stamps[empty], stamps
        assert " partial" not in stamps[target], stamps


def test_deleting_the_bad_backup_ends_partial():
    with purge_store() as box:
        snapshot = _excerpt_only_backup(box, "store-1.sqlite")
        target = box.add(TARGET)
        first = _purge_with_a_locked_backup(box, target, "store-1.sqlite")
        assert first.returncode == 6, (first.returncode, first.stderr)
        _unproven(box.purge(target, extra=_scrub(box)), "store-1.sqlite")
        # A directory that is not there shows nothing about the backups.
        _clean(box.purge(target, extra=[
            "--scrub-backups", "--out-dir", str(box.root / "missing")]))
        stamp = "SELECT purged_at FROM purged_id"
        assert " partial" in box.sql(stamp)[0][0]
        snapshot.unlink()
        _clean(box.purge(target, extra=_scrub(box)))
        assert " partial" not in box.sql(stamp)[0][0], box.sql(stamp)
        box.backup("store-2.sqlite")
        result = box.purge(target, extra=_scrub(box))
        _clean(result)
        assert "NOT verified" not in result.stderr, result.stderr


if __name__ == "__main__":
    sys.exit(run_checks(dict(globals())))
