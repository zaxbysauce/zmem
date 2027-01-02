from __future__ import annotations

import argparse
import calendar
import contextlib
import hashlib
import io
import itertools
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import glob
from datetime import datetime, timezone
from pathlib import Path

import embed_profiles as _profiles
from storelib.entity import link_memory_entities, relink_memory, split_tag_tokens
from storelib.mine import _sanitize_error_text, _sanitize_pack_content
from storelib.schema import ALLOWED_SIGNALS, ALLOWED_TYPES, ALLOWED_TAINTS, GLOBAL_NAMESPACE, MAX_CONTENT_CHARS, PURGED_EVIDENCE, SIGNAL_CONFIDENCE, STATE_EXPIRY_CLASSES, STORE_PATH, _clear_content_norm_dirty, _commit, _normalize_content, _parse_iso_to_epoch, now_iso, read_purged
from storelib.path_pattern import normalize_pattern
from storelib.state_expiry import validate_inject_until
from storelib.write import (
    _DURABLE_KEEPER_FILTER, _SQLiteAddTransaction, _renew_expired_keeper,
)
from storelib.prepared_embedding import StalePreparedEmbedding, VectorPreparationUnavailable, prepare_embedding
from storelib.write import CapturePolicyRefusal, QUARANTINE_REASONS, REASON_UNREDACTABLE_SECRET, _GLOBAL_NEAR_MISS_STEMS, _normalize_capture_mode, apply_capture_policy, quarantine_import_row, _default_taint_for_signal, _detect_duplicate, _global_near_miss_key, _has_prompt_injection_risk, _merge_on_dedup, _merge_tag_strings, fit_tags, keep_safety_tags, report_left_out_tags, _warn_degraded_embeddings_once, supersede_memory, redact_text, warn_reserved_source_ref, KNOWLEDGE_SOURCE_REF_PREFIX, _has_knowledge_prefix
# PR1 (knowledge companion): the ingest-side demotion of imported pointer
# payloads. storelib.knowledge imports storelib.write only, so this import
# introduces no cycle.
from storelib.knowledge import demote_imported_payload
from storelib.write import SUBJECT_MAX_EXACT_CANDIDATES as _CAP
from schema_meta import STATE_REV_MAX  # noqa: F401
from schema_meta import worse_taint  # noqa: F401
from storelib.evidence import (
    EVIDENCE_KINDS,
    EVIDENCE_LANES,
    EVIDENCE_MOMENTS,
    EVIDENCE_MAX_EXCERPT_CHARS,
    EVIDENCE_INPUT_MAX_EXCERPT_CHARS,
    _SQLITE_INT_MAX,
    _validate_ts,
)
from storelib import generation as _store_generation

EXPORT_PACK_DEFAULT_PROJECT_LIMIT = 50

EXPORT_PACK_DEFAULT_GLOBAL_LIMIT = 15

EXPORT_PACK_DEFAULT_MIN_CONFIDENCE = 0.6

EXPORT_PACK_DEFAULT_MAX_BYTES = 32768



def _pack_query(conn: sqlite3.Connection, namespace: str, limit: int, min_confidence: float):
    """Stream eligible pack rows in deterministic 500-row keyset pages (#505).

    Credential withholding does not consume a selection slot; withheld rows
    before the last selected eligible row remain in the render stream (#443).
    """
    if limit <= 0:
        return
    from storelib.recall import _annotate_expiry, derived_lane_ineligible

    selected = 0
    last = None
    while True:
        where = (
            "namespace=? AND superseded_at IS NULL AND confidence >= ? "
            "AND type != 'entity_card'")
        params: list[object] = [namespace, min_confidence]
        if last is not None:
            c, usage, ts, ident = last
            where += (
                " AND (confidence < ? OR (confidence = ? AND "
                "(retrieval_count + surfaced_count) < ?) OR "
                "(confidence = ? AND (retrieval_count + surfaced_count) = ? "
                "AND ingestion_ts < ?) OR (confidence = ? AND "
                "(retrieval_count + surfaced_count) = ? AND ingestion_ts = ? "
                "AND id > ?))")
            params.extend((c, c, usage, c, usage, ts, c, usage, ts, ident))
        raw_page = [dict(row) for row in conn.execute(
            "SELECT id,type,signal,content,source_ref,tags,confidence,"
            "(retrieval_count + surfaced_count) AS usage,ingestion_ts,taint "
            "FROM memory WHERE " + where + " ORDER BY confidence DESC, "
            "(retrieval_count + surfaced_count) DESC, ingestion_ts DESC, id ASC "
            "LIMIT 500", params).fetchall()]
        if not raw_page:
            break
        last_row = raw_page[-1]
        last = (last_row["confidence"], last_row["usage"],
                last_row["ingestion_ts"], last_row["id"])
        # Keep the active working set to one raw page plus selected output.
        _annotate_expiry(conn, raw_page)
        for row in raw_page:
            if derived_lane_ineligible(row) is not None:
                continue
            row = _withhold_pack_rows([row])[0]
            if not row.get("withheld_for_secret"):
                row["_pack_normalized_content"] = _normalize_content(row.get("content"))
                selected += 1
            yield row
            if selected >= limit:
                return
        if len(raw_page) < 500:
            break


PACK_WITHHELD_MARKER = "[WITHHELD: SECRET]"


def _withhold_pack_rows(rows: list) -> list:
    """Apply the shared credential withhold (#352/#256 law) to pack rows.

    Withheld rows keep their type/signal so the bullet still renders -- as the
    shared ``PACK_WITHHELD_MARKER`` -- and are never silently dropped (the
    operator must see that a row existed and was withheld). Lazy import: the
    recall module is heavy and sync must stay importable on its own."""
    from storelib.recall import _withhold_credential_rows
    return _withhold_credential_rows(rows)


def _pack_namespace_display(namespace: str) -> str:
    """The namespace as rendered in the pack title and the refusal line.

    A credential-shaped namespace (#443 AC3, critic-reproduced on both the
    title arm and the empty-pack stderr refusal) is blanked -- the same rule
    the shared withheld stub applies to its own ``namespace`` field."""
    from storelib.recall import _credential_shaped_text
    if isinstance(namespace, str) and _credential_shaped_text(namespace):
        return ""
    return namespace

def _render_pack(namespace: str, store_path: str, project_rows, global_rows, max_bytes: int) -> str:
    """Render the Tier 1 markdown memory pack (#505).

    Bullets are added greedily in document order (project section, then the
    global one). Each row is tested INDIVIDUALLY against the budget: if adding
    that bullet would push the UTF-8-encoded output past max_bytes it is
    skipped and counted toward the trailing omitted-count note, and the walk
    CONTINUES -- a later, smaller row still gets its bullet. (Skipping the
    rest of the pack after the first oversized row would let one long memory
    silently delete every other memory from the pack.) A bullet is only ever
    added whole, never truncated.

    Budget accounting: `max_bytes` is a budget over the WHOLE rendered pack
    measured as UTF-8 bytes -- structural framing included. Each candidate
    bullet is tested against the running `lines` (which already contains the
    header comment, title, and any section headings/"(none)" placeholders
    appended so far), so structural text DOES count toward the cap. The one
    exception is the trailing omitted-count footer (appended after the budget
    loop finishes), which is not budget-controlled -- it is a mandatory
    accounting note and must always render so an operator can see rows were
    dropped (#37 L1: earlier prose claimed structural text was "exempt from
    the cap", but the budget check sums all accumulated lines).

    Every rendered field goes through _sanitize_pack_content first: pack rows
    can be remote-authored (Tier 3 sync) and the pack is read as context by
    other agents, so no row may break out of its bullet.
    """
    today = time.strftime("%Y-%m-%d", time.gmtime())
    lines: list[str] = [
        f"<!-- Auto-generated by `zmem export-pack` on {today}. "
        "Do not hand-edit -- this file is overwritten by the next export-pack run. -->",
        f"# Memory pack: {_pack_namespace_display(namespace)}",
        "",
    ]

    state = {"omitted": 0}
    rendered_project_content: set[str] = set()

    def _emit_section(title: str, rows, *, project: bool) -> None:
        lines.append(f"## {title}")
        any_row = False
        for row in rows:
            any_row = True
            normalized = row.get("_pack_normalized_content")
            if not project and normalized is not None and normalized in rendered_project_content:
                continue
            # #443 AC3: a withheld row renders the shared marker in place of
            # its content -- never dropped, never truncated, never raw.
            body = (PACK_WITHHELD_MARKER if row.get("withheld_for_secret")
                    else _sanitize_pack_content(row["content"]))
            bullet = (
                f"- **[{_sanitize_pack_content(row['type'])}"
                f"/{_sanitize_pack_content(row['signal'])}]** "
                f"{body}"
            )
            projected = len(("\n".join(lines + [bullet]) + "\n").encode("utf-8"))
            if projected > max_bytes:
                # Per-row skip, NOT a sticky stop: a single oversized memory
                # must not evict every other row behind it.
                state["omitted"] += 1
                continue
            lines.append(bullet)
            if project and normalized is not None:
                rendered_project_content.add(normalized)
        if not any_row:
            lines.append("(none)")
        lines.append("")

    _emit_section("Project knowledge", project_rows, project=True)
    _emit_section(f"Cross-project lessons ({GLOBAL_NAMESPACE})", global_rows,
                  project=False)

    if state["omitted"]:
        lines.append(
            f"*({state['omitted']} row(s) omitted to stay within --max-bytes={max_bytes})*"
        )

    return "\n".join(lines) + "\n"

def cmd_export_pack(
    conn: sqlite3.Connection,
    *,
    namespace: str,
    out: str | None = None,
    project_limit: int = EXPORT_PACK_DEFAULT_PROJECT_LIMIT,
    global_limit: int = EXPORT_PACK_DEFAULT_GLOBAL_LIMIT,
    min_confidence: float = EXPORT_PACK_DEFAULT_MIN_CONFIDENCE,
    max_bytes: int = EXPORT_PACK_DEFAULT_MAX_BYTES,
) -> int:
    """Write (or print) the Tier 1 markdown memory pack for `namespace`.
    Returns a process exit code."""
    project_rows = ([] if project_limit <= 0 else
                    _pack_query(conn, namespace, project_limit,
                                min_confidence))
    global_rows = ([] if global_limit <= 0 else
                   _pack_query(conn, GLOBAL_NAMESPACE, global_limit,
                               min_confidence))
    project_iter, global_iter = iter(project_rows), iter(global_rows)
    project_first = next(project_iter, None)
    global_first = next(global_iter, None)
    project_rows = itertools.chain(() if project_first is None else (project_first,), project_iter)
    global_rows = itertools.chain(() if global_first is None else (global_first,), global_iter)
    if project_first is None and global_first is None:
        # #443 AC3: the refusal line is a render arm too -- a credential-shaped
        # namespace must not echo verbatim on stderr (critic-reproduced).
        print(
            f"[zmem] export-pack: no live memories at/above confidence "
            f"{min_confidence} in namespace={_pack_namespace_display(namespace)} "
            f"(or {GLOBAL_NAMESPACE}) "
            "-- an empty pack is almost certainly a wrong --namespace; refusing",
            file=sys.stderr,
        )
        return 2

    text = _render_pack(namespace, str(STORE_PATH), project_rows, global_rows, max_bytes)

    if out:
        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # newline="\n" disables Python's write-side newline translation so the
        # file keeps LF endings on Windows too (quiet diffs for a regenerated,
        # checked-in pack).
        with open(out_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        print(f"[zmem] export-pack: wrote {out_path} ({len(text.encode('utf-8'))} bytes)")
    else:
        sys.stdout.write(text)
    return 0

class _PreV14Evidence(Exception):
    """Internal sentinel for a genuinely absent pre-v14 table set."""


class _MemoryEvidenceEndpointMissing(ValueError):
    def __init__(self, lineno: int) -> None:
        self.lineno = lineno
        super().__init__("memory_evidence endpoint not found")


def _missing_memory_evidence_endpoint(obj: dict) -> _MemoryEvidenceEndpointMissing:
    """Format an association endpoint failure with its physical input line."""
    return _MemoryEvidenceEndpointMissing(obj["_source_lineno"])


def _cmd_export_jsonl_body(
    conn: sqlite3.Connection,
    *,
    out: str | None = None,
    namespace: str | None = None,
    include_superseded: bool = False,
) -> int:
    """Write one JSON object per line for LIVE rows (plus tombstoned rows too
    when include_superseded), sorted by ingestion_ts then id for deterministic
    diffs. No embedding fields -- bytes are not portable across machines;
    receivers rebuild via `reembed`.

    PR #385 review F-3 (PRR-002): ``entity_card`` rows are NEVER exported
    (live or superseded) — cards never travel; the destination re-derives
    them via its own organize cadence sweep. Every ingest surface refuses the
    type, so an exported card could only fail the strict re-ingest (exit 2,
    zero applied) or drop as legacy noise."""
    # The public wrapper owns the read snapshot and its rollback cleanup; this
    # body keeps one snapshot across memory, episode, and evidence sections.
    # Never silently downgrade a partial v14 schema to a legacy export.
    schema_rows = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('evidence','episode_evidence','memory_evidence')"
        ).fetchall()
    }
    evidence_schema = {
        "evidence", "episode_evidence", "memory_evidence",
    }
    if schema_rows and schema_rows != evidence_schema:
        raise sqlite3.DatabaseError(
            "incomplete v14 evidence schema: " + ",".join(sorted(schema_rows))
        )
    if not schema_rows:
        # A schema-14 store with all three evidence tables removed is a
        # damaged v14 store, not a legitimate pre-v14 export. Use the marker
        # only to distinguish that case; stores predating the marker retain
        # the historical legacy-only export behavior.
        try:
            version_row = conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
            schema_version = int(version_row[0]) if version_row else None
        except sqlite3.OperationalError:
            schema_version = None
        except (TypeError, ValueError) as exc:
            raise sqlite3.DatabaseError(
                "invalid schema_version while checking v14 evidence schema"
            ) from exc
        if schema_version is not None and schema_version >= 14:
            raise sqlite3.DatabaseError(
                "schema-14 store is missing the v14 evidence schema"
            )
    evidence_available = schema_rows == evidence_schema

    clauses = []
    params: list = []
    if namespace:
        clauses.append("namespace=?")
        params.append(namespace)
    if not include_superseded:
        clauses.append("superseded_at IS NULL")
    # PR #385 review F-3 (PRR-002, 2026-10-18): cards never travel. The
    # born-only-through-refresh invariant means an entity_card row is store-
    # local DERIVED state — every ingest surface refuses the type, so an
    # exported card could only be refused (strict re-ingest exits 2 with
    # zero applied, executed at base) or dropped as noise. The destination
    # re-derives cards via its own cadence sweep. Applied UNCONDITIONALLY to
    # the one memory query both the live-only and --include-superseded
    # variants share, so every export shape omits live AND tombstoned cards.
    clauses.append("type != 'entity_card'")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"""SELECT id, namespace, type, content, tags, source_ref, confidence, signal,
                   valid_from, valid_until, update_of, taint,
                   ingestion_ts, superseded_at, supersede_reason, merged_from,
                   trust_score, applied_count, violated_count, state_rev,
                   path_pattern
            FROM memory {where}
            ORDER BY ingestion_ts, id""",
        params,
    ).fetchall()

    # v11 (issue #61, 6.6/sync): outgoing link edges, grouped per src_id in one
    # pass. Links ARE carried in the JSONL (unlike entities, they are not
    # deterministically re-derivable per row — they depend on the neighbor set
    # at write time and on curated contradicts/supports). Only OUTGOING edges
    # are emitted: symmetric pairs are exported from BOTH endpoints' rows, so
    # a directed re-insert on ingest restores the table exactly. Extra keys
    # are backward-compatible: a pre-v11 validator reads fields via obj.get()
    # and never rejects unknown keys, so an older client can still ingest this
    # file (it just drops trust_score/links).
    exported_ids: set[str] = {r["id"] for r in rows}
    link_map: dict = {}
    exported_eps: set[str] = set()
    try:
        for e in conn.execute(
            "SELECT src_id, dst_id, relation, score, created_at FROM memory_link "
            "ORDER BY src_id, relation, dst_id"
        ).fetchall():
            if e["src_id"] not in exported_ids or e["dst_id"] not in exported_ids:
                continue
            link_map.setdefault(e["src_id"], []).append({
                "dst": e["dst_id"], "relation": e["relation"],
                "score": e["score"], "created_at": e["created_at"],
            })
    except sqlite3.OperationalError:
        pass  # memory_link absent (pre-v11 store never migrated) — export without links

    # v15 (issue #173): the memory_expiry side-table records, grouped per
    # memory_id. Only records whose parent is IN the export are emitted (the
    # contract's "omit side-table records whose parent is not in the export" —
    # a namespace-filtered or live-only export drops the orphan with its
    # parent); a pre-v15 store has no side table and exports without records.
    expiry_map: dict = {}
    try:
        for x in conn.execute(
            "SELECT memory_id, inject_until, expiry_class FROM memory_expiry"
        ).fetchall():
            if x["memory_id"] in exported_ids:
                expiry_map[x["memory_id"]] = x
    except sqlite3.OperationalError:
        # memory_expiry absent (pre-v15 store, or externally damaged v15):
        # export without expiry records — but SAY so on stderr, matching the
        # legacy ingest path's skip notice and the v14 evidence-schema
        # precedent of never dropping metadata silently (#173 PR-review F14).
        print(
            "[zmem] export-jsonl: memory_expiry records skipped — side table "
            "unavailable; state rows export without expiry metadata",
            file=sys.stderr,
        )

    # v17 (#178): occurrence records do not travel through export-jsonl (the
    # issue scopes sync to occurrence CLEANUP only). Never drop metadata
    # silently: when any packed row carries occurrence data, say so once on
    # stderr (the #173 F14 precedent directly above).
    try:
        # v18 (#178 review CL2-21): scope the count to the rows this export
        # actually emits (the same namespace/live predicates as the pack
        # query) and render the number — the unscoped store-wide count
        # asserted loss on exports that lost nothing, training operators to
        # ignore the real notice.
        occ_sql = ("SELECT COUNT(*) FROM memory_occurrence mo "
                   "JOIN memory m ON m.id = mo.memory_id")
        if clauses:
            occ_sql += " WHERE " + " AND ".join(clauses)
        occ_count = conn.execute(occ_sql, params).fetchone()
        # Index, never isinstance(tuple): schema.connect() sets
        # row_factory=sqlite3.Row, and a Row is not a tuple — the previous
        # tuple guard made this notice unreachable (#178 review).
        if occ_count is not None and occ_count[0]:
            print(
                "[zmem] export-jsonl: %d memory_occurrence record(s) "
                "skipped — occurrence data does not travel through "
                "export/ingest yet; event rows export without occurrence "
                "metadata" % occ_count[0],
                file=sys.stderr,
            )
    except sqlite3.OperationalError:
        pass  # memory_occurrence absent (pre-v17 store): nothing to say.

    lines = []

    def _emit(obj: dict, *, compact: bool = False) -> None:
        """Serialize one JSONL record with the unicode line-separator
        escaping memory rows have always had (F11: episode and membership
        records now get the same protection — a U+2028/29/0085 inside a
        namespace would otherwise shatter the line on re-import)."""
        line = json.dumps(
            obj, ensure_ascii=False,
            separators=((',', ':') if compact else None),
        )
        line = (line.replace("\u2028", "\\u2028")
                    .replace("\u2029", "\\u2029")
                    .replace("\u0085", "\\u0085"))
        lines.append(line)

    for r in rows:
        exported_ids.add(r["id"])
        obj = {
            # v13 (issue #65, 10.7): kind discriminator. Legacy readers ignore
            # unknown keys (the v11 links precedent), so an older client can
            # still ingest this file; episode lines (below) are new kinds an
            # older client should filter.
            "kind": "memory",
            "id": r["id"],
            "namespace": r["namespace"],
            "type": r["type"],
            "content": r["content"],
            "tags": r["tags"],
            "source_ref": r["source_ref"],
            "confidence": r["confidence"],
            "signal": r["signal"],
            # v9 (issue #59, 4.6): the append-only lineage + provenance trust
            # columns round-trip with the row so a store rebuilt from its own
            # export preserves update history and taint exactly.
            "valid_from": r["valid_from"],
            "valid_until": r["valid_until"],
            "update_of": r["update_of"],
            "taint": r["taint"],
            "ingestion_ts": r["ingestion_ts"],
            "superseded_at": r["superseded_at"],
            "supersede_reason": r["supersede_reason"],
            "merged_from": r["merged_from"],
            # v11 (issue #61): the contradiction-ledger score round-trips
            # verbatim (it is event history, not derivable state), and so do
            # the row's outgoing link edges.
            "trust_score": r["trust_score"],
            # v12 (issue #64): Voyager usage-feedback counters round-trip
            # verbatim (usage event history, not derivable state).
            "applied_count": r["applied_count"],
            "violated_count": r["violated_count"],
            "state_rev": r["state_rev"],
            "links": link_map.get(r["id"], []),
        }
        _emit(obj)
        # v15 (issue #173): the memory_expiry record travels IMMEDIATELY after
        # its parent memory record, inside the same ingestion_ts/id parent
        # order. Key order is the contract's exact wire shape. A tombstoned
        # state row has no side record (every cleanup site deletes it), so a
        # --include-superseded export cannot emit an orphan.
        x = expiry_map.get(r["id"])
        if x is not None:
            _emit({
                "kind": "memory_expiry",
                "memory_id": x["memory_id"],
                "inject_until": x["inject_until"],
                "expiry_class": x["expiry_class"],
            })
        # v21 (issue #738): a record of its own and not a field of the row. An
        # importer before v21 ignores an unknown field without a word, but it
        # reports an unknown record (the strict import refuses the file).
        if r["path_pattern"]:
            _emit({"kind": "memory_path_pattern", "memory_id": r["id"],
                   "path_pattern": r["path_pattern"]})

    # v13 (issue #65, 10.7): episodes round-trip in the same stream. Only
    # memberships whose episode AND member memory are BOTH in the exported set
    # are emitted, so the file is self-consistent (a live-only export carries
    # live memberships; --include-superseded carries all of them) and a
    # consumer never needs dangling-reference tolerance.
    try:
        ep_where = "WHERE namespace=?" if namespace else ""
        ep_params: list = [namespace] if namespace else []
        episodes = conn.execute(
            f"SELECT * FROM episode {ep_where} ORDER BY started_at, id",
            ep_params,
        ).fetchall()
        exported_eps: set[str] = set()
        for e in episodes:
            exported_eps.add(e["id"])
            # F12: only keep summary_memory_id when the summary row itself is
            # in the export — a superseded summary would land as a dangling
            # reference on the importing store.
            summary_ref = e["summary_memory_id"] or ""
            if summary_ref and summary_ref not in exported_ids:
                summary_ref = ""
            _emit({
                "kind": "episode",
                "id": e["id"],
                "namespace": e["namespace"],
                "started_at": e["started_at"],
                "ended_at": e["ended_at"] or "",
                "summary_memory_id": summary_ref,
                "token_count": e["token_count"],
            })
        if exported_eps:
            for m in conn.execute(
                "SELECT episode_id, memory_id, added_at FROM episode_memory "
                "ORDER BY episode_id, added_at, memory_id"
            ).fetchall():
                if m["episode_id"] in exported_eps and m["memory_id"] in exported_ids:
                    _emit({
                        "kind": "episode_memory",
                        "episode_id": m["episode_id"],
                        "memory_id": m["memory_id"],
                        "added_at": m["added_at"],
                    })
    except sqlite3.OperationalError:
        pass  # episode tables absent (pre-v13 store never migrated) — export without them

    # v14 evidence transport.  The unscoped form is lossless.  A namespace
    # scope has no evidence namespace column, so use the closure of parents
    # already selected above and emit only associations whose two endpoints
    # are in that closure; unassociated rows have no namespace attribution and
    # are intentionally omitted from scoped exports.
    try:
        if not evidence_available:
            raise _PreV14Evidence("pre-v14 store")
        if namespace:
            ep_associations = conn.execute(
                "SELECT episode_id, evidence_id FROM episode_evidence "
                "ORDER BY episode_id, evidence_id"
            ).fetchall()
            mem_associations = conn.execute(
                "SELECT memory_id, evidence_id FROM memory_evidence "
                "ORDER BY memory_id, evidence_id"
            ).fetchall()
            evidence_ids = {
                a[1] for a in ep_associations if a[0] in exported_eps
            }
            evidence_ids.update(
                a[1] for a in mem_associations if a[0] in exported_ids
            )
            evidence = [
                row for row in conn.execute(
                    "SELECT id, session_id, lane, moment, kind, ts, hash, excerpt, "
                    "ref_path, ref_offset FROM evidence ORDER BY ts, id"
                ).fetchall()
                if row["id"] in evidence_ids
            ]
        else:
            evidence = conn.execute(
                "SELECT id, session_id, lane, moment, kind, ts, hash, excerpt, "
                "ref_path, ref_offset FROM evidence ORDER BY ts, id"
            ).fetchall()
            evidence_ids = {row[0] for row in evidence}
        for e in evidence:
            _emit({
                "table": "evidence",
                "id": e["id"],
                "session_id": e["session_id"],
                "lane": e["lane"],
                "moment": e["moment"],
                "kind": e["kind"],
                "ts": e["ts"],
                "hash": e["hash"],
                "excerpt": e["excerpt"],
                "ref_path": e["ref_path"],
                "ref_offset": e["ref_offset"],
            }, compact=True)
        if not namespace:
            ep_associations = conn.execute(
                "SELECT episode_id, evidence_id FROM episode_evidence "
                "ORDER BY episode_id, evidence_id"
            ).fetchall()
            mem_associations = conn.execute(
                "SELECT memory_id, evidence_id FROM memory_evidence "
                "ORDER BY memory_id, evidence_id"
            ).fetchall()
        for a in ep_associations:
            if a[1] in evidence_ids and a[0] in exported_eps:
                _emit({
                    "table": "episode_evidence",
                    "episode_id": a[0],
                    "evidence_id": a[1],
                }, compact=True)
        for a in mem_associations:
            if a[1] in evidence_ids and a[0] in exported_ids:
                _emit({
                    "table": "memory_evidence",
                    "memory_id": a[0],
                    "evidence_id": a[1],
                }, compact=True)
    except _PreV14Evidence:
        pass  # all v14 tables absent (pre-v14 store) — export legacy rows only

    text = "".join(line + "\n" for line in lines)

    if out:
        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        print(f"[zmem] export-jsonl: wrote {len(rows)} row(s) to {out_path}")
    else:
        sys.stdout.write(text)
    return 0


def cmd_export_jsonl(
    conn: sqlite3.Connection,
    *,
    out: str | None = None,
    namespace: str | None = None,
    include_superseded: bool = False,
) -> int:
    """Export one consistent snapshot, rolling back an owned read tx on error."""
    read_snapshot = not conn.in_transaction
    try:
        if read_snapshot:
            conn.execute("BEGIN")
        result = _cmd_export_jsonl_body(
            conn, out=out, namespace=namespace,
            include_superseded=include_superseded,
        )
        if read_snapshot:
            conn.commit()
        return result
    finally:
        if read_snapshot and conn.in_transaction:
            conn.rollback()

INGEST_MAX_CONTENT_CHARS = MAX_CONTENT_CHARS

# Shape guard for an incoming id: UUID-length hex-and-dashes. This is a
# charset/length guard, not a UUID parser -- the point is that an id from a
# remote file can never be an arbitrary string that some later consumer
# interpolates somewhere it shouldn't. The pattern is anchored with \Z (not
# $) so a trailing newline can never ride through a .match() call site --
# Python's `$` matches before a final newline (issue #353: a 36-hex+LF id
# passed every gate); \Z makes every .match() user fullmatch-equivalent.

_INGEST_ID_RE = re.compile(r"^[0-9a-fA-F-]{36}\Z")

# Reject a forged-future ingestion_ts beyond this much clock skew. Recency is
# a ranking input (compute_score), so an unbounded future timestamp is a
# permanent top-of-recall boost for whoever wrote the sync file.

INGEST_MAX_FUTURE_SKEW_SECONDS = 86400

# Hard ceiling on one PHYSICAL line read from a JSONL sync file, in characters
# (str.readline()'s size argument counts characters in text mode, not bytes --
# this is not a byte cap). A hostile single-line file with no newlines at all
# would otherwise buffer the whole file into one Python string before
# _validate_sync_row ever runs, since the old `for line in f` iteration reads
# a full physical line regardless of its length. A legitimate row's content
# is already capped at INGEST_MAX_CONTENT_CHARS (65536) by validation, so 1
# MiB of physical line -- content plus JSON escaping plus every other field --
# is generous headroom for any real row and still bounds worst-case memory
# use per line.

MAX_LINE_CHARS = 1_048_576

# Strict evidence transfers are staged once in a private bounded spool.  The
# cap prevents a remote path from turning validation into an unbounded memory
# or disk sink while still allowing large real exports.
STRICT_MAX_BYTES = 64 * 1024 * 1024
STRICT_MAX_ROWS = 100_000
# Legacy imports remain best-effort/streamed row-by-row, but the private staging
# spool itself must not grow without bound. Keep this above the strict transport
# cap so strict table-bearing inputs retain their existing 64 MiB refusal.
LEGACY_MAX_BYTES = 256 * 1024 * 1024


def _validate_episode_row(obj: dict, lineno: int) -> None:
    """Validate a ``kind: "episode"`` JSONL record (issue #65, 10.7).

    Same shape guards as memory rows: UUID-shaped ids, non-empty namespace,
    ISO-8601 timestamps (started_at required; ended_at may be empty for an
    open episode), and non-negative integer token_count. Raises ValueError
    with a message safe to print (never echoes raw field content).
    """
    def _need(field: str) -> object:
        v = obj.get(field)
        if v is None or (isinstance(v, str) and not v.strip()):
            raise ValueError(f"episode record missing required field {field!r}")
        return v

    if not _INGEST_ID_RE.match(str(_need("id"))):
        raise ValueError("episode id is not UUID-shaped")
    ns = str(_need("namespace"))
    if len(ns) > 512:
        raise ValueError("episode namespace over 512 chars")
    # Issue #443 AC2 (Phase 4.2 class sweep): the memory-row validator
    # refuses C0/DEL namespaces (the #352 fence-forgery class); episode
    # records ride the same peer-ingest lane and must not be the bypass.
    from schema_meta import has_namespace_control
    if has_namespace_control(ns):
        raise ValueError(
            "episode namespace contains a control character; "
            "the writer path refuses the same class")
    # F10: validate by PARSING (time.strptime, like _validate_sync_row) —
    # an epoch<=0 sentinel rejects legitimate epoch-adjacent timestamps.
    import time as _time
    started = str(_need("started_at"))
    try:
        _time.strptime(started, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ValueError("episode started_at is not ISO-8601")
    ended = obj.get("ended_at", "") or ""
    if ended:
        try:
            _time.strptime(str(ended), "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            raise ValueError("episode ended_at is not ISO-8601")
    summary = obj.get("summary_memory_id", "") or ""
    if summary and not _INGEST_ID_RE.match(str(summary)):
        raise ValueError("episode summary_memory_id is not UUID-shaped")
    tc = obj.get("token_count", 0)
    if (not isinstance(tc, int) or isinstance(tc, bool)
            or tc < 0 or tc > 2**63 - 1):
        # F14: values past sqlite's signed 64-bit max would raise
        # OverflowError at INSERT — outside the malformed-line accounting.
        raise ValueError("episode token_count must be a non-negative "
                         "64-bit integer")
    # Strict exports may omit these optional episode fields. Normalize them at
    # validation time because the apply phase intentionally uses direct access
    # and must not turn a valid open episode into a KeyError.
    obj["ended_at"] = str(ended)
    obj["summary_memory_id"] = str(summary)
    obj["token_count"] = tc


def _validate_membership_row(obj: dict, lineno: int) -> None:
    """Validate a ``kind: "episode_memory"`` JSONL record (issue #65, 10.7)."""
    for field in ("episode_id", "memory_id"):
        v = obj.get(field)
        if not isinstance(v, str) or not _INGEST_ID_RE.match(v):
            raise ValueError(f"episode_memory {field} is missing or not UUID-shaped")
    added_at = obj.get("added_at", "") or ""
    if added_at:
        import time as _time
        try:
            _time.strptime(str(added_at), "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            raise ValueError("episode_memory added_at is not ISO-8601")


def _strict_object_pairs(pairs: list[tuple[str, object]]) -> dict:
    """Reject duplicate JSON object keys at every nesting level."""
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _strict_uuid(value: object, field: str) -> str:
    if not isinstance(value, str) or not _INGEST_ID_RE.fullmatch(value):
        raise ValueError(f"{field} is not UUID-shaped")
    return value


def _strict_required_text(value: object, field: str, *, max_chars: int = 4096) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    if len(value) > max_chars:
        raise ValueError(f"{field} exceeds {max_chars} characters")
    return value


def _strict_evidence_row(obj: dict, lineno: int) -> dict:
    required = {
        "table", "id", "session_id", "lane", "moment", "kind", "ts",
        "hash", "excerpt", "ref_path", "ref_offset",
    }
    if set(obj) != required:
        missing = sorted(required - set(obj))
        extra = sorted(set(obj) - required)
        raise ValueError(
            f"evidence line {lineno} has invalid fields"
            + (f"; missing {','.join(missing)}" if missing else "")
            + (f"; unknown {','.join(extra)}" if extra else "")
        )
    _strict_uuid(obj["id"], "evidence id")
    _strict_required_text(obj["session_id"], "evidence session_id", max_chars=512)
    lane = obj["lane"]
    if lane is not None and lane not in EVIDENCE_LANES:
        raise ValueError("evidence lane is not allowed")
    if obj["moment"] not in EVIDENCE_MOMENTS:
        raise ValueError("evidence moment is not allowed")
    if obj["kind"] not in EVIDENCE_KINDS:
        raise ValueError("evidence kind is not allowed")
    ts = obj["ts"]
    if not isinstance(ts, str):
        raise ValueError("evidence ts must be a string")
    try:
        _validate_ts(ts, "evidence ts")
    except ValueError:
        raise ValueError("evidence ts is not second-precision UTC")
    excerpt = obj["excerpt"]
    if not isinstance(excerpt, str) or not excerpt:
        raise ValueError("evidence excerpt must be non-empty text")
    # Apply the same pre-redaction bound as the writer. Strict transport must
    # never hand an arbitrarily large remote excerpt to the redactor.
    excerpt = excerpt[:EVIDENCE_INPUT_MAX_EXCERPT_CHARS]
    if obj["ref_offset"] is not None and (
        isinstance(obj["ref_offset"], bool)
        or not isinstance(obj["ref_offset"], int)
        or obj["ref_offset"] < 0
        or obj["ref_offset"] > _SQLITE_INT_MAX
    ):
        raise ValueError(
            "evidence ref_offset must be a non-negative signed 64-bit integer or null"
        )
    _strict_required_text(obj["ref_path"], "evidence ref_path")
    digest = obj["hash"]
    if not isinstance(digest, str):
        raise ValueError("evidence hash must be a string")
    # Transport check, verbatim first — DELEGATION ROWS ONLY (issue #164).
    # A flagged delegation excerpt intentionally carries 64-hex digests that
    # re-redaction would rewrite, breaking the stored hash; a row whose
    # excerpt validates as exactly the shape the flagged writer accepts
    # (four keys, whitespace-free ids, lowercase 64-hex digests) proves it
    # could have come from that writer, so its verbatim hash is accepted.
    # Every other kind keeps the redact-then-verify transport normalization:
    # a remote-authored self-hashed row must not bypass import redaction
    # (sync files are remote-authored data).
    if (digest == hashlib.sha256(
            f"{obj['kind']}|{ts}|{excerpt}".encode("utf-8")).hexdigest()
            and len(excerpt) <= EVIDENCE_MAX_EXCERPT_CHARS
            and obj["kind"] == "delegation"
            and _is_validated_delegation_excerpt(excerpt)):
        obj = dict(obj)
        obj["excerpt"] = excerpt
        return obj
    redacted, _ = redact_text(excerpt)
    final_excerpt = redacted[:EVIDENCE_MAX_EXCERPT_CHARS]
    expected = hashlib.sha256(
        f"{obj['kind']}|{ts}|{final_excerpt}".encode("utf-8")
    ).hexdigest()
    if digest != expected:
        raise ValueError("evidence hash does not match the final excerpt")
    # Apply the same redaction/cap at the import boundary.  A valid exported
    # row is unchanged; a secret-bearing row cannot bypass the writer policy.
    obj = dict(obj)
    obj["excerpt"] = final_excerpt
    obj["hash"] = expected
    return obj


def _is_validated_delegation_excerpt(excerpt: str) -> bool:
    """True when ``excerpt`` is exactly the shape the flagged delegation
    writer (issue #164) accepts: a four-key JSON object whose session ids
    are whitespace-free strings and whose digests are lowercase 64-hex.
    Mirrors ``cli.cmd_evidence_write_flagged``'s validation (non-empty,
    whitespace-free ids; lowercase 64-hex digests) so the strict
    importer's verbatim path admits only rows that writer could produce."""
    try:
        # Strict pairs hook: the verbatim branch stores the RAW excerpt
        # string, so a duplicate-key excerpt would smuggle text in earlier
        # values past a last-wins parse.  The writer's own stdin parser
        # rejects duplicates; the importer must too.
        payload = json.loads(excerpt, object_pairs_hook=_strict_object_pairs)
    except ValueError:
        return False
    if not isinstance(payload, dict) or set(payload) != {
        "child_session_id", "parent_session_id",
        "result_sha256", "task_sha256",
    }:
        return False
    for key in ("child_session_id", "parent_session_id"):
        value = payload[key]
        if not isinstance(value, str) or not value.strip()\
                or re.search(r"\s", value):
            return False
    for key in ("result_sha256", "task_sha256"):
        value = payload[key]
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            return False
    return True


def _strict_association_row(obj: dict, lineno: int, table: str) -> dict:
    expected = {
        "table", "episode_id", "evidence_id",
    } if table == "episode_evidence" else {
        "table", "memory_id", "evidence_id",
    }
    if set(obj) != expected:
        raise ValueError(f"{table} line {lineno} has invalid fields")
    for field in expected - {"table"}:
        _strict_uuid(obj[field], f"{table} {field}")
    return obj


def _strict_table_for_object(obj: dict, lineno: int) -> dict:
    table = obj.get("table")
    if table == "evidence":
        return _strict_evidence_row(obj, lineno)
    if table in ("episode_evidence", "memory_evidence"):
        return _strict_association_row(obj, lineno, table)
    raise ValueError(f"unknown table discriminator {table!r}")



PEER_CONFIDENCE_CEILING = 0.6
_PEER_TAG_PREFIXES = ("host:", "agent:")
_PEER_SOURCE_STAMP = "peer"


class IngestTrustPolicy:
    """Issue #282 (Workstream T PR 3): the caller's authorization boundary
    for an ingest that is NOT the store's own export.

    ``untrusted_peer`` mode clamps every trust-bearing field a row could
    self-declare (taint, signal grounding, confidence, trust_score, usage
    counters, path pattern), stamps caller-derived attribution and provenance,
    and carries the namespace allow-list every record kind is gated against. Authoritative
    mode (the default, None) is byte-identical to the pre-T behavior: every
    check is behind ``if policy is not None``.
    """

    __slots__ = ("allowed_namespaces", "attribute_host")

    def __init__(self, *, allowed_namespaces=(), attribute_host=None):
        self.allowed_namespaces = frozenset(
            ns.strip() for ns in allowed_namespaces if ns and ns.strip())
        self.attribute_host = (attribute_host or "").strip() or None

    def namespace_allowed(self, namespace):
        ns = (namespace or "").strip()
        return ns in self.allowed_namespaces


def apply_trust_policy(row: dict, policy, *, caller_source_ref=None,
                       resolvable_ids=None) -> bool:
    """Clamp one VALIDATED memory row under peer policy (issue #282).

    Mutates the row dict in place and returns True when any resolved
    trust-bearing value actually changed (the trust_clamped semantics:
    "the policy altered this row", not "the peer lied" — absent trust_score
    resolves 1.0 and therefore fires on most peer rows BY DESIGN).
    Runs BEFORE any store application (dedup included) so a forged signal
    or confidence can never launder onto an existing row via merge.
    """
    changed = False
    # A peer cannot claim authority over the local revision sequence.
    if row.get("state_rev", 0) != 0:
        row["state_rev"] = 0
        changed = True
    # taint: peers may never ship trusted_internal.
    if row.get("taint") == "trusted_internal":
        row["taint"] = "untrusted_tool"
        changed = True
    # signal: the claim survives only as data (claimed_signal:<v> tag); the
    # stored grounding becomes none so ranking/merge cannot honor it.
    claimed_signal = row.get("signal") or "none"
    if claimed_signal != "none":
        tags = [t for t in (row.get("tags") or "").split(",") if t.strip()]
        if f"claimed_signal:{claimed_signal}" not in tags:
            tags.append(f"claimed_signal:{claimed_signal}")
        row["tags"] = ",".join(tags)
        row["signal"] = "none"
        changed = True
    # confidence: ceiling clamp on the RESOLVED value.
    conf = row.get("confidence")
    if conf is not None and conf > PEER_CONFIDENCE_CEILING:
        row["confidence"] = PEER_CONFIDENCE_CEILING
        changed = True
    # trust_score: feeds recall ranking, inject gating and beliefs floors.
    ts = row.get("trust_score")
    if ts is not None and ts > PEER_CONFIDENCE_CEILING:
        row["trust_score"] = PEER_CONFIDENCE_CEILING
        changed = True
    # path pattern: a match skips the relevance floor, so a peer could push
    # its rows in front of the agent (#738).
    if row.pop("path_pattern", ""):
        changed = True
    # usage counters: they feed promote security decisions; a peer has no
    # local execution evidence to claim.
    if row.get("applied_count") or row.get("violated_count"):
        row["applied_count"] = 0
        row["violated_count"] = 0
        changed = True
    # attribution tags: caller-derived, never row-derived. With
    # --attribute-host the caller's value is stamped; without it the row's
    # host:/agent: claims are still stripped (an unattributed peer row is
    # honest; a self-attributed one is not). Issue #381: tokenhood is decided
    # by the CONSUMER's tokenizer (storelib.entity.split_tag_tokens — comma,
    # semicolon and whitespace separators) with case-insensitive prefixes,
    # because that is the grammar entity extraction reads the stored tags
    # back under; a private comma-only case-sensitive split here let
    # `Host:evil` / `x;host:evil` survive and mint host entities. The stored
    # string is rewritten (normalized to comma joins) only when a token was
    # actually stripped or the stamp was added, preserving trust_clamped's
    # "the policy altered this row" semantics.
    toks = split_tag_tokens(row.get("tags") or "")
    kept = [t for t in toks
            if not t.lower().startswith(_PEER_TAG_PREFIXES)]
    stamped = False
    if policy.attribute_host:
        stamp = f"host:{policy.attribute_host}"
        if not any(t.lower() == stamp.lower() for t in kept):
            kept.append(stamp)
            stamped = True
    if len(kept) != len(toks) or stamped:
        row["tags"] = ",".join(kept)
        changed = True
    # F22 (final-critic round 1): in-row lineage pointers are claims, not
    # authority — clear them when the referenced row's namespace cannot be
    # RESOLVED (store or staged file) inside the allow-list. The caller
    # passes resolvable_ids: ids verified to sit inside the allow-list.
    if row.get("update_of") and row["update_of"] not in (resolvable_ids or ()):
        row["update_of"] = ""
        changed = True
    if row.get("merged_from") and row["merged_from"] not in (resolvable_ids or ()):
        row["merged_from"] = ""
        changed = True
    # provenance: without --source-ref the row's self-described origin is a
    # claim; stamp the peer origin (the ORIGINAL ref was already run through
    # warn_reserved_source_ref and the capture-policy evaluation upstream).
    # A caller-supplied --source-ref is trusted input and WINS (review F4).
    # Issue #282 review blocker: the old "skip when the row already says
    # peer:" carve-out let the ROW choose the attribution. Stamping is
    # idempotent, so nothing is preserved by skipping; the caller-supplied
    # --source-ref still wins by existing semantics.
    if caller_source_ref is None:
        _stamped = (
            f"{_PEER_SOURCE_STAMP}:{policy.attribute_host or 'unknown'}")
        if row.get("source_ref") != _stamped:
            row["source_ref"] = _stamped
            changed = True
    return changed


def _peer_link_outcome_admitted(outcome: str) -> bool:
    """Issue #282 F14 / #378: the SINGLE rule deciding which ingest outcomes
    a PEER row's ``_links`` carriage may be collected from. Peer mode collects
    edges only from rows that LANDED as this import's own rows:
    skipped/deduped/purged_denied ids either never exist locally or were not
    authored here (an id-collision row must not graft the victim's edges),
    and capture-refusal outcomes (capture_refused/quarantined/
    quarantine_failed/tombstone_refused) mean the row did not land at all.
    LANDED SET, not an exclusion list — the exclusion form admitted
    quarantined/capture_refused edges (reachable via _ingest_row's
    post-redaction size-cap re-evaluation). Authoritative mode keeps the
    historical collect-on-every-outcome-except-purged contract (this helper
    is peer-only; both lanes' collection sites route through it so the rule
    cannot drift apart again).
    """
    return outcome in ("added", "tombstoned")


def _validate_sync_row(obj: dict, lineno: int | None = None) -> dict:
    """Validate + normalize ONE remote-authored JSONL sync row.

    Returns a dict whose every field is already the right Python type for a
    direct bind into the memory table; raises ValueError (-> the caller counts
    the line malformed and continues) for anything that isn't recoverable.

    This exists because ingest-jsonl writes straight into the table, bypassing
    add_memory() and every guard argparse applies to a local `add`: without it
    a sync file can set any column to any JSON type. The concrete damage that
    motivated it: a STRING confidence is stored by SQLite as TEXT, and TEXT
    sorts above every numeric in SQLite's type ordering -- so it passes the
    `confidence >= ?` floor, hijacks export-pack's `ORDER BY confidence DESC`,
    and then crashes recall's compute_score with a ValueError on float().

    `lineno` is the 1-based physical line this row came from in the sync
    file, used ONLY to attribute the unknown-signal warning below to a line
    a human can go find; it is optional (None) for direct/programmatic
    callers that have no line to report.

    Recoverable (normalized, not rejected):
      - unknown/absent/non-str signal -> "none" (a stderr line is emitted
        whenever the key is present but unusable -- a made-up string, or a
        non-str value like a number; an absent/None signal is the normal,
        unremarkable case and stays silent)
      - non-numeric, non-finite, or out-of-range confidence -> the
        signal-derived default, clamped to [0.0, 1.0]
      - a far-future ingestion_ts -> clamped to now
      - tags over the size cap -> whole tags left out, with a stderr line
      - absent/None optional string fields -> ""
    Rejected as malformed:
      - id absent or not UUID-shaped; namespace/content absent, non-str, or
        empty; type not in ALLOWED_TYPES; content over the size cap; any
        optional field present with a non-str, non-null type.
    """
    def _req_str(key: str) -> str:
        v = obj.get(key)
        if not isinstance(v, str):
            raise ValueError(f"field '{key}' must be a string, got {type(v).__name__}")
        if not v.strip():
            raise ValueError(f"field '{key}' is empty")
        return v

    def _opt_str(key: str) -> str:
        v = obj.get(key)
        if v is None:
            return ""
        if not isinstance(v, str):
            raise ValueError(f"field '{key}' must be a string or null, "
                             f"got {type(v).__name__}")
        return v

    mid = obj.get("id")
    if not isinstance(mid, str) or not _INGEST_ID_RE.match(mid):
        raise ValueError("field 'id' must be a 36-char UUID-shaped string")

    namespace = _req_str("namespace")
    # Apply the same global-near-miss rejection as add_memory() so a remote
    # peer (or a hand-authored sync file) cannot strand rows under `global` /
    # `userglobal` / etc. on this store — those rows would be unreachable from
    # every automatic hook (issue #18 "Related observation"). Reject as
    # malformed (caller counts the line and continues) rather than crashing;
    # canonicalize `user:global` to itself (no-op). (Final-critic F2.)
    ns_trimmed = namespace.strip()
    if ns_trimmed != GLOBAL_NAMESPACE:
        ns_key = _global_near_miss_key(ns_trimmed)
        if ns_key in _GLOBAL_NEAR_MISS_STEMS:
            raise ValueError(
                f"field 'namespace' value {ns_trimmed!r} looks like a "
                f"misspelling of the global namespace; use {GLOBAL_NAMESPACE!r}"
            )
    # Review round (maintainer F-12, PR #440): the add path rejects C0/DEL
    # control characters in namespaces (write._validate_namespace via
    # schema_meta.has_namespace_control) because they cannot pass through
    # subprocess argv — and a newline renders as a column-0 line in the
    # untrusted fence, where the delivery ledger's bullet grammar can credit
    # it as a delivery (the #352 forgery class). Sync previously accepted
    # what the writer refuses; imported legacy rows with odd-but-printable
    # namespaces keep flowing — only the control-char class is refused.
    from schema_meta import has_namespace_control
    if has_namespace_control(ns_trimmed):
        raise ValueError(
            f"field 'namespace' value {ns_trimmed!r} contains a control "
            "character; the writer path refuses the same class"
        )
    namespace = ns_trimmed
    content = _req_str("content")
    if len(content) > INGEST_MAX_CONTENT_CHARS:
        raise ValueError(f"field 'content' is {len(content)} chars, over the "
                         f"{INGEST_MAX_CONTENT_CHARS} limit")

    type_ = obj.get("type")
    if not isinstance(type_, str) or type_ not in ALLOWED_TYPES:
        raise ValueError(f"field 'type' must be one of {', '.join(ALLOWED_TYPES)}")
    # Issue #179 ([R15] mechanism): entity_card is a card-refresh-only
    # reserved type. ALLOWED_TYPES carries it (the #172 reversal), so the
    # membership check above alone would now accept it — refuse it
    # explicitly here: ingest bypasses add_memory and must never mint cards
    # (the born-only-through-refresh invariant). The row is malformed,
    # line-numbered, and never commits — same handling as any other bad
    # field.
    if type_ == "entity_card":
        raise ValueError(
            "field 'type' value 'entity_card' is reserved: card rows are "
            "born only through the entity-card refresh path "
            "(entity-card build|refresh / organize cadence), never ingest")

    # Signal is normalized, not rejected: an unknown signal costs the row its
    # confidence default, which is a fine outcome; losing the row is not. A
    # present-but-unrecognized value still gets a stderr line -- silent
    # coercion would otherwise hide a remote writer sending a signal this
    # version of zmem doesn't know about. Absent (None) signal is the normal,
    # unremarkable case and stays silent.
    raw_signal = obj.get("signal")
    if isinstance(raw_signal, str) and raw_signal in ALLOWED_SIGNALS:
        signal = raw_signal
    else:
        signal = "none"
        if raw_signal is not None:
            loc = f"line {lineno}: " if lineno is not None else ""
            print(f"[zmem] ingest-jsonl: {loc}unknown signal '{raw_signal}' "
                  f"treated as 'none'", file=sys.stderr)

    fallback_conf = SIGNAL_CONFIDENCE.get(signal, SIGNAL_CONFIDENCE["none"])
    raw_conf = obj.get("confidence")
    if raw_conf is None:
        confidence = fallback_conf
    else:
        try:
            confidence = float(raw_conf)
        except (TypeError, ValueError):
            confidence = fallback_conf
        # float() happily accepts "nan"/"inf": both would defeat the clamp
        # below (min/max propagate NaN) and poison the same ORDER BY.
        if not math.isfinite(confidence):
            confidence = fallback_conf
    confidence = max(0.0, min(1.0, confidence))

    tags = _opt_str("tags")
    if tags is not None:
        # ST-1/MX-3/F-06: remote tags are parse input for the subject identity
        # system, so bound them like content. An older store can hold more than
        # the limit; keep its row and leave out whole tags (issue #722).
        tags, left_out = fit_tags(tags)
        report_left_out_tags(left_out, mid)
    source_ref = _opt_str("source_ref")
    supersede_reason = _opt_str("supersede_reason")
    valid_from = _opt_str("valid_from")
    valid_until = _opt_str("valid_until")
    update_of = _opt_str("update_of")
    ingestion_ts = _opt_str("ingestion_ts")
    superseded_at = _opt_str("superseded_at") or None
    merged_from = _opt_str("merged_from") or None

    # v9 (issue #59, 4.6): strict ISO-8601 UTC validation for the temporal
    # columns. Empty valid_until is legitimate ("never expires"); any
    # NON-EMPTY valid_from/valid_until must parse the store's exact writer
    # format (%Y-%m-%dT%H:%M:%SZ) or the row is counted malformed and NOT
    # stored ("Bad timestamp counted, not stored"). This closes the hole
    # where an unparsable timestamp was stored verbatim and silently defeated
    # the lexicographic as-of predicate.
    def _assert_valid_iso(value: str, field: str) -> None:
        # PR-review PRR-E (issue #59 review round): validate by PARSING, not by
        # comparing the epoch against 0 — _parse_iso_to_epoch returns 0.0 both
        # for unparsable input AND for a genuine 1970-01-01T00:00:00Z, so the
        # old epoch==0 sentinel wrongly refused the real epoch-zero timestamp.
        if value:
            try:
                time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
            except (ValueError, TypeError):
                raise ValueError(
                    f"field '{field}' is not a valid ISO-8601 UTC timestamp "
                    f"(expected YYYY-MM-DDTHH:MM:SSZ), got {value!r}"
                )

    _assert_valid_iso(valid_from, "valid_from")
    _assert_valid_iso(valid_until, "valid_until")
    # Issue #443 review round (PRR-009): superseded_at rides the same
    # lexicographic as-of contract — it is INHERITED into valid_until below
    # (tombstone-coherence) and echoed verbatim on explicit superseded
    # surfaces, so a non-ISO value here would silently defeat the as-of
    # predicate exactly like an unparsable valid_until. Same grammar, same
    # malformed-counted-not-stored consequence.
    _assert_valid_iso(superseded_at, "superseded_at")

    # lineage invariant (issue #59, 4.4/4.6): valid_until is the exclusive end
    # of validity and is only EVER written at tombstone time, so a non-empty
    # valid_until implies a tombstone and vice versa. Enforce both directions
    # here so a remote file cannot resurrect a row or silently leave a
    # tombstone with an open-ended validity interval:
    #   - a TOMBSTONE (superseded_at set) with empty valid_until: inherit
    #     superseded_at (point-in-time as-of drops the superseded filter, so
    #     an empty valid_until would make the dead row valid at every T);
    #   - a LIVE row (no superseded_at) with non-empty valid_until: malformed
    #     (this writer only sets valid_until on tombstones; a live row carrying
    #     one is internally contradictory and would surface by default forever
    #     while being excluded at as-of=now).
    if superseded_at:
        if not valid_until:
            valid_until = superseded_at
        elif valid_until > superseded_at:
            # PR-review PRR-F (issue #59 review round): an authored
            # valid_until EARLIER than superseded_at is a legitimate,
            # preserved-as-authored interval ("factual validity ended before
            # the formal supersession" — pinned by
            # test_tombstone_authored_valid_until_is_preserved). But a
            # valid_until AFTER the death instant is incoherent with the
            # tombstone (this writer never produces it): refuse, store
            # nothing, count the row malformed.
            raise ValueError(
                f"tombstone coherence: 'valid_until' ({valid_until!r}) is "
                f"later than 'superseded_at' ({superseded_at!r}); a row "
                "cannot outlive its own tombstone (issue #59, 4.4)"
            )
    elif valid_until:
        raise ValueError(
            f"field 'valid_until' is set ({valid_until!r}) but the row is not "
            "superseded; this store only writes valid_until at tombstone time "
            "(issue #59, 4.4)"
        )

    # update_of references another row's id — enforce the same UUID-shape guard
    # as `id` so a remote file cannot plant an arbitrary string into the
    # append-only lineage chain (the comma-joined provenance columns already
    # rely on UUID-only ids — consolidate.py invariant).
    if update_of and not _INGEST_ID_RE.match(update_of):
        raise ValueError(
            f"field 'update_of' must be a 36-char UUID-shaped string, "
            f"got {update_of!r}"
        )

    # taint: absent (legacy v8 export) → the SAME signal-based derivation the
    # v8→v9 migration backfill applies (schema.py) and every write surface
    # shares (_default_taint_for_signal) — a grounded signal (test/compile/
    # lint/reviewer/user) defaults to trusted_internal, anything else to
    # untrusted_tool. PR-review PRR-G: the previous hardcoded
    # trusted_internal trust-escalated signal=none legacy rows relative to an
    # in-place migration and had no recompute path. Present with an unknown
    # value → malformed/refused ("Unknown taint value …", issue #59 4.7 —
    # there is deliberately no fourth rank to coerce to).
    raw_taint = obj.get("taint")
    if raw_taint is None:
        taint = _default_taint_for_signal(signal)
    elif not isinstance(raw_taint, str) or raw_taint not in ALLOWED_TAINTS:
        raise ValueError(
            f"field 'taint' must be one of {', '.join(ALLOWED_TAINTS)}, "
            f"got {raw_taint!r}"
        )
    else:
        taint = raw_taint

    # v11 (issue #61, sync): trust_score — optional float, clamped to
    # [0,1], absent/None defaults 1.0 (a pre-v11 export).
    # PRR-013 (swarm PR review): the previous silent 1.0 fallback let an
    # UNTRUSTED-taint row carrying garbage trust restore at FULL trust (the
    # max) — inconsistent with taint's strictness one screen up. Absent/None
    # still means 1.0 (a pre-v11 export — the normal legacy case); numeric
    # STRINGS coerce exactly like confidence's recoverable shape (the PR head
    # accepted "0.5" — no intra-PR regressions); any other non-numeric or
    # non-finite value makes the row malformed (fail-closed, counted, not
    # stored).
    raw_trust = obj.get("trust_score")
    if raw_trust is None:
        trust_score = 1.0
    else:
        if isinstance(raw_trust, bool) or not isinstance(
            raw_trust, (int, float, str)
        ):
            raise ValueError(
                f"field 'trust_score' must be a number, got "
                f"{type(raw_trust).__name__}"
            )
        try:
            trust_score = float(raw_trust)
        except ValueError:
            raise ValueError(
                f"field 'trust_score' must be a number, got {raw_trust!r}"
            )
        if not math.isfinite(trust_score):
            raise ValueError(
                f"field 'trust_score' must be finite, got {raw_trust!r}"
            )
    trust_score = max(0.0, min(1.0, trust_score))

    # v12 (issue #64, sync): Voyager usage-feedback counters — optional
    # non-negative integers, absent/None defaults 0 (a pre-v12 export). The
    # counters are usage EVENT HISTORY, so they round-trip verbatim; the
    # validator deliberately does NOT clamp them (they grow unbounded) and
    # does NOT apply their promote-ladder side effect — ingest never mutates
    # trust_score (the v11 invariant, now covering the counter drop too).
    # Fail-closed on anything that is not a non-bool integer >= 0: a bool, a
    # float with a fractional part, a numeric string (stricter than
    # trust_score, because a coercible string still declares the wrong TYPE
    # for a counter and counters feed a promote security decision), or a
    # negative value makes the row malformed — counted, not stored.
    raw_state_rev = obj.get("state_rev")
    if raw_state_rev is None:
        state_rev = 0
    elif (isinstance(raw_state_rev, bool) or not isinstance(raw_state_rev, int)
          or not 0 <= raw_state_rev <= STATE_REV_MAX):
        # bool, non-int, negative, or larger than a SQLite INTEGER can hold.
        raise ValueError("field 'state_rev' must be a non-negative integer "
                         f"no greater than {STATE_REV_MAX}")
    else:
        state_rev = raw_state_rev

    validated_counters: dict[str, int] = {}
    for counter in ("applied_count", "violated_count"):
        raw_counter = obj.get(counter)
        if raw_counter is None:
            validated_counters[counter] = 0
            continue
        if isinstance(raw_counter, bool) or not isinstance(raw_counter, int):
            raise ValueError(
                f"field '{counter}' must be a non-negative integer, got "
                f"{type(raw_counter).__name__}"
            )
        if raw_counter < 0:
            raise ValueError(
                f"field '{counter}' must be a non-negative integer, got "
                f"{raw_counter!r}"
            )
        validated_counters[counter] = raw_counter

    # v11 (issue #61, sync): outgoing link edges, optional list. Every entry
    # is validated fail-closed (a malformed EDGE makes the ROW malformed —
    # counted, not stored): dst must be UUID-shaped, relation must be a known
    # enum value, score finite in [0,1], created_at a string. The list rides
    # the validated dict under the reserved "_links" key (NOT a memory-table
    # column) and is consumed by cmd_ingest_jsonl's post-row pass.
    raw_links = obj.get("links")
    if raw_links is None:
        validated_links = []
    elif not isinstance(raw_links, list):
        raise ValueError(f"field 'links' must be a list or null, "
                         f"got {type(raw_links).__name__}")
    else:
        from storelib.links import LINK_RELATIONS, _parse_iso_utc
        validated_links = []
        for i, entry in enumerate(raw_links):
            if not isinstance(entry, dict):
                raise ValueError(f"field 'links[{i}]' must be an object, "
                                 f"got {type(entry).__name__}")
            dst = entry.get("dst")
            if not isinstance(dst, str) or not _INGEST_ID_RE.match(dst):
                raise ValueError(f"field 'links[{i}].dst' must be a 36-char "
                                 f"UUID-shaped string, got {dst!r}")
            relation = entry.get("relation")
            if not isinstance(relation, str) or relation not in LINK_RELATIONS:
                raise ValueError(
                    f"field 'links[{i}].relation' must be one of "
                    f"{', '.join(LINK_RELATIONS)}, got {relation!r}"
                )
            raw_score = entry.get("score", 0.0)
            try:
                score = float(raw_score)
            except (TypeError, ValueError):
                raise ValueError(f"field 'links[{i}].score' must be a number, "
                                 f"got {raw_score!r}")
            if not math.isfinite(score):
                raise ValueError(f"field 'links[{i}].score' must be finite, "
                                 f"got {raw_score!r}")
            created_at = entry.get("created_at", "")
            if not isinstance(created_at, str):
                raise ValueError(f"field 'links[{i}].created_at' must be a "
                                 f"string, got {created_at!r}")
            if created_at and _parse_iso_utc(created_at) is None:
                raise ValueError(
                    f"field 'links[{i}].created_at' is not a valid ISO-8601 "
                    f"timestamp, got {created_at!r}"
                )
            validated_links.append({
                "dst": dst, "relation": relation,
                "score": max(0.0, min(1.0, score)),
                "created_at": created_at,
            })

    if not ingestion_ts:
        ingestion_ts = now_iso()
    else:
        # A timestamp we cannot parse keeps today's graceful behavior (stored
        # verbatim; compute_score already treats an unparsable ingestion_ts as
        # unknown-age/neutral). Only a PARSED, implausibly-future one is
        # clamped -- that is the forgeable case.
        ts_epoch = _parse_iso_to_epoch(ingestion_ts)
        if ts_epoch > 0 and ts_epoch > time.time() + INGEST_MAX_FUTURE_SKEW_SECONDS:
            ingestion_ts = now_iso()

    return {
        "id": mid,
        "namespace": namespace,
        "type": type_,
        "content": content,
        "tags": tags,
        "source_ref": source_ref,
        "signal": signal,
        "confidence": confidence,
        "ingestion_ts": ingestion_ts,
        "valid_from": valid_from or ingestion_ts,
        "valid_until": valid_until,
        "update_of": update_of,
        "taint": taint,
        "superseded_at": superseded_at,
        "supersede_reason": supersede_reason,
        "merged_from": merged_from,
        # v11 (issue #61): carried through _ingest_row into the memory table;
        # "_links" is a reserved carriage key consumed by cmd_ingest_jsonl
        # (never a SQL column).
        "trust_score": trust_score,
        # v12 (issue #64): carried through _ingest_row verbatim (usage event
        # history); the promote-ladder side effect is ingest's business NOT.
        "applied_count": validated_counters["applied_count"],
        "violated_count": validated_counters["violated_count"],
        "state_rev": state_rev,
        "_links": validated_links,
    }


def _validate_expiry_record(obj: dict, lineno: int | None = None) -> dict:
    """Validate + normalize ONE remote-authored `memory_expiry` JSONL record
    (issue #173, schema v15).

    Parse-time only: UUID-shaped ``memory_id``, a UTC ISO-8601 ``inject_until``
    (``Z`` with optional fractional seconds, or ``+00:00`` normalized to the
    canonical ``Z`` form), and a known ``expiry_class``. Parent liveness and
    duplicate conflicts need the store and are checked at APPLY time by
    :func:`_apply_expiry_record`, so a reordered file whose parent line comes
    later still lands (the buffered-apply contract, AC5).

    Raises ValueError with the contract's stable strings; the caller counts
    the line malformed (legacy) or rejects the whole import (strict).
    """
    memory_id = obj.get("memory_id")
    if not isinstance(memory_id, str) or not _INGEST_ID_RE.match(memory_id):
        raise ValueError("field 'memory_id' must be a 36-char UUID-shaped string")
    inject_until = obj.get("inject_until")
    if not isinstance(inject_until, str):
        raise ValueError("memory_expiry inject_until must be UTC ISO-8601")
    try:
        inject_until = validate_inject_until(inject_until)
    except ValueError:
        raise ValueError("memory_expiry inject_until must be UTC ISO-8601")
    expiry_class = obj.get("expiry_class")
    if not isinstance(expiry_class, str) or expiry_class not in STATE_EXPIRY_CLASSES:
        raise ValueError(
            "memory_expiry expiry_class must be one of "
            + ", ".join(STATE_EXPIRY_CLASSES)
        )
    return {"kind": "memory_expiry", "memory_id": memory_id,
            "inject_until": inject_until, "expiry_class": expiry_class}


def _validate_path_pattern_record(obj: dict) -> tuple[str, str]:
    """``(memory_id, pattern)`` of a `memory_path_pattern` record (#738).

    Raises ValueError; the text never repeats the pattern. The caller attaches
    the pattern to its memory row, which can come later in the file.
    """
    memory_id = obj.get("memory_id")
    if not isinstance(memory_id, str) or not _INGEST_ID_RE.match(memory_id):
        raise ValueError("field 'memory_id' must be a 36-char UUID-shaped string")
    return memory_id, normalize_pattern(obj.get("path_pattern"))


def _apply_expiry_record(conn: sqlite3.Connection, obj: dict) -> None:
    """Apply ONE validated `memory_expiry` record to the store (issue #173).

    Store-time checks, all raising ValueError with the contract's stable strings:

    - the parent must be a LIVE ``state`` row (``type='state'`` and
      ``superseded_at IS NULL``) — "memory_expiry parent must be a live state row";
    - an existing record with DIFFERENT values is a conflict —
      "memory_expiry conflicts with existing record".

    An existing record with IDENTICAL values is a no-op, which is what makes
    reimporting the same file idempotent (AC5). Returns ``"applied"`` when a
    row was inserted and ``"identical"`` on the idempotent no-op, so callers
    can count real writes separately from no-ops (#173 PR-review F29). Runs
    inside the caller's open transaction: strict commits once at the end;
    legacy commits per record.
    """
    mid = obj["memory_id"]
    existing = conn.execute(
        "SELECT inject_until, expiry_class FROM memory_expiry WHERE memory_id=?",
        (mid,)).fetchone()
    if existing is not None:
        if (existing["inject_until"], existing["expiry_class"]) == (
                obj["inject_until"], obj["expiry_class"]):
            return "identical"  # identical reimport — idempotent no-op
        raise ValueError("memory_expiry conflicts with existing record")
    parent = conn.execute(
        "SELECT type, superseded_at FROM memory WHERE id=?", (mid,)).fetchone()
    if (parent is None or parent["type"] != "state"
            or parent["superseded_at"] is not None):
        raise ValueError("memory_expiry parent must be a live state row")
    conn.execute(
        "INSERT INTO memory_expiry (memory_id, inject_until, expiry_class) "
        "VALUES (?,?,?)",
        (mid, obj["inject_until"], obj["expiry_class"]),
    )
    _store_generation.bump_mutation_generation(conn)  # issue #474 census
    return "applied"


def _converge_expiry_record(conn: sqlite3.Connection, obj: dict,
                            incoming: dict | None) -> str | None:
    """Settle a deadline that differs from the stored one (issue #720).

    An equal add renews an expired row under its own id, so two stores can hold
    different deadlines for one row. The live deadline then wins: ``"renewed"``
    installs it over an expired one, and ``"stale"`` leaves the stored record
    when the incoming deadline has passed. ``None`` leaves the decision to
    :func:`_apply_expiry_record`, which refuses two different live deadlines.

    ``incoming`` is the file's memory row for the same id. Only an equal live
    row can renew, and its taint counts, as in an equal local add. Never call
    this for a peer file: a peer has no authority over a local row's lifetime.
    """
    mid = obj["memory_id"]
    stored = conn.execute(
        "SELECT inject_until, expiry_class FROM memory_expiry WHERE memory_id=?",
        (mid,)).fetchone()
    if stored is None or tuple(stored) == (obj["inject_until"], obj["expiry_class"]):
        return None
    now = _parse_iso_to_epoch(now_iso())
    if _parse_iso_to_epoch(obj["inject_until"]) <= now:
        return "stale"
    if _parse_iso_to_epoch(stored["inject_until"]) > now:
        return None
    local = conn.execute(
        "SELECT namespace, type, content, taint FROM memory "
        "WHERE id=? AND superseded_at IS NULL", (mid,)).fetchone()
    if (local is None or incoming is None or incoming["superseded_at"]
            or local["type"] != "state" or incoming["type"] != "state"
            or incoming["namespace"] != local["namespace"]
            or _normalize_content(incoming["content"])
            != _normalize_content(local["content"] or "")):
        return None
    conn.execute(
        "UPDATE memory_expiry SET inject_until=?, expiry_class=? WHERE memory_id=?",
        (obj["inject_until"], obj["expiry_class"], mid))
    conn.execute(
        "UPDATE memory SET taint=? WHERE id=?",
        (worse_taint(local["taint"] or "trusted_internal", incoming["taint"]), mid))
    _store_generation.bump_mutation_generation(conn)  # issue #474 census
    return "renewed"


def _expiry_record_is_identical(conn: sqlite3.Connection, obj: dict) -> bool:
    """True when ``obj`` would apply as :func:`_apply_expiry_record`'s
    idempotent no-op — the stored record already carries these exact values
    (issue #282 final-critic F1).

    The strict lane's peer authorship gate needs this BEFORE it may accept an
    expiry for a row this import did not author: refusing those outright made
    replaying an already-accepted peer file a whole-file failure, even though
    the only record in question writes nothing. A store with no
    ``memory_expiry`` table at all (pre-v15) is never identical, so the gate
    still refuses — fail-closed, matching the strict lane's all-or-nothing
    contract.
    """
    try:
        existing = conn.execute(
            "SELECT inject_until, expiry_class FROM memory_expiry "
            "WHERE memory_id=?", (obj["memory_id"],)).fetchone()
    except sqlite3.Error:
        return False
    if existing is None:
        return False
    return (existing["inject_until"], existing["expiry_class"]) == (
        obj["inject_until"], obj["expiry_class"])


def _purged_ids(conn: sqlite3.Connection, *, evidence: bool = False) -> set:
    """Memory ids removed by `purge` (issue #255), or with ``evidence`` the
    ids that no evidence may have. Empty when the additive purged_id table
    does not exist yet (pre-#255 store / old snapshot).

    An evidence id does not deny a memory: an import can give a record the id
    of an unrelated memory (issue #710)."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='purged_id'"
    ).fetchone()
    if row is None:
        return set()
    return {mid for mid, stamp in read_purged(conn).items()
            if evidence or stamp.kind != PURGED_EVIDENCE}


def _is_purged(conn: sqlite3.Connection, mid: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='purged_id'"
    ).fetchone()
    if row is None:
        return False
    stamp = read_purged(conn, "WHERE id=?", (mid,)).get(mid)
    return stamp is not None and stamp.kind != PURGED_EVIDENCE


def _record_source_change(source_changes, memory_id):
    """Remember an EXISTING row whose #568 procedure-digest fields a writer
    changed (see `_ingest_row`). A no-op when the caller passed no list."""
    if source_changes is not None:
        source_changes.append(memory_id)


def _reconcile_changed_sources(conn, memory_ids):
    """Reconcile the installed procedures citing each row, once, after the
    writer's commit. The helper refuses inside an open transaction and reports
    its own ProcedureError / OSError / sqlite3.Error failures on stderr."""
    from storelib.procedure_cli import reconcile_after_source_change
    for memory_id in dict.fromkeys(memory_ids):
        reconcile_after_source_change(conn, memory_id)


def _ingest_row(conn: sqlite3.Connection, obj: dict, *, allow_tombstones: bool,
                 pair_expiry: dict | None = None,
                 pair_outcome: dict | None = None,
                 capture_mode: str | None = None,
                 dedup_cache: dict | None = None,
                 preserve_ids: bool = False,
                 quarantine_ledger: bool = True,
                 merge_existing: bool = False,
                 peer_import: bool = False,
                 merge_stats: dict | None = None,
                 source_changes: list | None = None,
                 prepared=None) -> str:
    """Apply one VALIDATED JSONL sync row (a _validate_sync_row result) to the
    local store.

    Returns 'added', 'tombstoned', 'tombstone_refused', 'deduped',
    'capture_refused', 'quarantined', 'quarantine_failed', or 'skipped' -- the caller tallies these into
    the ingest-jsonl summary line. Malformed-row handling lives in the caller, so
    a bad row never reaches this function; the caller also catches anything
    raised here (a row that blows up must not abort the rest of the file).

    `source_changes`, when a list is given, receives the id of every EXISTING
    row whose procedure-digest fields this call changed (#568: the forward
    merge, the dedup fold's keeper, a permitted tombstone). A caller that
    owns the transaction around this call reconciles those rows itself after
    its commit; when this call owns the transaction it reconciles them here.

    `allow_tombstones` gates the ONLY destructive thing an import can do to an
    existing local row (see cmd_ingest_jsonl's flag docs).

    `capture_mode` routes every INSERTED row through the same capture policy
    as ``add_memory`` (issue #35): prompt-injection-risk is tagged in ALL
    modes (a sync file is remote-authored data that can plant a poisoned
    memory surfacing verbatim into model context), and 'auto' mode
    additionally redacts secret-like content/tags and refuses rows whose
    source_ref looks like a secret. The existing-local-row path is NOT
    affected: local content is never overwritten by a sync import.
    """
    if peer_import:
        capture_mode = "auto"
    mid = obj["id"]
    namespace = obj["namespace"]
    type_ = obj["type"]
    content = obj["content"]
    tags = obj["tags"]
    # v15 (#173): one clock for this row's transaction. `ingestion_ts` is a
    # wire value (may be the ORIGINATING store's), so the ingest clock is a
    # separate single read threaded through the dedup fold and any tombstone.
    tx_now = now_iso()
    source_ref = obj["source_ref"]
    signal = obj["signal"]
    confidence = obj["confidence"]
    ingestion_ts = obj["ingestion_ts"]
    valid_from = obj["valid_from"]
    valid_until = obj["valid_until"]
    update_of = obj["update_of"]
    taint = obj["taint"]
    superseded_at = obj["superseded_at"]
    supersede_reason = obj["supersede_reason"]
    merged_from = obj.get("merged_from")
    # v11 (issue #61): the row's authored trust_score (validated/clamped
    # upstream; 1.0 for a pre-v11 export). The "_links" carriage key is NOT
    # read here — cmd_ingest_jsonl applies links in a post-row pass so an
    # edge may reference an endpoint later in the file.
    trust_score = obj.get("trust_score", 1.0)
    # v12 (issue #64): the row's authored usage counters (validated upstream;
    # 0 for a pre-v12 export). Carried verbatim into the INSERTs below — the
    # promote-ladder trust drop is deliberately NOT re-applied here (ingest
    # restores event history; it does not re-run the events).
    applied_count = obj.get("applied_count", 0)
    violated_count = obj.get("violated_count", 0)
    state_rev = 0 if peer_import else obj.get("state_rev", 0)
    # v21 (issue #738): already validated; only on a row that has one.
    path_pattern = obj.get("path_pattern", "")

    # Stage inference before obtaining SQLite's writer lock.  These reads are
    # only an optimization: the row and purge checks are repeated under the
    # lock below.  Run exactly the same capture policy first so unsanitized
    # auto-capture content is never sent to the embedding provider.
    if (prepared is None and not conn.in_transaction and not superseded_at
            and not preserve_ids and not obj.get("_peer_no_dedup")
            and not _has_knowledge_prefix(source_ref)):
        preexisting = conn.execute(
            "SELECT 1 FROM memory WHERE id=?", (mid,),
        ).fetchone()
        if preexisting is None and not _is_purged(conn, mid):
            try:
                effective, _, _, _ = apply_capture_policy(
                    content=content, source_ref=source_ref, tags=tags,
                    capture_mode=capture_mode,
                )
            except CapturePolicyRefusal:
                # The normal locked path owns refusal/quarantine accounting.
                pass
            else:
                if len(effective) <= INGEST_MAX_CONTENT_CHARS:
                    from storelib import write as _write
                    prepared = prepare_embedding(
                        conn, effective, embeddings_module=_write._embeddings,
                    )

    # Resolve existing ids before applying the new-row policy. Only a permitted
    # tombstone or a newer authoritative state revision can change an existing
    # row, and state convergence preserves its identity and lineage.
    # The earlier probe only avoids preparing vectors for rows already present.
    started_tx = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True

        local = conn.execute(
            "SELECT * FROM memory WHERE id=?",
            (mid,),
        ).fetchone()

        if local is not None:
            if path_pattern and local["path_pattern"] != path_pattern:
                print(f"[zmem] ingest-jsonl: existing memory {mid} kept its own "
                      "path pattern; the one in the file was not applied",
                      file=sys.stderr)
            merge_written = False
            # Issue #503: peer rows remain skips; authoritative existing ids
            # converge only the approved state fields, never row identity or lineage.
            if (merge_existing and not peer_import and not superseded_at
                    and local["superseded_at"] is None
                    and not _has_knowledge_prefix(local["source_ref"])):
                if (_normalize_content(content) !=
                        _normalize_content(local["content"] or "")
                        or namespace != local["namespace"]
                        or type_ != local["type"]):
                    if merge_stats is not None:
                        merge_stats["conflict_skipped"] = merge_stats.get(
                            "conflict_skipped", 0) + 1
                else:
                    incoming_rev = state_rev
                    local_rev = local["state_rev"] or 0
                    if incoming_rev > local_rev:
                        local_tags = local["tags"] or ""
                        # Only the tags come from the file. The stored content
                        # and source_ref are not written, so they cannot refuse
                        # the merge, and the sender's capture identity stands.
                        try:
                            _, _, incoming_tags, merge_warnings = apply_capture_policy(
                                content="", source_ref="", tags=tags or "",
                                capture_mode=capture_mode, derive_identity=False)
                        except CapturePolicyRefusal as exc:
                            if started_tx and conn.in_transaction:
                                conn.rollback()
                            print(f"[zmem] ingest-jsonl: refused merge for {mid}: {exc}",
                                  file=sys.stderr)
                            return "capture_refused"
                        for warning in merge_warnings:
                            print(f"[zmem] ingest-jsonl: capture policy: {warning['message']}",
                                  file=sys.stderr)
                        # Issue #766: the sender can lack a safety marker that
                        # applies here (an older detector, a removed tag). The
                        # skill gate reads only the tag, so it must stay.
                        incoming_tags = keep_safety_tags(incoming_tags, local_tags)
                        if _has_prompt_injection_risk(
                                local["content"], local["source_ref"], incoming_tags):
                            incoming_tags = keep_safety_tags(
                                incoming_tags, "prompt-injection-risk")
                        incoming_tags, left_out = fit_tags(incoming_tags)
                        report_left_out_tags(left_out, mid)
                        values = (
                            applied_count,
                            violated_count,
                            trust_score,
                            confidence,
                            incoming_tags,
                            incoming_rev,
                        )
                        from storelib.write import feedback_memory
                        feedback_memory(
                            conn, memory_id=mid, verdict="applied",
                            merged_state=dict(zip(
                                ("applied_count", "violated_count",
                                 "trust_score", "confidence", "tags",
                                 "state_rev"), values)),
                        )
                        merge_written = True
                        if incoming_tags != local_tags:
                            relink_memory(conn, mid)
                        # Counted and recorded only after the newer-revision
                        # write: an identical replay writes nothing.
                        if merge_stats is not None:
                            merge_stats["merged"] = merge_stats.get("merged", 0) + 1
                        _record_source_change(source_changes, mid)
            # Existing row tombstone handling is retained after convergence.
            if superseded_at and local["superseded_at"] is None:
                # PR1 (knowledge companion): a remote tombstone can never
                # remove an authoritative knowledge pointer — that is a
                # pointer state transition outside the handler's CAS, and a
                # hostile sync file carrying the row's id is exactly the
                # rollback/DoS shape the reserved-ref law closes. Counted as
                # tombstone_refused (the same fate as an unpermitted
                # tombstone), never a crash and never a skip-that-lands.
                if _has_knowledge_prefix(local["source_ref"]):
                    print(
                        f"[zmem] ingest-jsonl: refused tombstone for {mid}: "
                        "knowledge pointer rows advance only through the "
                        "knowledge handler (storelib.knowledge.link_pointer)",
                        file=sys.stderr,
                    )
                    if started_tx and conn.in_transaction:
                        conn.rollback()
                    return "tombstone_refused"
                if not allow_tombstones:
                    if started_tx and conn.in_transaction:
                        conn.rollback()
                    return "tombstone_refused"
                ok = supersede_memory(conn, mid, supersede_reason, at=superseded_at)
                if ok:
                    _record_source_change(source_changes, mid)
                if started_tx and conn.in_transaction:
                    _commit(conn)
                    if ok:
                        _reconcile_changed_sources(conn, (mid,))
                return "tombstoned" if ok else "skipped"
            if started_tx and conn.in_transaction:
                if merge_written:
                    _commit(conn)
                    # #568 installed procedures fingerprint the substantive fields
                    # of their source rows. The forward merge above changed some of
                    # them on an EXISTING row, so the installations that cite it are
                    # reconciled, as the update command does. Only after the commit,
                    # so a rolled-back merge retires nothing. The helper reports
                    # its own ProcedureError / OSError / sqlite3.Error failures on
                    # stderr.
                    _reconcile_changed_sources(conn, (mid,))
                else:
                    conn.rollback()
            return "skipped"

        # Issue #255: the purge deny-list. An id that is absent because it was
        # PURGED must not read as "genuinely new" -- a peer export that still
        # holds it would silently resurrect the purged content. Skip (and
        # count) instead of inserting; the tombstone branch above never runs
        # for a purged id because the row is absent entirely.
        if _is_purged(conn, mid):
            if started_tx and conn.in_transaction:
                conn.rollback()
            return "purged_denied"

        # The id is genuinely new -- capture policy now applies. apply_capture_policy
        # is pure (no DB, no I/O -- see its own docstring). It runs inside the open
        # transaction, so a CapturePolicyRefusal rolls it back before returning
        # (nothing was written yet: the only DB work so far is the read-only
        # existence SELECT above). This closes the prompt-injection-via-memory
        # vector on the sync write path: export-jsonl is the cross-store
        # propagation channel, so untrusted content -- even an already-superseded
        # history row -- is sanitized/tagged before it lands locally. Tagging is
        # mode-independent (prompt-injection-risk in ALL modes); secret
        # redaction/refusal only in 'auto'.
        #
        # NOTE on the dedup path below: capture policy is applied before
        # _detect_duplicate, so when this row dedups against a pre-existing local
        # row, _merge_on_dedup unions the (capture-policy-modified) tags into the
        # SURVIVING local row. That is intentional and symmetric with add_memory
        # (which applies capture policy before its own dedup-on-write merge): a
        # re-observation of risky content transfers its labels to the surviving
        # memory, and prompt-injection-risk is inert advisory metadata (fail-safe
        # direction). In auto mode, content redacted before dedup means a
        # secret-bearing near-duplicate will not match and is inserted as a
        # separate (redacted) row -- acceptable, since a redacted memory is by
        # definition a different memory.
        try:
            # Issue #77: row-carried reserved-prefix refs warn here (the CLI
            # dispatch only sees its own --source-ref override); same bytes as
            # storelib.write.warn_reserved_source_ref via the shared printer.
            warn_reserved_source_ref(source_ref)
            content, source_ref, tags, cap_warns = apply_capture_policy(
                content=content,
                source_ref=source_ref,
                tags=tags,
                capture_mode=capture_mode,
            )
            # Peer stamps and policy markers can grow the tags past the limit.
            tags, left_out = fit_tags(tags)
            report_left_out_tags(left_out, mid)
            if len(content) > INGEST_MAX_CONTENT_CHARS:
                # Value-span markers grew the redacted text past the storage
                # cap the ORIGINAL fit (row validation above is pre-policy):
                # there is no safe storable form, so apply the same refusal
                # contract write.add_memory uses for this exact situation
                # (auto -> quarantine, strict -> refused) instead of silently
                # storing an oversized row (review round).
                raise CapturePolicyRefusal(
                    REASON_UNREDACTABLE_SECRET,
                    "capture refused: unredactable_secret")
        except CapturePolicyRefusal as exc:
            if started_tx and conn.in_transaction:
                conn.rollback()
            # Issue #180: an auto-mode quarantineable refusal records the
            # ORIGINAL validated row in the quarantine JSONL instead of a
            # silent drop; every other refusal keeps the capture_refused
            # contract. A quarantine write failure rolls back to a
            # quarantine_failed count (the caller exits nonzero).
            if (exc.reason in QUARANTINE_REASONS
                    and _normalize_capture_mode(capture_mode) == "auto"):
                if not quarantine_ledger:
                    # Strict lane: this row is about to fail the whole run
                    # (_strict_ingest_staged raises on 'quarantined'), and a
                    # ledger entry written for a run that then failed would be
                    # appended AGAIN by every re-run (review round). The row
                    # stays in the source JSONL for the operator to resolve.
                    print(f"[zmem] ingest-jsonl: refused row {mid}: {exc}",
                          file=sys.stderr)
                    return "quarantined"
                try:
                    target = quarantine_import_row(
                        os.path.dirname(STORE_PATH), obj, reason=exc.reason,
                        peer_import=peer_import)
                    if target is None:
                        print(f"[zmem] ingest-jsonl: dropped peer row {mid} under capture policy",
                              file=sys.stderr)
                        return "dropped"
                except OSError as q_exc:
                    print(f"[zmem] ingest-jsonl: quarantine write failed for "
                          f"row {mid}: {q_exc}", file=sys.stderr)
                    return "quarantine_failed"
                print(f"[zmem] ingest-jsonl: quarantined row {mid}: "
                      f"{exc.message}", file=sys.stderr)
                return "quarantined"
            print(f"[zmem] ingest-jsonl: refused row {mid}: {exc}", file=sys.stderr)
            return "capture_refused"
        for w in cap_warns:
            print(f"[zmem] ingest-jsonl: capture policy: {w['message']}", file=sys.stderr)

        # PR1 (knowledge companion): an imported knowledge: ref is PRESERVED
        # but never newly verified. Any parsed pointer payload is re-emitted
        # with verified=false before it can land, so a roundtripped
        # (export-jsonl -> ingest-jsonl, or a peer store's) pointer can never
        # arrive as authoritative state — re-verification requires an
        # explicit relink/readback through storelib.knowledge.link_pointer.
        # Unparseable payloads are left byte-identical: get_pointer ignores
        # them (it requires a parsed, verified payload), so there is nothing
        # to demote and nothing to gain by refusing the row. Both INSERT
        # sites below (history + live) consume the demoted bytes; the
        # closed-set warning above already fired for the reserved prefix.
        if _has_knowledge_prefix(source_ref):
            demoted = demote_imported_payload(content)
            if demoted is not None:
                if demoted != content:
                    print(
                        f"[zmem] ingest-jsonl: row {mid} carries a knowledge "
                        "pointer ref; imported as UNVERIFIED (explicit "
                        "relink required to re-establish it)",
                        file=sys.stderr,
                    )
                content = demoted

        if superseded_at:
            # New locally, but already tombstoned upstream: insert as history so
            # future syncs stay consistent, without letting it participate in
            # dedup-on-write or recall -- it must not resurface, and it must not
            # silently absorb a live row into its (dead) dedup slot either.
            # Secret/injection handling is applied just above via
            # apply_capture_policy (issue #35); no separate advisory scan here.
            shash = ""
            conn.execute(
                """INSERT INTO memory
                   (id, namespace, type, content, tags, source_ref, source_hash,
                    confidence, signal, valid_from, valid_until, update_of, taint,
                    superseded_at, supersede_reason,
                    ingestion_ts, retrieval_count, last_retrieved,
                    embedding, embedding_model, embedded_at, merged_from, content_norm,
                    trust_score, applied_count, violated_count, state_rev,
                    path_pattern)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,NULL,NULL,'',NULL,?,?,?,?,?,?,?)""",
                (mid, namespace, type_, content, tags, source_ref, shash,
                 confidence, signal, valid_from, valid_until, update_of, taint,
                 superseded_at, supersede_reason,
                 ingestion_ts, merged_from, _normalize_content(content),
                 trust_score, applied_count, violated_count, state_rev,
                 path_pattern),
            )
            _clear_content_norm_dirty(conn, mid)
            _store_generation.bump_mutation_generation(conn)  # issue #474 census
            # v10 (issue #60, sync decision): entities are NOT carried in the
            # JSONL (they are store-local derived data, like content_norm and
            # embeddings); ingest REBUILDS them by running the same
            # deterministic extractor as `add`. History rows link too —
            # --as-of recall reaches them via the entity lane.
            link_memory_entities(
                conn, mid, content=content, tags=tags, namespace=namespace,
            )
            if started_tx:
                _commit(conn)
            return "added"

        # Secret/injection handling is applied once above (for new rows) via
        # apply_capture_policy (issue #35); no separate advisory scan here.
        # Issue #63 review round: ingest is a WRITE surface; a forgotten
        # fake-profile export must announce itself here too.
        import embeddings as _emb_sync

        try:
            _emb_sync.warn_fake_active()
        except Exception:
            pass  # banner must never break ingest (mirror write.py guard)
        if (preserve_ids or obj.get("_peer_no_dedup")
                or _has_knowledge_prefix(source_ref)):
            # Strict evidence transfers are identity-preserving.  Content
            # dedup is a useful legacy best-effort policy, but it would drop a
            # supplied memory UUID that an evidence association references.
            # Issue #282 review blocker: a peer-mode row must not fold into a
            # PRE-EXISTING LOCAL keeper either — the merge reads the keeper and
            # writes to it (max-confidence lift, tag union, retrieval_count
            # bump), which no field clamp can undo. The row lands as its own
            # live row instead.
            # PR1 (knowledge companion): an imported knowledge: ref is
            # identity-bearing, exactly like a supplied UUID — generic subject
            # dedup would fold this row (already demoted to verified=false
            # above) into any payload-identical ORDINARY local keeper via
            # _merge_on_dedup, silently dropping the reserved source_ref and
            # losing the reference. Each distinct ref lands as its own live
            # unverified row; the handler's relink owns folding them later.
            existing, _sim, emb = None, None, None
        else:
            if prepared is None:
                raise VectorPreparationUnavailable(
                    "ingest dedup requires an embedding prepared before the "
                    "caller-owned transaction; retry with a prepared embedding"
                )
            # The side table is absent on pre-v15 stores, where there can be no expiry.
            has_expiry_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_expiry'",
            ).fetchone() is not None
            durable_keeper_only = pair_expiry is None and has_expiry_table
            keeper_policy = _SQLiteAddTransaction(
                conn, namespace, durable_keeper_only=durable_keeper_only,
            )
            existing, _sim, emb, _legacy_det = _detect_duplicate_subject(
                conn, content, namespace, dedup_cache=dedup_cache,
                tags=tags, type_=type_, prepared=prepared,
                durable_keeper_only=durable_keeper_only,
                live_at=tx_now if pair_expiry is not None and has_expiry_table else None,
            )
            if _legacy_det and existing is not None:
                # Legacy 4-arg detector (patched stub): apply the issue #376
                # subject veto site-side — the stub row lacks tags/type, so
                # re-fetch them before deciding.
                from storelib import subject as _subject
                _lx = conn.execute(
                    "SELECT tags, type, content FROM memory WHERE id=? AND superseded_at IS NULL",
                    (existing["id"],),
                ).fetchone()
                if _lx is not None and _subject.merge_inadmissible(
                    tags, type_, content, _lx["tags"], _lx["type"], _lx["content"],
                ):
                    print(_subject.veto_line(existing["id"], _sim if _sim else 1.0),
                          file=sys.stderr)
                    existing = None
        if existing is not None:
            # Issue #486 (PR #485 follow-up): the ingest fold kept the dedup
            # detector's top-ranked candidate as its fold target unchanged —
            # the same top-1 blindspot the add path (write.py add re-rank)
            # and the update gate already fixed. When the detector's top-1 is
            # NOT normalized-equal to the incoming content, re-rank the fold
            # target against the store's canonical exact basis (content_norm,
            # live rows only, knowledge:% refs excluded, bounded
            # SUBJECT_MAX_EXACT_CANDIDATES window with #376 subject
            # fall-through) BEFORE the polarity guard below, exactly like the
            # add/update lanes; the guard then evaluates the FINAL keeper. A
            # colliding semantic neighbor outranking the TRUE normalized-
            # exact keeper must never receive the merge WHEN a compatible
            # exact row is reachable inside the bounded window (an exhausted
            # or all-vetoed window keeps the detector top-1 -- the sanctioned
            # #376 fall-through contract, pinned by the sup5a/sup5b legs;
            # external ladder F-6 scope correction).
            from storelib.write import (
                SUBJECT_MAX_EXACT_CANDIDATES as _EXACT_CAP,
                _subject_admit as _exact_admit,
            )
            ingest_rerank_retargeted = False
            _ex_keeper = conn.execute(
                "SELECT content FROM memory WHERE id=?", (existing["id"],)
            ).fetchone()
            if not (_ex_keeper is not None and
                    keeper_policy.eligible_keeper(existing["id"]) and
                    _normalize_content(content) ==
                    _normalize_content(_ex_keeper["content"] or "")):
                try:
                    exact_rows = conn.execute(
                        "SELECT id, content, tags, type FROM memory "
                        "WHERE namespace=? AND content_norm=? "
                        "AND superseded_at IS NULL "
                        "AND (source_ref IS NULL OR source_ref NOT LIKE "
                        "'knowledge:%') "
                        f"{_DURABLE_KEEPER_FILTER if durable_keeper_only else ''}"
                        "ORDER BY rowid LIMIT ?",
                        (namespace, _normalize_content(content), _EXACT_CAP),
                    ).fetchall()
                except sqlite3.OperationalError as exc:
                    if "no such column" in str(exc).lower():
                        exact_rows = []  # pre-v8 store without content_norm
                    else:
                        # Feedback round (PR #487 review, F-R4): only the
                        # documented pre-v8 shape may degrade to an empty
                        # window. Any other OperationalError (disk I/O,
                        # readonly, corruption) re-raises so the row-level
                        # handler reports it — silently swallowing it here
                        # would restore the pre-#486 wrong-keeper fold with
                        # zero diagnostic.
                        raise
                exact_ranked = [(r, 1.0) for r in exact_rows]
                if exact_ranked:
                    # The re-ranked target must clear the SAME #376 subject
                    # veto the detector lanes enforce (fall-through included;
                    # a vetoed row is not a fold target). An empty admitted
                    # list keeps the detector's top-1 — the same exhausted
                    # fall-through contract as the add/update re-ranks.
                    admitted = _exact_admit(exact_ranked, tags, type_, content=content)
                    if admitted:
                        exact_row = admitted[0][0]
                        if exact_row["id"] != existing["id"]:
                            existing = {"id": exact_row["id"]}
                            ingest_rerank_retargeted = True
            if not keeper_policy.eligible_keeper(existing["id"]):
                existing = None
        # v11 (issue #61, 6.2 — PR-review R1): the SAME write-time polarity
        # guard add_memory/update_memory apply. A remote row that contradicts
        # its dedup hit ("always X" vs "never X") must NOT be folded into the
        # keeper — the sync-restore contract restores ROWS, it does not get to
        # silently absorb a refutation into the row it refutes. Fall through
        # to the insert branch: the row lands as its own live row (still no
        # auto link generation / trust delta on ingest — deterministic
        # restore; a later `add`/`update`/`contradict` records the edge).
        if existing:
            from storelib.consolidate import dedup_polarity_conflict
            if dedup_polarity_conflict(conn, existing["id"], content):
                print(f"[zmem] ingest-jsonl: dedup skipped for row {mid}: "
                      f"polarity disagreement with {existing['id']}; stored "
                      "as its own row (contradictions never merge)",
                      file=sys.stderr)
                existing = None
        if existing and conn.execute(
                "SELECT path_pattern FROM memory WHERE id=?",
                (existing["id"],)).fetchone()[0] != path_pattern:
            from storelib.write import _equal_row_with_pattern
            twin = _equal_row_with_pattern(
                conn, namespace=namespace, mid=mid, content=content, tags=tags,
                type_=type_, pattern=path_pattern,
                durable_only=durable_keeper_only)
            if twin:
                existing = {"id": twin}
            else:
                print(f"[zmem] ingest-jsonl: dedup skipped for row {mid}: "
                      f"{existing['id']} has another path pattern; stored as "
                      "its own row", file=sys.stderr)
                existing = None
        if existing:
            report_left_out_tags(_merge_on_dedup(
                conn, existing["id"], confidence, signal, tags, now=tx_now), existing["id"])
            # PR-review PRR-H (issue #59 review round): the surviving keeper
            # also absorbs the INCOMING row's taint — worst-of its own and the
            # synced row's — mirroring add_memory/update_memory. A remote
            # untrusted row folded into a local trusted keeper must upgrade
            # the keeper, not vanish.
            ex_row = conn.execute(
                "SELECT taint FROM memory WHERE id=?", (existing["id"],)
            ).fetchone()
            ex_base = (ex_row["taint"] if ex_row and ex_row["taint"]
                       else "trusted_internal")
            conn.execute(
                "UPDATE memory SET taint=? WHERE id=?",
                (worse_taint(ex_base, taint), existing["id"]),
            )
            _store_generation.bump_mutation_generation(conn)  # issue #474 census
            # v10 (issue #60): dedup merge unioned tags onto the local keeper
            # — re-derive its entity links (same rule as add/update).
            relink_memory(conn, existing["id"])
            # The incoming deadline ends here: its own row never lands. An
            # expired keeper takes it over, as in an equal local add (#720).
            renewed = (pair_expiry is not None and has_expiry_table
                       and _renew_expired_keeper(
                           conn, existing["id"], tx_now=tx_now,
                           expiry_class=pair_expiry["expiry_class"],
                           inject_until=pair_expiry["inject_until"]))
            if pair_outcome is not None:
                pair_outcome["renewed"] = renewed
            if ingest_rerank_retargeted:
                # Fires only here — AFTER the polarity guard above accepted
                # the FINAL keeper (write.py Stage-B lesson: a notice that
                # promises a fold before the guard decides can contradict a
                # subsequent decline) AND after every mutating call of the
                # fold has succeeded (feedback round F-R19: printing it
                # before _merge_on_dedup/taint/relink left a contradictory
                # "folding into ..." line in stderr when a later failure
                # rolled the row back). Wording follows the repo's
                # normalized-equal disclosure convention (F-R20;
                # CHANGELOG 0.159.0 law — the keeper's bytes may differ in
                # case/whitespace; the add-lane notice's older wording is
                # pre-existing in an untouched file).
                print(
                    "[zmem] ingest-jsonl: dedup re-ranked: the top semantic "
                    "candidate was not normalized-equal; folding into the "
                    f"normalized-equal live row {existing['id']} instead",
                    file=sys.stderr,
                )
            if renewed:
                print(f"[zmem] ingest-jsonl: expired memory {existing['id']} renewed by "
                      f"the equal row {mid}; it is active until "
                      f"{pair_expiry['inject_until']}", file=sys.stderr)
            # The fold above rewrote the keeper's confidence, signal, tags and
            # taint (#568 digest fields): its installations are reconciled.
            _record_source_change(source_changes, existing["id"])
            if started_tx:
                _commit(conn)
                _reconcile_changed_sources(conn, (existing["id"],))
            return "deduped"

        shash = ""
        emb_model = (
            _profiles.embedding_model_name(prepared.profile)
            if emb is not None
            else ""
        )
        embedded_at = now_iso() if emb is not None else None
        # Primary warning site for the ingest live-row insert (moved out of
        # _detect_duplicate so a no-op duplicate add cannot consume the one-time
        # flag). See _warn_degraded_embeddings_once.
        if emb is None:
            _warn_degraded_embeddings_once(
                content,
                managed_ingest=((os.environ.get("ZMEM_EMBED_PROFILE") or "").strip().lower() == "managed"
                                and (prepared is None or (prepared.availability or {}).get("reason") == "managed_ingest")),
                diagnostic=prepared.availability if prepared is not None else None,
            )
        conn.execute(
            """INSERT INTO memory
               (id, namespace, type, content, tags, source_ref, source_hash,
                confidence, signal, valid_from, valid_until, update_of, taint,
                superseded_at, ingestion_ts,
                retrieval_count, last_retrieved, embedding, embedding_model, embedded_at,
                merged_from, content_norm, trust_score, applied_count, violated_count,
                state_rev, path_pattern)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,0,NULL,?,?,?,?,?,?,?,?,?,?)""",
            (mid, namespace, type_, content, tags, source_ref, shash,
             confidence, signal, valid_from, valid_until, update_of, taint,
             ingestion_ts, emb, emb_model, embedded_at,
             merged_from, _normalize_content(content), trust_score,
             applied_count, violated_count, state_rev, path_pattern),
        )
        _clear_content_norm_dirty(conn, mid)
        _store_generation.bump_mutation_generation(conn)  # issue #474 census
        if emb is not None:
            try:
                conn.execute(
                    "INSERT INTO memory_vec(embedding, memory_id) VALUES (?, ?)",
                    [emb, mid],
                )
            except sqlite3.OperationalError:
                pass  # vec0 table not available -- embedding stored in memory table only
        # v10 (issue #60, sync decision): rebuild entities on ingest by running
        # the SAME deterministic extractor as `add` (entities are derived
        # data; the JSONL carries none). Same transaction as the INSERT.
        link_memory_entities(
            conn, mid, content=content, tags=tags, namespace=namespace,
        )
        if pair_expiry is not None:
            # #347: a live state row commits atomically WITH its side record
            # so no concurrent reader can observe the half-applied pair the
            # buffered-apply window used to expose. Applied BEFORE the dedup-
            # cache mutation below: a failure rolls back BOTH rows without
            # leaving the cache pointing at a rolled-back id. The parent-
            # liveness check inside _apply_expiry_record passes by
            # construction -- the INSERT above is live and unsuperseded in
            # this same transaction.
            #
            # Failure semantics mirror the base per-row contract (feedback
            # PRR-007/008): a hostile/conflicting record must abort only the
            # RECORD, never the parent row, and a degraded store without the
            # side table must not destroy rows either. Both leave the record
            # unconsumed -- the EOF phase owns it (its OperationalError path
            # reports the unavailability once and counts every remaining
            # record; its ValueError path counts a conflicting stored record
            # malformed with the record's own line). The row lands bare in
            # both cases, matching base's row-fate.
            try:
                _outcome = _apply_expiry_record(conn, pair_expiry)
                # PR feedback PRR-024: an identical record is a no-op — the
                # EOF leg counts it expiry_skipped, so the pair path must
                # too (never as an apply). Reported through the out-param:
                # this function's locals do not reach the caller's counters.
                if pair_outcome is not None:
                    pair_outcome["identical"] = _outcome == "identical"
            except sqlite3.OperationalError:
                # Side table unavailable (pre-v15 store): land the row bare;
                # the record stays in the index for the EOF guard.
                if pair_outcome is not None:
                    pair_outcome["identical"] = None
            except ValueError:
                # Conflicting stored record for this id (orphan side row):
                # the ROW still lands; leave the record for the EOF gates,
                # whose ValueError handler counts it malformed with its own
                # line number.
                if pair_outcome is not None:
                    pair_outcome["identical"] = None
        # Record this newly-inserted row in the per-ingest dedup cache so a
        # later row in the SAME batch with identical normalized content is
        # detected as a duplicate without a namespace rescan (#36 M9).
        if dedup_cache is not None:
            norm_new = _normalize_content(content)
            _ck = (namespace, norm_new)
            _cv = dedup_cache.get(_ck)
            if _cv is None:
                dedup_cache[_ck] = [mid]
            else:
                _cv.append(mid)
                if len(_cv) > _CAP:
                    del _cv[0]
        if started_tx:
            _commit(conn)
        return "added"
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise

def _detect_duplicate_subject(
    conn, content: str, namespace: str, *, dedup_cache=None,
    tags=None, type_=None, prepared=None, durable_keeper_only=False, live_at=None,
):
    """Issue #376: call the currently-installed ``_detect_duplicate`` with
    identity inputs when its signature accepts them.

    ``sync._detect_duplicate`` is a monkeypatch-replaceable module global
    (tests patch a legacy 4-arg stub), so compatibility is decided PER CALL
    by binding the installed callable's signature — a BINDING TypeError
    selects the plain 4-arg call and the caller must apply the subject veto
    site-side after re-fetching the candidate's metadata. A TypeError raised
    during EXECUTION is never caught here and always propagates.

    Returns ``(existing, similarity, embedding, legacy)``.
    """
    from storelib.write import call_detect_duplicate
    existing, sim, emb, legacy = call_detect_duplicate(
        _detect_duplicate, conn, content, namespace, dedup_cache=dedup_cache,
        tags=tags, type_=type_, emit=True, prepared=prepared,
        durable_keeper_only=durable_keeper_only, live_at=live_at,
    )
    return existing, sim, emb, legacy


def _stage_sync_source(
    in_path: str, *, force_strict: bool = False,
) -> tuple[tempfile.SpooledTemporaryFile, bool]:
    """Read an input path once into a bounded private spool."""
    spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    total = 0
    try:
        with open(in_path, "rb") as source:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if force_strict and total > STRICT_MAX_BYTES:
                    raise ValueError(
                        f"input exceeds strict staging limit of {STRICT_MAX_BYTES} bytes"
                    )
                if total > LEGACY_MAX_BYTES:
                    raise ValueError(
                        f"input exceeds legacy staging limit of {LEGACY_MAX_BYTES} bytes"
                    )
                spool.write(chunk)
    except Exception:
        spool.close()
        raise
    spool.seek(0)
    has_table = False
    # Scan the same bounded *text* physical lines that the legacy reader uses.
    # A binary readline(MAX_LINE_CHARS + 1) can split an oversized line and
    # parse a JSON-looking tail as a second record, falsely selecting strict
    # mode. Text decoding also makes the bound character-based for UTF-8 input.
    text = io.TextIOWrapper(spool, encoding="utf-8", errors="replace", newline="\n")
    try:
        while True:
            line = text.readline(MAX_LINE_CHARS + 1)
            if line == "":
                break
            if len(line) > MAX_LINE_CHARS:
                if not line.endswith("\n"):
                    while True:
                        chunk = text.readline(MAX_LINE_CHARS + 1)
                        if chunk == "" or chunk.endswith("\n"):
                            break
                # An oversized physical line is a legacy malformed row, not a
                # discriminator-bearing record. The legacy pass will report it.
                continue
            try:
                obj = json.loads(line.rstrip("\r\n").strip())
            except (json.JSONDecodeError, RecursionError, ValueError):
                continue
            if isinstance(obj, dict) and "table" in obj:
                has_table = True
                break
    finally:
        text.detach()
    spool.seek(0)
    if has_table and total > STRICT_MAX_BYTES:
        spool.close()
        raise ValueError(
            f"input exceeds strict staging limit of {STRICT_MAX_BYTES} bytes"
        )
    return spool, has_table


def _strict_staged_rows(spool: tempfile.SpooledTemporaryFile) -> list[tuple[str, dict]]:
    """Parse and validate all staged rows before a strict import mutates DB."""
    spool.seek(0)
    text = io.TextIOWrapper(spool, encoding="utf-8", newline="\n")
    rows: list[tuple[str, dict]] = []
    path_patterns: dict[str, str] = {}
    staged = physical_lineno = 0
    try:
        while True:
            raw_line = text.readline(MAX_LINE_CHARS + 1)
            if raw_line == "":
                break
            physical_lineno += 1
            if len(raw_line) > MAX_LINE_CHARS:
                if not raw_line.endswith("\n"):
                    while True:
                        chunk = text.readline(MAX_LINE_CHARS + 1)
                        if chunk == "" or chunk.endswith("\n"):
                            break
                raise ValueError(f"line exceeds {MAX_LINE_CHARS} characters")
            line = raw_line.rstrip("\r\n").strip()
            if not line:
                continue
            if staged >= STRICT_MAX_ROWS:
                raise ValueError(
                    f"input exceeds strict staging limit of {STRICT_MAX_ROWS} rows"
                )
            staged += 1  # A repeated pattern record counts too.
            obj = json.loads(line, object_pairs_hook=_strict_object_pairs)
            if not isinstance(obj, dict):
                raise ValueError("line is not a JSON object")
            lineno = physical_lineno
            if "table" in obj:
                table_obj = _strict_table_for_object(obj, lineno)
                table_obj["_source_lineno"] = lineno
                rows.append((str(table_obj["table"]), table_obj))
                continue
            kind = obj.get("kind", "memory")
            if kind == "episode":
                _validate_episode_row(obj, lineno)
                obj["_source_lineno"] = lineno
                rows.append(("episode", obj))
            elif kind == "episode_memory":
                _validate_membership_row(obj, lineno)
                obj["_source_lineno"] = lineno
                rows.append(("episode_memory", obj))
            elif kind == "memory":
                memory = _validate_sync_row(obj, lineno)
                memory["_source_lineno"] = lineno
                rows.append(("memory", memory))
            elif kind == "memory_expiry":
                # v15 (issue #173): staged AFTER base-memory validation; the
                # record's fields are normalized here (canonical Z) but parent
                # liveness and duplicate conflicts are checked at apply time,
                # inside the one strict transaction, so they roll back the
                # whole import (AC6) and a reordered file still lands (AC5).
                expiry = _validate_expiry_record(obj, lineno)
                expiry["_source_lineno"] = lineno
                rows.append(("memory_expiry", expiry))
            elif kind == "memory_path_pattern":
                mid, pattern = _validate_path_pattern_record(obj)
                if path_patterns.setdefault(mid, pattern) != pattern:
                    raise ValueError("memory_path_pattern conflicts with another record")
            else:
                raise ValueError(f"unknown kind {kind!r}")
    finally:
        text.detach()
    for table, obj in rows:
        if table == "memory" and obj["id"] in path_patterns:
            obj["path_pattern"] = path_patterns.pop(obj["id"])
    if path_patterns:
        raise ValueError("memory_path_pattern references a memory that is not in the file")
    if not rows:
        raise ValueError("input is empty -- nothing to ingest")
    return rows


def _strict_ingest_staged(
    conn: sqlite3.Connection,
    spool: tempfile.SpooledTemporaryFile,
    *,
    source_ref: str | None,
    allow_tombstones: bool,
    capture_mode: str | None,
    trust_policy=None,
    # Receives the ids whose installations still need reconciling when this
    # call ran inside a caller's transaction (see below).
    source_changes: list | None = None,
) -> int:
    rows = _strict_staged_rows(spool)
    if trust_policy is not None:
        # Issue #282: strict peer policy runs on the STAGED rows before any
        # mutation — every violation is FATAL (the lane's all-or-nothing
        # contract; namespace_refused/trust_clamped counters are legacy-only).
        staged_mem_ns = {o["id"]: o.get("namespace") for t, o in rows
                         if t == "memory"}
        # Issue #282 review: ids this file AUTHORED — the authorship boundary
        # for destructive side records (memory_expiry).
        # Issue #282 review Critical: STAGED is not AUTHORED. A peer row
        # whose id already exists locally lands as `skipped`, so the file
        # never authored it — counting staged ids let an id-collision file
        # retire a pre-existing local row via memory_expiry (including one
        # outside the allow-list). Authorship = staged AND not already in
        # the store, mirroring the legacy lane's landed-set rule.
        pre_existing = {r[0] for r in conn.execute("SELECT id FROM memory")}
        strict_peer_authored = set(staged_mem_ns) - pre_existing
        strict_authority_link_refused = False
        authority_relations = {"contradicts", "supports", "updates"}
        for table, obj in rows:
            if table != "memory":
                continue
            for entry in obj.get("_links", []):
                if (entry["relation"] in authority_relations
                        and (obj["id"] not in strict_peer_authored
                             or entry["dst"] not in strict_peer_authored)):
                    strict_authority_link_refused = True
                    break
        if strict_authority_link_refused:
            raise ValueError(
                "authorship_refused: peer authority-bearing link targets a row "
                "the file did not author"
            )
        staged_ep_ns = {o["id"]: o.get("namespace") for t, o in rows
                        if t == "episode"}
        for table, obj in rows:
            if table == "memory" and obj.get("type") == "event":
                raise ValueError(
                    f"peer file row {obj['id']} has refused type 'event'")
            if table in ("memory", "episode"):
                if not trust_policy.namespace_allowed(obj.get("namespace")):
                    raise ValueError(
                        "namespace_not_allowed: peer file row "
                        f"{obj['id']} targets namespace "
                        f"{obj.get('namespace')!r} outside the allow-list")
            elif table in ("evidence", "memory_evidence", "episode_evidence"):
                # F13: a peer is never an evidence authority.
                raise ValueError(
                    "namespace_not_allowed: peer files may not carry "
                    f"{table} records")
            elif table == "memory_expiry":
                # Issue #282 review blocker (both lanes): the namespace gate
                # alone let a peer retire a PRE-EXISTING LOCAL state row. The
                # parent must be a row THIS import authored — an allow-listed
                # namespace necessarily holds local rows, so namespace
                # permission is not the boundary. strict_peer_authored is the
                # staged set (the strict lane applies rows atomically later).
                # Final-critic F1: gate only records that would MUTATE. An
                # expiry identical to the one already stored applies as the
                # lane's own idempotent no-op (see _apply_expiry_record), so
                # replaying an already-accepted peer file must stay a no-op
                # rather than failing the whole import — the retirement
                # attack is unaffected, because an attacker-chosen lifetime is
                # never identical to the store's (and a row with no stored
                # expiry has nothing to be identical to).
                if (obj["memory_id"] not in strict_peer_authored
                        and not _expiry_record_is_identical(conn, obj)):
                    raise ValueError(
                        "namespace_not_allowed: memory_expiry targets row "
                        f"{obj['memory_id']}, which this peer file does not "
                        "author — a peer is never authoritative over a "
                        "pre-existing local row's lifetime")
            elif table == "episode_memory":
                for tid, nsmap, tbl in (
                        (obj["episode_id"], staged_ep_ns, "episode"),
                        (obj["memory_id"], staged_mem_ns, "memory")):
                    prow = conn.execute(
                        f"SELECT namespace FROM {tbl} WHERE id=?",
                        (tid,)).fetchone()
                    ns = (prow[0] if prow else None) or nsmap.get(tid)
                    if prow is None and ns is None:
                        continue  # absent endpoint: existing apply-time check
                    if ns is not None and not trust_policy.namespace_allowed(ns):
                        raise ValueError(
                            "namespace_not_allowed: episode_memory endpoint "
                            f"{tid} resolves to refused namespace {ns!r}")
        _peer_resolvable = frozenset(
            r[0] for r in conn.execute(
                "SELECT id, namespace FROM memory").fetchall()
            if trust_policy.namespace_allowed(r[1]))
        # Issue #378 ADV1/ADV2: a lineage pointer may also resolve against
        # rows THIS file authors. AUTHORED ids only (strict_peer_authored =
        # staged minus pre-existing): unioning every staged id would let a
        # decoy row CLAIMING an allowed namespace make a disallowed-namespace
        # store id "resolvable" via id collision (the staged map holds the
        # claimed namespace, not the store's) — re-opening the F22
        # foreign-lineage path. Authored ids cannot collide by construction,
        # and every staged row's namespace was gate-checked fatally above,
        # so they sit inside the allow-list. Implementation-review round 1:
        # PURGED ids are subtracted too — a staged id on the purged deny-list
        # is not in `memory` (so it slips past pre_existing) but never lands
        # at apply time (purged_denied), which would leave a kept pointer to
        # a row that was never created. PR #393 review V10-note: the
        # EPISODE-summary rule below WAS not this rule (it consulted the full
        # staged CLAIMED-namespace map) — that pre-existing gap was closed
        # by issue #395 (the episode fallback now resolves via
        # _peer_resolvable like this rule).
        # PR #393 review V1: the authored union must never let a peer author
        # a lineage CYCLE. A self-pointer (update_of == own id) or an A<->B
        # pair inside the authored set would survive the clamp below and
        # land, and purge then refuses the rows FOREVER ("cyclic update_of
        # chain", purge.py's path_seen walk) — a peer-controllable,
        # permanent store wedge. Base cleared these pointers (own and
        # not-yet-landed ids were never in the store snapshot); keep that
        # guarantee by clearing every pointer edge that closes a cycle over
        # the authored set (self-loops included) BEFORE the clamp runs.
        _staged_row_by_id = {o["id"]: o for t, o in rows
                             if t == "memory" and o["id"] in strict_peer_authored}
        _staged_ptrs: dict[str, dict[str, str]] = {}
        for _oid, _obj in _staged_row_by_id.items():
            _edges = {}
            for _field in ("update_of", "merged_from"):
                _target = _obj.get(_field) or ""
                if _target and _target in strict_peer_authored:
                    _edges[_field] = _target
            if _edges:
                _staged_ptrs[_oid] = _edges

        def _edge_closes_cycle(own: str, target: str) -> bool:
            # The edge own->target lies on a cycle iff own is reachable
            # from target by following authored pointers (a self-pointer
            # returns True immediately).
            seen: set[str] = set()
            stack = [target]
            while stack:
                cur = stack.pop()
                if cur == own:
                    return True
                if cur in seen:
                    continue
                seen.add(cur)
                nxt = _staged_ptrs.get(cur)
                if nxt:
                    stack.extend(nxt.values())
            return False

        for _oid, _edges in _staged_ptrs.items():
            for _field, _target in _edges.items():
                if _edge_closes_cycle(_oid, _target):
                    _staged_row_by_id[_oid][_field] = ""
        _peer_resolvable = _peer_resolvable | (
            strict_peer_authored - _purged_ids(conn))
        for table, obj in rows:
            if table == "memory":
                if obj.get("superseded_at"):
                    raise ValueError(
                        f"peer file row {obj['id']} is superseded — a peer "
                        "is not authoritative over tombstone-shaped history")
                if not source_ref:
                    warn_reserved_source_ref(obj.get("source_ref"))
                # Final-critic F3: evaluate the capture policy on the
                # ORIGINAL values BEFORE the stamp (a stamp must never mask
                # a refusal); refusals are FATAL in this lane (F2/F21).
                try:
                    apply_capture_policy(
                        content=obj.get("content") or "",
                        source_ref=obj.get("source_ref") or "",
                        tags=obj.get("tags") or "",
                        capture_mode=capture_mode,
                    )
                except CapturePolicyRefusal as exc:
                    raise ValueError(
                        f"peer file row {obj['id']} refused by the capture "
                        f"policy: {exc.message}") from exc
                apply_trust_policy(obj, trust_policy,
                                   caller_source_ref=source_ref,
                                   resolvable_ids=_peer_resolvable)
            elif table == "episode":
                # F22 + #395 item 2: an episode summary pointer is a lineage
                # claim too, and it resolves under the SAME rule the memory
                # pointers use above — `_peer_resolvable` (store rows in
                # allowed namespaces UNION authored staged ids minus purged).
                # The pre-#395 fallback consulted the raw staged CLAIMED
                # namespace map, so a decoy row colliding with a foreign-
                # namespace store id (landing `skipped`, never authored)
                # kept the pointer aimed at the foreign row.
                sid = obj.get("summary_memory_id") or ""
                if sid and sid not in _peer_resolvable:
                    obj["summary_memory_id"] = ""
                obj["namespace"] = obj.get("namespace", "").strip()
    # v15 (#173 PR-review F13/F29): observability for the expiry apply pass —
    # purged parents soft-drop and identical reimports are no-ops, neither is
    # an error, but the operator can see what happened.
    expiry_applied = expiry_identical = expiry_purged_skipped = expiry_stale = 0
    seen: dict[str, set] = {
        "memory": set(), "episode": set(), "evidence": set(),
        "episode_memory": set(), "episode_evidence": set(),
        "memory_evidence": set(), "memory_expiry": set(),
    }
    memory_ids = {obj["id"] for table, obj in rows if table == "memory"}
    episode_ids = {obj["id"] for table, obj in rows if table == "episode"}
    evidence_ids = {obj["id"] for table, obj in rows if table == "evidence"}
    # v15 (#173): an in-file duplicate expiry record is conflict-AWARE — an
    # identical repeat is idempotent (dropped here, no-op at apply), while a
    # differing repeat raises the contract's stable conflict string. Keyed by
    # memory_id with the normalized values as the identity.
    expiry_values: dict[str, tuple] = {}
    for table, obj in rows:
        if table == "memory":
            key = obj["id"]
        elif table == "episode":
            key = obj["id"]
        elif table == "evidence":
            key = obj["id"]
        elif table == "episode_memory":
            key = (obj["episode_id"], obj["memory_id"])
        elif table == "episode_evidence":
            key = (obj["episode_id"], obj["evidence_id"])
        elif table == "memory_evidence":
            key = (obj["memory_id"], obj["evidence_id"])
        elif table == "memory_expiry":
            ident = (obj["inject_until"], obj["expiry_class"])
            prior = expiry_values.get(obj["memory_id"])
            if prior is not None:
                if prior != ident:
                    raise ValueError(
                        "memory_expiry conflicts with existing record")
                continue  # identical in-file repeat — idempotent, drop it
            expiry_values[obj["memory_id"]] = ident
            key = obj["memory_id"]
        else:
            raise ValueError(f"unknown strict table {table!r}")
        if key in seen[table]:
            raise ValueError(f"duplicate {table} primary key")
        seen[table].add(key)

    existing_memory = {r[0] for r in conn.execute("SELECT id FROM memory")}
    existing_episode = {r[0] for r in conn.execute("SELECT id FROM episode")}
    existing_evidence = {r[0] for r in conn.execute("SELECT id FROM evidence")}
    # Issue #255: a deny-listed id is known-but-unrecreatable -- references to
    # it pass pre-validation (the reference is not "unknown"), but the memory
    # row itself is skipped by _ingest_row and the child-record loops below
    # soft-fail those references instead of aborting the whole import.
    # The deny-list covers ids from every purged object surface. Memory ids
    # take the main path below; evidence ids are also skipped so an export
    # captured before purge cannot resurrect an orphaned excerpt.
    purged_ids = _purged_ids(conn)
    purged_evidence = _purged_ids(conn, evidence=True)
    available_memory = memory_ids | existing_memory | purged_ids
    available_episode = episode_ids | existing_episode
    available_evidence = evidence_ids | existing_evidence | purged_evidence
    for table, obj in rows:
        if table == "episode" and obj.get("summary_memory_id"):
            if obj["summary_memory_id"] not in available_memory:
                raise ValueError("episode summary references an unknown memory")
        elif table == "memory":
            for entry in obj.get("_links", []):
                if entry["dst"] not in available_memory:
                    raise ValueError("memory link references an unknown memory")
        elif table == "episode_memory":
            if obj["episode_id"] not in available_episode:
                raise ValueError("episode_memory references an unknown episode")
            if obj["memory_id"] not in available_memory:
                raise ValueError("episode_memory references an unknown memory")
        elif table == "episode_evidence":
            if obj["episode_id"] not in available_episode:
                raise ValueError("episode_evidence references an unknown episode")
            if obj["evidence_id"] not in available_evidence:
                raise ValueError("episode_evidence references unknown evidence")
        elif table == "memory_evidence":
            if obj["memory_id"] not in available_memory:
                raise _missing_memory_evidence_endpoint(obj)
            if obj["evidence_id"] not in available_evidence:
                raise _missing_memory_evidence_endpoint(obj)
    # (#173 PR-review F05, dispositioned against the contract): a state
    # memory record WITHOUT an accompanying memory_expiry record is
    # deliberately TOLERATED on ingest. AC5/Design step 6 require "a v14
    # JSONL file without these records imports successfully with an empty
    # side table" (v14 files contain no state rows); nothing in the contract
    # REQUIRES rejecting a crafted state-without-expiry record, so the
    # tolerance is contract-silent rather than contract-mandated — and the
    # pinned apply-time error "memory_expiry parent must be a live state
    # row" (not a parse-time message) remains the contract's mechanism for
    # dangling expiry refs. An imported orphan is repairable: an explicit
    # update that supplies expiry flags installs a side row on the
    # replacement; a plain content update is refused by the writer with
    # "state memories require an existing memory_expiry row".

    savepoint = "zmem_strict_ingest"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        strict_diagnostics: list[str] = []
        # Existing rows whose #568 digest fields the rows below change. The
        # handler never commits inside this transaction, so it only records
        # them; reconciliation runs once the transaction has landed.
        strict_source_changes: list[str] = []
        strict_merge_count = strict_conflict_count = strict_episodes_closed = 0
        pending_links: list[tuple[str, list[dict]]] = []
        # Preserve locally pending contradictions across an import.  Pair
        # inference performed while ingesting new rows, by contrast, must not
        # override the imported edge's already-accounted trust scores.
        prior_pending = set()
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='contradiction_authority'").fetchone():
            for table, obj in rows:
                if table != "memory":
                    continue
                for edge in obj.get("_links", []):
                    if edge.get("relation") != "contradicts":
                        continue
                    pair = tuple(sorted((obj["id"], edge["dst"])))
                    if conn.execute(
                            "SELECT 1 FROM contradiction_authority "
                            "WHERE a=? AND b=? AND state='pending'", pair).fetchone():
                        prior_pending.add(pair)
        for table, obj in rows:
            if table != "memory":
                continue
            obj = dict(obj)
            if source_ref:
                # PRR-004: the override REPLACES the row-carried ref — warn on
                # the row's original ref first or a reserved ref is lost
                # silently before _ingest_row's effective-ref warning.
                warn_reserved_source_ref(obj.get("source_ref"))
                obj["source_ref"] = source_ref
            diagnostic = io.StringIO()
            strict_row_merge_stats = {"merged": 0, "conflict_skipped": 0}
            with contextlib.redirect_stdout(diagnostic), contextlib.redirect_stderr(diagnostic):
                outcome = _ingest_row(
                    conn, obj, allow_tombstones=allow_tombstones,
                    capture_mode=capture_mode, preserve_ids=True,
                    merge_existing=True,
                    peer_import=trust_policy is not None,
                    merge_stats=strict_row_merge_stats,
                    source_changes=strict_source_changes,
                    # Strict never persists a ledger entry: the run raises on
                    # this row below, and a re-run would duplicate the entry.
                    quarantine_ledger=False,
                )
            if diagnostic.getvalue():
                strict_diagnostics.append(diagnostic.getvalue())
            if outcome in ("tombstone_refused", "capture_refused", "quarantined", "quarantine_failed"):
                raise ValueError(f"strict import refused memory row {obj['id']}")
            # purged_denied rows are skipped, never fatal (issue #255): their
            # links are dropped with them rather than added from a dead src.
            strict_merge_count += strict_row_merge_stats["merged"]
            strict_conflict_count += strict_row_merge_stats["conflict_skipped"]
            if (obj.get("_links")
                    and outcome != "purged_denied"
                    and (trust_policy is None
                         or _peer_link_outcome_admitted(outcome))):
                # Issue #282: PEER mode collects edges only from rows that
                # landed; skipped/deduped ids never exist locally (an
                # id-collision row must not graft the victim's edges).
                # Issue #378: the admission rule is the shared
                # _peer_link_outcome_admitted predicate (both lanes route
                # through it). Authoritative keeps the historical collect-
                # on-every-outcome-except-purged contract byte-identically
                # (plan F14).
                pending_links.append((obj["id"], obj["_links"]))

        for table, obj in rows:
            if table == "episode":
                summary_id = obj["summary_memory_id"]
                if summary_id and summary_id in purged_ids:
                    # Issue #255: the summary row was purged away -- import the
                    # episode with the no-summary value instead of resurrecting
                    # the pointer (the legacy path's F12 dangling-pointer fix).
                    summary_id = ""
                if summary_id and conn.execute(
                    "SELECT 1 FROM memory WHERE id=?",
                    (summary_id,),
                ).fetchone() is None:
                    raise ValueError("episode summary reference disappeared during import")
                existing_episode = conn.execute(
                    "SELECT ended_at FROM episode WHERE id=?", (obj["id"],)
                ).fetchone()
                if existing_episode is None:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO episode "
                        "(id, namespace, started_at, ended_at, summary_memory_id, token_count) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (obj["id"], obj["namespace"], obj["started_at"],
                         obj["ended_at"], summary_id, obj["token_count"]),
                    )
                    if cur.rowcount:
                        _store_generation.bump_mutation_generation(conn)  # issue #474 census
                elif (trust_policy is None and not existing_episode["ended_at"]
                      and obj["ended_at"]):
                    conn.execute(
                        "UPDATE episode SET ended_at=?, token_count=?, summary_memory_id=? "
                        "WHERE id=? AND (ended_at IS NULL OR ended_at='')",
                        (obj["ended_at"], obj["token_count"], summary_id, obj["id"]),
                    )
                    if conn.execute("SELECT changes()").fetchone()[0]:
                        _store_generation.bump_mutation_generation(conn)  # issue #474 census
                        strict_episodes_closed += 1

        for table, obj in rows:
            if table == "episode_memory":
                if obj["memory_id"] in purged_ids:
                    continue  # issue #255: membership of a purged row is dropped
                if conn.execute(
                    "SELECT 1 FROM episode WHERE id=?", (obj["episode_id"],)
                ).fetchone() is None or conn.execute(
                    "SELECT 1 FROM memory WHERE id=?", (obj["memory_id"],)
                ).fetchone() is None:
                    raise ValueError("episode_memory reference disappeared during import")
                conn.execute(
                    "INSERT OR IGNORE INTO episode_memory "
                    "(episode_id, memory_id, added_at) VALUES (?, ?, ?)",
                    (obj["episode_id"], obj["memory_id"], obj.get("added_at", "")),
                )
                _store_generation.bump_mutation_generation(conn)  # issue #474 census

        # Issue #255: an evidence row whose only junctions point at a purged
        # memory would otherwise re-insert the purged row's excerpt text (the
        # excerpt frequently quotes tool-call input verbatim). Collect those
        # ids first and skip them in the apply loop below.
        purged_orphan_evidence = {
            obj["evidence_id"] for table, obj in rows
            if table == "memory_evidence" and obj["memory_id"] in purged_ids
        }
        for table, obj in rows:
            if table != "evidence" or obj["id"] in purged_evidence:
                continue
            if obj["id"] in purged_orphan_evidence:
                continue  # issue #255: excerpt of a purged memory stays gone
            existing = conn.execute(
                "SELECT session_id, lane, moment, kind, ts, hash, excerpt, "
                "ref_path, ref_offset FROM evidence WHERE id=?", (obj["id"],)
            ).fetchone()
            values = (
                obj["session_id"], obj["lane"], obj["moment"], obj["kind"],
                obj["ts"], obj["hash"], obj["excerpt"], obj["ref_path"],
                obj["ref_offset"],
            )
            if existing is not None and tuple(existing) != values:
                raise ValueError("existing evidence ID has different content")
            conn.execute(
                "INSERT OR IGNORE INTO evidence "
                "(id, session_id, lane, moment, kind, ts, hash, excerpt, ref_path, ref_offset) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (obj["id"], *values),
            )
            _store_generation.bump_mutation_generation(conn)  # issue #474 census

        if pending_links:
            from storelib.links import add_link
            strict_peer_ns = {}
            if trust_policy is not None:
                # Issue #282 final-critic F1: the strict lane (incl.
                # auto-strict) must clamp edge scores and gate endpoints
                # exactly like the legacy post-pass — lanes cannot differ.
                strict_peer_ns = {
                    r[0]: r[1] for r in conn.execute(
                        "SELECT id, namespace FROM memory").fetchall()}
            for src, entries in pending_links:
                if (trust_policy is not None
                        and not trust_policy.namespace_allowed(
                            strict_peer_ns.get(src))):
                    continue  # refused src: carriage died with its row
                for entry in entries:
                    if (trust_policy is not None
                            and entry["relation"] in {
                                "contradicts", "supports", "updates"
                            }
                            and (src not in strict_peer_authored
                                 or entry["dst"] not in strict_peer_authored)):
                        raise ValueError(
                            "authorship_refused: peer authority-bearing link "
                            f"{entry['relation']} targets a row the file did not author"
                        )
                    if entry["dst"] in purged_ids:
                        continue  # issue #255: link to a purged row is dropped
                    if (trust_policy is not None
                            and not trust_policy.namespace_allowed(
                                strict_peer_ns.get(entry["dst"]))):
                        continue  # peer edge into a refused namespace
                    _score = entry["score"]
                    if trust_policy is not None and _score is not None:
                        _score = min(_score, PEER_CONFIDENCE_CEILING)
                    add_link(
                        conn, src, entry["dst"], entry["relation"],
                        _score, created_at=entry["created_at"] or None,
                        _imported=tuple(sorted((src, entry["dst"]))) not in prior_pending,
                    )

        for table, obj in rows:
            if table == "episode_evidence":
                if (obj["evidence_id"] in purged_orphan_evidence
                        or obj["evidence_id"] in purged_evidence):
                    continue  # issue #255: junction for purged evidence is dropped
                parent = conn.execute(
                    "SELECT 1 FROM episode WHERE id=?", (obj["episode_id"],)
                ).fetchone()
                evidence = conn.execute(
                    "SELECT 1 FROM evidence WHERE id=?", (obj["evidence_id"],)
                ).fetchone()
                if parent is None or evidence is None:
                    raise ValueError("episode_evidence reference disappeared during import")
                conn.execute(
                    "INSERT OR IGNORE INTO episode_evidence "
                    "(episode_id, evidence_id) VALUES (?, ?)",
                    (obj["episode_id"], obj["evidence_id"]),
                )
                _store_generation.bump_mutation_generation(conn)  # issue #474 census
            elif table == "memory_evidence":
                if (obj["memory_id"] in purged_ids
                        or obj["evidence_id"] in purged_evidence):
                    continue  # issue #255/#256: evidence for a purged memory is dropped
                parent = conn.execute(
                    "SELECT 1 FROM memory WHERE id=?", (obj["memory_id"],)
                ).fetchone()
                evidence = conn.execute(
                    "SELECT 1 FROM evidence WHERE id=?", (obj["evidence_id"],)
                ).fetchone()
                if parent is None or evidence is None:
                    raise _missing_memory_evidence_endpoint(obj)
                conn.execute(
                    "INSERT OR IGNORE INTO memory_evidence "
                    "(memory_id, evidence_id) VALUES (?, ?)",
                    (obj["memory_id"], obj["evidence_id"]),
                )
                _store_generation.bump_mutation_generation(conn)  # issue #474 census
        # v15 (#173): apply the buffered memory_expiry records AFTER every
        # base memory row has landed, inside the SAME strict transaction — a
        # rejected apply (conflicting duplicate vs the store, non-state or
        # missing parent) raises and rolls back the FULL import, memory rows
        # and side rows together (AC6's no-partial-commit surface). A reordered
        # file whose expiry line preceded its parent still lands here (AC5).
        file_rows = {obj["id"]: obj for table, obj in rows if table == "memory"}
        for table, obj in rows:
            if table == "memory_expiry":
                if obj["memory_id"] in purged_ids:
                    # issue #255 (#173 PR-review F13): a purged id's side
                    # records drop silently, never a fatal import error —
                    # the same soft-drop every other child-record junction
                    # above applies.
                    expiry_purged_skipped += 1
                    continue
                expiry_outcome = (
                    _converge_expiry_record(conn, obj, file_rows.get(obj["memory_id"]))
                    if trust_policy is None else None)
                if expiry_outcome is None:
                    expiry_outcome = _apply_expiry_record(conn, obj)
                if expiry_outcome == "renewed":
                    strict_source_changes.append(obj["memory_id"])
                if expiry_outcome == "stale":
                    expiry_stale += 1
                elif expiry_outcome == "identical":
                    expiry_identical += 1
                else:
                    expiry_applied += 1
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise
    if strict_source_changes:
        if conn.in_transaction:
            # A caller's transaction is still open: reconciliation must wait
            # for its commit, so hand the ids back.
            if source_changes is not None:
                source_changes.extend(strict_source_changes)
        else:
            _reconcile_changed_sources(conn, strict_source_changes)
    for diagnostic in strict_diagnostics:
        sys.stderr.write(diagnostic)
    if strict_merge_count:
        print(f"[zmem] ingest-jsonl: merged {strict_merge_count} existing row(s) forward",
              file=sys.stderr)
    if strict_conflict_count:
        print(f"[zmem] ingest-jsonl: conflict_skipped={strict_conflict_count}",
              file=sys.stderr)
    if strict_episodes_closed:
        print(f"[zmem] ingest-jsonl: episodes_closed={strict_episodes_closed}",
              file=sys.stderr)
    if expiry_applied or expiry_identical or expiry_purged_skipped or expiry_stale:
        # stderr only: the stdout summary line keeps its byte contract.
        print(
            f"[zmem] ingest-jsonl: strict expiry_applied={expiry_applied} "
            f"identical={expiry_identical} purged_skipped={expiry_purged_skipped}"
            + (f" stale_skipped={expiry_stale}" if expiry_stale else ""),
            file=sys.stderr,
        )
    print(f"[zmem] ingest-jsonl: strict rows={len(rows)} evidence={len(evidence_ids)}")
    return 0


def _refuse_inside_transaction() -> int:
    """The ingest commands own their transactions.

    Inside a caller's transaction a strict import can only land as a savepoint,
    and a legacy row's merge is written without the commit its reconciliation
    waits for. In both lanes the rows whose installations must be reconciled
    would have to be handed back for a commit these commands never see. No
    production caller uses that shape, and dropping the ids there would leave
    installations on stale evidence, so the shape is refused before the file is
    read. `_strict_ingest_staged` itself still supports it for a caller that
    supplies `source_changes` and reconciles after its own commit.
    """
    print("[zmem] ingest-jsonl: refused: the connection is inside an open "
          "transaction; an import owns its transaction", file=sys.stderr)
    return 2


def cmd_ingest_jsonl_strict(
    conn: sqlite3.Connection,
    *,
    in_path: str,
    source_ref: str | None,
    allow_tombstones: bool = False,
    capture_mode: str | None = None,
    trust_policy=None,
) -> int:
    """All-or-nothing JSONL import for evidence transfers."""
    if trust_policy is not None:
        capture_mode = "auto"
    if conn.in_transaction:
        return _refuse_inside_transaction()
    try:
        spool, _ = _stage_sync_source(in_path, force_strict=True)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(
            f"[zmem] ingest-jsonl: cannot stage input: "
            f"{_sanitize_error_text(str(exc))}", file=sys.stderr,
        )
        return 2
    try:
        return _strict_ingest_staged(
            conn, spool, source_ref=source_ref,
            allow_tombstones=allow_tombstones, capture_mode=capture_mode,
            trust_policy=trust_policy,
        )
    except (StalePreparedEmbedding, VectorPreparationUnavailable):
        raise
    except _MemoryEvidenceEndpointMissing as exc:
        print(
            f"[zmem] ingest-jsonl: line {exc.lineno}: memory_evidence endpoint not found",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:
        print(
            f"[zmem] ingest-jsonl: strict import rejected: "
            f"{type(exc).__name__}: {_sanitize_error_text(str(exc))}",
            file=sys.stderr,
        )
        return 2
    finally:
        spool.close()


def cmd_ingest_jsonl(conn: sqlite3.Connection, *, in_path: str,
                     source_ref: str | None, allow_tombstones: bool = False,
                     capture_mode: str | None = None,
                     trust_policy=None) -> int:
    """Import a JSONL sync file written by export-jsonl.

    Legacy row-oriented input keeps its historical best-effort behavior:
    malformed or deduped rows are counted and skipped.  A staged input whose
    top-level records advertise the evidence-aware table format is dispatched
    to the strict all-or-nothing importer instead; ``--strict`` always forces
    that path.  Legacy mode returns a process exit code of 2 if `in_path`
    cannot be read or contains no data lines at all, and 0 otherwise
    (malformed/skipped/deduped rows do not fail the run -- they are tallied and
    reported in the summary line).  Strict mode instead returns 2 on any
    rejected record, rolls back the full import transaction, and emits no
    success summary.

    Legacy behavior: EVERY row is validated (_validate_sync_row) before it can
    touch the DB, and every row's application is individually guarded: one bad
    row is counted, reported with its line number, and the file keeps going.
    The legacy summary line always prints, so "the run finished" and "every
    row landed" are never confused for each other.  Strict rejection is the
    exception: it aborts and rolls back instead of continuing or printing that
    legacy summary.

    `allow_tombstones` controls whether an incoming row may kill a LIVE local
    row (see the --allow-tombstones flag help). Default off: a sync file is
    remote-authored data, and deleting local memory is the one irreversible
    thing it could ask for.

    Legacy behavior contains hostile input (nesting-bomb JSON, an oversized
    physical line, a bad encoding) per-row/per-file: it never aborts the whole
    run, and the summary line is always printed regardless of how many rows
    were rejected. A legacy row that raises mid-apply has any partial DB work
    rolled back via conn.rollback() before the file continues, so one row's
    failure between an INSERT and its own commit can never bleed into the next
    row's commit.  The strict staged path validates the complete input first
    and applies it atomically; a strict failure returns 2 with no success
    summary.
    """
    if trust_policy is not None:
        capture_mode = "auto"
    if conn.in_transaction:
        # Both lanes, before the file is read: see `_refuse_inside_transaction`.
        return _refuse_inside_transaction()
    try:
        staged_source, auto_strict = _stage_sync_source(in_path)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        print(f"[zmem] ingest-jsonl: cannot read {in_path}: {e}", file=sys.stderr)
        return 2
    if auto_strict:
        try:
            return _strict_ingest_staged(
                conn, staged_source, source_ref=source_ref,
                allow_tombstones=allow_tombstones,
                capture_mode=capture_mode,
                trust_policy=trust_policy,
            )
        except (StalePreparedEmbedding, VectorPreparationUnavailable):
            raise
        except _MemoryEvidenceEndpointMissing as e:
            print(
                f"[zmem] ingest-jsonl: line {e.lineno}: memory_evidence endpoint not found",
                file=sys.stderr,
            )
            return 2
        except Exception as e:
            print(
                f"[zmem] ingest-jsonl: strict import rejected: "
                f"{type(e).__name__}: {_sanitize_error_text(str(e))}",
                file=sys.stderr,
            )
            return 2
        finally:
            staged_source.close()
    # #347 pass A: pre-index every memory_expiry record so each live state
    # row can commit atomically WITH its first-in-file side record (the
    # pair-commit seam in _ingest_row). Ordered per-parent lists preserve
    # file order for the EOF gates (first applies, an identical repeat is
    # skipped, a conflicting repeat counts malformed). Best-effort by
    # contract: any read/parse failure here keeps the partial index and never
    # raises -- pass B re-parses and counts every line exactly as before, and
    # owns the documented decode/OS-error partial-progress semantics. Memory
    # stays O(E) (E = expiry records in the file), the same order the EOF
    # buffer holds today; the spool below is rewound explicitly for pass B.
    known_expiry: dict[str, list[tuple[int, dict]]] = {}
    # Line numbers of records CONSUMED by a pair commit (or its rollback) --
    # pass B's parse guard must not re-append them once the pairing has
    # popped them from the index (the guard runs AFTER the parent row for
    # memory-first wire order).
    consumed_expiry_lines: set[int] = set()
    # Every line number pass A indexed (any parent). The pass-B parse guard
    # is a SET membership test, not a per-parent linear scan: a hostile file
    # with N identical-expiry records for one id made the any() form
    # quadratic (feedback round: N=40000 -> 41s).
    indexed_expiry_lines: set[int] = set()
    # The file's applied rows that have an expiry record (issue #720).
    rows_with_expiry: dict[str, dict] = {}
    # v21 (issue #738): the pattern of each row, from pass A because the record
    # follows its row; then the rows that got theirs, and all records by line.
    path_patterns: dict[str, str] = {}
    rows_with_pattern: set[str] = set()
    pattern_lines: list[tuple[int, str]] = []
    prior_pending_links = set()
    has_authority = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='contradiction_authority'").fetchone() is not None
    _pre = io.TextIOWrapper(staged_source, encoding="utf-8",
                            errors="replace", newline="\n")
    try:
        _ln = 0
        while True:
            _line = _pre.readline(MAX_LINE_CHARS)
            if not _line:
                break
            _ln += 1
            if len(_line) >= MAX_LINE_CHARS and not _line.endswith("\n"):
                # Pass B's ambiguity shape: the line fills the read cap
                # without a terminator. B does ONE lookahead read and, when
                # that lookahead is "" (EOF right after the cap), treats the
                # line as a COMPLETE exactly-MAX line and processes it
                # normally; only a non-empty lookahead means genuinely
                # oversized (B rejects it malformed and drains starting from
                # that lookahead chunk). Mirror exactly -- the drain starts
                # FROM _first_rest (it may already contain the line's
                # terminating newline; draining past it would swallow the
                # NEXT line and desync every later lineno -- feedback-round
                # regression caught by ReviewR1OversizeNumberingTest).
                _first_rest = _pre.readline(MAX_LINE_CHARS)
                if _first_rest:
                    _chunk = _first_rest
                    while not (_chunk.endswith("\n")
                               or len(_chunk) < MAX_LINE_CHARS):
                        _chunk = _pre.readline(MAX_LINE_CHARS)
                    continue
                # else: "" -- EOF right after the cap: a complete
                # exactly-MAX line (B processes it via its lookahead==""
                # branch) -> fall through and index it.
            _s = _line.strip()
            if not _s:
                continue
            try:
                _o = json.loads(_s)
            except (ValueError, RecursionError):
                continue
            if (has_authority and isinstance(_o, dict)
                    and isinstance(_o.get("id"), str)
                    and isinstance(_o.get("links"), list)):
                for edge in _o["links"]:
                    if (not isinstance(edge, dict)
                            or edge.get("relation") != "contradicts"
                            or not isinstance(edge.get("dst"), str)):
                        continue
                    pair = tuple(sorted((_o["id"], edge["dst"])))
                    if conn.execute(
                            "SELECT 1 FROM contradiction_authority "
                            "WHERE a=? AND b=? AND state='pending'", pair).fetchone():
                        prior_pending_links.add(pair)
            if isinstance(_o, dict) and _o.get("kind") == "memory_expiry":
                try:
                    _rec = _validate_expiry_record(_o, _ln)
                except ValueError:
                    continue
                known_expiry.setdefault(_rec["memory_id"], []).append(
                    (_ln, _rec))
                indexed_expiry_lines.add(_ln)
            elif isinstance(_o, dict) and _o.get("kind") == "memory_path_pattern":
                try:
                    path_patterns.setdefault(*_validate_path_pattern_record(_o))
                except ValueError:
                    continue
    except (UnicodeDecodeError, OSError):
        pass
    finally:
        _pre.detach()
    staged_source.seek(0)
    f = io.TextIOWrapper(staged_source, encoding="utf-8", newline="\n")

    added = tombstoned = tombstones_refused = deduped = skipped = malformed = 0
    peer_type_refused = 0
    merge_stats = {"merged": 0, "conflict_skipped": 0}
    # #347: the expiry counters are hoisted out of the EOF phase so pair-time
    # applies count against the same totals (each consumed record counted
    # exactly once; the EOF phase never re-counts a consumed record).
    expiry_applied = expiry_malformed = expiry_skipped = 0
    deduped_ids: set = set()
    namespace_refused = trust_clamped = 0
    _peer_resolvable = None
    # Issue #282 review: the ids this import AUTHORED (memory rows that landed
    # in the store) — the authorship boundary for destructive/structural side
    # records, tracked in peer_ingest_state["landed"] and counted separately
    # from namespace_refused below (final-critic F4: an authorship refusal is
    # NOT a namespace refusal, and conflating them misreports the documented
    # counter).
    peer_ingest_state = {"landed": set()}
    authorship_refused = 0
    capture_refused = 0
    quarantined = 0
    dropped = 0
    quarantine_failed = 0
    links_added = links_skipped = 0
    first_refused_id = None
    saw_line = False
    decode_error = None
    # v11 (issue #61, sync): (src_id, validated_edges) per row carrying links.
    pending_links: list = []
    # v13 (issue #65, 10.7): episode records are applied AFTER every memory
    # row lands (dependency order: memory -> episode -> membership), never in
    # file order — a membership may precede its episode line in a
    # third-party file. Memberships referencing a missing local episode or
    # memory are counted malformed with a line number, never applied.
    pending_episodes: list = []
    pending_memberships: list = []
    # v15 (issue #173): memory_expiry records are BUFFERED and applied AFTER
    # every memory row lands, so file order cannot matter — a third-party file
    # may place the expiry line before its parent (AC5's reorder proxy). An
    # invalid record is counted malformed at parse time (per-line guard); a
    # store-time rejection (non-state/missing parent, conflicting duplicate) is
    # counted malformed at apply time without aborting the rest of the file —
    # legacy commits per record, so "no partial commit" is a strict-only
    # property (AC6 tests it under --strict).
    # #347: pending_expiry is replaced by the pass-A ordered index
    # (known_expiry) as the single pending representation -- nothing is
    # retained twice.
    try:
        # Stream the file line by line instead of reading it whole into
        # memory first -- a giant hostile file would otherwise exhaust RAM
        # before a single row is even validated. newline="\n" makes readline()
        # split on a bare "\n" ONLY -- NOT the universal-newline default and
        # NOT str.splitlines(), either of which also breaks on U+2028/U+2029/
        # U+0085 (and other Unicode line separators). This file's own writer
        # (export_jsonl) escapes those three inside string values, but a
        # third-party JSONL writer might not; splitlines() would then shatter
        # one JSON object across several bogus "lines". Splitting on a bare
        # "\n" treats every embedded separator as ordinary string content
        # instead. rstrip("\r\n") tolerates CRLF-terminated files (each
        # returned line keeps its "\n", and a CRLF line keeps the "\r" too
        # since "\r" is not a split point). readline(MAX_LINE_CHARS) below
        # additionally bounds how much of ONE physical line is ever buffered.
        # Pre-build a per-ingest exact-match dedup cache (ONE namespace scan
        # total) so the per-row exact-match fallback is O(1) instead of
        # re-scanning the whole namespace per row (O(n²) — #36 M9). The cache
        # is updated in-memory as each row is inserted, so in-batch duplicates
        # are caught too. It lives in memory only; a rollback discards it with
        # the transaction (it never persists).
        dedup_cache: dict = {}
        try:
            # Issue #376: each key maps to a BOUNDED ordered list of ids
            # (oldest first; FIFO-evicted past SUBJECT_MAX_EXACT_CANDIDATES),
            # so an exact-match hit can fall through a subject-incompatible
            # candidate to a compatible one (newest served first, matching
            # the pre-#376 last-inserted-wins empirics).
            from storelib.write import SUBJECT_MAX_EXACT_CANDIDATES as _CAP
            for r in conn.execute(
                "SELECT id, content, namespace FROM memory "
                "WHERE superseded_at IS NULL "
                # PR1: pointer rows never enter the exact-match cache —
                # a normal fact must not fold into a pointer row. The
                # cache-hit fetch in write._detect_duplicate re-checks the
                # prefix too (belt and braces for in-batch seeds).
                "AND (source_ref IS NULL OR source_ref NOT LIKE 'knowledge:%') "
                "ORDER BY rowid"
            ).fetchall():
                norm = _normalize_content(r["content"])
                if norm:
                    key = (r["namespace"], norm)
                    ids = dedup_cache.get(key)
                    if ids is None:
                        dedup_cache[key] = [r["id"]]
                    else:
                        # F-08: sliding window keeps the NEWEST _CAP ids
                        # (oldest-first order preserved) so both cache
                        # writers agree and newest rows stay fold targets.
                        if len(ids) >= _CAP:
                            del ids[0]
                        ids.append(r["id"])
        except Exception:
            # If the pre-scan fails (e.g. transient lock/IO error), pass None so
            # _detect_duplicate falls back to the original per-row namespace
            # scan. An EMPTY dict ({}) would be treated as AUTHORITATIVE ("no
            # duplicates exist") and silently disable exact-match dedup for the
            # whole ingest — None preserves correctness (#36 M9 final-critic).
            dedup_cache = None  # type: ignore[assignment]
        lineno = 0
        while True:
            # readline(MAX_LINE_CHARS) bounds how much of ONE physical line we
            # ever hold at once -- unlike `for line in f`, which buffers a
            # full physical line no matter how long it is. An empty return
            # here (as opposed to just "\n") means EOF.
            raw_line = f.readline(MAX_LINE_CHARS)
            if raw_line == "":
                break
            lineno += 1

            if len(raw_line) >= MAX_LINE_CHARS and not raw_line.endswith("\n"):
                # readline stopping at the cap without a trailing "\n" is
                # AMBIGUOUS: it could mean this physical line truly exceeds
                # MAX_LINE_CHARS (more of it still follows), or it could mean
                # the line is exactly MAX_LINE_CHARS chars and simply ends at
                # EOF with no trailing newline -- a perfectly valid final
                # line. One bounded lookahead read resolves it: "" means
                # nothing followed raw_line at all, so the line was complete
                # and just happened to land exactly on the cap -- fall
                # through and process it like any other line instead of
                # rejecting a well-formed final line as malformed.
                lookahead = f.readline(MAX_LINE_CHARS)
                if lookahead != "":
                    # There really is more of this physical line -- it is
                    # genuinely oversized. Reject it as malformed without
                    # ever accumulating it, then drain the rest (still
                    # bounded, chunk by chunk, starting from the lookahead
                    # chunk already read) so the NEXT read starts on the
                    # following line and lineno stays one-per-physical-line.
                    # Same as every other malformed line below: it had real
                    # content, so it counts toward "this file had data" even
                    # though the row itself is rejected -- a file consisting
                    # of nothing but one oversized line must not be reported
                    # as empty (exit 2) instead of malformed=1 (exit 0).
                    saw_line = True
                    print(f"[zmem] ingest-jsonl: malformed line {lineno}: line "
                          f"exceeds {MAX_LINE_CHARS} chars", file=sys.stderr)
                    malformed += 1
                    chunk = lookahead
                    while True:
                        # Stop draining once this physical line actually
                        # ends: either a newline was found, or we hit EOF (a
                        # short, non-full-cap chunk, possibly "", ends the
                        # line either way since no more cap-sized chunks can
                        # follow it).
                        if chunk.endswith("\n") or len(chunk) < MAX_LINE_CHARS:
                            break
                        chunk = f.readline(MAX_LINE_CHARS)
                    continue
                # else: lookahead == "" -- EOF right after raw_line, so the
                # line was complete at exactly MAX_LINE_CHARS chars. Fall
                # through to process raw_line normally below.

            line = raw_line.rstrip("\r\n").strip()
            if not line:
                continue
            saw_line = True
            try:
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    raise ValueError("line is not a JSON object")
                # v13 (issue #65, 10.7): kind discriminator. Absent kind (or
                # "memory") is the legacy row path; episode records validate
                # separately and apply in the post-pass.
                _kind = obj.get("kind", "memory")
                if _kind == "episode":
                    _validate_episode_row(obj, lineno)
                    # Issue #282: episodes carry their own namespace — gate
                    # them through the peer allow-list like memory rows.
                    if (trust_policy is not None
                            and not trust_policy.namespace_allowed(
                                obj.get("namespace"))):
                        namespace_refused += 1
                        continue
                    if trust_policy is not None:
                        # Final-critic F4: canonicalize the stored namespace
                        # (memory rows strip at validation; episodes did not,
                        # letting a padded value through the gate).
                        obj["namespace"] = obj.get("namespace", "").strip()
                    pending_episodes.append((lineno, obj))
                    continue
                if _kind == "episode_memory":
                    _validate_membership_row(obj, lineno)
                    pending_memberships.append((lineno, obj))
                    continue
                if _kind == "memory_expiry":
                    # v15 (issue #173): validate now (per-line guard counts a
                    # bad record malformed), apply later (the pass-A ordered
                    # index owns the record; pass B only validates).
                    _rec_b = _validate_expiry_record(obj, lineno)
                    _lst = known_expiry.setdefault(_rec_b["memory_id"], [])
                    if (lineno not in consumed_expiry_lines
                            and lineno not in indexed_expiry_lines):
                        # Pass A could not have missed a line pass B parses
                        # (pass A decodes with errors=replace, a superset);
                        # this guard keeps that invariant structural. A
                        # line already consumed by a pair commit stays out.
                        _lst.append((lineno, _rec_b))
                    continue
                if _kind == "memory_path_pattern":
                    _mid, _pattern = _validate_path_pattern_record(obj)
                    if path_patterns.get(_mid) != _pattern:
                        raise ValueError(
                            "memory_path_pattern conflicts with another record")
                    pattern_lines.append((lineno, _mid))
                    continue
                if _kind != "memory":
                    raise ValueError(f"unknown kind {_kind!r}")
                obj = _validate_sync_row(obj, lineno)
                if obj["id"] in path_patterns:
                    obj["path_pattern"] = path_patterns[obj["id"]]
                    rows_with_pattern.add(obj["id"])
            except Exception as e:
                # Broad on purpose: a per-line parse guard must never let hostile
                # input abort the whole file. A pathologically deeply nested JSON
                # value (a "nesting bomb") raises RecursionError from json.loads,
                # which is not a subclass of ValueError/JSONDecodeError and would
                # otherwise escape this guard, unwind past the per-row try/except
                # below, and kill the run mid-file with no summary line. Malformed
                # counting/reporting stays identical for every exception type.
                print(f"[zmem] ingest-jsonl: malformed line {lineno}: "
                      f"{_sanitize_error_text(str(e))}", file=sys.stderr)
                malformed += 1
                continue

            if trust_policy is not None and obj.get("type") == "event":
                peer_type_refused += 1
                continue
            if trust_policy is not None:
                # Issue #282: the namespace allow-list rejects (never clamps)
                # and the row's links carriage dies with the row.
                if not trust_policy.namespace_allowed(obj.get("namespace")):
                    namespace_refused += 1
                    continue
                # F7: a peer is not authoritative over tombstone-shaped
                # history either — drop superseded rows uniformly.
                if obj.get("superseded_at"):
                    # Issue #282 review blocker: folding these into generic
                    # `skipped` erased the tombstones_refused authority-probe
                    # signal docs/CLOUD.md tells operators to watch.
                    tombstones_refused += 1
                    if first_refused_id is None:
                        first_refused_id = obj["id"]
                    continue
                # F15: warn on the ORIGINAL row-carried ref (PRR-004 mirror)
                # BEFORE any peer stamp could mask it; with --source-ref the
                # caller override below carries the same warn first.
                if not source_ref:
                    warn_reserved_source_ref(obj.get("source_ref"))
            # Issue #378 ADV5: keep the ORIGINAL row-carried ref for the
            # peer-mode capture scan below — the caller --source-ref override
            # (applied next) must never mask what the row itself claims as
            # its origin. The strict lane already evaluates the original
            # (final-critic F3: a stamp must never mask a refusal); this
            # brings the legacy lane to the same rule.
            _row_ref_original = obj.get("source_ref")
            if source_ref:
                # --source-ref attributes this whole import batch to one place of
                # origin, overriding whatever source_ref the row carried in --
                # the original almost always points at a path that does not
                # exist on this machine.
                # PRR-004: warn on the row's ORIGINAL ref before the override
                # replaces it, or a reserved row-carried ref is lost silently.
                warn_reserved_source_ref(obj.get("source_ref"))
                obj["source_ref"] = source_ref
            if trust_policy is not None:
                if _peer_resolvable is None:
                    # F22: ids whose CURRENT namespace sits inside the
                    # allow-list (lineage pointers may only reference these).
                    # Issue #378 ADV1/ADV2: the set is MUTABLE — rows this
                    # file LANDS are added at the landed-outcome branch below
                    # (their namespaces were allow-list-gated above), so a
                    # row landing EARLIER in the file is resolvable for later
                    # rows' update_of/merged_from. PR #393 review V8: this
                    # rule is deliberately ORDER-DEPENDENT and is NOT the
                    # strict lane's authored union — a pointer to a row that
                    # lands LATER in the file (a forward reference) resolves
                    # in the strict lane but is cleared here, and self/cycle
                    # pointers are cleared in both lanes (the strict lane
                    # clears them explicitly above). Disclosed residual; the
                    # frozen AC2 contract covers earlier-in-file targets.
                    _peer_resolvable = set(
                        r[0] for r in conn.execute(
                            "SELECT id, namespace FROM memory"
                        ).fetchall()
                        if trust_policy.namespace_allowed(r[1]))
                # F15: evaluate the capture policy on the ORIGINAL values so
                # the peer stamp can never mask a refusal, mirroring
                # _ingest_row's quarantine contract (the ledger entry keeps
                # the PRE-policy row — the original is what was refused).
                # Issue #282 review blocker: _ingest_row applies the capture
                # policy ONLY to genuinely new rows (its local-existence AND
                # purged-id short-circuits run first), so evaluating here for
                # an already-present or purged id quarantined a no-op and
                # appended a duplicate ledger line on EVERY replay (review
                # probe: 1->2->3). Mirroring only half of the short-circuit
                # left the purged-id corner growing the ledger while the
                # authoritative path reported purged_denied and wrote
                # nothing (final-critic F2).
                _existing_row = conn.execute(
                    "SELECT 1 FROM memory WHERE id=?", (obj["id"],)).fetchone()
                try:
                    if _existing_row is None and not _is_purged(conn, obj["id"]):
                        apply_capture_policy(
                            content=obj.get("content") or "",
                            source_ref=_row_ref_original or "",
                            tags=obj.get("tags") or "",
                            capture_mode=capture_mode,
                        )
                except CapturePolicyRefusal as exc:
                    if (exc.reason in QUARANTINE_REASONS
                            and _normalize_capture_mode(capture_mode) == "auto"):
                        # Preserve safe quarantine records, sanitizing every
                        # field and dropping any unredactable peer payload.
                        obj["source_ref"] = _row_ref_original or ""
                        try:
                            target = quarantine_import_row(
                                os.path.dirname(STORE_PATH), obj,
                                reason=exc.reason, peer_import=True)
                        except OSError:
                            quarantine_failed += 1
                        else:
                            if target is None:
                                dropped += 1
                            else:
                                quarantined += 1
                    else:
                        capture_refused += 1
                    continue
                # Issue #282 review blocker: a peer row must not fold into
                # a pre-existing LOCAL keeper — the merge READS the keeper
                # and WRITES to it (max-confidence lift, tag union,
                # retrieval_count bump), and no field clamp can undo those.
                # Authorship, not namespace, is the boundary.
                obj["_peer_no_dedup"] = True
                if apply_trust_policy(obj, trust_policy,
                                      caller_source_ref=source_ref,
                                      resolvable_ids=_peer_resolvable):
                    trust_clamped += 1

            # #347: a LIVE state row pairs with its first-in-file side
            # record. History rows (superseded_at set) never pair -- their
            # records stay for the EOF gates exactly as before. The record is
            # consumed only on a successful live insert.
            _pair = None
            _pair_lineno = None
            _pair_out: dict = {}
            if (known_expiry and obj.get("type") == "state"
                    and not obj.get("superseded_at")):
                _plst = known_expiry.get(obj["id"])
                if _plst:
                    _pair = _plst[0][1]
                    _pair_lineno = _plst[0][0]
            try:
                outcome = _ingest_row(conn, obj, allow_tombstones=allow_tombstones,
                                      capture_mode=capture_mode,
                                      dedup_cache=dedup_cache,
                                      pair_expiry=_pair,
                                      pair_outcome=_pair_out,
                                      merge_existing=True,
                                      peer_import=trust_policy is not None,
                                      merge_stats=merge_stats)
            except (StalePreparedEmbedding, VectorPreparationUnavailable):
                # Retryable inference failures do not make the input malformed.
                raise
            except Exception as e:
                # A row that raises mid-apply must not abort the file and silently
                # drop every row after it. Roll back first: _ingest_row commits at
                # each of its return paths, so an exception between an INSERT and
                # its commit would otherwise leave a partial write open for the
                # NEXT row's commit to land.
                try:
                    conn.rollback()
                except Exception:
                    pass
                print(f"[zmem] ingest-jsonl: malformed line {lineno}: could not apply row: "
                      f"{type(e).__name__}: {_sanitize_error_text(str(e))}", file=sys.stderr)
                malformed += 1
                if _pair is not None:
                    # #347: the pair rolled back together with its row.
                    # Consume the record and mirror the EOF leg's accounting
                    # exactly once, attributed to the EXPIRY record's line --
                    # the EOF phase never sees it again.
                    consumed_expiry_lines.add(_pair_lineno)
                    known_expiry[obj["id"]].pop(0)
                    print(f"[zmem] ingest-jsonl: malformed line {_pair_lineno}: "
                          f"paired memory_expiry record rolled back with its "
                          f"row", file=sys.stderr)
                    expiry_malformed += 1
                    malformed += 1
                continue

            if obj["id"] in known_expiry and outcome in ("added", "skipped"):
                rows_with_expiry[obj["id"]] = obj
            if _pair is not None and (
                    (outcome == "added" and not obj.get("superseded_at")
                     and _pair_out.get("identical") is not None)
                    or _pair_out.get("renewed")):
                # The pair applied (or was an identical no-op, or renewed the
                # expired keeper of a fold) inside the row's transaction.
                # Mark the line consumed so pass B's guard (which runs AFTER this for memory-first order)
                # cannot re-append it. identical is None only on the
                # degraded/conflict paths, where the record stays in the
                # index for the EOF gates.
                consumed_expiry_lines.add(_pair_lineno)
                known_expiry[obj["id"]].pop(0)
                if _pair_out.get("identical"):
                    expiry_skipped += 1
                else:
                    expiry_applied += 1
            if outcome == "added":
                added += 1
                if trust_policy is not None:
                    # Authorship record for the side-record gates below: a peer
                    # is never authoritative over a row it did not author.
                    peer_ingest_state["landed"].add(obj["id"])
                    # Issue #378 ADV1/ADV2: a landed row becomes RESOLVABLE
                    # for later rows in this same file (its namespace passed
                    # the allow-list gate at the top of the peer block).
                    _peer_resolvable.add(obj["id"])
            elif outcome == "tombstoned":
                tombstoned += 1
            elif outcome == "tombstone_refused":
                tombstones_refused += 1
                if first_refused_id is None:
                    first_refused_id = obj["id"]
            elif outcome == "capture_refused":
                capture_refused += 1
            elif outcome == "quarantined":
                quarantined += 1
            elif outcome == "dropped":
                dropped += 1
            elif outcome == "quarantine_failed":
                quarantine_failed += 1
            elif outcome == "deduped":
                deduped += 1
                deduped_ids.add(obj["id"])
            else:
                skipped += 1
            # v11 (issue #61, sync): collect the row's validated outgoing
            # edges for the post-row pass (an edge may reference an endpoint
            # later in the file, so links can never be applied per-row).
            # Collected on EVERY outcome — a deduped/skipped row's id never
            # lands locally, and the post-pass existence check skips its
            # edges (counted, reported) rather than failing the file.
            row_links = obj.get("_links")
            # Issue #282 F14: peer mode collects edges ONLY from rows that
            # actually landed this run (skipped/refused/deduped ids never
            # exist locally, and an id-collision row must not graft the
            # victim's edges). Issue #378: the admission rule is the shared
            # _peer_link_outcome_admitted predicate (both lanes route
            # through it). Authoritative mode keeps the historical
            # collect-on-every-outcome semantics byte-identically.
            if row_links and (trust_policy is None
                              or _peer_link_outcome_admitted(outcome)):
                pending_links.append((obj["id"], row_links))
    except (UnicodeDecodeError, OSError) as e:
        # Invalid UTF-8 can now surface mid-iteration (streaming, not a single
        # up-front read_text()) -- that's the UnicodeDecodeError case. OSError
        # covers a read failing mid-file for reasons that have nothing to do
        # with content: disk error, or the file getting truncated/replaced out
        # from under us while we're still reading it. Either way, record it
        # and fall through to the summary -- rows already applied before the
        # failure still count -- then exit 2, same as an unreadable file.
        decode_error = e
    finally:
        f.close()
    # #347 review round 1 (MAJOR) + round 2: the partial-progress boundary
    # for the EOF phase is drawn AT the decode failure -- nothing read
    # after it applies there. The pass-A index is errors=replace (a
    # superset of what strict pass B parsed), so its tail beyond the
    # failure point holds records pass B never read. DELIBERATE
    # EXCEPTION, disclosed (r2): the PAIR path may still pair a
    # pre-failure live state row with a record indexed after the failure
    # point -- _validate_expiry_record rebuilds the record from three
    # ASCII-only shape-validated fields (replacement characters cannot
    # ride through), the pair commits inside the row's own transaction,
    # and the resulting store keeps the row+record invariant that base
    # behavior VIOLATED in this corner (base landed the row bare and
    # never buffered the record). Pinned by the ReviewR2 driver legs.
    _last_parsed_lineno = 0 if decode_error is None else lineno

    if decode_error is not None:
        print(f"[zmem] ingest-jsonl: cannot read {in_path}: {decode_error}", file=sys.stderr)
    elif not saw_line:
        print(f"[zmem] ingest-jsonl: {in_path} is empty -- nothing to ingest", file=sys.stderr)
        return 2

    if tombstones_refused:
        # ONE note, not one per row: a hostile or corrupt file could otherwise
        # bury every other warning under thousands of lines.
        print(f"[zmem] ingest-jsonl: refused {tombstones_refused} tombstone(s) against "
              f"LIVE local row(s) (first id: {first_refused_id}); those rows are "
              f"untouched. Re-run with --allow-tombstones ONLY if this file is your "
              f"own store's export, not a remote/cloud outbox.", file=sys.stderr)

    if capture_refused:
        # Rows refused by the capture policy in this non-quarantined counter:
        # reviewed-mode raises of every refusal shape (secret-like source_ref,
        # unredactable content/tags, unsafe source path). NOT written. One
        # summary note, not per-row, for the same noise-suppression reason as
        # tombstones_refused.
        print(f"[zmem] ingest-jsonl: refused {capture_refused} row(s) under the "
              f"capture policy in 'reviewed' mode (secret-like source_ref, "
              f"unredactable content, or unsafe source path); those rows are "
              f"NOT stored. Re-ingest with --capture-mode manual only "
              f"if you have verified the rows are safe.", file=sys.stderr)

    if quarantined:
        # Issue #180: whole-row auto-mode refusals recorded in the quarantine
        # JSONL (one line per row under <data>/quarantine/) — durable, not a
        # silent drop. One summary note, same noise policy as above.
        print(f"[zmem] ingest-jsonl: quarantined {quarantined} row(s) under the "
              f"capture policy (auto mode); quarantine records are stored under "
              f"the store's quarantine/ directory for operator review.", file=sys.stderr)

    if dropped:
        print(f"[zmem] ingest-jsonl: dropped {dropped} peer row(s) under the capture policy",
              file=sys.stderr)

    if quarantine_failed:
        print(f"[zmem] ingest-jsonl: quarantine write FAILED for "
              f"{quarantine_failed} row(s); the summary above still counts them, "
              f"no store row was written for them, and this run exits nonzero.",
              file=sys.stderr)

    # v11 (issue #61, sync): apply collected link edges AFTER every row has
    # landed (endpoints may appear anywhere in the file). Each edge is
    # re-inserted as the SINGLE directed row it was exported as — symmetric
    # pairs arrive as two rows (one per endpoint), so the table restores
    # exactly, and created_at is preserved for byte-identical re-export. No
    # trust deltas here, ever: the exported trust_score was restored verbatim
    # with its row, and re-applying event history would double-count it
    # (also what keeps re-ingest of the same file an exact no-op).
    if pending_links:
        from storelib.links import add_link
        known = {r[0] for r in conn.execute("SELECT id FROM memory").fetchall()}
        peer_ns = {}
        if trust_policy is not None:
            # Issue #282 F14: a peer edge may only land between rows inside
            # the allow-list; edge scores clamp to the peer ceiling.
            peer_ns = {
                r[0]: r[1] for r in conn.execute(
                    "SELECT id, namespace FROM memory").fetchall()}
        for src, entries in pending_links:
            if src not in known:
                links_skipped += len(entries)
                continue
            if trust_policy is not None and not trust_policy.namespace_allowed(
                    peer_ns.get(src)):
                links_skipped += len(entries)
                continue
            for e in entries:
                if (trust_policy is not None
                        and e["relation"] in {"contradicts", "supports", "updates"}
                        and (src not in peer_ingest_state["landed"]
                             or e["dst"] not in peer_ingest_state["landed"])):
                    authorship_refused += 1
                    print(
                        f"[zmem] ingest-jsonl: refused peer {e['relation']} link "
                        f"{src} -> {e['dst']}: the peer file did not author both endpoints",
                        file=sys.stderr,
                    )
                    continue
                if e["dst"] not in known:
                    links_skipped += 1
                    continue
                if trust_policy is not None and not trust_policy.namespace_allowed(
                        peer_ns.get(e["dst"])):
                    links_skipped += 1
                    continue
                _score = e["score"]
                if trust_policy is not None and _score is not None:
                    _score = min(_score, PEER_CONFIDENCE_CEILING)
                try:
                    if add_link(
                        conn, src, e["dst"], e["relation"], _score,
                        created_at=e["created_at"] or None,
                        _imported=tuple(sorted((src, e["dst"]))) not in prior_pending_links,
                    ):
                        links_added += 1
                except ValueError:
                    links_skipped += 1
        # PRR-005 (swarm PR review): every other commit site in this file
        # goes through _commit's busy_retry — a raw conn.commit() here let a
        # transient SQLITE_BUSY raise past the summary line and drop the
        # run's collected links.
        _commit(conn)

    # v13 (issue #65, 10.7): apply episode records in dependency order AFTER
    # every memory row has landed. Episodes are skip-if-exists by id (the
    # memory-row idempotency primitive); memberships INSERT OR IGNORE on the
    # composite PK so re-ingesting the same file is an exact no-op.
    episodes_added = episodes_skipped = episode_malformed = episodes_closed = 0
    if pending_episodes or pending_memberships:
        try:
            for lineno, e in pending_episodes:
                # Issue #282 final-critic F10 (plan F22): a peer's episode
                # summary pointer is a lineage claim — clear it when the
                # target's resolved namespace is outside the allow-list.
                if trust_policy is not None:
                    sid = e.get("summary_memory_id") or ""
                    if sid:
                        trow = conn.execute(
                            "SELECT namespace FROM memory WHERE id=?",
                            (sid,)).fetchone()
                        if (trow is None
                                or not trust_policy.namespace_allowed(trow[0])):
                            e["summary_memory_id"] = ""
                existing_episode = conn.execute(
                    "SELECT ended_at FROM episode WHERE id=?", (e["id"],)
                ).fetchone()
                if existing_episode:
                    if (trust_policy is None and not existing_episode["ended_at"]
                            and e.get("ended_at")):
                        sid = e.get("summary_memory_id") or ""
                        if sid and conn.execute(
                            "SELECT 1 FROM memory WHERE id=?", (sid,)
                        ).fetchone() is None:
                            sid = ""
                        conn.execute(
                            "UPDATE episode SET ended_at=?, token_count=?, summary_memory_id=? "
                            "WHERE id=? AND (ended_at IS NULL OR ended_at='')",
                            (e["ended_at"], e["token_count"], sid, e["id"]),
                        )
                        if conn.execute("SELECT changes()").fetchone()[0]:
                            _store_generation.bump_mutation_generation(conn)  # issue #474 census
                            episodes_closed += 1
                    episodes_skipped += 1
                    continue
                conn.execute(
                    "INSERT INTO episode (id, namespace, started_at, ended_at, "
                    "summary_memory_id, token_count) VALUES (?,?,?,?,?,?)",
                    (e["id"], e["namespace"], e["started_at"], e["ended_at"],
                     e["summary_memory_id"], e["token_count"]),
                )
                _store_generation.bump_mutation_generation(conn)  # issue #474 census
                episodes_added += 1
            known_eps = {r[0] for r in conn.execute("SELECT id FROM episode")}
            known_mem = {r[0] for r in conn.execute("SELECT id FROM memory")}
            for lineno, m in pending_memberships:
                if trust_policy is not None:
                    # Issue #282 F12: BOTH endpoints' resolved namespaces
                    # must sit inside the allow-list (absent parents keep
                    # the existing malformed accounting below).
                    ok = True
                    for tid, known in ((m["episode_id"], known_eps),
                                       (m["memory_id"], known_mem)):
                        if tid not in known:
                            ok = None
                            break
                        row_ns = conn.execute(
                            "SELECT namespace FROM memory WHERE id=?"
                            if known is known_mem
                            else "SELECT namespace FROM episode WHERE id=?",
                            (tid,)).fetchone()
                        if row_ns is None or not trust_policy.namespace_allowed(
                                row_ns[0]):
                            ok = False
                            break
                    if ok is False:
                        namespace_refused += 1
                        continue
                    if ok is None:
                        pass  # absent endpoint: existing malformed path below
                if m["episode_id"] not in known_eps or m["memory_id"] not in known_mem:
                    print(f"[zmem] ingest-jsonl: malformed line {lineno}: "
                          "episode_memory references an episode or memory "
                          "not present locally (or earlier in this file); "
                          "membership not applied", file=sys.stderr)
                    episode_malformed += 1
                    malformed += 1
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO episode_memory "
                    "(episode_id, memory_id, added_at) VALUES (?,?,?)",
                    (m["episode_id"], m["memory_id"], m["added_at"]),
                )
                _store_generation.bump_mutation_generation(conn)  # issue #474 census
            # F12 (ingest side): never keep a summary_memory_id that does not
            # resolve locally, regardless of what the file said.
            conn.execute(
                "UPDATE episode SET summary_memory_id='' "
                "WHERE summary_memory_id!='' AND summary_memory_id NOT IN "
                "(SELECT id FROM memory)"
            )
            _store_generation.bump_mutation_generation(conn)  # issue #474 census
            _commit(conn)
        except sqlite3.OperationalError as e:
            # episode tables absent (pre-v13 store never migrated): every
            # episode record in the file is counted malformed, reported once.
            print(f"[zmem] ingest-jsonl: episode records skipped — episode "
                  f"tables unavailable ({_sanitize_error_text(str(e))}); "
                  "re-ingest after a writable open migrates this store to v13",
                  file=sys.stderr)
            malformed += len(pending_episodes) + len(pending_memberships)

    for lineno, _mid in pattern_lines:
        if _mid not in rows_with_pattern:
            print(f"[zmem] ingest-jsonl: malformed line {lineno}: "
                  "memory_path_pattern references a memory that is not in the file",
                  file=sys.stderr)
            malformed += 1

    # v15 (issue #173), #347: apply every REMAINING memory_expiry record
    # after all memory rows landed — records consumed by a pair commit are
    # already applied; duplicates/conflicts behind a consumed first, and
    # records whose parent never inserted this run (absent, malformed,
    # duplicate-skipped, non-state, or tombstoned-history), keep today's
    # buffered semantics: first applies, an identical repeat is skipped, a
    # conflicting duplicate counts malformed, and file order decides which
    # record is "first" (global order, via the line numbers).
    _remaining_expiry = sorted(
        [(ln, rec) for _lst in known_expiry.values() for (ln, rec) in _lst
         if decode_error is None or ln <= _last_parsed_lineno],
        key=lambda pair: pair[0])
    if _remaining_expiry:
        try:
            for lineno, e in _remaining_expiry:
                if trust_policy is not None:
                    # Issue #282 review blocker: a namespace gate alone let a
                    # peer retire a PRE-EXISTING LOCAL state row — an
                    # allow-listed namespace necessarily holds local rows, so
                    # namespace permission is NOT the boundary. A peer is
                    # never authoritative over a row it did not author.
                    if (e["memory_id"] not in peer_ingest_state["landed"]
                            and not _expiry_record_is_identical(conn, e)):
                        # Counted separately from namespace_refused: the row's
                        # namespace was allowed, this import simply did not
                        # author the parent (final-critic F4). An expiry
                        # identical to the stored one is a no-op, not a
                        # mutation, so it passes to the idempotent path below —
                        # the strict lane's identical-only tolerance (F1),
                        # applied here so both lanes replay alike.
                        authorship_refused += 1
                        continue
                if e["memory_id"] in deduped_ids:
                    # #173 PR-review F29: the parent folded into an existing
                    # keeper (benign dedup), so its incoming id never landed
                    # and this side record cannot apply — counted skipped,
                    # never malformed. A record that renewed an expired keeper
                    # was consumed with its row and is not here.
                    expiry_skipped += 1
                    continue
                try:
                    expiry_outcome = (
                        _converge_expiry_record(
                            conn, e, rows_with_expiry.get(e["memory_id"]))
                        if trust_policy is None else None)
                    if expiry_outcome is None:
                        expiry_outcome = _apply_expiry_record(conn, e)
                    if expiry_outcome in ("identical", "stale"):
                        expiry_skipped += 1
                    else:
                        expiry_applied += 1
                        _commit(conn)
                        if expiry_outcome == "renewed":
                            _reconcile_changed_sources(conn, (e["memory_id"],))
                except ValueError as exc:
                    print(f"[zmem] ingest-jsonl: malformed line {lineno}: "
                          f"{_sanitize_error_text(str(exc))}", file=sys.stderr)
                    expiry_malformed += 1
                    malformed += 1
        except sqlite3.OperationalError as e:
            # memory_expiry absent (pre-v15 store never migrated): every
            # expiry record in the file is counted malformed, reported once.
            print(f"[zmem] ingest-jsonl: memory_expiry records skipped — "
                  f"side table unavailable ({_sanitize_error_text(str(e))}); "
                  "re-ingest after a writable open migrates this store to v15",
                  file=sys.stderr)
            malformed += len(_remaining_expiry)
            expiry_malformed += len(_remaining_expiry)

    if merge_stats["merged"]:
        print(f"[zmem] ingest-jsonl: merged {merge_stats['merged']} existing row(s) forward",
              file=sys.stderr)
    if merge_stats["conflict_skipped"]:
        print(f"[zmem] ingest-jsonl: conflict_skipped={merge_stats['conflict_skipped']}",
              file=sys.stderr)
    if episodes_closed:
        print(f"[zmem] ingest-jsonl: episodes_closed={episodes_closed}", file=sys.stderr)
    print(f"[zmem] ingest-jsonl: added={added} tombstoned={tombstoned} "
          f"tombstones_refused={tombstones_refused} capture_refused={capture_refused} "
          f"quarantined={quarantined} quarantine_failed={quarantine_failed} "
          f"deduped={deduped} skipped={skipped} malformed={malformed} "
          f"links_added={links_added} links_skipped={links_skipped} "
          f"episodes_added={episodes_added} episodes_skipped={episodes_skipped} "
          f"expiry_applied={expiry_applied} expiry_malformed={expiry_malformed} "
          f"expiry_skipped={expiry_skipped}"
          + (f" namespace_refused={namespace_refused} "
             f"authorship_refused={authorship_refused} "
             f"trust_clamped={trust_clamped}"
             if trust_policy is not None else "")
          + (f" dropped={dropped} peer_type_refused={peer_type_refused}"
             if trust_policy is not None else ""))
    if decode_error is not None:
        return 2
    # Issue #180: a quarantine write failure is a fail-closed outcome — the
    # summary has printed, but the run must not report success.
    return 1 if quarantine_failed else 0
