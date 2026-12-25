#!/usr/bin/env node
// Issue #724: tool output reaches the archive, so the capture redactor and
// redaction.py redact_secret_like_text are compared over one table. Every
// difference is listed here on purpose.
// Run: node tests/test_a12_opencode_redaction_parity.mjs
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { check, finish } from "./_a12_opencode_common.mjs";

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const plugin = await import(pathToFileURL(
  path.join(REPO, "opencode-plugin", "index.mjs")).href);
const js = (text) => plugin._redactCaptureTextForTests(text).text;

// Secret-shaped values are assembled at runtime.
const PW = ["hunter", "2hunter", "2"].join("");
const b64 = (s) => Buffer.from(s).toString("base64");
const MARK = "[REDACTED_SECRET]";

// Both redactors give the same output, and PW (or `gone`) does not survive.
const MASKED = [
  ["DB_PASS=" + PW],
  ["export db-pass: " + PW],
  ["pass=" + PW],
  ["first line\n  Pass : " + PW],
  ["postgres://bob:" + PW + "@db/x"],
  ["redis://u:" + PW + "@h:6379 then https://a:" + PW + "@b"],
  ["Authorization: Basic " + b64("bob:" + PW), b64("bob:" + PW)],
  ["basic " + b64("u:p"), b64("u:p")],
  ["sshpass -p " + PW + " ssh host"],
  ["SSHPass\t-p\t" + PW + " scp a b"],
  ["api_key=" + PW],
  ["Authorization: Bearer " + PW + PW],
  ["jwt eyJ" + PW.repeat(3) + "." + PW + " end"],
  ["x-eyJ" + PW.repeat(3) + "." + PW + ".sig"],
  ["-----BEGIN " + "PRIVATE KEY-----\n" + PW + "\n-----END "
    + "PRIVATE KEY-----\ntail"],
];
// Text with no secret that both redactors mask. Accepted: the archive follows
// the policy of redaction.py.
const ACCEPTED_LOSS = [
  "PASS: tests/foo.sh",
  "http://localhost:3000/@fs/x",
  '{"u":"http://host:8080","m":"a@b"}',
];
// Both redactors leave these unchanged.
const BENIGN = [
  "CI pass= everything-went-fine",
  "https://host:8080/path and http://user@host",
  "Basic auth is enabled",
  "Basic " + b64("no-colon-here"),
  "sshpass -P " + PW,
  "1://a:" + PW + "@h",
  "DB_PASS=" + MARK,
  "postgres://bob:" + MARK + "@db/x",
];
// Known differences: redaction.py masks these, the capture redactor does not.
const PYTHON_ONLY = [
  ["generic hex, left to the python miner", "value " + "ab12".repeat(10)],
  ["attached -p", "mysql -p" + PW],
  ["short --password=", "--password=" + "abc"],
  ["sudo -S refusal", "sudo -S true"],
];
// Known gaps in BOTH redactors, tracked separately.
const BOTH_MISS = [
  ["JSON password member", JSON.stringify({ password: PW })],
  ["AWS_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY=" + PW],
  ["body of a truncated PEM block",
    "-----BEGIN " + "PRIVATE KEY-----\nMIIE" + PW],
];

const inputs = [...MASKED.map((r) => r[0]), ...BENIGN,
  ...PYTHON_ONLY.map((r) => r[1]), ...BOTH_MISS.map((r) => r[1]),
  ...ACCEPTED_LOSS];
const run = spawnSync(process.env.ZMEM_PYTHON
  || (process.platform === "win32" ? "python" : "python3"),
["-c", "import json, sys\n"
  + "sys.path.insert(0, sys.argv[1])\n"
  + "from redaction import redact_secret_like_text as redact\n"
  + "rows = json.loads(sys.stdin.buffer.read().decode('utf-8'))\n"
  + "print(json.dumps([redact(t)[0] for t in rows]))",
path.join(REPO, "skills", "memory", "scripts")],
{ input: JSON.stringify(inputs), encoding: "utf-8", timeout: 60000 });
assert.equal(run.status, 0, run.stderr);
const python = new Map(JSON.parse(run.stdout).map((out, i) => [inputs[i], out]));

for (const [text, gone] of MASKED) {
  await check("masked alike: " + JSON.stringify(text.slice(0, 24)), () => {
    assert.equal(js(text), python.get(text));
    assert.ok(!js(text).includes(gone || PW), js(text));
  });
}
for (const text of BENIGN) {
  await check("unchanged alike: " + JSON.stringify(text.slice(0, 24)), () => {
    assert.equal(python.get(text), text);
    assert.equal(js(text), text);
  });
}
for (const [name, text] of PYTHON_ONLY) {
  await check("known difference: " + name, () => {
    assert.notEqual(python.get(text), text);
    assert.equal(js(text), text);
  });
}
for (const [name, text] of BOTH_MISS) {
  await check("known gap in both: " + name, () => {
    assert.ok(python.get(text).includes(PW));
    assert.ok(js(text).includes(PW));
  });
}
for (const text of ACCEPTED_LOSS) {
  await check("accepted loss: " + JSON.stringify(text.slice(0, 24)), () => {
    assert.equal(js(text), python.get(text));
    assert.ok(js(text).includes(MARK), js(text));
  });
}
for (const [name, unit] of [["repeated -eyJa", "-eyJa"],
  ["PEM headers without END", "-----BEGIN " + "PRIVATE KEY-----\n"]]) {
  await check("1 MB of " + name + " is redacted in time", () => {
    const text = unit.repeat(Math.ceil((1 << 20) / unit.length));
    const started = Date.now();
    js(text);
    const spent = Date.now() - started;
    assert.ok(spent < 10000, spent + " ms");
  });
}
await check("the URL scan stays linear on adversarial input", () => {
  const started = Date.now();
  js("a://b:".repeat(40000));
  assert.ok(Date.now() - started < 3000);
});

finish();
