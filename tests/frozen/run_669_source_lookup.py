"""Native acceptance checks for the public SQLite source lookups."""

from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import mmap
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch


COMMANDS = ("source-exists", "source-ref-exists")
NAMESPACE = "project:source-fixture"
REFS = ("source:present", "source:absent", "source:other", "source:old",
        "source:convention", "source:uncommitted")
ROWS = (
    (NAMESPACE, "lesson", "source:present", None),
    ("project:other", "lesson", "source:other", None),
    (NAMESPACE, "lesson", "source:old", "2026-01-01T00:00:00Z"),
    (NAMESPACE, "convention", "source:convention", None),
)


class Output(io.StringIO):
    def write(self, value):
        if self.tell() + len(value) > 4096:
            raise AssertionError("source lookup exceeded the output limit")
        return super().write(value)


def invoke(store_script, command, ref):
    stdout, stderr = Output(), Output()
    args = [str(store_script), command, "--source-ref", ref, "--json"]
    if command == "source-exists":
        args += ["--namespace", NAMESPACE]
    with patch.object(sys, "argv", args), redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            runpy.run_path(str(store_script), run_name="__main__")
        except SystemExit as result:
            return result.code, stdout.getvalue(), stderr.getvalue()
    raise AssertionError("source lookup returned without a CLI exit status")


def fingerprint(store):
    files = {}
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = Path(str(store) + suffix)
        if path.is_file():
            size = path.stat().st_size
            if size > 4 * 1024 * 1024:
                raise AssertionError("oversized fixture")
            with path.open("rb") as stream:
                if sys.platform == "win32" and suffix == "-shm" and size:
                    # SQLite locks SHM byte ranges on Windows. A read-only map
                    # still hashes the entire bounded fixture without writing it.
                    with mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_READ) as shared:
                        files[suffix] = hashlib.sha256(shared).hexdigest()
                else:
                    files[suffix] = hashlib.file_digest(stream, "sha256").hexdigest()
    return files


def committed_rows(store):
    with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True, timeout=0)) as reader:
        return reader.execute("SELECT namespace, type, source_ref FROM memory WHERE superseded_at IS NULL").fetchall()


def check_lookups(store, store_script, staging, scenario):
    rows = committed_rows(store)
    before = fingerprint(store)
    failures = []
    for command in COMMANDS:
        for ref in REFS:
            expected = any(
                source == ref and (namespace == NAMESPACE if command == "source-exists" else kind == "lesson")
                for namespace, kind, source in rows
            )
            code, stdout, stderr = invoke(store_script, command, ref)
            if code != 0:
                failures.append(f"{scenario}: {command} returned {code} for {ref}: {stderr.strip()}")
                continue
            if json.loads(stdout) != {"exists": expected}:
                failures.append(f"{scenario}: {command} returned an incorrect answer for {ref}")
    after = fingerprint(store)
    assert after[""] == before[""], f"{scenario}: lookup wrote the main database"
    if scenario == "quiet":
        assert after == before, "quiet lookup created coordination files"
    else:
        assert "-wal" in after and "-journal" not in after
    assert not any(staging.iterdir()), f"{scenario}: lookup left private scratch files"
    if failures:
        raise AssertionError("\n".join(failures))


def check_locked(writer, store, store_script, staging):
    writer.execute("BEGIN EXCLUSIVE")
    try:
        writer.execute("UPDATE memory SET source_ref = 'source:uncommitted' WHERE source_ref = 'source:present'")
        assert Path(str(store) + "-journal").is_file()
        try:
            committed_rows(store)
        except sqlite3.OperationalError as err:
            assert "locked" in str(err).lower(), err
        else:
            raise AssertionError("the independent connection did not observe the exclusive lock")
        before = fingerprint(store)
        for command in COMMANDS:
            code, stdout, stderr = invoke(store_script, command, "source:uncommitted")
            assert code == 1 and not stdout, (command, code, stdout, stderr)
            assert f"[zmem] {command} failed" in stderr, (command, stderr)
        assert fingerprint(store) == before, "locked lookup changed the live files"
        assert not any(staging.iterdir()), "locked lookup left private scratch files"
    finally:
        writer.rollback()


def main():
    scenario = sys.argv[1]
    assert scenario in ("quiet", "empty", "frames", "locked")
    root = Path(__file__).resolve().parents[2]
    script = root / "skills/memory/scripts/store.py"
    with tempfile.TemporaryDirectory(prefix="zmem-669-") as scratch:
        data = Path(scratch) / "data"
        staging = Path(scratch) / "staging"
        data.mkdir()
        staging.mkdir()
        store = data / "store.sqlite"
        os.environ.update(ZMEM_DATA=str(data), ZMEM_STORE=str(store), ZMEM_MODEL_AUTODOWNLOAD="0")
        sys.path.insert(0, str(script.parent))
        with patch.object(tempfile, "tempdir", str(staging)), closing(sqlite3.connect(store)) as writer:
            wal = scenario in ("empty", "frames")
            assert writer.execute(
                "PRAGMA journal_mode=WAL" if wal else "PRAGMA journal_mode=DELETE"
            ).fetchone() == ("wal" if wal else "delete",)
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("CREATE TABLE memory (namespace TEXT, type TEXT, source_ref TEXT, superseded_at TEXT)")
            writer.commit()
            if wal:
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            writer.executemany("INSERT INTO memory VALUES (?, ?, ?, ?)", ROWS)
            writer.commit()
            if scenario == "empty":
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                assert Path(str(store) + "-wal").stat().st_size == 0
            if scenario == "frames":
                assert Path(str(store) + "-wal").stat().st_size > 32
                assert store.stat().st_size < 4 * 1024 * 1024
                main_copy = staging / "main-only.sqlite"
                shutil.copyfile(store, main_copy)
                try:
                    with closing(sqlite3.connect(main_copy.as_uri() + "?immutable=1", uri=True)) as main_only:
                        assert main_only.execute("SELECT COUNT(*) FROM memory").fetchone() == (0,)
                finally:
                    main_copy.unlink()
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("INSERT INTO memory VALUES (?, ?, ?, ?)",
                               (NAMESPACE, "lesson", "source:uncommitted", None))
            if scenario == "quiet":
                assert set(fingerprint(store)) == {""}
            if scenario == "locked":
                check_locked(writer, store, script, staging)
            else:
                check_lookups(store, script, staging, scenario)
        print(f"source lookup fixture passed: {scenario}")


if __name__ == "__main__":
    if sys.argv[1] == "all":
        exit_codes = {}
        for case in ("quiet", "empty", "frames", "locked"):
            result = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()), case],
                stdin=subprocess.DEVNULL, timeout=25, check=False,
            )
            exit_codes[case] = result.returncode
        print(json.dumps(exit_codes), flush=True)
        raise SystemExit(1 if any(exit_codes.values()) else 0)
    main()
