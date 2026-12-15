"""Read-only miss-rate measurement (issue #94).

Measures the number the proactive-memory epic (#100) gates on: "a failure
occurred in a session, a matching memory existed in the store, and nothing
surfaced at that moment." This module MEASURES, it never tunes — no ranking
changes, no floor changes, no schema changes, and by construction no writes:

  - the zmem store is opened with a ``mode=ro`` URI and the recall runs with
    ``no_telemetry=True`` (CLI ``--no-bump`` alone still bumps
    ``surfaced_count`` — recall.py's bump path writes unless telemetry is
    fully disabled), so the report cannot modify the store file at all.
    (Opening a WAL-mode store read-only may create EMPTY ``-wal``/``-shm``
    bookkeeping files next to it — standard SQLite read-open behavior for
    WAL-mode databases; zero data is ever written.);
  - ``connect()``/``_prepare_store()`` are never called, so a missing or
    older-schema store is reported as an error instead of being created or
    migrated (the report must never upgrade a real store);
  - the ZCode episodic db (failure side) is likewise opened ``mode=ro``;
  - the bg log and ops rings are plain file reads.

Definitions (pinned by the #94 spec, mirrored in SKILL.md):
  - ``missed``       — failure + floor-passing store match + no injection of
                       a matched row in the window ⇒ the miss rate counts it.
  - ``capture_gap``  — failure + NO store match (a write-side problem, not a
                       retrieval one; counted separately by design).
  - ``surfaced_sid`` — an injected bg-log line whose ``sid=`` proves it is
                       this session's decision carries a matched row id.
  - ``surfaced_legacy`` — same evidence but on a pre-#94 line (no ``sid=``):
                       window+id-overlap attribution only, ALWAYS reported
                       separately because it cannot prove session identity.
  - ``no_query``     — nothing derivable for the failure (no recovered
                       operation, no ring events): a measurement limitation,
                       NOT a capture gap.
  - ``miss_rate``            = missed / (missed + surfaced_sid + surfaced_legacy)
  - ``miss_rate_strict_sid`` = missed / (missed + surfaced_sid), null when no
                       sid-carrying lines exist at all (today's logs).

Recall mirroring: the join calls ``recall_memory`` exactly as the hook's
``store.py recall --no-bump`` does, with ONE deliberate pin —
``link_hops=0``. Link expansion (recall.py: link_hops >= 1) runs
independently of ``--no-bump`` and would pull one-hop associative neighbors
into the result set; the miss question is "did the store contain a row the
failure's QUERY matched", so the matched set here is exactly the
FTS/hybrid-ranked rows. Link-expanded rows the hook injected can still be
counted surfaced for themselves via bg-log id overlap, but they can never
manufacture a false miss (they are never in the matched set).

Importable both as a package member (``from storelib import miss_rate``)
and via sys.path on the storelib dir, mirroring the import tolerance of the
sibling modules.
"""

from __future__ import annotations

import ast
import contextlib
import glob as _glob
import io
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]

# Canonical session-id sanitize rule (mirrors ops_tokens._ring_path and the
# hook body's _pending_ops_path): a hostile session id must not be able to
# forge log structure or a ring filename.
_SID_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")

# Issue #153 attribution is an additive wire suffix.  Keep the parser's
# fallback literals byte-identical to the deployed writers: this module is
# also used from copied/partially served installations where schema_meta may
# not be importable.  ``moment`` deliberately remains open below for older
# compatibility values (for example ``session_start_compact``).
_ATTR_LANES = (
    "claude", "codex", "zcode", "deepseek", "hermes-provider", "hermes-compat",
)
_ATTR_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")

try:
    from schema_meta import INJECT_REASON_CHEAP_READ
except ImportError:
    INJECT_REASON_CHEAP_READ = "cheap-read"
_ATTR_TOKEN_RE = re.compile(r"(?:^|\s)(?:lane|ver|t_ms)=")
_REPORT_LANES = tuple(sorted(_ATTR_LANES))
_REPORT_MOMENTS = tuple(sorted(
    ("session_start", "user_prompt", "pretool", "precompact")))

# Replay and miss-rate attribution must share one window contract. Keep the
# symbols in this dependency-light module so callers cannot silently drift by
# duplicating numeric defaults.
MEASUREMENT_WINDOW_BEFORE_S = 1800
MEASUREMENT_WINDOW_AFTER_S = 300

# One bg-log decision line, either current or historical writer shape:
#   historical writer A: [ts] zmem-hook status=.. reason=.. [omitted=N] ids=[..] all=[..] [tokens=a/b] [ops=N] [sid=..] [moment=..]
#   writer B: [ts] zmem-hook status=.. ids=[..] all=[..] [tokens=a/b] [sid=..]
# reason/omitted/tokens/ops/sid are all optional in the regex because current
# writer B omits reason=/omitted=/ops= and every pre-#94 line omits sid=. The
# historical ops= field remains parseable for old logs. moment= is the
# additive #129 field (injection moment: session_start/user_prompt/
# pretool/subagent/precompact); every pre-#129 line omits it (legacy bucket).
_BG_LINE_RE = re.compile(
    r"^\[(\d+)\] zmem-hook status=(\S+)"
    r"(?: reason=(\S+))?"
    r"(?: omitted=(\d+))?"
    r" ids=(\[[^\]]*\]) all=(\[[^\]]*\])"
    r"(?: tokens=(\S+))?"
    # Issue #116: the additive budget-accounting fields (between tokens=
    # and ops=) must keep old lines matching AND parse new-format lines.
    r"(?: rendered_estimate=\S+)?"
    r"(?: admission_budget=\S+)?"
    r"(?: budget_dropped=\S+)?"
    r"(?: budget_truncated=\S+)?"
    r"(?: budget_dropped_protected=\S+)?"
    r"(?: ops=(\d+))?"
    # Issue #117: the additive exc= exclusion count (rows the caller
    # suppressed via the delivery ledger) — same additive rule as every
    # field above; absent on pre-#117 lines.
    r"(?: exc=(\d+))?"
    r"(?: sid=(\S+))?"
    r"(?: moment=(\S+))?"
    # Issue #153: attribution is inserted after moment and before every
    # historical additive tail.  The groups are syntactically permissive so
    # the semantic validator below can reject partial/invalid enrichment
    # rather than silently treating it as legacy.
    r"(?: lane=(\S+))?"
    r"(?: ver=(\S+))?"
    r"(?: t_ms=(\S+))?"
    # Issue #136: the additive arms= attribution field (per-arm pre/post-cap
    # counts, e.g. arms=fts:3/15,vec:0/25,ent:2/50,graph:1/5) must keep old
    # lines matching AND parse new-format lines — same additive rule as the
    # #116 budget fields and the #129 moment field before it.
    r"(?: arms=(\S+))?"
    # Issue #120: the additive batch=1/tools=/paths= tail (the Claude
    # PostToolBatch lane's names-and-basenames projection) must keep old
    # lines matching AND parse new-format lines — same additive rule as
    # every field above (arms=#136, moment=#129, exc=#117). Without these
    # groups every posttoolbatch decision silently vanishes from the
    # miss-rate join (and the doctor/false-inject surfaces that consume
    # parse_bg_log), reclassifying delivered rows as misses.
    r"(?: batch=(\S+))?"
    r"(?: tools=(\S+))?"
    r"(?: paths=(\S+))?"
    # Issue #182: additive score-margin diagnostics. They are emitted after
    # the posttoolbatch paths tail, while SessionStart emits the same fields
    # without batch/tools/paths; both shapes remain readable here.
    r"(?: margin=(\S+))?"
    r"(?: margin_pruned=([^\]]*\]))?"
    # PR #198 review F-007: the store-timeout tail (reason=omitted +
    # store_timeout=1) must stay parseable — a writer-only field would
    # silently drop every timeout decision from the miss-rate join.
    r"(?: store_timeout=(\S+))?"
    # Issue #183: canonical query rewrites append only rewrite=1; omission
    # remains the closed false representation and preserves every old shape.
    r"(?: rewrite=(\S+))?"
    # Issue #397: the pretool repository-state predicate's outcome
    # (state=dirty|clean|unavailable) rides only when a probe/seam ran —
    # same additive rule as every field above; absent on all other lines.
    r"(?: state=(\S+))?"
    # Issue #449: the fleet snapshot-refresh refusal line's terminal marker
    # (snapshot_refresh=refused) — appended LAST so every positional group
    # index before it (eval_replay reads lane/ver/t_ms at groups[11..13])
    # is preserved; same additive rule as every field above.
    r"(?: snapshot_refresh=(\S+))?"
    # PR #458 review PO-1: the prompt clock that governed the decision's
    # temporal arm (pts=<strict-ISO value>, hook lane only) — appended after
    # snapshot_refresh so every positional group index stays stable; the
    # miss-rate join replays the recall with this clock so temporal
    # delivered/missed accounting is reproducible under host clock skew.
    r"(?: pts=(\S+))?"
    r"\s*$"
)

_HOME_ENV_VARS = ("ZMEM_STORE", "ZMEM_DATA",
                  "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")

# The join's recall pins (see module docstring): link_hops=0 keeps the
# matched set exactly the query-ranked rows.
_JOIN_RECALL_KWARGS = dict(no_bump=True, no_telemetry=True, link_hops=0)


def sanitize_sid(session_id: str) -> str:
    """Sanitize a session id for logging/joining (canonical ops-lane rule).

    ``[^A-Za-z0-9._-]`` → ``_``, cap 128, ``"unknown"`` when empty — the
    log-label fallback, deliberately distinct from the ring-path fallback
    (``"session"``) because this names a log field, not a file.
    """
    return _SID_SAFE_RE.sub("_", session_id or "")[:128] or "unknown"


def _ro_connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_id_list(raw: str) -> list:
    try:
        val = ast.literal_eval(raw)
        if isinstance(val, list):
            return [v for v in val if isinstance(v, str)]
    except (ValueError, SyntaxError):
        pass
    return re.findall(r"'([^']*)'", raw)


def _safe_int(raw, default=None):
    r"""int() that cannot raise on hostile log input.

    Python 3.11+ caps decimal->int conversion at ``sys.get_int_max_str_digits()``
    (4300 by default) and raises ValueError beyond it. A ``\d+`` regex group
    admits an arbitrarily long digit string, so an oversized ``omitted=`` /
    ``ops=`` / ``exc=`` in a hand-edited or corrupted log used to raise out of
    ``parse_bg_log`` -- defeating its documented "Never raises" contract and
    costing every consumer the ENTIRE log, not just the one bad line.
    An unparseable count is reported as ``default`` (the field's own absent
    sentinel) and the line is kept, because the surrounding fields on that line
    are still valid evidence. Mirrors the ``t_ms`` guard below.
    """
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def parse_bg_log(path) -> list:
    """Parse decision lines from a decision log, ROTATION-AWARE (#129).

    Given the ACTIVE log path, also reads its rotated sibling segments
    (``<path>.1`` .. ``<path>.N``, ascending segment number — the active
    file LAST), so the join sees the full history across rotation
    boundaries instead of only the most recent cap-worth of decisions.
    Every consumer of the parsed lines is ts-keyed, so segment order does
    not affect any count. Rotation marker lines
    (``# zmem-seq=...``) and maintenance output (``[zmem] backup: ...``)
    never match the line regex and are skipped.

    Returns rows with the historical fields ``ts, status, reason, omitted,
    ids, all, ops, sid, moment, arms``; rows carrying the canonical rewrite
    tail additionally contain ``rewrite=True``, while
    ``reason``/``ops``/``sid``/``moment``/``arms``/``margin`` are None when
    the line lacks them (writer B omits ``reason=``; pre-#94 lines lack
    ``sid=``; pre-#129 lines lack ``moment=``; pre-#136 lines lack ``arms=``;
    pre-#182 lines lack ``margin=``). ``margin_pruned`` is None when its
    bracketed tail is absent, otherwise a list of memory id strings. The
    ``ids``/``all`` fields are also lists of memory id strings. ``rewrite`` is
    true only for the canonical ``rewrite=1`` tail. Torn lines are
    skipped — the log is appended concurrently, so a torn final line is
    normal. Never raises.
    """
    out = []
    paths = []
    try:
        from storelib.log_rotate import iter_segments
        # iter_segments returns ascending segment numbers: .1 is the MOST
        # RECENTLY rotated segment, the active file is appended last
        # (review PRR-013 — the old "oldest first" comment stated the
        # inverted model; consumers are ts-keyed either way).
        paths = iter_segments(path)
    except Exception:
        # iter_segments RAISES on a listing failure (review PRR-003):
        # degrade to the active file only rather than reading a partial
        # history as complete.
        paths = []
    paths.append(str(path))  # active file LAST (newest)
    for p in paths:
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for line in lines:
            if "zmem-hook" not in line:
                continue  # maintenance/markers/rotation stamps
            m = _BG_LINE_RE.match(line.strip())
            if not m:
                continue
            (ts, status, reason, omitted, ids_raw, all_raw, _tok, ops,
             exc, sid, moment, lane, version, t_ms_raw, arms, _batch,
             _tools, _paths, margin, margin_pruned_raw, _store_timeout,
             rewrite_raw, _state_hint,
             snapshot_refresh, pts) = m.groups()
            try:
                ts = int(ts)
            except ValueError:
                continue
            # Any attribution token makes the line enriched.  Enrichment is
            # all-or-nothing: ``ver`` and non-negative decimal ``t_ms`` are
            # mandatory, while lane is optional but closed-set when present.
            # Refuse the line on malformed enrichment rather than half-parsing
            # it as an older decision.  A line without any attribution token
            # remains fully legacy-compatible.
            enriched = bool(_ATTR_TOKEN_RE.search(line))
            if enriched:
                if (not isinstance(version, str)
                        or not _ATTR_VERSION_RE.fullmatch(version)
                        or not isinstance(t_ms_raw, str)
                        or not re.fullmatch(r"\d+", t_ms_raw)
                        or (lane is not None and lane not in _ATTR_LANES)):
                    continue
                try:
                    t_ms = int(t_ms_raw)
                except ValueError:
                    # ``\d+`` admits arbitrarily long decimal strings.  On
                    # Python versions with a max-digit conversion limit an
                    # oversized value raises here; malformed log input must
                    # never abort the report parser.
                    continue
            else:
                # A syntactically captured optional group should not be
                # possible without the token detector, but make the returned
                # shape explicit for callers and future regex edits.
                lane = version = None
                t_ms = None
            if rewrite_raw is not None and rewrite_raw != "1":
                continue
            rewrite = rewrite_raw == "1"
            # Issue #116 (AC3): keep the tokens=a/b field as numbers so the
            # report can count over-budget decisions. Non-numeric shapes
            # (legacy "-", garbage) stay None and never count.
            tok_used = tok_budget = None
            if _tok and "/" in _tok:
                used_s, budget_s = _tok.split("/", 1)
                if used_s.isdigit() and budget_s.isdigit():
                    # isdigit() does NOT cap length and \d+ admits arbitrarily
                    # long digit strings, so the conversion itself must be
                    # guarded -- checking the SHAPE is not enough. Guarding here
                    # keeps an oversized tokens= from raising out of a parser
                    # that documents itself as never raising, which would cost
                    # every consumer the entire log rather than one number.
                    tok_used = _safe_int(used_s)
                    tok_budget = _safe_int(budget_s)
            parsed_row = {
                "ts": ts,
                "status": status,
                "reason": reason,
                "omitted": _safe_int(omitted, 0),
                "ids": _parse_id_list(ids_raw),
                "all": _parse_id_list(all_raw),
                "tok_used": tok_used,
                "tok_budget": tok_budget,
                "ops": _safe_int(ops),
                # Issue #117: the additive exc= exclusion count (rows the
                # caller suppressed via the delivery ledger). None on lines
                # that predate the field - no join reads it today, but parsed
                # parity keeps the report honest about suppressions.
                "exc": _safe_int(exc),
                "sid": sid,
                "moment": moment,
                "lane": lane,
                "ver": version,
                "t_ms": t_ms,
                # Issue #136: the additive arms= attribution field, verbatim
                # (the B-1 report surfaces which arm carried a hit).
                "arms": arms,
                # Issue #182: score-margin diagnostics are additive and kept
                # in their wire representation; margin is already formatted
                # to six decimals by both writers.
                "margin": margin,
                "margin_pruned": (_parse_id_list(margin_pruned_raw)
                                   if margin_pruned_raw else None),
                # Issue #449: the fleet snapshot-refresh refusal marker
                # (snapshot_refresh=refused). None on every line that
                # predates the field — additive parsed parity only.
                "snapshot_refresh": snapshot_refresh,
                # PR #458 review PO-1: the prompt clock the hook used for
                # the decision's temporal arm (pts=<strict-ISO value>).
                # None on hook lines that predate the field and on every
                # non-hook lane — additive parsed parity only; the join
                # replays the recall with this clock so temporal
                # delivered/missed accounting is reproducible under host
                # clock skew.
                "pts": pts,
            }
            if rewrite:
                parsed_row["rewrite"] = True
            out.append(parsed_row)
    return out


def _decision_matrix(decision_lines) -> list:
    """Return the deterministic named-lane/report-moment matrix.

    The matrix is intentionally a *reporting* projection, not a parser gate:
    lane-less enriched lines and valid compatibility moments remain available
    in aggregate statistics but cannot be assigned to a named 5x4 cell.  A
    row is emitted for every cell, including zero cells, so consumers can
    compare reports without manufacturing missing buckets.  ``t_ms`` is the
    non-negative sum of decision durations in that cell; ``t_ms_max`` and
    ``t_ms_avg`` preserve useful timing detail while remaining integer-valued.
    """
    buckets = {
        (lane, moment): {
            "lane": lane, "moment": moment, "count": 0,
            "injected": 0, "silent": 0, "already_delivered": 0,
            "empty_pool": 0, "t_ms": 0, "t_ms_max": 0,
            "ver": None, "versions": [],
        }
        for lane in _REPORT_LANES for moment in _REPORT_MOMENTS
    }
    for line in decision_lines or ():
        if not isinstance(line, dict):
            continue
        lane = line.get("lane")
        moment = line.get("moment")
        key = (lane, moment)
        if key not in buckets:
            continue
        bucket = buckets[key]
        bucket["count"] += 1
        if line.get("status") == "injected":
            bucket["injected"] += 1
        else:
            bucket["silent"] += 1
        if line.get("reason") == "already-delivered":
            bucket["already_delivered"] += 1
        if line.get("reason") == "empty-pool":
            bucket["empty_pool"] += 1
        timing = line.get("t_ms")
        if isinstance(timing, int) and not isinstance(timing, bool) and timing >= 0:
            bucket["t_ms"] += timing
            bucket["t_ms_max"] = max(bucket["t_ms_max"], timing)
        version = line.get("ver")
        if isinstance(version, str) and version not in bucket["versions"]:
            bucket["versions"].append(version)
    for bucket in buckets.values():
        bucket["versions"].sort()
        if len(bucket["versions"]) == 1:
            bucket["ver"] = bucket["versions"][0]
        bucket["t_ms_avg"] = (
            int(round(bucket["t_ms"] / bucket["count"]))
            if bucket["count"] else 0
        )
    return [buckets[key] for key in sorted(buckets)]


def build_decision_matrix(decision_lines) -> list:
    """Public wrapper for the stable issue #153 report projection."""
    return _decision_matrix(decision_lines)


# Descriptive alias for callers that name the dimensions explicitly.
build_lane_moment_matrix = build_decision_matrix


def _attribution_aggregate(decision_lines) -> dict:
    """Summarize attribution that the exact named matrix intentionally omits."""
    out = {"lane_less": 0, "moments_outside_matrix": 0,
           "legacy": 0, "enriched": 0, "versions": []}
    for line in decision_lines or ():
        if not isinstance(line, dict):
            continue
        if line.get("lane") is None:
            out["lane_less"] += 1
        if line.get("moment") not in _REPORT_MOMENTS:
            out["moments_outside_matrix"] += 1
        if line.get("ver") is None and line.get("t_ms") is None:
            out["legacy"] += 1
        else:
            out["enriched"] += 1
            version = line.get("ver")
            if isinstance(version, str) and version not in out["versions"]:
                out["versions"].append(version)
    out["versions"].sort()
    return out


def _iso_to_epoch_s(value) -> int | None:
    """Best-effort ISO-8601 → epoch seconds (transcript timestamps)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        text = value.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _operation_from_input(tool_input) -> str:
    """Extract the operation string (command or primary path) from a tool
    call's input dict — the same fields the pretool hook derives its query
    from. Returns "" when nothing usable is present."""
    if not isinstance(tool_input, dict):
        return ""
    for field in ("command", "file_path", "notebook_path", "path"):
        val = tool_input.get(field)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _failures_from_part_inputs(conn: sqlite3.Connection,
                               session_ids: list) -> dict:
    """One session-scoped pass over the ZCode db ``part`` table building
    ``{callID: operation string}`` for tool calls in the given sessions.

    The part table stores each tool call as JSON in ``data`` (``callID``,
    ``tool``, ``state.input`` with the command / file_path the call used —
    ``tool_usage`` itself has no command column). Scoped to the BOUNDED
    failure result's sessions, never the whole table. Fail-open: any error
    degrades to {} (failures then fall back to ring/tool-name derivation).
    """
    if not session_ids:
        return {}
    out = {}
    try:
        placeholders = ",".join("?" * len(session_ids))
        rows = conn.execute(
            f"SELECT data FROM part WHERE session_id IN ({placeholders})",
            session_ids,
        ).fetchall()
    except Exception:
        return out
    for row in rows:
        try:
            obj = json.loads(row[0])
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        call_id = obj.get("callID")
        state = obj.get("state")
        if not isinstance(call_id, str) or not isinstance(state, dict):
            continue
        op = _operation_from_input(state.get("input"))
        if op:
            out[call_id] = op
    return out


def failures_from_db_rich(db_path, since_s=None, until_s=None,
                          limit=500) -> list:
    """Mine failed tool calls from the ZCode episodic db with the fields the
    miss-rate join needs (mine.py's ``store.py failures`` outputs only
    {tool, error}; the join additionally needs session, timestamp, and the
    failed operation).

    Same failure predicate as ``mine._failures_from_db`` (read_only=0 AND
    (status='error' OR exit_code!=0)). Time bounds: ``since_s``/``until_s``
    apply to ``completed_at/1000`` as ``>= since_s`` / ``< until_s``,
    matching ``ts_s = completed_at // 1000``. Newest-first, bounded by
    ``limit``. Read-only; a missing db is a legitimate "nothing to check"
    ([]) and the function never raises.
    """
    try:
        path = Path(db_path).expanduser()
    except (TypeError, ValueError):
        return []
    if not db_path or not path.is_file():
        return []
    try:
        conn = _ro_connect(path)
    except Exception as exc:
        # Swarm-review PRR-002: a PRESENT but unreadable db (garbage bytes,
        # locked file, permission error) must not masquerade as "no
        # failures" — raise so the caller can caveat the broken substrate,
        # mirroring mine.cmd_failures' #36 M7 contract.
        raise RuntimeError(f"episodic db unreadable (read-only): "
                           f"{type(exc).__name__}: {exc}") from exc
    try:
        sql = (
            "SELECT session_id, completed_at, tool_name, tool_call_id,"
            " error_message, error_type FROM tool_usage"
            " WHERE COALESCE(read_only, 0) = 0"
            " AND (status = 'error'"
            "      OR (exit_code IS NOT NULL AND exit_code != 0))"
        )
        params: list = []
        if since_s is not None:
            sql += " AND completed_at >= ?"
            params.append(int(since_s) * 1000)
        if until_s is not None:
            sql += " AND completed_at < ?"
            params.append(int(until_s) * 1000)
        sql += " ORDER BY completed_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = conn.execute(sql, params).fetchall()
    except Exception as exc:
        try:
            conn.close()
        except Exception:
            pass
        # PRR-002: substrate error (schema drift on the count query, locked
        # db) — surface it, never a misleading [].
        raise RuntimeError(f"episodic db unreadable (read-only): "
                           f"{type(exc).__name__}: {exc}") from exc
    failures = []
    for r in rows:
        ts_ms = r["completed_at"] or 0
        # Broad-review M5: tolerate rows recorded in epoch SECONDS (mixed
        # units across db generations) — anything below 1e11 predates
        # 1973-in-ms, so it can only be seconds.
        if 0 < ts_ms < 10 ** 11:
            ts_ms *= 1000
        failures.append({
            "session_id": r["session_id"] or "",
            "ts_s": int(ts_ms) // 1000,
            "tool": r["tool_name"] or "?",
            "operation": "",
            "error": r["error_message"] or "",
            "error_type": r["error_type"] or "",
            "call_id": r["tool_call_id"] or "",
        })
    # Recover each call's operation (command / file_path) from the part
    # table, scoped to exactly the sessions of the bounded result above.
    ops = _failures_from_part_inputs(conn, sorted({f["session_id"] for f
                                                   in failures
                                                   if f["session_id"]}))
    try:
        conn.close()
    except Exception:
        pass
    for f in failures:
        if f["call_id"] and f["call_id"] in ops:
            f["operation"] = ops[f["call_id"]]
    return failures


def _load_mine_helpers():
    """Reuse mine.py's transcript classification helpers (rejection split,
    result-text extraction) so the rich parser and ``store.py failures``
    can never drift apart on what counts as a failure (swarm-review
    PRR-004). Falls back to minimal local versions if the sibling cannot
    be imported."""
    try:
        from storelib import mine as _mine
        return (_mine._result_text, _mine._is_rejection_text,
                _mine._rejection_reason)
    except Exception:
        # Faithful local copies of mine.py's helpers (byte-semantics match:
        # substring marker match, space-join, string-element blocks) so the
        # fallback classification can never drift from `store.py failures`.
        def _result_text(content):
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

        def _is_rejection_text(text):
            return bool(text) and "the user doesn't want to proceed" in str(
                text).lower()

        def _rejection_reason(text):
            # Faithful copy of mine._rejection_reason (the reason follows
            # the "user said:" marker; localized forms share the shorter
            # marker). Currently destructured but unused — rejections are
            # excluded upstream — kept parity-complete so a future caller
            # cannot silently diverge.
            s = str(text or "")
            lower = s.lower()
            marker = "user said:"
            idx = lower.find(marker)
            if idx < 0:
                return ""
            after = s[idx + len(marker):]
            lines = [ln.strip() for ln in after.splitlines() if ln.strip()]
            return " ".join(lines)
        return (_result_text, _is_rejection_text, _rejection_reason)


def failures_from_transcript_rich(path) -> list:
    """Mine failed tool calls from a Claude Code transcript JSONL with the
    fields the join needs: per-record session/timestamp plus the failed
    tool_use's input (command / file_path). Classification mirrors
    ``mine._failures_from_transcript`` exactly (swarm-review PRR-004): an
    ``is_error`` block OR a sibling ``toolUseResult`` "Error…" string is a
    failure, and user rejections ("The user doesn't want to proceed…") are
    split OUT and excluded — never counted as failures. Record-level
    session id is read as ``session_id`` OR ``sessionId`` (swarm-review
    PRR-005: the dominant real CC record shape is camelCase-only).
    Never raises; [] on any read/parse problem.
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw = [ln for ln in fh if ln.strip()]
    except OSError:
        return []
    records = []
    for ln in raw:
        try:
            records.append(json.loads(ln))
        except Exception:
            continue
    result_text, is_rejection_text, _rejection_reason = _load_mine_helpers()
    # Pass 1: tool_use_id -> (tool name, operation from the call input).
    calls = {}
    for obj in records:
        if not isinstance(obj, dict):
            continue
        msg = obj.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if (isinstance(block, dict) and block.get("type") == "tool_use"
                    and isinstance(block.get("id"), str) and block["id"]):
                calls[block["id"]] = (
                    block.get("name") or "?",
                    _operation_from_input(block.get("input")),
                )
    # Pass 2: failure classification, same predicate as mine.py — an
    # is_error block, a record-level toolUseResult "Error…" string, or
    # rejection-shaped effective text; deduped per tool_use_id; rejections
    # split out and EXCLUDED (issue #46 semantics, not failures).
    out = []
    seen = set()
    anon = 0
    for obj in records:
        if not isinstance(obj, dict):
            continue
        msg = obj.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        tur = obj.get("toolUseResult")
        tur_is_err = isinstance(tur, str) and tur.strip().lower().startswith(
            "error")
        # mine.py's pure-sibling REJECTION branch is intentionally absent:
        # rejections are excluded from this lane entirely, so a tur-only
        # rejection record simply produces no failure row.
        sid_val = obj.get("session_id") or obj.get("sessionId")
        sid = sid_val if isinstance(sid_val, str) else ""
        ts_s = _iso_to_epoch_s(obj.get("timestamp"))
        classified = False
        block_tids = []
        if isinstance(content, list):
            for block in content:
                if not (isinstance(block, dict)
                        and block.get("type") == "tool_result"):
                    continue
                is_err = block.get("is_error") is True
                effective = result_text(block.get("content"))
                if not effective and isinstance(tur, str):
                    effective = tur
                tid = block.get("tool_use_id")
                tid = tid if isinstance(tid, str) and tid else None
                if tid:
                    block_tids.append(tid)
                if not (is_err or tur_is_err
                        or (effective and is_rejection_text(effective))):
                    continue
                key = tid if tid else ("anon:%d" % anon)
                if key in seen:
                    continue
                seen.add(key)
                if not tid:
                    anon += 1
                classified = True
                if is_rejection_text(effective):
                    continue  # user rejection — not a failure (issue #46)
                tool, operation = calls.get(tid, ("?", ""))
                out.append({
                    "session_id": sid,
                    "ts_s": ts_s,
                    "tool": tool,
                    "operation": operation,
                    "error": (effective or "")[:300],
                    "error_type": "",
                    "call_id": tid,
                })
        # Pure sibling-string form: the record's toolUseResult is itself an
        # error but no tool_result block classified it (mine.py's shape).
        if not classified and tur_is_err:
            tid = block_tids[0] if block_tids else None
            key = tid if tid else ("anon:%d" % anon)
            if key in seen:
                continue
            seen.add(key)
            if not tid:
                anon += 1
            tool, operation = calls.get(tid, ("?", ""))
            out.append({
                "session_id": sid,
                "ts_s": ts_s,
                "tool": tool,
                "operation": operation,
                "error": tur[:300],
                "error_type": "",
                "call_id": tid,
            })
    return out[::-1]


def _ring_events_before(data_dir, session_id, ts_s, max_events=8) -> list:
    """Read the session's ops-ring events strictly BEFORE the failure (the
    hook at the failing turn would have seen exactly these). Ring path
    mirrors ops_tokens._ring_path (same sanitize rule; the ring-path
    fallback is "session"). Returns the descriptors, oldest-first, newest
    ``max_events`` kept. [] on any problem."""
    if not data_dir or not session_id:
        return []
    try:
        from storelib.ops_tokens import _ring_path
        hashed = _ring_path(data_dir, session_id)
        if os.path.isfile(hashed):
            return hashed
    except Exception:
        pass
    # Legacy fallback: pre-#122 rings used sanitized-stem names.
    safe = _SID_SAFE_RE.sub("_", session_id)[:128] or "session"
    path = os.path.join(data_dir, "ops", safe + ".log")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    events = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue  # torn concurrent append
        if not isinstance(obj, dict):
            continue
        try:
            ev_ts = int(obj.get("ts", 0))
        except (TypeError, ValueError):
            continue
        if ts_s and ev_ts > ts_s:
            continue  # only events the failing turn could have seen
        desc = obj.get("ops")
        if isinstance(desc, str) and desc:
            events.append(desc)
    return events[-max_events:] if max_events > 0 else []


def _load_ops_tokens():
    sys_path_saved = None
    try:
        import sys as _sys
        sys_path_saved = _sys.path[:]
        lib_dir = str(Path(__file__).resolve().parent)
        if lib_dir not in _sys.path:
            _sys.path.insert(0, lib_dir)
        import ops_tokens
        return ops_tokens
    except Exception:
        return None
    finally:
        if sys_path_saved is not None:
            import sys as _sys
            _sys.path[:] = sys_path_saved


def failure_query(failure: dict, data_dir, _ops_cache={}) -> tuple:
    """Derive the failure's query. Chain: the recovered OPERATION (the
    failed command for Bash, the file path for Edit/Read/Write — from the
    part table or the transcript's tool_use input) → the session's ops-ring
    events before the failure. Returns ``(query, source)`` where source is
    "operation" | "ring" | "none". A bare tool NAME is not a chain step:
    derive_ops_tokens("Bash") derives nothing (runner-head/file-shape
    gating), so name-only failures honestly land in no_query."""
    ops_mod = _ops_cache.get("mod")
    if ops_mod is None:
        ops_mod = _load_ops_tokens()
        _ops_cache["mod"] = ops_mod
    if ops_mod is None:
        return "", "none"
    operation = (failure.get("operation") or "").strip()
    if operation:
        tokens = ops_mod.derive_ops_tokens(operation)
        if tokens:
            return " ".join(tokens), "operation"
    events = _ring_events_before(
        data_dir, failure.get("session_id", ""), failure.get("ts_s") or 0)
    if events:
        tokens = ops_mod.derive_ops_tokens(*events)
        if tokens:
            return " ".join(tokens), "ring"
    return "", "none"


def host_default_store() -> str:
    """The store path the host WOULD resolve with a clean env (the path the
    miss-rate guard must refuse). Mirrors scripts/eval_self_corpus.py's
    _default_store_path: the home-override env vars are popped so an
    ambient ZMEM_STORE cannot make the guard compare against itself."""
    import sys as _sys
    saved = {k: os.environ.pop(k) for k in _HOME_ENV_VARS if k in os.environ}
    sys_path_saved = _sys.path[:]
    try:
        if str(_SCRIPTS_DIR) not in _sys.path:
            _sys.path.insert(0, str(_SCRIPTS_DIR))
        import host
        return str(host.resolve_store_path())
    finally:
        os.environ.update(saved)
        _sys.path[:] = sys_path_saved


def _pct(numerator: int, denominator: int):
    if denominator <= 0:
        return None
    return round(100.0 * numerator / denominator, 1)


def run_miss_report(store_path, db_path=None, transcripts=(),
                    bg_log_path=None, data_dir=None,
                    window_before_s=MEASUREMENT_WINDOW_BEFORE_S,
                    window_after_s=MEASUREMENT_WINDOW_AFTER_S,
                    limit=200, verbose=False,
                    min_token_overlap=2, decision_lines=None,
                    failure_rows_override=None, *,
                    prompt_events_override=None, recall_cache=None) -> dict:
    """Join mined failures × store recall × decision-log injections
    (read-only), plus the false-injection counter (issue #129).

    See the module docstring for the pinned bucket definitions. Returns a
    plain dict; ``{"error": ...}`` (never an exception) when the store is
    missing/unreadable/too old for the join — the report must not create or
    migrate stores. Memory CONTENT stays out of the default output (ids and
    namespaces only); ``verbose=True`` adds a short content preview per top
    missed id. ``min_token_overlap`` is the false-injection reference
    threshold (distinct ops tokens shared between an injected row and a
    later same-session reference event); the value used is echoed in
    ``report["false_injection"]["min_token_overlap"]``. ``decision_lines``
    and ``failure_rows_override`` are optional replay seams: callers that
    have already validated and scope-filtered those inputs can provide them
    without changing the historical parser/database discovery path when
    omitted.  ``prompt_events_override`` replaces only transcript prompt
    parsing in the nested false-injection counter; failure-derived and
    ops-ring references remain active.  ``recall_cache`` is an optional
    caller-owned cache for read-only recall results, allowing a replay to
    share memoized queries across bounded report buckets while preserving the
    historical per-call cache when omitted.
    """
    try:
        store = Path(store_path).expanduser()
    except (TypeError, ValueError):
        return {"error": "invalid store path"}
    # Swarm-review PRR-001: a negative window inverts the interval (empty
    # candidate set) and silently classifies every query-matched failure as
    # missed — reject loudly instead.
    try:
        window_before_s = int(window_before_s)
        window_after_s = int(window_after_s)
    except (TypeError, ValueError):
        return {"error": "invalid window: before/after must be integers"}
    if window_before_s < 0 or window_after_s < 0:
        return {"error": "invalid window: --miss-window-before/after must "
                         "be >= 0 seconds (got "
                         f"before={window_before_s}, after={window_after_s})"}
    if not store.is_file():
        return {"error": f"store not found (the join never creates one): "
                         f"{store}"}
    # Never connect()/_prepare_store: a mode=ro URI cannot create or migrate.
    # Probe BOTH load-bearing tables: a stale-schema store whose `memory`
    # table exists but whose `memory_fts` does not would otherwise slip past
    # this check and classify every failure as capture-gap (recall's FTS
    # OperationalError degrades to rows=[] inside storelib) — a schema
    # problem must be a loud error, never a misclassification.
    try:
        conn = _ro_connect(store)
        conn.execute("SELECT count(*) FROM memory").fetchone()
        conn.execute("SELECT count(*) FROM memory_fts").fetchone()
    except Exception as exc:
        return {"error": "store unreadable by the join (read-only; never "
                         f"migrated): {type(exc).__name__}: {exc}"}
    try:
        # Import lazily so a broken sibling cannot break the whole module.
        _sys_path_patch = None
        import sys as _sys
        _sys_path_patch = _sys.path[:]
        if str(_SCRIPTS_DIR) not in _sys.path:
            _sys.path.insert(0, str(_SCRIPTS_DIR))
        try:
            from storelib.recall import recall_memory
        finally:
            _sys.path[:] = _sys_path_patch
    except Exception as exc:
        try:
            conn.close()
        except Exception:
            pass
        return {"error": f"recall import failed: {type(exc).__name__}: {exc}"}

    if data_dir is None:
        data_dir = str(store.resolve().parent)
    if bg_log_path is None:
        # Issue #129 split: decision lines live in zmem-decisions.log
        # (with rotated segments); legacy deployments that never produced
        # one still read from zmem-bg.log. An explicit bg_log_path wins
        # over both.
        decisions_path = os.path.join(data_dir, "zmem-decisions.log")
        legacy_path = os.path.join(data_dir, "zmem-bg.log")
        if os.path.exists(decisions_path):
            bg_log_path = decisions_path
        elif os.path.exists(legacy_path):
            bg_log_path = legacy_path
        else:
            bg_log_path = decisions_path
    # Replay evaluators may provide an already validated, bucket-scoped list
    # from a private staged input.  The default path remains byte-for-byte
    # compatible: it still parses the active log (and its rotations) here.
    lines = (list(decision_lines) if decision_lines is not None
             else parse_bg_log(bg_log_path))
    # A cheap read records a pretool skip with no retrieval opportunity.
    # Count it separately so it neither dilutes retrieval telemetry nor
    # masks an unrelated failed tool in the same session.
    log_decision_count = len(lines)
    lines = [ln for ln in lines if ln.get("reason") != INJECT_REASON_CHEAP_READ]
    cheap_read_decisions = log_decision_count - len(lines)
    # An injection line is EITHER writer A's explicit reason=injected OR
    # writer B's legacy shape (status=injected with no reason field — the
    # session-start writer's pre-#114 form; it now emits reason= too, but
    # logs from mixed-version deployments keep both shapes readable).
    # Baseline-run finding: filtering on reason=injected alone silently
    # dropped every session-start injection and inflated the miss rate.
    injected = [ln for ln in lines
                if ln.get("reason") == "injected"
                or (ln.get("reason") is None
                    and ln.get("status") == "injected")]
    # Issue #133 (PR #132 follow-up): reason=disabled lines are the
    # ZMEM_INJECT=0 kill-switch marker — the hook was TOLD to inject
    # nothing, so a failure in such a window is "switch off", never a
    # retrieval miss. Without this bucket every disabled line collapses
    # into missed and a disabled box reports a false 100% miss rate.
    # issue #285/#133 class: every deliberate-silence boundary reason the
    # hub writes must be excluded from the missed classification, exactly
    # like the kill switch — a negotiation refusal is not a retrieval miss.
    # store-error joins the set at 0.139.0 (PR #427 closeout D-2b): a store
    # child that exited nonzero is a transport failure, not a retrieval
    # miss — counting it as missed would keep the old empty-pool line's
    # headline effect under a new name. envelope-error joins at this
    # release (issue #435): the zero-exit twin — a child that exited zero
    # with stdout that is not a JSON envelope is the same transport
    # failure class, not a healthy no-match.
    disabled_lines = [ln for ln in lines if ln.get("reason") in (
        "disabled", "protocol-incompatible", "deadline-exceeded",
        "store-error", "envelope-error")]
    decision_ts = [ln["ts"] for ln in lines]
    period = [min(decision_ts), max(decision_ts)] if decision_ts else None
    sid_lines = sum(1 for ln in lines if ln.get("sid") is not None)
    # Issue #116 (AC3): over-budget decisions in the log window — the B-1
    # report's verifier that the token budget is now a measured hard
    # ceiling. A decision line whose tokens=used/budget has used > budget
    # (both numeric) counts here; post-fix this must read zero.
    over_budget = sum(
        1 for ln in lines
        if ln.get("tok_used") is not None
        and ln.get("tok_budget") is not None
        and ln["tok_used"] > ln["tok_budget"])
    # Issue #136 (review round): per-arm attribution. parse_bg_log carries
    # the additive arms= field verbatim; the report aggregates it so an
    # operator can see WHICH arm carried a decision (post>0 = the arm
    # contributed candidates post-cap), split by whether the decision
    # injected anything. Lines without the field (pre-#136 logs,
    # reason=disabled kill-switch lines) count under lines_without_arms.
    arm_names = ("fts", "vec", "ent", "graph", "temporal")
    arm_carry: dict = {a: {"injected": 0, "silent": 0} for a in arm_names}
    arms_lines_with = 0
    arms_lines_without = 0
    for ln in lines:
        raw = ln.get("arms")
        if not raw:
            arms_lines_without += 1
            continue
        arms_lines_with += 1
        did_inject = (ln.get("reason") == "injected"
                      or (ln.get("reason") is None
                          and ln.get("status") == "injected"))
        bucket = "injected" if did_inject else "silent"
        for seg in str(raw).split(","):
            label, _, pq = seg.partition(":")
            if label not in arm_carry or not pq:
                continue
            post, _, _cap = pq.partition("/")
            try:
                carried = int(post) > 0
            except ValueError:
                carried = False
            if carried:
                arm_carry[label][bucket] += 1

    failures = []
    unmatched_globs = []
    transcript_files = []
    db_error = None
    if failure_rows_override is not None:
        failures.extend(failure_rows_override)
    elif db_path:
        try:
            failures.extend(failures_from_db_rich(db_path, limit=limit))
        except Exception as exc:
            # PRR-002: a broken failure substrate is a loud caveat (and a
            # report field), never a silent zero.
            db_error = f"{type(exc).__name__}: {exc}"
    for pattern in transcripts or ():
        matches = _glob.glob(str(pattern), recursive=True)
        if not matches:
            unmatched_globs.append(str(pattern))
        for path in matches:
            transcript_files.append(path)
            # A replay caller may have supplied an already staged and
            # window/session-filtered failure list.  Keep the transcript path
            # for the false-injection reference reader, but do not mine its
            # failures a second time.  The historical default still mines
            # every explicit transcript exactly as before.
            if failure_rows_override is None:
                failures.extend(failures_from_transcript_rich(path))
    # Fair merge before the limit truncates (broad-review M4): db-first
    # concatenation would starve every transcript failure whenever the db
    # alone fills the limit. Sort ALL failures newest-first (timestamp-less
    # last), THEN dedupe (call_id keeps distinct same-second failures
    # apart — broad-review L7), THEN truncate.
    failures.sort(key=lambda f: f.get("ts_s") or 0, reverse=True)
    deduped = []
    seen = set()
    for f in failures:
        key = (f.get("session_id"), f.get("ts_s"), f.get("tool"),
               f.get("call_id"), (f.get("error") or "")[:60])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(f)
    failures_truncated = len(deduped) > max(1, int(limit))
    failures = deduped[:max(1, int(limit))]
    # Review PRR-008: the false-injection counter's reference side must not
    # shrink with --miss-limit (that would inflate the false rate). The
    # join keeps its truncation for the window attribution; the counter
    # sees every deduped failure and its row scope rides the report.
    counter_failures = deduped

    counts = {"surfaced_sid": 0, "surfaced_legacy": 0, "missed": 0,
              "capture_gap": 0, "no_query": 0, "disabled": 0}
    query_source = {"operation": 0, "ring": 0, "none": 0}
    missed_all_only = 0
    legacy_attributions = 0
    counts_disabled_transport_error = 0
    in_period = 0
    no_timestamp = 0
    recall_errors = 0
    missed_id_counts: dict = {}
    id_meta: dict = {}
    missed_shapes: dict = {}
    if recall_cache is None:
        recall_cache = {}

    def _recall(query: str, prompt_timestamp: str | None = None):
        """Zero-write recall; returns the row list, or None when the recall
        itself errored (swarm-review PRR-003: a retrieval failure must be
        distinguishable from a genuine capture gap, never counted as one).
        PR #458 review PO-1: the replay rides the decision line's prompt
        clock (pts=) so temporal delivered/missed accounting is
        reproducible from the log alone, never steerable by report-time
        wall clock."""
        cache_key = (query, prompt_timestamp or "")
        if cache_key in recall_cache:
            return recall_cache[cache_key]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            try:
                rows = recall_memory(conn, query=query, namespace=None,
                                     limit=5, **_JOIN_RECALL_KWARGS,
                                     prompt_timestamp=prompt_timestamp)
            except Exception:
                rows = None
        recall_cache[cache_key] = rows
        return rows

    for f in failures:
        # Broad-review M5: a failure with no usable timestamp has no window
        # — classify it as unmeasurable (excluded + caveated), never as
        # missed (a dead [-1800,+300]-around-1970 window would guarantee a
        # false miss).
        if not f.get("ts_s"):
            no_timestamp += 1
            continue
        query, source = failure_query(f, data_dir)
        query_source[source] += 1
        if period is not None and f.get("ts_s") \
                and period[0] <= f["ts_s"] <= period[1]:
            in_period += 1
        if not query:
            counts["no_query"] += 1
            continue
        # Broad-review M6: only a REAL session id on both sides proves
        # attribution. sid-less lines (pre-#94) AND sid=unknown lines
        # (a host that supplied no session id — e.g. non-launcher
        # session-start invocations) get the weaker legacy treatment,
        # never sid-proof and never attribution-dead.
        f_sid = sanitize_sid(f.get("session_id", ""))
        f_sid_real = bool((f.get("session_id") or "").strip())
        ts_s = f.get("ts_s") or 0
        lo = ts_s - int(window_before_s)
        hi = ts_s + int(window_after_s)
        # PR #458 review PO-1: replay the recall with the SAME prompt clock
        # the hook decided under, taken from the newest sid-proofed
        # candidate decision line in the failure's window that carries
        # pts= (hook lane lines only). Pre-pts lines replay at wall clock
        # exactly as before, so the metric stays comparable across mixed
        # logs. Deterministic: the last candidate in log order wins ties
        # at equal ts (>= keeps the chronologically-newest line for
        # append-ordered logs). Sid-less legacy candidates are excluded —
        # a sid-less line is not attributable to THIS session's failure,
        # and pre-#94 hook lines predate the field entirely.
        cand_sid = []
        cand_legacy = []
        replay_pts = None
        replay_pts_ts = None
        for ln in injected:
            if not (lo <= ln["ts"] <= hi):
                continue
            ln_sid = ln.get("sid")
            if ln_sid is None or ln_sid == "unknown":
                cand_legacy.append(ln)
            elif ln_sid == f_sid and f_sid_real:
                cand_sid.append(ln)
                if ln.get("pts") and (replay_pts_ts is None
                                      or ln["ts"] >= replay_pts_ts):
                    replay_pts = ln["pts"]
                    replay_pts_ts = ln["ts"]
        rows = _recall(query, replay_pts)
        if rows is None:
            # PRR-003: a failed recall is a measurement error, not a
            # capture gap — exclude from every rate with a caveat.
            recall_errors += 1
            continue
        if not rows:
            counts["capture_gap"] += 1
            continue
        matched = {r.get("id") for r in rows if r.get("id")}
        for r in rows:
            rid = r.get("id")
            if rid:
                id_meta[rid] = (r.get("namespace") or "",
                                (r.get("content") or "")[:120])
        if any(matched & set(ln["ids"]) for ln in cand_sid):
            counts["surfaced_sid"] += 1
        elif any(matched & set(ln["ids"]) for ln in cand_legacy):
            counts["surfaced_legacy"] += 1
            legacy_attributions += 1
        elif f_sid_real and any(
                lo <= ln["ts"] <= hi
                and (ln.get("sid") == f_sid
                     or ln.get("sid") in (None, "unknown"))
                for ln in disabled_lines):
            # Issue #133: the switch was OFF for THIS SESSION around this
            # failure — the hook logged reason=disabled and injected nothing
            # by design. Not a miss: excluded from the numerator AND the
            # denominator so a disabled window reads as "switch off", never
            # 100% miss. Review round (PRR-004): sid-correlated like the
            # injected branches — another NAMED session's kill-switch window
            # must not absorb this session's genuine miss (ZMEM_INJECT is
            # per-process env, so concurrent sessions can differ). Sid-less
            # disabled lines (hosts that never supplied a session id, pre-#94
            # logs) weakly match any failure, mirroring the
            # surfaced-sid/surfaced-legacy split above — a sid-less disabled
            # line is still proof the switch was off for whatever ran.
            # 0.139.0 (PR #434 closeout D-2b): reason=store-error joins the
            # exclusion — a store child that exited nonzero is a transport
            # failure, not a retrieval miss — and the caveat text below
            # splits by reason so the operator is never told the inject
            # switch was off when the store actually failed.
            counts["disabled"] += 1
            if any(
                    lo <= ln["ts"] <= hi
                    and (ln.get("sid") == f_sid
                         or ln.get("sid") in (None, "unknown"))
                    and ln.get("reason") in ("store-error",
                                             "envelope-error")
                    for ln in disabled_lines):
                counts_disabled_transport_error += 1
        else:
            counts["missed"] += 1
            tool = f.get("tool") or "?"
            missed_shapes[tool] = missed_shapes.get(tool, 0) + 1
            for rid in matched:
                missed_id_counts[rid] = missed_id_counts.get(rid, 0) + 1
            if any(matched & set(ln["all"]) for ln in cand_sid + cand_legacy):
                missed_all_only += 1

    # Issue #129: the false-injection direction rides the same report so
    # both rates always print together (doctor --miss-rate). The counter
    # consumes the SAME parsed decision lines, the open store connection
    # (row content for the token arm — must run BEFORE conn.close()), and
    # the mined failure rows; the ops ring is read per sid from data_dir.
    # Best-effort: a counter failure must never take the join report down.
    try:
        from storelib.false_inject import build_false_injection_report
        false_injection = build_false_injection_report(
            lines, conn=conn, data_dir=data_dir,
            failure_rows=counter_failures, transcripts=transcript_files,
            min_token_overlap=min_token_overlap,
            prompt_events_override=prompt_events_override)
    except Exception as exc:
        false_injection = {
            "degraded": True,
            "overall": {"injected": 0, "used": 0, "false": 0,
                        "false_rate": None},
            "per_moment": {},
            "min_token_overlap": max(1, int(min_token_overlap)),
            "caveats": ["false-injection counter failed: "
                        f"{type(exc).__name__}: {exc}"],
        }

    try:
        conn.close()
    except Exception:
        pass

    surfaced_total = counts["surfaced_sid"] + counts["surfaced_legacy"]
    strict_denom = counts["missed"] + counts["surfaced_sid"]
    miss_rate = (round(counts["missed"] / (counts["missed"] + surfaced_total), 3)
                 if (counts["missed"] + surfaced_total) > 0 else None)
    # The strict rate is meaningless until sid-carrying lines exist at all
    # (missed/(missed+0) would read as a false 1.0 on a legacy-only log).
    strict = None
    if sid_lines > 0 or counts["surfaced_sid"] > 0:
        strict = (round(counts["missed"] / strict_denom, 3)
                  if strict_denom > 0 else None)

    top_missed = sorted(missed_id_counts.items(), key=lambda kv: -kv[1])[:10]
    top_missed_ids = []
    for rid, n in top_missed:
        ns, content = id_meta.get(rid, ("", ""))
        entry = {"id": rid, "namespace": ns, "missed_count": n}
        if verbose:
            entry["content_preview"] = content
        top_missed_ids.append(entry)

    caveats = []
    for pattern in unmatched_globs:
        caveats.append(f"transcript glob matched no files: {pattern}")
    if db_error:
        caveats.append(
            f"the episodic failure db could not be read ({db_error}) — the "
            "failure side of this run is incomplete; fix the db or point "
            "--miss-db at a healthy copy and re-run")
    if recall_errors:
        caveats.append(
            f"{recall_errors} failure(s) could not be recalled (store read "
            "error) — excluded from every rate, never counted as "
            "capture-gap")
    if (failures and counts["missed"] == 0 and counts["surfaced_sid"] == 0
            and counts["surfaced_legacy"] == 0
            and counts["disabled"] == 0):
        caveats.append(
            "no miss-rate denominator: every examined failure landed in "
            "capture-gap or no-query — the rate fields are null by "
            "construction for this run.")
    if failures_truncated:
        caveats.append(
            f"failure limit ({limit}) reached — older failures beyond the "
            "limit were not examined; raise --miss-limit for fuller "
            "coverage")
    if no_timestamp:
        caveats.append(
            f"{no_timestamp} failure(s) had no usable timestamp — excluded "
            "from every rate (no window can be evaluated)")
    if query_source["none"]:
        caveats.append(
            f"{query_source['none']} failure(s) derived no query (no "
            "recovered operation and no ops ring) — unmeasurable, excluded "
            "from every rate. On boxes where the ops-ring lane is not yet "
            "deployed this bucket can dominate until rings accumulate.")
    if legacy_attributions:
        caveats.append(
            f"{legacy_attributions} surfaced attribution(s) rest on pre-#94 "
            "sid-less bg-log lines (time-window + id overlap only); "
            "miss_rate_strict_sid excludes them.")
    if counts["disabled"]:
        _kw = counts["disabled"] - counts_disabled_transport_error
        if _kw:
            caveats.append(
                f"{_kw} failure(s) fell in deliberate-silence windows "
                "(bg-log reason=disabled / protocol-incompatible / "
                "deadline-exceeded) — the inject switch was off or the "
                "transport refused by design, so nothing could have been "
                "injected; excluded from miss_rate and miss_rate_strict_sid."
                " Read this as deliberate silence, not as misses.")
        if counts_disabled_transport_error:
            caveats.append(
                f"{counts_disabled_transport_error} failure(s) fell in "
                "store-transport-failure windows (bg-log reason=store-error"
                " or reason=envelope-error — the store child exited "
                "nonzero, e.g. a partial-upgrade store rejecting an "
                "unknown hook flag, or exited zero with stdout that is "
                "not a JSON envelope, a corrupted output channel); "
                "excluded from miss_rate and miss_rate_strict_sid. Fix "
                "the store transport — this is not a retrieval miss and "
                "not the inject switch.")
    if disabled_lines and not counts["disabled"]:
        _se_lines = sum(1 for ln in disabled_lines
                        if ln.get("reason") in ("store-error",
                                                "envelope-error"))
        if _se_lines:
            caveats.append(
                f"{_se_lines} store-transport-failure decision line(s) "
                "(reason=store-error or reason=envelope-error) present "
                "in the bg log, but no examined failure fell inside "
                "those windows.")
        if len(disabled_lines) - _se_lines:
            caveats.append(
                f"{len(disabled_lines) - _se_lines} deliberate-silence "
                "decision line(s) (reason=disabled / protocol-incompatible "
                "/ deadline-exceeded) present in the bg log, but no "
                "examined failure fell inside those windows.")
    if counts["missed"] and period and in_period < counts["missed"]:
        caveats.append(
            "bg-log coverage is partial (the log truncates at its size cap);"
            " missed counts may include failures whose injections predate"
            " the surviving log window.")
    if not lines:
        caveats.append("no bg-log decision lines found — every matched "
                       "failure is classified missed by construction.")

    # Issue #153: retain the complete parsed attribution surface in the
    # read-only report.  The exact matrix is always 20 rows, sorted and
    # zero-filled; the aggregate side records lane-less/compatibility values
    # that intentionally do not fit the named report projection.
    # Issue #124: feedback totals + associations. A malformed sidecar
    # returns the existing report error shape plus a bounded diagnostic and
    # never creates a store (the rollup opens the store read-only).
    try:
        conn_ro = sqlite3.connect(
            f"file:{store.resolve().as_posix()}?mode=ro", uri=True)
        try:
            feedback_values, feedback_associations, malformed_sidecar = (
                feedback_surface(conn_ro, data_dir))
        finally:
            conn_ro.close()
    except Exception:
        feedback_values = {key: 0 for key in FEEDBACK_KEYS}
        feedback_associations = []
        malformed_sidecar = None
    if malformed_sidecar is not None:
        return {"error": "malformed feedback sidecar",
                "diagnostic": malformed_sidecar}

    attribution_matrix = _decision_matrix(lines)
    attribution_aggregate = _attribution_aggregate(lines)

    return {
        "store": str(store.resolve()),
        "data_dir": data_dir,
        "bg_log_path": bg_log_path,
        "bg_log_decision_lines": log_decision_count,
        "cheap_read_decisions": cheap_read_decisions,
        "bg_log_period": period,
        "failures_examined": len(failures),
        "failures_truncated": failures_truncated,
        "false_injection_failure_rows": len(counter_failures),
        "no_timestamp": no_timestamp,
        "recall_errors": recall_errors,
        "db_error": db_error,
        "failures_in_bg_log_period": in_period,
        "counts": counts,
        "miss_rate": miss_rate,
        "miss_rate_strict_sid": strict,
        "over_budget": over_budget,
        "arms": {"lines_with_arms": arms_lines_with,
                 "lines_without_arms": arms_lines_without,
                 "carried": arm_carry},
        "false_injection": false_injection,
        "total_applied": feedback_values["total_applied"],
        "total_violated": feedback_values["total_violated"],
        "nonzero_applied": feedback_values["nonzero_applied"],
        "nonzero_violated": feedback_values["nonzero_violated"],
        "matched_applied": feedback_values["matched_applied"],
        "matched_violated": feedback_values["matched_violated"],
        "unmatched_operations": feedback_values["unmatched_operations"],
        "feedback_associations": feedback_associations,
        "lane_moment_matrix": attribution_matrix,
        "attribution": {
            "matrix": attribution_matrix,
            "aggregate": attribution_aggregate,
        },
        "missed_all_only": missed_all_only,
        "query_source": query_source,
        "no_query_pct": _pct(counts["no_query"], len(failures)),
        "sid_coverage_pct": _pct(sid_lines, len(lines)),
        "legacy_attributions": legacy_attributions,
        "window": {"before_s": int(window_before_s),
                   "after_s": int(window_after_s)},
        "top_missed_ids": top_missed_ids,
        "missed_shapes": sorted(missed_shapes.items(),
                                key=lambda kv: -kv[1])[:10],
        "caveats": caveats,
    }


# ---------------------------------------------------------------------------
# Issue #124 (Workstream E): observational feedback totals for the report
# surfaces (miss report, doctor voyager-counters check, stats). Read-only:
# four SQL aggregates over live rows plus counts of the per-session feedback
# sidecar records under the data dir.
# ---------------------------------------------------------------------------

FEEDBACK_KEYS = ("total_applied", "total_violated", "nonzero_applied",
                 "nonzero_violated", "matched_applied", "matched_violated",
                 "unmatched_operations")


def feedback_sql_totals(conn):
    """First four feedback keys, in contract order, over LIVE rows."""
    row = conn.execute(
        "SELECT COALESCE(SUM(applied_count), 0), "
        "COALESCE(SUM(violated_count), 0), "
        "COALESCE(SUM(CASE WHEN applied_count > 0 THEN 1 ELSE 0 END), 0), "
        "COALESCE(SUM(CASE WHEN violated_count > 0 THEN 1 ELSE 0 END), 0) "
        "FROM memory WHERE superseded_at IS NULL"
    ).fetchone()
    return {
        "total_applied": int(row[0] or 0),
        "total_violated": int(row[1] or 0),
        "nonzero_applied": int(row[2] or 0),
        "nonzero_violated": int(row[3] or 0),
    }


def feedback_sidecar_counts(data_dir):
    """Counts of applied/violated/unmatched sidecar records for the data
    dir, the matched association rows (five fields each, sorted), and the
    path of a malformed sidecar if one was found (None otherwise)."""
    import json as _json
    from pathlib import Path as _Path
    counts = {"matched_applied": 0, "matched_violated": 0,
              "unmatched_operations": 0}
    associations = []
    malformed = None
    ops_dir = _Path(data_dir) / "ops" if data_dir else None
    if ops_dir is not None and ops_dir.is_dir():
        for path in sorted(ops_dir.glob("*.feedback.jsonl")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            records = []
            ok = True
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    rec = _json.loads(line)
                except ValueError:
                    ok = False
                    break
                if not isinstance(rec, dict):
                    ok = False
                    break
                records.append(rec)
            if not ok:
                malformed = str(path)
                break
            for rec in records:
                verdict = rec.get("verdict")
                if verdict == "applied":
                    counts["matched_applied"] += 1
                elif verdict == "violated":
                    counts["matched_violated"] += 1
                elif verdict == "unmatched":
                    counts["unmatched_operations"] += 1
                if verdict in ("applied", "violated") and rec.get("memory_id"):
                    associations.append({
                        "session_id": rec.get("session_id"),
                        "event_id": rec.get("event_id"),
                        "memory_id": rec.get("memory_id"),
                        "overlap": int(rec.get("overlap") or 0),
                        "evidence_id": rec.get("evidence_id"),
                    })
    associations.sort(key=lambda a: (a.get("session_id") or "",
                                     a.get("event_id") or "",
                                     a.get("memory_id") or ""))
    return counts, associations, malformed


def feedback_surface(conn, data_dir):
    """(ordered seven-key dict, associations, malformed sidecar path)."""
    values = feedback_sql_totals(conn)
    counts, associations, malformed = feedback_sidecar_counts(data_dir)
    values.update(counts)
    return values, associations, malformed
