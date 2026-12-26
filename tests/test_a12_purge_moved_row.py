"""Issue #710: purge a row whose older versions are in another namespace.

    python tests/test_a12_purge_moved_row.py
"""
from __future__ import annotations

import json
import sys

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import holds, purge_store, run_checks

FIRST = "quibbleflux first wording of the moved note"
SECOND = "snorkelwump second wording of the moved note"
THIRD = "tanglefrost third wording of the moved note"
FLAG = "--allow-cross-namespace"
WORDS = ("quibbleflux", "snorkelwump", "tanglefrost")


def _moved(box):
    """Update a row in project:x, then move it to project:y."""
    first = box.add(FIRST)
    second = box.update(first, SECOND)
    third = box.update(second, THIRD, "--namespace", "project:y")
    return first, second, third


def _purge_moved(box, mid, extra=()):
    """Without the flag purge refuses and keeps every row; then use it."""
    before = box.ids()
    result = box.purge(mid, extra=extra)
    assert result.returncode == 4, (result.returncode, result.stderr)
    assert FLAG in result.stderr and "project:x" in result.stderr
    assert box.ids() == before
    assert box.sql("SELECT id FROM purged_id") == []
    return box.purge(mid, extra=[FLAG, *extra])


def test_purge_moved_row():
    with purge_store() as box:
        chain = _moved(box)
        other = box.add("an unrelated note that stays")
        result = _purge_moved(box, chain[-1], ["--json"])
        assert result.returncode == 0, result.stderr
        assert box.ids() == {other}
        for word in WORDS:
            assert not holds(box.store, word), word
        payload = json.loads(result.stdout)
        assert set(payload["purged"]) == set(chain)
        assert payload["namespaces"] == ["project:x", "project:y"]
        # The operator sees the reach of the purge before it happens.
        assert "project:x" in result.stderr and "project:y" in result.stderr


def test_notice_counts_derived_summaries():
    """The summary of an episode with two of the rows is one more row."""
    with purge_store() as box:
        chain = _moved(box)
        summary = box.add("episode summary: quibbleflux and snorkelwump")
        box.sql("INSERT INTO episode (id, namespace, started_at, "
                "summary_memory_id) VALUES ('ep', 'project:x', 'x', ?)",
                (summary,))
        for mid in chain[:2]:
            box.sql("INSERT INTO episode_memory (episode_id, memory_id) "
                    "VALUES ('ep', ?)", (mid,))
        result = _purge_moved(box, chain[-1])
        assert result.returncode == 0, result.stderr
        assert box.ids() == set()
        (notice,) = [line for line in result.stderr.splitlines()
                     if "will remove" in line]
        assert "will remove 4 row(s)" in notice, notice
        assert notice.count(summary) == 1, notice


def test_purge_row_moved_by_rekey():
    with purge_store() as box:
        first = box.add(FIRST)
        second = box.update(first, SECOND)
        box.ok("rekey-namespace", "--from", "project:x", "--to", "project:y",
               "--confirm")
        assert dict(box.sql("SELECT id, namespace FROM memory")) == {
            first: "project:x", second: "project:y"}
        result = _purge_moved(box, second)
        assert result.returncode == 0, result.stderr
        assert box.ids() == set()


def test_purge_moved_row_in_backup():
    with purge_store() as box:
        chain = _moved(box)
        snapshot = box.backup("store-1.sqlite")
        result = _purge_moved(box, chain[-1], [
            "--scrub-backups", "--out-dir", str(box.backups)])
        assert result.returncode == 0, result.stderr
        assert box.ids(snapshot) == set()
        for word in WORDS:
            assert not holds(snapshot, word), word


def test_other_history_in_the_old_namespace_is_kept():
    """Only the update_of chain is followed, not the whole namespace."""
    with purge_store() as box:
        chain = _moved(box)
        stranger = box.add("gribblenock wording of a stranger")
        successor = box.update(stranger, "marzipane wording of a stranger")
        result = _purge_moved(box, chain[-1])
        assert result.returncode == 0, result.stderr
        assert box.ids() == {stranger, successor}


def test_live_predecessor_is_refused():
    for namespace in ("project:x", "project:y"):
        with purge_store() as box:
            first = box.add(FIRST)
            second = box.update(first, SECOND, "--namespace", namespace)
            box.sql("UPDATE memory SET superseded_at=NULL, valid_until='' "
                    "WHERE id=?", (first,))
            result = box.purge(second)
            assert result.returncode == 4, (namespace, result.stderr)
            assert ("update_of predecessor %s is not a superseded row" % first
                    in result.stderr), result.stderr
            assert box.ids() == {first, second}
            assert box.sql("SELECT id FROM purged_id") == []


if __name__ == "__main__":
    sys.exit(run_checks(globals()))
