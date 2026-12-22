#!/usr/bin/env bash
# Linux pair only. Exercise real uid changes without sudo or a writable checkout.
set -euo pipefail
set -C
receipt=${1:?expected runner receipt path}
script=tests/test_embedding_worker_runtime_dir.py
runner=scripts/ci/paired_run.py
runtime=skills/memory/scripts/embedding_runtime_dir.py
image=python:3.11-slim@sha256:d53230baf257e695b3d3096b8bfe47bb24ebde171eb74b9d3c5164cf017849cf
mounts=()
for file in "$script" "$runner" "$runtime"; do
  [[ -f $file && ! -L $file ]]
  mounts+=(--mount "type=bind,source=$PWD/$file,target=/src/$file,readonly")
done
# DAC_OVERRIDE lets the owner check open the now-private uid 1 objects;
# otherwise EACCES could satisfy the assertion before the actual UID check.
docker run --rm --network=none --read-only --security-opt no-new-privileges \
  --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,mode=1777,size=32m \
  "${mounts[@]}" -w /src "$image" sh -ec '
    python -B "$1" /tmp/runner "$2" -v >&2
    cat /tmp/runner
  ' sh "$runner" "$script" > "$receipt"
