"""Public acceptance checks for issue #609, using the real sqlite-vec table."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
BUILDER = TESTS / "fixtures" / "rekey" / "build_fixture.py"
MAX_CHILD_OUTPUT_BYTES = 65536
sys.path.insert(0, str(TESTS))
import _store_guard  # noqa: E402,F401


def _terminate_child(proc):
    """Stop the direct Python helper process owned by this test."""
    if proc.poll() is not None:
        return
    proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _run(args, env, timeout=60):
    proc = subprocess.Popen(
        args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    output = {"stdout": bytearray(), "stderr": bytearray()}
    exceeded = {"stream": None}
    reader_errors = []

    def drain(name, stream):
        try:
            captured = output[name]
            while True:
                remaining = MAX_CHILD_OUTPUT_BYTES + 1 - len(captured)
                chunk = stream.read(min(4096, remaining))
                if not chunk:
                    return
                captured.extend(chunk)
                if len(captured) > MAX_CHILD_OUTPUT_BYTES:
                    exceeded["stream"] = name
                    return
        except OSError as exc:
            reader_errors.append((name, exc))

    readers = [
        threading.Thread(target=drain, args=(name, stream), daemon=True)
        for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr))
    ]
    deadline = time.monotonic() + timeout
    timed_out = False
    started_readers = []
    try:
        for reader in readers:
            reader.start()
            started_readers.append(reader)
        while proc.poll() is None:
            if exceeded["stream"] is not None:
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.01)
        if exceeded["stream"] is not None or timed_out:
            _terminate_child(proc)
        else:
            proc.wait()
    finally:
        if proc.poll() is None:
            _terminate_child(proc)
        for reader in started_readers:
            reader.join(timeout=5)
        for reader, stream in zip(readers, (proc.stdout, proc.stderr)):
            if not reader.is_alive():
                stream.close()

    if any(reader.is_alive() for reader in started_readers):
        raise AssertionError("child output reader did not stop after process cleanup")
    if reader_errors:
        name, error = reader_errors[0]
        raise AssertionError(f"child {name} reader failed: {error}")
    if exceeded["stream"] is not None:
        raise AssertionError(
            f"child {exceeded['stream']} exceeded {MAX_CHILD_OUTPUT_BYTES} bytes"
        )
    if timed_out:
        raise subprocess.TimeoutExpired(args, timeout)
    stdout = io.TextIOWrapper(io.BytesIO(output["stdout"]), encoding="utf8").read()
    stderr = io.TextIOWrapper(io.BytesIO(output["stderr"]), encoding="utf8").read()
    return proc.returncode, stdout, stderr


def test_run_bounds_each_stream_at_exact_limit():
    for stream in ("stdout", "stderr"):
        child_code = ("import sys; data=b'x'*65536; "
                      f"sys.{stream}.buffer.write(data); sys.{stream}.flush()")
        exit_code, out, err = _run(
            [sys.executable, "-c", child_code], os.environ.copy(), timeout=5
        )
        assert exit_code == 0
        assert len(out.encode("utf8")) == (MAX_CHILD_OUTPUT_BYTES if stream == "stdout" else 0)
        assert len(err.encode("utf8")) == (MAX_CHILD_OUTPUT_BYTES if stream == "stderr" else 0)


def test_run_stops_child_when_either_stream_exceeds_limit():
    for stream in ("stdout", "stderr"):
        code = ("import sys, time; "
                f"sys.{stream}.buffer.write(b'x'*65537); "
                f"sys.{stream}.flush(); time.sleep(30)")
        try:
            _run([sys.executable, "-c", code], os.environ.copy(), timeout=1)
        except AssertionError as exc:
            assert f"{stream} exceeded {MAX_CHILD_OUTPUT_BYTES} bytes" in str(exc)
        else:
            raise AssertionError(f"{stream} output over the limit was accepted")


def _build(tmp_path):
    env = os.environ.copy()
    env.update({"ZMEM_STORE": str(tmp_path / "store.sqlite"),
                "ZMEM_DATA": str(tmp_path / "data"),
                "ZMEM_MODELS_DIR": str(tmp_path / "no-models"),
                "ZMEM_MODEL_AUTODOWNLOAD": "0", "PYTHONUTF8": "1"})
    env.pop("ZMEM_EMBED_PROFILE", None)
    Path(env["ZMEM_DATA"]).mkdir()
    code, out, err = _run([sys.executable, str(BUILDER), env["ZMEM_STORE"]], env)
    assert code == 0, (out, err)
    return Path(env["ZMEM_STORE"]), env


def _connect(path):
    import pytest

    sqlite_vec = pytest.importorskip("sqlite_vec", reason="sqlite-vec required for census")

    conn = sqlite3.connect(str(path), timeout=5)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    return conn


def _check(env, *args, timeout=60):
    return _run([sys.executable, str(SCRIPTS / "store.py"),
                 "reembed", "--check", *args], env, timeout)


def _digest(path):
    digest = hashlib.sha256()
    # Read-only WAL opens may create/remove empty WAL and SHM bookkeeping.
    for item in (path, Path(str(path) + "-wal")):
        digest.update(item.name.encode())
        digest.update(item.read_bytes() if item.exists() else b"")
    return digest.hexdigest()


def _expected(conn):
    """Calculate expected sets in Python from independent table reads."""
    rows = conn.execute("SELECT id, embedding, superseded_at FROM memory").fetchall()
    key_rows = [row[0] for row in conn.execute("SELECT memory_id FROM memory_vec")]
    keys = set(key_rows)
    live = [(ident, blob) for ident, blob, retired in rows if retired is None]
    without_blob = sorted(ident for ident, blob in live if blob is None)
    missing_blob_keys = sorted(ident for ident, blob in live if blob is not None and ident not in keys)
    all_ids = {ident for ident, _, _ in rows}
    orphans = sorted(ident for ident in key_rows if ident not in all_ids)
    bad = sorted(ident for ident, blob in live if blob is not None and len(blob) != 1536)
    return {
        "status": "ok",
        "legacy": {"missing": sum(ident not in keys for ident, _ in live),
                   "orphan": len(orphans), "dimension": len(bad)},
        "coverage": {"active": len(live), "without_blob": len(without_blob),
                     "embedded_without_key": len(missing_blob_keys),
                     "orphan_keys": len(orphans), "dimension_mismatch": len(bad)},
        "examples": {"without_blob": without_blob[:10], "embedded_without_key": missing_blob_keys[:10],
                     "orphan_keys": sorted(set(orphans))[:10], "dimension_mismatch": bad[:10]},
        "payload_integrity": "unchecked",
    }


def _assert_result(actual, expected):
    for key in expected:
        assert actual[key] == expected[key], (key, actual[key], expected[key])


def _identity(conn):
    rows = dict(conn.execute(
        "SELECT key, value FROM meta WHERE key IN ('mutation_generation','store_incarnation')"
    ))
    return {"store_generation": str(rows.get("mutation_generation") or "0"),
            "store_incarnation": str(rows.get("store_incarnation") or "")}


def test_json_census_rejects_nonlocal_store_before_connect(monkeypatch, tmp_path, capsys):
    import pytest

    pytest.importorskip("sqlite_vec", reason="storelib CLI dependencies required")
    sys.path.insert(0, str(SCRIPTS))
    from storelib import cli

    store_path = tmp_path / "blocked-store.sqlite"
    connect = mock.Mock(side_effect=AssertionError("SQLite must not be opened"))
    refuse = mock.Mock(side_effect=ValueError("refusing non-local store path"))
    monkeypatch.setattr(cli, "STORE_PATH", store_path)
    monkeypatch.setattr(cli.sqlite3, "connect", connect)
    monkeypatch.setattr(cli._schema_host, "assert_local_fs", refuse)

    assert cli._cmd_reembed_census_json() == 2
    report = json.loads(capsys.readouterr().out)
    assert report == {"status": "unavailable", "reason": "refusing non-local store path"}
    refuse.assert_called_once_with(store_path)
    connect.assert_not_called()


def test_coverage(tmp_path):
    path, env = _build(tmp_path)
    blob = struct.pack("<384f", *([0.125] * 384))
    with contextlib.closing(_connect(path)) as conn:
        conn.execute("UPDATE memory SET embedding=NULL WHERE id='fixture-01'")
        conn.execute("DELETE FROM memory_vec WHERE memory_id='fixture-01'")
        conn.execute("DELETE FROM memory_vec WHERE memory_id='fixture-02'")
        conn.execute("UPDATE memory SET embedding=? WHERE id='fixture-03'", (b"bad",))
        conn.execute("UPDATE memory SET superseded_at='2026-02-01' WHERE id='fixture-04'")
        conn.execute("INSERT INTO memory_vec(embedding,memory_id) VALUES (?,?)", (blob, "orphan-01"))
        conn.execute("INSERT INTO memory_vec(embedding,memory_id) VALUES (?,?)", (blob, "orphan-01"))
        conn.execute("INSERT INTO memory_vec(embedding,memory_id) VALUES (?,?)", (blob, "fixture-05"))
        for i in range(12):
            conn.execute(
                "INSERT INTO memory(id,namespace,type,content,confidence,signal,"
                "valid_from,ingestion_ts,taint) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"text-{i:02d}", "user:test", "fact", "text", 0.9, "fixture",
                 "2026-01-01", "2026-01-01", "trusted_internal"))
        conn.commit()
        expected = _expected(conn)
        identity = _identity(conn)
    before = _digest(path)
    wal = Path(str(path) + "-wal")
    assert not wal.exists()
    code, out, err = _check(env)
    legacy = expected["legacy"]
    assert code == 1 and not err, (code, out, err)
    assert out == (f"reembed check: {sum(legacy.values())} inconsistencies "
                   f"(missing={legacy['missing']}, orphan={legacy['orphan']}, "
                   f"dimension={legacy['dimension']})\n")
    assert _digest(path) == before
    assert not wal.exists() and not Path(str(path) + "-shm").exists()


    code, out, err = _check(env, "--json")
    assert code == 1 and not err, (code, out, err)
    report = json.loads(out)
    _assert_result(report, expected)
    _assert_result(report, identity)
    assert _digest(path) == before


def test_missing_native_index_returns_blob_census(tmp_path):
    path, env = _build(tmp_path)
    with contextlib.closing(_connect(path)) as conn:
        conn.execute("DROP TABLE memory_vec")
        conn.execute("UPDATE memory SET embedding_model='fixture-empty', embedding=x'' "
                     "WHERE id='fixture-01'")
        conn.execute("UPDATE memory SET embedding_model='fixture-none', embedding=NULL "
                     "WHERE id='fixture-02'")
        conn.execute("UPDATE memory SET embedding_model='fixture-nonempty', embedding=x'01' "
                     "WHERE id='fixture-03'")
        conn.commit()
        expected = {}
        for revision, blob in conn.execute(
            "SELECT embedding_model,embedding FROM memory WHERE superseded_at IS NULL"
        ):
            revision = revision or ""
            row = expected.setdefault(
                revision, {"revision": revision, "active": 0, "nonempty_blobs": 0}
            )
            row["active"] += 1
            row["nonempty_blobs"] += bool(blob)
        identity = _identity(conn)
    before = _digest(path)
    code, out, err = _check(env)
    assert code == 0 and not err, (code, out, err)
    assert out == "reembed check: native_index_absent (blob census)\n" + "".join(
        f"  revision {v['revision'] or '(none)'}: {v['active']} live rows, "
        f"{v['nonempty_blobs']} with blob, {v['nonempty_blobs']} missing native index entry\n"
        for _, v in sorted(expected.items())
    )
    code, out, err = _check(env, "--json")
    assert code == 0 and not err, (code, out, err)
    assert json.loads(out) == {
        "status": "native_index_absent",
        "blobs_by_revision": [value for _, value in sorted(expected.items())],
        **identity,
    }
    assert _digest(path) == before

    with contextlib.closing(_connect(path)) as conn:
        conn.execute("CREATE TABLE memory_vec (unknown TEXT)")
        conn.commit()
    code, out, err = _check(env, "--json")
    assert code == 2 and not err, (code, out, err)
    assert json.loads(out)["status"] == "unavailable"


def test_json_census_coerces_store_identity_metadata(tmp_path):
    path, env = _build(tmp_path)
    with contextlib.closing(_connect(path)) as conn:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                     ("mutation_generation", sqlite3.Binary(b"generation-bytes")))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                     ("store_incarnation", sqlite3.Binary(b"incarnation-bytes")))
        conn.commit()

    code, out, err = _check(env, "--json")
    assert code in (0, 1) and not err, (code, out, err)
    report = json.loads(out)
    assert report["status"] == "ok", report
    assert code == int(any(report["legacy"].values()))
    assert report["store_generation"] == "b'generation-bytes'"
    assert report["store_incarnation"] == "b'incarnation-bytes'"
    assert isinstance(report["store_generation"], str)
    assert isinstance(report["store_incarnation"], str)

    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("DELETE FROM meta WHERE key IN (?, ?)",
                     ("mutation_generation", "store_incarnation"))
        conn.commit()
    code, out, err = _check(env, "--json")
    report = json.loads(out)
    assert report["status"] == "ok", (code, report, err)
    assert code == int(any(report["legacy"].values())) and not err, (code, out, err)
    assert report["store_generation"] == "0"
    assert report["store_incarnation"] == ""

    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TABLE meta")
        conn.commit()
    code, out, err = _check(env, "--json")
    report = json.loads(out)
    assert code == 2 and not err, (code, out, err)
    assert report["status"] == "unavailable"


def _run_race_driver(path):
    """Commit a WAL writer after the reader fetches its first census result."""
    sys.path.insert(0, str(SCRIPTS))
    from storelib import cli

    open_original = cli.open_census_snapshot
    fired = False

    def swap():
        nonlocal fired
        if fired:
            return
        fired = True
        with contextlib.closing(_connect(path)) as writer:
            writer.execute("UPDATE memory SET embedding=CASE id WHEN 'fixture-01' THEN ? "
                           "WHEN 'fixture-02' THEN NULL ELSE embedding END "
                           "WHERE id IN ('fixture-01','fixture-02')",
                           (struct.pack("<384f", *([0.125] * 384)),))
            writer.execute(
                "INSERT INTO meta(key,value) VALUES ('mutation_generation','1') "
                "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1"
            )
            writer.commit()

    class Cursor:
        def __init__(self, inner):
            self.inner = inner

        def fetchone(self):
            result = self.inner.fetchone()
            swap()
            return result

        def fetchall(self):
            result = self.inner.fetchall()
            swap()
            return result

        def fetchmany(self, *args):
            result = self.inner.fetchmany(*args)
            swap()
            return result

        def __iter__(self):
            rows = list(self.inner)
            swap()
            return iter(rows)

        def __getattr__(self, key):
            return getattr(self.inner, key)

    class Connection:
        def __init__(self, inner):
            self.inner = inner

        def execute(self, statement, *args):
            cursor = self.inner.execute(statement, *args)
            sql = " ".join(statement.lower().split())
            return Cursor(cursor) if "from memory" in sql or "join memory" in sql else cursor

        def __getattr__(self, key):
            return getattr(self.inner, key)

    captured, errors = io.StringIO(), io.StringIO()
    with mock.patch.object(cli, "open_census_snapshot",
                           lambda *a, **kw: Connection(open_original(*a, **kw))):
        with mock.patch.object(sys, "argv", ["store.py", "reembed", "--check", "--json"]):
            with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(errors):
                try:
                    cli.main()
                except SystemExit as exc:
                    exit_code = exc.code
                else:
                    exit_code = 0
    print(json.dumps({"fired": fired, "exit": exit_code, "stdout": captured.getvalue(),
                      "stderr": errors.getvalue()}))


def _run_unavailable_driver():
    """Force the real CLI's snapshot opener to report an unavailable store."""
    sys.path.insert(0, str(SCRIPTS))
    from storelib import cli

    captured, errors = io.StringIO(), io.StringIO()
    with mock.patch.object(cli, "open_census_snapshot",
                           side_effect=sqlite3.OperationalError("database is locked")):
        with mock.patch.object(sys, "argv", ["store.py", "reembed", "--check", "--json"]):
            with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(errors):
                try:
                    cli.main()
                except SystemExit as exc:
                    exit_code = exc.code
                else:
                    exit_code = 0
    print(json.dumps({"exit": exit_code, "stdout": captured.getvalue(),
                      "stderr": errors.getvalue()}))


def test_snapshot(tmp_path):
    path, env = _build(tmp_path)
    with contextlib.closing(_connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        conn.execute("UPDATE memory SET embedding=NULL WHERE id='fixture-01'")
        conn.commit()
        assert Path(str(path) + "-wal").exists()
        digest = _digest(path)
        code, out, err = _check(env)
        assert code == 2 and not out and "WAL sidecar" in err, (code, out, err)
        assert _digest(path) == digest
        before = _expected(conn)
        before.update(_identity(conn))
        code, out, err = _run(
            [sys.executable, str(Path(__file__).resolve()), "--race-driver", str(path)], env, 30)
        assert code == 0, (out, err)
        receipt = json.loads(out)
        assert receipt["fired"], "concurrent commit did not occur during census"
        after = _expected(conn)
        after.update(_identity(conn))
    assert before["coverage"] == after["coverage"]
    assert before["examples"] != after["examples"]
    assert before["store_generation"] != after["store_generation"]
    assert receipt["exit"] in (0, 1), receipt
    result = json.loads(receipt["stdout"])
    _assert_result(result, before)
    code, out, err = _run(
        [sys.executable, str(Path(__file__).resolve()), "--unavailable-driver", str(path)],
        env, 10)
    assert code == 0, (out, err)
    receipt = json.loads(out)
    assert receipt["exit"] == 2, receipt
    result = json.loads(receipt["stdout"])
    assert result["status"] == "unavailable" and result.get("reason")
    assert result.get("legacy") is None and result.get("coverage") is None


# Frozen baseline from ca8654d37d57b773c062b691321783ebdaf635de.
_BASELINE = (
    "WITH live_memory AS ("
    " SELECT id, embedding, EXISTS(SELECT 1 FROM memory_vec mv "
    " WHERE mv.memory_id=memory.id) AS has_vector "
    " FROM memory WHERE superseded_at IS NULL"
    ") SELECT "
    " COALESCE(SUM(CASE WHEN has_vector=0 THEN 1 ELSE 0 END), 0), "
    " (SELECT COUNT(*) FROM memory_vec mv WHERE NOT EXISTS "
    "  (SELECT 1 FROM memory m WHERE m.id=mv.memory_id)), "
    " COALESCE(SUM(CASE WHEN embedding IS NOT NULL "
    "  AND length(embedding)<>? THEN 1 ELSE 0 END), 0) FROM live_memory"
)


def _extend(conn, start, count):
    blob = struct.pack("<384f", *([0.125] * 384))
    for i in range(start, start + count):
        ident = f"scale-{i:06d}"
        conn.execute("INSERT INTO memory(id,namespace,type,content,confidence,signal,"
                     "valid_from,ingestion_ts,taint,embedding) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (ident, "user:test", "fact", "scale fixture", 0.9, "fixture",
                      "2026-01-01", "2026-01-01", "trusted_internal", blob))
        conn.execute("INSERT INTO memory_vec(embedding,memory_id) VALUES (?,?)", (blob, ident))
    conn.commit()


def test_cost(tmp_path):
    path, env = _build(tmp_path)
    sys.path.insert(0, str(SCRIPTS))
    from storelib.rekey import _embedding_coverage

    with contextlib.closing(_connect(path)) as conn:
        _extend(conn, 0, 1004)  # 20 fixture rows plus 1004 = 1024
        expected = _expected(conn)
        baseline_times, revised_times = [], []
        for trial in range(7):
            measurements = {}
            for name in (("old", "new") if trial % 2 == 0 else ("new", "old")):
                started = time.perf_counter()
                if name == "old":
                    result = conn.execute(_BASELINE, (1536,)).fetchone()
                    assert tuple(result) == tuple(expected["legacy"][k] for k in
                                                  ("missing", "orphan", "dimension"))
                else:
                    result = _embedding_coverage(conn, 384, sample_limit=10)
                    _assert_result(result, expected)
                measurements[name] = time.perf_counter() - started
            baseline_times.append(measurements["old"])
            revised_times.append(measurements["new"])
        old, new = statistics.median(baseline_times), statistics.median(revised_times)
        print("paired SQL seconds baseline", baseline_times, "revised", revised_times,
              "medians", old, new, flush=True)
        assert old > 0 and new <= old * 0.5, (baseline_times, revised_times, old, new)
        _extend(conn, 1004, 15512)
    started = time.monotonic()
    code, out, err = _check(env, "--json", timeout=10)
    elapsed = time.monotonic() - started
    assert code == 0, (code, out, err)
    assert json.loads(out)["coverage"]["active"] == 16536
    print("public command seconds", elapsed, "rows", 16536, flush=True)
    assert elapsed < 10, elapsed


if __name__ == "__main__" and len(sys.argv) == 3:
    if sys.argv[1] == "--race-driver":
        _run_race_driver(Path(sys.argv[2]))
    elif sys.argv[1] == "--unavailable-driver":
        _run_unavailable_driver()
