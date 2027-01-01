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
from typing import Any

from storelib.schema import (
    PURGED_EVIDENCE,
    PURGED_FLAGGED,
    PURGED_MEMORY,
    PURGED_QUOTED,
    PURGED_VERIFIED,
    PurgedStamp,
    format_purged_at,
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
    parse_purged_at,
    read_purged,
)
from storelib.backup import (
    BACKUP_LOCK_STALE_SECONDS,
    CONSOLIDATE_LOCK_STALE_SECONDS,
    _acquire_lock,
    _esc,
    _release_lock,
)
from storelib import generation as _store_generation
from storelib.evidence import EVIDENCE_MAX_EXCERPT_CHARS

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
_CROSS_NAMESPACE_FLAG = "--allow-cross-namespace"
# What purge would do to a row of another namespace (the "kind" in --json).
_DELETION = "deletion"
_MERGED_TEXT_EDIT = "merged_text_edit"
_EVIDENCE_DELETION = "evidence_deletion"
# What is known of a row that a purge removed, for the same id in a backup.
_SAME_ROW = "same row"  # (namespace, content) of the row in the store
_REMOVED = "removed"  # the key of the namespace that it had
_REMOVED_WITH_FLAG = "removed with flag"  # the same


class _CrossNamespace(RuntimeError):
    """The purge would change rows of other namespaces without the flag."""

    def __init__(self, rows: list[dict[str, Any]]):
        super().__init__("purge REFUSED: rows of other namespaces")
        self.rows = rows


def _check_foreign(res: dict[str, Any], allowed: bool) -> None:
    if res["foreign"] and not allowed:
        raise _CrossNamespace(res["foreign"])


def _tokens(text: str) -> set[str]:
    """Whitespace tokens of ``text`` worth treating as content fingerprints."""
    return {
        t for t in re.split(r"\s+", (text or "").lower())
        if len(t) >= _MIN_TOKEN_LEN
    }


def _long_words(text: str) -> list[str]:
    """The words that ``_tokens`` gives, in their own case."""
    return [t for t in re.split(r"\s+", text) if len(t) >= _MIN_TOKEN_LEN]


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
    """The memory ids of the deny-list. An older client did not record the
    kind, so its evidence ids are here too."""
    if not _table_exists(conn, "purged_id"):
        return set()
    return {mid for mid, stamp in read_purged(conn).items()
            if stamp.kind != PURGED_EVIDENCE}


def _namespace_key(namespace: Any) -> str:
    """The deny-list must not hold a word of a purged text, so not the name."""
    return hashlib.sha256(ascii(namespace).encode()).hexdigest()[:16]


def _run_stamp(conn: sqlite3.Connection,
               taken: frozenset[str] = frozenset()) -> str:
    """The first second that no earlier purge used, so that one time in
    ``purged_at`` means one run. It is later than every time in ``taken``."""
    used = {entry.time for entry in read_purged(conn).values()} | taken
    stamp = now_iso()
    latest = max(taken, default="")
    if latest >= stamp:
        # Only a hand edit makes a time that has no next second.
        with contextlib.suppress(ValueError, OverflowError):
            stamp = _next_second(latest)
    while stamp in used:
        stamp = _next_second(stamp)
    return stamp


def _next_second(stamp: str) -> str:
    return (datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
            + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _same_run_ids(conn: sqlite3.Connection, retry_ids: list[str],
                  named: list[str],
                  ) -> tuple[list[str], dict[str, Any], dict[str, Any]]:
    """Every memory id that the runs which purged ``retry_ids`` removed, and
    the ``claims`` of these ids for ``_resolve``. One run writes one time, so
    a retry can find the older versions again after the rows, and with them
    the update_of chain, are gone. An entry without a kind is of an old format
    or cannot be read: it is in no run, so only a named id of it is retried.

    The third value says of each id if ``_resolve`` may walk its older
    versions: True (a derived summary: no), False (yes), None (ask the link
    of the episode) and "old" (ask it, and report: the id is named and its
    old entry does not say).

    A row that is in the store was not removed. An older client listed the
    evidence ids of a run too, and such an id can be the id of an unrelated
    memory (issue #710)."""
    stamps = _removed_stamps(conn)
    runs = {stamps[rid].time for rid in retry_ids if stamps[rid].kind}
    found: list[str] = []
    claims: dict[str, Any] = {}
    derived: dict[str, Any] = {}
    for mid, stamp in stamps.items():
        if (stamp.time not in runs
                or stamp.kind not in (PURGED_MEMORY, PURGED_FLAGGED)
                or (mid in named and mid not in retry_ids)):
            continue
        if stamp.kind == PURGED_MEMORY or mid in named:
            claims[mid] = (_REMOVED, stamp.key)
        else:
            claims[mid] = (_REMOVED_WITH_FLAG, stamp.key)
        if mid not in named:
            found.append(mid)
            derived[mid] = stamp.summary or None
        elif stamp.summary:
            derived[mid] = True
        else:
            # Only an entry with a record or "partial" is sure to be of a
            # version that writes the word.
            derived[mid] = (False if stamp.record or stamp.partial
                            else "old")
    for rid in retry_ids:
        if not stamps[rid].kind:
            derived[rid] = "old"
    return retry_ids + found, claims, derived


def _removed_stamps(conn: sqlite3.Connection) -> dict[str, PurgedStamp]:
    """The entries whose id is not a memory row of this file."""
    return read_purged(conn, "WHERE id NOT IN (SELECT id FROM memory) "
                             "ORDER BY id")


def _old_run_ids(conn: sqlite3.Connection, retry_ids: list[str],
                 named: list[str]) -> list[str]:
    """The ids that a retry does not take although they have the time of an
    old entry that it does take. An older client wrote only the time."""
    stamps = _removed_stamps(conn)
    times = {stamps[rid].time for rid in retry_ids
             if not stamps[rid].kind} - {""}
    return [mid for mid, stamp in stamps.items()
            if not stamp.kind and stamp.time in times and mid not in named]


def _placeholders(ids: list[str]) -> str:
    return ",".join("?" * len(ids))


def _base_id(entry: str) -> str:
    """consolidate.py records absorbed ids as ``id`` or ``id:truncated``."""
    return entry.split(":", 1)[0]


# --------------------------------------------------------------------------
# Resolution (read-only)
# --------------------------------------------------------------------------

def _orphaned_evidence(conn: sqlite3.Connection,
                       doomed: list[str]) -> dict[str, set[str]]:
    """The evidence that no memory cites after ``doomed`` is deleted, each
    with the rows of ``doomed`` that cite it. A link of an episode does not
    keep evidence: the excerpt can quote the purged text (issue #255)."""
    tables = [(table, column) for table, column in (
        ("memory_evidence", "memory_id"), ("belief_head_evidence", "source_id"))
        if doomed and _table_exists(conn, table)]
    cited: dict[str, set[str]] = {}
    for table, column in tables:
        for mid, ev in conn.execute(
                "SELECT %s, evidence_id FROM %s WHERE %s IN (%s)" % (
                    column, table, column, _placeholders(doomed)), doomed):
            cited.setdefault(ev, set()).add(mid)
    return {ev: cited[ev] for ev in sorted(cited) if not any(
        conn.execute("SELECT 1 FROM %s WHERE evidence_id=? AND %s NOT IN (%s)"
                     % (table, column, _placeholders(doomed)),
                     [ev, *doomed]).fetchone() for table, column in tables)}


def _speaks_for(conn: sqlite3.Connection, mid: str,
                claim: tuple[str, Any] | None) -> set[Any]:
    """The namespaces for which the row ``mid`` of this file speaks.

    A backup can have another row with the id: an import can bring an id that
    the store no longer has, in another namespace. It is the same row if the
    namespace or the text is the same: a rename keeps the text."""
    row = conn.execute("SELECT namespace, content FROM memory WHERE id=?",
                       (mid,)).fetchone()
    if row is None:
        return set()
    kind, known = claim or ("", None)
    if kind == _SAME_ROW and row["namespace"] != known[0] and (
            row["content"] != known[1]):
        return {known[0]}
    if kind == _REMOVED and _namespace_key(row["namespace"]) != known:
        return set()  # the text is gone, so a rename is not visible
    if kind == _REMOVED_WITH_FLAG:
        return set()  # that flag was for the row itself: see ``approved``
    return {row["namespace"]}


# A summary that is also a member of its episode is an ordinary memory:
# ``episode-close`` can fold the summary into a member.
_DERIVED_SUMMARY = (
    "summary_memory_id != '' AND NOT EXISTS (SELECT 1 FROM episode_memory m "
    "WHERE m.episode_id = episode.id "
    "AND m.memory_id = episode.summary_memory_id)")


def _is_summary(conn: sqlite3.Connection, mid: str) -> bool:
    return _table_exists(conn, "episode") and conn.execute(
        "SELECT 1 FROM episode WHERE summary_memory_id=? AND "
        + _DERIVED_SUMMARY, (mid,)).fetchone() is not None


def _resolve(conn: sqlite3.Connection, ids: list[str],
             claims: dict[str, tuple[str, Any]] | None = None,
             derived: dict[str, bool] | None = None,
             ) -> dict[str, Any]:
    """What a purge of ``ids`` deletes and changes.

    Each id speaks for the namespace of its row. For a backup, ``claims`` says
    what is known of the row that the store has, or had. It is None for the
    store itself."""
    in_backup = claims is not None
    claims = claims or {}
    derived = derived or {}
    requested = list(dict.fromkeys(ids))
    missing = [i for i in requested if conn.execute(
        "SELECT 1 FROM memory WHERE id=?", (i,)).fetchone() is None]

    chain: list[str] = []
    chain_seen: set[str] = set()
    # For each row, the namespaces of the named rows that lead to it.
    reach: dict[str, set[Any]] = {}
    kept_history: list[str] = []
    for rid in requested:
        cur = rid
        homes = _speaks_for(conn, rid, claims.get(rid))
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
            # about lineage. A LIVE predecessor still means a damaged chain. A
            # backup can be older than the end of a row that goes too.
            if cur != rid and not row["superseded_at"] and not (
                    in_backup and cur in requested):
                raise RuntimeError(
                    "purge REFUSED: update_of predecessor %s is not a "
                    "superseded row in namespace %s - it is still live. Check "
                    "it; if it must go too, purge it on its own first, then "
                    "run this command again" % (cur, _esc(row["namespace"])))
            reach.setdefault(cur, set()).update(homes)
            if cur not in chain_seen:
                chain_seen.add(cur)
                chain.append(cur)
            # The run that removed a derived summary left its older versions,
            # so a retry does too. An entry can lack the word "summary": the
            # link of the episode says the same.
            if cur == rid and rid in derived:
                stop = derived[rid]
                if stop is None or stop == "old":
                    stop = _is_summary(conn, rid)
                    if stop and derived[rid] == "old" and row["update_of"]:
                        kept_history.append(rid)
                if stop:
                    break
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
            "SELECT id, namespace, content, content_norm, merged_from "
            "FROM memory "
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
            # Each absorbed text needs its own approval, so a named row of the
            # keeper's namespace does not speak for the other texts.
            reach.setdefault(entry["row"]["id"], set.intersection(
                *(reach[_base_id(m)] for m in hit)))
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

    # An import can link a row to a superseded row of any namespace, so a
    # named id speaks only for the rows of its own namespace. The stored
    # values are compared here, not in SQL, so that NULL is a value too.
    approved = {mid for mid in chain if claims.get(mid) == (
        _REMOVED_WITH_FLAG, _namespace_key(rows[mid]["namespace"]))}
    foreign = {mid: rows[mid]["namespace"] for mid in chain
               if mid not in approved
               and rows[mid]["namespace"] not in reach[mid]}
    summary_reach: dict[tuple[str, Any], set[Any]] = {}

    summary_deletes: list[dict[str, Any]] = []
    if _table_exists(conn, "episode"):
        for pid in chain:
            ptok = _tokens(rows.get(pid, {}).get("content", ""))
            if not ptok:
                continue
            for ep in conn.execute(
                    "SELECT id, summary_memory_id FROM episode "
                    "WHERE " + _DERIVED_SUMMARY + " AND id IN "
                    "(SELECT episode_id FROM episode_memory WHERE memory_id=?)",
                    (pid,)):
                srow = conn.execute(
                    "SELECT id, namespace, content FROM memory WHERE id=?",
                    (ep["summary_memory_id"],)).fetchone()
                if srow is not None and (_tokens(srow["content"]) & ptok):
                    summary_deletes.append(
                        {"episode_id": ep["id"], "summary_id": srow["id"],
                         "content": srow["content"]})
                    summary_reach.setdefault(
                        (srow["id"], srow["namespace"]), set()).update(
                            reach[pid])
    foreign.update({sid: ns for (sid, ns), homes in summary_reach.items()
                    if sid not in chain_seen and ns not in homes})
    foreign_rows = [{"id": mid, "namespace": ns, "kind": _DELETION}
                    for mid, ns in foreign.items()]
    doomed = list(dict.fromkeys(
        chain + [sd["summary_id"] for sd in summary_deletes]))
    foreign_rows += [
        {"id": k["row"]["id"], "namespace": k["row"]["namespace"],
         "kind": _MERGED_TEXT_EDIT} for k in keepers
        if k["row"]["id"] not in doomed
        and k["row"]["namespace"] not in reach[k["row"]["id"]]]
    # Also what only a deleted summary cites: its excerpt can quote the text.
    evidence = _orphaned_evidence(conn, doomed)
    if evidence and _table_exists(conn, "episode_evidence"):
        homes = {**{sid: h for (sid, _), h in summary_reach.items()}, **reach}
        for ev, citing in evidence.items():
            speaks_for = set().union(*(homes[mid] for mid in citing))
            foreign_rows += [
                {"id": ev, "namespace": ns, "kind": _EVIDENCE_DELETION}
                for (ns,) in conn.execute(
                    "SELECT DISTINCT e.namespace FROM episode_evidence x "
                    "JOIN episode e ON e.id = x.episode_id "
                    "WHERE x.evidence_id=? ORDER BY 1", (ev,))
                if ns not in speaks_for]

    return {
        "requested": requested,
        "claims": claims if in_backup else None,
        "derived": derived,
        "kept_history": kept_history,
        "missing": missing,
        "chain": chain,
        "rows": rows,
        "successor_updates": successor_updates,
        "keepers": keepers,
        "heads": heads,
        "summary_deletes": summary_deletes,
        "evidence": list(evidence),
        "foreign": foreign_rows,
        # The deny-list keeps these apart from the rows of the named ids.
        "flagged": set(foreign) | approved,
    }


def _touched_namespaces(conn: sqlite3.Connection,
                        res: dict[str, Any]) -> list[str]:
    """Every namespace in which this purge deletes or rewrites something."""
    ids = list(res["chain"])
    ids += [k["row"]["id"] for k in res["keepers"]]
    ids += [s["id"] for s in res["successor_updates"]]
    ids += [sd["summary_id"] for sd in res["summary_deletes"]]
    found = {h["namespace"] for h in res["heads"]}
    found.update(row["namespace"] for row in res["foreign"])
    for mid in ids:
        found.update(r["namespace"] for r in conn.execute(
            "SELECT namespace FROM memory WHERE id=?", (mid,)))
    return sorted(found, key=str)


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
                             res: dict[str, Any],
                             allow_cross_namespace: bool = False,
                             unsearched_backups: bool = False,
                             taken: frozenset[str] = frozenset(),
                             ) -> dict[str, Any]:
    """Apply one purge. Caller holds the maintenance ladder (live store) or
    an exclusively-opened snapshot. Raises on refusal; rolls back on error.

    ``res`` is only the request: the rows are read again inside the
    transaction, so that the check and the deletion see the same ones."""
    from storelib.entity import relink_memory

    has_vec = _table_exists(conn, "memory_vec")
    if has_vec:
        try:
            _load_vec(conn)
        except Exception as exc:
            raise RuntimeError(
                "purge REFUSED: memory_vec exists but sqlite-vec could not "
                "be loaded; refusing to claim vector erasure (%s)" % exc
            ) from exc

    try:
        conn.execute("BEGIN IMMEDIATE")
        missing = res["missing"]
        res = _resolve(conn, res["requested"], res["claims"], res["derived"])
        _check_foreign(res, allow_cross_namespace)
        if res["missing"] != missing:
            raise RuntimeError(
                "purge REFUSED: another process deleted or added a row of "
                "this purge. Nothing was deleted. Run the same command again")
        chain = res["chain"]
        rows = res["rows"]
        ph = _placeholders(chain)
        chain_set = set(chain)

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

        # Receipts contain rendered copies and are shared by live and backup
        # stores. Scrub them in the same transaction as memory deletion.
        receipt_needles = {
            _fold_needle(row[0]).casefold() for row in conn.execute(
                "SELECT content FROM memory WHERE id IN (%s)" % dph, dargs,
            ) if row[0]
        }
        receipt_needles.discard("")
        _scrub_reservation_receipts(conn, set(all_deleted), receipt_needles)
        keys = {mid: _namespace_key(ns) for mid, ns in conn.execute(
            "SELECT id, namespace FROM memory WHERE id IN (%s)" % dph, dargs)}

        # A derived summary has text of its own: search for it too.
        summary_rows = {mid: {"content": content} for mid, content in (
            conn.execute("SELECT id, content FROM memory WHERE id IN (%s)"
                         % _placeholders(summary_ids), summary_ids)
            if summary_ids else ())}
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
        deleted_evidence = res["evidence"]
        for ev in deleted_evidence:
            conn.execute("DELETE FROM evidence WHERE id=?", (ev,))
            _store_generation.bump_mutation_generation(conn)  # issue #474 census
            if _table_exists(conn, "episode_evidence"):
                conn.execute(
                    "DELETE FROM episode_evidence WHERE evidence_id=?", (ev,))
            if _table_exists(conn, "belief_head_evidence"):
                conn.execute(
                    "DELETE FROM belief_head_evidence WHERE evidence_id=?",
                    (ev,))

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
            # A memory id replaces an evidence id, which does not deny it.
            stamp = _run_stamp(conn, taken)
            summaries = set(summary_ids) - chain_set
            summaries.update(pid for pid, is_summary in res["derived"].items()
                             if is_summary is True)
            for pid, key in keys.items():
                kind = (PURGED_FLAGGED if pid in res["flagged"]
                        else PURGED_MEMORY)
                conn.execute(
                    "INSERT OR REPLACE INTO purged_id (id, purged_at) "
                    "VALUES (?, ?)", (pid, format_purged_at(PurgedStamp(
                        stamp, kind, key, pid in summaries,
                        partial=unsearched_backups))))
            for ev in deleted_evidence:
                conn.execute(
                    "INSERT OR IGNORE INTO purged_id (id, purged_at) "
                    "VALUES (?, ?)", (ev, stamp + PURGED_EVIDENCE))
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
        "summary_rows": summary_rows,
        "successor_updates": res["successor_updates"],
        "deleted_evidence": deleted_evidence,
        "stamped": list(keys),
        "gone_entities": gone_entities,
        "meta_scrubs": meta_scrubs,
    }


# --------------------------------------------------------------------------
# Needles, compaction, verification
# --------------------------------------------------------------------------

def _schema_sql(conn: sqlite3.Connection) -> str:
    return " ".join(r[0] for r in conn.execute(
        "SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL")).lower()


_CUT_TAIL = 32


def _needles(conn: sqlite3.Connection, applied: dict[str, Any]) -> list[str]:
    """Byte-verify needles: full content + tokens absent from SANCTIONED
    SURVIVORS (kept memory rows, kept evidence excerpts, kept entity names,
    kept belief-head content). Deleted-derived rows cannot suppress a needle
    because they are already gone when this runs."""
    deleted = _deleted_texts(applied)
    # A card that cites a row of the run quotes it. Its words must not hide
    # the words of that row. ``cited`` and ``cards`` are set by the callers
    # that search a borrowed text (cmd_purge, _scrub_snapshot).
    cited = [*applied.get("cited", applied["chain"]),
             *(sd["summary_id"] for sd in applied.get("summary_deletes", []))]
    surviving: set[str] = set()
    for r in conn.execute("SELECT type, content, content_norm FROM memory"):
        if r["type"] == "entity_card" and any(
                mid in (r["content"] or "") for mid in cited):
            continue
        surviving |= _tokens(r["content"] or "")
        surviving |= _tokens(r["content_norm"] or "")
    if _table_exists(conn, "evidence"):
        for r in conn.execute("SELECT excerpt FROM evidence"):
            excerpt = r["excerpt"] or ""
            # Nor may an excerpt that was cut inside a deleted text. A
            # wrapper can precede the text, so the end of the excerpt tells.
            if len(excerpt) >= EVIDENCE_MAX_EXCERPT_CHARS and any(
                    excerpt[-_CUT_TAIL:] in text for text in deleted):
                continue
            surviving |= _tokens(excerpt)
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
    schema_blob = _schema_sql(conn)
    cards = set(applied.get("cards", ())) | {
        row.get("content") for row in applied["rows"].values()
        if row.get("type") == "entity_card"}
    # The store's own DDL vocabulary (CREATE TABLE/INDEX/VIRTUAL TABLE text in
    # sqlite_schema) outlives every purge and byte-matches ordinary words
    # ("namespace", "confidence", "evidence", ...) — those tokens are not
    # purge residue by definition, or purging any content that mentions a
    # schema word would false-exit 5 on a fully-removed store.
    surviving |= _tokens(schema_blob)

    # Full-content needle: a memory whose ENTIRE content is a substring of
    # the store's own DDL text (contrived single-word contents like
    # "namespace") would false-exit 5 on bytes that are schema, not residue.
    needles: set[str] = set()
    for content in deleted:
        if content.lower() not in schema_blob:
            # Original-case full content: the byte scans ASCII-fold BOTH
            # sides, so a str.lower()-ed needle could never meet non-ASCII
            # bytes ('Ü') — the F-266-8 false-clean.
            needles.add(content)
        # Cased token needles: suppression is decided on the lowercase fold
        # (a survivor holding the token in any case sanctions it), but the
        # emitted needle keeps the original bytes.
        words = (_card_words(content) if content in cards
                 else _long_words(content))
        needles |= {t for t in words if t.lower() not in surviving}
    needles.discard("")
    return sorted(needles)


def _card_words(content: str) -> list[str]:
    """The words of a card that came from memories and entity names. Its ids,
    times, fields and labels are also in cells that must stay."""
    parts: list[str] = []
    for line in content.split("\n"):
        if line.startswith("- "):
            parts.append(line.partition(" text=")[2])
        elif line.startswith("Entity: "):
            parts.append(line[len("Entity: "):])
        elif line.startswith("Aliases: "):
            parts += line[len("Aliases: "):].split(", ")
    # A clipped word and a mask are not words of the purged text.
    return [word for part in parts for word in _long_words(part)
            if not word.endswith("\u2026") and "[REDACTED_SECRET]" not in word]


def _card_hint(path: Path, ids: list[str], backup: bool = False) -> str:
    """How to get rid of the entity cards that still quote the ids."""
    try:
        conn = _open_existing(path)
        try:
            cards = [mid for mid, content in conn.execute(
                "SELECT id, content FROM memory WHERE type='entity_card'")
                if any(i in (content or "") for i in ids)]
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    if not cards:
        return ""
    remedy = _capped(
        "purge --id %s%s" % (mid, " --scrub-backups" if backup else "")
        for mid in cards)
    if backup:
        return (". An entity card in this backup quotes the purged text. "
                "Remove it: %s (with the same --out-dir). If purge says that "
                "the id is unknown, only this backup has the card: delete the "
                "backup if you do not need it" % remedy)
    return (". An entity card quotes the purged text. Remove it: %s. Then "
            "build it again if you need it (entity-card refresh alone keeps "
            "the old card as history)" % remedy)


def _deleted_texts(applied: dict[str, Any]) -> list[str]:
    """The text of each row of the run and of each derived summary."""
    rows = [applied["rows"][pid] for pid in applied["chain"]]
    rows += applied.get("summary_rows", {}).values()
    return [row["content"] for row in rows if row.get("content")]


def _purged_contents(applied: dict[str, Any]) -> frozenset[str]:
    return frozenset(_deleted_texts(applied))


# --------------------------------------------------------------------------
# The search after a purge (issue #711)
# --------------------------------------------------------------------------
# A searched word of the purged text in ANY cell is residue. Purge does not
# judge the row: it cannot know that a longer word, or the text beside it, is
# harmless. The one exception is a word that only the store's own schema text
# holds, because no clean-up can remove that. ``_verdict`` alone decides.
#
# ``_needles`` does not search for a word that a kept row holds as a whole word,
# or that is a whole word of the schema SQL ("namespace"). Such words are
# WATCHED: they do not change the exit code, but the output names the places
# that hold them. ``_left_out`` lists them, and ``compact_and_verify`` gives
# each one a place or finds that it is gone: none is silent.

# Keys that this client writes in table meta: schema text, like a column name.
_FIXED_META_KEYS = frozenset({
    "schema_version", "created_at", "last_backup", "last_consolidation",
    "last_consolidation_count", "last_successful_index", "store_incarnation",
    "mutation_generation", "embedding_profile", "managed_embedding_space",
    "managed_embedding_bytes", "content_norm_pass_batch_rows",
    "content_norm_pass_after_id", "content_norm_pass_after_null_rowid",
    "content_norm_pass_saw_stale", "content_norm_pass_state",
    "content_norm_tracker_revision", "content_norm_repair_162",
    "content_norm_verify_163", "ns_migration_v5",
    "capture_backlog_source_floor_ms", "schema_shape_cookie"})
# Tables whose row ids are printed. An id elsewhere can hold any text.
_ROW_LABELS = {"memory": ("row", "id"), "evidence": ("evidence", "id"),
               "entity": ("entity", "id"),
               "entity_alias": ("entity", "entity_id"),
               "belief_head": ("belief head", "id")}
# Many rows share a value of these columns: the column is named, not its rows.
_SHARED_COLUMNS = frozenset({
    "namespace", "type", "signal", "taint", "lane", "moment", "kind",
    "head_state"})
# The text of a row: the row is named without the column.
_TEXT_COLUMNS = frozenset({
    "content", "content_norm", "excerpt", "canonical_name", "alias_norm"})
_ROW_ID_RE = re.compile(r"[0-9A-Fa-f-]{8,64}")
_SCHEMA_TEXT = "schema text"
_MAX_LISTED = 20
_MAX_JSON_LISTED = 200

_WORD_RE = re.compile(r"[^\W_]+")
_EDGE_RE = re.compile(r"^[\W_]+|[\W_]+$")
_TIME_RE = re.compile(r"\d{4}-\d\d-\d\dt[\d:.]+(?:z|[+-]\d\d:?\d\d)?")


def _fold(text: str) -> str:
    if not text.isascii():
        text = unicodedata.normalize("NFC", text)
    return text.casefold()


def _folds(text: str) -> list[str]:
    """The folded text as it is stored, and composed. Composition alone can
    hide a word: a combining mark after it changes its last letter."""
    return list(dict.fromkeys((text.casefold(), _fold(text))))


def _written_forms(text: str, whole: bool, schema_words: set[str]) -> list[str]:
    """How a copy can be written: as it is, and inside a JSON string. A whole
    purged text also with collapsed whitespace, and without the punctuation
    around it ("- ingestion"), unless a schema word is left ("- namespace")."""
    shapes = [text]
    if whole:
        bare = _EDGE_RE.sub("", text)
        shapes += [" ".join(text.split()),
                   bare if len(bare) >= _MIN_TOKEN_LEN
                   and bare.lower() not in schema_words else ""]
    forms: dict[str, None] = {}
    for shape in shapes:
        for form in (shape, json.dumps(shape)[1:-1],
                     json.dumps(shape, ensure_ascii=False)[1:-1]):
            if form:
                forms[form] = None
    return list(forms)


def _watched_words(needles, contents) -> set[str]:
    """What is not a needle: the long words of the purged text, and a whole
    text that is a part of the schema SQL."""
    words = _left_out(needles, contents)
    for text in contents:
        found = _WORD_RE.findall(text) + [
            _EDGE_RE.sub("", token) for token in text.split()]
        words.update(w for w in found if len(w) >= _MIN_TOKEN_LEN)
    return ({form for w in words for form in _folds(w)}
            - {form for n in needles for form in _folds(n)})


def _left_out(needles, contents) -> set[str]:
    """The whole texts and the words that ``_needles`` does not search for."""
    return {word for text in contents
            for word in (text, *_long_words(text))} - set(needles)


def _shown_path(path: str, contents) -> str:
    """The path of an installed skill, unless it quotes the purged text or
    the text is not known (a retry). Its name comes from a title."""
    name = _fold(path.replace("zmem-procedure-", ""))
    words = {w for text in contents for w in _WORD_RE.findall(_fold(text))}
    if (not words
            or any(len(w) >= _MIN_TOKEN_LEN and w in name for w in words)
            or len(words.intersection(_WORD_RE.findall(name))) > 1):
        return "a path that is withheld (see the table procedure_installation)"
    return path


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

    def __init__(self, forms: dict[str, list[str]], watched: set[str]):
        self.forms = {n: [fold for form in texts for fold in _folds(form)]
                      for n, texts in forms.items()}
        self.watched = watched
        self.in_cells: set[str] = set()  # the needles that a cell holds
        self.in_schema: set[str] = set()  # those that the schema text holds
        self.places: dict[str, None] = {}  # every cell with a needle
        self.watched_places: dict[str, None] = {}
        self.named: set[str] = set()  # the watched words with a place there
        self.in_times: dict[str, str] = {}  # word -> the time that holds it
        self.schema = ""
        self._schema: list[str] = []
        self._shown: dict[Any, str] = {}
        self._names = [form for texts in self.forms.values()
                       for form in texts] + [*watched]

    def run(self, store_path: Path) -> None:
        conn = _open_existing(store_path)
        try:
            conn.text_factory = lambda raw: raw.decode("utf-8", "replace")
            schema = conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_schema").fetchall()
            self._schema = [cell or "" for row in schema for cell in row]
            for kind, name, _, sql in schema:
                # The cells of a virtual table are in its shadow tables.
                if kind == "table" and not (sql or "").upper().startswith(
                        "CREATE VIRTUAL"):
                    self._table(conn, name)
            if any(name == "memory_fts" for _, name, _, _ in schema):
                self._index(conn)
        finally:
            conn.close()
        self.schema = _fold(" ".join(self._schema))
        self.in_schema = {n for n, texts in self.forms.items()
                          if any(form in self.schema for form in texts)}

    def _table(self, conn: sqlite3.Connection, table: str) -> None:
        rows = conn.execute('SELECT * FROM "%s"' % table.replace('"', '""'))
        names = [c[0] for c in rows.description]
        label, id_column = _ROW_LABELS.get(table, ("", ""))
        id_at = names.index(id_column) if id_column in names else None
        cells: list[str] = []
        owners: list[tuple[str, Any]] = []
        size = 0
        for row in rows:
            row_id = row[id_at] if id_at is not None else None
            for column, cell in zip(names, row):
                if isinstance(cell, bytes):
                    cell = cell.decode("utf-8", "replace")
                elif not isinstance(cell, str):
                    continue
                if (table, column) == ("meta", "key") and (
                        cell in _FIXED_META_KEYS):
                    self._schema.append(cell)
                    continue
                # What purge writes in the deny-list: its words are schema
                # text, not a copy.
                if (table, column) == ("purged_id", "purged_at"):
                    stamp = parse_purged_at(cell)
                    if stamp.kind:
                        cell = stamp.time
                        self._schema.append(format_purged_at(
                            stamp)[len(stamp.time):].strip())
                for form in _folds(cell):
                    cells.append(form)
                    owners.append((column, row_id))
                    size += len(form) + 1
            if size > self._CHUNK:
                self._record(table, label, cells, owners)
                cells, owners, size = [], [], 0
        self._record(table, label, cells, owners)

    def _record(self, table, label, cells, owners) -> None:
        """Record every cell that holds a needle or a watched word."""
        joined = "\0".join(cells)
        starts = [0, *itertools.accumulate(len(cell) + 1 for cell in cells)]

        def holders(form):
            found = set()
            at = joined.find(form)
            while at >= 0:
                cell = bisect.bisect_right(starts, at) - 1
                found.add(cell)
                at = joined.find(form, starts[cell + 1])
            return found

        def note(places, found):
            for cell in sorted(found):
                places[self._place(table, label, *owners[cell])] = None

        residue: set[int] = set()
        for n, texts in self.forms.items():
            found = set().union(*map(holders, texts))
            if found:
                self.in_cells.add(n)
                residue |= found
        note(self.places, residue)
        watched: set[int] = set()
        for word in self.watched:
            found = holders(word)
            # A date of the text is in the time of many rows.
            other = {cell for cell in found
                     if not _TIME_RE.fullmatch(cells[cell])}
            watched |= other
            if other:
                self.named.add(word)
            elif found:
                self.in_times.setdefault(word, self._place(
                    table, label, *owners[min(found)]))
        note(self.watched_places, watched)

    def _index(self, conn: sqlite3.Connection) -> None:
        """The index stores its terms compressed and without accents."""
        conn.execute("CREATE VIRTUAL TABLE temp.purge_terms USING "
                     "fts5vocab(main, memory_fts, row)")
        terms = "\0".join(term for (term,) in conn.execute(
            "SELECT term FROM purge_terms"))
        found = {n for n in self.forms if _plain(n) in terms}
        self.in_cells |= found
        if found:
            self.places["search index"] = None
        if any(_plain(word) in terms for word in self.watched):
            self.watched_places["search index"] = None

    def _place(self, table, label, column, row_id) -> str:
        """Name a place without echoing purged text."""
        if table.startswith("memory_fts_"):
            return "search index"
        if not label:
            place = "table %s" % table
            return ("a table whose name is withheld"
                    if any(name in _fold(table) for name in self._names)
                    else place)
        if column in _SHARED_COLUMNS:
            return "%s.%s column" % (table, column)
        shown = self._shown.get(row_id)
        if shown is None:
            shown = str(row_id)
            if (not _ROW_ID_RE.fullmatch(shown)
                    or any(name in _fold(shown) for name in self._names)):
                shown = "(id withheld)"
            self._shown[row_id] = shown
        return "%s %s%s" % (label, shown, "" if column in _TEXT_COLUMNS
                            else ", column %s" % column)


def _plain(text: str) -> str:
    """Lower case without diacritics, as the search index stores its terms."""
    if text.isascii():
        return text.lower()
    return "".join(ch for ch in unicodedata.normalize("NFD", text.lower())
                   if unicodedata.category(ch) != "Mn")


def _verdict(needle: str, search: _CellSearch, in_file, in_wal) -> str:
    """The only place that decides: "residue", "schema" or "gone"."""
    if needle in search.in_cells or needle in in_wal:
        return "residue"
    if needle in search.in_schema:
        return "schema"
    # A byte hit that no cell and no schema text explains is residue.
    return "residue" if needle in in_file else "gone"


def _without_index(places) -> list[str]:
    """The rows of the index entries are listed: they say more."""
    found = dict.fromkeys(places)
    if len(found) > 1:
        found.pop("search index", None)
    return list(found)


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
        # The caller has checked the namespaces of the store itself.
        applied = _apply_purge_transaction(clone, resolution, True)
        needles = _needles(clone, applied)
        return _scan_page_artifacts(pages_root, needles)
    except (sqlite3.Error, OSError, RuntimeError, ValueError):
        return False
    finally:
        clone.close()


def compact_and_verify(
        store_path: Path, needles: list[str],
        contents: frozenset[str] = frozenset(),
) -> tuple[dict[str, int], list[str], list[str]]:
    """optimize -> VACUUM -> checkpoint (busy flag checked) -> verify.

    ``contents`` are the whole purged texts. Returns the residue counts, the
    places that hold residue, and the places that hold a watched word (or
    ``_SCHEMA_TEXT`` for an excused one). The caller must print the last."""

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

    if not needles and not contents:
        return {}, [], []
    c = _open()
    try:
        schema_words = _tokens(_schema_sql(c))
    finally:
        c.close()
    # ``_needles`` leaves out a whole text that is a part of the schema SQL
    # ("ingestion" in ingestion_ts). Only a whole schema word stays out.
    needles = sorted({*needles, *(
        text for text in contents if len(text.strip()) >= _MIN_TOKEN_LEN
        and text.strip().lower() not in schema_words)})
    forms = {n: _written_forms(n, n in contents, schema_words)
             for n in needles}
    in_file = _byte_hits(store_path, forms)
    in_wal = _byte_hits(Path(str(store_path) + "-wal"), forms)
    search = _CellSearch(forms, _watched_words(needles, contents))
    search.run(store_path)
    verdicts = {n: _verdict(n, search, in_file, in_wal) for n in needles}
    in_schema = "schema" in verdicts.values()
    # A word that was not searched for must never be silent.
    for word in _left_out(needles, contents):
        texts = _folds(word)
        times = [search.in_times[t] for t in texts if t in search.in_times]
        if search.named.intersection(texts):
            continue
        if times:
            search.watched_places[times[0]] = None
        elif any(t in search.schema for t in texts):
            in_schema = True
    residue = {n: max(in_file.get(n, 0) + in_wal.get(n, 0), 1)
               for n, verdict in verdicts.items() if verdict == "residue"}
    places = _without_index(search.places)
    if any(n in in_wal for n in residue):
        places.append(store_path.name + "-wal")
    if any(n not in search.in_cells and n not in in_wal for n in residue):
        places.append(store_path.name)
    reported = _without_index(
        place for place in search.watched_places if place not in search.places)
    if in_schema:
        reported.append(_SCHEMA_TEXT)
    return residue, places, reported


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


def _verify_ledgers_clean(data_dir: Path, needles: list[str]) -> dict[str, int]:
    residue: dict[str, int] = {}
    ops = data_dir / "ops"
    if not ops.is_dir():
        return residue
    variants = [v for n in needles for v in _verify_needle_variants(n)]
    seen: set = set()
    for pattern in _VERIFY_SCOPE_PATTERNS:
        for path in ops.glob(pattern):
            if path.name in seen:
                continue
            seen.add(path.name)
            data = path.read_bytes().lower()
            for v in variants:
                c = data.count(v.lower())
                if c:
                    residue[str(path.name)] = (
                        residue.get(str(path.name), 0) + c)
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
    a WAL or journal of it. It can be deleted, or moved with its text."""
    try:
        names = set(os.listdir(path.parent))
    except OSError:
        return False
    return not names & {path.name + end for end in ("", "-wal", "-journal")}


def _snapshot_files(backup_dir: Path) -> list[Path]:
    return sorted(list(backup_dir.glob("store-*.sqlite"))
                  + list(backup_dir.glob("prerestore-*.sqlite")))


def _quoted(warnings: list[str]) -> bool:
    """True when a row still holds a word of the purged text."""
    return any(warning != _SCHEMA_TEXT for warning in warnings)


def _set_stamp(path: Path, ids: set[str], only_recorded: bool = False,
               **change: Any) -> None:
    """Change the deny-list entries of ``ids`` in ``path``: ``record`` is what
    a search of the file found, and ``partial`` says that a backup was not
    searched. A later run no longer has the text."""
    conn = _open_existing(path)
    try:
        if not ids or not _table_exists(conn, "purged_id"):
            return
        with conn:
            for mid, stamp in read_purged(conn).items():
                new = stamp._replace(**change)
                if (mid not in ids or new == stamp
                        or stamp.kind not in (PURGED_MEMORY, PURGED_FLAGGED)
                        or (only_recorded and not stamp.record)):
                    continue
                conn.execute(
                    "UPDATE purged_id SET purged_at=? WHERE id=?",
                    (format_purged_at(new), mid))
    finally:
        conn.close()


def _add_entries(path: Path, entries: dict[str, PurgedStamp],
                 record: str) -> None:
    """A backup that never had an id, and in which its text left residue or
    shared words, must keep that fact: list the id there."""
    conn = _open_existing(path)
    try:
        if not entries or not _table_exists(conn, "purged_id"):
            return
        with conn:
            when = _run_stamp(conn, frozenset(
                stamp.time for stamp in entries.values()))
            for mid, stamp in entries.items():
                if conn.execute("SELECT 1 FROM memory WHERE id=?",
                                (mid,)).fetchone() is None:
                    conn.execute(
                        "INSERT OR IGNORE INTO purged_id (id, purged_at) "
                        "VALUES (?, ?)", (mid, format_purged_at(stamp._replace(
                            time=when, record=record, partial=False))))
    finally:
        conn.close()


def _not_kept(conn: sqlite3.Connection,
              texts: dict[str, set[str]]) -> dict[str, set[str]]:
    """``texts`` without those that a memory row of this file still has under
    the same id: that row stays, so its text is not residue."""
    left = {mid: set(copies) for mid, copies in texts.items()}
    if left:
        for mid, content in conn.execute(
                "SELECT id, content FROM memory WHERE id IN (%s)"
                % _placeholders(list(left)), list(left)):
            left[mid].discard(content)
    return {mid: copies for mid, copies in left.items() if copies}


def _texts_in_backups(backup_dir: Path, paths: list[Path], ids: list[str],
                      claims: dict[str, Any], derived: dict[str, Any],
                      cards: set[str], allow_cross_namespace: bool,
                      ) -> dict[str, set[str]]:
    """The text of each row that the snapshots still have for ``ids``. A
    scrub removes these copies, so read them all before the first one."""
    from storelib.readonly import open_readonly

    texts: dict[str, set[str]] = {}
    for path in paths:
        try:
            if _alias_target(path, backup_dir) is not None:
                continue
            conn = open_readonly(path)
            try:
                res = _resolve(conn, ids, claims, derived)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - the scrub reports it
            continue
        # With the flag the run deletes these rows, so it knows their text.
        foreign = set() if allow_cross_namespace else {
            row["id"] for row in res["foreign"]}
        rows = dict(res["rows"])
        for sd in res["summary_deletes"]:
            rows.setdefault(sd["summary_id"], sd)
        for mid, row in rows.items():
            if mid not in foreign and row["content"]:
                texts.setdefault(mid, set()).add(row["content"])
                if row.get("type") == "entity_card":
                    cards.add(row["content"])
    return texts


def _cross_namespace_in_backups(backup_dir: Path, paths: list[Path],
                                ids: list[str], claims: dict[str, Any],
                                derived: dict[str, bool] | None = None,
                                ) -> list[dict[str, Any]]:
    """The rows of other namespaces that a scrub of ``ids`` would change. A
    snapshot can have a link that the live store no longer has. This only
    reads. A snapshot that cannot be read here is left to the scrub, which
    makes the same check again before it changes the file."""
    from storelib.readonly import open_readonly

    found: list[dict[str, Any]] = []
    for path in paths:
        if _alias_target(path, backup_dir) is not None:
            continue
        try:
            conn = open_readonly(path)
            try:
                foreign = _resolve(conn, ids, claims, derived)["foreign"]
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - the scrub reports it
            continue
        found += [{**row, "found_in": path.name} for row in foreign]
    return found


def _describe_foreign(rows: list[dict[str, Any]]) -> str:
    """The namespaces, then the ids. Never the content of a row."""
    def _namespace_label(namespace):
        return "NULL" if namespace is None else "'%s'" % namespace

    notes = {_MERGED_TEXT_EDIT: ", only its merged text",
             _EVIDENCE_DELETION: ", evidence of an episode"}
    return "%s: %s" % (
        _capped(dict.fromkeys(_namespace_label(r["namespace"]) for r in rows)),
        _capped("%s (namespace %s, in %s%s)" % (
            r["id"], _namespace_label(r["namespace"]), r["found_in"],
            notes.get(r["kind"], "")) for r in rows))


def _refuse_foreign(rows: list[dict[str, Any]], as_json: bool) -> int:
    print("[zmem] purge REFUSED: this would also delete or change rows of "
          "other namespaces, %s. Nothing was deleted. Check these rows. To "
          "purge them too, run the same command again with %s" % (
              _describe_foreign(rows), _CROSS_NAMESPACE_FLAG), file=sys.stderr)
    if as_json:
        print(json.dumps({
            "result": "refused", "reason": "cross_namespace",
            "exit_code": 4, "purged": [], "cross_namespace_rows": rows,
            "override_flag": _CROSS_NAMESPACE_FLAG}, indent=2, default=str))
    return 4


class _Residue(RuntimeError):
    """A backup that was searched and still holds the text. It can also have
    no answer for other ids, see ``_blind_ids``."""

    unproven_ids: tuple[str, ...] = ()


def _blind_ids(chain: list[str], present: set[str],
               known: dict[str, set[str]], listed: set[str],
               stamps: dict[str, PurgedStamp], partial: frozenset[str],
               retry: bool, has_list: bool) -> tuple[list[str], list[str]]:
    """The ids for which a backup gives no answer: no row and no text to
    search here, and no record that holds. A record does not hold for a
    ``partial`` id: a copy of it can be in the file that no run searched.
    Returns (not verified, not searched)."""
    unproven: list[str] = []
    unsearched: list[str] = []
    for mid in sorted(set(chain) - present):
        if known.get(mid):
            continue
        if mid in partial:
            unproven.append(mid)
        elif mid in listed or (retry and not has_list):
            if not stamps.get(mid, PurgedStamp()).record:
                unproven.append(mid)
        elif retry:
            unsearched.append(mid)
    return unproven, unsearched


def _scrub_snapshot(path: Path, chain: list[str],
                    needles: list[str],
                    root: Path | None = None,
                    contents: frozenset[str] = frozenset(),
                    retry: bool = False,
                    allow_cross_namespace: bool = False,
                    claims: dict[str, Any] | None = None,
                    derived: dict[str, bool] | None = None,
                    texts: dict[str, set[str]] | None = None,
                    cards: frozenset[str] = frozenset(),
                    entries: dict[str, PurgedStamp] | None = None,
                    partial: frozenset[str] = frozenset(),
                    live: dict[str, PurgedStamp] | None = None,
                    ) -> dict[str, str]:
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
        res = _resolve(conn, chain, claims, derived)
        has_list = _table_exists(conn, "purged_id")
        listed = (_denylisted_ids(conn) & set(chain)) if has_list else set()
        known = texts or {}
        live_times = {mid: (live or {}).get(mid, PurgedStamp()).time
                      for mid in chain}
        if not res["chain"]:
            # Without a text to search for, only a snapshot whose own
            # deny-list rules out an earlier, unfinished scrub is skipped,
            # and no run must have left a backup unsearched.
            if (not known and not listed and not partial
                    and (has_list or not retry)):
                # No stamp says that a run ever searched this file.
                return {"snapshot": path.name, "status": "skipped",
                        "detail": "no purged id present" + (
                            "; WARNING: not searched, because this run has "
                            "no text to search for" if retry else "")}
            applied = None
        else:
            try:
                # Later than the live entries: see ``copied``.
                applied = _apply_purge_transaction(
                    conn, res, allow_cross_namespace,
                    taken=frozenset(live_times.values()))
            except _CrossNamespace as e:
                raise RuntimeError(
                    "not changed: the scrub would also delete or change rows "
                    "of other namespaces, %s. Check them. To purge them too, "
                    "run the same command again with %s" % (
                        _describe_foreign([{**row, "found_in": path.name}
                                           for row in e.rows]),
                        _CROSS_NAMESPACE_FLAG)) from e
        # A retry may reach a snapshot after the live store no longer has the
        # deleted row, so the caller cannot supply its plaintext needle. The
        # snapshot still has the original row; derive its local fingerprints
        # before closing it rather than accepting a false clean result.
        local_needles: set[str] = set()
        present: set[str] = set()
        if applied is not None:
            present = {*applied["rows"],
                       *(sd["summary_id"] for sd in applied["summary_deletes"])}
            # The words that the live store left out are judged against the
            # live rows. Only a snapshot that has the row takes them.
            local_needles = set(needles) | set(_needles(conn, applied))
            contents = contents | _purged_contents(applied)
        outsiders = _not_kept(conn, known)
        copies = (sorted(set().union(*outsiders.values()))
                  if outsiders else [])
        if copies:
            borrowed = {"chain": list(range(len(copies))),
                        "cited": sorted({*chain, *known}), "cards": cards,
                        "rows": {i: {"content": text}
                                 for i, text in enumerate(copies)}}
            local_needles |= set(_needles(conn, borrowed))
            contents = contents | _purged_contents(borrowed)
        # An id whose row is not here: it was removed, or could have been.
        # Without its text, only the record of an earlier search says that
        # the text is gone.
        absent = (listed if has_list else set(chain) if retry else set()
                  ) | (partial & set(chain))
        absent -= present
        stamps = read_purged(conn) if has_list else {}
        unproven, unsearched = _blind_ids(
            chain, present, known, listed, stamps, partial, retry, has_list)
        # A scrub of this file writes a later time than the live entry has.
        # Another record can be a copy: it says that the store was clean, not
        # this file, which can have a text that came back (#772). Limit: a copy
        # can be later too, and then there is no warning. That is so when a
        # restore brought back an older entry (prerestore-* has the later one),
        # when a second store uses this directory, or when the clock went back.
        copied = [mid for mid in sorted(absent - set(unproven))
                  if not known.get(mid) and not (
                      live_times[mid] and stamps.get(mid, PurgedStamp()).time
                      > live_times[mid])]
        quoted_before = any(
            stamps.get(mid, PurgedStamp()).record == PURGED_QUOTED
            for mid in absent)
        outside = retry and any(known.get(mid) for mid in absent)
    finally:
        conn.close()

    residue, places, warnings = compact_and_verify(
        path, sorted(local_needles), contents)
    conn = _open_existing(path)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    searched = set(chain) | set(known)
    if integrity != "ok":
        # No record of a search may stay in this file. If it takes no write,
        # the next run checks it again before it trusts one.
        with contextlib.suppress(sqlite3.Error):
            _set_stamp(path, searched, record="")
        raise RuntimeError(
            "snapshot %s integrity_check=%s after scrub" % (path.name, integrity))
    # A new record is only for a row that this file had: a text from elsewhere
    # can be an older one. Residue or a warning is listed also for the others.
    if residue:
        _set_stamp(path, searched, record="")
        _add_entries(path, entries or {}, "")
        found = _Residue(
            "snapshot %s holds %d needle byte(s) after scrub, found in: %s%s%s"
            ". If that place is an unrelated row of an old backup that shares "
            "a word, delete that backup"
            % (path.name, sum(residue.values()), _capped(places),
               "; words of the text are also in: " + _capped(warnings)
               if warnings else "",
               _card_hint(path, sorted(searched), backup=True)))
        found.unproven_ids = tuple(unproven)
        raise found
    if _quoted(warnings):
        _set_stamp(path, searched, only_recorded=True, record=PURGED_QUOTED)
        _set_stamp(path, present, record=PURGED_QUOTED)
        _add_entries(path, entries or {}, PURGED_QUOTED)
    else:
        _set_stamp(path, present, record=PURGED_VERIFIED)
    status = "compacted" if applied is None else "scrubbed"
    remarks = ""
    if outside:
        remarks = ("; the text searched for came from another snapshot or the "
                "live store, and can be an older one")
    if warnings:
        remarks += ("; WARNING - words of the purged text are also in: %s"
                 % _capped(warnings))
    elif quoted_before:
        remarks += ("; WARNING - an earlier search found that kept rows share "
                    "words with the deleted memory. A text that came back after "
                    "that search is not covered")
    if unsearched:
        remarks += ("; WARNING: not searched for %s, because this run has no "
                    "text for them" % _capped(unsearched))
    if copied:
        remarks += ("; WARNING: not searched for %s. The record of a clean "
                    "search can be a copy from the store, and this backup can "
                    "hold a text that came back after that search. Check it, "
                    "or delete it if you do not need it" % _capped(copied))
    if unproven:
        return {"snapshot": path.name, "status": "not verified",
                "unproven_ids": unproven,
                "detail": "integrity ok; no row, no text and no record of a "
                          "search for %s%s" % (_capped(unproven), remarks)}
    if res["kept_history"]:
        remarks += ("; WARNING: older versions of %s stay in this backup, "
                    "because its deny-list entry does not say if it was a "
                    "derived summary. Delete this backup if they hold the text"
                    % _capped(res["kept_history"]))
    if applied is None and not known:
        detail = ("integrity ok; no purged row present; an earlier search "
                  "recorded no residue (a text that came back after it is not "
                  "covered)")
    elif warnings:
        detail = "integrity ok"
    else:
        detail = "integrity ok, no residue"
    return {"snapshot": path.name, "status": status, "detail": detail + remarks}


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
    """The text of an unexpected exception can quote what it failed on. So can
    one of sqlite3: its decode error holds the text of the cell."""
    if isinstance(exc, sqlite3.Error) and str(exc).startswith(
            "Could not decode"):
        return "a text value in the store is not UTF-8"
    if isinstance(exc, (sqlite3.Error, OSError, RuntimeError, ValueError)):
        return _esc(exc)
    return type(exc).__name__


def _print_warnings(warnings: list[str], stream) -> None:
    rows = [w for w in warnings if w != _SCHEMA_TEXT]
    for w in rows[:_MAX_LISTED]:
        print("[zmem] purge: WARNING - surviving %s still quotes "
              "purged-content tokens (kept by design; remove it too "
              "if that is not intended)" % w, file=stream)
    if len(rows) > _MAX_LISTED:
        print("[zmem] purge: WARNING - %d more surviving place(s) still quote "
              "purged-content tokens" % (len(rows) - _MAX_LISTED), file=stream)
    if len(rows) < len(warnings):
        print("[zmem] purge: WARNING - a word of the purged text is part of "
              "the schema text of the store (the SQL of its tables and "
              "indexes, with its comments, a fixed key of table meta, or a "
              "fixed word of the deny-list). No "
              "cell holds that word", file=stream)


def _print_snapshots(snapshots: list[dict[str, str]], stream) -> None:
    for s in snapshots:
        print("[zmem] purge: %s %s (%s)" % (
            s["status"], s["snapshot"], s["detail"]), file=stream)
    excused = sum("WARNING -" in s["detail"] for s in snapshots)
    if excused:
        print("[zmem] purge: WARNING - %d snapshot(s) still hold words of the "
              "purged text (see the lines above)" % excused,
              file=stream)


def _print_edited(paths: list[str], stream) -> None:
    if paths:
        print("[zmem] purge: WARNING - an edited copy of an installed "
              "procedure was kept and can still hold the purged text: %s. "
              "Unless it is in a '-retired' directory, it is still installed "
              "and active. Check it, and delete it if it has the text"
              % _capped(paths), file=stream)


_NOT_VERIFIED = "backup compacted but NOT verified: "


def _report_failures(failures: list[tuple[int, str]],
                     all_ran: bool = True) -> int:
    """Print every failure of one run together; return the first exit code."""
    for _, message in failures:
        print("[zmem] purge FAILED: %s" % message, file=sys.stderr)
    if all(message.startswith(_NOT_VERIFIED) for _, message in failures):
        return failures[0][0]
    print("[zmem] purge: %s clean-up step ran. Fix what is named "
          "above, then run the same command again to repeat the clean-up "
          "steps. Keep the ids in the purged_id deny-list: a run without them "
          "is refused as an unknown id. The second run searches the live store "
          "only with a text that a backup still holds. Without one, its exit 0 "
          "does not show that the places named above are clean. Check them "
          "yourself%s" % (
              "every other" if all_ran else "not every",
              ". Running again is for the other lines, not for the NOT "
              "verified files" if any(
                  m.startswith(_NOT_VERIFIED) for _, m in failures) else ""),
          file=sys.stderr)
    return failures[0][0]


def cmd_purge(*, ids: list[str], scrub_backups: bool = False,
              strict_scrub: bool = False, out_dir: str | None = None,
              as_json: bool = False,
              allow_cross_namespace: bool = False) -> int:
    """`store.py purge --id <id> [...] [--scrub-backups --out-dir DIR]`.

    Exit ladder: 0 no residue found (a WARNING names what a kept row or the
    schema text still shares with the text); 2 bad usage (incl. an invalid
    ZMEM_TEST_LEDGER_FAMILIES token); 3 unknown id; 4 maintenance, schema,
    backup, consolidate, live-connection, or live-writer refusal, or the
    purge would delete a row, evidence of an episode, or merged text of
    another namespace than the named row that leads to it and
    ``allow_cross_namespace`` is not set (nothing is deleted, also not in a
    backup; ``--json`` prints the rows);
    5 residue detected OR the delivery-state skew refusal (an ops file family this client cannot
    scrub — in that case NOTHING was deleted, the store was not even
    opened, and no purged_id rows exist); 6 compaction/scrub failure;
    7 strict scrub found restore-forensic or restore-work directories in
    the backup directory or restore-stash directories beside the store.
    Strict recovery check failures report whether the live purge was applied.
    A sqlite3 error before the deletion commits (a locked or damaged store) is
    4: nothing was deleted.
    6 is also a snapshot that is NOT verified: it holds no row of a purged id,
    this run has no text to search for, and either its entry has no record of
    a search or an earlier run left a backup unsearched (``partial``, which a
    copied record does not override). Without ``partial``, a record that is not
    newer than the live entry can be a copy: that is 0 with a WARNING. A retry
    that reads a text from a backup searches the live store with it, with the
    same exit codes.

    After the deletion commits, every clean-up step runs even when an earlier
    one failed; the exit code is that of the FIRST failure, so 6 can hide a
    later 5: each failure has its own FAILED line (issue #711). One exception:
    if the store takes no write to withdraw an old record, the backups are not
    scrubbed, because the next run needs their text (issue #772)."""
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
    committed = False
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
            unreadable = sum(not e.time for e in read_purged(conn).values())
            if unreadable:
                print("[zmem] purge: WARNING - %d deny-list row(s) in "
                      "purged_id have a purged_at that cannot be read. Each "
                      "still blocks its id and is in no run" % unreadable,
                      file=sys.stderr)
            try:
                res = _resolve(conn, ids)
            except RuntimeError as e:
                # AC6 refusal: a keeper row still quotes the purged text
                # and can neither be rewritten nor deleted autonomously.
                # Nothing was modified; the named row needs operator action
                # first.
                print("[zmem] %s" % e, file=sys.stderr)
                return 4
            # Without the rows that are in the store: they were not removed.
            denylisted = _denylisted_ids(conn) - {
                r[0] for r in conn.execute("SELECT id FROM memory")}
            unknown = [i for i in res["missing"] if i not in denylisted]
            if unknown:
                print("[zmem] purge REFUSED: unknown id(s): %s"
                      % ", ".join(unknown), file=sys.stderr)
                return 3
            # A named id that is in the store is a purge, not a retry, also if
            # it is listed: an older client listed evidence ids like memory.
            retry_ids = res["missing"]
            # A retry must reach the older versions too (backups can predate
            # the update that made the requested id).
            retry_run_ids, claims, derived = _same_run_ids(
                conn, retry_ids, ids)
            left = _old_run_ids(conn, retry_ids, ids) if scrub_backups else []
            if left:
                print("[zmem] purge: WARNING - an older client purged these "
                      "ids at the same time as a named id: %s. Its entries do "
                      "not say that it was one run, so backups keep their "
                      "rows. Some can be ids of evidence, which an unrelated "
                      "memory can also have: check the row in the backup "
                      "before you name an id with --id"
                      % _capped(left), file=sys.stderr)
            for mid, row in res["rows"].items():
                claims[mid] = (
                    (_REMOVED_WITH_FLAG, _namespace_key(row["namespace"]))
                    if mid in res["flagged"]
                    else (_SAME_ROW, (row["namespace"], row["content"])))
            foreign = [{**row, "found_in": STORE_PATH.name}
                       for row in res["foreign"]]
            # The same rows may go in the backups too.
            seen_snapshots: list[Path] = []
            foreign_in_backups: list[dict[str, Any]] = []
            if bdir is not None:
                with contextlib.suppress(OSError):  # the scrub reports it
                    seen_snapshots = _snapshot_files(bdir)
                foreign_in_backups = _cross_namespace_in_backups(
                    bdir, seen_snapshots, res["chain"] + retry_run_ids,
                    claims, derived)
            if (foreign or foreign_in_backups) and not allow_cross_namespace:
                return _refuse_foreign(foreign + foreign_in_backups, as_json)
            # Pages are immutable derived copies outside SQLite. Derive the
            # exact post-purge needles in a clone, then refuse before mutating
            # live state if any safe-to-read page artifact still carries one.
            if res["chain"] and not _preflight_pages_clean(conn, ids, STORE_PATH.parent):
                print("[zmem] purge REFUSED: page artifacts require explicit operator cleanup before purge",
                      file=sys.stderr)
                return 4
            namespaces = _touched_namespaces(conn, res)
            if len(namespaces) > 1:
                doomed = dict.fromkeys(res["chain"] + [
                    sd["summary_id"] for sd in res["summary_deletes"]])
                print("[zmem] purge: will remove %d row(s) (%s) and touch %d "
                      "namespaces: %s" % (
                          len(doomed), _capped(doomed),
                          len(namespaces), _capped(namespaces)),
                      file=sys.stderr)
            if foreign_in_backups:
                print("[zmem] purge: will also delete or change rows of "
                      "other namespaces in backups, %s"
                      % _describe_foreign(foreign_in_backups), file=sys.stderr)
            if res["chain"]:
                try:
                    # With backups to scrub, the entries say "partial"
                    # from the commit until every backup was searched.
                    applied = _apply_purge_transaction(
                        conn, res, allow_cross_namespace,
                        unsearched_backups=bdir is not None)
                except _CrossNamespace as e:
                    # Another process moved a row after the check.
                    return _refuse_foreign(
                        [{**row, "found_in": STORE_PATH.name}
                         for row in e.rows], as_json)
                except RuntimeError as e:
                    # A transaction refusal rolls back all writes, including
                    # the target deletion and entity reaping. A sqlite3.Error
                    # does too: see the end of this function.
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
            committed = True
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
            needles_listed = True
            try:
                needles = _needles(conn, applied)
            except Exception as e:  # noqa: BLE001 - reported below
                needles, needles_listed = sorted(contents), False
                failures.append((6, "could not list the words to search for "
                                 "(%s); only whole texts were searched"
                                 % _why(e)))
            applied["retry_ids"] = retry_ids

            # Read the backups first: a retry has no other copy of the text,
            # and the live store is searched with it too.
            snapshot_targets: list[str] = []
            found_snapshots: list[Path] = []
            texts: dict[str, set[str]] = {}
            cards: set[str] = set()
            unsearched = False
            if bdir is not None:
                snapshot_targets = list(dict.fromkeys(
                    list(applied["chain"]) + retry_run_ids))
                try:
                    # A snapshot that is gone since the check must be reported.
                    found_snapshots = sorted(
                        {*seen_snapshots, *_snapshot_files(bdir)})
                except OSError as e:
                    unsearched = True
                    failures.append((6, "backup scrub failed (%s)" % _esc(e)))
                cards = {row["content"] for row in applied["rows"].values()
                         if row.get("type") == "entity_card"}
                texts = _texts_in_backups(
                    bdir, found_snapshots, snapshot_targets, claims, derived,
                    cards, allow_cross_namespace)
                for mid, row in {**applied.get("summary_rows", {}),
                                 **applied["rows"]}.items():
                    if row.get("content"):
                        texts.setdefault(mid, set()).add(row["content"])
            # ``needles`` are of the rows that this run deleted. The backups
            # get only these: each one judges a borrowed text by its own rows.
            # A backup can hold another value of a deleted row.
            own = {**applied.get("summary_rows", {}), **applied["rows"]}
            borrowed = _not_kept(conn, {
                mid: copies - {own.get(mid, {}).get("content")}
                for mid, copies in texts.items()})
            live_needles, live_contents = needles, contents
            if borrowed:
                copies = sorted(set().union(*borrowed.values()))
                extra = {"chain": list(range(len(copies))),
                         "cited": sorted(borrowed), "cards": cards,
                         "rows": {i: {"content": text}
                                  for i, text in enumerate(copies)}}
                live_contents = contents | _purged_contents(extra)
                try:
                    live_needles = sorted({*needles, *_needles(conn, extra)})
                except Exception as e:  # noqa: BLE001 - reported below
                    live_needles = sorted({*needles, *copies})
                    needles_listed = False
                    failures.append((6, "could not list the words to search "
                                     "for (%s); only whole texts were searched"
                                     % _why(e)))
        finally:
            conn.close()

        warnings: list[str] = []
        residue: dict[str, int] = {}
        live_searched = False
        searched = set(applied["chain"]) | {
            sd["summary_id"] for sd in applied["summary_deletes"]}
        try:
            residue, residue_places, warnings = compact_and_verify(
                STORE_PATH, live_needles, live_contents)
            live_searched = True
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
                             "assume it is gone%s" % (
                                 STORE_PATH.name, worst_count, len(worst_n),
                                 hashlib.sha256(
                                     worst_n.encode("utf-8")).hexdigest()[:16],
                                 len(residue), _capped(residue_places),
                                 _card_hint(STORE_PATH, sorted(
                                     searched | set(borrowed))))))

        data_dir = STORE_PATH.parent
        drop_ids = set(applied["chain"])
        drop_ids |= {sd["summary_id"] for sd in applied["summary_deletes"]}
        drop_ids |= set(applied.get("retry_ids", []))
        drop_ids |= denylisted
        led: dict[str, int] = {"files_scrubbed": 0, "entries_dropped": 0,
                               "tmp_removed": 0}
        lres: dict[str, int] = {}
        scrub_error: Exception | None = None
        before_ledgers = len(failures)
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
                        more = scrub_ledgers(data_dir, drop_ids, live_needles)
                        led = {k: led.get(k, 0) + more.get(k, 0) for k in led}
                    except Exception as e:  # noqa: BLE001 - reported below
                        scrub_error = e
                    # Verify even after a failed scrub: report both.
                    lres = _verify_ledgers_clean(data_dir, live_needles)
                    if not lres:
                        break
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

        # The record of the live search, once, and only after every place.
        # ``outdated``: the ids whose older record this run does not confirm.
        withdrawn = True
        outdated = searched | set(borrowed)
        clean = False
        if len(failures) > before_ledgers:
            outdated |= set(retry_run_ids)
        elif live_searched and needles_listed and not residue:
            clean = True
            if not _quoted(warnings):
                outdated = searched
        try:
            if not clean:
                _set_stamp(STORE_PATH, outdated, record="")
            elif _quoted(warnings):
                _set_stamp(STORE_PATH, searched, record=PURGED_QUOTED)
                _set_stamp(STORE_PATH, set(borrowed), only_recorded=True,
                           record=PURGED_QUOTED)
            else:
                _set_stamp(STORE_PATH, searched, record=PURGED_VERIFIED)
        except sqlite3.Error as e:
            failures.append((6, "could not record the search (%s)" % _why(e)))
            # An older record can still say "clean". Withdraw it. If that
            # fails too, the backups must keep the text for the next run.
            try:
                _set_stamp(STORE_PATH, outdated, record="")
            except sqlite3.Error:
                withdrawn = False
                # The purge itself removed the older record of ``searched``.
                if outdated - searched:
                    failures.append((6, "the store takes no write, so an older "
                                     "record can still say that it is clean of "
                                     "%s. Do not trust that record"
                                     % _capped(sorted(outdated - searched))))
                if bdir is not None:
                    failures.append((6, "the backups were not scrubbed: the "
                                     "store takes no write, and they can hold "
                                     "the only text to search for. Do not "
                                     "delete one. The next run needs the same "
                                     "--scrub-backups directory"))

        snapshots: list[dict[str, str]] = []
        artifact_status = 0
        if bdir is not None and withdrawn:
            conn = _open_existing(STORE_PATH)
            try:
                live_stamps = read_purged(conn)
            finally:
                conn.close()
            entries = {mid: stamp for mid, stamp in live_stamps.items()
                       if mid in texts
                       and stamp.kind in (PURGED_MEMORY, PURGED_FLAGGED)}
            unfinished = frozenset(
                mid for mid in retry_run_ids
                if live_stamps.get(mid, PurgedStamp()).partial)
            # A retry that found a text: a run that dies leaves the fact.
            _set_stamp(STORE_PATH, set(entries), partial=True)
            unanswered: set[str] = set()
            for snap in found_snapshots:
                # Issue #711: one bad snapshot must not leave the text in
                # the ones that sort after it.
                try:
                    result = _scrub_snapshot(
                        snap, snapshot_targets, needles, root=bdir,
                        contents=contents, retry=bool(retry_run_ids),
                        allow_cross_namespace=allow_cross_namespace,
                        claims=claims, derived=derived, texts=texts,
                        cards=frozenset(cards), entries=entries,
                        partial=unfinished, live=live_stamps)
                    unanswered.update(result.pop("unproven_ids", ()))
                    snapshots.append(result)
                except Exception as e:  # noqa: BLE001 - reported below
                    unsearched = unsearched or not isinstance(e, _Residue)
                    unanswered.update(getattr(e, "unproven_ids", ()))
                    why = _why(e)
                    if _is_gone(snap):
                        snapshots.append({
                            "snapshot": snap.name, "status": "gone",
                            "detail": "another process deleted or moved it"})
                        why = ("it disappeared during the purge and was not "
                               "scrubbed. Purge cannot tell a deleted "
                               "snapshot from a moved one, and a moved copy "
                               "can still hold the purged text. If it was "
                               "moved, move it back before the next run")
                    failures.append((6, "backup scrub failed (%s: %s)" % (
                        _esc(snap.name), why)))
            # F-016: an ALIASED snapshot was refused, so its content is
            # NOT verified free of the purged content. The flag's
            # contract is completeness, so the purge reports the
            # failure through its own "backup scrub failed" channel --
            # but the refusal is per snapshot, so every legitimate
            # snapshot beside it was still scrubbed.
            refused = [s for s in snapshots
                       if s.get("status") == "refused"]
            unsearched = unsearched or bool(refused) or any(
                s["status"] == "gone" for s in snapshots)
            # An id that a backup could not answer for stays partial. One
            # without a text is clear when no such backup is left.
            if not unsearched and bdir.is_dir():
                _set_stamp(STORE_PATH, (set(entries) | unfinished | set(
                    applied.get("stamped", ()))) - unanswered, partial=False)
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
            unproven = [s["snapshot"] for s in snapshots
                        if s["status"] == "not verified"]
            if unproven:
                no_text = [mid for mid in snapshot_targets
                           if mid not in texts and mid in live_stamps]
                same = "Another run gives the same result" + (
                    " unless a backup that failed above holds the text"
                    if unsearched else "")
                if no_text and all(live_stamps[m].record for m in no_text):
                    way = (". %s. Check each file. To end this, delete every "
                           "backup named here if you do not need it, run this "
                           "command again, and then make a new one" % same)
                else:
                    way = (", and no purge command can change this. %s. A new "
                           "backup copies the deny-list and can get it too, "
                           "and deleting a backup does not change that. Check "
                           "each file yourself" % same)
                failures.append((6, _NOT_VERIFIED + "%s. Nothing here has "
                                 "the text to search for%s" % (
                                     _capped(unproven), way)))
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
        # purged-content tokens (mid-chain successors, kept evidence, entity
        # names) are by design kept. ``warnings`` names them, also in a failed
        # run: only this run still has the words.
        edited = list(dict.fromkeys(
            _shown_path(path, frozenset() if retry_ids else contents)
            for path in preserved))
        if failures:
            # The next run no longer has the words: say all of it now.
            _print_warnings(warnings, sys.stderr)
            _print_edited(edited, sys.stderr)
            _print_snapshots([s for s in snapshots
                              if s["status"] != "refused"], sys.stderr)
            return _report_failures(failures, all_ran=withdrawn)

        # A scrub retry has no live rows, so no live needles can be derived
        # and the byte-verify below would be vacuous — report that honestly
        # instead of printing a clean-verify claim (review round 5, probe A).
        is_scrub_retry = bool(retry_ids) and not applied["chain"]
        unrecorded: list[str] = []
        quoted_ids: list[str] = []
        if retry_ids:
            conn = _open_existing(STORE_PATH)
            try:
                stamps = read_purged(conn)
            finally:
                conn.close()
            records = {mid: stamps.get(mid, PurgedStamp()).record
                       for mid in retry_ids}
            unrecorded = [mid for mid in retry_ids if not records[mid]]
            quoted_ids = [mid for mid in retry_ids
                          if records[mid] == PURGED_QUOTED]
        # Named ids that no text of a backup could search for in the live store.
        blind = [mid for mid in retry_ids if mid not in borrowed]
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
        if retry_ids:
            payload["retry_ids_without_record"] = unrecorded
            payload["retry_ids_quoted"] = quoted_ids
        if is_scrub_retry:
            payload["scrub_retry_ids"] = retry_ids
            payload["live_byte_verify"] = (
                "searched with the text of the backups" if borrowed else
                "skipped: purged rows absent, no live needles derivable")
        elif retry_ids:
            # Mixed batch: fresh ids were purged, deny-listed ids rode along.
            # Their residue is not re-scannable here (no needles derivable),
            # so scope the clean claim (review round 5, residual edge).
            payload["scrub_retry_ids"] = retry_ids
            payload["scrub_retry_note"] = (
                "deny-listed id(s) rode along; their live residue is not "
                "re-scanned in this run" if blind else
                "deny-listed id(s) rode along; the live store was searched "
                "with the text of the backups")
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            if is_scrub_retry:
                print("[zmem] purge: scrub retry for deny-listed id(s): %s"
                      % ", ".join(retry_ids))
                if borrowed:
                    print("[zmem] purge: live store: searched with the text "
                          "that the backups hold for %s (it can be an older "
                          "one); %s" % (
                              _capped(sorted(borrowed)),
                              "see the WARNING lines" if warnings
                              else "no copy found"))
                else:
                    print("[zmem] purge: recovery phases completed; live "
                          "byte-verify NOT re-run (rows absent, no live "
                          "needles derivable; --scrub-backups searches each "
                          "snapshot, or says NOT verified)")
            else:
                print("[zmem] purge: removed %d row(s): %s" % (
                    len(applied["chain"]), ", ".join(applied["chain"])))
                if warnings:
                    print("[zmem] purge: live store: compacted; it still "
                          "holds a word of the purged text that purge does "
                          "not count as residue. If the text is only that "
                          "word, this is the whole text (see the WARNING "
                          "lines)")
                elif edited:
                    print("[zmem] purge: live store: compacted; the purged "
                          "text was not found there (see the WARNING lines)")
                else:
                    print("[zmem] purge: live store: compacted and "
                          "byte-verified clean")
                if blind:
                    print("[zmem] purge: note: deny-listed id(s) %s rode "
                          "along; their live residue is not re-scanned in "
                          "this run" % ", ".join(blind))
            if led["entries_dropped"]:
                print("[zmem] purge: scrubbed %d ledger entr%s across %d "
                      "file(s)" % (led["entries_dropped"],
                                   "y" if led["entries_dropped"] == 1 else "ies",
                                   led["files_scrubbed"]))
            unseen = [mid for mid in unrecorded if mid in blind]
            if unseen:
                print("[zmem] purge: WARNING - the live store has no record "
                      "of a clean search for %s, and this run did not search "
                      "it. Check it yourself" % _capped(unseen))
            if quoted_ids:
                print("[zmem] purge: WARNING - an earlier search of the live "
                      "store found that kept rows share words with the deleted "
                      "memory %s. A text that came back after that search is "
                      "not covered" % _capped(quoted_ids))
            _print_snapshots(snapshots, sys.stdout)
            _print_warnings(warnings, sys.stdout)
            _print_edited(edited, sys.stdout)
        return artifact_status
    except (sqlite3.Error, RuntimeError) as exc:
        # RuntimeError: connect() refuses a schema_version that it cannot use.
        if committed:
            print("[zmem] purge FAILED: the deletion was committed, but the "
                  "clean-up is incomplete (%s). Run the same command again "
                  "to repeat the clean-up steps. It searches the live store "
                  "again only with a text that a backup still holds: check "
                  "that yourself"
                  % _why(exc), file=sys.stderr)
            return 6
        print("[zmem] purge REFUSED: the store is locked, damaged or of "
              "another schema (%s). Nothing was deleted. Stop other users of "
              "the store, or check it with doctor.py, then run the same "
              "command again" % _why(exc), file=sys.stderr)
        return 4
    finally:
        if c_token is not None:
            _release_lock("consolidate", c_token)
        if b_token is not None:
            _release_lock("backup", b_token)
        if s_token is not None:
            _release_named_lock("schema", s_token)
        _release_named_lock("maintenance", m_token)
