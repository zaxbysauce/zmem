"""Public capture regressions for correction admission and project scope."""
import _store_guard  # noqa: F401

import json
import hashlib
import os
import re
from pathlib import Path
import subprocess
import sys
import shutil
import threading
import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import correction_queue as cq  # noqa: E402


def test_queue_identity_and_heuristic_eviction(tmp_path, monkeypatch):
    monkeypatch.setattr(cq, "MAX_QUEUE_SIZE", 1)
    ns = "project:identity"
    assert cq.admit_queue(ns, {"type": "correction"}, tmp_path)["reason"] == "identity_unavailable"
    assert cq.admit_queue(ns, {"id": "old", "type": "correction", "dedup_key": "old"}, tmp_path)["ok"]
    result = cq.admit_queue(ns, {"id": "new", "type": "explicit"}, tmp_path)
    assert result["ok"] and result["evicted_id"] == "old"
    assert not cq.admit_queue(ns, {"id": "third", "type": "correction"}, tmp_path)["ok"]
    assert not cq._protected_item({"type": "auto", "explicit_correction": True})
    assert not cq._protected_item({"type": "correction", "explicit_correction": True,
                                   "message": "Please use the project setting for this."})
    assert cq._protected_item({"type": "correction", "explicit_correction": True,
                               "message": "Remember: always use the project setting."})


def test_queue_clear_reports_contention(tmp_path):
    ns = "project:locked"
    with cq.queue_lock(ns, tmp_path) as acquired:
        assert acquired
        with pytest.raises(TimeoutError, match="retry"):
            cq.clear_queue(ns, queue_dir=tmp_path)


def test_legacy_queue_lock_fails_closed_with_recovery_guidance(tmp_path, capsys):
    ns = "project:legacy"
    lock = cq.queue_path_for(ns, tmp_path).with_suffix(".json.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("")
    with cq.queue_lock(ns, tmp_path) as acquired:
        assert not acquired
    assert lock.exists()
    assert "stop all writers" in capsys.readouterr().err


def test_deepseek_captures_unmatched_user_message(tmp_path):
    result = _capture(tmp_path, "project:plain", "Please use the project setting for this.")
    assert result["ok"] and result["id"]
    unrelated = _capture(tmp_path, "project:plain", "Please summarize the current test results.")
    assert unrelated == {}


def _capture(tmp_path, namespace, text="No, always use the project-specific setting.", *, event_id=None, remote=False):
    env = os.environ.copy()
    env.update(ZMEM_STORE=str(tmp_path / "store.sqlite"), ZMEM_DATA=str(tmp_path))
    env.pop("ZMEM_REMOTE_URL", None)
    if remote:
        env["ZMEM_REMOTE_URL"] = "https://example.invalid"
    payload = {"kind": "correction", "text": text, "session": "audit"}
    if event_id is not None:
        payload["event_id"] = event_id
    if namespace is not None:
        payload["namespace"] = namespace
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(ROOT / "hooks/lib/zmem-capture-entry.py")],
        input=json.dumps(payload), text=True, capture_output=True, env=env, timeout=40,
    )
    assert proc.returncode == 0
    return json.loads(proc.stdout or "{}")


@pytest.mark.parametrize("event_id", [None, "legacy-event"])
@pytest.mark.parametrize("remote", [False, True])
def test_deepseek_legacy_dedup_is_scoped_to_project(tmp_path, monkeypatch, event_id, remote):
    text = "No, always use the project-specific setting."
    legacy_key = event_id or hashlib.sha256(
        "\0".join(("correction", "audit", " ".join(text.split()).lower())).encode("utf8")
    ).hexdigest()
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    monkeypatch.delenv("ZMEM_REMOTE_URL", raising=False)
    if remote:
        from fleet import opqueue
        env = dict(os.environ, ZMEM_REMOTE_URL="https://example.invalid")
        old = opqueue.enqueue("local", "capture", {"namespace": "project:one", "content": text},
                              env=env, dedup_key=legacy_key)
    else:
        old = {"id": "legacy-id", "dedup_key": legacy_key, "namespace": "project:one", "message": text}
        assert cq.admit_queue("project:one", old)["ok"]

    same = _capture(tmp_path, "project:one", text, event_id=event_id, remote=remote)
    other = _capture(tmp_path, "project:two", text, event_id=event_id, remote=remote)
    assert same["ok"] and other["ok"]
    if remote:
        assert same["op_id"] == old["op_id"]
        assert other["op_id"] != old["op_id"]
    else:
        assert same["deduped"] and same["id"] == old["id"]
        assert not other["deduped"] and other["id"] != old["id"]


@pytest.mark.parametrize("legacy", [False, True])
def test_remote_capture_expiry_precedes_dedup_and_preserves_sequence(tmp_path, monkeypatch, legacy):
    from fleet import opqueue

    env = {"ZMEM_STORE": str(tmp_path / "store.sqlite"), "ZMEM_OPQUEUE_MAX_AGE_DAYS": "1"}
    clock = [1_000_000.0]
    monkeypatch.setattr(opqueue.time, "time", lambda: clock[0])
    args = {"namespace": "project:one", "content": "capture"}
    old_key = "legacy" if legacy else "current"
    old = opqueue.enqueue("local", "capture", args, env=env, dedup_key=old_key)
    clock[0] += 86_401
    new = opqueue.enqueue("local", "capture", args, env=env, dedup_key="current",
                          legacy_dedup_key="legacy")
    assert new["op_id"] != old["op_id"]
    assert new["client_seq"] == old["client_seq"] + 1
    assert [entry["op_id"] for entry in opqueue._read_entries(opqueue.queue_path("local", env))] == [new["op_id"]]


def test_expired_high_sequence_invalid_explicit_sequence_preserves_queue(tmp_path, monkeypatch):
    import stat

    from fleet import opqueue

    env = {"ZMEM_STORE": str(tmp_path / "store.sqlite"), "ZMEM_OPQUEUE_MAX_AGE_DAYS": "1"}
    clock = [1_000_000.0]
    monkeypatch.setattr(opqueue.time, "time", lambda: clock[0])
    args = {"namespace": "project:one", "content": "same capture"}
    queue_file = opqueue.queue_path("local", env)
    expired = opqueue.enqueue("local", "capture", args, client_seq=10,
                              env=env, dedup_key="same-key")
    assert expired["client_seq"] == 10

    clock[0] += 86_401
    original_bytes = queue_file.read_bytes()
    with pytest.raises(ValueError, match="not monotonic"):
        opqueue.enqueue("local", "capture", args, client_seq=1,
                        env=env, dedup_key="same-key")
    assert queue_file.read_bytes() == original_bytes

    # PC-5 (planned, disclosed amendment for #703): the old global fsync
    # COUNT ([False, True]) cannot name WHICH file each sync targeted now
    # that the expiry journal fsyncs BEFORE the queue rewrite. The sync
    # targets are identified by inode instead: the journal file is fsynced
    # BEFORE the queue tmp file, and the queue tmp file BEFORE the parent
    # directory; a JOURNAL or QUEUE-FILE fsync failure leaves the queue
    # byte-for-byte unchanged; the directory-fsync commit-with-warning
    # contract stays pinned by
    # test_directory_fsync_failure_keeps_committed_prune_and_append below.
    journal_file = queue_file.with_name(
        queue_file.name.replace(".jsonl", ".expired.jsonl"))

    def sync_target(fd):
        """TARGET-IDENTIFYING classification of one fsync fd: directory,
        expired journal, queue tmp file, or another queue regular file."""
        st = opqueue.os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            return "directory"
        try:
            jst = journal_file.stat()
            if (st.st_dev, st.st_ino) == (jst.st_dev, jst.st_ino):
                return "journal"
        except OSError:
            pass
        try:
            for tmp in queue_file.parent.glob(queue_file.name + ".tmp.*"):
                tst = tmp.stat()
                if (st.st_dev, st.st_ino) == (tst.st_dev, tst.st_ino):
                    return "queue-tmp"
        except OSError:
            pass
        return "queue-file"

    real_sync = opqueue.os.fsync

    # A JOURNAL-file fsync failure refuses the enqueue loudly: the queue
    # stays byte-for-byte unchanged (the expiry evidence must be durable
    # before any removal).
    def fail_journal_sync(fd):
        if sync_target(fd) == "journal":
            raise OSError("journal fsync failed")
        return real_sync(fd)

    with monkeypatch.context() as write:
        write.setattr(opqueue.os, "fsync", fail_journal_sync)
        with pytest.raises(OSError, match="journal fsync failed"):
            opqueue.enqueue("local", "capture", args, env=env, dedup_key="same-key")
    assert queue_file.read_bytes() == original_bytes

    # A QUEUE-FILE fsync failure refuses the enqueue loudly too: the row
    # staged by the failed journal sync above is DEDUPLICATED away (no
    # second journal fsync, no duplicate journal row) and the tmp sync
    # fails; the queue stays byte-for-byte unchanged.
    seen = []

    def fail_queue_file_sync(fd):
        target = sync_target(fd)
        seen.append(target)
        if target in ("queue-tmp", "queue-file"):
            raise OSError("queue fsync failed")
        return real_sync(fd)

    with monkeypatch.context() as write:
        write.setattr(opqueue.os, "fsync", fail_queue_file_sync)
        with pytest.raises(OSError, match="queue fsync failed"):
            opqueue.enqueue("local", "capture", args, env=env, dedup_key="same-key")
    assert queue_file.read_bytes() == original_bytes
    assert "journal" not in seen, (
        f"the staged journal row must be deduplicated (saw syncs: {seen})")

    # The fresh-journal continuation (the staged row above was lost with
    # its file): the accepted enqueue journals the expiry AGAIN, with the
    # target-identifying fsync sequence — journal BEFORE queue tmp BEFORE
    # parent directory — and records the expiry exactly once.
    journal_file.unlink(missing_ok=True)
    syncs = []

    def record_sync(fd):
        syncs.append(sync_target(fd))
        return real_sync(fd)

    with monkeypatch.context() as write:
        write.setattr(opqueue.os, "fsync", record_sync)
        accepted = opqueue.enqueue("local", "capture", args,
                                   env=env, dedup_key="same-key")
    assert syncs == (["journal", "queue-tmp", "directory"]
                     if hasattr(opqueue.os, "O_DIRECTORY")
                     else ["journal", "queue-tmp"]), syncs
    assert accepted["client_seq"] == 11
    assert [entry["op_id"] for entry in opqueue._read_entries(queue_file)] == [
        accepted["op_id"]]
    journal_rows = [json.loads(l) for l in
                    journal_file.read_text(encoding="utf-8").splitlines()
                    if l.strip()]
    assert [r.get("op_id") for r in journal_rows].count(
        expired["op_id"]) == 1, journal_rows


def test_live_dedup_does_not_prune_later_expired_sequence_until_append(tmp_path, monkeypatch):
    from fleet import opqueue

    env = {"ZMEM_STORE": str(tmp_path / "store.sqlite"), "ZMEM_OPQUEUE_MAX_AGE_DAYS": "1"}
    clock = [2_000_000.0]
    monkeypatch.setattr(opqueue.time, "time", lambda: clock[0])
    args = {"namespace": "project:one", "content": "same capture"}
    queue_file = opqueue.queue_path("local", env)
    live = opqueue.enqueue("local", "capture", args, client_seq=10,
                           env=env, dedup_key="live-key")

    # Simulate a clock moving backward for the later sequence, then forward:
    # seq=11 is now expired while the earlier seq=10 duplicate is still live.
    clock[0] -= 172_802
    stale = opqueue.enqueue("local", "capture", args, env=env,
                            dedup_key="stale-key")
    assert stale["client_seq"] == 11
    clock[0] = 2_000_001.0
    before_dedup = queue_file.read_bytes()

    duplicate = opqueue.enqueue("local", "capture", args, env=env,
                                dedup_key="live-key")
    assert duplicate["op_id"] == live["op_id"]
    assert queue_file.read_bytes() == before_dedup
    assert [entry["op_id"] for entry in opqueue._read_entries(queue_file)] == [
        live["op_id"], stale["op_id"]]

    appended = opqueue.enqueue("local", "capture", args, env=env,
                               dedup_key="accepted-key")
    assert appended["client_seq"] == 12
    assert [entry["op_id"] for entry in opqueue._read_entries(queue_file)] == [
        live["op_id"], appended["op_id"]]


def test_directory_fsync_failure_keeps_committed_prune_and_append(tmp_path, monkeypatch, caplog):
    from fleet import opqueue

    env = {"ZMEM_STORE": str(tmp_path / "store.sqlite"), "ZMEM_OPQUEUE_MAX_AGE_DAYS": "1"}
    clock = [3_000_000.0]
    monkeypatch.setattr(opqueue.time, "time", lambda: clock[0])
    args = {"namespace": "project:one", "content": "same capture"}
    queue_file = opqueue.queue_path("local", env)
    expired = opqueue.enqueue("local", "capture", args, env=env,
                              dedup_key="old-key")
    clock[0] += 86_401

    directory_flag = getattr(opqueue.os, "O_DIRECTORY", 1 << 29)
    directory_fd = 1 << 29
    open_fd, sync_fd, close_fd = opqueue.os.open, opqueue.os.fsync, opqueue.os.close
    replace_file = opqueue.os.replace
    queue_replaced = False
    directory_sync_phases = []

    def replace_queue_file(src, dst):
        nonlocal queue_replaced
        replace_file(src, dst)
        if Path(opqueue.os.fspath(dst)) == queue_file:
            queue_replaced = True

    def open_queue_directory(path, flags, *args, **kwargs):
        if Path(path) == queue_file.parent and flags & directory_flag:
            return directory_fd
        return open_fd(path, flags, *args, **kwargs)

    def sync_queue_directory(fd):
        if fd == directory_fd:
            directory_sync_phases.append(queue_replaced)
            if queue_replaced:
                raise OSError("directory fsync unavailable")
            return
        sync_fd(fd)

    def close_queue_directory(fd):
        if fd != directory_fd:
            close_fd(fd)

    # The journal and queue share a parent. Fail only after installing the queue.
    with monkeypatch.context() as write:
        write.setattr(opqueue.os, "O_DIRECTORY", directory_flag, raising=False)
        write.setattr(opqueue.os, "open", open_queue_directory)
        write.setattr(opqueue.os, "fsync", sync_queue_directory)
        write.setattr(opqueue.os, "close", close_queue_directory)
        write.setattr(opqueue.os, "replace", replace_queue_file)
        committed = opqueue.enqueue("local", "capture", args, env=env,
                                    dedup_key="accepted-key")

    assert directory_sync_phases == [False, True]
    assert committed["op_id"] != expired["op_id"]
    entries = opqueue._read_entries(queue_file)
    assert [entry["op_id"] for entry in entries] == [committed["op_id"]]
    retry = opqueue.enqueue("local", "capture", args, env=env,
                            dedup_key="accepted-key")
    assert retry["op_id"] == committed["op_id"]
    assert [entry["op_id"] for entry in opqueue._read_entries(queue_file)] == [
        committed["op_id"]]
    journal = opqueue.expired_journal_path("local", env)
    assert [row["op_id"] for row in opqueue.read_journal(journal, env)] == [expired["op_id"]]
    assert any(
        record.levelname == "WARNING"
        and any(word in record.getMessage().lower() for word in ("directory", "sync"))
        for record in caplog.records)


def test_queue_contention_and_capacity(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = "project:audit-capacity"
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    ordinary = [{"id": f"ordinary-{i}", "message": "ordinary", "timestamp": "2020-01-01T00:00:00Z"} for i in range(cq.MAX_QUEUE_SIZE)]
    path.write_text(json.dumps(ordinary), encoding="utf-8")
    result = _capture(tmp_path, namespace)
    assert result.get("ok") is True
    assert result.get("evicted_id") == "ordinary-0"
    entries = json.loads(path.read_text(encoding="utf-8"))
    assert any(e.get("message", "").startswith("No, always") for e in entries)

def test_full_explicit_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = "project:audit-capacity"
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    explicit = [{"id": f"explicit-{i}", "message": f"Never use option {i}", "explicit_correction": True, "timestamp": "2020-01-01T00:00:00Z"} for i in range(cq.MAX_QUEUE_SIZE)]
    path.write_text(json.dumps(explicit), encoding="utf-8")
    result = _capture(tmp_path, namespace, "No, always preserve every existing correction.")
    assert result.get("ok") is False and result.get("retryable") is True
    assert json.loads(path.read_text(encoding="utf-8")) == explicit

def test_lock_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = "project:audit-lock"
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    lock.write_text("held", encoding="utf-8")
    result = _capture(tmp_path, namespace)
    assert result.get("ok") is False and result.get("retryable") is True
    assert lock.exists() and not path.exists()
    # A legacy tokenless lock may still belong to another process.
    lock.write_bytes(b"")
    os.utime(lock, (1, 1))
    result = _capture(tmp_path, namespace)
    assert result.get("ok") is False and result.get("retryable") is True
    assert lock.is_file() and not path.exists()
    lock.unlink()
    assert _capture(tmp_path, namespace).get("ok") is True
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 1


def test_namespace_and_intent(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    result = _capture(tmp_path, None)
    assert result.get("ok") is False and result.get("retryable") is True
    assert not cq.queue_path_for("user:global").exists()


def test_project_isolation_and_quoted_example(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    assert _capture(tmp_path, "project:one").get("ok") is True
    assert _capture(tmp_path, "project:two", "No, always use a different project setting.").get("ok") is True
    first = json.loads(cq.queue_path_for("project:one").read_text(encoding="utf-8"))
    second = json.loads(cq.queue_path_for("project:two").read_text(encoding="utf-8"))
    assert len(first) == len(second) == 1
    assert first[0]["namespace"] == "project:one"
    assert second[0]["namespace"] == "project:two"
    _capture(tmp_path, "project:one", 'The documentation quotes "Never use option X" as an example.')
    assert len(json.loads(cq.queue_path_for("project:one").read_text(encoding="utf-8"))) == 1


def test_history_mining_preserves_origin(tmp_path, monkeypatch):
    import host
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    env = os.environ.copy()
    env.pop("ZMEM_REMOTE_URL", None)
    archive = tmp_path / "archive"
    projects = [tmp_path / "project-one", tmp_path / "project-two"]
    for index, project in enumerate(projects):
        project.mkdir()
        folder = archive / f"archive-{index}"
        folder.mkdir(parents=True)
        record = {"type": "user", "cwd": str(project), "message": {"role": "user", "content": [{"type": "text", "text": f"No, always use project option {index}."}]}}
        (folder / "session.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--transcript-dir", str(archive), "--all-projects", "--queue"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    for index, project in enumerate(projects):
        namespace = host.resolve_namespace(project)
        entries = json.loads(cq.queue_path_for(namespace).read_text(encoding="utf-8"))
        assert len(entries) == 1 and f"option {index}" in entries[0]["message"]
        assert entries[0]["namespace"] == namespace


def test_history_mining_refuses_missing_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    archive = tmp_path / "archive" / "unknown"
    archive.mkdir(parents=True)
    record = {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "No, always use the safe option."}]}}
    (archive / "session.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--transcript-dir", str(archive.parent), "--all-projects", "--queue"], cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and "namespace" in proc.stderr.lower()
    assert not list((tmp_path / "queue").glob("*.json"))


def test_history_mining_refuses_relative_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    archive = tmp_path / "archive" / "unknown"
    archive.mkdir(parents=True)
    record = {"type": "user", "cwd": "relative-project", "message": {"role": "user", "content": [{"type": "text", "text": "No, always use the safe option."}]}}
    (archive / "session.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--transcript-dir", str(archive.parent), "--all-projects", "--queue"], cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and "namespace" in proc.stderr.lower()
    assert not list((tmp_path / "queue").glob("*.json"))


def test_history_mining_refuses_failed_project_lookup(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    archive = tmp_path / "archive" / "unknown"
    archive.mkdir(parents=True)
    record = {"type": "user", "cwd": str(tmp_path / "missing-project"), "message": {"role": "user", "content": [{"type": "text", "text": "No, always use the safe option."}]}}
    (archive / "session.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--transcript-dir", str(archive.parent), "--all-projects", "--queue"], cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and "namespace" in proc.stderr.lower()
    assert not list((tmp_path / "queue").glob("*.json"))


def test_retain_cli_respects_project_and_shared_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    env = os.environ.copy()
    env.update(ZMEM_AUTO_RETAIN="1", ZMEM_CAPTURE="1")
    namespace = "project:retain-audit"
    row = {"evidence_id": "audit-1", "text": "Remember: use the correct deployment setting", "timestamp": "2026-09-10T10:00:00Z", "session": "s", "namespace": namespace, "host": "claude", "kind": "explicit"}
    cmd = [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "retain", "--namespace", namespace, "--session", "s", "--host", "claude"]
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    lock.write_text("held", encoding="utf-8")
    held = subprocess.run(cmd, input=json.dumps(row) + "\n", env=env, capture_output=True, text=True, timeout=30)
    assert held.returncode == 0 and not path.exists() and lock.exists()
    lock.unlink()
    retry = subprocess.run(cmd, input=json.dumps(row) + "\n", env=env, capture_output=True, text=True, timeout=30)
    assert retry.returncode == 0, retry.stderr
    entries = json.loads(path.read_text(encoding="utf-8"))
    assert len(entries) == 1 and entries[0]["namespace"] == namespace


def test_launcher_reports_lock_contention(tmp_path, monkeypatch):
    import host
    node = shutil.which("node")
    assert node
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = host.resolve_namespace(project)
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    lock.write_text("held", encoding="utf-8")
    env = os.environ.copy()
    env.update(ZMEM_CAPTURE="1", ZMEM_ROOT=str(ROOT))
    cmd = [node, str(ROOT / "hooks" / "zmem-launch.js"), "capture-correction"]
    proc = subprocess.run(cmd, input=json.dumps({"prompt": "No, always use the project setting.", "cwd": str(project), "session_id": "audit"}), env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0
    assert "retry" in proc.stdout.lower() and not path.exists() and lock.exists()
    lock.unlink()
    retry = subprocess.run(cmd, input=json.dumps({"prompt": "No, always use the project setting.", "cwd": str(project), "session_id": "audit"}), env=env, capture_output=True, text=True, timeout=30)
    assert retry.returncode == 0
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 1
    replay = subprocess.run(cmd, input=json.dumps({"prompt": "No, always use the project setting.", "cwd": str(project), "session_id": "audit"}), env=env, capture_output=True, text=True, timeout=30)
    assert replay.returncode == 0
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 1


def test_launcher_refuses_failed_project_lookup(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    env = os.environ.copy()
    env.update(ZMEM_CAPTURE="1", ZMEM_ROOT=str(ROOT))
    cmd = [shutil.which("node"), str(ROOT / "hooks" / "zmem-launch.js"), "capture-correction"]
    proc = subprocess.run(cmd, input=json.dumps({"prompt": "No, always use the project setting.", "cwd": str(tmp_path / "missing-project"), "session_id": "audit"}), env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0 and "retry" in proc.stdout.lower()
    assert not cq.queue_path_for("user:global").exists()


def test_retain_rejects_foreign_project_row(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    env = os.environ.copy()
    env.update(ZMEM_AUTO_RETAIN="1", ZMEM_CAPTURE="1")
    row = {"evidence_id": "foreign", "text": "Remember: use the other project setting", "timestamp": "2026-09-10T10:00:00Z", "session": "s", "namespace": "project:other", "host": "claude", "kind": "explicit"}
    cmd = [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "retain", "--namespace", "project:current", "--session", "s", "--host", "claude"]
    proc = subprocess.run(cmd, input=json.dumps(row) + "\n", env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0 or json.loads(proc.stdout).get("ok") is False
    assert not cq.queue_path_for("project:current").exists()
    assert not cq.queue_path_for("project:other").exists()


def test_deepseek_adapter_reports_refusal_and_redacts(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    node = shutil.which("node")
    assert node
    module = (ROOT / "deepseek-plugin" / "launcher.mjs").as_uri()
    script = "import(process.argv[1]).then(async m => console.log(JSON.stringify((await m.runCapture('correction', process.argv[2], {session:'s', namespace:process.argv[3]})).result)))"
    secret = "AKIA" + "Z" * 20
    text = "No, never use credential " + secret
    def run(namespace):
        proc = subprocess.run([node, "-e", script, module, text, namespace], env=os.environ.copy(), capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)
    assert run("")["reason"] == "namespace_unresolved"
    path = cq.queue_path_for("project:deepseek-audit")
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    lock.write_text("held", encoding="utf-8")
    assert run("project:deepseek-audit")["retryable"] is True
    lock.unlink()
    accepted = run("project:deepseek-audit")
    assert accepted["ok"] is True and accepted["id"]
    assert secret not in accepted["text"] and "REDACTED" in accepted["text"]


def test_deepseek_adapter_resolves_project_cwd(tmp_path, monkeypatch):
    import host
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    monkeypatch.delenv("ZMEM_NAMESPACE", raising=False)
    monkeypatch.delenv("ZMEM_REMOTE_URL", raising=False)
    project = tmp_path / "project"
    project.mkdir()
    node = shutil.which("node")
    assert node
    module = (ROOT / "deepseek-plugin" / "launcher.mjs").as_uri()
    script = "import(process.argv[1]).then(async m => console.log(JSON.stringify((await m.runCapture('correction', 'No, always use this project setting.', {session:'s', cwd:process.argv[2]})).result)))"
    def run(cwd):
        proc = subprocess.run([node, "-e", script, module, cwd], env=os.environ.copy(), capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)
    accepted = run(str(project))
    namespace = host.resolve_namespace(project)
    assert accepted["ok"] is True and accepted["namespace"] == namespace
    assert len(json.loads(cq.queue_path_for(namespace).read_text(encoding="utf-8"))) == 1
    assert run(str(tmp_path / "missing"))["reason"] == "namespace_unresolved"
    assert run("relative-project")["reason"] == "namespace_unresolved"
    assert not cq.queue_path_for("user:global").exists()
    explicit = _capture(tmp_path, "user:global", "No, always use the explicitly global setting.")
    assert explicit["ok"] is True and explicit["namespace"] == "user:global"


def test_deepseek_plugin_passes_project_cwd(tmp_path, monkeypatch):
    import host
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    monkeypatch.delenv("ZMEM_NAMESPACE", raising=False)
    monkeypatch.delenv("ZMEM_REMOTE_URL", raising=False)
    monkeypatch.setenv("ZMEM_CAPTURE", "1")
    monkeypatch.setenv("ZMEM_INJECT", "1")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("ZMEM_CWD", str(project))
    node = shutil.which("node")
    assert node
    stub = tmp_path / "dsh-stub.mjs"
    stub.write_text("export function createUserMessage(init) { return init; }\n", encoding="utf-8")
    loader = tmp_path / "loader.mjs"
    loader.write_text("export async function resolve(s,c,n) { if (s === '@deepseek-ai/dsh-llm') return {url:process.env.DSH_STUB, shortCircuit:true}; return n(s,c); }\n", encoding="utf-8")
    env = os.environ.copy()
    env["DSH_STUB"] = stub.as_uri()
    script = """
const handlers = {};
const ctx = {on: (n, f) => { (handlers[n] ??= []).push(f); }, tools: {register: () => {}}};
const m = await import(process.argv[1]);
await m.plugin(ctx);
const agent = {id:'audit'};
await handlers['agent/pre-step'][0]({agent, messages:[]}, async () => ({kind:'enter', messages:[{source:{kind:'user'}, content:[{type:'text', text:'No, always use the project setting.'}]}]}));
handlers['tools/result'][0]({agent}, {isError:true, error:{message:'connection refused'}});
const until = Date.now() + 15000;
while (globalThis.__zmemDsPluginState.captureQueue.length < 2 && Date.now() < until) await new Promise(r => setTimeout(r, 50));
process.env.ZMEM_CWD = process.argv[2];
handlers['tools/result'][0]({agent}, {isError:true, error:{message:'connection refused for missing project'}});
const refusalDeadline = Date.now() + 15000;
while (globalThis.__zmemDsPluginState.lastCaptureResult?.retryable !== true && Date.now() < refusalDeadline) await new Promise(r => setTimeout(r, 50));
console.log(JSON.stringify({entries:globalThis.__zmemDsPluginState.captureQueue, refusal:globalThis.__zmemDsPluginState.lastCaptureResult}));
"""
    proc = subprocess.run([node, "--experimental-loader", loader.as_uri(), "--input-type=module", "-e", script, (ROOT / "deepseek-plugin/index.mjs").as_uri(), str(tmp_path / "missing-project")], env=env, cwd=project, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    entries = result["entries"]
    namespace = host.resolve_namespace(project)
    assert {entry["kind"] for entry in entries} == {"correction", "failure"}
    assert all(entry["namespace"] == namespace for entry in entries)
    assert len(json.loads(cq.queue_path_for(namespace).read_text(encoding="utf-8"))) == 2
    assert result["refusal"]["retryable"] is True
    assert result["refusal"]["reason"] == "namespace_unresolved"


def test_codex_history_without_origin_is_report_only(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    memory = tmp_path / "MEMORY.md"
    memory.write_text("## User preferences\n- prefer the project setting\n", encoding="utf-8")
    cmd = [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--source", "codex", "--transcript-dir", str(memory)]
    report = subprocess.run(cmd + ["--json"], env=os.environ.copy(), capture_output=True, text=True, timeout=30)
    assert report.returncode == 0 and len(json.loads(report.stdout)["candidates"]) == 1
    queued = subprocess.run(cmd + ["--queue"], env=os.environ.copy(), capture_output=True, text=True, timeout=30)
    assert queued.returncode != 0 and "origin" in queued.stderr.lower()
    assert not list((tmp_path / "queue").glob("*.json"))


def test_opencode_history_routes_each_workdir(tmp_path, monkeypatch):
    import host
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    archive = tmp_path / "opencode"
    archive.mkdir()
    projects = [tmp_path / "one", tmp_path / "two"]
    rows = []
    for i, project in enumerate(projects):
        project.mkdir()
        rows.append({"harness": "opencode", "session_id": f"s{i}", "workdir": str(project), "role": "user", "blocks": [{"type": "text", "text": f"No, use project option {i} instead."}]})
    (archive / "session.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
    cmd = [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--source", "opencode", "--transcript-dir", str(archive), "--queue"]
    result = subprocess.run(cmd, cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    for i, project in enumerate(projects):
        namespace = host.resolve_namespace(project)
        entries = json.loads(cq.queue_path_for(namespace).read_text(encoding="utf-8"))
        assert len(entries) == 1 and f"option {i}" in entries[0]["message"]


def test_remote_capture_capacity_is_retryable(tmp_path):
    env = os.environ.copy()
    env.update(ZMEM_STORE=str(tmp_path / "store.sqlite"), ZMEM_DATA=str(tmp_path),
               ZMEM_REMOTE_URL="http://invalid.local", ZMEM_OPQUEUE_MAX_BYTES="1")
    payload = {"kind": "correction", "text": "No, always use the project setting.", "session": "s", "namespace": "project:remote"}
    proc = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "hooks/lib/zmem-capture-entry.py")], input=json.dumps(payload), env=env, capture_output=True, text=True, timeout=30)
    result = json.loads(proc.stdout)
    assert proc.returncode == 0 and result["ok"] is False and result["retryable"] is True
    assert not list((tmp_path / "queue").glob("*.json"))


def test_oversized_queue_refuses_admission(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = "project:oversized"
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    original = [{"id": f"old-{i}", "message": "ordinary"} for i in range(cq.MAX_QUEUE_SIZE + 1)]
    path.write_text(json.dumps(original), encoding="utf-8")
    result = _capture(tmp_path, namespace)
    assert result["ok"] is False and result["retryable"] is True
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_history_does_not_borrow_another_sessions_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    project = tmp_path / "project"
    project.mkdir()
    folder = tmp_path / "archive" / "same-folder"
    folder.mkdir(parents=True)
    def row(text, cwd=None):
        record = {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}
        if cwd is not None:
            record["cwd"] = str(cwd)
        return record
    (folder / "a.jsonl").write_text(json.dumps(row("No, use option A instead.", project)) + "\n", encoding="utf-8")
    (folder / "b.jsonl").write_text(json.dumps(row("No, use option B instead.")) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--transcript-dir", str(folder.parent), "--all-projects", "--queue"], cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and "namespace" in proc.stderr.lower()
    assert not list((tmp_path / "queue").glob("*.json"))


def test_history_inherits_origin_within_one_session(tmp_path, monkeypatch):
    import host
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    project = tmp_path / "project"
    project.mkdir()
    folder = tmp_path / "archive" / "session"
    folder.mkdir(parents=True)
    records = [
        {"type": "user", "cwd": str(project), "message": {"role": "user", "content": [{"type": "text", "text": "Hello there"}]}},
        {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "No, use the safer option instead."}]}},
    ]
    (folder / "a.jsonl").write_text("\n".join(map(json.dumps, records)) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--transcript-dir", str(folder.parent), "--all-projects", "--queue"], cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert len(json.loads(cq.queue_path_for(host.resolve_namespace(project)).read_text(encoding="utf-8"))) == 1


def test_dedup_key_is_checked_during_locked_admission(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = "project:dedup"
    first = {"id": "first", "message": "ordinary", "dedup_key": "shared"}
    second = {"id": "second", "message": "ordinary", "dedup_key": "shared"}
    assert cq.append_queue(namespace, first)
    assert cq.append_queue(namespace, second)
    assert [item["id"] for item in cq.load_queue(namespace)] == ["first"]
    assert cq.append_queue(namespace, {"id": "manual-1", "message": "same"})
    assert cq.append_queue(namespace, {"id": "manual-2", "message": "same"})
    assert len(cq.load_queue(namespace)) == 3


def test_concurrent_dedup_retries_preserve_one_item(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = "project:concurrent-dedup"
    barrier = threading.Barrier(2)
    outcomes = []
    def writer(item_id):
        barrier.wait()
        outcomes.append(cq.append_queue(namespace, {"id": item_id, "message": "same", "dedup_key": "event"}))
    threads = [threading.Thread(target=writer, args=(str(i),)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert any(outcomes)
    assert cq.append_queue(namespace, {"id": "retry", "message": "same", "dedup_key": "event"})
    assert len(cq.load_queue(namespace)) == 1


def test_mining_full_queue_refuses_without_eviction(tmp_path, monkeypatch):
    import host
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    project = tmp_path / "project"
    project.mkdir()
    namespace = host.resolve_namespace(project)
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    original = [{"id": f"old-{i}", "message": "ordinary"} for i in range(cq.MAX_QUEUE_SIZE)]
    path.write_text(json.dumps(original), encoding="utf-8")
    folder = tmp_path / "archive" / "session"
    folder.mkdir(parents=True)
    record = {"type": "user", "cwd": str(project), "message": {"role": "user", "content": [{"type": "text", "text": "No, use the safer option instead."}]}}
    (folder / "a.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--transcript-dir", str(folder.parent), "--all-projects", "--queue"], cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and re.search(r"candidate [0-9a-f]+ not admitted; retry", proc.stderr)
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_retention_full_queue_refuses_without_eviction(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    env = os.environ.copy()
    env.update(ZMEM_AUTO_RETAIN="1", ZMEM_CAPTURE="1")
    namespace = "project:retain-full"
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    original = [{"id": f"old-{i}", "message": "ordinary"} for i in range(cq.MAX_QUEUE_SIZE)]
    path.write_text(json.dumps(original), encoding="utf-8")
    row = {"evidence_id": "audit-full", "text": "Remember: use the correct deployment setting", "timestamp": "2026-09-10T10:00:00Z", "session": "s", "namespace": namespace, "host": "claude", "kind": "explicit"}
    cmd = [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "retain", "--namespace", namespace, "--session", "s", "--host", "claude"]
    proc = subprocess.run(cmd, input=json.dumps(row) + "\n", env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0 and re.search(r"candidate [0-9a-f]+ not admitted; retry", proc.stderr)
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_hermes_full_queue_refuses_without_eviction(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = "project:hermes-full"
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    original = [{"id": f"old-{i}", "message": "ordinary"} for i in range(cq.MAX_QUEUE_SIZE)]
    path.write_text(json.dumps(original), encoding="utf-8")
    payload = {"namespace": namespace, "session_id": "s", "user_message": "No, use the safer option instead."}
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "hermes-reflect", "--json"], input=json.dumps(payload), env=os.environ.copy(), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0 and json.loads(proc.stdout)["correction_captured"] is False
    assert re.search(r"candidate [0-9a-f]+ not admitted; retry", proc.stderr)
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_manual_queue_add_reports_evicted_id(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = "project:manual-full"
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    original = [{"id": f"old-{i}", "message": "ordinary"} for i in range(cq.MAX_QUEUE_SIZE)]
    path.write_text(json.dumps(original), encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "queue-add", "--namespace", namespace, "--message", "manual review note", "--type", "lesson", "--json"], env=os.environ.copy(), capture_output=True, text=True, timeout=30)
    result = json.loads(proc.stdout)
    assert proc.returncode == 0 and result["evicted_id"] == "old-0"
    entries = json.loads(path.read_text(encoding="utf-8"))
    assert len(entries) == cq.MAX_QUEUE_SIZE and all(item["id"] != "old-0" for item in entries)


def test_deepseek_plugin_persists_eviction_identities(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    monkeypatch.setenv("ZMEM_CAPTURE", "1")
    monkeypatch.setenv("ZMEM_INJECT", "1")
    monkeypatch.delenv("ZMEM_REMOTE_URL", raising=False)
    namespace = "project:deepseek-full"
    monkeypatch.setenv("ZMEM_NAMESPACE", namespace)
    state_file = tmp_path / "state.json"
    monkeypatch.setenv("ZMEM_DEEPSEEK_STATE", str(state_file))
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([{"id": f"old-{i}", "message": "ordinary"} for i in range(cq.MAX_QUEUE_SIZE)]), encoding="utf-8")
    node = shutil.which("node")
    assert node
    stub = tmp_path / "dsh-stub.mjs"
    stub.write_text("export function createUserMessage(init) { return init; }\n", encoding="utf-8")
    loader = tmp_path / "loader.mjs"
    loader.write_text("export async function resolve(s,c,n) { if (s === '@deepseek-ai/dsh-llm') return {url:process.env.DSH_STUB, shortCircuit:true}; return n(s,c); }\n", encoding="utf-8")
    env = os.environ.copy()
    env["DSH_STUB"] = stub.as_uri()
    script = """
import fs from 'node:fs';
const handlers = {};
const ctx = {on: (n, f) => { (handlers[n] ??= []).push(f); }, tools: {register: () => {}}};
const m = await import(process.argv[1]);
await m.plugin(ctx);
const state = globalThis.__zmemDsPluginState;
const wait = async (predicate) => { const until = Date.now() + 15000; while (!predicate() && Date.now() < until) await new Promise(r => setTimeout(r, 50)); };
const agent = {id:'audit'};
handlers['tools/result'][0]({agent}, {isError:true, error:{message:'connection refused'}});
await wait(() => state.lastCaptureResult?.evicted_id === 'old-0');
const failure = JSON.parse(fs.readFileSync(process.env.ZMEM_DEEPSEEK_STATE, 'utf8')).lastCaptureResult;
await handlers['agent/pre-step'][0]({agent, messages:[]}, async () => ({kind:'enter', messages:[{source:{kind:'user'}, content:[{type:'text', text:'No, always use the project setting.'}]}]}));
await wait(() => state.lastCaptureResult?.evicted_id === 'old-1');
const correction = JSON.parse(fs.readFileSync(process.env.ZMEM_DEEPSEEK_STATE, 'utf8')).lastCaptureResult;
console.log(JSON.stringify({failure, correction}));
"""
    proc = subprocess.run([node, "--experimental-loader", loader.as_uri(), "--input-type=module", "-e", script, (ROOT / "deepseek-plugin/index.mjs").as_uri()], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    entries = json.loads(path.read_text(encoding="utf-8"))
    for kind, victim in (("failure", "old-0"), ("correction", "old-1")):
        status = result[kind]
        assert status["ok"] is True and status["evicted_id"] == victim
        assert any(item["id"] == status["id"] for item in entries)
        assert all(item["id"] != victim for item in entries)
