"""purge --id: durable, byte-level removal of a memory's content (issue #255).

Every other "delete" in zmem is tombstone-and-hide (``supersede_memory``):
the row, its FTS terms, its side-table rows, derived copies and the ledger
files keep the plaintext. ``purge`` is the operator primitive that actually
removes content:

  * resolve the target plus its verified ``update_of`` predecessor chain;
  * delete the ``memory`` rows and every id-keyed side-table row;
  * rewrite, delete, or refuse derived copies that carry the text verbatim
    (consolidation keepers, belief heads, extractive episode summaries),
    re-linking entities for rewritten keepers in the same transaction;
  * compact the store (FTS ``'optimize'``, ``VACUUM``, WAL checkpoint) under
    the full maintenance lock ladder and byte-verify the result, failing
    loudly on any residue;
  * scrub the ids and any needle-bearing entries from the ``<data>/ops``
    delivery-ledger surfaces (``*.ledger`` plus the issue-#252 JSONL
    segments ``*.ledger.seg.*``);
  * record the ids in the ``purged_id`` deny-list so ``ingest-jsonl`` cannot
    re-insert them from a peer export;
  * optionally rewrite (never delete or truncate) backup snapshots, including
    ``prerestore-*``, via ``--scrub-backups``.

Purge takes ids ONLY. Never pass secret text on a command line in a hooked
session: the host evidence writer records tool-call input into
``evidence.excerpt`` and would re-insert the fragment (issue #255, claim 14).
"""

from __future__ import annotations

import bisect
import contextlib
import hashlib
import itertools
import json
import fnmatch
import functools
import os
import re
import sqlite3
# Issue #253: shared by the ledger and tasktext scrubs below (both must
# reach it whether or not a sibling branch ran first).
from storelib.delivery_ledger import _atomic_write_json
import sys
import unicodedata
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from storelib.schema import (
    _acquire_schema_lock_with_liveness,
    STORE_PATH,
    SCHEMA_LOCK_POLL_SECONDS,
    SCHEMA_LOCK_STALE_SECONDS,
    SCHEMA_LOCK_WAIT_SECONDS,
    _acquire_maintenance_lock_with_liveness,
    _clear_content_norm_dirty,
    _cleanup_stale_writer_leases,
    _normalize_content,
    _load_vec,
    _release_named_lock,
    _restore_stash_dirs,
    _strict_acquire_lock,
    _wait_for_open_connections,
    now_iso,
)
from storelib.backup import (
    BACKUP_LOCK_STALE_SECONDS,
    CONSOLIDATE_LOCK_STALE_SECONDS,
    _acquire_lock,
    _esc,
    _release_lock,
)
from storelib import generation as _store_generation

# Tokens shorter than this are ignored when deciding whether a derived row
# still quotes the purged text and when computing byte-verify needles: short
# tokens ("deploy", "token") are shared vocabulary that must not flag
# unrelated rows, while FTS-term residue of a secret is what the scan hunts.
_MIN_TOKEN_LEN = 8

# Side tables whose rows name a deleted memory id in a plain column. Every
# delete is guarded by a sqlite_master probe: old snapshots (and stores
# created before a table existed) legitimately lack some of them.
_ID_SIDE_TABLES = (
    ("memory_link", "src_id"),
    ("memory_link", "dst_id"),
    ("contradiction_authority", "a"),
    ("contradiction_authority", "b"),
    ("memory_entity", "memory_id"),
    ("episode_memory", "memory_id"),
    ("memory_evidence", "memory_id"),
    ("belief_head_source", "source_id"),
    ("belief_head_evidence", "source_id"),
    # v18 (#178): occurrence time for `event` rows, keyed by memory_id.
    ("memory_occurrence", "memory_id"),
    # v15 (#173): injection-expiry metadata, keyed by memory_id. A purged (or
    # capture-refused staged) memory row would otherwise leave a dangling
    # memory_expiry row -- invisible to every recall lane because the parent
    # is gone, but still exported and re-validated against a re-created id.
    # Both consumers of this tuple guard on _table_exists, so a pre-v15
    # store is unaffected.
    ("memory_expiry", "memory_id"),
)

RETRACTED_META_PREFIX = "belief_retracted:"


def _tokens(text: str) -> set[str]:
    """Whitespace tokens of ``text`` worth treating as content fingerprints."""
    return {
        t for t in re.split(r"\s+", (text or "").lower())
        if len(t) >= _MIN_TOKEN_LEN
    }


def _ascii_fold(text: str) -> str:
    """bytes.lower()-equivalent fold for str (ASCII A-Z only), so a folded
    string encodes to exactly what folding its UTF-8 bytes would produce.
    Non-ASCII characters are kept verbatim: a needle must match the
    original-case bytes, which an ASCII-only byte fold never rewrites
    (review F-266-8: str.lower on the needle + bytes.lower on the file
    could never meet for 'Ü' — exit 0 while the text remained)."""
    return "".join(
        chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in text)


def _fold_needle(needle: str) -> str:
    """Fold a needle the way the stored surfaces fold their text: the
    reservation sidecar rows (and every ledger entry) are written through
    delivery_ledger.entry_text, which lowercases and collapses ALL
    whitespace — a raw multi-line needle can never meet its stored form
    and the scrub would silently keep the residue (review round 2,
    finding 7; the normalized byte-verify makes any residual miss loud)."""
    return _ascii_fold(" ".join(needle.split()))


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _denylisted_ids(conn: sqlite3.Connection) -> set[str]:
    if not _table_exists(conn, "purged_id"):
        return set()
    return {r[0] for r in conn.execute("SELECT id FROM purged_id")}


def _run_stamp(conn: sqlite3.Connection) -> str:
    """The first second that no earlier purge used, so that one ``purged_at``
    value means one run."""
    stamp = now_iso()
    while conn.execute("SELECT 1 FROM purged_id WHERE purged_at=?",
                       (stamp,)).fetchone() is not None:
        stamp = (datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
                 + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return stamp


def _same_run_ids(conn: sqlite3.Connection, ids: list[str]) -> list[str]:
    """Every id that the runs which purged ``ids`` removed. One run writes one
    ``purged_at`` value, so a retry can find the older versions again after
    the rows, and with them the update_of chain, are gone."""
    found = [r[0] for r in conn.execute(
        "SELECT id FROM purged_id WHERE purged_at IN "
        "(SELECT purged_at FROM purged_id WHERE id IN (%s)) ORDER BY id"
        % _placeholders(ids), ids)]
    return list(dict.fromkeys(list(ids) + found))


def _placeholders(ids: list[str]) -> str:
    return ",".join("?" * len(ids))


def _base_id(entry: str) -> str:
    """consolidate.py records absorbed ids as ``id`` or ``id:truncated``."""
    return entry.split(":", 1)[0]


# --------------------------------------------------------------------------
# Resolution (read-only)
# --------------------------------------------------------------------------

def _resolve(conn: sqlite3.Connection, ids: list[str]) -> dict[str, Any]:
    requested = list(dict.fromkeys(ids))
    missing = [i for i in requested if conn.execute(
        "SELECT 1 FROM memory WHERE id=?", (i,)).fetchone() is None]

    chain: list[str] = []
    chain_seen: set[str] = set()
    for rid in requested:
        cur = rid
        path_seen: set[str] = set()
        while cur:
            # A shared predecessor is legitimate when several requested ids
            # belong to the same lineage.  Cycle detection is a property of
            # each root-to-predecessor walk; using the global result set here
            # rejects that harmless overlap as a cycle.
            if cur in path_seen:
                raise RuntimeError(
                    "purge REFUSED: cyclic update_of chain at %s" % cur)
            path_seen.add(cur)
            row = conn.execute(
                "SELECT id, update_of, namespace, superseded_at "
                "FROM memory WHERE id=?", (cur,)).fetchone()
            if row is None:
                # A missing predecessor carries no local content to purge:
                # default exports drop tombstoned rows while the live
                # successor still names them, so synced lineages legitimately
                # dangle here (and rekey skips tombstones too). End the walk;
                # predecessors that DO exist are still verified below.
                break
            # Issue #710: a move (update --namespace, rekey) leaves the older
            # versions in the old namespace, so the namespace says nothing
            # about lineage. A LIVE predecessor still means a damaged chain.
            if cur != rid and not row["superseded_at"]:
                raise RuntimeError(
                    "purge REFUSED: update_of predecessor %s is not a "
                    "superseded row in namespace %s - it is still live. Check "
                    "it; if it must go too, purge it on its own first, then "
                    "run this command again" % (cur, _esc(row["namespace"])))
            if cur not in chain_seen:
                chain_seen.add(cur)
                chain.append(cur)
            cur = row["update_of"] or ""

    rows = {}
    if chain:
        for r in conn.execute(
                "SELECT * FROM memory WHERE id IN (%s)" % _placeholders(chain),
                chain):
            rows[r["id"]] = dict(r)

    ph = _placeholders(chain) if chain else "NULL"
    # Bind-safe on an empty chain (all ids unknown / already purged): the
    # two IN () queries are skipped entirely so _resolve RETURNS an empty
    # result instead of raising a binding-count error — exit 3 and the
    # snapshot "skipped (no purged id present)" path must stay reachable.
    successor_updates: list[dict[str, Any]] = []
    if chain:
        successor_updates = [dict(r) for r in conn.execute(
            "SELECT id, content FROM memory WHERE update_of IN (%s)" % ph,
            chain)]

    keepers: list[dict[str, Any]] = []
    all_keepers: list[dict[str, Any]] = []
    for r in conn.execute(
            "SELECT id, content, content_norm, merged_from FROM memory "
            "WHERE merged_from IS NOT NULL AND merged_from != ''"):
        mids = [m.strip() for m in (r["merged_from"] or "").split(",")
                if m.strip()]
        all_keepers.append({"row": dict(r), "ids": mids})
    absorbed = set(chain_seen)
    remaining = list(all_keepers)
    while remaining:
        next_remaining: list[dict[str, Any]] = []
        progressed = False
        for entry in remaining:
            hit = [m for m in entry["ids"] if _base_id(m) in absorbed]
            if not hit:
                next_remaining.append(entry)
                continue
            keepers.append({"row": entry["row"], "purged": hit,
                            "merged": entry["ids"]})
            absorbed.add(entry["row"]["id"])
            progressed = True
        if not progressed:
            break
        remaining = next_remaining

    heads: list[dict[str, Any]] = []
    if chain and _table_exists(conn, "belief_head_source"):
        q = ("SELECT DISTINCT h.* FROM belief_head h "
             "JOIN belief_head_source s ON s.head_id = h.id "
             "WHERE s.source_id IN (%s)" % ph)
        for r in conn.execute(q, chain):
            heads.append(dict(r))

    summary_deletes: list[dict[str, Any]] = []
    if _table_exists(conn, "episode"):
        for pid in chain:
            ptok = _tokens(rows.get(pid, {}).get("content", ""))
            if not ptok:
                continue
            for ep in conn.execute(
                    "SELECT id, summary_memory_id FROM episode "
                    "WHERE summary_memory_id != '' AND id IN "
                    "(SELECT episode_id FROM episode_memory WHERE memory_id=?)",
                    (pid,)):
                srow = conn.execute(
                    "SELECT id, content FROM memory WHERE id=?",
                    (ep["summary_memory_id"],)).fetchone()
                if srow is not None and (_tokens(srow["content"]) & ptok):
                    summary_deletes.append(
                        {"episode_id": ep["id"], "summary_id": srow["id"]})

    return {
        "requested": requested,
        "missing": missing,
        "chain": chain,
        "rows": rows,
        "successor_updates": successor_updates,
        "keepers": keepers,
        "heads": heads,
        "summary_deletes": summary_deletes,
    }


def _touched_namespaces(conn: sqlite3.Connection,
                        res: dict[str, Any]) -> list[str]:
    """Every namespace in which this purge deletes or rewrites something."""
    ids = list(res["chain"])
    ids += [k["row"]["id"] for k in res["keepers"]]
    ids += [s["id"] for s in res["successor_updates"]]
    ids += [sd["summary_id"] for sd in res["summary_deletes"]]
    found = {h["namespace"] for h in res["heads"]}
    for mid in ids:
        found.update(r["namespace"] for r in conn.execute(
            "SELECT namespace FROM memory WHERE id=?", (mid,)))
    return sorted(found)


def _plan_keeper(keeper: dict[str, Any], rows: dict[str, Any]):
    """(new_content, new_merged_from) for a keeper, or None => delete it.

    PR-review fix (PRR-002): remove the STORED merged-from blocks by their
    header (whatever body they hold — the stored text may have drifted from
    the purged row's current content), then refuse when the purged row's
    full text is still present verbatim in the stripped content (merged_from
    names it but the content block header names something else, or the strip
    was incomplete). Shared short fragments between the keeper's own base
    text and the absorbed text are unattributable after the merge — the
    byte-verify's surviving-row token suppression plus the full-content
    needle are the enforceable bar for those (documented in SKILL.md). The
    previous leak test compared against the post-merge content's own tokens
    and could never fire."""
    content = keeper["row"]["content"] or ""
    merged = list(keeper["merged"])
    removed_tokens: set[str] = set()
    for pid in keeper["purged"]:
        base = re.escape(_base_id(pid))
        block = re.search(
            r"\n*--- merged from %s(?::truncated)? ---\n(?P<body>.*?)"
            r"(?=\n*--- merged from |\Z)" % base,
            content, flags=re.DOTALL)
        if block is None:
            # `merged_from` is provenance, so a missing block means the
            # keeper's content was compressed or otherwise drifted. Refuse
            # before deleting the target rather than silently clearing the
            # provenance while leaving an unverified copy behind.
            return None
        removed_tokens |= _tokens(block.group("body"))
        content = content[:block.start()] + "\n" + content[block.end():]
        content = re.sub(
            r"\n*--- merged from %s(?::truncated)? ---\n?" % base,
            "", content, count=1)
        merged = [m for m in merged if _base_id(m) != pid]
    # Residue test 1 (removed-block tokens): any >=8-char token that lived
    # inside a removed block and still appears in the stripped content is
    # residue the byte-verify could never see (its survivor-token suppression
    # drops needles a surviving row holds), so refuse. Tokens below the
    # 8-char floor are unattributable after a merge and stay legal — a real
    # lexical consolidate cluster shares its short vocabulary, and refusing
    # those would block ordinary consolidations.
    if removed_tokens & _tokens(content):
        return None
    # Residue test 2 (PRR-002 follow-up): if the purged row's full current
    # text is still present verbatim (merged_from names it but the content
    # block header names something else, or the strip was incomplete), the
    # rewrite would silently keep the text — refuse naming the row.
    for pid in keeper["purged"]:
        absorbed = (rows[pid]["content"] or "") if pid in rows else ""
        if absorbed and absorbed.lower() in content.lower():
            return None
    return content, ",".join(merged)


def _head_surviving_source(conn: sqlite3.Connection, head_id: str,
                           chain: list[str]):
    """Newest surviving source row for a head (beliefs.py:251-257 shape)."""
    live = [dict(r) for r in conn.execute(
        "SELECT s.source_id, s.role, m.content, m.ingestion_ts, m.id "
        "FROM belief_head_source s LEFT JOIN memory m ON m.id = s.source_id "
        "WHERE s.head_id=?", (head_id,))
        if r["source_id"] not in chain and r["content"] is not None]
    if not live:
        return None
    return max(live, key=lambda s: ((s["ingestion_ts"] or ""), s["id"]))


# --------------------------------------------------------------------------
# Transaction (reusable for snapshots)
# --------------------------------------------------------------------------

def _scrub_reservation_receipts(conn, deleted_ids, needles):
    """Remove purged content while retaining receipt identities for replay."""
    if not _table_exists(conn, "reservation_receipt_v1"):
        return

    def contains_needle(value):
        if isinstance(value, str):
            folded = _fold_needle(value).casefold()
            return any(needle in folded for needle in needles)
        if isinstance(value, dict):
            return any(contains_needle(key) or contains_needle(item)
                       for key, item in value.items())
        if isinstance(value, list):
            return any(contains_needle(item) for item in value)
        return False

    after = 0
    while True:
        batch = conn.execute(
            "SELECT rowid, entries_json FROM reservation_receipt_v1 "
            "WHERE rowid > ? ORDER BY rowid LIMIT 128", (after,),
        ).fetchall()
        if not batch:
            return
        for rowid, raw in batch:
            after = rowid
            try:
                entries = json.loads(raw)
            except (TypeError, ValueError) as exc:
                raise RuntimeError("purge REFUSED: unreadable reservation receipt") from exc
            if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
                raise RuntimeError("purge REFUSED: invalid reservation receipt entries")
            kept = [item for item in entries
                    if item.get("id") not in deleted_ids and not contains_needle(item)]
            if len(kept) != len(entries):
                conn.execute(
                    "UPDATE reservation_receipt_v1 SET entries_json=? WHERE rowid=?",
                    (json.dumps(kept, separators=(",", ":")), rowid),
                )


def _apply_purge_transaction(conn: sqlite3.Connection,
                             res: dict[str, Any]) -> dict[str, Any]:
    """Apply one purge. Caller holds the maintenance ladder (live store) or
    an exclusively-opened snapshot. Raises on refusal; rolls back on error."""
    from storelib.entity import relink_memory

    chain = res["chain"]
    rows = res["rows"]
    ph = _placeholders(chain)
    chain_set = set(chain)

    has_vec = _table_exists(conn, "memory_vec")
    if has_vec:
        try:
            _load_vec(conn)
        except Exception as exc:
            raise RuntimeError(
                "purge REFUSED: memory_vec exists but sqlite-vec could not "
                "be loaded; refusing to claim vector erasure (%s)" % exc
            ) from exc

    keeper_rewrites: list[tuple[str, str, str]] = []
    for k in res["keepers"]:
        if k["row"]["id"] in chain_set:
            continue
        plan = _plan_keeper(k, rows)
        if plan is None:
            raise RuntimeError(
                "purge REFUSED: derived row %s still quotes the purged "
                "text after rewrite; purge that row too, or delete it "
                "manually and re-run" % k["row"]["id"])
        keeper_rewrites.append((k["row"]["id"], plan[0], plan[1]))

    head_rebuilds: list[str] = []
    head_deletes: list[str] = []
    for h in res["heads"]:
        if h["id"] in chain_set:
            continue
        if _head_surviving_source(conn, h["id"], chain) is None:
            head_deletes.append(h["id"])
        else:
            head_rebuilds.append(h["id"])

    summary_ids = [sd["summary_id"] for sd in res["summary_deletes"]]
    # Keeper residue cases REFUSE (raise) rather than delete, so the deleted
    # set is exactly the chain plus derived summary rows.
    all_deleted = chain + summary_ids
    dph = _placeholders(all_deleted) if all_deleted else "NULL"
    dargs = all_deleted or [None]

    # Capture affected side-table ids BEFORE their rows disappear.
    affected_evidence: set[str] = set()
    if _table_exists(conn, "memory_evidence"):
        for r in conn.execute(
                "SELECT DISTINCT evidence_id FROM memory_evidence "
                "WHERE memory_id IN (%s)" % ph, chain):
            affected_evidence.add(r["evidence_id"])
    if _table_exists(conn, "belief_head_evidence"):
        for r in conn.execute(
                "SELECT DISTINCT evidence_id FROM belief_head_evidence "
                "WHERE source_id IN (%s)" % ph, chain):
            affected_evidence.add(r["evidence_id"])

    meta_scrubs: list[tuple[str, str]] = []
    if _table_exists(conn, "meta"):
        for r in conn.execute(
                "SELECT key, value FROM meta WHERE key LIKE ?",
                (RETRACTED_META_PREFIX + "%",)):
            try:
                id_list = json.loads(r["value"])
            except (TypeError, ValueError):
                continue
            if not isinstance(id_list, list):
                continue
            kept = [i for i in id_list if i not in chain_set]
            if len(kept) != len(id_list):
                meta_scrubs.append((r["key"], json.dumps(kept)))

    try:
        conn.execute("BEGIN IMMEDIATE")

        # Receipts contain rendered copies and are shared by live and backup
        # stores. Scrub them in the same transaction as memory deletion.
        receipt_needles = {
            _fold_needle(row[0]).casefold() for row in conn.execute(
                "SELECT content FROM memory WHERE id IN (%s)" % dph, dargs,
            ) if row[0]
        }
        receipt_needles.discard("")
        _scrub_reservation_receipts(conn, set(all_deleted), receipt_needles)

        conn.execute("DELETE FROM memory WHERE id IN (%s)" % ph, chain)
        _store_generation.bump_mutation_generation(conn)  # issue #474 census
        if summary_ids:
            conn.execute("DELETE FROM memory WHERE id IN (%s)"
                         % _placeholders(summary_ids), summary_ids)
            _store_generation.bump_mutation_generation(conn)  # issue #474 census
        if has_vec:
            conn.execute(
                "DELETE FROM memory_vec WHERE memory_id IN (%s)" % dph,
                dargs)
            remaining_vec = conn.execute(
                "SELECT COUNT(*) FROM memory_vec WHERE memory_id IN (%s)"
                % dph, dargs).fetchone()[0]
            if remaining_vec:
                raise RuntimeError(
                    "purge REFUSED: memory_vec still contains %d row(s) "
                    "for the purged id(s)" % remaining_vec)

        for table, col in _ID_SIDE_TABLES:
            if _table_exists(conn, table):
                conn.execute(
                    "DELETE FROM %s WHERE %s IN (%s)" % (table, col, dph),
                    dargs)
        if _table_exists(conn, "episode"):
            conn.execute(
                "UPDATE episode SET summary_memory_id='' "
                "WHERE summary_memory_id IN (%s)" % dph, dargs)

        # Evidence orphans: only evidence that lost its LAST reference.
        deleted_evidence: list[str] = []
        for ev in sorted(affected_evidence):
            if conn.execute(
                    "SELECT 1 FROM memory_evidence WHERE evidence_id=?",
                    (ev,)).fetchone() is not None:
                continue
            if _table_exists(conn, "belief_head_evidence") and conn.execute(
                    "SELECT 1 FROM belief_head_evidence WHERE evidence_id=?",
                    (ev,)).fetchone() is not None:
                continue
            conn.execute("DELETE FROM evidence WHERE id=?", (ev,))
            _store_generation.bump_mutation_generation(conn)  # issue #474 census
            if _table_exists(conn, "episode_evidence"):
                conn.execute(
                    "DELETE FROM episode_evidence WHERE evidence_id=?", (ev,))
            if _table_exists(conn, "belief_head_evidence"):
                conn.execute(
                    "DELETE FROM belief_head_evidence WHERE evidence_id=?",
                    (ev,))
            deleted_evidence.append(ev)

        # Keepers: rewrite + relink FIRST (entity invariant, entity.py:11-14)
        # -- belief-head rebuilds below must read the keeper's POST-strip
        # content, or the rebuilt head re-carries the absorbed text (C6).
        for kid, new_content, new_merged in keeper_rewrites:
            conn.execute(
                "UPDATE memory SET content=?, content_norm=?, merged_from=? "
                "WHERE id=?",
                (new_content, _normalize_content(new_content), new_merged,
                 kid))
            _clear_content_norm_dirty(conn, kid)
            relink_memory(conn, kid)

        # Belief heads: rebuild survivors, delete the sourceless.
        for hid in head_deletes:
            conn.execute("DELETE FROM belief_head WHERE id=?", (hid,))
            _store_generation.bump_mutation_generation(conn)  # issue #474 census
        for hid in head_rebuilds:
            src = _head_surviving_source(conn, hid, chain)
            conn.execute(
                "UPDATE belief_head SET content=?, head_source_id=?, "
                "support_count=MAX(support_count-1, 0) WHERE id=?",
                (src["content"], src["id"], hid))

        for sd in res["summary_deletes"]:
            conn.execute("UPDATE episode SET summary_memory_id='' WHERE id=?",
                         (sd["episode_id"],))
            _store_generation.bump_mutation_generation(conn)  # issue #474 census
        for s in res["successor_updates"]:
            if s["id"] not in chain_set:
                conn.execute("UPDATE memory SET update_of='' WHERE id=?",
                             (s["id"],))
                _store_generation.bump_mutation_generation(conn)  # issue #474 census
        for key, value in meta_scrubs:
            if value == "[]":
                conn.execute("DELETE FROM meta WHERE key=?", (key,))
            else:
                conn.execute("UPDATE meta SET value=? WHERE key=?",
                             (value, key))

        # Reap orphaned entities before the transaction commits.  Canonical
        # names and aliases can carry the purge needle, so an orphan cleanup
        # failure must roll back the memory deletion instead of returning a
        # successful purge that verification later suppresses as a survivor.
        gone_entities: list[str] = []
        if _table_exists(conn, "entity"):
            gone_entities = [r["id"] for r in conn.execute(
                "SELECT id FROM entity WHERE id NOT IN "
                "(SELECT entity_id FROM memory_entity)")]
            if gone_entities and _table_exists(conn, "entity_alias"):
                conn.execute(
                    "DELETE FROM entity_alias WHERE entity_id IN (%s)"
                    % _placeholders(gone_entities), gone_entities)
            for entity_id in gone_entities:
                conn.execute("DELETE FROM entity WHERE id=?", (entity_id,))
                _store_generation.bump_mutation_generation(conn)  # issue #474 census

        if _table_exists(conn, "purged_id"):
            # Every id deleted by this purge joins the deny-list, not just the
            # requested chain: derived-deleted rows (summaries, keepers) carry
            # the purged text too, and a pre-purge peer export still holds them.
            stamp = _run_stamp(conn)
            for pid in [*all_deleted, *deleted_evidence]:
                conn.execute(
                    "INSERT OR IGNORE INTO purged_id (id, purged_at) "
                    "VALUES (?, ?)", (pid, stamp))
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "chain": chain,
        "rows": rows,
        "keeper_rewrites": keeper_rewrites,
        "head_rebuilds": head_rebuilds,
        "head_deletes": head_deletes,
        "summary_deletes": res["summary_deletes"],
        "successor_updates": res["successor_updates"],
        "deleted_evidence": deleted_evidence,
        "gone_entities": gone_entities,
        "meta_scrubs": meta_scrubs,
    }


# --------------------------------------------------------------------------
# Needles, compaction, verification
# --------------------------------------------------------------------------

def _needles(conn: sqlite3.Connection, applied: dict[str, Any]) -> list[str]:
    """Byte-verify needles: full content + tokens absent from SANCTIONED
    SURVIVORS (kept memory rows, kept evidence excerpts, kept entity names,
    kept belief-head content). Deleted-derived rows cannot suppress a needle
    because they are already gone when this runs."""
    chain = applied["chain"]
    rows = applied["rows"]
    surviving: set[str] = set()
    for r in conn.execute("SELECT content, content_norm FROM memory"):
        surviving |= _tokens(r["content"] or "")
        surviving |= _tokens(r["content_norm"] or "")
    if _table_exists(conn, "evidence"):
        for r in conn.execute("SELECT excerpt FROM evidence"):
            surviving |= _tokens(r["excerpt"] or "")
    if _table_exists(conn, "entity"):
        for r in conn.execute(
                "SELECT canonical_name FROM entity"):
            surviving |= _tokens(r["canonical_name"] or "")
    if _table_exists(conn, "entity_alias"):
        for r in conn.execute("SELECT alias_norm FROM entity_alias"):
            surviving |= _tokens(r["alias_norm"] or "")
    if _table_exists(conn, "belief_head"):
        for r in conn.execute("SELECT content FROM belief_head"):
            surviving |= _tokens(r["content"] or "")
    # The store's own DDL vocabulary (CREATE TABLE/INDEX/VIRTUAL TABLE text in
    # sqlite_schema) outlives every purge and byte-matches ordinary words
    # ("namespace", "confidence", "evidence", ...) — those tokens are not
    # purge residue by definition, or purging any content that mentions a
    # schema word would false-exit 5 on a fully-removed store.
    for r in conn.execute(
            "SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL"):
        surviving |= _tokens(r["sql"] or "")

    # Full-content needle: a memory whose ENTIRE content is a substring of
    # the store's own DDL text (contrived single-word contents like
    # "namespace") would false-exit 5 on bytes that are schema, not residue.
    schema_blob = " ".join(
        (r["sql"] or "") for r in conn.execute(
            "SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL")).lower()
    needles: set[str] = set()
    for pid in chain:
        content = rows[pid].get("content") or ""
        if not content:
            continue
        if content.lower() not in schema_blob:
            # Original-case full content: the byte scans ASCII-fold BOTH
            # sides, so a str.lower()-ed needle could never meet non-ASCII
            # bytes ('Ü') — the F-266-8 false-clean.
            needles.add(content)
        # Cased token needles: suppression is decided on the lowercase fold
        # (a survivor holding the token in any case sanctions it), but the
        # emitted needle keeps the original bytes.
        needles |= {
            t for t in re.split(r"\s+", content)
            if len(t) >= _MIN_TOKEN_LEN and t.lower() not in surviving
        }
    needles.discard("")
    return sorted(needles)


def _purged_contents(applied: dict[str, Any]) -> frozenset[str]:
    return frozenset(
        applied["rows"][pid].get("content") or "" for pid in applied["chain"]
    ) - {""}


# --------------------------------------------------------------------------
# Shared words (issue #711)
# --------------------------------------------------------------------------
# A purge fails when in doubt. One word of the purged text is excused only if
# ALL of this holds; everything else that is found is residue:
#   1. it is one purely alphabetic word, and not the whole purged text;
#   2. it is not part of a credential that the detector recognises;
#   3. every cell that holds it is in a column listed below;
#   4. no cell of the store holds two consecutive words of the purged text,
#      and the kept row that holds it has no other long word of that text. A
#      namespace or a fixed word of the store is not part of the row's text;
#   5. the purged text, the whole row that holds the word and every row that is
#      attached to the same memory are plain text (``_is_plain``). Condition 4
#      proves nothing about a text that purge cannot read;
#   6. the excuse is printed, for the store and for each snapshot.
# One case is older than this rule: ``_needles`` does not search for a word
# that a kept row holds as a whole word. Such a name or credential is WATCHED:
# it does not fail the purge, but the output names every place that holds it.
# The same goes for a cell that holds such a word beside another purged word.

# Columns whose text a purge keeps by design. The row is named in the output.
_KEPT_TEXT = {
    "memory": frozenset({"content", "content_norm", "tags", "source_ref"}),
    "evidence": frozenset({"excerpt", "ref_path"}),
    "entity": frozenset({"canonical_name"}),
    "entity_alias": frozenset({"alias_norm"}),
    "belief_head": frozenset({"content", "topic_identity"}),
}
# Columns that hold namespaces and the store's own fixed words. The column is
# named in the output, not its rows.
_KEPT_VOCABULARY = {
    "memory": frozenset({"namespace", "type", "signal", "taint"}),
    "evidence": frozenset({"lane", "moment", "kind"}),
    "entity": frozenset({"kind"}),
    "belief_head": frozenset({"namespace", "head_state", "signal", "taint"}),
    "belief_head_source": frozenset({"role"}),
    "memory_entity": frozenset({"role"}),
    "memory_link": frozenset({"relation"}),
    "memory_expiry": frozenset({"expiry_class"}),
    "episode": frozenset({"namespace"}),
    "contradiction_authority": frozenset({"state"}),
    "applied_ops": frozenset({"status"}),
}
_FIXED_META_KEYS = frozenset({
    "schema_version", "created_at", "last_backup", "last_consolidation",
    "last_consolidation_count", "last_successful_index", "store_incarnation",
    "mutation_generation", "embedding_profile", "managed_embedding_space",
    "managed_embedding_bytes", "content_norm_pass_batch_rows",
    "content_norm_pass_after_id", "content_norm_pass_after_null_rowid",
    "content_norm_pass_saw_stale", "content_norm_pass_state",
    "content_norm_tracker_revision", "content_norm_repair_162",
    "content_norm_verify_163", "ns_migration_v5",
    "capture_backlog_source_floor_ms"})
# Field names that this client writes into <data>/ops.
_SIDECAR_FIELDS = frozenset({
    "acknowledged_ids", "citations", "namespace", "operation", "generation",
    "_obligation_namespace", "_obligation_operation",
    "_obligation_generation", "_incomplete_delivery", "bump_eligible",
    "principal", "incarnation", "committed", "committed_ts"})
# Tables whose row ids are printed. An id elsewhere can hold any text.
_ROW_LABELS = {"memory": ("row", "id"), "evidence": ("evidence", "id"),
               "entity": ("entity", "id"),
               "entity_alias": ("entity", "entity_id"),
               "belief_head": ("belief head", "id")}
_ROW_ID_RE = re.compile(r"[0-9A-Fa-f-]{8,64}")
_STORE_WORDS = ("schema text", " column", "sidecar field names")
_MAX_LISTED = 20
_MAX_JSON_LISTED = 200

_WORD_RE = re.compile(r"[^\W_]+")
_TIME_RE = re.compile(r"\d{4}-\d\d-\d\dt[\d:.]+(?:z|[+-]\d\d:?\d\d)?")
_ESCAPE_RE = re.compile(  # each run of backslashes is tried once
    r'(?<!\\)\\+(?:u([0-9a-f]{4})|[nrtbf"/])|((?:%[0-9a-f]{2})+)')
# Condition 5. Signs that may stand in prose, and in one name without a space.
_PROSE_SIGNS = frozenset(" \n\t.,;:!?'\"()-\u2018\u2019\u201a\u201c\u201d"
                         "\u201e\u00ab\u00bb\u2013\u2014\u2026")
_NAME_SIGNS = frozenset("_.:/-")
# A sign inside a word can stand for a letter (f"ur), and so can two signs, a
# line break, or a digit (00fcr is the end of an escape).
_JOINED_RE = re.compile(
    "[^\\W\\d_](?:[^\\w\\s.'\u2019\u2013\u2014-]|[^\\w\\s]{2,})[^\\W\\d_]"
    "|[^\\W\\d_]-\n|\\d[^\\W\\d_]|[^\\W\\d_]\\d")
# (table, its memory column, label of the attached row, its id column)
_LINKS = (("memory_evidence", "memory_id", "evidence", "evidence_id"),
          ("memory_entity", "memory_id", "entity", "entity_id"),
          ("belief_head_source", "source_id", "belief head", "head_id"))


class _Excusable(NamedTuple):
    """What may be excused. The default excuses nothing."""
    words: dict[str, str] = {}  # needle -> its folded form
    pairs: frozenset[tuple[str, str]] = frozenset()  # consecutive words
    watched: tuple[str, ...] = ()  # folded texts to report, not residue
    long: frozenset[str] = frozenset()  # every long word, also a shared one


_NOTHING = _Excusable()


def _fold(text: str) -> str:
    if not text.isascii():
        text = unicodedata.normalize("NFC", text)
    return text.casefold()


def _views(folded: str) -> list[str]:
    """The text, and the text without its JSON or URL escapes. This finds more
    copies, but no excuse depends on it: see ``_is_plain``."""
    if "\\" not in folded and "%" not in folded:
        return [folded]

    def plain(match):
        if match.group(2):  # one run: a letter can have several bytes
            return bytes.fromhex(match.group(2).replace("%", "")).decode(
                "utf-8", "replace")
        return chr(int(match.group(1) or "20", 16))

    return [folded, _fold(_ESCAPE_RE.sub(plain, folded))]


@functools.lru_cache(maxsize=4096)
def _is_letter_or_digit(ch: str) -> bool:
    """Not a combining mark, an invisible letter or a look-alike form."""
    return (unicodedata.category(ch) in ("Lu", "Ll", "Lt", "Lm", "Lo", "Nd")
            and unicodedata.normalize("NFKC", ch) == ch
            and ch not in "\u115f\u1160")


def _is_plain(folded: str) -> bool:
    """Whether the text is certainly what it looks like. A list of escapes is
    never complete, so this is a list of what is allowed."""
    signs = {ch for ch in set(folded) if not _is_letter_or_digit(ch)}
    return signs <= _NAME_SIGNS or (
        signs <= _PROSE_SIGNS and _JOINED_RE.search(folded) is None)


def _pairs(text: str) -> set[tuple[str, str]]:
    words = _WORD_RE.findall(text)
    return set(zip(words, words[1:]))


def _is_plain_word(text: str) -> bool:
    """Only cased letters: a script without word spaces puts a sentence in
    one token."""
    return all(unicodedata.category(ch) in ("Lu", "Ll") for ch in text)


def _credential_values(contents) -> list[str]:
    """What the credential detector matches, folded, also without the quotes
    or punctuation around it. Each pattern sees the original text, so one
    redaction cannot hide the next match."""
    import redaction

    values: list[str] = []
    for text in contents:
        for pattern in redaction.SECRET_PATTERNS:
            for match in pattern.finditer(text):
                value = match.group(
                    1 if pattern in redaction._VALUE_SPAN_PATTERNS else 0
                ) or ""
                for form in (value, re.sub(r"^\W+|\W+$", "", value)):
                    if form:
                        values.append(_fold(form))
    return values


def _credential_words(contents) -> set[str]:
    """The whitespace tokens that are, or are part of, a credential."""
    values = _credential_values(contents)
    return {word for text in contents for word in re.split(r"\s+", text)
            if len(word) >= _MIN_TOKEN_LEN
            and any(_fold(word) in v or v in _fold(word) for v in values)}


def _excusable(needles: list[str], contents) -> _Excusable:
    """Conditions 1 and 2, the word pairs for condition 4, and what to
    report although it is not searched as residue."""
    plain = all(_is_plain(_fold(text)) for text in contents)
    whole = {_fold(text).strip() for text in contents}
    secret = {_fold(word) for word in _credential_words(contents)}
    words = {
        n: _fold(n) for n in needles
        if plain and _is_plain_word(n) and _fold(n) not in whole
        and _fold(n) not in secret}
    pairs: set[tuple[str, str]] = set()
    long: set[str] = set()
    for text in contents:
        for view in _views(_fold(text)):
            pairs.update(_pairs(view))
            long.update(w for w in _WORD_RE.findall(view)
                        if len(w) >= _MIN_TOKEN_LEN)
    watched = set(_credential_values(contents))
    for word in {w for text in contents for w in re.split(r"\s+", text)
                 if len(w) >= _MIN_TOKEN_LEN}:
        is_secret = _fold(word) in secret
        if is_secret or not _is_plain_word(re.sub(r"^\W+|\W+$", "", word)):
            watched.add(_fold(word))
        # A kept row can hold the same name without the full stop.
        bare = re.sub(r"^[\W_]+|[\W_]+$", "", word)
        if len(bare) >= _MIN_TOKEN_LEN and (
                is_secret or not _is_plain_word(bare)):
            watched.add(_fold(bare))
    return _Excusable(words, frozenset(pairs),
                      tuple(sorted(watched - {_fold(n) for n in needles})),
                      frozenset(long))


def _shown_path(path: str, excusable: _Excusable) -> str:
    """The path of an installed skill, unless it quotes the purged text or
    the text is not known (a retry). Its name comes from a title."""
    text = _fold(path.replace("zmem-procedure-", ""))
    if (not excusable.pairs and not excusable.long
            or any(word in text for word in excusable.long)
            or not excusable.pairs.isdisjoint(_pairs(text))):
        return "a path that is withheld (see the table procedure_installation)"
    return path


def _whole_text_forms(text: str) -> list[str]:
    """A whole copy: as written, with collapsed whitespace, and each of them
    inside a JSON string."""
    forms: list[str] = []
    for shape in (text, " ".join(text.split())):
        for form in (shape, json.dumps(shape)[1:-1],
                     json.dumps(shape, ensure_ascii=False)[1:-1]):
            if form and form not in forms:
                forms.append(form)
    return forms


def _byte_hits(path: Path, forms: dict[str, list[str]]) -> dict[str, int]:
    """Occurrences per needle in the raw file, ASCII case ignored."""
    if not path.exists():
        return {}
    data = path.read_bytes().lower()
    counts = {n: sum(data.count(form.encode("utf-8").lower())
                     for form in texts) for n, texts in forms.items()}
    return {n: count for n, count in counts.items() if count}


def _open_existing(path: Path) -> sqlite3.Connection:
    """Open a file that must be there. A plain connect would put an empty
    store in the place of a snapshot that another process deleted."""
    uri = Path(os.path.abspath(path)).as_uri() + "?mode=rw"
    return sqlite3.connect(uri, uri=True, timeout=30.0)


class _CellSearch:
    """Search every cell of a compacted store in one pass.

    The raw file is not enough: a long cell continues on overflow pages, so
    its text is not contiguous there."""

    _CHUNK = 8_000_000

    def __init__(self, forms: dict[str, list[str]], excusable: _Excusable):
        self.words = excusable.words
        self.plain = {n: _plain(word) for n, word in self.words.items()}
        self.pairs = excusable.pairs
        self.strict = {n: [_fold(form) for form in texts]
                       for n, texts in forms.items() if n not in self.words}
        # needle -> {place: condition 3 holds there}
        self.places: dict[str, dict[str, bool]] = {n: {} for n in forms}
        self.watched: dict[str, dict[str, None]] = {
            text: {} for text in excusable.watched}
        self._shown: dict[Any, str] = {}
        self.copies: dict[str, None] = {}  # places that break condition 4
        self.quoted: dict[str, None] = {}  # those with a long word in the pair
        self._long_pairs = {pair for pair in self.pairs
                            if max(map(len, pair)) >= _MIN_TOKEN_LEN}
        self._after: dict[str, list[str]] = {}
        self._before: dict[str, list[str]] = {}
        for first, second in excusable.pairs:
            self._after.setdefault(first, []).append(second)
            self._before.setdefault(second, []).append(first)
        self._inside: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
        self._long = excusable.long.union(self.words.values())
        self._names = [form for texts in self.strict.values()
                       for form in texts] + [
            *self.words.values(), *self.watched]
        self._live_terms: dict[tuple[int, str], set[str]] = {}
        # Condition 5: rows that are not plain, and the excuses to check.
        self._unclear: set[tuple[str, Any]] = set()
        self._excuses: dict[tuple[str, Any], list[tuple[str, str]]] = {}
        self._row: list[tuple[str, str]] = []

    def run(self, store_path: Path) -> None:
        conn = _open_existing(store_path)
        try:
            conn.text_factory = lambda raw: raw.decode("utf-8", "replace")
            schema = conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_schema").fetchall()
            for kind, name, _, sql in schema:
                # The cells of a virtual table are in its shadow tables.
                if kind == "table" and not (sql or "").upper().startswith(
                        "CREATE VIRTUAL"):
                    self._table(conn, name)
            self._check_context(conn, {name for _, name, _, _ in schema})
            text = _fold(" ".join(cell or "" for row in schema for cell in row))
            for n, word in self.words.items():
                if word in text:
                    self.places[n]["schema text"] = True
            if any(name == "memory_fts" for _, name, _, _ in schema):
                self._index(conn)
        finally:
            conn.close()

    def _check_context(self, conn, tables) -> None:
        """Condition 5 for a memory and all that is attached to it."""
        links = [(("row", memory), (label, item))
                 for table, left, label, right in _LINKS if table in tables
                 for memory, item in conn.execute(
                     "SELECT %s, %s FROM %s" % (left, right, table))
                 ] if self._excuses else []
        unclear = self._unclear | {
            memory for memory, item in links if item in self._unclear}
        unclear |= {item for memory, item in links if memory in unclear}
        for key, excuses in self._excuses.items():
            if key in unclear:
                self._refuse(excuses)

    def _refuse(self, excuses) -> None:
        for n, place in excuses:
            self.places[n][place] = False

    def _parts(self, word: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """The needles in one word of a cell, and the different long words of
        the purged text in it ("databases" is one word, not also "database")."""
        found = self._inside.get(word)
        if found is None:
            inside = [w for w in self._long if w in word]
            found = self._inside[word] = (
                tuple(n for n, w in self.words.items() if w in word),
                tuple(w for w in inside
                      if not any(w != other and w in other
                                 for other in inside)))
        return found

    def _table(self, conn: sqlite3.Connection, table: str) -> None:
        in_index = table.startswith("memory_fts_")
        rows = conn.execute('SELECT %s FROM "%s"' % (
            "rowid, *" if table == "memory" else "*",
            table.replace('"', '""')))
        names = [c[0] for c in rows.description]
        label, id_column = _ROW_LABELS.get(table, ("", ""))
        id_at = names.index(id_column) if id_column in names else None
        cells: list[str] = []
        owners: list[tuple[str, Any]] = []
        size = 0
        for row in rows:
            row_id = row[id_at] if id_at is not None else None
            excused = False
            plain = True
            self._row = []
            row_words: set[str] = set()
            for column, cell in zip(names, row):
                is_vector = False
                if isinstance(cell, bytes):
                    is_vector = (table, column) == ("memory", "embedding")
                    cell = cell.decode("utf-8", "replace")
                elif not isinstance(cell, str):
                    continue
                text = _fold(cell)
                cells.append(text)
                owners.append((column, row_id))
                size += len(text) + 1
                # Index terms are sorted: their order is not a text.
                if self.pairs and not in_index:
                    holds, words = self._cell(
                        table, label, column, row, row_id, text)
                    if column in _KEPT_TEXT.get(table, ()):
                        excused = excused or holds
                        row_words |= words
                    if self.words and plain and not is_vector:
                        plain = _is_plain(text)
            if excused and len(row_words) > 1:
                self.copies[self._place(table, label, "", row_id)] = None
            if self._row and label:
                self._excuses.setdefault((label, row_id), []).extend(self._row)
            elif self._row and not plain:
                self._refuse(self._row)
            if label and not plain:
                self._unclear.add((label, row_id))
            if size > self._CHUNK:
                self._strict(table, label, cells, owners)
                cells, owners, size = [], [], 0
        self._strict(table, label, cells, owners)

    def _cell(self, table, label, column, row,
              row_id, text) -> tuple[bool, set[str]]:
        """Record what the cell holds. Returns whether it holds a word to
        excuse, and the long words of the purged text in it."""
        holds: set[str] = set()
        long_words: set[str] = set()
        copied = quoted = False
        is_time = _TIME_RE.fullmatch(text) is not None
        for view in _views(text):
            words = _WORD_RE.findall(view)
            here: set[str] = set()
            for word in set(words) if self.words else ():
                needles, parts = self._parts(word)
                here.update(needles)
                long_words.update(parts)
            if not is_time:
                copied = (copied or not self.pairs.isdisjoint(
                    zip(words, words[1:]))
                          or bool(here) and self._is_cut_pair(words))
                quoted = quoted or copied and not self._long_pairs.isdisjoint(
                    zip(words, words[1:]))
            holds |= here
        if not (holds or copied or quoted):
            return False, long_words
        in_text = column in _KEPT_TEXT.get(table, ())
        place = self._place(table, label, "" if in_text else column, row_id)
        if table == "meta" and column == "key" and row[0] in _FIXED_META_KEYS:
            place, kept, copied = "meta.key column", True, False
        elif column in _KEPT_VOCABULARY.get(table, ()):
            # Many rows share it: a name with two parts is not a copy, but
            # one with two different words to excuse is.
            kept = True
            copied = (len(long_words) > 1
                      and len({self.words[n] for n in holds}) > 1)
        else:
            kept = in_text
        if quoted:
            self.quoted[place] = None
        if copied:
            self.copies[self._place(table, label, column, row_id)] = None
        for n in holds:
            self.places[n][place] = kept and self.places[n].get(place, True)
            if kept:
                self._row.append((n, place))
        if holds and table == "memory" and column in (
                "content", "tags", "namespace"):
            plain = [self.plain[n] for n in holds]
            self._live_terms[(row[0], column)] = {
                term for term in _index_terms(text)
                if any(word in term for word in plain)}
        return bool(holds), long_words

    def _is_cut_pair(self, words: list[str]) -> bool:
        """A copy that was cut off inside its second or its first word."""
        return len(words) > 1 and (
            any(b.startswith(words[-1])
                for b in self._after.get(words[-2], ()))
            or any(a.endswith(words[0])
                   for a in self._before.get(words[1], ())))

    def _strict(self, table, label, cells, owners) -> None:
        """Whole texts, and words that cannot be excused."""
        joined = "\0".join(cells)
        starts = [0, *itertools.accumulate(len(cell) + 1 for cell in cells)]

        def holders(form):
            at = joined.find(form)
            while at >= 0:
                cell = bisect.bisect_right(starts, at) - 1
                yield cell
                at = joined.find(form, starts[cell + 1])

        for n, texts in self.strict.items():
            for form in texts:
                for cell in holders(form):
                    column, row_id = owners[cell]
                    self.places[n][self._place(
                        table, label, column, row_id)] = False
        in_index = table.startswith("memory_fts_")
        for text, places in self.watched.items():
            for cell in holders(text):
                # A date of the text is in the time of many rows.
                if _TIME_RE.fullmatch(cells[cell]):
                    continue
                column, row_id = owners[cell]
                places["search index" if in_index else self._place(
                    table, label,
                    "" if column in _KEPT_TEXT.get(table, ()) else column,
                    row_id)] = None
        if in_index:
            for n, word in self.words.items():
                if word in joined:
                    self.places[n].setdefault("search index", False)

    def _index(self, conn: sqlite3.Connection) -> None:
        """An index term is excused only when it is a whole term of the live
        memory cell that the index names for it."""
        if not self.words:
            return
        for name, kind in (("purge_terms", "row"), ("purge_uses", "instance")):
            conn.execute("CREATE VIRTUAL TABLE temp.%s USING "
                         "fts5vocab(main, memory_fts, %s)" % (name, kind))
        verdict: dict[str, bool] = {}
        for (term,) in conn.execute("SELECT term FROM purge_terms").fetchall():
            holds = [n for n, word in self.plain.items() if word in term]
            if not holds:
                continue
            live = all(term in self._live_terms.get((doc, column), ())
                       for doc, column in conn.execute(
                           "SELECT DISTINCT doc, col FROM purge_uses "
                           "WHERE term=?", (term,)))
            for n in holds:
                verdict[n] = verdict.get(n, True) and live
        for n, live in verdict.items():
            self.places[n]["search index"] = live

    def _place(self, table, label, column, row_id) -> str:
        """Name a place without echoing purged text. A column that every row
        fills with a namespace or a fixed word is one place."""
        if column in _KEPT_VOCABULARY.get(table, ()):
            return "%s.%s column" % (table, column)
        if not label:
            place = "table %s" % table
            return ("a table whose name is withheld"
                    if any(name in _fold(table) for name in self._names)
                    else place)
        shown = self._shown.get(row_id)
        if shown is None:
            shown = str(row_id)
            if (not _ROW_ID_RE.fullmatch(shown)
                    or any(name in _fold(shown) for name in self._names)):
                shown = "(id withheld)"
            self._shown[row_id] = shown
        return "%s %s%s" % (label, shown,
                            ", column %s" % column if column else "")


def _plain(text: str) -> str:
    """Lower case without diacritics, as the search index stores its terms."""
    if text.isascii():
        return text.lower()
    return "".join(ch for ch in unicodedata.normalize("NFD", text.lower())
                   if unicodedata.category(ch) != "Mn")


def _index_terms(text: str) -> set[str]:
    return set(_WORD_RE.findall(_plain(text)))


def _scan_page_artifacts(pages_root: Path, needles: list[str]) -> bool:
    """Return True only when every page artifact is safe and needle-free."""
    def reparse(path: Path) -> bool:
        attrs = getattr(os.stat(path, follow_symlinks=False),
                        "st_file_attributes", 0)
        return os.path.islink(path) or bool(attrs & 0x400)

    folded_needles = [_ascii_fold(needle) for needle in needles]

    def contains_semantic_needle(value: object) -> bool:
        if isinstance(value, str):
            folded = _ascii_fold(value)
            return any(needle in folded for needle in folded_needles)
        if isinstance(value, dict):
            return any(contains_semantic_needle(item)
                       for pair in value.items() for item in pair)
        if isinstance(value, list):
            return any(contains_semantic_needle(item) for item in value)
        return False

    def scan_file(path: Path) -> bool:
        raw_data = path.read_bytes()
        data = raw_data.lower()
        if any(needle.encode("utf-8").lower() in data for needle in needles):
            return False
        # Immutable history stores page text in compact JSON, where quotes,
        # slashes and newlines are escaped. Parse only in-root regular JSON
        # artifacts and scan string values so encoded copies cannot evade the
        # raw byte check; malformed JSON is unsafe and refuses purge.
        if path.suffix.lower() == ".json":
            try:
                decoded = json.loads(raw_data.decode("utf-8"))
                if contains_semantic_needle(decoded):
                    return False
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                return False
        return True

    def scan_directory(directory: Path) -> bool:
        # Path.rglob deliberately suppresses child traversal errors.  Each
        # directory scan here is explicit and non-following, so a denied or
        # raced subtree is a preflight refusal rather than an omitted artifact.
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if reparse(path):
                    return False
                if entry.is_dir(follow_symlinks=False):
                    if not scan_directory(path):
                        return False
                elif entry.is_file(follow_symlinks=False):
                    if not scan_file(path):
                        return False
                else:
                    return False
        return True

    try:
        if reparse(pages_root.parent):
            return False
        try:
            os.stat(pages_root, follow_symlinks=False)
        except FileNotFoundError:
            return True
        if reparse(pages_root):
            return False
        if not pages_root.is_dir():
            return False
        return scan_directory(pages_root)
    except OSError:
        return False


def _preflight_pages_clean(conn: sqlite3.Connection, requested: list[str], data_dir: Path) -> bool:
    """Dry-run the connection-local purge before the live transaction.

    The clone sees the exact post-apply survivor set used for byte needles, so
    soon-to-be-deleted rows cannot accidentally sanction a page copy.
    """
    pages_root = data_dir / "pages"
    if not os.path.lexists(str(pages_root)):
        # Check the data-root/pages boundary before accepting absence: a
        # reparse point there must not turn a missing page tree into a
        # fail-open purge preflight.
        return _scan_page_artifacts(pages_root, [])
    clone = sqlite3.connect(":memory:")
    clone.row_factory = sqlite3.Row
    try:
        # Register vec0 before backup when the live schema contains its virtual
        # table; SQLite otherwise cannot materialize the snapshot safely.
        if _table_exists(conn, "memory_vec"):
            _load_vec(clone)
        conn.backup(clone)
        resolution = _resolve(clone, requested)
        clone_denylisted = _denylisted_ids(clone)
        if any(identifier not in clone_denylisted for identifier in resolution["missing"]):
            return False
        applied = _apply_purge_transaction(clone, resolution)
        needles = _needles(clone, applied)
        return _scan_page_artifacts(pages_root, needles)
    except (sqlite3.Error, OSError, RuntimeError, ValueError):
        return False
    finally:
        clone.close()


def compact_and_verify(
        store_path: Path, needles: list[str],
        excusable: _Excusable = _NOTHING,
) -> tuple[dict[str, int], list[str], list[str]]:
    """optimize -> VACUUM -> checkpoint (busy flag checked) -> verify.

    Returns the residue counts, the places that hold residue (the certain ones
    first), and the places that hold an excused word, a watched word or a part
    of the text. The caller must print the last."""

    def _open():
        c = _open_existing(store_path)
        c.execute("PRAGMA busy_timeout=30000")
        return c

    c = _open()
    try:
        # Old snapshots may predate the FTS table entirely; the delete trigger
        # is what keeps a real store in sync, so optimize only when present.
        has_fts = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_fts'"
        ).fetchone() is not None
        if has_fts:
            c.execute("INSERT INTO memory_fts(memory_fts) VALUES('optimize')")
            c.commit()
    finally:
        c.close()
    c = _open()
    try:
        c.execute("VACUUM")
        c.commit()
    finally:
        c.close()
    c = _open()
    try:
        row = c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row is not None and row[0] != 0:
            raise sqlite3.OperationalError(
                "wal_checkpoint busy=%r (log=%r, checkpointed=%r)" %
                (row[0], row[1], row[2]))
    finally:
        c.close()

    if not needles and not excusable.watched and not excusable.pairs:
        return {}, [], []
    forms = {n: [n] if n in excusable.words else _whole_text_forms(n)
             for n in needles}
    in_file = _byte_hits(store_path, forms)
    in_wal = _byte_hits(Path(str(store_path) + "-wal"), forms)
    search = _CellSearch(forms, excusable)
    search.run(store_path)
    residue: dict[str, int] = {}
    stray: dict[str, None] = {}
    copies: dict[str, None] = {}
    kept: dict[str, None] = {}
    explaining: dict[str, None] = {}
    for n in needles:
        places = search.places[n]
        if n not in in_file and n not in in_wal and not places:
            continue
        # An unexplained byte hit has no place, and is residue.
        if (n in excusable.words and places and all(places.values())
                and n not in in_wal and not search.copies):
            explaining.update(dict.fromkeys(places))
            continue
        residue[n] = max(in_file.get(n, 0) + in_wal.get(n, 0), 1)
        for place, is_kept in places.items():
            (kept if is_kept else stray)[place] = None
        if n in in_wal or not places:
            stray[store_path.name + ("-wal" if n in in_wal else "")] = None
        if n in excusable.words:
            copies.update(search.copies)
    for places in search.watched.values():
        explaining.update(places)
    explaining.update(search.quoted)
    if len(explaining) > 1:  # the rows of the index entries are listed
        explaining.pop("search index", None)
    return residue, list({**stray, **copies, **kept}), list(explaining)


# --------------------------------------------------------------------------
# Delivery-state family registry (issue #322)
# --------------------------------------------------------------------------
# Single source for WHICH file families under <data>/ops this client's
# scrubber owns. The dict documents MEMBERSHIP only — the procedural order
# of the per-family loops in scrub_ledgers below is the code's own and must
# never be derived from dict iteration. Keyed in the scrubber's phase order
# purely for readability; every consumer must look patterns up BY TOKEN.
SUPPORTED_DELIVERY_FAMILIES: dict[str, str] = {
    "ledger.tmp": "*.ledger.tmp.*",
    "tasktext.tmp": "*.tasktext.tmp.*",
    "signals.tmp": "*.signals.tmp.*",
    "reserve.tmp": "*.reserve.tmp.*",
    "obligations.tmp": "*.obligations.tmp.*",
    "receipt.tmp": ".zmem-receipt-*",
    "obligations": "*.obligations",
    "ack-history": "*.ack-history",
    "session-receipts": "*.session-receipts",
    "reserve": "resv-*.reserve",
    "ledger": "*.ledger",
    "tasktext": "*.tasktext",
    "ledger.seg": "*.ledger.seg.*",
}

# The delivery-state scan scope: every pattern the scrubber owns (from the
# registry, so a family is never scrubbed-but-unverified) PLUS the broad
# legacy ledger/reserve globs that also catch unknown newer-client
# variants (e.g. <hash>.ledger.seg2.<hex>). Needle bytes must not hide in
# ANY ops file this client would otherwise silently skip: the residue
# verify (_verify_ledgers_clean) and the skew preflight both enumerate
# exactly this list.
_VERIFY_SCOPE_PATTERNS = (
    tuple(SUPPORTED_DELIVERY_FAMILIES.values())
    + ("*.ledger*", "*.reserve"))

# Test-only seam (frozen contract in tests/test_p07_version_skew.py):
# when set to a comma-separated list of family tokens, EXACTLY that set is
# the supported delivery-state family set, replacing the built-in default
# wherever the supported set is consulted (doctor skew detection, purge
# preflight, scrub-family gating). Unknown tokens fail loud.
_SEAM_ENV = "ZMEM_TEST_LEDGER_FAMILIES"


def supported_delivery_families() -> tuple[str, ...]:
    """Effective supported delivery-state family tokens.

    Default: every family in SUPPORTED_DELIVERY_FAMILIES, in registry
    order. ZMEM_TEST_LEDGER_FAMILIES (test seam) replaces the set; an
    unknown token raises ValueError so a typo'd seam can never silently
    fall back to defaults. Callers at CLI/doctor boundaries catch the
    ValueError and refuse/degrade with the token named.
    """
    raw = os.environ.get(_SEAM_ENV)
    if raw is None:
        return tuple(SUPPORTED_DELIVERY_FAMILIES)
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    unknown = [t for t in tokens if t not in SUPPORTED_DELIVERY_FAMILIES]
    if unknown:
        raise ValueError(
            "ZMEM_TEST_LEDGER_FAMILIES has unknown token(s): %s "
            "(known: %s)" % (", ".join(unknown),
                             ", ".join(SUPPORTED_DELIVERY_FAMILIES)))
    if not tokens:
        raise ValueError("ZMEM_TEST_LEDGER_FAMILIES is set but empty")
    return tuple(tokens)


def unsupported_delivery_state_files(data_dir: Path) -> list[str]:
    """Ops-dir files the running client cannot scrub (version skew).

    Returns the sorted names of files under <data>/ops that match the
    residue-verify scope but NO pattern of the effective supported family
    set — the exact set that would make purge's fail-closed residue verify
    fire AFTER the store deletion (issue #322 AC2) and that doctor must
    surface as delivery-state skew (AC1).

    Enumeration uses os.scandir, NOT Path.glob: pathlib's wildcard
    traversal swallows PermissionError (pathlib.py ~:353-375 on this
    runtime), which would silently convert an uninspectable directory into
    "no skew". A genuinely absent ops dir is clean (no delivery state at
    all); every other inspection failure propagates to the caller, which
    fails closed.

    The seam is validated BEFORE the absent-dir early return (review
    finding, PR round 1): an invalid ZMEM_TEST_LEDGER_FAMILIES token must
    refuse at the caller's boundary (purge exit 2, doctor warn) even when
    no ops dir exists — validating only after the early return let the
    token error surface post-deletion inside scrub_ledgers instead.
    """
    supported = supported_delivery_families()
    ops = data_dir / "ops"
    if not ops.exists():
        return []
    if not ops.is_dir():
        # A file named "ops" is an inspection failure, not "no skew".
        raise NotADirectoryError(str(ops))
    patterns = [SUPPORTED_DELIVERY_FAMILIES[t] for t in supported]
    unsupported: list[str] = []
    with os.scandir(ops) as it:
        for entry in it:
            name = entry.name
            if not any(fnmatch.fnmatch(name, p) for p in _VERIFY_SCOPE_PATTERNS):
                continue
            if any(fnmatch.fnmatch(name, p) for p in patterns):
                continue
            unsupported.append(name)
    return sorted(unsupported)


# --------------------------------------------------------------------------
# Ledger scrub
# --------------------------------------------------------------------------

def scrub_ledgers(data_dir: Path, drop_ids: set[str],
                  needles: list[str]) -> dict[str, int]:
    """Drop purged/derived-deleted ids' entries and any needle-bearing entry
    from <data>/ops/*.ledger and the issue-#252 JSONL segments
    (*.ledger.seg.*); delete orphaned .ledger.tmp.* and .signals.tmp.*
    partial writes. FAIL-CLOSED: an unwritable ledger — or an OSError while
    reading a segment — raises (AC7 is unconditional); a segment that
    vanished mid-scrub or whose bytes are not decodable is SKIPPED, exactly
    like the reader skips those states (the byte-level residue verify still
    scans skipped files); a file with no matching entries is left untouched
    (a segment with only torn lines is cleaned). Every file is
    tried before the scrub raises, and the error names each file that
    failed (issue #711)."""
    # Issue #322: validate the seam BEFORE the absent-ops early return so
    # an invalid token can never silently no-op the scrub (the CLI
    # preflight already refuses, but this is a public function).
    families = supported_delivery_families()
    ops = data_dir / "ops"
    stats = {"files_scrubbed": 0, "entries_dropped": 0, "tmp_removed": 0,
             "segments_skipped": 0}
    if not ops.is_dir():
        return stats
    failed: list[str] = []

    @contextlib.contextmanager
    def _isolated(path: Path):
        """Issue #711: one bad file must not stop the scrub of the others.
        The failures are raised together at the end."""
        try:
            yield
        except Exception as exc:  # noqa: BLE001 - reported below
            failed.append("%s: %s" % (_esc(path.name), _esc(exc)))

    # The effective supported family set gates every phase
    # below (single source: SUPPORTED_DELIVERY_FAMILIES + the
    # ZMEM_TEST_LEDGER_FAMILIES seam). Loop ORDER is this function's own
    # and is never derived from the registry's key order.
    patterns = {tok: SUPPORTED_DELIVERY_FAMILIES[tok] for tok in families}

    def _family(token: str):
        pat = patterns.get(token)
        return ops.glob(pat) if pat is not None else ()
    for path in _family("ledger.tmp"):
        # Issue #252: record()'s segment publication and the segment scrub
        # below both stage through this tmp family, so a writer's os.replace
        # can win the glob-to-unlink race. Same benign-race posture as the
        # #258 signals family below: never an abort condition for the
        # fail-closed LEDGER scrub that follows.
        try:
            path.unlink()
            stats["tmp_removed"] += 1
        except OSError:
            pass
    # #258: the per-session signal-state sidecar writes through the same
    # uuid-suffixed tmp pattern; reap its crashed-write orphans alongside
    # the ledger ones so ops/ never leaks either family. Best-effort, unlike
    # the ledger scrub below: this family is written on EVERY quiet Stop of
    # EVERY session, so a tmp vanishing between the glob and this unlink
    # (the writer os.replace won) is a benign race that must neither abort
    # the purge (the scrub is fail-closed for LEDGERS only) nor disturb a
    # live writer (review PRR-002).
    # Issue #253: park_task_text stages through the same uuid-suffixed tmp
    # pattern inside _atomic_write_json, and a launcher watchdog SIGKILL
    # between os.open and os.replace orphans it until a reaper collects
    # it: THIS scrub matches *.tasktext.tmp.* immediately (issue #336) and
    # the backup age sweep matches the same shapes as a backstop.
    for path in _family("tasktext.tmp"):
        try:
            path.unlink()
            stats["tmp_removed"] += 1
        except OSError:
            pass
    for path in _family("signals.tmp"):
        try:
            path.unlink()
            stats["tmp_removed"] += 1
        except OSError:
            pass
    # Issue #284 (T-05): reservation sidecars stage through
    # _atomic_write_json's uuid tmp pattern; reap crashed-write orphans so
    # ops/ never leaks the family (the .tasktext.tmp.* precedent).
    for path in _family("reserve.tmp"):
        try:
            path.unlink()
            stats["tmp_removed"] += 1
        except OSError:
            pass

    # Interrupted atomic writes have no committed state to preserve.
    for token in ("obligations.tmp", "receipt.tmp"):
        for path in _family(token):
            with _isolated(path):
                try:
                    path.unlink()
                    stats["tmp_removed"] += 1
                except FileNotFoundError:
                    pass

    from storelib import obligations, session_receipt

    folded_needles = tuple(_fold_needle(needle) for needle in needles)
    for token, key, cap in (("obligations", None, obligations._MAX_BYTES),
                            ("ack-history", "acks", session_receipt._MAX_ACK_BYTES),
                            ("session-receipts", "receipts", session_receipt._MAX_RECEIPT_BYTES)):
        for path in _family(token):
            with _isolated(path):
                try:
                    with path.open("rb") as stream:
                        data = stream.read(cap + 1)
                except FileNotFoundError:
                    continue
                if len(data) > cap:
                    raise ValueError(f"{token} sidecar exceeds its byte limit")
                doc = json.loads(data)
                rows = doc if key is None else doc.get(key) if isinstance(doc, dict) else None
                if not isinstance(rows, list):
                    raise ValueError(f"invalid {token} sidecar")
                kept = []
                changed = False
                for row in rows:
                    if isinstance(row, dict):
                        if token == "obligations":
                            operation = _ascii_fold(str(row.get("operation") or ""))
                            memory_id = row.get("memory_id")
                            if ((isinstance(memory_id, str) and memory_id in drop_ids)
                                    or any(needle in operation for needle in folded_needles)):
                                changed = True
                                stats["entries_dropped"] += 1
                                continue
                        elif (token == "ack-history" and isinstance(row.get("id"), str)
                              and row["id"] in drop_ids):
                            changed = True
                            stats["entries_dropped"] += 1
                            continue
                        elif token == "session-receipts":
                            receipt_changed = False
                            for field in ("acknowledged_ids", "cited_ids", "citations"):
                                ids = row.get(field)
                                if isinstance(ids, list):
                                    filtered = [value for value in ids if not isinstance(value, str) or value not in drop_ids]
                                    receipt_changed |= len(filtered) != len(ids)
                                    row[field] = filtered
                            if receipt_changed and row.get("status") == "scanning":
                                # The scan runs outside this lock. Retire its
                                # pre-purge acknowledgement snapshot before replay.
                                row["status"] = "provisional"
                                row.pop("owner_pid", None)
                                row.pop("owner_birth", None)
                            changed |= receipt_changed
                    kept.append(row)
                if changed:
                    if key is None:
                        _atomic_write_json(str(path), kept)
                    elif not session_receipt._write(str(path), key, kept):
                        raise OSError(f"failed to scrub {token} sidecar")
                    stats["files_scrubbed"] += 1
    # Issue #284 (T-05): reservation sidecars carry entry_text fuel, so
    # they follow the FULL ledger scrub law (drop_ids AND folded-needle
    # entries removed; an emptied reservation file is deleted) — otherwise
    # the fail-closed *.reserve verify below could never complete.
    for path in _family("reserve"):
        with _isolated(path):
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            rows = doc.get("rows") if isinstance(doc, dict) else None
            if not isinstance(rows, list):
                continue
            kept = [
                r for r in rows
                if isinstance(r, dict)
                and str(r.get("id", "")) not in drop_ids
                and not any(_fold_needle(n) in _ascii_fold(str(r.get("text", "")))
                            for n in needles)
            ]
            if len(kept) != len(rows):
                doc["rows"] = kept
                # #252 discipline (PRR-001 parity with the *.ledger scrub
                # below): rewrite through the atomic JSON writer, never a
                # plain truncate-write that can tear on a crash.
                _atomic_write_json(str(path), doc)
                stats["files_scrubbed"] += 1
            if not kept:
                try:
                    path.unlink()
                    stats["entries_dropped"] += 1
                except OSError:
                    pass
    for path in _family("ledger"):
        with _isolated(path):
            doc = json.loads(path.read_text(encoding="utf-8"))
            entries = doc.get("entries")
            if not isinstance(entries, list):
                continue
            kept = []
            for e in entries:
                if isinstance(e, dict):
                    if e.get("id") in drop_ids:
                        stats["entries_dropped"] += 1
                        continue
                    text = _ascii_fold(str(e.get("text") or ""))
                    if any(_ascii_fold(n) in text for n in needles):
                        stats["entries_dropped"] += 1
                        continue
                kept.append(e)
            if len(kept) == len(entries):
                continue
            doc["entries"] = kept
            # PRR-001: reuse the delivery-ledger atomic writer so the scrubbed
            # ledger keeps its 0600-at-open + fsync + chmod contract (a plain
            # write_text + replace regressed the file to umask perms).
            _atomic_write_json(str(path), doc)
            stats["files_scrubbed"] += 1
    # Issue #253: the parked delegation stash (<hash>.tasktext) holds
    # untrusted host prose and previously had NO operator deletion path —
    # doctor never inventoried it, every clear preserved it (by design), and
    # only the whole-ops-dir age sweep removed it. Give purge the same
    # needle scrub so an operator can remove content the normal way. The
    # entry shape is {agent_id, text, ts}, so only the folded-needle law
    # applies (there are no memory ids to drop by). Entries left with no
    # text are dropped; an emptied file is removed. Best-effort like the
    # tmp reaps: an unreadable stash must not abort a fail-closed scrub.
    for path in _family("tasktext"):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            entries = doc.get("entries") if isinstance(doc, dict) else None
            if not isinstance(entries, list):
                continue
            kept = []
            for e in entries:
                if isinstance(e, dict):
                    folded = _ascii_fold(str(e.get("text") or ""))
                    if any(_ascii_fold(n) in folded for n in needles):
                        stats["entries_dropped"] += 1
                        continue
                kept.append(e)
            if len(kept) == len(entries):
                continue
            if kept:
                doc["entries"] = kept
                _atomic_write_json(str(path), doc)
            else:
                path.unlink()
            stats["files_scrubbed"] += 1
        # A stash written by an older build, hand-edited, or torn by a crash
        # must not take the fail-closed LEDGER scrub down with it — the
        # reader (_load_tasktext) tolerates exactly these states, so the
        # scrub must too. ValueError covers JSONDecodeError; AttributeError
        # covers a non-dict payload. Note JSONDecodeError IS a ValueError,
        # which the outer ledger handler treats as a scrub failure, so it
        # has to be caught here rather than allowed to escape.
        except (OSError, ValueError, AttributeError):
            pass
    # Issue #252: the per-call JSONL segments (<hash>.ledger.seg.<hex>)
    # carry the same scrub laws as the base ledger — drop_ids and folded
    # needles die here too, or _verify_ledgers_clean's *.ledger* byte scan
    # would fail every purge that touches a session with live segments.
    # FAIL-CLOSED for the FILE (an unreadable segment raises, like the
    # ledger branch); torn/malformed LINES are dropped per the reader law
    # (segments are not fsynced — a crash-torn tail is legitimate). The
    # rewrite stages through <hash>.ledger.tmp.<hex> so the orphan reap
    # above covers a crashed scrub. Disclosed residual: the rewrite is not
    # lock-protected, so it can re-create a segment a concurrent
    # compaction/clear just unlinked — over-suppression in the benign
    # direction, reaped by the next sweep/compaction.
    for path in _family("ledger.seg"):
        with _isolated(path):
            try:
                raw = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                # Issue #252 review (P-008 round 2 / Copilot): compaction or a
                # clear can unlink a segment between this glob and the read —
                # the same benign race the tmp/signals reaps above tolerate.
                # Skipping is consistent with the reader law (a removed
                # segment can no longer serve rows) and keeps a concurrent
                # writer from crashing the fail-closed purge.
                continue
            except UnicodeDecodeError:
                # A crash-torn multi-byte sequence is the documented expected
                # case for non-fsynced segments, and the reader skips exactly
                # this state. Scrub follows the same law; the byte-level
                # residue verify below still scans the file, so needle bytes
                # cannot hide in a skipped segment (issue #252 review P-008).
                stats["segments_skipped"] = stats.get("segments_skipped", 0) + 1
                continue
            kept_lines: list[str] = []
            changed = False
            for line in raw.splitlines():
                if not line.strip():
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    changed = True  # torn tail — drop it
                    continue
                if not isinstance(e, dict):
                    changed = True
                    continue
                if e.get("id") in drop_ids:
                    stats["entries_dropped"] += 1
                    changed = True
                    continue
                text = _ascii_fold(str(e.get("text") or ""))
                if any(_ascii_fold(n) in text for n in needles):
                    stats["entries_dropped"] += 1
                    changed = True
                    continue
                kept_lines.append(line)
            if not changed:
                continue
            if not kept_lines:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass  # unlinked by compaction/clear mid-scrub — benign
            else:
                stem = path.name.split(".ledger.seg.")[0]
                tmp = ops / f"{stem}.ledger.tmp.{uuid.uuid4().hex}"
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                             0o600)
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    f.write("".join(line + "\n" for line in kept_lines))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(str(tmp), str(path))
            stats["files_scrubbed"] += 1
    if failed:
        raise RuntimeError("; ".join(failed))
    return stats


def _verify_needle_variants(needle: str) -> list[bytes]:
    """Byte variants one needle can take on the scanned surfaces (issue
    #284 review round 2, finding 7): ledger/reservation entry text is
    whitespace-collapsed and lowercased at write time
    (delivery_ledger.entry_text), the scrub matches on the ascii fold, and
    json.dump escapes non-ASCII to \\uXXXX — so the raw needle bytes alone
    miss multi-line, accented and non-ASCII residue. A scrub regression
    must never verify clean just because the encoding differs."""
    collapsed = " ".join(needle.split()).lower()
    folded = _ascii_fold(needle)
    texts: list[str] = []
    for t in (needle.lower(), collapsed, folded):
        if t and t not in texts:
            texts.append(t)
    out: list[bytes] = []
    for t in texts:
        raw = t.encode("utf-8")
        if raw not in out:
            out.append(raw)
        escaped = json.dumps(t).encode("utf-8")[1:-1]
        if escaped and escaped not in out:
            out.append(escaped)
    return out


def _sidecar_text(raw: bytes) -> tuple[str, list[str]] | None:
    """The folded (known field names, everything else) of a JSON or JSON
    Lines sidecar, or None when the file is not such a document."""
    names: list[str] = []
    rest: list[str] = []

    def pairs(items):
        # Not a dict: a repeated name must not hide the first value.
        for name, _ in items:
            (names if name in _SIDECAR_FIELDS else rest).append(_fold(name))
        return [value for _, value in items]

    try:
        text = raw.decode("utf-8")
        try:
            stack = [json.loads(text, object_pairs_hook=pairs)]
        except ValueError:
            names.clear()
            rest.clear()
            stack = [json.loads(line, object_pairs_hook=pairs)
                     for line in text.splitlines() if line.strip()]
    except (ValueError, RecursionError):
        return None
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        else:
            rest.append(_fold(str(item)))
    return "\n".join(names), rest


def _only_a_field_name(word: str, text: tuple[str, list[str]] | None,
                       pairs: frozenset[tuple[str, str]]) -> bool:
    if text is None or word not in text[0]:
        return False
    return all(_is_plain(item) and word not in item
               and pairs.isdisjoint(_pairs(item)) for item in text[1])


def _verify_ledgers_clean(
        data_dir: Path, needles: list[str],
        excusable: _Excusable = _NOTHING,
        excused: list[str] | None = None) -> dict[str, int]:
    """Count needle bytes per delivery-state file. An excusable word that only
    a known FIELD NAME holds ("citation" in "citations") is the client's own
    vocabulary (issue #711); ``excused`` then receives a note to print."""
    residue: dict[str, int] = {}
    ops = data_dir / "ops"
    if not ops.is_dir():
        return residue
    variants = [(n, v) for n in needles for v in _verify_needle_variants(n)]
    seen: set = set()
    for pattern in _VERIFY_SCOPE_PATTERNS:
        for path in ops.glob(pattern):
            if path.name in seen:
                continue
            seen.add(path.name)
            raw = path.read_bytes()
            data = raw.lower()
            hits = [(n, c) for n, v in variants
                    if (c := data.count(v.lower()))]
            text = (_sidecar_text(raw)
                    if any(n in excusable.words for n, _ in hits) else None)
            for n, c in hits:
                if n in excusable.words and _only_a_field_name(
                        excusable.words[n], text, excusable.pairs):
                    if excused is not None:
                        excused.append("sidecar field names")
                    continue
                residue[str(path.name)] = residue.get(str(path.name), 0) + c
    return residue


# --------------------------------------------------------------------------
# Backup snapshot scrub
# --------------------------------------------------------------------------

def _alias_target(path: Path, root: Path | None = None) -> tuple[str, str] | None:
    """The kind and the description of an ALIAS, or None for an ordinary
    file.

    Two alias kinds defeat the backup tree's containment:

    - a SYMLINK (or a Windows reparse point / junction): the path
      resolves to a file in ANOTHER directory;
    - a HARD LINK: the path resolves to itself, but the same inode is
      reachable under another name, so a write to it lands there too.

    The comparison is made against the PARENT's resolved path, so it is
    not fooled by the case or the short/long form of the directory's own
    name.
    """
    try:
        parent_real = os.path.realpath(str(path.parent))
        target_real = os.path.realpath(str(path))
    except OSError:
        return None
    # The root (the backup directory the scrub is pointed at) is the
    # boundary: the snapshot must resolve to a file DIRECTLY inside the
    # resolved root. The PARENT-relative comparison alone would let a
    # snapshot reached through a symlinked sub-directory slip past it.
    if root is not None:
        try:
            root_real = os.path.realpath(str(root))
        except OSError:
            return None
        expected = os.path.join(root_real, os.path.basename(str(path)))
    else:
        expected = os.path.join(parent_real, os.path.basename(str(path)))
    if os.path.normcase(target_real) != os.path.normcase(expected):
        return ("a symlink or a reparse point",
                "it resolves to %s" % target_real)
    try:
        nlink = os.stat(str(path)).st_nlink
    except OSError:
        return None
    if nlink > 1:
        return ("a hard link",
                "the same file is reachable under %d names" % nlink)
    return None


def _is_gone(path: Path) -> bool:
    """True when the directory can be read and holds neither the snapshot nor
    a WAL or journal of it."""
    try:
        names = set(os.listdir(path.parent))
    except OSError:
        return False
    return not names & {path.name + end for end in ("", "-wal", "-journal")}


def _scrub_snapshot(path: Path, chain: list[str],
                    needles: list[str],
                    root: Path | None = None,
                    contents: frozenset[str] = frozenset(),
                    retry: bool = False) -> dict[str, str]:
    """Apply the SAME remediation inside one snapshot file, in place.

    Old-schema snapshots skip tables they do not have. The scrub never
    schema-migrates a snapshot: purged_id rows are inserted only when the
    table already exists."""
    # F-016: an ALIAS must never be scrubbed. This scrub rewrites the
    # snapshot IN PLACE (the purge transaction below and the VACUUM in
    # compact_and_verify), so a symlink/junction standing in for a
    # snapshot -- or a hard link to a file outside the tree -- would have
    # the delete and the rewrite land on a file the operator never
    # nominated, OUTSIDE the sanctioned backup tree. Refuse it BEFORE any
    # connection: the flag's contract is completeness ("no residue"), so
    # an unscrubbed snapshot must not be reported as clean. The caller
    # turns the refusal into the flag's own "backup scrub failed" exit.
    alias = _alias_target(path, root)
    if alias is not None:
        kind, detail = alias
        return {"snapshot": path.name, "status": "refused",
                "detail": "the snapshot is an ALIAS (%s; %s) - refusing to "
                          "scrub it, because the scrub rewrites the file in "
                          "place and would modify a file outside the backup "
                          "tree" % (kind, detail)}
    conn = _open_existing(path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        # Pre-v9 snapshots lack the lineage/dedup columns the resolution
        # reads; fail that snapshot with a named remediation, not a traceback.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memory)")}
        missing_cols = {"update_of", "merged_from", "content_norm"} - cols
        if missing_cols:
            raise RuntimeError(
                "snapshot %s predates the v9 schema (missing %s); cannot "
                "scrub it in place - restore it to a scratch store, or "
                "delete it and re-run --scrub-backups" % (
                    path.name, ", ".join(sorted(missing_cols))))
        res = _resolve(conn, chain)
        res["missing"] = []  # ids absent from an older snapshot are fine
        res["chain"] = [i for i in res["chain"]
                        if conn.execute("SELECT 1 FROM memory WHERE id=?",
                                        (i,)).fetchone() is not None]
        if not res["chain"]:
            # An earlier run can have deleted the rows here and then failed
            # to compact, which leaves the text in free pages. Only a
            # snapshot whose own deny-list rules that out is skipped.
            if not retry or (_table_exists(conn, "purged_id")
                             and not _denylisted_ids(conn) & set(chain)):
                return {"snapshot": path.name, "status": "skipped",
                        "detail": "no purged id present"}
            applied = None
        else:
            applied = _apply_purge_transaction(conn, res)
        # A retry may reach a snapshot after the live store no longer has the
        # deleted row, so the caller cannot supply its plaintext needle. The
        # snapshot still has the original row; derive its local fingerprints
        # before closing it rather than accepting a false clean result.
        local_needles = [] if applied is None else sorted(
            set(needles) | set(_needles(conn, applied)))
        if applied is not None:
            contents = contents | _purged_contents(applied)
    finally:
        conn.close()

    residue, places, explaining = compact_and_verify(
        path, local_needles, _excusable(local_needles, contents))
    conn = _open_existing(path)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    if integrity != "ok":
        raise RuntimeError(
            "snapshot %s integrity_check=%s after scrub" % (path.name, integrity))
    if residue:
        raise RuntimeError(
            "snapshot %s holds %d needle byte(s) after scrub, found in: %s%s"
            % (path.name, sum(residue.values()), _capped(places),
               "; words of the text are also in: " + _capped(explaining)
               if explaining else ""))
    if applied is None:
        return {"snapshot": path.name, "status": "compacted",
                "detail": "integrity ok; no purged row present, so the text "
                          "was not searched for"}
    if explaining:
        return {"snapshot": path.name, "status": "scrubbed",
                "detail": "integrity ok; WARNING - words of the purged text "
                          "are also in kept text: %s"
                          % _capped(explaining)}
    return {"snapshot": path.name, "status": "scrubbed",
            "detail": "integrity ok, no residue"}


# --------------------------------------------------------------------------
# CLI entry
# --------------------------------------------------------------------------

def _purge_has_active_writers() -> bool:
    live = _cleanup_stale_writer_leases()
    if not live:
        return False
    print("[zmem] purge REFUSED: a normal writer is currently "
          "active; re-run when it finishes", file=sys.stderr)
    for lease in live[:5]:
        print("[zmem]   active writer lease: %s" % lease.name, file=sys.stderr)
    return True


def _check_restore_artifacts(
    backup_dir: Path, *, strict: bool, live_purge_applied: bool = False
) -> int:
    try:
        paths = sorted(
            path for pattern in ("restore-forensic-*", "restore-work-*")
            for path in backup_dir.glob(pattern) if path.is_dir()
        )
        if strict:
            paths.extend(sorted(_restore_stash_dirs(STORE_PATH)))
    except OSError as exc:
        label = "FAILED" if strict else "WARNING"
        print(f"[zmem] purge {label}: could not inspect restore recovery "
              f"artifacts: {_esc(exc)}", file=sys.stderr)
        status = 6
    else:
        if not paths:
            return 0
        print("[zmem] purge: WARNING: --scrub-backups found restore recovery "
              "artifacts it does NOT scrub; they can hold pre-restore bytes of "
              "purged content — inspect and remove them, then re-run:",
              file=sys.stderr)
        for path in paths:
            print(f"  {_esc(path)}", file=sys.stderr)
        status = 7
    if not strict:
        return 0
    phase = "was applied" if live_purge_applied else "was not applied"
    print(f"[zmem] purge: live purge {phase} in this run", file=sys.stderr)
    return status


def _capped(places) -> str:
    """At most _MAX_LISTED places, and how many more there are."""
    places = list(places)
    more = len(places) - _MAX_LISTED
    return ", ".join(_esc(p) for p in places[:_MAX_LISTED]) + (
        " and %d more" % more if more > 0 else "")


def _why(exc: Exception) -> str:
    """The text of an unexpected exception can quote what it failed on."""
    if isinstance(exc, (sqlite3.Error, OSError, RuntimeError, ValueError)):
        return _esc(exc)
    return type(exc).__name__


def _print_warnings(warnings: list[str], stream) -> None:
    own = [w for w in warnings if w.endswith(_STORE_WORDS)]
    rows = [w for w in warnings if not w.endswith(_STORE_WORDS)]
    for w in rows[:_MAX_LISTED]:
        print("[zmem] purge: WARNING - surviving %s still quotes "
              "purged-content tokens (kept by design; remove it too "
              "if that is not intended)" % w, file=stream)
    if len(rows) > _MAX_LISTED:
        print("[zmem] purge: WARNING - %d more surviving row(s) still quote "
              "purged-content tokens" % (len(rows) - _MAX_LISTED), file=stream)
    if own:
        print("[zmem] purge: WARNING - words of the purged text are also in "
              "the store's own words or namespaces: %s"
              % ", ".join(own), file=stream)


def _print_snapshots(snapshots: list[dict[str, str]], stream) -> None:
    for s in snapshots:
        print("[zmem] purge: %s %s (%s)" % (
            s["status"], s["snapshot"], s["detail"]), file=stream)
    excused = sum("WARNING -" in s["detail"] for s in snapshots)
    if excused:
        print("[zmem] purge: WARNING - %d snapshot(s) still hold words of the "
              "purged text in kept text (see the lines above)" % excused,
              file=stream)
    gone = sum(s["status"] == "gone" for s in snapshots)
    if gone:
        print("[zmem] purge: WARNING - %d snapshot(s) disappeared during the "
              "purge and were not scrubbed. A moved copy can still hold the "
              "purged text: move it back and run the same command again"
              % gone, file=stream)


def _print_edited(paths: list[str], stream) -> None:
    if paths:
        print("[zmem] purge: WARNING - an edited copy of an installed "
              "procedure was kept and can still hold the purged text: %s. "
              "Unless it is in a '-retired' directory, it is still installed "
              "and active. Check it, and delete it if it has the text"
              % _capped(paths), file=stream)


def _report_failures(failures: list[tuple[int, str]]) -> int:
    """Print every failure of one run together; return the first exit code."""
    for _, message in failures:
        print("[zmem] purge FAILED: %s" % message, file=sys.stderr)
    print("[zmem] purge: every other clean-up step ran. Fix what is named "
          "above, then run the same command again to repeat the clean-up "
          "steps. Keep the ids in the purged_id deny-list: a run without them "
          "is refused as an unknown id. The second run no longer has the text, "
          "so it does NOT search the live store: its exit 0 does not show that "
          "the places named above are clean. Check them yourself",
          file=sys.stderr)
    return failures[0][0]


def cmd_purge(*, ids: list[str], scrub_backups: bool = False,
              strict_scrub: bool = False, out_dir: str | None = None,
              as_json: bool = False) -> int:
    """`store.py purge --id <id> [...] [--scrub-backups --out-dir DIR]`.

    Exit ladder: 0 no residue found (a WARNING names what a kept row still
    shares with the text); 2 bad usage (incl. an invalid
    ZMEM_TEST_LEDGER_FAMILIES token); 3 unknown id; 4 maintenance, schema,
    backup, consolidate, live-connection, or live-writer refusal;
    5 residue detected OR the delivery-state skew refusal (an ops file family this client cannot
    scrub — in that case NOTHING was deleted, the store was not even
    opened, and no purged_id rows exist); 6 compaction/scrub failure;
    7 strict scrub found restore-forensic or restore-work directories in
    the backup directory or restore-stash directories beside the store.
    Strict recovery check failures report whether the live purge was applied.

    After the deletion commits, every clean-up step runs even when an earlier
    one failed; the exit code is that of the FIRST failure (issue #711)."""
    from storelib import schema as schema_mod

    if not ids:
        print("[zmem] purge: --id is required (repeatable); pass ids ONLY, "
              "never secret text - hooked sessions record tool input into "
              "evidence rows", file=sys.stderr)
        return 2
    if strict_scrub and not scrub_backups:
        print("[zmem] purge: --strict-scrub requires --scrub-backups", file=sys.stderr)
        return 2
    if scrub_backups:
        if out_dir == "":
            print("[zmem] purge: --out-dir must not be empty", file=sys.stderr)
            return 2
        from storelib.backup import _backup_dir
        out_dir = str(_backup_dir(out_dir))
        print("[zmem] purge: scrubbing backup directory %s" % out_dir,
              file=sys.stderr)
    bdir = Path(out_dir) if scrub_backups else None
    if bdir is not None:
        # PRR-006/F3: validate the backup dir BEFORE any lock or mutation so
        # a UNC/network/OneDrive path is a clean pre-flight refusal (matching
        # cmd_restore's overwrite guard) instead of a post-mutation failure.
        from storelib.schema import _host
        if _host is not None:
            try:
                _host.assert_local_fs(bdir)
            except ValueError as e:
                print("[zmem] purge REFUSED: %s" % e, file=sys.stderr)
                return 4

    # Like restore, hold maintenance while draining admitted connections
    # before taking schema. A connection already admitted can still need
    # schema and can register its writer lease while maintenance is held.
    m_token = _acquire_maintenance_lock_with_liveness()
    if m_token is None:
        print("[zmem] purge REFUSED: another maintenance operation "
              "(restore, purge) is active; re-run when it finishes",
              file=sys.stderr)
        return 4
    s_token = b_token = c_token = None
    try:
        # Restore and purge share the maintenance lock for this store.
        # Refuse an incomplete strict scrub before touching live data.
        if strict_scrub and bdir is not None:
            artifact_status = _check_restore_artifacts(bdir, strict=True)
            if artifact_status:
                return artifact_status
        if _purge_has_active_writers():
            return 4
        if not _wait_for_open_connections():
            print("[zmem] purge REFUSED: a store connection is active - "
                  "store untouched; re-run when it finishes", file=sys.stderr)
            return 4
        # Issue #357: a dead schema-lock holder is broken instead of
        # blocking purge for the stale window; a live holder keeps the
        # identical bounded wait and refusal below.
        s_token = _acquire_schema_lock_with_liveness(
            wait_seconds=SCHEMA_LOCK_WAIT_SECONDS,
            poll_seconds=SCHEMA_LOCK_POLL_SECONDS)
        if s_token is None:
            print("[zmem] purge REFUSED: store initialization or migration "
                  "is running; re-run when it finishes", file=sys.stderr)
            return 4
        b_token = _acquire_lock("backup", BACKUP_LOCK_STALE_SECONDS)
        if b_token is None:
            print("[zmem] purge REFUSED: a backup is currently running - "
                  "re-run when it finishes", file=sys.stderr)
            return 4
        c_token = _acquire_lock("consolidate", CONSOLIDATE_LOCK_STALE_SECONDS)
        if c_token is None:
            print("[zmem] purge REFUSED: a consolidation is currently "
                  "running - re-run when it finishes", file=sys.stderr)
            return 4
        if _purge_has_active_writers():
            return 4

        # Issue #322 AC2: fail closed BEFORE any store access when the
        # ops dir holds delivery-state files this client cannot scrub (a
        # newer client's family). Without this preflight the residue
        # verify at the END of the purge converts "exit 5" into "exit 5
        # with the store deletion already committed". Placed before
        # connect()/init_db so a refusal performs ZERO store writes (the
        # refusal message's "store is untouched" is literally true), and
        # unconditionally so the empty-chain scrub-retry path passes
        # through it too. Inspection failures are NOT "no skew": the
        # helper propagates them (os.scandir, never Path.glob) and we
        # refuse with the store intact rather than delete what we could
        # not inspect.
        try:
            unsupported = unsupported_delivery_state_files(STORE_PATH.parent)
        except ValueError as e:
            # Misconfigured test seam (ZMEM_TEST_LEDGER_FAMILIES) is
            # usage-class: refuse pre-transaction, never a traceback,
            # never a silent default.
            print("[zmem] purge REFUSED: %s" % e, file=sys.stderr)
            return 2
        except OSError as e:
            print("[zmem] purge REFUSED: delivery-state inspection "
                  "failed (%s) - the store is untouched; re-run after "
                  "making %s listable" % (
                      e, STORE_PATH.parent / "ops"), file=sys.stderr)
            return 5
        if unsupported:
            print("[zmem] purge REFUSED: %d delivery-state file(s) under "
                  "ops/ belong to a family this zmem client does not "
                  "support (a newer client may have upgraded the on-disk "
                  "delivery-state layout): %s%s - the store is untouched; "
                  "recovery: upgrade zmem on this host, or quiesce writers "
                  "and delete the unsupported files listed above" % (
                      len(unsupported),
                      ", ".join(unsupported[:5]),
                      " ..." if len(unsupported) > 5 else ""),
                  file=sys.stderr)
            return 5

        conn = schema_mod.connect()
        try:
            schema_mod.init_db(conn)
            # PRR-X2: purge may be the very first command run on a store
            # upgraded from pre-0.71 — init_db does not create purged_id
            # (only migrate does), and a silent deny-list no-op here would
            # lose the recording behind a success exit.
            schema_mod._ensure_purged_table(conn)
            try:
                res = _resolve(conn, ids)
            except RuntimeError as e:
                # AC6 refusal: a keeper row still quotes the purged text
                # and can neither be rewritten nor deleted autonomously.
                # Nothing was modified; the named row needs operator action
                # first.
                print("[zmem] %s" % e, file=sys.stderr)
                return 4
            denylisted = _denylisted_ids(conn)
            unknown = [i for i in res["missing"] if i not in denylisted]
            if unknown:
                print("[zmem] purge REFUSED: unknown id(s): %s"
                      % ", ".join(unknown), file=sys.stderr)
                return 3
            # Pages are immutable derived copies outside SQLite. Derive the
            # exact post-purge needles in a clone, then refuse before mutating
            # live state if any safe-to-read page artifact still carries one.
            if res["chain"] and not _preflight_pages_clean(conn, ids, STORE_PATH.parent):
                print("[zmem] purge REFUSED: page artifacts require explicit operator cleanup before purge",
                      file=sys.stderr)
                return 4
            retry_ids = [i for i in ids if i in denylisted]
            # A retry must reach the older versions too (backups can predate
            # the update that made the requested id).
            retry_run_ids = _same_run_ids(conn, retry_ids) if retry_ids else []
            namespaces = _touched_namespaces(conn, res)
            if len(namespaces) > 1:
                doomed = dict.fromkeys(res["chain"] + [
                    sd["summary_id"] for sd in res["summary_deletes"]])
                print("[zmem] purge: will remove %d row(s) (%s) and touch %d "
                      "namespaces: %s" % (
                          len(doomed), _capped(doomed),
                          len(namespaces), _capped(namespaces)),
                      file=sys.stderr)
            if res["chain"]:
                try:
                    applied = _apply_purge_transaction(conn, res)
                except (RuntimeError, sqlite3.Error) as e:
                    # A transaction refusal or SQLite failure rolls back all
                    # writes, including the target deletion and entity reaping.
                    print("[zmem] %s" % e, file=sys.stderr)
                    return 4
            else:
                # A prior purge may have committed the row deletion before a
                # later compaction, ledger, or snapshot step failed. Treat a
                # deny-listed id as a scrub retry: there is no transaction to
                # repeat, but the remaining cleanup phases still run.
                applied = {
                    "chain": [], "rows": {}, "keeper_rewrites": [],
                    "head_rebuilds": [], "head_deletes": [],
                    "summary_deletes": [], "successor_updates": [],
                    "deleted_evidence": [], "gone_entities": [],
                    "meta_scrubs": [], "retry_ids": retry_ids,
                }
            from storelib import procedure_cli

            affected_procedures = set(applied["chain"]) | set(retry_run_ids)
            affected_procedures.update(item["summary_id"] for item in applied["summary_deletes"])
            # From here on the deletion is committed: record a failure and go
            # on. Only this run still knows the text to search for.
            failures: list[tuple[int, str]] = []
            preserved: list[str] = []
            for memory_id in sorted(affected_procedures):
                try:
                    done = procedure_cli.reconcile_after_source_change(
                        conn, memory_id, preserved)
                    why = "see above"
                except Exception as e:  # noqa: BLE001 - reported below
                    conn.rollback()
                    done, why = False, _why(e)
                if done is False:
                    failures.append((6, "the installed procedures of %s were "
                                     "not retired (%s); their files can still "
                                     "hold the text" % (memory_id, why)))
            contents = _purged_contents(applied)
            try:
                needles = _needles(conn, applied)
            except Exception as e:  # noqa: BLE001 - reported below
                needles = sorted(contents)
                failures.append((6, "could not list the words to search for "
                                 "(%s); only whole texts were searched"
                                 % _why(e)))
            applied["retry_ids"] = retry_ids
        finally:
            conn.close()

        explaining: list[str] = []
        excusable = _NOTHING
        residue: dict[str, int] = {}
        try:
            excusable = _excusable(needles, contents)
            residue, residue_places, explaining = compact_and_verify(
                STORE_PATH, needles, excusable)
        except Exception as e:  # noqa: BLE001 - reported below
            failures.append((6, "compaction step failed (%s); the purge is "
                             "incomplete - do NOT assume the content is gone"
                             % _why(e)))
        if residue:
            worst_n, worst_count = max(residue.items(), key=lambda kv: kv[1])
            # F-266-9: exit 5 is a routine outcome, and hooked sessions
            # re-capture tool text — never echo the needle plaintext; report
            # its length and a sha256 prefix so the operator can correlate.
            failures.append((5, "%s still holds %d copy(ies) of purged "
                             "content (needle: %d chars, sha256 %s; %d "
                             "needle(s) in all), found in: %s - do NOT "
                             "assume it is gone" % (
                                 STORE_PATH.name, worst_count, len(worst_n),
                                 hashlib.sha256(
                                     worst_n.encode("utf-8")).hexdigest()[:16],
                                 len(residue), _capped(residue_places))))

        data_dir = STORE_PATH.parent
        drop_ids = set(applied["chain"])
        drop_ids |= {sd["summary_id"] for sd in applied["summary_deletes"]}
        drop_ids |= set(applied.get("retry_ids", []))
        drop_ids |= denylisted
        led: dict[str, int] = {"files_scrubbed": 0, "entries_dropped": 0,
                               "tmp_removed": 0}
        lres: dict[str, int] = {}
        scrub_error: Exception | None = None
        try:
            # Issue #252 review (P-002): record() publishes segments with
            # NO lock at all, so this lock no longer fences delivery
            # writes — a hook render in flight during the scrub can land a
            # needle-bearing segment after any single verify pass. The
            # scrub+verify pair therefore re-runs until a pass finds no
            # residue (bounded): the silent window shrinks from
            # "seconds-wide render lifetime" to the final pass's listing,
            # and residue that survives every pass still fails closed
            # below. (Honest history: the base fence was already leaky —
            # a record that timed out waiting and then acquired after the
            # release wrote post-verify; review probes confirmed base
            # exits 0 with needles on disk.)
            from storelib import delivery_ledger as _dl
            with _dl._delivery_state_lock(str(data_dir)):
                for _ in range(3):
                    scrub_error = None
                    try:
                        more = scrub_ledgers(data_dir, drop_ids, needles)
                        led = {k: led.get(k, 0) + more.get(k, 0) for k in led}
                    except Exception as e:  # noqa: BLE001 - reported below
                        scrub_error = e
                    # Verify even after a failed scrub: report both.
                    in_fields: list[str] = []
                    lres = _verify_ledgers_clean(
                        data_dir, needles, excusable, in_fields)
                    if not lres:
                        break
                explaining += in_fields
        except Exception as e:  # noqa: BLE001 - reported below
            failures.append((5, "ledger scrub failed (%s); the purge is "
                             "incomplete - inspect <data>/ops before "
                             "re-running" % _why(e)))
        if scrub_error is not None:
            failures.append((5, "ledger scrub failed (%s); the purge is "
                             "incomplete - inspect <data>/ops before "
                             "re-running" % _why(scrub_error)))
        if lres:
            failures.append((5, "ledger residue remains: %s" % ", ".join(
                "%s=%d" % (_esc(name), count)
                for name, count in sorted(lres.items()))))

        snapshots: list[dict[str, str]] = []
        artifact_status = 0
        if bdir is not None:
            snapshot_targets = list(dict.fromkeys(
                list(applied["chain"]) + retry_run_ids))
            try:
                found_snapshots = sorted(
                    list(bdir.glob("store-*.sqlite"))
                    + list(bdir.glob("prerestore-*.sqlite")))
            except OSError as e:
                found_snapshots = []
                failures.append((6, "backup scrub failed (%s)" % _esc(e)))
            for snap in found_snapshots:
                # Issue #711: one bad snapshot must not leave the text in
                # the ones that sort after it.
                try:
                    snapshots.append(_scrub_snapshot(
                        snap, snapshot_targets, needles, root=bdir,
                        contents=contents, retry=bool(retry_run_ids)))
                except Exception as e:  # noqa: BLE001 - reported below
                    if _is_gone(snap):
                        # No copy is left there. A warning says the rest.
                        snapshots.append({
                            "snapshot": snap.name, "status": "gone",
                            "detail": "another process deleted or moved it"})
                        continue
                    failures.append((6, "backup scrub failed (%s: %s)" % (
                        _esc(snap.name), _why(e))))
            # F-016: an ALIASED snapshot was refused, so its content is
            # NOT verified free of the purged content. The flag's
            # contract is completeness, so the purge reports the
            # failure through its own "backup scrub failed" channel --
            # but the refusal is per snapshot, so every legitimate
            # snapshot beside it was still scrubbed.
            refused = [s for s in snapshots
                       if s.get("status") == "refused"]
            if refused:
                failures.append((6, "backup scrub refused %d aliased "
                                 "snapshot(s) - an alias in the backup tree "
                                 "is rewritten THROUGH, so the scrub did not "
                                 "touch it and its content is NOT verified "
                                 "free of the purged content: remove the "
                                 "alias (or scrub the file it names) and "
                                 "re-run --scrub-backups:%s" % (
                                     len(refused), "".join(
                                         "\n  %s: %s" % (
                                             s["snapshot"], s["detail"])
                                         for s in refused))))
            # Recheck because a different store may share this backup dir.
            artifact_status = _check_restore_artifacts(
                bdir, strict=strict_scrub, live_purge_applied=bool(applied["chain"]))
            if not found_snapshots:
                # F-266-10: a typo'd or empty out-dir must not silently
                # report a successful scrub of zero snapshots.
                print("[zmem] purge: WARNING: --scrub-backups found no "
                      "store-*/prerestore-* snapshots in %s" % bdir,
                      file=sys.stderr)

        # AC2-vs-AC3 tension made visible: survivors that still carry
        # purged-content tokens (mid-chain successors) are by design kept.
        # Round-3: sanctioned survivors outside the memory table (kept
        # evidence excerpts, kept entity/alias names) may carry the needle by
        # design (AC4/AC5 negative controls); say so instead of silence. So
        # may a row that explains an excused word, and any row that holds a
        # purged credential as a whole word (which is never a needle).
        # A failed run prints them too: only this run still has the words.
        needle_tok = set()
        for n in needles:
            needle_tok |= _tokens(n)
        warnings: list[str] = list(explaining)
        for s in applied["successor_updates"]:
            if s["id"] in set(applied["chain"]):
                continue
            if _tokens(s.get("content") or "") & needle_tok:
                warnings.append("row " + s["id"])
        try:
            credential_tok = {w.lower() for w in _credential_words(contents)}
            conn2 = schema_mod.connect()
            try:
                for table, column, label, words in (
                        ("memory", "content", "row ", credential_tok),
                        ("evidence", "excerpt", "evidence ",
                         needle_tok | credential_tok),
                        ("entity", "canonical_name", "entity ",
                         needle_tok | credential_tok)):
                    if not words or not _table_exists(conn2, table):
                        continue
                    for r in conn2.execute(
                            "SELECT id, %s FROM %s" % (column, table)):
                        if _tokens(r[1] or "") & words:
                            warnings.append(label + r[0])
            finally:
                conn2.close()
        except Exception as e:  # noqa: BLE001 - reported below
            failures.append((5, "could not list the kept rows that still "
                             "quote the purged words (%s)" % _why(e)))
        warnings = list(dict.fromkeys(warnings))
        edited = list(dict.fromkeys(
            _shown_path(path, _NOTHING if retry_ids else excusable)
            for path in preserved))
        if failures:
            # The next run no longer has the words: say all of it now.
            _print_warnings(warnings, sys.stderr)
            _print_edited(edited, sys.stderr)
            _print_snapshots([s for s in snapshots
                              if s["status"] != "refused"], sys.stderr)
            return _report_failures(failures)

        # A scrub retry has no live rows, so no live needles can be derived
        # and the byte-verify below would be vacuous — report that honestly
        # instead of printing a clean-verify claim (review round 5, probe A).
        is_scrub_retry = bool(retry_ids) and not applied["chain"]
        payload = {
            "result": "scrub-retry" if is_scrub_retry else "purged",
            "purged": applied["chain"],
            "namespaces": namespaces,
            "rewritten_keepers": [k[0] for k in applied["keeper_rewrites"]],
            "rebuilt_heads": applied["head_rebuilds"],
            "deleted_heads": applied["head_deletes"],
            "deleted_summaries": [sd["summary_id"]
                                  for sd in applied["summary_deletes"]],
            "cleared_successors": [s["id"] for s in applied["successor_updates"]],
            "deleted_evidence": applied["deleted_evidence"],
            "gone_entities": applied["gone_entities"],
            "meta_scrubs": len(applied["meta_scrubs"]),
            "ledger": led,
            "snapshots": snapshots,
            "survivors_still_quoting": warnings[:_MAX_JSON_LISTED],
            "survivors_still_quoting_count": len(warnings),
            "edited_procedures": edited,
        }
        if artifact_status:
            payload["backup_scrub_exit_code"] = artifact_status
            payload["live_purge_applied"] = bool(applied["chain"])
        if is_scrub_retry:
            payload["scrub_retry_ids"] = retry_ids
            payload["live_byte_verify"] = (
                "skipped: purged rows absent, no live needles derivable")
        elif retry_ids:
            # Mixed batch: fresh ids were purged, deny-listed ids rode along.
            # Their residue is not re-scannable here (no needles derivable),
            # so scope the clean claim (review round 5, residual edge).
            payload["scrub_retry_ids"] = retry_ids
            payload["scrub_retry_note"] = (
                "deny-listed id(s) rode along; their live residue is not "
                "re-scanned in this run")
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            if is_scrub_retry:
                print("[zmem] purge: scrub retry for deny-listed id(s): %s"
                      % ", ".join(retry_ids))
                print("[zmem] purge: recovery phases completed; live "
                      "byte-verify NOT re-run (rows absent, no live needles "
                      "derivable; --scrub-backups verifies each snapshot "
                      "against its own copy of the row)")
            else:
                print("[zmem] purge: removed %d row(s): %s" % (
                    len(applied["chain"]), ", ".join(applied["chain"])))
                if warnings:
                    print("[zmem] purge: live store: compacted; no whole copy "
                          "of the purged text found, but words of it are also "
                          "in kept text (see the WARNING lines)")
                elif edited or any(s["status"] == "gone" for s in snapshots):
                    print("[zmem] purge: live store: compacted; the purged "
                          "text was not found there (see the WARNING lines)")
                else:
                    print("[zmem] purge: live store: compacted and "
                          "byte-verified clean")
                if retry_ids:
                    print("[zmem] purge: note: deny-listed id(s) %s rode "
                          "along; their live residue is not re-scanned in "
                          "this run" % ", ".join(retry_ids))
            if led["entries_dropped"]:
                print("[zmem] purge: scrubbed %d ledger entr%s across %d "
                      "file(s)" % (led["entries_dropped"],
                                   "y" if led["entries_dropped"] == 1 else "ies",
                                   led["files_scrubbed"]))
            _print_snapshots(snapshots, sys.stdout)
            _print_warnings(warnings, sys.stdout)
            _print_edited(edited, sys.stdout)
        return artifact_status
    finally:
        if c_token is not None:
            _release_lock("consolidate", c_token)
        if b_token is not None:
            _release_lock("backup", b_token)
        if s_token is not None:
            _release_named_lock("schema", s_token)
        _release_named_lock("maintenance", m_token)
