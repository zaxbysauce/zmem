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
from storelib import capture_backlog, capture_write  # noqa: E402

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
           if not k.startswith(("ZMEM_", "CLAUDE_PLUGIN", "ZCODE_PLUGIN"))
           and k != "CODEX_HOME"}
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONIOENCODING="utf-8")
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPTS / "doctor.py"),
         "--store", str(path), "--project", str(tmp_path), "--format", "json"],
        env=env, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=180)
    report = json.loads(result.stdout)
    checks = [c for c in report["checks"] if c["id"] == "capture-receipts"]
    assert [c["status"] for c in checks] == ["warn"], (checks, result.stderr)


def _enqueue(path, ids):
    """Queue captures the way the product does."""
    conn = sqlite3.connect(path)
    try:
        for item in ids:
            capture_backlog.enqueue(conn, item, {"content": item})
    finally:
        conn.close()


def _tree(root):
    return {p: p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


@pytest.fixture
def small_limit(monkeypatch):
    monkeypatch.setattr(capture_write, "MAX_LEGACY_RECEIPTS", 10)


def test_queued_captures_count_against_the_limit(tmp_path, small_limit):
    ids = _legacy_ids(8)
    path = _store(tmp_path, ids[:5])
    _enqueue(path, ids[5:7])
    check = doctor._check_capture_receipts(path)
    assert check["status"] == "pass", check
    assert check["details"]["legacy_reserved"] == 2, check
    _enqueue(path, ids[7:])
    before = _tree(tmp_path)
    check = doctor._check_capture_receipts(path)
    assert check["status"] == "warn", check
    assert "reserve 3" in check["summary"], check
    assert check["details"]["legacy_count"] == 5, check
    assert _tree(tmp_path) == before


def test_queue_is_found_while_a_writer_holds_the_store(tmp_path, small_limit):
    ids = _legacy_ids(8)
    path = _store(tmp_path, ids[:5], wal=True)
    _enqueue(path, ids[5:])
    writer = sqlite3.connect(path)
    try:
        writer.execute("INSERT INTO meta VALUES ('other', '1')")
        writer.commit()
        assert Path(str(path) + "-wal").stat().st_size
        check = doctor._check_capture_receipts(path)
    finally:
        writer.close()
    assert check["status"] == "warn", check
    assert check["details"]["legacy_reserved"] == 3, check


def test_queued_captures_that_need_no_new_slot(tmp_path, small_limit):
    ids = _legacy_ids(7)
    path = _store(tmp_path, ids)
    stamped = [f"01900000-0000-7000-8000-{i:012x}" for i in range(3)]
    # The first queued capture already has its receipt.
    _enqueue(path, [ids[0], *stamped])
    check = doctor._check_capture_receipts(path)
    assert check["status"] == "pass", check
    assert check["details"]["legacy_reserved"] == 0, check


@pytest.mark.parametrize("damage", ["garbage", "missing"])
def test_an_unreadable_queue_is_not_a_pass(tmp_path, small_limit, damage):
    path = _store(tmp_path)
    _enqueue(path, _legacy_ids(1))
    queue, = tmp_path.glob(".capture-backlog-*/queue.sqlite3")
    if damage == "garbage":
        queue.write_bytes(b"not a database" * 100)
    else:
        queue.unlink()
    check = doctor._check_capture_receipts(path)
    assert check["status"] == "warn", check
    assert "could not be counted" in check["summary"], check


@pytest.mark.parametrize("op_id", [None, b"\x00\xff"])
def test_a_queued_id_of_the_wrong_type_is_a_warning(tmp_path, op_id):
    path = _store(tmp_path)
    _enqueue(path, _legacy_ids(1))
    queue, = tmp_path.glob(".capture-backlog-*/queue.sqlite3")
    conn = sqlite3.connect(queue)
    conn.execute("UPDATE captures SET op_id=?", (op_id,))
    conn.commit()
    conn.close()
    check = doctor._check_capture_receipts(path)
    assert check["status"] == "warn", check
    assert "could not be counted" in check["summary"], check


def test_a_capture_applied_between_the_reads_is_counted(tmp_path, small_limit,
                                                        monkeypatch):
    ids = _legacy_ids(8)
    path = _store(tmp_path, ids[:5], wal=True)
    _enqueue(path, ids[5:])
    queue, = tmp_path.glob(".capture-backlog-*/queue.sqlite3")
    writer = sqlite3.connect(path)
    # Uncheckpointed rows make doctor read a private copy of the store.
    writer.execute("INSERT INTO meta VALUES ('other', '1')")
    writer.commit()
    real, opened = doctor._open_store_ro, []

    def replay_before_the_second_open(target, *args, **kwargs):
        opened.append(target)
        if len(opened) == 2:
            writer.executemany("INSERT INTO meta VALUES (?, '{}')",
                               [(PREFIX + item,) for item in ids[5:]])
            writer.commit()
            conn = sqlite3.connect(queue)
            conn.execute("UPDATE captures SET state='applied'")
            conn.commit()
            conn.close()
        return real(target, *args, **kwargs)

    monkeypatch.setattr(doctor, "_open_store_ro", replay_before_the_second_open)
    try:
        check = doctor._check_capture_receipts(path)
    finally:
        writer.close()
    assert len(opened) == 2, opened
    assert check["status"] == "warn", check
    assert check["details"]["legacy_count"] == 8, check
    assert check["details"]["legacy_reserved"] == 0, check


def test_a_damaged_queue_without_a_store_is_skipped(tmp_path):
    path = _store(tmp_path)
    _enqueue(path, _legacy_ids(1))
    queue, = tmp_path.glob(".capture-backlog-*/queue.sqlite3")
    queue.unlink()
    path.unlink()
    check = doctor._check_capture_receipts(path)
    assert check["status"] == "skip", check


def test_a_queue_that_was_never_ready_holds_nothing(tmp_path):
    path = _store(tmp_path)
    _enqueue(path, _legacy_ids(1))
    directory, = tmp_path.glob(".capture-backlog-*")
    for name in ("queue.ready", "queue.sqlite3"):
        (directory / name).unlink()
    check = doctor._check_capture_receipts(path)
    assert check["status"] == "pass", check


@pytest.mark.parametrize("stored,queued,refused", [(8, 0, False), (7, 2, False),
                                                   (10, 0, True), (7, 3, True),
                                                   (8, 3, True)])
def test_the_warning_says_when_captures_are_refused(tmp_path, small_limit,
                                                    stored, queued, refused):
    ids = _legacy_ids(stored + queued)
    path = _store(tmp_path, ids[:stored])
    _enqueue(path, ids[stored:])
    check = doctor._check_capture_receipts(path)
    assert check["status"] == "warn", check
    assert ("are refused now" in check["summary"]) is refused, check
    assert ("will be refused once the limit is reached"
            in check["summary"]) is not refused, check


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
