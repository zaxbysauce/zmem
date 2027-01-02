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

const turns = new Map(); // sessionID -> current user message id
const turn = (sessionID) => turns.get(sessionID) || "u0";
let nextReply = 0;

// A request up to the network call.
async function prepare(plugin, sessionID, agent) {
  const system = await transform(plugin, sessionID);
  await plugin["chat.params"]({ sessionID, agent,
    message: { id: turn(sessionID) } }, {});
  return system;
}

// The session's assistant message completes, with or without an error.
async function complete(plugin, sessionID, extra = {}) {
  nextReply += 1;
  await plugin.event({ event: { type: "message.updated", properties: { info: {
    id: "a" + nextReply, sessionID, role: "assistant",
    parentID: turn(sessionID), time: { created: 1, completed: 2 },
    finish: "stop", ...extra } } } });
}

// One model request that succeeds. A title request creates no message.
async function request(plugin, sessionID, agent) {
  const system = await prepare(plugin, sessionID, agent);
  if (agent !== "title") {
    await complete(plugin, sessionID, agent === "compaction"
      ? { summary: true, mode: "compaction" } : {});
  }
  return system;
}

const failure = { error: { name: "ApiError", data: { message: "503" } } };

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
    assert.match(main[0], /only task is to write a session title or compact/, "a title request ignores it");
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
  await plugin["chat.params"]({ sessionID: "s", agent: "title" }, {});
  await plugin["chat.params"](
    { sessionID: "s", agent: "build", message: { id: "u0" } }, {});
  await complete(plugin, "s");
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
  assert.deepEqual(context, ["<<<FAKE passive memory>>>"],
    "a reservation gives the compaction its memory");
  assert.deepEqual(await request(plugin, "s", "compaction"), []);
  const main = await request(plugin, "s", "build");
  assert.equal(main.length, 1);
  assert.match(main[0], /no memory to conversation requests/);
  assert.doesNotMatch(main[0], /FAKE passive memory/);
  assert.deepEqual(hubCalls().map((c) => [c.tool, c.arguments.reserve]),
    [["prefetch", true], ["prefetch", false]], "nothing is acknowledged");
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

await check("AC1: a failed request does not count as delivery", async () => {
  const plugin = await fresh();
  assert.equal((await request(plugin, "s", "title")).length, 1);
  assert.equal((await prepare(plugin, "s", "build")).length, 1);
  assert.equal((await prepare(plugin, "s", "build")).length, 1, "the retry");
  await complete(plugin, "s");
  assert.equal((await request(plugin, "s", "build")).length, 0);
});

// OpenCode 1.18.3 records no error on a context overflow that starts
// compaction: the message completes, without a finish reason.
await check("AC1: completed without a finish reason is not delivery",
  async () => {
    const plugin = await fresh();
    assert.equal((await prepare(plugin, "s", "build")).length, 1);
    await complete(plugin, "s", { finish: undefined });
    assert.equal((await request(plugin, "s", "build")).length, 1);
    assert.equal((await request(plugin, "s", "build")).length, 0);
  });

// One OpenCode step of the current turn: a new assistant message with the
// same parentID. Returns how many notice lines the step carried.
async function step(plugin, extra) {
  const system = await prepare(plugin, "s", "build");
  await complete(plugin, "s", extra);
  return system.length;
}

for (const steps of [1, 12]) {
  await check("AC1: " + steps + " tool steps then an answer", async () => {
    const plugin = await fresh();
    for (let i = 0; i < steps; i += 1) {
      assert.equal(await step(plugin, { finish: "tool-calls" }), 1, "step " + i);
    }
    assert.equal(await step(plugin), 1, "the answer step");
    turns.set("s", "u1");
    assert.equal(await step(plugin), 0);
    turns.clear();
  });
}

await check("AC1: a tool step then an abort is not delivery", async () => {
  const plugin = await fresh();
  assert.equal(await step(plugin, { finish: "tool-calls" }), 1);
  assert.equal(await step(plugin, { finish: undefined,
    error: { name: "MessageAbortedError", data: { message: "aborted" } } }), 1);
  turns.set("s", "u1");
  assert.equal(await step(plugin), 1);
  turns.set("s", "u2");
  assert.equal(await step(plugin), 0);
  turns.clear();
});

await check("AC1: replaced turns do not use up the notice", async () => {
  // A new prompt or a compaction can end a turn after a tool step.
  const plugin = await fresh();
  for (let i = 0; i < 5; i += 1) {
    turns.set("s", "u" + i);
    assert.equal(await step(plugin, { finish: "tool-calls" }), 1, "turn " + i);
  }
  turns.clear();
});

await check("AC1: an unknown finish reason is not delivery", async () => {
  const plugin = await fresh();
  assert.equal(await step(plugin, { finish: "unknown" }), 1);
  turns.set("s", "u1");
  assert.equal(await step(plugin), 1);
  turns.set("s", "u2");
  assert.equal(await step(plugin), 0);
  turns.clear();
});

await check("AC1: with no reply events the line stops after a few turns",
  async () => {
    const plugin = await fresh();
    const carried = [];
    for (let i = 0; i < 8; i += 1) {
      turns.set("s", "u" + i);
      carried.push((await prepare(plugin, "s", "build")).length);
    }
    assert.deepEqual(carried.slice(0, 3), [1, 1, 1]);
    assert.ok(carried.filter(Boolean).length <= 4, carried.join());
    assert.equal(carried[7], 0);
    turns.clear();
  });

await check("AC1: many retries of one turn keep the line", async () => {
  const plugin = await fresh();
  for (let i = 0; i < 6; i += 1) {
    assert.equal((await prepare(plugin, "s", "build")).length, 1, "try " + i);
  }
});

await check("AC1: a title line and another abstention is not delivery",
  async () => {
    const plugin = await fresh();
    assert.equal((await request(plugin, "s", "title")).length, 1);
    setHub("empty");
    assert.equal((await request(plugin, "s", "build")).length, 0);
    setHub("postgres");
    assert.equal((await request(plugin, "s", "build")).length, 1);
    assert.equal((await request(plugin, "s", "build")).length, 0);
  });

await check("AC1: an aborted message does not count", async () => {
  const plugin = await fresh();
  assert.equal((await prepare(plugin, "s", "build")).length, 1);
  await complete(plugin, "s", { error: { name: "MessageAbortedError",
    data: { message: "aborted" } } });
  turns.set("s", "u1");
  assert.equal((await request(plugin, "s", "build")).length, 1);
  assert.equal((await request(plugin, "s", "build")).length, 0);
  turns.clear();
});

await check("AC1: a provider that always fails gets a bounded repeat",
  async () => {
    const plugin = await fresh();
    let total = 0;
    for (let i = 0; i < 25; i += 1) {
      turns.set("s", "u" + i);
      total += (await prepare(plugin, "s", "build")).length;
      await complete(plugin, "s", failure);
    }
    assert.equal(total, 10);
    turns.clear();
  });

await check("AC1: two children are told separately", async () => {
  const plugin = await fresh();
  for (const id of ["one", "two"]) {
    await plugin.event({ event: { type: "session.created",
      properties: { info: { id, parentID: "root" } } } });
  }
  assert.equal((await prepare(plugin, "one", "explore")).length, 1);
  assert.equal((await prepare(plugin, "two", "explore")).length, 1);
  await complete(plugin, "one");
  await complete(plugin, "two", failure);
  assert.equal((await request(plugin, "one", "explore")).length, 0);
  assert.equal((await request(plugin, "two", "explore")).length, 1);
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
