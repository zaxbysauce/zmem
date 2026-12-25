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
from _purge_cli_support import SCRIPTS, holds, purge_store, run_checks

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
        (line,) = [line for line in result.stdout.splitlines()
                   if "scrubbed store-1.sqlite" in line]
        assert "row " + kept in line and "no residue" not in line, line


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
        shared = box.add("two databases stay here")
        box.sql("CREATE TABLE copied_text (id TEXT, body TEXT)")
        box.sql("INSERT INTO copied_text VALUES ('c1', 'open the database')")
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        # Only this run knows the word: name both, the certain place first.
        assert "table copied_text, row " + shared in result.stderr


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


def test_unexplained_bytes():
    """Bytes that no cell explains, or that are in the WAL, are residue."""
    for path in ("store.sqlite", "store.sqlite-wal"):
        with purge_store() as box:
            target = box.add(TARGET)
            if path.endswith("-wal"):
                box.add("two databases stay here")  # explains the main file
            result = box.purge_with_fault(
                "real = purge._byte_hits\n"
                "def hits(path, forms):\n"
                "    found = real(path, forms)\n"
                "    if path.name == %r:\n"
                "        found['database'] = found.get('database', 0) + 1\n"
                "    return found\n"
                "purge._byte_hits = hits" % path, target)
            assert result.returncode == 5, (path, result.stderr)


def test_names_never_echo_the_text():
    """A table name or a row id of an unlisted table can hold the text."""
    with purge_store() as box:
        target = box.add(TARGET)
        box.sql('CREATE TABLE "zebraquux" (id TEXT, body TEXT)')
        box.sql('INSERT INTO "zebraquux" VALUES (?, ?)', (TARGET, TARGET))
        box.sql("CREATE TABLE copied_text (id TEXT, body TEXT)")
        box.sql("INSERT INTO copied_text VALUES ('zebraqu', ?)", (TARGET,))
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert "table copied_text" in result.stderr
        assert "zebraqu" not in (result.stdout + result.stderr).lower()


def test_every_row_with_residue_is_named():
    with purge_store() as box:
        target = box.add("The staging login is Harbour99-Bluefin today")
        rows = [box.add("rotate it soon"), box.add("an unrelated note")]
        for row, form in zip(rows, ("rotate %s, soon", "old (%s) note")):
            box.sql("UPDATE memory SET content=? WHERE id=?",
                    (form % "Harbour99-Bluefin", row))
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        for row in rows:
            assert "row " + row in result.stderr


def test_long_lists_are_capped():
    with purge_store() as box:
        target = box.add(TARGET)
        box.add("an unrelated note")
        columns = "namespace, type, content, ingestion_ts, content_norm"
        box.sql("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n "
                "WHERE i<300) INSERT INTO memory (id, %s) SELECT printf("
                "'%%08d-0000-4000-8000-000000000000', i), 'project:x', "
                "'lesson', 'databases ' || i, 'x', 'x' FROM n" % columns)
        copy = box.backup("store-1.sqlite")
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        assert "280 more" in result.stdout
        assert len(result.stdout) < 8000, len(result.stdout)
        assert not holds(copy, "zebraquux")


def test_retry_knows_a_one_word_text_of_a_backup():
    """A retry has no text; the row in the snapshot gives it."""
    with purge_store() as box:
        target = box.add("gribblenock")
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, "many gribblenocks", kept)
        box.backup("store-1.sqlite")
        box.sql("DELETE FROM evidence")
        assert box.purge(target).returncode == 0
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 6, result.stdout + result.stderr


# -- every clean-up step runs ------------------------------------------------

def test_corrupt_procedure_record_does_not_skip_later_steps():
    with purge_store() as box:
        target = box.add(TARGET)
        ledger = _ops_file(box, "s.ledger", {"entries": [
            {"id": target, "text": TARGET.lower()}]})
        made = box._child(["-c", (
            "import sqlite3, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from storelib import procedures\n"
            "conn = sqlite3.connect(sys.argv[2])\n"
            "procedures.ensure_procedure_schema(conn)\n"
            "conn.commit()\n"), str(SCRIPTS), str(box.store)])
        assert made.returncode == 0, made.stderr
        root = box.root / "skills"
        root.mkdir()
        box.sql("INSERT INTO procedure VALUES ('p1', 'project:x', 't', 't', "
                "'[]', 'v', '2026-01-01T00:00:00Z', NULL, NULL)")
        box.sql("INSERT INTO procedure_source VALUES ('p1', ?, 'success')",
                (target,))
        box.sql("INSERT INTO procedure_installation VALUES "
                "(?, 'p1', '00', '{broken')", (str(root.resolve() / "gone"),))
        for attempt in ("first", "retry"):
            result = box.purge(target)
            assert result.returncode == 6, (attempt, result.stderr)
            assert "Traceback" not in result.stderr, result.stderr
            assert "installed procedures" in result.stderr
            assert not holds(ledger, "zebraquux")
        assert not holds(box.store, "zebraquux")


def test_failed_word_list_is_reported():
    with purge_store() as box:
        target = box.add(TARGET)
        result = box.purge_with_fault(
            "def broken(*a, **k):\n"
            "    raise KeyError('%s')\n"
            "purge._needles = broken" % TARGET, target)
        assert result.returncode == 6, result.stderr
        assert "could not list the words" in result.stderr
        assert "zebraquux" not in result.stderr
        assert "byte-verified clean" not in result.stdout


def test_ledgers_are_checked_after_a_failed_scrub():
    with purge_store() as box:
        target = box.add(TARGET)
        _ops_file(box, "s.ledger", {"entries": [
            {"id": target, "text": TARGET.lower()}]})
        result = box.purge_with_fault(
            "def broken(*a, **k):\n"
            "    raise OSError('injected')\n"
            "purge.scrub_ledgers = broken", target)
        assert result.returncode == 5, result.stderr
        assert "injected" in result.stderr
        assert "s.ledger=" in result.stderr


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
        kept = box.add("an unrelated note")
        box.sql("UPDATE memory SET content=content || ? WHERE id=?",
                (" with " + SECRET, target))
        box.sql("UPDATE memory SET content=? WHERE id=?",
                ("the old %s stays here" % SECRET, kept))
        ledger = _ops_file(box, "s.ledger", {"entries": [
            {"id": target, "text": TARGET.lower()}]})
        result = box.purge_with_fault(
            "import sqlite3\n"
            "def broken(*a, **k):\n"
            "    raise sqlite3.OperationalError('injected')\n"
            "purge.compact_and_verify = broken", target)
        assert result.returncode == 6, result.stderr
        assert "injected" in result.stderr
        assert "surviving row %s still quotes" % kept in result.stderr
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


def test_failed_run_does_not_vouch_for_the_next_one():
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, TARGET, target, kept)
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert "does NOT search the live store" in result.stderr
        assert "Check them yourself" in result.stderr


# -- the advised second run finishes the job ---------------------------------

def test_two_purges_never_share_a_stamp():
    """The stamp tells a retry which ids one run removed."""
    with purge_store() as box:
        first = box.add("gribblenock wording of another purge")
        second = box.add(TARGET)
        freeze = "purge.now_iso = lambda: '2026-01-01T00:00:59Z'"
        for mid in (first, second):
            result = box.purge_with_fault(freeze, mid)
            assert result.returncode == 0, result.stderr
        assert box.sql("SELECT purged_at FROM purged_id ORDER BY 1") == [
            ("2026-01-01T00:00:59Z",), ("2026-01-01T00:01:00Z",)]


def test_failed_run_still_names_the_rows_that_quote_the_text():
    """The retry has no words to search for, so this run must report them."""
    with purge_store() as box:
        target = box.add(TARGET)
        shared = box.add("two databases stay here")
        box.ops.mkdir(exist_ok=True)
        (box.ops / "bad.obligations").write_text("{broken", encoding="utf-8")
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert "bad.obligations" in result.stderr
        assert "surviving row %s still quotes" % shared in result.stderr


def test_failed_run_still_prints_the_excuses_of_a_backup():
    with purge_store() as box:
        target = box.add(TARGET)
        shared = box.add("two databases stay here")
        box.backup("store-1.sqlite")
        box.sql("DELETE FROM memory WHERE id=?", (shared,))
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, TARGET, target, kept)  # live residue
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 5, result.stderr
        lines = [line for line in result.stderr.splitlines()
                 if "scrubbed store-1.sqlite" in line]
        assert len(lines) == 1 and "row " + shared in lines[0], lines


def test_failed_backup_also_names_the_rows_that_keep_a_word():
    with purge_store() as box:
        text = "The staging login is Harbour99-Bluefin today"
        target = box.add("placeholder text")
        kept = box.add("an unrelated note")
        copy = box.add("another note")
        for row, content in ((target, text), (copy, "He said: " + text + "!"),
                             (kept, "rotate Harbour99-Bluefin soon")):
            box.sql("UPDATE memory SET content=? WHERE id=?", (content, row))
        box.backup("store-1.sqlite")
        box.sql("DELETE FROM memory WHERE id=?", (copy,))
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 6, result.stderr
        lines = [line for line in result.stderr.splitlines()
                 if "backup scrub failed" in line]
        assert len(lines) == 1, result.stderr
        assert "row " + copy in lines[0] and "row " + kept in lines[0], lines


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
