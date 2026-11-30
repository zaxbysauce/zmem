"""Single-process temporal-isolation canary (issue #389 item 4, collated
trace 248-389-temporal-asof-integrity).

Runs each related group of temporal or env-writing tests together twice,
reverses its module order on the second run, and fails on any nonzero exit.
The driver-level env below pins the
IMPORT-FROZEN constants (the first storelib import in the process freezes
them regardless of module order): the shared store path, the shared link
threshold, and model-absence. ZMEM_EMBED_PROFILE is deliberately NOT
pinned here — the profile is resolved per call (embed_profiles.
resolve_active_profile), and the profile-sensitive classes pin it in
setUpClass with addClassCleanup restoration.

pytest-randomly is disabled (-p no:randomly) so the two orders are the
deliberate ones the contract names.

Run: python tests/run_temporal_isolation_canary.py
(NOT named test_* — CI's per-file loop must not pick it up; the CI
single-process canary lane invokes this file directly.)
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

TEMPORAL_MODULES = [
    "tests/test_temporal.py",
    "tests/test_graph_seed_arm.py",
    "tests/test_score_composition.py",
    "tests/test_explain_per_lane.py",
    "tests/test_explain_recall.py",
    "tests/test_dataset.py",
    # NOT tests/test_subject_dedup_contract.py: its five real-model legs
    # are pytest-FAILING DIAGNOSTICS on a model-absent lane BY THE MODULE'S
    # OWN CONTRACT (green only where ~/.zmem/models or
    # ZMEM_TEST_REAL_MODELS_DIR provides the pinned minilm — the dedicated
    # test-real-model CI job). The one-process isolation contract does not
    # cover it; its env hygiene is exercised by the main per-file lane.
]

AUDIT_SUBPROCESS_MODULES = [
    # These frozen acceptance fixtures each replace the process's guard
    # paths at import and run their actual store work in isolated children.
    # Exercise them together in both orders without replacing the shared
    # in-process store pins needed by the temporal modules below.
    "tests/test_audit_tool_gate.py",
    "tests/test_audit_selection_policy.py",
    "tests/test_obligations.py",
    "tests/test_session_receipt.py",
]

ENV_WRITING_MODULES = [
    # PR #525 (round-1 F-8 test-infrastructure-11): the store-integrity
    # suites pin ZMEM_STORE/ZMEM_DATA at import — covered by the
    # one-process isolation contract like the other env-writing modules.
    # (An interim exclusion existed while the supp file's teardown wiped
    # co-runners' import-time env via os.environ.clear(); the closeout
    # critic diagnosed it to a two-file repro and the teardown now
    # restores only the keys this module pins. ISOLATION-CANARY: PASS at
    # 29 modules.)
    "tests/test_followup_n11.py",
    "tests/test_followup_n493_supp.py",
    "tests/test_hermes_config.py",
    "tests/test_hermes_config_feedback.py",
    "tests/test_hermes_convention_order.py",
    "tests/test_hermes_evidence.py",
    "tests/test_hermes_evidence_feedback.py",
    "tests/test_hermes_hooks.py",
    "tests/test_hermes_mcp_transport_reason.py",
    "tests/test_hermes_native.py",
    "tests/test_hermes_prefetch.py",
    "tests/test_hermes_prefetch_fb.py",
    "tests/test_hermes_transport.py",
    "tests/test_hermes_transport_executor.py",
    "tests/test_tasktext_adapter_guards.py",
    "tests/test_tasktext_bundle_pins.py",
    "tests/test_tasktext_consume_guards.py",
    "tests/test_tasktext_correlation.py",
    "tests/test_tasktext_correlation_supp.py",
    "tests/test_tasktext_fleet_grant.py",
    "tests/test_tasktext_hub_argv.py",
    # FC-5 (issue #389): the two NEW #389 test files also carry module-level
    # os.environ writes (each now paired with an addModuleCleanup restore).
    "tests/test_prompt_timestamp_threading.py",
    "tests/test_temporal_projection.py",
]

PYTEST_MODULES = TEMPORAL_MODULES + ENV_WRITING_MODULES
# PR #458 review RP-3: sized to FIRE inside the CI job's timeout-minutes:
# 20 (green runs measure ~4-7 min/order locally; a hung order must produce
# this canary's own FAIL diagnostic, not an opaque runner kill).
TIMEOUT_S = 540
TAIL_LINES = 60


def _run_order(label: str, modules: list[str], scratch: str) -> int:
    env = os.environ.copy()
    # Driver-level pins for IMPORT-FROZEN constants (before any test module
    # import): shared store path + shared threshold + model absence.
    env["ZMEM_STORE"] = os.path.join(scratch, "store.sqlite")
    env["ZMEM_DATA"] = scratch
    env["ZMEM_LINK_THRESHOLD"] = "1.01"
    env["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
    env["ZMEM_MODELS_DIR"] = os.path.join(scratch, "no-models")
    env.pop("ZMEM_TEST_NOW", None)      # no frozen clock
    env.pop("ZMEM_EMBED_PROFILE", None)  # per-class, call-time
    env["PYTHONUTF8"] = "1"

    cmd = [sys.executable, "-X", "utf8", "-m", "pytest",
           "-p", "no:randomly", "-q", "--no-header", *modules]
    print(f"[canary:{label}] {len(modules)} modules, timeout {TIMEOUT_S}s")
    try:
        proc = subprocess.run(
            cmd, cwd=str(REPO_ROOT), env=env, capture_output=True,
            text=True, timeout=TIMEOUT_S, errors="replace")
    except subprocess.TimeoutExpired:
        print(f"[canary:{label}] FAIL: exceeded {TIMEOUT_S}s")
        return 1
    tail = "\n".join((proc.stdout or "").splitlines()[-TAIL_LINES:])
    print(f"[canary:{label}] pytest rc={proc.returncode}")
    if proc.returncode != 0:
        print(f"[canary:{label}] pytest tail (last {TAIL_LINES} lines):")
        print(tail)
    return proc.returncode


def main() -> int:
    # PR #458 review CUBIC-10: a declared module that is missing from the
    # tree is a FAIL, never a silent skip — the canary cannot report
    # success with reduced coverage after a rename/removal.  (The trace
    # probe keeps a skip lane for its pre-implementation base leg; this
    # committed runner pins the shipped contract.)
    missing = [m for m in PYTEST_MODULES + AUDIT_SUBPROCESS_MODULES
               if not (REPO_ROOT / m).is_file()]
    if missing:
        print(f"[canary] FAIL: declared modules absent from the tree: "
              f"{missing}")
        return 1
    modules = list(PYTEST_MODULES)
    if not modules:
        print("[canary] FAIL: no modules resolved")
        return 1

    scratch = tempfile.mkdtemp(prefix="zmem-isolation-canary-")
    orders = [("order-A", modules), ("order-B", list(reversed(modules))),
              ("audit-A", AUDIT_SUBPROCESS_MODULES),
              ("audit-B", list(reversed(AUDIT_SUBPROCESS_MODULES)))]
    results = [_run_order(label, order, scratch) for label, order in orders]
    ok = all(result == 0 for result in results)
    print("ISOLATION-CANARY:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
