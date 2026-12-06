"""Unit pins for state revision policy and wire validation."""
from __future__ import annotations

import ast
import atexit
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
_TMP_DIR = tempfile.TemporaryDirectory(prefix="zmem-state-rev-unit-")
_TMP = Path(_TMP_DIR.name)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_env_pin  # noqa: E402

_ENV_TOKEN = _store_env_pin.acquire((
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_MODELS_DIR", "ZMEM_MODEL_AUTODOWNLOAD",
))
os.environ["ZMEM_STORE"] = str(_TMP / "store.sqlite")
os.environ["ZMEM_DATA"] = str(_TMP)
os.environ["ZMEM_MODELS_DIR"] = str(_TMP / "no-models")
os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
import _store_guard  # noqa: E402,F401
sys.path.insert(0, str(SCRIPTS))
from storelib import schema, sync  # noqa: E402
from storelib.links import _TRUST_EVENT_DELTAS  # noqa: E402


def tearDownModule():  # noqa: N802 - unittest hook
    _store_env_pin.release(_ENV_TOKEN)


atexit.register(_TMP_DIR.cleanup)
atexit.register(_store_env_pin.release, _ENV_TOKEN)


class StateRevisionUnitTest(unittest.TestCase):
    def test_no_writer_assigns_the_revision_except_the_ingest_merge(self):
        storelib_dir = SCRIPTS / "storelib"
        assignment = re.compile(r"(?<![\w.])state_rev\s*=(?!=)")
        hits = []
        for path in sorted(storelib_dir.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            parents = {}
            for parent in ast.walk(tree):
                for child in ast.iter_child_nodes(parent):
                    parents[child] = parent
            def literal_string(node):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    return node.value
                if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                    left, right = literal_string(node.left), literal_string(node.right)
                    if left is not None and right is not None:
                        return left + right
                return None

            for node in ast.walk(tree):
                value = literal_string(node)
                if value is None or (isinstance(parents.get(node), ast.BinOp)
                                     and literal_string(parents[node]) is not None):
                    continue
                if not assignment.search(value):
                    continue
                owner = node
                function = None
                while owner in parents:
                    owner = parents[owner]
                    if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        function = owner.name
                        break
                hits.append((path.name, function, value.strip()))

        trigger = ("schema.py", None,
                   "UPDATE memory SET state_rev = OLD.state_rev + 1 WHERE id = NEW.id;")
        ingest_merge = ("write.py", "feedback_memory")
        self.assertIn(trigger, hits,
                      "schema.py must declare the one trigger-body SQL literal")
        merge_hits = [hit for hit in hits if hit[:2] == ingest_merge
                      and re.search(r"\bstate_rev\s*=\s*\?", hit[2])]
        self.assertEqual(len(merge_hits), 1,
                         "only feedback_memory's merged_state UPDATE may assign "
                         "the incoming revision")
        allowed = {trigger, merge_hits[0]}
        self.assertEqual(
            set(hits), allowed,
            "only the DB trigger and feedback_memory(merged_state=...) may assign state_rev; "
            f"found {hits!r}",
        )

    def test_trigger_ddl_is_exact_and_unsplit(self):
        sql = schema._state_revision_trigger_sql()
        normalized = " ".join(sql.split())
        self.assertIn("CREATE TRIGGER IF NOT EXISTS memory_state_rev_au", normalized)
        self.assertIn(
            "AFTER UPDATE OF trust_score, confidence, applied_count, violated_count, tags ON memory",
            normalized,
        )
        self.assertIn("WHEN NEW.state_rev = OLD.state_rev", normalized)
        self.assertIn(
            "UPDATE memory SET state_rev = OLD.state_rev + 1 WHERE id = NEW.id;",
            normalized,
        )
        self.assertEqual(
            schema._STATE_REVISION_TRIGGER_UPDATE_SQL,
            "UPDATE memory SET state_rev = OLD.state_rev + 1 WHERE id = NEW.id;",
        )
        module_source = (SCRIPTS / "storelib" / "schema.py").read_text(encoding="utf-8")
        self.assertIn(
            '_STATE_REVISION_TRIGGER_UPDATE_SQL = "UPDATE memory SET state_rev = OLD.state_rev + 1 WHERE id = NEW.id;"',
            module_source,
        )
        self.assertNotIn('"UP" + "DATE', module_source)

    def test_revision_noop_overflow_and_trigger_upgrade(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE memory (id TEXT PRIMARY KEY, trust_score REAL, "
                     "confidence REAL, applied_count INTEGER, violated_count INTEGER, "
                     "tags TEXT, state_rev INTEGER)")
        conn.execute("INSERT INTO memory VALUES ('x', 1, 1, 0, 0, 'a', 0)")
        conn.execute("CREATE TRIGGER memory_state_rev_au AFTER UPDATE OF tags ON memory "
                     "BEGIN UPDATE memory SET state_rev = OLD.state_rev + 1 WHERE id = NEW.id; END")
        schema._install_state_revision_trigger(conn)
        conn.execute("UPDATE memory SET tags=tags WHERE id='x'")
        self.assertEqual(conn.execute("SELECT state_rev FROM memory").fetchone()[0], 0)
        conn.execute("UPDATE memory SET tags='b' WHERE id='x'")
        self.assertEqual(conn.execute("SELECT state_rev FROM memory").fetchone()[0], 1)
        conn.execute("UPDATE memory SET state_rev=? WHERE id='x'", ((1 << 63) - 1,))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "state revision exhausted"):
            conn.execute("UPDATE memory SET tags='c' WHERE id='x'")
        self.assertEqual(conn.execute("SELECT tags, typeof(state_rev) FROM memory").fetchone(),
                         ("b", "integer"))

    def test_trust_event_deltas_are_unchanged(self):
        self.assertEqual(
            _TRUST_EVENT_DELTAS,
            {"contradicts": -0.10, "supports": 0.05},
        )
        self.assertNotIn("updates", _TRUST_EVENT_DELTAS)

    def test_wire_state_rev_validation(self):
        row = {
            "id": "10000000-0000-4000-8000-000000000001",
            "namespace": "project:state-rev-unit",
            "type": "fact",
            "content": "wire state revision validation",
        }
        absent = sync._validate_sync_row(dict(row))
        self.assertEqual(absent["state_rev"], 0)
        present = sync._validate_sync_row(dict(row, state_rev=17))
        self.assertEqual(present["state_rev"], 17)
        # 1 << 64 is an integer but cannot be stored in a SQLite INTEGER column:
        # the wire lane refuses it as malformed rather than letting it overflow at bind time.
        # 1 << 63 is exactly one above the storable maximum: the bound must be EXACT, so the
        # boundary is pinned as a literal here, never derived from STATE_REV_MAX (a derived
        # value would drift with the constant and let an off-by-one bound survive).
        for invalid in (True, 1.0, "1", -1, 1 << 63, 1 << 64):
            with self.subTest(state_rev=invalid):
                with self.assertRaisesRegex(ValueError, "state_rev"):
                    sync._validate_sync_row(dict(row, state_rev=invalid))
        # The largest storable revision is valid.
        self.assertEqual(
            sync._validate_sync_row(dict(row, state_rev=(1 << 63) - 1))["state_rev"],
            (1 << 63) - 1)


if __name__ == "__main__":
    unittest.main()
