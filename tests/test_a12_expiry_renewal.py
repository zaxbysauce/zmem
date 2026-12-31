"""Acceptance checks for issue #721: list expiring state facts and renew one.

Run standalone (CI form) or through pytest:
    python tests/test_a12_expiry_renewal.py
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import contextlib
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

from _future_expiry import future_timestamp

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
NS = "project:a12-expiry-renewal"
FACT = "The orchard gateway endpoint listens on port 8123"
REMOTE_REFUSAL = "this command runs on the hub; ZMEM_REMOTE_URL is set"


class _Store:
    """One isolated store that is driven through the real command line."""

    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / "store.sqlite"
        home = self.root / "home"
        home.mkdir()
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("ZMEM_")
            and key not in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA", "CLAUDE_CONFIG_DIR",
                            "CODEX_HOME")
        }
        self.env.update({
            "HOME": str(home),
            "USERPROFILE": str(home),
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "ZMEM_STORE": str(self.path),
            "ZMEM_DATA": str(self.root),
            "ZMEM_MODELS_DIR": str(self.root / "no-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONUTF8": "1",
        })

    def run(self, script, *args, env=None):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / script), *args],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
            stdin=subprocess.DEVNULL, env=self.env if env is None else env,
        )

    def json(self, *args):
        done = self.run("store.py", *args)
        assert done.returncode == 0, (args, done.returncode, done.stderr[-1500:])
        return json.loads(done.stdout)

    def add_state(self, content, days, *extra, kind="endpoint"):
        """Add a live state fact, then move its deadline with SQL when needed."""
        added = self.json(
            "add", "--namespace", NS, "--type", "state", "--content", content,
            "--signal", "test", "--expiry-class", kind, "--no-dedup",
            "--inject-until", future_timestamp(days=400), "--json", *extra)
        until = future_timestamp(days=days)
        self.sql("UPDATE memory_expiry SET inject_until=? WHERE memory_id=?",
                 (until, added["id"]))
        return added["id"], until

    def sql(self, statement, params=()):
        with contextlib.closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(statement, params).fetchall()
            conn.commit()
            return rows

    def row(self, memory_id):
        return dict(self.sql(
            "SELECT m.*, e.inject_until, e.expiry_class FROM memory m "
            "LEFT JOIN memory_expiry e ON e.memory_id=m.id WHERE m.id=?",
            (memory_id,))[0])

    def passive(self, query):
        return self.json(
            "recall", "--query", query, "--namespace", NS, "--for-injection",
            "--json", "--session-id", "a12-" + uuid.uuid4().hex,
            "--moment", "user_prompt", "--lane", "zcode")

    def snapshot(self):
        """Every durable row that a refused renewal must leave alone."""
        return {
            table: [tuple(row) for row in self.sql(f"SELECT * FROM {table} ORDER BY 1, 2")]
            for table in ("memory", "memory_expiry", "memory_link", "memory_evidence")
        }


@contextlib.contextmanager
def _store():
    with tempfile.TemporaryDirectory(prefix="zmem-a12-renewal-") as root:
        yield _Store(root)


def _refused(store, *args):
    before = store.snapshot()
    done = store.run("store.py", "renew", *args)
    assert done.returncode == 2, (args, done.returncode, done.stdout, done.stderr[-800:])
    assert "[zmem]" in done.stderr and "Traceback" not in done.stderr, done.stderr[-800:]
    assert store.snapshot() == before, args
    return done.stderr


def test_lists_expiring():
    """AC1: past 30 days and next 7 days, with ID, date and first words."""
    with _store() as store:
        recent, recent_until = store.add_state("Lapsed relay address stays at rack nine", -5)
        due, due_until = store.add_state("Orchard gateway address stays at rack two", 3)
        old, _ = store.add_state("Ancient relay address was at rack one", -40)
        far, _ = store.add_state("Distant relay address stays at rack six", 60)

        digest = hashlib.sha256(store.path.read_bytes()).hexdigest()
        human = store.run("doctor.py", "--store", str(store.path), "--expiring")
        for memory_id, until, words in (
                (recent, recent_until, "Lapsed relay address"),
                (due, due_until, "Orchard gateway address")):
            lines = [line for line in human.stdout.splitlines() if memory_id in line]
            assert len(lines) == 1, (memory_id, human.stdout[-2500:], human.stderr[-800:])
            assert until in lines[0] and words in lines[0], lines
        assert old not in human.stdout and far not in human.stdout, human.stdout[-2500:]

        report = json.loads(store.run(
            "doctor.py", "--store", str(store.path), "--format", "json", "--expiring").stdout)
        assert [r["memory_id"] for r in report["expiring_states"]] == [due], report
        assert [r["memory_id"] for r in report["recently_expired_states"]] == [recent], report

        # The older horizon form keeps its exact meaning and shape.
        horizon = json.loads(store.run(
            "doctor.py", "--store", str(store.path), "--format", "json",
            "--expiring", "7d").stdout)
        assert [r["memory_id"] for r in horizon["expiring_states"]] == [due], horizon
        assert "recently_expired_states" not in horizon, horizon
        assert hashlib.sha256(store.path.read_bytes()).hexdigest() == digest, (
            "doctor must not write")


def test_renew():
    """AC2: a normal successor with the same text, delivered again."""
    with _store() as store:
        old_id, _ = store.add_state(FACT, -2, "--tags", "gateway,orchard")
        before = store.passive(FACT)
        assert before["results"] == [] and before["reason"] == "expired", before

        renewed = store.json("renew", "--id", old_id, "--json")

        assert renewed["result"] == "renewed" and renewed["id"] != old_id, renewed
        old, new = store.row(old_id), store.row(renewed["id"])
        assert new["update_of"] == old_id and new["superseded_at"] is None, new
        assert old["superseded_at"] and old["inject_until"] is None, old
        for field in ("content", "tags", "namespace", "type", "source_ref",
                      "confidence", "signal", "taint"):
            assert new[field] == old[field], (field, old[field], new[field])
        assert new["expiry_class"] == "endpoint", new
        assert new["inject_until"] == renewed["inject_until"], renewed
        assert future_timestamp(days=29) < new["inject_until"] <= future_timestamp(days=31), new
        after = store.passive(FACT)
        assert [row["id"] for row in after["results"]] == [renewed["id"]], after

        # A fact that is still active can be renewed to an explicit date.
        until = future_timestamp(days=200)
        again = store.json("renew", "--id", renewed["id"], "--inject-until", until,
                           "--expiry-class", "setting", "--json")
        row = store.row(again["id"])
        assert (row["inject_until"], row["expiry_class"]) == (until, "setting"), row


def test_renew_beside_an_equal_row():
    """Another row with the same text does not swallow the renewed fact."""
    with _store() as store:
        first, _ = store.add_state(FACT, -2)
        twin, twin_until = store.add_state(FACT, -3)
        renewed = store.json("renew", "--id", first, "--json")
        assert renewed["id"] not in (first, twin), renewed
        assert store.row(twin)["inject_until"] == twin_until


def test_renew_never_raises_trust():
    """Taint, trust score, usage counters, evidence and disputes stay."""
    with _store() as store:
        old_id, _ = store.add_state(FACT, -2, "--taint", "untrusted_web")
        rival, _ = store.add_state("The orchard gateway endpoint moved to port 9000", 20)
        done = store.run("store.py", "contradict", "--id", old_id, "--id", rival, "--reason", "port differs")
        assert done.returncode == 0, done.stderr[-800:]
        store.sql("UPDATE memory SET trust_score=0.4, applied_count=1, violated_count=3 "
                  "WHERE id=?", (old_id,))
        evidence = str(uuid.uuid4())
        store.sql("INSERT INTO evidence (id, session_id, lane, moment, kind, ts, hash, "
                  "excerpt, ref_path, ref_offset) VALUES (?, 's', NULL, 'user_prompt', "
                  "'test_result', '2026-01-01T00:00:00Z', ?, 'x', 'none', NULL)",
                  (evidence, "0" * 64))
        store.sql("INSERT INTO memory_evidence VALUES (?, ?)", (old_id, evidence))
        rival_trust = store.row(rival)["trust_score"]

        new_id = store.json("renew", "--id", old_id, "--json")["id"]

        new = store.row(new_id)
        assert new["taint"] == "untrusted_web", new["taint"]
        assert new["trust_score"] == 0.4, new["trust_score"]
        assert (new["applied_count"], new["violated_count"]) == (1, 3), new
        assert [r[0] for r in store.sql(
            "SELECT evidence_id FROM memory_evidence WHERE memory_id=?", (new_id,))] == [evidence]
        pairs = {(r["src_id"], r["dst_id"]) for r in store.sql(
            "SELECT src_id, dst_id FROM memory_link WHERE relation='contradicts'")}
        assert {(new_id, rival), (rival, new_id)} <= pairs, pairs
        # One dispute is one event: the renewal does not charge it again.
        assert store.row(rival)["trust_score"] == rival_trust


def _contradict(store, first, second):
    done = store.run("store.py", "contradict", "--id", first, "--id", second,
                     "--reason", "they disagree")
    assert done.returncode == 0, done.stderr[-800:]


def _disputes(store, memory_id):
    """The contradiction edges of one row, as (source, target) pairs."""
    return {(r["src_id"], r["dst_id"]) for r in store.sql(
        "SELECT src_id, dst_id FROM memory_link WHERE relation='contradicts' "
        "AND ? IN (src_id, dst_id)", (memory_id,))}


def test_renew_carries_an_incoming_dispute():
    """An import can leave a dispute with one direction; recall reads both."""
    with _store() as source, _store() as target:
        old_id, _ = source.add_state(FACT, 3)
        rival, _ = source.add_state("Pears ripen beside copper wire", 20)
        _contradict(source, old_id, rival)
        path = source.root / "export.jsonl"
        done = source.run("store.py", "export-jsonl", "--out", str(path))
        assert done.returncode == 0, done.stderr[-800:]
        lines = []
        for line in path.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            if record.get("id") == old_id:
                assert record.pop("links"), record
            lines.append(json.dumps(record))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        done = target.run("store.py", "ingest-jsonl", "--in", str(path))
        assert done.returncode == 0, done.stderr[-800:]
        assert _disputes(target, old_id) == {(rival, old_id)}

        def opposing(memory_id):
            rows = target.json("recall", "--query", FACT, "--namespace", NS, "--json")["results"]
            assert memory_id in [row["id"] for row in rows], rows
            return [(row["id"], row["link_of"]) for row in rows if row.get("contested_link")]

        assert opposing(old_id) == [(rival, old_id)]
        trust = [target.row(i)["trust_score"] for i in (old_id, rival)]

        new_id = target.json("renew", "--id", old_id, "--json")["id"]

        assert opposing(new_id) == [(rival, new_id)]
        assert _disputes(target, new_id) == {(new_id, rival), (rival, new_id)}
        assert [target.row(i)["trust_score"] for i in (new_id, rival)] == trust


def test_renew_keeps_an_incoming_dispute_unconfirmed():
    """A dispute that nobody confirmed stays open, and its one charge stays due."""
    with _store() as store:
        old_id, _ = store.add_state(FACT, 3)
        rival, _ = store.add_state("Pears ripen beside copper wire", 20)
        _contradict(store, old_id, rival)
        store.sql("DELETE FROM memory_link WHERE src_id=?", (old_id,))
        store.sql("UPDATE contradiction_authority SET state='pending'")
        store.sql("UPDATE memory SET trust_score=1.0")

        new_id = store.json("renew", "--id", old_id, "--json")["id"]

        assert _disputes(store, new_id) == {(new_id, rival), (rival, new_id)}
        states = [r["state"] for r in store.sql(
            "SELECT state FROM contradiction_authority WHERE ? IN (a, b)", (new_id,))]
        assert states == ["pending"], states
        assert [store.row(i)["trust_score"] for i in (new_id, rival)] == [1.0, 1.0]
        _contradict(store, new_id, rival)
        assert [store.row(i)["trust_score"] for i in (new_id, rival)] == [0.9, 0.9]


def test_renew_after_a_namespace_map():
    """A map can move one end of a dispute; that must not block a renewal."""
    with _store() as store:
        store.env["ZMEM_BACKUP_DIR"] = str(store.root / "backups")
        old_id, _ = store.add_state(FACT, -2)
        near, _ = store.add_state("Pears ripen beside copper wire", 20)
        moved, _ = store.add_state("Kettles need a dry shelf", 20,
                                   "--source-ref", "db:a12-moved:1")
        text, _ = store.add_state("Slate roofs last for a century", 20,
                                  "--source-ref", "db:a12-moved:2")
        for rival in (near, moved, text):
            _contradict(store, old_id, rival)
        trust = store.row(old_id)["trust_score"]
        namespaces = store.root / "map.yaml"
        namespaces.write_text('"db:a12-moved": "host:a12-elsewhere"\n', encoding="utf-8")
        done = store.run("store.py", "rekey-namespace", "--map", str(namespaces), "--confirm")
        assert done.returncode == 0, done.stderr[-800:]
        assert store.row(moved)["namespace"] == "host:a12-elsewhere"
        assert len(_disputes(store, old_id)) == 6

        # The end that moved. Without --json the notice goes to stderr.
        done = store.run("store.py", "renew", "--id", text, "--inject-until",
                         future_timestamp(days=200))
        assert done.returncode == 0, (done.stdout, done.stderr[-800:])
        assert "not carried" in done.stderr and old_id in done.stderr, done.stderr[-800:]

        # The end that stayed.
        renewed = store.json("renew", "--id", old_id, "--json")
        notices = [w for w in renewed["warnings"] if w["type"] == "contradiction_not_carried"]
        assert [w["memory"] for w in notices] == [moved], renewed
        assert moved in notices[0]["message"], notices
        # The other dispute, and the trust that they all cost, are carried.
        assert _disputes(store, renewed["id"]) == {
            (renewed["id"], near), (near, renewed["id"])}
        assert store.row(renewed["id"])["trust_score"] == trust


def test_renew_keeps_the_exposure_history():
    """`consolidate --prune` must not take a renewed fact for an unused one."""
    with _store() as store:
        old_id, _ = store.add_state(FACT, -2)
        used = {"retrieval_count": 2, "surfaced_count": 5,
                "last_retrieved": future_timestamp(days=-9),
                "last_surfaced": future_timestamp(days=-8)}
        store.sql("UPDATE memory SET signal='none', confidence=0.2, retrieval_count=?, "
                  "surfaced_count=?, last_retrieved=?, last_surfaced=? WHERE id=?",
                  (*used.values(), old_id))

        new_id = store.json("renew", "--id", old_id, "--json")["id"]

        row = store.row(new_id)
        kept = {field: row[field] for field in used}
        unused, _ = store.add_state("Slate roofs last for a century", 20)
        # The prune window has passed since the renewal.
        store.sql("UPDATE memory SET signal='none', confidence=0.2, ingestion_ts=? "
                  "WHERE superseded_at IS NULL", (future_timestamp(days=-100),))
        done = store.run("store.py", "consolidate", "--prune", "--namespace", NS)
        assert done.returncode == 0, done.stderr[-800:]
        assert store.row(unused)["superseded_at"], done.stdout[-800:]
        assert store.row(new_id)["superseded_at"] is None, done.stdout[-800:]
        assert kept == used, kept


def test_renew_refusals_change_nothing():
    """Wrong type, dead rows, unknown rows and bad dates are refused."""
    with _store() as store:
        fact = store.json("add", "--namespace", NS, "--type", "fact", "--content",
                          "Pears ripen after the first frost", "--signal", "test",
                          "--json")["id"]
        assert "state" in _refused(store, "--id", fact)

        live, _ = store.add_state(FACT, 200)
        assert "unknown" in _refused(store, "--id", str(uuid.uuid4())).lower()
        # The class default (30 days) must not silently shorten 200 days.
        assert "--inject-until" in _refused(store, "--id", live)
        assert "future" in _refused(
            store, "--id", live, "--inject-until", "2026-01-02T00:00:00Z")
        _refused(store, "--id", live, "--inject-until", "tomorrow")

        done = store.run("store.py", "invalidate", "--id", live, "--reason", "moved")
        assert done.returncode == 0, done.stderr[-800:]
        assert "superseded" in _refused(store, "--id", live)

        gone, _ = store.add_state("The harbour relay listens on port 7000", -1)
        done = store.run("store.py", "purge", "--id", gone)
        assert done.returncode == 0, done.stderr[-800:]
        _refused(store, "--id", gone)


def test_renew_refuses_to_change_text():
    """Automatic capture mode would redact the text, so nothing is written."""
    with _store() as store:
        secret = "The relay login is password=hunter2hunter2hunter2 for port 7000"
        old_id, _ = store.add_state(secret, -1, "--capture-mode", "manual")
        assert store.row(old_id)["content"] == secret
        message = _refused(store, "--id", old_id)
        assert "hunter2" not in message, message


def test_renew_is_refused_in_remote_mode():
    """In remote mode the command refuses and opens no local store."""
    with _store() as store:
        env = {key: value for key, value in store.env.items() if key != "ZMEM_STORE"}
        env["ZMEM_REMOTE_URL"] = "http://127.0.0.1:9"
        done = store.run("store.py", "renew", "--id", str(uuid.uuid4()), env=env)
        assert done.returncode == 2 and REMOTE_REFUSAL in done.stderr, done
        assert not store.path.exists()


if __name__ == "__main__":
    _suite = unittest.TestSuite(
        unittest.FunctionTestCase(check) for name, check in sorted(globals().items())
        if name.startswith("test_") and callable(check)
    )
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(_suite).wasSuccessful())
