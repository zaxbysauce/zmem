"""Issue #711: a word of the purged text in any cell is never excused.

    python tests/test_a12_purge_any_cell.py

The stores are generated. One test puts the word into each column of each
table that the client creates. The others write the word, and the rest of the
purged text, in many forms and places. Purge must refuse every store. Three
kinds of word may pass, and purge reports them: a word that a kept row holds as
a whole word, a whole word of the schema SQL ("namespace"), and a word that
only the schema text holds ("ingestion" in ingestion_ts).
"""
from __future__ import annotations

import base64
from email.header import Header
import html.entities
import json
import quopri
import sys
from urllib.parse import quote, quote_plus

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import SCRIPTS, purge_store, run_checks

TEXT = "kennwort für büro"
REST = "für büro"
WORD = "kennworter"
EVIDENCE = "00000000-0000-4000-8000-00000000e11e"

CHILD = """
import json, shutil, sqlite3, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from storelib import purge
root = Path(sys.argv[2])
excused = {}
for name, text, statements in json.loads(
        (root / "cases.json").read_text(encoding="utf-8")):
    copy = root / "case.sqlite"
    shutil.copy(root / "store.sqlite", copy)
    conn = sqlite3.connect(copy)
    conn.row_factory = sqlite3.Row
    for sql, values in statements:
        conn.execute(sql, values)
    conn.commit()
    needles = purge._needles(
        conn, {"chain": ["t"], "rows": {"t": {"content": text}}})
    conn.close()
    residue, _, reported = purge.compact_and_verify(
        copy, needles, frozenset({text}))
    if not residue:
        excused[name] = reported
print(json.dumps(excused))
"""

EVERY_COLUMN = """
import json, shutil, sqlite3, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from storelib import purge
root = Path(sys.argv[2])
copy = root / "case.sqlite"
source = sqlite3.connect(root / "store.sqlite")
tables = [name for name, sql in source.execute(
    "SELECT name, sql FROM sqlite_schema WHERE type='table'")
    if not name.startswith(("sqlite_", "memory_fts"))
    and not sql.upper().startswith("CREATE VIRTUAL")]
triggers = [name for name, in source.execute(
    "SELECT name FROM sqlite_schema WHERE type='trigger'")]
columns = {table: source.execute(
    'PRAGMA table_info("%s")' % table).fetchall() for table in tables}
source.close()
refused, excused, skipped = [], [], []
for table, info in columns.items():
    for target in info:
        name = "%s.%s" % (table, target[1])
        shutil.copy(root / "store.sqlite", copy)
        conn = sqlite3.connect(copy)
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA ignore_check_constraints=ON")
        for trigger in triggers:
            conn.execute('DROP TRIGGER "%s"' % trigger)
        values = [
            "reingestions" if column is target
            else 90000 + n if "INT" in column[2].upper()
            else "filler " + "x" * n for n, column in enumerate(info)]
        try:
            conn.execute('INSERT INTO "%s" VALUES (%s)' % (
                table, ",".join("?" * len(info))), values)
        except sqlite3.IntegrityError as error:
            conn.close()
            skipped.append("%s: %s" % (name, error))
            continue
        conn.commit()
        conn.close()
        text = "The zebraquux ingestion checklist"
        residue, _, _ = purge.compact_and_verify(
            copy, [text, "zebraquux", "ingestion", "checklist"],
            frozenset({text}))
        (refused if residue else excused).append(name)
print(json.dumps([refused, excused, skipped]))
"""


def _html(text, numbers, end):
    return "".join(
        ch if ch.isascii() else "&%s%s" % (
            numbers % ord(ch) if numbers
            else html.entities.codepoint2name[ord(ch)], end) for ch in text)


def _encodings():
    """name -> the rest of the text in this form."""
    raw = REST.encode("utf-8")
    forms = {
        "ascii": ascii(REST),
        "bytes": repr(raw),
        "json": json.dumps(REST),
        "base64": base64.b64encode(raw).decode(),
        "base64 without end": base64.b64encode(raw).decode().rstrip("="),
        "hex": raw.hex(),
        "front cut": "00fcr b00fcro",
        "punycode": "xn--fr-hoa xn--bro-hoa",
        "quoted-printable": quopri.encodestring(raw).decode(),
        "mail header": Header(REST, "utf-8").encode(),
        "utf-7": REST.encode("utf-7").decode(),
        "long escape": REST.replace("ü", "\\U000000fc"),
        "octal": REST.replace("ü", "\\303\\274"),
        "braces": REST.replace("ü", "\\x{fc}"),
        "script braces": REST.replace("ü", "\\u{fc}"),
        "percent u": REST.replace("ü", "%u00FC"),
        "css": REST.replace("ü", "\\fc "),
        "tex": REST.replace("ü", '{\\"u}'),
        "tex short": REST.replace("ü", '"u'),
        "colon": REST.replace("ü", "u:"),
        "half letter": REST.replace("ü", "\\udcfc"),
        "bold": "".join(chr(0x1D41A + ord(ch) - 97) if ch.isascii()
                        and ch.isalpha() else ch for ch in REST),
        "fullwidth": "".join(chr(ord(ch) + 0xFEE0) if ch.isascii()
                             and ch.isalpha() else ch for ch in REST),
        "tags": "<b>für</b> <i>büro</i>",
        "stars": "f**ü**r b**ü**ro",
        "code": "`f`ür `b`üro",
        "link": "[f](x)ür [b](x)üro",
        "line break": "fü-\nr bü-\nro",
    }
    for charset in ("utf-8", "latin-1", "cp1252", "utf-16-le", "cp437"):
        forms["url " + charset] = quote(REST, encoding=charset)
        forms["form " + charset] = quote_plus(REST, encoding=charset)
    for errors in ("backslashreplace", "xmlcharrefreplace", "namereplace"):
        forms[errors] = REST.encode("ascii", errors).decode()
    for end in (";", ""):
        for numbers in ("", "#%d", "#x%x", "#0%d"):
            forms["html %s%s" % (numbers, end)] = _html(REST, numbers, end)
    for name, function in (("url", quote), ("json", json.dumps)):
        text = function(REST)
        for depth in range(2, 7):
            text = function(text)
            forms["%s x%d" % (name, depth)] = text
    # The same forms, cut off after each sign.
    for name in ("url utf-8", "json", "html ;", "long escape", "namereplace"):
        form = forms[name]
        first = next(n for n, ch in enumerate(form) if ch in "%\\&")
        for end in range(first + 1, len(form)):
            forms["%s cut at %d" % (name, end)] = form[:end]
    return forms


def _signs_in_a_word():
    """name -> the rest of the text with one sign in each word."""
    signs = [chr(n) for n in range(1, 0x250) if not chr(n).isalnum()]
    signs += [chr(n) for n in (
        0x34F, 0x61C, 0x115F, 0x1160, 0x17B4, 0x180E, 0x200B, 0x200C, 0x200D,
        0x200E, 0x202E, 0x2028, 0x2060, 0x20DD, 0x2800, 0x3000, 0x3164,
        0x2019, 0x2014, 0xFE0F, 0xFEFF, 0xFFA0, 0xFFFD, 0xE0061, 0xE0100)]
    return {"U+%04X" % ord(ch): "f%sür b%süro" % (ch, ch) for ch in signs}


def _set(column):
    return ("UPDATE memory SET %s=? WHERE id=?" % column)


def _evidence(text, mid):
    return [["INSERT INTO evidence (id, session_id, lane, moment, kind, ts, "
             "hash, excerpt, ref_path, ref_offset) VALUES (?, 's', 'claude', "
             "'user_prompt', 'tool_call', '2026-09-29T00:00:00Z', 'aa', ?, "
             "'x.py', 1)", [EVIDENCE, text]],
            ["INSERT INTO memory_evidence (memory_id, evidence_id) "
             "VALUES (?, ?)", [mid, EVIDENCE]]]


def _entity(name, mid):
    return [["INSERT INTO entity (id, kind, canonical_name, created_at, "
             "updated_at) VALUES ('aaaaaaaa', 'other', ?, 'x', 'x')", [name]],
            ["INSERT INTO memory_entity (memory_id, entity_id) "
             "VALUES (?, 'aaaaaaaa')", [mid]]]


def _head(text, mid):
    return [["INSERT INTO belief_head (id, namespace, topic_identity, "
             "content, head_state, head_source_id, support_count, "
             "refresh_watermark, generator_revision) VALUES ('bbbbbbbb', "
             "'project:x', 't', ?, 'active', ?, 1, 'w', 'g')", [text, mid]],
            ["INSERT INTO belief_head_source (head_id, source_id, role, "
             "source_ingestion_ts, source_checksum) "
             "VALUES ('bbbbbbbb', ?, 'support', 'x', 'x')", [mid]]]


def _placements(mid):
    """name -> (rest) -> the statements that store the word and the rest."""
    word = [_set("content"), [WORD + " hier", mid]]
    return {
        "same cell": lambda rest: [
            [_set("content"), [WORD + " " + rest, mid]]],
        "tags": lambda rest: [word, [_set("tags"), [rest, mid]]],
        "source": lambda rest: [word, [_set("source_ref"), [rest, mid]]],
        "other column": lambda rest: [
            word, [_set("supersede_reason"), [rest, mid]]],
        "evidence": lambda rest: [word, *_evidence(rest, mid)],
        "word in evidence": lambda rest: [
            [_set("content"), [rest, mid]], *_evidence(WORD, mid)],
        "entity": lambda rest: [word, *_entity(rest, mid)],
        "belief head": lambda rest: [word, *_head(rest, mid)],
        "word in entity, rest in evidence": lambda rest: [
            *_entity(WORD, mid), *_evidence(rest, mid)],
        "belief head evidence": lambda rest: [
            word, *_head("x", mid), *_evidence(rest, mid)[:1],
            ["INSERT INTO belief_head_evidence (head_id, source_id, "
             "evidence_id) VALUES ('bbbbbbbb', ?, ?)", [mid, EVIDENCE]]],
        "word in meta": lambda rest: [
            [_set("content"), [rest, mid]],
            ["INSERT INTO meta VALUES ('x', ?)", [WORD]]],
        "word in namespace": lambda rest: [
            [_set("namespace"), ["project:" + WORD, mid]],
            [_set("content"), [rest, mid]]],
    }


def _excused(cases):
    """name -> what purge reports, for the cases that it would let pass."""
    with purge_store() as box:
        mid = box.add("an unrelated note")
        box.sql("PRAGMA wal_checkpoint(TRUNCATE)")
        document = [
            (name, text, statements(mid)) for name, text, statements in cases]
        excused = {}
        for start in range(0, len(document), 100):
            (box.root / "cases.json").write_text(
                json.dumps(document[start:start + 100]), encoding="utf-8")
            result = box._child(["-c", CHILD, str(SCRIPTS), str(box.root)])
            assert result.returncode == 0, result.stderr[-2000:]
            excused.update(json.loads(result.stdout))
        return excused


def _case(place, rest):
    return lambda mid: _placements(mid)[place](rest)


def test_a_word_in_every_column_is_refused():
    """A schema word: without its cell it would be excused."""
    with purge_store() as box:
        box.add("an unrelated note")
        box.sql("PRAGMA wal_checkpoint(TRUNCATE)")
        result = box._child(["-c", EVERY_COLUMN, str(SCRIPTS), str(box.root)])
        assert result.returncode == 0, result.stderr[-2000:]
    refused, excused, skipped = json.loads(result.stdout)
    assert not excused, excused
    assert len(refused) > 150, len(refused)
    for name in ("memory.content", "memory.supersede_reason", "meta.key",
                 "belief_head.content", "evidence.excerpt", "purged_id.id"):
        assert name in refused, name
    # Such a column can hold only a number.
    assert all("datatype mismatch" in name for name in skipped), skipped


def test_the_word_beside_every_form_of_the_rest_is_refused():
    rests = {**_encodings(), **{
        "plain": 'im haus (alt): "ja", 3-mal; gut!\nEnde \u2013 e.g. now.',
        "name": "project:github.com/x_y/a-b.py",
        "other script": "дом 家 בית",
        "letters": "fuer buero", "other order": "büro für", "nothing": ""}}
    cases = [("%s / %s" % (place, name), TEXT, _case(place, rest))
             for name, rest in rests.items() for place in _placements("")
             if " cut at " not in name or place == "evidence"]
    assert len(cases) > 500, len(cases)
    wrong = _excused(cases)
    assert not wrong, (len(wrong), sorted(wrong))


def test_the_word_beside_every_sign_is_refused():
    cases = [(name, TEXT, _case("same cell", rest))
             for name, rest in _signs_in_a_word().items()]
    assert len(cases) > 100, len(cases)
    wrong = _excused(cases)
    assert not wrong, (len(wrong), sorted(wrong))


def _cases_with(word):
    """Texts and cells with this word, in every place."""
    texts = ("%s", "- %s", "%s.", '"%s"', "# %s:", "_%s_", "%s now",
             "The zebraquux %s checklist")
    cells = ("%s", "x=<b>%s</b>;", '{"x":"%ss"} %%C3', '{"%s":0.9}', "re%ss",
             "a_%s_b", "(%s)", "x=%s\u0303;")
    pairs = [(text % word, cell % word) for text in texts for cell in cells]
    pairs += [(text % word, "RE" + word.upper()) for text in texts]
    return [(json.dumps([place, text, cell]), text,
             lambda mid, place=place, cell=cell: [
                 [sql, [value.replace(WORD, cell)
                        if isinstance(value, str) else value
                        for value in values]]
                 for sql, values in _placements(mid)[place]("rest")])
            for text, cell in pairs for place in _placements("")]


def test_a_part_of_a_schema_word_in_any_cell_is_refused():
    """Also when the purged text is only this word, with any punctuation."""
    wrong, whole = [], 0
    for name, reported in _excused(_cases_with("ingestion")).items():
        # The old exception: a kept row holds a whole word of a longer text.
        # Purge must then report the place.
        _, text, cell = json.loads(name)
        if (cell == "ingestion" and text.endswith((" now", " checklist"))
                and set(reported) - {"schema text"}):
            whole += 1
        else:
            wrong.append((name, reported))
    assert not wrong, (len(wrong), sorted(wrong))
    assert whole, "the exception is not tested"


def test_a_whole_schema_word_in_any_cell_is_reported():
    """It never stops the purge of a longer text, and is never silent."""
    cases = _cases_with("namespace")
    passed = _excused(cases)
    silent = [name for name, reported in passed.items()
              if not set(reported) - {"schema text"}]
    assert not silent, (len(silent), sorted(silent))
    refused = [name for name, text, _ in cases
               if name not in passed and text.endswith((" now", " checklist"))]
    assert not refused, (len(refused), sorted(refused))


def test_a_word_that_is_left_out_is_never_silent():
    """A kept row holds the word whole, so it is no residue. Purge names the
    place for every form of the word, also if the cell is only a time."""
    words = ["hunter2!", "p@ss-w0!", "a+b=c/d?", "!$%&/()=", "12345678",
             "2026-01-05", "2026-01-05T00:00:00Z", "a_b_c_d_", "Straße-7",
             "İstanbul", "ΑΣΑΣΑΣΑΣ", "\u212aelvin-1", "über-7!!",
             "u\u0308ber-7!!", "f\u200bg\u200bh\u200bi\u200b", "小猫咪小猫咪小猫",
             *("ab%scd%sef" % (ch, ch) for ch in "!\"#$%&'()*+,-./:;<=>?@[\\]^`{|}~")]
    holders = {
        "content": lambda cell, mid: [[_set("content"), [cell, mid]]],
        "evidence": _evidence, "entity": _entity, "belief head": _head}
    cases = [(json.dumps([place, text % word, cell % word]), text % word,
              lambda mid, make=make, cell=cell % word: make(cell, mid))
             for word in words for place, make in holders.items()
             for text in ("the login is %s", "x %s now")
             for cell in ("%s", "use %s now")]
    passed = _excused(cases)
    assert set(passed) == {name for name, _, _ in cases}, (
        sorted({name for name, _, _ in cases} - set(passed)))
    silent = [name for name, reported in passed.items()
              if not set(reported) - {"schema text"}]
    assert not silent, (len(silent), sorted(silent))


def test_only_a_part_of_a_schema_word_is_excused():
    """Without this the tests above would also pass if nothing is excused."""
    forms = ("The zebraquux %s checklist", "%s", "- %s")
    cases = [(form % word, form % word, lambda mid: [])
             for word in ("ingestion", "namespace") for form in forms]
    assert _excused(cases) == {
        form % word: ["schema text"]
        for word in ("ingestion", "namespace") for form in forms}
    # The key last_successful_index is schema text; its value is not.
    key = "INSERT OR REPLACE INTO meta VALUES ('last_successful_index', ?)"
    found = _excused([
        (value, "one successful run", lambda mid, value=value: [[key, [value]]])
        for value in ("1", "unsuccessful")])
    assert found == {"1": ["schema text"]}, found


if __name__ == "__main__":
    sys.exit(run_checks(globals()))
