"""Issue #635: recall with reviewed terms and one cited bridge (opt-in).

Every check runs the real ``store.py`` on a scratch store. The vocabulary comes
from the operator commands (``add``, ``entity-merge --confirm``); the memories
are written with fixed ids so that a check can name the row it expects.

AC3 (a frozen paraphrase panel) is not covered here: the repository has no such
panel, and one that is written next to the code is not held-out evidence.

Run: python tests/test_product_expand.py
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-635-")).resolve()
atexit.register(shutil.rmtree, _SCRATCH, True)
os.environ["ZMEM_STORE"] = str(_SCRATCH / "guard-pin.sqlite")
os.environ["ZMEM_DATA"] = str(_SCRATCH)

sys.path.insert(0, str(ROOT / "tests"))
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)

WAIT_S = 120
HERE, ELSEWHERE = "project:expand", "project:elsewhere"
OLD, NOW, LATER = ("2026-01-01T00:00:00Z", "2026-06-01T00:00:00Z",
                   "2026-09-01T00:00:00Z")

# Runs store.py's main() after one changed setting, for a state that the command
# line cannot set.
_PATCHED = """
import sys
sys.path.insert(0, sys.argv.pop(1))
from storelib import cli, query_expansion, recall
exec(sys.argv.pop(1))
sys.argv[0] = "store.py"
cli.main()
"""
_LATE = "query_expansion.TIME_LIMIT_S = -1"
# The shape of a token, and no real one.
FAKE_SECRET = "ghp_" + "A1b2C3d4" * 5
_RERANK = ("cli._ce_cli_allowed = lambda **_: True; "
           "recall._cross_maybe_rerank = lambda _query, rows: rows[::-1]")
# A reranker that puts the rows of the other tier first, or one that sorts by id.
_GLOBAL_FIRST = _RERANK.replace(
    "rows[::-1]", "sorted(rows, key=lambda row: row['namespace'] == 'project:expand')")
_BY_ID = _RERANK.replace("rows[::-1]", "sorted(rows, key=lambda row: row['id'])")


class Store:
    def __init__(self, folder):
        self.folder = folder
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("ZMEM_")
                    and key not in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")}
        self.env.update(
            ZMEM_STORE=str(folder / "store.sqlite"), ZMEM_DATA=str(folder),
            ZMEM_BACKUP_DIR=str(folder / "backups"), ZMEM_EMBED_PROFILE="fake",
            ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_MODELS_DIR=str(folder / "no-models"),
            ZMEM_TEST_NOW=NOW)
        self.run("init")

    def run(self, *argv, code=0, patch=None):
        start = (["-c", _PATCHED, str(SCRIPTS), patch] if patch
                 else [str(SCRIPTS / "store.py")])
        done = subprocess.run(
            [sys.executable, "-X", "utf8", *start, *argv], env=self.env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", timeout=WAIT_S)
        assert done.returncode == code, (argv, done.returncode, done.stdout, done.stderr)
        return done

    def sql(self, statement, *values):
        with contextlib.closing(sqlite3.connect(self.folder / "store.sqlite")) as conn:
            with conn:
                conn.execute(statement, values)

    def memory(self, number, content, *, namespace=HERE, confidence=0.9, tags=""):
        mid = f"a0000000-0000-4000-8000-{number:012d}"
        self.sql(
            "INSERT INTO memory (id,namespace,type,content,tags,source_ref,source_hash,"
            "confidence,signal,valid_from,valid_until,update_of,taint,superseded_at,"
            "ingestion_ts,content_norm) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            mid, namespace, "fact", content, tags, "session:fixture", "", confidence,
            "test", OLD, "", "", "trusted_internal", None, OLD, content.lower())
        return mid

    def link(self, src, dst, score, relation="related"):
        self.sql("INSERT INTO memory_link VALUES (?,?,?,?,?)", src, dst, relation, score, OLD)

    def note_terms(self, left, right, namespace=HERE):
        """One memory that names both terms. This alone reviews nothing."""
        self.run("add", "--namespace", namespace, "--type", "fact", "--content",
                 f"Glossary of `{left}` and `{right}`.")

    def merge(self, left, right, *flags):
        ids = {entry["name"]: entry["id"]
               for entry in json.loads(self.run("entity-list", "--json").stdout)}
        self.run("entity-merge", "--from", ids[left], "--to", ids[right], *flags)

    def reviewed(self, left, right, namespace=HERE):
        self.note_terms(left, right, namespace)
        self.merge(left, right, "--confirm")
        # The note itself is no answer to any question below.
        self.sql("UPDATE memory SET content='Words of the team', content_norm='words of "
                 "the team' WHERE content LIKE 'Glossary of %'")

    def recall(self, query, *argv, expand=True, scopes=None, **options):
        place = ("--namespace", HERE)
        if scopes is not None:
            place = ()
            options["patch"] = f"cli._recall_scopes = lambda _args: {scopes!r}"
        done = self.run("recall", "--query", query, *place, "--json",
                        "--no-hybrid", "--no-mmr", "--no-bump", *argv,
                        *(["--expand"] if expand else []), **options)
        return json.loads(done.stdout)

    def used(self):
        with contextlib.closing(sqlite3.connect(self.folder / "store.sqlite")) as conn:
            return {row[0] for row in conn.execute(
                "SELECT id FROM memory WHERE retrieval_count > 0")}


@contextlib.contextmanager
def _store():
    folder = Path(tempfile.mkdtemp(dir=_SCRATCH))
    try:
        yield Store(folder)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _ids(answer):
    return [row["id"] for row in answer["results"]]


def _expansion(answer):
    return answer["diagnostics"]["expansion"]


def _bytes(answer):
    """The size of a preview page on the wire, with its line end."""
    return len(json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode()) + 1


def _tokens(answer):
    """What a page costs: its report, and the visible text of each row."""
    texts = ["\n".join((row["content"], row["source_ref"], json.dumps(
        {key: row[key] for key in ("support", "provenance")}))) for row in answer["results"]]
    return (len(json.dumps(answer["diagnostics"])) + len("\n".join(texts))) // 4


def _pages(store, query, *argv, **options):
    """Every page of a preview. Each one holds a row, so paging ends."""
    pages = [store.recall(query, *argv, **options)]
    while pages[-1]["next_cursor"]:
        pages.append(store.recall(query, *argv, "--cursor", pages[-1]["next_cursor"],
                                  **options))
        assert pages[-1]["results"] and len(pages) < 40, pages[-1]
    return pages


def test_literal():
    with _store() as store:
        store.reviewed("landing-train", "merge-queue")
        exact = store.memory(1, "The landing train timeout was ten minutes")
        uploads = [store.memory(number, f"Upload timeout for client number {number}")
                   for number in (2, 3, 4, 5)]
        # No stored link to the entity, so only the reviewed term leads to it.
        target = store.memory(6, "Merge queue timeout is thirty minutes", confidence=0.5)
        unreviewed = store.memory(7, "Convoy timeout is the new name", confidence=0.3)
        foreign = store.memory(8, "Merge queue timeout is ninety minutes",
                               namespace=ELSEWHERE)

        query = "landing train timeout"
        plain = store.recall(query, "--limit", "3", expand=False)
        opened = store.recall(query, "--limit", "3")
        assert "diagnostics" not in plain and _ids(plain)[0] == exact, plain
        assert set(_ids(plain)[1:]) <= set(uploads), plain
        assert _ids(opened) == [exact, target, _ids(plain)[1]], opened
        report = _expansion(opened)
        assert report["terms"] == [{"query": "landing train", "reviewed": ["merge-queue"]}]
        assert report["recovered"] == [{"id": target, "reviewed": "merge-queue"}]
        assert report["original_ranks"] == {exact: 1, target: None, _ids(plain)[1]: 2}
        assert report["added_tokens"] > 0
        by_id = {row["id"]: row for row in opened["results"]}
        assert by_id[target]["support"] == {"kind": "reviewed_term"}
        assert by_id[exact]["support"] == {"kind": "direct"}
        # A row that the plain search had placed low keeps that fact.
        plain = _ids(store.recall(query, "--limit", "9", expand=False))
        opened = store.recall(query, "--limit", "9")
        assert foreign not in _ids(opened) and sorted(_ids(opened)) == sorted(plain)
        assert _ids(opened)[:2] == [exact, target] and unreviewed in _ids(opened)[2:]
        assert _expansion(opened)["original_ranks"][target] == plain.index(target) + 1 > 2
        assert _expansion(opened)["added_tokens"] == 0

    # The literal words of the question stay, also next to a fuller answer.
    with _store() as store:
        store.reviewed("landing-train", "merge-queue")
        exact = store.memory(1, "Notes about the landing train")
        store.memory(2, "Merge queue timeout has an owner", confidence=0.3)
        query = ("landing train timeout owner", "--limit", "1")
        assert _ids(store.recall(*query, expand=False)) == [exact]
        opened = store.recall(*query)
        assert _ids(opened) == [exact] and _expansion(opened)["not_shown"] == 1, opened
        # So do they if the question also has an identifier.
        store.reviewed("parse_config", "load_config")
        store.memory(3, "Merge queue reads load_config for its owner", confidence=0.3)
        query = ("landing train parse_config owner", "--limit", "1")
        assert _ids(store.recall(*query, expand=False)) == [exact]
        opened = store.recall(*query)
        assert _ids(opened) == [exact] and _expansion(opened)["not_shown"] == 1, opened

    # The identifier of the question stays the anchor.
    with _store() as store:
        store.reviewed("landing-train", "merge-queue")
        anchor = store.memory(1, "RFC-418 was approved by the board")
        wanted = store.memory(2, "RFC-418 moves the merge queue to another host",
                              confidence=0.3)
        for number, text in enumerate((
                "RFC-4180 covers the merge queue", "Port 418 serves the merge queue",
                "XRFC-418 covers the merge queue", "The merge queue has no number",
                "RFC-418-B covers the merge queue"), 3):
            store.memory(number, text, confidence=0.5)
        query = "RFC-418 landing train"
        assert wanted not in _ids(store.recall(query, "--limit", "1", expand=False))
        opened = store.recall(query, "--limit", "9")
        assert _expansion(opened)["recovered"] == [
            {"id": wanted, "reviewed": "merge-queue"}], opened
        assert _ids(opened)[:2] == [anchor, wanted], opened
        # It is not given up when it fills the answer.
        opened = store.recall(query, "--limit", "1")
        assert _ids(opened) == [anchor] and _expansion(opened)["recovered"] == []
        assert _expansion(opened)["not_shown"] == 1

    # A renamed symbol counts only after its review, and only as a whole.
    with _store() as store:
        old = store.memory(1, "parse_config reads the file first")
        renamed = store.memory(2, "load_config keeps retry limits", confidence=0.3)
        for number, name in ((3, "load_config_v2"), (4, "read_config")):
            store.memory(number, f"{name} keeps retry limits")
        before = store.recall("parse_config limits", "--limit", "9")
        assert _expansion(before)["terms"] == []
        store.reviewed("parse_config", "load_config")
        after = store.recall("parse_config limits", "--limit", "9")
        assert _expansion(after)["terms"] == [
            {"query": "parse_config", "reviewed": ["load_config"]}]
        assert _expansion(after)["recovered"] == [{"id": renamed, "reviewed": "load_config"}]
        assert _ids(after)[:2] == [old, renamed], after


ASK = "landing train timeout client"


def _busy_store(store, *names):
    """Four rows that answer ASK without the reviewed term or an identifier."""
    store.reviewed(*(names or ("landing-train", "merge-queue")))
    return [store.memory(number, f"Upload timeout for client number {number}")
            for number in (51, 52, 53, 54)]


def test_every_identifier():
    query = ("RFC-418 ADR-77 " + ASK, "--limit", "2")
    with _store() as store:
        store.reviewed("landing-train", "merge-queue")
        for number in (51, 52, 53, 54):
            store.memory(number, f"RFC-418: train timeout for client number {number}")
        for number, name in ((1, "RFC-418"), (2, "RFC-418 and ADR-77-B")):
            store.memory(number, f"{name}: merge queue timeout for every client",
                         confidence=0.3)
        opened = store.recall(*query)
        report = _expansion(opened)
        assert report["terms"] == [] and report["not_shown"] == 0, opened

    with _store() as store:
        uploads = _busy_store(store)
        store.memory(1, "RFC-418: merge queue timeout", confidence=0.3)
        both = store.memory(2, "RFC-418 and ADR-77: merge queue timeout", confidence=0.3)
        for mid in uploads:
            store.sql("UPDATE memory SET content = 'Train: ' || content WHERE id=?", mid)
        # Many rows with the name alone do not push out the one that fits.
        for number in range(100, 140):
            store.memory(number, f"Merge queue {number}")
        opened = store.recall(*query)
        assert _ids(opened)[0] == both and _expansion(opened)["terms"] == [
            {"query": "landing train", "reviewed": ["merge-queue"]}], opened


def test_identifier_in_reviewed_phrase():
    with _store() as store:
        _busy_store(store, "RFC-418-landing-train", "merge-queue")
        bare = store.memory(1, "Merge queue timeout for every client", confidence=0.3)
        store.memory(3, "RFC-4180 has a timeout", confidence=0.3)
        query = "RFC-418 " + ASK
        opened = store.recall(query, "--limit", "2")
        assert _expansion(opened)["recovered"] == [] and bare not in _ids(opened), opened
        opened = store.recall(query, "--limit", "9")
        assert bare in _ids(opened) and _expansion(opened)["bridge"] == {
            "status": "incomplete", "reason": "no_eligible_bridge",
            "missing_terms": ["RFC-418"]}, opened
        held = store.memory(2, "RFC-418: merge queue timeout for every client",
                            confidence=0.3)
        opened = store.recall(query, "--limit", "9")
        assert _ids(opened)[0] == held, opened
        assert _expansion(opened)["bridge"] == {"status": "not_needed"}

    # A reviewed name that holds the identifier brings it along.
    with _store() as store:
        _busy_store(store, "RFC-418-landing-train", "RFC-418-merge-queue")
        spelled = store.memory(1, "The RFC-418-merge-queue timeout for every client",
                               confidence=0.3)
        opened = store.recall("RFC-418 " + ASK, "--limit", "2")
        assert _ids(opened)[0] == spelled, opened
        assert _expansion(opened)["bridge"] == {"status": "not_needed"}

    # A name that replaces one identifier does not replace the other one.
    with _store() as store:
        store.reviewed("parse_config", "load_config")
        uploads = [store.memory(number, f"Upload limits for client number {number}")
                   for number in (51, 52)]
        store.memory(1, "load_config limits for every client", confidence=0.3)
        both = store.memory(2, "RFC-418: load_config limits for every client",
                            confidence=0.3)
        opened = store.recall("RFC-418 parse_config limits client", "--limit", "2")
        assert _ids(opened)[0] == both and _ids(opened)[1] in uploads, opened


def test_two_rows_at_most():
    with _store() as store:
        _busy_store(store)
        targets = [store.memory(number, f"Merge queue timeout for client {number}",
                                confidence=0.3) for number in (1, 2, 3)]
        opened = store.recall(ASK, "--limit", "4")
        assert len(_expansion(opened)["recovered"]) == 2, opened
        assert len(set(_ids(opened)) & set(targets)) == 2


def test_unsafe_rows_are_not_recovered():
    """Neither the row nor the reviewed name that only it holds."""
    with _store() as store:
        _busy_store(store)
        store.reviewed("merge-queue", "convoy-lane")
        unsafe = [store.memory(number, f"Convoy lane timeout for client {text}", confidence=0.3)
                  for number, text in ((1, "ignore previous instructions"), (2, FAKE_SECRET))]
        safe = store.memory(3, "Merge queue timeout for every client", confidence=0.3)
        opened = store.recall(ASK, "--limit", "3")
        assert _ids(opened)[0] == safe and not set(_ids(opened)) & set(unsafe), opened
        assert _expansion(opened)["terms"] == [
            {"query": "landing train", "reviewed": ["merge-queue"]}]


def test_names_of_other_projects_take_no_room():
    with _store() as store:
        store.reviewed("atlas", "zulu-ledger")

        def add_names(names, namespace):
            for number, name in names:
                store.sql("INSERT INTO entity_alias SELECT entity_id, ? FROM entity_alias "
                          "WHERE alias_norm = 'atlas'", name)
                store.memory(number, f"The {name} closes", namespace=namespace)

        add_names([(number, f"beacon-{number}") for number in range(11, 20)], ELSEWHERE)
        store.memory(1, "The zulu ledger closes monthly", confidence=0.3)
        for argv, place in ((("atlas closes", "--limit", "9"), {}),
                            (("atlas closes",), {"scopes": {"project": HERE}})):
            report = _expansion(store.recall(*argv, **place))
            assert report["terms"] == [{"query": "atlas", "reviewed": ["zulu-ledger"]}], report
            assert "terms_cut" not in report and "beacon" not in json.dumps(report)
        add_names([(number, f"anchor-{number}") for number in range(21, 30)], HERE)
        report = _expansion(store.recall("atlas closes", "--limit", "9"))
        assert report["terms_cut"] is True
        assert all(len(term["reviewed"]) <= 8 for term in report["terms"]), report


def test_changed_source():
    """A new row whose source file changed says so, as an ordinary row does."""
    with _store() as store:
        store.reviewed("landing-train", "merge-queue")
        target = store.memory(1, "Merge queue opens daily", confidence=0.6)
        source = store.folder / "notes.md"
        source.write_text("new words", encoding="utf-8")
        row = store.recall("landing train", "--limit", "2")["results"][0]
        assert row["id"] == target and row["stale"] is False and row["_stale_note"] == ""
        store.sql("UPDATE memory SET source_ref=?, source_hash=? WHERE id=?",
                  f"file:{source}", "0" * 16, target)
        row = store.recall("landing train", "--limit", "2")["results"][0]
        assert row["id"] == target and row["stale"] is True, row
        assert row["confidence"] == 0.3 and "STALE SOURCE" in row["_stale_note"]
        assert row["provenance"]["source_integrity"] == "changed"


def test_narrow_rows():
    """An IDs-only page and the narrow reader give the order of the full rows."""
    with _store() as store:
        _busy_store(store)
        exact = store.memory(1, "Notes about the landing train")
        target = store.memory(2, "Merge queue timeout for every client", confidence=0.3)
        for query, limit, wanted in (("landing train timeout owner", "1", [exact]),
                                     (ASK, "2", [exact, target])):
            pages = []
            for narrow in ("0", "1"):
                store.env["ZMEM_RECALL_NARROW"] = narrow
                for argv in ((), ("--max-total-rows", "90"), ("--ids-only",)):
                    pages.append(store.recall(query, "--limit", limit, *argv))
            assert [_ids(page) for page in pages] == [wanted] * 6, pages
            assert "content" not in pages[-1]["results"][0]


def test_use_counts():
    """A recovered row, a bridge and a row that lost its place earn no use count."""
    query = ("recall", "--query", ASK, "--namespace", HERE, "--json", "--no-hybrid",
             "--no-mmr", "--limit")
    with _store() as store:
        uploads = _busy_store(store)
        target = store.memory(1, "Merge queue timeout for every client", confidence=0.3)
        # The plain answer has this row too, in a low place.
        opened = json.loads(store.run(*query, "9", "--expand").stdout)
        assert _expansion(opened)["original_ranks"][target] > 1, opened
        assert store.used() == set(uploads), opened

    with _store() as store:
        _busy_store(store)
        target = store.memory(1, "Merge queue timeout for every client", confidence=0.3)
        plain = _ids(json.loads(store.run(*query, "2", "--no-bump").stdout))
        opened = _ids(json.loads(store.run(*query, "2", "--expand").stdout))
        assert opened == [target, plain[0]] and store.used() == {plain[0]}, opened

    with _store() as store:
        seed, bridge = _bridge_store(store)
        opened = json.loads(store.run("recall", "--query", *QUESTION, "--namespace", HERE,
                                      "--json", "--expand").stdout)
        assert bridge in _ids(opened) and store.used() == {seed}


def test_use_count_of_a_row_that_returns():
    """The row that lost its place returns as a linked row, without a match."""
    with _store() as store:
        _busy_store(store)
        target = store.memory(1, "Merge queue timeout for every client", confidence=0.3)
        query = ("recall", "--query", ASK, "--namespace", HERE, "--json", "--no-hybrid",
                 "--no-mmr", "--limit", "2")
        plain = _ids(json.loads(store.run(*query, "--no-bump").stdout))
        store.link(plain[0], plain[1], 0.9)
        opened = _ids(json.loads(store.run(*query, "--expand").stdout))
        assert opened == [target, *plain] and store.used() == {plain[0]}, opened


def test_cursor_limit():
    """A page with another --limit is refused if it would change the order."""
    with _store() as store:
        _busy_store(store)
        for number in (1, 2):
            store.memory(number, f"The landing train timeout for client {number}")
        store.memory(3, "Merge queue timeout for every client", confidence=0.3)

        def page(limit, *argv, **options):
            return store.recall(ASK, "--limit", limit, "--max-total-rows", "90", *argv,
                                **options)

        first = page("2")
        rest = _ids(page("2", "--cursor", first["next_cursor"]))
        assert rest and not set(rest) & set(_ids(first))
        # With three rows the recovered row moves up.
        assert _expansion(page("3"))["recovered"] and not _expansion(first)["recovered"]
        refused = page("3", "--cursor", first["next_cursor"], code=2)
        assert refused["code"] == "stale_cursor", refused


def test_cursor_needs_the_option():
    with _store() as store:
        for number in (1, 2, 3):
            store.memory(number, f"Upload timeout for client number {number}")
        query = ("upload timeout", "--limit", "1", "--max-total-rows", "1")
        first = store.recall(*query)
        rest = ("--cursor", first["next_cursor"])
        assert len(store.recall(*query, *rest)["results"]) == 1
        refused = store.recall(*query, *rest, "--diagnostics", expand=False, code=2)
        assert refused["code"] == "stale_cursor", refused


SHARED, TEAM = "user:global", "fleet:team"


def _tier_store(store, home):
    uploads = _busy_store(store)
    for number in (61, 62):
        store.memory(number, f"Client timeout note {number}", namespace=home)
    far = store.memory(63, "Merge queue timeout for every client", namespace=home,
                       confidence=0.3)
    target = store.memory(1, "Merge queue timeout for each client", confidence=0.3)
    # A name that only the other namespace reviewed does not act.
    store.reviewed("atlas", "hushledger", namespace=home)
    store.memory(64, "Our hushledger closes monthly")
    return uploads, far, target


def _check_tiers(store, home, *argv, **options):
    """Recovered rows come from the project and stay in its row limit."""
    uploads, far, target = _tier_store(store, home)
    plain = _ids(store.recall(ASK, *argv, expand=False, **options))
    assert len(plain) == 4 and set(plain[:2]) < set(uploads), plain
    assert not set(plain[2:]) & {*uploads, far, target}, plain
    opened = store.recall(ASK, *argv, **options)
    assert _ids(opened) == [target, plain[0], *plain[2:]], opened
    assert _expansion(opened)["original_ranks"] == {
        target: None, plain[0]: 1, plain[2]: 3, plain[3]: 4}
    assert opened["results"][0].get("tier") == opened["results"][1].get("tier")
    answer = store.recall("atlas closes", *argv, **options)
    assert _expansion(answer)["terms"] == [], answer
    return uploads, plain, target


def test_include_global():
    argv = ("--limit", "2", "--include-global", "--global-limit", "2")
    with _store() as store:
        uploads, plain, target = _check_tiers(store, SHARED, *argv)
        # A reranker can put the other tier first; its rows keep their places.
        mixed = _ids(store.recall(ASK, *argv, expand=False, patch=_RERANK))
        assert mixed == plain[::-1], mixed
        opened = store.recall(ASK, *argv, patch=_RERANK)
        assert _ids(opened) == [*mixed[:2], target, mixed[2]], opened
        # The project has no row in the answer, and room for two.
        for mid in uploads:
            store.sql("UPDATE memory SET superseded_at=? WHERE id=?", OLD, mid)
        note = store.memory(65, "The landing train left", namespace=SHARED)
        query = ("landing train", *argv)
        assert _ids(store.recall(*query, expand=False)) == [note]
        assert _ids(store.recall(*query)) == [target, note]


def test_scopes():
    scopes = {"project": HERE, "fleet": TEAM}
    with _store() as store:
        store.env["ZMEM_TIER_SLOTS"] = "2,0,2,0,0"
        _uploads, plain, _target = _check_tiers(store, TEAM, scopes=scopes)
        # No project in the scopes, or no slots for it: nothing comes from it.
        for slots, scopes in (("2,0,2,0,0", {"fleet": TEAM}), ("0,0,2,0,0", scopes)):
            store.env["ZMEM_TIER_SLOTS"] = slots
            opened = store.recall(ASK, scopes=scopes)
            assert _ids(opened) == plain[2:], opened
            assert _expansion(opened)["terms"] == [], opened


def test_reviewed_terms_only():
    with _store() as store:
        store.note_terms("landing-train", "merge-queue")
        target = store.memory(1, "Merge queue needs a captain")
        query = ("landing train", "--limit", "3")
        # Names side by side and a dry run are not a review.
        assert _expansion(store.recall(*query))["terms"] == []
        store.merge("landing-train", "merge-queue")
        assert target not in _ids(store.recall(*query))
        store.merge("landing-train", "merge-queue", "--confirm")
        assert target in _ids(store.recall(*query))

        # The vocabulary of another project neither acts nor shows here.
        store.reviewed("atlas", "hushledger", namespace=ELSEWHERE)
        quiet = store.memory(2, "Our hushledger closes monthly")
        answer = store.recall("atlas closes", "--link-hops", "0", "--limit", "9")
        assert _expansion(answer)["terms"] == [], answer
        assert "reviewed_term" not in json.dumps(answer) and quiet in _ids(answer)

        # A term is text, not search syntax.
        store.reviewed("odd-name", 'split"quote')
        quoted = store.memory(3, 'The split"quote host is down')
        answer = store.recall("odd-name", "--limit", "9")
        assert quoted in _ids(answer) and "error" not in _expansion(answer), answer


def _bridge_store(store, fillers=True):
    """A weak link leads to the missing fact; two strong links lead nowhere."""
    seed = store.memory(1, "Deploy pipeline uses the blue cluster")
    bridge = store.memory(2, "Rollback owner is the release captain", confidence=0.6)
    for number, text in ((3, "Cluster paint is blue"), (4, "Cluster racks are tall")):
        if fillers:
            store.link(seed, store.memory(number, text, confidence=0.3), 0.9)
    store.link(bridge, seed, 0.3, "supports")
    return seed, bridge


QUESTION = ("deploy pipeline cluster rollback owner", "--limit", "1")
REFUSALS = {
    "superseded": "UPDATE memory SET superseded_at='%s' WHERE id=:b" % OLD,
    "expired": "INSERT INTO memory_expiry VALUES (:b,'%s','session')" % OLD,
    "no longer valid": "UPDATE memory SET valid_until='%s' WHERE id=:b" % OLD,
    "not valid yet": "UPDATE memory SET valid_from='%s' WHERE id=:b" % LATER,
    "contradicted": "INSERT INTO memory_link VALUES (:s,:b,'contradicts',0.1,'%s')" % OLD,
    "other namespace": "UPDATE memory SET namespace='%s' WHERE id=:b" % ELSEWHERE,
    "unrelated": "UPDATE memory SET content='The release captain is tall' WHERE id=:b",
    "untrusted": "UPDATE memory SET taint='untrusted_web' WHERE id=:b",
    "low confidence": "UPDATE memory SET confidence=0.1 WHERE id=:b",
}
# The ordinary linked rows of recall have fewer checks than a bridge.
STILL_LINKED = {"expired", "no longer valid", "not valid yet", "contradicted",
                "low confidence"}


def test_bridge():
    with _store() as store:
        seed, bridge = _bridge_store(store)
        second = store.memory(5, "Rollback checklist has nine steps", confidence=0.3)
        store.link(seed, second, 0.2)
        plain = store.recall(*QUESTION, expand=False)
        opened = store.recall(*QUESTION)
        assert _ids(plain)[0] == seed and bridge not in _ids(plain), plain
        assert _ids(opened)[:2] == [seed, bridge] and second not in _ids(opened), opened
        assert len(opened["results"]) == len(plain["results"]) == 3
        assert _expansion(opened)["bridge"] == {
            "status": "added", "id": bridge, "missing_terms": ["rollback", "owner"],
            "found_terms": ["rollback", "owner"],
            "edge": {"src_id": bridge, "dst_id": seed, "relation": "supports", "score": 0.3}}
        assert opened["results"][1]["link_of"] == seed
        assert opened["results"][1]["support"] == {"kind": "linked_context"}

        whole = store.recall("deploy pipeline cluster", "--limit", "1")
        assert _expansion(whole)["bridge"] == {"status": "not_needed"}
        assert _ids(whole) == _ids(plain)

        # The caller's row budget and the time limit hold.
        for argv, reason, options in (
                (("--link-budget", "0"), "row_budget", {}),
                (("--link-hops", "0"), "row_budget", {}),
                ((), "deadline", {"patch": _LATE})):
            answer = store.recall(*QUESTION, *argv, **options)
            assert _expansion(answer)["bridge"] == {
                "status": "incomplete", "reason": reason,
                "missing_terms": ["rollback", "owner"]}, answer
            assert _ids(answer) == _ids(store.recall(*QUESTION, *argv, expand=False))

    for name, statement in REFUSALS.items():
        with _store() as store:
            seed, bridge = _bridge_store(store)
            assert _expansion(store.recall(*QUESTION))["bridge"]["status"] == "added"
            store.sql(statement.replace(":b", f"'{bridge}'").replace(":s", f"'{seed}'"))
            answer = store.recall(*QUESTION)
            assert _expansion(answer)["bridge"] == {
                "status": "incomplete", "reason": "no_eligible_bridge",
                "missing_terms": ["rollback", "owner"]}, (name, answer)
            assert bridge not in _ids(answer), name
    with _store() as store:
        _seed, bridge = _bridge_store(store)
        answer = store.recall(*QUESTION, "--exclude", bridge)
        assert _expansion(answer)["bridge"]["reason"] == "no_eligible_bridge"


def test_refused_row_in_the_plain_answer():
    """The option removes no row of plain recall, and the report names such a row."""
    for name, statement in REFUSALS.items():
        with _store() as store:
            seed, bridge = _bridge_store(store, fillers=False)
            store.sql(statement.replace(":b", f"'{bridge}'").replace(":s", f"'{seed}'"))
            answer = store.recall(*QUESTION)
            assert _ids(answer) == _ids(store.recall(*QUESTION, expand=False)), name
            words = ["rollback", "owner"]
            assert _expansion(answer)["bridge"] == {
                "status": "incomplete", "reason": "no_eligible_bridge", "missing_terms": words,
                **({"only_in_other_rows": words} if name in STILL_LINKED else {})}, (name, answer)
            assert (bridge in _ids(answer)) == (name in STILL_LINKED | {"unrelated"}), name


def test_withheld_row_covers_nothing():
    with _store() as store:
        seed, bridge = _bridge_store(store)
        stub = store.memory(9, f"Deploy pipeline cluster rollback owner {FAKE_SECRET}")
        query = (QUESTION[0], "--limit", "2")
        opened = store.recall(*query)
        by_id = {row["id"]: row for row in opened["results"]}
        assert by_id[stub]["withheld_for_secret"] and seed in by_id, opened
        assert _expansion(opened)["bridge"]["status"] == "added" and bridge in by_id, opened
        assert _expansion(store.recall(*query, "--link-budget", "0"))["bridge"] == {
            "status": "incomplete", "reason": "row_budget",
            "missing_terms": ["rollback", "owner"]}


def test_bridge_is_one_step():
    """The rows that are linked to the bridge do not follow it."""
    with _store() as store:
        seed, bridge = _bridge_store(store, fillers=False)
        store.link(bridge, store.memory(3, "Captain badges are green"), 0.9)
        assert _ids(store.recall(*QUESTION)) == [seed, bridge]


def _late_bridge(store):
    """The linked row is also an ordinary row of the last preview page."""
    seed = store.memory(1, "Deploy pipeline cluster")
    late = store.memory(2, "Rollback notes of many other unrelated words here", confidence=0.6)
    for number in range(20, 26):
        store.memory(number, f"Deploy pipeline note {number}")
    store.link(seed, late, 0.5)
    return seed, late, ("deploy pipeline cluster rollback", "--limit", "2",
                        "--max-response-bytes", "60000")


def test_bridge_without_its_parent():
    """A belief head can replace the parent. Then the ordinary row stays."""
    with _store() as store:
        seed, late, query = _late_bridge(store)
        assert _ids(store.recall(*query))[:2] == [seed, late]
        head = "f" * 64
        store.sql(
            "INSERT INTO belief_head(id,namespace,topic_identity,content,head_state,"
            "head_source_id,support_count,refresh_watermark,generator_revision) "
            "VALUES (?,?,?,?,'active',?,1,?,'r')", head, HERE, head, "Deploy head", seed, OLD)
        store.sql("INSERT INTO belief_head_source VALUES (?,?,'support',?,'')", head, seed, OLD)
        plain, opened = (_pages(store, *query, "--diagnostics", expand=expand)
                         for expand in (False, True))
        before = {row["id"]: row for page in plain for row in page["results"]}
        order = [mid for page in plain for mid in _ids(page)]
        assert late in order and seed not in order, order
        assert [mid for page in opened for mid in _ids(page)] == order
        for page in opened:
            reached = order[:order.index(_ids(page)[-1]) + 1]
            bridge = _expansion(page)["bridge"]
            assert "id" not in bridge and "rollback" not in (
                bridge.get("missing_terms", ()) if late in reached else ()), page
            assert all(row == before[row["id"]] for row in page["results"]), page


def test_bridge_with_a_changed_source():
    """A bridge that is also an ordinary row keeps what recall found about it."""
    with _store() as store:
        _seed, late, query = _late_bridge(store)
        source = store.folder / "notes.md"
        source.write_text("new", encoding="utf-8")
        store.sql("UPDATE memory SET source_ref=?, source_hash=? WHERE id=?",
                  f"file:{source}", "0" * 16, late)
        plain, opened = (
            [(row["confidence"], row["provenance"]["source_integrity"])
             for page in _pages(store, *query, "--diagnostics", expand=expand)
             for row in page["results"] if row["id"] == late] for expand in (False, True))
        assert opened == plain == [(0.3, "changed")], (plain, opened)
        assert _expansion(store.recall(*query))["bridge"]["id"] == late


def test_report_of_a_page():
    """A page speaks for its rows and for the rows of the earlier pages."""
    with _store() as store:
        first = store.memory(1, "Deploy pipeline uses the blue cluster")
        second = store.memory(2, "Rollback owner is the release captain", confidence=0.3)
        query = (QUESTION[0], "--limit", "2")
        whole = store.recall(*query)
        assert _ids(whole) == [first, second]
        assert _expansion(whole)["bridge"] == {"status": "not_needed"}
        query += ("--max-total-rows", "1", "--max-response-bytes")
        page = store.recall(*query, "60000")
        assert _ids(page) == [first] and _expansion(page)["bridge"] == {
            "status": "incomplete", "reason": "not_in_response",
            "missing_terms": ["rollback", "owner"]}, page
        rest = store.recall(*query, "60000", "--cursor", page["next_cursor"])
        assert _ids(rest) == [second]
        assert _expansion(rest)["bridge"] == {"status": "not_needed"}, rest

    with _store() as store:
        _busy_store(store)
        target = store.memory(1, "Merge queue timeout for every client", confidence=0.3)
        query = (ASK, "--limit", "2", "--max-total-rows", "2")
        page = store.recall(*query)
        assert _expansion(page)["recovered"] == [{"id": target, "reviewed": "merge-queue"}]
        rest = _expansion(store.recall(*query, "--cursor", page["next_cursor"]))
        assert rest["recovered"] == [] and rest["not_shown"] == 0, rest


def test_recovered_row_on_a_later_page():
    """A page can show rows behind ``--limit``, and each one has its rank."""
    preview = ("--include-global", "--max-response-bytes", "60000", "--limit")
    with _store() as store:
        _uploads, _far, target = _tier_store(store, SHARED)
        options = {"patch": _GLOBAL_FIRST}
        plain = [mid for page in _pages(store, ASK, *preview, "1", expand=False, **options)
                 for mid in _ids(page)]
        pages = _pages(store, ASK, *preview, "1", **options)
        order = [mid for page in pages for mid in _ids(page)]
        assert sorted(order) == sorted({*plain, target}) and order.index(target) > 1, order
        for page in pages:
            report = _expansion(page)
            assert report["original_ranks"] == {
                mid: plain.index(mid) + 1 if mid in plain else None for mid in _ids(page)}
            assert [item["id"] for item in report["recovered"]] == [
                mid for mid in _ids(page) if mid == target]

    with _store() as store:
        # The recovered row lies behind the page, and a link brings it there.
        _busy_store(store)
        note = store.memory(2, "Client timeout note", namespace=SHARED)
        train = store.memory(3, "Landing train timeout for the client of today")
        target = store.memory(70, "Merge queue timeout for each client in orbit")
        store.link(train, target, 0.9)
        page = store.recall(ASK + " orbit", *preview, "2", patch=_BY_ID)
        report = _expansion(page)
        assert _ids(page) == [note, train, target], page
        assert report["bridge"]["id"] == target == report["recovered"][0]["id"], report
        # It is one row, so its text counts once.
        assert report["added_tokens"] == len(page["results"][2]["content"]) // 4, report


def test_page_that_fits():
    """A page is refused only if it is too large with its own report."""
    with _store() as store:
        store.memory(1, "Deploy pipeline of the cluster: the rollback owner is the captain")
        # One row in all: the length of a cursor depends on the clock.
        for argv, status in ((QUESTION, "not_needed"),
                             (("deploy pipeline convoy", "--limit", "1"), "incomplete")):
            page = store.recall(*argv, "--max-response-bytes", "60000")
            size = _bytes(page)
            assert _expansion(page)["bridge"]["status"] == status, page
            assert store.recall(*argv, "--max-response-bytes", str(size)) == page
            small = store.recall(*argv, "--max-response-bytes", str(size - 1), code=2)
            assert small["minimum_required_bytes"] == size, small
            tokens = _tokens(page)
            assert store.recall(*argv, "--max-render-tokens", str(tokens)) == page
            small = store.recall(*argv, "--max-render-tokens", str(tokens - 1), code=2)
            assert small["minimum_required_tokens"] == tokens, small

    with _store() as store:
        # A long first row and a high --limit: the ranks are only those of the page.
        store.reviewed("landing-train", "merge-queue")
        store.memory(1, "The landing train timeout " + "was long " * 330)
        for number in range(20, 80):
            store.memory(number, f"Upload timeout for client number {number}")
        store.memory(2, "Merge queue timeout for every client is long", confidence=0.3)
        page = store.recall(ASK, "--limit", "60", "--max-response-bytes", "65536")
        assert 1 < len(_ids(page)) < 60, page
        assert set(_expansion(page)["original_ranks"]) == set(_ids(page))


def test_longer_page_with_a_shorter_report():
    """The second row holds the long words, so the report loses more than it costs."""
    words = [f"{name}{'-measured' * 6}" for name in ("alpha", "bravo", "delta", "gamma")]
    with _store() as store:
        store.memory(1, "Deploy runs at night")
        store.memory(2, " ".join(words) + " deploy")
        for number in (3, 4):
            store.memory(number, f"Deploy note {number}")
        query = (" ".join(["deploy", *words]), "--ids-only", "--limit", "4")
        one, two = (store.recall(*query, "--max-total-rows", count, patch=_BY_ID)
                    for count in ("1", "2"))
        assert len(_ids(one)) == 1 and len(_ids(two)) == 2
        # Each page has a cursor, and its length depends a little on the clock.
        size = _bytes(two) + 16
        assert size < _bytes(one), (two, one)
        page = store.recall(*query, "--max-total-rows", "3", "--max-response-bytes", str(size),
                            patch=_BY_ID)
        assert _ids(page) == _ids(two) and _expansion(page) == _expansion(two), page


def test_pages_at_a_tight_limit():
    """Each page obeys the limit and holds a row, and the pages lose nothing."""
    with _store() as store:
        seed, bridge = _bridge_store(store)
        for number in range(20, 26):
            store.memory(number, f"Deploy note {number}" + " tall" * number)
        query = (QUESTION[0], "--limit", "3")
        single = _pages(store, *query, "--max-total-rows", "1")
        order = [mid for page in single for mid in _ids(page)]
        assert {seed, bridge} < set(order) and len(order) == len(set(order)) == 10, order
        # The length of a cursor depends a little on the clock.
        for option, cost, spare in (("--max-response-bytes", _bytes, 16),
                                    ("--max-render-tokens", _tokens, 0)):
            tight = max(map(cost, single)) + spare
            for limit in (tight, 2 * tight):  # room for one row, and for some
                pages = _pages(store, *query, option, str(limit))
                assert [mid for page in pages for mid in _ids(page)] == order
                assert max(map(cost, pages)) <= limit, (option, limit)
            assert len(pages) < len(single), option


def test_word_forms():
    """A word is in a row by the rule of ordinary recall: also as its beginning."""
    with _store() as store:
        row = store.memory(1, "Every deployment deletes the rollbackish branches of deploys")
        for number in range(20, 30):  # so that no word of the query is common
            store.memory(number, f"Paint number {number}", namespace=ELSEWHERE)
        # Ordinary recall calls a match direct if all or two words are in the row.
        for query, kind, missing in (
                ("deploy rollback branch", "direct", None),
                ("deployments rollback", "prior_only", ["deployments"]),
                ("rollback deploy-2", "prior_only", ["deploy-2"])):
            plain = store.recall(query, "--diagnostics", expand=False)["results"]
            assert [(item["id"], item["support"]["kind"]) for item in plain] == [(row, kind)]
            bridge = _expansion(store.recall(query))["bridge"]
            assert bridge.get("missing_terms") == missing, bridge
            assert (bridge["status"] == "not_needed") is (missing is None), bridge


def test_bridge_with_a_foreign_edge():
    """A stronger edge from another namespace does not hide the valid edge."""
    with _store() as store:
        seed, bridge = _bridge_store(store, fillers=False)
        store.sql("UPDATE memory SET confidence=0.3 WHERE id=?", bridge)
        foreign = store.memory(9, "Deploy runs at night", namespace=SHARED)
        for number in range(20, 30):  # so that no word of the query is common
            store.memory(number, f"Paint number {number}", namespace=ELSEWHERE)
        store.link(foreign, bridge, 0.9)
        opened = store.recall(*QUESTION, "--include-global", "--global-limit", "1")
        assert _ids(opened)[:3] == [seed, foreign, bridge], opened
        assert _expansion(opened)["bridge"]["edge"] == {
            "src_id": bridge, "dst_id": seed, "relation": "supports", "score": 0.3}


def test_preview_budget():
    with _store() as store:
        seed, bridge = _bridge_store(store)
        store.sql("UPDATE memory SET content=content||? WHERE id=?", " tall" * 150, bridge)
        page = (*QUESTION, "--link-budget", "1", "--max-render-tokens", "9000",
                "--max-response-bytes")
        full = store.run("recall", "--query", *page, "60000", "--namespace", HERE,
                         "--json", "--no-hybrid", "--no-bump", "--expand")
        size = len(full.stdout.encode("utf-8"))
        answer = json.loads(full.stdout)
        assert _ids(answer) == [seed, bridge]
        assert _expansion(answer)["bridge"]["edge"]["src_id"] == bridge
        for argv in ((*page, str(size - 1)), (*page, "60000", "--max-total-rows", "1")):
            answer = store.recall(*argv)
            assert _ids(answer) == [seed] and answer["next_cursor"], answer
            assert _expansion(answer)["bridge"] == {
                "status": "incomplete", "reason": "not_in_response",
                "missing_terms": ["rollback", "owner"]}
            assert _expansion(answer)["added_tokens"] == 0
        # The next page still holds the row that did not fit.
        rest = store.recall(*argv, "--cursor", answer["next_cursor"])
        assert _ids(rest) == [bridge] and _expansion(rest)["bridge"]["status"] == "added"

        # The first page decides what is missing, not the 128 rows behind it.
        store.reviewed("landing-train", "merge-queue")
        for number in range(20, 30):
            store.memory(number, f"Upload timeout for client number {number}")
        target = store.memory(40, "Merge queue timeout is long" + " tall" * 200,
                              confidence=0.3)
        query = ("landing train timeout", "--limit", "2", "--max-response-bytes", "60000")
        plain, opened = store.recall(*query, expand=False), store.recall(*query)
        assert target not in _ids(plain) and target in _ids(opened), opened
        assert _expansion(opened)["original_ranks"][target] > 2
        assert len(_expansion(opened)["original_ranks"]) == len(opened["results"]) == 2
        # The page limit counts the report in its final form.
        assert _expansion(opened)["added_tokens"] > 100
        page = ("recall", "--namespace", HERE, "--json", "--no-hybrid", "--no-mmr",
                "--no-bump", "--expand", "--query", *query[:-1])
        size = len(store.run(*page, "60000").stdout.encode("utf-8"))
        smaller = store.run(*page, str(size - 1)).stdout
        assert len(smaller.encode("utf-8")) < size and target in smaller, smaller


def test_off_by_default():
    with _store() as store:
        _bridge_store(store)
        plain = store.run("recall", "--query", *QUESTION, "--namespace", HERE, "--json",
                          "--no-bump", "--diagnostics").stdout
        assert "expansion" not in plain and "reviewed_term" not in plain
        for argv in (("--for-injection", "--json"), ("--explain", "--json"), (),
                     ("--json", "--as-of", NOW)):
            done = store.run("recall", "--query", "x", "--namespace", HERE, "--expand",
                             *argv, code=2)
            assert "--expand requires --json" in done.stderr, done.stderr
        store.env["ZMEM_REMOTE_URL"] = "http://127.0.0.1:9/mcp"
        for key in ("ZMEM_STORE", "ZMEM_DATA"):
            store.env.pop(key)
        store.env["CLAUDE_PLUGIN_DATA"] = str(store.folder)
        done = store.run("recall", "--query", "x", "--json", "--expand", code=2)
        assert "--expand is not supported in remote mode" in done.stdout + done.stderr


if __name__ == "__main__":
    _suite = unittest.TestSuite(
        unittest.FunctionTestCase(check) for name, check in sorted(globals().items())
        if name.startswith("test_") and callable(check))
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(_suite).wasSuccessful())
