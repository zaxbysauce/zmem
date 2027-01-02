from __future__ import annotations

import argparse
import calendar
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
import uuid
import glob
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

try:
    from corrections import assess_capture_message as _assess_capture_message
    from corrections import detect_patterns as _detect_patterns
    from corrections import extract_user_messages as _extract_user_messages
    from corrections import classify_error_type as _classify_error_type
    from corrections import aggregate_errors as _aggregate_errors
    from corrections import SAMPLE_EXTRACT_LIMIT as _SAMPLE_EXTRACT_LIMIT
except ImportError:
    sys.path.insert(0, os.path.dirname(__file__))
    from corrections import assess_capture_message as _assess_capture_message  # type: ignore
    from corrections import detect_patterns as _detect_patterns  # type: ignore
    from corrections import extract_user_messages as _extract_user_messages  # type: ignore
    from corrections import classify_error_type as _classify_error_type  # type: ignore
    from corrections import aggregate_errors as _aggregate_errors  # type: ignore
    from corrections import SAMPLE_EXTRACT_LIMIT as _SAMPLE_EXTRACT_LIMIT  # type: ignore

# Deliberately NOT in the corrections try-block above: a broken
# capture_quality must degrade only the signals walker (to an empty map,
# via the None fallback below) instead of failing the whole mine module —
# which would take every store.py subcommand down with it (review PRR-011).
# Exception (not just ImportError) matches the base lazy-import guard's
# containment: a syntactically-broken capture_quality must degrade the
# same way, not kill the CLI.
try:
    from capture_quality import classify_failure as _classify_failure
    from capture_quality import infer_signal as _infer_signal
    from capture_quality import MAX_COMMAND_CHARS
except Exception:
    try:
        sys.path.insert(0, os.path.dirname(__file__))
        from capture_quality import classify_failure as _classify_failure  # type: ignore
        from capture_quality import infer_signal as _infer_signal  # type: ignore
        from capture_quality import MAX_COMMAND_CHARS  # type: ignore
    except Exception:
        _infer_signal = None
        _classify_failure = None
        MAX_COMMAND_CHARS = 240
import storelib.schema as _schema
from storelib.schema import _host
from storelib.source_lookup import source_exists as source_exists
from storelib.source_lookup import source_ref_exists as source_ref_exists
from storelib.write import _normalize_capture_mode, redact_text


def cmd_ops_append(*, data_dir: str, namespace: str, session: str, tool: str,
                   operation: str) -> int:
    """Append one normalized operation-ring event through the store boundary
    (#163 provider contract).

    ``namespace`` is carried for the provider path and future fleet-parity
    routing; today the ring is keyed by session id only.  A no-token
    derivation is the declared successful no-op: the writer is never
    invoked, ``{"ok":true}`` prints, and the exit code is 0.
    """
    try:
        from storelib import ops_tokens

        if not (namespace or "").strip() or not (session or "").strip() \
                or not (tool or "").strip() or not (operation or "").strip():
            raise ValueError("namespace, session, tool and operation are required")
        if not ops_tokens.derive_ops_tokens(operation):
            print('{"ok":true}')
            return 0
        if not ops_tokens.append_ops_ring(data_dir, session, tool, operation):
            raise RuntimeError("operation ring append rejected")
    except Exception:
        print('{"ok":false}')
        print("[zmem] ops-append failed", file=sys.stderr)
        return 1
    print('{"ok":true}')
    return 0

def _collapse_line_breaks(text) -> str:
    """Collapse every CR/LF (and Unicode line separator) in `text` to a
    single space.

    The shared fence-integrity primitive: with no newlines, untrusted text can
    never start its own line, so it can never form a fence-close, a markdown
    heading, a list bullet, or a line-oriented directive of any kind. Used by
    _sanitize_error_text (hook output) and _sanitize_pack_content (export-pack
    bullets) — one primitive, two consumers, so the guarantee cannot drift.

    Also collapses U+2028 (LINE SEPARATOR), U+2029 (PARAGRAPH SEPARATOR), and
    U+0085 (NEXT LINE) -- these are treated as line breaks by str.splitlines()
    and some renderers even though they are not \\r/\\n, so a memory row
    carrying one of them could otherwise still open its own visual "line"
    inside a pack bullet.
    """
    if not text:
        return ""
    return (str(text).replace("\r", " ").replace("\n", " ")
            .replace("\u2028", " ").replace("\u2029", " ").replace("\u0085", " "))

def _sanitize_error_text(text, limit: int = 200) -> str:
    """Make an untrusted tool-error string safe to embed in a fenced block:
    collapse CR/newlines to spaces (fence-integrity), then truncate. Preserves
    the error's characters otherwise so it stays diagnostically useful."""
    if not text:
        return ""
    return _collapse_line_breaks(text)[:limit].strip()

# Degraded-redaction visibility (swarm-pr-review PRR-009): the counter and
# one-shot stderr notice let cmd_failures mark the result ``redaction_degraded``
# so a silently-unprotected failure surface is observable, never silent.
_REDACT_DEGRADE_COUNT = [0]
_REDACT_DEGRADE_WARNED = False

def _redact_failure_text(text, limit: int = 200) -> str:
    """Failure-record text renderer (issue #277): redact FIRST, then sanitize.

    A failed tool call's output can echo credentials (Bearer tokens, api_key=
    forms, credentialed URLs) that a failure record would otherwise persist
    verbatim and render into reflect-hook prompts — so redaction runs BEFORE
    the 200-char truncation (a secret straddling the window is still caught)
    and before the line-break collapse. The redaction primitive failing
    (raising or malformed return) degrades to exactly _sanitize_error_text
    behavior — loudly: the degrade increments a module counter, emits ONE
    stderr notice, and cmd_failures marks the result ``redaction_degraded``
    so the caller can see the protection is off (swarm-pr-review PRR-009).
    Plain diagnostic text stays byte-identical to the pre-#277 renderer
    (redact_text only rewrites secret-shaped substrings).
    """
    global _REDACT_DEGRADE_WARNED
    if not text:
        return ""
    try:
        redacted, _redactions = redact_text(str(text))
    except Exception:
        redacted = str(text)
        _REDACT_DEGRADE_COUNT[0] += 1
        if not _REDACT_DEGRADE_WARNED:
            _REDACT_DEGRADE_WARNED = True
            print("[zmem] failures: secret redaction degraded — failure "
                  "text is UNREDACTED this run", file=sys.stderr)
    return _collapse_line_breaks(redacted)[:limit].strip()

def _redact_command_text(text, limit: int | None = None) -> str:
    """issue #439 AC0 command/path renderer: redact WITHOUT the line-break
    collapse and, by default, WITHOUT a cap — classification runs on the
    FULL redacted text (PRR-004: a destructive/runner segment past a cap
    must stay visible to the classifier); the render cap is applied
    afterwards by _cap_commands. Pass limit only for callers that need a
    bounded field directly. The redaction primitive and the degrade
    counter are shared with _redact_failure_text.
    """
    global _REDACT_DEGRADE_WARNED
    if not text:
        return ""
    try:
        redacted, _redactions = redact_text(str(text))
    except Exception:
        redacted = str(text)
        _REDACT_DEGRADE_COUNT[0] += 1
        if not _REDACT_DEGRADE_WARNED:
            _REDACT_DEGRADE_WARNED = True
            print("[zmem] failures: secret redaction degraded — command "
                  "text is UNREDACTED this run", file=sys.stderr)
    if limit is not None and len(redacted) > limit:
        redacted = redacted[:limit]
    return redacted


def _sanitize_pack_content(text) -> str:
    """Make a stored memory field safe to render as one export-pack bullet.

    Memory content is UNTRUSTED for this purpose: a Tier 3 sync file is
    remote-authored, and the pack it feeds is read verbatim by other agents
    as instructions-adjacent context. Without this, one row could close the
    generated markdown's structure and inject its own — a prompt-injection
    surface, not just a formatting bug.

    Three neutralizations, no truncation (unlike _sanitize_error_text: a pack
    bullet must render the whole memory or the pack silently lies):
      - CR/LF -> spaces, via the shared _collapse_line_breaks primitive. This
        is the load-bearing one: it alone stops a row from emitting its own
        '## heading', '- bullet', or leading-'#' line.
      - ``` -> ''' so a row cannot open/close a code fence a consumer wrapped
        the pack in.
      - '<!--' / '-->' spaced apart, so a row cannot close the pack's own
        auto-generated HTML comment header or comment out the rest of it.
    """
    s = _collapse_line_breaks(text)
    s = s.replace("```", "'''")
    s = s.replace("<!--", "<!- -").replace("-->", "-- >")
    return s.strip()

def _sanitize_tool_name(name, limit: int = 100) -> str:
    """Defense-in-depth (Phase 8): strip CR/newlines from a tool name before it
    is interpolated into a fenced block by reflect.sh/subagent-reflect.sh. Not
    currently exploitable — tool names come from the harness's own tool_use
    blocks / tool_usage rows, not from untrusted tool output — but a newline
    here would let a forged fence-close ('\\n```') slip past the same
    fence-integrity guarantee _sanitize_error_text gives the error text."""
    if not name:
        return "?"
    s = (str(name).replace("\r", " ")
         .replace("\n", " ")
         .replace("\u2028", " ")   # line separator
         .replace("\u2029", " ")   # paragraph separator
         .strip())
    return s[:limit] or "?"

def _is_rejection_text(text) -> bool:
    """True when tool-result text is a Claude Code user rejection of a tool.

    A rejected tool_call in CC records a tool_result with is_error:true whose
    text contains the harness marker ``The user doesn't want to proceed``.
    Case-insensitive match (issue #46). This exact CC-harness marker is the
    ONLY thing that routes a record to ``rejections`` — an unrecognized schema
    simply never contains it, so we fail open (no false rejections).
    """
    return bool(text) and "the user doesn't want to proceed" in str(text).lower()

def _rejection_reason(text) -> str:
    """Extract the user's stated reason from a CC rejection text.

    The reason appears after the ``user said:`` marker. CC localizes the marker
    — both ``user said:`` and ``the user said:`` occur across transcript forms
    (the content-block form prefixes "the ", the sibling toolUseResult form
    does not). Matching ``user said:`` covers both, since the longer form
    contains it. The reason may span multiple lines; we join all non-empty lines
    after the marker with single spaces and strip the marker itself. Returns
    ``""`` when there is no marker (a rejection without a stated reason).
    """
    s = str(text or "")
    lower = s.lower()
    marker = "user said:"
    idx = lower.find(marker)
    if idx < 0:
        return ""
    after = s[idx + len(marker):]
    lines = [ln.strip() for ln in after.splitlines() if ln.strip()]
    return " ".join(lines)

def _result_text(content) -> str:
    """Extract text from a tool_result block's `content`, which CC emits as
    either a plain string or a list of {type:"text", text:"..."} blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(b.get("text") or "")
            elif isinstance(b, str):
                parts.append(b)
        return " ".join(p for p in parts if p)
    return ""

def _failures_from_transcript(path: str, text: str | None = None):
    """Scan a Claude Code transcript JSONL for failed tool calls and user
    rejections. Returns ``(details, rejections)`` where each is a list of dicts
    (details: one {tool, error} per distinct failed tool_use_id; rejections: one
    {tool, reason} per distinct rejected tool_use_id). Fail-open: returns
    ([], []) on any read/parse error. Never raises.

    A user rejection (CC: is_error:true with ``The user doesn't want to
    proceed``) is split OUT of ``details`` (where it previously counted as a
    generic failure) and its stated reason is captured instead (issue #46).
    Rejections and genuine failures are mutually exclusive by construction: each
    tool_use_id is classified once (rejection branch first, consuming the key),
    so a record is never both.

    ``details`` are returned NEWEST-first (reversed from the chronological file
    order) to match the db substrate, which returns them ``ORDER BY
    completed_at DESC`` — so the reflect hooks' "showing most recent K of N" on
    ``details[:K]`` is truthful on both substrates. ``rejections`` are kept
    CHRONOLOGICAL (oldest-first) because ``render_rejection_section`` keeps the
    chronological tail (``rejections[-K:]``) as the most recent."""
    if text is None:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                raw_lines = [ln for ln in f if ln.strip()]
        except OSError:
            return [], []
    else:
        raw_lines = [ln for ln in text.split("\n") if ln.strip()]

    records = []
    for ln in raw_lines:
        try:
            records.append(json.loads(ln))
        except Exception:
            continue  # skip malformed lines, keep scanning

    # Pass 1: map tool_use_id -> tool name AND input dict from assistant
    # tool_use blocks. The input (command for Bash, file_path/path for
    # Read/Grep/Glob) rides along so pass 2 can enrich each failure detail
    # (issue #439 AC0): without it, nothing downstream can tell a grep miss
    # from a failed test run.
    tool_names = {}
    tool_inputs = {}
    for o in records:
        msg = o.get("message") if isinstance(o, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tid = b.get("id")
                    # Only real string ids belong in the name map; a non-string
                    # id (malformed/foreign record) must not crash the dict
                    # write — it just gets no name (classification falls back to
                    # "?"), consistent with the fail-open contract.
                    if isinstance(tid, str) and tid:
                        tool_names[tid] = b.get("name") or "?"
                    inp = b.get("input")
                    if isinstance(tid, str) and tid and isinstance(inp, dict):
                        tool_inputs[tid] = inp

    # Pass 2: collect failed tool_result blocks (deduped by tool_use_id so the
    # is_error flag and the sibling toolUseResult "Error…" string on the same
    # record never double-count one failure), routing user rejections to a
    # separate list.
    details = []
    rejections = []
    seen = set()
    anon = 0
    for o in records:
        if not isinstance(o, dict):
            continue
        msg = o.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        tur = o.get("toolUseResult")
        tur_is_err = isinstance(tur, str) and tur.strip().lower().startswith("error")
        tur_is_rejection = isinstance(tur, str) and _is_rejection_text(tur)
        classified_record = False
        block_tids = []
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict) or b.get("type") != "tool_result":
                    continue
                is_err = b.get("is_error") is True
                block_text = _result_text(b.get("content"))
                effective = block_text
                if not effective and isinstance(tur, str):
                    effective = tur
                tid = b.get("tool_use_id")
                # A non-string tool_use_id (a malformed/foreign record) must not
                # crash the dedup below; keep only real string ids so key-hash /
                # tool_names lookups stay safe (never-raises fail-open).
                tid = tid if isinstance(tid, str) and tid else None
                if tid:
                    block_tids.append(tid)
                # A block is worth classifying if it is flagged as an error OR
                # its effective text is itself a rejection (covers the sibling
                # toolUseResult fallback for empty block content).
                if not (is_err or tur_is_err or (effective and _is_rejection_text(effective))):
                    continue
                key = tid if tid else ("anon:%d" % anon)
                if key in seen:
                    continue
                seen.add(key)
                if not tid:
                    anon += 1
                classified_record = True
                if _is_rejection_text(effective):
                    rejections.append({
                        "tool": _sanitize_tool_name(tool_names.get(tid, "?")),
                        "reason": _redact_failure_text(_rejection_reason(effective)),
                    })
                else:
                    inp = tool_inputs.get(tid) if tid else None
                    if not isinstance(inp, dict):
                        inp = {}
                    call_command = inp.get("command")
                    call_path = inp.get("file_path", inp.get("path"))
                    details.append({
                        "tool": _sanitize_tool_name(tool_names.get(tid, "?")),
                        "error": _redact_failure_text(effective),
                        # issue #439 AC0: redacted, classified on the FULL
                        # text, capped only for output (see _cap_commands) —
                        # a destructive/runner segment past the cap must
                        # stay visible to the classifier (PRR-004).
                        "command": _redact_command_text(
                            call_command if isinstance(call_command, str)
                            else ""),
                        "path": _redact_command_text(
                            call_path if isinstance(call_path, str) else ""),
                    })
        # Pure sibling-string form: the top-level toolUseResult is itself a
        # rejection but no tool_result block classified this record (e.g. the
        # record carried no content array, or its block had no error/rejection
        # signal of its own). Extends (does not regress) the existing
        # toolUseResult path — an unrecognized non-rejection, non-"error…" string
        # remains ignored exactly as today. Reuse the first block's tool_use_id
        # (if any) so the tool name is not needlessly dropped, and honour the
        # `seen` dedup so a sibling on an already-classified id is not double
        # counted.
        if not classified_record and tur_is_rejection:
            tid = block_tids[0] if block_tids else None
            key = tid if tid else ("anon:%d" % anon)
            if key in seen:
                continue
            seen.add(key)
            if not tid:
                anon += 1
            rejections.append({
                "tool": _sanitize_tool_name(tool_names.get(tid, "?")),
                "reason": _redact_failure_text(_rejection_reason(tur)),
            })
    return details[::-1], rejections

FAILURES_DB_TIMEOUT_DEFAULT_S = 1.0
FAILURES_DB_TIMEOUT_BOUNDS_S = (0.1, 5.0)

def _failures_db_timeout(explicit: float | None = None) -> float:
    """Busy-wait budget for the ZCode db reader: explicit arg, else
    ZMEM_FAILURES_DB_TIMEOUT_S, else 1.0; clamped to [0.1, 5.0]."""
    if explicit is not None:
        value = float(explicit)
        # Non-finite explicit values fall back to the default: NaN would
        # propagate through min/max and reach sqlite3 as timeout=nan (which
        # its busy handler treats as 0), defeating the bounded-wait promise.
        if math.isnan(value) or math.isinf(value):
            value = FAILURES_DB_TIMEOUT_DEFAULT_S
    else:
        raw = os.environ.get("ZMEM_FAILURES_DB_TIMEOUT_S", "")
        value = FAILURES_DB_TIMEOUT_DEFAULT_S
        if raw != "":
            try:
                parsed = float(raw)
            except ValueError:
                parsed = None
            if parsed is None or math.isnan(parsed) or math.isinf(parsed):
                print(f"[zmem] failures: ignoring invalid ZMEM_FAILURES_DB_TIMEOUT_S={raw}",
                      file=sys.stderr)
            else:
                value = parsed
    lo, hi = FAILURES_DB_TIMEOUT_BOUNDS_S
    return float(min(max(value, lo), hi))

def _readonly_uri(db_path: str) -> str:
    """file:///... URI with mode=ro for an existing SQLite file (never creates it)."""
    return Path(db_path).resolve().as_uri() + "?mode=ro"

def _failures_from_db(db_path: str, session_id: str, *,
                      timeout_s: float | None = None) -> tuple[int, list]:
    """Detect failed tool calls for a session from the ZCode episodic db.sqlite.
    Returns (count, details). The load-bearing detection uses ONLY the columns
    the original reflect query used (session_id, read_only, status, exit_code);
    enrichment columns (error_message, error_type, retry_count, destructive) are
    read in a SEPARATE try/except so a schema drift degrades to bare counts but
    never disables detection.

    A missing path/session is a legitimate "nothing to check" → (0, []). A
    genuine substrate error (corrupt/locked db, schema drift on the count
    query) PROPAGATES so ``cmd_failures`` can distinguish "could not check"
    from "0 failures found" (#36 M7) — it no longer silently swallows every
    error into a misleading (0, [])."""
    if not session_id or not db_path or not os.path.isfile(db_path):
        return 0, []
    conn = None
    try:
        # Read-only at the SQLite level (#194): mode=ro never creates or writes,
        # query_only makes any future accidental DML raise instead of writing.
        # The bounded timeout replaces the 5 s sqlite3 default so a ZCode lock
        # storm costs the hook at most this budget, not 5+ seconds per Stop.
        conn = sqlite3.connect(_readonly_uri(db_path), uri=True,
                               timeout=_failures_db_timeout(timeout_s))
        conn.execute("PRAGMA query_only=1")
        row = conn.execute(
            """
            SELECT count(*) FROM tool_usage
            WHERE session_id = ?
              AND COALESCE(read_only, 0) = 0
              AND (status = 'error' OR (exit_code IS NOT NULL AND exit_code != 0))
            """,
            (session_id,),
        ).fetchone()
        count = row[0] if row else 0
    except Exception:
        # Genuine substrate error (corrupt/locked db, unreadable file). Close
        # the handle and RE-RAISE so cmd_failures reports it as exit 2 instead
        # of masquerading as "0 failures found" (#36 M7). The missing-path /
        # no-session case was handled by the early return above.
        if conn:
            try:
                conn.close()
            except Exception:
                pass
        raise

    if count == 0:
        try:
            conn.close()
        except Exception:
            pass
        return 0, []

    details = []
    try:
        conn.row_factory = sqlite3.Row
        _QUERY_WITH_CALL_ID = """
            SELECT tool_name, error_message, error_type, retry_count,
                   COALESCE(destructive, 0) AS destructive, tool_call_id
            FROM tool_usage
            WHERE session_id = ?
              AND COALESCE(read_only, 0) = 0
              AND (status = 'error' OR (exit_code IS NOT NULL AND exit_code != 0))
            ORDER BY completed_at DESC
            LIMIT 50
            """
        _QUERY_WITHOUT_CALL_ID = """
            SELECT tool_name, error_message, error_type, retry_count,
                   COALESCE(destructive, 0) AS destructive
            FROM tool_usage
            WHERE session_id = ?
              AND COALESCE(read_only, 0) = 0
              AND (status = 'error' OR (exit_code IS NOT NULL AND exit_code != 0))
            ORDER BY completed_at DESC
            LIMIT 50
            """
        try:
            rows = conn.execute(_QUERY_WITH_CALL_ID,
                                (session_id,)).fetchall()
        except sqlite3.Error:
            # A db with the enrichment columns but no tool_call_id (older
            # schema drift) still gets full enrichment; only the input
            # recovery degrades to empty strings.
            rows = [
                {**dict(r), "tool_call_id": None}
                for r in conn.execute(_QUERY_WITHOUT_CALL_ID,
                                      (session_id,)).fetchall()
            ]
        # issue #439: tool_usage has no command column — the call's input
        # lives in the separate ``part`` table as JSON keyed by callID
        # (the miss_rate._failures_from_part_inputs precedent). Fail-open:
        # any error (table absent, drift) degrades to empty inputs without
        # discarding the other detail fields.
        inputs = {}
        try:
            for row in conn.execute(
                    "SELECT data FROM part WHERE session_id = ?",
                    (session_id,)):
                try:
                    obj = json.loads(row[0])
                except (ValueError, TypeError):
                    continue
                if not isinstance(obj, dict):
                    continue
                call_id = obj.get("callID")
                state = obj.get("state")
                inp = state.get("input") if isinstance(state, dict) else None
                if isinstance(call_id, str) and call_id and isinstance(inp, dict):
                    inputs[call_id] = inp
        except Exception:
            inputs = {}
        for r in rows:
            inp = inputs.get(r["tool_call_id"] or "") or {}
            command = inp.get("command")
            path = inp.get("file_path", inp.get("path"))
            details.append({
                "tool": _sanitize_tool_name(r["tool_name"] or "?"),
                "error": _redact_failure_text(r["error_message"] or ""),
                # Same record, same trust level: redact + cap the type token
                # too (swarm-pr-review PRR-007) — it is caller-adjacent free
                # text and previously passed through raw and uncapped.
                "error_type": _redact_failure_text(r["error_type"] or "", 100),
                "retry_count": r["retry_count"] or 0,
                "destructive": bool(r["destructive"]),
                "command": _redact_command_text(
                    command if isinstance(command, str) else ""),
                "path": _redact_command_text(
                    path if isinstance(path, str) else ""),
            })
    except Exception:
        # Enrichment columns absent — detection already succeeded, so surface
        # bare placeholders (with the AC0 keys and a verdict) so the count is
        # still actionable.
        details = [{"tool": "?", "error": "", "command": "", "path": ""}
                   for _ in range(count)]
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return count, details

def _sanitize_exc_text(text: str, limit: int = 300) -> str:
    """Make an exception message safe to echo in JSON/stderr: collapse filesystem
    paths and DB URIs to placeholders (paths can leak usernames/structure) and
    cap length. Never raises (#36 M7)."""
    s = text or ""
    # Redact anything that looks like a filesystem path (unix or windows).
    s = re.sub(r"(?:[A-Za-z]:)?[\\/](?:[^\s'\":<>|?*]+[\\/])+[^\s'\":<>|?*]+",
               "<path>", s)
    # Redact sqlite URI-style connect strings.
    s = re.sub(r"file:[^\s,]+", "<db>", s, flags=re.IGNORECASE)
    if len(s) > limit:
        s = s[:limit] + "..."
    return s

def _annotate_verdicts(details: list) -> list:
    """issue #439 AC17: one shared classifier annotates every failure
    detail with its verdict on BOTH substrates (transcript and db) —
    on the FULL redacted command, before the render cap (PRR-004: a
    destructive/runner segment past MAX_COMMAND_CHARS must stay visible
    to the classifier). A degraded classifier import fails open to
    ``other`` — today's behavior (the sidecar still fires), never
    silence. The db path's ``destructive`` flag is a forcing signal: a
    destructive failure is never trivial (automation review B2)."""
    for d in details:
        verdict = None
        if _classify_failure is not None:
            try:
                verdict = _classify_failure(d)
            except Exception:
                verdict = None
        if verdict not in ("trivial", "signal", "other"):
            verdict = "other"
        if verdict == "trivial" and d.get("destructive"):
            verdict = "other"
        d["verdict"] = verdict
    _cap_commands(details)
    return details


def _cap_commands(details: list) -> None:
    """Render cap: trim the stored command/path to MAX_COMMAND_CHARS
    AFTER classification so the wire shape keeps the AC0 contract."""
    for d in details:
        command = d.get("command")
        if isinstance(command, str) and len(command) > MAX_COMMAND_CHARS:
            d["command"] = command[:MAX_COMMAND_CHARS]
        path = d.get("path")
        if isinstance(path, str) and len(path) > MAX_COMMAND_CHARS:
            d["path"] = path[:MAX_COMMAND_CHARS]


def cmd_failures(session: str, transcript: str, db: str,
                 db_timeout: float | None = None) -> int:
    """Print {"count":N,"details":[...],"rejections":[...]} for the session's
    failed tool calls and return an exit code. Transcript wins when given and
    present (Claude Code); else the db substrate (ZCode). Entirely
    self-contained — does NOT open the ZMem store.

    ``count``/``details`` mean GENUINE failures only; user rejections are split
    into ``rejections`` [{tool, reason}] (issue #46). On the db substrate there
    is no rejection record, so ``rejections`` is always ``[]`` there.

    Exit-code contract (#36 M7): a *checked* result (empty or not) exits 0; a
    *broken substrate* (the detection itself raised) exits 2 with an ``error``
    field so a caller checking ``$?`` no longer treats "could not check" as
    "0 failures found". The previously-bare ``except`` silently swallowed every
    error into ``{count:0}`` + exit 0, hiding corrupt/locked/missing substrates.
    """
    try:
        if transcript and os.path.isfile(transcript):
            details, rejections = _failures_from_transcript(transcript)
            details = _annotate_verdicts(details)
            result = {"count": len(details), "details": details, "rejections": rejections}
        else:
            count, details = _failures_from_db(db, session, timeout_s=db_timeout)
            details = _annotate_verdicts(details)
            result = {"count": count, "details": details, "rejections": []}
        if _REDACT_DEGRADE_COUNT[0]:
            # Degraded redaction is observable, never silent (PRR-009).
            result["redaction_degraded"] = True
    except Exception as exc:
        msg = _sanitize_exc_text(str(exc))
        result = {"count": 0, "details": [], "rejections": [], "error": msg}
        print(json.dumps(result))
        print(f"[zmem] failures: detection substrate error: {msg}", file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0

def _signals_from_transcript(path: str) -> dict:
    """Scan a Claude Code transcript JSONL for recognized runner signals
    (issue #258).

    Returns a mapping of signal name (``test``/``compile``/``lint`` — the
    ``capture_quality.infer_signal`` vocabulary, nothing invented here) to
    the LAST status of that signal in the file, ``"pass"`` or ``"fail"``
    (chronological order; a signal appears only once a run of it produced a
    tool_result). Commands that classify as ``none`` are not tracked; only
    Bash tool_use blocks carry shell command text to classify.

    Deliberate divergence from :func:`_failures_from_transcript`: malformed
    LINES are skipped (a partial transcript is a checked result, same as the
    failure walker), but a FILE-LEVEL read error (``OSError`` on open)
    PROPAGATES instead of degrading to empty — ``cmd_signals`` must be able
    to distinguish unreadable from signal-free, because the Stop-hook gate
    (#258) must never mistake a broken substrate for a quiet session (that
    confusion would nag once and blank the persisted signal record).
    """
    with open(path, encoding="utf-8", errors="replace") as f:
        raw_lines = [ln for ln in f if ln.strip()]

    records = []
    for ln in raw_lines:
        try:
            records.append(json.loads(ln))
        except Exception:
            continue  # skip malformed lines, keep scanning

    # Pass 1: tool_use_id -> shell command (from Bash tool_use input).
    commands = {}
    for o in records:
        if not isinstance(o, dict):
            continue
        msg = o.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for b in content:
            if not (isinstance(b, dict) and b.get("type") == "tool_use"):
                continue
            tid = b.get("id")
            if not (isinstance(tid, str) and tid):
                continue
            if str(b.get("name") or "").lower() != "bash":
                continue
            inp = b.get("input")
            cmd = inp.get("command") if isinstance(inp, dict) else None
            if isinstance(cmd, str):
                commands[tid] = cmd

    # Pass 2: join tool_result flags to commands; LAST status per signal.
    signals: dict = {}
    if _infer_signal is None:
        # capture_quality unavailable (PRR-011 containment): an honest empty
        # map beats a walker that cannot classify.
        return signals
    for o in records:
        if not isinstance(o, dict):
            continue
        msg = o.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        tur = o.get("toolUseResult")
        for b in content:
            if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                continue
            tid = b.get("tool_use_id")
            cmd = commands.get(tid) if isinstance(tid, str) else None
            if cmd is None:
                continue
            # Classify the outcome the way the failure walker does: a user
            # rejection means the run never executed, so it records NO
            # signal (never a "fail"); an error-shaped ``toolUseResult``
            # sibling counts as a fail even when is_error is absent. Block
            # content goes through _result_text because CC emits
            # tool_result content as a string OR a list of text blocks.
            texts = []
            if isinstance(tur, str):
                texts.append(tur)
            texts.append(_result_text(b.get("content")))
            if any(_is_rejection_text(t) for t in texts):
                continue
            failed = b.get("is_error") is True or (
                isinstance(tur, str)
                and tur.strip().lower().startswith("error"))
            sig = _infer_signal(cmd)
            if sig in ("test", "compile", "lint"):
                signals[sig] = "fail" if failed else "pass"
    return signals

def cmd_signals(session: str, transcript: str, db: str) -> int:
    """Print ``{"signals": {...}}`` for the session's recognized runner runs.

    Transcript wins when given and present (Claude Code); otherwise the db
    substrate (ZCode) yields an EMPTY map — ``tool_usage`` carries tool
    name/status but no command text, and deriving a signal from the tool name
    alone would guess, violating the honest-signal vocabulary (#123). On the
    db substrate the Stop-hook nudge therefore degrades to once-per-session
    rather than re-arming on runner flips (documented in SKILL.md).

    Exit-code contract (mirrors ``cmd_failures``, #36 M7): a CHECKED result —
    including legitimately-absent substrates (missing transcript path falls
    through to the db leg exactly like ``cmd_failures``) — prints and exits
    0; a GENUINE substrate error (transcript present but unreadable) prints
    an error object and exits 2 so the hook can suppress without overwriting
    its persisted state. Self-contained: never opens the ZMem store.
    """
    del session, db  # CLI symmetry with `failures`; neither is consulted.
    try:
        if transcript and os.path.isfile(transcript):
            signals = _signals_from_transcript(transcript)
            result = {"signals": signals}
        else:
            result = {"signals": {}}
    except Exception as exc:
        msg = _sanitize_exc_text(str(exc))
        result = {"signals": {}, "error": msg}
        print(json.dumps(result))
        print(f"[zmem] signals: detection substrate error: {msg}", file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0

def _sanitize_correction_message(text, limit: int = 200) -> str:
    """Make a user-correction message safe for the `corrections` JSON output:
    collapse CR/newlines to spaces (fence-integrity, same discipline as
    `failures`), then truncate. Returns "" for empty input."""
    if not text:
        return ""
    return _collapse_line_breaks(text)[:limit].strip()

def cmd_corrections(*, transcript: str) -> int:
    """Mine user corrections from a Claude Code transcript JSONL (issue #46).

    Always read-only: this command NEVER opens the ZMem store (it is dispatched
    before connect(), so a bad/locked/missing store can never break it) and
    never writes anything. Candidates are reviewed by an agent/human before any
    `add` (signal honesty per skills/closeout/SKILL.md).

    Parses Claude Code transcript format only; other hosts' histories are out of
    scope (see the zmem host matrix). Fail-open: an unreadable/unrecognized
    transcript yields {"count": 0, "items": []}.
    """
    items = []
    try:
        raw_texts = _extract_user_messages(transcript)
        mode = _normalize_capture_mode(None)
        for text in raw_texts:
            classified = _classify_correction(text)
            if not classified:
                continue
            classified["message"] = _sanitize_correction_message(text)
            # Secrets: run each emitted message through the store's secret
            # detection (SECRET_PATTERNS). In capture mode "auto" replace the
            # message with the redacted form; otherwise (e.g. manual) keep the
            # ORIGINAL (unredacted) wording so a reviewer can still read it.
            # (Note: corrections.detect_patterns applies its OWN secret
            # confidence penalty during classification — this is a second,
            # independent pass for redaction/annotation only.)
            # Note: the newline-collapse + length-truncation applied above is a
            # fence-integrity/output-safety step that runs in BOTH modes — a
            # "verbatim" manual-mode message is line-break-free and capped at
            # 200 chars, only the secret redaction is omitted.
            redacted, redactions = redact_text(classified["message"])
            if redactions:
                classified["secret_warning"] = True
                if mode == "auto":
                    classified["message"] = redacted
            items.append(classified)
    except Exception:
        items = []
    print(json.dumps({"count": len(items), "items": items}))
    return 0

def _classify_correction(text: str):
    """Classify the user's own signal. The caller attaches sanitized context."""
    assessment = _assess_capture_message(text)
    item_type, patterns, confidence, sentiment, decay_days = assessment.pattern
    if assessment.refusal or not item_type:
        return None
    return {
        "type": item_type,
        "patterns": patterns,
        "confidence": confidence,
        "sentiment": sentiment,
        "decay_days": decay_days,
    }

def _transcript_mtime_iso(path) -> str:
    """ISO-8601 UTC timestamp of a transcript file's mtime (used as each mined
    candidate's event time for cross-session 'keep most recent' ordering)."""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(os.path.getmtime(path)))
    except OSError:
        return ""

def _user_messages_from_jsonl_text(text: str) -> list[str]:
    """Extract includable CC user text from a strict-decoded JSONL suffix."""
    try:
        import corrections as _corrections
    except Exception:
        return []
    messages: list[str] = []
    for line in text.split("\n"):
        try:
            entry = json.loads(line)
        except (TypeError, ValueError, RecursionError):
            continue
        if not isinstance(entry, dict) or entry.get("type") != "user" \
                or entry.get("isMeta"):
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content", [])
        values = [content] if isinstance(content, str) else [
            item.get("text", "") for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ] if isinstance(content, list) else []
        for value in values:
            if isinstance(value, str) and value \
                    and _corrections.should_include_message(value):
                messages.append(value)
    return messages


def _mine_corrections_from_transcript(
    transcript, project_folder: str, text: str | None = None
) -> list:
    """Mine correction candidates from a single CC transcript, tagged with
    transcript-side provenance (project_folder/transcript/timestamp). Mirrors
    cmd_corrections' per-message pipeline per message: classify -> sanitize ->
    capture-mode redact/annotate. Fail-open to [] on any read/parse error."""
    items = []
    mode = _normalize_capture_mode(None)
    try:
        raw_texts = (_extract_user_messages(transcript) if text is None
                     else _user_messages_from_jsonl_text(text))
    except Exception:
        raw_texts = []
    for text in raw_texts:
        classified = _classify_correction(text)
        if not classified:
            continue
        classified["message"] = _sanitize_correction_message(text)
        redacted, redactions = redact_text(classified["message"])
        if redactions:
            classified["secret_warning"] = True
            if mode == "auto":
                classified["message"] = redacted
        classified["project_folder"] = project_folder
        classified["transcript"] = str(transcript)
        classified["timestamp"] = _transcript_mtime_iso(transcript)
        items.append(classified)
    return items

def _redact_error_pattern_samples(error_patterns) -> None:
    """Redact/annotate error_pattern ``sample_errors`` per capture mode for the
    ``--json`` report (issue #48 / PRR-001). A secret embedded in a repeated
    failing command (e.g. a retried auth/setup invocation) must not reach stdout
    raw. In 'auto' each sample is redacted; in 'manual'/'reviewed' it is kept
    verbatim and the pattern is flagged ``secret_warning``. Idempotent:
    already-redacted text won't re-match. Mutates the list in place."""
    mode = _normalize_capture_mode(None)
    for e in error_patterns or []:
        flagged = False
        out = []
        for s in e.get("sample_errors") or []:
            redacted, n = redact_text(str(s))
            if n:
                flagged = True
            out.append(redacted if (n and mode == "auto") else str(s))
        if flagged:
            e["secret_warning"] = True
        e["sample_errors"] = out

def _key_without_text(key: str) -> str:
    """The queue key of a mined text, as a hash (issue #758).

    ``key`` is the older form, "cor|<file>|<text>" or "err|<file>|<text>",
    which put clear text in the queue file. An entry of an older version keeps it,
    so a reader must pass each key that it finds through this function. Secrets
    are masked before the hash: a hash of a short password can be guessed.
    """
    kind, sep, rest = str(key).partition("|")
    if not sep or kind not in ("cor", "err") or rest.startswith("sha256:"):
        return key
    return kind + "|sha256:" + hashlib.sha256(
        redact_text(key)[0].encode("utf-8", "replace")).hexdigest()


def _queue_mined(report, host: str, as_json: bool = False, namespace: str | None = None,
                 refused: list | None = None) -> int:
    """Append mined candidates to the #47 sidecar review queue (source
    'history-mine') under the canonical namespace of the box's current
    project. Idempotent: an item whose dedup_key already exists is skipped so a
    re-run never double-appends. Fail-open: a missing/unwritable queue module
    yields a clean non-zero message, never a crash.

    Honest accounting (PRR-005): an ``append_queue`` returning False or raising
    is tracked as a FAILED write (NOT folded into the "already present" count),
    reported, and makes the command return non-zero — a silent write loss must
    not look like success. In ``as_json`` mode the human summary is routed to
    stderr so stdout stays a pure ``json.loads``-able report (PRR-004)."""
    try:
        import correction_queue as _cq
        if not namespace:
            raise ValueError("project namespace unavailable")
    except Exception as exc:
        _sanitized = _sanitize_exc_text(str(exc))
        print("[zmem] mine-history: --queue failed (queue unavailable): %s" % _sanitized,
              file=sys.stderr)
        return 2
    try:
        import history_mining as _hm
        items = _hm.build_mined_items(report, namespace=namespace, host=host)
    except Exception as exc:
        _sanitized = _sanitize_exc_text(str(exc))
        print("[zmem] mine-history: --queue failed (candidate build error): %s" % _sanitized,
              file=sys.stderr)
        return 2
    try:
        existing_keys = {
            it.get("dedup_key")
            for it in _cq.load_queue(namespace)
            if isinstance(it, dict) and it.get("dedup_key")
        }
    except Exception:
        existing_keys = set()
    added = 0
    failed = 0
    harvest_skipped = 0
    # build_mined_items keeps this order, so an item maps back to its row.
    rows = list(report.get("corrections", [])) + list(
        report.get("error_patterns", []))
    for row, it in zip(rows, items):
        key = it.get("dedup_key")
        if key in existing_keys:
            continue
        # Issue #247 parity (PR #407 review PRR-003): a mined candidate whose
        # message is a pasted harvest block belongs to /ingest-harvest, not
        # the correction queue — the same gate the manual hook lane applies.
        msg = it.get("message")
        if isinstance(msg, str) and msg:
            try:
                from corrections import is_harvest_paste as _is_harvest_paste
                if _is_harvest_paste(msg):
                    harvest_skipped += 1
                    continue
            except Exception:
                pass
        try:
            if _cq.append_queue(namespace, it, allow_eviction=False):
                added += 1
                existing_keys.add(key)
            else:
                failed += 1
                if refused is not None:
                    refused.append(row)
                print("[zmem] mine-history: candidate %s not admitted; retry after queue space is available" % it.get("id"), file=sys.stderr)
        except Exception:
            failed += 1
            if refused is not None:
                refused.append(row)
            print("[zmem] mine-history: candidate %s not admitted; retry" % it.get("id"), file=sys.stderr)
    already = len(items) - added - failed - harvest_skipped
    summary = ("[zmem] mine-history: queued %d candidate(s) to %s (source=history-mine); "
               "%d already present" % (added, namespace, already))
    if harvest_skipped:
        summary += "; %d harvest-paste skipped" % harvest_skipped
    if failed:
        summary += "; %d write(s) FAILED" % failed
    if as_json:
        print(summary, file=sys.stderr)
    else:
        print(summary)
    return 2 if failed else 0

# ---------------------------------------------------------------------------
# Issue #71 I: Codex + Hermes mine-history adapters. Review-queue candidates
# ONLY — candidates land in the #47 sidecar queue via the same
# dedup_key-idempotent append the Claude adapter uses; closeout stays the
# write authority. NEVER raw_memories.md; never full transcripts.
# ---------------------------------------------------------------------------

def _warn_no_turns(source: str, stats: dict) -> None:
    """Issue #730: "nothing readable" must not look like "nothing found"."""
    if stats["files_seen"] and not stats["turns_parsed"]:
        print("[zmem] mine-history: warning: no turns could be read from %d "
              "%s file(s); nothing was mined from them"
              % (stats["files_seen"], source), file=sys.stderr)


def _yield_line(stats: dict) -> str:
    return "  " + " ".join("%s=%d" % item for item in stats.items())


def _new_yield(files_seen: int = 0) -> dict:
    return {"files_seen": files_seen, "turns_parsed": 0, "lines_skipped": 0}


_CODEX_SECTIONS = {
    "user preferences": "preference",
    "reusable knowledge": "lesson",
    "failures and how to do differently": "lesson",
}


def _mine_codex_candidates(memory_path: str,
                           stats: dict | None = None) -> list[dict]:
    """Parse Codex MEMORY.md sections into review candidates.

    Reads ONLY the curated sections (User preferences / Reusable knowledge /
    Failures and how to do differently) — bullets become candidates with a
    stable dedup_key (sha1 of section+text). raw_memories.md is REFUSED
    outright (the issue's park list: bulk-ingesting raw model memory is the
    noise antipattern)."""
    p = Path(memory_path).expanduser()
    if p.name.lower() == "raw_memories.md":
        raise ValueError(
            "raw_memories.md is never mined (issue #71 I: noise "
            "antipattern); point --transcript-dir at a curated MEMORY.md")
    if not p.is_file():
        raise FileNotFoundError(str(p))
    text = p.read_text(encoding="utf-8", errors="replace")
    stats = _new_yield() if stats is None else stats
    stats["files_seen"] += 1
    candidates: list[dict] = []
    section_type: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            header = stripped.lstrip("#").strip().lower()
            section_type = _CODEX_SECTIONS.get(header)
            continue
        if stripped.startswith(("-", "*")):
            stats["turns_parsed" if section_type else "lines_skipped"] += 1
        if section_type and stripped.startswith(("-", "*")):
            message = stripped.lstrip("-*").strip()
            if len(message) >= 5:
                candidates.append({
                    "message": message,
                    "type": section_type,
                    "source": "codex-MEMORY.md",
                    "dedup_key": hashlib.sha1(
                        (section_type + "\x00" + message)
                        .encode("utf-8", "replace")).hexdigest(),
                })
    return candidates


_HERMES_MAX_SESSION_FILES = 50
_HERMES_MAX_FILE_BYTES = 8 * 1024 * 1024


def _mine_hermes_candidates(sessions_dir: str,
                            stats: dict | None = None) -> list[dict]:
    """Mine user turns from Hermes session JSONL transcripts into review
    candidates (corrections + explicit preferences via the SAME
    corrections.detect_patterns rules the live hook uses). Read-only;
    bounded (newest _HERMES_MAX_SESSION_FILES files, per-file byte cap); an
    unparseable line is skipped — session JSONL shape is upstream-owned."""
    import corrections as _corr
    root = Path(sessions_dir).expanduser()
    if not root.is_dir():
        raise FileNotFoundError(str(root))
    stats = _new_yield() if stats is None else stats
    found = [p for p in root.rglob("*.jsonl") if p.is_file()]
    stats["files_seen"] += len(found)
    files = sorted(
        (p for p in found if p.stat().st_size <= _HERMES_MAX_FILE_BYTES),
        key=lambda p: p.stat().st_mtime, reverse=True)
    candidates: list[dict] = []
    for path in files[:_HERMES_MAX_SESSION_FILES]:
        try:
            lines = path.read_text(encoding="utf-8",
                                   errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (ValueError, RecursionError):
                stats["lines_skipped"] += 1
                continue
            if not isinstance(obj, dict):
                stats["lines_skipped"] += 1
                continue
            role = str(obj.get("role") or obj.get("type") or "")
            content = obj.get("content") or obj.get("text") or obj.get("message")
            if role in ("user", "human", "assistant"):
                readable = isinstance(content, str) and content.strip()
                stats["turns_parsed" if readable else "lines_skipped"] += 1
            if role not in ("user", "human") or not isinstance(content, str):
                continue
            text = content.strip()
            if len(text) < 5:
                continue
            assessment = _corr.assess_capture_message(text)
            item_type, patterns, confidence, sentiment, decay = assessment.pattern
            if assessment.refusal or not item_type:
                continue
            candidates.append({
                "message": text,
                "type": item_type,
                "patterns": patterns,
                # PRR-013: keep the detector's per-pattern calibration
                # instead of hard-coding confidence/decay at queue time.
                "confidence": confidence,
                "decay_days": decay,
                "source": "hermes-session:" + path.name,
                "dedup_key": hashlib.sha1(
                    (item_type + "\x00" + text)
                    .encode("utf-8", "replace")).hexdigest(),
            })
    return candidates


DSH_EXPORT_FORMAT = "dsh-session-export"
DSH_EXPORT_SUPPORTED_VERSIONS = (1,)
_DSH_MAX_FILE_BYTES = 8 * 1024 * 1024


class _DshExportError(ValueError):
    """A refused dsh session export (issue #375 AC4): the message names the
    disqualifying property (claude-shape / unsafe path / malformed line /
    unsupported generation)."""


def _dsh_record_text(data):
    """Best-effort text of one export record's message content."""
    if not isinstance(data, dict):
        return ""
    msg = data.get("message")
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
    return " ".join(parts)


def _mine_deepseek_candidates(root, stats: dict | None = None):
    """Candidates from versioned dsh session exports (issue #375 AC4).

    Format: first line {"format":"dsh-session-export","version":1} then
    event records {"seq", "type", "data"}. Claude-JSONL shapes, unsafe
    source refs, malformed lines and unsupported generations are REFUSED
    (ValueError naming the disqualifier). Corrections come from original
    user messages (source.kind == "user"); failures from tool/result
    records carrying an error."""
    import corrections as _corrections
    root_path = Path(root)
    files = sorted(root_path.glob("*.jsonl")) if root_path.is_dir() else []
    if not files and not root_path.is_dir():
        raise FileNotFoundError(str(root_path))
    stats = _new_yield() if stats is None else stats
    stats["files_seen"] += len(files)
    candidates = []
    for path in files:
        raw = path.read_text(encoding="utf-8")[:_DSH_MAX_FILE_BYTES]
        lines = [ln for ln in raw.splitlines() if ln.strip()]
        if not lines:
            continue
        try:
            header = json.loads(lines[0])
        except ValueError:
            raise _DshExportError(
                "not a dsh session export: missing version header "
                "(claude-shaped transcripts are not dsh exports)")
        if not isinstance(header, dict) or                 header.get("format") != DSH_EXPORT_FORMAT:
            raise _DshExportError(
                "not a dsh session export: foreign transcript shape "
                "(claude jsonl is refused; deepseek exports carry the "
                "dsh-session-export header)")
        version = header.get("version")
        if version not in DSH_EXPORT_SUPPORTED_VERSIONS:
            raise _DshExportError(
                f"unsupported dsh session export generation: {version!r} "
                f"(supported: {DSH_EXPORT_SUPPORTED_VERSIONS})")
        source_name = "dsh-session:%s" % path.stem
        for ln in lines[1:]:
            try:
                rec = json.loads(ln)
            except ValueError:
                raise _DshExportError(
                    "malformed json line in dsh session export")
            if not isinstance(rec, dict) or not isinstance(
                    rec.get("type"), str):
                raise _DshExportError(
                    "malformed record in dsh session export")
            data = rec.get("data") if isinstance(rec.get("data"), dict) \
                else {}
            ref = str(data.get("source_ref") or "")
            if ref.startswith("..") or ref.startswith("/") or "://" in ref:
                raise _DshExportError(
                    "unsafe path reference in dsh session export record")
            rtype = rec["type"]
            if rtype in ("user/message", "assistant/message", "tool/result"):
                stats["turns_parsed"] += 1
            if rtype == "user/message":
                src = data.get("source") if isinstance(
                    data.get("source"), dict) else {}
                if src.get("kind") != "user":
                    continue  # plugin/model/tool-sourced text is not a
                    # user correction
                text = _dsh_record_text(data)
                if not text or len(text) < 5:
                    continue
                if not _corrections.should_include_message(text):
                    continue
                if _corrections.is_harvest_paste(text):
                    continue
                candidates.append({
                    "type": "correction", "source": source_name,
                    "message": text[:2000],
                    "dedup_key": _key_without_text("cor|%s|%s" % (
                        path.stem, " ".join(text.split())[:120])),
                })
            elif rtype == "tool/result":
                err = data.get("error")
                if not isinstance(err, dict):
                    continue
                text = str(err.get("message") or "") or _dsh_record_text(data)
                if not text:
                    continue
                # classify_error_type returns a TUPLE — (None, None) for
                # unclassified/excluded text is truthy. Test the first
                # element (the type), or unfiltered tool errors become
                # hub memory rows.
                _etype = _corrections.classify_error_type(text)
                if not (_etype and _etype[0]):
                    continue
                candidates.append({
                    "type": "error_pattern", "source": source_name,
                    "message": text[:2000],
                    "dedup_key": _key_without_text("err|%s|%s" % (
                        path.stem, " ".join(text.split())[:120])),
                })
    return candidates


_OPENCODE_MAX_FILE_BYTES = 8 * 1024 * 1024
_OPENCODE_MAX_SESSION_FILES = 50


def _utc_rfc3339(epoch_ms: int) -> str:
    dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_opencode_ts(value):
    """OpenCode Turn timestamp normalization (issue #66 design step 5).

    Epoch milliseconds (int/float) become UTC RFC3339; RFC3339 strings are
    normalized to UTC; the live SDK's ``time`` object shape recurses into
    ``created``; invalid or missing values become None (a null Turn ts never
    receives newest ordering downstream). Ported byte-faithfully from
    tests/fixtures/opencode/generate_expected_turns.py — that generator is
    the byte-spec of the committed expected-turns fixtures this module must
    reproduce."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return _utc_rfc3339(int(value))
    if isinstance(value, dict):
        created = value.get("created")
        return _normalize_opencode_ts(created)
    if isinstance(value, str):
        try:
            iso = value.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def _normalize_opencode_blocks(parts):
    """OpenCode message parts -> canonical Turn blocks.

    Accepts BOTH raw shapes (issue #66 / plan R2 F1): the fixture shape
    (``{type:"text",text}`` / ``{type:"tool",name,text}``) and the live SDK
    shape (``{type:"tool",tool,state:{status,output,error}}``)."""
    blocks = []
    for part in parts or []:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "text":
            blocks.append({"type": "text", "text": part.get("text", "")})
        elif ptype == "tool":
            name = part.get("name") or part.get("tool") or ""
            state = part.get("state")
            if isinstance(state, dict):
                text = state.get("output") or state.get("error") or ""
            else:
                text = part.get("text") or ""
            blocks.append({"type": "tool", "name": name, "text": text})
    return blocks


def normalize_opencode_message(message: dict, source_path: str,
                               seq: int) -> dict:
    """Canonical OpenCode Turn normalization (issue #66 design step 5).

    A raw ``{info, parts}`` OpenCode message becomes the canonical Turn dict
    with keys in order: session_id, workdir, turn_uuid, parent_uuid, seq, ts,
    role, blocks, source_path, harness="opencode". Byte-faithful port of the
    reference implementation in tests/fixtures/opencode/
    generate_expected_turns.py (do not import the fixture file from here —
    production code never depends on test fixtures)."""
    info = message.get("info") or {}
    return {
        "session_id": info.get("sessionID") or info.get("session_id") or "",
        "workdir": info.get("worktree") or info.get("workdir") or "",
        "turn_uuid": info.get("id") or "",
        "parent_uuid": info.get("parentID") or info.get("parent_id"),
        "seq": seq,
        "ts": _normalize_opencode_ts(info.get("time")),
        "role": info.get("role") or "",
        "blocks": _normalize_opencode_blocks(message.get("parts")),
        "source_path": source_path,
        "harness": "opencode",
    }


def _mine_opencode_candidates(transcript_dir: str,
                              stats: dict | None = None) -> list[dict]:
    """Mine canonical OpenCode Turn JSONL transcripts (issue #66 design
    step 5) into review candidates.

    READ-ONLY, mirroring _mine_hermes_candidates' contract: user-role Turn
    text blocks feed the SAME corrections.detect_patterns rules the live
    hook uses; tool blocks whose output classifies as an error feed the
    error-pattern lane (classify_error_type's tuple — (None, None) is not a
    candidate). Candidates are REVIEWED before any store write; --queue is
    owned by the dispatch wrapper (cmd_mine_history_adapters), never this
    adapter. Transcript JSONL shape is upstream-owned: an unparseable line
    is skipped, never fatal. Bounded like the hermes lane: the newest
    _OPENCODE_MAX_SESSION_FILES files, each whole (an oversize file is
    skipped, not byte-truncated — the old head-biased slice silently
    dropped the file's newest turns); framing is newline-only (U+2028/
    U+0085 inside JSON strings are CONTENT, not breaks); capture-mode
    redaction runs on every candidate (same pipeline as the Claude lane)."""
    import corrections as _corr
    root = Path(transcript_dir).expanduser()
    if not root.is_dir():
        raise FileNotFoundError(str(root))
    candidates: list[dict] = []
    mode = _normalize_capture_mode(None)
    stats = _new_yield() if stats is None else stats
    found = [p for p in root.glob("*.jsonl") if p.is_file()]
    stats["files_seen"] += len(found)
    files = sorted(
        (p for p in found if p.stat().st_size <= _OPENCODE_MAX_FILE_BYTES),
        key=lambda p: p.stat().st_mtime, reverse=True)
    for path in files[:_OPENCODE_MAX_SESSION_FILES]:
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Newline-only framing (review F-002): str.splitlines() also breaks
        # on U+2028/U+0085/U+2029 — legal INSIDE JSON strings — so a string
        # containing them splits mid-record and corrupts the framing.
        lines = [ln for ln in raw.split("\n") if ln.strip()]
        source_name = "opencode-session:" + path.name
        for seq, line in enumerate(lines):
            # Whole-line try (review R8/F-008): "skipped, never fatal" —
            # a hostile line that PARSES (role-less canonical record,
            # object-shaped text, Infinity/1e23 floats) must not crash the
            # miner outside the parse-except tuple.
            try:
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    stats["lines_skipped"] += 1
                    continue
                # Two accepted record shapes: RAW {info, parts} messages (the
                # fixture family) and CANONICAL Turn records already emitted
                # by the plugin's capture engine (harness == "opencode" with a
                # blocks list) — the canonical form passes through unchanged.
                is_canonical_turn = (
                    obj.get("harness") == "opencode"
                    and isinstance(obj.get("blocks"), list)
                    and "session_id" in obj)
                if is_canonical_turn:
                    turn = dict(obj)
                    turn.setdefault("seq", seq)
                else:
                    turn = normalize_opencode_message(obj, path.name, seq)
                user_text = " ".join(
                    (b.get("text") or "") for b in turn["blocks"]
                    if isinstance(b, dict) and b.get("type") == "text").strip()
                # An empty turn (issue #724) is not a turn that was read.
                readable = user_text or any(
                    isinstance(b, dict) and b.get("type") == "tool"
                    and b.get("text") for b in turn["blocks"])
                stats["turns_parsed" if readable else "lines_skipped"] += 1
                if turn["role"] == "user" and len(user_text) >= 5:
                    assessment = _corr.assess_capture_message(user_text)
                    item_type, patterns, confidence, sentiment, decay = assessment.pattern
                    if not assessment.refusal and item_type:
                        item = {
                            "message": _sanitize_correction_message(user_text),
                            "type": item_type,
                            "patterns": patterns,
                            # PRR-013: keep the detector's per-pattern
                            # calibration (same as the hermes lane).
                            "confidence": confidence,
                            "decay_days": decay,
                            "source": source_name,
                            "project_workdir": turn.get("workdir"),
                            "dedup_key": hashlib.sha1(
                                (item_type + "\x00" + user_text)
                                .encode("utf-8", "replace")).hexdigest(),
                        }
                        # Capture-mode redaction (review R9/FB-013): the
                        # Claude-lane pipeline — sanitize -> redact; 'auto'
                        # replaces the message, manual/reviewed keeps it
                        # verbatim with the secret_warning flag.
                        redacted, n = redact_text(item["message"])
                        if n:
                            item["secret_warning"] = True
                            if mode == "auto":
                                item["message"] = redacted
                        candidates.append(item)
                for block in turn["blocks"]:
                    if not (isinstance(block, dict)
                            and block.get("type") == "tool"):
                        continue
                    err_text = str(block.get("text") or "")
                    if not err_text:
                        continue
                    # classify_error_type returns a TUPLE — test the first
                    # element (the type), or unfiltered tool output becomes a
                    # hub memory row (same guard as the deepseek lane).
                    _etype = _corr.classify_error_type(err_text)
                    if not (_etype and _etype[0]):
                        continue
                    sample = err_text[:2000]
                    redacted, n = redact_text(sample)
                    candidate = {
                        "type": "error_pattern",
                        "source": source_name,
                        "project_workdir": turn.get("workdir"),
                        "message": (redacted if (n and mode == "auto")
                                    else sample),
                        "dedup_key": _key_without_text("err|%s|%s" % (
                            path.stem, " ".join(err_text.split())[:120])),
                    }
                    if n:
                        candidate["secret_warning"] = True
                    candidates.append(candidate)
            except Exception:  # noqa: BLE001 - skipped, never fatal (R8)
                stats["lines_skipped"] += 1
                continue
    return candidates


def cmd_mine_history_adapters(*, source: str, transcript_dir: str,
                              queue: bool, as_json: bool, limit=None) -> int:
    """Dispatch for `mine-history --source codex|hermes|deepseek|opencode`.

    Same contract as the Claude lane: read-only on inputs, candidates are
    REVIEWED before any store write, --queue appends to the #47 sidecar with
    dedup_key idempotency, never auto-writes the store."""
    stats = _new_yield()
    try:
        if source == "deepseek":
            root = transcript_dir or str(Path.home() / ".dsh" / "exports")
            candidates = _mine_deepseek_candidates(root, stats)
        elif source == "codex":
            root = transcript_dir or os.environ.get("ZMEM_CODEX_MEMORY") \
                or str(Path.home() / ".codex" / "MEMORY.md")
            candidates = _mine_codex_candidates(root, stats)
        elif source == "opencode":
            # Issue #66 design step 5 precedence: --transcript-dir, then
            # ZMEM_OPENCODE_TRANSCRIPTS, then <ZMEM_DATA>/transcripts/opencode
            # (~/.zmem when ZMEM_DATA is unset). A non-directory or unreadable
            # override raises FileNotFoundError below (clean exit 1, no write).
            root = transcript_dir or os.environ.get(
                "ZMEM_OPENCODE_TRANSCRIPTS") or os.path.join(
                os.environ.get("ZMEM_DATA") or str(Path.home() / ".zmem"),
                "transcripts", "opencode")
            candidates = _mine_opencode_candidates(root, stats)
        else:
            root = transcript_dir or os.environ.get("ZMEM_HERMES_SESSIONS") \
                or str(Path.home() / ".hermes" / "sessions")
            candidates = _mine_hermes_candidates(root, stats)
    except FileNotFoundError as exc:
        print("[zmem] mine-history: no %s input found at %s (set "
              "--transcript-dir or the source's env knob)"
              % (source, exc), file=sys.stderr)
        return 1
    except ValueError as exc:
        print("[zmem] mine-history: %s" % exc, file=sys.stderr)
        return 1
    if limit is not None:
        candidates = candidates[:limit]
    if as_json:
        print(json.dumps({"source": source, "candidates": candidates,
                          "count": len(candidates), **stats}))
    else:
        print("[zmem] mine-history: %d candidate(s) from %s"
              % (len(candidates), source))
        print(_yield_line(stats))
        for c in candidates:
            print("  %s [%s]: %s" % (c["type"], c["source"],
                                     c["message"][:100]))
    _warn_no_turns(source, stats)
    if not queue:
        return 0
    # Only OpenCode currently carries an explicit per-turn workdir. Other
    # adapters expose reports but lack an authoritative project identity.
    if candidates and source != "opencode":
        print("[zmem] mine-history: --queue requires project origin metadata; "
              "this source currently supports report-only mining", file=sys.stderr)
        return 2
    try:
        import correction_queue as _cq
        if _host is None:
            raise ValueError("project namespace resolver unavailable")
        namespaces = []
        queue_candidates = []
        unresolved_skipped = 0
        namespace_by_cwd = {}
        for c in candidates:
            workdir = c.get("project_workdir")
            try:
                resolved_workdir = (isinstance(workdir, str)
                                    and Path(workdir).is_absolute()
                                    and Path(workdir).is_dir())
            except (OSError, TypeError, ValueError):
                resolved_workdir = False
            if not resolved_workdir:
                unresolved_skipped += 1
                continue
            if workdir not in namespace_by_cwd:
                try:
                    namespace_by_cwd[workdir] = _host.resolve_namespace(workdir)
                except Exception:
                    namespace_by_cwd[workdir] = None
            namespace = namespace_by_cwd[workdir]
            if (not isinstance(namespace, str) or not namespace
                    or namespace == "user:global"):
                unresolved_skipped += 1
                continue
            queue_candidates.append(c)
            namespaces.append(namespace)
    except Exception as exc:
        print("[zmem] mine-history: --queue failed (queue unavailable): %s"
              % _sanitize_exc_text(str(exc)), file=sys.stderr)
        return 2
    try:
        existing = {ns: {_key_without_text(it["dedup_key"])
                         for it in _cq.load_queue(ns)
                         if isinstance(it, dict) and it.get("dedup_key")}
                    for ns in set(namespaces)}
    except Exception:
        existing = {ns: set() for ns in namespaces}
    added = failed = 0
    harvest_skipped = 0
    for c, namespace in zip(queue_candidates, namespaces):
        if c["dedup_key"] in existing[namespace]:
            continue
        # Issue #247 parity (PR #407 review F6-1): the hermes/codex adapters
        # lane is a third transcript-driven queue writer — the same harvest
        # gate the manual hook lane and the _queue_mined lane apply.
        msg = c.get("message")
        if isinstance(msg, str) and msg:
            try:
                from corrections import is_harvest_paste as _is_harvest_paste
                if _is_harvest_paste(msg):
                    harvest_skipped += 1
                    continue
            except Exception:
                pass
        try:
            item = _cq.make_item(
                message=c["message"], type_=c["type"],
                patterns=c.get("patterns", ""),
                # PRR-013: pass the detector's own calibration through
                # (hermes candidates carry it; codex candidates fall back
                # to the documented 0.7/90 defaults).
                confidence=c.get("confidence", 0.7),
                sentiment="correction",
                decay_days=c.get("decay_days", 90), session="",
                namespace=namespace,
                # Issue #66 / plan R2 F8: explicit per-source host so no
                # opencode queue item is ever labeled hermes by the
                # fall-through below.
                host=("codex" if source == "codex"
                     else "deepseek" if source == "deepseek"
                     else "opencode" if source == "opencode" else "hermes"),
            )
            item["dedup_key"] = c["dedup_key"]
            item["source"] = "history-mine"
            if _cq.append_queue(namespace, item, allow_eviction=False):
                added += 1
                existing[namespace].add(c["dedup_key"])
            else:
                failed += 1
                print("[zmem] mine-history: candidate %s not admitted; retry after queue space is available" % item.get("id"), file=sys.stderr)
        except Exception:
            failed += 1
            print("[zmem] mine-history: candidate not admitted; retry", file=sys.stderr)
    summary = ("[zmem] mine-history: queued %d candidate(s) to originating projects "
               "(source=%s); %d already present"
               % (added, source,
                  len(queue_candidates) - added - failed - harvest_skipped))
    if unresolved_skipped:
        summary += "; %d unresolved-origin candidate(s) skipped" % unresolved_skipped
    if harvest_skipped:
        summary += "; %d harvest-paste skipped" % harvest_skipped
    if failed:
        summary += "; %d write(s) FAILED" % failed
    print(summary, file=sys.stderr if as_json else sys.stdout)
    return 2 if failed else 0

def cmd_mine_history(*, transcript_dir, all_projects: bool, days, min_count: int,
                     limit, queue: bool, as_json: bool) -> int:
    """Mine user corrections, tool rejections, and repeated tool-error patterns
    from HISTORICAL Claude Code transcripts (issue #48; PR 3/4 claude-reflect).

    READ-ONLY against transcripts AND the store: this command NEVER opens the
    ZMem store (it is dispatched before connect()). Under ``--queue`` its only
    writes are the #47 review queue and compact progress checkpoints beside the
    resolved store; candidates remain REVIEWED by an agent before any row enters
    the store (signal honesty per skills/closeout/SKILL.md).

    A ``--queue`` run holds one lock from its first checkpoint read to its last
    checkpoint write. While another run holds it, this one offers nothing and
    returns 75 (try again later).

    Host input surface is Claude Code transcripts only (host matrix; ZCode /
    Codex / Hermes out of scope by design — see README Bootstrap section).
    A missing transcript dir is a CLEAN non-zero exit with a clear message (the
    expected outcome on a ZCode/Codex-only box), not a crash; "scanned N files,
    found nothing" exits 0.
    """
    try:
        import history_mining as _hm
        import capture_quality as _capture_quality  # noqa: F401
    except Exception:
        _fail = {
            "corrections": [], "rejections": [], "error_patterns": [],
            "scanned": {"files": 0, "skipped": 0}, **_new_yield(),
        }
        if as_json:
            print(json.dumps(_fail))
        print("[zmem] mine-history: history_mining module unavailable", file=sys.stderr)
        return 2

    root = _hm.resolve_transcript_root(transcript_dir)
    # Checkpoints are shared mutable zmem state, not transcript content. Keep
    # them beside the resolved store so SessionStart's existing sweep reaches
    # them even when --transcript-dir points somewhere entirely different.
    # Read through the module (not a from-import snapshot) because store.py
    # refreshes schema.STORE_PATH from ZMEM_STORE/ZMEM_DATA on every load.
    checkpoint_root = _schema.STORE_PATH.parent
    files, missing = _hm.discover_transcripts(
        root, all_projects=bool(all_projects), project_dir=os.getcwd(), days=days)

    if missing:
        msg = (
            "[zmem] mine-history: no Claude Code transcript directory found at %s. "
            "Mining reads Claude Code history only (see README 'Bootstrap / cold "
            "start'); run --transcript-dir with a custom path, or expect no "
            "candidates on a ZCode/Codex-only box." % root
        )
        if as_json:
            print(json.dumps({
                "corrections": [], "rejections": [], "error_patterns": [],
                "scanned": {"files": 0, "skipped": 0}, **_new_yield(),
                "error": "no transcript dir",
            }))
        else:
            print(msg, file=sys.stderr)
        return 1

    def mine_found():
        return _mine_transcripts(
            files, root=root, checkpoint_root=checkpoint_root,
            all_projects=all_projects, min_count=min_count, limit=limit,
            queue=queue, as_json=as_json)

    if not queue:
        return mine_found()
    try:
        lock = _hm.acquire_run_lock(checkpoint_root)
    except OSError as exc:
        error, detail, rc = "run lock unavailable", type(exc).__name__, 2
    else:
        if lock is not None:
            try:
                return mine_found()
            finally:
                _hm.release_run_lock(lock)
        error, detail, rc = "another run is in progress", "try again later", 75
    if as_json:
        print(json.dumps({
            "corrections": [], "rejections": [], "error_patterns": [],
            "scanned": {"files": 0, "skipped": 0}, **_new_yield(),
            "error": error,
        }))
    print("[zmem] mine-history: %s (%s); nothing was offered"
          % (error, detail), file=sys.stderr)
    return rc


def _mine_transcripts(files, *, root, checkpoint_root, all_projects: bool,
                      min_count: int, limit, queue: bool, as_json: bool) -> int:
    """The run of ``cmd_mine_history`` over the transcripts it found.

    With ``queue`` the caller holds the run lock."""
    import history_mining as _hm
    import capture_quality as _capture_quality

    corrections = []
    rejections = []
    errors = []  # raw classified errors awaiting aggregation
    skipped = 0
    pending_checkpoints = []
    folder_namespaces = {}
    unresolved_folders = set()
    namespace_by_cwd = {}

    def origin_of(path):
        """The one namespace a transcript's records name, or None."""
        # Provenance can be inherited within one transcript, including
        # metadata before a suffix checkpoint, never across sessions.
        # Refuse an oversized/unreadable transcript rather than guessing.
        origins = set()
        invalid_origin = False
        try:
            if path.stat().st_size > 16 * 1024 * 1024:
                raise ValueError("transcript too large for origin check")
            # Only LF delimits JSONL records. str.splitlines() also treats
            # Unicode separators inside JSON strings as record boundaries.
            content = _hm.complete_records(path.read_bytes()).decode("utf-8")
            for line in content.split("\n"):
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(record, dict) or "cwd" not in record:
                    continue
                cwd = record["cwd"]
                if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir() or not _host:
                    invalid_origin = True
                    continue
                if cwd not in namespace_by_cwd:
                    namespace_by_cwd[cwd] = _host.resolve_namespace(cwd)
                ns = namespace_by_cwd[cwd]
                if (not isinstance(ns, str) or not ns
                        or ns == "user:global"):
                    invalid_origin = True
                else:
                    origins.add(ns)
        except (ValueError, TypeError, OSError, UnicodeDecodeError):
            invalid_origin = True
        if invalid_origin or len(origins) != 1:
            return None
        return next(iter(origins))

    def extract(path, folder, text):
        """The corrections, rejections and classified errors in ``text``."""
        # One record at a time: a cut fence must not pair with the end marker
        # of a later record and remove the corrections between them.
        text = "\n".join(
            _capture_quality.strip_zmem_fence(line)
            for line in text.split("\n"))
        found = _mine_corrections_from_transcript(path, folder, text=text)
        details, rejs = _failures_from_transcript(str(path), text=text)
        classified = []
        for d in details:
            etext = d.get("error")
            etype, guideline = _classify_error_type(etext) if etext else (None, None)
            if not etype:
                continue
            classified.append({
                "error_type": etype,
                "content": _sanitize_error_text(etext, _SAMPLE_EXTRACT_LIMIT),
                "project_folder": folder,
                "suggested_guideline": guideline,
            })
        return found, rejs, classified

    def hashes(found):
        return {_hm.correction_key(c.get("message")) for c in found} - {""}

    from corrections import PROJECT_SPECIFIC_ERROR_PATTERNS
    guidelines = {etype: text for etype, _, text in PROJECT_SPECIFIC_ERROR_PATTERNS}
    stats = _new_yield(len(files))
    can_refresh = True
    unreadable = []
    for path, folder in files:
        turns, lines = _hm.count_turns(path)
        stats["turns_parsed"] += turns
        stats["lines_skipped"] += lines
        if not _hm.is_cc_transcript(path):
            skipped += 1
            continue
        session = path.stem
        try:
            # The retries take about 1 s: after one failure, try once each.
            checkpoint = _hm.read_suffix_checkpoint(
                checkpoint_root, path, session, retry=not unreadable)
        except OSError as exc:
            # Not a first run: that would offer the whole history again.
            unreadable.append(str(
                checkpoint_root / "history-checkpoints"
                / _hm._checkpoint_identity(path, session)[2]))
            print("[zmem] mine-history: skipping a transcript in %s: its "
                  "checkpoint %s cannot be read (%s)"
                  % (folder, unreadable[-1], type(exc).__name__),
                  file=sys.stderr)
            skipped += 1
            continue
        try:
            suffix, next_checkpoint = _hm.mine_transcript_suffix(path, checkpoint)
        except (OSError, UnicodeDecodeError, ValueError):
            skipped += 1
            continue
        found, rejs, file_errors = extract(path, folder, suffix)
        # Corrections already offered while --limit held this transcript back.
        offered = set(checkpoint.get("offered", []))
        file_corrections = [
            c for c in found
            if _hm.correction_key(c.get("message")) not in offered]
        for r in rejs:
            r["project_folder"] = folder
            r["transcript"] = str(path)
            rejections.append(r)
        # A held transcript is read again: leave out the errors that were
        # already part of an offered pattern.
        counted = next_checkpoint.pop("counted", {})
        window = Counter(e["error_type"] for e in file_errors)
        skip = Counter(counted)
        fresh = []
        for e in reversed(file_errors):
            if skip[e["error_type"]] > 0:
                skip[e["error_type"]] -= 1
            else:
                fresh.append(e)
        file_errors = fresh[::-1]
        if queue and (file_corrections or file_errors):
            namespace = origin_of(path)
            if namespace is not None:
                folder_namespaces.setdefault(folder, set()).add(namespace)
            elif checkpoint.get("held"):
                # Only this transcript waits. Write its checkpoint again, so
                # that `sweep` does not delete it by age while it waits.
                print("[zmem] mine-history: skipping held transcript with an "
                      "unresolved origin in %s; it is offered when its "
                      "project can be resolved" % folder, file=sys.stderr)
                if not can_refresh:
                    continue
                try:
                    _hm.write_suffix_checkpoint(
                        checkpoint_root, path, session, checkpoint)
                except (OSError, ValueError) as exc:
                    # Each try can wait 1 s. A later run refreshes the others.
                    can_refresh = False
                    print("[zmem] mine-history: could not refresh a held "
                          "checkpoint (%s)" % type(exc).__name__,
                          file=sys.stderr)
                continue
            else:
                unresolved_folders.add(folder)
        corrections.extend(file_corrections)
        errors.extend(file_errors)
        carried = next_checkpoint.get("pending", {})
        pending_checkpoints.append({
            "path": path, "session": session, "folder": folder,
            "state": next_checkpoint, "offered": offered,
            "keys": hashes(file_corrections),
            "carried": carried,
            "new": Counter(e["error_type"] for e in file_errors),
            "window": window, "counted": counted,
            "fresh": bool(file_corrections or file_errors),
            "left_out": False,
        })

    # Counted by earlier runs; no text was stored. Fresh transcripts have
    # settled their folder's namespace by now.
    carried_errors = []
    for p in pending_checkpoints:
        folder = p["folder"]
        if not p["carried"]:
            continue
        if queue and not p["fresh"]:
            namespace = origin_of(p["path"])
            known = folder_namespaces.get(folder, set())
            if namespace is None or (known and known != {namespace}):
                p["left_out"] = True
                continue
            folder_namespaces.setdefault(folder, set()).add(namespace)
        for etype, count in p["carried"].items():
            carried_errors.append({
                "error_type": etype, "content": "", "project_folder": folder,
                "suggested_guideline": guidelines.get(etype), "count": count,
            })

    corrections = _hm.dedupe_corrections(corrections)
    error_patterns = _aggregate_errors(errors + carried_errors,
                                       min_occurrences=min_count)
    for e in error_patterns:
        e["sample_errors"] = [s for s in e["sample_errors"] if s]
    _redact_error_pattern_samples(error_patterns)  # PRR-001: --json samples never leak
    emitted = {(e["project_folder"], e["error_type"]) for e in error_patterns}
    cut = []
    if limit is not None:
        if queue:
            # A folder that cannot be queued must not use up the limit.
            corrections.sort(key=lambda c: (
                c["project_folder"] in unresolved_folders
                or len(folder_namespaces.get(c["project_folder"], ())) != 1))
        corrections, cut = corrections[:limit], corrections[limit:]
    cut_keys = {(c["project_folder"], _hm.correction_key(c["message"]))
                for c in cut}

    report = {
        "corrections": corrections,
        "rejections": rejections,
        "error_patterns": error_patterns,
        "scanned": {"files": len(files), "skipped": skipped},
        **stats,
    }
    if unreadable:
        report["error"] = "checkpoint unreadable"
        report["unreadable_checkpoints"] = unreadable

    if not all_projects and not files:
        # Scoped discovery found nothing for the current project: make the
        # likely cause obvious instead of a bare "scanned 0" rc 0 (PRR-009).
        print("[zmem] mine-history: no Claude Code transcript folder matched the "
              "current project under %s; try --all-projects to scan every project "
              "or --transcript-dir for a custom root." % root, file=sys.stderr)

    if as_json:
        print(json.dumps(report))
    else:
        print("[zmem] mine-history: scanned %d file(s), skipped %d, %d correction(s), "
              "%d rejection(s), %d error pattern(s)"
              % (len(files), skipped, len(corrections), len(rejections), len(error_patterns)))
        print(_yield_line(stats) + " (whole files, not only what is new)")
        if rejections:
            print("  rejections:")
            for r in rejections:
                print("    - %s: %s [%s]" % (r.get("tool"), r.get("reason"),
                                             r.get("project_folder")))
        for c in corrections:
            warn = "[secret] " if c.get("secret_warning") else ""
            print("  %scorrection %s (x%d) [%s]: %s"
                  % (warn, c.get("type"), c.get("occurrences", 1),
                     c.get("project_folder"), c.get("message")))
        for e in error_patterns:
            print("  error %s x%d (priority %.2f) [%s]: %s"
                  % (e.get("error_type"), e.get("count"), e.get("review_priority"),
                     e.get("project_folder"), (e.get("suggested_guideline") or "")))

    _warn_no_turns("claude-code", stats)

    queue_origin_failed = False
    if queue:
        folders = {str(row.get("project_folder") or "") for key in ("corrections", "error_patterns") for row in report[key]}
        if not folders:
            print("[zmem] mine-history: no new candidates", file=sys.stderr if as_json else sys.stdout)
        skipped_folders = {
            folder for folder in folders
            if folder in unresolved_folders or len(folder_namespaces.get(folder, set())) != 1
        }
        for folder in sorted(skipped_folders):
            print("[zmem] mine-history: skipping unresolved project folder %s; "
                  "its checkpoint was not advanced" % folder, file=sys.stderr)
        eligible_folders = folders - skipped_folders
        if skipped_folders and not eligible_folders:
            queue_origin_failed = True
            print("[zmem] mine-history: project namespace unresolved or ambiguous; "
                  "retry with valid origin metadata", file=sys.stderr)
        refused: list = []
        queue_failed = 0
        for folder in sorted(eligible_folders):
            scoped = dict(report)
            for key in ("corrections", "error_patterns"):
                scoped[key] = [row for row in report[key] if str(row.get("project_folder") or "") == folder]
            before = len(refused)
            queue_result = _queue_mined(
                scoped, host=os.environ.get("ZMEM_HOST") or "cli",
                as_json=as_json, namespace=next(iter(folder_namespaces[folder])),
                refused=refused)
            if queue_result != 0:
                # Without the refused items nothing is known to be queued.
                if len(refused) == before:
                    return queue_result
                queue_failed = queue_result
        for row in refused:
            folder = str(row.get("project_folder") or "")
            if "message" in row:
                cut_keys.add((folder, _hm.correction_key(row["message"])))
            else:
                emitted.discard((folder, row["error_type"]))
        try:
            for p in pending_checkpoints:
                folder = p["folder"]
                if folder in unresolved_folders or folder in skipped_folders:
                    continue
                read = p["state"]
                counts = Counter(p["carried"])
                used = set() if p["left_out"] else {
                    etype for etype in counts + p["new"]
                    if (folder, etype) in emitted}
                cut_here = {k for k in p["keys"] if (folder, k) in cut_keys}
                state = dict(read)
                if cut_here:
                    # --limit cut some: read these bytes again next time and
                    # remember what was offered. Their errors recount then.
                    state.update(
                        held=True, offset=read["resume_offset"],
                        prefix_sha256=read["resume_sha256"],
                        offered=sorted(p["offered"] | (p["keys"] - cut_here)),
                        counted=dict(p["counted"], **{
                            etype: n for etype, n in p["window"].items()
                            if (folder, etype) in emitted}),
                        counted_offset=read["offset"],
                        counted_sha256=read["prefix_sha256"])
                else:
                    counts.update(p["new"])
                state["pending"] = {
                    etype: n for etype, n in counts.items()
                    if etype not in used}
                _hm.write_suffix_checkpoint(
                    checkpoint_root, p["path"], p["session"], state)
        except (OSError, ValueError) as exc:
            print("[zmem] mine-history: checkpoint update failed; progress "
                  "not advanced (%s)" % type(exc).__name__, file=sys.stderr)
            return 2
        if queue_failed:
            return queue_failed
    return 2 if queue_origin_failed or unreadable else 0

def cmd_queue_list(*, namespace: str, as_json: bool) -> int:
    """List a namespace's live-capture correction candidates (issue #47).

    Always read-only and STORE-INDEPENDENT: it reads the sidecar queue file via
    correction_queue, never the ZMem store, so it is dispatched BEFORE
    connect() — a bad/locked/missing store can never block closeout review
    (same policy as `failures`/`corrections`/`sweep`). Fail-open: an unreadable
    queue yields no items without raising, and is named (`unreadable`), as are
    damaged copies kept aside (`kept_copies`), so it never looks empty.

    The emitted `items[]` shape is a superset of cmd_corrections' item (it adds
    schema_version/id/timestamp/session/namespace/host/source), so the closeout
    Step 0.5 review rubric is identical to transcript mining.
    """
    hidden: dict = {}
    try:
        import correction_queue as _cq
        items = _cq.load_queue(namespace, report=hidden)
    except Exception:
        items = []
    unreadable, kept = hidden.get("unreadable"), hidden.get("kept")
    if items:
        from redaction import REDACTED_SECRET, redact_secret_like_text

        redaction_failed = False
        for item in items:
            checked_at_capture = item.pop("_message_secret_checked", None) is True
            if not item.get("secret_warning"):
                continue
            try:
                message, redactions = redact_secret_like_text(str(item.get("message") or ""))
            except Exception:
                item["message"] = REDACTED_SECRET
                redaction_failed = True
                continue
            # Older flags can refer to either the body or auxiliary fields.
            # Only preserve unmatched text when the writer checked this body.
            item["message"] = message if redactions or checked_at_capture else REDACTED_SECRET
        if redaction_failed:
            print("[zmem] queue-list: some messages could not be checked and were hidden",
                  file=sys.stderr)
    if as_json:
        report = {"count": len(items), "items": items}
        if unreadable:
            report["unreadable"] = unreadable
        if kept:
            report["kept_copies"] = {"count": len(kept), "files": kept}
        print(json.dumps(report))
        return 0
    if unreadable:
        print("[zmem] queue-list: the queue cannot be read: %s" % unreadable)
    if kept:
        print("[zmem] queue-list: %d damaged queue file(s) kept aside: %s; "
              "queue-clear --all deletes them AND every pending item"
              % (len(kept), ", ".join(kept)))
        if any(".handled.corrupt-" in name for name in kept):
            print("[zmem] queue-list: the record of reviewed candidates was "
                  "damaged; candidates already reviewed can be offered again")
    if not items:
        if not unreadable:
            print("(no correction candidates pending)")
        return 0
    for it in items:
        flag = "[stale] " if it.get("stale") else ""
        warning = "[secret] " if it.get("secret_warning") else ""
        print("- %s%s[%s] %s" % (flag, warning, it.get("type", "?"), it.get("message", "")))
    return 0

def cmd_queue_clear(*, namespace: str, ids, clear_all: bool, drop_stale: bool) -> int:
    """Clear processed/deferred live-capture correction candidates (issue #47).

    Operates on the STORE-INDEPENDENT sidecar queue file (never the store), so
    it dispatches BEFORE connect() like queue-list. --id removes specific
    items (closeout clears processed ones and leaves deferred in place);
    --all empties the whole namespace queue; --drop-stale prunes stale items
    with confidence < 0.6. The three are mutually exclusive (argparse group),
    so --all is never silently dropped. Contention and write failures return
    a retryable error without reporting removals; a failed --all names the
    damaged copies it had already deleted.
    """
    deleted: list = []
    try:
        import correction_queue as _cq
        if clear_all:
            # Report the atomic clear operation's result. A separate pre-count
            # races with concurrent writers and can misreport the removed count.
            removed = _cq.clear_queue(namespace, deleted_corrupt=deleted)
            print("[zmem] queue-clear: cleared %s (%d item(s))" % (namespace, removed))
            if deleted:
                print("[zmem] queue-clear: deleted %d corrupt queue file(s)"
                      % len(deleted))
            return 0
        removed = _cq.clear_queue(namespace, ids=ids or None, drop_stale=drop_stale)
        print("[zmem] queue-clear: removed %d item(s) from %s" % (removed, namespace))
        return 0
    except TimeoutError:
        print("[zmem] queue-clear: queue is busy; no items were removed; "
              "retry after the active writer finishes")
        return 2
    except OSError as exc:
        what = ("read failed" if type(exc).__name__ == "QueueReadError"
                else "write failed")
        print("[zmem] queue-clear: %s; no items were removed; "
              "retry after checking storage (%s)"
              % (what, _sanitize_exc_text(str(exc))))
        if deleted:
            print("[zmem] queue-clear: partly done: %d damaged queue file(s) "
                  "already deleted: %s" % (len(deleted), ", ".join(deleted)))
        return 2
    except Exception:
        print("[zmem] queue-clear: failed (queue untouched)")
        return 2


# Issue #260: queue-add stamps a source distinct from make_item's hard-coded
# "live-capture" and mine-history's "history-mine" so queue-list consumers
# (and the closeout rubric) can tell a closeout-authored note from an
# automatically captured or mined candidate. make_item has no `source`
# parameter by design; the post-call dict stamp is the same precedented
# extension point _queue_mined uses for "history-mine" (see above).
QUEUE_ADD_SOURCE = "closeout-note"


def cmd_queue_add(*, namespace: str, message: str, type_: str,
                  patterns: str = "", confidence: float = 0.7,
                  sentiment: str = "note", decay_days: int = 90,
                  as_json: bool = False) -> int:
    """Append a cheap closeout note to a namespace's queue (issue #260).

    Store-independent like queue-list/queue-clear (dispatches BEFORE
    connect()): no store connect, no embedding, no dedup/supersede matching —
    the whole point is cheap now, reviewed later. Builds the item with the
    UNCHANGED correction_queue.make_item (capture-policy secret redaction
    resolved from ZMEM_CAPTURE_MODE: auto stores the redacted form, manual
    keeps the original with secret_warning) and appends via the UNCHANGED
    append_queue (atomic temp + os.replace, MAX_QUEUE_SIZE oldest-drop cap),
    then stamps the source. --patterns/--sentiment are free agent text on
    this path (the hook derives them from a bounded detector), so they are
    redacted here before make_item sees them and flag secret_warning when
    redaction fired. A failed append is reported honestly with rc 1 —
    as queue-clear reports its own failures with rc 2; the
    caller RELIES on this write having landed.
    """
    if not (message or "").strip():
        print("[zmem] queue-add: --message must be non-empty", file=sys.stderr)
        return 2
    # Reviewer PRR-001/PRR-004 (PR #295 feedback): non-finite confidence would
    # serialize as non-standard JSON (NaN/Infinity) that strict queue
    # consumers reject AND make the item permanently immune to
    # `queue-clear --drop-stale` (NaN < 0.6 is False); decay_days < 1 makes
    # _flag_stale never mark the item stale — same unprunable outcome.
    if not (math.isfinite(confidence) and 0.0 <= confidence <= 1.0):
        print("[zmem] queue-add: --confidence must be a finite value "
              "between 0.0 and 1.0", file=sys.stderr)
        return 2
    if decay_days < 1:
        print("[zmem] queue-add: --decay-days must be at least 1",
              file=sys.stderr)
        return 2
    # Reviewer PRR-003: the store write path rejects content over
    # MAX_CONTENT_CHARS at promotion time; enforce the same bound here so an
    # oversized note cannot wedge itself into a MAX_QUEUE_SIZE slot it can
    # never promote out of.
    try:
        from storelib.schema import MAX_CONTENT_CHARS
    except ImportError:
        MAX_CONTENT_CHARS = 65536
    if len(message) > MAX_CONTENT_CHARS:
        print("[zmem] queue-add: --message is %d chars, over the %d "
              "store limit; a note this large could never be promoted"
              % (len(message), MAX_CONTENT_CHARS), file=sys.stderr)
        return 2
    # A hub client refuses a namespace that holds a credential, before the name
    # is in a file name on this disk (issue #758). The hooks do the same.
    try:
        from capture_quality import remote_namespace_refused
        refused = ("namespace_secret_like"
                   if remote_namespace_refused(namespace) else "")
    except Exception:
        refused = "namespace_check_unavailable"
    if refused:
        print("[zmem] queue-add: %s: the note was not queued" % refused,
              file=sys.stderr)
        return 2
    try:
        import correction_queue as _cq
        # Reviewer PRR-002 (PR #295 feedback, critic-confirmed): make_item
        # redacts only `message`; patterns/sentiment pass through verbatim.
        # The hook feeds these fields from corrections.detect_patterns
        # (bounded names / fixed enum), but queue-add takes free agent text,
        # so redact here and surface a warning like the message path does.
        from redaction import redact_secret_like_text
        patterns, patterns_redactions = redact_secret_like_text(patterns)
        sentiment, sentiment_redactions = redact_secret_like_text(sentiment)
        item = _cq.make_item(
            message=message, type_=type_, patterns=patterns,
            confidence=confidence, sentiment=sentiment,
            decay_days=decay_days, session="",
            namespace=namespace,
            host=os.environ.get("ZMEM_HOST") or "cli",
        )
        if patterns_redactions or sentiment_redactions:
            if not item.get("secret_warning"):
                item["_message_secret_checked"] = True
            item["secret_warning"] = True
        item["source"] = QUEUE_ADD_SOURCE
        admission = _cq.admit_queue(namespace, item)
        ok = admission["ok"]
    except Exception:
        ok = False
    if not ok:
        print("[zmem] queue-add: failed (queue untouched)", file=sys.stderr)
        return 1
    if as_json:
        result = {"ok": True, "id": item["id"],
                  "namespace": namespace, "source": QUEUE_ADD_SOURCE}
        if admission.get("evicted_id") is not None:
            result["evicted_id"] = admission["evicted_id"]
        print(json.dumps(result))
    else:
        print("[zmem] queue-add: queued note %s to %s (source=%s)"
              % (item["id"][:8], namespace, QUEUE_ADD_SOURCE))
        if admission.get("evicted_id") is not None:
            print("[zmem] queue-add: evicted queue item %s" % admission["evicted_id"])
    return 0


def cmd_convention_drift(conn, *, namespace: str, as_json: bool) -> int:
    """Surface live `convention` rows a queued correction contradicts
    (issue #261, Workstream R PR 5).

    Match every queued correction (including stale items) against live
    conventions in its namespace. A polarity disagreement must share at
    least one content stem. Return candidates for review without altering
    memories or queue entries. The caller sets the read connection budget.
    """
    try:
        import correction_queue as _cq
        items = _cq.load_queue(namespace)
    except Exception:
        items = []
    messages = []
    for it in items:
        msg = it.get("message")
        if isinstance(msg, str) and msg.strip():
            messages.append(msg)
    # Function-local import (the dedup_polarity_conflict pattern):
    # consolidate imports write/sync at module top and sync imports this
    # module, so a module-level import would cycle.
    from storelib.consolidate import _polarity_signature, _predicate_tokens
    pairs = [(_polarity_signature(m), _predicate_tokens(m)) for m in messages]
    candidates = []
    if pairs:
        rows = conn.execute(
            "SELECT id, content FROM memory "
            "WHERE namespace=? AND type='convention' AND superseded_at IS NULL "
            "ORDER BY ingestion_ts DESC",
            (namespace,),
        )
        for row in rows:
            content = row["content"] or ""
            row_polarity = _polarity_signature(content)
            row_tokens = _predicate_tokens(content)
            if any(pol != row_polarity and tokens & row_tokens for pol, tokens in pairs):
                preview = "" if as_json else " ".join(content.split())[:80]
                candidates.append((row["id"], preview))
    if as_json:
        print(json.dumps({"candidates": [{"id": row_id} for row_id, _ in candidates]}))
        return 0
    if not candidates:
        print("(no convention-drift candidates)")
        return 0
    for row_id, preview in candidates:
        print("- %s :: %s" % (row_id, preview))
    return 0


# ---------------------------------------------------------------------------
# Issue #71 E: promote-store — one-shot merge of a leftover second store into
# the canonical one. Optional companion to doctor's `second-stores` check.
# ---------------------------------------------------------------------------

# Columns promoted from the source store, in _validate_sync_row's vocabulary.
# Anything the source lacks is simply absent -> the validator's documented
# default applies (e.g. pre-v11 sources have no taint -> "" -> validator
# normalizes). Never invents values the validator would not accept.
# PRR-014: merged_from / trust_score / applied_count / violated_count are in
# the projection so a v11+ source keeps its dedup lineage, trust, and
# usage-feedback history instead of being silently reset to validator
# defaults; sources that predate those columns simply omit them.
_PROMOTE_COLUMNS = (
    "id", "namespace", "type", "content", "tags", "source_ref", "confidence",
    "signal", "ingestion_ts", "valid_from", "valid_until", "update_of",
    "taint", "superseded_at", "supersede_reason",
    "merged_from", "trust_score", "applied_count", "violated_count", "state_rev",
    "path_pattern",
)

# PRR-015: associated (non-derivable) tables promoted alongside memory rows —
# associative links (v11) and episode containers/memberships (v13). Each
# entry carries its NATURAL key columns: memory_link has no id (its uniqueness
# is the (src_id, dst_id, relation) triple); episode_memory's PK is the
# (episode_id, memory_id) pair; episode has a plain id PK.
_ASSOCIATED_TABLES = (
    ("memory_link", ("src_id", "dst_id", "relation")),
    ("episode", ("id",)),
    ("episode_memory", ("episode_id", "memory_id")),
)


def cmd_promote_store(conn: sqlite3.Connection, *, from_path: str,
                      dry_run: bool = False) -> int:
    """Merge eligible source rows from another zmem store (#505).

    Expired and ``untrusted_web`` memories and their dependent associations
    are excluded from the derived destination projection.
    Read-only on the source (opened mode=ro; it may even be an old schema —
    the column intersection below skips columns it does not have, and a
    NEWER source schema is refused outright: promoting v14 rows into a v13
    store would demote trust/lineage the destination cannot represent).
    Source ids are PRESERVED, so re-running is a no-op (_ingest_row's
    existing-local-row short-circuit makes the whole command idempotent —
    the issue's 'capture-mode auto, idempotent IDs' requirement).

    Rows are marshaled through the EXISTING _validate_sync_row contract owner
    (the same gate ingest-jsonl applies to remote data) and applied via
    _ingest_row with capture-mode 'manual': store-originated rows are
    curated by definition, so content stays verbatim while the advisory
    secret scan still reports anything suspicious. No vec rows are invented
    here — the destination's normal reembed/embeddings lane owns vectors
    (same as ingest-jsonl).

    --dry-run reports row outcomes and stable association tallies: memory_link,
    episode_memory and memory_expiry count copied records; each *_excluded_skipped
    counter counts source records omitted because an endpoint was excluded.
    """
    src = Path(from_path).expanduser()
    if not src.is_file():
        print(f"[zmem] promote-store: source store not found: {src}")
        return 1

    # Schema negotiation: refuse a NEWER source (no trust demotion).
    def _read_version(path: Path) -> int:
        try:
            c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                row = c.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()
                return int(row[0]) if row else 1
            finally:
                c.close()
        except (sqlite3.Error, ValueError):
            return 1

    src_ver = _read_version(src)
    dst_row = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'").fetchone()
    dst_ver = int(dst_row[0]) if dst_row else 1
    if src_ver > dst_ver:
        print(f"[zmem] promote-store: refusing: source schema v{src_ver} is "
              f"newer than this store's v{dst_ver}; upgrade this client first")
        return 1

    sconn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    sconn.row_factory = sqlite3.Row
    try:
        src_cols = {r["name"] for r in sconn.execute("PRAGMA table_info(memory)")}
        cols = [c for c in _PROMOTE_COLUMNS if c in src_cols]
        rows = [dict(r) for r in sconn.execute(
            f"SELECT {', '.join(cols)} FROM memory").fetchall()]
        expiry_cols: list[str] = []
        try:
            expiry_cols = [r["name"] for r in
                           sconn.execute("PRAGMA table_info(memory_expiry)")]
        except sqlite3.Error:
            expiry_cols = []
        for row in rows:
            row["_expiry_unread"] = False
        from storelib.recall import _annotate_expiry, derived_lane_ineligible
        if expiry_cols:
            _annotate_expiry(sconn, rows)
        excluded_reasons = {
            row["id"]: reason for row in rows
            if (reason := derived_lane_ineligible(row)) is not None
        }
        excluded_ids = set(excluded_reasons)
        # PRR-015: capture the source's ASSOCIATED-table shapes and pre-read
        # their rows while the read-only source connection is open. Bounded:
        # links/episode memberships are small relative to memory rows.
        sconn_cols_cache: dict[str, list[str]] = {}
        assoc_rows: dict[str, list[tuple]] = {}
        for table, _pk in _ASSOCIATED_TABLES:
            try:
                tcols = [r["name"] for r in
                         sconn.execute(f"PRAGMA table_info({table})")]
            except sqlite3.Error:
                tcols = []
            if not tcols:
                continue
            sconn_cols_cache[table] = tcols
            assoc_rows[table] = sconn.execute(
                f"SELECT {', '.join(tcols)} FROM {table}").fetchall()
        # #324: pre-read the v15 expiry side table the same way. It is
        # deliberately NOT an _ASSOCIATED_TABLES entry: its copy is
        # parent-outcome-aware (the apply pass below skips tombstoned and
        # dedup-remapped parents), which the generic INSERT OR IGNORE loop
        # cannot express — and foreign keys are inert, so nothing else would
        # stop a revived orphan.
        expiry_rows: list[tuple] = []
        if expiry_cols:
            expiry_rows = sconn.execute(
                f"SELECT {', '.join(expiry_cols)} FROM memory_expiry"
            ).fetchall()
    finally:
        sconn.close()

    # Destination table columns (for the associated-table intersection).
    dst_tables: dict[str, list[str]] = {}
    for table, _pk in _ASSOCIATED_TABLES:
        try:
            dst_tables[table] = [r["name"] for r in
                                 conn.execute(f"PRAGMA table_info({table})")]
        except sqlite3.Error:
            dst_tables[table] = []

    def sconn_read(table: str, common: list[str]) -> list[tuple]:
        """Project the pre-read associated rows onto the destination's common
        column order (PRR-015)."""
        out = []
        for srow in assoc_rows.get(table, []):
            out.append(tuple(srow[c] for c in common))
        return out

    # Lazy import avoids a module-level cycle (sync imports write; mine is
    # imported by cli alongside both).
    from storelib import generation as _store_generation
    from storelib.path_pattern import has_column, usable_pattern
    from storelib.schema import _commit, _normalize_content, now_iso
    from storelib.sync import _ingest_row, _validate_sync_row, _is_purged
    from storelib.write import _DURABLE_KEEPER_FILTER, _expired_state_row

    # Pair new state rows with their expiry so subsequent rows in this
    # promotion see their real lifetime. The final pass still handles existing
    # parents, unsupported shapes, and rows the memory pass remapped.
    paired_expiries = {}
    if set(expiry_cols) == {"memory_id", "inject_until", "expiry_class"}:
        for expiry_row in expiry_rows:
            record = dict(zip(expiry_cols, expiry_row))
            paired_expiries[record["memory_id"]] = record
    inserted_expiries: set[str] = set()
    # Source rows whose deadline renews an equal, expired destination row.
    renewed_expiries: set[str] = set()
    planned_existing_expiries: set[str] = set()
    has_expiry_table = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_expiry'"
    ).fetchone())
    if has_expiry_table and paired_expiries:
        # Repair existing live parents before duplicate selection, in either
        # source order. An expiry already present in the destination wins.
        repair = None
        for row in rows:
            mid = row["id"]
            if (mid not in paired_expiries or mid in excluded_ids
                    or row.get("type") != "state" or row.get("superseded_at")):
                continue
            # This read avoids taking a write lock for an existing expiry.
            # The insert still checks liveness and handles a concurrent winner.
            if conn.execute(
                "SELECT 1 FROM memory WHERE id=? AND type='state' "
                f"AND superseded_at IS NULL {_DURABLE_KEEPER_FILTER}",
                (mid,),
            ).fetchone() is None:
                continue
            if dry_run:
                planned_existing_expiries.add(mid)
                continue
            record = paired_expiries[mid]
            # The parent check and insert share one statement. If another
            # writer supplied an expiry first, preserve that destination row.
            repair = conn.execute(
                "INSERT INTO memory_expiry (memory_id, inject_until, expiry_class) "
                "SELECT id, ?, ? FROM memory WHERE id=? AND type='state' "
                "AND superseded_at IS NULL ON CONFLICT(memory_id) DO NOTHING",
                (record["inject_until"], record["expiry_class"], mid),
            )
            if repair.rowcount:
                _store_generation.bump_mutation_generation(conn)
                inserted_expiries.add(mid)
        if repair is not None:
            _commit(conn)

    tallies: dict[str, int] = {}
    defaulted: dict[str, int] = {}
    malformed = 0
    # Review-minor fix: project the existing-id short-circuit in dry-run too
    # (the destination's id set), so the dry-run summary accounts for EVERY
    # source row.
    dry_skip_ids: set[str] = set()
    # #324 + #493 AC2: the dry-run projection models the POST-PASS live
    # destination, mirroring _ingest_row's decision order (existing-id /
    # tombstone -> purged denial -> pointer bypass -> history insert ->
    # exact-candidate fold with subject veto -> own-id landing), so the
    # operator-planning tallies match a real promote. Simulated keepers
    # carry the fields the fold rules read; the model is pass-local and
    # never written (dry purity unchanged). Known projection limits,
    # disclosed: the semantic-similarity fold lane (near-neighbor folds
    # without a content_norm match) and the #61 polarity guard are not
    # modeled — the projection can under-predict folds for those rows.
    dry_live_model: dict[str, dict] = {}
    dry_tombstoned: set[str] = set()
    dry_renewed: set[str] = set()
    if dry_run:
        pattern_column = "path_pattern" if has_column(conn) else "''"
        try:
            dry_skip_ids = {
                r[0] for r in conn.execute("SELECT id FROM memory")}
            for _r in conn.execute(
                    "SELECT id, namespace, content_norm, tags, type, "
                    "source_ref FROM memory WHERE superseded_at IS NULL"):
                dry_live_model[_r["id"]] = {
                    "namespace": _r["namespace"],
                    "content_norm": _r["content_norm"],
                    "tags": _r["tags"], "type": _r["type"],
                    "source_ref": _r["source_ref"], "simulated": False}
        except sqlite3.Error:
            dry_skip_ids = set(dry_live_model)

        def _dry_exact_keeper(validated: dict, norm: str, *, durable_only: bool) -> str | None:
            """First compatible exact keeper, mirroring the real detector's
            order: destination-original rows (rowid-ascending, bounded by
            SUBJECT_MAX_EXACT_CANDIDATES, pointer-excluded, #376 subject
            fall-through) before earlier simulated landings (insertion
            order). Pointer-rows never fold (identity-bearing), and rows with
            different path patterns never merge."""
            from storelib import subject as _subject
            from storelib.write import (SUBJECT_MAX_EXACT_CANDIDATES,
                                        _has_knowledge_prefix)
            try:
                repair_count = len(planned_existing_expiries) if durable_only else 0
                _rows = conn.execute(
                    "SELECT id, tags, type FROM memory "
                    "WHERE namespace=? AND content_norm=? "
                    "AND superseded_at IS NULL "
                    "AND (source_ref IS NULL OR source_ref NOT LIKE "
                    "'knowledge:%') "
                    f"{_DURABLE_KEEPER_FILTER if durable_only else ''}"
                    f"AND {pattern_column}=? ORDER BY rowid LIMIT ?",
                    (validated["namespace"], norm, validated.get("path_pattern", ""),
                     SUBJECT_MAX_EXACT_CANDIDATES + repair_count))
                admitted_count = 0
                for _r in _rows:
                    if durable_only and _r["id"] in planned_existing_expiries:
                        continue
                    admitted_count += 1
                    if admitted_count > SUBJECT_MAX_EXACT_CANDIDATES:
                        break
                    if _r["id"] in dry_tombstoned:
                        continue
                    if not _subject.incompatible(
                            validated.get("tags"), validated.get("type"),
                            _r["tags"], _r["type"]):
                        return _r["id"]
            except sqlite3.Error:
                pass
            for _kid, _k in dry_live_model.items():
                if not _k.get("simulated"):
                    continue
                if (_k["namespace"] != validated["namespace"]
                        or _k["content_norm"] != norm
                        or _k["path_pattern"] != validated.get("path_pattern", "")
                        or (durable_only and _k["expiring"])
                        or _has_knowledge_prefix(_k["source_ref"])):
                    continue
                if not _subject.incompatible(
                        validated.get("tags"), validated.get("type"),
                        _k["tags"], _k["type"]):
                    return _kid
            return None
    for row in rows:
        if row["id"] in excluded_ids:
            reason = excluded_reasons[row["id"]]
            key = f"excluded_{reason}"
            tallies[key] = tallies.get(key, 0) + 1
            continue
        obj = {c: row[c] for c in cols if row[c] is not None}
        try:
            validated = _validate_sync_row(obj)
        except ValueError as exc:
            malformed += 1
            if dry_run:
                print(f"[zmem] promote-store: would skip one malformed row "
                      f"({exc})")
            continue
        # The validator drops this key: on the JSONL wire it is its own record.
        if obj.get("path_pattern"):
            validated["path_pattern"] = usable_pattern(obj["path_pattern"])
            if not validated["path_pattern"]:
                print(f"[zmem] promote-store: {validated['id']} lands without "
                      "its path pattern, which is not allowed")
        # Track which optional fields the VALIDATOR defaulted (absent from
        # the source), so --dry-run can summarize the shape change honestly.
        for key in ("taint", "valid_until", "update_of", "supersede_reason"):
            if key not in obj and validated.get(key):
                defaulted[key] = defaulted.get(key, 0) + 1
        pair = paired_expiries.get(validated["id"]) if validated["type"] == "state" else None
        if dry_run:
            _rid = validated["id"]
            if _rid in dry_skip_ids:
                # existing-id branch: local content is never overwritten;
                # the only projected mutation is a tombstone (a real
                # promote passes allow_tombstones=True, so the unpermitted
                # arm here is only the PR1 pointer refusal).
                if (validated.get("superseded_at")
                        and _rid in dry_live_model):
                    from storelib.write import _has_knowledge_prefix
                    if _has_knowledge_prefix(
                            dry_live_model[_rid]["source_ref"]):
                        tallies["would_tombstone_refused"] = \
                            tallies.get("would_tombstone_refused", 0) + 1
                    else:
                        tallies["would_tombstoned"] = \
                            tallies.get("would_tombstoned", 0) + 1
                        del dry_live_model[_rid]
                        dry_tombstoned.add(_rid)
                else:
                    tallies["would_skip"] = \
                        tallies.get("would_skip", 0) + 1
                continue
            if _is_purged(conn, _rid):
                tallies["would_purged_denied"] = \
                    tallies.get("would_purged_denied", 0) + 1
                continue
            from storelib.write import _has_knowledge_prefix
            _is_ptr = _has_knowledge_prefix(validated.get("source_ref"))
            if validated.get("superseded_at"):
                # history insert: the real ingest returns 'added' but the
                # row is superseded — it never joins the live model.
                tallies["would_promote"] = \
                    tallies.get("would_promote", 0) + 1
                continue
            _norm = _normalize_content(validated["content"])
            _fold = None
            if _norm and not _is_ptr:
                _fold = _dry_exact_keeper(
                    validated, _norm, durable_only=has_expiry_table and pair is None,
                )
            if _fold is not None:
                tallies["would_dedup"] = \
                    tallies.get("would_dedup", 0) + 1
                if (pair is not None and has_expiry_table and _fold not in dry_renewed
                        and _expired_state_row(conn, _fold, now_iso())):
                    dry_renewed.add(_fold)
                    renewed_expiries.add(_rid)
                continue
            tallies["would_promote"] = \
                tallies.get("would_promote", 0) + 1
            dry_live_model[_rid] = {
                "namespace": validated["namespace"],
                "content_norm": _norm,
                "tags": validated.get("tags"),
                "type": validated.get("type"),
                "source_ref": validated.get("source_ref"),
                "path_pattern": validated.get("path_pattern", ""),
                "expiring": has_expiry_table and pair is not None,
                "simulated": True}
            continue
        pair_outcome: dict = {}
        try:
            outcome = _ingest_row(conn, validated, allow_tombstones=True,
                                  capture_mode="manual", pair_expiry=pair,
                                  pair_outcome=pair_outcome)
        except Exception as exc:
            print(f"[zmem] promote-store: row {validated.get('id', '?')[:8]} "
                  f"failed ({type(exc).__name__}: {exc}); skipped")
            tallies["failed"] = tallies.get("failed", 0) + 1
            continue
        if outcome == "added" and pair_outcome.get("identical") is False:
            inserted_expiries.add(validated["id"])
        if pair_outcome.get("renewed"):
            renewed_expiries.add(validated["id"])
        tallies[outcome] = tallies.get(outcome, 0) + 1

    # PRR-015: memory rows alone are an incomplete merge — v11+ associative
    # links and v13 episode containers/memberships are NOT derivable from the
    # rows. Promote them too when BOTH stores carry the table, with a column
    # intersection and INSERT OR IGNORE on the primary key so re-runs stay
    # idempotent. Tables absent on either side are skipped with a count.
    assoc_skipped: list[str] = []
    for table, pk in _ASSOCIATED_TABLES:
        src_has = bool(sconn_cols_cache.get(table))
        dst_has = bool(dst_tables.get(table))
        if not (src_has and dst_has):
            if src_has and not dst_has:
                assoc_skipped.append(table)
            continue
        src_tcols = sconn_cols_cache[table]
        dst_tcols = set(dst_tables[table])
        common = [c for c in src_tcols if c in dst_tcols]
        if not common:
            assoc_skipped.append(table)
            continue
        srows = sconn_read(table, common)
        episode_clear_ids: dict[str, str] = {}
        if table == "episode":
            source_episode_cols = sconn_cols_cache[table]
            if "summary_memory_id" in source_episode_cols:
                episode_id_index = source_episode_cols.index("id")
                source_summary_index = source_episode_cols.index("summary_memory_id")
                episode_clear_ids = {
                    srow[episode_id_index]: srow[source_summary_index]
                    for srow in assoc_rows[table]
                    if srow[source_summary_index] in excluded_ids
                }
            summary_index = common.index("summary_memory_id") if "summary_memory_id" in common else None
            srows = [tuple(
                "" if index == summary_index and value in excluded_ids else value
                for index, value in enumerate(srow)
            ) for srow in srows]
        col_list = ", ".join(common)
        placeholders = ", ".join("?" * len(common))
        pk_idxs = [common.index(c) for c in pk if c in common]
        for srow in srows:
            if table == "episode" and srow[common.index("id")] in episode_clear_ids:
                episode_id = srow[common.index("id")]
                excluded_summary_id = episode_clear_ids[episode_id]
                existing_episode = conn.execute(
                    "SELECT summary_memory_id FROM episode WHERE id=?",
                    (episode_id,)).fetchone()
                if (existing_episode
                        and existing_episode[0] == excluded_summary_id):
                    if dry_run:
                        tallies["episode_summary_cleared"] = tallies.get(
                            "episode_summary_cleared", 0) + 1
                    else:
                        conn.execute(
                            "UPDATE episode SET summary_memory_id='' "
                            "WHERE id=? AND summary_memory_id=?",
                            (episode_id, excluded_summary_id))
                        _commit(conn)
                # Existing destination episodes retain all unrelated history.
            if table == "memory_link" and any(
                    srow[common.index(endpoint)] in excluded_ids
                    for endpoint in ("src_id", "dst_id") if endpoint in common):
                tallies["memory_link_excluded_skipped"] = tallies.get(
                    "memory_link_excluded_skipped", 0) + 1
                continue
            if table == "episode_memory" and "memory_id" in common and \
                    srow[common.index("memory_id")] in excluded_ids:
                tallies["episode_memory_excluded_skipped"] = tallies.get(
                    "episode_memory_excluded_skipped", 0) + 1
                continue
            if dry_run:
                # Dry-run purity (reviewer gate on the PRR-015 fix):
                # --dry-run must never write. Report would-insert counts
                # against the destination's existing rows instead.
                exists = conn.execute(
                    f"SELECT 1 FROM {table} WHERE "
                    + " AND ".join(f"{c}=?" for c in pk if c in common),
                    tuple(srow[i] for i in pk_idxs),
                ).fetchone()
                key = table if exists is None else f"{table}_would_skip"
                tallies[key] = tallies.get(key, 0) + 1
                continue
            try:
                conn.execute(
                    f"INSERT OR IGNORE INTO {table} ({col_list}) "
                    f"VALUES ({placeholders})",
                    tuple(srow),
                )
                # The assoc INSERTs run on the CLI connection OUTSIDE
                # _ingest_row's per-row commit — without an explicit commit
                # they roll back at process exit (caught by the
                # carries-associated-tables regression test).
                _commit(conn)
                tallies[f"{table}"] = tallies.get(f"{table}", 0) + 1
            except sqlite3.Error as exc:
                print(f"[zmem] promote-store: {table} row skipped "
                      f"({type(exc).__name__}: {exc})")
                tallies[f"{table}_failed"] = \
                    tallies.get(f"{table}_failed", 0) + 1

    # #324: the v15 expiry side-table pass. Parent-outcome-aware — a record
    # is copied ONLY onto a destination id that is a LIVE state row after the
    # memory pass: tombstoned parents (an update already moved the side
    # record to its replacement) and dedup-remapped parents (their rows were
    # never inserted under the source id) are skipped, never revived. The
    # deadline of a remapped parent can have renewed the keeper already.
    # Conflict policy: INSERT OR IGNORE — an existing destination record wins
    # (a repaired destination keeps its repair on re-promote).
    if expiry_rows:
        try:
            dst_ecols = [r["name"] for r in
                         conn.execute("PRAGMA table_info(memory_expiry)")]
        except sqlite3.Error:
            dst_ecols = []
        common_ecols = [c for c in expiry_cols if c in dst_ecols]
        if not common_ecols:
            assoc_skipped.append("memory_expiry")
        else:
            e_idx = {c: expiry_cols.index(c) for c in common_ecols}
            mid_idx = e_idx.get("memory_id")
            for erow in expiry_rows:
                src_mid = erow[mid_idx] if mid_idx is not None else None
                if src_mid is None:
                    continue
                if src_mid in excluded_ids:
                    tallies["memory_expiry_excluded_skipped"] = tallies.get(
                        "memory_expiry_excluded_skipped", 0) + 1
                    continue
                if src_mid in renewed_expiries:
                    tallies["memory_expiry"] = tallies.get("memory_expiry", 0) + 1
                    continue
                if dry_run:
                    # Projected liveness: the parent either already sits live
                    # in the destination, or is a state row this dry run
                    # tallied would_promote (dedup/tombstone exclusions
                    # carried by construction of the projected set).
                    # #493 AC2(d) + review-finding 4: project liveness
                    # against the POST-PASS live model ONLY (destination
                    # originals + simulated landings, minus projected
                    # tombstones) — exactly the ids a real promote leaves
                    # live for the side pass. No pre-pass destination
                    # re-read: a destination-original state row this pass
                    # projected as tombstoned must NOT count as a
                    # would-copy.
                    projected = (src_mid not in excluded_ids
                                 and src_mid in dry_live_model
                                 and dry_live_model[src_mid]["type"]
                                 == "state")
                    if not projected:
                        tallies["memory_expiry_orphan_skipped"] = \
                            tallies.get("memory_expiry_orphan_skipped", 0) + 1
                        continue
                    exists = conn.execute(
                        "SELECT 1 FROM memory_expiry WHERE memory_id=?",
                        (src_mid,)).fetchone()
                    key = ("memory_expiry" if exists is None
                           else "memory_expiry_would_skip")
                    tallies[key] = tallies.get(key, 0) + 1
                    continue
                live = conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM memory_expiry WHERE memory_id=memory.id) "
                    "FROM memory WHERE id=? AND type='state' "
                    "AND superseded_at IS NULL", (src_mid,)).fetchone()
                if live is None:
                    tallies["memory_expiry_orphan_skipped"] = \
                        tallies.get("memory_expiry_orphan_skipped", 0) + 1
                    continue
                if src_mid in inserted_expiries:
                    tallies["memory_expiry"] = tallies.get("memory_expiry", 0) + 1
                    continue
                if live[0]:
                    tallies["memory_expiry_skipped_existing"] = \
                        tallies.get("memory_expiry_skipped_existing", 0) + 1
                    continue
                try:
                    _cur = conn.execute(
                        "INSERT OR IGNORE INTO memory_expiry ("
                        + ", ".join(common_ecols) + ") VALUES ("
                        + ", ".join("?" * len(common_ecols)) + ")",
                        tuple(erow[e_idx[c]] for c in common_ecols))
                    _commit(conn)
                    # A concurrent destination expiry can win after the
                    # read above. Count only rows this insert actually wrote.
                    if _cur.rowcount:
                        tallies["memory_expiry"] = \
                            tallies.get("memory_expiry", 0) + 1
                    else:
                        tallies["memory_expiry_skipped_existing"] = \
                            tallies.get("memory_expiry_skipped_existing", 0) + 1
                except sqlite3.Error as exc:
                    print(f"[zmem] promote-store: memory_expiry row skipped "
                          f"({type(exc).__name__}: {exc})")
                    tallies["memory_expiry_failed"] = \
                        tallies.get("memory_expiry_failed", 0) + 1

    summary = ", ".join(f"{k}={v}" for k, v in sorted(tallies.items())) or "no rows"
    verb = "dry-run" if dry_run else "promoted"
    print(f"[zmem] promote-store ({verb}) from {src}: {summary}"
          + (f"; malformed={malformed}" if malformed else "")
          + (f"; defaulted fields: "
             f"{', '.join(sorted(k) for k in defaulted)}" if defaulted else "")
          + (f"; tables skipped (absent on destination): "
             f"{', '.join(assoc_skipped)}" if assoc_skipped else ""))
    # PRR-012: a partial merge must not look complete — malformed source rows
    # or per-row write failures make the command exit non-zero (the summary
    # above already names the counts; dry-run stays informational).
    # Reviewer follow-up: associated-table write failures count too.
    if not dry_run and (malformed or tallies.get("failed")
                        or any(k.endswith("_failed") for k in tallies)):
        return 1
    return 0
