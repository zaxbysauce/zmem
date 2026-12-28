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
to also use it for passive recall. Managed inference uses the backend selected
by this configuration. It does not use the legacy MiniLM embedding worker.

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
Install it in the hub's inference environment with
`python -m pip install openvino==2025.4.0`, the version used for the Arc Pro
B50 validation. GPU execution requires a supported adapter and driver.
The hub checks model and tokenizer bytes against the space's pins.
The CPU adapter also accepts ONNX embedding exports with position IDs and
paired empty decoder-cache inputs. Enroll each concrete export before use.

A `gpu` reranking backend may additionally set `precision` to `"f32"`. The
field is admitted only on the primary reranking backend — never on `cpu` or
`remote` backends, never on the `fallback` arm, and never in the embedding
stanza — and it participates in the compiled-session cache identity. At
compile time the hint is verified against the compiled property and the
reported execution devices must resolve to the validated Arc Pro B50, so an
`f32` configuration refuses to start on any other adapter. Pinning `f32`
keeps reranker enrollments reproducible against the CPU reference; omitting
the field keeps the provider's default compile. Consumers on trees without
this change reject the whole configuration (strict field parsing), so share
`precision`-carrying configs only with consumers that include it.

### Windows DirectML

Set `device` to `directml` in either or both provider stanzas for Windows
GPU inference. This path was validated on the NVIDIA RTX A1000 for document
and query embeddings and reranking. Other DirectML-capable NVIDIA, AMD, or
Intel adapters must pass enrollment on their own model and driver combination.

Install the optional `onnxruntime-directml` package in the hub's inference
environment, or use an isolated installation and set `runtime_dir` to the
absolute directory containing its `onnxruntime` package. Use an isolated
directory when the existing environment has a different ONNX Runtime build.
`runtime_dir` selects one ONNX Runtime installation for the process, including
managed roles and their CPU fallbacks, built-in MiniLM embeddings, and the
legacy CPU reranker. MiniLM still uses the CPU execution provider. If both managed
stanzas specify a directory, they must select the same installation. Use a
dedicated, operator-controlled installation directory. Start inference in a
process that has not already imported a different ONNX Runtime installation,
and restart it when changing this setting. Consumers predating DirectML reject
these backend options.
`adapter_index` selects the DXGI adapter, accepts 0–63, and defaults to 0.
On a multi-GPU host, confirm the DXGI adapter index before enabling the provider.

Keep the existing `model_file`, `tokenizer_file`, `space`, and enrollment
fixture. The OpenVINO-specific `precision` field does not apply. DirectML
requires an active GPU execution provider and refuses a CPU-only ONNX Runtime
session. ONNX Runtime can still place individual operations on the CPU. The
optional zmem CPU fallback remains an explicit, independently enrolled backend.
Changing just the runtime and adapter preserves model-space identity.

### Runtime-independent inference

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
configured instructions before sending inputs. An enabled remote backend receives
recall queries and, for document embedding or reranking, selected memory text.
Use an endpoint authorized to receive that content. The provider
returns JSON with the same `space` and `request_id` and ordered `outputs`.
Embedding outputs are finite unit-length vectors of the declared dimension.
Reranking outputs are finite scalar scores. Remote provider telemetry should
exclude request contents and credentials.

The endpoint contract is independent of the model runtime. For NVIDIA CUDA,
AMD ROCm, or other deployments, an operator can run a native inference service
such as PyTorch if it implements this contract and passes the same pinned
embedding and reranking enrollment fixtures. Select the service independently
for the two roles. When a model or tokenizer changes, define a new space
instead of reusing the old fingerprint. DirectML is the built-in Windows
option; a particular external runtime or GPU is supported only after that
deployment passes enrollment.

## Empty store setup

With `ZMEM_EMBED_PROFILE=managed` and a configured provider, use
`store.py init --json` to initialize storage and inspect setup. An unbound empty
store reports `storage: initialized`, `enrollment: required` and the next command
`init --enroll`. The original `store.py init` still reports storage initialization.

Run `store.py init --enroll` to bind the empty store explicitly. Add `--json`
for the result. Repeating the action against a matching binding reports
`changed: false`, even after a successful write. For populated unbound stores or
incompatible bindings, the structured refusal points to
`store.py reembed --all --dry-run` to preview a migration.

Init reports inference separately from storage and enrollment. A configured
provider reports `configured_unverified` because init performs no inference.
Use `store.py embedding-health --verify` to check the configured backend. It
opens the store through the read-only diagnostics path. An invalid profile
reports `profile_invalid`. If the active profile differs from an existing
managed binding, restore the matching profile or use the reported rebuild
preview to plan a migration. SQLite and schema or maintenance lock timeouts
report `store_busy`. If storage initialized but the writer lease could not
be obtained, enrollment reports `writer_lease_unavailable` while storage
reports `initialized`.

If `sqlite_vec` becomes available after enrollment, a missing native index
uses the committed managed vector width, including when the first open uses
a different profile. Existing native indexes are left in place.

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
profile alone leaves the space marker in place. Processes opening that store
must select the matching managed profile and configuration, including hook
processes and text-only CLI reads and writes. A profile mismatch is refused.
When the matching profile is configured but inference is unavailable, the hub uses an enrolled
same-space CPU fallback when configured. Otherwise queries can continue with
lexical evidence and reranking keeps its input order. Writes that already run
inside a caller-owned transaction may retain text alone. Ordinary `ingest-jsonl`
can prepare vectors before taking the writer lock. The strict import path uses
one transaction and warns if it stores live text without vectors. An explicit
managed rebuild can fill those vectors without doing inference under that lock.
The rebuild replaces live vectors and clears retired vectors. Keep a backup
if you need to restore the previous historical vectors. A failed remote
primary may take up to its request timeout on each call before CPU fallback.
Inline fleet snapshots omit managed vectors because the row payload carries no
authoritative model-space binding. Offline consumers can still search the text.
Remote reranking shares the recall budget across enrollment and every batch.
The default `ZMEM_CROSS_ENCODER_BUDGET_MS=250` may be too short for a fresh
process, which starts a transport worker and enrolls before its first batch.
Set the budget to cover measured enrollment and batch latency on your hub and
keep it within the latency allowed for that recall surface. Query and document
embedding use the configured per-request `timeout_ms`.
Local inference checks the budget before and after execution. A local ONNX
call already in progress runs to completion, and late scores are discarded.

## Discovery, verification and comparison surfaces

The hub handshake (`hello`) and `snapshot` payloads carry a `provider_space`
object whenever the embedding provider is managed: marker, revision,
dimensions, pooling, normalization, max tokens, and whether query/document
instructions are configured. Artifact pins, endpoints, and credentials are
never serialized. Consumers can thereby honor the authoritative space without
inheriting the operator's environment; legacy clients ignore the additive
keys. A managed profile whose provider cannot be resolved (no provider
configuration, an invalid configuration, or an unloadable provider module)
sends `provider_space: null` and logs one warning on the hub: `null` is not
proof that the hub is unmanaged, so consumers must not treat it as one.

When a managed reranker is configured, `provider_space.reranker` carries its
identity the same way (marker, revision, max tokens; `null` when no reranker
is configured). With `eval_locomo --rerank`, the comparison harness scores
the hybrid arm's rendered final set through the configured managed reranker
DIRECTLY in the measurement context and captures the returned ordering as a
distinct scored outcome; production lanes keep their recorded-not-promoted
shadow boundary untouched. The arm record separates requested
(`rerank_requested`), armed (`rerank_enabled`), and executed
(`rerank_status`: `executed` requires complete per-query coverage, `partial`
reports `rerank_query_reasons` plus covered/total counts, `unavailable`
carries the scorer's terminal `rerank_reason`, `not-run` covers lanes that
did not arm — including runs with no managed reranker configured, which the
lane refuses rather than falling back to the local scorer) and names the
executed `reranker` identity only when scoring applied: `reranker` is
non-null only when `rerank_status` is `executed` and stays null for
`partial`, `unavailable`, and `not-run`; `reranker_configured` stays a
separate config fact. The reranked ordering is
scored as its own `reranked` report beside the rendered one (null unless
coverage was complete), `paired_reranked_vs_rendered` records the flips, and
the latency samples include wall time for attempted scoring calls. A query
with fewer than two rendered rows is covered with reason `trivial` and keeps
the rendered order. An all-trivial arm reports `executed`, with a null
`reranker`, zero `rerank_scored`, and no scorer calls. Its latency definition
omits scorer time.

`doctor --verify-embeddings` re-runs the enrolled backend's canary on demand
(contacts the configured endpoint) and reports `verified` / `unreachable` /
`failed` — an availability verdict that reflects the enrollment canary right now rather
than the first-use, process-local enrollment event (`not-managed` on
non-managed profiles; a timeout or transport failure reaching the backend
reports `unreachable`, classified from the provider's transport error type
rather than message wording, and every other failure reports `failed`; the
detail is always a constant category string with no URL or credential). The flag is informational; the doctor exit contract is
unchanged. `store.py embedding-health --verify` offers the same on-demand
re-verification from the store CLI.

`store.py stats` reports a per-model-revision membership census for live rows
(count, blob count, missing native index entries per revision), and
`store.py reembed --check` answers with a blob census marked
`native_index_absent` (exit 0) when the native vector table is absent — the
frozen audit's own observation state — instead of refusing; the per-revision
blob output appears only in that state. Native-present output is unchanged.
A failed declaration probe exits 2 with a diagnostic.
When the table exists but its vec0 module cannot be loaded, `stats` still
prints the revision, blob, and live counts and marks the native column
unavailable.

`reembed --check --json` (issue #609) answers the same census as one
structured snapshot: per-category counts with up to ten sorted example IDs,
the legacy totals alongside them (physical-row semantics vs distinct-ID
categories), the store `generation` read on the same snapshot, an explicit
`payload_integrity: "unchecked"` field, and the `revisions` blob census when
the native index is absent. A failed snapshot read rolls back and reports
`status: "unavailable"` (exit 2) rather than mixed-snapshot counts. A quiet
WAL store uses lock-observable read-only pinning; SQLite may create empty
reader-created `-wal`/`-shm` bootstrap sidecars, which the census never
deletes (so a concurrent writer's WAL is never orphaned). The plain `--check`
path tolerates them; doctor's lock-aware expiry scan and the per-recall
embedding-health probe treat them as residue until the next writer opens and
closes the store — a transient, harmless false alarm. When real WAL or journal
residue exists, the census reads a private snapshot. The plain path keeps its
WAL refusal.

`eval_locomo.py --embedding-profile <profile>` parameterizes the hybrid
comparison arm: each comparison arm in the report carries
`embedding_profile` (the profile the worker actually pinned), `peak_rss_mb`,
and `ingest_bytes`/`setup_bytes` costs alongside the existing p95 latency,
on identical tasks with identical token budgets. Without `--model-dir`, the
hybrid arm defaults to the registered artifact-free `fake` profile so a
hermetic comparison still exercises a distinct second identity. Local
artifact-backed profiles require `--model-dir`; the `managed` profile
selects through provider configuration and needs no local directory.
