"""Issue #711: purge fails only on real residue and finishes every step.

    python tests/test_a12_purge_false_residue.py
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import uuid

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import holds, purge_store, run_checks

TARGET = "The zebraquux database checklist"
SECRET = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"  # shape only
EVIDENCE = "00000000-0000-4000-8000-00000000e11e"


def _backups(box):
    return ["--scrub-backups", "--out-dir", str(box.backups)]


def _ops_file(box, name, document):
    box.ops.mkdir(exist_ok=True)
    path = box.ops / name
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


# -- the verdict: nothing is left --------------------------------------------

def test_similar_word_in_live_row():
    for text in ("two databases stay here", "one database. stays here"):
        with purge_store() as box:
            target = box.add(TARGET)
            kept = box.add(text)
            result = box.purge(target, extra=["--json"])
            assert result.returncode == 0, (text, result.stderr)
            assert box.ids() == {kept}
            assert not holds(box.store, "zebraquux")


def test_shared_word_is_reported():
    """The kept row that explains a word is named, without the word."""
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("two databases stay here")
        result = box.purge(target)
        assert result.returncode == 0, result.stderr
        assert "surviving row %s still quotes" % kept in result.stdout
        assert "database" not in (result.stdout + result.stderr).lower()


def test_schema_word():
    with purge_store() as box:
        target = box.add("The zebraquux internal checklist")
        box.add("an unrelated note")
        result = box.purge(target)
        assert result.returncode == 0, result.stderr


def test_type_of_live_row():
    with purge_store() as box:
        target = box.add("The zebraquux preference checklist")
        box.add("an unrelated note", type_="preference")
        result = box.purge(target)
        assert result.returncode == 0, result.stderr


def test_similar_word_in_backup():
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("two databases stay here")
        snapshot = box.backup("store-1.sqlite")
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        assert box.ids(snapshot) == {kept}
        assert not holds(snapshot, "zebraquux")


def test_sidecar_field_name():
    with purge_store() as box:
        target = box.add("The zebraquux citation checklist")
        document = {"receipts": [{"cited_ids": [], "citations": []}]}
        receipts = _ops_file(box, "s.session-receipts", document)
        result = box.purge(target)
        assert result.returncode == 0, result.stderr
        assert json.loads(receipts.read_text(encoding="utf-8")) == document


# -- the verdict: real residue -----------------------------------------------

def test_residue_beside_a_similar_word():
    """A shared word excuses the kept row only, never another table."""
    with purge_store() as box:
        target = box.add(TARGET)
        box.add("two databases stay here")
        box.sql("CREATE TABLE copied_text (id TEXT, body TEXT)")
        box.sql("INSERT INTO copied_text VALUES ('c1', 'open the database')")
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert "copied_text c1" in result.stderr


def test_index_term_without_a_live_row():
    """A schema word that the search index still holds is residue."""
    with purge_store() as box:
        target = box.add("The zebraquux internal checklist")
        box.add("an unrelated note")  # its taint column holds the word
        box.sql("INSERT INTO memory_fts(rowid, content, tags, namespace) "
                "VALUES (99999, 'internal', '', '')")
        result = box.purge(target)
        assert result.returncode == 5, result.stderr


def test_credential_inside_a_live_row():
    with purge_store() as box:
        target = box.add("The zebraquux token %s note" % SECRET)
        kept = box.add("an unrelated note")
        box.sql("UPDATE memory SET content=? WHERE id=?",
                ("old token %s. still here" % SECRET, kept))
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert SECRET not in result.stderr
        assert "row " + kept in result.stderr


def test_credential_as_a_whole_word_is_reported():
    with purge_store() as box:
        target = box.add("The zebraquux token %s note" % SECRET)
        kept = box.add("an unrelated note")
        box.sql("UPDATE memory SET content=? WHERE id=?",
                ("old token %s still here" % SECRET, kept))
        result = box.purge(target)
        assert result.returncode == 0, result.stderr
        assert "surviving row %s still quotes" % kept in result.stdout
        assert SECRET not in result.stdout + result.stderr


def test_json_encoded_copy():
    """A copy with escaped line breaks is the whole text, not shared words."""
    text = "zebraquux heading\nmarzipane mitte Übung\ngribblenock third"
    for ascii_only in (True, False):
        with purge_store() as box:
            target = box.add(text)
            kept = box.add("an unrelated note")
            box.share_evidence(
                EVIDENCE, json.dumps({"content": text}, ensure_ascii=ascii_only),
                target, kept)
            result = box.purge(target)
            assert result.returncode == 5, (ascii_only, result.stderr)


def test_sidecar_value_is_residue():
    with purge_store() as box:
        target = box.add("The zebraquux citation checklist")
        _ops_file(box, "s.session-receipts", {
            "receipts": [{"citations": [], "status": "one citation here"}]})
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert "s.session-receipts" in result.stderr


# -- every clean-up step runs ------------------------------------------------

def test_residue_does_not_skip_later_steps():
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("an unrelated note")
        snapshot = box.backup("store-1.sqlite")
        box.share_evidence(EVIDENCE, TARGET, target, kept)
        kept_entry = {"id": kept, "text": "an unrelated note"}
        ledger = _ops_file(box, "s.ledger", {"entries": [
            {"id": target, "text": TARGET.lower()}, kept_entry]})
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 5, result.stderr
        assert "purge FAILED" in result.stderr
        assert json.loads(ledger.read_text(encoding="utf-8")) == {
            "entries": [kept_entry]}, "the ledger step did not run"
        assert box.ids(snapshot) == {kept}, "the backup step did not run"
        assert not holds(snapshot, "zebraquux")
        # The advice: keep the deny-list row and run the same command again.
        assert (target,) in box.sql("SELECT id FROM purged_id")
        assert "run the same command again" in result.stderr
        assert "clear those rows" not in result.stderr
        assert "byte-verified clean" not in result.stdout


def test_failed_compaction_does_not_skip_later_steps():
    with purge_store() as box:
        target = box.add(TARGET)
        ledger = _ops_file(box, "s.ledger", {"entries": [
            {"id": target, "text": TARGET.lower()}]})
        result = box.purge_with_fault(
            "import sqlite3\n"
            "def broken(*a, **k):\n"
            "    raise sqlite3.OperationalError('injected')\n"
            "purge.compact_and_verify = broken", target)
        assert result.returncode == 6, result.stderr
        assert "injected" in result.stderr
        assert not holds(ledger, "zebraquux")
        assert "byte-verified clean" not in result.stdout


def test_bad_files_do_not_stop_the_others():
    """One unreadable ledger and one unreadable backup: both are reported."""
    with purge_store() as box:
        target = box.add(TARGET)
        good = box.backup("store-2.sqlite")
        (box.backups / "store-1.sqlite").write_bytes(b"not a database" * 99)
        entry = {"id": target, "text": TARGET.lower()}
        ledger = _ops_file(box, "b.ledger", {"entries": [entry]})
        (box.ops / "a.ledger").write_text("{torn", encoding="utf-8")
        segment = _ops_file(box, "c.ledger.seg." + uuid.uuid4().hex, entry)
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 5, result.stderr
        assert "a.ledger" in result.stderr, result.stderr
        assert "store-1.sqlite" in result.stderr, result.stderr
        assert not holds(ledger, "zebraquux")
        assert not segment.exists()
        assert not holds(good, "zebraquux")


# -- the advised second run finishes the job ---------------------------------

def test_failed_run_still_names_the_rows_that_quote_the_text():
    """The retry has no words to search for, so this run must report them."""
    with purge_store() as box:
        target = box.add("The zebraquux database token %s note" % SECRET)
        shared = box.add("two databases stay here")
        kept = box.add("an unrelated note")
        box.sql("UPDATE memory SET content=? WHERE id=?",
                ("old token %s still here" % SECRET, kept))
        (box.ops / "bad.obligations").parent.mkdir(exist_ok=True)
        (box.ops / "bad.obligations").write_text("{broken", encoding="utf-8")
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert "bad.obligations" in result.stderr
        for row in (shared, kept):
            assert "surviving row %s still quotes" % row in result.stderr
        assert SECRET not in result.stdout + result.stderr


def test_retry_reaches_a_backup_older_than_the_update():
    with purge_store() as box:
        first = box.add(TARGET)
        snapshot = box.backup("store-1.sqlite")
        second = box.update(first, "The marzipane replacement checklist")
        done = box.purge(second)
        assert done.returncode == 0, done.stderr
        assert holds(snapshot, "zebraquux"), "precondition"
        result = box.purge(second, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        assert not holds(snapshot, "zebraquux")


def test_retry_leaves_rows_of_other_purges_in_backups():
    with purge_store() as box:
        other = box.add("gribblenock wording of another purge")
        target = box.add(TARGET)
        snapshot = box.backup("store-1.sqlite")
        assert box.purge(other).returncode == 0
        box.sql("UPDATE purged_id SET purged_at='2026-01-01T00:00:00Z'")
        assert box.purge(target).returncode == 0
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        assert box.ids(snapshot) == {other}


def test_retry_compacts_a_half_scrubbed_backup():
    """The row is gone from the backup, but its free pages hold the text."""
    with purge_store() as box:
        target = box.add(TARGET + " filler" * 1500)
        snapshot = box.backup("store-1.sqlite")
        assert box.purge(target).returncode == 0
        with contextlib.closing(sqlite3.connect(snapshot)) as conn:
            conn.execute("PRAGMA secure_delete=OFF")
            conn.execute("DELETE FROM memory WHERE id=?", (target,))
            conn.execute("INSERT INTO purged_id VALUES (?, 'x')", (target,))
            conn.commit()
        assert holds(snapshot, "zebraquux"), "precondition"
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        assert not holds(snapshot, "zebraquux")


if __name__ == "__main__":
    sys.exit(run_checks(globals()))
