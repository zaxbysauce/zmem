#!/usr/bin/env node
// Issue #724: the transform hook must not cut a still-streaming assistant turn.
// Event order follows OpenCode 1.18.3: the empty assistant message is
// published BEFORE experimental.chat.system.transform runs.
// Run: node tests/test_a12_opencode_archive.mjs
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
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

const mode = (p) => fs.statSync(p).mode & 0o777;
const text = (p) => fs.readFileSync(p, "utf-8");
const OLD = '{"turn_uuid":"old-turn","seq":0}\n';

// Runs body(folder, seedOld) with the default archive folder of the plugin.
// seedOld makes what an earlier version left: folder 0755, session file 0644.
async function withDefaultArchive(name, body) {
  if (process.platform === "win32") return; // no mode bits there
  const saved = { ZMEM_DATA: process.env.ZMEM_DATA,
    ZMEM_OPENCODE_TRANSCRIPTS: process.env.ZMEM_OPENCODE_TRANSCRIPTS };
  delete process.env.ZMEM_OPENCODE_TRANSCRIPTS;
  try {
    const storeDirectory = path.join(scratch, name);
    const folder = path.join(storeDirectory, "transcripts", "opencode");
    // The plugin entry fills the variable with its default, as in a host.
    await loadPlugin(undefined, { storeDirectory });
    assert.equal(process.env.ZMEM_OPENCODE_TRANSCRIPTS, folder);
    await body(folder, () => {
      fs.mkdirSync(folder, { recursive: true, mode: 0o755 });
      fs.writeFileSync(path.join(folder, "old.jsonl"), OLD, { mode: 0o644 });
      assert.equal(mode(folder), 0o755);
      assert.equal(mode(path.join(folder, "old.jsonl")), 0o644);
    });
  } finally {
    Object.assign(process.env, saved);
  }
}

async function stderrOf(body) {
  const write = process.stderr.write;
  let seen = "";
  process.stderr.write = (chunk) => { seen += chunk; return true; };
  try {
    await body();
  } finally {
    process.stderr.write = write;
  }
  return seen;
}

await check("new files in the default archive are private", () =>
  withDefaultArchive("own-new", async (folder) => {
    await reply("new", "default path", []);
    assert.equal(mode(folder), 0o700);
    assert.equal(mode(path.join(folder, "new.jsonl")), 0o600);
  }));

await check("an open default archive of an earlier version is made private",
  () => withDefaultArchive("own-old", async (folder, seedOld) => {
    seedOld();
    const old = path.join(folder, "old.jsonl");
    await reply("old", "existing file", []);
    assert.equal(mode(old), 0o600);
    assert.equal(mode(folder), 0o700);
    assert.ok(text(old).startsWith(OLD), "earlier records are gone");
    assert.match(text(old), /existing file/);
    // The folders above it are shared with the store: not touched.
    assert.equal(mode(path.dirname(folder)), 0o755);
  }));

await check("a nested host makes the inherited default path private", () =>
  withDefaultArchive("own-inherited", async (folder, seedOld) => {
    seedOld();
    // A nested host gets both variables from the process that set them; its
    // own copy of the module did not set them.
    process.env.ZMEM_DATA = path.dirname(path.dirname(folder));
    const fresh = await import(pathToFileURL(path.join(
      path.dirname(fileURLToPath(import.meta.url)), "..", "opencode-plugin",
      "index.mjs")).href + "?nested");
    assert.equal(fresh.appendTurn({ info: { id: "n1", sessionID: "old",
      role: "user" }, parts: [{ type: "text", text: "nested" }] }, "x"), true);
    assert.equal(mode(path.join(folder, "old.jsonl")), 0o600);
  }));

await check("nothing is written through a symlink in the default archive",
  () => withDefaultArchive("own-link", async (folder, seedOld) => {
    seedOld();
    const victim = path.join(scratch, "victim.txt");
    fs.writeFileSync(victim, "untouched", { mode: 0o644 });
    fs.symlinkSync(victim, path.join(folder, "link.jsonl"));
    const said = await stderrOf(() => reply("link", "private text", []));
    assert.equal(text(victim), "untouched");
    assert.equal(mode(victim), 0o644);
    assert.match(said, /ZMEM_OPENCODE_TRANSCRIPTS/);
    assert.ok(!said.includes("private text"));
    // The same for the folder itself.
    const elsewhere = path.join(scratch, "elsewhere");
    fs.mkdirSync(elsewhere, { mode: 0o755 });
    fs.rmSync(folder, { recursive: true });
    fs.symlinkSync(elsewhere, folder);
    assert.match(await stderrOf(() => reply("dir", "private text", [])),
      /ZMEM_OPENCODE_TRANSCRIPTS/);
    assert.deepEqual(fs.readdirSync(elsewhere), []);
    assert.equal(mode(elsewhere), 0o755);
  }));

await check("an archive that cannot be made private gets no text", () =>
  withDefaultArchive("own-stuck", async (folder, seedOld) => {
    seedOld();
    const old = path.join(folder, "old.jsonl");
    const refused = async (why) => {
      const said = await stderrOf(() => reply("old", "private text", []));
      assert.equal(text(old), OLD, why);
      assert.match(said, /ZMEM_OPENCODE_TRANSCRIPTS/, why);
    };
    const { fchmodSync } = fs;
    const { geteuid } = process;
    try {
      fs.fchmodSync = () => {}; // some mounts accept a chmod and ignore it
      await refused("the folder stays open");
      fs.chmodSync(folder, 0o700);
      await refused("the file stays open");
      fs.fchmodSync = () => { throw new Error("EPERM"); };
      await refused("the chmod fails");
      fs.fchmodSync = fchmodSync;
      process.geteuid = () => geteuid() + 1;
      await refused("another user owns it");
    } finally {
      fs.fchmodSync = fchmodSync;
      process.geteuid = geteuid;
    }
    assert.equal(mode(old), 0o644);
  }));

await check("a path the user chose keeps its modes and links", async () => {
  if (process.platform === "win32") return;
  fs.mkdirSync(transcripts, { recursive: true });
  fs.chmodSync(transcripts, 0o755);
  fs.writeFileSync(path.join(transcripts, "chosen.jsonl"), OLD,
    { mode: 0o644 });
  const target = path.join(scratch, "linked.jsonl");
  fs.writeFileSync(target, OLD, { mode: 0o644 });
  fs.symlinkSync(target, path.join(transcripts, "linked.jsonl"));
  for (const session of ["chosen", "linked"]) {
    await reply(session, "override path", []);
    const file = path.join(transcripts, session + ".jsonl");
    assert.equal(mode(file), 0o644);
    assert.match(text(file), /override path/);
  }
  assert.equal(mode(transcripts), 0o755);
});

finish();
