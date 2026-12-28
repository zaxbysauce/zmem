"""Post-MMR cross-encoder rerank (issue #63, 8.6) extended with the
checked-in mini-pair-scorer profile, a 250 ms fail-open budget, and the
opt-in passive final-set seam (issue #125). Default flipped ON at unset by
the owner's instruction riding issue #126's release (user-directed, 2026-09-23).

POLICY (load-bearing — do not weaken):
- Default ON when ZMEM_CROSS_ENCODER is UNSET. Opt out by setting it to any
  non-truthy value (`0` is the canonical opt-out). A SET value keeps the
  original parse: truthy ("1"/"true"/"yes"/"on") enables; every other set
  value (including empty, "0", "false", "off", and garbage) disables.
- Explicit rerank fires ONLY on explicit CLI `recall` runs that also mutate
  telemetry: `cli_allowed` demands recall-without---no-bump. Passive rerank
  still requires a SECOND opt-in, ZMEM_CROSS_ENCODER_PASSIVE exactly "1",
  plus the passive lane itself (for_injection + --no-bump); without it
  every hook surface (UserPromptSubmit / SubagentStart / PreCompact /
  SessionStart) and the Hermes prefetch remain structurally excluded.
- The `search` subcommand never evaluates this module at all (its dispatch
  omits the enablement parameter outright). Its Hermes/MCP aliases additionally
  pin --no-hybrid by byte-stable contract, so they stay excluded even if a
  future refactor routes them through the recall argv.
- Degrade is fail-open: a missing model file, missing deps, or any scorer
  exception returns the input order UNCHANGED and never fails the recall
  that asked for it. Every scorer attempt emits exactly ONE terminal reason
  line on stderr (`[zmem] cross-encoder reason=<...>`); the trivial
  early-exits (empty rows / single row / empty query) are not attempts and
  emit nothing.
- Model resolution: ZMEM_CROSS_ENCODER_MODEL (operator-supplied, operator
  vouched, sibling tokenizer.json) wins; otherwise the checked-in
  `mini-pair-scorer` profile resolves through `cross_encoder_profiles` on
  every load, and BOTH its artifacts (model AND tokenizer) are digest-gated
  at scorer BUILD time against the profile pins — the sha256 of the same
  buffer each runtime object is constructed from (#418; the pre-#418
  verify-then-reopen gate is closed). A warm cache hit serves the
  previously-verified scorer objects without re-hashing; a repaired or
  swapped file changes mtime, which misses the cache and re-verifies. The profile URL ships EMPTY — profile
  download is disabled until
  ZMEM_CROSS_ENCODER_MODEL_URL supplies one, and even then a download
  happens only when ZMEM_MODEL_AUTODOWNLOAD is exactly "1" (call-time, one
  attempt, digest-verified, atomic replace; the loader never executes an
  unverified binary).
- Passive reordering is NOT promoted by the #125 PR: shadow mode
  (ZMEM_CROSS_ENCODER_SHADOW=1) is the passive evaluation mode. The
  promotion gate is recorded in PASSIVE_PROMOTION_GATE below and stays
  closed until the measured values it names exist.
"""

from __future__ import annotations

import contextlib
import math
import os
import sys
import time
from pathlib import Path

import cross_encoder_profiles as _profiles

# "1" turns the feature on. Any other value (including absent) means off.
ENABLE_ENV = "ZMEM_CROSS_ENCODER"
# Local ONNX cross-encoder file (pair-scoring architecture, e.g. an exported
# ms-marco-MiniLM reranker). Required for real scoring; without it or with an
# unreadable file the feature silently degrades to no-op.
MODEL_PATH_ENV = "ZMEM_CROSS_ENCODER_MODEL"
# Second opt-in for the passive injection lane (issue #125): must be EXACTLY
# "1"; every other value, including unset, keeps passive scoring off.
PASSIVE_ENV = "ZMEM_CROSS_ENCODER_PASSIVE"
# Shadow evaluation mode for the passive final-set seam: exactly "1" scores
# the final rows, logs rank deltas, and returns the ORIGINAL order.
SHADOW_ENV = "ZMEM_CROSS_ENCODER_SHADOW"
# Explicit download source for the profile model; empty falls back to the
# profile's own url (which ships empty = download disabled).
MODEL_URL_ENV = "ZMEM_CROSS_ENCODER_MODEL_URL"
# Exact-string "1" permits ONE call-time model download; everything else
# (including unset) is off and emits the autodownload-disabled state line.
AUTODOWNLOAD_ENV = "ZMEM_MODEL_AUTODOWNLOAD"
# Wall-clock budget for one rerank attempt (milliseconds). Validated as a
# base-10 non-negative integer; invalid text falls back to the default with
# a one-line warning.
CROSS_ENCODER_BUDGET_MS = 250
CROSS_ENCODER_BUDGET_ENV = "ZMEM_CROSS_ENCODER_BUDGET_MS"

# Passive-reordering promotion gate (issue #125 AC7 — RECORDED, NOT CLAIMED).
# Active reordering on the passive injection lane stays disabled until ALL of:
#   - the #155 real-corpus gate decision exists (it does: PR #218,
#     eval/real-corpus-2026-09-19.json), AND
#   - a #111 gold run WITH the reranker reports
#     precision_at_k > 0.8978333333333333 (the pre-#234 committed baseline value, measured on the type-poor gold), AND
#   - that run's p95 rerank latency is <= 250 ms, AND
#   - a #129 measurement reports false_injection_rate <= 0.0.
# Until a future PR records those measured values and flips
# passive_reorder_promoted(), shadow mode is the ONLY passive evaluation mode.
# Provenance (issue #234, 2026-09-27): the 0.8978333333333333 threshold was
# measured on the PRE-reseed, type-poor gold (fact/lesson-only pools, 110
# items). The #234 reseed changed the metric basis (112 items, type-diverse
# pools; weighted precision_at_k 0.8792). The threshold value is
# deliberately UNCHANGED — re-measuring it with the reranker on the
# reseeded gold is future work for whichever PR attempts promotion.
PASSIVE_PROMOTION_GATE = {
    "reorder_enabled": False,
    "requires": "#155 decision; #111 precision_at_k > 0.8978333333333333; "
    "p95 latency <= 250; #129 false_injection_rate <= 0.0",
}


def passive_reorder_promoted() -> bool:
    """Whether the passive lane may REORDER (it may not this PR — shadow only)."""
    return bool(PASSIVE_PROMOTION_GATE.get("reorder_enabled"))


_TRUTHY = {"1", "true", "yes", "on"}

# Test injection seam (issue #63 8.6: "tests that a fake scorer can be
# injected"). `_scorer_fn(query, texts: list[str]) -> list[float] | None`.
# Tests assign/patch this module attribute directly (with restore) — the
# consumer reads it at call time (`fn = _scorer_fn` in maybe_rerank).
_scorer_fn = None

# When a capture sink is installed, `_emit_reason` records instead of
# printing — the passive seam re-emits the captured reason itself so each
# call still produces exactly one terminal line (issue #125 design 6).
_reason_sink: list | None = None


def enabled() -> bool:
    """Env parse ONLY — deliberately performs zero I/O so dispatch-time gating
    is free even for the hot hook paths that must never pay for this feature.

    Issue #126 default flip: UNSET means ON (opt out with any non-truthy
    set value, canonically ``ZMEM_CROSS_ENCODER=0``); a SET value keeps the
    original truthy-membership parse unchanged."""
    raw = os.environ.get(ENABLE_ENV)
    if raw is None:
        return True
    return raw.strip().lower() in _TRUTHY


def cli_allowed(*, no_bump: bool, no_hybrid: bool, for_injection: bool = False) -> bool:
    """The single decision point the recall dispatch consults.

    EXPLICIT lane (for_injection=False, the unchanged #63 truth table):
      True iff ZMEM_CROSS_ENCODER opted in, not --no-bump, not --no-hybrid.
    PASSIVE lane (for_injection=True, issue #125):
      True iff ZMEM_CROSS_ENCODER opted in AND --no-bump (the passive lane is
      always no-bump) AND ZMEM_CROSS_ENCODER_PASSIVE is exactly "1".
      `no_hybrid` does not change the passive decision — rerank changes order
      only and the shadow lane returns the original order regardless, while
      the search aliases' --no-hybrid byte-stable contract is a distinct
      explicit-lane concern.
    """
    if for_injection:
        return enabled() and no_bump and os.environ.get(PASSIVE_ENV, "0") == "1"
    return enabled() and not no_bump and not no_hybrid


def _emit_stderr(line: str) -> None:
    print(line, file=sys.stderr)


def emit_reason(reason: str) -> None:
    """The single terminal reason line for one scorer attempt."""
    global _reason_sink
    if _reason_sink is not None:
        _reason_sink.append(reason)
        return
    _emit_stderr(f"[zmem] cross-encoder reason={reason}")


@contextlib.contextmanager
def capture_reason():
    """Record the attempt's terminal reason instead of printing it.

    Yields a list that receives exactly the reason string when (and only
    when) maybe_rerank makes a scorer attempt; stays empty for the trivial
    early-exits, which are not attempts (issue #125 A3)."""
    global _reason_sink
    prev = _reason_sink
    sink: list = []
    _reason_sink = sink
    try:
        yield sink
    finally:
        _reason_sink = prev


def resolve_model_paths() -> tuple[str | None, str | None]:
    """(model_path, tokenizer_path) per the #125 precedence chain:
    ZMEM_CROSS_ENCODER_MODEL (sibling tokenizer) first; otherwise
    ZMEM_MODELS_DIR, then the shared embedding models dir, + the profile's
    model file. (None, None) when no directory can be resolved."""
    explicit = (os.environ.get(MODEL_PATH_ENV) or "").strip()
    if explicit:
        return explicit, os.path.join(os.path.dirname(explicit), "tokenizer.json")
    models_dir = (os.environ.get("ZMEM_MODELS_DIR") or "").strip()
    if not models_dir:
        try:
            import embeddings as _embeddings

            models_dir = str(_embeddings._resolve_models_dir())
        except Exception:
            return None, None
    try:
        profile = _profiles.resolve_profile()
        model = _profiles.profile_model_path(Path(models_dir), profile)
    except ValueError:
        return None, None
    return str(model), str(model.parent / profile["tokenizer_file"])


def _download_profile_model(model_path: str, profile: dict) -> str:
    """One call-time download attempt for the profile model.

    Returns "ok" | "missing-model" | "load-error". ZMEM_MODEL_AUTODOWNLOAD
    must be EXACTLY "1" (anything else emits the state line and disables);
    the URL comes from ZMEM_CROSS_ENCODER_MODEL_URL, falling back to the
    profile url (empty = disabled). Bytes land in a unique `.part` sibling,
    are digest-checked ON DISK, and only then atomically replace the
    destination; the `.part` path is removed in `finally` on every path.
    """
    if os.environ.get(AUTODOWNLOAD_ENV, "0") != "1":
        _emit_stderr("[zmem] cross-encoder state=autodownload-disabled")
        return "missing-model"
    url = (os.environ.get(MODEL_URL_ENV) or "").strip() or (profile.get("url") or "")
    if not url:
        return "missing-model"
    from urllib.request import urlopen

    part: str | None = None
    try:
        dest = Path(model_path)
        # The models dir may not exist yet on a fresh install; create it
        # only once the download is actually permitted.
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = str(
            dest.with_name(f"{dest.name}.{os.getpid()}.{os.urandom(4).hex()}.part")
        )
        with urlopen(url, timeout=30) as resp:
            data = resp.read()
        with open(part, "wb") as fh:
            fh.write(data)
        digest = _stream_sha256(part)
        if digest != (profile.get("sha256") or "").lower():
            return "load-error"
        os.replace(part, model_path)
        part = None
        return "ok"
    except Exception:
        return "load-error"
    finally:
        if part is not None:
            try:
                if os.path.exists(part):
                    os.unlink(part)
            except OSError:
                pass


def _stream_sha256(path: str) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_SCORER_CACHE: dict = {}

# Why the last _local_scorer() build returned None ("missing-model" or
# "load-error") — maybe_rerank re-emits it as the terminal reason so a URL
# failure reports load-error while an absent/disabled model reports
# missing-model (issue #125 design 2/4).
_last_load_failure: str | None = None


def _local_scorer():
    """Build and cache a pair-logit scorer from the resolved model
    (cache keyed by (resolved_path, st_mtime_ns); value carries
    (mtime_ns, score) so the eviction seam can still match the closure).

    Returns None — rather than raising — on every failure mode: no
    resolvable model, file missing (after at most one profile-path
    autodownload attempt), checksum-gate refusal on the profile path,
    missing onnxruntime/tokenizers, session error. Negative results are NOT
    cached (the operator may install/replace the model between commands);
    positive results are cached per exact (path, mtime_ns) and a replaced
    model creates a new value.

    SCORING-SHAPE CONTRACT (unchanged): candidates are PAIR-encoded jointly
    with the query (`tok.encode(query, candidate)`), inputs are the
    `input_ids`/`attention_mask` tensors, padding/truncation 128. Degrade
    semantics are unchanged: any build/score failure returns the input
    order untouched.
    """
    global _last_load_failure
    model_path, tok_path = resolve_model_paths()
    if not model_path:
        _last_load_failure = "missing-model"
        return None
    explicit = bool((os.environ.get(MODEL_PATH_ENV) or "").strip())
    _last_load_failure = None
    profile = None
    if not explicit:
        # Profile path: offer exactly one call-time download attempt when
        # the file is absent. The download itself digest-verifies the .part
        # before the atomic replace; the LOAD-path digest gate happens below
        # on the same buffer the session is constructed from (#418) — the
        # old pre-load verify_profile_file call verified the PATH and then
        # re-opened it, leaving a verify-then-reopen window.
        try:
            profile = _profiles.resolve_profile()
        except ValueError:
            _last_load_failure = "missing-model"
            return None
        if not os.path.isfile(model_path):
            outcome = _download_profile_model(model_path, profile)
            if outcome != "ok" or not os.path.isfile(model_path):
                _last_load_failure = outcome if outcome != "ok" else "load-error"
                return None
    elif not os.path.isfile(model_path):
        _last_load_failure = "missing-model"
        return None
    try:
        mtime_ns = os.stat(model_path).st_mtime_ns
    except OSError:
        _last_load_failure = "missing-model"
        return None
    # The cache key includes the LEG (profile vs explicit): both legs can
    # resolve the same model path in one process, and an env flip mid-process
    # must not serve a scorer built under the other leg's verification rules
    # (PR-419 review F-009).
    key = (model_path, mtime_ns, not explicit)
    cached = _SCORER_CACHE.get(key)
    if cached is not None:
        return cached[1]

    # Imports live in THIS scope (not a nested builder) so the `score`
    # closure below can see them: closure cells resolve per-frame, and an
    # import hidden inside a helper would make every score() call raise
    # NameError -> silent no-rerank forever (final-critic finding).
    #
    # PAIR ENCODING CONTRACT (zax-review round B1): a cross-encoder scores the
    # QUERY+CANDIDATE SEQUENCE JOINTLY. The candidate's ids MUST reach the
    # session, or every row yields the identical query-only score vector and
    # rerank is a permanent no-op behind the degrade swallow. We therefore use
    # the tokenizers library's pair form tok.encode(query, t) exactly as
    # MS-MARCO-class exporters expect. Inputs are plain python int lists —
    # ORT converts them, and mocks/tests stay trivially inspectable.
    try:
        import hashlib

        from managed_provider_directml import load_configured_onnxruntime
        from tokenizers import Tokenizer

        ort = load_configured_onnxruntime()
        # Issue #473 AC3: the cross-encoder session applies the SAME bounded
        # resource policy as the embedding session — ONE resolver (in
        # embeddings.py) owns SessionOptions for both, so thread pools and
        # spin behavior can never drift between the two ONNX sessions.
        import embeddings as _embeddings

        # TOCTOU closure (#418): stat for cache freshness, then load ONE
        # buffer for each artifact and verify the digest of THAT buffer
        # before construction, so a swap between any two operations cannot
        # take effect. On the PROFILE leg both digests are compared to the
        # profile pins; the explicit leg (ZMEM_CROSS_ENCODER_MODEL) stays
        # operator-vouched per the module POLICY — an operator-named custom
        # model has no profile pin to compare against.
        with open(model_path, "rb") as fh:
            model_bytes = fh.read()
        if profile is not None:
            _model_sha = hashlib.sha256(model_bytes).hexdigest()
            if _model_sha != (profile.get("sha256") or "").lower():
                _last_load_failure = "load-error"
                return None
        if not tok_path or not os.path.isfile(tok_path):
            # Copilot review finding: a present model with a missing
            # sibling tokenizer is a load failure, not an absent model -
            # label it so the terminal reason stays actionable.
            _last_load_failure = "load-error"
            return None
        with open(tok_path, "rb") as fh:
            tok_bytes = fh.read()
        if profile is not None:
            _tok_sha = hashlib.sha256(tok_bytes).hexdigest()
            if _tok_sha != (profile.get("tokenizer_sha256") or "").lower():
                _last_load_failure = "load-error"
                return None
        _sess_opts = _embeddings._resource_options(ort)
        if _sess_opts is None:
            sess = ort.InferenceSession(model_bytes)
        else:
            sess = ort.InferenceSession(model_bytes, sess_options=_sess_opts)
        tok = Tokenizer.from_buffer(tok_bytes)
        tok.enable_padding(length=128)
        tok.enable_truncation(max_length=128)

        def score(query: str, texts: list[str]):
            pair_ids: list[list[int]] = []
            pair_mask: list[list[int]] = []
            for t in texts:
                enc = tok.encode(query, t)
                pair_ids.append(list(enc.ids))
                pair_mask.append(list(enc.attention_mask))
            out = sess.run(
                None,
                {
                    "input_ids": pair_ids,
                    "attention_mask": pair_mask,
                },
            )
            logits = out[0]
            rows = logits.tolist() if hasattr(logits, "tolist") else logits
            if rows and isinstance(rows[0], (list, tuple)):
                return [float(r[0]) for r in rows]
            return [float(r) for r in rows]

        # A replaced model (new mtime_ns) must not accumulate stale keys.
        for stale in [k for k in _SCORER_CACHE if k[0] == model_path]:
            _SCORER_CACHE.pop(stale, None)
        _SCORER_CACHE[key] = (mtime_ns, score)
        return score
    except Exception:
        # Opt-in operator diagnostics without weakening the degrade contract.
        if os.environ.get("ZMEM_CE_DEBUG_TRACEBACK") == "1":
            import traceback as _tb

            _tb.print_exc()
        _last_load_failure = "load-error"
        return None


def _parse_budget_ms() -> int:
    """ZMEM_CROSS_ENCODER_BUDGET_MS as a base-10 non-negative integer.
    Unset -> 250 silently; empty/non-integer/non-finite/negative text ->
    the exact warning line and 250."""
    raw = os.environ.get(CROSS_ENCODER_BUDGET_ENV)
    if raw is None:
        return CROSS_ENCODER_BUDGET_MS
    try:
        value = int(raw.strip(), 10)
    except (TypeError, ValueError):
        value = -1
    if value < 0:
        _emit_stderr(
            "[zmem] WARNING: invalid ZMEM_CROSS_ENCODER_BUDGET_MS; " "using 250 ms"
        )
        return CROSS_ENCODER_BUDGET_MS
    return value


def _verified_summary(row: dict) -> str | None:
    """Project the verified summary for scoring without changing the result row."""
    from storelib.knowledge import verified_writer_payload

    payload = verified_writer_payload(row)
    return payload["summary"].strip() if payload is not None else None


def maybe_rerank(query: str, rows: list, *, clock=None) -> list:
    """Rerank `rows` (recall result dicts exposing 'content') by cross-encoder
    score. All-or-nothing: valid scores reorder descending (stable, ties keep
    original order); anything unavailable/invalid returns `rows` unchanged.
    Scores NEVER leak into the returned dicts — outputs stay byte-shaped as if
    rerank never ran.

    Issue #125 additions: a 250 ms (default, env-overridable) wall-clock
    budget sampled from `clock` (default time.monotonic) before scorer
    resolution, after resolution, after each knowledge projection, after the
    result, and after each score-vector element; all-or-nothing FINITE-real
    validation; and exactly one terminal reason line per attempt
    (`[zmem] cross-encoder reason=<applied|missing-model|load-error|invalid-score|budget-exhausted>`).
    A zero budget emits one
    `budget-exhausted` reason and returns the original list without any
    model construction."""
    if not rows or len(rows) == 1 or not query:
        return rows
    budget_ms = _parse_budget_ms()
    if clock is None:
        now = time.monotonic
    elif callable(clock):
        now = clock
    else:
        samples = iter(clock)

        def now():
            return next(samples)

    start = now()
    if budget_ms <= 0:
        emit_reason("budget-exhausted")
        return list(rows)

    def expired() -> bool:
        return (now() - start) >= budget_ms / 1000.0

    fn = _scorer_fn
    if fn is None:
        from managed_provider import MAX_BATCH, MAX_INPUT, ProviderError, ProviderInputError, configured, run
        from managed_provider_http import MAX_REQUEST_BYTES

        try:
            provider = configured("reranking")
        except ProviderError:
            emit_reason("load-error")
            return rows
        if provider is None:
            fn = _local_scorer()
        else:
            def score_managed(prompt, documents):
                if (not isinstance(prompt, str) or not prompt or
                        any(not isinstance(text, str) or not text for text in documents)):
                    raise ProviderInputError("invalid provider text field")
                remaining = budget_ms / 1000.0 - (now() - start)
                if remaining <= 0:
                    return None
                deadline = time.monotonic() + remaining
                scores = []
                chunks, chunk, size = [], [], 0
                for document in documents:
                    # ensure_ascii JSON uses at most 12 bytes per character;
                    # reserve space for both 1024-character instructions and
                    # for the request envelope. Short inputs retain 16 per batch.
                    estimate = 12 * (len(prompt[:MAX_INPUT]) + len(document[:MAX_INPUT]) + 2048) + 16
                    if chunk and (len(chunk) == MAX_BATCH or size + estimate > MAX_REQUEST_BYTES - 8192):
                        chunks.append(chunk)
                        chunk, size = [], 0
                    chunk.append(document)
                    size += estimate
                if chunk:
                    chunks.append(chunk)
                for chunk in chunks:
                    scores.extend(run(provider, "rerank", [[prompt, text] for text in chunk],
                                      deadline=deadline))
                return scores

            fn = score_managed
        if expired():
            emit_reason("budget-exhausted")
            return rows
        if fn is None:
            emit_reason(_last_load_failure or "missing-model")
            return rows
    try:
        texts = []
        projection_warned = False
        for row in rows:
            content = row.get("content") or ""
            source_ref = row.get("source_ref")
            if isinstance(source_ref, str) and source_ref.startswith("knowledge:"):
                try:
                    content = _verified_summary(row) or content
                except Exception:
                    # Keep this row's raw content and avoid logging any payload data.
                    if not projection_warned:
                        _emit_stderr("[zmem] cross-encoder warning=knowledge-projection-failed")
                        projection_warned = True
                if expired():
                    emit_reason("budget-exhausted")
                    return rows
            texts.append(content)
        raw = fn(query, texts)
        if expired():
            emit_reason("budget-exhausted")
            return rows
        if raw is None or len(raw) != len(rows):
            emit_reason("invalid-score")
            return rows
        try:
            scores = [float(x) for x in raw]
        except (TypeError, ValueError):
            emit_reason("invalid-score")
            return rows
        for value in scores:
            if not math.isfinite(value):
                emit_reason("invalid-score")
                return rows
            if expired():
                emit_reason("budget-exhausted")
                return rows
        scored = list(zip(scores, range(len(rows)), rows))
        scored.sort(key=lambda t: (-t[0], t[1]))
        emit_reason("applied")
        return [r for _s, _i, r in scored]
    except Exception as exc:
        from managed_provider import ProviderDeadlineError, ProviderInputError

        if isinstance(exc, ProviderDeadlineError):
            emit_reason("budget-exhausted")
            return rows
        if isinstance(exc, ProviderInputError):
            emit_reason("invalid-score")
            return rows
        # Degrade unconditionally — issue 8.6: missing/broken model must not
        # fail the recall that requested rerank. Additionally evict a
        # PRODUCTION scorer entry that just threw: a build that succeeds but
        # scores wrong-shaped models must not stay pinned forever (reviewer
        # round: cache-pinning gap).
        if fn is not _scorer_fn:
            for key in [k for k, val in _SCORER_CACHE.items() if val[1] is fn]:
                _SCORER_CACHE.pop(key, None)
        emit_reason("load-error")
        return rows
