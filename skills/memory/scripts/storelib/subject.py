"""Task-subject identity compatibility for dedup admission (issue #376).

 PURE module: no database access, no storelib sibling imports, no I/O.
 The one compatibility predicate defined here is the single source of truth
 for whether two rows' explicitly identified task subjects make a
 similarity-based destructive merge (dedup fold / consolidation absorb /
 tag propagation) inadmissible.

 Identity convention (frozen acceptance contract,
 tests/test_subject_dedup_contract.py):
   * ``task:<key>`` tokens inside the tags string are the row's
     task-subject identities. Tokens are split on the store's canonical
     tag-token grammar (``[,;\\s]+`` — the same separators entity.py's
     tag splitter uses), the ``task:`` prefix is matched CASE-INSENSITIVELY,
     and the key is CASE-FOLDED: ``Task:Repo#1`` and ``task:repo#1`` are the
     same subject. Repository-qualified keys remain distinct
     (``owner/repo#1`` vs ``other/repo#1``).
   * Malformed tokens (empty key after the prefix) are IGNORED — the row has
     no identity from that token (backward-compatible unknown-subject law:
     absent identity on either side is always compatible).
   * The ``lesson`` carve-out is SYMMETRIC: two rows BOTH typed ``lesson``
     are always compatible (reusable lessons generalize across task
     origins). A single lesson row next to a fact row follows the ordinary
     identity rule — a writer cannot opt one row out of subject isolation by
     choosing its type (review finding MX-1/ST-3).
   * Everything else (different sessions, source refs, arbitrary tags,
     shared entities, mentioned files) is NOT a subject conflict.

 Parse cost is LINEAR in the tags length (``re.split`` + one pass; no
 backtracking), and the remote ingest path caps ``tags`` length
 (sync._validate_sync_row) — a hostile tags value cannot amplify CPU
 (review findings ST-1/MX-3/F-06).
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

# Stable, machine-readable veto code. Emitted on subject-veto paths; the
# explanation names ONLY this code, the existing row id and the similarity —
# never content, tags, or source_ref of either row (privacy-safe).
SUBJECT_VETO_CODE = "subject_veto"

# Canonical tag-token separators: the store's tags grammar treats commas,
# semicolons and whitespace as token boundaries (mirrors entity.py's
# TAG_TOKEN_SPLIT_RE). Splitting is linear; there is no backtracking.
_TAG_TOKEN_SPLIT_RE = re.compile(r"[,;\s]+")

_TASK_PREFIX = "task:"
# Reserved metadata used only by capture inference.  Unlike a task: tag, it
# cannot be mistaken for an operator-owned subject identity on a later update.
_CAPTURE_TAG_PREFIX = "zmem:captured:"
# One whole masked capture token with the semicolons and spaces after it.
_MASKED_CAPTURE_TAG_RE = re.compile(
    r"(?<![^,;\s])" + re.escape(_CAPTURE_TAG_PREFIX)
    + r"[^,;\s]*\[REDACTED_[^,;\s]*[;\s]*",
    re.IGNORECASE,
)

# Capture surfaces frequently receive a fact without the task tag a caller
# should have supplied. We infer an identity only from an explicit labelled
# identifier. Bare numbers and prose nouns are intentionally excluded because
# they are too ambiguous to change destructive deduplication semantics.
_CAPTURE_SUBJECT_RE = re.compile(
    r"\b(?P<label>station|device|host|agent|worker|ticket|issue|"
    r"pr|pull[ _-]?request|pullrequest|task|job|repository|repo|"
    r"customer|account|user|project|machine|node|shard|dataset|file)\b"
    r"(?:[ \t]{1,16}(?:number|no\.?|id|name)(?=[ \t#:]))?"
    r"(?:[ \t]{0,16}[#:][ \t]{0,16}|[ \t]{1,16})"
    r"(?P<value>(?:\d[A-Za-z0-9_.-]{0,63}|"
    r"[A-Za-z](?=[A-Za-z0-9_.-]{0,62}\d)[A-Za-z0-9_.-]{1,63}))"
    r"(?!(?:[A-Za-z0-9_.-]))",
    re.IGNORECASE,
)

_CAPTURE_LABEL_ALIASES = {
    "pull-request": "pr",
    "pull_request": "pr",
    "pull request": "pr",
    "pullrequest": "pr",
    "repository": "repo",
    "machine": "host",
    "worker": "agent",
}
_DERIVED_CAPTURE_PREFIX = "captured-"

# A deliberately small, high-confidence unit vocabulary.  The admission gate
# below protects destructive semantic folds, so an unknown or ambiguous unit
# must result in no decision rather than a guessed contradiction.  Decimal
# preserves exact SI-prefix normalization (8.341 V == 8341 mV).
_MEASUREMENT_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    r"(?P<value>[+-]?(?:\d+(?:\.\d+)?|\.\d+))"
    r"\s*(?P<unit>millivolts?|mv|volts?|v|"
    r"milliamperes?|ma|amperes?|a)\b",
    re.IGNORECASE,
)
_MEASUREMENT_UNITS: dict[str, tuple[str, Decimal]] = {
    "millivolt": ("voltage", Decimal("0.001")),
    "millivolts": ("voltage", Decimal("0.001")),
    "mv": ("voltage", Decimal("0.001")),
    "volt": ("voltage", Decimal("1")),
    "volts": ("voltage", Decimal("1")),
    "v": ("voltage", Decimal("1")),
    "milliampere": ("current", Decimal("0.001")),
    "milliamperes": ("current", Decimal("0.001")),
    "ma": ("current", Decimal("0.001")),
    "ampere": ("current", Decimal("1")),
    "amperes": ("current", Decimal("1")),
    "a": ("current", Decimal("1")),
}


def identities(tags: str | None) -> frozenset[str]:
    """Return the set of task-subject identities carried by a tags string."""
    if not tags:
        return frozenset()
    out: set[str] = set()
    for token in _TAG_TOKEN_SPLIT_RE.split(tags):
        folded = token.casefold()
        if folded.startswith(_TASK_PREFIX):
            key = token[len(_TASK_PREFIX):].strip().casefold()
        elif folded.startswith(_CAPTURE_TAG_PREFIX):
            key = token[len(_CAPTURE_TAG_PREFIX):].strip().casefold()
        else:
            continue
        if key:
            out.add(key)
    return frozenset(out)


def without_derived_capture_tags(tags: str) -> str:
    """Drop only prior automatic identities while preserving caller tags."""
    if _CAPTURE_TAG_PREFIX not in tags.casefold():
        # Do not normalize separator bytes in a caller-owned tag string just
        # because capture inference inspected it.
        return tags
    tokens = _TAG_TOKEN_SPLIT_RE.split(tags)
    retained = [token for token in tokens if token and not token.casefold().startswith(
        _CAPTURE_TAG_PREFIX
    )]
    return ",".join(retained)


def without_masked_capture_tags(tags: str) -> str:
    """Drop capture identities that hold a redaction placeholder.

    The placeholder is the same text for each secret, so two rows about
    different subjects would look like one (issue #766). All other tokens stay.
    A comma between two of them stays too, because the readers of the safety
    markers split at commas only.
    """
    kept, dropped = _MASKED_CAPTURE_TAG_RE.subn("", tags)
    if not dropped:
        return tags
    parts = (part.strip("; \t\r\n") for part in kept.split(","))
    return ",".join(part for part in parts if part)


def derive_capture_identity(tags: str | None, content: str) -> str:
    """Return tags with one safe inferred task identity when possible.

    Explicit task tags remain authoritative. Automatic tags from an earlier
    update are replaced rather than retained. Otherwise a capture gains a tag
    only when its content contains exactly one labelled identifier such as
    station 1101 or PR #544. The identifier must contain a digit. The bounded
    grammar is deliberately narrower than general entity extraction, so a
    value, date, or ordinary phrase cannot silently turn into a deduplication
    boundary.
    """
    # An update may retain an old automatic token in its tags while replacing
    # its content.  Strip such tokens before testing for caller authority, so
    # derived state can never become indistinguishable from an explicit tag.
    current = without_derived_capture_tags(tags or "")
    current_identities = identities(current)
    if current_identities:
        return current
    matches = set()
    for match in _CAPTURE_SUBJECT_RE.finditer(content):
        label = match.group("label").casefold().replace("_", "-").replace(" ", "-")
        matches.add((_CAPTURE_LABEL_ALIASES.get(label, label),
                     match.group("value").casefold().rstrip(".")))
        if len(matches) > 1:
            return current
    if len(matches) != 1:
        return current
    label, value = next(iter(matches))
    inferred = f"{_CAPTURE_TAG_PREFIX}{_DERIVED_CAPTURE_PREFIX}{label}-{value}"
    return f"{current},{inferred}" if current else inferred


def capture_identities(tags: str | None) -> frozenset[str]:
    """Return only system-generated capture identities in ``tags``.

    A user can legitimately choose a ``task:captured-*`` key, so it is never
    treated as automatic state. The dedicated ``zmem:captured:`` metadata
    prefix is the ownership boundary.
    """
    if not tags:
        return frozenset()
    return frozenset(
        token[len(_CAPTURE_TAG_PREFIX):].strip().casefold()
        for token in _TAG_TOKEN_SPLIT_RE.split(tags)
        if token.casefold().startswith(_CAPTURE_TAG_PREFIX)
        and token[len(_CAPTURE_TAG_PREFIX):].strip()
    )


def _single_measurement(content: str) -> tuple[str, Decimal] | None:
    """Return one normalized measurement, or ``None`` when not decisive."""
    found: tuple[str, Decimal] | None = None
    for match in _MEASUREMENT_RE.finditer(content):
        try:
            value = Decimal(match.group("value"))
        except InvalidOperation:
            return None
        unit = _MEASUREMENT_UNITS[match.group("unit").casefold()]
        normalized = (unit[0], value * unit[1])
        if found is None:
            found = normalized
        elif found != normalized:
            return None
    return found


def _capture_identities_for_merge(tags: str | None, content: str | None) -> frozenset[str]:
    """Return stored and transient capture identities for a merge decision.

    ``derive_capture_identity`` intentionally replaces reserved metadata on
    updates. A destructive decision over an already stored row must retain its
    carried metadata as evidence, including after consolidation appended a
    neighbor's tags to otherwise generic keeper content.
    """
    derived = derive_capture_identity(tags, content or "")
    return capture_identities(tags) | capture_identities(derived)


def _identities_for_merge(tags: str | None, content: str | None) -> frozenset[str]:
    derived = derive_capture_identity(tags, content or "")
    return identities(derived) | capture_identities(tags)


def conflicting_measurements(left: str, right: str) -> bool:
    """Whether two texts make a narrow, unambiguous numeric contradiction.

    Mixed, multiple, and unknown quantities intentionally produce no veto. It
    is safe only as an extra admission guard for destructive semantic folds.
    """
    a = _single_measurement(left)
    b = _single_measurement(right)
    return bool(a and b and a[0] == b[0] and a[1] != b[1])


def automatic_measurement_conflict(
    left_tags: str | None,
    left_type: str | None,
    left_content: str | None,
    right_tags: str | None,
    right_type: str | None,
    right_content: str | None,
) -> bool:
    """Return whether automatic captures state a decisive conflicting value.

    Existing rows predating automatic capture tags are enriched transiently
    from their content. The helper does not write inferred metadata.
    """
    automatic_overlap = (
        _capture_identities_for_merge(left_tags, left_content)
        & _capture_identities_for_merge(right_tags, right_content)
    )
    return bool(
        automatic_overlap
        and left_type != "lesson"
        and right_type != "lesson"
        and left_content is not None
        and right_content is not None
        and conflicting_measurements(left_content, right_content)
    )


def automatic_capture_conflict(
    left_tags: str | None,
    left_type: str | None,
    left_content: str | None,
    right_tags: str | None,
    right_type: str | None,
    right_content: str | None,
) -> bool:
    """Return whether two inferred automatic captures cannot share a fold.

    This intentionally applies only where both rows carry an automatic capture
    identity. It keeps an unlabelled bridge row from joining two distinct
    captured subjects during consolidation without extending task-identity
    rules to the established explicit-tag growth simulation.
    """
    if ((left_type or "") == "lesson" and (right_type or "") == "lesson"):
        return False
    left_ids = _capture_identities_for_merge(left_tags, left_content)
    right_ids = _capture_identities_for_merge(right_tags, right_content)
    if not left_ids or not right_ids:
        return False
    return bool(
        left_ids.isdisjoint(right_ids)
        or automatic_measurement_conflict(
            left_tags, left_type, left_content,
            right_tags, right_type, right_content,
        )
    )


def maintenance_capture_conflict(
    left_tags: str | None,
    left_type: str | None,
    left_content: str | None,
    right_tags: str | None,
    right_type: str | None,
    right_content: str | None,
) -> bool:
    """Keep a generic consolidation keeper from erasing capture evidence."""
    if ((left_type or "") == "lesson" and (right_type or "") == "lesson"):
        return False
    left_ids = _capture_identities_for_merge(left_tags, left_content)
    right_ids = _capture_identities_for_merge(right_tags, right_content)
    if bool(left_ids) != bool(right_ids):
        return True
    return automatic_capture_conflict(
        left_tags, left_type, left_content,
        right_tags, right_type, right_content,
    )


def merge_inadmissible(
    left_tags: str | None,
    left_type: str | None,
    left_content: str | None,
    right_tags: str | None,
    right_type: str | None,
    right_content: str | None,
) -> bool:
    """Return whether two rows must remain separate during a destructive fold."""
    left_ids = _identities_for_merge(left_tags, left_content)
    right_ids = _identities_for_merge(right_tags, right_content)
    subject_conflict = bool(
        not ((left_type or "") == "lesson" and (right_type or "") == "lesson")
        and left_ids
        and right_ids
        and left_ids.isdisjoint(right_ids)
    )
    return bool(
        subject_conflict
        or automatic_capture_conflict(
            left_tags, left_type, left_content,
            right_tags, right_type, right_content,
        )
    )


def incompatible(a_tags: str | None, a_type: str | None,
                 b_tags: str | None, b_type: str | None) -> bool:
    """True iff the two rows' explicit task subjects make a merge
    inadmissible.

    Compatible (returns False) when: BOTH rows are typed ``lesson`` (the
    symmetric reusable-lesson carve-out); either row carries NO identity
    (unknown subject stays backward compatible); or the identity sets
    intersect. Incompatible only when the carve-out does not apply and both
    sides carry disjoint identities.
    """
    if ((a_type or "") == "lesson" and (b_type or "") == "lesson"):
        return False
    a_ids = identities(a_tags)
    if not a_ids:
        return False
    b_ids = identities(b_tags)
    if not b_ids:
        return False
    return a_ids.isdisjoint(b_ids)


def veto_line(existing_id: str, similarity: float) -> str:
    """Stable, privacy-safe subject-veto explanation line."""
    return (
        f"[zmem] dedup skipped: subject conflict with {existing_id} "
        f"(similarity={similarity:.3f}); rows stay separate "
        f"({SUBJECT_VETO_CODE})"
    )
