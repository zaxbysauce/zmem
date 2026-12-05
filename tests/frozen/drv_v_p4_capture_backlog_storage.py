#!/usr/bin/env python3
"""Stdlib-only process-crash storage comparison for dispatch #477.

Crash boundaries use real child processes terminated by controlled os._exit.
This models process death/reopen, not power loss or filesystem cache loss.
ENOSPC/EACCES cases are deterministic simulations, not real device failures.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time


VARIANTS = ("same_db", "file_spool", "sidecar")
INJECTIONS = {"ENOSPC": errno.ENOSPC, "EACCES": errno.EACCES}
BUSY_LIMIT_SECONDS = 1.0
CHILD_EXIT = {"pre-enqueue": 71, "enqueue-committed": 72,
              "apply-precommit": 73, "apply-postcommit": 74}


def connect(path: Path, timeout: float = 0.08) -> sqlite3.Connection:
    db = sqlite3.connect(str(path), timeout=timeout, isolation_level=None)
    db.execute("PRAGMA busy_timeout = 80")
    return db


@contextmanager
def db_context(path: Path, timeout: float = 0.08):
    db = connect(path, timeout)
    try:
        yield db
    finally:
        db.close()


def init_target(path: Path) -> None:
    with db_context(path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        # Deliberately allow duplicate op_id rows so the receipt's effect is
        # observable: duplicate target effects would create multiple rows.
        db.execute("CREATE TABLE records(record_id INTEGER PRIMARY KEY, op_id TEXT NOT NULL, payload TEXT NOT NULL)")
        db.execute("CREATE INDEX records_by_op ON records(op_id)")
        db.execute("CREATE TABLE receipts(op_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        db.execute("CREATE TABLE pending(op_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")


def init_queue(path: Path) -> None:
    with db_context(path) as db:
        db.execute("CREATE TABLE pending(op_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")


class AtomicPublishUnavailable(RuntimeError):
    pass


class Store:
    def __init__(self, root: Path, variant: str, *, initialize: bool = True):
        self.root = root
        self.variant = variant
        self.target = root / "target.sqlite"
        self.queue_db = self.target if variant == "same_db" else root / "queue.sqlite"
        self.spool = root / "spool"
        self.fail_once: str | None = None
        self.atomic_link_status = "not-applicable" if variant != "file_spool" else "not-probed"
        self.directory_fsync_status = "not-applicable" if os.name == "nt" else "not-probed"
        if initialize:
            init_target(self.target)
            if variant == "sidecar":
                init_queue(self.queue_db)
            if variant == "file_spool":
                self.spool.mkdir()

    def spool_path(self, op_id: str) -> Path:
        key = hashlib.sha256(op_id.encode("utf-8")).hexdigest()
        return self.spool / (key + ".json")

    def _spool_bytes(self, op_id: str, payload: str) -> bytes:
        return json.dumps({"op_id": op_id, "payload": payload},
                          separators=(",", ":")).encode("utf-8")

    def _persist_spool(self, op_id: str, payload: str, *, crash_before_publish: bool = False) -> bool:
        final = self.spool_path(op_id)
        data = self._spool_bytes(op_id, payload)
        fd, temp_name = tempfile.mkstemp(prefix=".pending-", suffix=".tmp", dir=self.spool)
        temp = Path(temp_name)
        published = False
        try:
            with os.fdopen(fd, "wb") as stream:
                if self.fail_once:
                    failure = self.fail_once
                    self.fail_once = None
                    raise OSError(INJECTIONS[failure], "simulated " + failure)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                if crash_before_publish:
                    os._exit(CHILD_EXIT["pre-enqueue"])
            try:
                # Same-directory hard link is atomic create-if-absent. It never
                # replaces an existing operation's durable payload.
                os.link(temp, final)
                published = True
                self.atomic_link_status = "available (os.link create-if-absent)"
            except FileExistsError:
                self.atomic_link_status = "available (existing destination compared)"
                return final.read_bytes() == data
            except OSError as exc:
                self.atomic_link_status = f"unavailable ({type(exc).__name__}: {exc})"
                raise AtomicPublishUnavailable(self.atomic_link_status) from exc
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
        if published and os.name != "nt":
            try:
                dir_fd = os.open(self.spool, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                    self.directory_fsync_status = "available"
                finally:
                    os.close(dir_fd)
            except OSError as exc:
                self.directory_fsync_status = f"unavailable ({type(exc).__name__}: {exc})"
        return True

    def persist(self, op_id: str, payload: str) -> bool:
        if self.variant == "file_spool":
            return self._persist_spool(op_id, payload)
        with db_context(self.queue_db) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if self.fail_once:
                    failure = self.fail_once
                    self.fail_once = None
                    raise OSError(INJECTIONS[failure], "simulated " + failure)
                db.execute("INSERT OR IGNORE INTO pending(op_id,payload) VALUES(?,?)",
                           (op_id, payload))
                stored = db.execute(
                    "SELECT payload FROM pending WHERE op_id=?", (op_id,)
                ).fetchone()[0]
                db.execute("COMMIT")
                return stored == payload
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def enqueue(self, op_id: str, payload: str) -> bool:
        try:
            return self.persist(op_id, payload)
        except AtomicPublishUnavailable:
            return False
        except OSError:
            return False
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                return False
            raise

    def persist_then_exit(self, op_id: str, payload: str, mode: str) -> None:
        if mode == "pre-enqueue":
            if self.variant == "file_spool":
                self._persist_spool(op_id, payload, crash_before_publish=True)
                raise AssertionError("pre-publish exit did not happen")
            with db_context(self.queue_db) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT OR IGNORE INTO pending(op_id,payload) VALUES(?,?)",
                           (op_id, payload))
                os._exit(CHILD_EXIT[mode])  # uncommitted transaction is abandoned
        if not self.persist(op_id, payload):
            raise AssertionError("durable enqueue was not admitted")
        os._exit(CHILD_EXIT[mode])  # durable pending state, upstream ack not sent

    def pending_items(self) -> list[tuple[str, str]]:
        if self.variant == "file_spool":
            items = []
            for path in self.spool.glob("*.json"):
                data = json.loads(path.read_text(encoding="utf-8"))
                items.append((data["op_id"], data["payload"]))
            return sorted(items)
        with db_context(self.queue_db) as db:
            return list(db.execute("SELECT op_id,payload FROM pending ORDER BY op_id"))

    def target_count(self, op_id: str) -> int:
        with db_context(self.target) as db:
            return db.execute("SELECT count(*) FROM records WHERE op_id=?", (op_id,)).fetchone()[0]

    def _apply_target(self, op_id: str, payload: str, *, crash_before_commit: bool = False) -> None:
        with db_context(self.target) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                inserted = db.execute(
                    "INSERT OR IGNORE INTO receipts(op_id,payload) VALUES(?,?)",
                    (op_id, payload),
                ).rowcount == 1
                if inserted:
                    db.execute("INSERT INTO records(op_id,payload) VALUES(?,?)",
                               (op_id, payload))
                else:
                    recorded = db.execute(
                        "SELECT payload FROM receipts WHERE op_id=?", (op_id,)
                    ).fetchone()[0]
                    if recorded != payload:
                        raise ValueError("idempotency key reused with a different target payload")
                if self.variant == "same_db":
                    db.execute("DELETE FROM pending WHERE op_id=?", (op_id,))
                if crash_before_commit:
                    os._exit(CHILD_EXIT["apply-precommit"])
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def acknowledge_queue(self, op_id: str) -> None:
        if self.variant == "same_db":
            return  # target and queue acknowledgement committed atomically
        if self.variant == "sidecar":
            with db_context(self.queue_db) as db:
                db.execute("DELETE FROM pending WHERE op_id=?", (op_id,))
        else:
            try:
                self.spool_path(op_id).unlink()
            except FileNotFoundError:
                pass

    def apply_one(self, op_id: str, payload: str, *, crash_before_commit: bool = False,
                  crash_after_target_commit: bool = False) -> None:
        self._apply_target(op_id, payload, crash_before_commit=crash_before_commit)
        if crash_after_target_commit:
            os._exit(CHILD_EXIT["apply-postcommit"])
        self.acknowledge_queue(op_id)

    def stale_temp_count(self) -> int:
        return len(list(self.spool.glob("*.tmp"))) if self.variant == "file_spool" else 0

    def residual_count(self) -> int:
        if self.variant == "file_spool":
            return len(list(self.spool.glob("*.json")))
        with db_context(self.queue_db) as db:
            return db.execute("SELECT count(*) FROM pending").fetchone()[0]


def child_main(args: argparse.Namespace) -> None:
    store = Store(Path(args.root), args.variant, initialize=False)
    if args.child_mode in ("pre-enqueue", "enqueue-committed"):
        store.persist_then_exit(args.op_id, args.payload, args.child_mode)
    elif args.child_mode == "apply-precommit":
        store.apply_one(args.op_id, args.payload, crash_before_commit=True)
    elif args.child_mode == "apply-postcommit":
        store.apply_one(args.op_id, args.payload, crash_after_target_commit=True)
    raise AssertionError("child mode returned without a controlled exit")


def run_crash_child(mode: str, variant: str, root: Path, op_id: str, payload: str) -> None:
    cmd = [
        sys.executable, str(Path(__file__).resolve()), "--child-mode", mode,
        "--variant", variant, "--root", str(root), "--op-id", op_id, "--payload", payload,
    ]
    try:
        result = subprocess.run(cmd, timeout=10, check=False, stdout=None, stderr=None)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"child timed out at {mode}") from exc
    expected = CHILD_EXIT[mode]
    if result.returncode != expected:
        raise RuntimeError(f"{mode} child exit was {result.returncode}, expected {expected}")


def scenario(variant: str, root: Path, operations: int) -> dict:
    store = Store(root, variant)
    if variant == "file_spool":
        probe_id = variant + "-atomic-publish-probe"
        if not store.enqueue(probe_id, "probe"):
            return {
                "variant": variant,
                "available": False,
                "atomic_publish": store.atomic_link_status,
                "reason": "platform cannot provide atomic create-if-absent publication",
            }
        store.spool_path(probe_id).unlink()
    times = []
    for n in range(operations):
        op_id = f"{variant}-normal-{n}"
        started = time.perf_counter()
        assert store.enqueue(op_id, "payload-" + str(n))
        times.append(time.perf_counter() - started)
    for op_id, payload in store.pending_items():
        store.apply_one(op_id, payload)

    # Death before durable commit/publish: no upstream ack; no queue item after
    # recovery. The spool may leave an unreferenced fsynced temporary file.
    op_id = variant + "-pre-durable"
    run_crash_child("pre-enqueue", variant, root, op_id, "pre-durable")
    store = Store(root, variant, initialize=False)
    pre_durable_pending = (op_id, "pre-durable") in store.pending_items()
    orphan_temp_files = store.stale_temp_count()
    assert not pre_durable_pending
    if variant == "file_spool":
        assert orphan_temp_files == 1
        for path in store.spool.glob("*.tmp"):
            path.unlink()
    assert store.stale_temp_count() == 0

    # Death after durable enqueue but before upstream acknowledgement. Restart
    # sees the item, while the sender can retry the same idempotency key.
    op_id = variant + "-enqueue-committed"
    run_crash_child("enqueue-committed", variant, root, op_id, "durable")
    store = Store(root, variant, initialize=False)
    assert (op_id, "durable") in store.pending_items()
    ack_before_crash = False
    assert store.enqueue(op_id, "durable")
    store.apply_one(op_id, "durable")
    assert store.target_count(op_id) == 1

    # Death during target transaction before commit must produce no target
    # effect; the durable queue entry remains for replay.
    op_id = variant + "-apply-precommit"
    assert store.enqueue(op_id, "precommit")
    run_crash_child("apply-precommit", variant, root, op_id, "precommit")
    store = Store(root, variant, initialize=False)
    assert store.target_count(op_id) == 0
    assert (op_id, "precommit") in store.pending_items()
    store.apply_one(op_id, "precommit")
    assert store.target_count(op_id) == 1

    # For distinct queues, die after target commit but before queue ack. The
    # receipt gates a replay to exactly one target row. Same-DB ack is atomic.
    op_id = variant + "-apply-postcommit"
    assert store.enqueue(op_id, "postcommit")
    if variant == "same_db":
        store.apply_one(op_id, "postcommit")
        postcommit = "atomic target and queue commit"
    else:
        run_crash_child("apply-postcommit", variant, root, op_id, "postcommit")
        store = Store(root, variant, initialize=False)
        assert store.target_count(op_id) == 1
        assert (op_id, "postcommit") in store.pending_items()
        store.apply_one(op_id, "postcommit")
        postcommit = "queue retained after target commit; replay produced one target row"
    assert store.target_count(op_id) == 1

    # Same-key/same-payload replay is accepted. A changed payload must be
    # denied without replacing the originally durable identity.
    conflict_id = variant + "-duplicate-payload"
    assert store.enqueue(conflict_id, "original")
    identical_replay_ack = store.enqueue(conflict_id, "original")
    mismatched_replay_ack = store.enqueue(conflict_id, "changed")
    observed = dict(store.pending_items())[conflict_id]
    conflict = {
        "identical_replay_acknowledged": identical_replay_ack,
        "mismatched_replay_acknowledged": mismatched_replay_ack,
        "preserved_original_payload": observed == "original",
        "observed_payload": observed,
        "dimension_pass": identical_replay_ack and not mismatched_replay_ack and observed == "original",
    }
    # Remove this test item without applying its intentionally changed payload.
    if variant == "file_spool":
        store.spool_path(conflict_id).unlink()
    else:
        with db_context(store.queue_db) as db:
            db.execute("DELETE FROM pending WHERE op_id=?", (conflict_id,))

    # Deterministic injection only: do not report these as real device errors.
    failure_results = {}
    for name in INJECTIONS:
        failure_id = f"{variant}-failure-{name}"
        store.fail_once = name
        failure_results[name] = not store.enqueue(failure_id, "must-not-ack")
        assert failure_results[name]
        assert (failure_id, "must-not-ack") not in store.pending_items()
        assert store.target_count(failure_id) == 0

    locker = connect(store.target, timeout=0.08)
    locker.execute("BEGIN IMMEDIATE")
    busy_id = variant + "-target-busy"
    started = time.perf_counter()
    busy_ack = store.enqueue(busy_id, "busy")
    busy_elapsed = time.perf_counter() - started
    locker.execute("ROLLBACK")
    locker.close()
    assert busy_elapsed < BUSY_LIMIT_SECONDS
    if variant == "same_db":
        assert not busy_ack
    else:
        assert busy_ack
        assert (busy_id, "busy") in store.pending_items()
        store.apply_one(busy_id, "busy")

    # Bounded concurrent burst while a separate target writer holds the lock.
    burst_size = 16
    burst_lock = connect(store.target, timeout=0.08)
    burst_lock.execute("BEGIN IMMEDIATE")
    burst_started = time.perf_counter()
    try:
        with ThreadPoolExecutor(max_workers=burst_size) as pool:
            futures = [
                pool.submit(store.enqueue, f"{variant}-burst-{n}", f"burst-payload-{n}")
                for n in range(burst_size)
            ]
            burst_acks = [future.result(timeout=2) for future in futures]
    finally:
        burst_lock.execute("ROLLBACK")
        burst_lock.close()
    burst_elapsed = time.perf_counter() - burst_started
    assert burst_elapsed < 5.0
    pending_after_burst = dict(store.pending_items())
    correct_acks = 0
    misacknowledgements = 0
    for n, acknowledged in enumerate(burst_acks):
        item_id = f"{variant}-burst-{n}"
        expected_payload = f"burst-payload-{n}"
        if acknowledged:
            if pending_after_burst.get(item_id) == expected_payload:
                correct_acks += 1
            else:
                misacknowledgements += 1
        elif item_id in pending_after_burst:
            misacknowledgements += 1
    assert misacknowledgements == 0
    assert correct_acks == sum(burst_acks)
    for n, acknowledged in enumerate(burst_acks):
        if acknowledged:
            store.apply_one(f"{variant}-burst-{n}", f"burst-payload-{n}")
    burst_result = {
        "items": burst_size,
        "acknowledged": sum(burst_acks),
        "correctly_persisted_acknowledgements": correct_acks,
        "misacknowledgements": misacknowledgements,
        "elapsed_ms": round(burst_elapsed * 1000, 3),
        "target_lock_held_during_enqueues": True,
        "bounded_below_seconds": 5.0,
    }
    assert store.residual_count() == 0
    sorted_times = sorted(times)
    p95 = sorted_times[min(len(sorted_times) - 1, math.ceil(len(sorted_times) * .95) - 1)]
    return {
        "variant": variant,
        "operations": operations,
        "enqueue_ms": {
            "p50": round(statistics.median(times) * 1000, 3),
            "p95": round(p95 * 1000, 3),
            "max": round(max(times) * 1000, 3),
        },
        "target_busy_enqueue": {
            "acknowledged": busy_ack,
            "elapsed_ms": round(busy_elapsed * 1000, 3),
            "bounded_below_seconds": BUSY_LIMIT_SECONDS,
        },
        "concurrent_target_busy_burst": burst_result,
        "atomic_publish": {
            "method": "os.link from fsynced same-directory temp file",
            "available": store.atomic_link_status,
            "directory_fsync": store.directory_fsync_status,
        },
        "crash_boundaries": {
            "before_own_commit_or_publish": {
                "upstream_acknowledged": False,
                "pending_after_reopen": pre_durable_pending,
                "orphan_fsynced_temp_files_before_cleanup": orphan_temp_files,
            },
            "durable_enqueue_before_upstream_ack": {
                "upstream_acknowledged": ack_before_crash,
                "recovered_after_reopen": True,
            },
            "target_apply_before_commit": "child exited abruptly; no effect committed; queue replayed",
            "target_commit_before_queue_ack": postcommit,
        },
        "idempotency": {
            "receipt_in_target_db": True,
            "target_effects_after_replay": 1,
            "mismatched_duplicate_payload": conflict,
        },
        "failure_injections": {
            "kind": "simulated OSError; not real ENOSPC/EACCES",
            "upstream_acknowledged": {name: not failed for name, failed in failure_results.items()},
        },
        "residual_pending_items": store.residual_count(),
        "residual_spool_temps": store.stale_temp_count(),
        "durability_scope": "abrupt process death/reopen; not power-loss simulation",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operations", type=int, default=40)
    parser.add_argument("--child-mode", choices=tuple(CHILD_EXIT))
    parser.add_argument("--variant", choices=VARIANTS)
    parser.add_argument("--root")
    parser.add_argument("--op-id")
    parser.add_argument("--payload")
    args = parser.parse_args()
    if args.child_mode:
        if not all((args.variant, args.root, args.op_id, args.payload is not None)):
            parser.error("child mode needs --variant, --root, --op-id, and --payload")
        child_main(args)
        return
    if not 1 <= args.operations <= 1000:
        parser.error("--operations must be from 1 through 1000")
    results = []
    with tempfile.TemporaryDirectory(prefix="dispatch-477-") as temp:
        base = Path(temp)
        for variant in VARIANTS:
            case_dir = base / variant
            case_dir.mkdir()
            results.append(scenario(variant, case_dir, args.operations))
    print(json.dumps({
        "probe": "dispatch-477 pre-freeze storage comparison",
        "variants": results,
        "note": "Prototype evidence only; comparative dimensions do not select production policy.",
    }, indent=2))


if __name__ == "__main__":
    main()
