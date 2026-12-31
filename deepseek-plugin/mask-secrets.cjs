// Masks credential shapes in text that goes to a local state or log file: a
// port of has_credential_shape in skills/memory/scripts/redaction.py, without
// "sudo -S", which holds no value. CommonJS, because hooks/zmem-launch.js
// loads it too. Each pattern must stay linear on hostile input (issue #535).
// tests/test_a12_masker_parity.mjs compares this file with redaction.py.
"use strict";

const MARK = "[REDACTED_SECRET]";
const KEEP_LABEL = (_match, label) => label + MARK;

// _TOKEN_SHAPES of redaction.py.
const TOKEN_SHAPES = [
  String.raw`gh[pousr]_[A-Za-z0-9]{36,}(?![A-Za-z0-9_])`,
  String.raw`github_pat_[A-Za-z0-9_]{20,}(?![A-Za-z0-9_])`,
  String.raw`xox[abprs]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9-])`,
  String.raw`sk-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])`,
  String.raw`AKIA[0-9A-Z]{16}(?![A-Za-z0-9_])`,
  String.raw`AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])`,
  String.raw`glpat-(?=[a-z_-]{0,63}[A-Z0-9])[A-Za-z0-9_-]{20,}(?:\.[0-9a-z]{2}\.[0-9a-z]{9})?`,
  String.raw`npm_[A-Za-z0-9]{36,}(?![A-Za-z0-9_])`,
  String.raw`ASIA[0-9A-Z]{16}(?![A-Za-z0-9_])`,
  String.raw`hf_[A-Za-z0-9]{30,}(?![A-Za-z0-9_])`,
  String.raw`[rs]k_live_[A-Za-z0-9]{16,}(?![A-Za-z0-9_])`,
  String.raw`xapp-[0-9]+-[A-Za-z0-9-]{40,}`,
  String.raw`SG\.[A-Za-z0-9_-]{16,32}\.[A-Za-z0-9_-]{32,64}(?![A-Za-z0-9_-])`,
  String.raw`pypi-[A-Za-z0-9_-]{50,}`,
  String.raw`do[opr]_v1_[A-Za-z0-9]{32,}(?![A-Za-z0-9_])`,
  String.raw`shp(?:at|ca|pa|ss)_[A-Za-z0-9]{32,}(?![A-Za-z0-9_])`,
  String.raw`ya29\.[A-Za-z0-9_-]{20,}`,
  String.raw`ATATT3x[A-Za-z0-9_=-]{20,}`,
];
const JWT = String.raw`eyJ[A-Za-z0-9_-]{40,}(\.[A-Za-z0-9_-]{10,})?`;
const JWT_ONLY = (match, rest) => (rest ? MARK : match);
const JSON_KEY = String.raw`((?:api[_-]?key|secret|token|password|passwd|pwd|(?<=["_-])pass|private[_-]?key)`;
const NOT_MASKED = String.raw`(?!\[REDACTED_SECRET\](?:["\\]|$))`;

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
  // A JSON member, also inside a JSON string, where each quote has a backslash.
  [new RegExp(JSON_KEY + String.raw`"\s*:\s*")` + NOT_MASKED
    + String.raw`(?=(?:[^"\\\r\n]|\\.){8})(?:[^"\\\r\n]*\\.)*[^"\\\r\n]*`, "gi"),
  KEEP_LABEL],
  [new RegExp(JSON_KEY + String.raw`\\"\s*:\s*\\")` + NOT_MASKED
    + String.raw`(?=(?:[^"\\\r\n]|\\\\\\?.){8})(?:[^"\\\r\n]*\\\\\\?.)*[^"\\\r\n]*`,
  "gi"), KEEP_LABEL],
  [/((?<=^|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029])[ \t]*pass[ \t]*[:=][ \t]*)\S{8,}/gi,
    KEEP_LABEL],
  [/((?<![A-Za-z0-9_])sshpass\s+-p\s+)\S+/gi, KEEP_LABEL],
  [/(--password=)\S+/gi, KEEP_LABEL],
  [/((?<![A-Za-z0-9_])(?:ssh|mysql|psql)[ \t]+-p)\S+/gi, KEEP_LABEL],
  // The whole run is consumed, with or without its "@", so no part of it is
  // scanned again.
  [/(:\/\/[^\s:/@]+:)[^\s@]+(@?)/g, (match, label, at) =>
    at ? label + MARK + at : match],
  ...TOKEN_SHAPES.map((shape) =>
    [new RegExp("(?<![A-Za-z0-9_])" + shape, "g"), () => MARK]),
  [new RegExp("(?<![A-Za-z0-9_])" + JWT, "g"), JWT_ONLY],
  // A token directly after a terminal code or an escaped line break: the last
  // letter of the code looks like a part of the word.
  [new RegExp(
    String.raw`(\[[0-9;:]{0,32}m|(?:(?:\x1b|\\x1[bB]|\\u001[bB]|\\033|\\e)\[|\x9b)[0-?]{0,32}[ -/]{0,4}[@-~]|\\[nrt](?!sk-(?!ant-|proj-)[a-z]+-))`
    + "(?:" + [...TOKEN_SHAPES,
      String.raw`eyJ[A-Za-z0-9_-]{40,}\.[A-Za-z0-9_-]{10,}`,
      String.raw`[Bb][Ee][Aa][Rr][Ee][Rr]\s+[A-Za-z0-9._+/~-]{16,}`].join("|") + ")", "g"),
  KEEP_LABEL],
];

const applyRules = (rules, text) => rules.reduce(
  (out, [pattern, replacement]) => out.replace(pattern, replacement), text);

// With a limit the text is cut after the mask, because a cut credential can be
// too short to match.
function maskSecrets(text, limit = Infinity) {
  return applyRules(RULES, String(text ?? "")).slice(0, limit);
}

// A port of mask_namespace: host.py writes a namespace in lower case, a "_" can
// stand before a token, and a remote URL can hold percent codes.
const NAMESPACE_RULES = [
  ...RULES,
  [/(?<![A-Za-z0-9_])sudo(?![A-Za-z0-9_])\s+-S\b/g, () => MARK],
  ...TOKEN_SHAPES.map((shape) => [new RegExp("(?<![A-Za-z0-9])"
    + shape.replace("ASIA", "ASIA(?=[0-9A-Z]{0,15}[0-9])")
      .replace("[A-Z0-9])", "[0-9])"), "gi"), () => MARK]),
  [new RegExp("(?<![A-Za-z0-9])" + JWT, "gi"), JWT_ONLY],
  [/-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----/gi, () => MARK],
  // A long token that one "/" splits.
  [/(?<![A-Za-z0-9])(?:gh[pousr]|npm)_([A-Za-z0-9]{0,64})\/([A-Za-z0-9]+)(?![A-Za-z0-9_])/gi,
    (match, head, tail) => (head + tail).length < 36 || !/[0-9]/.test(head + tail)
      || /^(?:[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64}|[0-9a-f]{128})$/i.test(tail)
      ? match : MARK],
];
// A credential word at the end of a name part, with the next part in group 1.
const LABEL = /(?<![\p{L}\p{N}.])(?:secret|password|passwd|pwd|pass|passphrase|bearer|credential|auth|hmac|signing|cookie|(?:(?:access|auth|api)[_\-]?)?token|(?:(?:api|private|ssh|gpg|pgp|aes|master|encryption|decryption|access|cipher|secret)[_\-]?)?key)s?[/:=]+(?=([^/:=]+))/giu;
const RUN = /(?<![A-Za-z0-9])(?:[0-9a-fA-F]{32,}(?![A-Za-z0-9])|[A-Za-z0-9+]{40,})/;
const UUID = /(?<![0-9a-z])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-z])/gi;

// A base64 value that "-", "_" or "/" splits: see _is_split_run.
function isSplitRun(rest) {
  const parts = (rest.replace(UUID, "").match(/[A-Za-z0-9]+/g) || [])
    .filter((part) => !/^[0-9a-f]{7,}$/i.test(part));
  const size = parts.join("").length;
  const changes = parts.filter((part) => part.length >= 6).reduce((sum, part) =>
    sum + part.split(/(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])/).length - 1, 0);
  return size >= 40 && changes >= 6 && changes * 8 >= size;
}

function maskName(text) {
  const name = applyRules(NAMESPACE_RULES, text);
  let out = "";
  let cursor = 0;
  for (const label of name.matchAll(LABEL)) {
    const start = label.index + label[0].length;
    if (start < cursor) continue;
    let end = start + label[1].length;
    if (!RUN.test(label[1])) {
      // Bounded, so that many labels in one name stay linear.
      const near = /^[A-Za-z0-9+/_=-]*/.exec(name.slice(start, start + 256))[0];
      if (!isSplitRun(near)) continue;
      const rest = /[A-Za-z0-9+/_=-]*/y;
      rest.lastIndex = start;
      rest.test(name);
      end = rest.lastIndex;
    }
    out += name.slice(cursor, start) + MARK;
    cursor = end;
  }
  return out + name.slice(cursor);
}

function maskNamespace(namespace) {
  const name = String(namespace ?? "");
  let form = name;
  for (let round = 0; round < 5; round += 1) {
    const masked = maskName(form);
    if (masked !== form) return masked;
    const plain = form.replace(/%([0-7][0-9a-f])/gi,
      (_match, code) => String.fromCharCode(parseInt(code, 16)));
    if (plain === form) return name;
    form = plain;
  }
  return MARK;
}

module.exports = { maskSecrets, maskNamespace };
