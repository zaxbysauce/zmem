from __future__ import annotations

import argparse
import calendar
import contextlib
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import tempfile
import sqlite3
import struct
import subprocess
import sys
import time
import uuid
import glob
from datetime import datetime, timezone
from pathlib import Path
from storelib.opcmds import command_prefix
from storelib.schema import _acquire_schema_lock_with_liveness, MAINTENANCE_LOCK_STALE_SECONDS, SCHEMA_LOCK_POLL_SECONDS, SCHEMA_LOCK_STALE_SECONDS, SCHEMA_LOCK_WAIT_SECONDS, STORE_PATH, _acquire_maintenance_lock_with_liveness, _cleanup_stale_writer_leases, _commit, _env_float, _host, _parse_iso_to_epoch, _read_schema_version, _release_named_lock, _strict_acquire_lock, _wait_for_open_connections, now_iso

SNAPSHOT_PREFIX = "store-"

PRERESTORE_PREFIX = "prerestore-"

SNAPSHOT_SUFFIX = ".sqlite"
# Retention only ever considers files matching THIS glob. `prerestore-*` files
# deliberately fall outside it: the safety copy taken right before a restore is
# the rollback path for that restore and must never be pruned by an unrelated
# automatic backup rotation.

SNAPSHOT_GLOB = SNAPSHOT_PREFIX + "*" + SNAPSHOT_SUFFIX


BACKUP_DEFAULT_RETENTION = 7

# Per-session cooldown sentinel sweep (issue #23 "Minor, related"). The
# capture/convention hooks write one dot-named marker file per session into the
# data dir to de-duplicate their prompt within that session; nothing removed
# them, so they accumulated unboundedly. A marker is only meaningful for the
# session named in its filename, so anything older than this TTL is garbage.
# Default matches backup retention. The SessionStart hook fires `sweep` detached
# each session so the dir stays bounded.

SENTINEL_PREFIXES = (".capture-prompted-", ".convention-prompted-", ".convention-commit-prompted-", ".drift-checked-")

SENTINEL_SWEEP_DAYS_DEFAULT = _env_float("ZMEM_SENTINEL_SWEEP_DAYS", 7.0)


# Stale-lock timeouts. An mtime lease cannot tell "crashed" from "slower than
# the timeout", so both are set far above any realistic run; the worst case if
# a genuinely-slow holder is broken is two concurrent runs (today's behavior),
# never corruption.
#   backup: a snapshot of this store takes well under a second; 10 minutes
#     covers a pathologically large store on a slow/contended disk.
#   consolidate: clustering is O(n^2) over live rows plus optional embedding
#     work, and is the longer of the two by design, so it gets 30 minutes —
#     deliberately longer than backup's, per the P11 spec.

BACKUP_LOCK_STALE_SECONDS = _env_float("ZMEM_BACKUP_LOCK_STALE", 600.0)

CONSOLIDATE_LOCK_STALE_SECONDS = _env_float("ZMEM_CONSOLIDATE_LOCK_STALE", 1800.0)




class SnapshotError(RuntimeError):
    """A snapshot could not be produced, or failed verification. When raised by
    verify_snapshot()/create_snapshot() the bad snapshot file has already been
    deleted — a file left in the backup dir is always a verified one."""

def _lock_path(name: str) -> Path:
    """Advisory lockfile for a single-flight command, in the store dir."""
    return STORE_PATH.parent / f".zmem-{name}.lock"

def _acquire_lock(name: str, stale_seconds: float) -> str | None:
    """Take the single-flight lock for `name`. None => another run holds it and
    the caller must skip. Proceeds unlocked (returns a token) when host.py is
    unavailable — `_host is None` is a supported degraded mode in this file."""
    if _host is None:
        return "unlocked"
    return _host.acquire_lock(_lock_path(name), stale_seconds)

def _release_lock(name: str, token: str | None) -> None:
    if _host is None or not token:
        return
    _host.release_lock(_lock_path(name), token)

def _backup_dir(out_dir: str | None = None) -> Path:
    """--out-dir > $ZMEM_BACKUP_DIR > <store dir>/backups."""
    if out_dir:
        return Path(out_dir).expanduser()
    env_dir = os.environ.get("ZMEM_BACKUP_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir).expanduser()
    return STORE_PATH.parent / "backups"

def _ensure_backup_dir(out_dir: str | None = None) -> Path:
    """Resolve + create the backup dir, hardening perms only on first creation
    (mirrors connect()'s gate — icacls on every run would be a needless cost on
    a path the SessionStart hook touches every session)."""
    d = _backup_dir(out_dir)
    existed = d.is_dir()
    d.mkdir(parents=True, exist_ok=True)
    if not existed and _host is not None:
        # Dirs get (OI)(CI) so snapshots created inside inherit the ACL.
        _host.set_owner_only_perms(d)
    return d

def _snapshot_stamp() -> str:
    """Filename-safe UTC timestamp: now_iso()'s clock, minus the colons that
    are illegal in Windows filenames."""
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())

def _new_snapshot_path(backup_dir: Path, prefix: str) -> Path:
    """A not-yet-existing snapshot path. Two snapshots inside the same wall
    clock second get a `-N` uniquifier rather than silently overwriting each
    other (retention orders by mtime, so the suffix never confuses rotation)."""
    stamp = _snapshot_stamp()
    p = backup_dir / f"{prefix}{stamp}{SNAPSHOT_SUFFIX}"
    n = 1
    while p.exists():
        p = backup_dir / f"{prefix}{stamp}-{n}{SNAPSHOT_SUFFIX}"
        n += 1
    return p

def _row_counts(conn: sqlite3.Connection) -> tuple[int, int]:
    """(total, live) row counts of the memory table."""
    total = conn.execute("SELECT count(*) FROM memory").fetchone()[0]
    live = conn.execute(
        "SELECT count(*) FROM memory WHERE superseded_at IS NULL"
    ).fetchone()[0]
    return int(total), int(live)

def counts_agree(
    before: tuple[int, int], after: tuple[int, int], snap: tuple[int, int]
) -> tuple[bool, str]:
    """Does the snapshot's (total, live) row count match the source's?

    Pure function so the concurrent-writer branch is directly testable — it is
    otherwise unreachable without racing a real writer.

    Source counts are sampled BEFORE and AFTER the page copy. In the common
    case nothing committed in between (before == after) and the snapshot must
    match EXACTLY — anything else means pages went missing and the snapshot is
    rejected. If a concurrent writer did commit (before != after), the snapshot
    legitimately captured some instant between the two samples, so each count
    only has to land within the observed band. `total` is monotonically
    non-decreasing (nothing ever DELETEs from `memory`; supersession is a
    tombstone UPDATE) while `live` can move either way, hence min/max bounds
    rather than a direction assumption.
    """
    if before == after:
        if snap == before:
            return True, f"exact match (total={snap[0]} live={snap[1]})"
        return False, (
            f"row count mismatch: snapshot total={snap[0]} live={snap[1]} "
            f"vs source total={before[0]} live={before[1]}"
        )
    lo = (min(before[0], after[0]), min(before[1], after[1]))
    hi = (max(before[0], after[0]), max(before[1], after[1]))
    ok = all(lo[i] <= snap[i] <= hi[i] for i in (0, 1))
    band = (
        f"source changed during snapshot (before total={before[0]} live={before[1]}, "
        f"after total={after[0]} live={after[1]}); snapshot total={snap[0]} live={snap[1]}"
    )
    return ok, (band + " - within band" if ok else band + " - OUTSIDE band")

SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")



def _discard_snapshot(path: Path) -> None:
    """Delete a snapshot that failed verification, plus any sidecars it left.
    Best-effort: a file we cannot delete is reported by the caller's error, and
    is never counted as a successful backup."""
    for candidate in [path] + [Path(str(path) + s) for s in SIDECAR_SUFFIXES]:
        try:
            if candidate.exists():
                candidate.unlink()
        except OSError:
            pass

def verify_snapshot(
    snapshot_path: Path, src_before: tuple[int, int], src_after: tuple[int, int]
) -> dict:
    """PRAGMA integrity_check + row-count comparison on a freshly written
    snapshot. On ANY failure the snapshot file is DELETED and SnapshotError is
    raised, so a caller can never mistake a bad snapshot for a good one (and
    the caller must therefore not update `last_backup` or run retention)."""
    try:
        conn = sqlite3.connect(str(snapshot_path))
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            snap = _row_counts(conn)
        finally:
            conn.close()
    except Exception as e:  # unreadable / not a database / no memory table
        _discard_snapshot(snapshot_path)
        raise SnapshotError(f"snapshot could not be verified: {e}") from e

    if integrity != "ok":
        _discard_snapshot(snapshot_path)
        raise SnapshotError(f"snapshot integrity_check failed: {integrity}")

    ok, note = counts_agree(src_before, src_after, snap)
    if not ok:
        _discard_snapshot(snapshot_path)
        raise SnapshotError(note)

    return {
        "path": str(snapshot_path),
        "integrity_check": integrity,
        "snapshot_total": snap[0],
        "snapshot_live": snap[1],
        "source_total": src_after[0],
        "source_live": src_after[1],
        "count_note": note,
    }

def create_snapshot(src_path: Path, dest_path: Path) -> dict:
    """Online-backup `src_path` to `dest_path`, then verify it.

    Safe against concurrent writers on the source: the page copy runs under
    SQLite's own locking (busy_timeout + the backup API's built-in retry), and
    the source is never checkpointed, renamed, or otherwise mutated by us.
    Raises SnapshotError (having deleted the partial/bad destination) if the
    copy or the verification fails.
    """
    if not src_path.exists() or src_path.stat().st_size == 0:
        raise SnapshotError(f"source store missing or empty: {src_path}")

    try:
        src = sqlite3.connect(str(src_path))
    except sqlite3.Error as e:
        raise SnapshotError(f"cannot open source store {src_path}: {e}") from e
    try:
        src.execute("PRAGMA busy_timeout=5000")
        before = _row_counts(src)
        dst = sqlite3.connect(str(dest_path))
        try:
            # pages=-1 (default) copies the whole db; sleep=0.25 is the
            # built-in wait between SQLITE_BUSY retries.
            src.backup(dst)
            # The page copy includes page 1, so the snapshot inherits the
            # source's WAL journal mode. Flip it back to the rollback journal:
            # a WAL-mode snapshot makes every later READER (our own verify,
            # the restore pre-flight, a human running sqlite3 on it) create
            # `-wal`/`-shm` sidecars beside it — and a read-only reader cannot
            # checkpoint them away on close, so they persist as orphans in the
            # backup dir and get dragged along by a restore. A rollback-journal
            # snapshot is a single self-contained file with no sidecars at all.
            # `restore` puts the destination back into WAL right after the copy.
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
        after = _row_counts(src)
    except Exception as e:
        _discard_snapshot(dest_path)
        raise SnapshotError(f"snapshot copy failed: {e}") from e
    finally:
        src.close()

    return verify_snapshot(dest_path, before, after)

def list_snapshots(backup_dir: Path) -> list[Path]:
    """Snapshots matching the retention glob, oldest first. Ordered by mtime
    (then name) rather than by filename alone, so the same-second `-N`
    uniquifier can never invert chronological order."""
    items: list[tuple[int, str, Path]] = []
    try:
        candidates = list(backup_dir.glob(SNAPSHOT_GLOB))
    except OSError:
        return []
    for p in candidates:
        try:
            if not p.is_file():
                continue
            st = p.stat()
        except OSError:
            continue
        items.append((st.st_mtime_ns, p.name, p))
    items.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in items]

def apply_retention(backup_dir: Path, retention: int) -> list[Path]:
    """Delete the OLDEST `store-*.sqlite` snapshots beyond the newest
    `retention`. Never touches anything else in the directory — a file that
    does not match the glob (including every `prerestore-*` safety copy) is
    left strictly alone. `retention <= 0` disables pruning entirely.

    A pruned snapshot's OWN sidecars (`-wal`/`-shm`/`-journal`) go with it:
    they are files we created, not unrelated ones, and leaving them would
    orphan them forever (the glob cannot match them).
    """
    if retention is None or retention <= 0:
        return []
    snaps = list_snapshots(backup_dir)
    if len(snaps) <= retention:
        return []
    removed: list[Path] = []
    for p in snaps[: len(snaps) - retention]:
        try:
            p.unlink()
        except OSError as e:
            print(f"[zmem] backup: could not prune {p}: {e}", file=sys.stderr)
            continue
        removed.append(p)
        for suffix in SIDECAR_SUFFIXES:
            sib = Path(str(p) + suffix)
            try:
                if sib.exists():
                    sib.unlink()
            except OSError:
                pass
    return removed

def _backup_interval_days() -> float:
    """$ZMEM_BACKUP_INTERVAL_DAYS (default 1). Read per call so tests and the
    launcher can change it without re-importing."""
    v = _env_float("ZMEM_BACKUP_INTERVAL_DAYS", 1.0)
    return v if v >= 0 else 1.0

def _backup_due(conn: sqlite3.Connection) -> tuple[bool, float, float]:
    """(due, days_since_last, interval_days) from the `last_backup` meta row.
    A missing/unparseable timestamp means due (fail toward taking a backup)."""
    interval = _backup_interval_days()
    row = conn.execute("SELECT value FROM meta WHERE key='last_backup'").fetchone()
    if not row or not row[0]:
        return True, -1.0, interval
    last_epoch = _parse_iso_to_epoch(row[0])
    if last_epoch <= 0:
        return True, -1.0, interval
    days = (time.time() - last_epoch) / 86400.0
    return days >= interval, days, interval

def cmd_backup(
    conn: sqlite3.Connection,
    *,
    retention: int = BACKUP_DEFAULT_RETENTION,
    out_dir: str | None = None,
    if_due: bool = False,
) -> int:
    """Take a verified snapshot of the store; return a process exit code.

    Single-flighted against other `backup` runs (the SessionStart hook fires
    one detached per session, and a human may run one by hand at the same
    moment). `--if-due` gates on the `last_backup` meta row so the hook's
    automatic trigger is a cheap no-op almost every session; without it the
    backup always runs, which is what direct CLI and verification runs want.
    """
    token = _acquire_lock("backup", BACKUP_LOCK_STALE_SECONDS)
    if token is None:
        print("[zmem] backup: another backup is already running - skipped")
        return 0
    try:
        if if_due:
            due, days, interval = _backup_due(conn)
            if not due:
                print(f"[zmem] backup: not due - last backup {days:.3f}d ago, "
                      f"interval {interval}d; skipped")
                return 0

        try:
            backup_dir = _ensure_backup_dir(out_dir)
            dest = _new_snapshot_path(backup_dir, SNAPSHOT_PREFIX)
            info = create_snapshot(STORE_PATH, dest)
        except (SnapshotError, OSError) as e:
            print(f"[zmem] backup FAILED: {e}", file=sys.stderr)
            print("[zmem] backup: bad snapshot deleted; last_backup NOT updated; "
                  "retention NOT applied", file=sys.stderr)
            return 1

        print(f"[zmem] backup: snapshot {info['path']}")
        print(f"[zmem] backup: integrity_check={info['integrity_check']}")
        print(f"[zmem] backup: rows snapshot total={info['snapshot_total']} "
              f"live={info['snapshot_live']} vs source total={info['source_total']} "
              f"live={info['source_live']} - {info['count_note']}")

        # Only now — after both checks passed — is this a successful backup.
        # This is bookkeeping for `--if-due`, not part of the snapshot: the
        # file on disk is already written and verified. A write/commit failure
        # here must not escape as an unhandled traceback past `finally:
        # _release_lock` and make a good backup look like a failed one. The
        # only consequence of a missed row is that the next `--if-due` run
        # takes an extra snapshot, which is the safe direction to fail.
        try:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('last_backup', ?)",
                (now_iso(),),
            )
            _commit(conn)
        except sqlite3.Error as e:
            print(f"[zmem] backup: WARNING - snapshot is good but recording "
                  f"last_backup failed ({e}); the next --if-due run will take "
                  f"another snapshot", file=sys.stderr)

        removed = apply_retention(backup_dir, retention)
        kept = len(list_snapshots(backup_dir))
        if removed:
            print(f"[zmem] backup: retention={retention} pruned {len(removed)} "
                  f"old snapshot(s): {', '.join(p.name for p in removed)}")
        print(f"[zmem] backup: {kept} snapshot(s) retained in {backup_dir}")
        return 0
    finally:
        _release_lock("backup", token)

def _sweep_candidate_dirs() -> list[Path]:
    """Every directory the capture/convention hooks may write their per-session
    cooldown markers into (union of both hooks' resolution chains, deduped)."""
    dirs: list[Path] = []

    def _add(p: Path) -> None:
        if p not in dirs:
            dirs.append(p)

    store = os.environ.get("ZMEM_STORE")
    if store:
        _add(Path(store).parent)
    for var in ("ZMEM_DATA", "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA"):
        v = os.environ.get(var)
        if v:
            _add(Path(v))
    _add(Path.home() / ".zmem")
    legacy = Path.home() / ".zcode" / "memory"
    if legacy.is_dir():
        _add(legacy)
    scan = Path.home() / ".zcode" / "cli" / "plugins" / "data"
    if scan.is_dir():
        try:
            for d in scan.iterdir():
                if d.is_dir() and "zmem" in d.name.lower():
                    _add(d)
        except OSError:
            pass  # fail-open: an unreadable scan root must never break the sweep
    return dirs

CONVENTION_META_PREFIXES = (
    "convention_count_",          # retired hook-era writer (orphaned rows)
    "convention_count_sess_",     # retired hook-era writer (orphaned rows)
    "hermes_convention_count_",   # live hermes ring writer (0.144.0 JSON shape)
)

# Set by cmd_sweep after every run so callers that drive the sweep in-process
# (session-cadence) can fold the meta counts into their own summary without
# re-deriving them. None means "meta pruning skipped" (absent/locked/
# unreadable/newer-schema store) or "cmd_sweep not yet run".
last_meta_prune: "tuple[int, int, int] | None" = None


CONVENTION_ROW_CAP_DEFAULT = 64


def convention_row_cap() -> int:
    """The per-host bound on retained PARSEABLE convention rows (issue
    #446 AC2). Env-tunable via ZMEM_CONVENTION_ROW_CAP; an invalid,
    negative, or unparsable value falls back to the default (the
    ZMEM_SENTINEL_SWEEP_DAYS finite-check discipline; 0 is a valid
    aggressive setting — everything deletable goes on every call)."""
    raw = os.environ.get("ZMEM_CONVENTION_ROW_CAP", "")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return CONVENTION_ROW_CAP_DEFAULT
    if value < 0:
        return CONVENTION_ROW_CAP_DEFAULT
    return value


def convention_family_key_count(conn) -> int:
    """Key-only family COUNT over the meta PRIMARY KEY (issue #446): the
    per-hermes-convention-call trigger probe. Prefix RANGE predicates
    (never substr, never value parsing) so the index serves the scan;
    deduped by key because 'convention_count_' is itself a prefix of
    'convention_count_sess_'."""
    seen: "set[str]" = set()
    for prefix in CONVENTION_META_PREFIXES:
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        for row in conn.execute(
                "SELECT key FROM meta WHERE key >= ? AND key < ?",
                (prefix, upper)):
            if row[0] not in seen:
                seen.add(row[0])
    return len(seen)


def _prune_convention_meta_conn(conn, *, cutoff_epoch: float,
                                current_session: str,
                                now_epoch: "float | None" = None,
                                row_cap: "int | None" = None,
                                dry_run: bool = False
                                ) -> "tuple[int, int, int] | None":
    """Connection-agnostic core (issue #446). The CALLER owns the
    transaction on real runs (BEGIN IMMEDIATE before, commit/rollback
    after); a dry run only reads. Returns (removed, retained,
    unparseable), or None when the schema gate refuses (a pre-init or
    newer-than-supported store — the documented skip).

    row_cap (issue #446 accounting law) bounds the RETAINED parseable
    population: a parseable CURRENT row consumes one slot while
    remaining undeletable; retained parseable non-current rows fill the
    rest, deleted oldest first by (last_seen, key) — one-second
    timestamp resolution makes the key tie-breaker load-bearing.
    Non-current legacy rows never survive the TTL pass (stale by
    construction), so the cap order never sees a legacy bucket.
    Malformed rows are NEVER deleted (#128 operator-inspection
    contract), are EXCLUDED from cap arithmetic, and are counted
    unparseable."""
    from schema_meta import (
        SUPPORTED_SCHEMA_VERSION,
        classify_convention_count,
        convention_count_last_seen,
        convention_count_value,
        parse_convention_count,
    )
    try:
        stamp = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.Error:
        return None
    try:
        version = int(stamp[0]) if stamp else None
    except (TypeError, ValueError):
        version = None
    if version is None or version > SUPPORTED_SCHEMA_VERSION:
        return None

    now = time.time() if now_epoch is None else float(now_epoch)
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    current_session = (current_session or "").strip()

    removed = retained = unparseable = 0
    current_parseable = 0
    kept_json: "list[tuple[float, str]]" = []
    rows: "dict[str, object]" = {}
    for prefix in CONVENTION_META_PREFIXES:
        # PRR-006: prefix RANGE predicates (like the trigger count) so the
        # meta PRIMARY KEY index serves the scan — a substr() prefix match
        # here forces a full meta-table SCAN on every classification pass.
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        for row in conn.execute(
                "SELECT key, value FROM meta WHERE key >= ? AND key < ?",
                (prefix, upper)):
            # Dedupe by key: 'convention_count_' is itself a prefix of
            # 'convention_count_sess_', so that family's rows match TWO
            # prefix scans -- without the dict they would be classified
            # (and deleted) twice.
            rows[row[0]] = row[1]
    for key, value in rows.items():
        suffix = None
        for prefix in sorted(CONVENTION_META_PREFIXES, key=len,
                              reverse=True):
            if key.startswith(prefix):
                suffix = key[len(prefix):]
                break
        is_current = bool(current_session) and suffix == current_session
        kind = classify_convention_count(value)
        if is_current:
            retained += 1
            # Implementation-review round 1 finding 1: a MALFORMED
            # current row is excluded from cap arithmetic like every
            # other malformed row (the accounting law) — only a
            # parseable current row consumes one of the row_cap slots.
            if kind != "malformed":
                current_parseable += 1
            else:
                # PRR-009: the docstring law counts EVERY malformed row
                # unparseable — a current malformed row is retained and
                # cap-excluded, and still reported in the census.
                unparseable += 1
            if kind == "legacy" and not dry_run:
                # #128 AC2: upgrade the retained current-session legacy
                # row to canonical JSON, count unchanged. A current row
                # is NEVER a cap-deletion candidate (it consumes a slot
                # and stays), so it never enters kept_json.
                conn.execute(
                    "UPDATE meta SET value = ? WHERE key = ?",
                    (convention_count_value(
                        parse_convention_count(value), now_iso), key))
            continue
        if kind == "legacy":
            # Non-current legacy rows carry no age evidence and no live
            # writer exists for any family's integer shape -> stale.
            removed += 1
            if not dry_run:
                conn.execute("DELETE FROM meta WHERE key = ?", (key,))
            continue
        if kind == "json":
            # classify == "json" guarantees last_seen is an exact
            # canonical timestamp (schema_meta._valid_convention_last_seen,
            # impl-review round 1 finding 3), so the ISO parse is exact and
            # a corrupt heartbeat can never fall through to epoch 0.
            epoch = _parse_iso_to_epoch(convention_count_last_seen(value))
            if epoch < cutoff_epoch:
                removed += 1
                if not dry_run:
                    conn.execute("DELETE FROM meta WHERE key = ?", (key,))
            else:
                retained += 1
                kept_json.append((epoch, key))
            continue
        # malformed: retained, counted, never deleted
        retained += 1
        unparseable += 1
    if row_cap is not None:
        # PRR-008: the cap pass computes (and reports) the doomed set in
        # BOTH arms so a dry run's removed/retained predict the real run;
        # only the DELETEs are guarded by the dry_run flag.
        slots = row_cap - current_parseable
        if slots < 0:
            slots = 0
        if len(kept_json) > slots:
            # Oldest-first (last_seen, key) — kept_json holds ONLY
            # non-current parseable rows (current rows consume slots
            # and never enter the candidate list).
            kept_json.sort()
            doomed = {key for _, key in kept_json[:len(kept_json) - slots]}
            if not dry_run:
                for key in doomed:
                    conn.execute("DELETE FROM meta WHERE key = ?", (key,))
            removed += len(doomed)
            retained -= len(doomed)
    return (removed, retained, unparseable)


def prune_convention_meta(store_path, *, cutoff_epoch: float,
                          current_session: str,
                          dry_run: bool = False,
                          now_epoch: "float | None" = None,
                          row_cap: "int | None" = None
                          ) -> "tuple[int, int, int] | None":
    """Bound the per-session convention-counter meta rows (issue #128;
    issue #446 adds the maintenance-lock serialization and row_cap).

    Deletes/updates ONLY keys under CONVENTION_META_PREFIXES (true-prefix
    predicates — never a LIKE wildcard match). The real-run arm runs the
    core in ONE write transaction; the dry-run arm reads through the
    sidecar-free readonly opener and deletes nothing.

    Maintenance protocol (filed issue #446 AC3): BOTH arms acquire the
    maintenance lock BEFORE opening the store and release it only AFTER
    the handle is closed — on Windows even an IDLE open handle blocks a
    concurrent restore's os.replace of store.sqlite (reproduced:
    PermissionError WinError 5), so the lock must cover the whole
    connection lifetime, and the dry-run handle is no exception. A live
    holder (e.g. restore mid-replacement) makes this SKIP: return None,
    the same shape as every other unopenable-store arm — fail-open, the
    sweep's file phases and exit code are unaffected. cmd_backup needs
    no such serialization: its online SQLite backup is concurrency-safe
    against writers by design (single-flight backup lock only).

    row_cap passes through to the core (None = TTL-only, the sweep-path
    behavior; the hermes-convention inline prune passes the cap).

    Returns ``(removed, retained, unparseable)``, or ``None`` when the
    store is absent, locked, unreadable, not a database, missing its
    meta table, stamped newer than this client supports, or the
    maintenance lock is held (skip: the sweep must never break on, or
    touch, a store it cannot safely open). Mid-transaction sqlite errors
    roll back and re-raise."""
    from storelib.schema import (
        _acquire_maintenance_lock_with_liveness,
        _release_named_lock,
    )
    store_path = Path(store_path)
    if not store_path.is_file():
        return None
    m_token = _acquire_maintenance_lock_with_liveness()
    if m_token is None:
        return None
    try:
        handle = None
        conn = None
        if dry_run:
            # Sidecar-free read-only open (issue #345 law; review round
            # PRR-005: a bare mode=ro open materializes -wal/-shm on a
            # WAL store). A residue/copy failure raises
            # ReadOnlyStoreError (a RuntimeError, NOT sqlite3.Error) —
            # the caller's fail-open handler skips the meta phase
            # exactly like every other unopenable-store arm, so it is
            # in this catch tuple by contract (delta review r1).
            from storelib.readonly import open_readonly
            try:
                handle = open_readonly(store_path)
            except (sqlite3.Error, OSError, RuntimeError):
                return None
            conn = handle.conn
        else:
            uri = store_path.resolve().as_uri() + "?mode=rw"
            try:
                conn = sqlite3.connect(uri, uri=True, timeout=1.0)
            except sqlite3.Error:
                return None
        try:
            if not dry_run:
                # Locked, garbage, or truncated stores fail HERE
                # (OperationalError / DatabaseError) — the documented
                # None-skip arms, not a raise (delta review r1: the
                # BEGIN IMMEDIATE ran outside the skip contract and the
                # docstring lied about locked/unreadable).
                try:
                    conn.execute("BEGIN IMMEDIATE")
                except sqlite3.Error:
                    return None
            result = _prune_convention_meta_conn(
                conn, cutoff_epoch=cutoff_epoch,
                current_session=current_session, now_epoch=now_epoch,
                row_cap=row_cap, dry_run=dry_run)
            if not dry_run:
                conn.commit()
            return result
        except sqlite3.Error:
            if not dry_run:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise
        finally:
            # close() on a ReadOnlyHandle is idempotent and also removes
            # the arm-B staging directory (close-then-remove); a bare
            # conn.close() would leak it (readonly.py contract). The
            # maintenance lock releases only AFTER the close (AC3).
            if handle is not None:
                handle.close()
            elif conn is not None:
                conn.close()
    finally:
        _release_named_lock("maintenance", m_token)


def _sweep_closeout_disposition(ops_dir: Path, disposition_path: Path,
                                cutoff: float, dry_run: bool) -> int:
    """Delegate terminal-request lifecycle to its owning state machine."""

    from closeout_request import sweep_terminal_disposition
    return sweep_terminal_disposition(ops_dir, disposition_path, cutoff, dry_run)


def cmd_sweep(marker_dir: str | None = None,
              max_age_days: float | None = None,
              dry_run: bool = False,
              now_epoch: "float | None" = None) -> int:
    """Remove stale per-session cooldown sentinel files (issue #23).

    Idempotent, fail-open, bounded: sweeps only the (few) directories the
    capture/convention hooks can write markers into (or a single explicit
    --marker-dir), and within each only considers files whose name starts with a
    known sentinel prefix — everything else in those dirs (store, lock files,
    backups, unrelated dot-files) is strictly left alone. A marker older than
    `max_age_days` is garbage: it only ever gates a re-prompt within the session
    named in its filename.

    Ordinary file cleanup is idempotent and does not take a lock. Terminal
    closeout records use the request lock to avoid reviving an interrupted
    release. The meta phase (issue #128) is best-effort and fail-open: it
    opens the store directly (raw mode=rw with a 1s timeout, or the
    sidecar-free readonly opener for --dry-run) and skips — preserving the
    file-sweep result and exit 0 — whenever the store is absent, locked,
    unreadable, not a database, or newer than this client supports. Returns
    a process exit code; never raises on a missing dir or a permission error.
    """
    if max_age_days is None:
        max_age_days = SENTINEL_SWEEP_DAYS_DEFAULT
    # Reject non-finite or negative TTL up front (PRR-001): `float("nan")` and
    # `float("-inf")`/`-1` parse cleanly through `_env_float` and argparse
    # `type=float`, but a NaN cutoff makes `mtime >= cutoff` always False and a
    # negative cutoff lands in the future — either would prune EVERY sentinel,
    # including the live session's freshly-written marker. 0 is a valid
    # aggressive setting (prune everything older than now). Same finite-check
    # pattern used for `confidence` above.
    if not math.isfinite(max_age_days) or max_age_days < 0:
        print(f"[zmem] sweep: --max-age-days must be a finite, non-negative number "
              f"(got {max_age_days!r})", file=sys.stderr)
        return 2
    # Issue #128: one injected clock (now_epoch) supplies BOTH the file
    # cutoff and the meta-prune/upgrade timestamps; None uses the real clock.
    now = time.time() if now_epoch is None else float(now_epoch)
    cutoff = now - max_age_days * 86400
    dirs = [Path(marker_dir)] if marker_dir else _sweep_candidate_dirs()
    removed = 0
    for d in dirs:
        if not d.is_dir():
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue  # fail-open: a locked/unreadable dir must never break session start
        for name in names:
            if not name.startswith(SENTINEL_PREFIXES):
                continue
            p = d / name
            try:
                if not p.is_file():
                    continue
                # Strict <, NOT <=: a marker just written by the live session has
                # mtime >= now > cutoff, so it is always kept. Loosening to <= risks
                # deleting the live session's marker on the boundary second. The
                # guarantee covers a marker that already exists when sweep stats it;
                # there is a microsecond TOCTOU window between this stat() and the
                # unlink() below where a hook could create a fresh marker that is then
                # unlinked — fail-open in practice (the hook re-creates on the next
                # failure), so no lock is taken, but the comment is not an airtight
                # concurrency proof.
                if p.stat().st_mtime >= cutoff:
                    continue
                # #93 A3: close the stat→unlink TOCTOU — a hook appending in
                # the window above would lose that event. Re-stat immediately
                # before the unlink and keep the file when it moved forward.
                if p.stat().st_mtime >= cutoff:
                    continue
            except OSError:
                continue  # best-effort: unreadable/racy entry, skip
            if not dry_run:
                try:
                    p.unlink()
                except OSError:
                    continue
            removed += 1
        # Issue #88 / #85 direction 2 + #90: the per-session query-context
        # sidecars under <data>/ops/ (rings .log, delivery markers
        # .delivered, pre-tool pending fences .pending) are session-scoped —
        # same max-age policy as the sentinels so finished sessions' files
        # cannot accumulate. Same strict-< mtime rule keeps the live
        # session's files (including an undelivered .pending, which only
        # survives as long as its session does). Issue #118: the compaction
        # stash .compact joins the family (a session that dies between
        # PostCompact and SessionStart leaves one behind). Issue #119: the
        # subagent task-text stash .tasktext joins the same family (a
        # delegation whose child never started is reaped on the same
        # max-age policy).
        ops_dir = d / "ops"
        if ops_dir.is_dir():
            try:
                ring_names = os.listdir(ops_dir)
            except OSError:
                ring_names = []
            for rname in ring_names:
                if rname.endswith(".closeout-request-disposition.json"):
                    removed += _sweep_closeout_disposition(
                        ops_dir, ops_dir / rname, cutoff, dry_run
                    )
                    continue
                # Issue #252: per-call ledger segments (<hash>.ledger.seg.<hex>)
                # carry no constant suffix, so they need a containment match
                # alongside the endswith tuple.
                # Issue #284 (T-05): the reservation sidecar family
                # (resv-*.reserve) joins the sweep so an unacked/expired
                # reservation can never linger past the max-age policy.
                # Issue #315 (0.118.0): the feedback lock leaf joins too —
                # transient by lifecycle (released after each write), and a
                # killed writer's orphan is phantom-broken by liveness before
                # this age backstop ever matters.
                if (not rname.endswith((".log", ".delivered", ".pending", ".ledger", ".compact", ".tasktext", ".delivery-ended", ".capture-failure.json", ".signals", ".reserve", ".feedback.lock", ".wrote", ".closeout", ".nudged", ".clipped"))
                        and ".ledger.seg." not in rname
                        and ".ledger.tmp." not in rname
                        and ".reserve.tmp." not in rname
                        # issue #336 AC3: killed-write orphans of the
                        # tasktext stash; the age sweep reaps them like the
                        # ledger tmp shapes (purge also scrubs them).
                        and ".tasktext.tmp." not in rname):
                    continue
                rp = ops_dir / rname
                try:
                    if not rp.is_file() or rp.stat().st_mtime >= cutoff:
                        continue
                    # #93 A3: same re-stat backstop for the ops sidecars.
                    if rp.stat().st_mtime >= cutoff:
                        continue
                except OSError:
                    continue
                if not dry_run:
                    try:
                        rp.unlink()
                    except OSError:
                        continue
                removed += 1
        # Issue #123: incremental history mining writes one compact checkpoint
        # per session/transcript pair. They are session evidence, not durable
        # memory, so apply the same bounded-age policy. Only final `.json`
        # checkpoints are eligible; live `.lock` and `.tmp` files are never
        # touched by this pass.
        checkpoints_dir = d / "history-checkpoints"
        if checkpoints_dir.is_dir():
            try:
                checkpoint_names = os.listdir(checkpoints_dir)
            except OSError:
                checkpoint_names = []
            for cname in checkpoint_names:
                if not cname.endswith(".json"):
                    continue
                cp = checkpoints_dir / cname
                try:
                    if not cp.is_file() or cp.stat().st_mtime >= cutoff:
                        continue
                except OSError:
                    continue
                if not dry_run:
                    try:
                        cp.unlink()
                    except OSError:
                        continue
                removed += 1
    if removed:
        verb = "would prune" if dry_run else "pruned"
        print(f"[zmem] sweep: {verb} {removed} stale session "
              "sentinel(s)/sidecar(s)")
    # Issue #128: bound the per-session convention-counter meta rows on the
    # SAME cutoff. Best-effort and fail-open by contract: an absent, locked,
    # unreadable, non-database, or newer-schema store skips the meta phase
    # entirely and preserves the successful file-sweep result above. The
    # current session rides the AMBIENT ZMEM_SESSION (exported by the
    # session launcher for cadence runs), so the live launcher session's
    # rows always survive. NOTE (review round PRR-003): the hermes ring
    # writer keys its rows by the hermes payload session_id — a different
    # id space that never matches ZMEM_SESSION — so hermes-family rows are
    # bounded purely by the last_seen TTL (fresh JSON rows survive; stale
    # ones are pruned), and a pre-0.144 legacy hermes row is removed at its
    # first post-upgrade sweep rather than upgraded.
    global last_meta_prune
    last_meta_prune = None
    try:
        _counts = prune_convention_meta(
            STORE_PATH, cutoff_epoch=cutoff,
            current_session=os.environ.get("ZMEM_SESSION", ""),
            dry_run=dry_run, now_epoch=now)
    except Exception:
        _counts = None
    last_meta_prune = _counts
    if _counts is not None:
        verb = "would prune —" if dry_run else "pruned;"
        print(f"[zmem] sweep: {verb} meta convention rows "
              f"removed={_counts[0]} retained={_counts[1]} "
              f"unparseable={_counts[2]}", file=sys.stderr)
    return 0

def _integrity_check_readonly(path: Path) -> str:
    """PRAGMA integrity_check on `path` opened STRICTLY read-only (uri mode=ro),
    so a pre-flight check can never mutate the user's snapshot. Raises
    sqlite3.Error / OSError on failure.

    Our own snapshots are rollback-journal files, so a reader creates no
    sidecars. A hand-supplied WAL-mode snapshot is different: opening it (even
    read-only) makes SQLite materialize `-shm`/`-wal`, and a read-only
    connection cannot checkpoint them away on close. Remove exactly the
    sidecars that did NOT exist before we looked — never one that was already
    there, since that one may hold real committed frames.
    """
    # Issue #345 AC1 (unconditional): the old bare ``?mode=ro`` open
    # materialized ``-wal``/``-shm`` beside the store and relied on the
    # remove-what-we-created sweep. Route through the sidecar-free helper:
    # a quiesced store takes the immutable arm, a residue store a private
    # snapshot copy — the store directory is never touched. The handle
    # proxies the connection, so the integrity_check call is unchanged.
    try:
        from .readonly import open_readonly  # noqa: PLC0415
    except ImportError:  # standalone probe loads (storelib dir on path)
        from readonly import open_readonly  # noqa: PLC0415

    handle = open_readonly(path)
    try:
        return handle.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        handle.close()

def cmd_restore(*, from_path: str, force: bool = False, out_dir: str | None = None) -> int:
    """Restore the store from a snapshot, under the maintenance locks.

    Two guards wrap the real work in `_restore_locked`:

    LOCAL-FS GUARD — the destination is a live WAL-mode sqlite file; a UNC path,
    a network-mapped drive, or a OneDrive-synced dir risks exactly the
    corruption `connect()` already refuses to court. `restore` writes the very
    same file, so it applies the very same guard.

    SINGLE-FLIGHT — `restore` overwrites store.sqlite wholesale while the two
    automated background writers the SessionStart hook fires (`backup --if-due`
    and `consolidate`) may be mid-run against it. Both are already
    single-flighted on their own lockfiles, so restore takes BOTH, in a fixed
    order, for its whole duration. Losing either means an automated job is
    running right now: restore refuses (exit 2) WITHOUT touching the
    destination, rather than proceeding. Unlike `backup`, whose lock loss is a
    benign "someone else already did it" skip worth exit 0, a silently skipped
    restore would tell a human "done" while their data is untouched.

    MAINTENANCE / WRITER PROTOCOL — restore now acquires a maintenance lock
    first. New store commands wait briefly and then fail clearly while that lock
    is held, and any writer already in flight must carry a live lease file.
    Restore checks those leases before it touches the destination; if any are
    still live, it refuses and leaves the destination untouched.
    """
    dest = STORE_PATH
    try:
        _read_schema_version(dest)
        _read_schema_version(Path(from_path).expanduser())
    except RuntimeError as e:
        print(f"[zmem] restore FAILED: {e}", file=sys.stderr)
        return 2
    if _host is not None:
        try:
            _host.assert_local_fs(dest.parent)
        except ValueError as e:
            print(f"[zmem] restore FAILED: {e}", file=sys.stderr)
            return 1

    m_token = _acquire_maintenance_lock_with_liveness()
    if m_token is None:
        print("[zmem] restore REFUSED: another maintenance operation is currently "
              "running - destination untouched; re-run when it finishes",
              file=sys.stderr)
        return 2
    with contextlib.ExitStack() as locks:
        locks.callback(_release_named_lock, "maintenance", m_token)
        # Admitted CLI openers may still need schema to finish. Drain
        # their connection leases before taking schema.
        if _restore_has_active_writers():
            return 2
        if not _wait_for_open_connections():
            print("[zmem] restore REFUSED: a store connection is active - "
                  "destination untouched; re-run when it finishes", file=sys.stderr)
            return 2
        s_token = _acquire_schema_lock_with_liveness(
            wait_seconds=SCHEMA_LOCK_WAIT_SECONDS,
            poll_seconds=SCHEMA_LOCK_POLL_SECONDS,
        )
        if s_token is None:
            print("[zmem] restore REFUSED: store initialization or migration is "
                  "currently running - destination untouched; re-run when it finishes",
                  file=sys.stderr)
            return 2
        locks.callback(_release_named_lock, "schema", s_token)

        b_token = _acquire_lock("backup", BACKUP_LOCK_STALE_SECONDS)
        if b_token is None:
            print("[zmem] restore REFUSED: a backup is currently running - "
                  "destination untouched; re-run when it finishes", file=sys.stderr)
            return 2
        locks.callback(_release_lock, "backup", b_token)
        c_token = _acquire_lock("consolidate", CONSOLIDATE_LOCK_STALE_SECONDS)
        if c_token is None:
            print("[zmem] restore REFUSED: a consolidation is currently running - "
                  "destination untouched; re-run when it finishes", file=sys.stderr)
            return 2
        locks.callback(_release_lock, "consolidate", c_token)
        if _restore_has_active_writers():
            return 2
        return _restore_locked(from_path=from_path, force=force, out_dir=out_dir)


def _restore_has_active_writers() -> bool:
    live_writers = _cleanup_stale_writer_leases()
    if not live_writers:
        return False
    print("[zmem] restore REFUSED: a normal writer is currently active - "
          "destination untouched; re-run when it finishes", file=sys.stderr)
    for lease in live_writers[:5]:
        print(f"[zmem]   active writer lease: {lease.name}", file=sys.stderr)
    return True

def _restore_locked(*, from_path: str, force: bool = False, out_dir: str | None = None) -> int:
    """The restore body. Called only by cmd_restore(), which holds the `backup`
    and `consolidate` locks for the whole of it. Returns a process exit code.

    Deliberately NOT routed through main()'s connect()/init_db()/migrate()
    path (see main()'s dispatch, which branches on `restore` before those
    calls, exactly as `failures` does): on Windows an open sqlite3 connection
    holds a file handle on the destination, and overwriting a file another
    connection in this same process has open is precisely the thing to avoid.
    Every connection this function opens is closed before the next step.

    Order is load-bearing: verify the snapshot -> take the pre-restore safety
    copy of the CURRENT store (which must still have its `-wal` frames intact,
    so this happens BEFORE any sidecar removal) -> clear stale sidecars ->
    copy -> checkpoint + re-verify.
    """
    snap = Path(from_path).expanduser()
    dest = STORE_PATH

    if not snap.is_file():
        print(f"[zmem] restore FAILED: snapshot not found: {snap}", file=sys.stderr)
        return 1

    # --- 1. Verify the snapshot BEFORE touching the destination at all. ---
    try:
        snap_integrity = _integrity_check_readonly(snap)
    except Exception as e:
        print(f"[zmem] restore FAILED: cannot read snapshot {snap} read-only: {e}",
              file=sys.stderr)
        print("[zmem] restore: (a snapshot with a hot -wal sidecar must be "
              "checkpointed before it can be restored)", file=sys.stderr)
        return 1
    if snap_integrity != "ok":
        print(f"[zmem] restore FAILED: snapshot integrity_check={snap_integrity} "
              f"- destination untouched", file=sys.stderr)
        return 1
    print(f"[zmem] restore: source snapshot {snap}")
    print(f"[zmem] restore: snapshot integrity_check={snap_integrity}")

    dest_exists = dest.exists()
    if dest_exists and not force:
        print(f"[zmem] restore FAILED: destination store already exists: {dest}\n"
              f"       pass --force to overwrite it (a pre-restore backup of the "
              f"current store is taken automatically).", file=sys.stderr)
        return 1

    # --- 2. Pre-restore safety copy of the CURRENT store, before any sidecar
    # removal so its WAL frames are still part of the online-backup snapshot. ---
    prerestore_path = None
    if dest_exists and dest.stat().st_size > 0:
        try:
            backup_dir = _ensure_backup_dir(out_dir)
            # Prefix is outside SNAPSHOT_GLOB on purpose — automatic rotation
            # must never prune the copy this restore's rollback depends on.
            pre_dest = _new_snapshot_path(backup_dir, PRERESTORE_PREFIX)
            pre_info = create_snapshot(dest, pre_dest)
            prerestore_path = pre_info["path"]
            print(f"[zmem] restore: pre-restore backup {prerestore_path} "
                  f"(integrity_check={pre_info['integrity_check']}, "
                  f"total={pre_info['snapshot_total']} live={pre_info['snapshot_live']})")
        except Exception as e:
            print(f"[zmem] restore ABORTED: pre-restore backup of the current store "
                  f"failed ({e}) — refusing to overwrite the only copy of it.",
                  file=sys.stderr)
            return 1
    elif dest_exists:
        print("[zmem] restore: pre-restore backup skipped - destination store is "
              "an empty file (nothing to preserve)")
    else:
        print("[zmem] restore: pre-restore backup skipped - destination store "
              "does not exist yet")

    # --- 3. Clear stale sidecars, then copy. Old `-wal` frames (and any hot
    # `-journal`) belong to the PREVIOUS store; leaving them next to a restored
    # main file would let SQLite replay them onto it. ---
    dest.parent.mkdir(parents=True, exist_ok=True)
    for suffix in SIDECAR_SUFFIXES:
        sib = Path(str(dest) + suffix)
        try:
            if sib.exists():
                sib.unlink()
                print(f"[zmem] restore: removed stale {sib.name}")
        except OSError as e:
            print(f"[zmem] restore FAILED: could not remove stale {sib.name}: {e}",
                  file=sys.stderr)
            # Sidecar removal is partial at this point, so the destination may
            # already be inconsistent — the user needs the rollback path, same
            # as every other post-pre-restore-backup failure branch below.
            if prerestore_path:
                print(f"[zmem] restore: roll back with "
                      f"{command_prefix()} restore --from {shlex.quote(str(prerestore_path))} --force", file=sys.stderr)
            return 1

    try:
        # Issue #474 (R2-1): stage the snapshot, rotate the store INCARNATION
        # on the staged copy, then atomically install it. The destination
        # never exists on disk carrying the snapshot's stale incarnation, so
        # reuse identities cached against the previous store incarnation can
        # never alias the restored store; a crash before the install leaves
        # the old destination (and its cached identities) intact.
        fd_stage, stage_str = tempfile.mkstemp(
            prefix=dest.name + ".restore-stage-", dir=str(dest.parent))
        os.close(fd_stage)
        staged_restore = Path(stage_str)
        shutil.copy2(snap, staged_restore)
        from storelib.generation import rotate_incarnation_on_staging
        rotate_incarnation_on_staging(staged_restore)
        os.replace(staged_restore, dest)
        # A hand-supplied snapshot may carry its own sidecars; ours never do.
        for suffix in ("-wal", "-shm"):
            src_sib = Path(str(snap) + suffix)
            if src_sib.exists():
                shutil.copy2(src_sib, Path(str(dest) + suffix))
                print(f"[zmem] restore: copied snapshot {src_sib.name}")
    except OSError as e:
        print(f"[zmem] restore FAILED: copy failed: {e}", file=sys.stderr)
        # The copy may have been partial, so the destination store is not
        # trustworthy — point at the safety copy taken in step 2.
        if prerestore_path:
            print(f"[zmem] restore: roll back with "
                  f"{command_prefix()} restore --from {shlex.quote(str(prerestore_path))} --force", file=sys.stderr)
        return 1

    # --- 4. Post-copy verification on the restored destination. ---
    try:
        conn = sqlite3.connect(str(dest))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            post_integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            total, live = _row_counts(conn)
        finally:
            conn.close()
    except Exception as e:
        print(f"[zmem] restore FAILED: restored store could not be verified: {e}",
              file=sys.stderr)
        if prerestore_path:
            print(f"[zmem] restore: roll back with "
                  f"{command_prefix()} restore --from {shlex.quote(str(prerestore_path))} --force", file=sys.stderr)
        return 1

    if _host is not None:
        _host.set_owner_only_perms(dest)

    # Final-critic finding 3: refuse a failed post-copy integrity check
    # BEFORE any migration work — never write migrations into a file
    # already known to be bad, and keep the real cause (the integrity
    # verdict) ahead of any migrate failure text.
    if post_integrity != "ok":
        print(f"[zmem] restore: destination {dest}")
        print(f"[zmem] restore: post-restore integrity_check={post_integrity}")
        print(f"[zmem] restore FAILED: post-restore integrity_check={post_integrity}",
              file=sys.stderr)
        if prerestore_path:
            print(f"[zmem] restore: roll back with "
                  f"{command_prefix()} restore --from {shlex.quote(str(prerestore_path))} --force", file=sys.stderr)
        return 1

    # --- 5. Reach the current client's migrated shape (issue #493 AC1).
    # The deliberate Windows file-handle bypass above means the restore
    # path never runs main()'s connect()/init_db()/migrate(); without this
    # step a snapshot whose schema predates the current client leaves the
    # destination at the OLD shape until some LATER open migrates it. Every
    # prior connection is closed, so this fresh open cannot hold a handle
    # against the overwrite. The full production open sequence runs
    # (init_db THEN migrate — init_db owns baseline indexes migrate never
    # creates); _prepare_store is NOT used because cmd_restore already
    # holds the schema/maintenance locks for this whole body. A snapshot
    # NEWER than this client never reaches here (the pre-copy schema
    # preflight refused it above with the destination untouched).
    # Review-finding 1: this MUST be the LAST database action on the
    # destination — the version is read INSIDE the migration connection
    # and that read-write close checkpoints the WAL, so no read-only
    # follow-up probe can leave orphan -wal/-shm sidecars at a freshly
    # restored store (the stale-sidecar contracts in tests/test_backup.py
    # pin exactly that). ---
    try:
        from storelib import schema as _schema
        from schema_meta import SCHEMA_VERSION_KEY
        mconn = _schema.connect()
        try:
            _schema.init_db(mconn)
            _schema.migrate(mconn)
            migrated_ver = mconn.execute(
                "SELECT value FROM meta WHERE key=?",
                (SCHEMA_VERSION_KEY,)).fetchone()
            migrated_ver = migrated_ver[0] if migrated_ver else "?"
            _schema._commit(mconn)
        finally:
            mconn.close()
    except Exception as e:
        print(f"[zmem] restore FAILED: post-restore open/migrate failed: {e}",
              file=sys.stderr)
        if prerestore_path:
            print(f"[zmem] restore: roll back with "
                  f"{command_prefix()} restore --from {shlex.quote(str(prerestore_path))} --force", file=sys.stderr)
        return 1

    print(f"[zmem] restore: destination {dest}")
    print(f"[zmem] restore: post-restore integrity_check={post_integrity}")
    print(f"[zmem] restore: restored rows total={total} live={live}")
    print(f"[zmem] restore: migrated shape schema_version={migrated_ver}")
    print("[zmem] restore: OK")
    return 0
