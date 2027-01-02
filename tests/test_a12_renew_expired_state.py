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
# semantically without a model.
SAME_VECTOR = r"""
import contextlib, io, json, sqlite3, struct, sys
sys.path.insert(0, sys.argv[1])
from storelib import write

class SameVector:
    profile = "minilm"
    availability = None
    def vector_for(self, content, conn=None):
        return struct.pack("<384f", *([0.25] * 384))

def oldest_first(conn, embedding, namespace, threshold=0.85, *, window=False):
    # Stands in for sqlite-vec, which the test host may not have.
    rows = [(row, 0.95) for row in conn.execute(
        "SELECT id, confidence, signal, tags, type, content FROM memory "
        "WHERE namespace=? AND superseded_at IS NULL ORDER BY rowid", (namespace,))]
    return rows if window else (rows[0] if rows else (None, 0.0))

write._find_semantic_duplicate = oldest_first
conn = sqlite3.connect(sys.argv[2])
conn.row_factory = sqlite3.Row
"""

# Prints one JSON object per add.
NEAR_MATCH = SAME_VECTOR + r"""
out = []
for word, until, expire in json.loads(sys.argv[3]):
    with contextlib.redirect_stdout(io.StringIO()):
        res = write.add_memory(
            conn, namespace="project:a12-renew-expired", type_="state",
            content="The orchard gateway endpoint uses port " + word,
            signal="test", expiry_class="endpoint", inject_until=until,
            _prepared_embedding=SameVector(), _scoped_add=sys.argv[4] == "scoped")
    if expire:
        conn.execute("UPDATE memory_expiry SET inject_until=? WHERE memory_id=?",
                     (expire, str(res)))
        conn.commit()
    out.append({"id": str(res), "deduped": res.deduped})
conn.close()
print(json.dumps(out))
"""

# Two updates that opt in to near-match folds: the similar row is expired for
# the first one and active for the second one.
NEAR_UPDATE = SAME_VECTOR + r"""
later, expired = sys.argv[3], sys.argv[4]

def text(word):
    return "The orchard gateway endpoint uses port " + word

def add(word):
    return str(write.add_memory(
        conn, namespace="project:a12-renew-expired", type_="state", content=text(word),
        signal="test", expiry_class="endpoint", inject_until=later, skip_dedup=True,
        _prepared_embedding=SameVector()))

def update(mid, word):
    result, created = write.update_memory(
        conn, mid=mid, content=text(word), _prepared_embedding=SameVector())
    return {"id": str(result), "created": created}

def set_deadline(mid, until):
    conn.execute("UPDATE memory_expiry SET inject_until=? WHERE memory_id=?", (until, mid))
    conn.commit()

with contextlib.redirect_stdout(io.StringIO()):
    first = add("alpha")
    set_deadline(first, expired)
    alone = update(add("beta"), "gamma")
    set_deadline(first, later)
    folded = update(alone["id"], "delta")
conn.close()
print(json.dumps([first, alone, folded]))
"""


# Imports a file. Every text gets one vector, as in the checks above.
NEAR_IMPORT = SAME_VECTOR + r"""
from storelib import sync
sync.prepare_embedding = lambda *args, **kwargs: SameVector()
with contextlib.redirect_stdout(io.StringIO()) as said:
    code = sync.cmd_ingest_jsonl(conn, in_path=sys.argv[3], source_ref=None)
conn.close()
print(json.dumps({"code": code, "said": said.getvalue()}))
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


# Counts the statements of the scoped add plan and prints the expired marks.
SCOPED_READS = r"""
import json, sqlite3, sys
sys.path.insert(0, sys.argv[1])
from storelib.scoped_add import sqlite_candidates

conn = sqlite3.connect(sys.argv[2])
conn.row_factory = sqlite3.Row
reads = []
conn.set_trace_callback(reads.append)
rows = list(sqlite_candidates(conn, "project:a12-renew-expired", live_at=sys.argv[3]))
count = len(reads)
plain = list(sqlite_candidates(conn, "project:a12-renew-expired"))
print(json.dumps({
    "reads": count,
    "expired": {row["id"]: row["projection"].get("expired") for row in rows},
    "added": sorted(set(rows[0]["projection"]) - set(plain[0]["projection"])),
}))
"""


def test_scoped_add_reads_deadlines_once():
    """One read marks the expired rows, by the rule that recall uses."""
    now = "2099-01-02T00:00:00Z"
    with _store() as store:
        cases = {}
        for number, (until, expired) in enumerate((
                ("2099-01-02T00:00:00Z", True), ("2099-01-02T00:00:01Z", False),
                ("not a date", True), ("", False), (None, False))):
            memory_id = store.json(
                "add", "--namespace", NS, "--type", "state", "--content",
                f"{FACT} at site {number}", "--signal", "test", "--expiry-class", "endpoint",
                "--inject-until", "2099-06-01T00:00:00Z", "--no-dedup", "--json")["id"]
            if until is None:
                store.sql("DELETE FROM memory_expiry WHERE memory_id=?", (memory_id,))
            else:
                store.sql("UPDATE memory_expiry SET inject_until=? WHERE memory_id=?",
                          (until, memory_id))
            cases[memory_id] = expired
        fact = store.json("add", "--namespace", NS, "--type", "fact", "--content",
                          "Pears ripen after the first frost", "--signal", "test", "--json")["id"]
        done = store.python("-c", SCOPED_READS, str(SCRIPTS), str(store.path), now)
        assert done.returncode == 0, done.stderr[-1500:]
        out = json.loads(done.stdout)
        assert not out["expired"].pop(fact), out
        assert out["expired"] == cases, (out, cases)
        assert out["added"] == ["expired"], out
        assert out["reads"] == 1, out["reads"]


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
    for lane in ("scoped", "plain"):
        with _store() as store:
            assert store.python(str(SCRIPTS / "store.py"), "init").returncode == 0
            done = store.python("-c", NEAR_MATCH, str(SCRIPTS), str(store.path), json.dumps([
                ["alpha", later, None],
                ["beta", later, EXPIRED],
                ["gamma", later, None],
                ["delta", later, None],
            ]), lane)
            assert done.returncode == 0, (lane, done.stderr[-1500:])
            first, near_active, near_expired, next_wording = json.loads(done.stdout)
            # Control: an active keeper still absorbs a near match.
            assert near_active == {"id": first["id"], "deduped": True}, (lane, near_active)
            assert not near_expired["deduped"] and near_expired["id"] != first["id"], (
                lane, near_expired)
            assert store.deadline(first["id"]) == (EXPIRED, "endpoint"), lane
            assert store.deadline(near_expired["id"]) == (later, "endpoint"), lane
            # The expired row does not hide the active one from the next wording.
            assert next_wording == {"id": near_expired["id"], "deduped": True}, (
                lane, next_wording)


def test_update_does_not_fold_into_expired_near_match():
    """An update that may fold near matches still leaves out expired ones."""
    later = future_timestamp(days=20)
    with _store() as store:
        assert store.python(str(SCRIPTS / "store.py"), "init").returncode == 0
        done = store.python("-c", NEAR_UPDATE, str(SCRIPTS), str(store.path), later, EXPIRED,
                            extra_env={"ZMEM_UPDATE_FOLD_THRESHOLD": "0.8"})
        assert done.returncode == 0, done.stderr[-1500:]
        first, alone, folded = json.loads(done.stdout)
        assert alone["created"] and alone["id"] != first, alone
        # Control: the same row absorbs the update when it is active.
        assert folded == {"id": first, "created": False}, folded


LANES = (("--strict",), ())


def _export(store, name="export.jsonl"):
    path = store.root / name
    done = store.python(str(SCRIPTS / "store.py"), "export-jsonl", "--out", str(path))
    assert done.returncode == 0, done.stderr[-1500:]
    return path


def _ingest(store, path, *options):
    return store.python(str(SCRIPTS / "store.py"), "ingest-jsonl", "--in", str(path), *options)


@contextlib.contextmanager
def _two_stores(lane):
    """Two stores that hold the same state row, expired in both."""
    with _store() as left, _store() as right:
        shared = left.add_state(FACT, future_timestamp(days=10))["id"]
        done = _ingest(right, _export(left), *lane)
        assert done.returncode == 0, (lane, done.stderr[-1500:])
        left.expire(shared)
        right.expire(shared)
        yield left, right, shared


def test_import_follows_a_renewal():
    """A store takes over the live deadline, and never the expired one."""
    later = future_timestamp(days=20)
    for lane in LANES:
        with _two_stores(lane) as (left, right, shared):
            old = _export(right, "old.jsonl")
            left.add_state(FACT, later, "--taint", "untrusted_web")
            renewed = _export(left)
            for _ in range(2):  # the second import changes nothing
                done = _ingest(right, renewed, *lane)
                assert done.returncode == 0, (lane, done.stderr[-1500:])
                assert lane or "expiry_malformed=0" in done.stdout, done.stdout
                assert right.deadline(shared) == (later, "endpoint"), (
                    lane, right.deadline(shared))
            # As with an equal local add, the worse taint comes along.
            taint = right.sql("SELECT taint FROM memory WHERE id=?", (shared,))[0]["taint"]
            assert taint == "untrusted_web", (lane, taint)

            done = _ingest(left, old, *lane)
            assert done.returncode == 0, (lane, done.stderr[-1500:])
            assert lane or "expiry_malformed=0" in done.stdout, done.stdout
            assert left.deadline(shared) == (later, "endpoint"), (lane, left.deadline(shared))


def test_import_refuses_two_live_deadlines():
    """The pinned conflict stays: neither live deadline is dropped silently."""
    later, other = future_timestamp(days=20), future_timestamp(days=15)
    for lane in LANES:
        with _two_stores(lane) as (left, right, shared):
            left.add_state(FACT, later)
            right.add_state(FACT, other)
            done = _ingest(right, _export(left), *lane)
            assert "memory_expiry conflicts with existing record" in done.stderr, (
                lane, done.stderr[-1500:])
            assert done.returncode == (2 if lane else 0), (lane, done.returncode)
            assert right.deadline(shared) == (other, "endpoint"), (lane, right.deadline(shared))


def test_import_cannot_revive_without_authority():
    """A peer file, and a row with another text, leave the fact expired."""
    later = future_timestamp(days=20)
    for lane in LANES:
        with _two_stores(lane) as (left, right, shared):
            left.add_state(FACT, later)
            path = _export(left)
            done = _ingest(right, path, *lane, "--trust", "untrusted-peer",
                           "--allow-namespace", NS)
            assert done.returncode == (2 if lane else 0), (lane, done.stderr[-1500:])
            assert lane or "authorship_refused=1" in done.stdout, done.stdout
            assert right.deadline(shared) == (EXPIRED, "endpoint"), (lane, right.deadline(shared))

            changed = path.read_text(encoding="utf-8").replace("port 8123", "port 9999")
            path.write_text(changed, encoding="utf-8")
            _ingest(right, path, *lane)
            assert right.deadline(shared) == (EXPIRED, "endpoint"), (lane, right.deadline(shared))
            assert right.sql("SELECT content FROM memory WHERE id=?",
                             (shared,))[0]["content"] == FACT, lane


PATTERN = ("--path-pattern", "migrations/**")


def _facts(store):
    """The live rows: id -> (path pattern, deadline)."""
    return {row["id"]: (row["path_pattern"], row["inject_until"]) for row in store.sql(
        "SELECT m.id, m.path_pattern, e.inject_until FROM memory m "
        "LEFT JOIN memory_expiry e ON e.memory_id=m.id WHERE m.superseded_at IS NULL")}


@contextlib.contextmanager
def _equal_facts(*extra, local=()):
    """A store with a live fact, and one where an equal fact has expired.

    The two rows have different ids, so an import has to look for the text.
    """
    later = future_timestamp(days=20)
    with _store() as left, _store() as right:
        incoming = left.add_state(FACT, later, *extra)["id"]
        mine = right.add_state(FACT, future_timestamp(days=10), *local)["id"]
        right.expire(mine)
        yield left, right, incoming, mine, later


def test_import_renews_an_equal_expired_row():
    """#772 item 100: the import follows the rules of an equal local add."""
    state = "SELECT state_rev, trust_score, confidence, tags FROM memory"
    for extra in ((), PATTERN):
        with _equal_facts(*extra, local=extra) as (left, right, _incoming, mine, later):
            path = _export(left)
            before = [tuple(row) for row in right.sql(state)]
            # The second import finds an active row and changes nothing.
            for counts in ("expiry_applied=1 expiry_malformed=0 expiry_skipped=0",
                           "expiry_applied=0 expiry_malformed=0 expiry_skipped=1"):
                done = _ingest(right, path)
                assert done.returncode == 0, (extra, done.stderr[-1500:])
                assert _facts(right) == {mine: ("".join(extra[1:]), later)}, (
                    extra, _facts(right))
                assert "deduped=1" in done.stdout and counts in done.stdout, done.stdout
                assert ("renewed" in done.stderr) == ("applied=1" in counts), done.stderr
            assert [tuple(row) for row in right.sql(state)] == before, extra
            assert len(right.sql("SELECT memory_id FROM memory_expiry")) == 1, extra
            found = right.passive(FACT)
            assert [row["id"] for row in found["results"]] == [mine], (extra, found)


def test_strict_import_keeps_both_rows():
    """`--strict` keeps every id, so the live fact is a row of its own."""
    for extra in ((), PATTERN):
        pattern = "".join(extra[1:])
        with _equal_facts(*extra, local=extra) as (left, right, incoming, mine, later):
            path = _export(left)
            for counts in ("expiry_applied=1 identical=0", "expiry_applied=0 identical=1"):
                done = _ingest(right, path, "--strict")
                assert done.returncode == 0, (extra, done.stderr[-1500:])
                assert counts in done.stderr, (extra, done.stderr[-1500:])
                assert _facts(right) == {mine: (pattern, EXPIRED),
                                         incoming: (pattern, later)}, (extra, _facts(right))


def test_import_keeps_the_limits_of_a_renewal():
    """A past deadline, an active row, a peer file, and the worse taint."""
    with _equal_facts() as (left, right, incoming, mine, _later):
        left.expire(incoming, "2026-01-05T00:00:00Z")
        done = _ingest(right, _export(left))
        assert done.returncode == 0 and "expiry_skipped=1" in done.stdout, done.stdout
        assert _facts(right) == {mine: ("", EXPIRED)}, _facts(right)
    with _equal_facts() as (left, right, incoming, mine, _later):
        kept = future_timestamp(days=3)
        right.expire(mine, kept)
        done = _ingest(right, _export(left))
        assert done.returncode == 0 and "expiry_skipped=1" in done.stdout, done.stdout
        assert _facts(right) == {mine: ("", kept)}, _facts(right)
    with _equal_facts() as (left, right, incoming, mine, later):
        done = _ingest(right, _export(left), "--trust", "untrusted-peer",
                       "--allow-namespace", NS)
        assert done.returncode == 0, done.stderr[-1500:]
        assert _facts(right) == {mine: ("", EXPIRED), incoming: ("", later)}, _facts(right)
    with _equal_facts("--taint", "untrusted_web") as (left, right, _incoming, mine, later):
        assert _ingest(right, _export(left)).returncode == 0
        assert _facts(right) == {mine: ("", later)}, _facts(right)
        taint = right.sql("SELECT taint FROM memory WHERE id=?", (mine,))[0]["taint"]
        assert taint == "untrusted_web", taint


def test_import_renews_only_the_row_with_the_same_pattern():
    with _equal_facts(*PATTERN) as (left, right, incoming, mine, later):
        assert _ingest(right, _export(left)).returncode == 0
        assert _facts(right) == {mine: ("", EXPIRED), incoming: (PATTERN[1], later)}, (
            _facts(right))
    with _equal_facts(*PATTERN) as (left, right, _incoming, mine, later):
        marked = right.add_state(FACT, future_timestamp(days=5), "--no-dedup", *PATTERN)["id"]
        right.expire(marked)
        for _ in range(2):
            assert _ingest(right, _export(left)).returncode == 0
            assert _facts(right) == {mine: ("", EXPIRED), marked: (PATTERN[1], later)}, (
                _facts(right))


def test_import_of_a_live_and_an_expired_copy():
    """One file holds both copies; their order must not decide the result."""
    later = future_timestamp(days=20)
    with _store() as left:
        rows = [left.add_state(FACT, later, "--no-dedup")["id"] for _ in range(2)]
        left.expire(rows[0])
        records = [json.loads(line) for line in
                   _export(left).read_text(encoding="utf-8").splitlines()]
        for order in (rows, rows[::-1]):
            with _store() as right:
                path = right.root / "file.jsonl"
                path.write_text("".join(
                    json.dumps(record) + "\n" for memory_id in order for record in records
                    if memory_id in (record.get("id"), record.get("memory_id"))),
                    encoding="utf-8")
                done = _ingest(right, path)
                assert "added=1" in done.stdout and "deduped=1" in done.stdout, done.stdout
                assert _facts(right) == {order[0]: ("", later)}, (order, _facts(right))


def test_promote_store_renews_an_equal_expired_row():
    """`promote-store` writes through the same function."""
    with _equal_facts() as (left, right, _incoming, mine, later):
        for flags, until, tally in (
                (("--dry-run",), EXPIRED, " memory_expiry=1"),
                ((), later, " memory_expiry=1"),
                (("--dry-run",), later, " memory_expiry_orphan_skipped=1"),
                ((), later, " memory_expiry_orphan_skipped=1")):
            done = right.python(str(SCRIPTS / "store.py"), "promote-store",
                                "--from", str(left.path), *flags)
            assert done.returncode == 0, (flags, done.stderr[-1500:])
            assert _facts(right) == {mine: ("", until)}, (flags, _facts(right))
            assert tally in done.stdout, (flags, done.stdout)


def test_import_does_not_revive_a_near_match():
    """A similar live fact is stored; the old text stays expired."""
    later = future_timestamp(days=20)
    text = "The orchard gateway endpoint uses port "
    with _store() as left, _store() as right:
        incoming = left.add_state(text + "beta", later)["id"]
        path = _export(left)
        mine = right.add_state(text + "alpha", future_timestamp(days=10))["id"]

        def near_import():
            done = right.python("-c", NEAR_IMPORT, str(SCRIPTS), str(right.path), str(path))
            assert done.returncode == 0, done.stderr[-1500:]
            out = json.loads(done.stdout)
            assert out["code"] == 0, out
            return out["said"]

        # Control: an active row still absorbs a near match.
        assert "deduped=1" in near_import() and list(_facts(right)) == [mine], _facts(right)
        right.expire(mine)
        for counts in ("added=1", " skipped=1 malformed=0"):
            said = near_import()
            assert counts in said, said
            assert _facts(right) == {mine: ("", EXPIRED), incoming: ("", later)}, (
                _facts(right))


if __name__ == "__main__":
    _suite = unittest.TestSuite(
        unittest.FunctionTestCase(check) for name, check in sorted(globals().items())
        if name.startswith("test_") and callable(check)
    )
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(_suite).wasSuccessful())
