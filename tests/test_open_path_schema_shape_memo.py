"""The schema-shape memo skips idempotent DDL on a clean open (issue #546)."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import _store_guard  # noqa: F401

from _issue546_helpers import SCRIPTS, connect, init_store, store_env

_PREPARE_WITH_TRACE = """
import json, sys
sys.path.insert(0, sys.argv[1])
from storelib import schema

conn = schema.connect()
statements = []
conn.set_trace_callback(statements.append)
try:
    schema._prepare_store(conn)
finally:
    conn.set_trace_callback(None)
    conn.close()
print(json.dumps(statements))
"""


def _prepare_statements(store, env):
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _PREPARE_WITH_TRACE,
         str(SCRIPTS), str(store)],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def _ddl(statements):
    return [
        s for s in statements
        if s.lstrip().upper().startswith(("CREATE ", "DROP ", "ALTER "))
    ]


def test_clean_open_skips_schema_ddl_once_the_shape_memo_matches():
    with tempfile.TemporaryDirectory(prefix="zmem-546-memo-") as raw:
        store = Path(raw) / "store.sqlite"
        init_store(store)
        conn = connect(store)
        try:
            # init_store runs the first full pass and records the memo; clear it
            # to observe the full-pass and memo-hit legs separately.
            conn.execute("DELETE FROM meta WHERE key = 'schema_shape_cookie'")
            conn.commit()
        finally:
            conn.close()
        env = store_env(store)
        first = _prepare_statements(store, env)
        assert _ddl(first), first
        second = _prepare_statements(store, env)
        assert not _ddl(second), second
        # The data lanes still run: the content-norm pass state is consulted.
        assert any("content_norm_pass_state" in s for s in second), second


def test_a_dropped_trigger_bumps_the_cookie_and_self_heal_runs_again():
    with tempfile.TemporaryDirectory(prefix="zmem-546-memo-drop-") as raw:
        store = Path(raw) / "store.sqlite"
        init_store(store)
        env = store_env(store)
        _prepare_statements(store, env)
        conn = connect(store)
        try:
            conn.execute("DROP TRIGGER memory_cnorm_ai")
            conn.commit()
        finally:
            conn.close()
        after = _prepare_statements(store, env)
        assert any("CREATE TRIGGER" in s.upper() for s in after), after
        conn = connect(store)
        try:
            names = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger'"
                )
            }
        finally:
            conn.close()
        assert "memory_cnorm_ai" in names
