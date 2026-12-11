#!/usr/bin/env python3
"""Opt-in #557 passive CLI dispatch diagnostic.

Compares fresh store.py prefetch subprocesses with repeated calls to the same
storelib CLI dispatcher in one warm Python process. This is a narrow local
experiment, not an end-to-end latency benchmark: it excludes auth, transport,
native writers, and acceptance counters. All data and writes live in a temporary
directory; the caller's store and configuration are never used.
"""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid


REPO = Path(__file__).resolve().parent.parent
STORE_SCRIPT = REPO / "skills" / "memory" / "scripts" / "store.py"
SCRIPTS = STORE_SCRIPT.parent
QUERY = "stash pop"
NAMESPACE = "project:parity"
CORPUS = (
    ("scratch", "stash pop recovery note one"),
    ("scratch", "stash pop recovery note two"),
)
OUTPUT_CAP = 262144
CHILD_TIMEOUT_SECONDS = 15


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, int((len(ordered) - 1) * fraction + 0.5)))]


def env_for(store_path: Path) -> dict[str, str]:
    # Keep only OS/runtime variables needed to start Python; discard inherited
    # ZMEM and cache settings so the probe cannot read or write user data.
    scratch_root = store_path.parent.parent
    env = {key: os.environ[key] for key in
           ("PATH", "SYSTEMROOT", "WINDIR")
           if key in os.environ}
    env["TEMP"] = str(scratch_root)
    env["TMP"] = str(scratch_root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update({
        "ZMEM_STORE": str(store_path),
        "ZMEM_DATA": str(store_path.parent),
        "ZMEM_AUTO_REKEY": "0",
        "ZMEM_QUERY_CONTEXT": "0",
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_MODELS_DIR": str(store_path.parent / "missing-models"),
        "ZMEM_FENCE_TOKEN": "prefetchpin",
        "ZMEM_TEST_NOW": "2026-06-01T00:00:00Z",
        "PYTHONIOENCODING": "utf-8",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    })
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CACHE_HOME"):
        env[key] = str(store_path.parent)
    return env


def bounded_output(argv: list[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    payloads = [b"", b""]
    overflow = threading.Event()
    with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        def pump(index, source):
            value = source.read(OUTPUT_CAP + 1)
            payloads[index] = value[:OUTPUT_CAP]
            if len(value) > OUTPUT_CAP:
                overflow.set()
                try:
                    proc.kill()
                except OSError:
                    pass  # The child may have exited between the read and kill.

        readers = [threading.Thread(target=pump, args=(i, pipe), daemon=True)
                   for i, pipe in enumerate((proc.stdout, proc.stderr))]
        for worker in readers:
            worker.start()
        try:
            proc.wait(timeout=CHILD_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as error:
            proc.kill()
            proc.wait(timeout=3)
            raise RuntimeError("child exceeded the 15-second invocation deadline") from error
        for worker in readers:
            worker.join(timeout=3)
        if overflow.is_set():
            raise RuntimeError("child output exceeded the 256 KiB cap")
        if proc.returncode or any(worker.is_alive() for worker in readers):
            detail = payloads[1][-1200:].decode("utf-8", "replace")
            raise RuntimeError(f"child failed ({proc.returncode}): {detail}")
    return payloads[0].decode("utf-8", "strict")


def cli_call(args: list[str], env: dict[str, str]) -> dict:
    output = bounded_output([sys.executable, str(STORE_SCRIPT), *args], SCRIPTS, env)
    return json.loads(output)


def call_args(session_id: str) -> list[str]:
    return ["prefetch", "--query", QUERY, "--namespace", NAMESPACE,
            "--session-id", session_id, "--moment", "user_prompt",
            "--for-injection", "--no-bump", "--json"]


def seed(store_path: Path) -> list[str]:
    env = env_for(store_path)
    bounded_output([sys.executable, str(STORE_SCRIPT), "init"], SCRIPTS, env)
    ids = []
    for tag, content in CORPUS:
        result = cli_call(["add", "--namespace", NAMESPACE, "--type", "fact",
                           "--content", content, "--tags", tag, "--signal", "user",
                           "--confidence", "0.9", "--capture-mode", "manual",
                           "--no-dedup", "--json"], env)
        memory_id = result.get("id") or result.get("memory_id")
        if result.get("result") != "stored" or not isinstance(memory_id, str) or not memory_id:
            raise RuntimeError("seed add did not report storage with a positive memory ID")
        if memory_id in ids:
            raise RuntimeError("seed add returned a duplicate memory ID")
        ids.append(memory_id)
    if len(ids) != len(CORPUS):
        raise RuntimeError("seed corpus did not produce the expected number of unique IDs")
    return ids


def clone_store(source_path: Path, target_path: Path) -> None:
    target_path.parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(source_path)) as source:
        with contextlib.closing(sqlite3.connect(target_path)) as target:
            source.backup(target)


def refresh_cached_storelib(expected_path: Path | None = None) -> Path:
    module = sys.modules.get("storelib")
    if module is None:
        raise RuntimeError("cached storelib module is not loaded")
    module._refresh_env_state()
    actual = Path(module.STORE_PATH).resolve()
    if expected_path is not None and actual != expected_path.resolve():
        raise RuntimeError(f"cached storelib path {actual} does not match expected clone {expected_path}")
    return actual


def surfaced_counts(store_path: Path, expected_ids: list[str]) -> dict[str, int]:
    uri = store_path.resolve().as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=3)) as conn:
        rows = conn.execute(
            f"SELECT id, surfaced_count FROM memory WHERE id IN ({','.join('?' for _ in expected_ids)})",
            expected_ids,
        ).fetchall()
    counts = {str(memory_id): int(count) for memory_id, count in rows}
    if set(counts) != set(expected_ids):
        raise RuntimeError(f"state witness could not find exact expected IDs in {store_path}")
    return counts


def verify_dispatch_witness(before: dict[str, int], after: dict[str, int],
                            expected_ids: list[str], path: Path) -> None:
    expected = {memory_id: before[memory_id] + 1 for memory_id in expected_ids}
    if after != expected:
        raise RuntimeError(f"dispatch state witness failed for {path}: before={before}, after={after}, expected={expected}")


def load_main():
    sys.path.insert(0, str(SCRIPTS))
    module = importlib.import_module("store")
    if Path(module.__file__).resolve() != STORE_SCRIPT.resolve():
        raise RuntimeError("loaded store shim does not match this checkout")
    return module.main


def in_process_call(main, args: list[str], env: dict[str, str]) -> dict:
    before = os.environ.copy()
    old_argv = sys.argv
    out, err = io.StringIO(), io.StringIO()
    try:
        os.environ.clear()
        os.environ.update(env)
        sys.argv = [str(STORE_SCRIPT), *args]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                main()
            except SystemExit as exc:
                if exc.code not in (None, 0):
                    raise RuntimeError(f"in-process CLI exited {exc.code}: {err.getvalue()[-2000:]}")
    finally:
        sys.argv = old_argv
        os.environ.clear()
        os.environ.update(before)
    return json.loads(out.getvalue())


def result_ids(envelope: dict) -> list[str]:
    rows = envelope.get("results", [])
    if not isinstance(rows, list):
        raise RuntimeError("prefetch results field was not a list")
    return [row.get("id") or row.get("memory_id") for row in rows]


def verify(envelope: dict, expected_ids: list[str]) -> list[str]:
    ids = result_ids(envelope)
    rendered = envelope.get("rendered")
    if not isinstance(rendered, str) or not rendered.strip():
        raise RuntimeError("prefetch did not return a positive rendered response")
    if envelope.get("count") != len(ids):
        raise RuntimeError(f"prefetch count {envelope.get('count')!r} does not match {len(ids)} result IDs")
    if not ids or any(not isinstance(value, str) or not value for value in ids):
        raise RuntimeError("prefetch did not return positive exact result IDs")
    if len(ids) != len(expected_ids) or set(ids) != set(expected_ids):
        raise RuntimeError(f"prefetch IDs {ids!r} differ from seeded IDs {expected_ids!r}")
    return ids


def comparable(envelope: dict) -> dict:
    return {
        "rendered": envelope.get("rendered"),
        "count": envelope.get("count"),
        "namespace": envelope.get("namespace"),
        "moment": envelope.get("moment"),
        "lane": envelope.get("lane"),
        "reason": envelope.get("reason"),
        "result_ids": result_ids(envelope),
    }


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=12,
                        help="paired samples per path (1–100; default: 12)")
    args = parser.parse_args()
    if not 1 <= args.runs <= 100:
        parser.error("--runs must be between 1 and 100")
    if not STORE_SCRIPT.is_file():
        raise SystemExit(f"missing store script: {STORE_SCRIPT}")

    with tempfile.TemporaryDirectory(prefix="zmem-557-probe-") as scratch:
        root = Path(scratch)
        pristine_store = root / "pristine" / "store.sqlite3"
        pristine_store.parent.mkdir()
        expected_ids = seed(pristine_store)

        # Load the dispatcher only while pointed at an independent warm-up clone.
        # Keep Python's cached tempfile directory inside this disposable root.
        warmup_store = root / "warmup" / "store.sqlite3"
        clone_store(pristine_store, warmup_store)
        warmup_env = env_for(warmup_store)
        before_env = os.environ.copy()
        old_tempdir = tempfile.tempdir
        try:
            os.environ.clear()
            os.environ.update(warmup_env)
            tempfile.tempdir = str(root)
            main_cli = load_main()
            refresh_cached_storelib(warmup_store)
            in_process_call(main_cli, call_args(str(uuid.uuid4())), warmup_env)
        finally:
            tempfile.tempdir = old_tempdir
            if "storelib" in sys.modules:
                os.environ.clear()
                os.environ.update(warmup_env)
                refresh_cached_storelib(warmup_store)
            os.environ.clear()
            os.environ.update(before_env)
        warmup_counts = surfaced_counts(warmup_store, expected_ids)

        subprocess_ms, warm_ms = [], []
        paired_equal = True
        for index in range(args.runs):
            # Every timed pair starts from the same pristine database state.
            # Cloning and state witnesses are outside the measured intervals.
            pair_root = root / "pairs" / f"pair-{index:03d}"
            subprocess_store = pair_root / "subprocess" / "store.sqlite3"
            warm_store = pair_root / "warm" / "store.sqlite3"
            clone_store(pristine_store, subprocess_store)
            clone_store(pristine_store, warm_store)
            subprocess_env = env_for(subprocess_store)
            warm_env = env_for(warm_store)
            sub_before = surfaced_counts(subprocess_store, expected_ids)
            warm_before = surfaced_counts(warm_store, expected_ids)
            session_id = str(uuid.uuid4())
            order = ("subprocess", "warm") if index % 2 == 0 else ("warm", "subprocess")
            pair = {}
            for lane in order:
                if lane == "subprocess":
                    start = time.perf_counter()
                    result = cli_call(call_args(session_id), subprocess_env)
                    subprocess_ms.append((time.perf_counter() - start) * 1000)
                    sub_after = surfaced_counts(subprocess_store, expected_ids)
                    verify_dispatch_witness(sub_before, sub_after, expected_ids, subprocess_store)
                else:
                    before_env = os.environ.copy()
                    old_tempdir = tempfile.tempdir
                    try:
                        os.environ.clear()
                        os.environ.update(warm_env)
                        tempfile.tempdir = str(root)
                        refresh_cached_storelib(warm_store)
                        start = time.perf_counter()
                        result = in_process_call(main_cli, call_args(session_id), warm_env)
                        warm_ms.append((time.perf_counter() - start) * 1000)
                    finally:
                        tempfile.tempdir = old_tempdir
                        os.environ.clear()
                        os.environ.update(warmup_env)
                        refresh_cached_storelib(warmup_store)
                        os.environ.clear()
                        os.environ.update(before_env)
                    warm_after = surfaced_counts(warm_store, expected_ids)
                    verify_dispatch_witness(warm_before, warm_after, expected_ids, warm_store)
                    if surfaced_counts(warmup_store, expected_ids) != warmup_counts:
                        raise RuntimeError("warm-up clone changed during a paired sample")
                verify(result, expected_ids)
                pair[lane] = comparable(result)
            paired_equal = paired_equal and pair["subprocess"] == pair["warm"]
            if not paired_equal:
                raise RuntimeError("paired paths returned different selected fields")

        report = {
            "stage": "opt_in_passive_dispatch_diagnostic",
            "runs_per_path": args.runs,
            "paired_identical_session_and_query": True,
            "alternating_order": True,
            "equivalent_selected_fields": paired_equal,
            "compared_fields": ["ordered result_ids", "rendered", "count", "namespace",
                                "moment", "lane", "reason"],
            "expected_result_ids": expected_ids,
            "state_witness": "read-only surfaced_count increases by one for every expected ID in each timed clone; warm-up clone is checked unchanged",
            "measurement_boundary": {"subprocess": "process startup, CLI parsing, and dispatch",
                                    "warm_in_process": "warm dispatcher call, including CLI parser construction and dispatch",
                                    "excluded": ["database cloning", "read-only state witnesses", "authentication", "transport"]},
            "subprocess_ms": {"p50": percentile(subprocess_ms, .50),
                              "p95": percentile(subprocess_ms, .95), "p99": percentile(subprocess_ms, .99)},
            "warm_in_process_ms": {"p50": percentile(warm_ms, .50),
                                   "p95": percentile(warm_ms, .95), "p99": percentile(warm_ms, .99)},
            "scope": ["pristine seed cloned into independent fresh stores per pair",
                      "read-only counter witness binds each dispatch to its intended clone",
                      "cloning and state witnesses occur outside measured intervals",
                      "CLI parser construction and dispatch only",
                      "no auth", "no transport", "no native writers",
                      "no acceptance counters", "no model downloads",
                      "not an end-to-end latency measurement"],
        }
        print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    # The warm store import must leave the checkout untouched.
    sys.dont_write_bytecode = True
    raise SystemExit(main())
