"""Frozen check driver — Workstream V PR 3 (P2), AC1 (client import footprint).

Publication artifact for zaxbysauce/zmem issue (drafted 2026-11-14, anchor
93a8d30750703261fe2b0a39760124f14062b7be). Not part of the repository yet;
the PR adopts it (or an equivalent in-repo spec) as the frozen check.

Contract being frozen:
  WHEN an embedding worker is enabled via the opt-in mode and a client process
  consults the embedding availability surface (is_available /
  availability_status), THE SYSTEM SHALL answer WITHOUT importing any of
  onnxruntime / tokenizers / numpy into the client process.

Base leg (expected RED at 93a8d30): embeddings._check_available imports
onnxruntime (skills/memory/scripts/embeddings.py:384) on every availability
consult, so the heavy modules land in sys.modules and the assertion fails.

Deterministic preconditions: onnxruntime, tokenizers and numpy must be
importable in the probe interpreter — otherwise this probe CANNOT
discriminate and must fail closed with PRECONDITION-FAIL (it never passes
vacuously). No network, no model files, no real store.
"""

import os
import sys
import tempfile

REPO = os.path.dirname(os.path.abspath(__file__))  # drivers/ dir is NOT the repo root
# The driver is invoked from the repository root; scripts live under skills/memory/scripts.
SCRIPTS = os.path.join(os.getcwd(), "skills", "memory", "scripts")
if not os.path.isfile(os.path.join(SCRIPTS, "embeddings.py")):
    print("PRECONDITION-FAIL: run from the zmem repository root "
          "(skills/memory/scripts/embeddings.py not found)")
    sys.exit(3)

tmp = tempfile.mkdtemp(prefix="zmem-drv-v-p2-")
os.environ["ZMEM_STORE"] = os.path.join(tmp, "store.sqlite")
os.environ["ZMEM_DATA"] = tmp
# Opt into the worker mode this AC freezes. At base this variable is unknown
# code (no reader), so base behavior is exactly today's local path.
os.environ["ZMEM_EMBEDDING_WORKER"] = "1"

for mod in ("onnxruntime", "tokenizers", "numpy"):
    if mod in sys.modules:
        print(f"PRECONDITION-FAIL: {mod} already imported before the probe ran")
        sys.exit(3)

sys.path.insert(0, SCRIPTS)
import embeddings  # noqa: E402  (lightweight: module body imports nothing heavy)

for mod in ("onnxruntime", "tokenizers", "numpy"):
    if mod in sys.modules:
        print(f"PRECONDITION-FAIL: importing embeddings already pulled {mod}")
        sys.exit(3)

ok = embeddings.is_available()
status = embeddings.availability_status()

heavy = [m for m in ("onnxruntime", "tokenizers", "numpy") if m in sys.modules]
if heavy:
    print("DRIVER-RED: is_available()/availability_status() imported heavy "
          f"modules in worker mode: {', '.join(heavy)} "
          f"(is_available={ok}, status={status!r})")
    sys.exit(1)

print("DRIVER-GREEN: worker-mode availability answered without "
      "onnxruntime/tokenizers/numpy imports "
      f"(is_available={ok}, status={status!r})")
sys.exit(0)
