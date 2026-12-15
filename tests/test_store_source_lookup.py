"""Additional native regression cases for quiet and bounded live-WAL probes."""

from contextlib import closing
from itertools import chain, repeat
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from time import monotonic, sleep
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_guard  # noqa: E402, F401

from frozen.run_669_source_lookup import COMMANDS, NAMESPACE, ROWS, fingerprint, invoke


def create_store(writer):
    assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute(
        "CREATE TABLE memory (namespace TEXT, type TEXT, source_ref TEXT, superseded_at TEXT)"
    )
    writer.executemany("INSERT INTO memory VALUES (?, ?, ?, ?)", ROWS)
    writer.commit()


def assert_available(script, ref, expected):
    for command in COMMANDS:
        code, stdout, stderr = invoke(script, command, ref)
        assert code == 0 and json.loads(stdout) == {"exists": expected}, (command, code, stdout, stderr)


def assert_unavailable(script, ref, *, limit_s):
    elapsed = {}
    for command in COMMANDS:
        start = monotonic()
        code, stdout, stderr = invoke(script, command, ref)
        elapsed[command] = monotonic() - start
        assert code == 1 and not stdout, (command, code, stdout, stderr)
        assert f"[zmem] {command} failed" in stderr, (command, stderr)
        assert elapsed[command] < limit_s, (command, elapsed[command])
    return elapsed


def quiet_wal(store, script):
    with closing(sqlite3.connect(store)) as writer:
        create_store(writer)
        assert writer.execute(
            "SELECT source_ref FROM memory WHERE source_ref = 'source:present'"
        ).fetchone() == ("source:present",)
    before = fingerprint(store)
    assert set(before) == {""}
    assert_available(script, "source:present", True)
    assert_available(script, "source:absent", False)
    assert fingerprint(store) == before, "a quiet WAL-mode lookup created or changed a live file"


def invalid_wal(store, script):
    with closing(sqlite3.connect(store)) as writer:
        create_store(writer)
    wal = Path(str(store) + "-wal")
    assert not wal.exists()
    wal.write_bytes(b"not a WAL" * 4)
    before = fingerprint(store)
    assert_unavailable(script, "source:present", limit_s=3.0)
    assert fingerprint(store) == before


def held_wal(store, script):
    ready = store.with_name("writer.ready")
    writer_code = """
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import sys
sys.path.insert(0, sys.argv[1])
from test_store_source_lookup import create_store
with closing(sqlite3.connect(sys.argv[2])) as writer:
    assert writer.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone() == ("exclusive",)
    create_store(writer)
    Path(sys.argv[3]).touch()
    os.read(0, 1)
"""
    with subprocess.Popen(
        [sys.executable, "-B", "-c", writer_code, str(Path(__file__).parent), str(store), str(ready)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
    ) as writer:
        try:
            until = monotonic() + 5.0
            while not ready.exists() and writer.poll() is None and monotonic() < until:
                sleep(0.01)
            assert ready.exists() and writer.poll() is None, "exclusive writer did not start"
            assert Path(str(store) + "-wal").is_file()
            try:
                with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True, timeout=0)) as reader:
                    reader.execute("SELECT source_ref FROM memory").fetchone()
            except sqlite3.OperationalError as error:
                assert "locked" in str(error).lower(), error
            else:
                raise AssertionError("native read oracle did not observe the held WAL lock")
            main_before = fingerprint(store)[""]
            print(json.dumps(assert_unavailable(script, "source:present", limit_s=3.0)), flush=True)
            assert fingerprint(store)[""] == main_before, "locked lookup changed the main database"
        finally:
            writer.stdin.close()
            try:
                writer.wait(timeout=3)
            except subprocess.TimeoutExpired:
                writer.kill()
                writer.wait(timeout=3)
                raise
        assert writer.returncode == 0
    assert_available(script, "source:present", True)


def slow_wal(store, script):
    with closing(sqlite3.connect(store)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("""
            CREATE VIEW memory AS
            WITH RECURSIVE seq(n) AS (
                VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<1000000000
            )
            SELECT 'project:source-fixture' AS namespace, 'lesson' AS type,
                   'source:synthetic-' || n AS source_ref, NULL AS superseded_at
            FROM seq
        """)
        writer.commit()
        assert Path(str(store) + "-wal").stat().st_size > 32
        with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True, timeout=0)) as oracle:
            oracle.set_progress_handler(lambda: 1, 10000)
            try:
                oracle.execute(
                    "SELECT 1 FROM memory WHERE source_ref='source:absent' LIMIT 1"
                ).fetchone()
            except sqlite3.OperationalError as error:
                assert "interrupted" in str(error).lower(), error
            else:
                raise AssertionError("the native oracle completed the slow query")
        before = fingerprint(store)
        print(json.dumps(assert_unavailable(script, "source:absent", limit_s=3.0)), flush=True)
        assert fingerprint(store)[""] == before[""], "slow lookup changed the main database"
        writer.execute("DROP VIEW memory")
        writer.execute("CREATE TABLE memory (namespace TEXT, type TEXT, source_ref TEXT, superseded_at TEXT)")
        writer.executemany("INSERT INTO memory VALUES (?, ?, ?, ?)", ROWS)
        writer.commit()
        assert_available(script, "source:present", True)


def worker_deadline(base, store, script):
    with closing(sqlite3.connect(store)) as writer:
        create_store(writer)
    from storelib import source_lookup

    with patch.object(source_lookup, "monotonic", side_effect=chain([0.0], repeat(0.251))):
        try:
            source_lookup._read_source(store, "source:present", NAMESPACE, immutable=True)
        except TimeoutError:
            pass
        else:
            raise AssertionError("lookup returned an answer after its deadline")

    worker = base / "slow-worker.py"
    worker.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    with patch.object(source_lookup, "__file__", str(worker)):
        worker.write_text("raise SystemExit(0)\n", encoding="utf-8")
        try:
            source_lookup._live_wal_lookup(store, "source:present", NAMESPACE)
        except OSError:
            pass
        else:
            raise AssertionError("default exit status carried a truth value")
    worker.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    original_popen = subprocess.Popen

    for interrupt in (False, True):
        children = []

        def start(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            children.append(child)
            if interrupt:
                original_wait = child.wait

                def wait(timeout=None):
                    if timeout is not None:
                        raise KeyboardInterrupt
                    return original_wait()

                child.wait = wait
            return child

        expected_failure = KeyboardInterrupt if interrupt else TimeoutError
        began = monotonic()
        with patch.object(source_lookup, "__file__", str(worker)), patch.object(
            source_lookup.subprocess, "Popen", side_effect=start
        ):
            try:
                source_lookup._live_wal_lookup(store, "source:present", NAMESPACE)
            except expected_failure:
                pass
            else:
                raise AssertionError("lookup succeeded after timeout or interruption")

        assert monotonic() - began < 3.0
        assert len(children) == 1
        assert children[0].returncode is not None, "worker was not reaped"
        print(f"worker {children[0].pid} exit {children[0].returncode}, interrupted={interrupt}")


def live_latency(store, script):
    from statistics import median
    from storelib import source_lookup

    worker_times = []
    cli_times = []
    lookup = source_lookup._live_wal_lookup

    def timed_worker(*args, **kwargs):
        started = monotonic()
        try:
            return lookup(*args, **kwargs)
        finally:
            worker_times.append(1000 * (monotonic() - started))

    with closing(sqlite3.connect(store)) as writer:
        create_store(writer)
        assert Path(str(store) + "-wal").stat().st_size > 32
        before = fingerprint(store)[""]
        with patch.object(source_lookup, "_live_wal_lookup", side_effect=timed_worker):
            for sample in range(12):
                ref = "source:present" if sample % 2 == 0 else "source:absent"
                for command in COMMANDS:
                    started = monotonic()
                    code, stdout, stderr = invoke(script, command, ref)
                    cli_times.append(1000 * (monotonic() - started))
                    assert code == 0 and json.loads(stdout) == {"exists": sample % 2 == 0}, (
                        command, ref, code, stdout, stderr
                    )
        assert fingerprint(store)[""] == before

    assert len(worker_times) == len(cli_times) == 24
    worker_p95 = sorted(worker_times)[22]
    print(json.dumps({
        "cold_worker_ms": worker_times[0],
        "worker_p50_ms": median(worker_times), "worker_p95_ms": worker_p95,
        "worker_max_ms": max(worker_times), "worker_samples_ms": worker_times,
        "cli_p50_ms": median(cli_times), "cli_max_ms": max(cli_times),
        "sqlite": sqlite3.sqlite_version, "interpreter": str(source_lookup._worker_interpreter()),
    }), flush=True)
    assert worker_p95 <= 550 and max(worker_times) <= 650

def protected_store_link(store, script):
    protected = store.parent.parent / "protected"
    protected.mkdir()
    target = protected / store.name
    store.symlink_to(target)
    with closing(sqlite3.connect(target)) as writer:
        create_store(writer)
        assert Path(str(target) + "-wal").is_file()
        main_before = fingerprint(target)[""]
        with patch.dict(os.environ, {"OneDrive": str(protected)}):
            assert_unavailable(script, "source:present", limit_s=3.0)
        assert fingerprint(target)[""] == main_before


def main(case):
    scenarios = {
        "quiet-wal": quiet_wal, "invalid-wal": invalid_wal,
        "held-wal": held_wal, "slow-wal": slow_wal,
        "protected-store-link": protected_store_link,
    }
    root = Path(__file__).resolve().parents[1]
    store_script = root / "skills/memory/scripts/store.py"
    with tempfile.TemporaryDirectory(prefix="zmem-669-guard-") as scratch:
        base = Path(scratch)
        data = base / "data"
        staging = base / "staging"
        data.mkdir()
        staging.mkdir()
        store = data / "store.sqlite"
        with patch.dict(os.environ, {
            "ZMEM_DATA": str(data), "ZMEM_STORE": str(store), "ZMEM_MODEL_AUTODOWNLOAD": "0",
        }), patch.object(tempfile, "tempdir", str(staging)), patch.object(
            sys, "path", [str(store_script.parent), *sys.path]
        ):
            if case == "worker-deadline":
                worker_deadline(base, store, store_script)
            elif case == "latency":
                live_latency(store, store_script)
            else:
                scenarios[case](store, store_script)
            assert not any(staging.iterdir()), f"{case}: lookup left scratch files"
    print(f"{case} passed with SQLite {sqlite3.sqlite_version}", flush=True)


if __name__ == "__main__":
    selected = sys.argv[1] if len(sys.argv) > 1 else "all"
    if selected != "all":
        main(selected)
    else:
        frozen = Path(__file__).parent / "frozen" / "run_669_source_lookup.py"
        subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(frozen), "all"],
            stdin=subprocess.DEVNULL, check=True, timeout=105,
        )
        scenarios = ["quiet-wal", "invalid-wal", "held-wal", "slow-wal", "worker-deadline"]
        # Creating a file symlink on Windows may require an elevated token.
        if sys.platform != "win32":
            scenarios.append("protected-store-link")
        for scenario in scenarios:
            subprocess.run(
                [sys.executable, "-B", "-X", "utf8", __file__, scenario],
                stdin=subprocess.DEVNULL, check=True, timeout=20,
            )
