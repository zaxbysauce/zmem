"""Public-path acceptance checks for revision-checked correction (#612).

Each command uses an isolated store, a deadline, and bounded output files.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "skills" / "memory" / "scripts" / "store.py"
NAMESPACE = "project:correction612"
OUTPUT_LIMIT = 1024 * 1024


class Store:
    def __init__(self, directory: Path):
        self.directory = directory
        self.database = directory / "store.sqlite"
        self.env = dict(os.environ)
        for key in ("ZMEM_DATA", "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA",
                    "ZMEM_REMOTE_URL", "ZMEM_UPDATE_FOLD_THRESHOLD",
                    "ZMEM_DEDUP_THRESHOLD"):
            self.env.pop(key, None)
        self.env.update({
            "ZMEM_STORE": str(self.database),
            "ZMEM_MODELS_DIR": str(directory / "no-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "ZMEM_EMBED_PROFILE": "fake",
            "PYTHONIOENCODING": "utf-8",
        })

    def run(self, *arguments: str, exit_code: int = 0) -> dict:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            process = subprocess.Popen(
                [sys.executable, "-X", "utf8", str(STORE), *arguments],
                cwd=ROOT, env=self.env, stdin=subprocess.DEVNULL,
                stdout=stdout, stderr=stderr,
            )
            deadline = time.monotonic() + 180
            try:
                while process.poll() is None:
                    if (time.monotonic() >= deadline or
                            os.fstat(stdout.fileno()).st_size > OUTPUT_LIMIT or
                            os.fstat(stderr.fileno()).st_size > OUTPUT_LIMIT):
                        process.kill()
                        process.wait(timeout=10)
                        pytest.fail("store command exceeded deadline or output limit")
                    time.sleep(0.05)
                stdout.seek(0)
                stderr.seek(0)
                out = stdout.read(OUTPUT_LIMIT + 1).decode("utf-8")
                err = stderr.read(OUTPUT_LIMIT + 1).decode("utf-8")
                assert len(out.encode("utf-8")) <= OUTPUT_LIMIT
                assert len(err.encode("utf-8")) <= OUTPUT_LIMIT
                assert process.returncode == exit_code, (arguments, out, err)
                return json.loads(out)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)

    def add(self, content: str) -> str:
        result = self.run("add", "--namespace", NAMESPACE, "--type", "fact",
                          "--content", content, "--json")
        return result["id"]

    def revision(self, memory_id: str) -> str:
        result = self.run("get", "--id", memory_id, "--with-revision")
        revision = result["revision"]
        assert isinstance(revision, str) and revision
        return revision

    def correct(self, memory_id: str, content: str, revision: str,
                operation: str, exit_code: int = 0) -> dict:
        return self.run("update", "--id", memory_id, "--content", content,
                        "--expected-revision", revision,
                        "--operation-id", operation, "--json",
                        exit_code=exit_code)

    def rows(self) -> list[tuple]:
        with sqlite3.connect(self.database) as connection:
            return connection.execute(
                "SELECT id, content, update_of, superseded_at, valid_until, "
                "state_rev, applied_count, violated_count "
                "FROM memory WHERE namespace=? ORDER BY id", (NAMESPACE,),
            ).fetchall()


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path)


def test_replace(store: Store) -> None:
    original = store.add("The planned release port is 8531.")
    revision = store.revision(original)
    result = store.correct(original, "The planned release port is 8674.",
                           revision, "correct-612-replace")
    successor = result["id"]
    assert successor != original
    assert result["created_new"] is True
    assert result["replayed"] is False
    rows = {row[0]: row for row in store.rows()}
    assert set(rows) == {original, successor}
    assert rows[original][1] == "The planned release port is 8531."
    assert rows[original][3] is not None
    assert rows[successor][1:4] == (
        "The planned release port is 8674.", original, None,
    )
    assert store.revision(successor) != revision


def test_stale(store: Store) -> None:
    original = store.add("The planned release port is 8531.")
    revision = store.revision(original)
    first = store.correct(original, "The planned release port is 8674.",
                          revision, "correct-612-first")
    before = store.rows()
    conflict = store.correct(original, "The planned release port is 9000.",
                             revision, "correct-612-stale", exit_code=2)
    assert conflict["error"] == "revision_conflict"
    assert store.rows() == before

    expiring = store.add("The maintenance window starts at 1000.")
    old_revision = store.revision(expiring)
    with sqlite3.connect(store.database) as connection:
        connection.execute(
            "UPDATE memory SET valid_until=? WHERE id=?",
            ("2000-01-01T00:00:00Z", expiring),
        )
    before = store.rows()
    conflict = store.correct(expiring, "The maintenance window starts at 1100.",
                             old_revision, "correct-612-expired", exit_code=2)
    assert conflict["error"] == "revision_conflict"
    assert store.rows() == before
    assert first["id"] in {row[0] for row in before}

    other = store.add("The fallback port is 6666.")
    old_revision = store.revision(other)
    with sqlite3.connect(store.database) as connection:
        connection.execute("UPDATE memory SET confidence=0.25 WHERE id=?", (other,))
    before = store.rows()
    conflict = store.correct(other, "The fallback port is 7777.", old_revision,
                             "correct-612-metadata", exit_code=2)
    assert conflict["error"] == "revision_conflict"
    assert store.rows() == before


def test_replay(store: Store) -> None:
    original = store.add("The planned release port is 8531.")
    revision = store.revision(original)
    first = store.correct(original, "The planned release port is 8674.",
                          revision, "correct-612-replay")
    before = store.rows()
    replay = store.correct(original, "The planned release port is 8674.",
                           revision, "correct-612-replay")
    assert replay["id"] == first["id"]
    assert replay["replayed"] is True
    assert store.rows() == before
    conflict = store.correct(original, "The planned release port is 9000.",
                             revision, "correct-612-replay", exit_code=2)
    assert conflict["error"] == "operation_conflict"
    assert store.rows() == before


if __name__ == "__main__":
    raise SystemExit(pytest.main(["-q", __file__]))
