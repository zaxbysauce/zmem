#!/usr/bin/env node
// Issue #758: one table for the three maskers. redaction.py is the source;
// opencode-plugin/index.mjs and deepseek-plugin/mask-secrets.cjs are hand
// ports. A rule that is missing in one port fails here.
// tests/test_a12_opencode_redaction_parity.mjs lists the known differences.
// Run: node tests/test_a12_masker_parity.mjs
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { check, finish, hubCalls, loadPlugin, setHub }
  from "./_a12_opencode_common.mjs";

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const opencode = await loadPlugin(undefined);
const plugin = await import(new URL("../opencode-plugin/index.mjs", import.meta.url));
const deepseek = createRequire(import.meta.url)("../deepseek-plugin/mask-secrets.cjs");

// Every value is invented and put together at run time.
const MARK = "[REDACTED_SECRET]";
const RUN = "a1B2c3D4e5";
const HEX = "a1b2c3d4".repeat(8);
const PW = ["hunter", "2hunter", "2"].join("");
const PEM = (edge) => "-----" + edge + " RSA PRIVATE " + "KEY-----";
const LINE = "MIIEpAIBAAKCAQEA" + RUN.repeat(4) + "a1B2c3D4";
const LAST = "Zz9Yy8Xx7w==";
const ESC = "\x1b";
const TOKENS = {
  gh: "ghp_" + RUN.repeat(4),
  "github pat": "github_pat_" + RUN.repeat(3),
  slack: "xoxb-" + RUN.repeat(2),
  anthropic: "sk-ant-" + RUN.repeat(3),
  openai: "sk-" + RUN.repeat(3),
  "aws key": "AKIA" + "A1B2C3D4".repeat(2),
  google: "AIza" + RUN.repeat(3) + "a1B2c",
  jwt: "eyJ" + RUN.repeat(4) + ".Z9y8X7w6V5",
  gitlab: "glpat-" + RUN.repeat(2),
  npm: "npm_" + RUN.repeat(4).slice(0, 36),
  "aws session": "ASIA" + "A1B2C3D4".repeat(2),
  "hugging face": "hf_" + RUN.repeat(3) + "a1B2",
  stripe: "sk_live_" + RUN.repeat(2) + "a1B2",
  "slack app": "xapp-1-A1B2C3D4E5-1234567890123-" + RUN.repeat(4),
  sendgrid: "SG." + RUN.repeat(3).slice(0, 22) + "." + RUN.repeat(5).slice(0, 43),
  pypi: "pypi-" + RUN.repeat(8),
  digitalocean: "dop_v1_" + HEX,
  shopify: "shpat_" + HEX.slice(0, 32),
  "google oauth": "ya29." + RUN.repeat(6),
  atlassian: "ATATT3x" + RUN.repeat(6),
};

// [text, value]: the value goes away and the rest stays, in all three.
const MASKED = [
  ["{\"password\": \"@\"}", PW],
  ["{\"db_token\":\"@\",\"n\":1}", PW],
  ["{\"pass\" : \"@ and more", PW],
  ["\"{\\\"api_key\\\": \\\"@\\\", \\\"n\\\": 1}\"", PW],
  ["password: @", PW],
  ["pass=@", PW],
  ["sshpass -p @ ssh host", PW],
  ["https://bob:@@host/x", PW],
  ["Authorization: Basic @", Buffer.from("bob:" + PW).toString("base64")],
  ["Authorization: Bearer @", PW + PW],
  [PEM("BEGIN") + "\n@\n" + LAST + "\n\nThe key is cut.", LINE],
  [PEM("BEGIN") + "\\n" + LINE + "\\n@", LAST],
  [PEM("BEGIN") + " " + LINE + " @", LAST],
  ["private_key=" + PEM("BEGIN") + "\n" + LINE + "\n@", LAST],
  ["a " + PEM("BEGIN") + "\n@\n" + PEM("END") + " b", LINE],
];
for (const token of Object.values(TOKENS)) {
  MASKED.push(["use @ now", token], ["a/@/b", token], ["done\\n@", token],
    [ESC + "[31m@" + ESC + "[0m end", token], [ESC + "[K@", token],
    ["\\u001b[1;31m@", token]);
}
const BENIGN = [
  ESC + "[31mred" + ESC + "[0m and " + ESC + "[1;32mgreen" + ESC + "[K text",
  "{\"password_hint\": \"none\", \"password\": \"short\", \"n\": null}",
  "npm_scripts, asia-pacific-site, hf_datasets, ghp_import, pypi-server",
  "glpat-rotation-automation-service, xapp-2-frontend-application",
  "glpat-helper, xapp-control, ya29.archive, SG.region, sk_live_demo",
  "550e8400-e29b-41d4-a716-446655440000 at 2026-01-15T10:00:00Z",
  "a basic idea",
];

const NS = "project:github.com/acme/";
const SHA = HEX.slice(0, 40);
const SPLIT = "k7Qz9xW2-mN4pL8vR1tY6_uB3cD5fG0hJ2kL9sQ4wE7";
const NAMES = [
  ...Object.values(TOKENS).flatMap((token) => [token, token.toLowerCase(),
    token.toUpperCase(), "x_" + token, token.replace("_", "%5F"),
    token.replace("_", "%255F")].map((form) => [NS + form + "/src", token])),
  [NS + "ghp_" + RUN.repeat(2) + "/" + RUN.repeat(2), RUN.repeat(2)],
  // The labelled runs of PR #750, and the longer labels of AC21.
  ...["token/", "Token/", "access_token=", "key:", "api_key/", "secret%2F",
    "key%3A", "password/", "auth/", "bearer/", "deploy-token/", "db_password/",
    "tokens/", "token/v1-"].map((label) => [NS + label + SHA + "/repo", SHA]),
  [NS + "token/" + "k7Qz".repeat(10), "k7Qz".repeat(10)],
  [NS + "token/" + HEX.slice(0, 32), HEX.slice(0, 32)],
  [NS + "token/" + SPLIT, SPLIT.slice(0, 8)],
  [NS + "token/" + SPLIT, SPLIT.slice(-20)],
];
const PLAIN_NAMES = [
  "", "user:global", "project:c:/work/alpha",
  ...["npm_scripts", "asia-pacific-site", "asiapacificdashboard", "hf_datasets",
    "glpat-rotation-automation-service", "xapp-2-frontend-application",
    "ghp_import", "x_ghp_import", "pypi-server", "100%25-coverage", SHA,
    "org/repo-" + SHA, "tokenizer/" + SHA, "monkey/" + SHA, "author/" + SHA,
    "token/repo", "token/" + HEX.slice(0, 31), "session/" + HEX.slice(0, 32),
    "token/" + "k7qz".repeat(9) + "k7q", "sk-learn-contrib/" + SHA,
    "npm_scripts/" + HEX.slice(0, 32), "auth/frontend/components/buttons/index",
    "auth/550e8400-e29b-41d4-a716-446655440000/frontend-service-notes",
  ].map((name) => NS + name),
];

const texts = MASKED.map(([text, value]) => text.replace("@", () => value));
const names = NAMES.map(([name]) => name);
const run = spawnSync(process.env.ZMEM_PYTHON
  || (process.platform === "win32" ? "python" : "python3"),
["-c", "import json, sys\n"
  + "sys.path.insert(0, sys.argv[1])\n"
  + "import redaction as r\n"
  + "texts, names = json.loads(sys.stdin.buffer.read().decode('utf-8'))\n"
  + "print(json.dumps([list(r._TOKEN_SHAPES + r._MORE_TOKEN_SHAPES),\n"
  + "    [r.redact_secret_like_text(t)[0] for t in texts],\n"
  + "    [[r.namespace_has_credential(n), r.mask_namespace(n)] for n in names]]))",
path.join(REPO, "skills", "memory", "scripts")],
{ input: JSON.stringify([[...texts, ...BENIGN], [...names, ...PLAIN_NAMES]]),
  encoding: "utf-8", timeout: 60000 });
await check("redaction.py answers", () => assert.equal(run.status, 0, run.stderr));
const [pyShapes, pyTexts, pyNames] = run.status === 0 ? JSON.parse(run.stdout)
  : [[], texts.concat(BENIGN), [...names, ...PLAIN_NAMES].map((n) => [null, n])];

// Both ports fold sk-ant- and sk-proj- into sk-, which has the same body.
const shapes = pyShapes.filter((shape) => !/^sk-(?:ant|proj)-/.test(shape))
  .map((shape) => shape.replaceAll("_\\-]", "_-]"));
for (const file of ["opencode-plugin/index.mjs", "deepseek-plugin/mask-secrets.cjs"]) {
  await check(file + " has every token shape of redaction.py", () => {
    const list = /TOKEN_SHAPES = \[\r?\n([\s\S]*?)\r?\n\];/.exec(
      readFileSync(path.join(REPO, file), "utf-8"))[1];
    const ported = [...list.matchAll(/String\.raw`([^`]*)`/g)].map((m) => m[1]);
    assert.ok(shapes.length > 0);
    assert.deepEqual(ported, shapes);
  });
}
await check("the table has a value for every token shape", () => {
  for (const shape of shapes) {
    assert.ok(Object.values(TOKENS).some((token) =>
      new RegExp("^(?:" + shape + ")$").test(token)), shape);
  }
});

const maskers = {
  "redaction.py": (_text, i) => pyTexts[i],
  "opencode-plugin": (text) => plugin._redactCaptureTextForTests(text).text,
  "deepseek-plugin": (text) => deepseek.maskSecrets(text),
};
for (const [who, mask] of Object.entries(maskers)) {
  await check(who + " masks every value of the table", () => {
    const missed = texts.map((text, i) => [text, mask(text, i), MASKED[i]])
      .filter(([, out, [, value]]) => out.includes(value) || !out.includes(MARK));
    assert.deepEqual(missed.map(([text]) => text.slice(0, 40)), []);
  });
  await check(who + " leaves ordinary text alone", () => {
    BENIGN.forEach((text, i) => assert.equal(mask(text, texts.length + i), text));
  });
}
await check("redaction.py and opencode-plugin give the same text", () => {
  texts.forEach((text, i) => assert.equal(
    maskers["opencode-plugin"](text), pyTexts[i]));
});
await check("deepseek-plugin differs only after a key without an END line", () => {
  // It masks up to the end of the text there; the state file needs no more.
  texts.forEach((text, i) => {
    if (text.includes(PEM("BEGIN")) && !text.includes(PEM("END"))) return;
    assert.equal(deepseek.maskSecrets(text), pyTexts[i]);
  });
});
await check("every credential name is refused and masked alike", () => {
  names.forEach((name, i) => {
    const [refused, masked] = pyNames[i];
    const value = NAMES[i][1].toLowerCase();
    assert.equal(refused, true, name.slice(0, 40));
    assert.equal(deepseek.maskNamespace(name), masked);
    assert.ok(masked.includes(MARK) && !masked.toLowerCase().includes(value), masked);
  });
});
await check("an ordinary name stays plain", () => {
  PLAIN_NAMES.forEach((name, i) => {
    assert.deepEqual(pyNames[names.length + i], [false, name]);
    assert.equal(deepseek.maskNamespace(name), name);
  });
});

await check("both ports stay linear on hostile text", () => {
  const size = 256 * 1024;
  const units = ["\"password\":\"", "\\\"password\\\":\\\"", "\"password\" ",
    ESC + "[31m", ESC + "[", "\\n", "\\", PEM("BEGIN"), PEM("BEGIN") + "\n",
    PEM("BEGIN") + "\nAAAA x\n", "-eyJ", "glpat-", "glpat-" + RUN + RUN + ".",
    "npm_", "ghp_a/", "SG.", "SG." + RUN + RUN + ".", "xapp-1-", "pypi-",
    "ya29.", "token/", "token/a1-", "tokens/a1b2c3/", "%25", "a."];
  const hostile = units.map((unit) => unit.repeat(Math.floor(size / unit.length)));
  for (const [head, tail] of [[PEM("BEGIN") + "\n", " "], [PEM("BEGIN") + "\n", "\n"],
    [PEM("BEGIN") + " ", "A"], ["\"password\"", " "], ["\"password\": \"", "\\"],
    ["token/", "a1"], ["eyJ", "a"], [ESC + "[", "1"]]) {
    hostile.push(head + tail.repeat(size));
  }
  for (const text of hostile) {
    for (const mask of [plugin._redactCaptureTextForTests, deepseek.maskSecrets,
      deepseek.maskNamespace]) {
      // CPU time, so that a loaded machine does not matter.
      const before = process.cpuUsage();
      mask(text);
      const spent = process.cpuUsage(before);
      assert.ok(spent.user < 8e6, JSON.stringify(text.slice(0, 24)) + " " + spent.user);
    }
  }
});

await check("zmem_add refuses a credential name before the hub call", async () => {
  setHub("sqlite");
  const add = async (namespace) => JSON.parse(await opencode.tool.zmem_add.execute(
    { type: "fact", content: "use bun here", namespace }, { sessionID: "ses-758" }));
  for (const token of [TOKENS.gh, TOKENS.gh.toLowerCase()]) {
    const out = await add("project:" + token);
    assert.deepEqual([out.ok, out.reason], [false, "namespace_secret_like"]);
    assert.ok(!JSON.stringify(out).includes(token));
    assert.deepEqual(hubCalls(), []);
  }
  await add("project:allowed");
  assert.deepEqual(hubCalls().map((call) => call.arguments.namespace),
    ["project:allowed"]);
});

finish();
