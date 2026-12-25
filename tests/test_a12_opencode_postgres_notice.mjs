#!/usr/bin/env node
// Issue #723: OpenCode on a PostgreSQL hub says why it injects no memory.
//
// OpenCode 1.18.3 (session/llm/request.ts) calls
// experimental.chat.system.transform, then chat.params with the agent name, for
// every request. The title request of a first prompt shares the session.
// Run: node tests/test_a12_opencode_postgres_notice.mjs
import assert from "node:assert/strict";
import { check, finish, hubCalls, loadPlugin, setHub }
  from "./_a12_opencode_common.mjs";

const toasts = [];
const client = { tui: { showToast: async (req) => { toasts.push(req); } } };
let unhandled = 0;
process.on("unhandledRejection", () => { unhandled += 1; });

async function transform(plugin, sessionID) {
  const output = { system: [] };
  await plugin["experimental.chat.system.transform"]({ sessionID }, output);
  return output.system;
}

const params = async (plugin, sessionID, agent) => {
  await plugin["chat.params"]?.({ sessionID, agent }, {});
};

// One model request, in the host's order.
async function request(plugin, sessionID, agent) {
  const system = await transform(plugin, sessionID);
  await params(plugin, sessionID, agent);
  return system;
}

async function fresh(withClient = client) {
  setHub("postgres");
  toasts.length = 0;
  return await loadPlugin(withClient);
}

await check("AC1: title first, the main request still gets the line",
  async () => {
    const plugin = await fresh();
    await request(plugin, "s", "title");
    const main = await request(plugin, "s", "build");
    assert.equal(main.length, 1, "the hook adds nothing");
    assert.match(main[0], /postgres-reservation-required/);
    assert.match(main[0], /PostgreSQL/);
    assert.match(main[0], /title or a summary/, "a title request ignores it");
    assert.deepEqual(await request(plugin, "s", "build"), [],
      "a second prompt gets no line");
    assert.equal(toasts.length, 1);
    assert.match(toasts[0].body.message, /postgres-reservation-required/);
    assert.ok(hubCalls().every((c) => c.arguments.reserve !== true));
  });

await check("AC1: title and main at the same time", async () => {
  const plugin = await fresh();
  const [, main] = await Promise.all(
    [transform(plugin, "s"), transform(plugin, "s")]);
  await params(plugin, "s", "title");
  await params(plugin, "s", "build");
  assert.equal(main.length, 1);
  assert.deepEqual(await request(plugin, "s", "build"), []);
  assert.equal(toasts.length, 1);
});

await check("AC1: main first, the title request gets nothing", async () => {
  const plugin = await fresh();
  assert.equal((await request(plugin, "s", "build")).length, 1);
  assert.deepEqual(await request(plugin, "s", "title"), []);
});

await check("AC1: compaction does not count as delivery", async () => {
  const plugin = await fresh();
  const context = [];
  await plugin["experimental.session.compacting"](
    { sessionID: "s" }, { context });
  assert.deepEqual(context, []);
  await request(plugin, "s", "compaction");
  assert.equal((await request(plugin, "s", "build")).length, 1);
});

await check("AC1: without chat.params the line repeats three times only",
  async () => {
    const plugin = await fresh();
    let lines = 0;
    for (let i = 0; i < 8; i += 1) {
      lines += (await transform(plugin, "s")).length;
    }
    assert.equal(lines, 3);
    assert.equal(toasts.length, 1);
  });

await check("AC1: one toast per top-level session", async () => {
  const plugin = await fresh();
  for (const [id, parentID] of [["kid", "root"], ["grandkid", "kid"]]) {
    await plugin.event({ event: { type: "session.created",
      properties: { info: { id, parentID } } } });
  }
  for (const id of ["root", "kid", "grandkid"]) {
    await request(plugin, id, "build");
  }
  assert.equal(toasts.length, 1);
  await request(plugin, "other", "build");
  assert.equal(toasts.length, 2);
});

await check("AC1: a failing or absent toast channel is harmless", async () => {
  for (const tui of [
    { showToast: () => { throw new Error("no TUI"); } },
    { showToast: () => Promise.reject(new Error("toast rejected")) },
  ]) {
    const plugin = await fresh({ tui });
    assert.equal((await transform(plugin, "s")).length, 1);
  }
  const bare = await fresh(null);
  assert.equal((await transform(bare, "s")).length, 1);
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.equal(unhandled, 0);
});

await check("AC1: other abstentions stay silent", async () => {
  setHub("empty");
  toasts.length = 0;
  const plugin = await loadPlugin(client);
  assert.deepEqual(await request(plugin, "s", "build"), []);
  assert.equal(toasts.length, 0);
});

await check("AC3: SQLite hub delivers memory as before", async () => {
  setHub("sqlite");
  toasts.length = 0;
  const plugin = await loadPlugin(client);
  assert.deepEqual(await request(plugin, "s", "build"),
    ["<<<FAKE passive memory>>>"]);
  const output = { context: [] };
  await plugin["experimental.session.compacting"]({ sessionID: "s" }, output);
  assert.deepEqual(output.context, ["<<<FAKE passive memory>>>"]);
  assert.equal(toasts.length, 0);
});

finish();
