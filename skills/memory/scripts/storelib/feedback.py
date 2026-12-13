"""Operation-feedback orchestration (issue #124, Workstream E).

One host operation event (a PostToolUseFailure, or one PostToolBatch
invocation) reaches the store through :func:`apply_operation_feedback`. The
function reads the session delivery ledger (issue #117), asks the existing
observational action matcher (issue #156, ``scripts/eval_replay.py``) which
delivered memories the event matches, requires the event's evidence id to be
associated with each matched memory (schema-14 ``memory_evidence``), and —
only then — increments the Voyager counters through the EXISTING sole writer
:func:`storelib.write.feedback_memory`. Recall, ledger writes, and store.py
commands are never operation outcomes.

One event cannot increment the same memory twice: the per-session feedback
sidecar (issue #124, ``delivery_ledger.feedback_event_path``) records every
``(session_id, event_id, memory_id, verdict)`` tuple and the orchestration
skips any already-recorded ``(session_id, event_id, memory_id)`` triple
regardless of which verdict was recorded. A sidecar failure raises
:class:`~storelib.delivery_ledger.FeedbackSidecarError` and rolls back every
counter update in the invocation; an invalid (missing or superseded) live
target raises the existing ``FeedbackTargetError`` and rolls back too.

A matched failed operation increments ``violated_count``; a matched success
increments ``applied_count``. An unmatched event that is inside the matcher
window of at least one delivered row is recorded once with
``memory_id=""``/``overlap=0``/``verdict="unmatched"``. An event with no
available delivery also records this marker, preventing later replay from
attributing it to a subsequently delivered memory.
"""

from __future__ import annotations

import calendar
import os
import re
import sqlite3
import sys
import time
from typing import Literal

import storelib.delivery_ledger as delivery_ledger
from storelib.evidence import evidence_ids_for_memory
from storelib.schema import now_iso
from storelib.write import FeedbackTargetError, feedback_memory

__all__ = ["FeedbackTargetError", "FeedbackSidecarError",
           "apply_operation_feedback"]

_MATCHER_WINDOW_S = 1800
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# A prohibition is directional guidance, not merely negative polarity.  In
# particular, "stop service nginx" and "use pytest not unittest" describe
# permitted actions and must remain eligible for positive feedback.
_PROHIBITION = re.compile(
    r"\b(?:never|avoid|forbidden|prohibited|disallow|without|"
    r"refrain\s+from|(?:do|does|can|must|should|will)\s+not|cannot|"
    r"(?:don|doesn|can|mustn|shouldn|won)['\u2019]?t|no\s+\w+)\b",
    re.IGNORECASE)


def _validate_now(now: str | None) -> str:
    if now is None:
        return now_iso()
    try:
        time.strptime(now, _TS_FORMAT)
    except (TypeError, ValueError):
        raise ValueError(
            "now must be an ISO-8601 UTC timestamp (YYYY-MM-DDTHH:MM:SSZ)")
    return now


def _now_epoch(now: str) -> float:
    return float(calendar.timegm(time.strptime(now, _TS_FORMAT)))


def _iso_from_epoch(ts: float) -> str:
    return time.strftime(_TS_FORMAT, time.gmtime(float(ts or 0)))


def _matcher():
    """Import the issue-#156 matcher lazily from scripts/eval_replay.py (the
    same storelib-avoiding pattern that module uses for ops_tokens). Never
    redefined or overridden here."""
    scripts_dir = os.path.join(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))))), "scripts")
    saved = sys.path[:]
    try:
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import importlib
        return importlib.import_module("eval_replay")
    finally:
        sys.path[:] = saved


def _delivered_matcher_rows(data_dir: str, session_id: str,
                            event_epoch: float, *, conn=None) -> list:
    """Delivered rows shaped {id, session_id, timestamp, operation} from the
    session ledger: numeric ledger timestamps converted to the UTC format the
    matcher requires; operation is the entry's recorded operation when it has
    one, else its matcher-fuel text.

    Issue #250: the ledger records every RENDERED row, which since that change
    includes link-expansion neighbours and graph-only arrivals. Those rows
    render but were never query-matched, and a verdict here moves a durable
    trust counter, so they must not be matched — that is the #136 reward law
    applied to the feedback path. `record` stamps `bump_eligible` per entry; an
    entry without the key predates the marker and is treated as eligible, which
    is the correct reading for a ledger that only ever recorded query-matched
    rows.
    """
    entries = delivery_ledger.delivered(data_dir, session_id, now=event_epoch, conn=conn)
    rows = []
    for entry in entries:
        if entry.get("bump_eligible") is False:
            continue
        operation = entry.get("operation") or entry.get("text") or ""
        if not operation:
            continue
        rows.append({
            "id": entry["id"],
            "session_id": session_id,
            "timestamp": _iso_from_epoch(entry.get("ts", 0)),
            "operation": str(operation),
        })
    return rows


def apply_operation_feedback(conn: sqlite3.Connection, *, data_dir: str,
                             session_id: str, event_id: str,
                             operation_tokens: list,
                             outcome: Literal["success", "failure"],
                             evidence_id: str | None = None,
                             now: str | None = None) -> list:
    """Apply one operation event's outcome to the delivered memories it
    matches. Returns rows sorted by memory_id then event_id, each with
    exactly memory_id, verdict, overlap (int), evidence_id, event_id,
    session_id — no timestamp. Counters move only for newly matched,
    previously unseen (session, event, memory) tuples."""
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id must be non-empty")
    if not isinstance(event_id, str) or not event_id:
        raise ValueError("event_id must be non-empty")
    if not isinstance(operation_tokens, list):
        raise ValueError("operation_tokens must be a list of non-empty strings")
    if not operation_tokens:
        raise ValueError("operation_tokens must be non-empty")
    for token in operation_tokens:
        if not isinstance(token, str) or not token:
            raise ValueError("operation tokens must be non-empty strings")
    if outcome not in ("success", "failure"):
        raise ValueError("outcome must be 'success' or 'failure'")
    if evidence_id is not None and (not isinstance(evidence_id, str)
                                    or not evidence_id):
        raise ValueError("evidence_id must be None or a non-empty string")
    now = _validate_now(now)
    event_epoch = _now_epoch(now)

    # An unmatched event is final even if subsequent recall adds deliveries.
    if delivery_ledger.feedback_seen(
            data_dir, session_id, event_id, "", "unmatched"):
        return []

    delivered_rows = _delivered_matcher_rows(data_dir, session_id, event_epoch, conn=conn)

    horizon = False
    for row in delivered_rows:
        try:
            delivered_epoch = calendar.timegm(
                time.strptime(row["timestamp"], _TS_FORMAT))
        except (TypeError, ValueError):
            continue
        elapsed = event_epoch - delivered_epoch
        if 0 < elapsed <= _MATCHER_WINDOW_S:
            horizon = True
            break
    evidence_row = {
        "event_id": event_id,
        "evidence_id": evidence_id,
        "session_id": session_id,
        "timestamp": now,
        "event_kind": "success" if outcome == "success" else "failure",
        "operation": " ".join(operation_tokens),
    }
    results = []
    if horizon:
        # Keep all deliveries for window accounting; only the matcher input
        # excludes prohibitions, whose compliance overlap cannot establish.
        match_rows = [row for row in delivered_rows
                      if outcome != "success" or not _PROHIBITION.search(
                          row["operation"])]
        if match_rows:
            replay = _matcher()
            try:
                results = replay.match_observational_actions(
                    match_rows, [evidence_row])
            except replay.ReplayError as exc:
                raise ValueError(str(exc).strip()) from exc
            # The shared operation tokenizer intentionally drops bare words
            # for unknown command heads. Exact command equality supplies
            # directional evidence for those commands without broadening
            # token-overlap matching or crediting prohibited guidance.
            operation = " ".join(operation_tokens).strip().casefold()
            for row in match_rows:
                elapsed = event_epoch - calendar.timegm(
                    time.strptime(row["timestamp"], _TS_FORMAT))
                if (0 < elapsed <= _MATCHER_WINDOW_S
                        and row["operation"].strip().casefold() == operation
                        and not any(r.get("delivered_id") == row["id"]
                                    and r.get("action") in ("applied", "violated")
                                    for r in results)):
                    results.append({"action": "applied" if outcome == "success" else "violated",
                                    "session_id": session_id,
                                    "delivered_id": row["id"], "overlap_count": 0})

    survivors = []
    for result in results:
        action = result.get("action")
        if action not in ("applied", "violated"):
            continue
        if result.get("session_id") != session_id:
            continue
        memory_id = result.get("delivered_id")
        if not memory_id:
            continue
        if (evidence_id is not None
                and evidence_id not in evidence_ids_for_memory(conn, memory_id)):
            continue
        survivors.append((memory_id, action, int(result.get("overlap_count", 0))))

    started_tx = False
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        # A caller can finish matching while another writer finalizes this
        # event as unmatched. Recheck after taking the database write lock.
        if survivors and delivery_ledger.feedback_seen(
                data_dir, session_id, event_id, "", "unmatched"):
            if started_tx:
                conn.commit()
            return []
        out_rows = []
        pending = []
        if survivors:
            # Count every survivor first; sidecar records are written only
            # after the whole loop succeeds so a mid-loop FeedbackTargetError
            # cannot leave durable sidecar lines ahead of rolled-back
            # counters (swarm-pr-review PRR-003). Still strictly before the
            # commit, per the issue contract.
            for memory_id, verdict, overlap in sorted(
                    survivors, key=lambda item: (item[0], event_id)):
                if delivery_ledger.feedback_seen(
                        data_dir, session_id, event_id, memory_id, "applied") or \
                   delivery_ledger.feedback_seen(
                        data_dir, session_id, event_id, memory_id, "violated"):
                    continue
                feedback_memory(conn, memory_id=memory_id, verdict=verdict)
                pending.append((memory_id, verdict, overlap))
                out_rows.append({
                    "memory_id": memory_id,
                    "verdict": verdict,
                    "overlap": overlap,
                    "evidence_id": evidence_id,
                    "event_id": event_id,
                    "session_id": session_id,
                })
        else:
            # A previously matched event remains eligible for later distinct
            # deliveries. Do not finalize it as unmatched just because its
            # original deliveries are currently absent or out of window.
            if not delivery_ledger.feedback_event_seen(
                    data_dir, session_id, event_id):
                pending.append(("", "unmatched", 0))
        for memory_id, verdict, overlap in pending:
            try:
                delivery_ledger.record_feedback_event(
                    data_dir, session_id, event_id, memory_id, verdict,
                    overlap, evidence_id, now=now)
            except delivery_ledger.FeedbackSidecarError:
                raise
            except OSError as exc:
                raise delivery_ledger.FeedbackSidecarError(
                    f"feedback sidecar write failed: {exc}") from exc
        if started_tx:
            conn.commit()
        return sorted(out_rows, key=lambda r: (r["memory_id"], r["event_id"]))
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise
