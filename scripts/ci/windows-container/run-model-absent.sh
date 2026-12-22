#!/usr/bin/env bash
# Exact command inventory from the existing native Windows CI test job.
# Model/embedding files delegated by that job run in their authoritative lanes.
set -euo pipefail
export ZMEM_MODEL_AUTODOWNLOAD=0 PYTHONUTF8=1 RUNNER_TEMP=C:/t
export PATH="/c/Python:/c/Tools/node:$PATH"
cd /c/src

if (( $# > 1 )); then
  echo 'Expected one model-absent entrypoint' >&2
  exit 2
fi
entrypoint="${1-all}"
case "$entrypoint" in
  all|pre-post) python_shard=-1 ;;
  python-1) python_shard=0 ;;
  python-2) python_shard=1 ;;
  python-3) python_shard=2 ;;
  *)
    echo "Unknown model-absent entrypoint: $entrypoint" >&2
    exit 2
    ;;
esac

printf '\n=== Confirm model is absent (sanity check for the degraded-mode guarantee) ===\n'
(
if [ -f skills/memory/models/minilm.onnx ]; then
  echo "::error::minilm.onnx should be gitignored and absent in a fresh checkout"
  exit 1
fi
echo "minilm.onnx absent, as expected — suites must pass in degraded mode."
)

printf '\n=== Fetch pinned provenance base (knowledge policy hooks) ===\n'
(
# test_knowledge_policy_hooks.py pins BASE_REF 5bee7e69 (the PR1
# base builder) and self-skips its provenance check when that git
# object is unreachable on the shallow checkout (round-3 FB-026).
# Fetch the exact commit so provenance RUNS in CI instead of
# silently skipping.
# --depth=1 would make a full checkout shallow again and skip the full-clone guard.
git fetch --no-tags origin 5bee7e6909cf4e2af98eb6903141f0fc5fbf436d
)

if [[ "$entrypoint" == all || "$entrypoint" == pre-post ]]; then
if [ "${GITHUB_EVENT_NAME:-}" = pull_request ]; then

printf '\n=== Work-PR version and release automation guards ===\n'
(
set -euo pipefail
BASE="${GITHUB_BASE_SHA}"
if [[ "$(git rev-parse --is-shallow-repository)" == "true" ]]; then
  git fetch --no-tags --unshallow origin
fi
git cat-file -e "$BASE^{commit}" 2>/dev/null || git fetch --no-tags origin "$BASE"
# Parse outside the conditional so invalid labels fail the guard closed.
pending_label="$(python - <<'PY'
import json
import os

labels = json.loads(os.environ["PR_LABELS_JSON"])
if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
    raise SystemExit("PR_LABELS_JSON must be a list of strings")
print("true" if "autorelease: pending" in labels else "false")
PY
)"
app_pending="false"
if [[ -n "$RELEASE_APP_BOT_ID" && "$PR_AUTHOR_ID" == "$RELEASE_APP_BOT_ID" && "$pending_label" == "true" ]]; then
  app_pending="true"
fi
if [[ "$app_pending" == "true" ]]; then
  python scripts/check_work_pr_no_bump.py --base "$BASE" --label-exempt
else
  python scripts/check_work_pr_no_bump.py --base "$BASE"
fi
# Release Please's version guard runs on every PR after label handling.
python scripts/check_release_please_pr.py \
  --base "$BASE" \
  --author-id "$PR_AUTHOR_ID" \
  --app-bot-id "$RELEASE_APP_BOT_ID" \
  --labels-json "$PR_LABELS_JSON"
if [[ "$app_pending" == "true" ]]; then
  if [[ "$(git rev-parse --is-shallow-repository)" == "true" ]]; then
    git fetch --no-tags --unshallow origin
  fi
  python -m scripts.release_candidates --verify-pr-evidence "$BASE"
fi
)

fi

printf '\n=== MCP tool suites (skipped=0 gate) ===\n'
(
set -e
out="$(python -m unittest -v tests/test_session_tools.py tests/test_mcp_server.py tests/test_evidence_association.py tests/test_hermes_mcp_transport_reason.py tests/test_transport_reason_matrix.py 2>&1)" || {
  printf '%s\n' "$out"
  exit 1
}
printf '%s\n' "$out"
if printf '%s\n' "$out" | grep -Eq 'skipped=[1-9]'; then
  echo "::error::MCP suites reported skips — the mcp dependency must be installed and exercised on every matrix leg (issue #159)"
  exit 1
fi
echo "mcp suites green; skipped=0"
)

printf '\n=== Product recall and response-budget MCP contracts (no skips) ===\n'
(
set -euo pipefail
junit_xml="$RUNNER_TEMP/issue-620-product-budget.xml"
trap 'rm -f "$junit_xml"' EXIT
python -X utf8 -m pytest --disable-plugin-autoload --noconftest -p no:cacheprovider -q --tb=short --junitxml="$junit_xml" tests/test_product_budget.py tests/test_product_budget_rollout.py tests/test_product_lanes.py
python - "$junit_xml" <<'PY'
import sys
import xml.etree.ElementTree as ET

root = ET.parse(sys.argv[1]).getroot()
skipped = sum(int(suite.get("skipped", "0")) for suite in root.iter("testsuite"))
print(f"skipped={skipped}")
if skipped:
    raise SystemExit("product recall and response-budget suites must not skip")
PY
)

printf '\n=== MCP hello-handshake checks (skip-guarded) ===\n'
(
set -e
out="$(python tests/test_t06_hello.py 2>&1)" || {
  printf '%s\n' "$out"
  exit 1
}
printf '%s\n' "$out"
if printf '%s\n' "$out" | grep -Eq '^SKIP:'; then
  echo "::error::tests/test_t06_hello.py skipped — the mcp dependency must be installed and exercised on every matrix leg (issues #159/#285)"
  exit 1
fi
out="$(python tests/test_t06_hello_fb.py 2>&1)" || {
  printf '%s\n' "$out"
  exit 1
}
printf '%s\n' "$out"
if printf '%s\n' "$out" | grep -Eq '^SKIP:'; then
  echo "::error::tests/test_t06_hello_fb.py skipped — the mcp dependency must be installed and exercised on every matrix leg (issues #159/#285)"
  exit 1
fi
echo "t06 hello-handshake checks green (base + feedback)"
)

printf '\n=== MCP deadline checks (skip-guarded) ===\n'
(
set -e
out="$(python tests/test_t07_deadline.py 2>&1)" || {
  printf '%s' "$out"
  exit 1
}
printf '%s' "$out"
out2="$(python tests/test_t07_deadline_supp.py 2>&1)" || {
  printf '%s' "$out2"
  exit 1
}
printf '%s' "$out2"
if printf '%s' "$out" | grep -Eq '^SKIP:' || printf '%s' "$out2" | grep -Eq '^SKIP:'; then
  echo "::error::t07 deadline checks skipped — the mcp dependency must be installed and exercised on every matrix leg (issues #159/#286)"
  exit 1
fi
echo "t07 deadline checks green (frozen + supp)"
)

printf '\n=== Fleet broker checks (skip-guarded) ===\n'
(
set -e
out="$(python tests/test_t08_broker_events.py 2>&1)" || {
  printf '%s\n' "$out"
  exit 1
}
printf '%s\n' "$out"
if [ -f tests/test_t08_broker_supp.py ]; then
  out2="$(python tests/test_t08_broker_supp.py 2>&1)" || {
    printf '%s\n' "$out2"
    exit 1
  }
  printf '%s\n' "$out2"
else
  out2=""
fi
if printf '%s\n' "$out" | grep -Eq '^SKIP:' || printf '%s\n' "$out2" | grep -Eq '^SKIP:'; then
  echo "::error::t08 broker checks skipped — the mcp dependency must be installed and exercised on every matrix leg (issues #159/#287)"
  exit 1
fi
echo "t08 broker python checks green (frozen + supp)"
)

printf '\n=== Fleet op-queue checks (skip-guarded) ===\n'
(
set -e
out="$(python tests/test_t09_op_queue.py 2>&1)" || {
  printf '%s\n' "$out"
  exit 1
}
printf '%s\n' "$out"
if [ -f tests/test_t09_op_queue_supp.py ]; then
  out2="$(python tests/test_t09_op_queue_supp.py 2>&1)" || {
    printf '%s\n' "$out2"
    exit 1
  }
  printf '%s\n' "$out2"
else
  out2=""
fi
if printf '%s\n' "$out" | grep -Eq '^SKIP:' || printf '%s\n' "$out2" | grep -Eq '^SKIP:'; then
  echo "::error::t09 op-queue checks skipped — the mcp dependency must be installed and exercised on every matrix leg (issues #159/#288)"
  exit 1
fi
echo "t09 op-queue checks green (frozen + supp)"
)

printf '\n=== Fleet operator checks (skip-guarded) ===\n'
(
set -e
python -c "import mcp" || {
  echo "::error::t12: the mcp dependency is not importable on this leg (issues #159/#291)"
  exit 1
}
out="$(python tests/test_t12_fleet_ops.py 2>&1)" || {
  printf '%s\n' "$out"
  exit 1
}
printf '%s\n' "$out"
out2="$(python tests/test_t12_fleet_ops_supp.py 2>&1)" || {
  printf '%s\n' "$out2"
  exit 1
}
printf '%s\n' "$out2"
nonsanctioned="$(printf '%s\n%s\n' "$out" "$out2" | grep -E '^SKIP:' | grep -v '^SKIP: test_installer_statics' || true)"
if [ -n "$nonsanctioned" ]; then
  printf '%s\n' "$nonsanctioned"
  echo "::error::t12 fleet operator checks skipped - the mcp dependency must be exercised on every matrix leg (issues #159/#291)"
  exit 1
fi
out3="$(python tests/test_t12_map_perms.py 2>&1)" || {
  printf '%s\n' "$out3"
  echo "::error::t12 map-permission driver (doctor leg) failed - the fleet-principal lane must fail an over-permissive map on every matrix leg (issue #406)"
  exit 1
}
printf '%s\n' "$out3"
out4="$(python tests/test_t12_map_perms.py --hub-refusal 2>&1)" || {
  printf '%s\n' "$out4"
  echo "::error::t12 map-permission driver (hub refusal leg) failed - the hub must refuse an over-permissive map at load and reload on every matrix leg (issue #406)"
  exit 1
}
printf '%s\n' "$out4"
for t in test_doctor_fleet_checks_present \
         test_hello_real_transport_401_is_a_failure \
         test_broker_credential_file_resolves_through_transport \
         test_hermes_store_config_refusal_propagates; do
  if ! printf '%s\n%s\n' "$out" "$out2" | grep -q "^PASS $t\$"; then
    echo "::error::t12 fleet operator checks: '$t' did not PASS (issues #159/#291)"
    exit 1
  fi
done
echo "t12 fleet operator checks green (frozen + supp)"
)

printf '\n=== Verify vector preparation precedes SQLite writes ===\n'
(
export ZMEM_EMBEDDING_WORKER=0
export ZMEM_WRITE_EMBEDDING_WORKER=0
python -X utf8 tests/frozen/run_v_p3a_embed_outside_tx.py
)

printf '\n=== Product capability, delivery, and Hermes ACK contracts ===\n'
(
python -X utf8 -m pytest --disable-plugin-autoload --noconftest -p no:cacheprovider -q --tb=short tests/test_product_capability.py::test_advertise tests/test_product_capability.py::test_retry tests/test_product_capability.py::test_compat tests/test_product_delivery.py::test_states tests/test_product_delivery.py::test_confirm tests/test_product_delivery.py::test_explain tests/test_product_delivery.py::test_delivery_cli_validation_and_missing_support tests/test_product_hermes.py::test_modes tests/test_product_hermes.py::test_local tests/test_product_hermes.py::test_remote
)
fi

if [[ "$entrypoint" != pre-post ]]; then
printf '\n=== Run Python test suites ===\n'
(
set -uo pipefail
# Aggregate, don't fail-fast: a `set -e` loop stops at the first
# failing file and masks every later suite (round-3 FB-019). Run
# ALL suites, then fail once with the full list.
failed=0
failed_list=""
source scripts/ci/paired.sh || exit 1
paired_start /c/evidence/paired "$entrypoint" || exit 1
# Match paired.py sorting without changing the test processes' locale.
paired_glob() {
  local LC_ALL=C
  python_files=(tests/test_*.py)
}
paired_glob
python_file_index=0
python_selected=0
for f in "${python_files[@]}"; do
  if [[ ! -f "$f" ]]; then
    echo '::error::The Python test inventory is empty'
    exit 1
  fi
  index=$python_file_index
  python_file_index=$((python_file_index + 1))
  if (( python_shard >= 0 && index % 3 != python_shard )); then
    continue
  fi
  python_selected=$((python_selected + 1))
  if [ "$f" = "tests/test_product_lanes.py" ]; then
    echo "=== $f (runs in the skip-free product recall MCP step) ==="
    continue
  fi
  # Issue #77: the sqlite-vec smoke test has NO skip guard — it needs
  # the embedding requirements and is exercised by the dedicated
  # test-embeddings job, not this model-absent loop.
  if [ "$f" = "tests/test_embeddings_ci.py" ]; then
    echo "=== $f (skipped here: dependency-enforcing smoke test runs in test-embeddings) ==="
    continue
  fi
  # These frozen worker-footprint probes require the ML runtime to
  # be importable; their authoritative run is in test-embeddings.
  if [ "$f" = "tests/test_worker_client_footprint.py" ]; then
    echo "=== $f (runs in test-embeddings with ML dependencies) ==="
    continue
  fi
  # Issue #473 byte-parity gate: model-dependent by design — its
  # class-level SkipTest on a model-absent runner reports "Ran 0
  # tests", which this loop's zero-tests gate correctly treats as
  # a no-op. The authoritative run is the test-real-model job
  # (provisioned model), where the gate runs for real.
  if [ "$f" = "tests/test_real_model_byte_parity.py" ]; then
    echo "=== $f (skipped here: model-dependent parity gate runs in test-real-model) ==="
    continue
  fi
  # The required test-real-model job runs all seven frozen #376
  # cases with a checksum-verified model. This matrix has no model.
  if [ "$f" = "tests/test_subject_dedup_contract.py" ]; then
    echo "=== $f (runs in test-real-model with pinned model bytes) ==="
    continue
  fi
  # Issue #558: provider-level deadline/fallback control-flow tests
  # drive the real run_local pipeline and need numpy + the runtime
  # seam; their authoritative run is the provisioned managed-provider
  # lane in test-embeddings (named-file list below).
  if [ "$f" = "tests/test_managed_provider_deadline_fallback.py" ]; then
    echo "=== $f (runs in test-embeddings managed-provider lane with embedding dependencies) ==="
    continue
  fi
  # (Issue #256 gate removed: #180 landed, so the full
  # test_q02_passive_secret_withhold.py file — AC6 class included —
  # runs in this loop.)
  echo "=== $f ==="
  log="$(mktemp)"
  command=(python "$f")
  if [[ ${paired_inventory[$f]:-} ]]; then
    command=(python scripts/ci/paired_run.py "$log.runner" "$f")
    if [[ $f != tests/test_installer_e2e.py ]]; then command+=(-v); fi
  fi
  case "$f" in
    tests/test_final_critic_fixes.py|tests/test_global_union.py|tests/test_model_fallback.py|tests/test_subject_dedup_supp.py)
      # Keep the original model-absent invocation in addition to the provisioned proof.
      if ! python "$f" -v; then
        failed=1; failed_list="$failed_list $f(model-absent)"
      fi
      command=(python scripts/ci/paired_models.py "$log.runner" "$f")
      ;;
    tests/test_release_prep_evidence.py)
      command+=(-vv -rs)  # Preserve the direct pytest entrypoint and report node IDs.
      ;;
    tests/test_source_hermes_default.py)
      # Match test-source-hermes. Keep provider bytes and deps outside the
      # project; expose the provider only to this file on its assigned shard.
      provider="$(mktemp -d)"
      provider_ref=00373b537616c96e0ca604b831890a113df07ac0
      git init -q "$provider"
      GIT_TERMINAL_PROMPT=0 git -C "$provider" -c credential.helper= fetch --quiet --no-tags --depth=1 \
        https://github.com/NousResearch/hermes-agent.git "$provider_ref"
      test "$(git -C "$provider" rev-parse FETCH_HEAD)" = "$provider_ref"
      git -C "$provider" -c core.longpaths=true checkout --quiet FETCH_HEAD -- ':(top,glob)*.py' agent hermes_cli tools pm
      python -m pip install --disable-pip-version-check --no-cache-dir --target "$provider" 'ruamel.yaml==0.18.16'
      provider_native="$(python -c 'import os,sys; print(os.path.abspath(sys.argv[1]), end="")' "$provider")"
      command=(env "ZMEM_TEST_HERMES_PROVIDER_ROOT=$provider_native" "${command[@]}")
      ;;
    tests/test_open_path_*.py|tests/test_recall_hook_lock_wait_budget.py|tests/test_schema_lock_release_loud.py|tests/test_audit_capture_route.py|tests/test_audit_feedback_authority.py|tests/test_fallback_interprocess_lease.py|tests/test_vector_failure_matrix.py|tests/test_reservation_incarnation.py|tests/test_broker_ack_output.py)
      command=(python -X utf8 -m pytest -vv -rs "$f")
      ;;
    tests/test_product_fold.py|tests/test_add_outcome_compat.py|tests/test_add_outcome_adapters.py)
      command=(python -X utf8 -m pytest -vv -rs "$f")
      ;;
  esac
  status=0
  "${command[@]}" 2>&1 | tee "$log" || status=$?
  if (( status == 0 )); then
    # Executed-count gate (fail-closed): a suite that reports
    # "Ran 0 tests" — a collection bomb, a silent no-op, or a
    # class-level SkipTest — is an ERROR, not a green run.
    # Dependency-dependent suites must be skipped by path (see the
    # exclusions above) or provisioned, never left to skip silently.
    if grep -Eq '^Ran 0 tests' "$log"; then
      echo "::error::$f ran zero tests (collection failure or no-op)"
      failed=1; failed_list="$failed_list $f(zero-tests)"
    fi
    case "$f" in
      tests/test_source_hermes_default.py)
        if ! grep -Eq '^Ran ([5-9]|[1-9][0-9]+) tests in ' "$log" || ! grep -Eq '^OK[[:space:]]*$' "$log" || grep -Eq 'skipped=[1-9]' "$log"; then
          echo "::error::$f requires at least five executed provider checks and zero skips"
          failed=1; failed_list="$failed_list $f(provider-coverage)"
        fi
        ;;
      tests/test_audit_capture_route.py|tests/test_audit_feedback_authority.py|tests/test_product_fold.py|tests/test_add_outcome_compat.py|tests/test_add_outcome_adapters.py)
        if grep -Eq '[1-9][0-9]* skipped' "$log"; then
          echo "::error::$f skipped an acceptance check"
          failed=1; failed_list="$failed_list $f(skipped)"
        fi
        ;;
    esac
    # Zero-skip gate for the three knowledge policy suites
    # (round-3 FB-026): the pinned dsh runtime IS installed in this
    # job, so every policy leg must RUN — a skip here is a silent
    # coverage hole, not an environment pass.
    case "$f" in
      tests/test_knowledge_policy.py|tests/test_knowledge_policy_hooks.py|tests/test_knowledge_policy_native.py)
        if grep -Eq 'skipped=[1-9]' "$log"; then
          echo "::error::$f reported skipped tests — policy suites must run with zero skips in CI"
          failed=1; failed_list="$failed_list $f(skips)"
        fi
        ;;
    esac
  else
    echo "::error::$f failed"
    failed=1; failed_list="$failed_list $f"
  fi
  # Keep complete verbose records (including multiline descriptions) outside
  # the rotating Docker log. No exclusion is authorized without Linux proof.
  if grep -Eq '^(OK|FAILED) \(.*skipped=[1-9]|[1-9][0-9]* skipped([,[:space:]]|=[1-9]|$)|\.\.\. skipped | SKIPPED( |$)|^SKIP(PED)?([:[:space:]]|$)' "$log"; then
    paired_save "$f" "$log" "$status" || exit 1
    # Only a reviewed, successful runner receipt may await the mandatory
    # same-attempt comparison. Standalone runs retain the zero-skip gate.
    if [[ $status == 0 && $python_shard -ge 0 && ${paired_inventory[$f]:-} &&
          ${ZMEM_PAIRED_GATE:-} == "$GITHUB_RUN_ID:$GITHUB_RUN_ATTEMPT" ]] &&
       python scripts/ci/paired.py --pending "$paired_dir/${f##*/}.log"; then
      echo "$f: reviewed skips pending Linux proof"
    else
      echo "::error::$f reported unproven skips"
      failed=1; failed_list="$failed_list $f(unproven-skips)"
    fi
  elif [[ ${paired_inventory[$f]:-} ]]; then
    paired_save "$f" "$log" "$status" || exit 1
  fi
  rm -f "$log"
done
paired_end "$failed" || exit 1
if (( python_selected == 0 )); then
  echo "::error::No Python test files assigned to $entrypoint"
  exit 1
fi
printf '[coverage] %s selected %d of %d Python inventory files\n' "$entrypoint" "$python_selected" "$python_file_index"
if [ "$failed" -ne 0 ]; then
  echo "::error::failing suites:$failed_list"
  exit 1
fi
)
fi

if [[ "$entrypoint" == all || "$entrypoint" == pre-post ]]; then
printf '\n=== Host injection canary (self-test) ===\n'
(
set -e
python scripts/host_canary.py --host claude --self-test
python scripts/host_canary.py --host codex --self-test
)

if [ "${GITHUB_EVENT_NAME:-}" = pull_request ]; then

printf '\n=== Manifest freshness (release gate) ===\n'
(
git fetch --tags --depth=1 origin +refs/heads/main:refs/remotes/origin/main
python scripts/release_gate.py --check-manifest-freshness --base origin/main
)

fi

if [ "${GITHUB_EVENT_NAME:-}" = push ] && [ "${GITHUB_REF:-}" = refs/heads/main ]; then

printf '\n=== Release drift gate (main pushes only) ===\n'
(
python scripts/release_gate.py --check-unreleased-drift
)

fi

printf '\n=== Run offline eval (model-absent, fake profile) ===\n'
(
export ZMEM_EMBED_PROFILE=fake
set -e
python scripts/eval_runner.py --store .eval-tmp/store.sqlite --gold eval/gold.jsonl --json-out .eval-tmp/eval-results.json
)

printf '\n=== Run deterministic replay audit ===\n'
(
set -e
mkdir -p .eval-tmp
python scripts/eval_replay.py \
  --store tests/fixtures/replay/store.sqlite \
  --log tests/fixtures/replay/decisions.log \
  --days 30 \
  --compare-baseline eval/baseline-replay.json \
  --json-out .eval-tmp/replay-results.json
)

printf '\n=== Run injection eval (model-absent, fake profile) ===\n'
(
export ZMEM_EMBED_PROFILE=fake
set -e
python scripts/eval_inject_runner.py --store .eval-tmp/store.sqlite --gold eval/injection_gold.jsonl --json-out .eval-tmp/eval-inject-results.json
)

printf '\n=== Run counterfactual stub replay and verify oracle bytes ===\n'
(
set -e
scratch="$(mktemp -d)"
export ZMEM_STORE="$scratch/ambient.sqlite" ZMEM_DATA="$scratch" \
  ZMEM_MODELS_DIR="$scratch/missing-models" ZMEM_MODEL_AUTODOWNLOAD=0 \
  ZMEM_EMBED_PROFILE=fake ZMEM_TEST_NOW=2026-06-01T00:00:00Z PYTHONUTF8=1
python scripts/eval_counterfactual.py \
  --tasks tests/fixtures/counterfactual/tasks.json \
  --store tests/fixtures/counterfactual/store.sqlite \
  --model-id recorded-stub-v1 \
  --json-out "$scratch/counterfactual.json"
cmp tests/fixtures/counterfactual/expected.json "$scratch/counterfactual.json"
)

printf '\n=== Validate counterfactual schema (Draft 2020-12) ===\n'
(
set -e
python -m json.tool eval/counterfactual-schema.json > /dev/null
python - <<'PY'
import json
import jsonschema
schema = json.load(open("eval/counterfactual-schema.json", encoding="utf-8"))
report = json.load(open("tests/fixtures/counterfactual/expected.json", encoding="utf-8"))
jsonschema.validate(report, schema)
print("counterfactual schema: OK")
PY
)

printf '\n=== Assert counterfactual real-model skip path ===\n'
(
set -e
scratch="$(mktemp -d)"
export ZMEM_STORE="$scratch/ambient.sqlite" ZMEM_DATA="$scratch" \
  ZMEM_MODELS_DIR="$scratch/missing-models" ZMEM_MODEL_AUTODOWNLOAD=0 PYTHONUTF8=1
output="$(python scripts/eval_counterfactual.py \
  --tasks tests/fixtures/counterfactual/tasks.json \
  --store tests/fixtures/counterfactual/store.sqlite \
  --model-id real-model-v1)"
printf '%s\n' "$output" | grep -Fx "SKIPPED: model calls disabled"
)

printf '\n=== Run Node test suites ===\n'
(
set -e
for f in tests/test_*.js tests/test_*.mjs; do
  echo "=== $f ==="
  node "$f"
done
)

mkdir -p /c/evidence
for report in .eval-tmp/eval-results.json .eval-tmp/replay-results.json .eval-tmp/eval-inject-results.json; do
  if [ -f "$report" ]; then cp "$report" /c/evidence/; fi
done
python - "$entrypoint" <<'PY'
import glob, hashlib, json, os, sys
entrypoint = sys.argv[1]
files = sorted(glob.glob('tests/test_*.py') + glob.glob('tests/test_*.js') + glob.glob('tests/test_*.mjs'))
receipt = {
    'suite': 'model-absent' if entrypoint == 'all' else 'model-absent-pre-post',
    'entrypoint': entrypoint,
    'status': 'passed',
    'native_exit_code': 0,
    'commit': os.environ.get('GITHUB_SHA', ''),
    'tracked_test_inventory_count': len(files),
    'tracked_test_inventory_sha256': hashlib.sha256('\n'.join(files).encode()).hexdigest(),
    'delegated_to_other_documented_lanes': [
        'tests/test_embeddings_ci.py',
        'tests/test_worker_client_footprint.py',
        'tests/test_real_model_byte_parity.py',
        'tests/test_subject_dedup_contract.py',
        'tests/test_managed_provider_deadline_fallback.py',
    ],
}
if entrypoint == 'pre-post':
    receipt['python_file_suite_lanes'] = [f'model-absent-python-{index}' for index in range(1, 4)]
with open('C:/evidence/model-absent-receipt.json', 'w', encoding='utf-8') as f:
    json.dump(receipt, f, indent=2, sort_keys=True); f.write('\n')
print(json.dumps(receipt, sort_keys=True))
PY
fi
