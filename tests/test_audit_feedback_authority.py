"""Issue #509 public-hook attribution acceptance checks."""

from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from test_recall_hook_behavior import _resolve_bash


REPO_ROOT = Path(__file__).resolve().parents[1]
STORE_PY = REPO_ROOT / "skills" / "memory" / "scripts" / "store.py"
BATCH_HOOK = REPO_ROOT / "hooks" / "zmem-posttoolbatch-recall.sh"
SESSION_ID = "00000000-0000-4000-8000-000000000509"
NAMESPACE = "project:audit-feedback-authority-509"

POSITIVE_ID = "00000000-0000-4000-8000-000000000591"
PROHIBITION_ID = "00000000-0000-4000-8000-000000000592"
UNRELATED_ID = "00000000-0000-4000-8000-000000000593"
DELIVERING_BATCH_ID = "00000000-0000-4000-8000-000000000594"
POSITIVE_EVIDENCE_ID = "00000000-0000-4000-8000-000000000595"
FIRST_EVENT_EVIDENCE_ID = "00000000-0000-4000-8000-000000000598"

POSITIVE_OPERATION = "git stash pop"
PROHIBITION_OPERATION = "never run git stash pop"
UNRELATED_OPERATION = "git status --short advice"
UNMATCHED_FIRST_EVENT = "python scripts/no-prior-delivery.py --probe"

POSITIVE_RULE = (
    "the release pipeline always gates deploys on the green full "
    "integration suite run"
)
INFERRED_NEGATION = (
    "the release pipeline never gates deploys on the green full "
    "integration suite run"
)
DELETE_CONTROL_PAIRS = (
    (
        "the nightly database backup always encrypts archive files before remote upload",
        "the nightly database backup never encrypts archive files before remote upload",
    ),
    (
        "the deployment manifest always verifies artifact signatures before release",
        "the deployment manifest never verifies artifact signatures before release",
    ),
)

_STRIP_ENV = {
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_SESSION", "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID",
    "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA", "ZMEM_MODELS_DIR",
    "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_TEST_NOW", "ZMEM_DELIVER_WINDOW_S",
}


def _isolated_env(store_path: Path, data_path: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if key not in _STRIP_ENV}
    env.update({
        "ZMEM_STORE": str(store_path),
        "ZMEM_DATA": str(data_path),
        "ZMEM_MODELS_DIR": str(data_path / "missing-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_ROOT": str(REPO_ROOT),
        "ZMEM_NAMESPACE": NAMESPACE,
        "PYTHONUTF8": "1",
    })
    return env


def _insert_memory(conn: sqlite3.Connection, memory_id: str,
                   content: str) -> None:
    conn.execute(
        "INSERT INTO memory (id, namespace, type, content, tags, signal, "
        "confidence, ingestion_ts, source_ref, content_norm) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (memory_id, NAMESPACE, "lesson", content, "audit", "test", 0.9,
         "2026-11-30T09:00:00Z", "", content.lower()),
    )


def _counters(store_path: Path) -> dict[str, tuple[int, int]]:
    with sqlite3.connect(store_path) as conn:
        return {
            memory_id: (applied, violated)
            for memory_id, applied, violated in conn.execute(
                "SELECT id, applied_count, violated_count FROM memory "
                "WHERE namespace=?", (NAMESPACE,))
        }


def _record_deliveries(store_dir: Path, session_id: str,
                       rows: list[dict[str, str]], *, now: float) -> None:
    scripts_dir = str(REPO_ROOT / "skills" / "memory" / "scripts")
    sys.path.insert(0, scripts_dir)
    try:
        from storelib.delivery_ledger import record
        record(str(store_dir), session_id, rows, "pretool", now=now)
    finally:
        if sys.path and sys.path[0] == scripts_dir:
            sys.path.pop(0)


def _make_selector_shim(plugin_root: Path, selector_log: Path) -> None:
    scripts_dir = plugin_root / "skills" / "memory" / "scripts"
    scripts_dir.mkdir(parents=True)
    shim = f'''import json
import os
import subprocess
import sys
import time
from pathlib import Path

args = sys.argv[1:]
real_store = os.environ["ZMEM_REAL_STORE"]
result = subprocess.run([sys.executable, real_store, *args],
                        capture_output=True)
with open(os.environ["ZMEM_TEST_STORE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({{"args": args, "returncode": result.returncode,
                        "stdout": result.stdout.decode("utf-8", "replace"),
                        "stderr": result.stderr.decode("utf-8", "replace")}}) + "\\n")
sys.stdout.buffer.write(result.stdout)
sys.stderr.buffer.write(result.stderr)
if args and args[0] == "recall" and "--for-injection" in args:
    sys.path.insert(0, os.environ["ZMEM_REAL_SCRIPTS"])
    from storelib.delivery_ledger import record
    session_id = next((arg.split("=", 1)[1] for arg in args
                       if arg.startswith("--session-id=")), "")
    moment = "pretool"
    if not session_id:
        raise SystemExit("selector omitted --session-id")
    record(str(Path(os.environ["ZMEM_STORE"]).parent), session_id,
           [{{"id": {DELIVERING_BATCH_ID!r},
             "content": {UNMATCHED_FIRST_EVENT + ' ' + POSITIVE_OPERATION!r}}}],
            moment, now=time.time() - 2)
    with open(os.environ["ZMEM_TEST_SELECTOR_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps({{"session_id": session_id, "id": {DELIVERING_BATCH_ID!r}}}) + "\\n")
raise SystemExit(result.returncode)
'''
    (scripts_dir / "store.py").write_text(shim, encoding="utf-8")


def _run_store(env: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(STORE_PY), *args],
        capture_output=True, text=True, env=env, timeout=120,
    )


def _add_rule(env: dict[str, str], content: str) -> str:
    result = _run_store(
        env, "add", "--namespace", NAMESPACE, "--type", "lesson",
        "--content", content, "--signal", "test",
    )
    assert result.returncode == 0, f"add failed:\n{result.stdout}\n{result.stderr}"
    for line in result.stdout.splitlines():
        if line.startswith("[zmem] added memory "):
            return line.split()[3]
        if line.startswith("[zmem] dedup: existing memory "):
            return line.split()[4]
    raise AssertionError(f"add returned no memory id:\n{result.stdout}")


def _trust_scores(store_path: Path, memory_ids: tuple[str, str]) -> tuple[float, float]:
    with sqlite3.connect(store_path) as conn:
        rows = dict(conn.execute(
            "SELECT id, trust_score FROM memory WHERE id IN (?,?)", memory_ids
        ))
    return rows[memory_ids[0]], rows[memory_ids[1]]


def _pair_authority(store_path: Path, memory_ids: tuple[str, str]) -> str | None:
    a, b = sorted(memory_ids)
    with sqlite3.connect(store_path) as conn:
        row = conn.execute(
            "SELECT state FROM contradiction_authority WHERE a=? AND b=?", (a, b)
        ).fetchone()
        return row[0] if row else None


def _remove_one_contradiction_edge(store_path: Path,
                                   memory_ids: tuple[str, str],
                                   direction: int) -> None:
    src_id, dst_id = ((memory_ids[0], memory_ids[1]) if direction == 0
                      else (memory_ids[1], memory_ids[0]))
    with sqlite3.connect(store_path) as conn:
        conn.execute(
            "DELETE FROM memory_link WHERE src_id=? AND dst_id=? "
            "AND relation='contradicts'", (src_id, dst_id)
        )


def test_batch_attribution(tmp_path: Path) -> None:
    """PostToolBatch credits one positive match after selector delivery."""
    bash = _resolve_bash()
    if bash is None:
        pytest.skip("bash is required for the public PostToolBatch hook")

    store_dir = tmp_path / "store"
    data_dir = tmp_path / "data"
    plugin_root = tmp_path / "plugin"
    selector_log = tmp_path / "selector-deliveries.jsonl"
    store_call_log = tmp_path / "store-calls.jsonl"
    store_dir.mkdir()
    data_dir.mkdir()
    plugin_root.mkdir()
    store_path = store_dir / "store.sqlite"
    env = _isolated_env(store_path, data_dir)
    _make_selector_shim(plugin_root, selector_log)
    env.update({
        "ZMEM_ROOT": str(plugin_root),
        "ZMEM_REAL_STORE": str(STORE_PY),
        "ZMEM_REAL_SCRIPTS": str(REPO_ROOT / "skills" / "memory" / "scripts"),
        "ZMEM_TEST_SELECTOR_LOG": str(selector_log),
        "ZMEM_TEST_STORE_LOG": str(store_call_log),
    })

    initialized = subprocess.run(
        [sys.executable, str(STORE_PY), "init"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert initialized.returncode == 0, initialized.stderr

    with sqlite3.connect(store_path) as conn:
        _insert_memory(conn, POSITIVE_ID, "Positive match: " + POSITIVE_OPERATION)
        _insert_memory(conn, PROHIBITION_ID,
                       "Never reward a prohibited operation: " + POSITIVE_OPERATION)
        _insert_memory(conn, UNRELATED_ID, UNRELATED_OPERATION)
        _insert_memory(conn, DELIVERING_BATCH_ID,
                       "Selector-delivered memory for " + POSITIVE_OPERATION)
        conn.executemany(
            "INSERT INTO memory_evidence (memory_id, evidence_id) VALUES (?,?)",
            [(POSITIVE_ID, POSITIVE_EVIDENCE_ID),
             (PROHIBITION_ID, POSITIVE_EVIDENCE_ID),
             (DELIVERING_BATCH_ID, FIRST_EVENT_EVIDENCE_ID),
             (UNRELATED_ID, "00000000-0000-4000-8000-000000000597")],
        )

    # Prior selector deliveries: a positive and prohibition share the same
    # operation tokens and evidence, so polarity must distinguish them.
    # An unrelated delivery is another control. This ledger belongs beside STORE.
    _record_deliveries(
        store_dir, SESSION_ID,
        [{"id": POSITIVE_ID, "content": POSITIVE_OPERATION},
         {"id": PROHIBITION_ID, "content": PROHIBITION_OPERATION},
         {"id": UNRELATED_ID, "content": UNRELATED_OPERATION}],
        now=time.time() - 30,
    )

    def run_batch(evidence_id: str, commands: list[str]) -> None:
        result = subprocess.run(
            [bash, str(BATCH_HOOK)],
            input=json.dumps({
                "session_id": SESSION_ID,
                "evidence_id": evidence_id,
                "tool_uses": [
                    {"name": "Bash", "input": {"command": command}}
                    for command in commands
                ],
            }),
            capture_output=True, text=True, env=env, timeout=60,
        )
        assert result.returncode == 0, result.stderr

    # No prior ledger row matches this unrelated first batch. Its selector call
    # then records a new matching delivery; the current event must not receive
    # credit for a row delivered after feedback processing.
    run_batch(FIRST_EVENT_EVIDENCE_ID, [UNMATCHED_FIRST_EVENT])
    assert all(value == (0, 0) for value in _counters(store_path).values())
    selector_events = [json.loads(line) for line in selector_log.read_text(
        encoding="utf-8").splitlines() if line.strip()]
    assert selector_events and selector_events[-1]["id"] == DELIVERING_BATCH_ID
    assert _counters(store_path)[DELIVERING_BATCH_ID] == (0, 0)

    # The later single-operation event is the established PostToolBatch
    # matcher-valid positive action. Polarity excludes its prohibition even
    # with the same evidence. Evidence ownership excludes the earlier delivery.
    run_batch(POSITIVE_EVIDENCE_ID, [POSITIVE_OPERATION])

    observed = _counters(store_path)
    assert observed[POSITIVE_ID] == (1, 0), (
        f"positive feedback missing; counters={observed}; calls="
        f"{store_call_log.read_text(encoding='utf-8') if store_call_log.exists() else '<none>'}"
    )
    assert observed[PROHIBITION_ID] == (0, 0)
    assert observed[UNRELATED_ID] == (0, 0)
    assert observed[DELIVERING_BATCH_ID] == (0, 0)


def test_confirmed_trust(tmp_path: Path) -> None:
    """Inference preserves trust; explicit confirmation drains once on replay."""
    store_dir = tmp_path / "trust-store"
    data_dir = tmp_path / "trust-data"
    store_dir.mkdir()
    data_dir.mkdir()
    store_path = store_dir / "store.sqlite"
    env = _isolated_env(store_path, data_dir)

    initialized = _run_store(env, "init")
    assert initialized.returncode == 0, initialized.stderr

    positive_id = _add_rule(env, POSITIVE_RULE)
    negative_id = _add_rule(env, INFERRED_NEGATION)
    pair = (positive_id, negative_id)

    # The real write path infers the polarity conflict. Replaying that inferred
    # write must not penalize test-grounded trust before explicit confirmation.
    assert _trust_scores(store_path, pair) == (1.0, 1.0)
    assert _pair_authority(store_path, pair) == "pending"

    backup_path = store_dir / "backup.sqlite"
    with sqlite3.connect(store_path) as source, sqlite3.connect(backup_path) as backup:
        source.backup(backup)
    assert _pair_authority(backup_path, pair) == "pending"

    replay = _run_store(
        env, "update", "--id", negative_id, "--content", INFERRED_NEGATION
    )
    assert replay.returncode == 0, f"update replay failed:\n{replay.stdout}\n{replay.stderr}"
    assert _trust_scores(store_path, pair) == (1.0, 1.0)

    confirmed = _run_store(
        env, "contradict", "--id", positive_id, "--id", negative_id,
        "--reason", "operator confirmed contradictory rules",
    )
    assert confirmed.returncode == 0, confirmed.stderr
    assert _trust_scores(store_path, pair) == (0.9, 0.9)
    assert _pair_authority(store_path, pair) == "confirmed"
    with sqlite3.connect(store_path) as source, sqlite3.connect(backup_path) as backup:
        source.backup(backup)
    assert _pair_authority(backup_path, pair) == "confirmed"

    # Replaying the explicit confirmation is idempotent: the inferred edge's
    # authorized penalty is applied only once.
    repeated_confirmation = _run_store(
        env, "contradict", "--id", positive_id, "--id", negative_id,
        "--reason", "operator confirmed contradictory rules",
    )
    assert repeated_confirmation.returncode == 0, repeated_confirmation.stderr
    assert _trust_scores(store_path, pair) == (0.9, 0.9)

    # Deleting one direction cannot erase pending evidence: confirmation of
    # the surviving half still charges once. Deleting and re-inferring both
    # directions after confirmation cannot create a second charge.
    for direction, (positive, negative) in enumerate(DELETE_CONTROL_PAIRS):
        control_positive_id = _add_rule(env, positive)
        control_negative_id = _add_rule(env, negative)
        control_pair = (control_positive_id, control_negative_id)
        assert _pair_authority(store_path, control_pair) == "pending"
        _remove_one_contradiction_edge(store_path, control_pair, direction)
        assert _pair_authority(store_path, control_pair) == "pending"
        confirmation = _run_store(
            env, "contradict", "--id", control_positive_id, "--id", control_negative_id,
            "--reason", "confirm surviving edge",
        )
        assert confirmation.returncode == 0, confirmation.stderr
        assert _trust_scores(store_path, control_pair) == (0.9, 0.9)
        assert _pair_authority(store_path, control_pair) == "confirmed"
        _remove_one_contradiction_edge(store_path, control_pair, 0)
        _remove_one_contradiction_edge(store_path, control_pair, 1)
        recreated = _run_store(
            env, "update", "--id", control_negative_id, "--content", negative
        )
        assert recreated.returncode == 0, recreated.stderr
        assert _pair_authority(store_path, control_pair) == "confirmed"
        confirmation = _run_store(
            env, "contradict", "--id", control_positive_id, "--id", control_negative_id,
            "--reason", "repeat after edge recreation",
        )
        assert confirmation.returncode == 0, confirmation.stderr
        assert _trust_scores(store_path, control_pair) == (0.9, 0.9)

    # An unmarked historical/imported pair is assumed already charged.
    a, b = sorted(pair)
    with sqlite3.connect(store_path) as conn:
        conn.execute("DELETE FROM contradiction_authority WHERE a=? AND b=?", (a, b))
    legacy = _run_store(env, "contradict", "--id", a, "--id", b,
                        "--reason", "legacy pair")
    assert legacy.returncode == 0, legacy.stderr
    assert _trust_scores(store_path, pair) == (0.9, 0.9)
    assert _pair_authority(store_path, pair) == "confirmed"

    # Purge removes the durable pair record as well as the link rows.
    purged = _run_store(env, "purge", "--id", positive_id)
    assert purged.returncode == 0, purged.stderr
    assert _pair_authority(store_path, pair) is None


@pytest.mark.parametrize("strict", [False, True])
def test_existing_and_imported_links_keep_authority_after_deletion(tmp_path: Path, strict: bool) -> None:
    """Upgrade and JSONL ingestion retain grandfathering after links vanish."""
    source_dir = tmp_path / "source"
    imported_dir = tmp_path / "imported"
    source_dir.mkdir()
    imported_dir.mkdir()
    source = source_dir / "store.sqlite"
    imported = imported_dir / "store.sqlite"
    source_env = _isolated_env(source, source_dir)
    imported_env = _isolated_env(imported, imported_dir)
    for env in (source_env, imported_env):
        initialized = _run_store(env, "init")
        assert initialized.returncode == 0, initialized.stderr

    a, b = _add_rule(source_env, POSITIVE_RULE), _add_rule(source_env, INFERRED_NEGATION)
    pair = (a, b)
    confirmed = _run_store(source_env, "contradict", "--id", a, "--id", b,
                           "--reason", "confirmed before export")
    assert confirmed.returncode == 0, confirmed.stderr
    assert _trust_scores(source, pair) == (0.9, 0.9)

    export_path = tmp_path / "export.jsonl"
    exported = _run_store(source_env, "export-jsonl", "--out", str(export_path))
    assert exported.returncode == 0, exported.stderr
    mode = ["--strict"] if strict else []
    ingested = _run_store(imported_env, "ingest-jsonl", "--in", str(export_path), *mode)
    assert ingested.returncode == 0, ingested.stderr
    assert _pair_authority(imported, pair) == "confirmed"
    _remove_one_contradiction_edge(imported, pair, 0)
    _remove_one_contradiction_edge(imported, pair, 1)
    replay = _run_store(imported_env, "contradict", "--id", a, "--id", b,
                        "--reason", "replay imported pair")
    assert replay.returncode == 0, replay.stderr
    assert _trust_scores(imported, pair) == (0.9, 0.9)

    # Simulate a pre-upgrade store containing two unmarked pairs. Touching one
    # initializes authority for both, before either pair is deleted.
    positive, negative = DELETE_CONTROL_PAIRS[0]
    other = (_add_rule(source_env, positive), _add_rule(source_env, negative))
    with sqlite3.connect(source) as conn:
        conn.execute("DROP TABLE contradiction_authority")
    initialized = _run_store(source_env, "contradict", "--id", a, "--id", b,
                             "--reason", "initialize authority")
    assert initialized.returncode == 0, initialized.stderr
    assert _pair_authority(source, other) == "confirmed"
    before = _trust_scores(source, other)
    _remove_one_contradiction_edge(source, other, 0)
    _remove_one_contradiction_edge(source, other, 1)
    replay = _run_store(source_env, "contradict", "--id", other[0], "--id", other[1],
                        "--reason", "replay grandfathered pair")
    assert replay.returncode == 0, replay.stderr
    assert _trust_scores(source, other) == before


@pytest.mark.parametrize("guidance,command,credited", [
    ("never run git push --force main", ["git", "push", "main"], False),
    ("No force pushes to main", ["force", "pushes", "main"], False),
    ("Forbidden: deploy production", ["deploy", "production"], False),
    ("Prohibited: deploy production", ["deploy", "production"], False),
    ("Refrain from deploying production", ["deploying", "production"], False),
    ("Disallow deploy production", ["deploy", "production"], False),
    ("You shouldn’t deploy production", ["deploy", "production"], False),
    ("git stash pop mustn't run here", ["git", "stash", "pop"], False),
    ("git stash pop mustn’t run here", ["git", "stash", "pop"], False),
    ("git stash pop can't run here", ["git", "stash", "pop"], False),
    ("git stash pop cannot run here", ["git", "stash", "pop"], False),
    ("git stash pop won't run here", ["git", "stash", "pop"], False),
    ("git stash pop doesn't belong here", ["git", "stash", "pop"], False),
    ("Without sudo deploy production", ["sudo", "deploy", "production"], False),
    ("stop service nginx", ["stop", "service", "nginx"], True),
    ("use pytest not unittest", ["use", "pytest", "not", "unittest"], True),
])
def test_directional_feedback_and_unmatched(tmp_path: Path, guidance: str,
                                            command: list[str], credited: bool) -> None:
    scripts_dir = str(REPO_ROOT / "skills" / "memory" / "scripts")
    sys.path.insert(0, scripts_dir)
    try:
        from storelib.delivery_ledger import feedback_seen
        from storelib.feedback import apply_operation_feedback
        store_path = tmp_path / "store.sqlite"
        env = _isolated_env(store_path, tmp_path)
        initialized = _run_store(env, "init")
        assert initialized.returncode == 0, initialized.stderr
        with sqlite3.connect(store_path) as conn:
            conn.row_factory = sqlite3.Row
            _insert_memory(conn, POSITIVE_ID, guidance)
            conn.commit()
            _record_deliveries(tmp_path, SESSION_ID,
                               [{"id": POSITIVE_ID, "content": guidance}],
                               now=1796032770.0)
            result = apply_operation_feedback(
                conn, data_dir=str(tmp_path), session_id=SESSION_ID,
                event_id="event-direction", operation_tokens=command,
                outcome="success", now="2026-11-30T10:00:00Z")
            assert bool(result) is credited
            assert feedback_seen(str(tmp_path), SESSION_ID, "event-direction",
                                 "", "unmatched") is (not credited)
    finally:
        sys.path.remove(scripts_dir)


@pytest.mark.parametrize("racing_writer", [False, True])
def test_no_delivery_replay_cannot_credit_later_delivery(tmp_path: Path, racing_writer: bool) -> None:
    scripts_dir = str(REPO_ROOT / "skills" / "memory" / "scripts")
    sys.path.insert(0, scripts_dir)
    try:
        from storelib.delivery_ledger import feedback_seen, record_feedback_event
        from storelib.feedback import apply_operation_feedback
        store_path = tmp_path / "store.sqlite"
        initialized = _run_store(_isolated_env(store_path, tmp_path), "init")
        assert initialized.returncode == 0, initialized.stderr
        with sqlite3.connect(store_path) as conn:
            conn.row_factory = sqlite3.Row
            _insert_memory(conn, POSITIVE_ID, POSITIVE_OPERATION)
            conn.commit()
            args = dict(data_dir=str(tmp_path), session_id=SESSION_ID,
                        event_id="event-no-delivery", operation_tokens=["git", "stash", "pop"],
                        outcome="success", now="2026-11-30T10:00:00Z")
            if not racing_writer:
                assert apply_operation_feedback(conn, **args) == []
                assert feedback_seen(str(tmp_path), SESSION_ID, "event-no-delivery", "", "unmatched")
            _record_deliveries(tmp_path, SESSION_ID,
                               [{"id": POSITIVE_ID, "content": POSITIVE_OPERATION}],
                               now=1796032770.0)
            if racing_writer:
                def finalize_before_write_lock(statement):
                    if statement == "BEGIN IMMEDIATE":
                        record_feedback_event(str(tmp_path), SESSION_ID, "event-no-delivery",
                                              "", "unmatched", 0, None, now=args["now"])

                conn.set_trace_callback(finalize_before_write_lock)
            assert apply_operation_feedback(conn, **args) == []
            assert feedback_seen(str(tmp_path), SESSION_ID, "event-no-delivery", "", "unmatched")
            assert conn.execute("SELECT applied_count FROM memory WHERE id=?",
                                (POSITIVE_ID,)).fetchone()[0] == 0
    finally:
        sys.path.remove(scripts_dir)


@pytest.mark.parametrize("outcome,verdict", [("success", "applied"), ("failure", "violated")])
def test_matched_event_is_not_finalized_unmatched_after_clear(
        tmp_path: Path, outcome: str, verdict: str) -> None:
    scripts_dir = str(REPO_ROOT / "skills" / "memory" / "scripts")
    sys.path.insert(0, scripts_dir)
    try:
        from storelib.delivery_ledger import clear, feedback_seen
        from storelib.feedback import apply_operation_feedback
        store_path = tmp_path / "store.sqlite"
        initialized = _run_store(_isolated_env(store_path, tmp_path), "init")
        assert initialized.returncode == 0, initialized.stderr
        with sqlite3.connect(store_path) as conn:
            conn.row_factory = sqlite3.Row
            _insert_memory(conn, POSITIVE_ID, POSITIVE_OPERATION)
            _insert_memory(conn, UNRELATED_ID, POSITIVE_OPERATION)
            conn.commit()
            args = dict(data_dir=str(tmp_path), session_id=SESSION_ID,
                        event_id="event-replayed", operation_tokens=["git", "stash", "pop"],
                        outcome=outcome, now="2026-11-30T10:00:00Z")
            _record_deliveries(tmp_path, SESSION_ID,
                               [{"id": POSITIVE_ID, "content": POSITIVE_OPERATION}],
                               now=1796032770.0)
            assert [r["memory_id"] for r in apply_operation_feedback(conn, **args)] == [POSITIVE_ID]
            clear(str(tmp_path), SESSION_ID)
            assert apply_operation_feedback(conn, **args) == []
            assert not feedback_seen(str(tmp_path), SESSION_ID, "event-replayed", "", "unmatched")
            _record_deliveries(tmp_path, SESSION_ID,
                               [{"id": POSITIVE_ID, "content": POSITIVE_OPERATION},
                                {"id": UNRELATED_ID, "content": POSITIVE_OPERATION}],
                               now=1796032770.0)
            assert [r["memory_id"] for r in apply_operation_feedback(conn, **args)] == [UNRELATED_ID]
            assert feedback_seen(str(tmp_path), SESSION_ID, "event-replayed", POSITIVE_ID, verdict)
            assert feedback_seen(str(tmp_path), SESSION_ID, "event-replayed", UNRELATED_ID, verdict)
    finally:
        sys.path.remove(scripts_dir)


def test_direct_contradiction_confirmation_charges_once(tmp_path: Path) -> None:
    scripts_dir = str(REPO_ROOT / "skills" / "memory" / "scripts")
    sys.path.insert(0, scripts_dir)
    try:
        from storelib.links import add_link, add_link_pair
        store_path = tmp_path / "store.sqlite"
        initialized = _run_store(_isolated_env(store_path, tmp_path), "init")
        assert initialized.returncode == 0, initialized.stderr
        with sqlite3.connect(store_path) as conn:
            conn.row_factory = sqlite3.Row
            _insert_memory(conn, POSITIVE_ID, POSITIVE_RULE)
            _insert_memory(conn, PROHIBITION_ID, INFERRED_NEGATION)
            add_link(conn, POSITIVE_ID, PROHIBITION_ID, "contradicts")
            add_link_pair(conn, POSITIVE_ID, PROHIBITION_ID, "contradicts")
            add_link_pair(conn, POSITIVE_ID, PROHIBITION_ID, "contradicts")
            conn.commit()
        assert _trust_scores(store_path, (POSITIVE_ID, PROHIBITION_ID)) == (0.9, 0.9)
    finally:
        sys.path.remove(scripts_dir)


@pytest.mark.parametrize("direction", [0, 1])
def test_purge_clears_authority_at_either_endpoint(tmp_path: Path, direction: int) -> None:
    scripts_dir = str(REPO_ROOT / "skills" / "memory" / "scripts")
    sys.path.insert(0, scripts_dir)
    try:
        from storelib.links import add_link_pair
        store_path = tmp_path / "store.sqlite"
        env = _isolated_env(store_path, tmp_path)
        initialized = _run_store(env, "init")
        assert initialized.returncode == 0, initialized.stderr
        pair = (POSITIVE_ID, PROHIBITION_ID)
        with sqlite3.connect(store_path) as conn:
            conn.row_factory = sqlite3.Row
            _insert_memory(conn, pair[0], "quartz pelican xylophone equinox")
            _insert_memory(conn, pair[1], "thunder voyage maple constellation")
            add_link_pair(conn, *pair, "contradicts")
            conn.commit()
        purged = _run_store(env, "purge", "--id", sorted(pair)[direction])
        assert purged.returncode == 0, purged.stderr
        assert _pair_authority(store_path, pair) is None
    finally:
        sys.path.remove(scripts_dir)
