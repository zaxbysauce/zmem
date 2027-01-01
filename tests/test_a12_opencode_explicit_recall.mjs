#!/usr/bin/env node
// Issue #725: zmem_recall in hub mode uses the hub's recall tool.
// Run: node tests/test_a12_opencode_explicit_recall.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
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
  assert.match(out.message, /failed/);
  assert.doesNotMatch(out.message, /did not run/);
});

await check("a PostgreSQL hub says recall is unsupported", async () => {
  setHub("postgres");
  const out = await recall({});
  assert.equal(out.reason, "postgres-recall-unsupported");
  assert.match(out.message, /did not run/);
});

const ids = (out) => out.results.map((r) => r.id);

await check("global_limit 0 returns no user:global row", async () => {
  setHub("sqlite");
  for (const namespace of [undefined, "*"]) {
    const out = await recall({ query: "mixed", limit: 2, global_limit: 0,
      namespace });
    assert.deepEqual(ids(out), ["p0", "p1"]);
    assert.ok(!JSON.stringify([out.results, out.rendered])
      .includes("user:global"), "global row left");
    assert.equal(out.reason, "ok");
    assert.equal(out.global_rows_removed, 3);
    assert.deepEqual(out.candidate_ids, ["p0", "p1"]);
    assert.equal(out.injection_risk, 0, "counts a row that was not returned");
    assert.equal(out.omitted, 0);
  }
  assert.equal(hubCalls()[0].arguments.limit, 2);
});

await check("a positive global_limit caps the user:global rows", async () => {
  setHub("sqlite");
  const one = await recall({ query: "mixed", limit: 2, global_limit: 1 });
  assert.deepEqual(ids(one), ["p0", "p1", "g0"]);
  assert.equal(one.injection_risk, 1);
  // The hub matches at most 3, so a higher bound is named.
  const ten = await recall({ query: "mixed", limit: 1, global_limit: 10 });
  assert.deepEqual(ids(ten), ["p0", "g0", "g1", "g2"]);
  assert.equal(ten.global_limit_applied, 3);
});

await check("an explicit global_limit of 3 is a bound too", async () => {
  setHub("sqlite");
  const query = "what changed";
  for (const namespace of [undefined, "*"]) {
    const three = await recall({ query, limit: 1, global_limit: 3, namespace });
    // In all namespaces "limit" counts every ranked row, global ones too.
    assert.deepEqual(ids(three), namespace ? ["p0"] : ["p0", "g0", "g1", "g2"]);
    const unset = await recall({ query, limit: 1, namespace });
    assert.deepEqual(ids(unset),
      ["p0", "g0", "g1", "g2", "g0-old1", "g0-old2"]);
  }
  // More than 3 came back, so 3 was not the bound that applied.
  const ten = await recall({ query, limit: 1, global_limit: 10 });
  assert.equal(ten.count, 6);
  assert.equal(ten.global_limit_applied, undefined);
});

await check("the default bounds return every hub row", async () => {
  setHub("sqlite");
  const out = await recall({ query: "mixed" });
  assert.deepEqual(ids(out),
    ["p0", "p1", "p2", "p3", "p4", "g0", "g1", "g2"]);
  assert.equal(hubCalls()[0].arguments.limit, 5);
  assert.equal(out.global_limit_applied, undefined);
  assert.equal(out.global_rows_removed, undefined);
  assert.equal(out.message, undefined);
});

await check("an answer of removed rows only is not a no-match", async () => {
  setHub("sqlite");
  const out = await recall({ query: "only-global", global_limit: 0 });
  assert.deepEqual(out.results, []);
  assert.equal(out.reason, "global-limit");
  assert.equal(out.global_rows_removed, 2);
  assert.match(out.message, /^2 matching user:global rows/);
  assert.doesNotMatch(out.message, /can be missing/);
  assert.ok(!/"g[01]"/.test(JSON.stringify(out)), "id of a removed row");
});

await check("a removed card says that project rows can be missing",
  async () => {
    setHub("sqlite");
    const out = await recall({ query: "card", global_limit: 0 });
    assert.deepEqual(out.results, []);
    assert.equal(out.reason, "global-limit");
    assert.match(out.message, /Project rows .* can be missing/);
    assert.ok(!JSON.stringify(out).includes("g-card"));
    const kept = await recall({ query: "card", global_limit: 1 });
    assert.deepEqual(ids(kept), ["g-card"]);
    assert.equal(kept.message, undefined);
  });

await check("all namespaces: global rows on top do not hide project rows",
  async () => {
    setHub("sqlite");
    const ask = (more) => recall({ query: "crowded", namespace: "*", ...more });
    const none = await ask({ limit: 2, global_limit: 0 });
    assert.deepEqual(ids(none), ["p0", "p1"]);
    assert.equal(none.global_rows_removed, 10);
    assert.equal(none.message, undefined, "the answer has all rows it can");
    const few = await ask({ limit: 6, global_limit: 0 });
    assert.equal(few.count, 5);
    assert.match(few.message, /can be missing/);
    setHub("sqlite");
    await ask({ limit: 2, global_limit: 0 });
    assert.equal(hubCalls()[0].arguments.limit, 48);
    assert.deepEqual(ids(await ask({ limit: 5, global_limit: 3 })),
      ["g0", "g1", "g2", "p0", "p1"]);
    assert.deepEqual(ids(await ask({ limit: 2 })), ["g0", "g1"]);
    assert.equal(hubCalls()[2].arguments.limit, 2);
  });

await check("all namespaces: limit counts the ranked rows only", async () => {
  setHub("sqlite");
  const ask = (limit) => recall({ query: "extras", namespace: "*", limit,
    global_limit: 0 });
  const one = await ask(1);
  assert.deepEqual(ids(one), ["p0", "l0", "l3", "p0-old", "belief-head:b"]);
  assert.equal(one.message, undefined);
  const four = await ask(4); // 9 rows, but only 3 ranked ones
  assert.equal(four.count, 9);
  assert.match(four.message, /can be missing/);
});

await check("all namespaces: a card cut by limit is noted", async () => {
  setHub("sqlite");
  const ask = (query, limit) => recall({ query, namespace: "*", limit,
    global_limit: 1 });
  const cut = await ask("low-card", 1);
  assert.deepEqual(ids(cut), ["p0"]);
  assert.equal(cut.message,
    "Project rows that also match can be missing from this answer.");
  assert.equal(cut.global_rows_removed, undefined);
  const more = await ask("low-card-more", 1);
  assert.deepEqual(ids(more), ["p0"]);
  assert.equal(more.global_rows_removed, 1);
  assert.match(more.message, /^1 matching .* can be missing/);
  const both = await ask("low-card", 2);
  assert.deepEqual(ids(both), ["p0", "g-card"]);
  assert.equal(both.message, undefined);
});

await check("all namespaces: withheld extra rows do not count", async () => {
  setHub("sqlite");
  const ask = (limit) => recall({ query: "withheld", namespace: "*", limit,
    global_limit: 0 });
  assert.deepEqual(ids(await ask(2)), ["p0", "p1", "l0", "old"]);
  const three = await ask(3);
  assert.deepEqual(ids(three), ["p0", "p1", "l0", "old"]);
  assert.match(three.message, /can be missing/);
});

await check("a withheld version of a cut row is not shown", async () => {
  setHub("sqlite");
  const ask = (query, limit) => recall({ query, namespace: "*", limit,
    global_limit: 1 });
  const one = await ask("withheld-second", 1);
  assert.deepEqual(ids(one), ["p0"]);
  assert.doesNotMatch(one.rendered, /PREVIOUSLY/);
  const two = await ask("withheld-second", 2);
  assert.deepEqual(ids(two), ["p0", "p1", "p1-a", "p1-b"]);
  assert.match(two.rendered, /\[PREVIOUSLY\]/);
  // The versions of the kept row stay, also a withheld one.
  assert.deepEqual(ids(await ask("withheld-both", 1)), ["p0", "p0-a", "p0-b"]);
});

await check("an older hub: left-out withheld versions are counted",
  async () => {
    setHub("sqlite");
    const ask = (limit) => recall({ query: "withheld-kept", namespace: "*",
      limit, global_limit: 0 });
    const cut = await ask(1);
    assert.deepEqual(ids(cut), ["p1", "p1-a"]);
    assert.match(cut.message, /^2 withheld earlier versions were left out/);
    assert.equal((await ask(2)).message, undefined);
    // Its own newer row was cut, so the count does not name this version.
    const named = await recall({ query: "withheld-both", namespace: "*",
      limit: 1, global_limit: 1 });
    assert.equal(named.message, undefined);
  });

await check("the hub applies global_limit when it offers it", async () => {
  setHub("offers");
  for (const namespace of [undefined, "*"]) {
    const out = await recall({ query: "card", namespace, limit: 2,
      global_limit: 0 });
    assert.deepEqual(ids(out), ["p0", "p1"]);
    assert.equal(out.reason, "ok");
    assert.equal(out.message, undefined);
    assert.equal(out.global_rows_removed, undefined);
  }
  const calls = hubCalls();
  assert.equal(calls.length, 2, "one search for each question");
  for (const call of calls) {
    assert.equal(call.arguments.global_limit, 0);
    assert.equal(call.arguments.limit, 2, "the hub reads no extra rows");
  }
});

await check("a hub that offers it: the client cuts nothing", async () => {
  setHub("offers");
  const all = await recall({ query: "crowded", namespace: "*", limit: 4,
    global_limit: 2 });
  assert.deepEqual(ids(all), ["g0", "g1", "p0", "p1"]);
  assert.equal(all.message, undefined);
  const five = await recall({ query: "many-global", global_limit: 5 });
  assert.equal(five.count, 6, "no cap of 3 on the client");
  assert.equal(five.global_limit_applied, undefined);
  const both = await recall({ query: "withheld-kept", namespace: "*",
    limit: 1, global_limit: 0 });
  assert.deepEqual(ids(both), ["p1", "p1-a", "p1-b"]);
  assert.equal(both.message, undefined);
  const none = await recall({ query: "nothing", global_limit: 0 });
  assert.equal(none.reason, "no-match");
});

await check("no global_limit is sent when the caller sets none", async () => {
  for (const mode of ["sqlite", "offers"]) {
    setHub(mode);
    await recall({ query: "mixed" });
    await recall({ query: "mixed", namespace: "*" });
    await recall({ query: "mixed", namespace: "user:global",
      global_limit: 1 });
    const calls = hubCalls();
    assert.equal(calls.length, 3);
    for (const call of calls) {
      assert.ok(!("global_limit" in call.arguments), mode);
      assert.equal(call.arguments.limit, 5);
    }
  }
});

await check("global_limit does not hide why a recall failed", async () => {
  for (const [mode, reason] of [["postgres", "postgres-recall-unsupported"],
    ["unreachable", "hub-unreachable"]]) {
    setHub(mode);
    const out = await recall({ global_limit: 0 });
    assert.equal(out.reason, reason);
  }
});

await check("a kept row does not name a removed row", async () => {
  setHub("sqlite");
  const out = await recall({ query: "links", global_limit: 0 });
  assert.deepEqual(ids(out), ["p0", "p1", "p2", "p3"]);
  assert.ok(!JSON.stringify(out).includes("g0"), "id of a removed row");
  assert.match(out.rendered, /\[CONTESTED LINK\]- .*\[p1\]/);
  assert.match(out.rendered, /\[CONTESTED LINK: p0\]- .*\[p2\]/);
  const all = await recall({ query: "links" });
  assert.match(all.rendered, /\[CONTESTED LINK: g0\]- .*\[p1\]/);
});

await check("limit 0 returns no row and does not search", async () => {
  setHub("sqlite");
  const out = await recall({ query: "mixed", limit: 0 });
  assert.deepEqual(out.results, []);
  assert.equal(out.rendered, "");
  assert.equal(out.reason, "zero-limit");
  assert.match(out.message, /did not run/);
  assert.deepEqual(hubCalls(), []);
});

await check("global_limit in the user:global namespace", async () => {
  setHub("sqlite");
  const none = await recall({ query: "mixed", namespace: "user:global",
    global_limit: 0 });
  assert.deepEqual(none.results, []);
  assert.equal(none.reason, "zero-limit");
  assert.deepEqual(hubCalls(), []);
  // There the rows are the main result, which "limit" bounds.
  const some = await recall({ query: "mixed", namespace: "user:global",
    limit: 1, global_limit: 1 });
  assert.equal(some.count, 4);
});

await check("large hub rows stay inside the token budget", async () => {
  setHub("sqlite");
  const out = await recall({ query: "big", budget_tokens: 200 });
  assert.ok(out.tokens_used <= 200, "used " + out.tokens_used);
  assert.ok(out.omitted > 0 || out.budget_truncated > 0);
  assert.ok(JSON.stringify(out).length < 8000);
});

await check("the rendered fence stays inside the token budget", async () => {
  setHub("sqlite");
  let count = 0;
  for (const budget of [800, 900, 1000, 1400]) {
    const out = await recall({ query: "many", limit: 48, budget_tokens: budget });
    const rendered = Math.floor(out.rendered.length / 4);
    assert.ok(rendered <= budget, rendered + " > " + budget);
    count = out.count;
  }
  assert.ok(count >= 33 && count < 48, "rows " + count);
});

await check("each failure has its own reason and an honest message",
  async () => {
    setHub("sqlite");
    for (const [query, reason, certain] of [
      ["   ", "empty-query", true],
      ["nomcp", "mcp-package-missing", true],
      ["protocol", "protocol_incompatible", true],
      ["denied", "authorization_denied", true],
      ["deadline", "deadline_exceeded", false],
    ]) {
      const out = await recall({ query });
      assert.equal(out.reason, reason);
      assert.equal(/did not run/.test(out.message), certain, out.message);
    }
    const bad = path.join(scratch, "bad-token");
    fs.writeFileSync(bad, "{not json", "utf-8");
    process.env.ZMEM_MCP_TOKEN_FILE = bad;
    try {
      const out = await recall({});
      assert.equal(out.reason, "token-file-invalid");
      assert.match(out.message, /did not run/);
    } finally {
      delete process.env.ZMEM_MCP_TOKEN_FILE;
    }
  });

await check("unreadable rows are skipped and counted", async () => {
  setHub("sqlite");
  for (const bounds of [{}, { global_limit: 10 }]) {
    const out = await recall({ query: "junk", ...bounds });
    assert.deepEqual(out.results.map((r) => r.id), ["a12-row"]);
    assert.equal(out.skipped_rows, 5);
  }
});

await check("an injection-risk row is counted and marked", async () => {
  setHub("sqlite");
  const out = await recall({ query: "risk" });
  assert.equal(out.injection_risk, 1);
  assert.match(out.rendered, /INJECTION RISK/);
});

await check("a limit above the hub cap is reported", async () => {
  setHub("sqlite");
  assert.equal((await recall({ limit: 50 })).limit_applied, 48);
  assert.equal((await recall({ limit: 48 })).limit_applied, undefined);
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
