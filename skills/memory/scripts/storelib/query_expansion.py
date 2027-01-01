"""Opt-in recall help (issue #635): reviewed terms and one cited bridge.

The ordinary search has already run when this code starts. It can add at most
``MAX_RECOVERED`` rows that hold a reviewed term, and one linked row that holds
a word of the query that the answer lacks. Both stay within the row limits of
the caller.

The vocabulary is the alias table of the entities. An ordinary write gives an
entity one alias; only the operator commands ``entity-merge --confirm`` and
``reconcile-entity-aliases --apply`` give it a second one. Nothing is learned
from a query, and nothing is written here.
"""

from __future__ import annotations

import re
import sqlite3
import time

from storelib.entity import _CAMELCASE_RE, _eligible_name, _is_credential_shaped
from storelib.schema import CONFIDENCE_FLOOR, _normalize_content

MAX_RECOVERED = 2
MAX_PHRASE_WORDS = 4
MAX_REVIEWED_TERMS = 8
MAX_CANDIDATES = 32
# No caller deadline reaches store.py, so the extra work has its own limit. No
# new step starts after it; a step that runs is not stopped.
TIME_LIMIT_S = 0.5


def _whole(text: str, *, loose: bool = False) -> re.Pattern:
    """``text`` as a whole word: RFC-418 is not in RFC-4180, nor cfg in cfg_v2.

    ``loose`` lets a space stand for a hyphen and the reverse.
    """
    body = (r"[\s-]+".join(map(re.escape, re.split(r"[\s-]+", text.strip("- "))))
            if loose else re.escape(text))
    return re.compile(r"(?<![\w/-])(?<!\w\.)" + body + r"(?![\w/-]|\.\w)", re.I)


def _is_identifier(word: str) -> bool:
    return len(word) >= 3 and bool(
        re.search(r"\d|_|::|\w\.\w", word) or _CAMELCASE_RE.fullmatch(word))


def _text(row: dict) -> str:
    return f"{row.get('content') or ''}\n{row.get('tags') or ''}"


def _marks(values) -> str:
    return ",".join("?" * len(values))


def _reviewed_groups(conn: sqlite3.Connection, words: list[str],
                     namespaces: list[str] | None) -> tuple[list[dict], bool]:
    """The phrases of the query that name an entity with more than one alias.

    The entity must belong to a live memory of the searched namespaces, so the
    vocabulary of one project does not act in another one.
    """
    spans: dict[str, tuple[int, int]] = {}
    for size in range(MAX_PHRASE_WORDS, 0, -1):
        for start in range(len(words) - size + 1):
            for joint in (" ", "-"):
                spans.setdefault(_normalize_content(joint.join(words[start:start + size])),
                                 (start, size))
    if not spans:
        return [], False
    scope = f"AND m.namespace IN ({_marks(namespaces)})" if namespaces else ""
    owners = conn.execute(
        f"SELECT a.alias_norm, a.entity_id FROM entity_alias a "
        f"WHERE a.alias_norm IN ({_marks(spans)}) AND EXISTS (SELECT 1 FROM memory_entity me "
        f"JOIN memory m ON m.id = me.memory_id WHERE me.entity_id = a.entity_id "
        f"AND m.superseded_at IS NULL {scope})", [*spans, *(namespaces or [])]).fetchall()
    groups, used, seen, count, cut = [], set(), set(), 0, False
    for alias, entity in sorted(owners, key=lambda o: (-spans[o[0]][1], spans[o[0]][0], o[0])):
        start, size = spans[alias]
        place = set(range(start, start + size))
        if place & used or entity in seen:
            continue
        own = _whole(alias, loose=True)
        others = [other for (other,) in conn.execute(
            "SELECT alias_norm FROM entity_alias WHERE entity_id = ? ORDER BY alias_norm",
            (entity,)) if _eligible_name(other) and not own.fullmatch(other)
            and not _is_credential_shaped(other)]
        cut = cut or count + len(others) > MAX_REVIEWED_TERMS
        others = others[:MAX_REVIEWED_TERMS - count]
        if others:
            used |= place
            seen.add(entity)
            count += len(others)
            groups.append({"words": words[start:start + size],
                           "terms": {term: _whole(term, loose=True) for term in others}})
    return groups, cut


class _Query:
    """What the query asks for: reviewed phrases, and its other terms."""

    def __init__(self, conn, query, namespaces):
        from storelib import recall

        self.conn, self.recall = conn, recall
        words = [word for word in (raw.strip(recall._TERM_EDGE_PUNCT)
                                   for raw in query.split()[:64]) if word]
        self.groups, self.cut = _reviewed_groups(conn, words, namespaces)
        grouped = {word.casefold() for group in self.groups for word in group["words"]}
        self.units: list[tuple[str, str, dict]] = [
            (" ".join(group["words"]),
             " AND ".join(recall._fts_expression([word.casefold()]) for word in group["words"]),
             group["terms"]) for group in self.groups]
        spelled = {word.casefold(): word for word in words}
        self.units += [(spelled.get(term, term), recall._fts_expression([term]), {})
                       for term in recall._normalize_query_terms(query) if term not in grouped]
        # A row with the literal words of the query keeps its place.
        self.identifiers = [_whole(word) for word in words if _is_identifier(word)] + [
            _whole(" ".join(group["words"]), loose=True) for group in self.groups]
        self.anchors = [word for word in words
                        if _is_identifier(word) and word.casefold() not in grouped]

    def names_identifier(self, row: dict) -> bool:
        return any(found.search(_text(row)) for found in self.identifiers)

    def found(self, rows: list[dict]) -> dict[str, set[str]]:
        """Which units each row holds. An identifier must be there literally."""
        held: dict[str, set[str]] = {row["id"]: set() for row in rows}
        for unit, expression, terms in self.units:
            hits = {row["id"] for row in rows
                    if any(found.search(_text(row)) for found in terms.values())}
            hits |= {mid for (mid,) in self.conn.execute(
                "SELECT m.id FROM memory_fts f JOIN memory m ON m.rowid = f.rowid "
                f"WHERE memory_fts MATCH ? AND m.id IN ({_marks(held)})",
                [expression, *held])} if held else set()
            if not terms and _is_identifier(unit):
                literal = _whole(unit)
                hits = {row["id"] for row in rows
                        if row["id"] in hits and literal.search(_text(row))}
            for mid in hits:
                held[mid].add(unit)
        return held


def _usable_rows(query: _Query, ids, namespaces, *, floor, now_iso, refuse) -> list[dict]:
    """The live, valid and clean rows of ``ids`` as recall rows, in their order."""
    recall, conn = query.recall, query.conn
    rows = [dict(row) for row in recall._fetch_by_ids(
        conn, [mid for mid in ids if mid not in refuse], namespaces, floor)
        if not (row["valid_from"] and row["valid_from"] > now_iso)
        and not (row["valid_until"] and row["valid_until"] <= now_iso)
        and row["type"] != "entity_card" and row["taint"] != "untrusted_web"]
    recall._annotate_expiry(conn, rows)
    rows, _expired = recall._expiry_filter(rows, now_iso=now_iso)
    usable = []
    for row in rows:
        row.pop("inject_until", None)
        row["prompt_injection_risk"] = recall._classify_injection(row)
        if not row["prompt_injection_risk"] and not recall._classify_credential(row):
            usable.append(row)
    return usable


def _recover(query: _Query, results: list[dict], namespaces, window: int, report: dict,
             **eligible) -> list[dict]:
    """Put rows with a reviewed term before the rows that answer less.

    A row does not move down if it holds an identifier or a reviewed phrase of
    the query in its literal form, belongs to the time that the query names, or
    holds at least as many units of the query.
    """
    def quoted(terms):
        return "(" + " OR ".join('"' + term.replace('"', '""') + '"' for term in terms) + ")"

    expression = quoted([term for group in query.groups for term in group["terms"]])
    if query.anchors:
        expression += " AND " + quoted(query.anchors)
    scope = f"AND m.namespace IN ({_marks(namespaces)})" if namespaces else ""
    ids = [mid for (mid,) in query.conn.execute(
        "SELECT m.id FROM memory_fts f JOIN memory m ON m.rowid = f.rowid "
        "WHERE memory_fts MATCH ? AND m.superseded_at IS NULL AND m.type != 'entity_card' "
        f"AND m.confidence >= ? {scope} ORDER BY rank, m.id LIMIT ?",
        ["{content tags} : (" + expression + ")", eligible["floor"],
         *(namespaces or []), MAX_CANDIDATES])]
    anchors = [_whole(word) for word in query.anchors]
    candidates: dict[str, tuple[dict, str]] = {}
    used: set[str] = set()
    for row in _usable_rows(query, ids, namespaces, **eligible):
        terms = [term for group in query.groups for term, found in group["terms"].items()
                 if found.search(_text(row))]
        if terms and (not anchors or any(found.search(_text(row)) for found in anchors)):
            candidates[row["id"]] = (row, terms[0])
            used.update(terms)
    # Only a term that a row of this scope holds is named: an alias can come
    # from another project.
    report["terms"] = [
        {"query": " ".join(group["words"]),
         "reviewed": [term for term in group["terms"] if term in used]}
        for group in query.groups if used & set(group["terms"])]

    before = {row["id"]: row for row in results}
    ranks = {mid: rank for rank, mid in enumerate(before, 1)}
    shown = {row["id"]: row for row in results[:window]}
    held = query.found([*shown.values(), *(row for mid, (row, _term) in candidates.items()
                                           if mid not in shown)])
    for mid in sorted(candidates, key=lambda mid: -len(held[mid])):
        if len(report["recovered"]) == MAX_RECOVERED:
            break
        row, term = candidates[mid]
        others = [other for other in results[:window] if other["id"] != mid]
        now_at = next((i for i, other in enumerate(results) if other["id"] == mid), None)
        strong = {other["id"] for other in others
                  if query.names_identifier(other) or "occurred_start" in other
                  or len(held.get(other["id"], ())) >= len(held[mid])}
        if now_at is not None and now_at <= len(strong):
            continue
        if len(strong) >= window:
            report["not_shown"] += 1
            continue
        results = [*(other for other in others if other["id"] in strong), before.get(mid, row),
                   *(other for other in others if other["id"] not in strong),
                   *(other for other in results[window:] if other["id"] != mid)]
        report["recovered"].append({"id": mid, "reviewed": term})
    if report["recovered"]:
        report["original_ranks"] = {
            row["id"]: ranks.get(row["id"]) for row in results[:window]}
    return results[:max(len(before), window)]


def _bridge(query: _Query, results: list[dict], window: int, slots: int,
            deadline: float, **eligible) -> tuple[dict, dict | None]:
    """One linked memory that holds a unit which no row of the answer holds."""
    held = query.found(results[:window])
    present = set().union(*held.values())
    missing = [unit for unit, _expression, _terms in query.units if unit not in present]
    if not missing:
        return {"status": "not_needed"}, None

    def incomplete(reason):
        return {"status": "incomplete", "reason": reason, "missing_terms": missing}, None

    if slots < 1:
        return incomplete("row_budget")
    if time.monotonic() > deadline:
        return incomplete("deadline")
    homes = {row["id"]: row["namespace"] for row in results[:window] if held[row["id"]]}
    best: dict[str, tuple] = {}
    contested = set()
    for start in range(0, len(homes), 400):
        parents = list(homes)[start:start + 400]
        for src, dst, relation, score in query.conn.execute(
                "SELECT src_id, dst_id, relation, score FROM memory_link "
                f"WHERE src_id IN ({_marks(parents)}) OR dst_id IN ({_marks(parents)})",
                [*parents, *parents]):
            parent, other = (src, dst) if src in homes else (dst, src)
            if other in held or relation == "contradicts":
                continue
            edge = (-float(score), relation, parent, src, dst)
            best[other] = min(best.get(other, edge), edge)
    if best:
        ids = sorted(best, key=lambda mid: (best[mid], mid))[:400]
        for src, dst in query.conn.execute(
                "SELECT src_id, dst_id FROM memory_link WHERE relation = 'contradicts' "
                f"AND (src_id IN ({_marks(ids)}) OR dst_id IN ({_marks(ids)}))", [*ids, *ids]):
            contested |= {src, dst}
        eligible["refuse"] = eligible["refuse"] | contested
        rows = [row for row in _usable_rows(query, ids, None, **eligible)
                if row["namespace"] == homes[best[row["id"]][2]]]
        found = {mid: units & set(missing) for mid, units in query.found(rows).items()}
        rows = [row for row in rows if found[row["id"]]]
        if rows:
            row = min(rows, key=lambda r: (-len(found[r["id"]]), best[r["id"]], r["id"]))
            score, relation, parent, src, dst = best[row["id"]]
            row.update(link_relation=relation, link_of=parent, link_score=-score,
                       contested_link=False)
            return {"status": "added", "id": row["id"], "missing_terms": missing,
                    "found_terms": [unit for unit in missing if unit in found[row["id"]]],
                    "edge": {"src_id": src, "dst_id": dst, "relation": relation,
                             "score": -score}}, row
    return incomplete("no_eligible_bridge")


def settle(report: dict, rows: list[dict], *, window: int) -> dict:
    """The report about the rows that the caller really gets.

    Later stages and the page limits can still drop a row, so the claims are
    made last. With the same ``window`` and fewer rows, the result is not larger.
    """
    from storelib.inject import estimate_tokens

    shown = {row["id"]: row for row in rows}
    kept = [item for item in report["recovered"] if item["id"] in shown]
    settled = {**report, "recovered": kept,
               "not_shown": report["not_shown"] + len(report["recovered"]) - len(kept)}
    ranks = report.get("original_ranks")
    if ranks is not None:
        settled["original_ranks"] = ranks = {
            mid: rank for mid, rank in ranks.items() if mid in shown}
    bridge = report["bridge"]
    added = [item["id"] for item in kept
             if ranks[item["id"]] is None or ranks[item["id"]] > window]
    if bridge["status"] == "added":
        if bridge["id"] in shown:
            added.append(bridge["id"])
        else:
            settled["bridge"] = {"status": "incomplete", "reason": "not_in_response",
                                 "missing_terms": bridge["missing_terms"]}
    settled["added_tokens"] = sum(
        estimate_tokens(shown[mid].get("content") or "") for mid in added)
    return settled


def expand_results(conn: sqlite3.Connection, query_text: str, results: list[dict], *,
                   namespaces: list[str] | None, vocabulary: list[str] | None,
                   window: int, link_slots: int, min_confidence: float | None,
                   now_iso: str, refuse: set[str]) -> tuple[list[dict], dict | None, dict]:
    """Return the new rows, the bridge row and the report.

    ``window`` is the number of rows that the caller shows. ``link_slots`` is
    the number of linked rows that it allows; a bridge takes one of them.
    """
    deadline = time.monotonic() + TIME_LIMIT_S
    eligible = {"floor": CONFIDENCE_FLOOR if min_confidence is None else min_confidence,
                "now_iso": now_iso, "refuse": refuse}
    report: dict = {"terms": [], "recovered": [], "not_shown": 0}
    try:
        query = _Query(conn, query_text, vocabulary)
        if query.cut:
            report["terms_cut"] = True
        if query.groups and time.monotonic() > deadline:
            report["error"] = "deadline"
        elif query.groups:
            results = _recover(query, results, namespaces, window, report, **eligible)
        report["bridge"], bridge = _bridge(
            query, results, window, link_slots, deadline, **eligible)
    except sqlite3.Error:
        # The ordinary answer stands; the report says that the help failed.
        return results, None, {
            **report, "error": "search_failed",
            "bridge": {"status": "incomplete", "reason": "search_failed"}}
    if bridge is not None:
        results = [row for row in results if row["id"] != bridge["id"]]
    return results, bridge, report
