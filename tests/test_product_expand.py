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

# Runs store.py's main() with the time limit of the extra work used up.
_LATE = """
import sys
sys.path.insert(0, sys.argv.pop(1))
from storelib import cli, query_expansion
query_expansion.TIME_LIMIT_S = -1
sys.argv[0] = "store.py"
cli.main()
"""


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

    def run(self, *argv, code=0, late=False):
        start = (["-c", _LATE, str(SCRIPTS)] if late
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

    def recall(self, query, *argv, expand=True, **options):
        done = self.run("recall", "--query", query, "--namespace", HERE, "--json",
                        "--no-hybrid", "--no-mmr", "--no-bump", *argv,
                        *(["--expand"] if expand else []), **options)
        return json.loads(done.stdout)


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
        assert [row["id"] for row in _expansion(opened)["recovered"]] in ([], [wanted])
        named = {row["id"] for row in opened["results"]
                 if row["support"]["kind"] == "reviewed_term"}
        assert named <= {wanted} and _ids(opened)[0] == anchor, opened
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


def _bridge_store(store):
    """A weak link leads to the missing fact; two strong links lead nowhere."""
    seed = store.memory(1, "Deploy pipeline uses the blue cluster")
    bridge = store.memory(2, "Rollback owner is the release captain", confidence=0.6)
    for number, text in ((3, "Cluster paint is blue"), (4, "Cluster racks are tall")):
        store.link(seed, store.memory(number, text, confidence=0.3), 0.9)
    store.link(bridge, seed, 0.3, "supports")
    return seed, bridge


QUESTION = ("deploy pipeline cluster rollback owner", "--limit", "1")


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
                ((), "deadline", {"late": True})):
            answer = store.recall(*QUESTION, *argv, **options)
            assert _expansion(answer)["bridge"] == {
                "status": "incomplete", "reason": reason,
                "missing_terms": ["rollback", "owner"]}, answer
            assert _ids(answer) == _ids(store.recall(*QUESTION, *argv, expand=False))

    refusals = {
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
    for name, statement in refusals.items():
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
        page = ("recall", "--query", *query[:-1], "--namespace", HERE, "--json",
                "--no-hybrid", "--no-mmr", "--no-bump", "--expand")
        size = len(store.run(*page, "60000").stdout.encode("utf-8"))
        smaller = store.run(*page, str(size - 1)).stdout
        assert len(smaller.encode("utf-8")) < size and target in smaller, smaller


def test_off_by_default():
    with _store() as store:
        seed, _bridge = _bridge_store(store)
        plain = store.run("recall", "--query", *QUESTION, "--namespace", HERE, "--json",
                          "--no-bump", "--diagnostics").stdout
        assert "expansion" not in plain and "reviewed_term" not in plain
        # A recovered row or a bridge earns no use count.
        store.run("recall", "--query", *QUESTION, "--namespace", HERE, "--json", "--expand")
        with contextlib.closing(sqlite3.connect(store.folder / "store.sqlite")) as conn:
            used = [row[0] for row in conn.execute(
                "SELECT id FROM memory WHERE retrieval_count > 0")]
        assert used == [seed]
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
