"""Isolated helpers shared by the #584 retain cut acceptance checks."""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import os
import sys
import tempfile
from pathlib import Path

from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"

# Isolate any import-time initialization without leaking environment or scratch
# paths when a test runner imports these modules together.
with tempfile.TemporaryDirectory(prefix="zmem-retain-cut-") as scratch:
    with patch.dict(os.environ, {
        "ZMEM_STORE": os.path.join(scratch, "store.sqlite"),
        "ZMEM_DATA": scratch,
        "ZMEM_MODELS_DIR": os.path.join(scratch, "missing-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
    }):
        for key in ("ZMEM_AUTO_RETAIN", "ZMEM_CAPTURE", "ZMEM_INJECT", "ZMEM_REFLECT"):
            os.environ.pop(key, None)
        sys.path.insert(0, str(SCRIPTS))
        try:
            from storelib.retain import extract_candidates
        finally:
            sys.path.pop(0)


def candidates(text: str, *, kind: str | None = None):
    row = {
        "evidence_id": "retain-cut-1",
        "text": text,
        "timestamp": "2026-12-01T10:00:00Z",
        "session": "retain-cut-session",
        "namespace": "project:retain-cut",
        "host": "claude",
    }
    if kind is not None:
        row["kind"] = kind
    return extract_candidates([row])
