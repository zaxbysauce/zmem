"""Issue #707: raw supersede with content must not silently discard it."""
from pathlib import Path
import os
import sys
import tempfile
import unittest

# Protect direct invocations before importing the repository guard.
if __name__ == "__main__":
    _direct = tempfile.TemporaryDirectory(prefix="zmem-a12-guard-")
    os.environ["ZMEM_STORE"] = str(Path(_direct.name) / "store.sqlite")
import _store_guard  # noqa: E402,F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "memory" / "scripts"))


def test_supersede_with_content_is_refused():
    from storelib import ops, schema
    with tempfile.TemporaryDirectory(prefix="zmem-a12-ops-") as tmp:
        old_env = os.environ.copy()
        try:
            for key in list(os.environ):
                if key.startswith("ZMEM_") or key in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA"):
                    del os.environ[key]
            os.environ.update(ZMEM_STORE=str(Path(tmp) / "store.sqlite"), ZMEM_DATA=tmp,
                              ZMEM_MODELS_DIR=str(Path(tmp) / "missing"), ZMEM_MODEL_AUTODOWNLOAD="0")
            conn = schema.connect_path(Path(tmp) / "store.sqlite")
            try:
                schema.init_db(conn)
                schema.migrate(conn)
                principal = ops.LegacyPrincipal()
                seeded = ops.apply_ops(conn, [{"op_id": "seed-a12", "op": "add", "args": {
                    "namespace": "project:a12", "content": "original acceptance memory"}}],
                    default_principal=principal)["receipts"][0]
                assert seeded["status"] == "committed", seeded
                mid = seeded["canonical_id"]
                receipt = ops.apply_ops(conn, [{"op_id": "bad-a12", "op": "supersede", "args": {
                    "id": mid, "content": "replacement acceptance memory"}}],
                    default_principal=principal)["receipts"][0]
                assert receipt["status"] == "rejected" and receipt.get("error") == "bad_op", receipt
                row = conn.execute("SELECT content, superseded_at FROM memory WHERE id=?", (mid,)).fetchone()
                assert row[0] == "original acceptance memory" and row[1] is None, tuple(row)
            finally:
                conn.close()
        finally:
            os.environ.clear()
            os.environ.update(old_env)


class DirectChecks(unittest.TestCase):
    def test_supersede_with_content_is_refused(self):
        test_supersede_with_content_is_refused()


if __name__ == "__main__":
    unittest.main()
