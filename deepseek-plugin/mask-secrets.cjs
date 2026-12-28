// Masks credential shapes in text that goes to a local state or log file: a
// port of has_credential_shape in skills/memory/scripts/redaction.py, without
// "sudo -S", which holds no value. CommonJS, because hooks/zmem-launch.js
// loads it too. Each pattern must stay linear on hostile input (issue #535).
"use strict";

const MARK = "[REDACTED_SECRET]";
const KEEP_LABEL = (_match, label) => label + MARK;

// Order matters. A key=value rule replaces one word only, so the shapes that
// hold white space come first; otherwise their remainder would stay readable.
const RULES = [
  // A key without its END line is masked up to the end of the text.
  [/-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----[\s\S]*?(?:-----END (?:RSA |EC |OPENSSH |)PRIVATE KEY-----|$)/g,
    () => MARK],
  [/(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._+/~-]{16,}/gi, () => MARK],
  // RFC 7617: the decoded value holds a colon. Prose ("basic idea") does not.
  [/(?<![A-Za-z0-9_])Basic\s+([A-Za-z0-9._+/=~-]{4,})/gi, (match, value) =>
    Buffer.from(value, "base64").includes(0x3a) ? MARK : match],
  [/((?:api[_-]?key|secret|token|password|passwd|pwd|(?<=[_-])pass|private[_-]?key)\s*[:=]\s*)\S{8,}/gi,
    KEEP_LABEL],
  [/((?<=^|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029])[ \t]*pass[ \t]*[:=][ \t]*)\S{8,}/gi,
    KEEP_LABEL],
  [/((?<![A-Za-z0-9_])sshpass\s+-p\s+)\S+/gi, KEEP_LABEL],
  [/(--password=)\S+/gi, KEEP_LABEL],
  [/((?<![A-Za-z0-9_])(?:ssh|mysql|psql)[ \t]+-p)\S+/gi, KEEP_LABEL],
  // The whole run is consumed, with or without its "@", so no part of it is
  // scanned again.
  [/(:\/\/[^\s:/@]+:)[^\s@]+(@?)/g, (match, label, at) =>
    at ? label + MARK + at : match],
  [/(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{36,}(?![A-Za-z0-9_])/g, () => MARK],
  [/(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}/g, () => MARK],
  [/(?<![A-Za-z0-9_])xox[abprs]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9-])/g,
    () => MARK],
  [/(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]{20,}/g, () => MARK],
  [/(?<![A-Za-z0-9_])AKIA[0-9A-Z]{16}(?![A-Za-z0-9_])/g, () => MARK],
  [/(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])/g, () => MARK],
  [/(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]{40,}(\.[A-Za-z0-9_-]{10,})?/g,
    (match, rest) => (rest ? MARK : match)],
];

const applyRules = (rules, text) => rules.reduce(
  (out, [pattern, replacement]) => out.replace(pattern, replacement), text);

// With a limit the text is cut after the mask, because a cut credential can be
// too short to match.
function maskSecrets(text, limit = Infinity) {
  return applyRules(RULES, String(text ?? "")).slice(0, limit);
}

// A port of namespace_has_credential: host.py writes a namespace in lower
// case, and a remote URL can hold percent codes.
const NAMESPACE_RULES = RULES.map(([pattern, replacement]) =>
  [new RegExp(pattern.source, "gi"), replacement]);

function maskNamespace(namespace) {
  const name = String(namespace ?? "");
  const masked = applyRules(NAMESPACE_RULES, name);
  if (masked !== name) return masked;
  const plain = name.replace(/%([0-7][0-9a-f])/gi,
    (_match, code) => String.fromCharCode(parseInt(code, 16)));
  const maskedPlain = applyRules(NAMESPACE_RULES, plain);
  return maskedPlain !== plain ? maskedPlain : name;
}

module.exports = { maskSecrets, maskNamespace };
