"""Entity identity for the memory store (issue #60, schema v10).

Three tables own the data:

    entity(id, kind, canonical_name, created_at, updated_at)
    entity_alias(entity_id, alias_norm)         -- UNIQUE(alias_norm), global
    memory_entity(memory_id, entity_id, role)   -- UNIQUE(memory_id, entity_id)

``memory_entity`` rows are DERIVED data keyed on the memory's
(content, tags, namespace) — the same class of store-local derived state as
``content_norm`` and embeddings. The rule every write surface follows:

    every site that inserts a memory row, or changes its content/tags/
    namespace, re-derives its entity links in the same transaction.

The extractor is DETERMINISTIC (regex + token rules, no LLM, no network, no
model download). There is deliberately no LLM path and no ``ZMEM_ENTITY_LLM``
knob in this PR: the issue prefers no LLM path at all, and an env var that
parses but does nothing would violate the repo's no-unwired-code release rule.

Extraction sources → kinds (deterministic mapping, first-seen kind wins):

A source carrying an explicit kind is AUTHORITATIVE and is never
re-classified. A source carrying NO explicit kind is resolved by the
deterministic ``classify_entity_kind`` (host/service/model/repo/file/
command/error_class/other, in that precedence).

    source                                   kind
    ---------------------------------------------------------------
    ``entity:<kind>:Name`` (typed)           the named kind
    ``entity:Name`` (untyped)                classify_entity_kind(Name)
    ``project:<suffix>`` namespace            project
    ``--tags`` token ``<kind>:<Name>``        the named kind
    ``--tags`` plain token                    classify_entity_kind(token)
    backtick-quoted span in content           tool
    CamelCase identifier (2+ humps) in content classify_entity_kind(name)

``person`` entities are NEVER auto-DETECTED: they can only be created via an
explicit ``entity:person:Name`` tag, and no
code path auto-merges entities as a side effect of writing (review
PRR-014, PR #454: the EXPLICIT merge surfaces are ``entity-merge`` — manual,
``--confirm``-gated, kind-mismatch-refusing — and ``reconcile-entity-aliases
--apply``, an operator command whose dry-run previews every merge; note a
legacy ``other:person:Name`` row produced by a pre-v16 tag CAN merge into a
``person`` entity through that explicit reconcile).

Alias normalization reuses ``storelib.schema._normalize_content`` — the SAME
function that produces ``content_norm``, as the issue mandates. (Python 3's
``str.lower()`` is locale-independent Unicode folding, so aliases fold
identically on every host.)
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import math
import os
import re
import sqlite3
import sys
import unicodedata
import uuid

from schema_meta import (
    CARD_MIN_MENTIONS_DEFAULT,
    CARD_MIN_MENTIONS_ENV,
    CARD_TOP_N_DEFAULT,
    CARD_TOP_N_ENV,
    ENTITY_CARD_WATERMARK_PREFIX,
    ENTITY_KINDS,
    worse_taint,
)
from storelib.ops_tokens import RUNNER_HEADS
from storelib.prepared_embedding import (
    StalePreparedEmbedding,
    VectorPreparationUnavailable,
)
from storelib.schema import (
    GLOBAL_NAMESPACE,
    _as_of_temporal_predicate,
    _commit,
    _normalize_content,
    now_iso,
)
from storelib import generation as _store_generation
from storelib import response_budget

# The single link role shipped in v10. The column exists so phase 6 (links)
# can enrich relationships without another migration; every v10 link row
# carries 'mentions' today and entity-list/get render it verbatim.
ENTITY_ROLE_DEFAULT = "mentions"

# Stopwords never become entities, from any source (issue #60, 5.2 negative
# case names `the`, `and`, `use`). Kept to English function words that carry
# no identity; compared against the NORMALIZED alias so case/whitespace
# variants are covered.
ENTITY_STOPWORDS = frozenset({
    "the", "and", "or", "a", "an", "of", "in", "on", "for", "to", "with",
    "is", "are", "was", "were", "be", "been", "not", "no", "nor", "but",
    "use", "uses", "using", "used", "this", "that", "these", "those", "it",
    "its", "as", "by", "at", "from", "if", "then", "than", "so", "do",
    "does", "did", "done", "yes", "we", "you", "they", "he", "she", "i",
    "into", "over", "under", "out", "up", "down", "when", "what", "which",
    "who", "how", "why", "all", "any", "some", "more", "most", "other",
    "new", "old", "own", "same", "very", "just", "also", "can", "will",
    "should", "would", "must", "may", "might", "shall", "has", "have", "had",
    # The extractor's own keyword: a bare `entity` tag token (no :Name) is
    # syntax, not an identity.
    "entity",
})

# CamelCase identifier: a capital-led run of humps, each hump being one
# uppercase letter followed by lowercase letters/digits, with TWO OR MORE
# humps. Single-hump words (`Python`) and acronym runs without lowercase
# (`FTS5`, `OpenAI`) deliberately do NOT match — they are ordinary prose.
_CAMELCASE_RE = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b")

# Backtick-quoted span: the issue's identifier quoting convention
# (``use `ripgrep` not grep`` → tool entity `ripgrep`).
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")

# Explicit tag, in content OR tags: `entity:Name` or `entity:<kind>:Name`.
# The lookbehind rejects suffixed identifiers (`myentity:x`) and URLs.
#
# The kind alternation is DERIVED from schema_meta.ENTITY_KINDS rather than
# written out (issue #175 feedback PRR-002/SPEC-4). Hardcoding the vocabulary
# here made this regex drift from the shared tuple the moment the v2 kinds
# shipped: `entity:host:web01` then failed to match the optional kind group, so
# the NAME group consumed the kind word and the match collapsed to
# ('other', 'host') — and because entity_alias.alias_norm is globally UNIQUE,
# every `entity:host:*` tag in the store folded into ONE wrong-kind singleton
# with the real names discarded. One source, one regex.
_ENTITY_TAG_RE = re.compile(
    r"(?<![A-Za-z0-9_:])entity:(?:(" + "|".join(ENTITY_KINDS) + r"):)?"
    r"([A-Za-z0-9_][A-Za-z0-9_.\-]*)",
    re.IGNORECASE,
)

# Path/URL shapes are never entities (issue #60, 5.2 negative: Windows paths
# are not person entities — and not tool/other entities either). A token with
# a separator or a drive prefix is a location, not an identity.
_PATHISH_RE = re.compile(r"[\\/]|^[A-Za-z]:|://|^www\.")

# The tag-string tokenizer, exported for every consumer that must agree on
# what a "tag token" is (issue #381): the peer attribution strip in
# storelib.sync decides tokenhood under THIS grammar — comma, semicolon and
# whitespace separators — because it is the grammar this module's consumers
# use to read the stored tags back. A private second tokenizer there drifted
# (comma-only, case-sensitive) and let `Host:evil` / `x;host:evil` survive
# the strip and mint host entities here. One grammar, every consumer.
TAG_TOKEN_SPLIT_RE = re.compile(r"[,;\s]+")


def split_tag_tokens(tags: str) -> list[str]:
    """Split a tag string into its tokens under the extractor's grammar.

    Empty segments (consecutive separators, leading/trailing separators)
    yield no tokens. Pure helper: no normalization, no filtering — callers
    decide what the tokens mean.
    """
    return [t for t in TAG_TOKEN_SPLIT_RE.split(tags or "") if t]


def _eligible_name(name: str) -> bool:
    """Can `name` (raw, un-normalized) become an entity/alias at all?

    Path-shaped tokens, URLs, stopwords, and too-short/purely-numeric runs
    are refused from EVERY source. Path-shape takes precedence over the
    backtick rule: a backtick-quoted absolute path is a quoted PATH, not a
    tool.
    """
    name = (name or "").strip()
    if not name or _PATHISH_RE.search(name):
        return False
    norm = _normalize_content(name)
    if len(norm) < 2 or norm in ENTITY_STOPWORDS:
        return False
    # Reject runs that normalize to nothing identity-like (digits/punct only).
    return any(c.isalnum() for c in norm)


def extract_entities(
    content: str, tags: str = "", namespace: str = ""
) -> list[tuple[str, str]]:
    """Deterministically extract (kind, name) pairs from a memory's fields.

    Extraction order fixes which kind wins when two sources produce the same
    alias_norm (first-seen kind is kept on upsert): explicit ``entity:`` tags
    (most deliberate) → namespace suffix → remaining tags → backtick spans →
    CamelCase identifiers. Output is deduped by alias_norm in first-seen
    order, so the same call always returns the same list.
    """
    found: list[tuple[str, str]] = []

    def _offer(kind: str, name: str) -> None:
        if kind not in ENTITY_KINDS or not _eligible_name(name):
            return
        found.append((kind, name.strip()))

    blob = f"{tags or ''}\n{content or ''}"

    # 1) Explicit entity: tags (tags field first, then content) — the only
    #    source that can mint a `person` or `preference` entity. Issue #176:
    #    a TYPED tag is authoritative and is never re-classified; an untyped
    #    `entity:Name` carries no kind, so the value is classified.
    for m in _ENTITY_TAG_RE.finditer(blob):
        typed = (m.group(1) or "").lower()
        kind = typed if typed else classify_entity_kind(m.group(2))
        _offer(kind, m.group(2))

    # 2) project:<suffix> namespace.
    ns = namespace or ""
    if ns.lower().startswith("project:"):
        _offer("project", ns.split(":", 1)[1])

    # 3) Remaining tag tokens: `kind:Name` maps to that kind; a plain token
    #    is classified (issue #176 — previously always `other`; an explicit
    #    typed prefix here stays authoritative). (The explicit entity: form
    #    was consumed above.)
    for tok in split_tag_tokens(tags):
        if not tok or tok.lower().startswith("entity:"):
            continue
        if ":" in tok:
            prefix, _, rest = tok.partition(":")
            if prefix.lower() in ENTITY_KINDS and rest:
                _offer(prefix.lower(), rest)
                continue
        _offer(classify_entity_kind(tok), tok)

    # 4) Backtick-quoted spans in content → tool entities.
    for m in _BACKTICK_RE.finditer(content or ""):
        _offer("tool", m.group(1))

    # 5) CamelCase identifiers (2+ humps) in content → classified (issue
    #    #176 — previously always `other`; CamelCase error names such as
    #    ValueError now kind correctly).
    for m in _CAMELCASE_RE.finditer(content or ""):
        _offer(classify_entity_kind(m.group(0)), m.group(0))

    # Dedup by alias_norm, first-seen order (also makes the kind-conflict
    # policy concrete: the first source in the order above wins).
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for kind, name in found:
        a = _normalize_content(name)
        if a in seen:
            continue
        seen.add(a)
        out.append((kind, name))
    return out


# --- Issue #176: deterministic entity-kind classification -------------------
#
# The classifier is a PURE function of the name string: no LLM, no shell, no
# network, no DNS, no filesystem — the same input always yields the same
# member of ENTITY_KINDS. Rules are applied to the STRIPPED, CASEFOLDED value
# in the issue's fixed precedence (host -> service -> model -> repo -> file
# -> command -> error_class -> other); every pattern below is written against
# the folded string.

_CLASSIFIER_MODEL_PREFIXES = (
    "gpt-", "claude-", "llama-", "mistral-", "gemma-", "text-embedding-",
    "embedding-",
)
_CLASSIFIER_SOURCE_SUFFIXES = (
    ".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".rs", ".go",
    ".java", ".rb", ".sh", ".bash", ".ps1", ".sql", ".c", ".h", ".cpp",
    ".hpp", ".cs", ".swift", ".kt", ".php", ".pl", ".lua", ".toml",
    ".yaml", ".yml", ".json", ".xml", ".html", ".css",
)
_CLASSIFIER_DOC_SUFFIXES = (
    ".md", ".txt", ".rst", ".markdown", ".json", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".log", ".csv",
)
_CLASSIFIER_BASENAMES = frozenset({
    "readme", "makefile", "license", "changelog", "contributing", "notice",
    "authors",
})

# host: strict IPv4 (four dotted octets, each 0-255), 3+-label DNS names, or
# the one-dot "hyphen in first label + alphabetic final label" shape. The
# digit-leading-final-label rejection reroutes model-shaped names (gpt-5.3,
# claude-3.5sonnet) away from host so the model prefix rule can take them.
_CLASSIFIER_IPV4_RE = re.compile(r"^(?:[0-9]{1,3}\.){3}[0-9]{1,3}$")
_CLASSIFIER_HOST_MULTI_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+){2,}$")
# The one-label form is written as `alnum* (- alnum*)+` so each repetition
# MUST begin with a literal hyphen: the split point is therefore unambiguous
# and the engine backtracks linearly. The previous `[a-z0-9-]*-[a-z0-9-]*`
# form had two overlapping classes with the hyphen in an optional position,
# which made a hyphen-dense NON-MATCHING input (e.g. a long `a-a-a-` token
# arriving through the sync/ingest `tags` field, which is NOT length-capped)
# quadratic: measured 7.6 s at 64 KB, extrapolating to minutes at the 1 MiB
# ingest line cap. The rewrite accepts exactly the same language (pinned by
# ReDosRegressionTest.test_rewrite_is_semantically_identical_on_edge_cases)
# and is ~800x faster on that shape.
_CLASSIFIER_HOST_ONEDOT_RE = re.compile(
    r"^[a-z0-9]*(?:-[a-z0-9]*)+\.[a-z][a-z0-9-]*$"
)
# service: a host-ish label with a 1-5 digit port, or a WHOLE-WORD service
# noun (word-bounded: "databaseexception" must fall through to error_class,
# while the hyphen in "the-database" is a boundary).
_CLASSIFIER_SERVICE_PORT_RE = re.compile(r"^[a-z0-9_.-]+:[0-9]{1,5}$")
_CLASSIFIER_SERVICE_WORD_RE = re.compile(
    r"\b(?:service|server|daemon|database)\b"
)
# repo: the two github.com URL forms plus the generic owner/repo shape.
# Generic labels are DOT-FREE so "src/main.py" cannot match repo (it is a
# file) and "gitlab.com/org/repo" matches none of the three forms.
_CLASSIFIER_REPO_GH_RE = re.compile(r"^github\.com/[a-z0-9_.-]+/[a-z0-9_.-]+$")
_CLASSIFIER_REPO_URL_RE = re.compile(
    r"^https?://github\.com/[a-z0-9_.-]+/[a-z0-9_.-]+/?$"
)
_CLASSIFIER_REPO_OWNER_RE = re.compile(r"^[a-z0-9_-]+/[a-z0-9_-]+$")
# file: a drive prefix (Windows) — a PREFIX match, not fullmatch — or a
# slash-rooted POSIX path.
_CLASSIFIER_FILE_WIN_RE = re.compile(r"^[a-z]:[\\/]")
# error_class: suffix rule on the folded value (case-insensitive by
# construction); "Errors" fails the end anchor and stays other.
_CLASSIFIER_ERROR_RE = re.compile(r"^[a-z_][a-z0-9_]*(?:error|exception)$")


def _classify_ipv4(v: str) -> bool:
    if not _CLASSIFIER_IPV4_RE.fullmatch(v):
        return False
    return all(0 <= int(o) <= 255 for o in v.split("."))


def classify_entity_kind(name: str) -> str:
    """Deterministically classify one entity NAME into an ENTITY_KINDS member.

    Pure string function (regex + membership only — no LLM, shell, network,
    DNS, or filesystem access). The issue #176 precedence, applied to the
    stripped casefolded value:

    1. host — localhost, strict IPv4, 3+-label DNS names (final label not
       digit-leading, no edge-hyphen labels), or one-dot names whose first
       label contains a hyphen and whose final label starts alphabetic.
    2. service — ``label:port`` (1-5 digits) or a whole-word
       service/server/daemon/database noun.
    3. model — literal prefix gpt-/claude-/llama-/mistral-/gemma-/
       text-embedding-/embedding- (the issue's verbatim "beginning with").
    4. repo — github.com/org/repo, its https form, or dot-free owner/repo.
    5. file — drive-rooted Windows path, slash-rooted POSIX path, a string
       containing ``/`` with a recognized source suffix, or a README-like
       doc/data basename.
    6. command — first whitespace token is an ``ops_tokens.RUNNER_HEADS``
       runner verb.
    7. error_class — ``[A-Za-z_][A-Za-z0-9_]*(Error|Exception)``,
       case-insensitively.
    8. otherwise other.
    """
    v = (name or "").strip().casefold()
    if not v:
        return "other"
    # 1) host
    if v == "localhost" or _classify_ipv4(v):
        return "host"
    if _CLASSIFIER_HOST_MULTI_RE.fullmatch(v):
        labels = v.split(".")
        if (all(labels) and not labels[-1][:1].isdigit()
                and not any(l.startswith("-") or l.endswith("-")
                            for l in labels)):
            return "host"
    if _CLASSIFIER_HOST_ONEDOT_RE.fullmatch(v):
        return "host"
    # 2) service
    if _CLASSIFIER_SERVICE_PORT_RE.fullmatch(v) or _CLASSIFIER_SERVICE_WORD_RE.search(v):
        return "service"
    # 3) model
    if v.startswith(_CLASSIFIER_MODEL_PREFIXES):
        return "model"
    # 4) repo
    if (_CLASSIFIER_REPO_GH_RE.fullmatch(v)
            or _CLASSIFIER_REPO_URL_RE.fullmatch(v)
            or _CLASSIFIER_REPO_OWNER_RE.fullmatch(v)):
        return "repo"
    # 5) file
    if _CLASSIFIER_FILE_WIN_RE.match(v) or v.startswith("/"):
        return "file"
    if "/" in v and v.endswith(_CLASSIFIER_SOURCE_SUFFIXES):
        return "file"
    if "/" not in v and (v.endswith(_CLASSIFIER_DOC_SUFFIXES)
                         or v in _CLASSIFIER_BASENAMES):
        return "file"
    # 6) command
    head = v.split()[0] if v.split() else ""
    if head in RUNNER_HEADS:
        return "command"
    # 7) error_class
    if _CLASSIFIER_ERROR_RE.fullmatch(v):
        return "error_class"
    return "other"


# --- Issue #455: display-side masking of credential-shaped entity names ------
#
# The four entity REPORT surfaces (entity-list, entity-merge dry-run,
# reclassify-entities, reconcile-entity-aliases) render stored identity
# values — entity.canonical_name, entity_alias.alias_norm, and the reconcile
# suffix — verbatim. A legacy pre-v16 store keeps credential-shaped rows
# (issue #358's `<word>:<digits>` class) that predate write-time capture
# redaction, so the DISPLAY path masks them itself. Stored rows, the
# classifier, resolve/write paths, and entity-card construction are never
# touched: masking is a rendering concern only, and this helper deliberately
# does NOT live in redaction.py (the shared pattern registry's families are
# global — widening them for bare `word:digits` names would false-positive
# legal `label:port` entity names on every redaction consumer).

_DISPLAY_MASK = "[REDACTED_SECRET]"
# Exact-match head tokens (NFKC-folded). Registry parity (cubic P1 +
# review PRR-004/PRR-014): every key-head family of redaction.py's
# credential pattern (api[_-]?key, secret, token, password, passwd, pwd,
# private[_-]?key) carries its local spellings here, so a SHORT value
# below the shared registry's 8-character floor still masks — the local
# rule and the registry now agree on WHICH names are credential-shaped.
# The boundary is exact-token equality, not prefix/suffix containment:
# `tokenized`/`authentication`/`author`/`secretariat`/`pgpassword` never
# equal a head, and the glued non-registry spellings (`secretkey`,
# `tokenkey`, `credentialkey`, `passphrase`) stay unmasked — pinned as
# unmasked controls in tests/test_entity_display_redaction_hardening.py.
_DISPLAY_SECRET_HEADS = frozenset({
    "password", "passwd", "pwd", "secret", "token",
    "api-key", "api_key", "apikey",
    "private-key", "private_key",
    "credential", "auth",
})
# Quotes join ':'/'='/'-/'_'/'=' as segment separators (feedback cubic
# batch-1 P2 / review PRR-005): the write path mints JSON-shaped
# attribute names (`{"password": "value"}` — executed extractor probe),
# and the quote chars otherwise glue onto the head and defeat exact-token
# equality.
_DISPLAY_SPLIT_RE = re.compile(r"[ \t]*[:_=\"'-]+[ \t]*")
# Assignment separator for the dot-key rule (round 3): a dot-joined
# assignment KEY (`db.password=12345`, `spring.datasource.password:5432`) is
# credential-shaped when any DOT-segment of the key equals a head. The dot
# split runs ONLY on the key side of an assignment separator — a bare dotted
# value without one is a hostname (`api.example.com`, `auth.example.com`,
# `acme.corp:8080`'s key `acme.corp`) and never hits this rule.
_DISPLAY_ASSIGN_SEP_RE = re.compile(r"[ \t]*[:=][ \t]*")
# Zero-width / format characters (Unicode category Cf: ZWSP/ZWNJ/ZWJ,
# soft hyphen, LRM/RLM, word joiner, BOM …) glue onto a head and defeat
# exact-token equality (`pass\u200dword:12345`, `pass\u00adword:12345` —
# review PRR-003 + delta-review round 2, executed probes); NFKC
# normalization maps fullwidth separators (`password：12345`,
# `password＝12345` — same probe) onto their ASCII forms before the
# separator classes see them. The fold strips the WHOLE Cf category —
# a four-code-point whitelist left the rest of the family bypassable
# (delta-review round 2). The fold asks for the category of each character;
# a table of the category cost every store.py start a scan of all code
# points (issue #623).


def _display_fold(value: str) -> str:
    """The masking predicate's input normalization: NFKC, trim, casefold,
    format-character (Cf) strip, and whitespace-RUN collapse to one space.

    The collapse is load-bearing for complexity (review PRR-006, executed
    probe): a long interior whitespace run otherwise forces O(n^2)
    backtracking out of the leading ``[ \\t]*`` of every separator
    pattern. After the collapse each separator class matches at most one
    space, so every split below is linear. Bare whitespace alone is still
    NOT a separator (`password 12345` stays unmasked) — the collapse
    preserves that because a lone space never satisfies
    ``[:_="'-]+``."""
    v = unicodedata.normalize("NFKC", value or "").strip().casefold()
    if v.isascii():
        return re.sub(r"\s+", " ", v)
    v = "".join(ch for ch in v if unicodedata.category(ch) != "Cf")
    return re.sub(r"\s+", " ", v)


class _DisplayRedactionUnavailable(RuntimeError):
    """The shared redaction registry could not be imported for display
    masking (issue #455). Rendering refuses rather than echoing raw values:
    the report renderers catch this BEFORE any stdout write (dry-run legs
    exit 2 with empty stdout; apply legs flow into the existing
    _guard_committed_rendering boundary). A failed shared import must never
    fall back to raw output."""


def _display_tokens(value: str) -> set[str]:
    """The folded ``[:_="'-]``-delimited segments of the value PLUS each
    adjacent segment pair in both hyphen/underscore joins (so
    `api-key:prod` yields the pair token `api-key`, and `api_key:x` yields
    `api_key`). ``=`` is a segment separator for the same reason ``:`` is:
    the write path mints attribute-assignment tags (`DB_PASSWORD=12345`
    — implementation review round 1, executed probe), and whitespace is
    absorbed AROUND an existing separator (`DB_PASSWORD = 12345` —
    implementation review round 2; bare whitespace alone is NOT a
    separator, so `password 12345` without punctuation stays unmasked).
    The shared registry only catches values of 8+ chars, so short
    `=`-shaped values need the local head rule. Boundary-safe (plan-critic
    r2 + implementation reviews): dotted hosts stay one segment;
    `tokenized`/`authentication`/`author`/`secretariat` never equal a head
    token. Callers pass an ALREADY-FOLDED value (_display_fold)."""
    parts = [s for s in _DISPLAY_SPLIT_RE.split(value) if s]
    tokens = set(parts)
    for a, b in zip(parts, parts[1:]):
        tokens.add(a + "-" + b)
        tokens.add(a + "_" + b)
    return tokens


def _shared_registry_masks(value: str) -> bool:
    """True when the shared redaction registry would rewrite the value.

    Lazy import per the storelib.write bootstrap precedent (write.py:293-309)
    — the display path keeps the import lazy so a broken registry fails
    at the masking seam (raising, fail-closed) rather than at an unrelated
    module-load site (write.py imports it at module load by design and the
    CLI fails at import there — implementation-review round 1 probe). On
    import failure — OR a redactor RUNTIME failure (feedback cubic
    batch-1 P2 / review PRR-007: only the import was wrapped, so a
    raising redactor escaped the renderers' refusal handlers as a bare
    traceback) — this RAISES _DisplayRedactionUnavailable (fail closed):
    the head-rule shapes still mask, but a shared-registry-only secret
    must never echo raw because the registry broke."""
    try:
        from redaction import redact_secret_like_text
    except Exception as exc:  # noqa: BLE001 - any import failure fails closed
        raise _DisplayRedactionUnavailable(
            "display masking could not import the shared redaction "
            f"registry ({type(exc).__name__})") from exc
    try:
        redacted, count = redact_secret_like_text(value)
    except Exception as exc:  # noqa: BLE001 - runtime failure fails closed too
        raise _DisplayRedactionUnavailable(
            "display masking shared registry call failed "
            f"({type(exc).__name__})") from exc
    return count > 0 or redacted != value


def _is_credential_shaped(value: str) -> bool:
    v = _display_fold(value)
    if _display_tokens(v) & _DISPLAY_SECRET_HEADS:
        return True
    # Dot-joined assignment keys (implementation review round 3, executed
    # probe: `db.password=12345` minted raw by the write path; round 4: an
    # EARLIER separator must not hide the key — `redis:db.password=12345`,
    # `--config=db.password=12345`): decompose the KEY material on dots.
    # Never a global dot split — `api.example.com` has no assignment
    # separator, and a dotted key without a secret dot-segment
    # (`acme.corp:8080`) stays unmasked. A dotted key that DOES contain a
    # head (`password.corp:8080`) masks — conservative by design, same
    # posture as `auth-service`. Exact-token equality still governs:
    # `db.password-prod=1` (segment `password-prod`) stays unmasked, like
    # `tokenized-service`.
    #
    # LINEAR single pass (review PRR-001 / cubic batch-1, executed probe:
    # the previous form re-split the whole PREFIX once per assignment
    # separator — quadratic in the separator count; a 16K-separator name
    # cost ~46s per mask call and one stored entity stalled `entity-list`
    # for 42s end-to-end vs 0.87s at base). Semantics (delta-review round
    # 2 corrected): with NO assignment separator the key rule never fires
    # ('password 12345' stays unmasked — bare whitespace is not a
    # key/value boundary). WITH one or more ':='/'=' separators, the key
    # material is every assignment-separated segment BEFORE the last (the
    # final segment is the value — kept even when empty, so a trailing
    # separator's key still counts: `db.password=` masks), and each key
    # segment is then soft-split on whitespace/':'/'=' (spaces INSIDE key
    # material are soft separators: `db password=12345` and
    # `--config password=12345` mask — the original round-3 rule; the
    # round-2 linearization wrongly dropped this and leaked 839 corpus
    # shapes). Each soft piece is stripped of leading/trailing '-_'
    # (flag prefixes `--api.key`) and dot-split with per-dot-segment
    # space strip (`db. password` yields `password`) plus adjacent-pair
    # joins in both hyphen/underscore forms (`api.key` yields `api-key`);
    # '-' and '_' stay HARD joins inside a segment (`db.password-prod`
    # never yields a bare `password`).
    pieces = _DISPLAY_ASSIGN_SEP_RE.split(v)
    if len(pieces) < 2:
        return _shared_registry_masks(value)
    for piece in pieces[:-1]:
        for soft in re.split(r"[\s:=]+", piece):
            if not soft:
                continue
            parts = [s.strip(" ") for s in soft.strip("-_").split(".")]
            parts = [s for s in parts if s]
            segs: set[str] = set(parts)
            for a, b in zip(parts, parts[1:]):
                segs.add(a + "-" + b)
                segs.add(a + "_" + b)
            if segs & _DISPLAY_SECRET_HEADS:
                return True
    return _shared_registry_masks(value)


def _mask_entity_display(value):
    """Mask one entity display value (canonical name, alias, suffix, or
    owner_name). Returns _DISPLAY_MASK for credential-shaped values, the
    value unchanged otherwise; None passes through (owner_name nulls).
    Raises _DisplayRedactionUnavailable when the shared registry cannot be
    imported — callers must catch it before any stdout write."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    if _is_credential_shaped(value):
        return _DISPLAY_MASK
    return value


def _masked_display_rows(rows, *name_keys):
    """Mask the given display keys across a list of report payload rows.

    Raises _DisplayRedactionUnavailable out (fail closed) BEFORE any caller
    writes a byte to stdout — construct all masked values first."""
    out = []
    for row in rows:
        new = dict(row)
        for key in name_keys:
            if key in new:
                new[key] = _mask_entity_display(new[key])
        out.append(new)
    return out


# --- Issue #459: entity-card identity masking --------------------------------
#
# A credential-shaped canonical name or alias renders VERBATIM into the
# entity card's structural header (``Entity:``/``Aliases:``), its mention
# text= lines, and its source_ref= line — the card row is STORED content, so
# the #457 display mask (a rendering concern) never sees it. The two-layer
# pass below runs at card COMPOSITION (build_entity_card_text, before the
# bytes reach add_memory) and again at every read render exit for
# pre-existing raw cards (recall.py's _mask_legacy_card_row guard).

# The identity-substring fold map's whitespace handling (plan-critic rounds
# 6+7): unlike _display_fold, this map NEVER strips or deletes a whitespace
# CHARACTER — each original whitespace char survives as a boundary in the
# mapped form, so token boundaries cannot be manufactured away
# (``pass word:12345`` never matches identity ``password:12345``). Only
# whitespace RUNS collapse (to single spaces, like every fold here), so
# ``(password  db=12345)`` folds onto the whitespace-containing identity
# ``password db=12345`` as a whole.


def _fold_map(text: str) -> tuple[str, list[int]]:
    """Map text onto its fold-equivalent form, keeping origin indices.

    Per character: NFKC + casefold, with Unicode-Cf characters removed —
    the same vocabulary as _display_fold but WITHOUT its ``.strip()`` and
    without deleting interior whitespace. Whitespace runs then collapse to
    single spaces. Returns ``(mapped, origins)`` where ``origins[k]`` is
    the index in the ORIGINAL text of the character that produced mapped
    character ``k`` (an NFKC expansion shares one origin; a collapsed
    whitespace run's space carries the run's FIRST character index), so a
    mapped match [i, j) maps back to the original span
    ``[origins[i], origins[j-1] + 1)``. ``origins`` is non-decreasing."""
    mapped: list[str] = []
    origins: list[int] = []
    for idx, ch in enumerate(text or ""):
        if unicodedata.category(ch) == "Cf":
            continue
        for fch in unicodedata.normalize("NFKC", ch).casefold():
            mapped.append(fch)
            origins.append(idx)
    out_chars: list[str] = []
    out_origins: list[int] = []
    i = 0
    n = len(mapped)
    while i < n:
        ch = mapped[i]
        if ch.isspace():
            out_chars.append(" ")
            out_origins.append(origins[i])
            i += 1
            while i < n and mapped[i].isspace():
                i += 1
        else:
            out_chars.append(ch)
            out_origins.append(origins[i])
            i += 1
    return "".join(out_chars), out_origins


_CARD_TOKEN_SPLIT_RE = re.compile(r"(\s+)")


def _mask_card_identity_text(text: str, identity_values) -> str:
    """Two-layer identity/token mask over entity-card text (issue #459).

    Layer 1 (identity substrings): every occurrence of a
    credential-shaped identity value V (canonical name or alias — callers
    judge the values with the unchanged #457 predicate BEFORE passing
    them) is removed in FOLD-EQUIVALENT form: the text is mapped through
    _fold_map, every _display_fold(V) occurrence is located in the mapped
    form, and each match maps back to its ORIGINAL span, which is replaced
    with _DISPLAY_MASK (unrelated surrounding text preserved). This
    catches ``(V)``, ``[V]``, ``/V``, ``x=V``, every ASCII casing, every
    fullwidth/Cf variant in EITHER direction, and whitespace-containing
    identities folded as a whole — while a lone boundary space never
    manufactures a match (``pass word:12345`` stays verbatim). A mapped
    match whose original span re-folds differently (pathological NFKC
    divergence) resolves toward REPLACING — fail toward masking, never
    toward leaking. Non-overlapping matches are collected left-to-right
    from one fold-map snapshot and applied from the right end so earlier
    spans' original indices stay valid (the snapshot means inserted marker
    text is never rescanned).

    Layer 2 (token pass, defense in depth): the remaining text is split
    on whitespace runs (separators preserved) and each non-space part
    passes through _mask_entity_display — standalone credential shapes in
    mention content/source_refs (``DB_PASSWORD=x``, a bare head token)
    that are not identity occurrences still mask.

    Raises _DisplayRedactionUnavailable out (fail closed) — callers
    composing or rendering cards must refuse rather than store or emit
    raw identity bytes."""
    if not text:
        return text
    out = text
    for value in identity_values or ():
        if not value:
            continue
        needle = _display_fold(value)
        if not needle:
            continue
        mapped, origins = _fold_map(out)
        pos = 0
        spans: list[tuple[int, int]] = []
        while True:
            start = mapped.find(needle, pos)
            if start < 0:
                break
            end = start + len(needle)
            spans.append((origins[start], origins[end - 1] + 1))
            pos = end
        for orig_start, orig_end in reversed(spans):
            out = out[:orig_start] + _DISPLAY_MASK + out[orig_end:]
    rebuilt: list[str] = []
    for part in _CARD_TOKEN_SPLIT_RE.split(out):
        if part and not part.isspace():
            part = _mask_entity_display(part)
        rebuilt.append(part)
    return "".join(rebuilt)


def _card_header_identities(content: str) -> list[str]:
    """The card's OWN structural header identity candidates (issue #459).

    Parses the ``Entity: <name>`` line (rest of line) and the
    ``Aliases: <a>, <b>`` line (comma-separated, each stripped) out of a
    card's content, returning the raw candidate values (empty entries
    dropped). Callers judge each value with the unchanged #457 predicate
    before it becomes a layer-1 replacement target. Header recovery lets
    the read-time guard mask cards whose source entity was deleted,
    renamed, or lost aliases since composition; already-masked headers
    carry ``[REDACTED_SECRET]`` (not credential-shaped) and no-op."""
    values: list[str] = []
    for line in (content or "").splitlines():
        if line.startswith("Entity: "):
            values.append(line[len("Entity: "):].strip())
        elif line.startswith("Aliases: "):
            values.extend(
                piece.strip()
                for piece in line[len("Aliases: "):].split(","))
    return [v for v in values if v]


def _default_entity_kind_weights() -> dict[str, float]:
    weights = {k: 1.0 for k in ENTITY_KINDS}
    weights["other"] = 0.6
    return weights


# Values of ZMEM_ENTITY_KIND_WEIGHTS already warned about in THIS process, so
# one bad knob produces one stderr line per command instead of one per recall
# tier (recall parses the knob once per tier plus once for --explain).
_WEIGHTS_WARNED: set[str] = set()


def _echo_key(value: str, cap: int = 60) -> str:
    """Render one raw env key for a diagnostic line, length-capped (issue #367:
    the raw value is operator-supplied and unbounded — a 5,000-char key must
    never become a 5,000-char stderr line)."""
    text = str(value)
    if len(text) <= cap:
        return repr(text)
    return repr(text[:cap]) + f"...({len(text)} chars)"


def parse_entity_kind_weights() -> dict[str, float]:
    """Parse ZMEM_ENTITY_KIND_WEIGHTS into a per-kind weight map.

    Defaults: 1.0 for every ENTITY_KINDS member except ``other`` = 0.6. A
    missing variable returns the defaults SILENTLY. Any invalid
    configuration — non-JSON, non-object, unknown key, nonnumeric value,
    NaN/infinity, zero, or negative — logs EXACTLY ONE warning line to
    stderr PER PROCESS PER DISTINCT BAD VALUE (recall parses once per tier
    plus once more for --explain, so an unguarded print repeated the
    identical line 2-3 times per command), and returns the COMPLETE
    defaults (no partial overrides).

    This parser NEVER raises: recall reads it on every tier of every
    invocation and malformed operator configuration must degrade, not
    crash. Two escape classes the naive `except ValueError` missed are
    handled explicitly - ``RecursionError`` from ``json.loads`` on deeply
    nested JSON, and ``OverflowError`` from ``float()`` on an integer
    literal too large for a C double - and the whole body is wrapped so no
    future edit can reintroduce an escape into recall.
    """
    raw = os.environ.get("ZMEM_ENTITY_KIND_WEIGHTS")
    if raw is None:
        return _default_entity_kind_weights()

    def _fallback(reason: str) -> dict[str, float]:
        # One warning line per (process, raw value), then complete defaults.
        global _WEIGHTS_WARNED
        if raw not in _WEIGHTS_WARNED:
            _WEIGHTS_WARNED.add(raw)
            print(f"[zmem] entity-kind weights: {reason}; using defaults",
                  file=sys.stderr)
        return _default_entity_kind_weights()

    try:
        try:
            obj = json.loads(raw)
        except RecursionError:
            return _fallback("ZMEM_ENTITY_KIND_WEIGHTS is nested too deeply")
        except ValueError:
            return _fallback("ZMEM_ENTITY_KIND_WEIGHTS is not valid JSON")
        if not isinstance(obj, dict):
            return _fallback("ZMEM_ENTITY_KIND_WEIGHTS is not a JSON object")
        for key, value in obj.items():
            if key not in ENTITY_KINDS:
                return _fallback(f"unknown entity kind {_echo_key(key)}")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return _fallback(f"weight for {_echo_key(key)} is not a number")
            number = float(value)  # OverflowError on a huge int literal
            if not math.isfinite(number):
                return _fallback(f"weight for {_echo_key(key)} is not finite")
            if number <= 0:
                return _fallback(f"weight for {_echo_key(key)} must be positive")
        weights = _default_entity_kind_weights()
        for key, value in obj.items():
            weights[key] = float(value)
        return weights
    except Exception as exc:  # noqa: BLE001 - the never-raise contract
        return _fallback(f"ZMEM_ENTITY_KIND_WEIGHTS could not be read "
                         f"({type(exc).__name__})")


def _other_link_share(conn: sqlite3.Connection,
                      kind_by_id: dict[str, str]) -> float:
    """Share of memory_entity rows linked to an `other` entity (0.0 when
    the table is empty — an empty denominator is no evidence of anything)."""
    rows = conn.execute(
        "SELECT me.entity_id FROM memory_entity me "
        "JOIN entity e ON e.id = me.entity_id"
    ).fetchall()
    if not rows:
        return 0.0
    other = sum(1 for r in rows if kind_by_id.get(r[0]) == "other")
    return other / len(rows)


def reclassify_entities(
    conn: sqlite3.Connection, *, dry_run: bool = True,
) -> dict:
    """Propose (dry_run=True) or apply (dry_run=False) kind classification
    for every entity row currently kinded `other` (issue #176).

    Non-`other` rows are NEVER considered or modified — an entity's kind is
    authoritative once it is not `other` (the same first-seen-kind-wins
    policy as `_upsert_entity`; manual reconciliation stays `entity-merge`).
    Proposals come from `classify_entity_kind` only, and every changed kind
    is validated against ENTITY_KINDS before any write.

    Returns ``{"dry_run": bool, "scanned": N, "changed": N, "changes":
    [{"id","name","old_kind","new_kind"}...] ordered by entity id,
    "before_other_link_share": float, "after_other_link_share": float}``
    where the shares are computed over ALL memory_entity rows (before: the
    current kinds; after: the kinds projected through the proposal — for
    apply, the post-UPDATE kinds).

    dry_run=True performs NO UPDATE and NEVER commits (read-only). apply
    updates only the changed rows' ``entity.kind`` in ONE transaction and
    commits once; any invalid proposal or SQL error rolls the whole apply
    back. Entity ids, entity_alias rows, and memory_entity rows are never
    touched.
    """
    if dry_run:
        # Read-only: a deferred transaction we always roll back. Nothing
        # writes, so this is belt-and-braces isolation for the caller.
        started = not conn.in_transaction
        if started:
            conn.execute("BEGIN")
        try:
            return _reclassify_scan(conn, apply_changes=False)
        finally:
            if started and conn.in_transaction:
                conn.rollback()
    # apply path: one write transaction, committed once, rolled back whole.
    # Caller-owned transaction guard: `started = not conn.in_transaction` —
    # when the caller already holds a transaction we join it and never commit
    # or roll back on its behalf (the house pattern; #367 docstring note).
    proposal = _reclassify_scan(conn, apply_changes=False)
    changes = proposal["changes"]
    started = not conn.in_transaction
    try:
        if started:
            conn.execute("BEGIN IMMEDIATE")
        # Re-verify every target is still `other` under the write lock —
        # a concurrent writer between scan and apply must fail closed, not
        # silently re-kind a row someone else already kinded.
        for c in changes:
            row = conn.execute(
                "SELECT kind FROM entity WHERE id=?", (c["id"],)
            ).fetchone()
            if row is None or row[0] != "other":
                raise ValueError(
                    f"reclassify-entities: entity {c['id']} is no longer "
                    "kind 'other' (changed since the proposal)"
                )
        # One locked snapshot (issue #367 apply-path A): scanned and the
        # before-share are measured UNDER the write lock pre-UPDATE, so the
        # envelope describes the transaction's own world rather than replaying
        # the pre-lock proposal (a foreign write between scan and BEGIN made
        # the replayed numbers stale).
        locked_scanned = conn.execute(
            "SELECT COUNT(*) FROM entity WHERE kind='other'"
        ).fetchone()[0]
        locked_kinds = dict(
            conn.execute("SELECT id, kind FROM entity").fetchall())
        locked_before = _other_link_share(conn, locked_kinds)
        conn.executemany(
            "UPDATE entity SET kind=? WHERE id=?",
            [(c["new_kind"], c["id"]) for c in changes],
        )
        result = _reclassify_scan(conn, apply_changes=True,
                                  proposed=proposal)
        result["scanned"] = locked_scanned
        result["before_other_link_share"] = locked_before
        if started:
            conn.commit()
        return result
    except Exception:
        if started and conn.in_transaction:
            conn.rollback()
        raise


def _reclassify_scan(conn: sqlite3.Connection, *, apply_changes: bool,
                     proposed: dict | None = None) -> dict:
    """Shared scan for both reclassify modes (runs inside the caller's
    transaction). With ``proposed`` (the apply path's pre-UPDATE proposal)
    the after-share reflects the proposal, matching what dry-run reported."""
    if apply_changes and proposed is not None:
        # The UPDATE already ran; rebuild the envelope from the proposal so
        # apply reports exactly what dry-run proposed. The before-share is
        # the current post-UPDATE view folded BACKWARDS through the
        # proposal; the after-share is the current view itself.
        changes = proposed["changes"]
        scanned = proposed["scanned"]
        kind_by_id = dict(conn.execute("SELECT id, kind FROM entity").fetchall())
        after = _other_link_share(conn, kind_by_id)
        for c in changes:
            kind_by_id[c["id"]] = "other"
        before = _other_link_share(conn, kind_by_id)
        return {
            "dry_run": False, "scanned": scanned, "changed": len(changes),
            "changes": changes,
            "before_other_link_share": before,
            "after_other_link_share": after,
        }
    rows = conn.execute(
        "SELECT id, canonical_name FROM entity WHERE kind='other' ORDER BY id"
    ).fetchall()
    changes = []
    for r in rows:
        new_kind = classify_entity_kind(r["canonical_name"])
        if new_kind != "other" and new_kind in ENTITY_KINDS:
            changes.append({
                "id": r["id"], "name": r["canonical_name"],
                "old_kind": "other", "new_kind": new_kind,
            })
    kind_by_id = dict(conn.execute("SELECT id, kind FROM entity").fetchall())
    before = _other_link_share(conn, kind_by_id)
    for c in changes:
        kind_by_id[c["id"]] = c["new_kind"]
    after = _other_link_share(conn, kind_by_id)
    return {
        "dry_run": True, "scanned": len(rows), "changed": len(changes),
        "changes": changes,
        "before_other_link_share": before,
        "after_other_link_share": after,
    }


def _upsert_entity(conn: sqlite3.Connection, kind: str, name: str) -> str | None:
    """Return the entity id for `name`, creating entity + primary alias if new.

    Alias-first upsert: an existing alias_norm adopts its entity regardless of
    the incoming kind (FIRST-SEEN KIND WINS — never re-kinded silently; the
    manual reconciliation tool is `entity-merge`). Returns None only for an
    unusable name (callers pre-filter, so in practice never).
    """
    alias = _normalize_content(name)
    if not alias:
        return None
    row = conn.execute(
        "SELECT entity_id FROM entity_alias WHERE alias_norm=?", (alias,)
    ).fetchone()
    if row:
        return row[0]
    eid = str(uuid.uuid4())
    ts = now_iso()
    conn.execute(
        "INSERT INTO entity(id, kind, canonical_name, created_at, updated_at) "
        "VALUES (?,?,?,?,?)",
        (eid, kind, name, ts, ts),
    )
    try:
        conn.execute(
            "INSERT INTO entity_alias(entity_id, alias_norm) VALUES (?,?)",
            (eid, alias),
        )
    except sqlite3.IntegrityError:
        # Concurrent writer minted the alias first: adopt its entity, drop
        # the shell row we just created (fail-closed to the shared identity).
        conn.execute("DELETE FROM entity WHERE id=?", (eid,))
        _store_generation.bump_mutation_generation(conn)  # issue #474 census
        row = conn.execute(
            "SELECT entity_id FROM entity_alias WHERE alias_norm=?", (alias,)
        ).fetchone()
        return row[0] if row else None
    return eid


def link_memory_entities(
    conn: sqlite3.Connection,
    memory_id: str,
    *,
    content: str,
    tags: str,
    namespace: str,
) -> int:
    """Extract + upsert entities for one memory and link them (idempotent).

    Runs INSIDE the caller's transaction (never commits). INSERT OR IGNORE on
    the UNIQUE(memory_id, entity_id) link makes re-runs — including the
    migration backfill re-running after a crash — exact no-ops.
    """
    linked = 0
    for kind, name in extract_entities(content, tags, namespace):
        eid = _upsert_entity(conn, kind, name)
        if eid is None:
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO memory_entity(memory_id, entity_id, role) "
            "VALUES (?,?,?)",
            (memory_id, eid, ENTITY_ROLE_DEFAULT),
        )
        linked += max(cur.rowcount or 0, 0)
    return linked


def relink_memory(conn: sqlite3.Connection, memory_id: str) -> int:
    """Re-derive one memory's links from its stored row.

    For every site that changes a memory's content/tags/namespace WITHOUT
    inserting a new row (dedup tag-union merges, consolidate absorb,
    namespace re-keys): drop the stale links, re-run the extractor. Must run
    inside the caller's transaction.
    """
    row = conn.execute(
        "SELECT content, tags, namespace FROM memory WHERE id=?", (memory_id,)
    ).fetchone()
    if row is None:
        return 0
    conn.execute("DELETE FROM memory_entity WHERE memory_id=?", (memory_id,))
    _store_generation.bump_mutation_generation(conn)  # issue #474 census
    return link_memory_entities(
        conn, memory_id,
        content=row["content"], tags=row["tags"], namespace=row["namespace"],
    )


def backfill_entities(conn: sqlite3.Connection, batch_size: int = 500) -> int:
    """Derive entities for EVERY memory row (v10 migration backfill).

    Includes tombstoned rows: ``--as-of`` recall reaches historical rows via
    the entity lane's temporal predicate, so history must carry its links.
    Rowid-paginated with a commit per batch (the v8 content_norm backfill
    pattern) so a large store never holds one long exclusive lock. The
    version bump happens in the caller AFTER this returns (crash → re-run;
    INSERT OR IGNORE makes the re-run a no-op).
    """
    total = 0
    last_rowid = -1
    while True:
        rows = conn.execute(
            "SELECT rowid, id, content, tags, namespace FROM memory "
            "WHERE rowid > ? ORDER BY rowid LIMIT ?",
            (last_rowid, batch_size),
        ).fetchall()
        if not rows:
            return total
        for r in rows:
            last_rowid = r["rowid"]
            link_memory_entities(
                conn, r["id"],
                content=r["content"], tags=r["tags"], namespace=r["namespace"],
            )
            total += 1
        conn.commit()


def entities_for_memories(
    conn: sqlite3.Connection, memory_ids: list[str]
) -> dict[str, list[dict]]:
    """Batched entity cards keyed by memory id: {mid: [{id, kind, name}]}.

    Ordered by canonical_name so recall JSON and `get --json` are
    deterministic across platforms.

    Issue #459: the ``name`` field passes through _mask_entity_display —
    a credential-shaped canonical name must never reach the recall/get
    render's entities metadata (or anything deriving from it, like the
    delivery-ledger matcher fuel). id/kind unchanged; the mask raises
    _DisplayRedactionUnavailable (fail closed) when the shared registry
    breaks.
    """
    if not memory_ids:
        return {}
    ph = ",".join("?" * len(memory_ids))
    rows = conn.execute(
        f"SELECT me.memory_id AS mid, e.id AS eid, e.kind AS kind, "
        f"e.canonical_name AS name FROM memory_entity me "
        f"JOIN entity e ON e.id = me.entity_id "
        f"WHERE me.memory_id IN ({ph}) ORDER BY me.memory_id, e.canonical_name",
        list(memory_ids),
    ).fetchall()
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["mid"], []).append(
            {"id": r["eid"], "kind": r["kind"],
             "name": _mask_entity_display(r["name"])}
        )
    return out


def entities_for_memory(conn: sqlite3.Connection, memory_id: str) -> list[dict]:
    return entities_for_memories(conn, [memory_id]).get(memory_id, [])


def entity_match_ids(
    conn: sqlite3.Connection,
    query: str,
    *,
    ns_list: list[str] | None = None,
    as_of: str | None = None,
    limit: int = 5,
    matched_kinds: dict[str, set[str]] | None = None,
    prefer_cards: bool = True,
    on_error=None,
) -> tuple[list[str], dict[str, float]]:
    """The entity lane of recall (issue #60, 5.3): match the QUERY against
    stored aliases and return live memory ids ranked for RRF fusion.

    Issue #176: when ``matched_kinds`` is a dict, it is filled with
    ``{memory_id: {kinds of the QUERY-MATCHED entities}}`` — the basis the
    per-kind entity-lane weights are reduced over (only the evidence that
    fired is weighted; the in-place fill keeps the historical 2-tuple
    return shape for every existing caller).

    Matching uses the SAME extractor as the write path (backtick / CamelCase /
    explicit ``entity:`` forms in the query) PLUS plain query tokens matched
    read-only against EXISTING alias_norms — no writes, no new entities. This
    is what makes ``rg`` recall ``ripgrep``-linked memories once the alias
    exists (created at write time or moved by ``entity-merge``).

    Ranking (the issue's spec): number of matched entities DESC, then
    recency (ingestion_ts) DESC. Liveness mirrors the other lanes exactly —
    the shared ``_as_of_temporal_predicate`` (valid_from inclusive,
    valid_until exclusive) with ``superseded_at IS NULL`` dropped under
    ``as_of``; namespace filter is this tier's expanded alias set.

    Returns ``(ranked_ids, relevance_map)`` where relevance_map is
    matched_entities / total_matched_query_entities in [0, 1] — the relevance
    proxy the tier's composite scoring uses for entity-only rows (they have
    neither an FTS rank nor a vec similarity).

    Issue #179: with ``prefer_cards=True`` (the default), a live card of a
    matched entity (type entity_card, source_ref=card:<entity_id>) is
    promoted to the HEAD of the ranked list under the tier's own namespace
    and as_of predicates, entering the entity arm with that entity's
    relevance. A store with no card rows keeps a byte-identical result.

    Unknown alias ⇒ empty list (the other lanes fuse unchanged, no crash).
    The result window is ``max(50, limit*10)``: bounded fetch work, while the
    RRF contribution of ranks beyond ~50 is under 1% of the head
    (1/(60+1) vs 1/(60+51)).
    """
    cand_norms: set[str] = set()
    for _kind, name in extract_entities(query):
        cand_norms.add(_normalize_content(name))
    for tok in re.split(r"[\s,;]+", query or ""):
        if _eligible_name(tok):
            cand_norms.add(_normalize_content(tok))
    if not cand_norms:
        return [], {}

    norms = sorted(cand_norms)  # deterministic IN-list order
    aph = ",".join("?" * len(norms))
    try:
        eids = [
            r[0] for r in conn.execute(
                f"SELECT entity_id FROM entity_alias WHERE alias_norm IN ({aph})",
                norms,
            ).fetchall()
        ]
    except sqlite3.OperationalError:
        if on_error is not None:
            on_error()
        if matched_kinds is not None:
            matched_kinds.clear()  # fail-open leaves the fill dict empty
        return [], {}  # pre-v10 store edge (tables absent) — fail open
    if not eids:
        return [], {}

    eph = ",".join("?" * len(eids))
    params: list = list(eids)
    ns_clause = ""
    if ns_list:
        ns_ph = ",".join("?" * len(ns_list))
        ns_clause = f"AND m.namespace IN ({ns_ph})"
        params.extend(ns_list)
    as_of_clause, as_of_params = _as_of_temporal_predicate(as_of, alias="m")
    params.extend(as_of_params)
    live_clause = "" if as_of else "AND m.superseded_at IS NULL"
    params.append(max(50, limit * 10))
    try:
        rows = conn.execute(
            f"SELECT me.memory_id AS mid, COUNT(DISTINCT me.entity_id) AS n, "
            f"MAX(m.ingestion_ts) AS latest, "
            f"GROUP_CONCAT(DISTINCT e.kind) AS matched_kind_list "
            f"FROM memory_entity me JOIN memory m ON m.id = me.memory_id "
            f"JOIN entity e ON e.id = me.entity_id "
            f"WHERE me.entity_id IN ({eph}) {ns_clause} {live_clause} "
            f"{as_of_clause} "
            f"GROUP BY me.memory_id ORDER BY n DESC, latest DESC, mid LIMIT ?",
            params,
        ).fetchall()
    except sqlite3.OperationalError:
        if on_error is not None:
            on_error()
        if matched_kinds is not None:
            matched_kinds.clear()  # fail-open leaves the fill dict empty
        return [], {}
    if matched_kinds is not None:
        # Issue #176: kinds are [_a-z0-9] tokens, so ',' is a safe split.
        matched_kinds.clear()
        for r in rows:
            matched_kinds[r["mid"]] = {
                k for k in (r["matched_kind_list"] or "").split(",") if k
            }
    total = float(len(eids))
    rel_map = {r["mid"]: min(1.0, r["n"] / total) if total else 0.0 for r in rows}
    ranked = [r["mid"] for r in rows]
    if prefer_cards and eids:
        # Issue #179: promote the matched entities' live cards to the head
        # of the entity arm under this tier's own namespace/as_of
        # predicates, so the card (not its represented sources) leads the
        # arm. The cross-tier suppression of the represented rows happens at
        # recall's merge (recall.py) — per-tier placement is impossible
        # because the card lives in user:global while its sources live in
        # project fences.
        card_ids = _live_card_ids_for_entities(
            conn, eids, ns_list=ns_list, as_of=as_of,
            **({"on_error": on_error} if on_error is not None else {}))
        if card_ids:
            card_set = set(card_ids)
            # The card enters with that entity's relevance: matched-entity
            # count / total matched query entities, the same reduction the
            # natural ranking applies.
            cph = ",".join("?" * len(card_ids))
            eph = ",".join("?" * len(eids))
            try:
                counts = {
                    r[0]: r[1] for r in conn.execute(
                        f"SELECT me.memory_id, COUNT(DISTINCT me.entity_id) "
                        f"FROM memory_entity me WHERE me.memory_id IN ({cph}) "
                        f"AND me.entity_id IN ({eph}) GROUP BY me.memory_id",
                        [*card_ids, *eids],
                    ).fetchall()
                }
            except sqlite3.OperationalError:
                if on_error is not None:
                    on_error()
                counts = {}
            for cid in card_ids:
                rel_map[cid] = (
                    min(1.0, counts.get(cid, 1) / total) if total else 0.0)
            ranked = card_ids + [m for m in ranked if m not in card_set]
    return ranked, rel_map


def _live_card_ids_for_entities(
    conn: sqlite3.Connection,
    eids: list[str],
    *,
    ns_list: list[str] | None,
    as_of: str | None,
    on_error=None,
) -> list[str]:
    """Live card ids for the given entity ids under ns/as_of predicates
    (deterministic id ASC order). Fail-open to [] on a pre-v10 edge."""
    refs = [card_source_ref(e) for e in eids]
    rph = ",".join("?" * len(refs))
    params: list = list(refs)
    ns_clause = ""
    if ns_list:
        ns_ph = ",".join("?" * len(ns_list))
        ns_clause = f"AND m.namespace IN ({ns_ph})"
        params.extend(ns_list)
    as_of_clause, as_of_params = _as_of_temporal_predicate(as_of, alias="m")
    params.extend(as_of_params)
    live_clause = "" if as_of else "AND m.superseded_at IS NULL"
    try:
        return [
            r[0] for r in conn.execute(
                f"SELECT m.id FROM memory m "
                f"WHERE m.type='entity_card' AND m.source_ref IN ({rph}) "
                f"{ns_clause} {live_clause} {as_of_clause} "
                f"ORDER BY m.id",
                params,
            ).fetchall()
        ]
    except sqlite3.OperationalError:
        if on_error is not None:
            on_error()
        return []  # fail open: no cards, the arm fuses unchanged


def cmd_entity_list(
    conn: sqlite3.Connection, kind: str | None = None, as_json: bool = False
) -> int:
    """`store.py entity-list [--kind K] [--json]` — inspect the entity tables.

    The issue ships this command so doctor-style inspection and humans can
    see what the extractor minted (kind, canonical name, aliases, link
    counts) without raw SQL.
    """
    import json as _json

    where = "WHERE e.kind=?" if kind else ""
    params: list = [kind] if kind else []
    rows = conn.execute(
        f"SELECT e.id AS id, e.kind AS kind, e.canonical_name AS name, "
        f"(SELECT COUNT(*) FROM entity_alias a WHERE a.entity_id = e.id) AS n_aliases, "
        f"(SELECT COUNT(*) FROM memory_entity me WHERE me.entity_id = e.id) AS n_links "
        f"FROM entity e {where} ORDER BY e.kind, e.canonical_name",
        params,
    ).fetchall()
    items = []
    for r in rows:
        aliases = [
            a[0] for a in conn.execute(
                "SELECT alias_norm FROM entity_alias WHERE entity_id=? "
                "ORDER BY alias_norm",
                (r["id"],),
            ).fetchall()
        ]
        items.append({
            "id": r["id"], "kind": r["kind"], "name": r["name"],
            "aliases": aliases, "links": r["n_links"],
        })
    # Issue #455: mask credential-shaped names/aliases for DISPLAY only,
    # before any stdout write (fail closed if the shared registry is broken).
    try:
        items = [{
            **it,
            "name": _mask_entity_display(it["name"]),
            "aliases": [_mask_entity_display(a) for a in it["aliases"]],
        } for it in items]
    except _DisplayRedactionUnavailable as exc:
        print(f"[zmem] entity-list: {exc}; refusing to print raw entity "
              "names", file=sys.stderr)
        return 2
    if as_json:
        print(_json.dumps(items, indent=2))
        return 0
    if not items:
        print("[zmem] (no entities)")
        return 0
    for it in items:
        alias_note = f" aliases[{','.join(it['aliases'])}]" if it["aliases"] else ""
        print(f"[{it['id']}] kind={it['kind']} links={it['links']} :: "
              f"{it['name']}{alias_note}")
    return 0


# Issue #630: opt-in bounded summary pages. ``cmd_entity_list`` above stays the
# full legacy export.
ENTITY_PAGE_BATCH = 400          # ids per IN (...) read, under SQLite's 999
ENTITY_PAGE_DEFAULT_LIMIT = 50
ENTITY_PAGE_MAX_LIMIT = 1000
ENTITY_PAGE_FIELDS = ("kind", "name", "aliases", "links")
_ENTITY_PAGE_DEFAULT_FIELDS = ("kind", "name", "links")
_ENTITY_PAGE_ORDER = "kind,name,id;v1"


def _entity_page_fields(fields: str | None) -> tuple[str, ...]:
    """Parse ``--fields``; ``id`` and ``alias_count`` are always returned."""
    if fields is None:
        return _ENTITY_PAGE_DEFAULT_FIELDS
    wanted = {token.strip() for token in fields.split(",") if token.strip()}
    if wanted - set(ENTITY_PAGE_FIELDS) - {"id", "alias_count"}:
        raise response_budget.BudgetError("invalid_fields")
    return tuple(name for name in ENTITY_PAGE_FIELDS if name in wanted)


def _entity_identity_stream(conn: sqlite3.Connection, kind: str | None):
    """Every entity's identity (id, kind, name, aliases) in page order.

    The bounded encoder hashes this stream into the catalog revision, so any
    insert, delete, rename, merge or alias change invalidates a cursor, even
    when the row count stays the same. One row is held at a time.
    """
    rows = conn.execute(
        "SELECT e.id, e.kind, e.canonical_name, a.alias_norm FROM entity e "
        "LEFT JOIN entity_alias a ON a.entity_id = e.id "
        + ("WHERE e.kind=? " if kind else "")
        + "ORDER BY e.kind, e.canonical_name, e.id, a.alias_norm",
        (kind,) if kind else (),
    )
    for (eid, ekind, name), group in itertools.groupby(
            rows, key=lambda r: (r[0], r[1], r[2])):
        yield {"id": eid, "kind": ekind, "name": name,
               "aliases": [r[3] for r in group if r[3] is not None]}


def _entity_page_rows(conn: sqlite3.Connection, kind: str | None,
                      fields: tuple[str, ...], limit: int, after: dict | None):
    """Keyset page after ``after``; aliases and links read for these ids only."""
    clauses, params = [], []
    if kind:
        clauses.append("kind=?")
        params.append(kind)
    if after is not None:
        clauses.append("(kind, canonical_name, id) > (?,?,?)")
        params.extend((after["kind"], after["name"], after["id"]))
    where = "WHERE " + " AND ".join(clauses) + " " if clauses else ""
    page = conn.execute(
        "SELECT id, kind, canonical_name FROM entity " + where
        + "ORDER BY kind, canonical_name, id LIMIT ?",
        (*params, limit),
    ).fetchall()
    for start in range(0, len(page), ENTITY_PAGE_BATCH):
        chunk = page[start:start + ENTITY_PAGE_BATCH]
        ids = [r[0] for r in chunk]
        marks = ",".join("?" * len(ids))
        aliases: dict[str, list[str]] = {}
        if "aliases" in fields:
            for eid, alias in conn.execute(
                    "SELECT entity_id, alias_norm FROM entity_alias WHERE "
                    f"entity_id IN ({marks}) ORDER BY entity_id, alias_norm", ids):
                aliases.setdefault(eid, []).append(alias)
            alias_counts = {eid: len(v) for eid, v in aliases.items()}
        else:
            alias_counts = dict(conn.execute(
                "SELECT entity_id, COUNT(*) FROM entity_alias WHERE "
                f"entity_id IN ({marks}) GROUP BY entity_id", ids).fetchall())
        links: dict[str, int] = {}
        if "links" in fields:
            links = dict(conn.execute(
                "SELECT entity_id, COUNT(*) FROM memory_entity WHERE "
                f"entity_id IN ({marks}) GROUP BY entity_id", ids).fetchall())
        for eid, ekind, name in chunk:
            row = {"id": eid, "alias_count": alias_counts.get(eid, 0)}
            if "kind" in fields:
                row["kind"] = ekind
            if "name" in fields:
                row["name"] = _mask_entity_display(name)
            if "aliases" in fields:
                row["aliases"] = [_mask_entity_display(a)
                                  for a in aliases.get(eid, [])]
            if "links" in fields:
                row["links"] = links.get(eid, 0)
            yield row


def entity_list_page(
    conn: sqlite3.Connection, *, kind: str | None = None,
    fields: str | None = None, limit: int | None = None,
    cursor: str | None = None, max_response_bytes: int | None = None,
) -> dict:
    """One bounded page of entity summaries from a single read snapshot.

    The reply and its cursor come from the #620 bounded encoder. Raises
    response_budget.BudgetError for a refused or stale request.
    """
    wanted = _entity_page_fields(fields)
    limit = ENTITY_PAGE_DEFAULT_LIMIT if limit is None else limit
    max_bytes = 65536 if max_response_bytes is None else max_response_bytes
    if not 1 <= limit <= ENTITY_PAGE_MAX_LIMIT:
        raise response_budget.BudgetError("invalid_budget")
    if not 512 <= max_bytes <= 1048576:
        raise response_budget.BudgetError(
            "invalid_budget", minimum_required_bytes=512)
    options = response_budget.BudgetOptions(
        limit=limit, max_total_rows=limit, max_response_bytes=max_bytes,
        max_render_tokens=1048576, cursor=cursor)
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN")
    try:
        path = os.path.realpath(
            conn.execute("PRAGMA database_list").fetchone()[2])
        info = os.stat(path)
        # No mutation generation here: every memory write bumps it, and the
        # revision already covers the catalog itself.
        identity = {
            "path": os.path.normcase(path), "device": info.st_dev,
            "inode": info.st_ino,
            "incarnation": _store_generation.read_store_incarnation(conn),
        }
        return response_budget.render_page_stream(
            lambda: _entity_identity_stream(conn, kind), options,
            seek_factory=lambda after: _entity_page_rows(
                conn, kind, wanted, limit, after),
            operation="entity-list",
            scope={"kind": kind, "fields": wanted, "order": _ENTITY_PAGE_ORDER},
            identity=identity, now=response_budget.current_time(), sliding=True)
    except response_budget.BudgetError as exc:
        if exc.code != "minimum_budget":
            raise
        raise response_budget.BudgetError(
            exc.code, action="increase_budget_or_reduce_fields",
            minimum_required_bytes=exc.minimum_required_bytes,
            minimum_required_tokens=exc.minimum_required_tokens) from None
    finally:
        if started:
            conn.rollback()


def cmd_entity_list_page(conn: sqlite3.Connection, *, as_json: bool,
                         **request) -> int:
    """Print one ``entity_list_page`` reply (JSON only)."""
    try:
        if not as_json:
            raise response_budget.BudgetError("json_required")
        payload = entity_list_page(conn, **request)
    except response_budget.BudgetError as exc:
        print(json.dumps(exc.as_dict(), separators=(",", ":")))
        return 2
    except _DisplayRedactionUnavailable as exc:
        print(f"[zmem] entity-list: {exc}; refusing to print raw entity "
              "names", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, ValueError):
        print(json.dumps({"code": "unavailable", "action": "retry"},
                          separators=(",", ":")))
        return 2
    data = response_budget.cli_response_bytes(payload)
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write(data)
    else:
        sys.stdout.write(data.decode("utf-8"))
    return 0


def cmd_entity_merge(
    conn: sqlite3.Connection,
    from_id: str,
    to_id: str,
    confirm: bool = False,
) -> int:
    """`store.py entity-merge --from ID --to ID [--confirm]` (issue #60, 5.6).

    DRY RUN by default: without ``--confirm`` nothing is written — the plan
    (alias/link moves, collisions, the deletion) is printed instead. With
    ``--confirm``: the from-entity's aliases and memory links move to the
    to-entity (INSERT OR IGNORE — a target that already has the alias/link
    keeps it; collisions are counted, never overwritten), the from-entity is
    deleted, and the to-entity's updated_at is touched.

    Refused (exit 2, nothing written): unknown id on either side, from == to,
    or a kind mismatch (merging a `person` into a `tool` would silently
    re-classify history). Manual person→person merges ARE allowed with
    ``--confirm`` — the issue forbids AUTO-merging people, not the operator.
    """
    frm = conn.execute("SELECT * FROM entity WHERE id=?", (from_id,)).fetchone()
    if frm is None:
        print(f"[zmem] entity-merge: no entity with id {from_id}", file=sys.stderr)
        return 2
    to = conn.execute("SELECT * FROM entity WHERE id=?", (to_id,)).fetchone()
    if to is None:
        print(f"[zmem] entity-merge: no entity with id {to_id}", file=sys.stderr)
        return 2
    if from_id == to_id:
        print("[zmem] entity-merge: --from and --to are the same entity "
              "(no-op merge refused)", file=sys.stderr)
        return 2
    if frm["kind"] != to["kind"]:
        print(f"[zmem] entity-merge: refusing to merge kind '{frm['kind']}' "
              f"into kind '{to['kind']}' - an entity's kind never changes "
              "silently", file=sys.stderr)
        return 2

    from_aliases = [r[0] for r in conn.execute(
        "SELECT alias_norm FROM entity_alias WHERE entity_id=? ORDER BY alias_norm",
        (from_id,),
    ).fetchall()]
    to_alias_set = {
        r[0] for r in conn.execute(
            "SELECT alias_norm FROM entity_alias WHERE entity_id=?", (to_id,)
        ).fetchall()
    }
    from_links = [r[0] for r in conn.execute(
        "SELECT memory_id FROM memory_entity WHERE entity_id=?", (from_id,)
    ).fetchall()]
    to_link_set = {
        r[0] for r in conn.execute(
            "SELECT memory_id FROM memory_entity WHERE entity_id=?", (to_id,)
        ).fetchall()
    }
    alias_collisions = [a for a in from_aliases if a in to_alias_set]
    link_collisions = [m for m in from_links if m in to_link_set]

    if not confirm:
        # NOTE: runtime prints stay ASCII-only (unlike docstrings): stdout may
        # be a legacy codepage console (cp1252/cp932), and an unencodable
        # char here would crash the command after the work is done.
        # Issue #455: mask credential-shaped names + collision aliases for
        # DISPLAY only, before any stdout write (fail closed).
        try:
            from_name = _mask_entity_display(frm["canonical_name"])
            to_name = _mask_entity_display(to["canonical_name"])
            collisions = [_mask_entity_display(a) for a in alias_collisions]
        except _DisplayRedactionUnavailable as exc:
            print(f"[zmem] entity-merge: {exc}; refusing to print raw "
                  "entity names", file=sys.stderr)
            return 2
        print("[zmem] entity-merge DRY RUN (no writes - pass --confirm to apply)")
        print(f"[zmem]   from: {from_id} kind={frm['kind']} name={from_name!r}")
        print(f"[zmem]   to:   {to_id} kind={to['kind']} name={to_name!r}")
        print(f"[zmem]   aliases to move: {len(from_aliases) - len(alias_collisions)} "
              f"({len(alias_collisions)} already on target"
              + (f": {', '.join(collisions)}" if collisions else "") + ")")
        print(f"[zmem]   links to move: {len(from_links) - len(link_collisions)} "
              f"({len(link_collisions)} memories already linked to target)")
        print(f"[zmem]   result: from-entity deleted; target keeps kind "
              f"'{to['kind']}' and gains its aliases/links")
        return 0

    started_tx = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True
        # ORDER MATTERS for aliases: alias_norm is GLOBALLY unique, so an
        # INSERT ... SELECT from this same table would hit the unique index
        # while the source row still exists, and INSERT OR IGNORE would
        # silently DROP the alias (verified in isolation: changes() == 0),
        # after which the DELETE below loses it forever. Delete the source
        # aliases FIRST, then re-insert them on the target from the
        # collected list (collisions with the target are skipped + counted).
        conn.execute("DELETE FROM entity_alias WHERE entity_id=?", (from_id,))
        _store_generation.bump_mutation_generation(conn)  # issue #474 census
        conn.executemany(
            "INSERT OR IGNORE INTO entity_alias(entity_id, alias_norm) "
            "VALUES (?,?)",
            [(to_id, a) for a in from_aliases],
        )
        # Links are keyed (memory_id, entity_id): a moved link can only
        # collide with an EXISTING target link (skipped by OR IGNORE,
        # counted above), never with the source rows being deleted below,
        # so INSERT ... SELECT then DELETE is safe here.
        conn.execute(
            "INSERT OR IGNORE INTO memory_entity(memory_id, entity_id, role) "
            "SELECT memory_id, ?, role FROM memory_entity WHERE entity_id=?",
            (to_id, from_id),
        )
        conn.execute("DELETE FROM memory_entity WHERE entity_id=?", (from_id,))
        _store_generation.bump_mutation_generation(conn)  # issue #474 census
        conn.execute("DELETE FROM entity WHERE id=?", (from_id,))
        _store_generation.bump_mutation_generation(conn)  # issue #474 census
        conn.execute("UPDATE entity SET updated_at=? WHERE id=?", (now_iso(), to_id))
        _store_generation.bump_mutation_generation(conn)  # issue #474 census
        if started_tx:
            conn.commit()
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise
    print(f"[zmem] entity-merge: merged {from_id} into {to_id} "
          f"(moved {len(from_aliases) - len(alias_collisions)} alias(es), "
          f"{len(from_links) - len(link_collisions)} link(s); "
          f"{len(alias_collisions)} alias collision(s) kept on target)")
    return 0


def cmd_reclassify_entities(
    conn: sqlite3.Connection, *, apply_mode: bool, as_json: bool = False
) -> int:
    """`store.py reclassify-entities --dry-run|--apply [--json]` (issue #176).

    The CLI dispatch (cli.py) owns the connection policy: dry-run arrives on
    a strict read-only connection acquired BEFORE the shared store lifecycle;
    apply arrives on an rw connection under the writer lease. This function
    only runs the reclassifier and renders the result.

    --json prints the canonical envelope — exactly
    ``{"scanned","changed","before_other_link_share",
    "after_other_link_share","changes"}`` (no ``dry_run`` key) — as LF-only
    bytes through ``sys.stdout.buffer`` so dry-run and apply print IDENTICAL
    bytes on every platform (a Windows text-mode print would emit CRLF and
    break the committed-fixture byte contract). Human output prints one line
    per proposed change followed by ``scanned=N changed=N``.

    Apply rendering is guarded by ``_guard_committed_rendering`` (issue #367
    apply-path B): once the apply has committed, ANY rendering failure — a
    closed stdout, a broken pipe, a legacy-codepage encode error — reports
    success from the committed state (exit 0 + a stderr note) instead of
    masquerading as a failed apply.
    """
    result = reclassify_entities(conn, dry_run=not apply_mode)
    envelope = {k: v for k, v in result.items() if k != "dry_run"}

    def _render() -> None:
        # Issue #455: mask credential-shaped names in the DISPLAY payload
        # before any stdout write. Constructed FIRST inside this render so
        # apply-mode flows through _guard_committed_rendering when the
        # shared registry is broken (no raw echo, committed-state exit 0).
        display = dict(envelope)
        display["changes"] = _masked_display_rows(
            envelope.get("changes") or [], "name")
        envelope_out = display
        if as_json:
            payload = json.dumps(envelope_out, indent=2, sort_keys=True) + "\n"
            sys.stdout.buffer.write(payload.encode("utf-8"))
            sys.stdout.buffer.flush()
            return
        for c in envelope_out["changes"]:
            print(f"[zmem] reclassify: {c['id']} {c['name']!r} "
                  f"other -> {c['new_kind']}")
        print(f"scanned={envelope_out['scanned']} changed={envelope_out['changed']}")
        sys.stdout.flush()

    if apply_mode:
        return _guard_committed_rendering("reclassify-entities", _render)
    try:
        _render()
    except _DisplayRedactionUnavailable as exc:
        print(f"[zmem] reclassify-entities: {exc}; refusing to print raw "
              "entity names", file=sys.stderr)
        return 2
    return 0


def _guard_committed_rendering(op: str, render) -> int:
    """Run a POST-COMMIT envelope emission with a rendering-only exception
    boundary (issue #367 apply-path B).

    The apply has already committed when this runs, so ANY rendering failure is
    a reporting failure, not an operation failure: emit the committed-state
    note to stderr, NEUTRALIZE stdout (dup os.devnull onto fd 1) so the
    interpreter's shutdown flush cannot retry the broken stream and flip the
    exit code (a bare catch-and-return still exited 120 on Windows when fd 1
    was closed at startup), and return 0. The flush inside the boundary is
    load-bearing for the human arm: buffered ``print`` calls defer the failure
    to interpreter shutdown — outside the boundary — without it.
    """
    try:
        render()
        return 0
    except Exception as exc:  # noqa: BLE001 - reporting-only boundary
        try:
            print(f"[zmem] {op}: apply committed; envelope could not be "
                  f"printed ({type(exc).__name__})", file=sys.stderr)
            sys.stderr.flush()
        except Exception:
            pass
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, 1)
            os.close(devnull)
        except OSError:
            pass
        return 0


# --- Issue #358: reconcile-entity-aliases ------------------------------------
#
# A vocabulary widening re-keys stored aliases on the next relink: a
# pre-widening tag like `host:acme-prod` minted {other, alias = the WHOLE
# token}; post-widening the same tag mints {host, alias "acme-prod"}, and the
# next relink leaves the old `other` entity with zero memory_entity rows.
# `entity-merge` cannot repair it (it refuses the kind mismatch) and
# `reclassify-entities` never matches the prefixed form (the classifier maps it
# to `other`). Reconciliation reports — and, behind --apply, merges — those
# orphaned identities back onto the entity that now owns the suffix alias.

# The alternation is DERIVED from the shared vocabulary, never a hardcoded
# kind list (the #175 review's hardcoded-alternation lesson). ``\Z`` (not
# ``$``) so a trailing newline cannot sneak into the captured suffix
# (review F-09, PR #454).
_RECONCILE_PREFIX_RE = re.compile(
    r"^(" + "|".join(k for k in ENTITY_KINDS if k != "other") + r"):(.+)\Z",
    re.IGNORECASE,
)


def _reconcile_candidates(conn: sqlite3.Connection) -> list[dict]:
    """Every orphaned `<kind>:<name>` other-entity with its direct owner.

    An orphan candidate is an entity row still kinded `other` whose
    canonical_name is `<known-kind>:<suffix>` (case-insensitive prefix — the
    write path lowercases prefixes, so `Host:Acme-Prod` is a valid shape).
    The owner is the entity holding the normalized suffix alias; an entity
    that owns its own suffix is reported with owner null (self-merge is not a
    reconciliation).
    """
    rows = conn.execute(
        "SELECT id, canonical_name FROM entity WHERE kind='other' ORDER BY id"
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        m = _RECONCILE_PREFIX_RE.match(r["canonical_name"])
        if m is None:
            continue
        prefix = m.group(1).lower()
        suffix = m.group(2)
        norm = _normalize_content(suffix)
        if not norm:
            continue
        owner = conn.execute(
            "SELECT ea.entity_id, e.canonical_name FROM entity_alias ea "
            "JOIN entity e ON e.id = ea.entity_id WHERE ea.alias_norm=?",
            (norm,),
        ).fetchone()
        owner_id = owner[0] if owner is not None else None
        if owner_id == r["id"]:
            owner_id = None
        out.append({
            "id": r["id"], "kind": "other", "name": r["canonical_name"],
            "prefix": prefix, "suffix": suffix,
            "owner_id": owner_id,
            "owner_name": owner[1] if owner is not None and owner_id else None,
        })
    return out


def _resolve_terminal_owner(candidates: dict, start: dict
                            ) -> tuple[str | None, bool]:
    """Follow an orphan's owner chain to its TERMINAL live owner.

    Returns (terminal_owner_id, cycle). The chain follows owners that are
    themselves mergeable orphans (they will be deleted); an owner that is a
    no-owner orphan stays alive and is terminal. A chain that revisits an id
    is a cycle, and the WHOLE chain is refused — the cycle's members and any
    non-cycle tail feeding into it alike (review F-06, PR #454: the refusal
    predicate is chain-reaching-a-cycle, not cycle membership).
    """
    chain: list[str] = [start["id"]]
    owner_id = start["owner_id"]
    while owner_id is not None and owner_id in candidates:
        if owner_id in chain:
            return None, True
        chain.append(owner_id)
        owner_id = candidates[owner_id]["owner_id"]
    if owner_id is None and chain and chain[-1] in candidates:
        # The chain ends at a NO-OWNER orphan: it is never deleted by this
        # apply, so it stays alive and IS the terminal owner (the
        # implementation-review finding: dry-run reported it as an owner, so
        # apply must merge into it, not skip).
        return chain[-1], False
    return owner_id, False


def reconcile_entity_aliases(
        conn: sqlite3.Connection, *, dry_run: bool = True) -> dict:
    """Report (dry_run=True) or merge (dry_run=False) pre-widening orphans.

    Dry-run is strictly read-only and NEVER commits; apply runs ONE write
    transaction (caller-owned guard, the reclassify pattern) under the CLI's
    writer lease, with all reads and mutations inside it:

    - terminal-owner resolution happens BEFORE any mutation (an orphan whose
      direct owner is itself a deleted-in-this-apply orphan must land on the
      chain's terminal live owner);
    - any owner chain that reaches a cycle is refused WHOLE — the cycle's
      members AND any non-cycle tail feeding into it (reported in
      ``cycle_ids``/``skipped_cycle``, rows untouched);
    - each merge deletes the orphan's alias rows FIRST and re-inserts them
      for the terminal owner (the global UNIQUE(alias_norm) makes
      insert-before-delete a silent no-op), moves memory_entity links with
      INSERT OR IGNORE (UNIQUE(memory_id, entity_id) dedupes), then deletes
      the orphan row. The terminal owner is re-validated live immediately
      before every deletion. A merged orphan's live entity_card is
      tombstoned in the same transaction (review PRR-004, PR #454: a live
      card naming a deleted entity renders without its recall suppression;
      the terminal owner's card rebuilds from the owner's links via the
      cadence sweep).

    Non-`other` rows are never considered (kinds are authoritative once
    assigned). Orphans with no owner are reported and left untouched — run
    reconcile BEFORE a purge reaps a linkless orphan, or the old
    ``<kind>:<name>`` alias form is lost with it.
    """
    if dry_run:
        started = not conn.in_transaction
        if started:
            conn.execute("BEGIN")
        try:
            candidates = _reconcile_candidates(conn)
            return {
                "dry_run": True, "scanned": len(candidates),
                "mergeable": sum(1 for c in candidates if c["owner_id"]),
                "orphans": [dict(c) for c in candidates],
            }
        finally:
            if started and conn.in_transaction:
                conn.rollback()

    started = not conn.in_transaction
    try:
        if started:
            conn.execute("BEGIN IMMEDIATE")
        ts_now = now_iso()
        candidates_list = _reconcile_candidates(conn)
        candidates = {c["id"]: c for c in candidates_list}
        mergeable: list[dict] = []
        skipped_no_owner = 0
        cycle_ids: set[str] = set()
        for cand in candidates_list:
            if not cand["owner_id"]:
                skipped_no_owner += 1
                continue
            terminal, cycle = _resolve_terminal_owner(candidates, cand)
            if cycle:
                cycle_ids.add(cand["id"])
                continue
            if terminal is None:
                skipped_no_owner += 1
                continue
            mergeable.append({
                "id": cand["id"], "name": cand["name"],
                "owner_id": terminal,
            })
        # Refuse cycle members even if they also resolved cleanly through
        # another path: any membership in a cyclic chain poisons the row.
        mergeable = [m for m in mergeable if m["id"] not in cycle_ids]
        merged_rows: list[dict] = []
        for m in mergeable:
            orphan_id, terminal = m["id"], m["owner_id"]
            live = conn.execute(
                "SELECT id FROM entity WHERE id=?", (terminal,)).fetchone()
            if live is None:
                raise RuntimeError(
                    f"reconcile-entity-aliases: terminal owner {terminal} "
                    "vanished mid-apply; refusing to continue")
            aliases = [row[0] for row in conn.execute(
                "SELECT alias_norm FROM entity_alias WHERE entity_id=?",
                (orphan_id,)).fetchall()]
            links = conn.execute(
                "SELECT memory_id, role FROM memory_entity WHERE entity_id=?",
                (orphan_id,)).fetchall()
            conn.execute("DELETE FROM entity_alias WHERE entity_id=?",
                         (orphan_id,))
            _store_generation.bump_mutation_generation(conn)  # issue #474 census
            for alias in aliases:
                conn.execute(
                    "INSERT OR IGNORE INTO entity_alias(entity_id,alias_norm)"
                    " VALUES(?,?)", (terminal, alias))
            for link in links:
                conn.execute(
                    "INSERT OR IGNORE INTO memory_entity"
                    "(memory_id,entity_id,role) VALUES(?,?,?)",
                    (link["memory_id"], terminal, link["role"]))
            conn.execute("DELETE FROM memory_entity WHERE entity_id=?",
                         (orphan_id,))
            _store_generation.bump_mutation_generation(conn)  # issue #474 census
            conn.execute("DELETE FROM entity WHERE id=?", (orphan_id,))
            _store_generation.bump_mutation_generation(conn)  # issue #474 census
            # Review PRR-004 (PR #454): the merge must not strand the
            # orphan's live entity_card — a live card whose source_ref names
            # a dead entity keeps rendering (its recall suppression relied on
            # the (card, entity) link this apply just deleted). Tombstone it
            # with the house tombstone semantics (superseded_at = valid_until
            # = ts, queryable history) in the SAME transaction, INLINE and
            # output-silent — supersede_memory() prints a `[zmem] superseded`
            # line to stdout, which would corrupt this command's LF-only
            # JSON envelope (reviewer-reproduced JSONDecodeError). The
            # terminal owner's card is rebuilt from the owner's now-larger
            # link set by the existing cadence sweep.
            orphan_card = live_card_row(conn, orphan_id)
            if orphan_card is not None:
                conn.execute(
                    "UPDATE memory SET superseded_at=?, valid_until=?, "
                    "supersede_reason=? WHERE id=? AND superseded_at IS NULL",
                    (ts_now, ts_now, "entity_reconcile_merge",
                     orphan_card["id"]))
                # Full house-parity with supersede_memory (review r2): the
                # card's vector row goes with the tombstone — memory_vec has
                # no sync trigger, and every other tombstone path deletes it
                # explicitly (downstream is liveness-filtered either way;
                # the delete only prevents a residual overfetch slot). The
                # vec0 table is optional (absent without the sqlite-vec
                # extension), so the delete is guarded like write.py's.
                try:
                    conn.execute("DELETE FROM memory_vec WHERE memory_id=?",
                                 (orphan_card["id"],))
                except sqlite3.OperationalError:
                    pass  # vec0 table not available
                # v15 side-table law: a tombstoned row's side records go
                # with it in the same transaction (cards carry neither
                # expiry nor occurrence rows in practice; the clears are
                # the same no-op guard every supersede path runs).
                # Two-tier law (#389): generated rows KEEP this cleanup.
                from storelib.write import _clear_expiry, _clear_occurrence
                _clear_expiry(conn, orphan_card["id"])
                _clear_occurrence(conn, orphan_card["id"])
            merged_rows.append(m)
        # Recount from the post-apply state for the report.
        remaining = _reconcile_candidates(conn)
        result = {
            "dry_run": False,
            "scanned": len(candidates_list),
            "merged": len(merged_rows),
            "merged_rows": merged_rows,
            "skipped_no_owner": skipped_no_owner,
            "skipped_cycle": len(cycle_ids),
            "cycle_ids": sorted(cycle_ids),
            "orphans": remaining,
        }
        if started:
            conn.commit()
        return result
    except Exception:
        if started and conn.in_transaction:
            conn.rollback()
        raise


def cmd_reconcile_entity_aliases(
        conn: sqlite3.Connection, *, apply_mode: bool, as_json: bool = False
) -> int:
    """`store.py reconcile-entity-aliases --dry-run|--apply [--json]` (#358).

    The CLI dispatch owns the connection policy (dry-run strict read-only,
    apply rw under the writer lease with the migration-stamp refusal). JSON is
    LF-only bytes through ``sys.stdout.buffer``; apply rendering is guarded by
    ``_guard_committed_rendering`` exactly like reclassify.
    """
    result = reconcile_entity_aliases(conn, dry_run=not apply_mode)
    envelope = {k: v for k, v in result.items() if k != "dry_run"}

    def _render() -> None:
        # Issue #455: mask credential-shaped names/suffixes/owner names in
        # the DISPLAY payload before any stdout write (same construction
        # placement rule as reclassify: inside the guarded render).
        display = dict(envelope)
        display["orphans"] = _masked_display_rows(
            envelope.get("orphans") or [], "name", "suffix", "owner_name")
        if "merged_rows" in envelope:
            # apply-mode only: never ADD the key to the dry-run envelope
            # (implementation-review nit: base dry-run shape has no
            # merged_rows key)
            display["merged_rows"] = _masked_display_rows(
                envelope.get("merged_rows") or [], "name")
        envelope_out = display
        if as_json:
            payload = json.dumps(envelope_out, indent=2, sort_keys=True) + "\n"
            sys.stdout.buffer.write(payload.encode("utf-8"))
            sys.stdout.buffer.flush()
            return
        for row in envelope_out["orphans"]:
            owner = row.get("owner_id") or "-"
            print(f"[zmem] reconcile: {row['id']} {row['name']!r} "
                  f"({row['prefix']}) owner={owner}")
        if apply_mode:
            print(f"scanned={envelope_out['scanned']} merged={envelope_out['merged']} "
                  f"skipped_no_owner={envelope_out['skipped_no_owner']} "
                  f"skipped_cycle={envelope_out['skipped_cycle']}")
        else:
            print(f"scanned={envelope_out['scanned']} "
                  f"mergeable={envelope_out['mergeable']}")
        sys.stdout.flush()

    if apply_mode:
        return _guard_committed_rendering("reconcile-entity-aliases", _render)
    try:
        _render()
    except _DisplayRedactionUnavailable as exc:
        print(f"[zmem] reconcile-entity-aliases: {exc}; refusing to print "
              "raw entity names", file=sys.stderr)
        return 2
    return 0


# --- Issue #179 (Workstream K PR 8): entity cards ---------------------------
#
# One deterministic card per qualifying entity: a live `entity_card` memory
# row in user:global with source_ref=card:<entity_id>, signal=none, and the
# reserved entity_card_sha256=<hex> watermark tag (SHA-256 over the card's
# exact UTF-8 content bytes). Cards are CARD-REFRESH-ONLY: they are born
# through refresh_entity_card (the entity-card CLI and the organize cadence
# sweep) and through nothing else — every interactive add surface refuses
# the type, and every ordinary write refuses the watermark tag.

_CARD_TEXT_WS_RE = re.compile(r"\s+")


def _card_env_int(name: str, default: int) -> int:
    """Read one card env var as an integer >= 1 (absent -> default).

    A present empty string, non-integer, zero, or negative value raises
    ValueError naming the variable and the required lower bound, BEFORE any
    card write starts (the caller resolves configuration first).
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int((raw or "").strip())
    except ValueError:
        value = None
    if value is None or value < 1:
        raise ValueError(
            f"{name} must be an integer >= 1 (got {raw!r}); the card sweep "
            "refuses to start a write with an invalid configuration"
        )
    return value


def card_config_from_env() -> tuple[int, int]:
    """(min_mentions, top_n) from ZMEM_CARD_MIN_MENTIONS / ZMEM_CARD_TOP_N.

    Defaults 5 and 8. An absent variable selects its default; an invalid
    value raises before any card write starts.
    """
    return (
        _card_env_int(CARD_MIN_MENTIONS_ENV, CARD_MIN_MENTIONS_DEFAULT),
        _card_env_int(CARD_TOP_N_ENV, CARD_TOP_N_DEFAULT),
    )


def card_source_ref(entity_id: str) -> str:
    """The card row's structural source_ref: ``card:<entity_id>``."""
    return "card:" + entity_id


def card_watermark_tag(content: str) -> str:
    """The reserved card tag: SHA-256 over the card's exact UTF-8 bytes."""
    return ENTITY_CARD_WATERMARK_PREFIX + hashlib.sha256(
        content.encode("utf-8")).hexdigest()


def _tag_tokens(tags: str | None) -> set[str]:
    return {t.strip() for t in (tags or "").split(",") if t.strip()}


def card_matches_content(live: sqlite3.Row, content: str) -> bool:
    """The SHA-256 no-op predicate: True when the live card row carries
    exactly ``content`` bytes AND its reserved watermark tag matches the
    recomputed digest (identical content + watermark -> no SQL write)."""
    return (live["content"] == content
            and card_watermark_tag(content) in _tag_tokens(live["tags"]))


def live_card_row(
    conn: sqlite3.Connection, entity_id: str
) -> sqlite3.Row | None:
    """The live entity_card row for entity_id (source_ref == card:<id>).

    Liveness is the same law every lane uses: ``superseded_at IS NULL``. A
    tombstoned card remains queryable history and never matches here.
    """
    return conn.execute(
        "SELECT id, type, content, tags, ingestion_ts FROM memory "
        "WHERE type='entity_card' AND source_ref=? AND superseded_at IS NULL "
        "ORDER BY ingestion_ts DESC, id DESC LIMIT 1",
        (card_source_ref(entity_id),),
    ).fetchone()


def _card_mention_line(r) -> str:
    """One ``Mentions:`` bullet from a selected source row: score (six
    decimals), last_seen, id, source_ref, and the whitespace-collapsed
    single-line text (CR, LF, and every whitespace run become one ASCII
    space, then stripped)."""
    text = _CARD_TEXT_WS_RE.sub(" ", r["content"] or "").strip()
    return (f"- score={r['conf']:.6f} last_seen={r['ts']} id={r['mid']} "
            f"source_ref={r['ref'] or ''} text={text}")


# Issue #636: opt-in compact rendering. The first line records the format and
# its byte budgets, so later refreshes and the cadence sweep keep the card
# compact without a schema change. Legacy cards start with ``Entity: ``.
CARD_COMPACT_BYTES_DEFAULT = 2048
CARD_EXCERPT_BYTES_DEFAULT = 240
_CARD_COMPACT_BYTES_RANGE = (512, 65536)
_CARD_EXCERPT_BYTES_RANGE = (32, 4096)
_CARD_COMPACT_HEAD_RE = re.compile(
    r"Card: compact v1 card_bytes=(\d{1,9}) excerpt_bytes=(\d{1,9})\n")
_CARD_CITATION_REV_RE = re.compile(r"[0-9a-f]{16}")
_CARD_SOURCE_ORDER = (
    "ORDER BY COALESCE(m.confidence, 0.0) DESC, m.ingestion_ts DESC, m.id ASC")


def card_compact_budgets(content: str | None) -> tuple[int, int] | None:
    """(card_bytes, excerpt_bytes) of a compact card; None for legacy.

    A header outside the allowed ranges was not written by zmem: None, so the
    next refresh or sweep replaces the card.
    """
    match = _CARD_COMPACT_HEAD_RE.match(content or "")
    if not match:
        return None
    budgets = int(match[1]), int(match[2])
    for value, (low, high) in zip(
            budgets, (_CARD_COMPACT_BYTES_RANGE, _CARD_EXCERPT_BYTES_RANGE)):
        if not low <= value <= high:
            return None
    return budgets


def requested_compact_budgets(
    compact: bool, card_bytes: int | None, excerpt_bytes: int | None,
) -> tuple[int, int] | None:
    """Validate the ``--compact`` options; None when not asked for."""
    if not compact:
        if card_bytes is not None or excerpt_bytes is not None:
            raise ValueError("--card-bytes and --excerpt-bytes need --compact")
        return None
    chosen = []
    for flag, value, default, (low, high) in (
            ("--card-bytes", card_bytes, CARD_COMPACT_BYTES_DEFAULT,
             _CARD_COMPACT_BYTES_RANGE),
            ("--excerpt-bytes", excerpt_bytes, CARD_EXCERPT_BYTES_DEFAULT,
             _CARD_EXCERPT_BYTES_RANGE)):
        value = default if value is None else value
        if not low <= value <= high:
            raise ValueError(f"{flag} must be between {low} and {high}")
        chosen.append(value)
    return chosen[0], chosen[1]


def card_citation(memory_id: str, namespace: str, content: str) -> str:
    """``<id>@<rev>``: rev changes when the text is edited or the row moves."""
    digest = hashlib.sha256(f"{namespace}\0{content}".encode("utf-8"))
    return f"{memory_id}@{digest.hexdigest()[:16]}"


def _clip_utf8(text: str, limit: int) -> str:
    """At most ``limit`` UTF-8 bytes, never cutting a code point."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    mark = "\u2026"
    return data[:limit - len(mark.encode("utf-8"))].decode("utf-8", "ignore") + mark


def _render_compact_card(
    *, entity_id: str, name: str, kind: str, aliases: list, selected: list,
    total: int, last_seen: str, mask_values: list, budgets: tuple[int, int],
) -> tuple[str, list[str]]:
    """Compact card text within ``card_bytes``, and the ids it cites.

    Every value is masked BEFORE it is clipped, so a clip can never leave
    the readable head of a credential behind.
    """
    card_bytes, excerpt_bytes = budgets

    def masked(value):
        return _mask_card_identity_text(value, mask_values)

    shown_aliases, used = [], 0
    for alias in aliases:
        alias = _clip_utf8(masked(alias), excerpt_bytes)
        used += len(alias.encode("utf-8")) + 2
        if used > card_bytes // 4:
            break
        shown_aliases.append(alias)
    alias_line = "Aliases: " + ", ".join(shown_aliases)
    if len(shown_aliases) < len(aliases):
        alias_line += f" (+{len(aliases) - len(shown_aliases)} more)"
    title = _clip_utf8(masked(name), min(excerpt_bytes, 128))

    mentions, used = [], 0
    for r in selected:
        text = _CARD_TEXT_WS_RE.sub(" ", r["content"] or "").strip()
        line = (
            f"- cite={card_citation(r['mid'], r['ns'], r['content'] or '')} "
            f"score={r['conf']:.6f} last_seen={r['ts']} "
            f"text={_clip_utf8(masked(text), excerpt_bytes)}")
        used += len(line.encode("utf-8")) + 1
        if used > card_bytes:
            break
        mentions.append(line)

    while True:
        out = masked("\n".join([
            f"Card: compact v1 card_bytes={card_bytes} "
            f"excerpt_bytes={excerpt_bytes}",
            f"Entity: {title}", f"Kind: {kind}", alias_line,
            f"Citations: {len(mentions)} of {total}", "Mentions:", *mentions,
            f"Last seen: {last_seen}",
            f"Expand: entity-card expand {entity_id}",
        ]) + "\n")
        if len(out.encode("utf-8")) <= card_bytes:
            return out, [r["mid"] for r in selected[:len(mentions)]]
        if not mentions:
            raise ValueError(
                f"card header for entity {entity_id} does not fit in "
                f"{card_bytes} bytes; raise --card-bytes")
        mentions.pop()


def build_entity_card_text(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    min_mentions: int,
    top_n: int,
    compact: tuple[int, int] | None = None,
) -> tuple[str, list[str], str] | None:
    """Deterministically render entity_id's card.

    PR #385 review fixed-in-passing (RB-05/RB-06, 2026-10-18): the two knob
    bounds are validated HERE as well — ``min_mentions >= 1`` and
    ``top_n >= 1`` raise ValueError. The config path (card_config_from_env)
    already guarantees both, but a direct library caller bypassing it must
    not reach the selection SQL with a zero/negative bound (a ``top_n`` of 0
    would render a card with zero mentions and zero provenance rows).

    Selects live NON-card rows (superseded_at IS NULL; a row with a
    non-empty valid_until is NOT live) linked to entity_id across ALL
    namespaces, orders them confidence DESC (NULL confidence reads as 0.0),
    ingestion_ts DESC, memory id ASC, returns None when the live count is
    below min_mentions (inclusive), and renders the first top_n rows.

    Rendering (UTF-8, LF-terminated), fixed field order::

        Entity: <canonical_name>
        Kind: <kind>
        Aliases: <alias_norm_1>, <alias_norm_2>
        Mentions:
        - score=<six decimals> last_seen=<ts> id=<id> source_ref=<ref> text=<single-line>
        Last seen: <max ingestion_ts over EVERY live non-card source row>
        Sources:
        - <memory_id>

    Aliases are the lexicographically sorted alias_norm values. Mention
    content replaces CR, LF, and every whitespace run with one ASCII space,
    then strips. Returns ``(text, selected_memory_ids_in_render_order,
    taint)`` where ``taint`` is the WORST-OF taint over the SELECTED source
    rows (PR #385 review F-8/PRR-008: max TAINT_RANK; a NULL/empty row taint
    reads as its schema default trusted_internal, an unknown value degrades
    fail-closed to the worst rank) — the card's aggregated content is only
    as trustworthy as its least-trustworthy contributor, so an
    ``untrusted_web`` mention makes the card itself untrusted and the
    passive untrusted fence withholds the card exactly as it withholds the
    source row it aggregates.
    """
    if min_mentions < 1:
        raise ValueError(
            f"min_mentions must be >= 1 (got {min_mentions!r}); refusing to "
            "build an entity card with an invalid threshold")
    if top_n < 1:
        raise ValueError(
            f"top_n must be >= 1 (got {top_n!r}); refusing to build an "
            "entity card with an invalid provenance cap")
    ent = conn.execute(
        "SELECT kind, canonical_name FROM entity WHERE id=?", (entity_id,)
    ).fetchone()
    if ent is None:
        return None
    rows = conn.execute(
        "SELECT m.id AS mid, m.content AS content, m.source_ref AS ref, "
        "COALESCE(m.confidence, 0.0) AS conf, m.ingestion_ts AS ts, "
        "m.taint AS taint, m.namespace AS ns "
        "FROM memory m JOIN memory_entity me ON me.memory_id = m.id "
        "WHERE me.entity_id = ? AND m.type != 'entity_card' "
        "AND m.superseded_at IS NULL "
        "AND (m.valid_until IS NULL OR m.valid_until = '') "
        + _CARD_SOURCE_ORDER,
        (entity_id,),
    ).fetchall()
    if len(rows) < min_mentions:
        return None
    aliases = [r[0] for r in conn.execute(
        "SELECT alias_norm FROM entity_alias WHERE entity_id=? "
        "ORDER BY alias_norm",
        (entity_id,),
    ).fetchall()]
    selected = rows[:top_n]
    # F-8: worst-of over the SELECTED rows only — the rendered Mentions/
    # Sources lines are exactly the selected set, so the taint floor covers
    # precisely the content the card aggregates (an unselected row's text is
    # absent from the card). The floor starts at the card's own
    # signal-derived default (signal=none -> untrusted_tool, the writer's
    # _default_taint_for_signal law), so a clean store's card keeps its
    # pre-F-8 taint byte-identically and an untrusted_web mention (rank 2)
    # dominates it. NULL/empty row taint reads trusted_internal (the schema
    # default); worse_taint keeps an unknown value fail-closed at the worst
    # rank.
    taint = "untrusted_tool"
    for r in selected:
        taint = worse_taint(taint, r["taint"] or "trusted_internal")
    identities = [ent["canonical_name"]] + aliases
    mask_values = [v for v in identities if v and _is_credential_shaped(v)]
    if compact is not None:
        text, cited = _render_compact_card(
            entity_id=entity_id, name=ent["canonical_name"], kind=ent["kind"],
            aliases=aliases, selected=selected, total=len(rows),
            last_seen=max(r["ts"] for r in rows), mask_values=mask_values,
            budgets=compact)
        return text, cited, taint
    lines = [
        f"Entity: {ent['canonical_name']}",
        f"Kind: {ent['kind']}",
        "Aliases: " + ", ".join(aliases),
        "Mentions:",
    ]
    lines.extend(_card_mention_line(r) for r in selected)
    # [R9] Last seen spans EVERY live non-card source row linked to the
    # entity — all of them, not only the selected top_n.
    lines.append("Last seen: " + max(r["ts"] for r in rows))
    lines.append("Sources:")
    lines.extend(f"- {r['mid']}" for r in selected)
    # Issue #459: the card's STORED content must never carry a raw
    # credential-shaped identity value. Layer 1 replaces every
    # fold-equivalent occurrence of a credential-shaped canonical name or
    # alias (the header renders them verbatim today, and mention
    # text=/source_ref= lines can repeat them in any casing or
    # fullwidth/Cf variant); layer 2 runs the shared token pass over the
    # remaining text for non-identity credential shapes. Benign cards are
    # byte-identical (no identity value is credential-shaped and no token
    # masks, so both layers no-op). Raises _DisplayRedactionUnavailable
    # out (fail closed) — the card CLI and the organize planner refuse
    # rather than compose raw identity bytes.
    text = _mask_card_identity_text("\n".join(lines) + "\n", mask_values)
    return text, [r["mid"] for r in selected], taint


# Issue #179: the card row's explicit confidence. A signal=none row inherits
# SIGNAL_CONFIDENCE["none"] (0.2), which sits BELOW the recall CONFIDENCE_FLOOR
# (0.25) — an implicit-confidence card would be invisible to floor-filtered
# recall and the entity arm could never surface it. The summary precedent
# (organize.SUMMARY_CONFIDENCE): high enough to be recallable anywhere, low
# enough to never outrank the grounded rows it aggregates.
ENTITY_CARD_CONFIDENCE = 0.5


class EntityCardSnapshotStale(StalePreparedEmbedding):
    """The source rows changed while a card's write embedding was prepared."""


def refresh_entity_card(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    content: str,
    taint: str | None = None,
    now: str | None = None,
    _prepared_embedding=None,
    _source_config: tuple[int, int] | None = None,
    _require_absent: bool = False,
) -> tuple[str, bool]:
    """Create or replace entity_id's card; returns (card_id, changed).

    Runs INSIDE the caller's writer transaction (starts one only when the
    caller holds none). ``now`` defaults to ``schema.now_iso()`` — the
    writer clock NEVER reads ZMEM_TEST_NOW (that seam is recall-only, the
    #178 lesson); tests pass ``now="2026-09-10T00:00:00Z"``.

    - Identical content bytes AND matching watermark -> ``(existing_id,
      False)`` with NO SQL write (SHA-256 no-op detection). PR #385 review
      fixed-in-passing WD-08: the no-op path first verifies the card's
      DIRECT entity link still exists and repairs it (INSERT OR IGNORE) if
      missing before returning — a no-op must never leave the card
      unlinkable from the entity arm. PR #385 review F-6/PRR-004: the
      PRE-lock read is only that fast path; the authoritative liveness
      decision is a RE-READ inside the BEGIN IMMEDIATE (after the write
      lock is held), so a card committed by a concurrent writer between
      plan and apply is superseded, never duplicated into two live cards.
    - Otherwise: tombstone the live card (superseded_at AND valid_until both
      set — the old row stays queryable history with a non-empty
      valid_until), insert the replacement via add_memory with
      type_=entity_card, source_ref=card:<entity_id>, signal="none",
      update_of=<old_id>, force_append=True, capture_mode="manual" (the
      pinned manual mode keeps the watermark tag from being dropped by
      auto-mode redaction), and link the new row DIRECTLY to entity_id.
    - Any failure raises and rolls back the WHOLE transaction.

    ``taint`` (PR #385 review F-8/PRR-008) is the caller-passed worst-of
    source taint (build_entity_card_text computes it over the selected
    rows); add_memory validates it. The card's aggregated content is only
    as trustworthy as its least-trustworthy contributor.

    (PR #385 review fixed-in-passing RB-08: the former ``source_ids``
    parameter was dead — the provenance set is already rendered into the
    content's fixed ``Sources:`` lines by build_entity_card_text — and has
    been removed; callers that minted it from the same build no longer
    pass it.)
    """
    # Imported here (not at module scope) because write.py imports this
    # module's link helpers — a top-level import would be circular.
    from storelib.write import add_memory, prepare_add_embedding, supersede_memory

    ts = now if now is not None else now_iso()
    watermark = card_watermark_tag(content)
    # F-6 fast path ONLY: a pre-lock read may short-circuit the SHA no-op
    # without taking the write lock; every other decision is re-made on the
    # post-lock re-read below.
    live = live_card_row(conn, entity_id)
    staged_noop = bool(_source_config and live is not None
                       and card_matches_content(live, content))
    if live is not None and card_matches_content(live, content) and not _source_config:
        _ensure_direct_card_link(conn, live["id"], entity_id)
        return live["id"], False

    if _prepared_embedding is None and not staged_noop:
        if conn.in_transaction:
            raise RuntimeError(
                "entity-card refresh inside a caller-owned transaction "
                "requires a prepared embedding staged before that transaction"
            )
        _prepared_embedding = prepare_add_embedding(
            conn,
            content=content,
            source_ref=card_source_ref(entity_id),
            tags=watermark,
            capture_mode="manual",
        )

    started_tx = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True
        if _source_config is not None:
            current = build_entity_card_text(
                conn, entity_id=entity_id,
                min_mentions=_source_config[0], top_n=_source_config[1],
                compact=card_compact_budgets(content),
            )
            if current is None or current[0] != content or current[2] != taint:
                raise EntityCardSnapshotStale(
                    f"entity card source changed while preparing entity {entity_id}; retry"
                )
        # F-6: the AUTHORITATIVE read. Between the pre-lock read above and
        # this BEGIN IMMEDIATE a concurrent writer (another entity-card CLI
        # under the shared consolidate lock, or a cadence sweep) may have
        # committed its own card for this entity — deciding old_id on the
        # stale pre-lock row would leave that card live alongside the
        # replacement (the executed duplicate-live-card probe).
        live = live_card_row(conn, entity_id)
        if _require_absent and live is not None:
            raise ValueError(
                f"entity {entity_id} already has a live card ({live['id']}); "
                "build refuses a duplicate (use refresh)"
            )
        if live is not None and card_matches_content(live, content):
            # Byte-identical under the lock: a no-op after all. The empty
            # transaction commits (nothing was written); WD-08 repairs the
            # direct link first.
            _ensure_direct_card_link(conn, live["id"], entity_id)
            if started_tx:
                _commit(conn)
            return live["id"], False
        if staged_noop:
            # A card that matched before the lock changed before the source
            # snapshot could be checked. This attempt has no prepared vector;
            # let the caller rebuild and stage a fresh one before retrying.
            raise EntityCardSnapshotStale(
                f"entity card changed while validating entity {entity_id}; retry"
            )
        old_id = live["id"] if live is not None else None
        if old_id is not None:
            supersede_memory(conn, old_id, "entity_card_refresh", at=ts)
        new_id = add_memory(
            conn,
            namespace=GLOBAL_NAMESPACE,
            type_="entity_card",
            content=content,
            tags=watermark,
            source_ref=card_source_ref(entity_id),
            signal="none",
            confidence=ENTITY_CARD_CONFIDENCE,
            capture_mode="manual",
            update_of=old_id,
            force_append=True,
            taint=taint,
            # The watermark is a structural marker like a summary's tags —
            # never evolve it onto neighbor rows (the organize-summary
            # precedent).
            link_attr_propagate=False,
            now=ts,
            _prepared_embedding=_prepared_embedding,
        )
        # Direct provenance link: the card's ONLY entity link is the entity
        # it summarizes. add_memory's deterministic extractor ran over the
        # card text (which yields nothing) and the reserved watermark tag
        # (whose token shape would otherwise mint a fresh garbage entity on
        # every content change) — drop the extractor's links for this row
        # and any entity they minted that is now linkless, then link the
        # row directly.
        auto_eids = [r[0] for r in conn.execute(
            "SELECT entity_id FROM memory_entity "
            "WHERE memory_id=? AND entity_id<>?",
            (new_id, entity_id),
        ).fetchall()]
        if auto_eids:
            conn.execute(
                "DELETE FROM memory_entity WHERE memory_id=? AND entity_id<>?",
                (new_id, entity_id),
            )
            aph = ",".join("?" * len(auto_eids))
            orphans = [r[0] for r in conn.execute(
                f"SELECT id FROM entity WHERE id IN ({aph}) AND NOT EXISTS "
                "(SELECT 1 FROM memory_entity me WHERE me.entity_id = entity.id)",
                auto_eids,
            ).fetchall()]
            for eid in orphans:
                conn.execute(
                    "DELETE FROM entity_alias WHERE entity_id=?", (eid,))
                conn.execute("DELETE FROM entity WHERE id=?", (eid,))
                _store_generation.bump_mutation_generation(conn)  # issue #474 census
        conn.execute(
            "INSERT OR IGNORE INTO memory_entity(memory_id, entity_id, role) "
            "VALUES (?,?,?)",
            (new_id, entity_id, ENTITY_ROLE_DEFAULT),
        )
        if started_tx:
            _commit(conn)
        return new_id, True
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise


def _ensure_direct_card_link(
    conn: sqlite3.Connection, card_id: str, entity_id: str
) -> None:
    """WD-08 (PR #385 review, fixed-in-passing): the SHA no-op path must not
    return a card whose direct entity link has gone missing (a store-level
    repair or a hand-edit could have dropped it — the recall suppression
    resolves cards by the DIRECT link, so an unlinkable card would render
    unsuppressed). Re-insert the link when absent; INSERT OR IGNORE keeps an
    existing link untouched. On the pre-lock fast path no transaction is
    open, so the repair commits its own tiny transaction; inside a caller's
    open transaction the insert joins it."""
    started = not conn.in_transaction
    conn.execute(
        "INSERT OR IGNORE INTO memory_entity(memory_id, entity_id, role) "
        "VALUES (?,?,?)",
        (card_id, entity_id, ENTITY_ROLE_DEFAULT),
    )
    if started and conn.in_transaction:
        conn.commit()


def resolve_entity(conn: sqlite3.Connection, spec: str) -> str:
    """Resolve an entity ID or canonical name to exactly one entity id.

    Exact entity id first; then exact canonical name. Zero matches and
    multiple canonical-name matches raise ValueError (the CLI maps them to
    exit 2 before any write).
    """
    row = conn.execute("SELECT id FROM entity WHERE id=?", (spec,)).fetchone()
    if row is not None:
        return row[0]
    rows = conn.execute(
        "SELECT id FROM entity WHERE canonical_name=? ORDER BY id", (spec,)
    ).fetchall()
    if len(rows) == 1:
        return rows[0][0]
    if not rows:
        raise ValueError(
            f"no entity with id or canonical name {spec!r}")
    raise ValueError(
        f"canonical name {spec!r} matches {len(rows)} entities "
        f"({', '.join(r[0] for r in rows)}); pass the entity ID")


def cmd_entity_card(
    conn: sqlite3.Connection, *, action: str, entity: str,
    compact: tuple[int, int] | None = None, legacy: bool = False,
) -> dict[str, object]:
    """`store.py entity-card build|refresh ENTITY` (issue #179).

    Both actions resolve configuration (card_config_from_env) and the
    entity (id first, then canonical name) BEFORE any write — an invalid
    configuration or an unresolvable/ambiguous entity raises ValueError and
    the CLI exits 2 with the store bytes unchanged. One ``now_iso()`` clock
    is resolved per command and passed to every write (WD-10, PR #385
    review fixed-in-passing: the below-threshold tombstone and any card
    refresh share a single timestamp instead of straddling two internal
    ``now_iso()`` reads). Returns the result object with the EXACT key
    order ``result, id, entity_id, source_ref, warnings`` (id/source_ref
    are None for ``no_card``).
    """
    min_mentions, top_n = card_config_from_env()
    entity_id = resolve_entity(conn, entity)
    ts = now_iso()
    live = live_card_row(conn, entity_id)
    # A card keeps its format unless --compact or --legacy says otherwise.
    if compact is None and not legacy and live is not None:
        compact = card_compact_budgets(live["content"])
    built = build_entity_card_text(
        conn, entity_id=entity_id, min_mentions=min_mentions, top_n=top_n,
        compact=compact)
    warnings: list = []
    ref = card_source_ref(entity_id)
    if action == "build":
        if live is not None:
            raise ValueError(
                f"entity {entity_id} already has a live card ({live['id']}); "
                "build refuses a duplicate (use refresh)")
        if built is None:
            return {"result": "no_card", "id": None, "entity_id": entity_id,
                    "source_ref": None, "warnings": warnings}
        content, _source_ids, taint = built
        new_id, _changed = refresh_entity_card(
            conn, entity_id=entity_id, content=content, taint=taint, now=ts,
            _source_config=(min_mentions, top_n), _require_absent=True)
        return {"result": "created", "id": new_id, "entity_id": entity_id,
                "source_ref": ref, "warnings": warnings}
    if action == "refresh":
        if built is None:
            if live is not None:
                # Below-threshold refresh tombstones the previously live
                # card, then reports no_card. Recheck the threshold and card
                # under the write lock so a concurrent qualifying source
                # write cannot leave a newly valid entity without its card.
                from storelib.write import supersede_memory
                started_tx = False
                try:
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                        started_tx = True
                    if build_entity_card_text(
                            conn, entity_id=entity_id,
                            min_mentions=min_mentions, top_n=top_n) is not None:
                        raise EntityCardSnapshotStale(
                            f"entity card sources changed while refreshing "
                            f"entity {entity_id}; retry"
                        )
                    live_now = live_card_row(conn, entity_id)
                    if live_now is not None:
                        supersede_memory(
                            conn, live_now["id"],
                            "entity_card_below_threshold", at=ts)
                    if started_tx:
                        _commit(conn)
                except Exception:
                    if started_tx and conn.in_transaction:
                        conn.rollback()
                    raise
            return {"result": "no_card", "id": None, "entity_id": entity_id,
                    "source_ref": None, "warnings": warnings}
        content, _source_ids, taint = built
        new_id, changed = refresh_entity_card(
            conn, entity_id=entity_id, content=content, taint=taint, now=ts,
            _source_config=(min_mentions, top_n))
        if not changed:
            result = "unchanged"
        elif live is not None:
            result = "updated"
        else:
            result = "created"
        return {"result": result, "id": new_id, "entity_id": entity_id,
                "source_ref": ref, "warnings": warnings}
    raise ValueError(
        f"unknown entity-card action {action!r} (expected build or refresh)")


def _expand_citation(conn: sqlite3.Connection, entity_id: str, citation: str,
                     include_historical: bool, mask_values: list) -> dict:
    memory_id, _, rev = citation.rpartition("@")
    if not memory_id or not _CARD_CITATION_REV_RE.fullmatch(rev):
        raise ValueError(f"not a card citation (<id>@<rev>): {citation!r}")
    result = {"citation": citation, "id": memory_id}

    def unavailable(reason):
        return {**result, "status": "unavailable", "reason": reason}

    row = conn.execute(
        "SELECT namespace, content, source_ref, taint, superseded_at, "
        "valid_until FROM memory WHERE id=? AND type != 'entity_card'",
        (memory_id,)).fetchone()
    if row is None:
        return unavailable("missing")
    if card_citation(memory_id, row["namespace"], row["content"] or "") != citation:
        return unavailable("changed")
    if conn.execute(
            "SELECT 1 FROM memory_entity WHERE memory_id=? AND entity_id=?",
            (memory_id, entity_id)).fetchone() is None:
        return unavailable("moved")
    retired = bool(row["superseded_at"] or row["valid_until"])
    if retired and not include_historical:
        return unavailable("retired")
    result.update(
        status="historical" if retired else "current",
        namespace=row["namespace"], taint=row["taint"],
        source_ref=_mask_card_identity_text(row["source_ref"] or "", mask_values),
        content=_mask_card_identity_text(row["content"] or "", mask_values))
    if retired:
        result.update(superseded_at=row["superseded_at"],
                      valid_until=row["valid_until"])
    return result


def entity_card_expand(
    conn: sqlite3.Connection, *, entity: str, citations: list[str],
    include_historical: bool = False,
) -> dict:
    """Resolve card citations; with none, list every live source and alias.

    Read-only. A source that was retired, edited, moved or deleted is marked
    unavailable and its text is not returned. Retired text is returned only
    with ``include_historical`` and only at the cited revision.
    """
    conn.execute("BEGIN")
    try:
        # A merged-away entity keeps its card: resolve its citations as moved.
        known = conn.execute(
            "SELECT 1 FROM entity WHERE id=? OR canonical_name=?",
            (entity, entity)).fetchone()
        entity_id = resolve_entity(conn, entity) if known else entity
        names = [r[0] for r in conn.execute(
            "SELECT canonical_name FROM entity WHERE id=?", (entity_id,))]
        aliases = [r[0] for r in conn.execute(
            "SELECT alias_norm FROM entity_alias WHERE entity_id=? "
            "ORDER BY alias_norm", (entity_id,))]
        live = live_card_row(conn, entity_id)
        if not known and live is None:
            raise ValueError(f"no entity with id or canonical name {entity!r}")
        header = _card_header_identities(live["content"]) if live else []
        mask_values = [v for v in names + aliases + header
                       if v and _is_credential_shaped(v)]
        reply: dict = {"entity_id": entity_id, "alias_count": len(aliases)}
        if citations:
            reply["citations"] = [
                _expand_citation(conn, entity_id, citation,
                                 include_historical, mask_values)
                for citation in citations]
        else:
            reply["aliases"] = [_mask_entity_display(a) for a in aliases]
            reply["citations"] = [
                {"citation": card_citation(r["id"], r["namespace"],
                                           r["content"] or ""),
                 "id": r["id"], "status": "current"}
                for r in conn.execute(
                    "SELECT m.id, m.namespace, m.content FROM memory m "
                    "JOIN memory_entity me ON me.memory_id = m.id "
                    "WHERE me.entity_id = ? AND m.type != 'entity_card' "
                    "AND m.superseded_at IS NULL "
                    "AND (m.valid_until IS NULL OR m.valid_until = '') "
                    + _CARD_SOURCE_ORDER, (entity_id,))]
        return reply
    finally:
        conn.rollback()


def entity_card_rebuild(
    conn: sqlite3.Connection, *, compact: tuple[int, int] | None,
    confirm: bool = False, kind: str | None = None, limit: int | None = None,
    cursor: str | None = None,
) -> dict:
    """Preview or apply one catalog page of live-card re-rendering.

    ``compact`` None renders the legacy format. Pages and cursors are those
    of ``entity_list_page``. Card writes normally leave the catalog revision
    alone, but the orphan cleanup in ``refresh_entity_card`` can delete an
    entity that had no links; the next cursor use then reports stale_cursor.
    Each card is replaced in its own transaction (the old row stays as
    history), so rerunning an interrupted page finishes it. Entities with no
    live card are skipped: a rebuild never creates or removes one.
    """
    min_mentions, top_n = card_config_from_env()

    def rebuild_one(entity_id: str) -> dict:
        item: dict = {"entity_id": entity_id, "action": "skipped"}
        live = live_card_row(conn, entity_id)
        if live is None:
            return {**item, "reason": "no_card"}
        try:  # e.g. a header that no longer fits the card's byte budget
            built = build_entity_card_text(
                conn, entity_id=entity_id, min_mentions=min_mentions,
                top_n=top_n, compact=compact)
        except ValueError as exc:
            return {**item, "action": "failed", "reason": str(exc)}
        if built is None:
            return {**item, "reason": "below_threshold"}
        content, cited, taint = built
        item.update(action="rebuild", card_id=live["id"],
                    bytes=len(content.encode("utf-8")), citations=len(cited))
        if card_matches_content(live, content):
            item["action"] = "unchanged"
        elif confirm:
            try:
                item["card_id"], _changed = refresh_entity_card(
                    conn, entity_id=entity_id, content=content, taint=taint,
                    _source_config=(min_mentions, top_n))
                item["action"] = "rebuilt"
            # e.g. legacy text over the size limit, or no embedding
            except (ValueError, VectorPreparationUnavailable) as exc:
                item.update(action="failed", reason=str(exc))
        return item

    def rebuild_page() -> dict:
        page = entity_list_page(
            conn, kind=kind, fields="id", limit=limit, cursor=cursor,
            max_response_bytes=1048576)
        return {
            "target": "compact" if compact else "legacy",
            "confirmed": confirm,
            "results": [rebuild_one(row["id"]) for row in page["results"]],
            "revision": page["revision"],
            "omitted_count": page["omitted_count"],
            "next_cursor": page["next_cursor"],
        }

    if confirm:
        return rebuild_page()
    conn.execute("BEGIN")
    try:
        return rebuild_page()
    finally:
        conn.rollback()


def cmd_entity_card_rebuild(conn: sqlite3.Connection, **request) -> tuple[int, bool]:
    """Print one rebuild page. Returns (exit code, whether a card was written)."""
    try:
        with contextlib.redirect_stdout(sys.stderr):
            reply = entity_card_rebuild(conn, **request)
    except response_budget.BudgetError as exc:
        print(json.dumps(exc.as_dict(), separators=(",", ":")))
        return 2, False
    print(json.dumps(reply))
    actions = {item["action"] for item in reply["results"]}
    failed = request.get("confirm") and "failed" in actions
    return (1 if failed else 0), "rebuilt" in actions
