"""ZMem memory provider for Hermes Agent.

Bridges Hermes to the local-first ZMem cross-session memory store
(``~/.zmem/store.sqlite``) by shelling out to the ZMem ``store.py`` CLI. One
store, one schema, one code path — shared across Hermes, ZCode, Claude Code,
and Codex.

Surface 1 of the integration (passive recall + explicit memory tools + Tier-0
``core.md`` injection). The reflection loop is Surface 2 — three standalone
Python shell hooks under ``hooks/``. The network-access surface for a remote
Hermes is Surface 3 — the MCP server under ``server/``.

Install: drop this directory into ``~/.hermes/plugins/memory/zmem/`` (or set
``ZMEM_HOME`` to point at a zmem checkout). The provider auto-detects
``store.py`` relative to its own location when shipped inside the zmem repo,
so ``ZMEM_HOME`` is optional for a standalone install.

Issue #161: the provider also carries a typed configuration surface
(``get_config_schema`` / ``save_config``) persisted at
``<hermes_home>/zmem/config.json``; ``initialize`` merges it under the
environment (env vars always win per key). Trust model: the cwd fallback in
the config-path chain means a ``zmem/config.json`` committed inside an
opened workspace is trusted to select the transport endpoint and namespace
(the file is data — parsed, validated, fail-closed — but it does steer
network I/O; set ``ZMEM_HOME`` or pass ``hermes_home`` to override).
"""

from __future__ import annotations

import contextvars
import copy
import hashlib
import importlib.util
import json
import logging
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

_POSTGRES_PROVIDER_UNAVAILABLE = (
    "zmem passive recall is unavailable for the PostgreSQL hub in this Hermes "
    "provider. Use the direct MCP prefetch tool with reserve=true and call "
    "prefetch_ack after receiving the context."
)

try:
    from agent.memory_provider import MemoryProvider
except ModuleNotFoundError as _exc:
    # Only rewrap when the missing module is agent/agent.memory_provider itself.
    # A ModuleNotFoundError raised TRANSITIVELY (a broken sub-dependency inside
    # agent.memory_provider) carries a different `.name` and must propagate with
    # its original traceback so the operator sees the real cause — wrapping it
    # as "host module missing" here would misreport and hide it (PRR-003).
    if _exc.name not in {"agent", "agent.memory_provider"}:
        raise
    raise ImportError(
        "zmem: 'agent.memory_provider' could not be imported. It is provided by "
        "the Hermes host runtime (it is NOT a pip package and is intentionally "
        "not declared in requirements.txt), so this provider can only be loaded "
        "inside a Hermes host process that places it on sys.path. If you are "
        "seeing this outside Hermes, this import is expected to fail."
    ) from None

try:  # issue #162: use the host's own status record when the SDK exposes it.
    from agent.memory_provider import RecallStatus  # type: ignore[no-redef]
except (ImportError, ModuleNotFoundError):  # test stubs and older SDKs
    class RecallStatus:  # type: ignore[no-redef]
        """Provider recall status surfaced to the host via ``recall_status``.

        Deliberately a plain class, NOT a ``@dataclass``: dataclass
        processing resolves the module through ``sys.modules``, which a
        file-path-loaded plugin (the standard test and host loading
        pattern) is not guaranteed to be registered under — the decorator
        raised AttributeError at import time in that shape.
        """

        __slots__ = ("provider_label", "count")

        def __init__(self, provider_label: str = "zmem", count: int = 0) \
                -> None:
            self.provider_label = provider_label
            self.count = count

        def __repr__(self) -> str:
            return "RecallStatus(provider_label=%r, count=%r)" % (
                self.provider_label, self.count)

        def __eq__(self, other: object) -> bool:
            return (isinstance(other, RecallStatus)
                    and self.provider_label == other.provider_label
                    and self.count == other.count)


logger = logging.getLogger(__name__)


# -- constants ---------------------------------------------------------------

# Path to store.py relative to the zmem checkout root.
_STORE_PY_REL = Path("skills") / "memory" / "scripts" / "store.py"
# Path to core.md (Tier-0) relative to the zmem data dir.
_CORE_MD_REL = Path("core.md")
# Subprocess cap for store.py calls — recall is fast; this is a safety net.
_STORE_TIMEOUT_S = 20
# Issue #177: retention subprocess deadline.  Matches
# hooks/lib/zmem-retain-process.py::RETAIN_SUBPROCESS_TIMEOUT_S so every
# retain child on every surface shares one deadline contract.
_RETAIN_SUBPROCESS_TIMEOUT_S = 10.0
# Knowledge routing policy (PR2): the standalone display-only helper
# knowledge/policy.py (introduced with PR2 by the helper owner — see
# docs/KNOWLEDGE-ROUTING.md), relative to the zmem checkout root. It renders
# the canonical concise routing policy from the LOCAL store-side config
# (enabled + target IDs only — never values, credentials, network, or a root
# stat) and owns config resolution itself (``resolve_config_path``, the
# common authority mirroring the host store chain). This provider invokes it
# ONLY as a bounded subprocess — no ``--config`` (the helper resolves from
# the inherited user flags), no imports of storelib or the knowledge package.
_POLICY_PY_REL = Path("skills") / "memory" / "scripts" / "knowledge" / "policy.py"
# The helper is a tiny stdlib render (no model, no store, no network); a
# short hard cap keeps a wedged helper from stalling agent startup.
_POLICY_TIMEOUT_S = 5.0
# Defensive display bound (the canonical policy is <200 words; this cap only
# truncates a misbehaving helper's output, it never grows the block).
_POLICY_MAX_CHARS = 8192


def _now_iso_utc() -> str:
    """Canonical UTC timestamp — the provider retention clock seam.

    Tests inject a fixed value by patching this module-level function;
    production reads the wall clock exactly once per retention call.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _retain_synthetic_id(prefix: str, session_id: str, timestamp: str,
                         content: str) -> str:
    """Deterministic synthetic evidence id for a provider turn row."""
    payload = session_id + "\0" + timestamp + "\0" + content
    return prefix + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _validated_hermes_rows(
    messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Validate Hermes-schema messages into filterable hermes rows.

    Discards non-dicts, isMeta true/missing/non-bool, unknown roles, and
    rows missing string id/timestamp/content (the compat hook shares this
    exact local schema — see zmem-hermes-reflect.py).
    """
    rows: List[Dict[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        # Only an EXPLICIT true discards. The field is simply absent
        # from the real conversation_history entries the Hermes host
        # sends; requiring it to be a present boolean dropped those
        # messages, while the store-side normalizer accepts them.
        # Issue #177 step 4 pins ONE strict schema for both layers.
        if msg.get("isMeta", False) is True:
            continue
        role = msg.get("role")
        if role not in ("user", "assistant", "tool"):
            continue
        content = msg.get("content")
        mid = msg.get("id")
        ts = msg.get("timestamp")
        if (not isinstance(content, str) or not isinstance(mid, str)
                or not mid or not isinstance(ts, str) or not ts):
            continue
        row: Dict[str, Any] = {
            "id": mid,
            "timestamp": ts,
            "role": role,
            "content": content,
            "isMeta": False,
        }
        if (role == "tool" and isinstance(msg.get("runner_error"), str)
                and msg["runner_error"]):
            row["runner_error"] = msg["runner_error"]
        rows.append(row)
    return rows


def _hermes_rows_to_evidence(
    hermes_rows: List[Dict[str, Any]],
    *,
    session_id: str,
    namespace: str,
    host: str = "hermes-provider",
) -> List[Dict[str, Any]]:
    """Local Hermes-schema role filter + evidence mapping (issue #177).

    user kept; assistant discarded; tool kept only with runner_error; the
    id/timestamp/content fields map to evidence_id/timestamp/text.  Local by
    design — the provider never imports the store-side adapter.
    """
    rows: List[Dict[str, Any]] = []
    for row in hermes_rows:
        if row.get("role") == "assistant":
            continue
        if row.get("role") == "tool" and not row.get("runner_error"):
            continue
        evidence: Dict[str, Any] = {
            "evidence_id": row["id"],
            "text": row["content"],
            "timestamp": row["timestamp"],
            "session": session_id,
            "namespace": namespace,
            "host": host,
        }
        if row.get("runner_error"):
            evidence["runner_error"] = row["runner_error"]
        rows.append(evidence)
    return rows


def _normalize_provider_messages(
    messages: List[Dict[str, Any]],
    *,
    user_content: str,
    assistant_content: str,
    session_id: str,
    namespace: str,
    now: str,
) -> List[Dict[str, Any]]:
    """Build normalized evidence rows for a Hermes turn (issue #177).

    Supplied messages keep their own ids/timestamps.  The two synthetic turn
    rows use the injected clock timestamp and deterministic
    ``turn-user-``/``turn-assistant-`` SHA-256 ids; the synthetic assistant
    row is built and then discarded by the role filter (the issue pins that
    exact shape), while the synthetic user row is retained.  The Hermes
    message schema, the role filter (user kept; assistant discarded; tool
    kept only with runner_error; isMeta true/missing/non-bool discarded) and
    the id/timestamp mapping are implemented locally — this provider never
    imports the store-side adapter.
    """
    hermes_rows: List[Dict[str, Any]] = _validated_hermes_rows(messages)
    if isinstance(user_content, str) and user_content:
        hermes_rows.append({
            "id": _retain_synthetic_id("turn-user-", session_id, now,
                                       user_content),
            "timestamp": now,
            "role": "user",
            "content": user_content,
            "isMeta": False,
        })
    if isinstance(assistant_content, str) and assistant_content:
        hermes_rows.append({
            "id": _retain_synthetic_id("turn-assistant-", session_id, now,
                                       assistant_content),
            "timestamp": now,
            "role": "assistant",
            "content": assistant_content,
            "isMeta": False,
        })
    rows = _hermes_rows_to_evidence(hermes_rows, session_id=session_id,
                                    namespace=namespace)
    return rows


# Max chars of a query passed to store.py by the memory tools' argv.
_MAX_QUERY_CHARS = 500
_MAX_CONFIG_BYTES = 1_048_576
# Max chars of a query delegated to the transport (issue #160).  argv-safety
# bound only — the store boundary owns classification-on-complete-prompt and
# the rewrite output cap; see prefetch().
_MAX_PROMPT_CHARS = 4096
_NATIVE_EVIDENCE_MAX_BYTES = 64 * 1024
_NATIVE_EVIDENCE_QUEUE_MAX = 8
_NATIVE_EVIDENCE_WORKERS = 2
_NATIVE_EVIDENCE_QUEUE: "queue.Queue[str]" = queue.Queue(maxsize=_NATIVE_EVIDENCE_QUEUE_MAX)
_NATIVE_EVIDENCE_START_LOCK = threading.Lock()
_NATIVE_EVIDENCE_STARTED = False
_TRAINING_CAPTURE_TIMEOUT_S = 5.0
_TRAINING_CAPTURE_INFLIGHT_MAX = 4
_TRAINING_CAPTURE_INFLIGHT = threading.BoundedSemaphore(_TRAINING_CAPTURE_INFLIGHT_MAX)
# Retain enough time for genuinely long-running agent turns while bounding
# stale provider memory. Session/reinitialize cleanup and the 32-ticket cap are
# the primary retention controls; this TTL handles a missing completion.
_HERMES_TURN_TICKET_TTL_S = 86_400.0
_HERMES_TURN_TICKET_MAX = 32
_HERMES_TURN_TOMBSTONE_MAX = 32
_HERMES_TICKET_RENDERED_MAX_BYTES = 16_000
_HERMES_TICKET_OPS_MAX_BYTES = 400
_HERMES_TICKET_VERSION_MAX_BYTES = 512
_CAPTURE_STORE_ENV: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "zmem_capture_store_env", default=False,
)

def _capture_disabled() -> bool:
    """The operator kill switch is authoritative across Hermes wrappers."""
    return os.environ.get("ZMEM_CAPTURE", "").strip() == "0"


def _hermes_prompt_digest(value: object) -> str | None:
    """Return a non-reversible digest for the canonical Hermes prompt."""
    if not isinstance(value, str):
        return None
    prompt = value.strip()
    if len(prompt) > _MAX_PROMPT_CHARS:
        return None
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _hermes_redaction_module():
    """Load the approved dependency-free redactor without importing storelib.

    ``storelib.training_capture`` imports the full SQLite schema and historically
    made its own ``sys.path`` edit for ``redaction``.  Hermes only needs the
    dependency-free training scanner here, so load the resolved-home source by
    filename under a unique, non-registered module name.
    """
    home = _resolve_zmem_home()
    if home is None:
        return None
    scripts = home / "skills" / "memory" / "scripts"
    redaction_path = scripts / "redaction.py"
    if not redaction_path.is_file():
        return None
    try:
        module_name = f"_zmem_hermes_redaction_{uuid.uuid4().hex}"
        spec = importlib.util.spec_from_file_location(module_name, redaction_path)
        if spec is None or spec.loader is None:
            return None
        redaction = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(redaction)
        return redaction
    except Exception:
        return None


def _hermes_capture_redactor():
    redact = getattr(_hermes_redaction_module(), "redact_training_text", None)
    return redact if callable(redact) else None


def _hub_name_error(namespace: str) -> str | None:
    """Why a write tool must not send this namespace to the hub, or None.

    The hub refuses a name that holds a credential, but the name is then in
    the request (issue #758). Without that check nothing is sent.
    """
    try:
        refused = _hermes_redaction_module().namespace_has_credential(namespace)
    except Exception:
        return ("namespace_check_unavailable: the zmem checkout has no "
                "redaction.py that loads, or it is too old; set ZMEM_HOME or "
                "update the checkout")
    return ("namespace_secret_like: the namespace holds a credential"
            if refused else None)


def _hermes_redacted_ticket_text(value: object, *, max_bytes: int) -> str | None:
    """Redact and bound a ticket value before retaining it in provider memory."""
    if not isinstance(value, str):
        return None
    if len(value.encode("utf-8")) > 65_536:
        return None
    redact = _hermes_capture_redactor()
    if redact is None:
        return None
    try:
        redacted, _ = redact(value)
        raw = redacted.encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        return None
    if len(raw) > max_bytes:
        return None
    return raw.decode("utf-8")


def _hermes_ticket_envelope(envelope: object) -> dict[str, object] | None:
    """Build the bounded, redacted snapshot envelope retained for one turn."""
    if not isinstance(envelope, dict) or not isinstance(envelope.get("rendered"), str):
        return None
    rendered = _hermes_redacted_ticket_text(
        envelope["rendered"], max_bytes=_HERMES_TICKET_RENDERED_MAX_BYTES,
    )
    if rendered is None:
        return None
    operations = envelope.get("effective_ops", [])
    if not isinstance(operations, list) or len(operations) > 128:
        return None
    redacted_ops: list[str] = []
    for operation in operations:
        item = _hermes_redacted_ticket_text(
            operation, max_bytes=_HERMES_TICKET_VERSION_MAX_BYTES,
        )
        if item is None:
            return None
        redacted_ops.append(item)
    try:
        encoded_ops = json.dumps(redacted_ops, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError, UnicodeError):
        return None
    if len(encoded_ops.encode("utf-8")) > _HERMES_TICKET_OPS_MAX_BYTES:
        return None
    transform_version = _hermes_redacted_ticket_text(
        envelope.get("transform_version", "v1"),
        max_bytes=_HERMES_TICKET_VERSION_MAX_BYTES,
    )
    if transform_version is None:
        return None
    return {
        "rendered": rendered,
        "effective_ops": redacted_ops,
        "transform_version": transform_version or "v1",
    }


def _resolve_zmem_home() -> Optional[Path]:
    """Resolve the zmem checkout root.

    Tries, in order:
      1. ``ZMEM_HOME`` env var (explicit operator override)
      2. The zmem repo root inferred from THIS file's location — when the
         plugin ships inside the zmem checkout (``hermes-plugin/`` is a
         sibling of ``skills/``), the repo root is two levels up from this
         file. This is the common case for a standalone install and means
         ``ZMEM_HOME`` is NOT required.

    Returns ``None`` when neither resolves so :meth:`is_available` can return
    ``False`` with a clear message rather than crashing agent init.
    """
    raw = os.environ.get("ZMEM_HOME", "").strip()
    if raw:
        p = Path(raw).expanduser()
        if p.is_dir():
            return p
    # In-tree fallback: this file is at <repo>/hermes-plugin/__init__.py,
    # so the repo root is two parents up.
    here = Path(__file__).resolve().parent
    candidate_root = here.parent
    if (candidate_root / _STORE_PY_REL).is_file():
        return candidate_root
    return None


def _resolve_store_py() -> Optional[Path]:
    """Locate ``store.py``. None if not found."""
    home = _resolve_zmem_home()
    if home is None:
        return None
    candidate = home / _STORE_PY_REL
    return candidate if candidate.is_file() else None


# -- transport (issue #160) ---------------------------------------------------
# hermes-plugin/ is not an importable package name (hyphen), so transport.py
# is loaded beside this file exactly like the tests load this module itself.
def _load_transport_module():
    transport_path = Path(__file__).resolve().parent / "transport.py"
    spec = importlib.util.spec_from_file_location(
        "zmem_hermes_transport", transport_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["zmem_hermes_transport"] = module
    spec.loader.exec_module(module)
    return module


try:
    _transport = _load_transport_module()
except Exception:  # pragma: no cover - a broken transport must not break import
    logger.debug("zmem: transport module failed to load", exc_info=True)
    _transport = None


def _offline_snapshot_envelope(query: str, namespace: str,
                               session_id: str,
                               prompt_timestamp: Optional[str] = None,
                               ) -> Optional[dict]:
    """Issue #290 (T-11): serve one provider read from the fleet's offline
    snapshot via the SAME selector (``fleet.snapshot._serve_offline_read``).
    ``prompt_timestamp`` (issue #389, AC8) threads the prompt's own clock
    into the offline serve so relative temporal phrases resolve against the
    submitter's window, exactly like the live lane.

    Loads ``fleet/snapshot.py`` beside the checkout's scripts dir with a
    UNIQUE module name and a scoped (restored) ``sys.path`` entry — the
    provider otherwise shells out to store.py and never imports storelib
    in-process, but no zero-write CLI surface exists and a subprocess
    recall would open the read-only snapshot read-write.  Returns the
    STANDARD #158 envelope (label inside ``rendered``/``context``, no
    extra keys — it must pass the strict provider validator) or ``None``
    when no valid unexpired snapshot exists (the matrix's "if none …
    hub-unreachable" degrade).  This lane writes no stamp and runs no
    refresh — a broker-bearing machine owns both.
    """
    home = _resolve_zmem_home()
    if home is None:
        return None
    scripts = home / "skills" / "memory" / "scripts"
    snap_path = scripts / "fleet" / "snapshot.py"
    if not snap_path.is_file():
        return None
    inserted = scripts.as_posix() not in sys.path
    if inserted:
        sys.path.insert(0, scripts.as_posix())
    # Final-critic B6 + r3: the serve's lazy chain pulls FIRST-PARTY
    # scripts-dir modules into the process (host, storelib root +
    # submodules, schema_meta, redaction, fleet, embeddings,
    # corrections, capture_quality, ...) — none may LEAK: the provider
    # otherwise never pulls the store stack in-process, and a leaked
    # top-level module shadows any later same-name import in the hermes
    # host.  The law is STRUCTURAL, not enumerated (an enumeration
    # drifts as the lazy chain grows): every module that did NOT exist
    # before this call and whose __file__ resolves under the scripts dir
    # is purged, plus the known file-less/env-derived names.  The
    # embedding stack's THIRD-PARTY residue (onnxruntime/tokenizers)
    # lives outside the scripts dir, is path-insensitive and idempotent
    # to re-import, so it is deliberately left cached.
    preexisting = set(sys.modules)
    try:
        spec = importlib.util.spec_from_file_location(
            "zmem_fleet_snapshot_offline", snap_path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["zmem_fleet_snapshot_offline"] = module
        spec.loader.exec_module(module)
        # PR #458 review IA-1: the snapshot module is loaded from the
        # ZMEM_HOME checkout, which may predate this server's
        # prompt_timestamp kwarg — mirror `_transport_call_with_prompt_ts`:
        # retry once without the kwarg on the signature TypeError so a
        # valid snapshot still serves (wall clock) instead of the whole
        # offline lane silently dying under the version skew. The call
        # stays keyword-shaped (`env, **kwargs`) exactly like the
        # pre-fix call — a positional dict would trip the signature's
        # keyword-only boundary on EVERY call (closeout-critic round 1).
        serve_kwargs = {
            "query": query, "namespace": namespace,
            "moment": "user_prompt", "session_id": session_id,
            "lane": "hermes-provider", "prompt_timestamp": prompt_timestamp}
        try:
            envelope, _state = module._serve_offline_read(  # noqa: SLF001
                dict(os.environ), **serve_kwargs)
        except TypeError:
            logger.warning(
                "zmem: offline snapshot serve rejected prompt_timestamp "
                "(store checkout at ZMEM_HOME predates this server); "
                "serving wall-clock instead")
            serve_kwargs.pop("prompt_timestamp", None)
            envelope, _state = module._serve_offline_read(  # noqa: SLF001
                dict(os.environ), **serve_kwargs)
        return envelope
    except Exception:  # noqa: BLE001 - offline serve fails open
        logger.debug("zmem: offline snapshot serve failed open", exc_info=True)
        return None
    finally:
        # Belt-and-braces bare roots (a module can be file-less or its
        # __file__ path shape can surprise) + the structural law below.
        _bare_roots = ("host", "redaction", "schema_meta", "store",
                       "auth", "bind_guard", "storelib", "fleet",
                       "zmem_fleet_snapshot_offline")
        _prefixes = ("storelib.", "store.", "auth.", "bind_guard.", "fleet.")
        # Normalized containment: an importlib __file__ under a
        # POSIX-seeded sys.path entry arrives MIXED-separator on Windows
        # (E:\repo/skills/...), so a raw str.startswith against the
        # resolved backslash prefix matches NOTHING — normcase+normpath
        # both sides (final-critic r4).
        scripts_norm = os.path.normcase(
            os.path.normpath(str(scripts.resolve())))
        for name in [n for n in list(sys.modules) if n not in preexisting]:
            mod = sys.modules.get(name)
            file_path = getattr(mod, "__file__", None)
            inside = False
            if file_path:
                fp = os.path.normcase(os.path.normpath(str(file_path)))
                inside = fp == scripts_norm or fp.startswith(
                    scripts_norm + os.sep)
            if inside or name in _bare_roots or name.startswith(_prefixes):
                del sys.modules[name]
        if inserted:
            try:
                sys.path.remove(scripts.as_posix())
            except ValueError:  # pragma: no cover - defensive
                pass


class _FallbackRequested(Exception):
    """Internal: a resolvable host raised a NON-config error. Wrapped so it
    escapes the blanket handler and PROPAGATES to the caller - the legacy
    fallback applies only when host.py itself is unresolvable."""


class _ConfigRefusal(Exception):
    """Internal: the host resolver REFUSED the configuration (a directory
    variable naming an existing file). Wrapped so it escapes the blanket
    handler and PROPAGATES fail-loud - never redirected to the legacy
    fallback (review PRR-010 / round-2 falsifier: a bare re-raise inside
    the inner except was re-caught by the outer blanket handler)."""


def _fallback_store_path() -> Path:
    """Match storelib.schema's inline path chain when host.py is unavailable."""
    explicit = os.environ.get("ZMEM_STORE")
    if explicit:
        return Path(explicit)
    plugin_data = os.environ.get("ZCODE_PLUGIN_DATA")
    if plugin_data:
        return Path(plugin_data) / "store.sqlite"
    home = Path(os.path.expanduser("~"))
    plugin_data_pattern = home / ".zcode" / "cli" / "plugins" / "data"
    try:
        if plugin_data_pattern.is_dir():
            for directory in plugin_data_pattern.iterdir():
                if "zmem" in directory.name.lower():
                    return directory / "store.sqlite"
    except OSError:
        pass
    return home / ".zcode" / "memory" / "store.sqlite"


def _resolve_store_data_dir() -> Path:
    """Resolve the zmem data dir holding ``store.sqlite`` and ``core.md``.

    Delegates to zmem's own ``host.py`` so the provider's view NEVER diverges
    from the ``store.py`` subprocess it shells out to. host.py honors the full
    chain: ``ZMEM_STORE`` > ``ZMEM_DATA`` > ``CLAUDE_PLUGIN_DATA`` >
    ``ZCODE_PLUGIN_DATA`` > ``~/.zmem`` (+ legacy). Previously this was
    reimplemented with a truncated chain (only ``ZMEM_DATA`` > ``~/.zmem``),
    which silently broke core.md injection, init gating, and backup_paths on
    boxes where ``ZMEM_STORE`` / plugin-data env vars are set.
    """
    try:
        host_mod = _host()
        try:
            return host_mod.resolve_store_path().parent
        except Exception as exc:
            # Issue #291 (review PRR-010): a REFUSED configuration (a
            # directory variable naming an existing file) must fail loud -
            # the legacy fallback would silently relocate the provider's
            # store/core.md/decision log to an unrelated path, exactly the
            # redirect this PR refuses everywhere else. Compare against the
            # class object of the module instance that raised: _host()
            # loads host.py under a PRIVATE module name ("zmem_host"), so
            # `import host` here would see a DIFFERENT class object and
            # isinstance would be False (regression probe, review round 2).
            # The refusal is re-wrapped in _ConfigRefusal because a bare
            # re-raise from this inner except would be re-caught by the
            # OUTER blanket handler below (review round 2 falsifier).
            if isinstance(exc, getattr(host_mod, "StoreConfigError", ())):
                raise _ConfigRefusal(str(exc)) from exc
            raise _FallbackRequested(exc) from exc
    except _ConfigRefusal:
        raise
    except _FallbackRequested:
        raise
    except Exception:
        # host.py absent/broken, or a module-name collision in sys.modules.
        # Fall back to storelib.schema's dependency-free legacy chain so the
        # provider degrades without pointing telemetry at a different store.
        fallback = _fallback_store_path()
        logger.warning("zmem: host.py resolution failed; falling back to %s", fallback)
        return fallback.parent


def _resolve_core_md() -> Path:
    """Resolve core.md via host.py (honors ZMEM_CORE_MD + store-path parent)."""
    try:
        host_mod = _host()
        try:
            return host_mod.resolve_core_md_path()
        except Exception as exc:
            if isinstance(exc, getattr(host_mod, "StoreConfigError", ())):
                raise _ConfigRefusal(str(exc)) from exc
            raise _FallbackRequested(exc) from exc
    except _ConfigRefusal:
        raise
    except _FallbackRequested:
        raise
    except Exception:
        return _resolve_store_data_dir() / _CORE_MD_REL


def _host():
    """Lazily import zmem's host.py from the resolved checkout.

    Uses ``spec_from_file_location`` with a unique module name (``zmem_host``)
    rather than polluting ``sys.path`` with ``import host`` — in a long-lived
    agent process another plugin/module named ``host`` could already occupy
    that sys.modules slot, silently returning the wrong module. The file-path
    import is collision-proof.
    """
    import importlib.util
    home = _resolve_zmem_home()
    if home is None:
        raise RuntimeError("ZMEM_HOME not resolved")
    host_path = home / "skills" / "memory" / "scripts" / "host.py"
    if not host_path.is_file():
        raise RuntimeError(f"host.py not found at {host_path}")
    spec = importlib.util.spec_from_file_location("zmem_host", host_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load host.py spec from {host_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Lazily-resolved write-path constants, imported once from the dependency-free,
# side-effect-free schema_meta module (the SAME source of truth store.py uses).
# Re-resolved on each call so a test that repoints ZMEM_HOME picks up the move;
# returns module-level Python defaults if the module can't be located (so the
# provider degrades rather than crashing agent init — the values are stable
# enough that a stale local copy is safer than a hard failure here).
_STORE_CONSTANTS = {
    "ALLOWED_SIGNALS": ("test", "compile", "lint", "reviewer", "user", "none"),
    # #326: `state` joined the degraded enum when this surface gained the
    # expiry params — loaded and degraded paths must agree (the F23
    # split-brain guard). Deliberately the ADDABLE subset of
    # schema_meta.ALLOWED_TYPES (minus entity_card/event), NOT a copy of it
    # — test_namespace_schema pins this exact tuple.
    "ALLOWED_TYPES": ("fact", "lesson", "convention", "preference", "decision", "constraint", "state"),
    "ALLOWED_TAINTS": ("trusted_internal", "untrusted_tool", "untrusted_web"),
    # Degraded twin of schema_meta.STATE_EXPIRY_CLASSES (same byte rule).
    "STATE_EXPIRY_CLASSES": ("endpoint", "setting", "metric"),
    "MAX_CONTENT_CHARS": 65536,
    # issue #87 / #85 direction 1: closed reason set for silent injects (the
    # session_start twin classifies with the SAME tuple the hook body uses).
    # Issue #153: closed decision-log vocabularies.  Keep this fallback
    # byte-identical with schema_meta/inject.py so an in-tree provider with a
    # temporarily unreachable skills checkout still emits compatible logs.
    "INJECT_LANES": ("claude", "codex", "zcode", "deepseek", "hermes-provider", "hermes-compat"),
    "INJECT_MOMENTS": ("session_start", "user_prompt", "pretool", "subagent", "precompact"),
    # The T-11 remote-mode pair (hub-unreachable, snapshot-expired;
    # issue #290) joins the closed set since 0.122.0.
    "INJECT_SILENT_REASONS": (
        "empty-pool", "omitted", "below-bar", "budget-drop",
        "below-relevance", "already-delivered", "expired",
        "hub-unreachable", "snapshot-expired",
    ),
    "INJECT_REASON_INJECTED": "injected",
    # issue #110 (P0-5): kill-switch reason, written only by the
    # ZMEM_INJECT=0 short-circuit (never by classification).
    "INJECT_REASON_DISABLED": "disabled",
}


def _store_constants() -> Dict[str, Any]:
    """Best-effort load of ALLOWED_SIGNALS / ALLOWED_TYPES / MAX_CONTENT_CHARS
    from ``schema_meta`` (the single source of truth shared with store.py).

    Importing store.py itself just to read three constants is risky — it is a
    ~250 KB CLI module with env-var reads and embedding/sqlite side effects at
    import time. ``schema_meta`` is deliberately tiny and dependency-free so it
    imports with no side effects. Falls back to the module-level defaults above
    if the file can't be located, and logs the divergence (#37 L7/L8: keeps the
    local Hermes validation in lock-step with the MCP and CLI paths without
    re-typing the literals).
    """
    try:
        import importlib.util
        home = _resolve_zmem_home()
        if home is None:
            return dict(_STORE_CONSTANTS)
        meta_path = home / "skills" / "memory" / "scripts" / "schema_meta.py"
        if not meta_path.is_file():
            return dict(_STORE_CONSTANTS)
        spec = importlib.util.spec_from_file_location("zmem_schema_meta", meta_path)
        if spec is None or spec.loader is None:
            return dict(_STORE_CONSTANTS)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return {
            "ALLOWED_SIGNALS": getattr(mod, "ALLOWED_SIGNALS", _STORE_CONSTANTS["ALLOWED_SIGNALS"]),
            "ALLOWED_TYPES": getattr(mod, "ALLOWED_TYPES", _STORE_CONSTANTS["ALLOWED_TYPES"]),
            "ALLOWED_TAINTS": getattr(mod, "ALLOWED_TAINTS", _STORE_CONSTANTS["ALLOWED_TAINTS"]),
            "MAX_CONTENT_CHARS": getattr(mod, "MAX_CONTENT_CHARS", _STORE_CONSTANTS["MAX_CONTENT_CHARS"]),
            "INJECT_LANES": tuple(getattr(mod, "INJECT_LANES", _STORE_CONSTANTS["INJECT_LANES"])),
            "INJECT_MOMENTS": tuple(getattr(mod, "INJECT_MOMENTS", _STORE_CONSTANTS["INJECT_MOMENTS"])),
            "INJECT_SILENT_REASONS": tuple(getattr(mod, "INJECT_SILENT_REASONS", _STORE_CONSTANTS["INJECT_SILENT_REASONS"])),
            "INJECT_REASON_INJECTED": getattr(mod, "INJECT_REASON_INJECTED", _STORE_CONSTANTS["INJECT_REASON_INJECTED"]),
            "INJECT_REASON_DISABLED": getattr(mod, "INJECT_REASON_DISABLED", _STORE_CONSTANTS["INJECT_REASON_DISABLED"]),
            # #326: the expiry-class enum for the add/update expiry params
            # (same fallback rule as every other constant above).
            "STATE_EXPIRY_CLASSES": tuple(getattr(mod, "STATE_EXPIRY_CLASSES", _STORE_CONSTANTS["STATE_EXPIRY_CLASSES"])),
        }
    except Exception as exc:
        logger.debug("zmem: schema_meta constants load failed (%s); using defaults", exc)
        return dict(_STORE_CONSTANTS)


_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")


def _release_version() -> Optional[str]:
    """Return the validated release version used by decision attribution.

    The provider is deliberately fail-open: a missing or malformed manifest
    keeps the decision audit trail in its complete legacy shape instead of
    writing a partially-attributed line.  The in-tree manifest is preferred,
    while ``ZMEM_HOME`` supports a copied plugin installation.
    """
    candidates = [Path(__file__).resolve().parent.parent / "release-manifest.json"]
    home = _resolve_zmem_home()
    if home is not None:
        candidates.append(home / "release-manifest.json")
    for path in candidates:
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            version = obj.get("version") if isinstance(obj, dict) else None
            if isinstance(version, str) and _SEMVER_RE.fullmatch(version):
                return version
        except (OSError, ValueError, TypeError):
            continue
    return None


def _elapsed_ms(start: float, end: Optional[float] = None) -> int:
    """Round one local operation duration to a non-negative millisecond value."""
    stop = time.perf_counter() if end is None else end
    return max(0, int(round((stop - start) * 1000)))


def _decision_sid(value: Any) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(value or ""))[:128]
    return safe or "unknown"


def _rotate_decision_log(data_dir: Path) -> None:
    """Rotate the decision log before append, preserving partial deployments.

    Issue #158 process boundary: the provider must not import store-side
    modules, so rotation runs through the standalone stdlib-only adapter
    (``hooks/lib/zmem-log-rotate.py``) as a subprocess — the same contract
    the session-start hook uses for its maintenance sink.
    """
    try:
        rotator = (Path(__file__).resolve().parent.parent / "hooks" / "lib"
                   / "zmem-log-rotate.py")
        if not rotator.is_file():
            return
        subprocess.run(
            [sys.executable, str(rotator), str(data_dir / "zmem-decisions.log")],
            capture_output=True, text=True, timeout=10,
        )
    except (Exception, SystemExit):
        # Rotation is best effort: a missing storelib must not lose telemetry.
        pass


def _append_session_decision(*, status: str, reason: str, ids: list[Any],
                             all_ids: list[Any], omitted: int = 0,
                             excluded: int = 0, session_id: str = "",
                             moment: str = "session_start",
                             lane: Optional[str] = None,
                             t_ms: int = 0) -> None:
    """Append the local Hermes SessionStart decision line, fail-open.

    ``lane``, ``ver`` and ``t_ms`` are one atomic attribution suffix.  If the
    release manifest cannot be validated, all three are omitted so a legacy
    parser never sees a half-enriched line.  The stable prefix and additive
    tail match the shared hook writer's wire order.
    """
    try:
        data_dir = _resolve_store_data_dir()
        data_dir.mkdir(parents=True, exist_ok=True)
        version = _release_version()
        attrib = ""
        if version:
            consts = _store_constants()
            # ``lane`` is optional for compatibility callers.  A valid
            # version/timing pair may still enrich a lane-less line; only an
            # explicit invalid lane suppresses the atomic suffix (fixed local
            # provider calls always use hermes-provider).
            if lane is None or lane in consts["INJECT_LANES"]:
                lane_f = f" lane={lane}" if lane is not None else ""
                attrib = f"{lane_f} ver={version} t_ms={max(0, int(t_ms))}"
        omitted_f = f" omitted={int(omitted)}" if omitted and omitted > 0 else ""
        exc_f = f" exc={int(excluded)}" if excluded and excluded > 0 else ""
        safe_moment = re.sub(r"[^A-Za-z0-9._-]", "_", str(moment or ""))[:32]
        moment_f = f" moment={safe_moment}" if safe_moment else ""
        line = (
            f"[{int(time.time())}] zmem-hook status={status} reason={reason}"
            f"{omitted_f} ids={list(ids)} all={list(all_ids)}{exc_f}"
            f" sid={_decision_sid(session_id)}{moment_f}{attrib}\n"
        )
        _rotate_decision_log(data_dir)
        with (data_dir / "zmem-decisions.log").open("a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception as exc:  # pragma: no cover - telemetry must not break tools
        logger.debug("zmem: Hermes decision-log append failed: %s", exc)


def _python_bin() -> str:
    """Python interpreter for store.py subprocess. Prefer the current one."""
    return sys.executable or "python"


def _safe_json_dumps(value: Any, *, max_bytes: Optional[int] = None) -> Optional[str]:
    """Serialize host data without line-separator or unbounded output hazards."""
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        text = text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
        if max_bytes is not None and len(text.encode("utf-8")) > max_bytes:
            return None
        return text
    except (TypeError, ValueError, RecursionError, UnicodeError):
        return None


def _inject_disabled() -> bool:
    """Issue #110 (P0-5): ZMEM_INJECT=0 disables every passive-injection
    surface of this provider (prefetch, the session_start tool twin, and the
    system-prompt Tier-0 block). Capture paths never consult it. Only the
    literal ``0`` (whitespace-tolerated) disables — the ZMEM_QUERY_CONTEXT
    kill-switch convention; ``false``/``no``/empty keep injection enabled."""
    return os.environ.get("ZMEM_INJECT", "1").strip() == "0"


def _knowledge_policy_text(allow_capture: bool = True) -> str:
    """Render the knowledge routing policy through the standalone helper.

    PR2 seam against the FROZEN helper contract (docs/KNOWLEDGE-ROUTING.md):
    ``render_policy(config_path=None, environ=None, allow_capture=True)``,
    CLI ``--text``/``--json`` with an OPTIONAL ``--config`` and
    ``--no-capture``. The helper is the ONLY interpreter of the
    ``knowledge`` config object AND the only resolver of the canonical
    store config (``resolve_config_path`` — the common authority mirroring
    the host store chain, file-shaped refusals included); this provider
    passes NO config path, never parses ``enabled``/target values, and
    never imports storelib or the knowledge package. The child subprocess
    inherits this provider's process environment verbatim (the embedding
    host pins it to the user's own resolver flags); from it the helper
    reads only the resolver variables — ZMEM_STORE/ZMEM_DATA/plugin-data
    and home — and never token material. No credential value appears in
    the spawn: the argv is flags only.

    Gates per the coordinated contract: the CALLER owns the ZMEM_INJECT=0
    gate (no spawn at all); ZMEM_CAPTURE=0 maps to ``--no-capture`` so the
    helper renders read-routing WITHOUT a capture invitation.

    Fail-open by contract: a missing helper (checkouts without it), a
    non-zero exit, a timeout, or empty output all render "" and the system prompt
    block stays byte-identical to the pre-knowledge output. The companion
    is off by default; a disabled companion renders empty.
    """
    home = _resolve_zmem_home()
    if home is None:
        return ""
    policy_py = home / _POLICY_PY_REL
    try:
        if not policy_py.is_file():
            # Helper not shipped in this checkout — no policy lane here.
            return ""
    except OSError:  # pragma: no cover — defensive stat failure
        return ""
    argv = [_python_bin(), "-X", "utf8", str(policy_py), "--text"]
    if not allow_capture:
        argv.append("--no-capture")
    try:
        proc = subprocess.run(  # noqa: S603 — argv is constructed, not shell
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_POLICY_TIMEOUT_S,
        )
    except Exception:  # noqa: BLE001 — spawn failure/timeout fail open
        return ""
    if proc.returncode != 0:
        return ""
    text = (proc.stdout or "").strip()
    if not text:
        return ""
    return text[:_POLICY_MAX_CHARS]


def _decode_rendered_envelope(result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return a store-owned passive envelope only when ``rendered`` is text.

    Passive consumers deliberately do not interpret candidate rows, budgets, or
    fence syntax.  The store subprocess owns those details and this adapter
    accepts only its complete, already-rendered envelope.  Any malformed or
    mixed-version response is silent and fail-open.
    """
    if not isinstance(result, dict) or not result.get("ok"):
        return None
    stdout = (result.get("stdout") or "").strip()
    if not stdout:
        return None
    try:
        payload = json.loads(stdout)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("rendered"), str):
        return None
    return payload


# Issue #389 (AC8): strict ISO-8601 gate for a payload/tool-supplied prompt
# timestamp.  The parse mirrors the store CLI's argparse ``_iso8601`` type
# exactly — including its conditional ``astimezone(utc)`` conversion
# (tz-aware values only) — so any value admitted here is guaranteed to
# convert there: a forwarded timestamp can never crash (exit 1) or exit-2
# the store child.  (PR #458 review CS-1: offset boundary instants parse
# but their astimezone raises OverflowError, so the conversion runs here
# under the same try; naive values never call into the platform's
# local-time functions, which on Windows raise OSError outside ~1970-3001
# — closeout-critic round 1.)  An absent, non-string, or unconvertible
# value is DROPPED with a debug log (never an error); the store keeps its
# ZMEM_TEST_NOW/now clock seam.  This body is duplicated verbatim in the
# hook body / fleet transport / MCP server (one rule, four trees — the
# plugin never pulls the store library in-process).
_PROMPT_TS_MAX = 64


def _query_args(query: str) -> List[str]:
    return ["--query=" + query] if query.startswith("-") else ["--query", query]


def _valid_prompt_timestamp(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > _PROMPT_TS_MAX:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    return value


# Mixed-version guard for the #389 kwarg: a transport predating the
# ``prompt_timestamp`` parameter rejects it with TypeError; warn once per
# process (the _ENVELOPE_KEYS_WARNED one-shot pattern) and retry without it.
_PROMPT_TS_TRANSPORT_WARNED = False


def _transport_call_with_prompt_ts(method: Any, query: str,
                                   kwargs: Dict[str, Any],
                                   prompt_timestamp: Optional[str]) -> Any:
    """Invoke one transport method threading the prompt clock (#389 AC8).

    ``prompt_timestamp`` joins the kwargs ONLY when present, so a
    no-timestamp call keeps the exact historical call shape.  A transport
    predating the parameter raises TypeError on the kwarg — catch it, warn
    exactly once, and retry once WITHOUT the kwarg: the older transport
    then serves its wall clock instead of blacking out the lane (the call
    still raises when the retry fails, so genuine TypeErrors are never
    masked).
    """
    global _PROMPT_TS_TRANSPORT_WARNED
    call_kwargs = dict(kwargs)
    if prompt_timestamp:
        call_kwargs["prompt_timestamp"] = prompt_timestamp
    try:
        return method(query, **call_kwargs)
    except TypeError:
        if "prompt_timestamp" not in call_kwargs:
            raise
        if not _PROMPT_TS_TRANSPORT_WARNED:
            _PROMPT_TS_TRANSPORT_WARNED = True
            logger.warning(
                "zmem: transport rejected prompt_timestamp (older "
                "transport?); retrying without it — the lane serves wall "
                "clock")
        call_kwargs.pop("prompt_timestamp", None)
        return method(query, **call_kwargs)


def _passive_store_args(
    command: str,
    *,
    query: str,
    namespace: str,
    limit: int,
    global_limit: int,
    session_id: str,
    moment: str,
    lane: str,
    # Production caller is the recent lane (no timestamp today); the recall
    # branch exists for the schema/tool seam + tests (_tool_search keeps its
    # inline search-contract argv — byte-identical to the shipped shape).
    prompt_timestamp: Optional[str] = None,
) -> List[str]:
    """Build one store-owned passive-injection subprocess invocation.

    ``prompt_timestamp`` (issue #389, AC8): the prompt's own clock for
    resolving relative temporal phrases.  Strict-ISO validated here at the
    argv boundary — an absent or invalid value forwards nothing (the store
    keeps its ZMEM_TEST_NOW/now seam) and can never exit-2 the child.
    Forwarded only on the recall command: the recent parser has no such
    flag.
    """
    args = [command]
    if command == "recall":
        args.extend(_query_args(query))
    prompt_ts = _valid_prompt_timestamp(prompt_timestamp)
    if command == "recall" and isinstance(prompt_timestamp, str) \
            and not prompt_ts:
        # Issue #389 AC8 (the MCP server convention): a supplied-but-invalid
        # value is dropped with one debug line, never an error.
        logger.debug("recall: dropping invalid prompt_timestamp")
    if command == "recall" and prompt_ts:
        args.extend(["--prompt-timestamp", prompt_ts])
    args.extend([
        "--limit", str(limit),
        "--include-global", "--global-limit", str(global_limit),
        "--no-bump", "--for-injection", "--json",
        "--session-id", session_id,
        "--moment", moment,
        "--lane", lane,
        "--namespace", namespace,
    ])
    return args


def _run_passive_store(
    args: List[str], timing: Optional[Dict[str, int]] = None,
    *, capture: bool = False,
) -> Dict[str, Any]:
    """Run a passive command without allowing adapter failures to escape.

    ``timing`` (issue #153) is passed through to ``_run_store`` so the one
    store attempt behind a decision line can carry its measured ``t_ms``.
    """
    try:
        marker = _CAPTURE_STORE_ENV.set(capture)
        try:
            # Preserve the historical call shape for provider/test adapters
            # that replace _run_store with a narrow fail-open seam.  The real
            # subprocess helper reads the context marker below and adds the
            # capture envelope flag only to that child process.
            result = _run_store(args, timing=timing)
        finally:
            _CAPTURE_STORE_ENV.reset(marker)
    except Exception as exc:  # pragma: no cover - defensive seam for hosts
        logger.debug("zmem passive store call failed (%s)", exc)
        return {"ok": False, "stdout": "", "stderr": "", "returncode": 1}
    return result if isinstance(result, dict) else {
        "ok": False, "stdout": "", "stderr": "", "returncode": 1,
    }


# -- subprocess helper -------------------------------------------------------

# PR-review PRR-P (issue #59 review round): Windows CreateProcess argv caps
# near 32k chars while the store's content cap is MAX_CONTENT_CHARS (65536).
# Content longer than this threshold is piped via stdin (`--content -`)
# instead of an argv element, so large-but-valid payloads never hit
# WinError 206 on Windows-primary hosts.
_ARGV_SAFE_CONTENT_CHARS = 30000


def _sanitize_store_error(r: Dict[str, Any], limit: int = 200) -> str:
    """PR-review PRR-M (issue #59 review round): classify + truncate a
    store.py failure for return to a REMOTE client. Known refusals (the
    ``[zmem] …`` stable-error lines) pass through verbatim — they ARE the
    contract; anything else (unexpected tracebacks, argparse blobs, advisory
    text) is collapsed and truncated so raw stderr never leaks wholesale."""
    text = (r.get("stderr") or r.get("stdout") or "").strip()
    if not text:
        return "store command failed (no diagnostic)"
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    zmem = [ln for ln in lines if ln.startswith("[zmem]")]
    chosen = " ".join(zmem if zmem else lines)
    if len(chosen) > limit:
        chosen = chosen[: limit - 3].rstrip() + "..."
    return chosen


def _run_store(
    args: List[str], input_text: str | None = None,
    timing: Optional[Dict[str, int]] = None,
    env: Optional[Dict[str, str]] = None,
    *,
    popen_factory: Optional[Callable[..., subprocess.Popen]] = None,
    timeout_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Run ``store.py <args>`` and return ``{ok, stdout, stderr, returncode}``.

    Always returns a dict (never raises) — memory must fail-open. The caller
    decides whether a non-zero returncode is fatal. ``input_text`` (optional)
    is piped to the child's stdin — used for oversize content (see
    ``_ARGV_SAFE_CONTENT_CHARS``).

    Issue #177 retention seam: when ``popen_factory`` or ``timeout_s`` is
    supplied (the retention path and its tests), the child runs through the
    kill/communicate/wait sequence with the run_retain timeout semantics
    (default 10.0s when only a factory is given); both None keeps the legacy
    ``subprocess.run`` path byte-identical for every existing caller.
    """
    store_py = _resolve_store_py()
    if store_py is None:
        return {
            "ok": False,
            "stdout": "",
            "stderr": "store.py not found (ZMEM_HOME unset or wrong path)",
            "returncode": 127,
        }
    cmd = [_python_bin(), str(store_py), *args]
    if env is None and _CAPTURE_STORE_ENV.get():
        env = os.environ.copy()
        # Capture mode is parent-owned.  Preserve an explicit disabled value;
        # the wrapper must never turn the global kill switch back on.
        env["ZMEM_CAPTURE"] = os.environ.get("ZMEM_CAPTURE", "1")
    # Start at the exact subprocess boundary.  Path resolution is outside this
    # interval, matching the MCP server's attributed timing contract.
    started = time.perf_counter()

    def _record_timing() -> None:
        if timing is not None:
            timing["t_ms"] = _elapsed_ms(started)

    # Context lookup is optional work on the passive path.  Keep its dedicated
    # budget at one second while retaining the existing longer cap for all
    # historical store commands.
    command_timeout = min(_STORE_TIMEOUT_S, 1.0) if args and args[0] == "query-rewrite" else _STORE_TIMEOUT_S
    if popen_factory is not None or timeout_s is not None:
        # Issue #177 retention path: injected Popen factory + explicit
        # deadline with the kill/communicate/wait drain (the same semantics
        # as hooks/lib/zmem-retain-process.py::run_retain).
        effective_timeout = (
            timeout_s if timeout_s is not None
            else _RETAIN_SUBPROCESS_TIMEOUT_S
        )
        factory = popen_factory or subprocess.Popen  # noqa: S603
        started = time.perf_counter()

        def _record_timing() -> None:  # noqa: F811 - scoped redefinition
            if timing is not None:
                timing["t_ms"] = _elapsed_ms(started)

        try:
            proc = factory(
                cmd,
                stdin=subprocess.PIPE if input_text is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            try:
                stdout, stderr = proc.communicate(
                    input_text, timeout=effective_timeout)
                code = proc.wait()
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    stdout, stderr = proc.communicate()
                except Exception:
                    stdout, stderr = "", ""
                proc.wait()
                code = 124
            _record_timing()
            return {
                "ok": code == 0,
                "stdout": stdout or "",
                "stderr": stderr or "",
                "returncode": code,
            }
        except Exception as exc:  # pragma: no cover — defensive
            _record_timing()
            return {
                "ok": False,
                "stdout": "",
                "stderr": f"store.py failed: {exc}",
                "returncode": 1,
            }
    try:
        proc = subprocess.run(  # noqa: S603 — argv is constructed, not shell
            cmd,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=command_timeout,
            env=env,
        )
        _record_timing()
        return {
            "ok": proc.returncode == 0,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "returncode": proc.returncode,
        }
    except subprocess.TimeoutExpired:
        _record_timing()
        return {
            "ok": False,
            "stdout": "",
            "stderr": f"store.py timed out after {command_timeout}s",
            "returncode": 124,
        }
    except Exception as exc:  # pragma: no cover — defensive
        _record_timing()
        return {
            "ok": False,
            "stdout": "",
            "stderr": f"store.py failed: {exc}",
            "returncode": 1,
        }


def _training_capture_script() -> Optional[Path]:
    home = _resolve_zmem_home()
    if home is None:
        return None
    script = home / "hooks" / "lib" / "zmem-training-capture.py"
    return script if script.is_file() else None


def _run_training_capture(action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Invoke the shared partial-capture adapter without exposing failures."""
    if _capture_disabled():
        return {}
    script = _training_capture_script()
    if script is None or action not in {
        "start", "start_standalone", "observe", "snapshot", "clear",
    }:
        return {}
    request = dict(payload)
    request["action"] = action
    encoded = _safe_json_dumps(request, max_bytes=64 * 1024)
    if encoded is None:
        return {}
    try:
        proc = subprocess.run(
            [_python_bin(), str(script), "--action", action],
            input=encoded + "\n", capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=_TRAINING_CAPTURE_TIMEOUT_S,
            check=False,
        )
        if proc.returncode != 0:
            return {}
        decoded = json.loads((proc.stdout or "{}").strip())
        return decoded if isinstance(decoded, dict) else {}
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError,
            json.JSONDecodeError):
        return {}


def _background_training_capture(action: str, payload: Dict[str, Any]) -> None:
    """Bound post-tool capture work so the Hermes callback stays fail-open."""
    if _capture_disabled():
        return
    if not _TRAINING_CAPTURE_INFLIGHT.acquire(blocking=False):
        return

    def _worker() -> None:
        try:
            _run_training_capture(action, payload)
        except Exception as exc:
            # Background capture is observational.  Keep unexpected adapter
            # failures out of the host's thread exception hook and preserve the
            # callback's fail-open contract.
            logger.debug("zmem background training capture failed: %s", exc)
        finally:
            _TRAINING_CAPTURE_INFLIGHT.release()

    try:
        threading.Thread(target=_worker, name="zmem-training-capture",
                         daemon=True).start()
    except Exception:
        _TRAINING_CAPTURE_INFLIGHT.release()


def _native_edit_path(args: Any) -> str:
    if isinstance(args, str):
        return _native_patch_path(args)
    if not isinstance(args, dict):
        return ""
    for key in ("path", "file_path", "notebook_path", "target_file", "filename"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key in ("edits", "files", "changes"):
        entries = args.get(key)
        if isinstance(entries, list):
            for entry in entries:
                path = _native_edit_path(entry)
                if path:
                    return path
    for key in ("patch", "patch_text", "patchText", "diff", "input", "content"):
        path = _native_patch_path(args.get(key))
        if path:
            return path
    return ""


def _native_patch_path(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    text = value.replace("\r", "")
    patterns = (
        r"^\s*\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(\S.*?)\s*$",
        r"^\s*\+\+\+\s+(?:b/)?([^\s]+)\s*$",
        r"^\s*---\s+(?:a/)?([^\s]+)\s*$",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.MULTILINE)
        if match:
            return match.group(1).strip()
    return ""


def _native_uri_id(value: Any) -> str:
    """Validate an identifier used in the stable Hermes evidence URI."""
    if not isinstance(value, str):
        return ""
    if len(value) > 256 or any(0xD800 <= ord(char) <= 0xDFFF for char in value[:256]):
        return ""
    value = value.strip()
    if not value or len(value) > 256 or any(char in value for char in ("/", "\\", "\x00")):
        return ""
    return value


def _native_bounded_text(value: Any, *, limit: int) -> str:
    """Bound scalar observer text before strip/case-fold/serialization."""
    if not isinstance(value, str) or len(value) > limit:
        return ""
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        return ""
    return value.strip()


def _native_ref_path(value: Any, *, limit: int = 4096) -> str:
    if not isinstance(value, str):
        return ""
    clean = re.sub(r"[\x00-\x1f\x7f\u2028\u2029]", " ", value).strip()
    if "://" not in clean and (clean.startswith(("/", "\\\\"))
                              or re.match(r"^[A-Za-z]:[\\\\/]", clean)):
        clean = clean.replace("\\", "/").rsplit("/", 1)[-1]
    return clean[:limit]


def _native_failure(value: Any, *, depth: int = 0, seen: Optional[set[int]] = None) -> bool:
    if depth > 8 or value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() not in {
            "", "ok", "success", "succeeded", "completed", "complete"
        }
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, list):
        return bool(value)
    if not isinstance(value, dict):
        return False
    seen = seen or set()
    marker = id(value)
    if marker in seen:
        return False
    seen.add(marker)
    try:
        for key in ("status", "error", "error_message", "error_type", "failure"):
            candidate = value.get(key)
            if key == "status":
                if isinstance(candidate, str) and candidate.strip().lower() not in {
                    "", "ok", "success", "succeeded", "completed", "complete"
                }:
                    return True
            elif candidate not in (None, "", False, 0, [], {}):
                if _native_failure(candidate, depth=depth + 1, seen=seen):
                    return True
        return any(_native_failure(value.get(key), depth=depth + 1, seen=seen)
                   for key in ("result", "tool_result", "tool_output", "details", "cause"))
    finally:
        seen.remove(marker)


def _stable_evidence_id(values: Dict[str, Any]) -> str:
    supplied = values.get("evidence_id")
    try:
        if isinstance(supplied, str):
            return str(uuid.UUID(supplied))
    except (AttributeError, TypeError, ValueError):
        pass
    task_id = _native_uri_id(values.get("task_id"))
    call_id = _native_uri_id(values.get("tool_call_id"))
    if task_id and call_id:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"zmem-hermes:{task_id}:{call_id}"))
    return str(uuid.uuid4())


def _native_utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _native_json_size(
    value: Any, *, budget: int, depth: int = 0, seen: Optional[set[int]] = None,
) -> Optional[int]:
    """Bound JSON-shaped observer values before compact serialization.

    Hermes supplies JSON-compatible payloads.  Rejecting other objects avoids
    invoking arbitrary ``__str__`` implementations in the synchronous host
    callback.  The estimate is conservative and bounded by depth/container
    limits; it is only an admission check, never a truncation operation.
    """
    if budget < 0 or depth > 32:
        return None
    if value is None:
        return 4
    if isinstance(value, bool):
        return 4 if value else 5
    if isinstance(value, int):
        try:
            size = len(str(value))
        except (ValueError, OverflowError):
            return None
        return size if size <= budget else None
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        size = len(repr(value))
        return size if size <= budget else None
    if isinstance(value, str):
        # Refuse huge strings before any UTF-8 allocation or escaping pass.
        if len(value) > budget:
            return None
        size = 2
        for char in value:
            codepoint = ord(char)
            if 0xD800 <= codepoint <= 0xDFFF:
                return None
            if char in {'"', "\\"} or char in {"\b", "\f", "\n", "\r", "\t"}:
                size += 2
            elif codepoint < 0x20:
                size += 6
            else:
                try:
                    size += len(char.encode("utf-8"))
                except UnicodeEncodeError:
                    return None
            if size > budget:
                return None
        return size
    if not isinstance(value, (dict, list, tuple)):
        return None
    if seen is None:
        seen = set()
    object_id = id(value)
    if object_id in seen:
        return None
    seen.add(object_id)
    try:
        if isinstance(value, dict):
            if len(value) > 256:
                return None
            size = 2
            for key, item in value.items():
                if not isinstance(key, str):
                    return None
                key_size = _native_json_size(key, budget=budget - size, depth=depth + 1, seen=seen)
                item_size = _native_json_size(item, budget=budget - size, depth=depth + 1, seen=seen)
                if key_size is None or item_size is None:
                    return None
                size += key_size + 1 + item_size
                if size > budget:
                    return None
            return size
        if len(value) > 256:
            return None
        size = 2
        for item in value:
            item_size = _native_json_size(item, budget=budget - size, depth=depth + 1, seen=seen)
            if item_size is None:
                return None
            size += item_size + 1
            if size > budget:
                return None
        return size
    finally:
        seen.remove(object_id)


def _native_evidence_row(
    values: Dict[str, Any], *, clock: Optional[Any] = None
) -> Optional[str]:
    """Build one bounded row from Hermes' keyword-only observer payload."""
    tool_name = _native_bounded_text(values.get("tool_name"), limit=256)
    session_id = _native_bounded_text(values.get("session_id"), limit=256)
    task_id = _native_uri_id(values.get("task_id"))
    tool_call_id = _native_uri_id(values.get("tool_call_id"))
    if not tool_name or not session_id:
        return None
    # These are part of the active post_tool_call payload contract.  Presence
    # is checked separately from truthiness so a host can explicitly report a
    # null result while still satisfying the observer shape.
    if not task_id or not tool_call_id or any(
        key not in values for key in ("args", "result", "duration_ms")
    ):
        return None
    args = values.get("args")
    result = values.get("result")
    try:
        args_size = _native_json_size(args, budget=_NATIVE_EVIDENCE_MAX_BYTES - 2048)
        result_size = _native_json_size(result, budget=_NATIVE_EVIDENCE_MAX_BYTES - 2048)
        duration_size = _native_json_size(
            values.get("duration_ms"), budget=_NATIVE_EVIDENCE_MAX_BYTES - 2048
        )
    except (RecursionError, TypeError, ValueError, UnicodeError):
        return None
    if args_size is None or result_size is None or duration_size is None or (
        args_size + result_size + duration_size > _NATIVE_EVIDENCE_MAX_BYTES - 2048
    ):
        return None
    for key, limit in (("status", 256), ("error_message", 512),
                       ("error_type", 256)):
        raw_text = values.get(key)
        if isinstance(raw_text, str) and len(raw_text) > limit:
            return None
    status_value = _native_bounded_text(values.get("status"), limit=256)
    status = status_value.lower()
    raw_error = values.get("error")
    error_message = _native_bounded_text(values.get("error_message"), limit=512)
    error_type = _native_bounded_text(values.get("error_type"), limit=256)
    if isinstance(raw_error, dict):
        error_message = error_message or _native_bounded_text(raw_error.get("message"), limit=512)
        error_type = error_type or _native_bounded_text(raw_error.get("type"), limit=256)
    explicit_failed = status in {"error", "failed", "failure"}
    if isinstance(result, dict):
        result_status = result.get("status")
        result_status_text = _native_bounded_text(result_status, limit=256)
        if result_status_text.lower() in {"error", "failed", "failure"}:
            explicit_failed = True
    failed = explicit_failed or bool(error_message) or bool(error_type) or _native_failure(result)
    ref_path = _native_ref_path(_native_edit_path(args))
    normalized = tool_name.strip().lower().replace("-", "_").replace(" ", "_")
    edit_names = {
        "edit", "edit_file", "write", "write_file", "writefile", "multi_edit",
        "multiedit", "apply_patch", "applypatch", "patch_file", "patchfile",
        "notebookedit", "notebook_edit", "str_replace_editor", "strreplaceeditor",
    }
    kind = "tool_failure" if failed else ("edit" if normalized in edit_names and ref_path else "tool_call")
    excerpt_value = {
        "tool_name": tool_name,
        "args": args,
        "result": result,
        "duration_ms": values.get("duration_ms"),
    }
    try:
        excerpt = _safe_json_dumps(excerpt_value, max_bytes=_NATIVE_EVIDENCE_MAX_BYTES - 2048)
        if excerpt is None:
            return None
        evidence_id = _stable_evidence_id(values)
        row = {
            "id": evidence_id,
            "session_id": session_id.strip(),
            "lane": "hermes-provider",
            "moment": "pretool",
            "kind": kind,
            "ts": (clock or _native_utc_now)(),
            "excerpt": excerpt,
            "ref_path": ref_path if kind == "edit" else (
                f"hermes://{quote(task_id, safe='')}/{quote(tool_call_id, safe='')}"
            ),
            "ref_offset": None,
        }
        serialized = _safe_json_dumps(row, max_bytes=_NATIVE_EVIDENCE_MAX_BYTES)
        if serialized is None:
            return None
    except (TypeError, ValueError, RecursionError):
        return None
    if len(serialized.encode("utf-8")) > _NATIVE_EVIDENCE_MAX_BYTES:
        return None
    return serialized


def _remote_env_active() -> bool:
    """Issue #289 (T-10): True when the transport configuration resolves to
    the remote MCP mode (mirrors ``_select_transport``'s env precedence) —
    module-level ``store.py`` consumers (evidence writes) skip rather than
    spawn a locally-refused subprocess.  Returns False when the transport
    module is unavailable so an import failure keeps local behavior."""
    if _transport is None:
        return False
    env = os.environ
    mode = str(env.get("ZMEM_HERMES_MODE", "") or "").strip().lower()
    if mode == "local":
        return False
    if mode == "mcp":
        return True
    return bool((env.get("ZMEM_MCP_URL", "") or "").strip()
                or (env.get("ZMEM_REMOTE_URL", "") or "").strip())


def _native_evidence_worker() -> None:
    while True:
        serialized = _NATIVE_EVIDENCE_QUEUE.get()
        try:
            # Issue #289 (T-10): evidence rows live in the memory store —
            # in remote mode that store is the hub's; skip rather than
            # spawn a locally-refused subprocess (the queue drain still
            # completes).
            if _remote_env_active():
                logger.debug(
                    "zmem native evidence write skipped (remote mode)")
            else:
                _run_store(["evidence", "write"], input_text=serialized)
        except Exception:
            pass
        finally:
            _NATIVE_EVIDENCE_QUEUE.task_done()


def _ensure_native_evidence_workers() -> None:
    global _NATIVE_EVIDENCE_STARTED
    if _NATIVE_EVIDENCE_STARTED:
        return
    with _NATIVE_EVIDENCE_START_LOCK:
        if _NATIVE_EVIDENCE_STARTED:
            return
        # Mark admission initialized before starting threads.  If the host
        # refuses a later thread.start(), repeated callbacks must not keep
        # creating more first workers; one successfully started daemon is
        # sufficient for best-effort evidence delivery.
        _NATIVE_EVIDENCE_STARTED = True
        for index in range(_NATIVE_EVIDENCE_WORKERS):
            thread = threading.Thread(
                target=_native_evidence_worker,
                name=f"zmem-evidence-{index}",
                daemon=True,
            )
            try:
                thread.start()
            except Exception:
                break


def _enqueue_native_evidence(values: Dict[str, Any], *, clock: Optional[Any] = None) -> None:
    serialized = _native_evidence_row(values, clock=clock)
    if serialized is None:
        return
    _ensure_native_evidence_workers()
    try:
        _NATIVE_EVIDENCE_QUEUE.put_nowait(serialized)
    except queue.Full:
        # Observer admission is bounded and never delays a host callback.
        return


# -- tool schemas ------------------------------------------------------------

_SEARCH_SCHEMA: Dict[str, Any] = {
    "name": "zmem_search",
    "description": (
        "Semantic + full-text search of cross-session memory (lessons, "
        "conventions, facts, preferences shared across Hermes, ZCode, Claude "
        "Code, and Codex). Use before answering anything that may depend on "
        "past work, decisions, or gotchas. Vary the wording and re-search for "
        "multi-part questions. Defaults to your session's namespace; pass "
        "namespace='*' to search across all namespaces (store-wide)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "What to search for (a sentence or keyword works).",
            },
            "namespace": {
                "type": "string",
                "description": (
                    "Scope (default: your session's namespace). Pass '*' "
                    "to search across all namespaces (store-wide); pass a "
                    "specific namespace (e.g. 'project:repo') to scope to "
                    "that tier (cross-project lessons from user:global are "
                    "still surfaced alongside, up to 3)."
                ),
            },
            "limit": {
                "type": "integer",
                "description": "Max results (default 5, hard-max 50).",
            },
            "prompt_timestamp": {
                "type": "string",
                "description": (
                    "Optional ISO-8601 timestamp of the prompt being worked "
                    "on (e.g. 2026-09-10T15:30:00Z). Resolves relative "
                    "temporal phrases like 'last week' against the prompt's "
                    "own clock instead of wall time; invalid values are "
                    "ignored."
                ),
            },
        },
        "required": ["query"],
    },
}

# Source the type/signal enums from schema_meta (via the same loader _tool_add
# uses) so the tool SCHEMA the agent sees and the runtime VALIDATION share one
# source of truth — previously this was a 5th hard-coded copy of the enums that
# bypassed schema_meta entirely (PRR-014). The schema snapshot is taken once at
# import (MCP tool schemas are static by contract), while _tool_add re-resolves
# per call so a test that repoints ZMEM_HOME picks up the move; in steady state
# (no mid-process ZMEM_HOME change) the two are identical.
_SCHEMA_CONSTANTS = _store_constants()
# v15 (#173 PR-review F22): the advertised `type` enum must only list what this
# surface can actually WRITE. `state` became writable here when the tool
# gained the expiry params (#326): add requires expiry_class for it and
# forwards both flags to store.py; update forwards them and lets the CLI's
# action-time consult resolve the target's effective type (#317). The enum is
# derived from the real ALLOWED_TYPES rather than a hand-maintained literal,
# so a future type is advertised only if this surface can write it;
# `_ADDABLE_TYPES` (below) is the runtime-write check twin.
# TWO exclusions remain, each for its own reason:
#   `entity_card`  — card-refresh-only, born only through the refresh path (#179)
#   `event`        — needs occurrence endpoints this surface does not take (#178)
# Loaded and degraded paths agree: the derivation below subtracts both from
# the real enum, and the degraded fallback literal carries `state` since
# #326, so the F23 split-brain guard holds.
_OCCURRENCE_TYPES = frozenset({"event"})
_CARD_REFRESH_ONLY_TYPES = frozenset({"entity_card"})
_ADDABLE_TYPES = tuple(
    t for t in _SCHEMA_CONSTANTS["ALLOWED_TYPES"]
    if t not in _OCCURRENCE_TYPES and t not in _CARD_REFRESH_ONLY_TYPES
)
_ADD_TYPE_ENUM = list(_ADDABLE_TYPES)
_ADD_EXPIRY_ENUM = list(_SCHEMA_CONSTANTS.get(
    "STATE_EXPIRY_CLASSES", ("endpoint", "setting", "metric")))
_ADD_SIGNAL_ENUM = list(_SCHEMA_CONSTANTS["ALLOWED_SIGNALS"])
_ADD_TAINT_ENUM = list(_SCHEMA_CONSTANTS["ALLOWED_TAINTS"])

_ADD_SCHEMA: Dict[str, Any] = {
    "name": "zmem_add",
    "description": (
        "Capture a grounded lesson / convention / fact / preference to "
        "cross-session memory. Call this when you discover something reusable: "
        "a workaround, a project convention, a corrected assumption, a stable "
        "preference. Ground it with --signal when known (test > reviewer > "
        "user > none) so future sessions can weigh its reliability."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "include_outcome": {
                "type": "boolean",
                "description": "Request versioned add and fold details; default false.",
            },
            "inspect_spelling": {
                "type": "boolean",
                "description": (
                    "Offer inspect_keeper when a normalized-equal add kept other "
                    "spelling or whitespace than sent; implies include_outcome."
                ),
            },
            "type": {
                "type": "string",
                "enum": _ADD_TYPE_ENUM,
                "description": "Memory type.",
            },
            "content": {
                "type": "string",
                "description": "The memory, written to be useful out of context.",
            },
            "namespace": {
                "type": "string",
                "description": "Scope key (default: derived from session).",
            },
            "tags": {
                "type": "string",
                "description": "Comma-separated tags.",
            },
            "signal": {
                "type": "string",
                "enum": _ADD_SIGNAL_ENUM,
                "description": "How strongly grounded this memory is.",
            },
            "taint": {
                "type": "string",
                "enum": _ADD_TAINT_ENUM,
                "description": "Provenance/trust origin (issue #59, 4.7). "
                               "Default is 'untrusted_tool': this agent's "
                               "write is ungrounded self-opinion unless you "
                               "claim more. Use 'untrusted_web' for content "
                               "fetched from the web; 'trusted_internal' only "
                               "when a human/test/closeout grounded it.",
            },
            "source_ref": {
                "type": "string",
                "description": "Provenance (e.g. session:<id>).",
            },
            "expiry_class": {
                "type": "string",
                "enum": _ADD_EXPIRY_ENUM,
                "description": "Required for type=state: the expiry class "
                               "(endpoint|setting|metric) governing this "
                               "state memory's injection window (#326).",
            },
            "inject_until": {
                "type": "string",
                "description": "Optional for type=state: UTC ISO-8601 "
                               "instant (e.g. 2027-01-01T00:00:00Z) after "
                               "which passive injection stops.",
            },
        },
        "required": ["type", "content"],
    },
}

_SUPERSEDE_SCHEMA: Dict[str, Any] = {
    "name": "zmem_supersede",
    "description": (
        "Mark a stored memory obsolete (corrected, OBE, or wrong). Future "
        "recall skips superseded memories. Use when a new lesson contradicts "
        "an older one."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "id": {
                "type": "string",
                "description": "The memory id returned by zmem_search.",
            },
            "reason": {
                "type": "string",
                "description": "Why it's obsolete.",
            },
        },
        "required": ["id"],
    },
}

_UPDATE_SCHEMA: Dict[str, Any] = {
    "name": "zmem_update",
    "description": (
        "Append-only update of a stored memory (issue #59, 4.2): replace its "
        "content (and optionally metadata) with a NEW live row, tombstone the "
        "old row (keeping full history), and link the new row back to the old "
        "via update_of. Point-in-time recall (--as-of) before the update still "
        "returns the OLD content; after returns the NEW. The id must be a LIVE "
        "memory (use zmem_search to find one); an unknown or already-superseded "
        "id is refused. Prefer this over add-then-supersede when revising a fact."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "id": {
                "type": "string",
                "description": "id of the live memory to update.",
            },
            "content": {
                "type": "string",
                "description": "The new content (replaces the old row's content).",
            },
            "type": {
                "type": "string",
                "enum": _ADD_TYPE_ENUM,
                "description": "Override the memory type (default: inherit).",
            },
            "tags": {
                "type": "string",
                "description": "Override comma-separated tags (default: inherit).",
            },
            "source_ref": {
                "type": "string",
                "description": "Override provenance (default: inherit).",
            },
            "signal": {
                "type": "string",
                "enum": _ADD_SIGNAL_ENUM,
                "description": "Override grounding signal (default: inherit).",
            },
            "taint": {
                "type": "string",
                "enum": _ADD_TAINT_ENUM,
                "description": "Provenance/trust origin override (issue #59, "
                               "4.7). Default 'untrusted_tool'; the surviving "
                               "row keeps the WORST of this and the replaced "
                               "row's taint.",
            },
            "expiry_class": {
                "type": "string",
                "enum": _ADD_EXPIRY_ENUM,
                "description": "Expiry class override for state targets "
                               "(#326); with type omitted, the target's "
                               "effective type resolves at apply time (#317).",
            },
            "inject_until": {
                "type": "string",
                "description": "UTC ISO-8601 instant override for state "
                               "targets (e.g. 2027-01-01T00:00:00Z).",
            },
        },
        "required": ["id", "content"],
    },
}

_INVALIDATE_SCHEMA: Dict[str, Any] = {
    "name": "zmem_invalidate",
    "description": (
        "Tombstone a memory BECAUSE THE FACT IS NO LONGER TRUE, with a REQUIRED "
        "reason so the correction is auditable (issue #59, 4.3). Future recall "
        "skips it (history preserved). Prefer this over zmem_supersede when the "
        "old memory is wrong or obsolete — a contradiction correction; "
        "zmem_supersede remains for general tombstones with no reason."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "id": {
                "type": "string",
                "description": "id of the live memory to invalidate.",
            },
            "reason": {
                "type": "string",
                "description": "Why the fact is no longer true (REQUIRED).",
            },
        },
        "required": ["id", "reason"],
    },
}

_SESSION_START_SCHEMA: Dict[str, Any] = {
    "name": "zmem_session_start",
    "description": (
        "Passive session prefetch (issue #65, 10.5 — MCP session_start twin). "
        "Returns a fenced, provenance-tagged context block of this session's "
        "namespace recent high-confidence memories. Never bumps "
        "retrieval_count (--no-bump), omits injection-risk and untrusted_web "
        "rows, and honors ZMEM_INJECT_TOKEN_BUDGET (decision/constraint rows "
        "are never dropped). Call once at session start; pair with "
        "zmem_session_end. If the response includes a reservation, acknowledge "
        "it with zmem_prefetch_ack after receiving the context."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "namespace": {
                "type": "string",
                "description": (
                    "Scope (default: this session's namespace)."
                ),
            },
            "limit": {
                "type": "integer",
                "description": "Max rows to consider (default 3, hard-max 50).",
            },
        },
        "required": [],
    },
}

_PREFETCH_ACK_SCHEMA: Dict[str, Any] = {
    "name": "zmem_prefetch_ack",
    "description": "Acknowledge a remote session context reservation after receiving its context.",
    "parameters": {
        "type": "object",
        "properties": {"reservation": {"type": "string"}},
        "required": ["reservation"],
    },
}

_SESSION_END_SCHEMA: Dict[str, Any] = {
    "name": "zmem_session_end",
    "description": (
        "End-of-session pairing tool (issue #65, 10.5 — MCP session_end twin). "
        "Without a note it is a pure NO-WRITE acknowledgement (nothing stored, "
        "no organize/consolidate). With a note, exactly one memory row is "
        "written via the standard add path (type fact, signal none, taint "
        "untrusted_tool, capture-mode auto so secret redaction runs)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "note": {
                "type": "string",
                "description": "Optional durable session note (omit for a no-write ack).",
            },
            "namespace": {
                "type": "string",
                "description": "Scope (default: this session's namespace).",
            },
        },
        "required": [],
    },
}

_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    _SEARCH_SCHEMA,
    _ADD_SCHEMA,
    _SUPERSEDE_SCHEMA,
    _UPDATE_SCHEMA,
    _INVALIDATE_SCHEMA,
    _SESSION_START_SCHEMA,
    _SESSION_END_SCHEMA,
]


def _tool_error(msg: str) -> str:
    """JSON error string for tool-call failures (mirrors tools.registry.tool_error)."""
    return _safe_json_dumps({"error": msg}) or "{}"


_CAPTURE_TOOLS = frozenset({"zmem_add", "zmem_session_end"})
_capture_call = contextvars.ContextVar("zmem_hermes_capture_call", default=None)


def _capture_identity_middleware(*, tool_name, args, next_call, session_id=None,
                                 tool_call_id=None, **_metadata):
    identity = None
    if (tool_name in _CAPTURE_TOOLS and isinstance(session_id, str)
            and isinstance(tool_call_id, str)
            and 0 < len(session_id) <= 512 and 0 < len(tool_call_id) <= 512):
        # Host IDs are opaque. Use the source tuple, independent of the payload.
        name = json.dumps(["zmem-hermes-capture", session_id, tool_name, tool_call_id],
                          separators=(",", ":"))
        identity = (tool_name, str(uuid.uuid5(uuid.NAMESPACE_URL, name)))
    marker = _capture_call.set(identity)
    try:
        return next_call(args)
    finally:
        _capture_call.reset(marker)


# BEGIN GENERATED confirmed_add. Edit storelib/add_outcome.py, then run
# python scripts/sync_add_receipt.py
def _confirmed_add(payload):
    return (isinstance(payload, dict)
            and isinstance(payload.get("id"), str)
            and bool(payload["id"].strip())
            and payload.get("ok") is not False
            and not payload.get("error")
            and payload.get("result") in ("stored", "deduped"))
# END GENERATED confirmed_add


def _add_receipt_options(args: Dict[str, Any], content: str):
    """Read the receipt opt-ins of one add.

    Returns (projection wanted, text for the hub, hub arguments, CLI flags).
    """
    if args.get("inspect_spelling") is not True:
        wanted = args.get("include_outcome") is True
        return (wanted, content, {"include_outcome": True} if wanted else {},
                ["--include-outcome"] if wanted else [])
    # Compare what the caller sent: the hub trims for itself, and the local
    # store gets the digest because the text it receives is already trimmed.
    sent = args["content"]
    digest = hashlib.sha256(sent.encode("utf-8", "surrogatepass")).hexdigest()
    return (True, sent, {"include_outcome": True, "inspect_spelling": True},
            ["--include-outcome", "--inspect-spelling", digest])


def _relay_add_outcome(response: Dict[str, Any], payload: Any) -> Dict[str, Any]:
    # Load the pure response contract without injecting the store stack into
    # the host application's module search path.
    home = _resolve_zmem_home() or Path(__file__).resolve().parents[1]
    path = home / "skills" / "memory" / "scripts" / "storelib" / "add_outcome.py"
    try:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("zmem_add_outcome_contract", path)
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if callable(getattr(module, "with_add_outcome", None)):
                    return module.with_add_outcome(response, payload)
    except Exception:
        # An interrupted or mixed installation cannot erase a write receipt.
        pass
    # Mixed installations may lack the projection helper. Preserve a
    # confirmed legacy receipt without inventing new fold details.
    if _confirmed_add(payload):
        return {**response, "add_outcome_status": "unavailable"}
    return {"error": "add_outcome_unconfirmed", "outcome": "unknown"}


def _structured_write_response(r: Dict[str, Any], *, ok_result: str,
                               capture_op_id: str | None = None,
                               include_outcome: bool = False) -> str:
    """Shape an add/update tool response from store.py ``--json`` output.

    v13 (issue #65, 10.8): the CLI prints ``{"id", "result", "warnings"}``
    (structured warnings; redaction carries a count). A legacy non-JSON stdout
    (pre-v13 store.py) degrades to the old ``{"result", "raw"}`` shape.
    """
    if not r["ok"]:
        message = f"{ok_result.capitalize()} failed: {_sanitize_store_error(r)}"
        if include_outcome and r.get("returncode") == 124:
            return _safe_json_dumps({"error": message, "outcome": "unknown"}) or "{}"
        return _tool_error(message)
    stdout = (r["stdout"] or "").strip()
    parsed = None
    if stdout:
        try:
            maybe = json.loads(stdout)
            if isinstance(maybe, dict):
                parsed = maybe
        except json.JSONDecodeError:
            parsed = None
    if parsed is not None:
        if parsed.get("result") == "queued":
            if (capture_op_id is None or parsed.get("op_id") != capture_op_id
                    or parsed.get("ok") is not True):
                return _tool_error("Capture response did not confirm durable custody")
            return json.dumps({"result": "queued", "op_id": capture_op_id})
        resp: Dict[str, Any] = {"result": parsed.get("result", ok_result), "id": parsed.get("id")}
        if parsed.get("created_new") is not None:
            resp["created_new"] = parsed.get("created_new")
        if parsed.get("warnings"):
            resp["warnings"] = parsed.get("warnings")
        if include_outcome:
            resp = _relay_add_outcome(resp, parsed)
        return _safe_json_dumps(resp) or "{}"
    if include_outcome:
        return _safe_json_dumps(_relay_add_outcome({}, None)) or "{}"
    return _safe_json_dumps({"result": ok_result, "raw": stdout}) or "{}"


def _transport_write_response(resp: Any, *, ok_result: str,
                              action: str, include_outcome: bool = False) -> str:
    """Issue #289 (T-10): shape a hub MCP write-tool response (an already
    parsed dict from ``fleet.transport.McpHttp``) into the same JSON string
    ``_structured_write_response`` produces for the local path.  A transport
    failure (unreachable hub, refused call) is a structured agent-visible
    error — never a silent success."""
    if not isinstance(resp, dict):
        return _tool_error(
            f"{action} failed: hub returned an invalid response")
    if resp.get("ok") is False:
        reason = str(resp.get("reason") or "empty-pool")
        if reason == "hub-unreachable":
            return _tool_error(
                f"{action} failed: hub unreachable "
                f"(ZMEM_MCP_URL/ZMEM_REMOTE_URL target did not answer)")
        return _tool_error(f"{action} failed: {reason}")
    if resp.get("error"):
        message = f"{action} failed: {resp['error']}"
        if include_outcome and resp.get("outcome") == "unknown":
            return _safe_json_dumps({"error": message, "outcome": "unknown"}) or "{}"
        return _tool_error(message)
    out: Dict[str, Any] = {
        "result": resp.get("result", ok_result), "id": resp.get("id")}
    if resp.get("created_new") is not None:
        out["created_new"] = resp.get("created_new")
    if resp.get("warnings"):
        out["warnings"] = resp.get("warnings")
    if include_outcome:
        out = _relay_add_outcome(out, resp)
    return _safe_json_dumps(out) or "{}"


# -- provider ----------------------------------------------------------------

# Issue #161: the typed provider-configuration schema.  Order is the
# host-facing contract (ten entries, fixed); ``token_file`` is schema-only —
# the issue scopes token behavior to #160, whose resolvers own the
# ZMEM_MCP_TOKEN_FILE channel, so no provider code path consumes the value.
def _config_schema_entries() -> List[Dict[str, Any]]:
    """Fresh schema entries per call so hosts cannot mutate the shared shape."""
    return [
        {"key": "mode",
         "description": "Transport mode: local subprocess store or MCP over HTTP.",
         "type": "enum", "default": "local",
         "choices": ("local", "mcp"), "minimum": None,
         "secret": None, "env_var": None},
        {"key": "url",
         "description": "MCP endpoint URL used when mode is mcp.",
         "type": "text", "default": "",
         "choices": None, "minimum": None,
         "secret": None, "env_var": None},
        {"key": "token_file",
         "description": "Path to a bearer-token file for MCP auth (read by the #160 token resolver from ZMEM_MCP_TOKEN_FILE).",
         "type": "text", "default": "",
         "choices": None, "minimum": None,
         "secret": True, "env_var": "ZMEM_MCP_TOKEN_FILE"},
        {"key": "namespace_policy",
         "description": "How the memory namespace is chosen: derived from the agent workspace, or fixed.",
         "type": "enum", "default": "derive",
         "choices": ("derive", "fixed"), "minimum": None,
         "secret": None, "env_var": None},
        {"key": "fixed_namespace",
         "description": "Namespace used when namespace_policy is fixed (must satisfy the zmem namespace grammar).",
         "type": "text", "default": "user:global",
         "choices": None, "minimum": None,
         "secret": None, "env_var": None},
        {"key": "injection_token_budget",
         "description": "Maximum tokens of memory context injected per turn (0 = provider default). Schema-only in this release; consumed by #162/#177.",
         "type": "integer", "default": 0,
         "choices": None, "minimum": 0,
         "secret": None, "env_var": None},
        {"key": "global_policy",
         "description": "Whether user:global memories may be recalled in project sessions. Schema-only in this release; consumed by #163.",
         "type": "enum", "default": "include",
         "choices": ("include", "exclude"), "minimum": None,
         "secret": None, "env_var": None},
        {"key": "deadline_s",
         "description": "Wall-clock budget in seconds for each prefetch (must be > 0; the #160 resolver clamps to its own maximum).",
         "type": "number", "default": 6.0,
         "choices": None, "minimum": None,
         "secret": None, "env_var": None},
        {"key": "query_context",
         "description": "Whether recall queries carry surrounding conversation context. Schema-only in this release; consumed by #162.",
         "type": "boolean", "default": True,
         "choices": None, "minimum": None,
         "secret": None, "env_var": None},
        {"key": "auto_retain",
         "description": "Opt-in flag consumed by the retention workstream (#177); disabled by default.",
         "type": "boolean", "default": False,
         "choices": None, "minimum": None,
         "secret": None, "env_var": None},
    ]


# The nine keys save_config persists — everything but the secret token_file.
_PERSISTED_CONFIG_KEYS = (
    "mode", "url", "namespace_policy", "fixed_namespace",
    "injection_token_budget", "global_policy", "deadline_s",
    "query_context", "auto_retain",
)

# Config key -> #160 seam env key.  token_file deliberately absent (see
# _config_schema_entries): ZMEM_MCP_TOKEN_FILE stays owned by transport.py.
_CONFIG_ENV_KEYS = {
    "mode": "ZMEM_HERMES_MODE",
    "url": "ZMEM_MCP_URL",
    "deadline_s": "ZMEM_HERMES_DEADLINE_S",
}

_HOST_MODULE: Optional[Any] = None


def _load_host_module():
    """Import skills/memory/scripts/host.py lazily for namespace derivation.

    The provider never imports the memory-store library (issue #161); host.py
    is stdlib-only at module top and is the same producer the launcher uses,
    which is what makes provider and launcher namespace keys agree byte for
    byte.  Any failure returns None and the caller falls back to
    ``user:global``.
    """
    global _HOST_MODULE
    if _HOST_MODULE is not None:
        return _HOST_MODULE
    home = _resolve_zmem_home()
    if home is None:
        return None
    scripts_dir = Path(home) / "skills" / "memory" / "scripts"
    host_path = scripts_dir / "host.py"
    if not host_path.is_file():
        return None
    try:
        # Pure file-path import, mirroring _host()'s collision-proofing
        # (see its docstring): no sys.path insertion and no sys.modules
        # slot claimed under a generic name — a long-lived host process
        # must not have zmem's scripts dir shadow future `import host` /
        # `import store` statements from other plugins.  host.py is
        # stdlib-only at module top, so the by-path load is self-sufficient
        # for resolve_namespace.
        spec = importlib.util.spec_from_file_location("zmem_host", host_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _HOST_MODULE = module
        return module
    except Exception:
        return None


def _hermes_config_path(hermes_home=None) -> Path:
    """Resolve <hermes_home>/zmem/config.json: kwarg, then ZMEM_HOME, then cwd."""
    home = hermes_home or os.environ.get("ZMEM_HOME") or os.getcwd()
    return Path(home) / "zmem" / "config.json"


_SCHEMA_META_MODULE: Optional[Any] = None


def _load_schema_meta_module():
    """Import skills/memory/scripts/schema_meta.py by path (stdlib-only),
    for fixed_namespace grammar validation.  Returns None on any failure;
    the caller then skips grammar validation rather than failing closed on
    a broken in-tree helper."""
    global _SCHEMA_META_MODULE
    if _SCHEMA_META_MODULE is not None:
        return _SCHEMA_META_MODULE
    home = _resolve_zmem_home()
    if home is None:
        return None
    module_path = (Path(home) / "skills" / "memory" / "scripts"
                   / "schema_meta.py")
    if not module_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location(
            "zmem_schema_meta", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _SCHEMA_META_MODULE = module
        return module
    except Exception:
        return None


# -- passive prefetch cache (issue #162) -------------------------------------

PREFETCH_CACHE_TTL_S = 30.0

# Required-keys fallback used only when the store-owned constants cannot be
# loaded (mirrors the #158 closed envelope shape; see the module docstring of
# hermes-plugin/transport.py for the same fourteen names).
_ENVELOPE_REQUIRED_FALLBACK = (
    "results", "count", "omitted", "reason", "excluded", "candidate_ids",
    "tokens_used", "tokens_budget", "budget_dropped", "budget_admission",
    "budget_truncated", "budget_dropped_protected", "arms", "rendered",
)

_ENVELOPE_KEYS_MODULE: Optional[Any] = None
_ENVELOPE_KEYS_WARNED = False


def _load_envelope_key_constants():
    """Consume the #158 envelope key policy from the store's own source.

    Loads ``skills/memory/scripts/storelib/inject.py`` by file path under a
    private module name (the same stdlib-only pattern as
    ``_load_schema_meta_module`` above — that module's import-time surface is
    stdlib-only; its selector imports are lazy), so this plugin consumes the
    store-owned ``INJECTION_ENVELOPE_REQUIRED`` / ``INJECTION_ENVELOPE_OPTIONAL``
    frozensets instead of defining another set. Returns the pair, or ``None``
    on any load failure (the caller then degrades to required-keys-present
    validation, the same coercion the #160 transports already apply).
    """
    global _ENVELOPE_KEYS_MODULE, _ENVELOPE_KEYS_WARNED
    if _ENVELOPE_KEYS_MODULE is not None:
        return _ENVELOPE_KEYS_MODULE
    global _ENVELOPE_KEYS_WARNED
    home = _resolve_zmem_home()
    if home is None:
        if not _ENVELOPE_KEYS_WARNED:
            _ENVELOPE_KEYS_WARNED = True
            logger.warning(
                "zmem: envelope key policy unavailable (no zmem checkout "
                "resolved); falling back to required-keys-present "
                "validation")
        return None
    module_path = (Path(home) / "skills" / "memory" / "scripts"
                   / "storelib" / "inject.py")
    if not module_path.is_file():
        if not _ENVELOPE_KEYS_WARNED:
            _ENVELOPE_KEYS_WARNED = True
            logger.warning(
                "zmem: envelope key policy unavailable (%s missing); "
                "falling back to required-keys-present validation",
                module_path)
        return None
    try:
        spec = importlib.util.spec_from_file_location(
            "zmem_envelope_keys", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        required = getattr(module, "INJECTION_ENVELOPE_REQUIRED", None)
        optional = getattr(module, "INJECTION_ENVELOPE_OPTIONAL", None)
        if not isinstance(required, (frozenset, set)) \
                or not isinstance(optional, (frozenset, set)):
            return None
        _ENVELOPE_KEYS_MODULE = (frozenset(required), frozenset(optional))
        return _ENVELOPE_KEYS_MODULE
    except Exception:
        return None


_SESSION_REGISTRY_MODULE: Optional[Any] = None


def _load_session_registry_module():
    """Load ``skills/memory/scripts/storelib/session_registry.py`` by path.

    Same stdlib-only by-path pattern as ``_load_envelope_key_constants``
    above: the plugin consumes the store-owned registry implementation (one
    append, one verification, shared with every other host) instead of
    defining a second one. Returns None on any load failure — registration is
    best-effort and session start continues without it.
    """
    global _SESSION_REGISTRY_MODULE
    if _SESSION_REGISTRY_MODULE is not None:
        return _SESSION_REGISTRY_MODULE
    home = _resolve_zmem_home()
    if home is None:
        return None
    module_path = (Path(home) / "skills" / "memory" / "scripts"
                   / "storelib" / "session_registry.py")
    if not module_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location(
            "zmem_session_registry", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _SESSION_REGISTRY_MODULE = module
        return module
    except Exception:
        return None


_REGISTERED_SESSION_IDS: set = set()


def _register_session_identity(session_id: str) -> bool:
    """Append this session's identity to the closeout registry (FC-1d).

    The closeout gate trusts only the host-observed session id, so the caller
    passes ``self._session_id``. Everything here is best-effort: the ops
    directory resolves through ``host.resolve_store_path()`` (the same parent
    the store's own sidecars and ``closeout-status`` use), and any failure
    returns False rather than touching the session-start path.
    """
    try:
        if not session_id or session_id in _REGISTERED_SESSION_IDS:
            return False
        module = _load_session_registry_module()
        host_module = _load_host_module()
        if module is None or host_module is None:
            return False
        ops_dir = Path(host_module.resolve_store_path()).parent / "ops"
        written = bool(module.register_session(str(ops_dir), session_id,
                                               "hermes"))
        # Latch only a confirmed write: a transient failure must not
        # suppress every later attempt in this process.
        if written:
            _REGISTERED_SESSION_IDS.add(session_id)
            # A long-lived gateway handles many sessions; keep the latch
            # bounded rather than growing it for the process lifetime.
            if len(_REGISTERED_SESSION_IDS) > 512:
                _REGISTERED_SESSION_IDS.clear()
        return written
    except Exception:
        return False


def _is_trivial_query(normalized_query: str) -> bool:
    """A bare pleasantry never warms the cache nor hits the store (#162)."""
    return normalized_query.casefold() in ("ok", "yes", "no", "thanks",
                                           "thank you")


class _ThreadScheduler:
    """Production Scheduler seam (#162): one daemon thread per submission.

    The host manager bounds its own joins; provider-side jobs are additionally
    deadline-bounded by the shared :class:`transport.DeadlineExecutor`, and
    ``queue_prefetch`` dedupes per (session, fingerprint) key, so at most one
    background job exists per key.  Daemon threads can never block host exit.
    """

    def submit(self, fn: Callable[[], Any]) -> object:
        worker = threading.Thread(target=fn, daemon=True,
                                  name="zmem-prefetch")
        worker.start()
        return worker


# ---------------------------------------------------------------------------
# Issue #163 provider callbacks: bounded operation capture, envelope recall,
# and the verify continue-nudge.  The provider cannot import store-side
# modules (process boundary — the store subprocess is the only bridge), so
# the token derivation and query composition below are PURE LOCAL COPIES of
# the bounded rules in ``skills/memory/scripts/storelib/ops_tokens.py``
# (``derive_ops_tokens`` / ``compose_inject_query``).  Keep the two in sync:
# the store-side module remains the only implementation of sidecar
# derivation; these copies only decide what the provider schedules and
# composes in memory.
# ---------------------------------------------------------------------------

_PROVIDER_OPS_MAX_TOKENS = 12
_PROVIDER_OPS_MAX_TAIL_CHARS = 240
_PROVIDER_OPS_RESERVED_TAIL_CHARS = 150
_PROVIDER_QUERY_MAX_CHARS = 500
_PROVIDER_OPS_MAX_CHARS = 512          # bounded operation string
_PROVIDER_TOOL_NAME_MAX_CHARS = 32     # ring-side tool cap
_PROVIDER_SESSION_TOKENS_MAX = 12      # in-memory per-session token entries
_PROVIDER_SESSION_ID_MAX_CHARS = 128   # bound untrusted host ids (PRR-018)
_PROVIDER_CALLBACK_STATE_MAX = 64      # per-session entries (PRR-021)

# A token must be entirely allowlisted characters to be emitted.
_PROVIDER_TOKEN_RE = re.compile(r"^[A-Za-z0-9._/+-]+$")

# Secret-SHAPED tokens are dropped before the file-shaped gate (review
# PRR-91-002): a literal credential pasted into a command must never reach
# the ring sidecar or a recall query.
_PROVIDER_SECRET_SHAPE_RE = re.compile(
    r"^(?:gh[pousr]_|github_pat_|sk-ant|sk-proj|sk-|xox[baprs]-|AKIA|"
    r"glpat-|shpat_|dop_v1_|npm_|pypi-)",
    re.IGNORECASE,
)

_PROVIDER_RUNNER_HEADS = frozenset({
    "git", "gh", "svn",
    "npm", "pnpm", "yarn", "bun", "deno",
    "pip", "pip3", "uv", "poetry", "pipx",
    "cargo", "go", "mvn", "gradle", "make", "cmake",
    "docker", "kubectl", "helm", "terraform",
    "python", "python3", "pytest", "py.test", "tox", "nox",
    "py",  # Windows launcher; canonicalized to "python" at normalization
    "node", "npx", "tsc", "eslint", "biome", "prettier", "ruff", "mypy",
    "robocopy", "rsync", "curl",
})

_PROVIDER_HAZARDOUS_SUBS = frozenset({
    "push", "pull", "fetch", "reset", "stash", "rebase", "merge", "revert",
    "checkout", "restore", "clean", "cherry-pick", "filter-branch",
    "submodule", "worktree", "amend", "force-push", "apply", "pop",
})


def _provider_clean_token(tok: str) -> str:
    """Lowercase, strip surrounding punctuation noise, and allowlist-check
    one candidate token (local copy of the store-side rule)."""
    tok = tok.strip().strip("\"'`;,(){}[]<>|&$").lower()
    if not tok:
        return ""
    # Keep file-shaped context useful without persisting absolute or nested
    # paths from host commands.
    if ("/" in tok or "\\" in tok) and not tok.startswith(("origin/", "refs/")):
        tok = tok.replace("\\", "/").rsplit("/", 1)[-1]
        if not tok:
            return ""
    if not _PROVIDER_TOKEN_RE.match(tok):
        return ""
    return tok


def _derive_provider_ops_tokens(*events: str) -> list:
    """Bounded, deduped, lowercased operation tokens from tool-event strings
    (pure provider-local copy of the store-side bounded rules).

    Order: most recent event's tokens first (callers pass newest-last; the
    walk is reversed so fresh operations win the cap).  Complete tokens only,
    capped at 12 tokens and a 240-character tail.
    """
    out: list = []
    seen = set()

    def _push(tok: str) -> None:
        if len(out) >= _PROVIDER_OPS_MAX_TOKENS:
            return
        if tok and tok not in seen:
            seen.add(tok)
            out.append(tok)

    for event in reversed(list(events)):  # newest first
        if not event:
            continue
        if len(out) >= _PROVIDER_OPS_MAX_TOKENS:
            break
        words = event.split()
        if not words:
            continue
        head = words[0].strip().strip("\"'`").lower()
        # Windows-shaped heads (#314 AC2; synced from ops_tokens
        # derive_ops_tokens per the keep-in-sync note above): normalize BOTH
        # path separators and a trailing .exe/.bat/.cmd extension before the
        # membership test, then canonicalize the Windows Python launcher
        # `py` (and its extension forms) to `python` (PRR-004).
        head = head.rsplit("\\", 1)[-1]
        head = head.rsplit("/", 1)[-1] or head  # /usr/bin/git -> git
        for _ext in (".exe", ".bat", ".cmd"):
            if head.endswith(_ext):
                head = head[: -len(_ext)]
                break
        if head == "py":
            head = "python"
        if head in _PROVIDER_RUNNER_HEADS:
            _push(head)
            for i, w in enumerate(words[1:5]):
                raw_structural = any(c in w for c in "./_-\\")
                t = _provider_clean_token(w)
                if not t or t.startswith("-"):
                    continue
                if _PROVIDER_SECRET_SHAPE_RE.match(t):
                    continue
                if i == 0 or t in _PROVIDER_HAZARDOUS_SUBS or any(
                        c in t for c in "./_-") or raw_structural:
                    _push(t)
        else:
            # Non-runner event: keep the basename, only when file-shaped.
            last = words[-1] if words else ""
            base = last.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
            t = _provider_clean_token(base)
            # PRR-022: a dash-prefixed token becomes an argv OPTION when the
            # transport splices it after --ops-token (argparse exit 2 ->
            # silent session recall blackout).  Drop it at derivation.
            if t and not t.startswith("-") \
                    and not _PROVIDER_SECRET_SHAPE_RE.match(t):
                if "." in t or "-" in t or "_" in t:
                    _push(t)

    tail: list = []
    used = 0
    for tok in out:
        if len(tok) > _PROVIDER_OPS_RESERVED_TAIL_CHARS:
            continue
        if used + len(tok) + 1 > _PROVIDER_OPS_MAX_TAIL_CHARS:
            break
        tail.append(tok)
        used += len(tok) + 1
    return tail


def _compose_provider_query(prompt: str, ops_tokens: list) -> str:
    """Compose the recall query: prose + the reserved ops-token tail inside
    the 500-character cap (pure provider-local copy of the store-side
    composition contract).

    BYTE-EXACT IDENTITY: with no tokens the result is exactly
    ``prompt.strip()[:500]``; with tokens the tail keeps at most 150
    characters of joined complete tokens after one separator space, and the
    prose share shrinks so the whole stays within 500.
    """
    base = (prompt or "").strip()[:_PROVIDER_QUERY_MAX_CHARS]
    tail = " ".join(t for t in ops_tokens if t)
    if not tail:
        return base
    if len(tail) > _PROVIDER_OPS_RESERVED_TAIL_CHARS:
        # Cut at the last complete token; a single token longer than the
        # slice is dropped whole rather than severed (never happens with
        # _derive_provider_ops_tokens output, kept as a hard guarantee).
        tail = tail[:_PROVIDER_OPS_RESERVED_TAIL_CHARS].rsplit(" ", 1)[0]
        if not tail:
            return base
    prose_budget = max(0, _PROVIDER_QUERY_MAX_CHARS
                       - _PROVIDER_OPS_RESERVED_TAIL_CHARS - 1)
    prose = base[:prose_budget].rstrip()
    return (prose + " " + tail).strip()[:_PROVIDER_QUERY_MAX_CHARS]


def _provider_convention_nudge(session: str) -> str:
    """Periodic capture reminder (wording copied byte-for-byte from the
    compatibility hook's historical convention nudge; do not import that
    hook — the provider is a separate process boundary)."""
    return (
        "ZMem convention capture: you just completed several tool calls. If you "
        "discovered a reusable convention, pattern, or workaround during this "
        "session — something that would help a future session facing a similar "
        "task — capture it now by calling the zmem_add tool:\n"
        '  zmem_add with type="convention", content="<the lesson>", '
        'signal="<test|reviewer|user|none>", source_ref="session:%s"\n'
        "If nothing generalizable applies, do nothing." % (session,)
    )


def _provider_failure_nudge(session: str) -> str:
    """Pending-failure reminder (wording copied byte-for-byte from the
    store-side canonical ``_hermes_failure_nudge`` — ASCII hyphens, bytes
    are contract)."""
    return (
        "ZMem auto-capture: a tool failed earlier this session "
        "(source_ref=session:%s). If a generalizable lesson can be "
        "derived from that failure - a gotcha, a misconfiguration, a wrong "
        "assumption - capture it now by calling the zmem_add tool:\n"
        '  zmem_add with type="lesson", content="<the lesson, with the error '
        'context>", signal="none", source_ref="session:%s"\n'
        "If the failure was transient or not generalizable, do nothing."
        % (session, session)
    )


def _provider_verify_nudge(session: str) -> str:
    """Reflect-before-stop nudge (wording copied byte-for-byte from the
    compatibility verify hook's canonical text)."""
    return (
        "ZMem reflect-before-stop: you're about to finish a coding turn. "
        "Before you do, consider whether you discovered anything worth "
        "capturing for future sessions — a gotcha, a convention, a corrected "
        "assumption. If so, capture it now by calling the zmem_add tool:\n"
        '  zmem_add with type="lesson", content="<the lesson>", '
        'signal="<test|reviewer|user|none>", source_ref="session:%s"\n'
        "If nothing generalizable, finish the turn." % (session,)
    )


def _provider_interval_from_env(raw: str | None) -> int:
    """Parse ``ZMEM_CONVENTION_INTERVAL``: positive integer, default 10;
    empty, nonnumeric, and nonpositive values all resolve to 10."""
    text = (raw or "").strip()
    if not text:
        return 10
    try:
        value = int(text)
    except ValueError:
        return 10
    return value if value > 0 else 10


def _provider_query_context_enabled() -> bool:
    """Whitespace-tolerated ``ZMEM_QUERY_CONTEXT`` kill switch (the repo
    convention: only the trimmed value ``0`` disables; empty keeps it on)."""
    return (os.environ.get("ZMEM_QUERY_CONTEXT", "") or "").strip() != "0"


_PREFETCH_CACHE_MAX_ENTRIES = 64
# A hostile/oversized remote envelope must not enter the cache; honest
# store fences are budget-capped far below this.
_PREFETCH_RENDERED_MAX_CHARS = 1_000_000


class _PrefetchCache:
    """The 30-second complete-envelope cache keyed by (session, fingerprint).

    Pure in-process state under one lock: deep-copied envelopes and their
    insertion instants.  A hit is fresh only when
    ``clock() - inserted_at < ttl_s`` — at exactly ``ttl_s`` the entry is
    deleted and the miss is returned.  No store, ledger, socket, or
    subprocess I/O ever happens under (or from) this lock.
    """

    def __init__(self, *, ttl_s: float, clock: Callable[[], float]) -> None:
        self._ttl_s = float(ttl_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: Dict[tuple[str, str], Any] = {}
        self._inserted_at: Dict[tuple[str, str], float] = {}

    def get(self, key: tuple[str, str]) -> Optional[dict]:
        with self._lock:
            inserted = self._inserted_at.get(key)
            if inserted is None:
                return None
            now = self._clock()
            if now - inserted < self._ttl_s:
                envelope = self._entries.get(key)
                return copy.deepcopy(envelope) if isinstance(envelope, dict) \
                    else None
            del self._inserted_at[key]
            self._entries.pop(key, None)
            return None

    def put(self, key: tuple[str, str], envelope: dict) -> None:
        with self._lock:
            # Bound resident memory: evict the oldest entry past the cap
            # (review PRR-007 — eviction was lazy-only, so a long session
            # with N distinct queries retained N deep-copied envelopes).
            while len(self._entries) >= _PREFETCH_CACHE_MAX_ENTRIES:
                oldest = min(self._inserted_at, key=self._inserted_at.get)
                self._entries.pop(oldest, None)
                self._inserted_at.pop(oldest, None)
            self._entries[key] = copy.deepcopy(envelope)
            self._inserted_at[key] = self._clock()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._inserted_at.clear()

    def clear_session(self, session_id: str) -> None:
        with self._lock:
            stale = [key for key in self._entries if key[0] == session_id]
            for key in stale:
                self._entries.pop(key, None)
                self._inserted_at.pop(key, None)


# Issue #164: delegation evidence cap.  This mirrors the store-side
# EVIDENCE_MAX_EXCERPT_CHARS as a LOCAL constant — the provider never imports
# storelib — so a delegation payload that cannot be stored whole is skipped
# before the subprocess rather than silently truncated mid-JSON.
_DELEGATION_EVIDENCE_EXCERPT_MAX_CHARS = 400

# Issue #164 (PR-review round): delegation writes run synchronously on the
# host callback thread (the issue's mandated subprocess + envelope contract),
# so bound the concurrent in-flight store subprocesses — a parallel subagent
# fan-out must not stack unbounded blocked threads.  Over-saturated
# delegations drop immediately (fail-open), matching every admission gate in
# this module.
_DELEGATION_INFLIGHT = threading.BoundedSemaphore(2)


def _delegation_hash(value: str) -> str:
    """SHA-256 of the exact UTF-8 bytes of ``value`` (issue #164).

    The hash input is the original string — never trimmed, normalized, or
    truncated — so a task or result with trailing whitespace hashes
    differently from its stripped form.  ``surrogatepass`` keeps a string
    carrying a lone surrogate (invalid UTF-8) hashing instead of raising,
    which would silently drop the whole delegation record.
    """
    return hashlib.sha256(
        value.encode("utf-8", "surrogatepass")).hexdigest()


class ZmemMemoryProvider(MemoryProvider):
    """ZMem local-first memory — subprocess-bridges Hermes to ``store.py``."""

    # Issue #177: the pre-compress checkpoint evidence API version this
    # provider speaks (evidence_messages + require_checkpoint + the version
    # kwarg on on_pre_compress).
    pre_compress_checkpoint_api_version = 2

    def __init__(self, *, scheduler: Optional[object] = None,
                 deadline: Optional[object] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        # Issue #162 seam (#163: the two executor seams are keyword-only).
        # Both dependencies default to None so the 15+ existing no-arg
        # construction sites (and register() before initialize) keep
        # working: a None scheduler leaves queue_prefetch inert; a None
        # deadline makes _select_transport build the production
        # DeadlineExecutor.  register() passes real production instances.
        # The provider never assigns one object to both attributes.
        self._scheduler = scheduler
        self._deadline = deadline
        self._clock = clock
        self._refusals_noted: set[str] = set()
        self._deadline_s: float = (
            _transport.resolve_deadline_s() if _transport is not None
            else 6.0)
        self._prefetch_cache = _PrefetchCache(
            ttl_s=PREFETCH_CACHE_TTL_S, clock=self._clock)
        # Knowledge routing policy (PR2): rendered once per capture mode
        # per provider instance — the helper is cheap, but the system
        # prompt is assembled per session and must not respawn per turn.
        # Empty results cache too (default-off stays spawn-free after the
        # first probe; a provider built before an operator opts in picks
        # the policy up on the next provider construction).
        self._knowledge_policy_cache: Dict[bool, str] = {}
        # Key -> ownership token.  A job's finally may only remove the
        # marker it owns, so a switch-back re-registration (review
        # PRR-003) can never have its marker discarded by a stale job.
        self._pending_keys: Dict[tuple[str, str], str] = {}
        self._session_generation: Dict[str, int] = {}
        self._state_lock = threading.RLock()
        # Issue #163 per-session callback state, keyed by session id:
        # {"tool_count": int, "prompted": bool, "ops_tokens": [str],
        #  "pending_nudge": str}.  Created lazily on the first callback for
        # a session; entries are cleared only when the provider instance is
        # constructed — callback payload omission never resets an entry.
        self._callback_state: Dict[str, Dict[str, Any]] = {}
        self._callback_state_lock = threading.RLock()
        self._last_status = RecallStatus(provider_label="zmem", count=0)
        self._session_id: str = ""
        self._namespace: str = "user:global"
        self._initialized: bool = False
        self._turn_tickets: list[dict[str, Any]] = []
        self._turn_ticket_lock = threading.RLock()
        self._turn_epoch: int = 0
        self._turn_tombstones: set[str] = set()
        self._turn_correlation_blocked: bool = False
        self._omitted_turn_callbacks_blocked: bool = False
        # Issue #160: select the transport at construction, from
        # configuration only.  A provider with no usable mode stays
        # unavailable (is_available False) and fails open everywhere.
        self._mode = None
        self._mode_reason = "mode=none unavailable"
        self._transport = None
        # Issue #161: normalized config + the keys explicitly set in it.
        # A quiet default-home probe runs here so a config-only provider is
        # available before initialize; initialize is the authoritative load
        # and the only warning site.
        self._config: Optional[Dict[str, Any]] = None
        self._config_explicit: frozenset = frozenset()
        try:
            cfg, explicit, status = self._load_config_source(None)
        except Exception:
            # A deleted cwd or unreadable default home must not break
            # construction; stay env-only (initialize re-loads).
            cfg, explicit, status = None, frozenset(), "missing"
        if status in ("missing", "empty", "ok"):
            self._config = cfg
            self._config_explicit = frozenset(explicit)
            self._select_transport(
                self._config_overlay(cfg, self._config_explicit))
        else:
            # Malformed/invalid default-home config: stay env-only here;
            # initialize re-loads, warns once, and fails closed.
            self._select_transport()

    def _load_config_source(self, hermes_home):
        """Load <hermes_home>/zmem/config.json.

        Returns ``(config, explicit_keys, status)`` where status is one of
        ``missing`` (no file), ``empty`` (zero-byte), ``ok``,
        ``malformed`` (bad JSON / non-object), or ``invalid`` (schema
        violation).  Missing and empty yield schema defaults; malformed and
        invalid yield defaults plus a sentinel the caller must fail closed
        on.
        """
        try:
            path = _hermes_config_path(hermes_home)
            with open(path, "rb") as handle:
                # Bounded read: cap+1 so an oversized file is detected by
                # size, not by allocating it (review round 6).
                raw = handle.read(_MAX_CONFIG_BYTES + 1)
        except (FileNotFoundError, NotADirectoryError, OSError, ValueError,
                MemoryError):
            # ValueError covers a NUL byte in the resolved home path;
            # OSError covers a deleted process cwd (os.getcwd() inside);
            # MemoryError covers allocation failure before the cap applies.
            logger.debug(
                "zmem config: load failed (%s); using defaults", hermes_home)
            return self._normalize_config({}), frozenset(), "missing"
        if len(raw) > _MAX_CONFIG_BYTES:
            return self._normalize_config({}), frozenset(), "invalid"
        if not raw.strip():
            return self._normalize_config({}), frozenset(), "empty"
        try:
            # utf-8-sig tolerates a BOM (Windows editors write one by
            # default); json.loads on a decoded-with-BOM string raises.
            values = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return self._normalize_config({}), frozenset(), "malformed"
        if not isinstance(values, dict):
            return self._normalize_config({}), frozenset(), "malformed"
        schema = _config_schema_entries()
        schema_keys = {entry["key"] for entry in schema}
        defaults = {entry["key"]: entry["default"] for entry in schema}
        try:
            cfg = self._normalize_config(values)
        except ValueError:
            return self._normalize_config({}), frozenset(), "invalid"
        # "Explicit" for a FILE means "differs from the schema default":
        # save_config always persists all nine keys, so bare presence carries
        # no intent.  Kwarg overrides (merged by initialize) are true
        # presence and are unioned in there.
        explicit = frozenset(
            key for key in values
            if key in schema_keys and cfg[key] != defaults[key])
        return cfg, explicit, "ok"

    def _normalize_config(self, values: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize user-supplied config against the schema (issue #161).

        Starts from the ten defaults, trims every string, ignores unknown
        keys, converts deadline_s to float and injection_token_budget to
        int, and raises ValueError for every contract-invalid category.
        """
        if not isinstance(values, dict):
            raise ValueError("zmem config: expected a dict of values")
        schema = _config_schema_entries()
        defaults = {entry["key"]: entry["default"] for entry in schema}
        choices = {entry["key"]: entry["choices"] for entry in schema
                   if entry["choices"] is not None}
        cfg = dict(defaults)
        for key, raw in values.items():
            if key not in cfg:
                continue  # unknown keys are ignored, not rejected
            if key in choices:
                candidate = raw.strip() if isinstance(raw, str) else raw
                if candidate not in choices[key]:
                    raise ValueError(
                        f"zmem config: {key} must be one of "
                        f"{list(choices[key])}, got {raw!r}")
                cfg[key] = candidate
            elif key in ("url", "token_file", "fixed_namespace"):
                cfg[key] = "" if raw is None else str(raw).strip()
                if key == "url" and cfg[key]:
                    if not cfg[key].lower().startswith(("http://", "https://")):
                        raise ValueError(
                            f"zmem config: url must start with http:// or "
                            f"https://, got {raw!r}")
            elif key == "injection_token_budget":
                try:
                    budget = int(raw)
                except (TypeError, ValueError):
                    raise ValueError(
                        f"zmem config: injection_token_budget must be an "
                        f"integer, got {raw!r}")
                if budget < 0:
                    raise ValueError(
                        "zmem config: injection_token_budget must be >= 0")
                cfg[key] = budget
            elif key == "deadline_s":
                try:
                    deadline = float(raw)
                except (TypeError, ValueError):
                    raise ValueError(
                        f"zmem config: deadline_s must be a number, got "
                        f"{raw!r}")
                if not math.isfinite(deadline) or deadline <= 0:
                    raise ValueError(
                        "zmem config: deadline_s must be finite and > 0")
                cfg[key] = deadline
            elif key in ("query_context", "auto_retain"):
                if not isinstance(raw, bool):
                    raise ValueError(
                        f"zmem config: {key} must be a boolean, got {raw!r}")
                cfg[key] = raw
            else:  # pragma: no cover - schema and branches move together
                raise ValueError(f"zmem config: unhandled key {key}")
        if not cfg["fixed_namespace"]:
            raise ValueError(
                "zmem config: fixed_namespace must not be empty")
        grammar = _load_schema_meta_module()
        if grammar is not None and not grammar.is_valid_namespace(
                cfg["fixed_namespace"]):
            raise ValueError(
                f"zmem config: fixed_namespace is not a valid namespace: "
                f"{cfg['fixed_namespace']!r}")
        return cfg

    def _config_overlay(self, cfg, explicit_keys):
        """Build the effective env mapping for the #160 seam (issue #161).

        Precedence per key: os.environ wins; then explicit kwargs/file
        keys; then file values that differ from the schema default.  A
        schema-default value in a file never masks the environment (a
        save_config-written file carries all nine keys, so file presence
        alone carries no intent).  token_file maps to no seam key: token
        behavior is owned by #160.
        """
        if not isinstance(cfg, dict):
            return None
        effective = dict(os.environ)
        defaults = {entry["key"]: entry["default"]
                    for entry in _config_schema_entries()}
        for cfg_key, env_key in _CONFIG_ENV_KEYS.items():
            if str(effective.get(env_key) or "").strip():
                continue
            if cfg_key in (explicit_keys or ()):
                effective[env_key] = str(cfg[cfg_key])
            elif cfg[cfg_key] != defaults[cfg_key]:
                effective[env_key] = str(cfg[cfg_key])
        return effective

    def _select_transport(self, effective=None) -> None:
        """Resolve TransportMode once and build the matching transport."""
        if _transport is None:
            return
        env = effective if effective is not None else os.environ
        mode, reason = _transport.resolve_transport_mode(env)
        self._mode, self._mode_reason = mode, reason
        if mode is None:
            # Re-selection (issue #161) can downgrade a previously available
            # provider; a stale transport must not survive is_available()=False.
            self._transport = None
            return
        deadline_s = _transport.resolve_deadline_s(env)
        self._deadline_s = deadline_s
        if self._deadline is None:
            self._deadline = _transport.DeadlineExecutor()
        executor = self._deadline
        if mode is _transport.TransportMode.local:
            store_py = _resolve_store_py()
            if store_py is None:  # pragma: no cover - mode resolution checked
                self._mode = None
                self._mode_reason = "mode=local unavailable: local store missing"
                return
            self._transport = _transport.LocalSubprocess(
                store_py=str(store_py), executor=executor,
                deadline_s=deadline_s)
        else:
            # ZMEM_REMOTE_URL is the fleet-wide alias (the launcher, the
            # broker and the shared transport all honor it) — a box
            # configured with only ZMEM_REMOTE_URL must not silently
            # resolve to an empty-URL MCP client here.
            url = (str(env.get("ZMEM_MCP_URL", "") or "").strip()
                   or str(env.get("ZMEM_REMOTE_URL", "") or "").strip())
            self._transport = _transport.McpHttp(
                url=url, executor=executor, deadline_s=deadline_s)

    def _remote_active(self) -> bool:
        """Issue #289 (T-10): True when the provider's transport is the
        remote MCP transport — the explicit agent tools route to the hub,
        never to a local store.py subprocess (no split-brain store)."""
        return (_transport is not None
                and self._mode is _transport.TransportMode.mcp
                and self._transport is not None)

    def _writes_to_hub(self) -> bool:
        """MCP mode from the config file, an argument or the environment."""
        return self._remote_active() or _remote_env_active()

    @property
    def name(self) -> str:
        return "zmem"

    # -- core lifecycle -----------------------------------------------------

    def is_available(self) -> bool:
        """True iff a transport is configured (issue #160).

        Configuration-only: path and environment checks, never a socket and
        never a subprocess.  A remote-only box with ``ZMEM_MCP_URL`` set is
        available; a box with neither a local checkout nor a URL is not.
        """
        return self._mode is not None

    def unavailable_reason(self) -> str:
        """The exact transport-resolution reason for an unavailable provider."""
        return self._mode_reason

    def _clear_turn_tickets(self) -> None:
        with self._turn_ticket_lock:
            self._turn_tickets.clear()

    def _rotate_turn_epoch_locked(self, session_id: str, namespace: str) -> int:
        """Replace the active correlation scope as one lock-protected action."""
        # Issue #162: the session being LEFT loses its generation validity —
        # every rotation path (on_session_switch, on_session_end, initialize,
        # including a switch-back to a previously seen session) invalidates
        # that session's in-flight background jobs at their put-time re-check.
        # Lock order (never backwards): _turn_ticket_lock -> _state_lock ->
        # the _PrefetchCache internal lock.
        if self._turn_epoch > 0:
            self._omitted_turn_callbacks_blocked = True
        self._turn_epoch += 1
        old_session = self._session_id
        if old_session:
            with self._state_lock:
                self._session_generation[old_session] = (
                    self._session_generation.get(old_session, 0) + 1)
        self._session_id = session_id
        self._namespace = namespace
        self._turn_tickets.clear()
        self._turn_tombstones.clear()
        self._turn_correlation_blocked = False
        return self._turn_epoch

    def _purge_turn_tickets(self, now: float | None = None) -> None:
        cutoff = time.monotonic() if now is None else now
        self._turn_tickets[:] = [
            ticket for ticket in self._turn_tickets
            if ticket.get("expires_at", 0.0) > cutoff
        ]

    def _tombstoned_locked(self, prompt_digest: str) -> bool:
        return self._turn_correlation_blocked or prompt_digest in self._turn_tombstones

    def _tombstone_bucket_locked(self, session_id: str, prompt_digest: str) -> None:
        """Disable one prompt bucket for this epoch, fail-closed on overflow."""
        self._turn_tickets[:] = [
            ticket for ticket in self._turn_tickets
            if not (
                ticket.get("epoch") == self._turn_epoch
                and ticket.get("session_id") == session_id
                and ticket.get("prompt_digest") == prompt_digest
            )
        ]
        if prompt_digest in self._turn_tombstones or self._turn_correlation_blocked:
            return
        if len(self._turn_tombstones) >= _HERMES_TURN_TOMBSTONE_MAX:
            # Tombstones are never evicted.  Once the bounded set is full,
            # correlation is disabled for this epoch rather than risking a
            # later prompt binding to an old callback.
            self._turn_correlation_blocked = True
            self._turn_tickets.clear()
            return
        self._turn_tombstones.add(prompt_digest)

    def on_turn_start(self, turn_number: object, message: object, **kwargs: Any) -> None:
        """Arm one bounded ticket for the official Hermes turn lifecycle.

        ``turn_number`` is deliberately ignored.  It is a host identity, not
        a safe persistence key.  The ticket keeps only an opaque local key and
        a digest of the prompt until the matching ``sync_turn`` callback.
        """
        del turn_number
        explicit_session = str(kwargs.get("session_id") or "").strip()
        prompt_digest = _hermes_prompt_digest(message)
        if prompt_digest is None:
            return None
        with self._turn_ticket_lock:
            # An omitted host identity can never safely arm a ticket.  In the
            # initial epoch it remains a harmless no-op for compatibility;
            # after rotation it is rejected by the sticky lifetime block.
            if not explicit_session:
                return None
            active_session = self._session_id
            if not active_session or explicit_session != active_session:
                return None
            session_id = active_session
            if not session_id or self._tombstoned_locked(prompt_digest):
                return None
            self._purge_turn_tickets()
            matches = [
                ticket for ticket in self._turn_tickets
                if ticket.get("epoch") == self._turn_epoch
                and ticket.get("session_id") == session_id
                and ticket.get("prompt_digest") == prompt_digest
            ]
            if matches:
                self._tombstone_bucket_locked(session_id, prompt_digest)
                return None
            self._turn_tickets.append({
                "epoch": self._turn_epoch,
                "session_id": session_id,
                "namespace": self._namespace,
                "prompt_digest": prompt_digest,
                "capture_key": str(uuid.uuid4()),
                "expires_at": time.monotonic() + _HERMES_TURN_TICKET_TTL_S,
                "envelope": None,
                "invalid": False,
            })
            overflow = len(self._turn_tickets) - _HERMES_TURN_TICKET_MAX
            if overflow > 0:
                del self._turn_tickets[:overflow]
        return None

    def _remember_turn_prefetch(self, session_id: str, namespace: str,
                                epoch: int, query: str, envelope: object) -> None:
        prompt_digest = _hermes_prompt_digest(query)
        retained = _hermes_ticket_envelope(envelope)
        if not session_id or prompt_digest is None or retained is None:
            return
        with self._turn_ticket_lock:
            if (epoch != self._turn_epoch or session_id != self._session_id
                    or namespace != self._namespace
                    or self._tombstoned_locked(prompt_digest)):
                return
            self._purge_turn_tickets()
            matches = [
                ticket for ticket in self._turn_tickets
                if ticket.get("epoch") == epoch
                and ticket.get("session_id") == session_id
                and ticket.get("prompt_digest") == prompt_digest
                and not ticket.get("claimed")
            ]
            if len(matches) != 1:
                return
            ticket = matches[0]
            existing = ticket.get("envelope")
            if existing is None and not ticket.get("invalid"):
                ticket["envelope"] = retained
            elif existing != retained:
                # A second, divergent envelope cannot be safely bound to the
                # one-capture schema.  Tombstone the whole bucket.
                self._tombstone_bucket_locked(session_id, prompt_digest)

    def _claim_turn_ticket(self, session_id: str, user_content: object) -> dict[str, Any] | None:
        prompt_digest = _hermes_prompt_digest(user_content)
        explicit_session = str(session_id or "").strip()
        # Omitted sync callbacks may only create a standalone partial; they
        # can never claim a provider ticket or attach a delivery snapshot.
        if not explicit_session or prompt_digest is None:
            return None
        with self._turn_ticket_lock:
            active_session = self._session_id
            if not active_session or explicit_session != active_session:
                return None
            if self._tombstoned_locked(prompt_digest):
                return None
            self._purge_turn_tickets()
            matches = [
                ticket for ticket in self._turn_tickets
                if ticket.get("epoch") == self._turn_epoch
                and ticket.get("session_id") == active_session
                and ticket.get("prompt_digest") == prompt_digest
                and not ticket.get("claimed")
            ]
            if len(matches) != 1:
                return None
            ticket = matches[0]
            ticket["claimed"] = True
            return ticket

    def _standalone_turn_identity(self, session_id: str) -> tuple[str, str, int] | None:
        """Return only the current identity for an uncorrelated partial.

        A standalone callback carries no delivery association.  An explicit
        stale session is rejected; an omitted session may use the currently
        active session only in the provider's first epoch.  Once rotation has
        occurred, the lifetime block rejects omitted callbacks because their
        provenance is unknowable.  With no active session there is no safe
        destination.
        """
        explicit_session = str(session_id or "").strip()
        with self._turn_ticket_lock:
            active_session = self._session_id
            if not active_session:
                return None
            if explicit_session and explicit_session != active_session:
                return None
            if not explicit_session and self._omitted_turn_callbacks_blocked:
                return None
            return active_session, self._namespace, self._turn_epoch

    def _release_claimed_turn_ticket(self, ticket: dict[str, Any]) -> None:
        with self._turn_ticket_lock:
            self._turn_tickets[:] = [
                candidate for candidate in self._turn_tickets
                if candidate is not ticket
            ]

    def initialize(self, session_id: str, **kwargs) -> None:
        resolved_session = str(session_id or "").strip()

        # Issue #161: load <hermes_home>/zmem/config.json (hermes_home
        # kwarg, then ZMEM_HOME, then cwd), merge explicit config-keyword
        # overrides over the file values, and re-select the transport
        # through the #160 resolvers with the config overlay.  A malformed
        # or schema-invalid file fails closed: exactly one warning,
        # in-memory defaults retained, no transport re-selection, no store
        # init, and the provider stays uninitialized.
        cfg, explicit, status = self._load_config_source(
            kwargs.get("hermes_home"))
        if status in ("malformed", "invalid"):
            logger.warning(
                "zmem: ignoring %s config at %s; using defaults",
                status, _hermes_config_path(kwargs.get("hermes_home")))
            # Fail closed for every initialize, warm or fresh: drop back to
            # schema defaults, clear explicit keys, and mark the provider
            # uninitialized (the running session binding is left untouched).
            with self._turn_ticket_lock:
                self._config = self._normalize_config({})
                self._config_explicit = frozenset()
                self._initialized = False
            return
        schema_keys = {entry["key"] for entry in _config_schema_entries()}
        overrides = {key: kwargs[key] for key in schema_keys
                     if key in kwargs}
        if overrides:
            merged = dict(cfg)
            merged.update(overrides)
            cfg = self._normalize_config(merged)
            explicit = frozenset(explicit | set(overrides))
        # Publish config + transport + namespace as one lock-protected
        # transition so a concurrent prefetch cannot pair the new namespace
        # with the old transport (review round 5, PRR-012).
        with self._turn_ticket_lock:
            self._config = cfg
            self._config_explicit = frozenset(explicit)
            self._select_transport(self._config_overlay(cfg, explicit))
            resolved_namespace = self._resolve_namespace(**kwargs)
            self._rotate_turn_epoch_locked(resolved_session, resolved_namespace)
            self._initialized = True

        # First-run safety: ensure the store exists — LOCAL mode only (issue
        # #160).  MCP mode opens no socket and creates no store.  store.py
        # init is idempotent (CREATE TABLE IF NOT EXISTS) and only runs when
        # store.sqlite is absent so we don't spawn on every agent startup.
        if self._mode is not None and _transport is not None \
                and self._mode is _transport.TransportMode.local:
            store_sqlite = _resolve_store_data_dir() / "store.sqlite"
            if not store_sqlite.exists():
                r = _run_store(["init"])
                if not r["ok"]:
                    logger.warning("zmem: store.py init failed: %s", r["stderr"])

    def _resolve_namespace(self, **kwargs) -> str:
        """Namespace precedence (issue #161): ZMEM_NAMESPACE env → config
        namespace_policy="fixed" → the agent-workspace project key derived
        by ``host.resolve_namespace`` (the same producer the launcher uses,
        so keys agree byte for byte) → ``user:global``.

        The prior ``user:<user_id>`` branch is retired by the issue's
        precedence list; gateway sessions re-scope through the workspace
        derivation and this is documented in the release notes.

        Degradation note: the by-path host load cannot reach
        ``storelib.namespace_cache`` (no sys.path entry for the scripts
        dir), so on a git failure the provider falls back to
        ``user:global`` while the launcher may serve a cached ``project:*``
        key — captured memories can land where recall will not look until
        the next successful derivation.
        """
        env_ns = os.environ.get("ZMEM_NAMESPACE", "").strip()
        if env_ns:
            return env_ns
        cfg = self._config if isinstance(self._config, dict) else {}
        if cfg.get("namespace_policy") == "fixed":
            fixed = str(cfg.get("fixed_namespace") or "").strip()
            if fixed:
                return fixed
        if "agent_workspace" in kwargs:
            # Read a provided workspace BEFORE touching Path.cwd(): a dead
            # process cwd must not discard an explicitly passed workspace.
            workspace = kwargs.get("agent_workspace")
        else:
            try:
                workspace = Path.cwd()
            except Exception:
                workspace = None
        if workspace:
            host = _load_host_module()
            if host is not None:
                try:
                    return host.resolve_namespace(workspace)
                except Exception:
                    pass
        return "user:global"

    def auto_retain_enabled(self) -> bool:
        """The provider-home retention signal (issue #161, consumed by #177).

        Consulted by ``sync_turn`` BEFORE it spawns a ``store.py`` child, so an
        operator who never opted in does not pay a subprocess per turn. The
        store-side gate (``<store_dir>/config.json``) remains authoritative
        and still decides inside the child; this is an additional, cheaper
        pre-check on the provider's own config home.

        Strict boolean on purpose: bare ``bool()`` meant a config intended to
        disable retention — ``{"auto_retain": "false"}`` — silently enabled
        it. Anything that is not ``True`` leaves the gate closed.
        """
        cfg = self._config if isinstance(self._config, dict) else {}
        return cfg.get("auto_retain", False) is True

    # -- recall -------------------------------------------------------------

    def _knowledge_policy_block(self) -> str:
        """The knowledge routing policy for this provider's store config.

        PR2 conditional append (docs/KNOWLEDGE-ROUTING.md): the policy text
        is rendered by the standalone helper, which owns config resolution
        (``resolve_config_path`` — the common authority; this provider
        passes no path and resolves nothing itself). Cached per capture
        mode for the provider's lifetime — the system prompt is assembled
        per session and must not respawn per turn.

        Gates: ``ZMEM_INJECT=0`` silences the policy together with all
        passive context (the caller enforces it first; re-checked here so
        a direct call cannot bypass it). ``ZMEM_CAPTURE=0`` does NOT
        silence it — the helper still teaches reading knowledge, rendered
        WITHOUT any capture invitation via ``--no-capture``. With the
        companion disabled (the default) the helper renders empty and this
        returns "", leaving the system prompt byte-identical.
        """
        if _inject_disabled():
            return ""
        allow_capture = not _capture_disabled()
        cached = self._knowledge_policy_cache.get(allow_capture)
        if cached is not None:
            return cached
        text = _knowledge_policy_text(allow_capture=allow_capture)
        self._knowledge_policy_cache[allow_capture] = text
        if text:
            logger.info(
                "zmem system prompt: knowledge routing policy appended "
                "(allow_capture=%s)", allow_capture)
        return text

    def system_prompt_block(self) -> str:
        """Inject Tier-0 ``core.md`` plus the optional knowledge policy.

        PR2 appends the knowledge routing policy AFTER the Tier-0 text
        (client-side, conditional, empty-by-default — see
        ``_knowledge_policy_block``). When the companion is disabled the
        appended section is empty and the returned block is byte-identical
        to the pre-knowledge output. Compatibility mode (Hindsight kept as
        ``memory.provider``, zmem running beside it via the shell-hook
        path) never calls this method, so no new per-turn policy path
        exists there — the explicit portable knowledge/closeout skills are
        the documented fallback, and they are NOT equivalent to this
        native per-session append (docs/KNOWLEDGE-ROUTING.md).
        """
        # Issue #110 (P0-5): the kill switch silences ALL passive context on
        # every surface — the bash SessionStart hook likewise suppresses its
        # Tier 0 under ZMEM_INJECT=0 — so the Hermes system-prompt Tier 0
        # goes quiet too (documented in README "Operations notes").
        if _inject_disabled():
            logger.info(
                "zmem system prompt tier0: status=silent "
                "reason=disabled (ZMEM_INJECT=0)")
            return ""
        text = ""
        try:
            core = _resolve_core_md()
            if core.is_file():
                text = core.read_text(
                    encoding="utf-8", errors="replace").strip()
        except Exception as exc:  # pragma: no cover — defensive
            logger.debug("zmem: core.md read failed: %s", exc)
        policy = self._knowledge_policy_block()
        if text and policy:
            return text + "\n\n" + policy
        return text or policy

    def prefetch(self, query: str, *, session_id: str = "",
                 prompt_timestamp: Optional[str] = None) -> str:
        """Passive recall before each turn: 30 s cache, then the transport.

        Issue #162 layering on top of the #160 boundary: the (session,
        fingerprint) key covers the normalized query, namespace, moment and
        lane — plus the validated prompt timestamp when one is supplied
        (issue #389, AC8: a differently-timed prefetch can never reuse a
        wrong-window cache entry); a fresh ``_PrefetchCache`` hit returns
        the cached envelope's ``rendered`` with zero transport calls; a
        miss runs the live transport call through ``self._deadline.run``
        (never joining a pending background job).  The transport boundary
        returns the complete parsed #158/#159 envelope and the store
        subprocess owns selection, budget, the delivery ledger, and the
        user_prompt query rewrite; the provider performs no local selection
        and no rewrite of its own.  Transport failures are recognized
        (coerced empty envelope: empty ``arms`` and zero budget) and never
        cached.
        """
        # Issue #110 (P0-5): passive-injection kill switch — no store
        # subprocess, empty delivery, one log line carrying the marker.
        if _inject_disabled():
            logger.info(
                "zmem prefetch: status=silent reason=disabled (ZMEM_INJECT=0)")
            self._set_status_count(0)
            return ""
        transport = self._transport
        if transport is None:
            logger.debug(
                "zmem prefetch: no transport (reason=%s)", self._mode_reason)
            return ""
        raw_query = query if isinstance(query, str) else ""
        q = raw_query.strip()[:_MAX_PROMPT_CHARS]
        # Issue #389 (AC8): the prompt's own clock, validated once at this
        # entry — every downstream seam (cache key, live transport call,
        # background job closure) carries the SAME validated value.
        prompt_ts = _valid_prompt_timestamp(prompt_timestamp)
        if isinstance(prompt_timestamp, str) and not prompt_ts:
            logger.debug("prefetch: dropping invalid prompt_timestamp")
        prompt_digest = _hermes_prompt_digest(q)
        explicit_session = str(session_id or "").strip()
        with self._turn_ticket_lock:
            # Re-read the transport under the same lock that published it
            # (issue #161, PRR-012): reading transport and namespace in one
            # critical section prevents a concurrent initialize from pairing
            # the new namespace with the old transport.
            transport = self._transport
            if transport is None:
                logger.debug(
                    "zmem prefetch: no transport (reason=%s)",
                    self._mode_reason)
                return ""
            active_session = self._session_id
            if explicit_session and active_session and explicit_session != active_session:
                return ""
            # An explicit provider request may arrive before Hermes' session
            # lifecycle initializes.  It is transport-only: do not allocate a
            # ticket, mutate the epoch, mark an omitted callback, or attach a
            # capture envelope until an active session exists.
            if not active_session and not explicit_session:
                return ""
            sid = explicit_session or active_session
            namespace = self._namespace
            epoch = self._turn_epoch
            with self._state_lock:
                generation = self._session_generation.get(sid, 0)
            omitted_blocked = (
                not explicit_session and self._omitted_turn_callbacks_blocked
            )
            if prompt_digest is not None and self._tombstoned_locked(prompt_digest):
                return ""
            if omitted_blocked:
                return ""
        key, normalized = self._prefetch_request(q, sid, namespace,
                                                 prompt_timestamp=prompt_ts)
        if not key[1]:
            # Empty or trivial query: no store call, status count 0 (#162).
            self._set_status_count(0)
            return ""
        cached = self._prefetch_cache.get(key)
        if cached is not None:
            self._set_status_count(
                cached.get("count", 0)
                if isinstance(cached.get("count"), int)
                and not isinstance(cached.get("count"), bool) else 0)
            if explicit_session and active_session:
                self._remember_turn_prefetch(sid, namespace, epoch, q, cached)
            return cached["rendered"]

        envelope = self._deadline.run(
            lambda: self._run_live_prefetch(normalized, sid, namespace,
                                            transport,
                                            prompt_timestamp=prompt_ts),
            self._deadline_s)
        if not isinstance(envelope, dict):
            logger.debug(
                "zmem prefetch: status=silent reason=malformed-envelope")
            self._set_status_count(0)
            return ""
        if envelope.get("reason") == "postgres-reservation-required":
            message = _POSTGRES_PROVIDER_UNAVAILABLE
            logger.error(message)
            self._set_status_count(0)
            return message
        if self._is_transport_failure(envelope):
            logger.debug(
                "zmem prefetch: status=silent reason=transport-failure")
            self._set_status_count(0)
            return ""
        if not self._envelope_is_valid(envelope):
            logger.debug(
                "zmem prefetch: status=silent reason=invalid-envelope "
                "(keys=%s)", sorted(envelope) if isinstance(envelope, dict)
                else None)
            self._set_status_count(0)
            return ""
        if envelope.get("reason") == "already-delivered":
            # Review PRR-001: never cache an already-delivered envelope.  In
            # the queue-vs-live race the ledger gives the rows to exactly one
            # caller; overwriting the winner's full envelope with the loser's
            # empty one would suppress replay of content the user may never
            # have seen.  Next turn re-queries the store, which still
            # enforces the ledger.
            self._set_status_count(0)
            if explicit_session and active_session:
                self._remember_turn_prefetch(sid, namespace, epoch, q,
                                             envelope)
            return envelope["rendered"]
        self._set_status_count(envelope["count"])
        # The official Hermes lifecycle gives us no safe capture key at
        # prefetch time.  Retain a bounded, redacted envelope in the matching
        # provider-owned turn ticket; sync_turn starts the capture first and
        # enqueues its one snapshot after the store returns a capture id.
        # An omitted prefetch has no callback identity.  It may provide
        # ordinary passive context in the initial epoch, but it must never
        # attach an envelope to an explicit ticket.
        with self._state_lock:
            # Cache only while this request's session era is still current —
            # a put landing after a switch's clear_session must not survive.
            # (The already-delivered envelope never reaches this put: it
            # returns at the reason gate above — the single live guard.)
            if self._session_generation.get(sid, 0) == generation:
                self._prefetch_cache.put(key, envelope)
        if explicit_session and active_session:
            self._remember_turn_prefetch(sid, namespace, epoch, q, envelope)
        return envelope["rendered"]

    def _prefetch_request(self, query: str, session_id: str,
                          namespace: str,
                          prompt_timestamp: Optional[str] = None,
                          ) -> tuple[tuple[str, str], str]:
        """Build the #162 cache key and the normalized transport query.

        ``namespace`` is a REQUIRED parameter fed solely from the caller's
        lock-captured value (never ``self._namespace`` re-read here) so the
        fingerprint and the transport call always name the same namespace.
        ``prompt_timestamp`` (issue #389, AC8) joins the hashed payload ONLY
        when present, so the no-timestamp key bytes stay byte-identical and
        a differently-timed prefetch can never reuse a wrong-window entry.
        """
        normalized = " ".join(str(query or "").split())[:_MAX_QUERY_CHARS]
        if not normalized or _is_trivial_query(normalized):
            return (("", ""), "")
        sid = str(session_id or "").strip() or self._session_id
        payload = (b"zmem-prefetch-v1\0" + normalized.encode("utf-8")
                   + b"\0" + str(namespace).encode("utf-8")
                   + b"\0user_prompt\0hermes-provider")
        if prompt_timestamp:
            payload += b"\0" + str(prompt_timestamp).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        return ((sid, digest), normalized)

    def _run_live_prefetch(self, query: str, session_id: str,
                           namespace: str,
                           transport: Any,
                           prompt_timestamp: Optional[str] = None,
                           ) -> Optional[Dict[str, Any]]:
        """One live transport recall with the lock-captured pairing (#162).

        Takes the captured namespace AND the pinned transport instance — no
        ``self._namespace`` / ``self._transport`` re-read inside the body.
        """
        if transport is None:
            return None
        prefetch_kwargs: Dict[str, Any] = dict(
            namespace=namespace,
            session_id=session_id,
            moment="user_prompt",
            ops_tokens=[],
            lane="hermes-provider",
        )
        # Issue #389 (AC8): thread the prompt clock ONLY when present, and
        # through the mixed-version guard — a transport predating the
        # parameter keeps the exact historical call shape on the
        # no-timestamp path and is retried without the kwarg on TypeError.
        envelope = _transport_call_with_prompt_ts(
            transport.prefetch, query, prefetch_kwargs, prompt_timestamp)
        if isinstance(envelope, dict) and "context" in envelope:
            # The #159 MCP server adds an additive `context` alias that
            # duplicates `rendered` (mcp_server.py).  Strip it before the
            # closed-key check — a server-additive alias is not a store key,
            # and rejecting it would blackout every MCP-mode response.
            envelope = {k: v for k, v in envelope.items() if k != "context"}
        return envelope

    def _is_transport_failure(self, envelope: Dict[str, Any]) -> bool:
        """Recognize the #160 coerced failure envelope so failures never
        cache: every transport failure class returns ``arms == {}`` with
        ``tokens_budget == 0``, while a genuine store envelope (including a
        real empty pool) always carries a positive budget.  Caching a
        transient failure would suppress recall for a full TTL."""
        return envelope.get("arms") == {} \
            and envelope.get("tokens_budget", 0) == 0

    def _envelope_is_valid(self, envelope: object) -> bool:
        """Validate one candidate envelope against the consumed #158 key
        policy (all required keys, nothing outside required ∪ optional) and
        the issue's value shapes; on a constants-load failure degrade to the
        #160 transport-equivalent required-keys-present check."""
        if not isinstance(envelope, dict):
            return False
        keys = _load_envelope_key_constants()
        if keys is not None:
            required, optional = keys
            if not required.issubset(envelope.keys()):
                logger.debug(
                    "zmem prefetch: envelope missing required keys %s",
                    sorted(required - set(envelope.keys())))
                return False
            unknown = set(envelope.keys()) - (required | optional)
            if unknown:
                # Review PRR-005: a store newer than this plugin emits a key
                # this build does not know; make the resulting recall blackout
                # diagnosable instead of byte-identical to a zero-hit.
                logger.debug(
                    "zmem prefetch: envelope carries unknown keys %s "
                    "(store newer than plugin?)", sorted(unknown))
                return False
        else:
            for name in _ENVELOPE_REQUIRED_FALLBACK:
                if name not in envelope:
                    return False
        numeric = ("count", "omitted", "tokens_used", "tokens_budget",
                   "budget_dropped", "budget_admission", "budget_truncated",
                   "budget_dropped_protected")
        for field in numeric:
            value = envelope.get(field)
            if not isinstance(value, int) or isinstance(value, bool) \
                    or value < 0:
                return False
        rendered = envelope.get("rendered")
        if not isinstance(rendered, str):
            return False
        if len(rendered) > _PREFETCH_RENDERED_MAX_CHARS:
            logger.debug(
                "zmem prefetch: envelope rendered exceeds %d chars; "
                "refusing", _PREFETCH_RENDERED_MAX_CHARS)
            return False
        for field in ("results", "excluded", "candidate_ids"):
            if not isinstance(envelope.get(field), list):
                return False
        for item in envelope["excluded"]:
            if not isinstance(item, str):
                return False
        return True

    def _set_status_count(self, count: int) -> None:
        with self._state_lock:
            self._last_status = RecallStatus(provider_label="zmem",
                                             count=count)

    def recall_status(self) -> RecallStatus:
        """The last recall status observed by this provider (#162)."""
        return self._last_status

    def queue_prefetch(self, query: str, *, session_id: str = "",
                       prompt_timestamp: Optional[str] = None) -> None:
        """Queue one deduplicated background warm per (session, key) (#162).

        Returns without submitting when the kill switch is on, the seam is
        absent (no-arg construction), the query is empty/trivial, a fresh
        cache entry exists, the key is already pending, or no transport is
        configured.  The pending key check-and-insert is one atomic
        ``_state_lock`` section; a submit failure removes the key and never
        raises into Hermes.  ``prompt_timestamp`` (issue #389, AC8) rides
        the cache key AND the submit-time closure, so the queued job
        resolves the window its submitter asked for, not the job's wall
        clock.
        """
        scheduler = self._scheduler
        if scheduler is None or _inject_disabled():
            return None
        raw_query = query if isinstance(query, str) else ""
        q = raw_query.strip()[:_MAX_PROMPT_CHARS]
        # Issue #389 (AC8): validated once here; the same value feeds the
        # key and the background closure (a divergent job-time clock can
        # never win).
        prompt_ts = _valid_prompt_timestamp(prompt_timestamp)
        if isinstance(prompt_timestamp, str) and not prompt_ts:
            logger.debug("queue_prefetch: dropping invalid prompt_timestamp")
        explicit_session = str(session_id or "").strip()
        with self._turn_ticket_lock:
            transport = self._transport
            if transport is None:
                return None
            active_session = self._session_id
            sid = explicit_session or active_session
            if not sid:
                return None
            namespace = self._namespace
        key, normalized = self._prefetch_request(q, sid, namespace,
                                                 prompt_timestamp=prompt_ts)
        if not key[1]:
            return None
        if self._prefetch_cache.get(key) is not None:
            return None
        with self._state_lock:
            if key in self._pending_keys:
                return None
            token = uuid.uuid4().hex
            self._pending_keys[key] = token
            generation = self._session_generation.get(sid, 0)
        try:
            scheduler.submit(
                lambda: self._run_prefetch_job(key, normalized, sid,
                                               namespace, transport,
                                               generation, token,
                                               prompt_timestamp=prompt_ts))
        except Exception:
            with self._state_lock:
                if self._pending_keys.get(key) == token:
                    del self._pending_keys[key]
        return None

    def _run_prefetch_job(self, key: tuple[str, str], query: str,
                          session_id: str, namespace: str, transport: Any,
                          generation: int, token: str,
                          prompt_timestamp: Optional[str] = None) -> None:
        """Background warm body: bounded fetch, era-gated store, no raises.

        The fetch uses the submit-time pinned transport and namespace (no
        run-time re-read — a cross-era fetch would carry store-side ledger
        side effects under the wrong namespace even with a gated put).  The
        pending-check and ``cache.put`` are one ``_state_lock`` critical
        section; the job never touches ``_last_status`` and never writes the
        ledger.  ``prompt_timestamp`` (issue #389, AC8) is the submit-time
        captured clock — the job resolves the submitter's window.
        """
        try:
            if transport is None:
                return
            with self._state_lock:
                # Pre-fetch era re-check (review PRR-002): shrinks the window
                # in which a job records store delivery for a session that a
                # concurrent switch has already invalidated.  A switch landing
                # mid-fetch can still slip through — the store-owned fence is
                # future work — but the common switch-before-fetch case is
                # now refused before the child spawns.
                if self._pending_keys.get(key) != token:
                    return
                if self._session_generation.get(session_id, 0) != generation:
                    return
            envelope = self._deadline.run(
                lambda: self._run_live_prefetch(query, session_id, namespace,
                                                transport,
                                                prompt_timestamp=(
                                                    prompt_timestamp)),
                self._deadline_s)
            if not isinstance(envelope, dict) \
                    or self._is_transport_failure(envelope) \
                    or not self._envelope_is_valid(envelope):
                return
            if envelope.get("reason") == "already-delivered":
                # PRR-001 (review round 5, Critical): the sync call can win
                # the ledger race and cache the FULL envelope while this job
                # was still in flight; overwriting the winner with this
                # job's already-delivered loser would suppress replay of
                # content the user may never have seen.
                return
            with self._state_lock:
                if self._pending_keys.get(key) != token:
                    return
                if self._session_generation.get(session_id, 0) != generation:
                    return
                self._prefetch_cache.put(key, envelope)
        except Exception as exc:
            logger.debug("zmem prefetch warm failed for %s/%s: %s",
                         session_id, key[1][:12], exc)
            return
        finally:
            with self._state_lock:
                if self._pending_keys.get(key) == token:
                    del self._pending_keys[key]

    # -- provider observation hooks (issue #163) ---------------------------

    def _callback_entry(self, session_id: str) -> Dict[str, Any]:
        """Create-or-return one per-session callback-state entry.  Caller
        holds ``_callback_state_lock``.  Bounded (PRR-021): past 64 sessions
        the oldest entry is evicted — nudge/prompted state is best-effort
        telemetry-adjacent bookkeeping, never worth unbounded growth."""
        entry = self._callback_state.get(session_id)
        if entry is None:
            if len(self._callback_state) >= _PROVIDER_CALLBACK_STATE_MAX:
                oldest = next(iter(self._callback_state))
                del self._callback_state[oldest]
            entry = {"tool_count": 0, "prompted": False, "ops_tokens": [],
                     "pending_nudge": ""}
            self._callback_state[session_id] = entry
        return entry

    def _set_pending_nudge_for_test(self, session_id: str, text: str) -> None:
        """TEST-ONLY seam: arm a pending nudge without a real tool call.
        Never called by production callbacks; trims and caps at 500 code
        points, mirroring the production payload bounds."""
        clean = (text or "").strip()
        if not clean:
            return
        with self._callback_state_lock:
            entry = self._callback_entry(session_id.strip())
            entry["pending_nudge"] = clean[:_PROVIDER_QUERY_MAX_CHARS]

    def _schedule_ops_append(self, namespace: str, session_id: str,
                             tool: str, operation: str) -> None:
        """One bounded store-side append through the scheduler + deadline
        seams.  Every failure class (payload, scheduler, serialization,
        filesystem, deadline, subprocess, executor) is swallowed — ring
        health never affects hook behavior."""
        def _job() -> None:
            def _call() -> Dict[str, Any]:
                return _run_store([
                    "ops-append",
                    "--namespace", namespace,
                    "--session-id", session_id,
                    "--tool", tool,
                    "--operation", operation,
                ])

            deadline = self._deadline
            if deadline is not None and hasattr(deadline, "run"):
                deadline.run(_call, self._deadline_s)
            else:
                _call()

        scheduler = self._scheduler
        if scheduler is None or not hasattr(scheduler, "submit"):
            return
        try:
            scheduler.submit(_job)
        except Exception:
            return

    def post_tool_call(self, **kwargs: Any) -> Dict[str, Any]:
        """Observe one Hermes tool call (issue #163): retain the bounded
        telemetry prelude, capture one bounded operation into the store-side
        ring through the scheduler seam, and arm the session's pending
        nudge.  Fail-open: returns ``{}`` on every path, never raises into
        Hermes."""
        try:
            session_id = str(kwargs.get("session_id") or self._session_id or "").strip()[:_PROVIDER_SESSION_ID_MAX_CHARS]
            _background_training_capture("observe", {
                "host": "hermes",
                "remote": self._writes_to_hub(),
                "hook_name": "post_tool_call",
                "session_id": session_id,
                "namespace": self._namespace,
                "capture_key": (
                    kwargs.get("capture_key") or kwargs.get("captureKey")
                    or kwargs.get("turn_id") or kwargs.get("turnId")
                ),
                "host_task_id": kwargs.get("task_id") or kwargs.get("taskId"),
                "observation_kind": "post_tool_call",
                "observation": dict(kwargs),
            })
            # Issue #701: the config file can select remote mode, and the
            # worker sees the environment only.
            if not self._remote_active():
                _enqueue_native_evidence(dict(kwargs))
        except Exception:
            pass

        # Issue #163: with the query-context kill switch on, return before
        # changing tool_count, ops_tokens, or the pending-nudge state.
        if not _provider_query_context_enabled():
            return {}

        session_id = str(kwargs.get("session_id") or self._session_id or "").strip()[:_PROVIDER_SESSION_ID_MAX_CHARS]
        tool_name = str(kwargs.get("tool_name") or "").strip()
        if not session_id or not tool_name:
            return {}
        try:
            namespace = (self._resolve_namespace(**kwargs) or "").strip()
        except Exception:
            namespace = ""
        if not namespace:
            return {}
        tool_name = tool_name[:_PROVIDER_TOOL_NAME_MAX_CHARS]

        # Normalize the Hermes keyword mapping.  ``args`` may arrive under
        # either name; a non-mapping value is an empty mapping.
        tool_input = kwargs.get("tool_input")
        if not isinstance(tool_input, dict):
            tool_input = kwargs.get("args")
        if not isinstance(tool_input, dict):
            tool_input = {}
        # Operation scan in contract order: string values only, first
        # non-empty wins; nested mappings are traversed only at those
        # named paths.
        operation = ""
        for candidate in (kwargs.get("command"), kwargs.get("cmd"),
                          tool_input.get("command"), tool_input.get("cmd"),
                          tool_input.get("file_path"),
                          tool_input.get("notebook_path"),
                          tool_input.get("path")):
            if isinstance(candidate, str):
                text = candidate.strip()
                if text:
                    operation = text
                    break
        if not operation:
            return {}
        operation = operation[:_PROVIDER_OPS_MAX_CHARS]

        status = str(kwargs.get("status") or "").strip().lower()
        interval = _provider_interval_from_env(
            os.environ.get("ZMEM_CONVENTION_INTERVAL"))

        derived = _derive_provider_ops_tokens(operation)
        try:
            with self._callback_state_lock:
                entry = self._callback_entry(session_id)
                entry["tool_count"] += 1
                if derived:
                    merged = list(entry["ops_tokens"]) + list(derived)
                    entry["ops_tokens"] = merged[-_PROVIDER_SESSION_TOKENS_MAX:]
                if not entry["pending_nudge"]:
                    if status == "error":
                        entry["pending_nudge"] = _provider_failure_nudge(
                            session_id)
                    elif entry["tool_count"] % interval == 0:
                        entry["pending_nudge"] = _provider_convention_nudge(
                            session_id)
        except Exception:
            return {}
        self._schedule_ops_append(namespace, session_id, tool_name, operation)
        return {}

    def pre_llm_call(self, **kwargs: Any) -> Dict[str, Any]:
        """Passive recall before one Hermes LLM call (issue #163): compose
        the query from the user message or the pending nudge, recall through
        the #160 transport under the deadline seam, validate the #158
        envelope strictly, and return ``{"context": <fence + nudge>}`` or
        ``{}`` — never raise into Hermes."""
        # Identity is not injection. This provider hook is the host-level
        # session event (it runs without the model calling a tool), so the
        # registry write happens BEFORE the inject kill switch — exactly as
        # the SessionStart payload registers before its own gate — otherwise
        # ZMEM_INJECT=0 would silently disable a closeout control.
        raw_session_id = str(
            kwargs.get("session_id") or self._session_id or "").strip()
        if raw_session_id:
            # Register the RAW host id. The recall path below bounds it, but
            # the closeout gate compares the exact string the host will ack
            # with, so a truncated registration would never verify.
            _register_session_identity(raw_session_id)
        session_id = raw_session_id[:_PROVIDER_SESSION_ID_MAX_CHARS]
        if _inject_disabled():
            return {}
        if not session_id:
            return {}
        try:
            namespace = (self._resolve_namespace(**kwargs) or "").strip()
        except Exception:
            namespace = ""
        if not namespace:
            return {}

        query_context = _provider_query_context_enabled()
        with self._callback_state_lock:
            entry = self._callback_entry(session_id)
            ops_snapshot = list(entry["ops_tokens"]) if query_context else []
            pending_nudge = str(entry.get("pending_nudge") or "").strip()

        user_message = kwargs.get("user_message")
        source_text = user_message \
            if isinstance(user_message, str) and user_message.strip() \
            else pending_nudge
        query = _compose_provider_query(" ".join(
            (source_text or "").split()), ops_snapshot)
        # Issue #389 (AC8): the host may supply the prompt's own clock; it
        # is validated here and rides the live transport call and the
        # offline-snapshot fallback alike (absent/invalid → wall clock).
        prompt_ts = _valid_prompt_timestamp(kwargs.get("prompt_timestamp"))
        if isinstance(kwargs.get("prompt_timestamp"), str) and not prompt_ts:
            logger.debug("pre_llm_call: dropping invalid prompt_timestamp")

        transport = self._transport
        if transport is None or not hasattr(transport, "prefetch"):
            return {}
        deadline = self._deadline

        def _call() -> Any:
            prefetch_kwargs: Dict[str, Any] = dict(
                namespace=namespace,
                session_id=session_id,
                moment="user_prompt",
                ops_tokens=list(ops_snapshot),
                lane="hermes-provider",
            )
            # Threaded only when present, behind the mixed-version guard
            # (#389 AC8): an older transport is retried without the kwarg.
            return _transport_call_with_prompt_ts(
                transport.prefetch, query, prefetch_kwargs, prompt_ts)

        try:
            if deadline is not None and hasattr(deadline, "run"):
                envelope = deadline.run(_call, self._deadline_s)
            else:
                envelope = _call()
        except Exception:
            return {}
        if envelope is None:            # #160 timeout sentinel
            return {}
        if isinstance(envelope, dict) and "context" in envelope:
            # PRR-003 (mirror of the #162 strip): the #159 MCP server adds
            # an additive `context` alias duplicating `rendered` on every
            # response; a server-additive alias is not a store key, and the
            # strict check below would blackout every MCP-mode recall.
            envelope = {k: v for k, v in envelope.items() if k != "context"}
        if (isinstance(envelope, dict)
                and envelope.get("reason") == "postgres-reservation-required"):
            message = _POSTGRES_PROVIDER_UNAVAILABLE
            logger.error(message)
            return {"context": message}
        if (isinstance(envelope, dict)
                and envelope.get("reason") == "hub-unreachable"):
            # Issue #290 (T-11): the declared offline mode on the provider
            # lane.  A valid unexpired snapshot serves through the SAME
            # selector with the [OFFLINE SNAPSHOT r<rev>, <age> old] label
            # inside `rendered` — a STANDARD #158 envelope, never a
            # failure envelope, so the transport-failure cache never
            # suppresses subsequent recall.  Expired or absent keeps the
            # degrade below ({} — the matrix's "if none" row).  No stamp,
            # no refresh on this lane (a broker-bearing machine owns both).
            offline = _offline_snapshot_envelope(query, namespace, session_id,
                                                 prompt_timestamp=prompt_ts)
            if offline is not None:
                envelope = offline
        if not self._provider_envelope_is_valid(envelope):
            return {}
        rendered = envelope.get("rendered")
        if not isinstance(rendered, str) or not rendered:
            return {}
        combined = rendered
        if pending_nudge:
            combined = rendered + "\n" + pending_nudge
        with self._callback_state_lock:
            # Clear only the nudge this call copied (a concurrent callback
            # may have armed a newer one for the same session).
            entry = self._callback_entry(session_id)
            if str(entry.get("pending_nudge") or "").strip() == pending_nudge:
                entry["pending_nudge"] = ""
        return {"context": combined}

    def _provider_envelope_is_valid(self, envelope: object) -> bool:
        """Strict #158 envelope policy for the provider callback: all 14
        required keys, and unknown keys rejected against the store's OWN
        key policy (#162's runtime-constants pattern — a frozen copy went
        stale the same release: PRR-002).  Value shapes are the shapes the
        real store emits: ``budget_admission`` is an int on the wire
        (PRR-001 — the dict form this validator originally demanded is
        emitted by no producer).  Deliberately NOT shared with #162's
        prefetch validator (different tolerance, pinned behavior)."""
        if not isinstance(envelope, dict):
            return False
        required, optional = self._provider_envelope_key_policy()
        for name in required:
            if name not in envelope:
                return False
        for key in envelope:
            if key not in required and key not in optional:
                return False
        for field in ("count", "omitted", "tokens_used", "tokens_budget",
                      "budget_dropped", "budget_admission",
                      "budget_truncated", "budget_dropped_protected"):
            value = envelope.get(field)
            if not isinstance(value, int) or isinstance(value, bool) \
                    or value < 0:
                return False
        if not isinstance(envelope.get("arms"), dict):
            return False
        excluded = envelope.get("excluded")
        if not isinstance(excluded, list):
            return False
        for item in excluded:
            if not isinstance(item, str):
                return False
        rendered = envelope.get("rendered")
        if not isinstance(rendered, str):
            return False
        # PRR-019: same hostile/oversized-remote-envelope cap as the #162
        # path — a multi-megabyte "rendered" must not become model context.
        if len(rendered) > _PREFETCH_RENDERED_MAX_CHARS:
            return False
        return True

    def _provider_envelope_key_policy(self) -> tuple[frozenset, frozenset]:
        """The store's own envelope key contract (required, optional), read
        from the storelib constants when reachable exactly like the #162
        path; otherwise the #158 fallback required keys plus every
        documented store-optional key (a frozen optional set went stale the
        same release it shipped — PRR-002 — so the degraded path stays
        permissive on KNOWN keys and strict on unknown ones)."""
        keys = _load_envelope_key_constants()
        if keys is not None:
            return keys
        return (frozenset(_ENVELOPE_REQUIRED_FALLBACK),
                frozenset(("injection_risk", "candidate_lanes",
                           "budget_note", "effective_ops",
                           "secret_withheld", "global_withheld",
                           # Issue #174: the live-expiry count, keyed only
                           # when the passive gate engaged. Keep this
                           # fallback in step with
                           # storelib.inject.INJECTION_ENVELOPE_OPTIONAL —
                           # a key missing from BOTH sets blackouts recall.
                           "expired",
                           # Issue #284 (T-05): the reservation id, keyed
                           # only in reserve mode. Same keep-in-step rule.
                           "reservation",
                           # Issue #342: the count of candidates withheld
                           # because the live-expiry side-table read failed
                           # with the table present, keyed only when
                           # nonzero. Same keep-in-step rule.
                           "expiry_read_failed")))

    def pre_verify(self, **kwargs: Any) -> Dict[str, Any]:
        """Reflect-before-stop probe (issue #163): when the session captured
        tool activity but has no live lesson yet, return the exact continue
        nudge once; the prompted marker persists in callback state.  Every
        failure class returns ``{}`` without changing state and never
        raises into Hermes."""
        if _inject_disabled():
            return {}
        session_id = str(kwargs.get("session_id") or self._session_id or "").strip()[:_PROVIDER_SESSION_ID_MAX_CHARS]
        if not session_id:
            return {}
        with self._callback_state_lock:
            entry = self._callback_entry(session_id)
            if entry["tool_count"] <= 0 or entry["prompted"]:
                return {}

        def _call() -> Dict[str, Any]:
            return _run_store(["source-ref-exists",
                               "--source-ref", "session:" + session_id])

        try:
            deadline = self._deadline
            if deadline is not None and hasattr(deadline, "run"):
                result = deadline.run(_call, self._deadline_s)
            else:
                result = _call()
        except Exception:
            return {}
        if not isinstance(result, dict):
            return {}
        if result.get("returncode") != 0:
            return {}
        try:
            payload = json.loads(str(result.get("stdout") or ""))
        except (ValueError, TypeError):
            return {}
        if not isinstance(payload, dict) \
                or "exists" not in payload:
            return {}
        with self._callback_state_lock:
            entry = self._callback_entry(session_id)
            entry["prompted"] = True
        if payload.get("exists") is True:
            return {}
        return {"action": "continue",
                "message": _provider_verify_nudge(session_id)}

    # -- tools --------------------------------------------------------------

    def _prefetch_ack_state(
        self,
    ) -> tuple[bool, Any, Optional[Callable[..., Any]]]:
        """Return the selected transport and ACK callable from one snapshot."""
        with self._turn_ticket_lock:
            if not self._initialized:
                return False, None, None
            if not self._remote_active():
                return True, None, None
            transport = self._transport
            handler = getattr(transport, "prefetch_ack", None)
            return True, transport, handler if callable(handler) else None

    @staticmethod
    def _prefetch_ack_supported(hello: Any) -> Optional[bool]:
        """Return advertised ACK support, or None when hello is unavailable."""
        if not isinstance(hello, dict) or hello.get("ok") is False:
            return None
        if "operations_version" not in hello and "operations" not in hello:
            # Compatibility with legacy hubs: this capability is their only
            # affirmative indication that reservation ACKs are supported.
            capabilities = hello.get("capabilities")
            if not isinstance(capabilities, list):
                return None
            return "prefetch-reservations" in capabilities
        version = hello.get("operations_version")
        if type(version) is not int or version != 1:
            return None
        operations = hello.get("operations")
        if not isinstance(operations, dict):
            return None
        if "prefetch_ack" not in operations:
            return False
        return True if isinstance(operations["prefetch_ack"], dict) else None

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        # Hosts can cache the initial list before initialize selects a
        # transport, so mark that schema as conditional. Once mode selection
        # completes, advertise ACK only when the chosen transport implements it.
        initialized, _transport_snapshot, ack_handler = self._prefetch_ack_state()
        schemas = [*_TOOL_SCHEMAS]
        if not initialized or ack_handler is not None:
            ack_schema = dict(_PREFETCH_ACK_SCHEMA)
            ack_schema["description"] += (
                " Availability is conditional on a compatible remote transport."
            )
            schemas.append(ack_schema)
        return schemas

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        if tool_name == "zmem_search":
            return self._tool_search(args)
        if tool_name in _CAPTURE_TOOLS:
            capture = _capture_call.get()
            op_id = capture[1] if capture is not None and capture[0] == tool_name else None
            # A dispatch may call helpers or plugins recursively. Don't lend
            # the outer tool's identity to a nested direct provider request.
            marker = _capture_call.set(None)
            try:
                if tool_name == "zmem_add":
                    return self._tool_add(args, capture_op_id=op_id)
                return self._tool_session_end(args, capture_op_id=op_id)
            finally:
                _capture_call.reset(marker)
        if tool_name == "zmem_supersede":
            return self._tool_supersede(args)
        if tool_name == "zmem_update":
            return self._tool_update(args)
        if tool_name == "zmem_invalidate":
            return self._tool_invalidate(args)
        if tool_name == "zmem_session_start":
            return self._tool_session_start(args)
        if tool_name == "zmem_prefetch_ack":
            _, transport, ack_handler = self._prefetch_ack_state()
            if transport is None or ack_handler is None:
                return _tool_error("unsupported_mode")
            reservation = args.get("reservation")
            if not isinstance(reservation, str) or not re.fullmatch(r"[0-9a-f]{32}", reservation):
                return _tool_error("Invalid prefetch reservation")
            # Client support alone does not prove the selected hub supports
            # ACK. Discovery and ACK share the same absolute deadline.
            deadline = time.monotonic() + 1.0
            hello_handler = getattr(transport, "hello", None)
            if not callable(hello_handler):
                return _tool_error("unavailable")
            hello_budget_ms = int((deadline - time.monotonic()) * 1000)
            if hello_budget_ms <= 0:
                return _tool_error("unavailable")
            hello = hello_handler(deadline_ms=hello_budget_ms)
            support = self._prefetch_ack_supported(hello)
            if support is None:
                return _tool_error("unavailable")
            if not support:
                return _tool_error("unsupported_mode")
            _, selected_transport, _ = self._prefetch_ack_state()
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if selected_transport is not transport or remaining_ms <= 0:
                return _tool_error("unavailable")
            return json.dumps(ack_handler(
                reservation, deadline_ms=remaining_ms))
        return _tool_error(f"Unknown tool: {tool_name}")

    def _tool_search(self, args: Dict[str, Any]) -> str:
        query = (args.get("query") or "").strip()
        if not query:
            return _tool_error("Missing required parameter: query")
        limit = _clamp_limit(args.get("limit"))
        # Issue #389 (AC8): the tool schema's optional prompt clock —
        # validated at this boundary, dropped (never an error) when invalid
        # with one debug line (the MCP server convention).
        raw_prompt_ts = args.get("prompt_timestamp")
        prompt_ts = _valid_prompt_timestamp(raw_prompt_ts)
        if isinstance(raw_prompt_ts, str) and not prompt_ts:
            logger.debug("search: dropping invalid prompt_timestamp")
        # Namespace: explicit arg wins; '*' means "search everything"; default
        # is the session namespace (per-user isolation on shared gateway boxes).
        ns_arg = (args.get("namespace") or "").strip()
        cli_args = [
            "recall",
            *_query_args(query[:_MAX_QUERY_CHARS]),
            "--limit", str(limit),
            # PRR-007 fix (issue #58 3.3): search is keyword/lexical BY
            # CONTRACT on every surface (CLI search pins --no-hybrid);
            # without this the flipped hybrid default silently changed
            # this tool's semantics when embeddings are installed.
            "--no-hybrid",
            # v13 (issue #65, 10.4): pin the CLI search subcommand contract —
            # keyword-only AND never link-expanded (--link-hops 0), exactly
            # like the MCP search tool. Without this the recall default
            # (hops=1, budget=2) would append neighbor rows past --limit.
            "--link-hops", "0",
            "--json",
        ]
        if ns_arg and ns_arg != "*":
            cli_args += ["--namespace", ns_arg]
            # When scoped to a specific namespace, union the user:global tier
            # (parity with the CLI search subcommand and prefetch, issue #18).
            # The store treats it as a no-op when ns_arg is user:global.
            cli_args += ["--include-global", "--global-limit", "3"]
        elif not ns_arg:
            # Default to the session namespace (mirror prefetch/add isolation).
            cli_args += ["--namespace", self._namespace]
            cli_args += ["--include-global", "--global-limit", "3"]
        elif ns_arg == "*":
            # An explicit '*' requests the legacy unscoped union.  Without the
            # legacy-lane marker, the #167 CLI dispatch treats a namespace-less
            # recall as an implicit scoped call and can hide foreign rows.
            cli_args += ["--include-global", "--global-limit", "3"]
            cli_args += ["--legacy-unscoped"]
        # Issue #389 (AC8): forward the validated prompt clock on the local
        # recall argv (strict ISO — an invalid value already dropped above,
        # so the store child can never exit-2 on it).
        if prompt_ts:
            cli_args += ["--prompt-timestamp", prompt_ts]
        # Empty namespace defaults to the session namespace above; '*' remains
        # unscoped via the compatibility marker above.
        # Issue #289 (T-10): MCP mode routes the search through the hub's
        # search tool (keyword-only contract enforced server-side; the
        # include-global policy gate applies hub-side).
        if self._remote_active():
            if ns_arg and ns_arg != "*":
                remote_ns: Optional[str] = ns_arg
            elif not ns_arg:
                remote_ns = self._namespace
            else:
                remote_ns = None  # '*' — legacy unscoped union
            search_kwargs: Dict[str, Any] = {
                "namespace": remote_ns, "limit": limit}
            # Issue #389 (AC8): thread the prompt clock to the hub search —
            # only when present, and behind the mixed-version guard (an
            # older transport keeps the exact historical call shape).
            resp = _transport_call_with_prompt_ts(
                self._transport.search, query[:_MAX_QUERY_CHARS],
                search_kwargs, prompt_ts)
            if not isinstance(resp, dict) or resp.get("ok") is False \
                    or resp.get("error"):
                detail = (resp.get("error") or resp.get("reason")
                          if isinstance(resp, dict) else "invalid response")
                return _tool_error(f"Search failed: {detail}")
            raw = resp.get("results")
            results = raw if isinstance(raw, list) else []
            items = self._project_search_rows(results)
            return json.dumps({"results": items, "count": len(items)})
        r = _run_store(cli_args)
        if not r["ok"]:
            return _tool_error(f"Search failed: {_sanitize_store_error(r)}")
        stdout = (r["stdout"] or "").strip()
        if not stdout:
            return json.dumps({"results": [], "count": 0})
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError as exc:
            return _tool_error(f"Search returned non-JSON: {exc}")
        # Explicit search retains its public structured response.  Passive
        # injection never uses this compatibility path: it accepts only the
        # store-owned ``rendered`` field above.
        if isinstance(parsed, dict):
            raw_results = parsed.get("results", [])
            results = raw_results if isinstance(raw_results, list) else []
        elif isinstance(parsed, list):
            results = parsed
        else:
            results = []
        items = self._project_search_rows(results)
        return json.dumps({"results": items, "count": len(items)})

    @staticmethod
    def _project_search_rows(results: list) -> list:
        """Issue #289: the public search row projection, shared by the local
        and the remote (hub) search legs so both return the same shape."""
        return [
            {
                "id": it.get("id"),
                "type": it.get("type"),
                "content": it.get("content"),
                "confidence": it.get("confidence"),
                "tags": it.get("tags"),
                "source_ref": it.get("source_ref"),
                # Lineage + provenance trust travel with the row so the agent
                # can see whether a result is an update of another row or an
                # untrusted-origin note (issue #59, 4.2/4.7).
                "valid_from": it.get("valid_from"),
                "valid_until": it.get("valid_until"),
                "update_of": it.get("update_of"),
                "taint": it.get("taint"),
            }
            for it in results
            if isinstance(it, dict)
        ]

    def _tool_add(self, args: Dict[str, Any], *, capture_op_id: str | None = None) -> str:
        consts = _store_constants()
        mtype = (args.get("type") or "").strip()
        content = (args.get("content") or "").strip()
        if not mtype:
            return _tool_error("Missing required parameter: type")
        if not content:
            return _tool_error("Missing required parameter: content")
        # Runtime-write check twin of the advertised enum: refuse with the
        # same shape as any unknown type. Since #326 `state` IS addable
        # here (the tool takes expiry_class/inject_until); the exclusions
        # that remain are event and entity_card (see _ADDABLE_TYPES).
        if mtype not in _ADDABLE_TYPES:
            return _tool_error(
                "type must be one of: " + ", ".join(_ADDABLE_TYPES)
            )
        # Reject oversize content at the boundary with a clean message, mirroring
        # the MCP path — without this the local Hermes path forwarded raw,
        # unclamped content to store.py and surfaced an opaque stderr blob on
        # the cap (#37 L8). Both paths now enforce the same MAX_CONTENT_CHARS.
        if len(content) > consts["MAX_CONTENT_CHARS"]:
            return _tool_error(
                f"content is {len(content)} chars, over the "
                f"{consts['MAX_CONTENT_CHARS']} limit"
            )
        ns = (args.get("namespace") or self._namespace).strip()
        signal = (args.get("signal") or "none").strip()
        # Validate --signal against the allowed enum at the boundary (mirrors the
        # MCP path) so an invalid signal gets a clean message instead of an opaque
        # store.py argparse `invalid choice` blob wrapped in "Add failed: ..."
        # (#37 L7).
        if signal not in consts["ALLOWED_SIGNALS"]:
            return _tool_error(
                "signal must be one of: " + ", ".join(consts["ALLOWED_SIGNALS"])
            )
        # Taint (issue #59, 4.7 / plan M5): the agent surface's default is
        # EXPLICIT untrusted_tool — an agent's write is ungrounded self-opinion
        # unless the caller claims more. An explicit taint (e.g. untrusted_web
        # for a web fetch) overrides; validated at the boundary for a clean
        # error message (mirrors the signal validation above, #37 L7).
        taint = (args.get("taint") or "").strip()
        if not taint:
            taint = "untrusted_tool"
        elif taint not in consts["ALLOWED_TAINTS"]:
            return _tool_error(
                "taint must be one of: " + ", ".join(consts["ALLOWED_TAINTS"])
            )
        tags = (args.get("tags") or "").strip()
        source_ref = (args.get("source_ref") or "").strip()
        if not source_ref and self._session_id:
            source_ref = f"session:{self._session_id}"
        # #326: state rows carry their expiry metadata through this surface.
        # The class is validated at the boundary for a clean message; a state
        # add without it is refused here (the store would refuse it anyway).
        expiry_class = (str(args.get("expiry_class") or "")).strip()
        inject_until = (str(args.get("inject_until") or "")).strip()
        if expiry_class and expiry_class not in consts["STATE_EXPIRY_CLASSES"]:
            return _tool_error(
                "expiry_class must be one of: "
                + ", ".join(consts["STATE_EXPIRY_CLASSES"])
            )
        if mtype == "state" and not expiry_class:
            return _tool_error("type=state requires expiry_class")
        include_outcome, hub_text, hub_options, cli_options = _add_receipt_options(
            args, content)
        # Issue #289 (T-10): in MCP mode the write routes to the hub's add
        # tool through the provider transport — never a local store.py
        # subprocess (the hub stamps attribution and clamps taint itself).
        if self._remote_active():
            if error := _hub_name_error(ns):
                return _tool_error(error)
            resp = self._transport.add(
                hub_text, type_=mtype, namespace=ns, signal=signal,
                source_ref=source_ref, tags=tags, taint=taint,
                expiry_class=expiry_class or None,
                inject_until=inject_until or None,
                **hub_options)
            return _transport_write_response(resp, ok_result="stored", action="Add",
                                             include_outcome=include_outcome)
        # PR-review PRR-L (issue #59 review round): Hermes writes are agent
        # surface traffic — pass --capture-mode auto so secret-like content is
        # redacted exactly as the MCP add path does (#36 M4 parity).
        cli_args = [
            "add",
            "--namespace", ns,
            "--type", mtype,
            "--content", content,
            "--signal", signal,
            "--taint", taint,
            "--capture-mode", "auto",
            # v13 (issue #65, 10.8): structured write result — stdout is pure
            # JSON {id, result, warnings[]} so redaction warnings surface as
            # structured data (parity with the MCP add tool).
            "--json",
        ]
        cli_args += cli_options
        if tags:
            cli_args += ["--tags", tags]
        if source_ref:
            cli_args += ["--source-ref", source_ref]
        if expiry_class:
            cli_args += ["--expiry-class", expiry_class]
        if inject_until:
            cli_args += ["--inject-until", inject_until]
        # PR-review PRR-P: pipe oversize content via stdin (`--content -`) so
        # large-but-valid payloads never hit the Windows argv cap.
        input_text = None
        if len(content) > _ARGV_SAFE_CONTENT_CHARS or content == "-":
            # F8: pipe literal '-' via stdin so it is stored verbatim
            # instead of hitting the CLI stdin sentinel.
            cli_args[cli_args.index("--content") + 1] = "-"
            input_text = content
        if capture_op_id is not None:
            cli_args += ["--capture-op-id", capture_op_id]
        r = _run_store(cli_args, input_text=input_text)
        # v13 (issue #65, 10.8): structured result + warnings from --json.
        return _structured_write_response(r, ok_result="stored", capture_op_id=capture_op_id,
                                          include_outcome=include_outcome)

    def _tool_supersede(self, args: Dict[str, Any]) -> str:
        mid = (args.get("id") or "").strip()
        if not mid:
            return _tool_error("Missing required parameter: id")
        reason = (args.get("reason") or "").strip()
        # Issue #289 (T-10): MCP mode routes the tombstone to the hub
        # (namespace-guarded server-side), never a local subprocess.
        if self._remote_active():
            resp = self._transport.supersede(mid, reason)
            if isinstance(resp, dict) and not resp.get("error") \
                    and resp.get("ok") is not False:
                return json.dumps({"result": "superseded", "id": mid})
            return _transport_write_response(resp, ok_result="superseded",
                                             action="Supersede")
        cli_args = ["supersede", "--id", mid]
        if reason:
            cli_args += ["--reason", reason]
        r = _run_store(cli_args)
        if not r["ok"]:
            return _tool_error(
                f"Supersede failed (id may not exist): {_sanitize_store_error(r)}"
            )
        return json.dumps({"result": "superseded", "id": mid})

    def _tool_update(self, args: Dict[str, Any]) -> str:
        """Append-only knowledge update (issue #59, 4.2). See _UPDATE_SCHEMA.

        Override params are validated at the boundary (clean error messages,
        mirroring _tool_add's #37 L7 pattern) before they reach store.py. The
        taint default/override rule matches _tool_add (plan M5): the agent
        surface defaults to EXPLICIT untrusted_tool; the store widens it to
        the worst-of with the replaced row's taint.
        """
        consts = _store_constants()
        mid = (args.get("id") or "").strip()
        content = (args.get("content") or "").strip()
        if not mid:
            return _tool_error("Missing required parameter: id")
        if not content:
            return _tool_error("Missing required parameter: content")
        if len(content) > consts["MAX_CONTENT_CHARS"]:
            return _tool_error(
                f"content is {len(content)} chars, over the "
                f"{consts['MAX_CONTENT_CHARS']} limit"
            )
        cli_args = ["update", "--id", mid, "--content", content]
        # v13 (issue #65, 10.3): optional namespace override — parity with the
        # CLI ``update --namespace`` and the MCP update tool. The replacement
        # row is re-keyed to the target namespace; empty means inherit.
        ns_override = (args.get("namespace") or "").strip()
        if ns_override:
            cli_args += ["--namespace", ns_override]
        mtype = (args.get("type") or "").strip()
        if mtype:
            if mtype not in consts["ALLOWED_TYPES"]:
                return _tool_error(
                    "type must be one of: " + ", ".join(consts["ALLOWED_TYPES"])
                )
            cli_args += ["--type", mtype]
        tags = (args.get("tags") or "").strip()
        if tags:
            cli_args += ["--tags", tags]
        source_ref = (args.get("source_ref") or "").strip()
        if source_ref:
            cli_args += ["--source-ref", source_ref]
        signal = (args.get("signal") or "").strip()
        if signal:
            if signal not in consts["ALLOWED_SIGNALS"]:
                return _tool_error(
                    "signal must be one of: " + ", ".join(consts["ALLOWED_SIGNALS"])
                )
            cli_args += ["--signal", signal]
        taint = (args.get("taint") or "").strip()
        if not taint:
            taint = "untrusted_tool"
        elif taint not in consts["ALLOWED_TAINTS"]:
            return _tool_error(
                "taint must be one of: " + ", ".join(consts["ALLOWED_TAINTS"])
            )
        # #326: expiry overrides ride the update (with type omitted, the
        # target's effective type resolves at apply time — #317's consult).
        expiry_class = (str(args.get("expiry_class") or "")).strip()
        inject_until = (str(args.get("inject_until") or "")).strip()
        if expiry_class and expiry_class not in consts["STATE_EXPIRY_CLASSES"]:
            return _tool_error(
                "expiry_class must be one of: "
                + ", ".join(consts["STATE_EXPIRY_CLASSES"])
            )
        # Issue #289 (T-10): MCP mode routes the update to the hub's update
        # tool (namespace-guarded, attribution-stamped server-side).
        if self._remote_active():
            if ns_override and (error := _hub_name_error(ns_override)):
                return _tool_error(error)
            resp = self._transport.update(
                mid, content, namespace=ns_override or None,
                type_=mtype or None, tags=tags or None,
                source_ref=source_ref or None, signal=signal or None,
                taint=taint,
                expiry_class=expiry_class or None,
                inject_until=inject_until or None)
            return _transport_write_response(resp, ok_result="updated",
                                             action="Update")
        cli_args += ["--taint", taint]
        if expiry_class:
            cli_args += ["--expiry-class", expiry_class]
        if inject_until:
            cli_args += ["--inject-until", inject_until]
        # PR-review PRR-L: agent-surface update redacts secrets like MCP (#36
        # M4 parity). PR-review PRR-P: oversize content is piped via stdin.
        # v13 (issue #65, 10.8): --json for the structured write result.
        cli_args += ["--capture-mode", "auto", "--json"]
        input_text = None
        if len(content) > _ARGV_SAFE_CONTENT_CHARS or content == "-":
            # F8: see _tool_add — pipe literal '-' via stdin.
            cli_args[cli_args.index("--content") + 1] = "-"
            input_text = content
        r = _run_store(cli_args, input_text=input_text)
        # store.py update exits 2 for refused ids (unknown / already-superseded)
        # — _structured_write_response sanitizes that into a clean error.
        return _structured_write_response(r, ok_result="updated")

    def _tool_invalidate(self, args: Dict[str, Any]) -> str:
        """Tombstone with a REQUIRED reason (issue #59, 4.3). See _INVALIDATE_SCHEMA."""
        mid = (args.get("id") or "").strip()
        reason = (args.get("reason") or "").strip()
        if not mid:
            return _tool_error("Missing required parameter: id")
        if not reason:
            return _tool_error(
                "Missing required parameter: reason — invalidation records why "
                "the fact is no longer true and REQUIRES a reason (issue #59, 4.3)"
            )
        # Issue #289 (T-10): MCP mode routes the invalidation to the hub.
        if self._remote_active():
            resp = self._transport.invalidate(mid, reason)
            if isinstance(resp, dict) and not resp.get("error") \
                    and resp.get("ok") is not False:
                return json.dumps({"result": "invalidated", "id": mid})
            return _transport_write_response(resp, ok_result="invalidated",
                                             action="Invalidate")
        r = _run_store(["invalidate", "--id", mid, "--reason", reason])
        if not r["ok"]:
            # PR-review PRR-M: sanitized diagnostic (never raw stderr). The
            # PR-review PRR-B guard makes a second invalidate exit 2 with the
            # stable "[zmem] … already superseded …" line, which passes
            # through _sanitize_store_error verbatim.
            return _tool_error(
                f"Invalidate failed (id may not exist or is already "
                f"superseded): {_sanitize_store_error(r)}"
            )
        return json.dumps({"result": "invalidated", "id": mid})

    def _tool_session_start(self, args: Dict[str, Any]) -> str:
        """Compatibility SessionStart tool backed by one store envelope.

        The structured response shape remains for Hermes callers, but all
        passive selection, delivery state, budgeting, and rendering stay in
        the ``store.py`` subprocess.  In particular, this adapter never
        unwraps candidate rows or reconstructs a fence locally.
        """
        ns = (args.get("namespace") or self._namespace).strip() or "user:global"
        if ns == "*":
            ns = self._namespace
        # Issue #110 (P0-5): passive-injection kill switch — same 9-key
        # envelope as the enabled path (clients parse the shape), with the
        # distinguishing reason/context values. No store subprocess runs.
        if _inject_disabled():
            logger.info(
                "zmem session_start: status=silent "
                "reason=disabled (ZMEM_INJECT=0)")
            _append_session_decision(
                status="silent", reason=_store_constants()["INJECT_REASON_DISABLED"],
                ids=[], all_ids=[], session_id=self._session_id,
                lane="hermes-provider", t_ms=0,
            )
            return json.dumps({
                "result": "session_started",
                "namespace": ns,
                "ids": [],
                "omitted": 0,
                "budget_dropped": 0,
                "reason": _store_constants()["INJECT_REASON_DISABLED"],
                "context": "",
                "tokens_used": None,
                "tokens_budget": None,
            })
        try:
            limit = max(1, min(int(args.get("limit") or 3), 50))
        except (TypeError, ValueError):
            limit = 3
        # Issue #158: one store-owned passive attempt.  Issue #153 keeps the
        # decision line attributed: the local provider twin always carries
        # the ``hermes-provider`` lane (the remote MCP compatibility twin in
        # ``server/mcp_server.py`` writes ``hermes-compat``), and ``t_ms``
        # measures only the subprocess attempt — ``_run_store`` records that
        # interval while store-path resolution stays outside it.
        timing: Dict[str, int] = {}
        session_id = (args.get("session_id") or self._session_id or "").strip()
        # Issue #289 (T-10): in MCP mode the session-start pull routes
        # through the hub's session_start tool (the CLI's --for-injection
        # flags are remote-refused, so the pull must not shell out).  The
        # hub envelope's ids/omitted/rendered members remap onto the local
        # decision fields below; the hub's own include-global policy gate
        # (global-limit 2 under _include_global_allowed) is the disclosed
        # remote semantic for the local --include-global/--global-limit.
        # Issue #435: bound BEFORE both branches — the remote path never
        # runs the local decode, and the reason ladder below reads the
        # flag on every silent outcome (an unbound read crashed remote
        # mode; implementation-review round 1 F1).
        envelope_error = False
        # Issue #442: same pre-branch binding as envelope_error (the
        # remote path never runs the local runner, and the ladder below
        # reads the flag on every silent outcome).
        store_error = False
        remote_start = self._remote_active()
        if remote_start:
            t0 = time.monotonic()
            envelope = self._transport.session_start(
                ns, session_id, lane="hermes-provider", limit=limit)
            timing["t_ms"] = int((time.monotonic() - t0) * 1000)
            if isinstance(envelope, dict) \
                    and envelope.get("reason") != "hub-unreachable":
                # The hub session_start envelope carries ids/omitted/
                # rendered, NOT results/candidate_ids — remap onto the
                # local decision fields (issue #289 review finding 5: the
                # client-side decision line must carry the delivered ids).
                ids = envelope.get("ids")
                if not isinstance(ids, list):
                    ids = []
                payload = dict(envelope)
                payload["results"] = [{"id": str(mid)} for mid in ids
                                      if isinstance(mid, str)]
                payload["candidate_ids"] = [str(mid) for mid in ids
                                            if isinstance(mid, str)]
            else:
                # PRR-007a: preserve the hub's own silent reason
                # (hub-unreachable is a closed-set member) instead of
                # flattening an outage to empty-pool.
                _r = envelope.get("reason") if isinstance(envelope, dict) else None
                payload = {"reason": _r} if isinstance(_r, str) and _r else {}
            elapsed = timing.get("t_ms", 0)
        else:
            # FC-1d: the closeout identity gate rests on this call, so it
            # carries the HOST-OBSERVED id (self._session_id), never the args
            # override. Local mode only, like every other local touch here
            # (issue #289 T-10 keeps MCP mode free of local store work, and
            # the closeout family is remote-refused anyway). It writes the
            # registry in-process through the store-owned implementation, so
            # the session-start path gains no store subprocess.
            _register_session_identity(self._session_id)
            result = _run_passive_store(_passive_store_args(
                "recent",
                query="",
                namespace=ns,
                limit=limit,
                global_limit=2,
                session_id=session_id,
                moment="session_start",
                lane="hermes-provider",
            ), timing=timing)
            elapsed = timing.get("t_ms", 0)
            # Issue #442 (plan-critic r1 finding 2): a FAILED store
            # child (nonzero rc, or a runner exception converted to an
            # ok=False result) is a store transport failure whose stdout
            # is NEVER parsed and NEVER trusted — parse-then-clear still
            # leaks failed-child ids into the decision record, so the
            # decoder does not run at all and the payload is forced
            # empty before any rendering.
            store_error = not (isinstance(result, dict)
                               and result.get("ok"))
            if store_error:
                payload = {}
            else:
                payload = _decode_rendered_envelope(result)
            # Issue #435 (provider twin): a store child that SUCCEEDED
            # (ok) whose stdout never parses as a JSON dict is a corrupted
            # output channel, not an empty pool. Track the shape so the
            # reason ladder below can classify it as a transport failure.
            envelope_error = False
            if payload is None:
                # A legacy or mixed-version envelope without a rendered member
                # still feeds the structured response and the decision line;
                # the delivered context stays empty rather than being
                # reconstructed locally (the store owns selection and
                # rendering).
                stdout = ((result.get("stdout") or "").strip()
                          if isinstance(result, dict) else "")
                parsed_ok = False
                try:
                    legacy = json.loads(stdout) if stdout else {}
                    parsed_ok = True
                except (TypeError, json.JSONDecodeError):
                    legacy = {}
                payload = legacy if isinstance(legacy, dict) else {}
                envelope_error = bool(
                    isinstance(result, dict)
                    and result.get("ok")
                    and (not stdout
                         or not parsed_ok
                         or not isinstance(legacy, dict)))
        rendered = payload.get("rendered")
        if not isinstance(rendered, str):
            rendered = ""
        has_rendered = bool(rendered)
        omitted = payload.get("omitted", 0)
        if isinstance(omitted, bool) or not isinstance(omitted, int):
            omitted = 0
        candidate_ids = payload.get("candidate_ids")
        if not isinstance(candidate_ids, list):
            candidate_ids = []
        candidate_ids = [str(mid) for mid in candidate_ids
                         if isinstance(mid, str)]
        excluded = payload.get("excluded", 0)
        if not isinstance(excluded, int) or isinstance(excluded, bool):
            excluded = 0
        result_rows = payload.get("results")
        selected_ids = ([row.get("id") for row in result_rows
                         if isinstance(row, dict)
                         and isinstance(row.get("id"), str)]
                        if isinstance(result_rows, list) else [])
        store_reason = payload.get("reason")
        if not isinstance(store_reason, str):
            store_reason = None
        # Issue #87/#85 direction 1 precedence, twin of the MCP server (do
        # not fork): the store envelope's own reason is authoritative when
        # present and inside the closed set; older envelopes fall back to
        # budget-drop > already-delivered > omitted > empty-pool.
        reasons = _store_constants()
        allowed = reasons["INJECT_SILENT_REASONS"]
        if has_rendered:
            reason = reasons["INJECT_REASON_INJECTED"]
        elif store_error:
            # Issue #442: a FAILED local store child is a transport
            # failure, not an empty pool. Route-c (deliberately OUTSIDE
            # the closed set, mirroring envelope-error below): the
            # rewrite at the end of the ladder must not fold it back.
            # store_error implies payload was forced empty, so
            # has_rendered cannot be true here — the branch order keeps
            # this classification terminal for a failed child.
            reason = "store-error"
        elif envelope_error:
            # Issue #435: the zero-exit transport token — same
            # classification as the hook body's ladder. Deliberately
            # OUTSIDE the closed set (route c, mirroring store-error):
            # the rewrite below must not fold it back into empty-pool.
            reason = "envelope-error"
        elif remote_start and store_reason == "authorization_denied":
            # Issue #700: route c again — the hub rejected the token.
            reason = store_reason
        else:
            budget_dropped = payload.get("budget_dropped", 0)
            if (isinstance(budget_dropped, bool)
                    or not isinstance(budget_dropped, int)):
                budget_dropped = 0
            try:
                if budget_dropped:
                    reason = "budget-drop"
                elif store_reason and store_reason in allowed:
                    reason = store_reason
                elif candidate_ids:
                    reason = "already-delivered"
                elif omitted > 0:
                    reason = "omitted"
                else:
                    reason = "empty-pool"
                if reason not in allowed:
                    reason = "empty-pool"
            except Exception:
                reason = "empty-pool"
        _append_session_decision(
            status="injected" if has_rendered else "silent", reason=reason,
            ids=selected_ids,
            all_ids=candidate_ids or selected_ids,
            omitted=omitted, excluded=excluded,
            session_id=session_id or self._session_id,
            moment="session_start", lane="hermes-provider", t_ms=elapsed,
        )

        response = {
            "result": "session_started",
            "namespace": ns,
            # Candidate rows are intentionally opaque to this adapter.  The
            # legacy key remains present for callers that expect the shape;
            # the canonical rendered fence is the only passive payload.
            "ids": [],
            "omitted": payload.get("omitted", 0),
            "budget_dropped": payload.get("budget_dropped", 0),
            "budget_admission": payload.get("budget_admission"),
            "budget_truncated": payload.get("budget_truncated", 0),
            "budget_dropped_protected": payload.get("budget_dropped_protected", 0),
            "reason": reason,
            "context": rendered,
            # Twin parity with the MCP server's session_start (do not fork):
            # the additive ``rendered`` member mirrors ``context`` on both
            # surfaces; here both are the store-owned fence (#158).
            "rendered": rendered,
            "tokens_used": payload.get("tokens_used"),
            "tokens_budget": payload.get("tokens_budget"),
        }
        reservation = payload.get("reservation")
        if remote_start and has_rendered and isinstance(reservation, str) and reservation:
            response["reservation"] = reservation
        return json.dumps(response)

    def _tool_session_end(self, args: Dict[str, Any], *, capture_op_id: str | None = None) -> str:
        """End-of-session pairing (issue #65, 10.5 — MCP session_end twin).

        No note ⇒ no-write ack (never organizes/consolidates). Note ⇒ exactly
        one add via the standard path (fact / signal none / untrusted_tool /
        capture auto so the shared redaction helper runs).
        """
        note = (args.get("note") or "").strip()
        if not note:
            return json.dumps({"result": "session_ended", "written": False})
        consts = _store_constants()
        if len(note) > consts["MAX_CONTENT_CHARS"]:
            return _tool_error(
                f"note is {len(note)} chars, over the "
                f"{consts['MAX_CONTENT_CHARS']} limit"
            )
        ns = (args.get("namespace") or self._namespace).strip() or "user:global"
        if ns == "*":
            ns = self._namespace
        cli_args = [
            "add",
            "--namespace", ns,
            "--type", "fact",
            "--content", note,
            "--signal", "none",
            "--taint", "untrusted_tool",
            "--capture-mode", "auto",
            "--source-ref", "session_end",
            "--json",
        ]
        input_text = None
        if len(note) > _ARGV_SAFE_CONTENT_CHARS or note == "-":
            # F8: pipe literal '-' via stdin (CLI stdin sentinel).
            cli_args[cli_args.index("--content") + 1] = "-"
            input_text = note
        # Issue #289 (T-10): MCP mode routes the session-end note to the
        # hub's add tool; the local maintenance legs never run remotely
        # (this tool has none — "No note ⇒ no-write ack").
        if self._remote_active():
            if error := _hub_name_error(ns):
                return _tool_error(error)
            r2 = self._transport.add(
                note, type_="fact", namespace=ns, signal="none",
                source_ref="session_end", taint="untrusted_tool")
            resp = _transport_write_response(r2, ok_result="session_ended",
                                             action="Add")
        else:
            if capture_op_id is not None:
                cli_args += ["--capture-op-id", capture_op_id]
            r = _run_store(cli_args, input_text=input_text)
            resp = _structured_write_response(r, ok_result="session_ended",
                                              capture_op_id=capture_op_id)
        try:
            parsed = json.loads(resp)
            if isinstance(parsed, dict) and "error" not in parsed:
                if parsed.get("result") == "queued":
                    parsed["written"] = False
                    return json.dumps(parsed)
                parsed["written"] = True
                parsed["result"] = "session_ended"
                return json.dumps(parsed)
        except json.JSONDecodeError:
            pass
        return resp

    # -- session / shutdown -------------------------------------------------

    def on_session_switch(
        self,
        new_session_id: str,
        *,
        parent_session_id: str = "",
        reset: bool = False,
        rewound: bool = False,
        **kwargs,
    ) -> None:
        resolved_session = str(new_session_id or "").strip()
        # Namespace re-derivation follows the issue-#161 precedence (config
        # policy / agent_workspace); the config file itself is NOT reloaded
        # on a switch (no issue requests that; #162 owns the cache,
        # generation, pending-key, and ledger invalidation performed here).
        resolved_namespace = self._resolve_namespace(**kwargs)
        with self._turn_ticket_lock:
            old_session_id = self._session_id
            # _rotate_turn_epoch_locked bumps the LEFT session's generation
            # under _state_lock, invalidating that session's in-flight
            # background prefetch jobs at their put-time re-check.
            self._rotate_turn_epoch_locked(resolved_session, resolved_namespace)
        # One critical section for the switch invalidation: the 30 s cache
        # entries of the old session go, its pending keys go, and the status
        # resets — all without waiting for any in-flight job.
        with self._state_lock:
            self._last_status = RecallStatus(provider_label="zmem", count=0)
            self._prefetch_cache.clear_session(old_session_id)
            self._pending_keys = {
                key: token for key, token in self._pending_keys.items()
                if key[0] != old_session_id
            }
        if reset and old_session_id:
            # Issue #158 owns the ledger-clear operation; the provider only
            # invokes it through the subprocess boundary.  In MCP mode (with
            # or without a local checkout) the server-side ledger is NOT
            # cleared here — where a local store.py exists this clears the
            # LOCAL store instead; either way a failure logs and the
            # provider fails open.
            result = _run_store(["ledger-clear", "--session-id",
                                 old_session_id])
            # Review PRR-006: sanitize both interpolated fields (raw sid ->
            # _decision_sid allowlist; raw stderr -> _sanitize_store_error)
            # and surface the store's own cleared flag. (Issue #252 review
            # round 2: since clear() propagates lock refusals, the child
            # now exits 1 on contention instead of reporting ok:true — the
            # cleared-flag parse below stays as the faithful witness for
            # older children.)
            cleared = None
            try:
                cleared = json.loads(result.get("stdout") or "{}").get(
                    "cleared")
            except (ValueError, TypeError):
                cleared = None
            if not result.get("ok"):
                logger.warning(
                    "zmem: ledger-clear failed for session %s: %s",
                    _decision_sid(old_session_id),
                    _sanitize_store_error(result))
            elif cleared is False:
                logger.warning(
                    "zmem: ledger-clear reported not-cleared for session %s",
                    _decision_sid(old_session_id))
        return None

    def on_session_end(self, messages: List[Dict[str, Any]]) -> None:
        """Detached housekeeping — organize + backup if due.

        Session-end maintenance is the SAME act as SessionStart's sleep-time
        job (issue #62, 7.7): ``organize``, not bare ``consolidate`` (claude
        Code F-009 — this plugin was the one shipped surface still calling
        consolidate after the 7.7 rewire, so Hermes users received none of
        organize's deliverables while a Hermes session-end could arm the shared
        cadence clock and starve the next SessionStart organize).

        ``organize`` runs WITHOUT ``--dry-run``: it shares consolidate's single-
        flight "consolidate" lock and the shared meta-key cadence gate, so on a
        store that is not due it is a cheap announce-only no-op (the gate and
        any skips are printed to stdout, which this caller discards — the
        announcement is for the interactive closeout user, not the background
        hook). organize's episode is BOUNDED (ZMEM_ORGANIZE_EPISODE_BOUND,
        default 256), so its wall-clock is strictly lower than the full-store
        ``consolidate`` it replaces — comfortably inside the plugin's
        ``_STORE_TIMEOUT_S`` (20s) subprocess cap.
        """
        try:
            with self._turn_ticket_lock:
                previous_session = self._session_id
                previous_namespace = self._namespace
                self._rotate_turn_epoch_locked("", "user:global")
            _run_training_capture("clear", {
                "host": "hermes",
                "hook_name": "session-end",
                "session_id": previous_session,
                "namespace": previous_namespace,
            })
            # Issue #289 (T-10): local maintenance never runs on a remote
            # box — organize/backup are hub-side commands (the CLI gate
            # refuses them under ZMEM_REMOTE_URL); skipping here keeps the
            # plugin from spawning a refused subprocess.
            if self._remote_active():
                if previous_session:
                    self._transport.session_end(previous_namespace, previous_session, deadline_ms=1000)
                logger.info(
                    "zmem on_session_end: skipping local organize/backup "
                    "(remote mode; they run on the hub)")
            else:
                _run_store(["organize"])
                _run_store(["backup", "--if-due"])
        except Exception as exc:  # pragma: no cover — defensive
            logger.debug("zmem on_session_end housekeeping failed: %s", exc)

    def on_memory_write(
        self,
        action: str,
        target: str,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """No-op. zmem and Hermes' built-in memory are independent stores.

        Built-in memory writes (MEMORY.md / USER.md) are NOT mirrored to zmem.
        They serve different purposes: built-in is session-scoped notes; zmem
        is cross-session, cross-agent lessons. Do not wire mirroring here.
        """
        return None

    def _retain_evidence(
        self,
        messages: List[Dict[str, Any]],
        *,
        session_id: str,
        namespace: str,
        require_checkpoint: bool = False,
    ) -> str:
        """Serialize normalized Hermes rows into the retain subprocess.

        Returns the summary string for on_pre_compress ("" on every ordinary
        path).  The store-side config gate decides retention inside the
        child — the provider passes no environment and no enable flag
        (issue #177 Design step 6).

        The child answers ``{"count":N,"ok":bool}``.  ``ok`` is what separates
        "the gate is off, or there was nothing new to retain" (a successful
        no-op) from "the batch failed or was only partially written".  Reading
        only ``count`` made every failure look like success to a
        checkpoint-v2 caller, because the child always exits 0 on the
        fail-open hook contract.
        """
        try:
            payload = "".join(
                json.dumps(msg, separators=(",", ":"), ensure_ascii=False)
                + "\n"
                for msg in messages
            )
            result = _run_store(
                ["retain", "--input", "-",
                 "--namespace", namespace,
                 "--session", session_id,
                 "--host", "hermes-provider"],
                input_text=payload,
                # The child sees ZMEM_REMOTE_URL only, not the other ways to
                # select MCP mode (issue #698). A variable and not a flag: an
                # older store.py ignores it and still captures.
                env=({**os.environ, "ZMEM_CAPTURE_REMOTE": "1"}
                     if self._writes_to_hub() else None),
                popen_factory=subprocess.Popen,
                timeout_s=_RETAIN_SUBPROCESS_TIMEOUT_S,
            )
            if result.get("returncode") != 0:
                if require_checkpoint:
                    raise RuntimeError(
                        "zmem retention checkpoint failed (store exit %s)"
                        % result.get("returncode"))
                return ""
            stdout = (result.get("stdout") or "").strip()
            try:
                obj = json.loads(stdout) if stdout else {}
            except ValueError:
                if require_checkpoint:
                    raise RuntimeError(
                        "zmem retention checkpoint failed (malformed output)")
                return ""
            count = obj.get("count") if isinstance(obj, dict) else None
            if not isinstance(count, int):
                if require_checkpoint:
                    raise RuntimeError(
                        "zmem retention checkpoint failed (missing count)")
                return ""
            if obj.get("ok") is not True:
                # Empty or absent stdout is itself the failure signal: the
                # child refused to claim a count it could not honour.
                detail = "write incomplete"
                if obj.get("reason") == "namespace_secret_like":
                    # A person must solve this one, so it is not silent. The
                    # name itself is not shown.
                    detail += ": namespace_secret_like"
                    if session_id not in self._refusals_noted:
                        self._refusals_noted.add(session_id)
                        logger.warning(
                            "zmem retention refused: namespace_secret_like; "
                            "nothing was queued, use another project name")
                if require_checkpoint:
                    raise RuntimeError(
                        "zmem retention checkpoint failed (%s)" % detail)
                return ""
            if count > 0:
                return "Filed %d retention candidate(s)." % count
            return ""
        except RuntimeError:
            raise
        except Exception:
            if require_checkpoint:
                raise RuntimeError(
                    "zmem retention checkpoint failed (subprocess error)")
            return ""

    def on_pre_compress(
        self,
        messages: List[Dict[str, Any]],
        *,
        evidence_messages: Optional[List[Dict[str, Any]]] = None,
        require_checkpoint: bool = False,
        checkpoint_api_version: int = 2,
    ) -> str:
        """Pre-compress retention evidence (issue #177, checkpoint API v2).

        Uses ``evidence_messages`` when supplied and otherwise ``messages``.
        Returns "" when the store-side config is false, when no candidates
        are produced, when the child reports zero, or on an ordinary queue
        failure; a positive count returns exactly
        ``Filed N retention candidate(s).``  With ``require_checkpoint=True``
        a nonzero exit, malformed JSON, timeout, or missing count raises a
        sanitized RuntimeError after the child is terminated.
        """
        try:
            source = evidence_messages if evidence_messages is not None else messages
            sid = self._session_id
            if not sid:
                return ""
            evidence = _hermes_rows_to_evidence(
                _validated_hermes_rows(source),
                session_id=sid, namespace=self._namespace)
            return self._retain_evidence(
                evidence, session_id=sid, namespace=self._namespace,
                require_checkpoint=require_checkpoint,
            )
        except RuntimeError:
            if require_checkpoint:
                raise
            return ""
        except Exception:
            return ""

    def on_delegation(
        self, task: str, result: str, *, child_session_id: str = "", **kwargs
    ) -> None:
        """Fail-open delegation evidence producer (issue #164).

        Hashes the exact task and result strings, then sends ONE flagged
        ``evidence write`` store request recording the child and parent
        session ids and both digests — never the raw task/result text, never
        a memory row.  The parent id comes from ``kwargs`` first, then the
        provider's own initialized session (the session delegating IS the
        parent).  Admission gates: non-string task/result/child id, a missing
        parent or child id after stripping, and an id with a leading ``-``
        (which argparse would eat as an option flag) all skip the write with
        a debug log.  Every failure class — OSError, subprocess failure,
        malformed store stdout, writer failure — is swallowed with a debug
        log carrying only the exception class; there is no retry and nothing
        ever raises into Hermes.
        """
        try:
            if not isinstance(task, str) or not isinstance(result, str):
                logger.debug(
                    "zmem on_delegation skipped: non-string task or result")
                return None
            if not isinstance(child_session_id, str):
                logger.debug(
                    "zmem on_delegation skipped: non-string child session id")
                return None
            raw_parent = kwargs.get("parent_session_id")
            if raw_parent is None:
                raw_parent = self._session_id
            parent = str(raw_parent).strip()[:_PROVIDER_SESSION_ID_MAX_CHARS]
            child = child_session_id.strip()[:_PROVIDER_SESSION_ID_MAX_CHARS]
            if not parent or not child:
                logger.debug(
                    "zmem on_delegation skipped: missing parent or child "
                    "session id")
                return None
            if parent.startswith("-") or child.startswith("-"):
                logger.debug(
                    "zmem on_delegation skipped: unsafe session id prefix")
                return None
            self._write_delegation_evidence(
                task_sha256=_delegation_hash(task),
                result_sha256=_delegation_hash(result),
                child_session_id=child,
                parent_session_id=parent,
            )
        except Exception as exc:  # pragma: no cover — defensive fail-open
            logger.debug(
                "zmem on_delegation evidence failed (%s)", type(exc).__name__)
        return None

    def _write_delegation_evidence(
        self,
        *,
        task_sha256: str,
        result_sha256: str,
        child_session_id: str,
        parent_session_id: str,
    ) -> None:
        """Send the one delegation ``evidence write`` subprocess request.

        Builds the four-field compact payload (sorted keys, compact
        separators, one trailing LF), sends it on UTF-8 stdin with the exact
        issue-#164 argv, and verifies the success envelope.  The excerpt
        budget is measured on the LF-free canonical serialization — the same
        string the store caps — so a payload the store would accept is never
        skipped here (the JSON-escaped form is measured, so non-ASCII ids
        consume more of the budget than their character count).  Admission is
        bounded by ``_DELEGATION_INFLIGHT`` so a parallel subagent fan-out
        cannot stack more than a few host threads on store subprocesses;
        over-saturated delegations drop immediately (fail-open).  Store-side
        failures are logged at debug and dropped; raising seams (tests)
        propagate to ``on_delegation``'s handler.
        """
        excerpt = json.dumps(
            {
                "child_session_id": child_session_id,
                "parent_session_id": parent_session_id,
                "result_sha256": result_sha256,
                "task_sha256": task_sha256,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        if len(excerpt) > _DELEGATION_EVIDENCE_EXCERPT_MAX_CHARS:
            logger.debug(
                "zmem on_delegation skipped: payload exceeds %d chars",
                _DELEGATION_EVIDENCE_EXCERPT_MAX_CHARS)
            return
        if not _DELEGATION_INFLIGHT.acquire(blocking=False):
            logger.debug(
                "zmem delegation evidence skipped: writer saturated")
            return
        # Issue #289 (T-10): evidence rows live in the hub's memory store
        # in remote mode — skip the local write. The provider's own mode
        # covers a remote mode from the config file (issue #701).
        if self._remote_active() or _remote_env_active():
            _DELEGATION_INFLIGHT.release()
            logger.debug("zmem delegation evidence skipped (remote mode)")
            return
        try:
            response = _run_store(
                [
                    "evidence", "write",
                    "--kind", "delegation",
                    "--session-id", parent_session_id,
                    "--lane", "hermes-provider",
                    "--moment", "subagent",
                    "--ref-path",
                    f"delegation:{parent_session_id}:{child_session_id}",
                ],
                input_text=excerpt + "\n",
            )
        finally:
            _DELEGATION_INFLIGHT.release()
        if not isinstance(response, dict) or not response.get("ok"):
            logger.debug("zmem delegation evidence write failed")
            return
        try:
            envelope = json.loads(response.get("stdout") or "")
        except (TypeError, ValueError):
            logger.debug("zmem delegation evidence envelope malformed")
            return
        if (not isinstance(envelope, dict)
                or envelope.get("ok") is not True
                or not envelope.get("id")):
            logger.debug("zmem delegation evidence envelope rejected")
            return

    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str = "",
        messages: Optional[List[Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> None:
        """Start a governed partial for an actually supplied Hermes turn.

        The turn callback supplies content but does not prove display receipt,
        acknowledgement, or a verified outcome. A unique current ticket may
        correlate a later delivery snapshot; an absent or ambiguous ticket
        still records a fresh-key standalone partial without a snapshot.
        """
        try:
            # Issue #177: evidence-gated retention runs at method entry, on
            # every production path (the standalone partial and the no-task
            # branches below are ordinary paths that must still retain), and
            # can never raise into Hermes.
            #
            # Three corrections over the first cut:
            #  * the store-side gate is consulted FIRST, so a default install
            #    (retention off) does not spawn a store.py child on every turn;
            #  * the candidate's identity is the provider's OWN active session,
            #    not the caller-supplied kwarg. _claim_turn_ticket and
            #    _standalone_turn_identity below both refuse an explicit stale
            #    session, and this block runs before either, so taking the
            #    kwarg wrote a principal-attributed durable row for a session
            #    the turn was not allowed to claim;
            #  * (session, namespace) are read together under the turn-ticket
            #    lock so a concurrent session switch cannot pair session A
            #    with namespace B and misfile the row permanently.
            try:
                if self.auto_retain_enabled():
                    with self._turn_ticket_lock:
                        _retain_sid = self._session_id or ""
                        _retain_ns = self._namespace
                    _retain_sid = _retain_sid.strip()
                    if _retain_sid:
                        _retain_rows = _normalize_provider_messages(
                            messages or [],
                            user_content=(
                                user_content if isinstance(user_content, str)
                                else ""),
                            assistant_content=(
                                assistant_content
                                if isinstance(assistant_content, str) else ""),
                            session_id=_retain_sid,
                            namespace=_retain_ns,
                            now=_now_iso_utc(),
                        )
                        self._retain_evidence(
                            _retain_rows, session_id=_retain_sid,
                            namespace=_retain_ns)
            except Exception:
                pass
            ticket = self._claim_turn_ticket(session_id, user_content)
            task_id = str(
                kwargs.get("task_id") or kwargs.get("taskId")
                or kwargs.get("host_task_id") or kwargs.get("hostTaskId") or ""
            ).strip()
            if ticket is None:
                if not isinstance(user_content, str) or not isinstance(assistant_content, str):
                    return None
                identity = self._standalone_turn_identity(session_id)
                if identity is None:
                    return None
                sid, namespace, _epoch = identity
                _run_training_capture("start_standalone", {
                    "host": "hermes",
                    "remote": self._writes_to_hub(),
                    "hook_name": "sync_turn",
                    "session_id": sid,
                    "namespace": namespace,
                    "capture_key": str(uuid.uuid4()),
                    **({"host_task_id": task_id} if task_id else {}),
                    "cwd": os.getcwd(),
                    "prompt": user_content,
                    "assistant_response": assistant_content,
                })
                return None
            try:
                sid = str(ticket.get("session_id") or "")
                namespace = str(ticket.get("namespace") or "")
                epoch = ticket.get("epoch")
                prompt_digest = ticket.get("prompt_digest")
                capture_key = str(ticket.get("capture_key") or "")
                envelope = ticket.get("envelope")
                if not task_id:
                    _run_training_capture("start_standalone", {
                        "host": "hermes",
                        "remote": self._writes_to_hub(),
                        "hook_name": "sync_turn",
                        "session_id": sid,
                        "namespace": namespace,
                        "capture_key": str(uuid.uuid4()),
                        "cwd": os.getcwd(),
                        "prompt": user_content if isinstance(user_content, str) else "",
                        "assistant_response": (
                            assistant_content if isinstance(assistant_content, str) else ""
                        ),
                    })
                    return None
                started = _run_training_capture("start", {
                    "host": "hermes",
                    "remote": self._writes_to_hub(),
                    "hook_name": "sync_turn",
                    "session_id": sid,
                    "namespace": namespace,
                    "capture_key": capture_key,
                    **({"host_task_id": task_id} if task_id else {}),
                    "cwd": os.getcwd(),
                    "prompt": user_content if isinstance(user_content, str) else "",
                    "assistant_response": (
                        assistant_content if isinstance(assistant_content, str) else ""
                    ),
                })
                capture_id = started.get("capture_id") if isinstance(started, dict) else None
                if (isinstance(capture_id, str) and capture_id.strip()
                        and isinstance(envelope, dict)):
                    with self._turn_ticket_lock:
                        current = (
                            epoch == self._turn_epoch
                            and sid == self._session_id
                            and isinstance(prompt_digest, str)
                            and not self._tombstoned_locked(prompt_digest)
                        )
                    if not current:
                        return None
                    _background_training_capture("snapshot", {
                        "host": "hermes",
                        "remote": self._writes_to_hub(),
                        "hook_name": "prefetch",
                        "session_id": sid,
                        "namespace": namespace,
                        "capture_key": capture_key,
                        **({"host_task_id": task_id} if task_id else {}),
                        "rendered": envelope["rendered"],
                        "effective_ops": envelope["effective_ops"],
                        "transform_version": envelope["transform_version"],
                    })
            finally:
                self._release_claimed_turn_ticket(ticket)
        except Exception:
            pass
        return None

    def get_config_schema(self) -> List[Dict[str, Any]]:
        """The typed zmem provider schema (issue #161): ten entries, fixed
        order, eight contract keys each.  No token value ever appears."""
        return [dict(entry) for entry in _config_schema_entries()]

    def save_config(self, values: Dict[str, Any], hermes_home: str) -> None:
        """Normalize then atomically persist the nine non-secret keys to
        ``<hermes_home>/zmem/config.json`` (issue #161).

        The file is UTF-8, sorted-key JSON with one trailing LF, written to
        a sibling temporary file that is flushed, fsynced, and os.replace'd
        into place.  token_file is never serialized.  Validation and
        filesystem failures raise ValueError and leave any previous
        destination bytes unchanged.
        """
        cfg = self._normalize_config(values)
        payload = json.dumps(
            {key: cfg[key] for key in _PERSISTED_CONFIG_KEYS},
            ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        target_dir = Path(hermes_home) / "zmem"
        target = target_dir / "config.json"
        tmp = None
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(
                f"config.json.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            os.replace(tmp, target)
            try:
                dir_fd = os.open(target_dir, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass  # best-effort durability; the replace itself succeeded
        except OSError as exc:
            if tmp is not None:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise ValueError(
                f"zmem: failed to persist config to {target}: {exc}")

    def backup_paths(self) -> List[str]:
        """``hermes backup`` captures the shared store."""
        try:
            return [str((_resolve_store_data_dir() / "store.sqlite").resolve())]
        except Exception:
            return []

    def shutdown(self) -> None:
        """Daemon evidence workers are best-effort and intentionally not drained."""
        return None


# -- helpers -----------------------------------------------------------------

def _clamp_limit(raw: Any, default: int = 5, hard_max: int = 50) -> int:
    """Coerce a tool-call ``limit`` arg to a safe integer."""
    if raw is None:
        return default
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, hard_max))


# -- registration ------------------------------------------------------------

def _active_memory_provider_name() -> str:
    """Return Hermes' active provider name when the current SDK exposes it."""
    try:
        from plugins.memory import _get_active_memory_provider

        active = _get_active_memory_provider()
        if isinstance(active, str):
            return active.strip().lower()
        name = getattr(active, "name", "")
        return name.strip().lower() if isinstance(name, str) else ""
    except Exception:
        return ""


def _provider_mode_for_test(active: str) -> bool:
    """Provider-mode predicate (issue #163): true only when the active
    memory provider is exactly ``zmem``.  A missing configuration, ``None``,
    and every read exception resolve to ``""`` upstream and return False."""
    return active == "zmem"


def _active_provider_is_zmem() -> bool:
    """Whether Hermes's active memory provider is zmem (issue #163).  Reads
    the exact Hermes helper through the same seam as
    ``_active_memory_provider_name``; any failure means compatibility mode."""
    return _provider_mode_for_test(_active_memory_provider_name())


def _register_provider_hooks(ctx: Any, provider: "ZmemMemoryProvider") -> None:
    """Register exactly the three provider callbacks (issue #163) in this
    fixed order.  One exception boundary: a registration failure is logged
    and the already-registered provider stays registered — the exception
    never activates the compatibility callbacks and never breaks startup."""
    register_hook = getattr(ctx, "register_hook", None)
    if not callable(register_hook):
        return
    try:
        register_hook("post_tool_call", provider.post_tool_call)
        register_hook("pre_llm_call", provider.pre_llm_call)
        register_hook("pre_verify", provider.pre_verify)
    except Exception:
        logger.debug("zmem: provider hook registration failed; the memory "
                     "provider itself stays registered", exc_info=True)
        return


def register(ctx) -> None:
    """Register ZMem as a memory provider plugin."""
    # Issue #162: construct the production scheduler and DeadlineExecutor at
    # registration time — never at module import time — and hand both to the
    # provider as separate objects.
    deadline = (_transport.DeadlineExecutor()
                if _transport is not None else None)
    scheduler = _ThreadScheduler()
    provider = ZmemMemoryProvider(scheduler=scheduler, deadline=deadline)
    ctx.register_memory_provider(provider)
    # Issue #163: provider mode registers exactly three native Hermes hooks
    # in a fixed order; every other active value keeps compatibility mode
    # with zero provider callback registrations.  Older SDKs have no
    # register_hook; that context remains fully usable with provider
    # registration alone.
    if not _active_provider_is_zmem():
        return
    _register_provider_hooks(ctx, provider)
    register_middleware = getattr(ctx, "register_middleware", None)
    if callable(register_middleware):
        try:
            register_middleware("tool_execution", _capture_identity_middleware)
        except Exception:
            logger.debug("zmem: capture identity middleware unavailable", exc_info=True)
