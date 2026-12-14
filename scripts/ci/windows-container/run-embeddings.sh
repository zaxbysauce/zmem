#!/usr/bin/env bash
# Exact command inventory from the existing native Windows test-embeddings job.
set -euo pipefail
export ZMEM_MODEL_AUTODOWNLOAD=0 ZMEM_EMBED_PROFILE=fake PYTHONUTF8=1 RUNNER_TEMP=/tmp
export PATH="/c/venv/Scripts:/c/Tools/node:$PATH"
cd /c/src


printf '\n=== Run sqlite-vec / fake-profile smoke test (no skip) ===\n'
(
set -e
python -m unittest -v tests/test_embeddings_ci.py
)

printf '\n=== Run worker client footprint and ML import contracts ===\n'
(
python tests/test_worker_client_footprint.py -v
)

printf '\n=== Run managed provider and index contracts with embedding dependencies ===\n'
(
python -c "import numpy, sqlite_vec, tokenizers"
python -m pytest -q tests/test_managed_provider.py tests/test_managed_index.py tests/test_managed_provider_deadline_fallback.py
)

printf '\n=== Run vec-gated suites under sqlite-vec (issue #77) ===\n'
(
export ZMEM_EMBED_PROFILE=''
set -e
python -m unittest -v tests/test_consolidate_namespace.py tests/test_consolidate_contested.py tests/test_reembed.py tests/test_purge_vec.py tests/test_rekey_namespace_adversarial.py tests/test_rekey_namespace_map.py
)

mkdir -p /c/evidence
python - <<'PY'
import json, os
receipt = {'suite': 'embeddings', 'status': 'passed', 'native_exit_code': 0, 'commit': os.environ.get('GITHUB_SHA', '')}
with open('/c/evidence/embeddings-receipt.json', 'w', encoding='utf-8') as f:
    json.dump(receipt, f, indent=2, sort_keys=True); f.write('\n')
print(json.dumps(receipt, sort_keys=True))
PY
