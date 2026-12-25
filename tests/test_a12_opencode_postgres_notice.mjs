#!/usr/bin/env node
// Issue #723: OpenCode on a PostgreSQL hub says why it injects no memory.
// Run: node tests/test_a12_opencode_postgres_notice.mjs
import assert from "node:assert/strict";
import { check, finish, hubCalls, loadPlugin, setHub }
  from "./_a12_opencode_common.mjs";

const toasts = [];
const client = { tui: { showToast: async (req) => { toasts.push(req); } } };

async function transform(plugin, sessionID) {
  const output = { system: [] };
  await plugin["experimental.chat.system.transform"]({ sessionID }, output);
  return output.system;
}

await check("AC1: PostgreSQL hub gives one notice per session", async () => {
  setHub("postgres");
  toasts.length = 0;
  const plugin = await loadPlugin(client);
  const first = await transform(plugin, "ses-a");
  assert.equal(first.length, 1, "the hook adds nothing");
  assert.match(first[0], /postgres-reservation-required/);
  assert.match(first[0], /PostgreSQL/);
  assert.deepEqual(await transform(plugin, "ses-a"), []);
  assert.equal((await transform(plugin, "ses-b")).length, 1);
  assert.equal(toasts.length, 2);
  assert.match(toasts[0].body.message, /postgres-reservation-required/);
  assert.ok(hubCalls().every((c) => c.arguments.reserve !== true),
    "no reservation may be taken without an acknowledgement");
});

await check("AC1: a host without a toast channel still gets the notice",
  async () => {
    setHub("postgres");
    const plugin = await loadPlugin({
      tui: { showToast: () => { throw new Error("no TUI"); } } });
    assert.equal((await transform(plugin, "ses-c")).length, 1);
    const bare = await loadPlugin(undefined);
    assert.equal((await transform(bare, "ses-d")).length, 1);
  });

await check("AC1: other abstentions stay silent", async () => {
  setHub("empty");
  toasts.length = 0;
  const plugin = await loadPlugin(client);
  assert.deepEqual(await transform(plugin, "ses-e"), []);
  assert.equal(toasts.length, 0);
});

await check("AC3: SQLite hub delivers memory as before", async () => {
  setHub("sqlite");
  toasts.length = 0;
  const plugin = await loadPlugin(client);
  assert.deepEqual(await transform(plugin, "ses-f"),
    ["<<<FAKE passive memory>>>"]);
  const output = { context: [] };
  await plugin["experimental.session.compacting"](
    { sessionID: "ses-f" }, output);
  assert.deepEqual(output.context, ["<<<FAKE passive memory>>>"]);
  assert.equal(toasts.length, 0);
});

finish();
