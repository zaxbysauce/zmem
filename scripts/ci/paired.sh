# Sourced only in the model-absent Python loop. Do not change shell options.
paired_start() {
  [[ $# == 3 ]] || return 1
  local lane=$2 mode=$3 head line
  [[ $mode == ci || $mode == standalone ]] || return 1
  [[ ${GITHUB_ACTIONS:-} != true || $mode == ci ]] || return 1
  if [[ $mode == ci ]]; then
    [[ ${GITHUB_SHA:-} =~ ^[0-9a-f]{40}$ &&
       ${GITHUB_RUN_ID:-} =~ ^[1-9][0-9]*$ &&
       ${GITHUB_RUN_ATTEMPT:-} =~ ^[1-9][0-9]*$ ]] || return 1
    head=$(git rev-parse --verify HEAD 2>/dev/null) || return 1
    [[ $head =~ ^[0-9a-f]{40}$ && $head == "$GITHUB_SHA" ]] || return 1
  fi
  paired_dir=$1
  declare -g paired_mode="$mode"
  mkdir "$paired_dir" || return 1
  if [[ $mode == ci ]]; then
    printf '%s %s %s %s\n' "$lane" "$head" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" > "$paired_dir/manifest" || return 1
  fi
  declare -gA paired_inventory=()
  while IFS= read -r line; do
    paired_inventory["${line%$'\r'}"]=1
  done < scripts/ci/paired-files.txt || return 1
  (( ${#paired_inventory[@]} > 0 ))
}

# Extra proof never replaces the original unprivileged, model-absent
# invocation or its executed-count gate. Preserve both logs on upload.
paired_absent() {
  local log="$paired_dir/absent/${1##*/}.log"
  mkdir -p "$paired_dir/absent" || return 1
  (set -o pipefail; python "$1" -v 2>&1 | tee "$log") || return 1
  grep -Eq '^Ran [1-9][0-9]* tests? in ' "$log" && ! grep -Eq '^Ran 0 tests' "$log"
}

# Supply the same pinned provider to both paired runners, only for this file.
paired_provider() (
  local provider provider_native ref=00373b537616c96e0ca604b831890a113df07ac0
  provider=$(mktemp -d) || exit 1
  git init -q "$provider" || exit 1
  GIT_TERMINAL_PROMPT=0 git -C "$provider" -c credential.helper= fetch --quiet --no-tags --depth=1 \
    https://github.com/NousResearch/hermes-agent.git "$ref" || exit 1
  test "$(git -C "$provider" rev-parse FETCH_HEAD)" = "$ref" || exit 1
  git -C "$provider" -c core.longpaths=true checkout --quiet FETCH_HEAD -- \
    ':(top,glob)*.py' agent hermes_cli tools pm || exit 1
  python -m pip install --disable-pip-version-check --no-cache-dir --target "$provider" 'ruamel.yaml==0.18.16' || exit 1
  provider_native=$(python -c 'import os,sys; print(os.path.abspath(sys.argv[1]), end="")' "$provider") || exit 1
  ZMEM_TEST_HERMES_PROVIDER_ROOT="$provider_native" "$@"
)

paired_route() {
  local suite=$1 raw=$2 platform=$3 model_python=$4
  command=(python "$suite")
  [[ ${paired_inventory[$suite]:-} ]] || return 0

  command=(python scripts/ci/paired_run.py "$raw.runner" "$suite")
  if [[ $suite != tests/test_installer_e2e.py ]]; then command+=(-v); fi
  case "$platform" in
    linux|windows) ;;
    *) return 1 ;;
  esac
  case "$suite" in
    tests/test_source_hermes_default.py)
      command=(paired_provider "${command[@]}")
      ;;
    tests/test_final_critic_fixes.py|tests/test_global_union.py|tests/test_model_fallback.py|tests/test_subject_dedup_supp.py)
      if ! paired_absent "$suite"; then
        failed=1; failed_list="$failed_list $suite(model-absent)"
      fi
      command=("$model_python" scripts/ci/paired_models.py "$raw.runner" "$suite")
      ;;
    *)
      if [[ $platform == linux ]]; then
        case "$suite" in
          tests/test_host_canary.py)
            if ! paired_absent "$suite"; then
              failed=1; failed_list="$failed_list $suite(model-absent)"
            fi
            command=("$model_python" scripts/ci/paired_run.py "$raw.runner" "$suite" -v)
            ;;
          tests/test_embedding_worker_runtime_dir.py)
            if ! paired_absent "$suite"; then
              failed=1; failed_list="$failed_list $suite(unprivileged)"
            fi
            command=(bash scripts/ci/paired_owner.sh "$raw.runner")
            ;;
        esac
      fi
      ;;
  esac
}

paired_save() {
  local name=${1##*/}.log
  local receipt=$2
  if [[ ${paired_inventory[$1]:-} ]]; then
    # Keep raw diagnostics for investigation, never as positive proof.
    mkdir -p "$paired_dir/raw" && cp "$2" "$paired_dir/raw/$name" || return 1
    receipt=$2.runner
    if [[ ! -s $receipt ]]; then
      echo "::error::$1 missing runner evidence" >&2
      failed=1; failed_list="$failed_list $1(missing-receipt)"
      : > "$receipt" || return 1
    fi
    mv "$receipt" "$paired_dir/$name" || return 1
  else
    cp "$2" "$paired_dir/$name" || return 1
  fi
  if [[ $paired_mode == ci ]]; then
    printf '%s %s\n' "$name" "$3" >> "$paired_dir/manifest"
  fi
}

paired_end() {
  if [[ $paired_mode == ci ]]; then
    printf 'END %s\n' "$1" >> "$paired_dir/manifest"
  fi
}
