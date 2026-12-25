"""Issue #732: doctor warns before the legacy capture receipt limit is reached."""
import json
import os
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import _store_guard  # noqa: F401

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import doctor  # noqa: E402

PREFIX = "capture_backlog_receipt:"
# 80% of the 4096 legacy limit is 3276.8.
BELOW, AT = 3276, 3277


def _legacy_ids(count):
    return [str(uuid.uuid5(uuid.NAMESPACE_URL, str(i))) for i in range(count)]


def _store(tmp_path, ids=(), *, wal=False, meta=True):
    path = tmp_path / "store.sqlite"
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    if meta:
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        conn.executemany("INSERT INTO meta VALUES (?, '{}')",
                         [(PREFIX + item,) for item in ids])
    else:
        conn.execute("CREATE TABLE memory(id TEXT)")
    conn.commit()
    conn.close()
    return path


def _snapshot(directory):
    return {p.name: p.read_bytes() for p in directory.iterdir()}


def test_warns_at_80_percent(tmp_path):
    check = doctor._check_capture_receipts(_store(tmp_path, _legacy_ids(AT)))
    assert check["id"] == "capture-receipts", check
    assert check["status"] == "warn", check
    for text in (str(AT), "4096", "refused"):
        assert text in check["summary"], check
    assert check["details"]["legacy_count"] == AT, check
    assert check["details"]["legacy_limit"] == 4096, check


def test_passes_below(tmp_path):
    check = doctor._check_capture_receipts(_store(tmp_path, _legacy_ids(BELOW)))
    assert check["status"] == "pass", check
    assert str(BELOW) in check["summary"] and "4096" in check["summary"], check


def test_time_stamped_receipts_do_not_count_as_legacy(tmp_path):
    stamped = [f"01900000-{i >> 16:04x}-7000-8000-{i:012x}" for i in range(AT)]
    check = doctor._check_capture_receipts(_store(tmp_path, stamped))
    assert check["status"] == "pass", check
    assert check["details"]["legacy_count"] == 0, check
    assert check["details"]["count"] == AT, check


def test_store_without_meta_table_is_skipped(tmp_path):
    check = doctor._check_capture_receipts(_store(tmp_path, meta=False))
    assert check["status"] == "skip", check


def test_missing_store_is_not_created(tmp_path):
    check = doctor._check_capture_receipts(tmp_path / "store.sqlite")
    assert check["status"] == "skip", check
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("wal", [False, True])
def test_read_leaves_the_store_directory_unchanged(tmp_path, wal):
    path = _store(tmp_path, _legacy_ids(3), wal=wal)
    before = _snapshot(tmp_path)
    check = doctor._check_capture_receipts(path)
    assert check["status"] == "pass", check
    assert _snapshot(tmp_path) == before


def test_doctor_report_includes_the_check(tmp_path):
    path = _store(tmp_path, _legacy_ids(AT))
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ZMEM_", "CLAUDE_PLUGIN", "ZCODE_PLUGIN"))}
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONIOENCODING="utf-8")
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPTS / "doctor.py"),
         "--store", str(path), "--project", str(tmp_path), "--format", "json"],
        env=env, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=180)
    report = json.loads(result.stdout)
    checks = [c for c in report["checks"] if c["id"] == "capture-receipts"]
    assert [c["status"] for c in checks] == ["warn"], (checks, result.stderr)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
