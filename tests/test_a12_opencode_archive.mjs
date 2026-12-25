#!/usr/bin/env node
// Issue #724: the transform hook must not cut a still-streaming assistant turn.
// Event order follows OpenCode 1.18.3: the empty assistant message is
// published BEFORE experimental.chat.system.transform runs.
// Run: node tests/test_a12_opencode_archive.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { check, finish, loadPlugin, setHub, transcripts }
  from "./_a12_opencode_common.mjs";

setHub("empty");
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

finish();
