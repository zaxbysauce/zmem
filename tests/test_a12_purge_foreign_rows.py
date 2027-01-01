"""Issue #710: what an unflagged purge must leave alone in other namespaces.

An evidence id is not a memory id, the merged text of a kept row and the
evidence of an episode belong to their own namespace, and the check and the
deletion see the same rows.

    python tests/test_a12_purge_foreign_rows.py
"""
from __future__ import annotations

import hashlib
import json
import sys

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import holds, purge_store, run_checks
from test_a12_purge_cross_namespace import (
    A, B, CRAFTED, FLAG, _attack, _refused, _scrub, _state)

OLD = "cccccccc-0000-4000-8000-000000000009"
EVIDENCE = "cccccccc-0000-4000-8000-000000000050"
EPISODE = "cccccccc-0000-4000-8000-000000000060"
TIME = "2026-09-29T00:00:00Z"
PEER = ("--trust", "untrusted-peer", "--allow-namespace", A)
BLOCK = "\n\n--- merged from %s ---\n%s"


# -- records of an import file -----------------------------------------------

def _memory(mid, ns=A, content="gribblenock snorkelwump crafted peer note"):
    return {"id": mid, "namespace": ns, "type": "lesson", "content": content,
            "tags": "", "source_ref": "", "confidence": 0.9, "signal": "none",
            "ingestion_ts": TIME}


def _evidence(eid, excerpt):
    digest = hashlib.sha256(
        ("tool_call|%s|%s" % (TIME, excerpt)).encode()).hexdigest()
    return {"table": "evidence", "id": eid, "session_id": "s",
            "lane": "claude", "moment": "user_prompt", "kind": "tool_call",
            "ts": TIME, "hash": digest, "excerpt": excerpt,
            "ref_path": "x.py", "ref_offset": 1}


def _cites(mid, eid):
    return {"table": "memory_evidence", "memory_id": mid, "evidence_id": eid}


def _episode(eid, ns, evidence_id):
    return [{"kind": "episode", "id": eid, "namespace": ns,
             "started_at": TIME, "ended_at": "", "summary_memory_id": "",
             "token_count": 1},
            {"table": "episode_evidence", "episode_id": eid,
             "evidence_id": evidence_id}]


def _import(box, records, *options):
    path = box.root / "import.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")
    return box.ok("ingest-jsonl", "--in", str(path), *options)


def _rows(box, path=None):
    """Every memory row: its namespace, lineage and the hash of its text."""
    return {row[0]: (*row[1:4], hashlib.sha256(row[4].encode()).hexdigest())
            for row in box.sql(
                "SELECT id, namespace, update_of, merged_from, content "
                "FROM memory", path=path)}


def _listed(result):
    return [(row["id"], row["namespace"], row["kind"], row["found_in"])
            for row in json.loads(result.stdout)["cross_namespace_rows"]]


# -- an evidence id is not a memory id ---------------------------------------

def _namesake(box):
    """A row of B, its older version and two bystanders, all in a backup. Then
    an import adds a row to A and an evidence record that has the id of the
    row of B. The last value is the bystander of B."""
    older = box.add("quibbleflux wording of the old version", ns=B)
    victim = box.update(older, "marzipane wording of the new version")
    box.add("an unrelated note of the same namespace", ns=A)
    other = box.add("a second unrelated note", ns=B)
    snapshot = box.backup("store-1.sqlite")
    _import(box, [_memory(CRAFTED), _evidence(victim, "harmless excerpt"),
                  _cites(CRAFTED, victim)])
    return older, victim, snapshot, other


def _forget_kinds(box):
    """A deny-list that an older client wrote: only the time."""
    box.sql("UPDATE purged_id SET purged_at=substr(purged_at, 1, 20)")


def test_second_run_leaves_every_other_row_alone():
    for legacy in (False, True):
        with purge_store() as box:
            _, victim, snapshot, _ = _namesake(box)
            box.ops.mkdir(exist_ok=True)
            ledger = box.ops / "s.ledger"
            ledger.write_text(json.dumps({"entries": [
                {"id": victim, "text": "an entry of project b"}]}),
                encoding="utf-8")
            live, saved = _rows(box), _rows(box, snapshot)
            del live[CRAFTED]
            assert victim in live and victim in saved
            for attempt in ("first", "second"):
                result = box.purge(CRAFTED, extra=_scrub(box))
                assert result.returncode == 0, (attempt, result.stderr)
                assert _rows(box) == live, (legacy, attempt)
                assert _rows(box, snapshot) == saved, (legacy, attempt)
                assert victim in ledger.read_text(encoding="utf-8"), (
                    legacy, attempt)
                assert box.sql("SELECT id FROM evidence") == []
                if legacy:
                    _forget_kinds(box)


def test_second_run_leaves_a_row_that_only_a_backup_has():
    with purge_store() as box:
        older, victim, snapshot, _ = _namesake(box)
        saved = _rows(box, snapshot)
        box.sql("DELETE FROM memory WHERE id IN (?, ?)", (older, victim))
        for _ in range(2):
            result = box.purge(CRAFTED, extra=_scrub(box))
            assert result.returncode == 0, result.stderr
            assert _rows(box, snapshot) == saved


def test_old_deny_list_does_not_widen_to_a_row_of_a_backup():
    """An older client wrote only the time, so it does not say that two ids are
    of one run (issue #771). A retry takes the named ids, and names the rest."""
    with purge_store() as box:
        older, victim, snapshot, _ = _namesake(box)
        assert box.purge(CRAFTED).returncode == 0
        _forget_kinds(box)
        box.sql("DELETE FROM memory WHERE id IN (?, ?)", (older, victim))
        held = box.ids(snapshot)
        result = box.purge(CRAFTED, extra=_scrub(box))
        assert result.returncode == 0, result.stderr
        assert victim in result.stderr and "WARNING" in result.stderr
        assert box.ids(snapshot) == held - {CRAFTED}
        result = box.purge(CRAFTED, victim, extra=_scrub(box))
        assert result.returncode == 0, result.stderr
        assert not box.ids(snapshot) & {older, victim}


def test_old_deny_list_takes_the_ids_that_are_named():
    """The backup has both rows, but not the link between them."""
    with purge_store() as box:
        first = box.add("quibbleflux wording of the old version", ns=A)
        second = box.update(first, "marzipane wording of the new version")
        snapshot = box.backup("store-1.sqlite")
        box.sql("UPDATE memory SET update_of=''", path=snapshot)
        assert box.purge(second).returncode == 0
        _forget_kinds(box)
        result = box.purge(second, extra=_scrub(box))
        assert result.returncode == 0, result.stderr
        assert box.ids(snapshot) == {first}
        assert first in result.stderr and "WARNING" in result.stderr
        result = box.purge(second, first, extra=_scrub(box))
        assert result.returncode == 0, result.stderr
        assert box.ids(snapshot) == set()


def test_purged_evidence_id_does_not_deny_a_memory():
    for options in ((), PEER):
        with purge_store() as box:
            record = _evidence(OLD, "harmless excerpt")
            _import(box, [_memory(CRAFTED), record, _cites(CRAFTED, OLD)])
            assert box.purge(CRAFTED).returncode == 0
            row = _memory(OLD, content="marzipane wording of a real row")
            _import(box, [row], *options)
            assert box.ids() == {OLD}, options
            # The evidence itself and a memory that is purged stay out.
            _import(box, [record])
            assert box.sql("SELECT id FROM evidence") == []
            assert box.purge(OLD).returncode == 0
            _import(box, [row], *options)
            assert box.ids() == set(), options
            _import(box, [record])
            assert box.sql("SELECT id FROM evidence") == []


def test_flag_of_the_first_run_covers_only_the_rows_it_removed():
    """The backup links the removed row of B to one more row of B."""
    with purge_store() as box:
        victim, successor, _ = _attack(box)
        snapshot = box.backup("store-1.sqlite")
        assert box.purge(CRAFTED, extra=[FLAG]).returncode == 0
        box.sql("UPDATE memory SET superseded_at=? WHERE id=?",
                (TIME, successor), path=snapshot)
        box.sql("UPDATE memory SET update_of='' WHERE id=?", (successor,),
                path=snapshot)
        box.sql("UPDATE memory SET update_of=? WHERE id=?",
                (successor, victim), path=snapshot)
        before = _state(box)
        result = box.purge(CRAFTED, extra=["--json", *_scrub(box)])
        _refused(box, before, result, (successor,), (B,))
        assert _listed(result) == [
            (successor, B, "deletion", snapshot.name)]


# -- a backup can have another row with the id -------------------------------

def _decoy(box, ns=A):
    """Only a backup has a row of B. An import then adds a superseded row to
    ``ns`` that has the same id, and a row to A that names it as its older
    version."""
    victim = box.add("quibbleflux wording of a real row", ns=B)
    snapshot = box.backup("store-1.sqlite")
    box.sql("DELETE FROM memory")
    _import(box, [
        dict(_memory(victim, ns, "tanglefrost wording of a decoy"),
             superseded_at=TIME, supersede_reason="x"),
        dict(_memory(CRAFTED), update_of=victim)])
    assert box.ids() == {CRAFTED, victim}
    return victim, snapshot


def _refused_for_the_backup(box, victim, snapshot, *ids):
    before = _state(box)
    result = box.purge(*ids, extra=["--json", *_scrub(box)])
    _refused(box, before, result, (victim, snapshot.name), (B,))
    assert _listed(result) == [(victim, B, "deletion", snapshot.name)]


def test_other_row_with_the_id_in_a_backup_is_refused():
    for name_the_decoy in (False, True):
        with purge_store() as box:
            victim, snapshot = _decoy(box)
            ids = [victim] if name_the_decoy else [CRAFTED]
            _refused_for_the_backup(box, victim, snapshot, *ids)
            result = box.purge(*ids, extra=[FLAG, *_scrub(box)])
            assert result.returncode == 0, result.stderr
            assert victim in result.stderr and B in result.stderr
            assert box.ids(snapshot) == set()


def test_second_run_refuses_the_other_row_too():
    """The first run did not touch the backup. Its flag was for the row that
    it removed, not for the row of the backup."""
    for ns, options, name_the_decoy in (
            (A, [], False), (A, [], True), ("project:c", [FLAG], False)):
        with purge_store() as box:
            victim, snapshot = _decoy(box, ns)
            ids = [victim] if name_the_decoy else [CRAFTED]
            assert box.purge(*ids, extra=options).returncode == 0
            _refused_for_the_backup(box, victim, snapshot, *ids)
            result = box.purge(*ids, extra=[FLAG, *_scrub(box)])
            assert result.returncode == 0, result.stderr
            assert box.ids(snapshot) == set()


def test_row_that_was_edited_or_renamed_is_the_same_row():
    """A rename keeps the text, and an edit in place keeps the namespace."""
    for rename in (False, True):
        with purge_store() as box:
            row = box.add("quibbleflux wording of a real row", ns=A)
            snapshot = box.backup("store-1.sqlite")
            if rename:
                box.ok("rekey-namespace", "--from", A, "--to", B, "--confirm")
            else:
                box.sql("UPDATE memory SET content='marzipane wording'")
            result = box.purge(row, extra=_scrub(box))
            assert result.returncode == 0, (rename, result.stderr)
            assert box.ids(snapshot) == set(), rename


def test_second_run_after_a_rename_needs_the_flag():
    """The text is gone, so purge cannot see that it is the same row."""
    with purge_store() as box:
        row = box.add("quibbleflux wording of a real row", ns=B)
        snapshot = box.backup("store-1.sqlite")
        box.ok("rekey-namespace", "--from", B, "--to", A, "--confirm")
        assert box.purge(row).returncode == 0
        _refused_for_the_backup(box, row, snapshot, row)
        result = box.purge(row, extra=[FLAG, *_scrub(box)])
        assert result.returncode == 0, result.stderr
        assert box.ids(snapshot) == set()


def test_older_version_that_was_live_in_a_backup_is_scrubbed():
    """An import adds a new version and leaves the older one live, so the
    backup has both live. The purge removes both of them."""
    for second_run in (False, True):
        with purge_store() as box:
            first = box.add("quibbleflux wording of the old version", ns=A)
            _import(box, [dict(_memory(CRAFTED), update_of=first)])
            snapshot = box.backup("store-1.sqlite")
            assert box.sql("SELECT count(*) FROM memory WHERE "
                           "coalesce(superseded_at, '')=''",
                           path=snapshot) == [(2,)]
            # In the store itself a live older version is still refused.
            for ids in ([CRAFTED], [CRAFTED, first]):
                result = box.purge(*ids, extra=_scrub(box))
                assert result.returncode == 4, (ids, result.stderr)
                assert "it is still live" in result.stderr, result.stderr
                assert box.ids() == box.ids(snapshot) == {first, CRAFTED}
            box.ok("invalidate", "--id", first, "--reason", "wrong")
            if second_run:
                assert box.purge(CRAFTED).returncode == 0
            result = box.purge(CRAFTED, extra=_scrub(box))
            assert result.returncode == 0, (second_run, result.stderr)
            assert box.ids() == box.ids(snapshot) == set()


# -- merged text of a kept row -----------------------------------------------

def _keeper(box, ns, *merged):
    """A row of ``ns`` that holds the text of ``merged`` ids."""
    keeper = box.add("keeper base words", ns=ns)
    text = "".join(BLOCK % (mid, "valuable knowledge") for mid in merged)
    box.sql("UPDATE memory SET content=content || ?, merged_from=? "
            "WHERE id=?", (text, ",".join(merged), keeper))
    return keeper


def test_merged_text_of_another_namespace_is_refused():
    """A peer that may write only to A sends a row with the absorbed id."""
    with purge_store() as box:
        keeper = _keeper(box, B, OLD)
        _import(box, [_memory(OLD)], *PEER)
        before = _state(box)
        result = box.purge(OLD, extra=["--json"])
        _refused(box, before, result, (keeper,), (B,))
        assert _listed(result) == [
            (keeper, B, "merged_text_edit", "store.sqlite")]
        result = box.purge(OLD, extra=[FLAG])
        assert result.returncode == 0, result.stderr
        assert box.ids() == {keeper}
        assert not holds(box.store, "valuable knowledge")


def test_merged_text_of_the_same_namespace_needs_no_flag():
    with purge_store() as box:
        keeper = _keeper(box, A, OLD)
        _import(box, [_memory(OLD)], *PEER)
        result = box.purge(OLD, extra=["--json"])
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["rewritten_keepers"] == [keeper]
        assert box.sql("SELECT merged_from FROM memory") == [("",)]


def test_another_named_row_does_not_authorise_the_edit():
    """The keeper absorbed two rows. The one of B is named too."""
    with purge_store() as box:
        real = box.add("marzipane wording of a real row", ns=B)
        keeper = _keeper(box, B, OLD, real)
        _import(box, [_memory(OLD)], *PEER)
        before = _state(box)
        for ids in ((OLD, real), (real, OLD)):
            _refused(box, before, box.purge(*ids), (keeper,), (B,))
        # A keeper that is named itself is deleted, not edited. (Its text has
        # the ids that are now in the deny-list, so the exit code is 5.)
        result = box.purge(OLD, real, keeper)
        assert "REFUSED" not in result.stderr, result.stderr
        assert box.ids() == set()


def test_edit_through_a_second_keeper_is_refused():
    with purge_store() as box:
        near = _keeper(box, A, OLD)
        far = _keeper(box, B, near)
        _import(box, [_memory(OLD)], *PEER)
        before = _state(box)
        result = box.purge(OLD, extra=["--json"])
        _refused(box, before, result, (far,), (B,))
        assert _listed(result) == [
            (far, B, "merged_text_edit", "store.sqlite")]


def test_merged_text_in_a_backup_is_refused():
    with purge_store() as box:
        keeper = _keeper(box, B, OLD)
        _import(box, [_memory(OLD)], *PEER)
        snapshot = box.backup("store-1.sqlite")
        box.sql("UPDATE memory SET merged_from='' WHERE id=?", (keeper,))
        before = _state(box)
        result = box.purge(OLD, extra=["--json", *_scrub(box)])
        _refused(box, before, result, (keeper, snapshot.name), (B,))
        assert _listed(result) == [
            (keeper, B, "merged_text_edit", snapshot.name)]


def test_keeper_that_was_renamed_after_the_merge_needs_the_flag():
    """A rename leaves the absorbed row, a superseded one, behind."""
    with purge_store() as box:
        old = box.add("quibbleflux wording of the absorbed row", ns=A)
        keeper = _keeper(box, A, old)
        box.sql("UPDATE memory SET superseded_at=? WHERE id=?", (TIME, old))
        box.ok("rekey-namespace", "--from", A, "--to", B, "--confirm")
        before = _state(box)
        _refused(box, before, box.purge(old), (keeper,), (B,))
        assert box.purge(old, extra=[FLAG]).returncode == 0


# -- evidence of an episode --------------------------------------------------

def _cited_evidence(box, *namespaces):
    """Evidence of episodes, and then an import that lets a row of A cite
    it."""
    records = [_evidence(EVIDENCE, "tanglefrost excerpt of the episode")]
    for at, ns in enumerate(namespaces):
        records += _episode(EPISODE[:-1] + str(at), ns, EVIDENCE)
    _import(box, records)
    _import(box, [_memory(CRAFTED), _cites(CRAFTED, EVIDENCE)])


def _evidence_left(box):
    return (box.sql("SELECT id FROM evidence"),
            box.sql("SELECT evidence_id FROM episode_evidence"))


def test_evidence_of_another_namespace_is_refused():
    for namespaces in ((B,), (A, B)):
        with purge_store() as box:
            _cited_evidence(box, *namespaces)
            before = _state(box)
            result = box.purge(CRAFTED, extra=["--json"])
            _refused(box, before, result, (EVIDENCE,), (B,))
            assert _listed(result) == [
                (EVIDENCE, B, "evidence_deletion", "store.sqlite")]
            assert "tanglefrost" not in result.stderr + result.stdout
            result = box.purge(CRAFTED, extra=[FLAG])
            assert result.returncode == 0, result.stderr
            assert _evidence_left(box) == ([], [])


def test_evidence_of_the_same_namespace_is_still_deleted():
    """It can quote the purged text, so the link of an episode does not keep
    it."""
    with purge_store() as box:
        _cited_evidence(box, A)
        result = box.purge(CRAFTED)
        assert result.returncode == 0, result.stderr
        assert _evidence_left(box) == ([], [])


def test_evidence_that_another_row_cites_is_kept_without_a_flag():
    with purge_store() as box:
        _cited_evidence(box, B)
        other = box.add("an unrelated note", ns=B)
        box.sql("INSERT INTO memory_evidence (memory_id, evidence_id) "
                "VALUES (?, ?)", (other, EVIDENCE))
        result = box.purge(CRAFTED)
        assert result.returncode == 0, result.stderr
        assert _evidence_left(box) == ([(EVIDENCE,)], [(EVIDENCE,)])


def test_evidence_in_a_backup_is_refused():
    with purge_store() as box:
        _cited_evidence(box, B)
        snapshot = box.backup("store-1.sqlite")
        box.sql("DELETE FROM episode_evidence")
        before = _state(box)
        result = box.purge(CRAFTED, extra=["--json", *_scrub(box)])
        _refused(box, before, result, (EVIDENCE, snapshot.name), (B,))
        assert _listed(result) == [
            (EVIDENCE, B, "evidence_deletion", snapshot.name)]


# -- the check and the deletion see the same rows ----------------------------

# Moves a row to B through a second connection, after the check.
_MOVE = """
import contextlib, sqlite3
def move():
    with contextlib.closing(sqlite3.connect(%r)) as other:
        other.execute("UPDATE memory SET namespace=? WHERE id=?", %r)
        other.commit()
"""
_MOVE_BEFORE_LIVE = _MOVE + """
real_namespaces = purge._touched_namespaces
def hook(*args):
    move()
    return real_namespaces(*args)
purge._touched_namespaces = hook
"""
_MOVE_BEFORE_SNAPSHOT = _MOVE + """
real_apply = purge._apply_purge_transaction
def hook(conn, *args, **kwargs):
    name = conn.execute("PRAGMA database_list").fetchone()[2]
    if name.endswith("store-1.sqlite"):
        move()
    return real_apply(conn, *args, **kwargs)
purge._apply_purge_transaction = hook
"""


def _chain(box):
    first = box.add("quibbleflux wording of the old version", ns=A)
    return first, box.update(first, "marzipane wording of the new version")


def test_row_that_moves_after_the_check_is_refused():
    for as_json in (False, True):
        with purge_store() as box:
            first, second = _chain(box)
            result = box.purge_with_fault(
                _MOVE_BEFORE_LIVE % (str(box.store), (B, first)), second,
                options=", as_json=%r" % as_json)
            assert result.returncode == 4, result.stderr
            assert FLAG in result.stderr and first in result.stderr
            assert "Nothing was deleted" in result.stderr
            assert dict(box.sql("SELECT id, namespace FROM memory")) == {
                first: B, second: A}
            assert box.sql("SELECT id FROM purged_id") == []
            if as_json:
                assert _listed(result) == [
                    (first, B, "deletion", "store.sqlite")]


def test_named_row_that_disappears_after_the_check_is_refused():
    with purge_store() as box:
        first, second = _chain(box)
        hook = _MOVE_BEFORE_LIVE.replace(
            "UPDATE memory SET namespace=? WHERE id=?",
            "DELETE FROM memory WHERE ?=? AND id='%s'" % second)
        result = box.purge_with_fault(
            hook % (str(box.store), ("x", "x")), second)
        assert result.returncode == 4, result.stderr
        assert "another process" in result.stderr
        assert box.ids() == {first}
        assert box.sql("SELECT id FROM purged_id") == []


def test_row_of_a_backup_that_moves_after_the_check_is_kept():
    with purge_store() as box:
        first, second = _chain(box)
        snapshot = box.backup("store-1.sqlite")
        box.sql("UPDATE memory SET update_of='' WHERE id=?", (second,))
        result = box.purge_with_fault(
            _MOVE_BEFORE_SNAPSHOT % (str(snapshot), (B, first)), second,
            options=", scrub_backups=True, out_dir=%r" % str(box.backups))
        assert result.returncode == 6, result.stderr
        assert FLAG in result.stderr and first in result.stderr
        assert box.ids(snapshot) == {first, second}
        assert box.ids() == {first}


if __name__ == "__main__":
    sys.exit(run_checks(globals()))
