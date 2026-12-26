#!/usr/bin/env node
// Issue #724: the transform hook must not cut a still-streaming assistant turn.
// Event order follows OpenCode 1.18.3: the empty assistant message is
// published BEFORE experimental.chat.system.transform runs.
// Run: node tests/test_a12_opencode_archive.mjs
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { check, finish, loadPlugin, scratch, setHub, transcripts }
  from "./_a12_opencode_common.mjs";

setHub("empty");
if (process.platform !== "win32") process.umask(0o022);
// Built at runtime so no secret-shaped literal lives in the repository.
const SECRET = ["ghp", "a1".repeat(18)].join("_");
const plugin = await loadPlugin(undefined);

const send = (type, properties) =>
  plugin.event({ event: { type, properties } });
const message = (id, sessionID, role, time, extra = {}) =>
  send("message.updated", { info: { id, sessionID, role, time, ...extra } });
const part = (messageID, sessionID, id, body) =>
  send("message.part.updated",
    { part: { id, messageID, sessionID, ...body } });
const transform = (sessionID) =>
  plugin["experimental.chat.system.transform"]({ sessionID }, { system: [] });

function records(sessionID) {
  const file = path.join(transcripts, sessionID + ".jsonl");
  if (!fs.existsSync(file)) return [];
  return fs.readFileSync(file, "utf-8").split("\n").filter(Boolean)
    .map((line) => JSON.parse(line));
}

await check("AC1: the completed assistant text is archived once", async () => {
  await message("u1", "s1", "user", { created: 1000 });
  await part("u1", "s1", "p1", { type: "text", text: "run the tests" });
  await message("a1", "s1", "assistant", { created: 2000 });
  await transform("s1");
  await part("a1", "s1", "p2",
    { type: "text", text: "the answer, token " + SECRET });
  await part("a1", "s1", "p3", { type: "tool", tool: "bash",
    state: { status: "error", error: "exit 1: denied for " + SECRET } });
  await transform("s1"); // a second model step of the same turn
  await message("a1", "s1", "assistant", { created: 2000, completed: 3000 });
  await plugin.dispose();
  const answers = records("s1").filter((r) => r.turn_uuid === "a1");
  assert.equal(answers.length, 1);
  assert.deepEqual(answers[0].blocks.map((b) => b.type), ["text", "tool"],
    "the archive holds a record without text for that message");
  assert.match(answers[0].blocks[0].text, /the answer/);
  assert.match(answers[0].blocks[1].text, /exit 1: denied/);
  assert.ok(!JSON.stringify(records("s1")).includes(SECRET));
  assert.match(answers[0].blocks[0].text, /\[REDACTED_SECRET\]/);
  assert.match(answers[0].blocks[1].text, /\[REDACTED_SECRET\]/);
  assert.equal(answers[0].secret_warning, true);
});

await check("AC2: an open user message is archived at the transform",
  async () => {
    await message("u2", "s2", "user", { created: 1000 });
    await part("u2", "s2", "p4", { type: "text", text: "hello" });
    await transform("s2");
    assert.deepEqual(records("s2").map((r) => [r.turn_uuid, r.role]),
      [["u2", "user"]]);
  });

await check("an assistant turn that never completes is flushed on dispose",
  async () => {
    await message("a3", "s3", "assistant", { created: 1000 });
    await part("a3", "s3", "p5", { type: "text", text: "half an answer" });
    await transform("s3");
    await plugin.dispose();
    assert.equal(records("s3")[0].blocks[0].text, "half an answer");
  });
// One completed assistant message with one text part and the given tools.
async function reply(sessionID, text, outputs) {
  const id = "m-" + sessionID;
  await message(id, sessionID, "assistant", { created: 1000 });
  await part(id, sessionID, id + "-t", { type: "text", text });
  for (const [i, output] of outputs.entries()) {
    await part(id, sessionID, id + "-" + i, { type: "tool", tool: "bash",
      state: { status: "completed", output } });
  }
  await message(id, sessionID, "assistant", { created: 1000, completed: 2000 });
}
const filler = (n) => "ok ".repeat(Math.ceil(n / 3)).slice(0, n);

await check("a long tool output is cut after redaction", async () => {
  const long = "word ".repeat(5000);
  // A secret across each cut point of a 2000 + 2000 split.
  const head = filler(1979) + " " + SECRET + " ";
  const tail = " " + SECRET + " " + filler(1979);
  await reply("long", long, ["HEAD " + filler(20000) + " TAIL",
    head + filler(9000) + tail]);
  const [record] = records("long");
  const [text, plain, secret] = record.blocks.map((b) => b.text);
  assert.equal(text, long, "assistant text is not capped");
  assert.ok(plain.length <= 4100, "length " + plain.length);
  assert.ok(plain.startsWith("HEAD ") && plain.endsWith(" TAIL"));
  assert.match(plain, /zmem cut \d+ characters/);
  assert.ok(secret.length <= 4100, "length " + secret.length);
  assert.ok(!secret.includes("ghp_") && !secret.includes("a1a1"), "fragment");
  assert.equal(record.secret_warning, true);
});

await check("an error at the end of a long output is still mined", async () => {
  await reply("err", "ran it", [filler(30000)
    + "\nModuleNotFoundError: No module named 'zz_last_line'"]);
  assert.match(records("err")[0].blocks[1].text, /zz_last_line'$/);
  const scripts = path.join(path.dirname(fileURLToPath(import.meta.url)),
    "..", "skills", "memory", "scripts");
  const run = spawnSync(process.env.ZMEM_PYTHON
    || (process.platform === "win32" ? "python" : "python3"), ["-c",
      "import json,sys; sys.path.insert(0, sys.argv[1]); "
      + "from storelib.mine import _mine_opencode_candidates as m; "
      + "print(json.dumps(m(sys.argv[2])))", scripts, transcripts],
  { encoding: "utf-8" });
  assert.equal(run.status, 0, run.stderr);
  const found = JSON.parse(run.stdout).filter((c) =>
    c.type === "error_pattern" && c.source === "opencode-session:err.jsonl");
  assert.equal(found.length, 1);
});

await check("new archive files are private, others keep their mode",
  async () => {
    if (process.platform === "win32") return;
    const mode = (p) => fs.statSync(p).mode & 0o777;
    await reply("chosen", "override path", []);
    assert.equal(mode(path.join(transcripts, "chosen.jsonl")), 0o644);
    const override = process.env.ZMEM_OPENCODE_TRANSCRIPTS;
    delete process.env.ZMEM_OPENCODE_TRANSCRIPTS;
    try {
      // The plugin entry fills the variable with its default, as in a host.
      const storeDirectory = path.join(scratch, "own");
      await loadPlugin(undefined, { storeDirectory });
      const folder = path.join(storeDirectory, "transcripts", "opencode");
      assert.equal(process.env.ZMEM_OPENCODE_TRANSCRIPTS, folder);
      await reply("new", "default path", []);
      assert.equal(mode(folder), 0o700);
      assert.equal(mode(path.join(folder, "new.jsonl")), 0o600);
      fs.writeFileSync(path.join(folder, "old.jsonl"), "", { mode: 0o644 });
      await reply("old", "existing file", []);
      assert.equal(mode(path.join(folder, "old.jsonl")), 0o644);
    } finally {
      process.env.ZMEM_OPENCODE_TRANSCRIPTS = override;
    }
  });

finish();
