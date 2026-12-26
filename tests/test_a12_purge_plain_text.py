"""Issue #711: purge excuses a word only when all text beside it is plain.

    python tests/test_a12_purge_plain_text.py

The kept word "kennworter" contains the purged word "kennwort". Before the
change every store below was refused because of it. It may be excused only when
purge can read the rest of the row. The cases are generated: the rest of the
purged text is written in many encodings and markup forms, some of them cut
off, and with one sign inside each word. A new escape form needs no new rule.
"""
from __future__ import annotations

import base64
from email.header import Header
import html.entities
import json
import quopri
import sys
import unicodedata
from urllib.parse import quote, quote_plus

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import SCRIPTS, purge_store, run_checks

TEXT = "kennwort für büro"
REST = "für büro"
WORD = "kennworter"
EVIDENCE = "00000000-0000-4000-8000-00000000e11e"
# Alone in a cell these look like the ids and hashes that every row has.
LIKE_AN_ID = {"hex", "base64 without end"}
INSIDE_A_WORD = set(".-'’–—")

CHILD = """
import json, shutil, sqlite3, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from storelib import purge
root = Path(sys.argv[2])
excused = []
for name, text, statements in json.loads(
        (root / "cases.json").read_text(encoding="utf-8")):
    copy = root / "case.sqlite"
    shutil.copy(root / "store.sqlite", copy)
    conn = sqlite3.connect(copy)
    for sql, values in statements:
        conn.execute(sql, values)
    conn.commit()
    conn.close()
    needles = sorted({text} | {w for w in text.split() if len(w) >= 8})
    residue, _, _ = purge.compact_and_verify(
        copy, needles, purge._excusable(needles, {text}))
    if not residue:
        excused.append(name)
print(json.dumps(excused))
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
    # The same forms, cut off after each sign that is not plain.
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
        0xFE0F, 0xFEFF, 0xFFA0, 0xFFFD, 0xE0061, 0xE0100)]
    forms = {"U+%04X" % ord(ch): "f%sür b%süro" % (ch, ch) for ch in signs
             if ch not in INSIDE_A_WORD and ch not in " \n\t"}
    # One of these can be in a word (e.g. a hyphen), but not two.
    for ch in INSIDE_A_WORD:
        forms["U+%04X twice" % ord(ch)] = "f%sür b%süro" % (ch * 2, ch * 2)
    return forms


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
        "word in namespace": lambda rest: [
            [_set("namespace"), ["project:" + WORD, mid]],
            [_set("content"), [rest, mid]]],
    }


def _excused(cases):
    """The names of the cases that purge would let pass."""
    with purge_store() as box:
        mid = box.add("an unrelated note")
        box.sql("PRAGMA wal_checkpoint(TRUNCATE)")
        document = [
            (name, text, statements(mid)) for name, text, statements in cases]
        excused = set()
        for start in range(0, len(document), 100):
            (box.root / "cases.json").write_text(
                json.dumps(document[start:start + 100]), encoding="utf-8")
            result = box._child(["-c", CHILD, str(SCRIPTS), str(box.root)])
            assert result.returncode == 0, result.stderr[-2000:]
            excused.update(json.loads(result.stdout))
        return excused


def _case(place, rest):
    return lambda mid: _placements(mid)[place](rest)


def test_every_encoding_in_every_place_is_refused():
    cases = [("%s / %s" % (place, name), TEXT, _case(place, rest))
             for name, rest in _encodings().items() for place in _placements("")
             if place == "same cell" or name not in LIKE_AN_ID and (
                 " cut at " not in name or place == "evidence")]
    assert len(cases) > 500, len(cases)
    wrong = _excused(cases)
    assert not wrong, sorted(wrong)


def test_every_sign_inside_a_word_is_refused():
    cases = [(name, TEXT, _case("same cell", rest))
             for name, rest in _signs_in_a_word().items()]
    assert len(cases) > 100, len(cases)
    wrong = _excused(cases)
    assert not wrong, sorted(wrong)


def test_purged_text_that_is_not_plain_is_refused():
    """Its own words are then not known, so a kept row cannot be compared."""
    cases = [(name, "kennwort " + rest, _case("same cell", "im haus"))
             for name, rest in _encodings().items()
             if rest.split() and not rest.isalpha()]
    wrong = _excused(cases)
    assert not wrong, sorted(wrong)


def test_plain_text_is_still_excused():
    """Without this the tests above would also pass if nothing is excused."""
    rests = {
        "prose": 'im haus (alt): "ja", 3-mal; gut!\nEnde \u2013 e.g. now.',
        "name": "project:github.com/x_y/a-b.py",
        "letters": unicodedata.normalize("NFD", "schöne Häuser"),
        "other script": "дом 家 בית",
    }
    cases = [("%s / %s" % (place, name), TEXT, _case(place, rest))
             for name, rest in rests.items() for place in _placements("")
             if (place, name) != ("same cell", "name")]
    cases.append(("vector", TEXT, lambda mid: [
        [_set("content"), [WORD, mid]],
        ["UPDATE memory SET embedding=x'00ff25' WHERE id=?", [mid]]]))
    # Another memory does not count.
    cases.append(("unrelated row", TEXT, lambda mid: [
        [_set("content"), [WORD, mid]],
        ["INSERT INTO meta VALUES ('x', '{\"a\": 1}')", []]]))
    refused = {name for name, _, _ in cases} - _excused(cases)
    assert not refused, sorted(refused)


if __name__ == "__main__":
    sys.exit(run_checks(globals()))
