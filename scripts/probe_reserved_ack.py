#!/usr/bin/env python3
"""Opt-in #557 public-CLI probe for reserved ACK counter reconciliation.

It uses a disposable store, the public ``store.py prefetch --reserve`` and
``prefetch-ack`` CLI, read-only SQLite counter snapshots, and a deterministic
lexical corpus.

Exit codes: 0 = invariant passes; 1 = confirmed first-reserved-ACK gap (RED);
2 = setup, CLI, fixture, or control failure (not a regression verdict).
Run under the host's bounded process runner; it starts no server or native app.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Sequence


REPO_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_NAMESPACE_PREFIX = "project:z557-probe-"
QUERY = "stash pop recovery cache"
ELIGIBLE_CONTENT = (
    "stash pop recovery cache procedure alpha",
    "stash pop recovery cache procedure beta",
)
UNRELATED_CONTENT = "astronomy telescope nebula observation"
OUTPUT_LIMIT = 64 * 1024

_RUNTIME_ENV = ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC",
                "TEMP", "TMP")
READONLY_SNAPSHOT_CODE = """
import json, sqlite3, sys
from pathlib import Path
uri = Path(sys.argv[1]).resolve().as_uri() + '?mode=ro'
with sqlite3.connect(uri, uri=True, timeout=5) as db:
    print(json.dumps({str(row_id): int(value or 0) for row_id, value in
                      db.execute('SELECT id, surfaced_count FROM memory')}))
"""


class SetupFailure(RuntimeError):
    """A failure that prevents interpreting the repro as RED or GREEN."""


def _bounded_child(argv: Sequence[str], env: dict[str, str], cwd: Path) -> tuple[int, str, str]:
    """Run one public CLI leg with bounded pipe retention and a finite timeout."""
    proc = subprocess.Popen(
        list(argv), cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
    )
    retained = {"stdout": bytearray(), "stderr": bytearray()}
    overflow = threading.Event()

    def drain(name: str, pipe) -> None:
        while True:
            block = pipe.read(4096)
            if not block:
                return
            target = retained[name]
            room = OUTPUT_LIMIT - len(target)
            if room > 0:
                target.extend(block[:room])
            if len(block) > room:
                overflow.set()
                try:
                    proc.kill()
                except OSError:
                    pass

    assert proc.stdout is not None and proc.stderr is not None
    readers = [threading.Thread(target=drain, args=("stdout", proc.stdout), daemon=True),
               threading.Thread(target=drain, args=("stderr", proc.stderr), daemon=True)]
    for reader in readers:
        reader.start()
    try:
        returncode = proc.wait(timeout=30)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.wait(timeout=5)
        raise SetupFailure("store CLI exceeded 30 second timeout") from exc
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for reader in readers:
            reader.join(timeout=5)
    if any(reader.is_alive() for reader in readers):
        raise SetupFailure("store CLI output reader did not terminate")
    if overflow.is_set():
        raise SetupFailure("store CLI output exceeded 64 KiB per stream")
    return (returncode,
            bytes(retained["stdout"]).decode("utf-8", "replace"),
            bytes(retained["stderr"]).decode("utf-8", "replace"))


class StoreCLI:
    def __init__(self, repo: Path, scratch: Path):
        self.repo = repo.resolve()
        self.store_py = self.repo / "skills" / "memory" / "scripts" / "store.py"
        if not self.store_py.is_file():
            raise SetupFailure("script checkout does not contain skills/memory/scripts/store.py")
        home = scratch / "isolated-home"
        cache = scratch / "isolated-cache"
        isolated_tmp = scratch / "isolated-tmp"
        home.mkdir()
        cache.mkdir()
        isolated_tmp.mkdir()
        self.env = {key: os.environ[key] for key in _RUNTIME_ENV if key in os.environ}
        self.env.update({
            "HOME": str(home),
            "USERPROFILE": str(home),
            "APPDATA": str(home / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(home / "AppData" / "Local"),
            "XDG_CACHE_HOME": str(cache),
            "TEMP": str(isolated_tmp),
            "TMP": str(isolated_tmp),
            "HF_HOME": str(cache / "huggingface"),
            "TORCH_HOME": str(cache / "torch"),
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "ZMEM_HOME": str(self.repo),
            "ZMEM_STORE": str(scratch / "store.sqlite"),
            "ZMEM_DATA": str(scratch),
            "ZMEM_MODELS_DIR": str(scratch / "no-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "ZMEM_CAPTURE_MODE": "manual",
            "ZMEM_AUTO_REKEY": "0",
            "ZMEM_REMOTE_URL": "",
            "ZMEM_MCP_TOKEN": "",
            "ZMEM_MCP_TOKEN_FILE": "",
            "ZMEM_MCP_TOKENS_FILE": "",
            "ZMEM_QUERY_CONTEXT": "0",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            # The public CLI and the read-only snapshot helper run from this
            # checkout; keep their imports from creating checkout __pycache__.
            "PYTHONDONTWRITEBYTECODE": "1",
        })

    def run(self, *args: str) -> tuple[int, str, str]:
        return _bounded_child([sys.executable, str(self.store_py), *args],
                              self.env, self.repo)

    def json(self, *args: str) -> dict:
        rc, stdout, stderr = self.run(*args)
        if rc != 0:
            raise SetupFailure(f"store CLI {args[0]} exited {rc}: {stderr.strip()[:600]}")
        try:
            value = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise SetupFailure(f"store CLI {args[0]} did not emit JSON") from exc
        if not isinstance(value, dict):
            raise SetupFailure(f"store CLI {args[0]} returned a non-object")
        return value


def counter_snapshot(path: Path) -> dict[str, int]:
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            return {str(row_id): int(value or 0) for row_id, value in
                    db.execute("SELECT id, surfaced_count FROM memory")}
    except sqlite3.Error as exc:
        raise SetupFailure(f"read-only counter snapshot failed: {type(exc).__name__}") from exc


def fresh_process_snapshot(cli: StoreCLI, path: Path) -> dict[str, int]:
    rc, stdout, _stderr = _bounded_child(
        [sys.executable, "-c", READONLY_SNAPSHOT_CODE, str(path)], cli.env, cli.repo)
    if rc != 0:
        raise SetupFailure("fresh-process read-only counter snapshot failed")
    try:
        value = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise SetupFailure("fresh-process snapshot did not return JSON") from exc
    if (not isinstance(value, dict)
            or any(not isinstance(key, str) or type(count) is not int
                   for key, count in value.items())):
        raise SetupFailure("fresh-process snapshot returned an invalid counter map")
    return value


def selected_ids(envelope: dict) -> list[str]:
    rows = envelope.get("results")
    if not isinstance(rows, list) or not rows:
        raise SetupFailure("reserved prefetch returned no result rows")
    ids = [row.get("id") or row.get("memory_id")
           for row in rows if isinstance(row, dict)]
    if (len(ids) != len(rows) or any(not isinstance(item, str) or not item for item in ids)
            or len(ids) != len(set(ids))):
        raise SetupFailure("reserved prefetch returned malformed or duplicate IDs")
    return ids


def reservation_id(envelope: dict) -> str:
    value = envelope.get("reservation") or envelope.get("reservation_id")
    if not isinstance(value, str) or not value:
        raise SetupFailure("reserved prefetch omitted reservation handle")
    return value


def assert_zero_delta(before: dict[str, int], after: dict[str, int], stage: str) -> None:
    if before.keys() != after.keys():
        raise SetupFailure(f"{stage}: scratch row set changed")
    deltas = {key: after[key] - before[key] for key in before}
    if any(deltas.values()):
        raise SetupFailure(f"{stage}: expected zero counter delta")


def run_repro(repo: Path) -> dict:
    run_id = uuid.uuid4().hex
    namespace = EXPECTED_NAMESPACE_PREFIX + run_id[:12]
    with tempfile.TemporaryDirectory(prefix="z557-reserved-ack-") as raw_scratch:
        scratch = Path(raw_scratch).resolve()
        store = scratch / "store.sqlite"
        cli = StoreCLI(repo, scratch)
        rc, _stdout, stderr = cli.run("init")
        if rc != 0:
            raise SetupFailure(f"store CLI init exited {rc}: {stderr.strip()[:400]}")

        seed_ids = []
        for index, content in enumerate((*ELIGIBLE_CONTENT, UNRELATED_CONTENT)):
            row = cli.json("add", "--namespace", namespace, "--type", "fact",
                           "--content", content, "--signal", "user",
                           "--confidence", "0.9", "--tags", "scratch,z557",
                           "--source-ref", f"synthetic://z557-repro/{run_id}/{index}",
                           "--capture-mode", "manual", "--no-dedup", "--json")
            if row.get("result") != "stored" or not isinstance(row.get("id"), str):
                raise SetupFailure("public CLI did not store synthetic fixture row")
            seed_ids.append(row["id"])
        if len(seed_ids) != 3 or len(seed_ids) != len(set(seed_ids)):
            raise SetupFailure("synthetic fixture IDs are not unique")
        eligible = set(seed_ids[:2])
        unrelated = seed_ids[2]

        before = counter_snapshot(store)
        if set(before) != set(seed_ids):
            raise SetupFailure("initial scratch store does not contain exactly the fixture")

        # Non-reserved positive control with one eligible ID excluded. This
        # proves normal selection credits the emitted row once, while the
        # excluded row and unrelated row remain unchanged.
        session = "z557-reserved-ack-" + run_id
        excluded_id = seed_ids[1]
        normal = cli.json("prefetch", "--query", QUERY, "--namespace", namespace,
                          "--session-id", session + "-normal", "--moment", "user_prompt",
                          "--for-injection", "--no-bump", "--exclude", excluded_id,
                          "--json")
        normal_ids = selected_ids(normal)
        if normal_ids != [seed_ids[0]]:
            raise SetupFailure("non-reserved positive control did not select only the non-excluded canary")
        after_normal = counter_snapshot(store)
        normal_delta = {key: after_normal[key] - before[key] for key in before}
        normal_expected = {key: (1 if key == seed_ids[0] else 0) for key in before}
        if normal_delta != normal_expected:
            raise SetupFailure("non-reserved/excluded positive control counters did not match")

        reserved_baseline = after_normal
        reserve = cli.json("prefetch", "--query", QUERY, "--namespace", namespace,
                           "--session-id", session, "--moment", "user_prompt",
                           "--for-injection", "--no-bump", "--reserve", "--json")
        got = selected_ids(reserve)
        if set(got) != eligible or len(got) != 2 or unrelated in got:
            raise SetupFailure("positive selection did not return exactly the two lexical rows")
        rid = reservation_id(reserve)
        after_reserve = counter_snapshot(store)
        assert_zero_delta(reserved_baseline, after_reserve, "reservation")

        first_ack = cli.json("prefetch-ack", "--reservation", rid)
        committed_ids = first_ack.get("committed", [])
        if (first_ack.get("duplicate") is not False or first_ack.get("expired") is not False
                or not isinstance(committed_ids, list)
                or len(committed_ids) != len(set(committed_ids))
                or set(committed_ids) != eligible):
            raise SetupFailure("first public CLI ACK did not commit precisely the reserved IDs")
        after_first_ack = counter_snapshot(store)

        duplicate = cli.json("prefetch-ack", "--reservation", rid)
        if (duplicate.get("duplicate") is not True or duplicate.get("expired") is not False
                or duplicate.get("committed") != []):
            raise SetupFailure("duplicate ACK did not report an idempotent no-op")
        after_duplicate = counter_snapshot(store)
        assert_zero_delta(after_first_ack, after_duplicate, "duplicate ACK")

        # Independent session creates a live unacknowledged reservation over
        # the same canary IDs; no ACK is issued for this control.
        unacked = cli.json("prefetch", "--query", QUERY, "--namespace", namespace,
                           "--session-id", session + "-unacked", "--moment", "user_prompt",
                           "--for-injection", "--no-bump", "--reserve", "--json")
        if set(selected_ids(unacked)) != eligible:
            raise SetupFailure("unacknowledged control did not select the same eligible IDs")
        reservation_id(unacked)
        after_unacked = counter_snapshot(store)
        assert_zero_delta(after_duplicate, after_unacked, "unacknowledged reservation")

        # Explicit reopen is part of the frozen acceptance contract.
        reopened = fresh_process_snapshot(cli, store)
        if reopened.keys() != before.keys():
            raise SetupFailure("reopened row set differs from seed")
        deltas = {key: reopened[key] - reserved_baseline[key] for key in before}
        expected = {key: (1 if key in eligible else 0) for key in before}
        if deltas != expected:
            first_ack_delta = {key: after_first_ack[key] - after_reserve[key]
                               for key in before}
            # Frozen RED requires the exact observed regression: ACK confirms
            # every selected row, yet every selected counter stays unchanged.
            # Partial/wrong-ID/over-credit behavior is a control failure (2).
            if (set(first_ack.get("committed", [])) == eligible
                    and first_ack_delta == {key: 0 for key in before}
                    and deltas == {key: 0 for key in before}):
                evidence = {
                    "status": "RED_RESERVED_ACK_COUNTER_GAP",
                    "namespace": namespace,
                    "selected_ids": sorted(got),
                    "excluded_id": excluded_id,
                    "unrelated_id": unrelated,
                    "first_ack_committed_ids": sorted(first_ack.get("committed", [])),
                    "first_ack_deltas": first_ack_delta,
                    "expected_first_ack_deltas": expected,
                    "non_reserved_control_deltas": normal_delta,
                    "duplicate_ack_deltas": {key: 0 for key in before},
                    "unacknowledged_control_deltas": {key: 0 for key in before},
                    "reopened_deltas": deltas,
                    "store_path": "temporary scratch store (removed at exit)",
                }
                return evidence
            raise SetupFailure("counter behavior differs from exact pass or frozen RED signature")

        evidence = {
            "status": "PASS",
            "selected_ids": sorted(got),
            "excluded_id": excluded_id,
            "unrelated_id": unrelated,
            "first_ack_committed_ids": sorted(first_ack.get("committed", [])),
            "first_ack_deltas": deltas,
            "expected_first_ack_deltas": expected,
            "non_reserved_control_deltas": normal_delta,
            "duplicate_ack_deltas": {key: 0 for key in before},
            "unacknowledged_control_deltas": {key: 0 for key in before},
            "reopened_deltas": deltas,
            "store_path": "temporary scratch store (removed at exit)",
        }
        return evidence


def main() -> int:
    try:
        result = run_repro(REPO_ROOT)
        serialized = json.dumps(result, sort_keys=True, separators=(",", ":"))
        if len(serialized.encode("utf-8")) > 128 * 1024:
            raise SetupFailure("result exceeds 128 KiB stdout cap")
        print(serialized)
        if result.get("status") == "RED_RESERVED_ACK_COUNTER_GAP":
            print("RED: reserved ACK committed IDs but failed per-ID surfaced_count reconciliation",
                  file=sys.stderr)
            return 1
        print("PASS: reserved ACK reconciliation and controls passed", file=sys.stderr)
        return 0
    except Exception as exc:
        print(json.dumps({"status": "SETUP_ERROR", "error_type": type(exc).__name__},
                         sort_keys=True, separators=(",", ":")))
        print(f"SETUP ERROR: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
