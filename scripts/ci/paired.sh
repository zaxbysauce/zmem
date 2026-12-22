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
  cp "$2" "$paired_dir/$name" && printf '%s %s\n' "$name" "$3" >> "$paired_dir/manifest"
}

paired_end() {
  printf 'END %s\n' "$1" >> "$paired_dir/manifest"
}
