"""Simulate genuine sqlite-vec absence in site-enabled fixture subprocesses."""

from pathlib import Path


LOAD_ABSENCE_PROBE = """
import sqlite3
import sys
sys.path.insert(0, sys.argv[1])
from storelib.rekey import load_vec_extension_if_available
assert load_vec_extension_if_available(sqlite3.connect(":memory:")) is False
"""


def block_sqlite_vec_discovery(directory: Path) -> None:
    directory.mkdir()
    (directory / "sitecustomize.py").write_text(
        """
import sys

class WithoutSqliteVec:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "sqlite_vec":
            raise ModuleNotFoundError("sqlite-vec absent in fixture", name=fullname)
        return None

sys.meta_path.insert(0, WithoutSqliteVec())
""",
        encoding="utf-8",
    )
