# Sourced only in the model-absent Python loop. Do not change shell options.
paired_start() {
  paired_dir=$1
  local head line
  head=$(git rev-parse --verify HEAD) || return 1
  [[ $head == "$GITHUB_SHA" ]] || return 1
  mkdir "$paired_dir" || return 1
  printf '%s %s %s %s\n' "$2" "$head" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" > "$paired_dir/manifest" || return 1
  declare -gA paired_inventory=()
  while IFS= read -r line; do
    paired_inventory["${line%$'\r'}"]=1
  done < scripts/ci/paired-files.txt || return 1
  (( ${#paired_inventory[@]} > 0 ))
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
  printf '%s %s\n' "$name" "$3" >> "$paired_dir/manifest"
}

paired_end() {
  printf 'END %s\n' "$1" >> "$paired_dir/manifest"
}
