#!/usr/bin/env python
"""Embedding generation for ZMem using a bundled ONNX model.

Loads all-MiniLM-L6-v2 (384-dim) from the plugin models directory, generates
L2-normalized embeddings via ONNX Runtime. Runs fully offline once the model
is on disk — no network calls at embed time.

Optional dependency: if onnxruntime or tokenizers is not installed, or the model
file is missing (and cannot be lazy-downloaded — see `_try_download_model`),
all functions return None and callers should degrade gracefully to FTS5-only
recall / lexical-overlap clustering (see store.py `consolidate`).

Embedding profiles (issue #63, 8.2/8.5): ZMEM_EMBED_PROFILE selects a row from
``embed_profiles.PROFILES``. The default/unset profile (`minilm`) behaves
exactly as before this module gained profile awareness. The `fake` profile
returns deterministic 16-dim placeholder vectors with no dependencies, files,
or network — for model-absent tests/CI only (doctor warns on real stores).
Model facts (hf_id / dim / sha256) live in ``embed_profiles`` — this module
no longer owns them.

The model file itself (skills/memory/models/minilm.onnx, ~90MB) is NOT
committed to git (Phase 10, PLAN.md §7-P10) — it's gitignored and either
already present on disk from a prior install, lazy-downloaded on first use
(opt-in only, via ZMEM_MODEL_AUTODOWNLOAD=1 — never automatic, to preserve
zero-cloud-dependency by default), or simply absent (degraded mode). A full
git-history rewrite to purge the 90MB blob already committed on this
branch's history is a disruptive, user-opt-in follow-up — NOT done here
(see PLAN.md).
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import struct
import sys
from pathlib import Path

# Profile registry (issue #63). Same directory, stdlib-only, no circular
# imports. All model identity constants below are now sourced from it.
import embed_profiles as _profiles
from managed_provider_directml import load_configured_onnxruntime
from managed_provider_local import LocalProviderError

# --- Lazy globals (populated on first use) ---
_session = None
_tokenizer = None
_model_available: bool | None = None
# Which profile's verdict `_model_available` reflects. Profile awareness means
# the availability verdict is PER-PROFILE: without the key, an in-process env
# switch (tests, long-lived Hermes server) would serve a stale minilm verdict
# to fake or vice versa.
_profile_cache_key: str | None = None
# None = not yet checked; True = checksum verified at load; False = mismatch
# (model present but rejected). availability_status() surfaces this so doctor
# does not report a checksum-rejected model as healthy (cubic-2, #36 M15).
_model_checksum_ok: bool | None = None
# True if the model PASSED checksum but then FAILED to load (corrupt
# tokenizer.json, unparseable ONNX, etc.). Distinct from a checksum mismatch so
# availability_status can report an accurate reason (cubic-2 final-critic).
_model_load_failed: bool = False
# WHICH artifact failed its load-path checksum ("model" | "tokenizer"; None
# until a mismatch fires). The machine-readable reason stays
# model_checksum_mismatch for lockstep compatibility — this attribute exists
# so availability_status()/doctor can name the right FILE in their text
# instead of blaming minilm.onnx for a tokenizer.json mismatch (#418).
_checksum_failed_artifact: str | None = None
_MODEL_DIM = 384

# sha256 pinned for minilm.onnx: the original operator-box ONNX export of
# all-MiniLM-L6-v2 (LFS commit 3240ea1a0cf3d972f6a7d472cee73abaddfc038d /
# release asset model-minilm-bbd7b466), NOT the public Xenova onnx/model.onnx
# export. Now a RE-EXPORT of the registry value so `embed_profiles` stays the
# single source of truth; kept as this module attribute because tests
# monkeypatch it here and `verify_checksum` resolves its default at call time
# via this name (#36 M15; issue #63 8.1 keeps that contract intact).
_MODEL_SHA256 = _profiles.MINILM_SHA256

# sha256 pinned for tokenizer.json (issue #418): the checked-in LFS artifact
# (LFS oid IS the content digest). Re-export of the registry value so
# `embed_profiles` stays the single source of truth; kept as this module
# attribute for the same test-patching contract as `_MODEL_SHA256`.
_TOKENIZER_SHA256 = _profiles.TOKENIZER_SHA256

# Default source for a lazy download when the model file is absent. This is
# the widely-used Xenova ONNX export of all-MiniLM-L6-v2 (same architecture/
# dim, but NOT guaranteed byte-identical to `_MODEL_SHA256` — different ONNX
# export toolchains/opsets produce different bytes for the same weights).
# Override with ZMEM_MODEL_URL to point at a build that matches the pinned
# checksum, or place the file manually at <models_dir>/minilm.onnx. Either
# way, a checksum mismatch never crashes — it just falls through to the
# no-embeddings path (see `_try_download_model`).
_DEFAULT_MODEL_URL = (
    "https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/main/onnx/model.onnx"
)

# Resolved fresh on every call so tests and long-lived servers observe env
# changes without cache surprises. An unknown profile name returns "" here
# (treated as unavailable); the CLI refuses it with exit 2 long before any
# embed attempt, so this path is defense-in-depth, not primary validation.
def current_profile_name(environ=None) -> str:
    try:
        return _profiles.resolve_active_profile(environ)
    except _profiles.ProfileError:
        return ""


_fake_warned_once = False


# --- ONNX runtime resource policy (issue #473) -------------------------------
# Both ONNX sessions in this repo (the minilm embedder here and the
# cross-encoder in storelib) construct explicit SessionOptions from ONE
# resolver so intra/inter-op thread pools and execution-spin behavior are
# bounded and inspectable instead of falling to onnxruntime defaults
# (observed: unbounded pools ≈27 threads per recall process).
#
# Env overrides (validated; invalid values fall back to the documented
# defaults and are REPORTED, never crashed on, never silently unbounded):
#   ZMEM_ORT_INTRA_THREADS  int >= 1 and <= 64   (default min(4, cpu_count))
#   ZMEM_ORT_INTER_THREADS  int >= 1 and <= 64   (default 1)
#   ZMEM_ORT_DISABLE_SPIN   0 | 1                (default 1 — spin disabled)
#
# Execution mode defaults to sequential where the installed runtime supports
# it; BOTH spin keys (intra-op and inter-op allow_spinning) are disabled when
# the runtime accepts session-config entries, each guarded individually per
# installed-runtime support (an unsupported key is recorded in the
# diagnostic, never fatal).
_RESOURCE_MAX_THREADS = 64
_RESOURCE_DEFAULT_INTRA = 4
_RESOURCE_DEFAULT_INTER = 1
# Last options object handed to InferenceSession (inspection seam for
# tests/diagnostics; None until a session is constructed).
_last_session_options = None
# [[env_name, raw_value], ...] recorded by the most recent policy resolution.
_last_invalid_resource_overrides: list[list[str]] = []


def _default_intra_threads() -> int:
    try:
        cpus = os.cpu_count() or 1
    except Exception:
        cpus = 1
    return max(1, min(_RESOURCE_DEFAULT_INTRA, cpus))


def resolve_resource_policy(environ=None) -> dict:
    """Resolve the effective ONNX resource policy from defaults + env.

    Pure and side-effect-free apart from recording invalid overrides for the
    availability diagnostic. Returns a dict with keys ``intra_threads``,
    ``inter_threads``, ``sequential``, ``disable_spin`` and ``invalid``
    (list of [env_name, raw_value] pairs).
    """
    env = os.environ if environ is None else environ
    invalid: list[list[str]] = []

    def _int_env(name: str, default: int) -> int:
        raw = env.get(name)
        if raw is None or raw == "":
            return default
        try:
            value = int(raw)
        except (TypeError, ValueError):
            invalid.append([name, str(raw)])
            return default
        if value < 1 or value > _RESOURCE_MAX_THREADS:
            invalid.append([name, str(raw)])
            return default
        return value

    intra = _int_env("ZMEM_ORT_INTRA_THREADS", _default_intra_threads())
    inter = _int_env("ZMEM_ORT_INTER_THREADS", _RESOURCE_DEFAULT_INTER)
    spin_raw = env.get("ZMEM_ORT_DISABLE_SPIN")
    disable_spin = True
    if spin_raw is not None and spin_raw != "":
        if spin_raw in ("0", "1"):
            disable_spin = spin_raw == "1"
        else:
            invalid.append(["ZMEM_ORT_DISABLE_SPIN", str(spin_raw)])
    global _last_invalid_resource_overrides
    _last_invalid_resource_overrides = [list(pair) for pair in invalid]
    return {
        "intra_threads": intra,
        "inter_threads": inter,
        "sequential": True,
        "disable_spin": disable_spin,
        "invalid": invalid,
    }


def _resource_options(ort):
    """Build an ``ort.SessionOptions`` from the resolved resource policy.

    Returns None when the installed runtime (or a test stub) exposes no
    ``SessionOptions`` surface — callers then construct their session exactly
    as before (recorded in the diagnostic, never fatal). Unsupported
    execution-mode or spin-key surfaces degrade per-field the same way.
    """
    policy = resolve_resource_policy()
    opts_cls = getattr(ort, "SessionOptions", None)
    if opts_cls is None:
        return None
    try:
        opts = opts_cls()
    except Exception:
        return None
    try:
        opts.intra_op_num_threads = policy["intra_threads"]
    except Exception:
        pass
    try:
        opts.inter_op_num_threads = policy["inter_threads"]
    except Exception:
        pass
    if policy["sequential"]:
        mode = getattr(getattr(ort, "ExecutionMode", None), "ORT_SEQUENTIAL", None)
        if mode is not None:
            try:
                opts.execution_mode = mode
            except Exception:
                pass
    if policy["disable_spin"]:
        for key in ("session.intra_op.allow_spinning",
                    "session.inter_op.allow_spinning"):
            try:
                opts.add_session_config_entry(key, "0")
            except Exception:
                pass
    global _last_session_options
    _last_session_options = opts
    return opts


def resource_policy_status() -> dict:
    """Effective + invalid resource policy for availability_status()."""
    policy = resolve_resource_policy()
    return {
        "intra_op_num_threads": policy["intra_threads"],
        "inter_op_num_threads": policy["inter_threads"],
        "execution_mode": "sequential" if policy["sequential"] else "default",
        "intra_op_allow_spinning": (not policy["disable_spin"]),
        "inter_op_allow_spinning": (not policy["disable_spin"]),
        "invalid_overrides": [list(p) for p in policy["invalid"]],
        "session_constructed": _last_session_options is not None,
    }


def warn_fake_active(profile_name: str | None = None) -> None:
    """One-time-per-process operator guard for the `fake` profile.

    Called by WRITE surfaces (add/update/ingest) before they embed: hooks'
    short-lived recall processes stay quiet on read paths, but any store that
    starts accumulating fake vectors announces itself loudly on stderr — a
    forgotten ZMEM_EMBED_PROFILE=fake export must never silently corrupt a
    real store with placeholder vectors.

    `profile_name` lets EXPLICIT conversions (`reembed --all --profile fake`)
    pass the profile actually being applied — the environment may still be
    unset/minilm there, and keying the warning off env alone was the silent-
    destruction hole from the zax review round B2.
    """
    global _fake_warned_once
    target = profile_name if profile_name is not None else current_profile_name()
    if _fake_warned_once or target != "fake":
        return
    _fake_warned_once = True
    try:
        print(
            "[zmem] WARNING: ZMEM_EMBED_PROFILE=fake is active — writes will "
            "store deterministic 16-dim PLACEHOLDER vectors, not semantic "
            "embeddings. This profile is for model-absent tests/CI only; unset "
            "the variable before real use.",
            file=sys.stderr,
        )
    except Exception:
        pass


# The plugin's bundled models directory, relative to this script. Kept as a
# module-level constant so tests can redirect it deterministically without
# touching the real file layout.
_BUNDLED_MODELS_DIR = Path(__file__).parent.parent / "models"


def _models_dir_usable(path: Path | None) -> bool:
    """Cheap, never-raising check that a models dir can serve the embedding
    model. The model file is the only one whose absence makes embeddings
    unavailable at load time, so its presence is the discriminator used to
    decide whether a candidate dir is worth preferring. Everything else (token
    consistency, checksum, importability) is validated later by the loaders."""
    if path is None:
        return False
    try:
        return (path / "minilm.onnx").is_file()
    except OSError:
        return False


def _resolve_models_dir() -> Path:
    """Resolve the models directory.

    ZMEM_MODELS_DIR overrides the default models directory. It is supported
    both as a test affordance (tests point it at an empty/missing dir so they
    never touch a real installed model) AND as a production configuration
    knob (point it at a populated, checksum-verified models dir, e.g. a shared
    model cache across checkouts).

    When ZMEM_MODELS_DIR is unset, prefer the plugin's bundled models
    directory. If the bundled dir has no model file, fall back to the box-wide
    shared models cache (the 'models' sibling of the store data dir) so
    embeddings keep working without any env var on hosts where the installed
    model lives in the shared cache but not in this checkout. If neither has a
    model, return the bundled dir (the pre-fallback default) so downstream
    code reports the usual model_file_missing state instead of raising.
    """
    override = os.environ.get("ZMEM_MODELS_DIR")
    if override:
        return Path(override)
    bundled = _BUNDLED_MODELS_DIR
    if _models_dir_usable(bundled):
        return bundled
    try:
        import host  # local import: avoid import-time coupling at module load
        shared = Path(host.resolve_store_path()).parent / "models"
        if _models_dir_usable(shared):
            return shared
    except Exception:
        pass  # never raise; fall through to the bundled default below
    return bundled


def local_backend_absence_status() -> dict | None:
    """Describe a conclusively absent backend without importing its runtime."""
    profile = current_profile_name()
    if not profile or profile == "fake" or _session is not None:
        return None

    missing = []
    for module in ("onnxruntime", "tokenizers", "numpy"):
        try:
            if importlib.util.find_spec(module) is None:
                missing.append(module)
        except (ImportError, ValueError):
            # A broken import spec is not proof that the package is absent.
            return None

    try:
        models_dir = _resolve_models_dir()
        if missing:
            reason = "imports_missing"
        elif not (models_dir / "minilm.onnx").is_file():
            if os.environ.get("ZMEM_MODEL_AUTODOWNLOAD") == "1":
                return None
            reason = "model_file_missing"
        elif not (models_dir / "tokenizer.json").is_file():
            reason = "tokenizer_missing"
        else:
            return None
    except (OSError, RuntimeError, ValueError):
        return {"available": False, "reason": "imports_missing", "missing_imports": missing} if missing else None
    return {"available": False, "reason": reason, "missing_imports": missing,
            "models_dir": str(models_dir)}


def local_backend_unavailable_reason() -> str | None:
    status = local_backend_absence_status()
    return status["reason"] if status is not None else None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_deep_ck_cache: dict = {}


def verify_checksum_cached(path: Path, expected: str | None = None):
    """Deep hash of `path` with POSITIVE-result memoization keyed on
    (mtime, size).

    Doctor's diagnostic pass needs an authoritative pin verdict even when no
    load has happened yet this process — but re-hashing a ~90 MB model on
    every doctor invocation is wasted I/O for the healthy case. A VERIFIED
    file whose (mtime,size) is unchanged skips the rehash; mismatches are
    NEVER cached, so tampering stays instantly visible and repairing the file
    flips back to verified once its stats change.
    Returns True / False / None (file unreadable), like a three-state probe.
    """
    try:
        stt = path.stat()
        key = (str(path), stt.st_mtime_ns, stt.st_size)
    except OSError:
        return None
    cached = _deep_ck_cache.get(key)
    if cached is not None:
        return cached
    verdict = bool(verify_checksum(path, expected))
    if verdict:
        _deep_ck_cache[key] = True
    return verdict


def verify_checksum(path: Path, expected: str | None = None) -> bool:
    """True iff `path` exists and its sha256 matches `expected`. Never raises.

    `expected` defaults to the live value of the module-level `_MODEL_SHA256`
    (looked up at call time, NOT bound at function-definition time — this is
    what lets tests override it via monkeypatching the module attribute).
    """
    if expected is None:
        expected = _MODEL_SHA256
    try:
        return path.is_file() and _sha256_file(path) == expected
    except OSError:
        return False


def _redact_url_for_logging(url: str) -> str:
    """Return `url` with any credentials/tokens stripped, safe to print/log.

    `ZMEM_MODEL_URL` is user/environment-controlled and can legitimately carry
    credentials (`https://user:token@host/path`) or a presigned-style query
    string (`?sig=...`, `?token=...`). Neither should ever reach stderr/logs.
    Keeps the message actionable (scheme, host, and path survive) while
    dropping userinfo entirely and redacting the query STRING AS A WHOLE.
    Uses `urllib.parse` rather than a regex so this can't be fooled by
    unusual-but-valid URL syntax. Never raises: an unparseable `url` is
    returned as a fixed placeholder rather than echoed verbatim.

    The WHOLE query goes, not just the values. An earlier version preserved
    parameter names and replaced only values (`?sig=REDACTED`), which still
    leaks a valueless query token: `?<token>` contains no `=`, so the secret
    IS the parameter name and was echoed verbatim. Parameter names are
    user-controlled and cannot be assumed non-sensitive, and knowing which
    parameters were present is not worth having to reason about which of them
    happen to be safe.
    """
    import urllib.parse

    try:
        parts = urllib.parse.urlsplit(url)
        netloc = parts.hostname or ""
        if parts.port:
            netloc += f":{parts.port}"
        redacted_query = "REDACTED" if parts.query else ""
        return urllib.parse.urlunsplit(
            (parts.scheme, netloc, parts.path, redacted_query, "")
        )
    except Exception:
        return "<redacted>"


def _try_download_model(
    model_path: Path, url: str | None = None, expected_sha256: str | None = None
) -> bool:
    """Best-effort lazy download of the model file with checksum verification.

    Fail-open by design: any exception, a network error, or a checksum
    mismatch returns False and leaves the caller to degrade to the
    no-embeddings path. Never raises, never leaves a partial/corrupt file at
    `model_path` (downloads to a uniquely-named .part sibling first — unique
    per attempt via pid + random suffix, so concurrent download attempts
    from separate processes never collide on the same intermediate file —
    only renamed into place after the checksum passes).
    """
    import urllib.request

    resolved_url = url or os.environ.get("ZMEM_MODEL_URL", _DEFAULT_MODEL_URL)
    safe_url = _redact_url_for_logging(resolved_url)
    # Unique per-attempt temp name (pid + random suffix) so two concurrent
    # download attempts (e.g. multiple hook processes racing on first use)
    # never write to the same intermediate file.
    tmp_path = model_path.with_suffix(
        f"{model_path.suffix}.{os.getpid()}.{os.urandom(4).hex()}.part"
    )
    try:
        model_path.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(resolved_url, timeout=30) as resp:
            with open(tmp_path, "wb") as out:
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
        if not verify_checksum(tmp_path, expected_sha256):
            # Loud, actionable failure (safe-by-default preserved: we discard
            # the mismatched file and fall through to no-embeddings, NEVER load
            # an unverified binary). The default Xenova URL is documented (PLAN
            # §7-P10, #37 L14) as NOT byte-identical to the pinned checksum, so
            # a fresh-clone autodownload will fail-closed by design. Surface the
            # expected sha256 so the operator can verify their own replacement,
            # and name the two working remediation paths (#37 L14).
            expected = expected_sha256 or _MODEL_SHA256
            print(
                f"WARNING: zmem embedding model unavailable — downloaded model "
                f"from {safe_url} failed checksum verification "
                f"(expected sha256 {expected}). This is a KNOWN state, not a "
                f"bug in your setup: the default download URL is not "
                f"byte-identical to the pinned checksum (different ONNX export "
                f"toolchains produce different bytes for the same weights; see "
                f"PLAN.md §7-P10). zmem will run in degraded (no-embeddings) "
                f"mode — recall falls back to FTS5, consolidate to lexical "
                f"clustering. To enable embeddings, either (a) set "
                f"ZMEM_MODEL_URL to a build whose sha256 matches {expected}, "
                f"or (b) place a verified minilm.onnx at {model_path}.",
                file=sys.stderr,
            )
            return False
        if not model_path.is_file():
            # Avoid unnecessary churn if another concurrent attempt already
            # completed successfully; both would be verified-correct copies
            # of the same nominal model, so either landing is fine.
            tmp_path.replace(model_path)
        return True
    except Exception:
        return False
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def _check_available() -> bool:
    """Check if onnxruntime + tokenizers + model files are all present.

    If the model file is missing, attempts a lazy download (checksum-
    verified) ONLY when explicitly opted in via ZMEM_MODEL_AUTODOWNLOAD=1.
    This is opt-in, not opt-out: by default zmem never makes an unsolicited
    network call, to honor the project's local-first / zero-cloud-dependency
    promise. Download failure of any kind is silent and falls through to
    the no-embeddings path; it never raises.

    Profile-aware (issue #63): the `fake` profile needs neither deps nor
    files — it short-circuits to available. The cached verdict is keyed on
    the active profile so an env switch is never masked by a stale bool.
    """
    global _model_available, _profile_cache_key
    prof = current_profile_name()
    if _model_available is not None and _profile_cache_key == prof:
        return _model_available
    # NOTE (PRR-011): _profile_cache_key is committed ONLY after every probe
    # below succeeds — assigning it up-front could pin a stale verdict for
    # this profile if a probe raises mid-way.
    if not prof:
        # Unknown ZMEM_EMBED_PROFILE value. Unreachable via the CLI (it
        # refuses at dispatch); degrade here so library callers can't be
        # crashed by env content.
        _model_available = False
        return False
    if prof == "fake":
        _profile_cache_key = prof
        _model_available = True
        return True
    try:
        load_configured_onnxruntime()
        from tokenizers import Tokenizer  # noqa: F401
        import numpy  # noqa: F401
    except (ImportError, LocalProviderError, OSError):
        _profile_cache_key = prof
        _model_available = False
        return False
    models_dir = _resolve_models_dir()
    model_path = models_dir / "minilm.onnx"
    tok_path = models_dir / "tokenizer.json"
    if not model_path.is_file() and os.environ.get("ZMEM_MODEL_AUTODOWNLOAD", "0") == "1":
        _try_download_model(model_path)
    ok = model_path.is_file() and tok_path.is_file()
    _profile_cache_key = prof
    _model_available = ok
    return ok


def _ensure_loaded(*, notice=True):
    """Lazy-load the ONNX session and tokenizer. Called on first embed."""
    global _session, _tokenizer, _model_available, _model_checksum_ok, _model_load_failed, _checksum_failed_artifact
    if _session is not None:
        return
    if current_profile_name() == "fake":
        return  # fake embeds never touch the session/tokenizer stack
    def report_degraded(reason=None):
        if notice:
            _maybe_notice_degraded(reason)

    if not _check_available():
        report_degraded()
        return
    try:
        ort = load_configured_onnxruntime()
    except (ImportError, LocalProviderError, OSError):
        _model_available = False
        report_degraded()
        return
    from tokenizers import Tokenizer

    models_dir = _resolve_models_dir()
    model_path = models_dir / "minilm.onnx"
    # Verify the model's integrity on the LOAD path too, not just the download
    # path. _check_available only tests is_file(); without this gate, an attacker
    # able to write to ZMEM_MODELS_DIR (or control the env var) could swap in an
    # arbitrary ONNX binary that onnxruntime would load and execute. The pinned
    # _MODEL_SHA256 is the trust root (a code constant, not attacker-writable).
    # On mismatch we fail OPEN to the degraded no-embeddings path rather than
    # executing an unverified model. (#36 M15.)
    #
    # TOCTOU closure (zax-review round): read the file ONCE and verify/load the
    # same buffer — hashing a path and then re-opening it for the session left a
    # swap-in window between the two operations.
    try:
        model_bytes = model_path.read_bytes()
        actual_sha = hashlib.sha256(model_bytes).hexdigest()
    except OSError:
        _model_available = False
        _model_checksum_ok = False
        _checksum_failed_artifact = "model"
        # Unreadable model file: availability_status() reports this as a
        # checksum mismatch via the _model_checksum_ok=False ladder — pin the
        # same slug here so the notice vocabulary stays single-sourced.
        report_degraded("model_checksum_mismatch")
        return
    if actual_sha != _MODEL_SHA256:  # call-time attr: tests patch it
        _model_available = False
        _model_checksum_ok = False
        _checksum_failed_artifact = "model"
        try:
            print(
                "[zmem] WARNING: refusing to load minilm.onnx — checksum mismatch "
                "(the file at the models dir does not match the pinned SHA-256). "
                "Falling back to degraded FTS5/lexical operation. Re-install the "
                "model or set ZMEM_MODEL_URL to a source matching the pinned "
                "checksum plus ZMEM_MODEL_AUTODOWNLOAD=1.",
                file=sys.stderr,
            )
        except Exception:
            pass
        report_degraded()
        return
    # Tokenizer pin (#418): read tokenizer.json ONCE and verify the digest of
    # the SAME buffer the Tokenizer is constructed from below — the #36 M15
    # verify-then-reopen closure extended to the second executed artifact. A
    # mismatch fails OPEN to the degraded path exactly like a model mismatch;
    # the reason stays model_checksum_mismatch (lockstep vocabulary) while
    # _checksum_failed_artifact names the file for doctor's remediation text.
    try:
        tok_bytes = (models_dir / "tokenizer.json").read_bytes()
        tok_actual = hashlib.sha256(tok_bytes).hexdigest()
    except OSError:
        _model_available = False
        _model_checksum_ok = False
        _checksum_failed_artifact = "tokenizer"
        report_degraded("model_checksum_mismatch")
        return
    if tok_actual != _TOKENIZER_SHA256:  # call-time attr: tests patch it
        _model_available = False
        _model_checksum_ok = False
        _checksum_failed_artifact = "tokenizer"
        try:
            print(
                "[zmem] WARNING: refusing to load tokenizer.json — checksum "
                "mismatch (the file at the models dir does not match the pinned "
                "SHA-256). Falling back to degraded FTS5/lexical operation. "
                "Restore the pinned bytes: copy the tokenizer.json bundled with "
                "your zmem plugin install (skills/memory/models/tokenizer.json) "
                "into the resolved models dir, or fetch the upstream "
                "Xenova/all-MiniLM-L6-v2 tokenizer.json — its SHA-256 must "
                "equal the pin (run `zmem doctor` for details).",
                file=sys.stderr,
            )
        except Exception:
            pass
        report_degraded()
        return
    # Load the session + tokenizer. A digest-VERIFIED but still unloadable
    # artifact (unparseable ONNX, broken tokenizers install) must fail OPEN to
    # the degraded path, not propagate into unguarded callers (add/
    # hybrid-search hard-failing). This mirrors the checksum-mismatch
    # fail-open above (cubic-1/2, #36 M15 residual).
    try:
        _sess_opts = _resource_options(ort)
        if _sess_opts is None:
            _session = ort.InferenceSession(model_bytes)
        else:
            _session = ort.InferenceSession(model_bytes, sess_options=_sess_opts)
        _tokenizer = Tokenizer.from_buffer(tok_bytes)
        _tokenizer.enable_padding(length=128)
        _tokenizer.enable_truncation(max_length=128)
        _model_checksum_ok = True
    except Exception as exc:
        _model_available = False
        # The checksum PASSED but the load failed (corrupt tokenizer.json,
        # unparseable ONNX). Record a DISTINCT flag so availability_status can
        # report an accurate reason (model_load_failed, not a checksum mismatch)
        # rather than conflating the two (cubic-2 final-critic).
        _model_load_failed = True
        try:
            print(
                "[zmem] WARNING: failed to load the embedding model/tokenizer "
                f"({type(exc).__name__}); falling back to degraded FTS5/lexical "
                "operation. Re-install the model files or check ZMEM_MODELS_DIR.",
                file=sys.stderr,
            )
        except Exception:
            pass
        report_degraded()


def _embed_text_local(text: str) -> bytes | None:
    """Generate an L2-normalized embedding blob for the given text.

    Dimensions follow the active profile: 384-d (1536 bytes) for `minilm`,
    16-d (64 bytes) for `fake`. Returns a packed float32 blob suitable for
    sqlite-vec, or None if the embedding infrastructure is unavailable.
    """
    if not text or not text.strip():
        return None
    if current_profile_name() == "fake":
        return _profiles.fake_embed(text)
    _ensure_loaded()
    if _session is None or _tokenizer is None:
        return None

    import numpy as np

    encoded = _tokenizer.encode(text)
    input_ids = np.array([encoded.ids], dtype=np.int64)
    attention_mask = np.array([encoded.attention_mask], dtype=np.int64)

    inputs = {"input_ids": input_ids, "attention_mask": attention_mask}
    if len(_session.get_inputs()) > 2:
        inputs["token_type_ids"] = np.zeros_like(input_ids)

    outputs = _session.run(None, inputs)
    last_hidden = outputs[0]  # [1, seq_len, 384]

    # Mean pooling with attention mask
    mask = attention_mask[:, :, None].astype(np.float32)
    summed = (last_hidden * mask).sum(axis=1)
    counts = np.clip(mask.sum(axis=1), 1e-8, None)
    pooled = summed / counts

    # L2 normalize
    norm = np.linalg.norm(pooled, axis=1, keepdims=True)
    pooled = pooled / np.clip(norm, 1e-8, None)

    return struct.pack(f"{_MODEL_DIM}f", *pooled[0])


def _embedding_worker_enabled() -> bool:
    """Return whether this process explicitly opted into the local worker."""
    return os.environ.get("ZMEM_EMBEDDING_WORKER") == "1"


def _worker_diagnostics_enabled(purpose: str | None) -> bool:
    """Availability may consult the worker for its default and recall surfaces."""
    return _embedding_worker_enabled() and purpose in (None, "recall")


def managed_profile_enabled() -> bool:
    return (os.environ.get(_profiles.PROFILE_ENV) or "").strip().lower() == "managed"


def embed_text(text: str, *, purpose: str | None = None,
               expected_marker: str | None = None) -> bytes | None:
    """Generate an embedding, routing only explicit recall work to the worker."""
    if managed_profile_enabled():
        from managed_provider import ProviderError, pack_vector, run, selected_embedding

        if not text or not text.strip():
            return None
        try:
            provider = selected_embedding()
            if expected_marker is not None and provider.space.marker != expected_marker:
                return None
            kind = "query" if purpose == "recall" else "document"
            vectors = run(provider, kind, [text])
            return pack_vector(vectors[0])
        except ProviderError:
            return None
    if expected_marker is not None:
        return None
    if purpose == "recall" and _embedding_worker_enabled():
        if not text or not text.strip():
            return None
        try:
            import embedding_client

            return embedding_client.embed(text)
        except Exception:
            # The fallback reason must not contain query or exception data.
            try:
                print("[zmem] embedding-worker=fallback reason=client-error", file=sys.stderr)
            except OSError:
                pass
            return None
    return _embed_text_local(text)


def cosine_similarity_from_blob(blob1: bytes, blob2: bytes) -> float:
    """Compute cosine similarity between two float32 blobs."""
    import numpy as np

    v1 = np.frombuffer(blob1, dtype=np.float32)
    v2 = np.frombuffer(blob2, dtype=np.float32)
    if len(v1) != len(v2):
        return 0.0
    return float(np.dot(v1, v2))


def is_available(*, purpose: str | None = None) -> bool:
    """Public API: check if embeddings are available without loading the model."""
    if managed_profile_enabled():
        from managed_provider import ProviderError, selected_embedding

        try:
            selected_embedding()
            return True
        except ProviderError:
            return False
    if _worker_diagnostics_enabled(purpose):
        try:
            import embedding_client

            return bool(embedding_client.availability_status().get("available"))
        except Exception:
            return False
    return _check_available()


def availability_status(*, purpose: str | None = None) -> dict:
    """Public availability diagnostic (issue #473): the base report plus the
    effective ONNX resource policy (`resource_options` key — caps, spin
    policy, and any invalid env overrides recorded by the last policy
    resolution)."""
    if managed_profile_enabled():
        from managed_provider import ProviderError, selected_embedding

        try:
            provider = selected_embedding()
        except ProviderError:
            return {"available": False, "reason": "managed_configuration_invalid"}
        # Configuration selects the provider without making an inference
        # request. Health and availability checks must remain passive, so do
        # not claim the remote/local model has been verified here.
        return {"available": True, "reason": "managed_configured_unverified",
                "effective_lane": "unverified",
                "lane_reason": "managed_provider_not_probed",
                "profile": "managed",
                "space": provider.space.identity, "device": provider.backend.device,
                "dim": provider.space.dimensions}
    if _worker_diagnostics_enabled(purpose):
        try:
            import embedding_client

            return embedding_client.availability_status()
        except Exception:
            return {"available": False, "reason": "worker_unavailable"}

    base = _availability_status_impl()
    # Keep the requested profile distinct from the backend that recall can
    # actually use.  In particular, an unset profile means MiniLM, while an
    # unavailable MiniLM backend means lexical retrieval.  This diagnostic is
    # presence-only and never loads or downloads a model.
    try:
        requested_profile = _profiles.resolve_active_profile()
    except _profiles.ProfileError:
        requested_profile = str(_profiles.get_env_raw() or "").strip().lower() or "unknown"
    available = base.get("available") is True
    base["requested_profile"] = requested_profile
    # Presence does not verify model loading or the store's vector lane.
    base["effective_lane"] = "unverified" if available else "lexical"
    base["lane_reason"] = (
        "model_and_store_not_verified" if available
        else base.get("reason") or "unavailable"
    )
    try:
        base["resource_options"] = resource_policy_status()
    except Exception:
        base["resource_options"] = {"error": "unavailable"}
    return base


def _availability_status_impl() -> dict:
    """Structured, shallow availability diagnostic for stats/doctor/warnings.

    Returns a dict describing WHY embeddings are (un)available, computed fresh
    on each call (NOT cached) so it reflects the current filesystem/import
    state at the call site:

        {
          "available": bool,            # True iff deps import AND both files exist
                                        #   (AND the model passed checksum if loaded)
          "reason": str | None,         # 'ok' | 'imports_missing' |
                                        # 'model_file_missing' | 'tokenizer_missing' |
                                        # 'model_checksum_mismatch' |
                                        # 'model_load_failed' | 'unknown_profile' | None
          "missing_imports": list[str], # subset of onnxruntime/tokenizers/numpy
          "models_dir": str,            # resolved models dir (ZMEM_MODELS_DIR or default)
          "interpreter": str,           # sys.executable — which Python is resolving deps
          "model_file": bool,           # minilm.onnx present?
          "tokenizer_file": bool,       # tokenizer.json present?
          "checksum_ok": bool | None,   # None=not yet checked, True=verified,
                                        #   False=rejected at load (M15)
          "load_failed": bool,          # load failure flag (distinct from mismatch)
          "profile": str,               # active embedding profile name (''=invalid env)
          "dim": int | None,            # that profile's vector dim (None if invalid)
          "note": str,                  # only present on model_checksum_mismatch:
                                        # names the Xenova-ONNX vs PyTorch-weights
                                        # distinction so operators never "fix" a
                                        # mismatch by disabling verification (#63 8.1)
        }

    Presence-only: checks importability + file existence. NEVER hashes the
    model, NEVER loads the ONNX session, NEVER triggers autodownload, NEVER
    raises. This is deliberately distinct from the cached `is_available()`/
    `_check_available()` fast path used by the embed hot-path: that one caches
    a bool for speed; this one inspects current state for diagnostics. In a
    short-lived CLI process they never disagree; in a long-lived process
    (e.g. the Hermes server) this reflects install state at call time, which
    is exactly what startup/diagnostic logging needs.
    """
    missing: list[str] = []
    for mod in ("onnxruntime", "tokenizers", "numpy"):
        try:
            if mod == "onnxruntime":
                load_configured_onnxruntime()
            else:
                __import__(mod)
        except Exception:
            missing.append(mod)
    models_dir = _resolve_models_dir()
    # Guard the file probes: Path.is_file() can raise OSError (e.g. a
    # permission-denied or otherwise inaccessible models dir) on Python 3.11+.
    # The function's contract is "NEVER raises" — treat any FS error as
    # "file not available" so stats/doctor/warning paths stay diagnostic.
    try:
        model_file = (models_dir / "minilm.onnx").is_file()
    except (OSError, ValueError):
        model_file = False
    try:
        tokenizer_file = (models_dir / "tokenizer.json").is_file()
    except (OSError, ValueError):
        tokenizer_file = False

    # Resolve the profile WITHOUT crashing on an unknown value: the raw env
    # string goes into the report so the operator sees exactly what they set.
    try:
        prof = _profiles.resolve_active_profile()
    except _profiles.ProfileError:
        prof = ""
    if not prof:
        return {
            "available": False,
            "reason": "unknown_profile",
            "missing_imports": missing,
            "models_dir": str(models_dir),
            "interpreter": sys.executable or "",
            "model_file": model_file,
            "tokenizer_file": tokenizer_file,
            "checksum_ok": None,
            "load_failed": _model_load_failed,
            "profile": (_profiles.get_env_raw() or "").strip().lower(),
            "dim": None,
        }

    prof_entry = _profiles.PROFILES[prof]
    base_note: dict = {"profile": prof, "dim": prof_entry["dim"]}

    if prof == "fake":
        # No deps/files needed for the hash embedder; probe results are
        # informational only. Checked BEFORE the deps gate so a fake-profile
        # CI box without onnxruntime still reads available=True — matching
        # `_check_available` exactly.
        return {**base_note, "available": True, "reason": "ok",
                "missing_imports": [], "models_dir": str(models_dir),
                "interpreter": sys.executable or "", "model_file": model_file,
                "tokenizer_file": tokenizer_file, "checksum_ok": None,
                "load_failed": _model_load_failed}
    if missing:
        return {**base_note, "available": False, "reason": "imports_missing",
                "missing_imports": missing, "models_dir": str(models_dir),
                "interpreter": sys.executable or "", "model_file": model_file,
                "tokenizer_file": tokenizer_file, "checksum_ok": None,
                "load_failed": _model_load_failed}
    if not model_file:
        return {**base_note, "available": False, "reason": "model_file_missing",
                "missing_imports": missing, "models_dir": str(models_dir),
                "interpreter": sys.executable or "", "model_file": model_file,
                "tokenizer_file": tokenizer_file, "checksum_ok": None,
                "load_failed": _model_load_failed}
    if not tokenizer_file:
        return {**base_note, "available": False, "reason": "tokenizer_missing",
                "missing_imports": missing, "models_dir": str(models_dir),
                "interpreter": sys.executable or "", "model_file": model_file,
                "tokenizer_file": tokenizer_file, "checksum_ok": None,
                "load_failed": _model_load_failed}
    if _model_load_failed:
        # Checksum PASSED but the model/tokenizer failed to load (corrupt
        # tokenizer.json, unparseable ONNX). Distinct from a checksum mismatch
        # so the diagnostic is accurate (cubic-2 final-critic).
        return {**base_note, "available": False, "reason": "model_load_failed",
                "missing_imports": missing, "models_dir": str(models_dir),
                "interpreter": sys.executable or "", "model_file": model_file,
                "tokenizer_file": tokenizer_file, "checksum_ok": True,
                "load_failed": _model_load_failed}
    if _model_checksum_ok is False:
        # Files present, but the load path already REJECTED the model on a
        # checksum mismatch (M15). Report unavailable so doctor does not show a
        # checksum-rejected model as healthy (cubic-2). `_model_checksum_ok` is
        # None until the first load attempt; a short-lived CLI process that has
        # not yet embedded leaves it None (treated as 'ok' here — the checksum
        # gate fires on first embed).
        return {**base_note, "available": False,
                "reason": "model_checksum_mismatch", "note": prof_entry["notes"],
                "missing_imports": missing, "models_dir": str(models_dir),
                "interpreter": sys.executable or "", "model_file": model_file,
                "tokenizer_file": tokenizer_file, "checksum_ok": False,
                "checksum_artifact": _checksum_failed_artifact,
                "load_failed": _model_load_failed}
    return {**base_note, "available": True, "reason": "ok",
            "missing_imports": missing, "models_dir": str(models_dir),
            "interpreter": sys.executable or "", "model_file": model_file,
            "tokenizer_file": tokenizer_file, "checksum_ok": _model_checksum_ok,
            "load_failed": _model_load_failed}


# Issue #131: the degradation reasons that activate the once-per-data-dir
# sentinel. These are exactly the non-'ok' availability_status() reasons that
# describe a degraded vector lane. The `fake` profile is a deliberate test
# setup (available=True) and never writes a notice.
_DEGRADED_REASONS = frozenset({
    "model_file_missing",
    "model_checksum_mismatch",
    "model_load_failed",
    "imports_missing",
    "tokenizer_missing",
    "unknown_profile",
})

DEGRADED_NOTICE_NAME = "embedding-degraded.notice"


def degraded_notice_dir(data_dir=None) -> Path:
    """Resolve the directory that holds the degradation sentinel (issue #131).

    ONE resolver shared by every surface — this writer, the store-side
    ``embedding-health`` command, and the recall hook's skip check. They
    previously each re-derived the "data dir" from the environment with
    DIFFERENT precedence (ZMEM_DATA-first here, dirname(ZMEM_STORE)-first in
    the hook), so a store/data divergence left the hook probing a directory
    that never received the sentinel: the skip check never engaged and every
    recall re-spawned the probe. Order: explicit argument, then ``ZMEM_DATA``,
    then the parent of the resolved store path (which applies ``expanduser``,
    so a ``~``-prefixed value resolves to the home dir instead of a literal
    ``~`` directory under the process cwd).
    """
    if data_dir is not None:
        return Path(data_dir)
    env_data = os.environ.get("ZMEM_DATA")
    if env_data:
        return Path(os.path.expanduser(env_data))
    import host  # lazy, like _resolve_models_dir's own host import
    return Path(host.resolve_store_path()).parent


def degraded_notice(reason: str, *, data_dir=None, now=None) -> bool:
    """Create the once-per-data-dir embedding-degradation sentinel (#131).

    Writes ``<data_dir>/embedding-degraded.notice`` with O_CREAT|O_EXCL so the
    first degraded process in a data directory records the state exactly once;
    every later process (any CLI, hook, or server) sees FileExistsError and
    moves on. Returns True only when THIS call created the file; False when it
    already exists or creation failed — a notice failure never breaks the
    caller (fail-open, like every other seam in this module).

    The data dir resolves through the shared ``degraded_notice_dir()`` helper
    (argument, then ``ZMEM_DATA``, then the resolved store path's parent), so
    the store-side health command and the recall hook look in the same place
    this writes.
    """
    if reason not in _DEGRADED_REASONS:
        raise ValueError("unknown embedding degradation reason")
    data_dir = degraded_notice_dir(data_dir)
    if now is None:
        try:
            # Function-local: storelib.schema imports this module at module
            # scope, so a module-scope back-import would be circular.
            from storelib.schema import now_iso
            now = now_iso()
        except Exception:
            import time
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    payload = (
        # The four-line shape is a BYTE CONTRACT (issue #131, pinned by
        # test_model_fallback's canonical-notice battery): reason /
        # models_dir / profile / timestamp. #418's artifact attribution
        # rides the CLI JSON and the write-path warning instead — NOT here
        # (review round 2: the extra line broke the pinned contract).
        f"reason={reason}\n"
        f"models_dir={_resolve_models_dir()}\n"
        f"profile={current_profile_name() or 'unknown'}\n"
        f"timestamp={now}\n"
    ).encode("utf-8")
    notice_path = data_dir / DEGRADED_NOTICE_NAME
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        # O_BINARY: on Windows a text-mode fd would translate the LF payload
        # to CRLF and break the notice's byte contract.
        fd = os.open(
            str(notice_path),
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
            0o644,
        )
    except OSError:
        # FileExistsError is an OSError: an existing sentinel and an
        # uncreatable one both return False — the creator bit is the signal.
        return False
    try:
        # os.write may write short. Loop until the payload is complete, and on
        # any failure REMOVE the O_EXCL-created file: a truncated or empty
        # sentinel would otherwise consume the once-per-data-directory bit
        # permanently (every later call sees FileExistsError and reports
        # notice_present for a file with no content).
        written = 0
        while written < len(payload):
            written += os.write(fd, payload[written:])
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(str(notice_path))
        except OSError:
            pass
        return False
    try:
        os.close(fd)
    except OSError:
        pass
    return True


def _maybe_notice_degraded(fallback_reason: str | None = None) -> None:
    """Best-effort sentinel write on a first-live-load failure (#131).

    Never raises: the degraded path is already the fail-open path, and a
    notice failure must not turn a degraded-but-working store into a broken
    one (pinned by test_notice_failure_does_not_break_fts_recall).
    """
    try:
        st = availability_status(purpose="write")
        reason = st.get("reason") or fallback_reason
        if reason and reason != "ok":
            degraded_notice(reason)
    except Exception:
        pass
