"""Issue #771 review: a run that knows a text searches for it everywhere.

    python tests/test_a12_purge_known_text.py
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import holds, purge_store, run_checks

A = "project:a"
TARGET = "quibbleflux marzipane wording of the target row"
WORD = "quibbleflux"
EVIDENCE = "eeeeeeee-0000-4000-8000-000000000002"
# Longer than a card excerpt (240 bytes) and an evidence excerpt (400 chars).
LONG = " ".join("zorblat%03dword" % n for n in range(40))


def _scrub(box):
    return ["--scrub-backups", "--out-dir", str(box.backups)]


def _forget_evidence(box):
    for table in ("memory_evidence", "evidence"):
        box.sql("DELETE FROM %s" % table)


def _stamps(box, mid, path=None):
    return [row[0] for row in box.sql(
        "SELECT purged_at FROM purged_id WHERE id=?", (mid,), path=path)]


def _holds_text(result, name):
    assert result.returncode == 6, (result.returncode, result.stderr)
    assert "%s holds" % name in result.stderr, result.stderr
    assert WORD not in result.stdout + result.stderr, result.stderr


def _unproven(result, name):
    assert result.returncode == 6, (result.returncode, result.stderr)
    (line,) = [part for part in result.stderr.splitlines()
               if "FAILED" in part and "NOT verified" in part]
    assert name in line, line
    return line


# -- a known text is searched in each snapshot ------------------------------

def test_a_recorded_snapshot_is_searched_when_the_text_is_known():
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("an unrelated note")
        box.backup("store-1.sqlite")  # keeps the row
        assert box.purge(target).returncode == 0
        box.share_evidence(EVIDENCE, TARGET, kept)  # the text comes again
        box.backup("store-2.sqlite")  # copies the record of the clean purge
        _forget_evidence(box)
        _holds_text(box.purge(target, extra=_scrub(box)), "store-2.sqlite")
        # The record that the search disproved must not clear the next run.
        _unproven(box.purge(target, extra=_scrub(box)), "store-2.sqlite")


def test_a_backup_from_before_the_row_is_searched():
    with purge_store() as box:
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, TARGET, kept)
        box.backup("store-1.sqlite")
        _forget_evidence(box)
        target = box.add(TARGET)
        _holds_text(box.purge(target, extra=_scrub(box)), "store-1.sqlite")
        # The retry has no text: the entry of the first run keeps the fact.
        _unproven(box.purge(target, extra=_scrub(box)), "store-1.sqlite")


def test_a_listed_snapshot_is_searched_after_a_restore():
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, TARGET, target, kept)
        box.backup("store-1.sqlite")
        _forget_evidence(box)
        saved = box.root / "before.sqlite"
        shutil.copyfile(box.backup("store-0.sqlite"), saved)
        (box.backups / "store-0.sqlite").unlink()
        _holds_text(box.purge(target, extra=_scrub(box)), "store-1.sqlite")
        for suffix in ("-wal", "-shm"):
            Path(str(box.store) + suffix).unlink(missing_ok=True)
        shutil.copyfile(saved, box.store)
        assert target in box.ids()
        _holds_text(box.purge(target, extra=_scrub(box)), "store-1.sqlite")


def test_a_word_of_an_unrelated_old_row_is_a_warning():
    with purge_store() as box:
        other = box.add("marzipane belongs to another note")
        box.backup("store-1.sqlite")
        box.sql("DELETE FROM memory WHERE id=?", (other,))
        target = box.add(TARGET)
        result = box.purge(target, extra=_scrub(box))
        assert result.returncode == 0, result.stderr
        assert "WARNING" in result.stdout, result.stdout


# -- what may be recorded ----------------------------------------------------

def _shared_word(box):
    """A memory to purge, and a kept one that has one of its words."""
    target = box.add(TARGET)
    kept = box.add("a kept note that also says quibbleflux")
    return target, kept


def _is_quoted(box, mid, path=None):
    (stamp,) = _stamps(box, mid, path)
    assert " quoted " in stamp and "verified" not in stamp, stamp


def _warns_again(result):
    assert result.returncode == 0, (result.returncode, result.stderr)
    assert "WARNING" in result.stdout, result.stdout
    assert "earlier search" in result.stdout, result.stdout


def test_a_retry_repeats_the_warning_of_the_first_run():
    with purge_store() as box:
        target, _ = _shared_word(box)
        snapshot = box.backup("store-1.sqlite")
        result = box.purge(target, extra=_scrub(box))
        assert result.returncode == 0, result.stderr
        assert "still quotes" in result.stdout, result.stdout
        for path in (box.store, snapshot):
            _is_quoted(box, target, path)
        for _ in range(2):
            _warns_again(box.purge(target, extra=_scrub(box)))
        _warns_again(box.purge(target))
        report = json.loads(box.purge(target, extra=["--json"]).stdout)
        assert report["retry_ids_quoted"] == [target], report
        assert report["retry_ids_without_record"] == [], report


def test_a_retry_after_a_locked_backup_ends_like_the_first_run():
    with purge_store() as box:
        target, _ = _shared_word(box)
        box.backup("store-1.sqlite")
        box.backup("store-2.sqlite")
        first = box.purge_with_fault(
            "real = purge._scrub_snapshot\n"
            "def fail(path, *a, **k):\n"
            "    if path.name == 'store-2.sqlite':\n"
            "        raise RuntimeError('locked')\n"
            "    return real(path, *a, **k)\n"
            "purge._scrub_snapshot = fail",
            target, options=", scrub_backups=True")
        assert first.returncode == 6, (first.returncode, first.stderr)
        second = box.purge(target, extra=_scrub(box))
        assert second.returncode == 0, (second.returncode, second.stderr)
        assert "WARNING" in second.stdout, second.stdout
        _warns_again(box.purge(target, extra=_scrub(box)))


def test_a_new_backup_copies_the_quoted_record():
    with purge_store() as box:
        target, _ = _shared_word(box)
        assert box.purge(target).returncode == 0
        box.backup("store-1.sqlite")
        _warns_again(box.purge(target, extra=_scrub(box)))


def test_a_quoted_record_does_not_clear_a_known_text():
    with purge_store() as box:
        target, kept = _shared_word(box)
        box.backup("store-1.sqlite")  # keeps the row
        assert box.purge(target).returncode == 0
        _is_quoted(box, target)
        box.share_evidence(EVIDENCE, TARGET, kept)  # the text comes again
        box.backup("store-2.sqlite")
        _forget_evidence(box)
        _holds_text(box.purge(target, extra=_scrub(box)), "store-2.sqlite")
        _unproven(box.purge(target, extra=_scrub(box)), "store-2.sqlite")


def test_a_later_warning_changes_a_clean_record():
    with purge_store() as box:
        target = box.add(TARGET)
        box.backup("store-1.sqlite")  # keeps the row
        assert box.purge(target).returncode == 0
        box.add("a kept note that also says quibbleflux")
        newer = box.backup("store-2.sqlite")
        assert box.purge(target, extra=_scrub(box)).returncode == 0
        _is_quoted(box, target, newer)
        _warns_again(box.purge(target, extra=_scrub(box)))


def test_a_cut_excerpt_does_not_hide_the_words_of_its_memory():
    with purge_store() as box:
        target = box.add(LONG)
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, LONG[:400], target, kept)
        result = box.purge(target)
        assert result.returncode == 5, (result.returncode, result.stdout)
        assert "zorblat" not in result.stderr, result.stderr


def test_a_cut_excerpt_behind_a_wrapper_does_not_hide_the_words():
    with purge_store() as box:
        target = box.add(LONG)
        kept = box.add("an unrelated note")
        box.share_evidence(
            EVIDENCE, ("tool call: add --content " + LONG)[:400], target, kept)
        result = box.purge(target)
        assert result.returncode == 5, (result.returncode, result.stdout)


def test_a_memory_that_looks_like_a_card_is_searched_by_its_words():
    with purge_store() as box:
        target = box.add("Card: compact notes about the snorkelwump valve")
        box.sql("INSERT INTO meta (key, value) VALUES "
                "('zz_note', 'snorkelwump')")
        result = box.purge(target)
        assert result.returncode == 5, (result.returncode, result.stdout)


# -- only a real derived summary is deleted ----------------------------------

def test_a_member_that_is_the_summary_is_not_deleted():
    with purge_store() as box:
        member = box.add(TARGET, ns=A)
        other = box.add("gribblenock digest that says quibbleflux", ns=A)
        box.sql("INSERT INTO episode (id, namespace, started_at, "
                "summary_memory_id) VALUES ('ep', ?, 'x', ?)", (A, other))
        for mid in (member, other):
            box.sql("INSERT INTO episode_memory (episode_id, memory_id) "
                    "VALUES ('ep', ?)", (mid,))
        box.share_evidence(EVIDENCE, "the source of the digest", other)
        result = box.purge(member)
        assert result.returncode == 0, result.stderr
        assert box.ids() == {other}
        assert box.sql("SELECT id FROM evidence") == [(EVIDENCE,)]
        assert box.sql("SELECT summary_memory_id FROM episode") == [(other,)]


# -- entity cards ------------------------------------------------------------

# A short first word: "text=" is glued to it, so it is not a word of the card.
CARDED = "note " + LONG

def _card(box, mid, text):
    """A compact card that cites ``mid``, as a row of its own."""
    card = box.add("placeholder for a card")
    content = "\n".join([
        "Card: compact v1 card_bytes=2048 excerpt_bytes=240",
        "Entity: Widget", "Kind: tool", "Aliases: ", "Citations: 1 of 1",
        "Mentions:",
        "- cite=%s@0123456789abcdef score=0.900000 "
        "last_seen=2026-09-10T00:00:00Z text=%s\u2026" % (mid, text[:236]),
        "Last seen: 2026-09-10T00:00:00Z",
        "Expand: entity-card expand 12345678-1234-4234-8234-123456789012",
    ]) + "\n"
    box.sql("UPDATE memory SET type='entity_card', content=?, content_norm=? "
            "WHERE id=?", (content, content.lower(), card))
    return card


def test_a_card_does_not_hide_the_words_of_the_memory_it_cites():
    with purge_store() as box:
        target = box.add(CARDED)
        card = _card(box, target, CARDED)
        result = box.purge(target)
        assert result.returncode == 5, (result.returncode, result.stdout)
        assert "purge --id %s" % card in result.stderr, result.stderr
        assert "zorblat" not in result.stderr, result.stderr
        # The remedy of the message must work.
        remedy = box.purge(card)
        assert remedy.returncode == 0, remedy.stderr
        assert not holds(box.store, "zorblat")


def test_the_memory_and_its_card_in_one_command():
    with purge_store() as box:
        target = box.add(CARDED)
        card = _card(box, target, CARDED)
        snapshot = box.backup("store-1.sqlite")
        result = box.purge(target, card, extra=_scrub(box))
        assert result.returncode == 0, result.stderr
        assert not holds(box.store, "zorblat")
        assert not holds(snapshot, "zorblat")


# -- what a retry says -------------------------------------------------------

def _dirty_live(box):
    target = box.add(TARGET)
    kept = box.add("an unrelated note")
    box.share_evidence(EVIDENCE, TARGET, target, kept)
    first = box.purge(target)
    assert first.returncode == 5, (first.returncode, first.stderr)
    return target


def test_a_live_retry_without_a_record_warns():
    with purge_store() as box:
        target = _dirty_live(box)
        result = box.purge(target)
        assert result.returncode == 0, result.stderr
        assert "WARNING" in result.stdout and target in result.stdout
        report = json.loads(box.purge(target, extra=["--json"]).stdout)
        assert report["retry_ids_without_record"] == [target], report
        fresh = box.add("gribblenock snorkelwump other row")
        report = json.loads(
            box.purge(fresh, target, extra=["--json"]).stdout)
        assert report["retry_ids_without_record"] == [target], report
    with purge_store() as box:
        target = box.add(TARGET)
        assert box.purge(target).returncode == 0
        report = json.loads(box.purge(target, extra=["--json"]).stdout)
        assert report["retry_ids_without_record"] == [], report


def test_not_verified_does_not_promise_that_a_new_run_helps():
    with purge_store() as box:
        target = _dirty_live(box)
        for name in ("store-1.sqlite", "store-2.sqlite"):
            old = box.backup(name)
            result = box.purge(target, extra=_scrub(box))
            line = _unproven(result, name)
            assert "new backup" in line, line
            assert "run the same command again" not in result.stderr
            old.unlink()


if __name__ == "__main__":
    sys.exit(run_checks(dict(globals())))
