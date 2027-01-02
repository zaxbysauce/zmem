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
# No caller deadline reaches store.py, so the extra work has its own limit. It is
# checked before the search for reviewed terms and before the search for a
# bridge; a search that runs is not stopped.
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


def _holds(term: str, word: str) -> bool:
    """``word`` is a part of ``term``, as RFC-418 is of rfc-418-landing-train."""
    inner, outer = (re.split(r"[\s-]+", text.casefold()) for text in (word, term))
    return any(outer[at:at + len(inner)] == inner for at in range(len(outer)))


def _text(row: dict) -> str:
    return f"{row.get('content') or ''}\n{row.get('tags') or ''}"


def _marks(values) -> str:
    return ",".join("?" * len(values))


def _reviewed_groups(conn: sqlite3.Connection, words: list[str],
                     namespaces: list[str] | None) -> tuple[list[dict], bool]:
    """The phrases of the query that name an entity with more than one alias.

    The entity must belong to a live memory of ``namespaces``, and such a memory
    must hold the other name, so the vocabulary of one project neither acts nor
    takes room in another one. None means all namespaces.
    """
    spans: dict[str, tuple[int, int]] = {}
    for size in range(MAX_PHRASE_WORDS, 0, -1):
        for start in range(len(words) - size + 1):
            for joint in (" ", "-"):
                spans.setdefault(_normalize_content(joint.join(words[start:start + size])),
                                 (start, size))
    if not spans:
        return [], False
    scope = "" if namespaces is None else f"AND m.namespace IN ({_marks(namespaces)})"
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
            "SELECT a.alias_norm FROM entity_alias a WHERE a.entity_id = ? AND EXISTS ("
            "SELECT 1 FROM memory_fts f CROSS JOIN memory m ON m.rowid = f.rowid "
            "WHERE memory_fts MATCH "
            "'{content tags} : \"' || replace(a.alias_norm, '\"', '\"\"') || '\"' "
            f"AND m.superseded_at IS NULL AND m.type != 'entity_card' {scope}) "
            "ORDER BY a.alias_norm", (entity, *(namespaces or [])))
            if _eligible_name(other) and not own.fullmatch(other)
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
        spelled = {word.casefold(): word for word in words}
        # A usable row holds every identifier of the query. A reviewed name
        # stands for an identifier only if it renames exactly that identifier,
        # or if the name itself holds it.
        self.anchors = {key: (_whole(key), {
            term: found for group in self.groups for term, found in group["terms"].items()
            if " ".join(group["words"]).casefold() == key or _holds(term, key)})
            for key in spelled if _is_identifier(spelled[key])}
        # An identifier inside a longer phrase stays a unit of its own.
        grouped = {word.casefold() for group in self.groups for word in group["words"]
                   if len(group["words"]) == 1 or word.casefold() not in self.anchors}
        self.units: list[tuple[str, str, dict]] = [
            (" ".join(group["words"]),
             " AND ".join(recall._fts_expression([word.casefold()]) for word in group["words"]),
             group["terms"]) for group in self.groups]
        self.units += [(spelled.get(term, term), recall._fts_expression([term]),
                        self.anchors.get(term, (None, {}))[1])
                       for term in recall._normalize_query_terms(query) if term not in grouped]
        self.unit_names = [unit for unit, _expression, _terms in self.units]
        # A row with the literal words of the query keeps its place.
        self.identifiers = [_whole(word) for word in words if _is_identifier(word)] + [
            _whole(" ".join(group["words"]), loose=True) for group in self.groups]

    def names_identifier(self, row: dict) -> bool:
        return any(found.search(_text(row)) for found in self.identifiers)

    def holds_anchors(self, row: dict) -> bool:
        return all(any(found.search(_text(row)) for found in (whole, *names.values()))
                   for whole, names in self.anchors.values())

    def found(self, rows: list[dict]) -> dict[str, set[str]]:
        """Which units each row holds. An identifier must be there literally."""
        held: dict[str, set[str]] = {row["id"]: set() for row in rows}
        for unit, expression, terms in self.units:
            phrase = " " in unit
            names = (_whole(unit, loose=phrase), *terms.values())
            hits = {row["id"] for row in rows
                    if any(found.search(_text(row)) for found in names)}
            if held and (phrase or not _is_identifier(unit)):
                hits |= {mid for (mid,) in self.conn.execute(
                    "SELECT m.id FROM memory_fts f JOIN memory m ON m.rowid = f.rowid "
                    f"WHERE memory_fts MATCH ? AND m.id IN ({_marks(held)})",
                    [expression, *held])}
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

    ``results`` are the rows of ``namespaces``, and ``window`` is their limit.
    A row does not move down if it holds an identifier or a reviewed phrase of
    the query in its literal form, belongs to the time that the query names, or
    holds at least as many units of the query.
    """
    def quoted(terms):
        return "(" + " OR ".join('"' + term.replace('"', '""') + '"' for term in terms) + ")"

    expression = quoted([term for group in query.groups for term in group["terms"]])
    for identifier, (_whole_word, names) in query.anchors.items():
        expression += " AND " + quoted([identifier, *names])
    scope = "" if namespaces is None else f"AND m.namespace IN ({_marks(namespaces)})"
    ids = [mid for (mid,) in query.conn.execute(
        "SELECT m.id FROM memory_fts f JOIN memory m ON m.rowid = f.rowid "
        "WHERE memory_fts MATCH ? AND m.superseded_at IS NULL AND m.type != 'entity_card' "
        f"AND m.confidence >= ? {scope} ORDER BY rank, m.id LIMIT ?",
        ["{content tags} : (" + expression + ")", eligible["floor"],
         *(namespaces or []), MAX_CANDIDATES])]
    candidates: dict[str, tuple[dict, str]] = {}
    used: set[str] = set()
    for row in _usable_rows(query, ids, namespaces, **eligible):
        terms = [term for group in query.groups for term, found in group["terms"].items()
                 if found.search(_text(row))]
        if terms and query.holds_anchors(row):
            candidates[row["id"]] = (row, terms[0])
            used.update(terms)
    # Only a term that a row of this scope holds is named: an alias can come
    # from another project.
    report["terms"] = [
        {"query": " ".join(group["words"]),
         "reviewed": [term for term in group["terms"] if term in used]}
        for group in query.groups if used & set(group["terms"])]

    before = {row["id"]: row for row in results}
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
    return results[:max(len(before), window)]


def _bridge(query: _Query, results: list[dict], window: int | None, slots: int,
            deadline: float, **eligible) -> tuple[dict, dict | None]:
    """One linked memory that holds a unit which no row of the answer holds."""
    # The caller gets only a stub of a row with a credential.
    held = query.found([row for row in results[:window]
                        if not query.recall._classify_credential(row)])
    present = set().union(*held.values())
    missing = [unit for unit in query.unit_names if unit not in present]
    if not missing:
        return {"status": "not_needed"}, None

    def incomplete(reason):
        return {"status": "incomplete", "reason": reason, "missing_terms": missing}, None

    if slots < 1:
        return incomplete("row_budget")
    if time.monotonic() > deadline:
        return incomplete("deadline")
    homes = [mid for mid, units in held.items() if units]
    best: dict[str, tuple] = {}
    contested = set()
    for start in range(0, len(homes), 400):
        parents = homes[start:start + 400]
        # An edge between two namespaces does not count, however strong it is.
        for src, dst, relation, score in query.conn.execute(
                "SELECT src_id, dst_id, relation, score FROM memory_link "
                "JOIN memory s ON s.id = src_id JOIN memory d ON d.id = dst_id "
                "WHERE s.namespace = d.namespace "
                f"AND (src_id IN ({_marks(parents)}) OR dst_id IN ({_marks(parents)}))",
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
        rows = _usable_rows(query, ids, None, **eligible)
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


def _outcome(report: dict, seen: list[dict]) -> dict:
    """The bridge report about the rows that the caller has got so far."""
    bridge, query = report["bridge"], report.get("query")
    if query is None:
        return bridge
    try:
        held = query.found([row for row in seen if not row.get("withheld_for_secret")])
    except sqlite3.Error:
        return {"status": "incomplete", "reason": "search_failed"}
    answer = set().union(*(units for mid, units in held.items() if mid in report["answer"]))
    missing = [unit for unit in query.unit_names if unit not in answer]
    if not missing:
        return {"status": "not_needed"}
    found = [unit for unit in missing if unit in held.get(bridge.get("id"), ())]
    if bridge.get("id") in held:
        outcome = {**bridge, "missing_terms": missing, "found_terms": found}
    else:
        known = "reason" in bridge and set(missing) <= set(bridge["missing_terms"])
        outcome = {"status": "incomplete", "missing_terms": missing,
                   "reason": bridge["reason"] if known else "not_in_response"}
    # Ordinary linked rows do not pass the checks of a bridge, so a word that
    # only such a row holds stays missing and is named.
    others = [unit for unit in missing
              if unit not in found and any(unit in units for units in held.values())]
    return {**outcome, "only_in_other_rows": others} if others else outcome


def settle(report: dict, rows: list[dict], seen: list[dict] | None = None) -> dict:
    """The report about ``rows``, the rows that the caller really gets.

    Later stages and the page limits can still drop a row, so the claims are
    made last. ``seen`` also has the rows of the earlier pages, which are not
    lost.
    """
    from storelib.inject import estimate_tokens

    seen = rows if seen is None else seen
    shown, reached = {row["id"]: row for row in rows}, {row["id"] for row in seen}
    settled = {key: value for key, value in report.items() if key not in ("query", "answer")}
    settled["recovered"] = [item for item in report["recovered"] if item["id"] in shown]
    settled["not_shown"] += sum(item["id"] not in reached for item in report["recovered"])
    settled["bridge"] = bridge = _outcome(report, seen)
    added = [bridge["id"]] if bridge.get("id") in shown else []
    if "original_ranks" in report:
        settled["original_ranks"] = ranks = {
            mid: rank for mid, rank in report["original_ranks"].items() if mid in shown}
        added += [item["id"] for item in settled["recovered"]
                  if ranks[item["id"]] is None
                  or ranks[item["id"]] > report.get("page_rows", ranks[item["id"]])]
    settled["added_tokens"] = sum(
        estimate_tokens(shown[mid].get("content") or "") for mid in added)
    return settled


def largest(report: dict, rows: list[dict]) -> dict:
    """A report that is not smaller than the one of any page, to measure a page."""
    settled = settle(report, rows)
    if "query" in report:
        units = report["query"].unit_names
        settled.update(not_shown=MAX_CANDIDATES, bridge={
            **report["bridge"], "status": "incomplete", "reason": "no_eligible_bridge",
            "missing_terms": units, "found_terms": [], "only_in_other_rows": units})
    return settled


def expand_results(conn: sqlite3.Connection, query_text: str, results: list[dict], *,
                   namespaces: list[str] | None, slots: int, page: int | None,
                   link_slots: int, min_confidence: float | None,
                   now_iso: str, refuse: set[str]) -> tuple[list[dict], dict | None, dict]:
    """Return the new rows, the bridge row and the report.

    Recovered rows and reviewed terms come from ``namespaces`` (None: all), and
    ``slots`` is the row limit there. Rows of other namespaces keep their
    places. ``page`` is the number of rows that the caller shows (None: all).
    ``link_slots`` is the number of linked rows that it allows; a bridge takes
    one of them. ``settle`` makes the final report.
    """
    deadline = time.monotonic() + TIME_LIMIT_S
    eligible = {"floor": CONFIDENCE_FLOOR if min_confidence is None else min_confidence,
                "now_iso": now_iso, "refuse": refuse}
    report: dict = {"terms": [], "recovered": [], "not_shown": 0}
    if page is not None:
        report["page_rows"] = page
    try:
        query = _Query(conn, query_text, namespaces)
        if query.cut:
            report["terms_cut"] = True
        if query.groups and time.monotonic() > deadline:
            report["error"] = "deadline"
        elif query.groups:
            places = [place for place, row in enumerate(results)
                      if namespaces is None or row["namespace"] in namespaces]
            own = _recover(query, [results[place] for place in places], namespaces,
                           min(slots, page or slots), report, **eligible)
            if report["recovered"]:
                ranks = {row["id"]: rank for rank, row in enumerate(results, 1)}
                results = list(results)
                for place in places:
                    results[place] = own.pop(0)
                end = places[-1] + 1 if places else 0
                results[end:end] = own
                report["original_ranks"] = {
                    row["id"]: ranks.get(row["id"]) for row in results[:page]}
        report["bridge"], bridge = _bridge(
            query, results, page, link_slots, deadline, **eligible)
    except sqlite3.Error:
        # The ordinary answer stands; the report says that the help failed.
        return results, None, {
            **report, "error": "search_failed",
            "bridge": {"status": "incomplete", "reason": "search_failed"}}
    if bridge is not None:
        results = [row for row in results if row["id"] != bridge["id"]]
    report.update(query=query, answer={row["id"] for row in results})
    return results, bridge, report
