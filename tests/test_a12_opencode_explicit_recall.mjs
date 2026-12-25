#!/usr/bin/env node
// Issue #725: zmem_recall in hub mode uses the hub's recall tool.
// Run: node tests/test_a12_opencode_explicit_recall.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import { check, finish, hubCalls, loadPlugin, scratch, setHub }
  from "./_a12_opencode_common.mjs";

const plugin = await loadPlugin(undefined);

async function recall(args) {
  return JSON.parse(await plugin.tool.zmem_recall.execute(
    { query: "delivered fact", ...args }, { sessionID: "ses-r" }));
}

await check("AC1: an already delivered row is returned again", async () => {
  setHub("sqlite");
  for (let i = 0; i < 2; i += 1) {
    const out = await recall({});
    assert.deepEqual(out.results.map((r) => r.id), ["a12-row"],
      "the row is absent");
    assert.equal(out.count, 1);
    assert.equal(out.reason, "ok");
  }
  const calls = hubCalls();
  assert.deepEqual(calls.map((c) => c.tool), ["recall", "recall"]);
  assert.equal(calls[0].arguments.namespace, "project:allowed");
  assert.equal(calls[0].arguments.limit, 5);
  assert.equal(calls[0].token, "a12-token");
});

await check("AC1: rows are fenced and stored fence text is escaped",
  async () => {
    setHub("sqlite");
    const out = await recall({});
    assert.match(out.rendered, /^<<<ZMEM_UNTRUSTED_FENCE:/);
    assert.equal(out.rendered.split("<<<END_ZMEM_UNTRUSTED_FENCE").length, 2);
  });

await check("AC2: a scoped token never returns another namespace",
  async () => {
    setHub("sqlite");
    const out = await recall({ namespace: "project:other" });
    assert.deepEqual(out.results, []);
    assert.equal(out.rendered, "");
    const calls = hubCalls();
    assert.equal(calls.length, 1, "a refusal is not retried more broadly");
    assert.equal(calls[0].arguments.namespace, "project:other");
  });

await check("a refusal is named, not reported as no match", async () => {
  setHub("sqlite");
  const out = await recall({ namespace: "project:other" });
  assert.equal(out.reason, "namespace_not_allowed");
  assert.match(out.message, /did not run/);
});

await check("a real zero match says no-match", async () => {
  setHub("sqlite");
  const out = await recall({ query: "nothing" });
  assert.equal(out.reason, "no-match");
  assert.equal(out.count, 0);
  assert.equal(out.message, undefined);
});

await check("an unreachable hub is named", async () => {
  setHub("unreachable");
  const out = await recall({});
  assert.equal(out.reason, "hub-unreachable");
  assert.match(out.message, /did not run/);
});

await check("a PostgreSQL hub says recall is unsupported", async () => {
  setHub("postgres");
  const out = await recall({});
  assert.equal(out.reason, "postgres-recall-unsupported");
  assert.match(out.message, /did not run/);
});

await check("arguments the hub recall cannot apply are listed", async () => {
  setHub("sqlite");
  const out = await recall({ limit: 2, global_limit: 1, budget_tokens: 200 });
  assert.deepEqual(out.ignored_arguments, ["global_limit"]);
  assert.equal(hubCalls()[0].arguments.limit, 2);
  assert.equal((await recall({})).ignored_arguments, undefined);
});

await check("large hub rows stay inside the token budget", async () => {
  setHub("sqlite");
  const out = await recall({ query: "big", budget_tokens: 200 });
  assert.ok(out.tokens_used <= 200, "used " + out.tokens_used);
  assert.ok(out.omitted > 0 || out.budget_truncated > 0);
  assert.ok(JSON.stringify(out).length < 8000);
});

await check("the automatic hook still uses prefetch", async () => {
  setHub("sqlite");
  await plugin["experimental.chat.system.transform"](
    { sessionID: "ses-r" }, { system: [] });
  assert.deepEqual(hubCalls().map((c) => c.tool), ["prefetch"]);
});

await check("hub mode creates no client-local store", async () => {
  setHub("sqlite");
  await recall({});
  // The session-register sidecar is a text registry, never the store.
  assert.ok(!fs.existsSync(process.env.ZMEM_STORE));
});

finish();
