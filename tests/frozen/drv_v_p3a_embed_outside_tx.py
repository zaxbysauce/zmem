"""Frozen check driver — Workstream V PR 4 (P3a), AC1 (prepare outside the write transaction).

Publication artifact for zaxbysauce/zmem issue (drafted 2026-11-14, anchor
93a8d30750703261fe2b0a39760124f14062b7be). Not part of the repository yet;
the PR adopts it (or an equivalent in-repo spec) as the frozen check.

Contract being frozen:
  WHEN add_memory persists a row with embeddings active (fake profile), THE
  SYSTEM SHALL finish the content-vector preparation BEFORE the write
  transaction opens (no embedding work while conn.in_transaction).

Base leg (expected RED at 93a8d30): storelib/write.py opens BEGIN IMMEDIATE
at write.py:1704 and only then resolves the content embedding inside
_detect_duplicate (write.py:1033-1046 via call_detect_duplicate), so the
recorded in_transaction flag is True and the assertion fails.

Deterministic preconditions: the fake profile needs no model artifacts; a
scratch store is created under a temp dir. No network, no real store.
"""

import os
import sys
import tempfile

SCRIPTS = os.path.join(os.getcwd(), "skills", "memory", "scripts")
if not os.path.isfile(os.path.join(SCRIPTS, "storelib", "write.py")):
    print("PRECONDITION-FAIL: run from the zmem repository root "
          "(skills/memory/scripts/storelib/write.py not found)")
    sys.exit(3)

tmp = tempfile.mkdtemp(prefix="zmem-drv-v-p3a-")
os.environ["ZMEM_STORE"] = os.path.join(tmp, "store.sqlite")
os.environ["ZMEM_DATA"] = tmp
os.environ["ZMEM_EMBED_PROFILE"] = "fake"

sys.path.insert(0, SCRIPTS)
import embeddings  # noqa: E402
from storelib import schema  # noqa: E402
from storelib import write as write_mod  # noqa: E402

if not embeddings.is_available():
    print("PRECONDITION-FAIL: fake-profile embeddings unavailable")
    sys.exit(3)

# Create the scratch store through the CLI's own idempotent initializer so
# every migration lands exactly as on a real fresh install.
import subprocess  # noqa: E402
rc = subprocess.run(
    [sys.executable, "-X", "utf8", os.path.join(SCRIPTS, "store.py"), "init"],
    capture_output=True, text=True,
).returncode
if rc != 0:
    print(f"PRECONDITION-FAIL: store.py init failed on the scratch store (rc={rc})")
    sys.exit(3)

conn = schema.connect()

observed = []          # list of (phase, in_transaction)
_real_embed = embeddings.embed_text


def probing_embed(text):
    observed.append(("embed", conn.in_transaction))
    return _real_embed(text)


embeddings.embed_text = probing_embed

try:
    res = write_mod.add_memory(
        conn,
        namespace="project:drv-v-p3a-probe",
        type_="fact",
        content="workstream V probe row: embed-outside-transaction "
                + tmp[-8:],
        tags="probe",
        capture_mode="manual",
    )
finally:
    embeddings.embed_text = _real_embed

if not observed:
    print("DRIVER-INCONCLUSIVE: no embed_text call was observed — the probe "
          "cannot certify the contract on this path (expected at least one "
          "preparation call for a vector-required write)")
    sys.exit(2)

inside = [phase for phase, in_tx in observed if in_tx]
if inside:
    print(f"DRIVER-RED: {len(inside)} of {len(observed)} embed_text call(s) "
          "ran while the write transaction was open "
          f"(result={getattr(res, 'status', res)!r})")
    sys.exit(1)

print(f"DRIVER-GREEN: all {len(observed)} embed_text call(s) completed "
      "before the write transaction opened "
      f"(result={getattr(res, 'status', res)!r})")
sys.exit(0)
