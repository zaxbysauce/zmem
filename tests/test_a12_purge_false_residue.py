"""Issue #711: purge fails only on real residue and finishes every step.

    python tests/test_a12_purge_false_residue.py
"""
from __future__ import annotations

import ast
import contextlib
import json
import re
import shutil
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


def _installed_procedure(box, memory_id, path, manifest):
    """Record ``path`` as the installed copy of a procedure that cites the
    memory."""
    made = box._child(["-c", (
        "import sqlite3, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from storelib import procedures\n"
        "conn = sqlite3.connect(sys.argv[2])\n"
        "procedures.ensure_procedure_schema(conn)\n"
        "conn.commit()\n"), str(SCRIPTS), str(box.store)])
    assert made.returncode == 0, made.stderr
    box.sql("INSERT INTO procedure VALUES ('p1', 'project:x', 't', 't', "
            "'[]', 'v', '2026-01-01T00:00:00Z', NULL, NULL)")
    box.sql("INSERT INTO procedure_source VALUES ('p1', ?, 'success')",
            (memory_id,))
    box.sql("INSERT INTO procedure_installation VALUES (?, 'p1', '00', ?)",
            (str(path), manifest))


# -- the verdict: nothing is left --------------------------------------------

def test_longer_word_in_live_row_is_residue():
    """Purge does not judge a kept row: a longer word in it is residue, and
    the row is named without the word."""
    for text in ("two databases stay here", "one database. stays here"):
        with purge_store() as box:
            target = box.add(TARGET)
            kept = box.add(text)
            result = box.purge(target, extra=["--json"])
            assert result.returncode == 5, (text, result.stderr)
            assert "found in: row %s " % kept in result.stderr, result.stderr
            assert "database" not in result.stderr.lower()
            assert box.ids() == {kept}


def test_shared_word_is_reported():
    """A word that a kept row holds whole is no residue; the row is named."""
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("one database stays here")
        result = box.purge(target)
        assert result.returncode == 0, result.stderr
        assert "surviving row %s still quotes" % kept in result.stdout
        assert "database" not in (result.stdout + result.stderr).lower()


def test_schema_word():
    """Only the column ``ingestion_ts`` holds the word. But ``internal`` is
    also in the stored taint value of every kept row."""
    for word, code in (("ingestion", 0), ("internal", 5)):
        with purge_store() as box:
            target = box.add("The zebraquux %s checklist" % word)
            box.add("an unrelated note")
            result = box.purge(target)
            assert result.returncode == code, (word, result.stderr)
            if code:
                assert "memory.taint column" in result.stderr, result.stderr
            else:
                assert "part of the schema text" in result.stdout
                assert "clean" not in result.stdout, result.stdout


def _store_keys():
    """Each fixed key in the SQL for table meta, or in a call of a helper that
    ends with "_meta". A key that comes from a local variable is not seen."""
    in_sql = re.compile(r"(?:INTO meta\s*\([^)]*\)\s*VALUES\s*\(\s*"
                        r"|FROM meta WHERE key ?= ?)'(\w+)'")
    constants, used, keys = {}, set(), set()
    for path in SCRIPTS.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        keys.update(in_sql.findall(source))
        tree = ast.parse(source)
        for node in tree.body:
            if (isinstance(node, (ast.Assign, ast.AnnAssign))
                    and isinstance(node.value, ast.Constant)):
                for name in getattr(node, "targets", None) or [node.target]:
                    constants.setdefault(ast.unparse(name), set()).add(
                        node.value.value)
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or len(call.args) < 2:
                continue
            values = []
            if ast.unparse(call.func).endswith("_meta"):
                values = call.args[1:2]
            elif re.search(r"\bmeta\b", ast.unparse(call.args[0])):
                values = getattr(call.args[1], "elts", [])
            for value in values:
                if isinstance(value, ast.Constant):
                    keys.add(value.value)
                else:
                    used.add(ast.unparse(value).rpartition(".")[2])
    for name in used:
        keys |= constants.get(name, set())
    # Not a prefix such as "correction_receipt:", and not a number.
    return {key for key in keys
            if isinstance(key, str) and re.fullmatch(r"[a-z]\w+", key)}


def test_every_fixed_store_key_is_known():
    """A key that this client writes is a store word, not a copy."""
    written = _store_keys()
    source = (SCRIPTS / "storelib" / "purge.py").read_text(encoding="utf-8")
    (known,) = [ast.literal_eval(node.value.args[0])
                for node in ast.parse(source).body
                if isinstance(node, ast.Assign)
                and node.targets[0].id == "_FIXED_META_KEYS"]
    assert {"ns_migration_v5", "store_incarnation"} <= written, written
    assert written <= known, written - known


def test_similar_word_in_backup():
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("two databases stay here")
        snapshot = box.backup("store-1.sqlite")
        box.sql("DELETE FROM memory WHERE id=?", (kept,))
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 6, result.stderr
        assert box.ids(snapshot) == {kept}
        assert not holds(snapshot, "zebraquux")
        assert "found in: row " + kept in result.stderr, result.stderr


def test_word_in_a_backup_limits_the_clean_claim():
    with purge_store() as box:
        target = box.add(TARGET)
        shared = box.add("one database stays here")
        box.backup("store-1.sqlite")
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 0, result.stderr
        (line,) = [line for line in result.stdout.splitlines()
                   if "scrubbed store-1.sqlite" in line]
        assert "row " + shared in line and "no residue" not in line, line
        assert "WARNING - 1 snapshot(s)" in result.stdout, result.stdout
        assert "clean" not in result.stdout, result.stdout


def test_namespace_is_reported_once():
    """Rows that share a namespace must not push real rows off the list."""
    for text, code in (("see zaxbysauce/zmem now", 0),  # a whole word
                       ("see (zaxbysauce/zmem) now", 5)):
        with purge_store() as box:
            target = box.add("Use zaxbysauce/zmem daily")
            columns = "namespace, type, content, ingestion_ts, content_norm"
            box.sql("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 "
                    "FROM n WHERE i<30) INSERT INTO memory (id, %s) SELECT "
                    "printf('%%08d-0000-4000-8000-000000000000', i), "
                    "'project:github.com/zaxbysauce/zmem', 'lesson', "
                    "'note ' || i, 'x', 'x' FROM n" % columns)
            last = "00000030-0000-4000-8000-000000000000"
            box.sql("UPDATE memory SET content=? WHERE id=?", (text, last))
            result = box.purge(target)
            assert result.returncode == code, result.stderr
            output = result.stdout + result.stderr
            assert "row " + last in output, output
            assert "memory.namespace column" in output, output
            assert not re.search(r"column namespace|\d more", output), output


def test_sidecar_field_name():
    """A field name of a delivery file is not in the schema text."""
    with purge_store() as box:
        target = box.add("The zebraquux citation checklist")
        document = {"receipts": [{"cited_ids": [], "citations": []}]}
        receipts = _ops_file(box, "s.session-receipts", document)
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert "s.session-receipts=" in result.stderr
        assert json.loads(receipts.read_text(encoding="utf-8")) == document


# -- the verdict: real residue -----------------------------------------------

def test_every_place_with_residue_is_named():
    with purge_store() as box:
        target = box.add(TARGET)
        shared = box.add("two databases stay here")
        box.sql("CREATE TABLE copied_text (id TEXT, body TEXT)")
        box.sql("INSERT INTO copied_text VALUES ('c1', 'open the database')")
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        # Only this run knows the word.
        assert "table copied_text" in result.stderr, result.stderr
        assert "row " + shared in result.stderr, result.stderr


def test_index_term_without_a_live_row():
    """A schema word that the search index still holds is residue. The index
    stores only the end of a term that starts like the term before it."""
    with purge_store() as box:
        target = box.add("The zebraquux ingestion checklist")
        box.add("an unrelated ingest note")
        box.sql("INSERT INTO memory_fts(rowid, content, tags, namespace) "
                "VALUES (99999, 'ingestion', '', '')")
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert "found in: search index" in result.stderr, result.stderr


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
    """Bytes that no cell explains, or that are in the WAL, are residue. The
    schema text does not explain the WAL."""
    for path, word in (("store.sqlite", "database"),
                       ("store.sqlite-wal", "database"),
                       ("store.sqlite-wal", "ingestion")):
        with purge_store() as box:
            target = box.add("The zebraquux %s checklist" % word)
            result = box.purge_with_fault(
                "real = purge._byte_hits\n"
                "def hits(path, forms):\n"
                "    found = real(path, forms)\n"
                "    if path.name == %r:\n"
                "        found[%r] = found.get(%r, 0) + 1\n"
                "    return found\n"
                "purge._byte_hits = hits" % (path, word, word), target)
            assert result.returncode == 5, (path, word, result.stderr)
            assert "found in: %s " % path in result.stderr, result.stderr


def test_large_tables_are_searched_in_parts():
    with purge_store() as box:
        target = box.add("The zebraquux ingestion checklist")
        rows = [box.add("rotate it soon"), box.add("an unrelated note")]
        for row in rows:
            box.sql("UPDATE memory SET supersede_reason=? WHERE id=?",
                    ("two ingestions", row))
        result = box.purge_with_fault("purge._CellSearch._CHUNK = 1", target)
        assert result.returncode == 5, result.stderr
        for row in rows:
            assert "row %s, column" % row in result.stderr, result.stderr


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
        target = box.add("The staging login is Harbour99Bluefin today")
        rows = [box.add("rotate it soon"), box.add("an unrelated note")]
        for row, form in zip(rows, ("rotate %s, soon", "old (%s) note")):
            box.sql("UPDATE memory SET content=? WHERE id=?",
                    (form % "Harbour99Bluefin", row))
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        for row in rows:
            assert "row " + row in result.stderr


def test_failing_row_is_not_kept_by_design():
    """One row is residue, another is only reported: no row is both."""
    with purge_store() as box:
        target = box.add("The staging user=zebraquux; checklist")
        rows = [box.add("rotate it soon"), box.add("an unrelated note")]
        for row, text in zip(rows, ("(user=zebraquux;)", "old zebraquux note")):
            box.sql("UPDATE memory SET content=? WHERE id=?", (text, row))
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert "found in: row %s " % rows[0] in result.stderr, result.stderr
        warned = [line for line in result.stderr.splitlines()
                  if "surviving" in line]
        assert len(warned) == 1 and rows[1] in warned[0], result.stderr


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
        assert result.returncode == 5, result.stderr
        assert result.stderr.count("280 more") == 2, result.stderr
        assert len(result.stderr) < 8000, len(result.stderr)
        assert not holds(copy, "zebraquux")
        # The same limit for the words that are only reported.
        box.sql("UPDATE memory SET content='marzipane ' || rowid")
        target = box.add("The marzipane checklist")
        result = box.purge(target)
        assert result.returncode == 0, result.stderr
        assert "281 more" in result.stdout, result.stdout
        assert len(result.stdout) < 8000, len(result.stdout)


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


def test_one_word_text_beside_a_longer_text():
    """A one-word text is residue, also in a purge of several rows."""
    with purge_store() as box:
        targets = [box.add("gribblenock"), box.add(TARGET)]
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, "many gribblenocks", kept)
        result = box.purge(*targets)
        assert result.returncode == 5, result.stdout + result.stderr


def test_retry_reports_a_word_in_a_backup():
    """Only the row in the snapshot gives the words to a retry."""
    for text, code in (("one database stays here", 0),
                       ("two databases stay here", 6)):
        with purge_store() as box:
            target = box.add(TARGET)
            kept = box.add(text)
            snapshot = box.backup("store-1.sqlite")
            box.sql("DELETE FROM memory WHERE id=?", (kept,))
            assert box.purge(target).returncode == 0
            result = box.purge(target, extra=_backups(box))
            output = result.stdout + result.stderr
            assert result.returncode == code, (text, output)
            assert "row " + kept in output, (text, output)
            assert box.ids(snapshot) == {kept}


def test_column_name_in_kept_text_is_reported():
    """A field name in JSON is no reason to stop, but the row is named."""
    for word, code in (("confidence", 0), ("reliability", 5)):
        with purge_store() as box:
            target = box.add("The zebraquux %s checklist" % word)
            kept = box.add("an unrelated note")
            box.share_evidence(EVIDENCE, json.dumps({word: 0.9}), kept)
            result = box.purge(target)
            assert result.returncode == code, (word, result.stderr)
            line = ("surviving evidence %s still quotes" if code == 0
                    else "found in: evidence %s ") % EVIDENCE
            assert line in result.stdout + result.stderr, result.stdout
            assert "clean" not in result.stdout, result.stdout


def test_retry_reports_a_column_name_in_a_backup():
    with purge_store() as box:
        target = box.add("The zebraquux namespace checklist")
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, "x=<b>namespace</b>;", kept)
        box.backup("store-1.sqlite")
        box.sql("DELETE FROM evidence")
        first = box.purge(target)
        assert first.returncode == 0, first.stderr
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "evidence " + EVIDENCE in result.stdout, result.stdout


def test_column_name_does_not_touch_the_delivery_files():
    """There the word is a field name, so it is no sign of a copy."""
    with purge_store() as box:
        target = box.add("The zebraquux namespace checklist")
        document = {"receipts": [{"namespace": "project:x"}]}
        receipts = _ops_file(box, "s.session-receipts", document)
        result = box.purge(target)
        assert result.returncode == 0, result.stderr
        assert json.loads(receipts.read_text(encoding="utf-8")) == document


# -- every clean-up step runs ------------------------------------------------

def test_corrupt_procedure_record_does_not_skip_later_steps():
    with purge_store() as box:
        target = box.add(TARGET)
        ledger = _ops_file(box, "s.ledger", {"entries": [
            {"id": target, "text": TARGET.lower()}]})
        root = box.root / "skills"
        root.mkdir()
        _installed_procedure(box, target, root.resolve() / "gone", "{broken")
        for attempt in ("first", "retry"):
            result = box.purge(target)
            assert result.returncode == 6, (attempt, result.stderr)
            assert "Traceback" not in result.stderr, result.stderr
            assert "installed procedures" in result.stderr
            assert not holds(ledger, "zebraquux")
        assert not holds(box.store, "zebraquux")


def test_edited_procedure_is_reported():
    """Purge keeps an edited copy, so the result is not called clean."""
    with purge_store() as box:
        target = box.add(TARGET)
        skill = box.root.resolve() / "skills" / "zmem-procedure-release"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(TARGET, encoding="utf-8")
        _installed_procedure(box, target, skill, "{}")
        first = box.purge(target)
        assert first.returncode == 0, first.stderr
        warned = [line for line in first.stdout.splitlines()
                  if "WARNING -" in line]
        assert len(warned) == 1, first.stdout
        line = warned[0]
        assert "installed procedure" in line and skill.name in line, line
        assert "still installed and active" in line, line
        assert "clean" not in first.stdout, first.stdout
        assert holds(skill / "SKILL.md", "zebraquux"), "it is kept"
        # A retry does not know the text, so it cannot check the name.
        again = box.purge(target, extra=["--json"])
        assert again.returncode == 0, again.stderr
        (named,) = json.loads(again.stdout)["edited_procedures"]
        assert "withheld" in named, named


def test_edited_procedure_name_never_echoes_the_text():
    with purge_store() as box:
        target = box.add(TARGET)
        skill = box.root.resolve() / "skills" / "zmem-procedure-zebraquux"
        skill.mkdir(parents=True)
        _installed_procedure(box, target, skill, "{}")
        result = box.purge(target)
        assert result.returncode == 5, result.stderr  # a table has the path
        assert "installed procedure" in result.stderr, result.stderr
        assert "zebraquux" not in (result.stdout + result.stderr).lower()
    # Two short words of the text name it too.
    with purge_store() as box:
        target = box.add("The oak elm list")
        skill = box.root.resolve() / "skills" / "zmem-procedure-oak-elm"
        skill.mkdir(parents=True)
        _installed_procedure(box, target, skill, "{}")
        output = box.purge(target).stdout
        assert "installed procedure" in output, output
        assert "withheld" in output and "oak" not in output, output


def test_retry_reaches_the_procedures_of_an_older_version():
    """The operator types one id; the first run removed two."""
    with purge_store() as box:
        first = box.add(TARGET)
        second = box.update(first, "The marzipane replacement checklist")
        root = box.root / "skills"
        root.mkdir()
        _installed_procedure(box, first, root.resolve() / "gone", "{broken")
        for attempt in ("first", "retry"):
            result = box.purge(second)
            assert result.returncode == 6, (attempt, result.stderr)
            assert "installed procedures of " + first in result.stderr, (
                attempt, result.stderr)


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


def test_backup_that_another_process_deletes():
    """Purge cannot tell a deleted snapshot from a moved one: exit 6. It must
    not put an empty store in its place. The next run finds what is there."""
    for step in ("_alias_target", "compact_and_verify", "_byte_hits"):
        for leftover, strict in (("", ""), ("", ", strict_scrub=True"),
                                 ("-wal", "")):
            with purge_store() as box:
                target = box.add(TARGET)
                gone = box.backup("store-1.sqlite")
                other = box.backup("store-2.sqlite")
                result = box.purge_with_fault(
                    "import pathlib\n"
                    "real = purge.%s\n"
                    "def delete(path, *a, **k):\n"
                    "    if path.name == 'store-1.sqlite' and path.exists():\n"
                    "        path.unlink()\n"
                    "        if %r:\n"
                    "            pathlib.Path(str(path) + %r).write_bytes("
                    "b'x' * 99)\n"
                    "    return real(path, *a, **k)\n"
                    "purge.%s = delete" % (step, leftover, leftover, step),
                    target, options=", scrub_backups=True" + strict)
                output = result.stdout + result.stderr
                assert result.returncode == 6, (step, leftover, output)
                assert "backup scrub failed (store-1.sqlite: " in output, (
                    step, leftover, output)
                for line in ("gone store-1.sqlite", "it disappeared",
                             "If it was moved, move it back"):
                    assert (line in output) != bool(leftover), (
                        step, leftover, output)
                assert not gone.exists(), (step, leftover)
                assert not holds(other, "zebraquux"), (step, leftover)
                if not leftover:  # it was deleted
                    # "partial" stays: a record in another backup can be a
                    # copy. The way out is to delete the backups it names.
                    again = box.purge(target, extra=_backups(box))
                    assert again.returncode == 6, (step, again.stderr)
                    assert "NOT verified" in again.stderr, (step, again.stderr)
                    other.unlink()
                    again = box.purge(target, extra=_backups(box))
                    assert again.returncode == 0, (step, again.stderr)


def test_moved_backup_is_scrubbed_after_it_is_moved_back():
    with purge_store() as box:
        target = box.add(TARGET)
        snapshot = box.backup("store-1.sqlite")
        away = box.root / "away.sqlite"
        result = box.purge_with_fault(
            "import os\n"
            "real = purge._alias_target\n"
            "def move(path, *a):\n"
            "    os.replace(path, %r)\n"
            "    return real(path, *a)\n"
            "purge._alias_target = move" % str(away),
            target, options=", scrub_backups=True")
        assert result.returncode == 6, result.stderr
        assert holds(away, "zebraquux")
        away.replace(snapshot)
        again = box.purge(target, extra=_backups(box))
        assert again.returncode == 0, again.stderr
        assert not holds(snapshot, "zebraquux")


def test_backup_deleted_before_the_purge_is_no_failure():
    """Purge never saw it, before this change and now."""
    with purge_store() as box:
        target = box.add(TARGET)
        box.backup("store-1.sqlite").unlink()
        box.backup("store-2.sqlite")
        result = box.purge(target, extra=_backups(box))
        assert result.returncode == 0, result.stderr


def test_backup_path_with_url_characters():
    with purge_store() as box:
        target = box.add(TARGET)
        made = box.backup("store-1.sqlite")
        folder = box.root / "a b%41#c\u00fc"
        folder.mkdir()
        copy = folder / "store-1#2%42.sqlite"
        shutil.copy(made, copy)
        result = box.purge(target, extra=[
            "--scrub-backups", "--out-dir", str(folder)])
        assert result.returncode == 0, result.stderr
        assert "scrubbed " + copy.name in result.stdout, result.stdout
        assert not holds(copy, "zebraquux")
        assert [path.name for path in folder.iterdir()] == [copy.name]


def test_failed_run_does_not_vouch_for_the_next_one():
    with purge_store() as box:
        target = box.add(TARGET)
        kept = box.add("an unrelated note")
        box.share_evidence(EVIDENCE, TARGET, target, kept)
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert "only with a text that a backup still holds" in result.stderr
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
        assert box.sql("SELECT substr(purged_at, 1, 27) FROM purged_id "
                       "ORDER BY 1") == [
            ("2026-01-01T00:00:59Z memory",),
            ("2026-01-01T00:01:00Z memory",)]


def test_words_of_the_deny_list_are_not_residue():
    """A purge writes these words itself, in the store and in the backup."""
    for word in ("flagged", "memory", "evidence"):
        with purge_store() as box:
            first = box.add(word)
            second = box.update(first, "The marzipane replacement checklist",
                                "--namespace", "project:y")
            box.backup("store-1.sqlite")
            result = box.purge(second, extra=[
                "--allow-cross-namespace", *_backups(box)])
            assert result.returncode == 0, (word, result.stderr)
            assert sorted(kind.split()[1] for (kind,) in box.sql(
                "SELECT purged_at FROM purged_id")) == ["flagged", "memory"]
            # Such a word in any other cell still counts.
            if word == "flagged":
                target = box.add(word)
                kept = box.add("an unrelated note")
                box.sql("UPDATE memory SET tags=? WHERE id=?", (word, kept))
                result = box.purge(target)
                assert result.returncode == 5, result.stderr


def test_deny_list_does_not_quote_a_date_of_the_text():
    """The deny-list has the time of this run and the kind of the id."""
    with purge_store() as box:
        target = box.add("placeholder text")
        ((day,),) = box.sql("SELECT substr(ingestion_ts, 1, 10) FROM memory")
        box.sql("UPDATE memory SET content=?", ("zebraquux (%s) call" % day,))
        result = box.purge(target)
        assert result.returncode == 0, result.stderr
        assert "byte-verified clean" in result.stdout, result.stdout


def test_failed_run_still_names_the_rows_that_quote_the_text():
    """The retry has no words to search for, so this run must report them."""
    with purge_store() as box:
        target = box.add(TARGET)
        shared = box.add("one database stays here")
        box.ops.mkdir(exist_ok=True)
        (box.ops / "bad.obligations").write_text("{broken", encoding="utf-8")
        result = box.purge(target)
        assert result.returncode == 5, result.stderr
        assert "bad.obligations" in result.stderr
        assert "surviving row %s still quotes" % shared in result.stderr


def test_failed_run_still_prints_the_warnings_of_a_backup():
    with purge_store() as box:
        target = box.add(TARGET)
        shared = box.add("one database stays here")
        kept = box.add("an unrelated note")
        box.backup("store-1.sqlite")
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
        # Compacted, but nothing has the text to search the cells for.
        assert result.returncode == 6, result.stderr
        assert "NOT verified" in result.stderr, result.stderr
        assert not holds(snapshot, "zebraquux")


if __name__ == "__main__":
    sys.exit(run_checks(globals()))
