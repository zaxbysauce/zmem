# Managed vector providers

Configure managed inference on the authoritative hub. The built-in MiniLM and
test profiles keep their existing defaults. Clients cannot select a provider or
send provider credentials through recall requests.

Set `ZMEM_PROVIDER_CONFIG` to the absolute path of a protected JSON file owned
by the hub operator. Restart the process after changing it. The top-level
fields are `version` (currently `1`), `embedding`, and `reranking`. Set an
unused field to `null`. To select managed embeddings, explicitly set
`ZMEM_EMBED_PROFILE=managed`. The configured reranker uses the existing
`ZMEM_CROSS_ENCODER` switch, which defaults on. Set `ZMEM_CROSS_ENCODER_PASSIVE=1`
to also use it for passive recall. Managed
embeddings and `ZMEM_EMBEDDING_WORKER=1` require separate configurations.

## Identity and enrollment

Each provider has five fields.

| Field | Value |
| --- | --- |
| `space` | Immutable `revision`, `model_sha256`, `tokenizer_sha256`, `dimensions`, `max_tokens`, `pooling`, `normalization`, `query_instruction`, and `document_instruction`. |
| `backend` | One of the backend configurations below. |
| `fallback` | A local CPU backend using the same pinned artifacts, or `null`. |
| `fixture_path` | Absolute path to the known-answer fixture. |
| `fixture_sha256` | SHA-256 of the exact fixture bytes. |

Embedding spaces use `mean` or `last` pooling and `l2` normalization. Reranker
spaces use `logit`, `none`, and one dimension. A canonical SHA-256 fingerprint
identifies the space. Changing a model or tokenizer pin, revision, dimensions,
encoding limit, pooling, normalization or either instruction changes this fingerprint.
Device and transport may change when the backend passes the same enrollment.

Generate reference values with the pinned trusted CPU pipeline independently
of the backend under test. The fixture is JSON with a `space` fingerprint and a
`reference` provenance string. For embeddings it contains `query` and
`document`, each with at least two different `inputs` and matching reference
`outputs`. For reranking it contains a `rerank` object with at least two
query/document pairs and scalar reference scores. At runtime the hub validates
the fixture hash and probes each backend before use. Embedding cosine
distance must stay within `1e-5` and neighbor order must match. Scores for
reranking must stay within `1e-4` with matching stable order.

## Backends

For local ONNX inference, set `device` to `cpu` or `gpu` and provide the
absolute `model_file` and `tokenizer_file`. CPU requires ONNX Runtime,
NumPy and Tokenizers. GPU requires OpenVINO in addition to NumPy and Tokenizers.
The hub checks model and tokenizer bytes against the space's pins.
The CPU adapter also accepts ONNX embedding exports with position IDs and
paired empty decoder-cache inputs. Enroll each concrete export before use.

For remote inference, set `device` to `remote` and provide `url`,
`token_env`, `ca_file`, `allow_private_http`, and `timeout_ms`. Use HTTPS
with the system trust roots or an absolute custom `ca_file`. Keep
`allow_private_http` false for deployed endpoints. This option is for
isolated private-IP test fixtures. Store the bearer credential in the
environment variable named by `token_env` and restrict access to that
variable. Credentials stay out of URLs and model configuration files.

The remote service accepts a JSON POST with `space`, `request_id`, `kind`,
and `inputs`. The kind is `query`, `document`, or `rerank`. Query and
document inputs are strings. Rerank inputs are query/document pairs. The hub
caps each text input at its first 16,000 characters and then applies the
configured instructions before sending inputs. The provider
returns JSON with the same `space` and `request_id` and ordered `outputs`.
Embedding outputs are finite unit-length vectors of the declared dimension.
Reranking outputs are finite scalar scores. Remote provider telemetry should
exclude request contents and credentials.

## Rebuild and rollback

Keep all readers and writers on the current runtime before selecting a managed
space. Back up the authoritative store and the previous provider configuration.
Preview with `store.py reembed --all --dry-run`. Apply the rebuild with
`store.py reembed --all --profile managed --confirm` after setting
`ZMEM_EMBED_PROFILE=managed`.

The rebuild stages a bounded set of live rows before opening the write
transaction. It rechecks source content and visibility before replacing the
vectors, native mirror and model-space marker together. An interrupted
inference batch leaves the previous index in place. Retired rows are excluded
from the replacement mirror. Older writers attempting to mix models into the
managed store receive a SQLite write refusal.

For rollback, restore the backup and its original settings, or explicitly
rebuild from the pinned previous profile while it is active. Unsetting the
profile alone leaves the space marker in place and blocks use of the
incompatible vectors. If inference is unavailable, the hub uses an enrolled
same-space CPU fallback when configured. Otherwise queries can continue with
lexical evidence and reranking keeps its input order. Writes that already run
inside a caller-owned transaction may retain text alone. `ingest-jsonl`
uses such a transaction and warns when it stores live text without vectors.
An explicit managed
rebuild can fill those vectors without doing remote inference under that lock.
The rebuild replaces live vectors and clears retired vectors. Keep a backup
if you need to restore the previous historical vectors. A failed remote
primary may take up to its request timeout on each call before CPU fallback.
Inline fleet snapshots omit managed vectors because the row payload carries no
authoritative model-space binding. Offline consumers can still search the text.
Remote reranking shares the recall budget across enrollment and every batch.
Local inference checks the budget before and after execution. A local ONNX
call already in progress runs to completion, and late scores are discarded.
