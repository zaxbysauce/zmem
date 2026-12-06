"""Source-level pins for peer authority-bearing link admission."""
from __future__ import annotations

import ast
import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
_TMP = Path(tempfile.mkdtemp(prefix="zmem-peer-authority-unit-"))
_PINNED_KEYS = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_BACKUP_DIR", "ZMEM_MODELS_DIR",
    "ZMEM_MODEL_AUTODOWNLOAD", "PYTHONIOENCODING", "ZMEM_SESSION",
    "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON",
)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_env_pin  # noqa: E402

_ENV_TOKEN = _store_env_pin.acquire(_PINNED_KEYS)
os.environ.update({
    "ZMEM_STORE": str(_TMP / "store.sqlite"),
    "ZMEM_DATA": str(_TMP),
    "ZMEM_BACKUP_DIR": str(_TMP / "backups"),
    "ZMEM_MODELS_DIR": str(_TMP / "no-models"),
    "ZMEM_MODEL_AUTODOWNLOAD": "0",
    "PYTHONIOENCODING": "utf-8",
})
for _name in ("ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0",
              "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON"):
    os.environ.pop(_name, None)
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
import _store_guard  # noqa: E402,F401


def tearDownModule():  # noqa: N802 - unittest hook
    _store_env_pin.release(_ENV_TOKEN)


def teardown_module():
    _store_env_pin.release(_ENV_TOKEN)


@atexit.register
def _release_env_at_exit():
    _store_env_pin.release(_ENV_TOKEN)


class PeerAuthorityUnitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (SCRIPTS / "storelib" / "sync.py").read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.functions = {
            node.name: node for node in ast.walk(cls.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def _relations_in(self, function_name):
        function = self.functions[function_name]
        found = set()
        for node in ast.walk(function):
            if isinstance(node, ast.Set):
                values = {elt.value for elt in node.elts
                          if isinstance(elt, ast.Constant) and isinstance(elt.value, str)}
                if values & {"contradicts", "supports", "updates", "related", "extends", "derives"}:
                    found.update(values)
        return found

    def test_authority_relations_set_is_exactly_the_three(self):
        self.assertEqual(
            self._relations_in("_strict_ingest_staged"),
            {"contradicts", "supports", "updates"},
        )
        source = self.source
        default_path = source[source.index("def cmd_ingest_jsonl("):]
        gate = default_path.index('e["relation"] in {"contradicts", "supports", "updates"}')
        refusal = default_path.index("authorship_refused += 1", gate)
        message = default_path.index("the peer file did not author both endpoints", refusal)
        self.assertLess(gate, refusal)
        self.assertLess(refusal, message)

    def test_default_lane_refusal_names_authorship(self):
        self.assertIn("authorship_refused += 1", self.source)
        self.assertIn("the peer file did not author both endpoints", self.source)


if __name__ == "__main__":
    unittest.main()
