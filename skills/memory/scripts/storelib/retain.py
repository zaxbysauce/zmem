"""Evidence-gated automatic retention (issue #177, Workstream K PR 6).

The SOLE automatic extractor.  It consumes normalized evidence rows and
writes REVIEW-QUEUE CANDIDATES only — never a memory row, never a store
write, never a ``valid_until`` mutation.  Everything durable stays behind
the review queue sidecar (``correction_queue``), exactly like the manual
capture path, and the whole surface is disabled unless the store-side
``auto_retain`` config gate or the ``ZMEM_AUTO_RETAIN`` override enables it.

Boundary rules pinned by tests/test_auto_retain.py::ProcessBoundaryTest:
this module is store-side; hooks and providers reach it only through the
``store.py retain`` / ``store.py retain-adapt`` subprocesses.
"""

from __future__ import annotations

import hashlib
import contextlib
import os
import re
import sys
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

# corrections.py / correction_queue.py / capture_quality.py live in the
# PARENT directory of storelib/ (skills/memory/scripts).  Same bootstrap
# shape as storelib/mine.py.
try:
    from corrections import (
        MIN_SHORT_CORRECTION_LENGTH as _MIN_SHORT_CORRECTION_LENGTH,
        aggregate_errors as _aggregate_errors,
        classify_error_type as _classify_error_type,
        detect_patterns as _detect_patterns,
        is_harvest_paste as _is_harvest_paste,
        assess_capture_message as _assess_capture_message,
        retain_paste_cut as _retain_paste_cut,
    )
    from correction_queue import _append_queue_locked
    from correction_queue import make_item as _make_item
    from capture_quality import strip_zmem_fence as _strip_zmem_fence
    from redaction import redact_credentials as _redact_credentials
except ImportError:  # pragma: no cover - direct-module loads in tests
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from corrections import (  # type: ignore
        MIN_SHORT_CORRECTION_LENGTH as _MIN_SHORT_CORRECTION_LENGTH,
        aggregate_errors as _aggregate_errors,
        classify_error_type as _classify_error_type,
        detect_patterns as _detect_patterns,
        is_harvest_paste as _is_harvest_paste,
        assess_capture_message as _assess_capture_message,
        retain_paste_cut as _retain_paste_cut,
    )
    from correction_queue import _append_queue_locked  # type: ignore
    from correction_queue import make_item as _make_item  # type: ignore
    from capture_quality import strip_zmem_fence as _strip_zmem_fence  # type: ignore
    from redaction import redact_credentials as _redact_credentials  # type: ignore

QueueItem = dict[str, Any]


def _append_queue(namespace, item, queue_dir=None):
    """Append while the enclosing retention batch owns the queue lock."""
    result = _append_queue_locked(namespace, item, queue_dir, allow_eviction=False)
    if not result["ok"] and result.get("reason") in ("queue_full", "queue_oversized"):
        print("[zmem] retain: candidate %s not admitted; retry after queue space is available" % item.get("id"), file=sys.stderr)
    return result["ok"]

# The closed host vocabulary (CLI --host choices and row lane stamps).
RETAIN_HOSTS = ("claude", "codex", "zcode", "deepseek",
                "hermes-provider", "hermes-compat")

# Canonical UTC timestamp shape every evidence row must carry.  Real host
# transcripts carry millisecond precision (Claude Code writes
# "2026-09-10T12:00:00.123Z"), so the fractional part is ACCEPTED on input and
# canonicalized by ``_normalize_ts`` before anything stores or sorts it.
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
_TS_CANON_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _normalize_ts(value: str) -> str | None:
    """Canonicalize a host timestamp to ``...THH:MM:SSZ`` or return None.

    Host transcripts disagree on sub-second precision, so the parser accepts a
    fractional part and truncates it.  The canonical form is what every
    downstream consumer (sorting, the queue ``_parse_iso_ts``, the stable-id
    hash) already assumes, so normalizing at the boundary keeps one shape in
    the store instead of two.
    """
    if not isinstance(value, str) or not value:
        return None
    candidate = value.strip()
    if _TS_CANON_RE.match(candidate):
        return candidate
    if not _TS_RE.match(candidate):
        return None
    return candidate[:19] + "Z"

# Decision rows only count as decisions when the normalized text carries an
# explicit rationale marker (issue #177 Design step 1).
_DECISION_MARKERS = ("because", "so that", "therefore", "rationale:", "reason:")

# Confidence for an aggregated runner-outcome row. Deliberately a fixed honest
# value: the occurrence count drives the REVIEW ORDER (review_priority), not
# how sure we are the classification is right. It sits under the 0.6 threshold
# that `clear_queue(drop_stale=True)` uses, so a low-signal outcome can age out
# instead of being immortalized by an ordering weight.
_OUTCOME_CONFIDENCE = 0.55
# Newest evidence ids an outcome item carries.
_OUTCOME_EVIDENCE_MAX = 20


def _warn(message: str) -> None:
    """One sanitized stderr line, LF-only bytes on real pipes (with a text
    fallback for in-process redirected streams)."""
    line = "[zmem] retain: %s\n" % message
    buf = getattr(sys.stderr, "buffer", None)
    if buf is not None:
        buf.write(line.encode("utf-8"))
        buf.flush()
    else:
        sys.stderr.write(line)


def _stable_id(namespace: str, session: str, cls: str, text: str,
               evidence_ids: list[str]) -> str:
    payload = "\0".join(
        [namespace, session, cls, text, "\0".join(sorted(evidence_ids))]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _retain_hash(namespace: str, text: str, earliest_ts: str) -> str:
    payload = "\0".join([namespace, text, earliest_ts])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _correction_values(
    text: str, classification: tuple[str | None, str, float, str, int] | None = None,
) -> tuple[str, float, str, int] | None:
    """Classifier values for a correction row, pre-boost and FP-gated.

    The unpadded classification is authoritative for the decision, including
    the ``$``-anchored false-positive suppression. When it says "auto", values
    re-derived from a length-neutralized copy (padded with trailing spaces
    up to MIN_SHORT_CORRECTION_LENGTH when shorter): the capture path's
    short-message boost (+0.10) is a live-conversation heuristic that the
    frozen fixture contract deliberately does not apply to normalized
    evidence rows, and padding lands in the neutral band so no >150/>300
    reduction fires either.  patterns/sentiment are identical across both
    calls for every text the unpadded call accepts.
    """
    if classification is None:
        classification = _detect_patterns(text)
    type_, patterns, confidence, sentiment, decay = classification
    if type_ != "auto":
        return None
    if len(text) < _MIN_SHORT_CORRECTION_LENGTH:
        padded = text + " " * (_MIN_SHORT_CORRECTION_LENGTH - len(text))
        _, p2, c2, s2, d2 = _detect_patterns(padded, include_positive=False)
        return (p2 or patterns, c2, s2, d2)
    return (patterns, confidence, sentiment, decay)


def _normalize_text(text: str) -> str:
    return " ".join(str(text).split())


def _flatten_content(content: Any) -> Any:
    """Flatten a Claude transcript ``message.content`` to plain text.

    Real Claude Code user turns carry either a bare string or a list of
    content blocks; only the string form was accepted before, so every
    block-form turn was dropped.  Non-text blocks (tool_result, image) are
    skipped exactly as the live capture path's ``should_include_message``
    filters them downstream.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text")
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        return "\n".join(part for part in parts if part)
    return content


def _has_decision_marker(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in _DECISION_MARKERS)


def is_evidence_row(row: Any) -> bool:
    """True when a normalized row carries every field the extractor reads."""
    return (isinstance(row, dict)
            and all(isinstance(row.get(k), str) and row[k] for k in
                    ("evidence_id", "text", "timestamp", "session",
                     "namespace", "host"))
            and _normalize_ts(row["timestamp"]) is not None)


def extract_candidates(evidence_rows: Iterable[dict[str, Any]]) -> list[QueueItem]:
    """Classify normalized evidence rows into review-queue candidates.

    Invalid rows are skipped with one sanitized debug message each.  The
    returned list is sorted by ``(timestamp, id)`` and never contains a
    memory write, a store handle, or untrusted-fence content.
    """
    runners: list[dict[str, Any]] = []
    staged: list[QueueItem] = []

    for index, row in enumerate(evidence_rows or []):
        if not is_evidence_row(row):
            _warn("skipped invalid evidence row (index %d)" % index)
            continue
        evidence_id = row.get("evidence_id")
        text_raw = row.get("text")
        timestamp = row.get("timestamp")
        session = row.get("session")
        namespace = row.get("namespace")
        host = row.get("host")
        kind = row.get("kind")
        timestamp = _normalize_ts(timestamp)

        # Mask before the lines are joined and the text is cut: some rules need
        # the start of a line or a whole key block (issue #758). make_item
        # applies the rules for a plain run, which need the joined text.
        source, masked = _redact_credentials(_strip_zmem_fence(text_raw))
        assessment = _assess_capture_message(source, trim_paste=True)
        text = _normalize_text(assessment.text)
        if assessment.refusal or not text:
            continue
        # Issue #247 parity (PR #407 review PRR-003): the auto-retain lane
        # queues correction candidates exactly like the manual hook lane, so
        # a pasted harvest block must be gated here too — otherwise the same
        # multi-KB paste re-enters the queue through this lane.
        if _is_harvest_paste(_normalize_text(source)):
            continue

        cls: str | None = None
        legacy: tuple[str, str, float, str, int] | None = None
        evidence_ids = [evidence_id]

        if (isinstance(row.get("runner_error"), str) and row["runner_error"]
                and (kind == "runner" or kind is None or kind == "user"
                     or kind == "tool")):
            # Runner-signalled outcome: the non-empty runner_error IS the
            # signal.  Hand-fed CLI rows may carry kind="runner" (the
            # session-a fixture shape); every wired lane normalizes tool
            # rows with runner_error and NO kind field, so the branch keys
            # on the signal itself (final-critic R1).
            error_type, guideline = _classify_error_type(row["runner_error"])
            if error_type:
                runners.append({
                    "error_type": error_type,
                    "content": text,
                    "project_folder": session + ":" + namespace + ":" + host,
                    "suggested_guideline": guideline,
                    "session": session,
                    "namespace": namespace,
                    "host": host,
                    "evidence_id": evidence_id,
                    "timestamp": timestamp,
                })
            continue

        decision_text = text
        cut = _retain_paste_cut(source, assessment.text)
        if cut is not None:
            completed, sentence, own_text = cut
            if not completed or kind == "explicit" or assessment.pattern[0] == "explicit":
                continue
            assessment = _assess_capture_message(sentence)
            if assessment.refusal or assessment.pattern[0] == "explicit":
                continue
            text = _normalize_text(completed)
            decision_text = _normalize_text(own_text)

        detected_type = assessment.pattern[0]
        if detected_type == "explicit" or (kind == "explicit" and assessment.pattern_text == source):
            # Keep the explicit tag of a hand-fed row when no source text was excluded.
            cls = "explicit"
            legacy = ("lesson", "remember:", 0.90, "correction", 120)
        elif kind == "decision" and _has_decision_marker(decision_text):
            cls = "decision"
            legacy = ("decision", "decision", 0.70, "correction", 90)
        else:
            values = _correction_values(assessment.pattern_text, assessment.pattern)
            if values is not None:
                cls = "correction"
                legacy = ("constraint", values[0], values[1], values[2], values[3])

        if cls is None or legacy is None:
            continue

        item = _build_item(
            cls=cls, legacy=legacy, text=text, evidence_ids=evidence_ids,
            timestamp=timestamp, session=session, namespace=namespace,
            host=host,
        )
        if masked:
            # make_item sees only the masked text, so it cannot always tell.
            item["secret_warning"] = True
            item["_message_secret_checked"] = True
        staged.append(item)

    for group in _aggregate_errors(runners, min_occurrences=2):
        error_type = group["error_type"]
        members = [r for r in runners if r["error_type"] == error_type
                   and r["project_folder"] == group["project_folder"]]
        earliest = min(m["timestamp"] for m in members)
        newest = sorted(members, key=lambda m: m["timestamp"])
        ids = sorted({m["evidence_id"]
                      for m in newest[-_OUTCOME_EVIDENCE_MAX:]})
        message = str(group.get("suggested_guideline") or error_type)
        item = _build_item(
            cls="outcome",
            # `review_priority` is an ORDERING weight (corrections.py names it
            # that way precisely so the two are never confused, and the
            # closeout rubric says it "must not become the row's confidence").
            # It is carried as its own provenance field; `confidence` gets a
            # fixed honest value instead of a number that grows with the
            # occurrence count and silently exempts the row from the
            # `confidence < 0.6` stale prune.
            legacy=("lesson", error_type, _OUTCOME_CONFIDENCE,
                    "correction", 90),
            text=message, evidence_ids=ids, timestamp=earliest,
            session=members[0]["session"], namespace=members[0]["namespace"],
            host=members[0]["host"],
        )
        item["review_priority"] = float(group["review_priority"])
        item["occurrences"] = int(group["count"])
        staged.append(item)

    staged.sort(key=lambda item: (item["timestamp"], item["id"]))
    return staged


def _build_item(*, cls: str, legacy: tuple[str, str, float, str, int],
                text: str, evidence_ids: list[str], timestamp: str,
                session: str, namespace: str, host: str) -> QueueItem:
    type_, patterns, confidence, sentiment, decay_days = legacy
    item = _make_item(
        message=text,
        type_=type_,
        patterns=patterns,
        confidence=confidence,
        sentiment=sentiment,
        decay_days=decay_days,
        session=session,
        namespace=namespace,
        host=host,
        capture_mode="auto",
    )
    # Digest the text that was actually PERSISTED.  make_item(capture_mode=
    # "auto") redacts `message` when it finds a secret-shaped string, so
    # hashing the pre-redaction text stored a verifiable commitment to the
    # secret right beside the redaction that was meant to remove it.
    stored = item.get("message")
    stored_text = stored if isinstance(stored, str) else text
    # Replace the random uuid with the stable key and make_item's wall-clock
    # timestamp with the earliest normalized evidence timestamp, then add the
    # retention provenance fields (issue #177 Design step 2).
    # An outcome group grows with new errors and shrinks with the host's
    # window, so its identity is the message alone; otherwise every change
    # queued it again, reviewed or not.
    item["id"] = _stable_id(namespace, session, cls, stored_text,
                            [] if cls == "outcome" else evidence_ids)
    item["timestamp"] = timestamp
    item["evidence_timestamp"] = timestamp
    item["class"] = cls
    item["evidence_ids"] = list(evidence_ids)
    item["signal"] = "none"
    item["retain_hash"] = _retain_hash(namespace, stored_text, timestamp)
    return item


def _retention_enabled(*, environ: Mapping[str, str] | None = None,
                       config: Mapping[str, Any] | None = None) -> bool:
    """The single store-side retention gate.

    ``ZMEM_AUTO_RETAIN`` semantics (issue #177 Design step 3): unset (or
    empty) uses the config value; exact ``0`` forces off; exact ``1`` forces
    on; any other non-empty value raises ValueError (the CLI maps that to
    the invalid-override output).
    """
    if config is None:
        from storelib.config import load_config

        config = load_config()
    env = os.environ if environ is None else environ
    raw = env.get("ZMEM_AUTO_RETAIN")
    if raw is None or raw == "":
        return _config_gate_value(config)
    if raw == "0":
        return False
    if raw == "1":
        return True
    raise ValueError("invalid ZMEM_AUTO_RETAIN value")


def _config_gate_value(config: Mapping[str, Any]) -> bool:
    """Read ``auto_retain`` from config.json as a STRICT boolean.

    The gate decides whether untrusted conversation text is persisted, so it
    must fail closed on anything that is not an explicit boolean.  Bare
    ``bool()`` meant a config intended to DISABLE retention — the natural
    JSON-ification ``{"auto_retain": "false"}`` or ``"0"`` — silently ENABLED
    it, while the env override three lines above rejects the same values.
    """
    if "auto_retain" not in config:
        return False
    value = config["auto_retain"]
    if isinstance(value, bool):
        return value
    _warn("ignoring non-boolean auto_retain in config.json (retention stays off)")
    return False


def _codex_user_text(message: Mapping[str, Any]) -> str:
    """The typed text of a rollout user message.

    Codex also records injected context (AGENTS.md, environment) with the user
    role. Newer rollouts label each block; unlabelled ones are recognized by
    how the injected blocks open.
    """
    meta = message.get("internal_chat_message_metadata_passthrough")
    kinds = meta.get("content_item_kinds") if isinstance(meta, dict) else None
    content = message.get("content")
    parts = []
    for i, block in enumerate(content if isinstance(content, list) else []):
        if not (isinstance(block, dict) and block.get("type") == "input_text"
                and isinstance(block.get("text"), str)):
            continue
        if isinstance(kinds, list):
            if i >= len(kinds) or kinds[i] != "user.text":
                continue
        elif block["text"].lstrip().startswith(
                ("<", "# AGENTS.md instructions")):
            continue
        parts.append(block["text"])
    return "\n".join(parts)


def _epoch_ms_ts(value: Any) -> str:
    """dsh event ``time`` (Unix epoch milliseconds) -> canonical UTC, or ""."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return ""
    try:
        return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return ""


def normalize_host_payload(payload: Iterable[dict[str, Any]], *, host: str,
                           session: str, namespace: str) -> list[dict[str, Any]]:
    """Normalize raw Claude/Codex/ZCode payload records into evidence rows.

    Each adapter maps its id field to ``evidence_id``, its content field to
    ``text``, and stamps the CLI provenance triple.  Records with missing
    required fields are skipped; a record carrying a conflicting provenance
    triple is skipped (defensive — every emitted row equals the CLI values).
    """
    rows: list[dict[str, Any]] = []
    if host in ("hermes-provider", "hermes-compat"):
        # The Hermes message schema (issue #177 Design step 4): the payload
        # is the message iterable; the shared Hermes normalizer owns the
        # role filter and id/timestamp mapping for both Hermes lanes.
        return normalize_hermes_messages(
            payload, session=session, namespace=namespace, host=host)
    for rec in payload or []:
        if not isinstance(rec, dict):
            continue
        if host == "claude":
            # Match the shape this repo's own proven Claude transcript reader
            # accepts (corrections.extract_user_messages): `isMeta` may be
            # ABSENT (it is absent in real transcripts) and `message.content`
            # may be a list of {"type":"text","text":...} blocks, not only a
            # bare string.  Requiring the literal `isMeta is False` plus a
            # string content matched only this PR's own synthetic fixture and
            # produced zero rows against a real transcript.
            content = rec.get("message", {}).get("content") if isinstance(
                rec.get("message"), dict) else None
            evidence_id, timestamp, text = (
                rec.get("uuid"), rec.get("timestamp"), _flatten_content(content),
            )
            ok = (
                rec.get("type") == "user"
                and not rec.get("isMeta", False)
                and isinstance(evidence_id, str) and evidence_id
                and isinstance(timestamp, str) and timestamp
                and isinstance(text, str) and text.strip()
            )
        elif host == "deepseek":
            # dsh session event {"type","seq","time","data"}: a user/message's
            # data IS the message; a tool/result carries data.error.
            data = rec.get("data") if isinstance(rec.get("data"), dict) \
                else {}
            message = data.get("message") if isinstance(
                data.get("message"), dict) else {}
            evidence_id = str(rec.get("seq"))
            timestamp = _epoch_ms_ts(rec.get("time"))
            runner_error = None
            if rec.get("type") == "user/message":
                src = data.get("source") if isinstance(
                    data.get("source"), dict) else {}
                if src.get("kind") != "user":
                    continue
                text = _flatten_content(
                    data.get("content", message.get("content")))
            elif rec.get("type") == "tool/result" and isinstance(
                    data.get("error"), dict):
                evidence_id = "err-%s" % evidence_id
                text = runner_error = (
                    data["error"].get("reason")
                    or data["error"].get("message")
                    or _flatten_content(message.get("content")))
            else:
                continue
            ok = (rec.get("seq") is not None and bool(timestamp)
                  and isinstance(text, str) and bool(text.strip()))
        elif host == "codex" and isinstance(rec.get("payload"), dict):
            # Real rollout line: {"timestamp","type","payload":{...}}.
            message = rec["payload"]
            if (rec.get("type") != "response_item"
                    or message.get("type") != "message"
                    or message.get("role") != "user"):
                continue
            evidence_id, timestamp = message.get("id"), rec.get("timestamp")
            text = _codex_user_text(message)
            if not text:
                continue
            if not evidence_id:  # older rollouts carry no message id
                evidence_id = "codex-" + hashlib.sha256(
                    ("%s\0%s" % (timestamp, text)).encode("utf-8")
                ).hexdigest()[:32]
            ok = (
                isinstance(evidence_id, str)
                and isinstance(timestamp, str) and timestamp
            )
        elif host == "codex":
            evidence_id, timestamp, text = (
                rec.get("id"), rec.get("timestamp"), rec.get("content"),
            )
            ok = (
                rec.get("role") == "user"
                and isinstance(evidence_id, str) and evidence_id
                and isinstance(timestamp, str) and timestamp
                and isinstance(text, str) and text
            )
        elif host == "zcode":
            evidence_id, timestamp, text = (
                rec.get("event_id"), rec.get("ts"), rec.get("text"),
            )
            ok = (
                rec.get("role") == "user"
                and isinstance(evidence_id, str) and evidence_id
                and isinstance(timestamp, str) and timestamp
                and isinstance(text, str) and text
            )
        else:
            raise ValueError("unsupported host: %s" % host)
        if not ok:
            _warn("skipped payload record (missing required fields)")
            continue
        canonical_ts = _normalize_ts(timestamp)
        if canonical_ts is None:
            _warn("skipped payload record (invalid timestamp)")
            continue
        timestamp = canonical_ts
        if any(rec.get(key) is not None and rec.get(key) != expected
               for key, expected in (("session", session),
                                     ("namespace", namespace),
                                     ("host", host))):
            _warn("skipped payload record (provenance mismatch)")
            continue
        row = {
            "evidence_id": evidence_id,
            "text": text,
            "timestamp": timestamp,
            "session": session,
            "namespace": namespace,
            "host": host,
        }
        if host == "deepseek" and runner_error:
            row["runner_error"] = runner_error
        rows.append(row)
    return rows


def normalize_hermes_messages(messages: Iterable[dict[str, Any]], *,
                              session: str, namespace: str,
                              host: str) -> list[dict[str, Any]]:
    """Normalize Hermes provider/compat messages into evidence rows.

    Schema: ``{id, timestamp, role in user|assistant|tool, content,
    isMeta: false[, runner_error on tool]}``.  Only an EXPLICIT ``isMeta:
    true`` discards a message — the field is simply absent from the real
    ``conversation_history`` entries the compat host sends, and requiring it
    to be present and boolean matched only this PR's own fixture.  ``user``
    and ``tool``-with-``runner_error`` are kept; ``assistant`` is discarded.
    """
    rows: list[dict[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        if msg.get("isMeta", False) is True:
            continue
        role = msg.get("role")
        content = msg.get("content")
        evidence_id = msg.get("id")
        timestamp = msg.get("timestamp")
        if (role not in ("user", "assistant", "tool")
                or not isinstance(content, str)
                or not isinstance(evidence_id, str) or not evidence_id
                or not isinstance(timestamp, str)):
            _warn("skipped hermes message (missing field)")
            continue
        canonical_ts = _normalize_ts(timestamp)
        if canonical_ts is None:
            _warn("skipped hermes message (invalid timestamp)")
            continue
        timestamp = canonical_ts
        row: dict[str, Any] = {
            "evidence_id": evidence_id,
            "text": content,
            "timestamp": timestamp,
            "session": session,
            "namespace": namespace,
            "host": host,
        }
        if role == "assistant":
            continue
        if role == "tool":
            runner_error = msg.get("runner_error")
            if not isinstance(runner_error, str) or not runner_error:
                continue
            row["runner_error"] = runner_error
        rows.append(row)
    return rows


def write_candidates(candidates: list[QueueItem], *, namespace: str) -> tuple[int, int, bool, int]:
    """Append NEW candidates to the review queue, once.

    Retention is the first caller of ``append_queue`` that re-runs on an
    unbounded cadence: every Stop, SessionEnd and compress re-reads the whole
    transcript and re-derives the same candidates.  ``append_queue`` is a bare
    load-append-write with no key scan, so without a guard here the queue grew
    by one full copy of the session per hook fire and the 100-item cap evicted
    real candidates.  ``_stable_id`` is deterministic for the same evidence, so
    skipping already-present ids makes the whole operation idempotent.

    The batch runs under the store's per-namespace lock (the same primitive
    ``append_queue``'s own docstring tells future callers to use) because Stop,
    SessionEnd and the Hermes background worker are concurrent writers of the
    same file.

    Returns ``(appended, landed, deferred, reviewed)``:

    * ``appended`` — how many rows this call actually wrote.
    * ``landed``   — how many of ``candidates`` are in the queue afterwards,
      counting ones an earlier run already stored.  ``landed`` is what the
      caller reports, so a re-run is a successful no-op rather than a
      "queue write failed", and a candidate the 100-item cap evicted is never
      reported as written.  A queued outcome group whose new counts could not
      be written did not land either.
    * ``deferred`` — True when a live lock holder owned the namespace and
      nothing was attempted.  That is ordinary contention, not a failure: the
      next Stop re-derives the same candidates and the id guard makes that
      safe.  Reporting it as a write failure would escalate benign contention
      into a checkpoint-v2 host abort.
    * ``reviewed`` — how many candidates were left out because the user already
      cleared them from the queue (issue #719).

    An unreadable queue or reviewed-id record writes nothing and lands nothing.
    """
    from correction_queue import (load_handled_ids,  # type: ignore
                                  load_queue_for_write, refresh_queued_locked)

    if not namespace or any(item.get("namespace") != namespace for item in candidates):
        return 0, 0, False, 0
    with _queue_write_lock(namespace) as acquired:
        if not acquired:
            return 0, 0, True, 0
        try:
            present = {row.get("id") for row in load_queue_for_write(namespace)}
            handled = load_handled_ids(namespace)
        except OSError:
            _warn("queue unreadable; nothing written")
            return 0, 0, False, 0
        total = len(candidates)
        candidates = [item for item in candidates
                      if item.get("id") in present
                      or item.get("id") not in handled]
        reviewed = total - len(candidates)
        # A queued outcome group keeps its id while it grows.
        grown = {item["id"]: item for item in candidates
                 if item.get("class") == "outcome" and item.get("id") in present}
        if not grown or refresh_queued_locked(namespace, grown):
            grown = {}
        else:
            _warn("queued outcome counts not updated")
        appended = 0
        for item in candidates:
            item_id = item.get("id")
            if isinstance(item_id, str) and item_id in present:
                continue
            if not _append_queue(namespace, item):
                break
            if isinstance(item_id, str):
                present.add(item_id)
            appended += 1
        # Re-read so a candidate the cap evicted is reported as NOT landed.
        try:
            landed_ids = {row.get("id") for row in load_queue_for_write(namespace)}
        except OSError:
            landed_ids = set()
        landed = sum(
            1 for item in candidates
            if isinstance(item.get("id"), str) and item["id"] in landed_ids
            and item["id"] not in grown
        )
        return appended, landed, False, reviewed


@contextlib.contextmanager
def _queue_write_lock(namespace: str):
    """Per-namespace exclusive lock around a batch queue write.

    ``append_queue`` is a bare load-append-write and its own docstring tells
    future callers to add a per-namespace O_EXCL lock; retention is that
    caller.  Yields False when a live holder owns the lock so the caller can
    fail open instead of writing concurrently.

    The namespace MUST be encoded before it becomes a filename: every real
    namespace contains ``:`` (``project:*`` / ``user:global``) and ``:`` is
    not a legal Windows path character, so an unencoded lock name could not be
    created or released and every write after the first was refused.
    ``encode_namespace`` is the same encoder the queue filename itself uses,
    so the two cannot drift.

    The wait is deliberately short: this runs inside a hook stage bounded to
    3s, and a long lock wait silently eats the whole budget.
    """
    from correction_queue import queue_lock
    with queue_lock(namespace) as acquired:
        yield acquired
