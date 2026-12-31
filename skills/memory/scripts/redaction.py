"""Dependency-free secret-like text redaction shared by capture surfaces.

Single pattern source (issue #180): every capture-policy surface — the write
path, the evidence writer, hook filtering, the read-time credential classifier,
and the correction queue — imports its patterns from HERE and nowhere else.

Span semantics (issue #180): patterns in ``_VALUE_SPAN_PATTERNS`` carry capture
group 1 around the SECRET VALUE only, so redaction preserves the surrounding
command syntax (``sshpass -p [REDACTED_SECRET] ssh host``). Every other pattern
keeps the historical whole-match replacement. A value that is already the
redaction marker is detected but left byte-identical, which makes redaction
idempotent on its own output. Counts are DETECTION counts, including
already-placeholder hits, never byte-change counts.
"""

from __future__ import annotations

import base64
import binascii
import functools
import re
from urllib.parse import unquote


REDACTED_SECRET = "[REDACTED_SECRET]"

# Key=value credential shapes. The keyword prefix is deliberately UNANCHORED
# (no ``\b``): compound key names such as ``DB_PASSWORD=…`` / ``my_api_key=…``
# matched the pre-#180 pattern and must keep matching (plan-review round 2
# rejected a ``\b``-anchored rewrite for silently narrowing this detector).
# Group 1 captures the VALUE span for value-only replacement.
#
# Boundary convention (issue #523): Python's ``\b`` is Unicode-aware, so a
# non-ASCII letter (é, ö, …) glued to a token end removes the boundary and the
# secret survives redaction on decoded-Unicode text. The distinctive token
# shapes below use explicit ASCII word-char lookarounds
# (``(?<![A-Za-z0-9_])`` / ``(?![A-Za-z0-9_])``) instead: identical to ``\b``
# for every ASCII neighbour (verified over 232,974 ASCII contexts), correct
# under non-ASCII adjacency, and parity with ECMAScript's ASCII-only ``\b``
# (opencode-plugin/index.mjs). Known gap, pinned by tests: under IGNORECASE
# the ASCII classes case-fold to also match U+0130/U+0131/U+017F/U+212A-class
# codepoints, so e.g. a U+212A-prefixed Bearer token still slips. The generic
# base64/hex patterns below deliberately KEEP ``\b`` — widening their
# boundaries would redact benign SHAs adjacent to non-ASCII text (issue #502
# over-redaction direction).
_BASIC_SCANNER_SOURCE = (
    r"(?i:(?<![A-Za-z0-9_])Basic)\s+[A-Za-z0-9._+/=~-]{4,}(?![A-Za-z0-9._+/=~-])"
)


def _basic_value_is_credential(value: str) -> bool:
    """RFC 7617 Basic credentials encode ``user-id : password`` — the decoded
    bytes MUST contain the colon separator (issue #502, final-critic fix).
    A value that is not valid base64 or decodes to colon-free bytes is not a
    Basic credential: prose words (idea, auth, workflow, password) and
    colon-free junk all survive, while EVERY shape whose decode contains the
    colon (mixed, all-uppercase, digit-bearing, pure-lowercase) redacts.
    """
    cleaned = value.replace("-", "+").replace("_", "/")
    cleaned = re.sub(r"[^A-Za-z0-9+/=]", "", cleaned)
    padded = cleaned + "=" * (-len(cleaned) % 4)
    try:
        raw = base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError):
        return False
    return b"\x3a" in raw


class _BasicCredentialScannerPattern:
    """Duck-typed pattern (like the #535 URL credential scanner) that yields
    only matches whose value is a real RFC 7617 Basic credential — the
    protocol-true decode test replaces the r5-r7 case/length filters, whose
    over-redaction withheld stored memories and rejected knowledge documents
    (final-critic fix). ``search``/``finditer``/``pattern`` serve every
    registry consumer; the match protocol serves the whole-match redaction
    loop."""

    pattern = _BASIC_SCANNER_SOURCE

    def __init__(self):
        self._broad = re.compile(_BASIC_SCANNER_SOURCE)

    def _yield_credential_matches(self, text):
        for match in self._broad.finditer(text or ""):
            parts = match.group(0).split(None, 1)
            if len(parts) == 2 and _basic_value_is_credential(parts[1]):
                yield match

    def finditer(self, text):
        return self._yield_credential_matches(text)

    def search(self, text):
        for match in self._yield_credential_matches(text):
            return match
        return None


_BASIC_CREDENTIAL_SCANNER = _BasicCredentialScannerPattern()
_BARE_PASS_VALUE_SPAN_PATTERN = re.compile(
    r"(?i)(?:\A|(?<=[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]))"
    r"[ \t]*pass[ \t]*[:=][ \t]*(\S{8,})"
)

KEYVALUE_VALUE_SPAN_PATTERN = re.compile(
    r"(?i)(?:api[_-]?key|secret|token|password|passwd|pwd|(?<=[_-])pass|private[_-]?key)\s*[:=]\s*(\S{8,})")

# A JSON member ("password": "value"), also inside a JSON string, where each
# quote has a backslash (issue #758). The closing quote is not required, because
# a captured text can be cut. A value that is only the marker does not match, so
# a row that was masked in another way stays visible in recall.
# The rules start at the quote after the key, because every row is checked at
# recall: the search then goes from quote to quote.
_JSON_KEYS = ("apikey", "api[_-]key", "secret", "token", "password", "passwd",
              "pwd", '["_-]pass', "privatekey", "private[_-]key")
_NOT_MASKED = r"(?!\[REDACTED_SECRET\](?:[\"\\]|$))"
_JSON_VALUE_SPAN_PATTERNS = (
    re.compile('(?i)"(?:' + "|".join('(?<=%s")' % key for key in _JSON_KEYS)
               + r')\s*:\s*"' + _NOT_MASKED
               + r'(?=(?:[^"\\\r\n]|\\.){8})'
               r'((?:[^"\\\r\n]*+\\.)*+[^"\\\r\n]*+)'),
    re.compile(r'(?i)\\"(?:'
               + "|".join(r'(?<=%s\\")' % key for key in _JSON_KEYS)
               + r')\s*:\s*\\"' + _NOT_MASKED
               + r'(?=(?:[^"\\\r\n]|\\\\\\?.){8})'
               r'((?:[^"\\\r\n]*+\\\\\\?+.)*+[^"\\\r\n]*+)'))

# Tokens with a start of their own, without the boundary before them: the lists
# below add it for a text, for a namespace and after a terminal code. No shape
# may hold a capture group.
_TOKEN_SHAPES = (
    r"gh[pousr]_[A-Za-z0-9]{36,}(?![A-Za-z0-9_])",
    r"github_pat_[A-Za-z0-9_]{20,}(?![A-Za-z0-9_])",
    r"xox[abprs]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9-])",
    # These token alphabets include ``-``.  A trailing word boundary therefore
    # cannot consume a terminal hyphen (and the generic form can fail to match
    # altogether); use the same alphabet-boundary convention as Bearer below.
    r"sk-ant-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])",
    r"sk-proj-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])",
    r"sk-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])",
    r"AKIA[0-9A-Z]{16}(?![A-Za-z0-9_])",
    r"AIza[0-9A-Za-z_\-]{35}(?![0-9A-Za-z_\-])",
)
_MORE_TOKEN_SHAPES = (
    # Issue #758. The length floors keep ordinary names such as npm_scripts,
    # hf_datasets and xapp-2-frontend, and a glpat- value of only small letters
    # is a name too.
    r"glpat-(?=[a-z_-]{0,63}[A-Z0-9])[A-Za-z0-9_-]{20,}(?:\.[0-9a-z]{2}\.[0-9a-z]{9})?",
    r"npm_[A-Za-z0-9]{36,}(?![A-Za-z0-9_])",
    r"ASIA[0-9A-Z]{16}(?![A-Za-z0-9_])",
    r"hf_[A-Za-z0-9]{30,}(?![A-Za-z0-9_])",
    r"[rs]k_live_[A-Za-z0-9]{16,}(?![A-Za-z0-9_])",
    r"xapp-[0-9]+-[A-Za-z0-9-]{40,}",
    r"SG\.[A-Za-z0-9_-]{16,32}\.[A-Za-z0-9_-]{32,64}(?![A-Za-z0-9_-])",
    r"pypi-[A-Za-z0-9_-]{50,}",
    r"do[opr]_v1_[A-Za-z0-9]{32,}(?![A-Za-z0-9_])",
    r"shp(?:at|ca|pa|ss)_[A-Za-z0-9]{32,}(?![A-Za-z0-9_])",
    r"ya29\.[A-Za-z0-9_-]{20,}",
    r"ATATT3x[A-Za-z0-9_=-]{20,}",
)
# The plain rule for a long run also hides text that a "/" joins to a token. A
# token rule comes first, so it has to take that text too. Not in the
# JavaScript ports, which do not have the plain rule.
_JOINED_RUN = r"(?:[+/][A-Za-z0-9+/]{19,}={0,2})?"


class _JwtPattern:
    """``eyJ<header and payload>.<signature>``, duck-typed like the scanners.

    As one regex the shape is quadratic on repeated ``-eyJ``. Here a run
    without a signature is consumed whole: a later ``eyJ`` in the same run has
    the same end, so it has no signature either.
    """

    pattern = r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]{40,}\.[A-Za-z0-9_-]{10,}"

    def __init__(self, before: str, flags: int = 0):
        self._run = re.compile(before + r"eyJ[A-Za-z0-9_-]{40,}"
                               r"(\.[A-Za-z0-9_-]{10,})?", flags)

    def finditer(self, text):
        return (match for match in self._run.finditer(text or "") if match[1])

    def search(self, text):
        return next(self.finditer(text), None)


_PEM_BEGIN_RE = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END (?:RSA |EC |OPENSSH |)PRIVATE KEY-----")
# One line of a key: base64 only, or a header of an encrypted key. The line
# break can be escaped text, and blank lines and quote marks can come before.
_PEM_LINE_RE = re.compile(
    r"(?:(?:\r\n|\r(?!\n)|\n|(?:\\+r)?\\+n)[ \t>|]*)+"
    r"(?:[A-Za-z0-9+/=]+|(?:Proc-Type|DEK-Info):[^\r\n\\\"']*)"
    r"[ \t]*(?=[\r\n\\\"'`<]|$)")
# Lines that were joined with spaces: long pieces, then the short last one.
_PEM_JOINED_RE = re.compile(
    r"(?:[ \t]*[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=]))+"
    r"(?:[ \t]+[A-Za-z0-9+/=]+(?![^\s\\\"'`<]))?")
_SPAN_RE = re.compile(r"[\s\S]+")


class _PemPattern:
    """A private key block, duck-typed like the scanners.

    Up to its END line, or without one up to the last line that can belong to
    the key (issue #758). As one regex a repeated BEGIN without END is
    quadratic, so a failed search for END is not done again.
    """

    pattern = (_PEM_BEGIN_RE.pattern + r"[\s\S]*?" + _PEM_END_RE.pattern)

    def finditer(self, text):
        text = text or ""
        ends = True
        begin = _PEM_BEGIN_RE.search(text)
        while begin:
            stop = begin.end()
            end = _PEM_END_RE.search(text, stop) if ends else None
            if end:
                stop = end.end()
            else:
                ends = False
                while piece := (_PEM_LINE_RE.match(text, stop)
                                or _PEM_JOINED_RE.match(text, stop)):
                    stop = piece.end()
            yield _SPAN_RE.match(text, begin.start(), stop)
            begin = _PEM_BEGIN_RE.search(text, stop)

    def search(self, text):
        return next(self.finditer(text), None)


# A token directly after a terminal code: the last letter of the code ("m" in
# ESC[31m, "K" in ESC[K) looks like a part of the word (issue #758). The code can
# be escaped text, and a colour can have lost its ESC. The letter of an escaped
# line break hides a token in the same way; after it a path such as
# C:\tsk-some-name is not a token. The code stays, group 1 is the token.
_AFTER_CODE_VALUE_SPAN_PATTERN = re.compile(
    r"(?:\[[0-9;:]{0,32}m"
    r"|(?:(?:\x1b|\\x1[bB]|\\u001[bB]|\\033|\\e)\[|\x9b)"
    r"[0-?]{0,32}[ -/]{0,4}[@-~]"
    r"|\\[nrt](?!sk-(?!ant-|proj-)[a-z]+-))"
    r"((?:" + "|".join(_TOKEN_SHAPES + _MORE_TOKEN_SHAPES + (
        r"eyJ[A-Za-z0-9_-]{40,}\.[A-Za-z0-9_-]{10,}",
        r"[Bb][Ee][Aa][Rr][Ee][Rr]\s+[A-Za-z0-9._+/~-]{16,}")) + r")"
    + _JOINED_RUN + ")")

SECRET_CREDENTIAL_PATTERNS = [
    # First, because a key=value rule would take the first word of a key block
    # and leave its body.
    _PemPattern(),
    *_JSON_VALUE_SPAN_PATTERNS,
    KEYVALUE_VALUE_SPAN_PATTERN,
    # A bare pass key is limited to a logical-line assignment. This closes
    # the residual bare-key shape without treating prose such as CI pass=
    # or all checks pass: as a credential label.
    _BARE_PASS_VALUE_SPAN_PATTERN,
    # Authorization headers occur in prompts, rendered fences, and operation
    # transcripts.  Keep this ahead of the generic token patterns so the whole
    # credential (rather than an arbitrary suffix) is replaced consistently.
    # The token alphabet contains several non-word characters.  A trailing
    # ``\b`` therefore backtracks before a terminal ``.``, ``_``, ``+``, ``/``,
    # ``~`` or ``-`` and leaks that character.  Require the next character to
    # be outside the credential alphabet so the greedy match consumes the
    # complete token while still respecting ordinary delimiters.
    re.compile(r"(?i)(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._+/~-]{16,}(?![A-Za-z0-9._+/~-])"),
    # RFC 7617 Basic scheme (issue #502, review 4.5 final-critic fix): ONE
    # decode-checked scanner rule. RFC 7617 Basic credentials encode
    # "user-id : password" — the decoded bytes MUST contain the colon
    # separator. A value that is not valid base64 or decodes to colon-free
    # bytes is NOT a Basic credential (prose words — idea, auth, workflow —
    # and colon-free junk all survive), so the rule closes the credential
    # class COMPLETELY (mixed, all-uppercase, digit-bearing AND
    # pure-lowercase shapes whose decode contains the colon) while
    # preserving ordinary prose, recall visibility, and knowledge documents.
    # This replaces the r5-r7 case/length filters, whose over-redaction the
    # final critic showed withheld stored memories and rejected knowledge
    # documents (the protocol-true decode test needs neither).
    # Duck-typed scanner like the #535 URL credential pattern; whole-match
    # semantics like Bearer; the alphabet-boundary convention is copied
    # verbatim.
    _BASIC_CREDENTIAL_SCANNER,
    *(re.compile(r"(?<![A-Za-z0-9_])" + shape) for shape in _TOKEN_SHAPES),
    # One pattern, because every row is checked at recall.
    re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(_MORE_TOKEN_SHAPES) + ")"
               + _JOINED_RUN),
    _JwtPattern(r"(?<![A-Za-z0-9_])"),
    _AFTER_CODE_VALUE_SPAN_PATTERN,
]
SECRET_GENERIC_PATTERNS = [
    re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"),
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
]

# Issue #502 identifier-context calibration: a generic-pattern match whose
# preceding text (same line, up to 48 chars back, stopping at any caller-
# supplied field-join boundary) labels the run as a verifiable identifier
# (release/commit/object checksum contexts) is EXEMPT from redaction — the
# value is shape-identical to a secret but verifiable, and destroying it is
# the data-loss half of #502. The fail-safe net stays: an UNLABELED run still
# redacts (frozen corpus entry `unlabeled-hex-run`). Credential/command/
# value-span patterns are NEVER exempted — a Bearer token after the word
# "release" still dies.
_GENERIC_PATTERNS = frozenset(SECRET_GENERIC_PATTERNS)
_IDENTIFIER_CONTEXT_RE = re.compile(
    r"(?i)(?:\b(?:release|commit|revision|object|blob|digest|tag|md5|sha1|sha256|sha512)\b\s*[:=]?"
    r"|\bbuild\s+id\b)\s*$"
)


# Posted-review F-001 (PR #544): the calibration exempts ONLY all-hex runs
# of exactly a hash length (32/40/64/128) — never base64-alphabet runs
# (``/`` and ``+`` never occur in a digest), never arbitrary-length hex. A
# credential word in the window also refuses the exemption (same vocabulary
# as the repair lane's gates).
_IDENTIFIER_HEX_LENGTHS = (32, 40, 64, 128)
_CREDENTIAL_WINDOW_RE = re.compile(
    r"(?i)\b(?:api[_\s-]*key|secret|token|password|passwd|pwd|pass"
    r"|private[_\s-]*key|bearer|credential|passphrase|auth|hmac"
    r"|signing|session|cookie"
    r"|(?:ssh|gpg|pgp|aes|master|encryption|decryption|access|cipher"
    r"|secret)[_\s-]*key)\b")


def _is_identifier_value_shape(value: str) -> bool:
    """True when the matched run is entirely hex AND exactly a digest
    length (posted-review F-001: a base64-alphabet run or an arbitrary-
    length hex run is never a verifiable identifier)."""
    return (len(value) in _IDENTIFIER_HEX_LENGTHS
            and re.fullmatch(r"[0-9a-fA-F]+", value) is not None)


def is_identifier_context_match(
    text: str, match_start: int, boundary: int | None = None,
) -> bool:
    """True when the text before ``match_start`` labels the run as a benign,
    verifiable identifier (issue #502 calibration).

    The window is the same-line text ending at ``match_start`` (at most 48
    chars back). ``boundary``, when given, is a field-join offset (the
    content|source_ref|tags join in ``write._check_secrets``): the window
    never crosses it, so an identifier keyword ending one field can never
    exempt a value in the next field. ``None`` (the redaction loop's single
    texts) imposes no join.
    """
    if match_start <= 0:
        return False
    window_start = max(0, match_start - 48)
    if boundary is not None:
        window_start = max(window_start, boundary)
    prefix = text[window_start:match_start]
    if "\n" in prefix:
        prefix = prefix[prefix.rfind("\n") + 1:]
    # ``search`` + the ``$`` anchor: the keyword may sit anywhere in the
    # window as long as only optional ``:/=`` and whitespace separate it from
    # the match start (``match`` would wrongly demand it at the window's
    # beginning — "Deployed release <sha>" has leading prose).
    if not _IDENTIFIER_CONTEXT_RE.search(prefix):
        return False
    # Posted-review F-001: the labeled value must BE a digest-shaped run.
    # Bounded: a copy of the rest of the text for each match is quadratic.
    value = (text[match_start:match_start + 160].split(None, 1) or [""])[0]
    if not _is_identifier_value_shape(value.rstrip(".,;)")):
        return False
    # A credential word in the window refuses the exemption (the label may
    # name the ALGORITHM of a secret — "webhook secret for the release <v>").
    if _CREDENTIAL_WINDOW_RE.search(prefix):
        return False
    return True

# Issue #180 command and URL credential shapes. Case-insensitivity is scoped
# with inline groups to the COMMAND NAME / URL SYNTAX only — option letters
# stay case-sensitive so ``sudo -s`` (shell) never matches ``sudo -S``.
# NOTE (cubic round, stated honestly): for ssh and psql the lowercase ``-p``
# IS the port flag, so ``ssh -p2222`` IS over-redacted here — that is the
# issue #180 matrix's explicit contract (positive p06 ``ssh -ppw180F``),
# accepted as fail-safe over-redaction and disclosed in SKILL.md; the case
# scoping only guarantees ``-P``-shaped tokens never match. Group 1 captures
# the value span in every entry.
# Issue #535: the URL-scheme credential family is applied by a single-pass
# scanner, not a compiled regex. The pre-fix pattern (kept verbatim as the
# sentinel's display ``pattern`` so gate warnings stay byte-identical) was
# QUADRATIC on punctuated and scheme-chain input (12.3s for 'a.'*32768 at
# the 65,536-char capture cap): its unbounded scheme and password runs
# backtrack/scan O(n) per start position. No single compiled regex is both
# linear on chains and match-set-exact — a bounded password run fails open
# on long passwords, excluding ':' from the password class fails open on
# RFC-valid raw-colon passwords, and a class-mirroring run-start boundary
# loses '.https://'-family matches (plan-critic rounds 1-3, probe-verified).
# The scanner reproduces the regex's match decision EXACTLY (spans, outputs,
# detection counts, and the scoped-IGNORECASE Unicode folds — membership is
# delegated to the engine's own single-char patterns) and adds the memo a
# backtracking engine cannot express: a failed password scan proves no '@'
# exists before the next whitespace, so later attempts starting inside that
# region fail in O(1) — worst case one forward scan per whitespace-delimited
# region (linear; <=72ms worst observed at the cap vs 12.3s at base).
_URL_CREDENTIAL_PATTERN_SOURCE = (
    r"(?i:(?<![A-Za-z0-9_])[a-z][a-z0-9+.-]*://)[^\s:/@]+:([^\s@]+)@"
)
_URL_SCHEME_CHAR = re.compile(r"(?i)[a-z0-9+.-]")
_URL_LETTER = re.compile(r"(?i)[a-z]")
_URL_PREV = re.compile(r"(?i)[A-Za-z0-9_]")
_URL_USER_RUN = re.compile(r"[^\s:/@]+")
_URL_PW_RUN = re.compile(r"[^\s@]*")


class _URLCredentialMatch:
    """Match-protocol adapter for the URL credential scanner (``group``/
    ``span``/``start``/``end`` with the whole span = scheme start .. the
    terminating ``@`` exclusive-end, group 1 = the password span)."""

    __slots__ = ("_text", "_start", "_end", "_ps", "_pe")

    def __init__(self, text, start, end, ps, pe):
        self._text = text
        self._start = start
        self._end = end
        self._ps = ps
        self._pe = pe

    def group(self, group=0):
        if group == 0:
            return self._text[self._start:self._end]
        if group == 1:
            return self._text[self._ps:self._pe]
        raise IndexError("no such group")

    def span(self, group=0):
        if group == 0:
            return (self._start, self._end)
        if group == 1:
            return (self._ps, self._pe)
        raise IndexError("no such group")

    def start(self, group=0):
        return self.span(group)[0]

    def end(self, group=0):
        return self.span(group)[1]


class _URLCredentialScannerPattern:
    """Duck-typed pattern occupying the URL entry's registry slot. Every
    consumer that iterates the secret registries — the redaction loop's
    ``finditer`` + match protocol, write.py's capture gates and recall.py's
    classifiers via ``search`` + the sliceable ``pattern`` display string —
    gets scanner semantics at the exact sequence position, with no consumer
    changes (issue #535 plan-critic round 3: keeping the regex for the gates
    would preserve their quadratic DoS surface)."""

    pattern = _URL_CREDENTIAL_PATTERN_SOURCE

    def _matches(self, text):
        text = text or ""
        i = 0
        n = len(text)
        barrier = -1
        while True:
            q = text.find("://", i)
            if q < 0:
                break
            s = q
            while s > 0 and _URL_SCHEME_CHAR.fullmatch(text[s - 1]):
                s -= 1
            start = -1
            for pos in range(s, q):
                if (_URL_LETTER.fullmatch(text[pos])
                        and (pos == 0
                             or not _URL_PREV.fullmatch(text[pos - 1]))):
                    start = pos
                    break
            if start < 0:
                i = q + 3
                continue
            user = _URL_USER_RUN.match(text, q + 3)
            if user is None:
                i = q + 3
                continue
            colon = user.end()
            if colon >= n or text[colon] != ":":
                i = q + 3
                continue
            pw_start = colon + 1
            if pw_start < barrier:
                i = q + 3
                continue
            pw_end = _URL_PW_RUN.match(text, pw_start).end()
            if pw_end < n and text[pw_end] == "@" and pw_end > pw_start:
                yield (start, pw_end + 1, pw_start, pw_end)
                i = pw_end + 1
            else:
                if pw_end > barrier:
                    barrier = pw_end
                i = q + 3

    def finditer(self, text):
        for start, end, ps, pe in self._matches(text):
            yield _URLCredentialMatch(text, start, end, ps, pe)

    def search(self, text):
        for match in self.finditer(text):
            return match
        return None


_URL_CREDENTIAL_SCANNER = _URLCredentialScannerPattern()

SECRET_COMMAND_PATTERNS = [
    # sshpass -p <value> (standalone -p; any whitespace, incl. tabs)
    re.compile(r"(?i:(?<![A-Za-z0-9_])sshpass(?![A-Za-z0-9_]))\s+-p\s+(\S+)"),
    # --password=<value> (attached form only; spaced/dangling are not matches)
    re.compile(r"(?i:--password=)(\S+)"),
    # ssh/mysql/psql -p<value> (attached form only, exactly these commands;
    # over-redacts ports for ssh/psql per the issue matrix)
    re.compile(r"(?i:(?<![A-Za-z0-9_])(?:ssh|mysql|psql)(?![A-Za-z0-9_]))[ \t]+-p(\S+)"),
    # scheme://user:password@host — replace only the password (issue #535:
    # scanner sentinel, exact old match semantics, linear on adversarial
    # input; see _URLCredentialScannerPattern)
    _URL_CREDENTIAL_SCANNER,
]

# Refusal-only detector (issue #180): no safe value span exists — the password
# arrives on stdin, not in the text — so the capture policy refuses the whole
# row (reason ``unredactable_secret``). The pure-redaction path still
# whole-match-replaces it so evidence/hook consumers count and mask the shape.
SECRET_REFUSAL_PATTERNS = [
    re.compile(r"(?i:(?<![A-Za-z0-9_])sudo(?![A-Za-z0-9_]))\s+-S\b"),
]

SECRET_PATTERNS = (
    SECRET_CREDENTIAL_PATTERNS
    + SECRET_GENERIC_PATTERNS
    + SECRET_COMMAND_PATTERNS
    + SECRET_REFUSAL_PATTERNS
)

# The stable labels for the #180 shapes are the capture policy's refusal
# reasons (write.py: source_ref_secret_like / unredactable_secret /
# source_ref_unsafe_path) plus the shape names documented in SKILL.md's
# capture-policy table; no parallel label mapping is kept here.

# Identity membership: exactly the value-capturing patterns. A frozenset of
# pattern objects (re.Pattern hashes by identity) — never a "has group 1"
# heuristic, which would misfire on unrelated grouped patterns, and never a
# positional slice, which would silently flip span semantics when the
# credential list is reordered.
_VALUE_SPAN_PATTERNS = frozenset(
    (KEYVALUE_VALUE_SPAN_PATTERN, _BARE_PASS_VALUE_SPAN_PATTERN,
     _AFTER_CODE_VALUE_SPAN_PATTERN)
    + _JSON_VALUE_SPAN_PATTERNS
    + tuple(SECRET_COMMAND_PATTERNS))


def _value_span_replacement(match: "re.Match[str]") -> str:
    value = match.group(1)
    if value == REDACTED_SECRET:
        return match.group(0)
    start = match.start(1) - match.start(0)
    end = match.end(1) - match.start(0)
    return match.group(0)[:start] + REDACTED_SECRET + match.group(0)[end:]


def _redact_secret_like_text_with_positions(
    text: str,
    positions: list[int],
    exempt_values: frozenset[str] = frozenset(),
    patterns: list | None = None,
) -> tuple[str, int, list[int]]:
    """Redact with the canonical pattern sequence and map selected positions.

    ``positions`` is intentionally caller-bounded.  Scan needs at most its
    retained match positions, so it avoids allocating provenance for every
    character of an otherwise valid 8 MiB record.  A position inside a
    redacted value maps to the replacement marker's start; callers therefore
    never search a marker that might itself contain their literal.

    ``exempt_values`` (issue #502 repair durability) suppresses detection AND
    redaction for GENERIC-pattern matches whose text is an exact verified
    value — the repair lane's row-scoped exemption. Credential/command/
    value-span patterns are never exempted by it.
    """
    redacted = text or ""
    mapped = list(positions)
    count = 0
    for pattern in SECRET_PATTERNS if patterns is None else patterns:
        chunks: list[str] = []
        ordered = sorted(enumerate(mapped), key=lambda item: item[1])
        next_mapped = [0] * len(mapped)
        target_index = 0
        cursor = 0
        delta = 0
        for match in pattern.finditer(redacted):
            if (pattern in _GENERIC_PATTERNS
                    and (match.group(0) in exempt_values
                         or is_identifier_context_match(redacted, match.start()))):
                # Calibrated identifier or verified repair value: the match is
                # "not a secret" — the bytes pass through unchanged and the
                # detection count does not increase.
                replacement = match.group(0)
                counted = False
            else:
                replacement = (_value_span_replacement(match)
                               if pattern in _VALUE_SPAN_PATTERNS
                               else REDACTED_SECRET)
                counted = True
            while (target_index < len(ordered)
                   and ordered[target_index][1] < match.start()):
                index, position = ordered[target_index]
                next_mapped[index] = position + delta
                target_index += 1
            while (target_index < len(ordered)
                   and ordered[target_index][1] < match.end()):
                index, position = ordered[target_index]
                if replacement == match.group(0):
                    next_mapped[index] = position + delta
                elif pattern in _VALUE_SPAN_PATTERNS:
                    value_start, value_end = match.span(1)
                    replacement_start = match.start() + delta
                    if position < value_start:
                        next_mapped[index] = position + delta
                    elif position < value_end:
                        next_mapped[index] = replacement_start + (value_start - match.start())
                    else:
                        next_mapped[index] = (replacement_start + (value_start - match.start())
                                              + len(REDACTED_SECRET) + (position - value_end))
                else:
                    next_mapped[index] = match.start() + delta
                target_index += 1
            chunks.append(redacted[cursor:match.start()])
            chunks.append(replacement)
            cursor = match.end()
            delta += len(replacement) - (match.end() - match.start())
            if counted:
                count += 1
        while target_index < len(ordered):
            index, position = ordered[target_index]
            next_mapped[index] = position + delta
            target_index += 1
        if cursor:
            chunks.append(redacted[cursor:])
            redacted = "".join(chunks)
        mapped = next_mapped
    return redacted, count, mapped


def redact_secret_like_text(
    text: str, exempt_values: frozenset[str] = frozenset(),
) -> tuple[str, int]:
    """Replace secret-like VALUES with ``[REDACTED_SECRET]``.

    Value-span patterns rewrite only the captured value; everything else
    keeps the historical whole-match replacement. Returns
    ``(redacted_text, detection_count)``; the count includes matches whose
    value was already the marker (idempotent no-ops). ``exempt_values``
    (issue #502 repair durability) suppresses detection AND redaction for
    GENERIC-pattern matches whose text is an exact verified value; the
    default keeps every caller's behavior byte-identical.
    """
    redacted, count, _positions = _redact_secret_like_text_with_positions(
        text, [], exempt_values=exempt_values)
    return redacted, count


def redact_credentials(text: str) -> tuple[str, int]:
    """As ``redact_secret_like_text``, without the plain hex and base64 rules.

    For a text whose lines are joined later: a label such as "commit" on the
    line before a run counts only after the join (issue #758).
    """
    redacted, count, _positions = _redact_secret_like_text_with_positions(
        text, [], patterns=SECRET_CREDENTIAL_PATTERNS + SECRET_COMMAND_PATTERNS
        + SECRET_REFUSAL_PATTERNS)
    return redacted, count


def has_credential_shape(text: str) -> bool:
    """True for an explicit credential, command or URL password shape.

    The generic hex and base64 runs do not count, because an identifier (a
    namespace, a checksum) can have that shape.
    """
    return any(pattern.search(text or "") for pattern in
               SECRET_CREDENTIAL_PATTERNS + SECRET_COMMAND_PATTERNS
               + SECRET_REFUSAL_PATTERNS)


# host.py writes a namespace from a git remote or a folder in lower case, so
# the exact case of a token is gone (issue #698). These rules are for a
# namespace only: in text, "akia" and "eyj" need their real case. A "_" can
# stand before a token here ("x_ghp_"). In any case "asia" and 16 letters, or
# "glpat-" and some words, is an ordinary name, so that body needs a digit
# (issue #758).
_NAMESPACE_BEFORE = r"(?<![A-Za-z0-9])"


@functools.lru_cache(maxsize=None)
def _namespace_patterns() -> tuple:
    """Compiled at the first use: most processes check text only."""
    shapes = "|".join(_TOKEN_SHAPES + _MORE_TOKEN_SHAPES).replace(
        "ASIA", "ASIA(?=[0-9A-Z]{0,15}[0-9])").replace("[A-Z0-9])", "[0-9])")
    return (re.compile(_NAMESPACE_BEFORE + "(?:" + shapes + ")", re.IGNORECASE),
            _JwtPattern(_NAMESPACE_BEFORE, re.IGNORECASE),
            re.compile(_PEM_BEGIN_RE.pattern, re.IGNORECASE))


# A long token that one "/" splits. Only the shapes without "-" in their body.
_NAMESPACE_SPLIT_RE = re.compile(
    _NAMESPACE_BEFORE + r"(?:gh[pousr]|npm)_([A-Za-z0-9]{0,64})/([A-Za-z0-9]+)"
    r"(?![A-Za-z0-9_])", re.IGNORECASE)
# The words of _CREDENTIAL_WINDOW_RE as the end of a name part ("token/",
# "db_password/", "tokens/"), with the next part in group 1. "session" is left
# out: hosts name folders after a session ID.
_NAMESPACE_LABEL_RE = re.compile(
    r"(?i)(?<![^\W_])(?<!\.)(?:secret|password|passwd|pwd|pass|passphrase"
    r"|bearer|credential|auth|hmac|signing|cookie"
    r"|(?:(?:access|auth|api)[_-]?)?token"
    r"|(?:(?:api|private|ssh|gpg|pgp|aes|master|encryption|decryption|access"
    r"|cipher|secret)[_-]?)?key)s?[/:=]+(?=([^/:=]+))")
# A hex run of 32 or a base64 run of 40, also after other text ("v1-<run>").
_NAMESPACE_RUN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[0-9a-fA-F]{32,}(?![A-Za-z0-9])|[A-Za-z0-9+]{40,})")
_NAMESPACE_REST_RE = re.compile(r"[A-Za-z0-9+/_=-]+")
_UUID_RE = re.compile(
    r"(?i)(?<![0-9a-z])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-z])")
_HEX_RE = re.compile(r"[0-9a-fA-F]{7,}")
_DIGIT_CHANGE_RE = re.compile(
    r"(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])")


def _is_split_run(rest: str) -> bool:
    """True for a base64 value of 40 characters or more that "-", "_" or "/"
    splits. The length alone also fits an ordinary path. A random value changes
    between letters and digits about once in four characters, and words do not.
    A UUID and a hash do too, so they do not count."""
    parts = [part for part in re.findall(r"[A-Za-z0-9]+", _UUID_RE.sub("", rest))
             if not _HEX_RE.fullmatch(part)]
    size = sum(map(len, parts))
    changes = sum(len(_DIGIT_CHANGE_RE.findall(part))
                  for part in parts if len(part) >= 6)
    return size >= 40 and changes >= 6 and changes * 8 >= size


def _mask_matches(pattern, text: str) -> str:
    chunks, cursor = [], 0
    for match in pattern.finditer(text):
        chunks += [text[cursor:match.start()], _value_span_replacement(match)
                   if pattern in _VALUE_SPAN_PATTERNS else REDACTED_SECRET]
        cursor = match.end()
    return "".join(chunks) + text[cursor:]


def _mask_split_token(match: "re.Match[str]") -> str:
    body = match[1] + match[2]
    if (len(body) < 36 or not re.search("[0-9]", body)
            or _is_identifier_value_shape(match[2])):
        return match[0]
    return REDACTED_SECRET


def _mask_name(name: str) -> str:
    """One reading of a namespace, with each credential replaced."""
    for pattern in (*SECRET_CREDENTIAL_PATTERNS, *SECRET_COMMAND_PATTERNS,
                    *SECRET_REFUSAL_PATTERNS, *_namespace_patterns()):
        name = _mask_matches(pattern, name)
    name = _NAMESPACE_SPLIT_RE.sub(_mask_split_token, name)
    chunks, cursor = [], 0
    for label in _NAMESPACE_LABEL_RE.finditer(name):
        start = label.end()
        if start < cursor:
            continue
        if _NAMESPACE_RUN_RE.search(label[1]):
            end = label.end(1)
        else:
            # Bounded, so that many labels in one name stay linear.
            rest = _NAMESPACE_REST_RE.match(name, start, start + 256)
            if rest is None or not _is_split_run(rest[0]):
                continue
            end = _NAMESPACE_REST_RE.match(name, start).end()
        chunks += [name[cursor:start], REDACTED_SECRET]
        cursor = end
    return "".join(chunks) + name[cursor:]


def mask_namespace(namespace: str) -> str:
    """The namespace with each credential replaced, in any case.

    A remote URL can write a token with percent codes ("ghp%5F"), also coded
    more than once, so the decoded name counts too. A name that still changes
    after five rounds is masked whole. A generic hex or base64 run counts only
    after a credential label ("token/<run>"). Without a label it stays, because
    a commit or checksum folder has the same shape.
    """
    form = namespace or ""
    for _round in range(5):
        masked = _mask_name(form)
        if masked != form:
            return masked
        plain = unquote(form)
        if plain == form:
            return namespace or ""
        form = plain
    return REDACTED_SECRET


def namespace_has_credential(namespace: str) -> bool:
    """``has_credential_shape`` for a namespace: see ``mask_namespace``."""
    return mask_namespace(namespace) != (namespace or "")


def is_hex_session_ref(value: str) -> bool:
    """True for ``session:`` and a 32-character hex session ID, nothing else.

    A host that uses such IDs would otherwise get one shared, redacted
    source_ref for all its sessions (issue #698).
    """
    return re.fullmatch(r"session:[0-9a-fA-F]{32}", value or "") is not None


# Email (issue #523): the pre-#523 pattern was ASCII-only in its local-part
# class AND used Unicode-aware ``\b`` at both ends, so a non-ASCII letter
# anywhere in or adjacent to the address defeated the match. The local part is
# tolerant of ASCII word chars, U+0300-U+036F combining marks (composed AND
# decomposed forms), and Latin Extended letters (U+00C0-U+024F — real
# international addresses like ``jörg@example.com``); the domain/TLD stay
# ASCII-literal (IDN domains remain a documented gap, mirroring the #502
# over-redaction caution). NON-Latin scripts are deliberately EXCLUDED from
# the local part: a CJK/Thai/ideographic run glued before an address is
# surrounding user text and must survive, not be consumed as the local part
# (review finding M-1: the earlier ``\w``-based class over-redacted
# ``連絡先はuser@example.com`` → ``[REDACTED_EMAIL]``).
#
# Three structural properties make this pattern LINEAR, FAIL-CLOSED, and
# punctuation-rejecting together:
#   1. The leading boundary excludes the ENTIRE local-part char class
#      (``(?<![...%+-])``), so a match can only START at the beginning of a
#      maximal local-part run — the engine never retries inside a run. This is
#      what keeps punctuated adversarial input (``a.``*N) linear: without it the
#      engine restarts at every separator and scans the whole tail
#      (measured ~2s at 16k chars pre-fix).
#   2. The local-part quantifier is POSSESSIVE (``*+``): it consumes the whole
#      maximal run and does NOT backtrack to a shorter length. This is what
#      makes it FAIL-CLOSED on over-length local parts — a >64-char run with
#      separators (``a_``*32 + ``x@example.com``) is matched in full and
#      redacted, exactly as the pre-#523 base regex ``\b[A-Z0-9._%+-]+@…`` did.
#      A bounded ``{0,63}`` quantifier stops before the ``@`` on such a run and
#      FAILS OPEN (leaks the whole address); the possessive run-start form is
#      linear AND fail-closed. The RFC 5321 64-char bound is not enforced
#      character-wise — an over-length address is simply redacted in full
#      (invalid either way).
#   3. A word-char lookahead (``(?=[…]…[A-Za-z0-9_…])``) requires at least one
#      word char in the run, so punctuation-only local parts (``--@example.com``,
#      ``.@example.com``) are rejected — the PR's original intent, preserved.
#
# Behaviour: trailing non-ASCII adjacency now redacts
# (``user@example.comé`` → ``[REDACTED_EMAIL]é``); a leading delimiter is
# CONSUMED as part of the local part (``.joerg@…`` → ``[REDACTED_EMAIL]``),
# unlike the PR's earlier word-char-first form which preserved it — this is the
# one deliberate behaviour change vs the pre-review PR, and it matches the
# pre-#523 base regex (which also consumed the delimiter); non-Latin runs before
# an address survive (M-1). Under re.IGNORECASE the ASCII classes case-fold to
# also match U+0130/U+0131/U+017F/U+212A-class codepoints — a known, pinned gap.
# Verified linear at 8k/16k/32k adversarial inputs (pure word runs AND
# punctuated alternations) and fail-closed on over-length runs.
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9_\u0300-\u036f\u00c0-\u024f.%+-])"
    r"(?=[A-Za-z0-9_\u0300-\u036f\u00c0-\u024f.%+-]*[A-Za-z0-9_\u0300-\u036f\u00c0-\u024f])"
    r"[A-Za-z0-9_\u0300-\u036f\u00c0-\u024f.%+-]*+"
    r"@"
    r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_WINDOWS_PATH_RE = re.compile(
    r'''(?<![A-Za-z0-9])(?:[A-Za-z]:[\\/][^\s"'<>]+|\\\\[^\s\\"'<>]+\\[^\s\\"'<>]+(?:\\[^\s"'<>]+)*)'''
)
_POSIX_ROOTS = r"Users|home|private|tmp|var|workspaces|workspace|mnt|opt|root"
_POSIX_PATH_RE = re.compile(
    rf'''(?<![A-Za-z0-9/:])/(?:{_POSIX_ROOTS})(?=/|\s|"|'|<|>|$)(?:/[^\s"'<>]+)*'''
)
_QUOTED_PATH_RE = re.compile(
    rf'''(?P<quote>["'])(?P<path>(?:[A-Za-z]:[\\/][^\r\n"']+|\\\\[^\s\\"']+\\[^\\\r\n"']+(?:\\[^\r\n"']+)*|/(?:{_POSIX_ROOTS})(?=/|\s|"|'|<|>|$)[^\r\n"']*))(?P=quote)'''
)

# Terminal codes: CSI (color, cursor), OSC (title, hyperlink) and the short ESC
# forms, also as escaped text, and a CSI color that lost its ESC before a path.
# The first form is a code whose end is already inside a redaction marker.
_TERMINAL_CODE_RE = re.compile(
    r"(?:(?:\x1b|\\x1[bB]|\\u001[bB]|\\033)(?:"
    r"(?:\[[0-?]*+)?(?=\[REDACTED_)"
    r"|\[(?:[0-?]+[ -.]*(?:[@-\[\]-~]|(?=[\\/]))|[@-\[\]-~](?!:[\\/]))"
    r"|\][^\\\x07\x1b\x9c]*(?:\x07|\x9c|\\x07|\\u0007"
    r"|(?:\x1b|\\x1[bB]|\\u001[bB]|\\033)\\{1,2}))"
    r"|\x1b[ -.]{0,3}[0-Z^-~](?!:[\\/])"
    r"|\x9b(?:[0-?]*+(?=\[REDACTED_)|[0-?]*[ -.]*[@-\[\]-~])"
    r"|\[[0-9;]{1,20}m(?=\[[0-9;]|[\\/]|[A-Za-z]:[\\/]))++")


def strip_terminal_codes(text: str, gap: str = "") -> str:
    """Remove terminal codes, which hide a path or a token from a pattern.

    In ``ESC[4m/srv/x`` the letter ``m`` stands before the slash (issue #699).
    ``gap`` is put in place of each code. For failure evidence only: use
    ``redact_evidence_text``, because a code can also end a token.
    """
    def separator(match: re.Match[str]) -> str:
        # The path after a code must not join the word before the code.
        whole, start, end = match.string, match.start(), match.end()
        if whole[end:end + 1] == "\\":
            return gap if whole[start - 1:start] == ":" else " " + gap
        return (" " if re.match(r"/|[A-Za-z]:[\\/]", whole[end:end + 3])
                else "") + gap

    return _TERMINAL_CODE_RE.sub(separator, text)


def redact_training_text(value: str) -> tuple[str, int]:
    """Apply secret, email, and filesystem path redaction for training data."""
    redacted, count = redact_secret_like_text(value)
    def replace_quoted(match: re.Match[str]) -> str:
        return f"{match.group('quote')}[REDACTED_PATH]{match.group('quote')}"

    redacted, changed = _QUOTED_PATH_RE.subn(replace_quoted, redacted)
    count += changed
    for pattern, replacement in (
        (_EMAIL_RE, "[REDACTED_EMAIL]"),
        (_WINDOWS_PATH_RE, "[REDACTED_PATH]"),
        (_POSIX_PATH_RE, "[REDACTED_PATH]"),
    ):
        redacted, changed = pattern.subn(replacement, redacted)
        count += changed
    return redacted, count


def redact_evidence_text(value: str, cap: int) -> str:
    """Redact the first ``cap`` characters and remove the terminal codes.

    A code can end a token, stand before one or split one, so redact three
    readings: with the codes, with a gap for each code, and joined. When the
    results differ, a secret can be left in one of them: withhold the text.
    """
    text = value[:cap]
    joined = strip_terminal_codes(text)
    shown = {strip_terminal_codes(redact_training_text(text)[0])}
    if joined != text:
        shown = set()
        for reading in (text, strip_terminal_codes(text, "\0"), joined):
            masked = strip_terminal_codes(redact_training_text(reading)[0])
            shown.add(strip_terminal_codes(
                redact_training_text(masked.replace("\0", ""))[0]))
        if len(value) > cap:
            # The cut can leave the start of a token as the last word.
            shown = {item.rsplit(None, 1)[0] if len(item.split()) > 1
                     else REDACTED_SECRET for item in shown}
    return shown.pop() if len(shown) == 1 else REDACTED_SECRET
