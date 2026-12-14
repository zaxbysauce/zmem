"""Isolated public CLI driver for the product write contracts."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


STORE = Path(__file__).resolve().parents[1] / "skills/memory/scripts/store.py"
NS = "project:product-write-fixture"
# Leave room for cold imports on contended CI runners.
CLI_TIMEOUT_S = 30


@pytest.fixture
def cli(tmp_path):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("ZMEM_")
           and k not in ("ZCODE_PLUGIN_DATA", "CLAUDE_PLUGIN_DATA")}
    env.update(ZMEM_STORE=str(tmp_path / "store.sqlite"),
               ZMEM_DATA=str(tmp_path), HOME=str(tmp_path),
               USERPROFILE=str(tmp_path), ZMEM_EMBED_PROFILE="fake",
               ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_WRITE_EMBEDDING_WORKER="0",
               ZMEM_AUTO_REKEY="0", PYTHONIOENCODING="utf-8")

    def run(*args, expected=0, parse=True, candidate=None):
        # Each executable sees only this fixture's short synthetic values.
        # R640 enforces the outer job and log limits. Command scratch lives
        # in pytest's disposable directory.
        stdout, stderr = tmp_path / "stdout", tmp_path / "stderr"
        entry = [str(STORE)]
        if candidate is not None:
            # Model the ranked-vector input deterministically, even on runners
            # built without sqlite-vec. The CLI and the final keeper decision
            # still execute against the disposable SQLite database.
            entry = ["-c", """
import sys
import sqlite3
sys.path.insert(0, sys.argv.pop(1))
candidate_id = sys.argv.pop(1)
from storelib import cli, write
def detector(conn, content, namespace, **kwargs):
    row = conn.execute(
        'SELECT * FROM memory WHERE id=? AND namespace=? AND superseded_at IS NULL',
        (candidate_id, namespace),
    ).fetchone()
    return row, 1.0, None
write._detect_duplicate = detector
cli.main()
""", str(STORE.parent), candidate]
        with stdout.open("wb") as out, stderr.open("wb") as err:
            result = subprocess.run(
                [sys.executable, "-X", "utf8", *entry, *args],
                stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                env=env, timeout=CLI_TIMEOUT_S,
            )
        assert stdout.stat().st_size < 32768
        assert stderr.stat().st_size < 32768
        message = stderr.read_text(encoding="utf-8")
        assert result.returncode == expected, message
        return (json.loads(stdout.read_text(encoding="utf-8")) if parse else None,
                message)

    run("init", parse=False)
    return run


def add(cli, content, *args, candidate=None, include_outcome=True):
    receipt = ("--include-outcome",) if include_outcome else ()
    return cli("add", "--namespace", NS, "--type", "fact", "--content", content,
               "--signal", "test", "--json", *receipt, *args, candidate=candidate)[0]
