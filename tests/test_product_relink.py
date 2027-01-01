"""Issue #633: restore missing index keys from the vectors in ``memory``.

Every check runs the real ``store.py`` on a scratch store that the normal
writer filled. Where sqlite-vec is missing, a plain table takes the place of
``memory_vec``: it keeps the same rows, but it cannot show how vec0 stores or
rolls them back. Each run prints which of the two it used.

Run: python tests/test_product_relink.py
"""

from __future__ import annotations

import atexit
import concurrent.futures
import contextlib
import functools
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-633-")).resolve()
atexit.register(shutil.rmtree, _SCRATCH, True)
os.environ["ZMEM_STORE"] = str(_SCRATCH / "guard-pin.sqlite")
os.environ["ZMEM_DATA"] = str(_SCRATCH)

sys.path.insert(0, str(ROOT / "tests"))
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)

WAIT_S = 120
DIM = 16  # the width of the ``fake`` profile
HAVE_VEC = (importlib.util.find_spec("sqlite_vec") is not None
            and hasattr(sqlite3.Connection, "enable_load_extension"))
# The CI job installs sqlite-vec, so a run without it there is a hole.
assert HAVE_VEC or os.environ.get("GITHUB_ACTIONS") != "true", "CI needs sqlite-vec"

# No word is in two texts, so no write can fold one row into another.
TEXTS = {
    "kept": "Harbor cranes start before sunrise",
    "lost": "Violet turbines need quarterly grease",
    "lost_too": "Magnetic couplings prefer brass shims",
    "expired": "Pressure gauge reads forty bar",
    "text_only": "Archive boxes live under staircase",
    "narrow": "Copper kettles whistle near midnight",
    "foreign": "Walnut veneer dislikes humid cellars",
    "broken": "Falcon nests occupy bridge towers",
    "retired": "Lanterns once burned whale oil",
}
LOST = ("lost", "lost_too", "expired")

# Runs store.py's main() after a named fault was put in place.
_FAULTY = """
import os, sqlite3, sys
sys.path.insert(0, sys.argv.pop(1))
fault = sys.argv.pop(1)
from storelib import backup, cli, rekey
exec(fault)
sys.argv[0] = "store.py"
cli.main()
"""
NO_MODEL = """
import embed_profiles
embed_profiles.fake_embed = lambda text: os._exit(97)
"""
SECOND_KEY = """
class Flaky(sqlite3.Connection):
    keys = 0
    def execute(self, sql, *rest):
        if sql.lstrip().startswith("INSERT INTO memory_vec"):
            self.keys += 1
            if self.keys == 2:
                %s
        return super().execute(sql, *rest)
connect = sqlite3.connect
sqlite3.connect = lambda *args, **named: connect(*args, **{**named, "factory": Flaky})
"""
LOST_ANSWER = """
commit = rekey._commit
def commit_and_die(conn):
    commit(conn)
    os._exit(9)
rekey._commit = commit_and_die
"""
BAD_SNAPSHOT = """
backup.counts_agree = lambda *counts: (False, "row count mismatch")
"""
RELINK_COPIES = "backup._ensure_backup_dir().glob('prerestore-relink-*.sqlite')"
LOST_SNAPSHOT = SECOND_KEY % f"[copy.unlink() for copy in {RELINK_COPIES}]"
CHANGED_SNAPSHOT = SECOND_KEY % f"[copy.write_bytes(b'x') for copy in {RELINK_COPIES}]"
RETENTION = SECOND_KEY % "backup.apply_retention(two_backups(), 1)" + """
def two_backups():
    folder = backup._ensure_backup_dir()
    for name, when in (("store-older", 1), ("store-newer", 4102444800)):
        made = folder / (name + ".sqlite")
        made.touch()
        os.utime(made, (when, when))
    return folder
"""
# Neither process starts its repair before the other one is ready.
TOGETHER = """
import time
apply = cli.apply_vector_relink
def apply_together(conn, path, token):
    gate = path.parent.parent
    (gate / f"ready-{os.getpid()}").touch()
    while len(list(gate.glob("ready-*"))) < 2:
        time.sleep(0.01)
    return apply(conn, path, token)
cli.apply_vector_relink = apply_together
"""


def _env(folder, **changes):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("ZMEM_")
           and key not in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")}
    env.update(ZMEM_STORE=str(folder / "store.sqlite"), ZMEM_DATA=str(folder),
               ZMEM_EMBED_PROFILE="fake", ZMEM_MODEL_AUTODOWNLOAD="0",
               ZMEM_MODELS_DIR=str(folder / "no-models"))
    env.update(changes)
    return {key: value for key, value in env.items() if value is not None}


def _cli(folder, *argv, code=0, fault=None, **changes):
    start = ([str(SCRIPTS / "store.py")] if fault is None
             else ["-c", _FAULTY, str(SCRIPTS), fault])
    done = subprocess.run(
        [sys.executable, "-X", "utf8", *start, *argv], env=_env(folder, **changes),
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", timeout=WAIT_S)
    assert code is None or done.returncode == code, (
        argv, done.returncode, done.stdout, done.stderr)
    return done


def _relink(folder, *argv, **options):
    done = _cli(folder, "reembed", "--relink", *argv, **options)
    assert len(done.stdout.splitlines()) == 1, done.stdout
    for text in TEXTS.values():
        assert text not in done.stdout + done.stderr
        assert hashlib.sha256(text.encode("utf-8")).hexdigest() not in done.stdout
    return json.loads(done.stdout)


@contextlib.contextmanager
def _db(folder):
    conn = sqlite3.connect(folder / "store.sqlite")
    try:
        if HAVE_VEC:
            import sqlite_vec
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


def _change(folder, sql, mid):
    with _db(folder) as conn:
        conn.execute(sql, {"id": mid, "blob": struct.pack(f"<{DIM}f", *[0.25] * DIM)})
        assert conn.total_changes, sql


def _keys(folder):
    with _db(folder) as conn:
        return sorted(conn.execute("SELECT memory_id, embedding FROM memory_vec"))


def _tables(folder):
    """Every ordinary table. The data of a virtual table is in such tables."""
    with _db(folder) as conn:
        return {name: list(conn.execute(f'SELECT * FROM "{name}"'))
                for name, sql in conn.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='table'").fetchall()
                if not (sql or "").upper().startswith("CREATE VIRTUAL")}


def _own(name, tables):
    """The rows of a table without the counters that vec0 keeps for itself."""
    return [row for row in tables[name] if name != "sqlite_sequence"
            or not row[0].startswith("memory_vec_")]


def _files(folder):
    return {str(path.relative_to(folder)):
            path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob("*")}


def _snapshots(folder):
    return sorted((folder / "backups").glob("*"))


@functools.lru_cache(maxsize=None)
def _seed():
    """A store that the normal writer filled and that then lost some keys."""
    folder = Path(tempfile.mkdtemp(prefix="seed-", dir=_SCRATCH))
    print(f"[relink] memory_vec is {'vec0' if HAVE_VEC else 'a plain table'}",
          file=sys.stderr)
    _cli(folder, "init")
    if not HAVE_VEC:
        with _db(folder) as conn:
            conn.execute(f"CREATE TABLE memory_vec(embedding float[{DIM}], memory_id TEXT)")
    ids = {}
    for name, text in TEXTS.items():
        kind = (["state", "--expiry-class", "metric"] if name == "expired"
                else ["fact"])
        done = _cli(folder, "add", "--namespace", "project:relink", "--type", *kind,
                    "--content", text, "--signal", "test", "--no-dedup", "--json")
        ids[name] = json.loads(done.stdout)["id"]
    written = dict(_keys(folder))
    assert set(written) == set(ids.values()), "the writer left a row without a key"
    assert len(set(written.values())) == len(ids), "two rows have one vector"
    # History keeps its blob and loses its key; that is not a defect.
    _cli(folder, "supersede", "--id", ids["retired"], "--reason", "electric now")

    with _db(folder) as conn:
        for name in set(ids) - {"kept", "retired"}:
            conn.execute("DELETE FROM memory_vec WHERE memory_id=?", (ids[name],))
        conn.execute("UPDATE memory SET embedding=NULL, embedding_model='', "
                     "embedded_at=NULL WHERE id=?", (ids["text_only"],))
        for name, column, value in (
                ("narrow", "embedding", written[ids["narrow"]][:-4]),
                ("foreign", "embedding_model", "minilm-onnx"),
                ("broken", "embedding", struct.pack(f"<{DIM}f", float("nan"),
                                                    *[0.5] * (DIM - 1)))):
            conn.execute(f"UPDATE memory SET {column}=? WHERE id=?", (value, ids[name]))
        assert conn.execute(
            "UPDATE memory_expiry SET inject_until='2020-01-01T00:00:00Z' "
            "WHERE memory_id=?", (ids["expired"],)).rowcount == 1
    return folder, ids, written


def _store():
    """A private copy of the seed store, its ids and the vectors as written."""
    seed, ids, written = _seed()
    folder = Path(tempfile.mkdtemp(prefix="case-", dir=_SCRATCH)) / "data"
    shutil.copytree(seed, folder)
    return folder, ids, written


def _expected(folder, ids, written):
    with _db(folder) as conn:  # a link to a neighbour can raise a revision
        revision = dict(conn.execute("SELECT id, state_rev FROM memory"))
    return [{"id": mid, "revision": revision[mid],
             "blob_sha256": hashlib.sha256(written[mid]).hexdigest()}
            for mid in sorted(ids[name] for name in LOST)]


def test_preview():
    """AC1: the plan names the keys and what it leaves out, and writes nothing."""
    folder, ids, written = _store()
    before = _files(folder)
    plan = _relink(folder)
    assert _files(folder) == before, "the plan wrote a file"

    assert plan["status"] == "ok"
    assert plan["generation"] == int(
        dict(_tables(folder)["meta"])["mutation_generation"]) > 0
    assert plan["space"] == {"dimension": DIM, "marker": "fake"}
    assert plan["eligible"] == _expected(folder, ids, written)
    assert plan["excluded"] == {"text_only": 1, "dimension_mismatch": 1,
                                "model_mismatch": 1, "invalid_blob": 1}
    if HAVE_VEC:  # the census command does not run without it
        # On a copy, because it can leave empty -wal and -shm files.
        census = json.loads(
            _cli(_store()[0], "reembed", "--check", "--json", code=1).stdout)
        assert census["generation"] == plan["generation"]
        assert census["categories"]["embedded_missing_key"]["count"] == 6
    assert len(plan["token"]) == 64
    assert _relink(folder, "--json") == plan, "the same store gave another plan"

    # No confirmation, or a wrong one: no write and no snapshot.
    before = _files(folder)
    for argv in (("--token", plan["token"]),
                 *(("--relink", other) for other in (
                     "--confirm", "--all", "--dry-run", "--check", "--batch=1"))):
        done = _cli(folder, "reembed", *argv, code=2)
        assert "reembed: --" in done.stderr and not done.stdout, argv
    for wrong in ("0" * 64, plan["token"][:-1], "\u00e9", ""):
        assert _relink(folder, "--token", wrong, code=1)["status"] == "refused"
    assert _files(folder) == before

    # A client of a hub must not repair a local file, and must not plan on it.
    for token in ((), ("--token", plan["token"])):
        done = _cli(folder, "reembed", "--relink", *token, code=2, ZMEM_STORE=None,
                    ZMEM_REMOTE_URL="http://127.0.0.1:9/mcp")
        assert "this command runs on the hub" in done.stderr
    # Another profile has other vectors: there is no key to restore for it.
    answer = _relink(folder, code=2, ZMEM_EMBED_PROFILE="minilm")
    assert answer["status"] == "unavailable" and "384" in answer["reason"]
    assert _files(folder) == before

    # Without the table there is no key to restore, but an index to rebuild.
    with _db(folder) as conn:
        conn.execute("DROP TABLE memory_vec")
    assert "reembed" in _relink(folder, code=2)["reason"]


def test_apply():
    """AC2: the confirmed plan restores the keys as the writer left them."""
    folder, ids, written = _store()
    before, keys = _tables(folder), _keys(folder)
    plan = _relink(folder)
    answer = _relink(folder, "--token", plan["token"], fault=NO_MODEL)
    # The control: a path that asks the model does stop there.
    _cli(_store()[0], "reembed", code=97, fault=NO_MODEL)

    lost = [ids[name] for name in LOST]
    assert answer["status"] == "ok"
    assert answer["restored"] == sorted(lost)
    assert answer["generation"] == plan["generation"] + 1
    assert _keys(folder) == sorted(keys + [(mid, written[mid]) for mid in lost])
    after = _tables(folder)
    assert after.keys() == before.keys()
    assert dict(after["meta"]) == {**dict(before["meta"]),
                                   "mutation_generation": str(answer["generation"])}
    for name in before:
        if name != "meta" and not name.startswith("memory_vec"):
            assert _own(name, after) == _own(name, before), name

    # The snapshot is the store from just before the change.
    snapshot, = _snapshots(folder)
    assert Path(answer["snapshot"]["path"]) == snapshot
    assert answer["snapshot"]["sha256"] == hashlib.sha256(snapshot.read_bytes()).hexdigest()
    saved = folder.parent / "saved"
    saved.mkdir()
    shutil.copyfile(snapshot, saved / "store.sqlite")
    assert _tables(saved) == before

    # The token worked once. The answer to a second try changes nothing.
    assert _relink(folder, "--token", plan["token"], code=1)["status"] == "refused"
    assert _tables(folder) == after and _snapshots(folder) == [snapshot]
    again = _relink(folder)
    assert again["eligible"] == [] and again["token"] is None

    # The same holds when the process dies between the commit and its answer.
    folder, ids, written = _store()
    token = _relink(folder)["token"]
    died = _cli(folder, "reembed", "--relink", "--token", token, code=9, fault=LOST_ANSWER)
    snapshot, = _snapshots(folder)
    assert not died.stdout and str(snapshot) in died.stderr
    after = _tables(folder)
    assert set(dict(_keys(folder))) > {ids[name] for name in LOST}
    assert _relink(folder, "--token", token, code=1)["status"] == "refused"
    assert _tables(folder) == after and _snapshots(folder) == [snapshot]


def test_concurrent_apply():
    """AC2: of two processes with one token, exactly one repairs the store."""
    folder, ids, written = _store()
    keys, plan = _keys(folder), _relink(folder)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        answers = [job.result() for job in [
            pool.submit(_relink, folder, "--token", plan["token"],
                        code=None, fault=TOGETHER) for _ in range(2)]]
    # The other one is refused, or it is busy when the first one is slow.
    won, lost = sorted(answers, key=lambda answer: answer["status"] != "ok")
    assert won["status"] == "ok" and won["generation"] == plan["generation"] + 1
    assert lost["status"] == "refused" or "locked" in lost["reason"], lost
    assert _keys(folder) == sorted(
        keys + [(ids[name], written[ids[name]]) for name in LOST])
    assert dict(_tables(folder)["meta"])["mutation_generation"] == str(won["generation"])
    assert len(_snapshots(folder)) == 1


def _replace_file(folder):
    """The same bytes, the same generation, but another store file."""
    shutil.copyfile(folder / "store.sqlite", folder / "other")
    os.replace(folder / "other", folder / "store.sqlite")


STALE = {
    "another blob of the same length":
        "UPDATE memory SET embedding=:blob WHERE id=:id",
    "another text": "UPDATE memory SET content='Rewritten' WHERE id=:id",
    "another revision": "UPDATE memory SET tags='moved' WHERE id=:id",
    "another model": "UPDATE memory SET embedding_model='other' WHERE id=:id",
    "a retired row":
        "UPDATE memory SET superseded_at='2026-01-01T00:00:00Z' WHERE id=:id",
    "a key that is back":
        "INSERT INTO memory_vec(embedding, memory_id) "
        "SELECT embedding, id FROM memory WHERE id=:id",
    "another write":
        "UPDATE meta SET value=value+1 WHERE key='mutation_generation'",
    "a restored store":
        "INSERT INTO meta(key, value) VALUES ('store_incarnation', 'f00d')",
    "a store made anew":
        "UPDATE meta SET value='2020-01-01T00:00:00Z' WHERE key='created_at'",
    "another file": None,
}


def test_reverse():
    """AC3: a stale plan or a failure leaves no partial change behind."""
    for name, sql in STALE.items():
        folder, ids, _ = _store()
        token = _relink(folder)["token"]
        if sql is None:
            _replace_file(folder)
        else:
            _change(folder, sql, ids["lost"])
        before = _tables(folder)
        assert _relink(folder, "--token", token, code=1)["status"] == "refused", name
        assert _tables(folder) == before, name
        assert not _snapshots(folder), name

    # A failure or a crash after the first of three keys.
    folder, ids, written = _store()
    before, token = _tables(folder), _relink(folder)["token"]
    answer = _relink(folder, "--token", token, code=2,
                     fault=SECOND_KEY % "raise sqlite3.OperationalError('disk I/O error')")
    assert answer == {"status": "unavailable", "reason": "disk I/O error"}
    assert _tables(folder) == before
    _cli(folder, "reembed", "--relink", "--token", token, code=9,
         fault=SECOND_KEY % "os._exit(9)")
    assert _tables(folder) == before
    assert len(_snapshots(folder)) == 2

    # No verified snapshot, no change.
    known = _snapshots(folder)
    answer = _relink(folder, "--token", token, code=2, fault=BAD_SNAPSHOT)
    assert "row count mismatch" in answer["reason"]
    blocked = folder.parent / "no-folder"
    blocked.write_text("", encoding="utf-8")
    _relink(folder, "--token", token, code=2, ZMEM_BACKUP_DIR=str(blocked))
    assert _tables(folder) == before and _snapshots(folder) == known

    # Nor when the snapshot changes or disappears meanwhile.
    for fault in (CHANGED_SNAPSHOT, LOST_SNAPSHOT):
        answer = _relink(folder, "--token", token, code=2, fault=fault)
        assert "recovery snapshot is gone or changed" in answer["reason"]
        assert _tables(folder) == before

    # The retention of a backup that runs meanwhile leaves the snapshot alone.
    answer = _relink(folder, "--token", token, fault=RETENTION)
    assert [path.name for path in _snapshots(folder)] == [
        Path(answer["snapshot"]["path"]).name, "store-newer.sqlite"]

    # None of this used the token: the plan is still exact. Its snapshot
    # brings the earlier state back, and does not bring the token back.
    folder, ids, written = _store()
    before, keys = _tables(folder), _keys(folder)
    token = _relink(folder)["token"]
    _relink(folder, "--token", token, code=2, fault=BAD_SNAPSHOT)
    snapshot = _relink(folder, "--token", token)["snapshot"]["path"]
    assert _keys(folder) != keys
    _cli(folder, "restore", "--from", snapshot, "--force")
    assert _keys(folder) == keys
    assert _tables(folder)["memory"] == before["memory"]
    assert _relink(folder, "--token", token, code=1)["status"] == "refused"
    assert _keys(folder) == keys
    plan = _relink(folder)
    assert plan["eligible"] == _expected(folder, ids, written) and plan["token"] != token


if __name__ == "__main__":
    _suite = unittest.TestSuite(
        unittest.FunctionTestCase(check) for name, check in sorted(globals().items())
        if name.startswith("test_") and callable(check))
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(_suite).wasSuccessful())
