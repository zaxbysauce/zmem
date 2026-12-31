"""Loader for the shared CLAUDE_CONFIG_DIR case table (fixtures JSON)."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

CASES = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "claude_config_dir_cases.json")
    .read_text(encoding="utf-8")
)["cases"]


@contextlib.contextmanager
def case_env(case: dict):
    """Build one case's tree and environment; yield its temp root."""
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="zmem-ccd-")))
    previous = os.getcwd()
    try:
        for relative in ["home", "cwd", *case["dirs"]]:
            (root / relative).mkdir(parents=True, exist_ok=True)
        for relative in case.get("files", []):
            (root / relative).write_text("x", encoding="utf-8")
        with mock.patch.dict(os.environ):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            os.environ.pop("ZMEM_SKILLS_DIRS", None)
            os.environ["HOME"] = os.environ["USERPROFILE"] = str(root / "home")
            if case["value"] is not None:
                os.environ["CLAUDE_CONFIG_DIR"] = case["value"].replace(
                    "{ROOT}", str(root))
            os.chdir(root / "cwd")
            try:
                yield root
            finally:
                os.chdir(previous)
    finally:
        shutil.rmtree(root, ignore_errors=True)
