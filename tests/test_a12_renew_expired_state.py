"""Acceptance checks for issue #720: adding an expired state fact again.

Run standalone (CI form) or through pytest:
    python tests/test_a12_renew_expired_state.py
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import contextlib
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
NS = "project:a12-renew-expired"
FACT = "The orchard gateway endpoint listens on port 8123"
EXPIRED = "2026-01-02T00:00:00Z"

# Runs in a child process: every text gets one vector, so different texts match
# semantically without a model. Prints one JSON object per add.
NEAR_MATCH = r"""
import contextlib, io, json, sqlite3, struct, sys
sys.path.insert(0, sys.argv[1])
from storelib import write

class SameVector:
    profile = "minilm"
    availability = None
    def vector_for(self, content, conn=None):
        return struct.pack("<384f", *([0.25] * 384))

conn = sqlite3.connect(sys.argv[2])
conn.row_factory = sqlite3.Row
out = []
for word, until, expire in json.loads(sys.argv[3]):
    with contextlib.redirect_stdout(io.StringIO()):
        res = write.add_memory(
            conn, namespace="project:a12-renew-expired", type_="state",
            content="The orchard gateway endpoint uses port " + word,
            signal="test", expiry_class="endpoint", inject_until=until,
            _prepared_embedding=SameVector(), _scoped_add=True)
    if expire:
        conn.execute("UPDATE memory_expiry SET inject_until=? WHERE memory_id=?",
                     (expire, str(res)))
        conn.commit()
    out.append({"id": str(res), "deduped": res.deduped})
conn.close()
print(json.dumps(out))
"""


class _Store:
    """One isolated store that is driven through the real command line."""

    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / "store.sqlite"
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("ZMEM_")
            and key not in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA", "CLAUDE_CONFIG_DIR")
        }
        self.env.update({
            "ZMEM_STORE": str(self.path),
            "ZMEM_DATA": str(self.root),
            "ZMEM_MODELS_DIR": str(self.root / "no-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONUTF8": "1",
        })

    def python(self, *argv, extra_env=None):
        return subprocess.run(
            [sys.executable, *argv], capture_output=True, text=True,
            encoding="utf-8", timeout=120, stdin=subprocess.DEVNULL,
            env={**self.env, **(extra_env or {})},
        )

    def json(self, *args, extra_env=None):
        done = self.python(str(SCRIPTS / "store.py"), *args, extra_env=extra_env)
        assert done.returncode == 0, (args, done.returncode, done.stderr[-1500:])
        return json.loads(done.stdout)

    def add_state(self, content, until, *extra, extra_env=None):
        return self.json(
            "add", "--namespace", NS, "--type", "state", "--content", content,
            "--signal", "test", "--expiry-class", "endpoint",
            "--inject-until", until, "--json", *extra, extra_env=extra_env,
        )

    def sql(self, statement, params=()):
        with contextlib.closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(statement, params).fetchall()
            conn.commit()
            return rows

    def expire(self, memory_id, until=EXPIRED):
        self.sql("UPDATE memory_expiry SET inject_until=? WHERE memory_id=?",
                 (until, memory_id))

    def deadline(self, memory_id):
        rows = self.sql("SELECT inject_until, expiry_class FROM memory_expiry "
                        "WHERE memory_id=?", (memory_id,))
        return tuple(rows[0]) if rows else None

    def passive(self, query):
        return self.json(
            "recall", "--query", query, "--namespace", NS, "--for-injection",
            "--json", "--session-id", "a12-" + uuid.uuid4().hex,
            "--moment", "user_prompt", "--lane", "zcode",
        )


@contextlib.contextmanager
def _store():
    with tempfile.TemporaryDirectory(prefix="zmem-a12-renew-") as root:
        yield _Store(root)


def _codes(result):
    return [warning.get("type") for warning in result["warnings"]]


def test_expired_keeper_is_renewed():
    """AC1: a new deadline on an expired equal fact is installed and used."""
    later = future_timestamp(days=20)
    with _store() as store:
        first = store.add_state(FACT, future_timestamp(days=10))
        store.expire(first["id"])
        before = store.passive(FACT)
        assert before["results"] == [] and before["reason"] == "expired", before

        again = store.add_state(FACT, later)

        assert again["id"] == first["id"] and again["result"] == "deduped", again
        assert store.deadline(first["id"]) == (later, "endpoint"), store.deadline(first["id"])
        after = store.passive(FACT)
        assert [row["id"] for row in after["results"]] == [first["id"]], after
        assert after["reason"] == "injected", after
        # The deadline was applied, so nothing may claim that it was not.
        assert "expiry_not_applied" not in _codes(again), again


def test_scoped_add_renews_expired_keeper():
    """The hub's scoped planner reaches the same store writer."""
    later = future_timestamp(days=20)
    scoped = {"ZMEM_MCP_SCOPED_ADD": "1"}
    with _store() as store:
        first = store.add_state(FACT, future_timestamp(days=10), extra_env=scoped)
        store.expire(first["id"])
        again = store.add_state(FACT, later, extra_env=scoped)
        assert again["id"] == first["id"], again
        assert store.deadline(first["id"]) == (later, "endpoint"), store.deadline(first["id"])


def test_queued_add_renews_expired_keeper():
    """`apply-ops` must not report success and leave the fact expired."""
    with _store() as store:
        first = store.add_state(FACT, future_timestamp(days=10))["id"]

        def apply(op_id, **expiry):
            ops = store.root / "ops.jsonl"
            ops.write_text(json.dumps({"op_id": op_id, "op": "add", "args": {
                "namespace": NS, "type": "state", "content": FACT, **expiry}}) + "\n",
                encoding="utf-8")
            return store.json("apply-ops", "--in", str(ops), "--json")["receipts"][0]

        kept = store.deadline(first)
        done = apply("op-live", expiry_class="endpoint")
        assert done["status"] == "committed" and store.deadline(first) == kept, done

        store.expire(first)
        done = apply("op-class", expiry_class="endpoint")
        assert done["status"] == "committed" and done["deduped"], done
        assert done["canonical_id"] == first, done
        renewed = store.deadline(first)
        assert renewed[0] > future_timestamp(days=25), renewed

        # A retry of the same operation writes nothing.
        store.expire(first)
        done = apply("op-class", expiry_class="endpoint")
        assert done["status"] == "duplicate", done
        assert store.deadline(first) == (EXPIRED, "endpoint"), store.deadline(first)

        later = future_timestamp(days=20)
        done = apply("op-date", expiry_class="endpoint", inject_until=later)
        assert done["status"] == "committed" and store.deadline(first) == (later, "endpoint"), (
            done, store.deadline(first))

        # A deadline that cannot be applied is still refused by name.
        store.expire(first)
        done = apply("op-past", expiry_class="endpoint", inject_until="2026-01-03T00:00:00Z")
        assert done["status"] == "rejected", done
        assert done["error"] == "expiry_record_mismatch_on_dedup", done
        assert len(store.sql("SELECT id FROM memory")) == 1


def test_queued_add_names_expiry_that_was_not_applied():
    """AC2 for `apply-ops`: `committed` must not hide a dropped deadline."""
    kept = future_timestamp(days=10)
    with _store() as store:
        first = store.add_state(FACT, kept)["id"]

        def apply(op_id, content, **expiry):
            ops = store.root / "ops.jsonl"
            ops.write_text(json.dumps({"op_id": op_id, "op": "add", "args": {
                "namespace": NS, "type": "state", "content": content,
                "expiry_class": "endpoint", **expiry}}) + "\n", encoding="utf-8")
            done = store.json("apply-ops", "--in", str(ops), "--json")["receipts"][0]
            assert done["status"] == "committed" and done["canonical_id"] == first, done
            assert store.deadline(first) == (kept, "endpoint"), store.deadline(first)
            return done.get("warning_codes")

        other = future_timestamp(days=20)
        # Equal after normalization: the writer folds it into the active keeper.
        assert apply("op-case", FACT.upper(), inject_until=other) == ["expiry_not_applied"]
        # Identical text that asks for the default deadline of the class.
        assert apply("op-class", FACT) == ["expiry_not_applied"]
        # The stored deadline is the requested one, so nothing was lost.
        assert apply("op-same", FACT, inject_until=kept) is None
        assert apply("op-same-case", FACT.upper(), inject_until=kept) is None


def test_json_warning():
    """AC2: a supplied deadline that is not applied is a structured warning."""
    kept = future_timestamp(days=10)
    with _store() as store:
        first = store.add_state(FACT, kept)
        again = store.add_state(FACT, future_timestamp(days=20))
        assert again["result"] == "deduped" and again["id"] == first["id"], again
        assert "expiry_not_applied" in _codes(again), again
        warning = again["warnings"][_codes(again).index("expiry_not_applied")]
        assert warning["keeper"] == first["id"], warning
        assert warning["message"], warning
        # An identical replay loses nothing, so it has no warning.
        replay = store.add_state(FACT, kept)
        assert "expiry_not_applied" not in _codes(replay), replay


def test_active_keeper_keeps_expiry():
    """AC3 (#173): a keeper that is still active keeps its own deadline."""
    kept = future_timestamp(days=10)
    with _store() as store:
        first = store.add_state(FACT, kept)
        for other in (future_timestamp(days=20), future_timestamp(days=1)):
            again = store.add_state(FACT, other)
            assert again["id"] == first["id"], again
            assert store.deadline(first["id"]) == (kept, "endpoint"), other


def test_past_deadline_does_not_replace_expired_keeper():
    """A deadline that is already past cannot make the fact active again."""
    with _store() as store:
        first = store.add_state(FACT, future_timestamp(days=10))
        store.expire(first["id"])
        again = store.add_state(FACT, "2026-01-05T00:00:00Z")
        assert again["id"] == first["id"], again
        assert store.deadline(first["id"]) == (EXPIRED, "endpoint")
        assert "expiry_not_applied" in _codes(again), again


def test_renewal_does_not_raise_trust():
    """An untrusted add renews the deadline and still worsens the taint."""
    later = future_timestamp(days=20)
    with _store() as store:
        first = store.add_state(FACT, future_timestamp(days=10))
        store.expire(first["id"])
        store.add_state(FACT, later, "--taint", "untrusted_web")
        assert store.deadline(first["id"])[0] == later, store.deadline(first["id"])
        # A trusted renewal afterwards does not clean the row.
        store.expire(first["id"])
        store.add_state(FACT, later)
        row = store.sql("SELECT taint FROM memory WHERE id=?", (first["id"],))[0]
        assert row["taint"] == "untrusted_web", row["taint"]


def test_update_fold_keeps_live_deadline():
    """An update that folds into an expired equal row must not lose the fact."""
    live_until = future_timestamp(days=10)
    with _store() as store:
        expired = store.add_state(FACT, future_timestamp(days=5))
        store.expire(expired["id"])
        other = store.add_state("Harbour relay settings are described elsewhere", live_until)
        assert other["id"] != expired["id"], other
        folded = store.json("update", "--id", other["id"], "--content", FACT, "--json")
        assert folded["id"] == expired["id"] and not folded["created_new"], folded
        assert store.deadline(expired["id"]) == (live_until, "endpoint"), (
            store.deadline(expired["id"]))


def test_near_match_does_not_revive_old_text():
    """A similar but different fact is stored; the old text stays expired."""
    later = future_timestamp(days=20)
    with _store() as store:
        assert store.python(str(SCRIPTS / "store.py"), "init").returncode == 0
        done = store.python("-c", NEAR_MATCH, str(SCRIPTS), str(store.path), json.dumps([
            ["alpha", later, None],
            ["beta", later, EXPIRED],
            ["gamma", later, None],
        ]))
        assert done.returncode == 0, done.stderr[-1500:]
        first, near_active, near_expired = json.loads(done.stdout)
        # Control: an active keeper still absorbs a near match.
        assert near_active == {"id": first["id"], "deduped": True}, near_active
        assert not near_expired["deduped"] and near_expired["id"] != first["id"], near_expired
        assert store.deadline(first["id"]) == (EXPIRED, "endpoint")
        assert store.deadline(near_expired["id"]) == (later, "endpoint")


if __name__ == "__main__":
    _suite = unittest.TestSuite(
        unittest.FunctionTestCase(check) for name, check in sorted(globals().items())
        if name.startswith("test_") and callable(check)
    )
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(_suite).wasSuccessful())
