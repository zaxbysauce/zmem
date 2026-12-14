"""Hosted falsification probe for a digest-checked private copy under hot rollback."""
from contextlib import closing
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch


OLD_A = "evidence-page-alpha-zero"
NEW_A = "evidence-page-alpha--one"
OLD_B = "evidence-page-bravo-zero"
NEW_B = "evidence-page-bravo--one"
PAGE_SIZE = 1024


def wait_for(flag, seconds, child=None):
    end = time.monotonic() + seconds
    while not flag.is_file():
        assert time.monotonic() < end, f"timed out waiting for {flag.name}"
        if child is not None:
            assert child.poll() is None, f"writer exited early: {child.returncode}"
        time.sleep(0.02)


def writer(store, ready, copied):
    with closing(sqlite3.connect(store, timeout=3)) as conn:
        conn.execute("PRAGMA cache_size=3")
        conn.execute("PRAGMA cache_spill=ON")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE alpha SET value=?", (NEW_A,))
        conn.execute("UPDATE bravo SET value=?", (NEW_B,))
        conn.execute("UPDATE spill SET value=?", (b"z" * 800,))
        ready.touch(exist_ok=False)
        wait_for(copied, 12)
        conn.rollback()


def probe():
    spec = spec_from_file_location("readonly", "skills/memory/scripts/storelib/readonly.py")
    readonly = module_from_spec(spec)
    spec.loader.exec_module(readonly)

    assert len(OLD_A) == len(NEW_A) and len(OLD_B) == len(NEW_B)
    with TemporaryDirectory(prefix="pr645-copy-race-") as name:
        root = Path(name).resolve()
        store = root / "store.sqlite"
        journal = root / "store.sqlite-journal"
        with closing(sqlite3.connect(store, timeout=3)) as conn:
            conn.execute(f"PRAGMA page_size={PAGE_SIZE}")
            assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
            conn.execute("CREATE TABLE alpha(value TEXT NOT NULL)")
            conn.execute("CREATE TABLE bravo(value TEXT NOT NULL)")
            conn.execute("CREATE TABLE spill(value BLOB NOT NULL)")
            conn.execute("INSERT INTO alpha VALUES (?)", (OLD_A,))
            conn.execute("INSERT INTO bravo VALUES (?)", (OLD_B,))
            conn.executemany("INSERT INTO spill VALUES (?)", [(bytes(800),)] * 90)
            conn.commit()
        original = store.read_bytes()
        cut = original.index(OLD_B.encode()) // PAGE_SIZE * PAGE_SIZE
        assert original.index(OLD_A.encode()) < cut
        journal.touch(exist_ok=False)
        real_copyfile = readonly.shutil.copyfile
        candidate_hashes = []

        def timed_copy(source, dest):
            if Path(source) != store:
                return real_copyfile(source, dest)
            index = len(candidate_hashes)
            assert index < 3
            ready, copied = root / f"ready-{index}", root / f"copied-{index}"
            prefix = store.read_bytes()[:cut]
            child = subprocess.Popen(
                [sys.executable, "-X", "utf8", __file__, "--writer", str(store),
                 str(ready), str(copied)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                wait_for(ready, 6, child)
                dirty = store.read_bytes()
                assert journal.is_file() and NEW_B.encode() in dirty[cut:], "writer did not spill"
                data = prefix + dirty[cut:]
                Path(dest).write_bytes(data)
                copied.touch(exist_ok=False)
                assert child.wait(timeout=6) == 0
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
            assert not journal.exists() and store.read_bytes() == original
            candidate_hashes.append(hashlib.sha256(data).hexdigest())
            return dest

        with patch.object(readonly.shutil, "copyfile", side_effect=timed_copy):
            handle = readonly.open_readonly(store)
        stage = Path(handle.execute("PRAGMA database_list").fetchone()[2]).parent
        try:
            verdict = tuple(handle.execute("SELECT alpha.value, bravo.value FROM alpha, bravo").fetchone())
            assert handle.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            assert len(candidate_hashes) == 2 and len(set(candidate_hashes)) == 1
            assert verdict == (OLD_A, NEW_B), verdict
            print("Both main-file copies had identical digests and quick_check passed.")
            print("Arm B returned a mixed, never-committed pair. Both writer transactions rolled back.")
        finally:
            handle.close()
        assert not stage.exists() and store.read_bytes() == original
    assert not root.exists()
    print("Owned writer and staged copies cleaned up.")


if len(sys.argv) == 5 and sys.argv[1] == "--writer":
    writer(*map(Path, sys.argv[2:]))
else:
    assert len(sys.argv) == 1
    probe()
