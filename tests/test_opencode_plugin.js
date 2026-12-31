#!/usr/bin/env node
// test_opencode_plugin.js — OpenCode adapter plugin tests (issue #66 AC3).
//
// Drives the REAL opencode-plugin/index.mjs (dynamic ESM import so the
// plugin's package-relative `@opencode-ai/plugin` import resolves through
// opencode-plugin/node_modules) plus the REAL python bridge against a
// TEMP scratch store (never the box store). Covers the six issue-named
// tests plus the plan-mandated lifecycle/unsessioned/tool-shape/parity
// tests.
//
// Run: node tests/test_opencode_plugin.js   (exit 0 = all pass)

"use strict";
require("./_store_guard.js"); // issue #244 isolation guard

const { spawnSync } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { pathToFileURL } = require("url");
// The default skills list follows CLAUDE_CONFIG_DIR: clear an inherited one.
delete process.env.CLAUDE_CONFIG_DIR;

const REPO = path.resolve(__dirname, "..");
const PLUGIN_URL = pathToFileURL(
  path.join(REPO, "opencode", "-plugin", "index.mjs").replace(
    path.join("opencode", "-plugin"), path.join("opencode-plugin")))
  .href;
const FIXTURES = path.join(REPO, "tests", "fixtures", "opencode");
const PYTHON = process.platform === "win32" ? "python" : "python3";

let passed = 0;
let failed = 0;
const failures = [];

function ok(name, cond, detail) {
  if (cond) {
    passed++;
    console.log("  PASS  " + name);
  } else {
    failed++;
    failures.push(name + (detail ? " :: " + detail : ""));
    console.log("  FAIL  " + name + (detail ? " :: " + detail : ""));
  }
}

function scratchDir(label) {
  const dir = fs.mkdtempSync(
    path.join(os.tmpdir(), "zmem-oc-plugin-" + label + "-"));
  return dir;
}

function pinStore(dir) {
  process.env.ZMEM_STORE = path.join(dir, "store.sqlite");
  process.env.ZMEM_DATA = dir;
  process.env.ZMEM_MODELS_DIR = path.join(dir, "missing-models");
  process.env.ZMEM_MODEL_AUTODOWNLOAD = "0";
  // Pin the scoring clock to the fixture's fixed timestamp: _score embeds
  // a recency component computed from NOW, so without this pin the parity
  // legs drift against the committed fixture as wall-clock time passes
  // (same pin as the envelope generator; the host canary strips it).
  process.env.ZMEM_TEST_NOW = "2026-09-10T00:00:00Z";
  // Issue #511: the recall fence now carries a per-render token; pin it so
  // the rendered bytes stay comparable against the committed fixture (same
  // pin as the envelope generator).
  process.env.ZMEM_FENCE_TOKEN = "ocparity66";
}

function seedFixtureRows() {
  // Seed via the generator's shared helper so the parity target is the
  // exact fixture row set (fixed UUIDs + timestamps).
  const script = [
    "import sys, os",
    "sys.path.insert(0, r'" + FIXTURES.replace(/\\/g, "\\\\") + "')",
    "import generate_expected_envelope as G",
    "G.seed_opencode_fixture_store(os.environ['ZMEM_STORE'])",
  ].join("\n");
  const res = spawnSync(PYTHON, ["-c", script], {
    encoding: "utf-8", timeout: 120000,
  });
  if (res.status !== 0) {
    throw new Error("seed failed: " + (res.stderr || "").slice(-400));
  }
}

function readJsonLines(file) {
  return fs.readFileSync(file, "utf-8").split("\n")
    .filter((l) => l.trim()).map((l) => JSON.parse(l));
}

async function main() {
  const mod = await import(PLUGIN_URL);
  const sdkUrl = pathToFileURL(path.join(REPO, "opencode-plugin", "node_modules",
    "@opencode-ai", "sdk", "dist", "client.js")).href;
  const sdk = await import(sdkUrl);

  const CAPTURE_SOURCE_CREATED_MS = Date.parse("2026-09-10T00:00:00.123Z");
  let fixtureCreatedMs = CAPTURE_SOURCE_CREATED_MS;
  const fixtureMessages = [];
  const fixtureClient = sdk.createOpencodeClient({
    baseUrl: "http://fixture.invalid",
    fetch: async (request) => {
      fixtureMessages.push(request);
      const segments = new URL(request.url).pathname.split("/").filter(Boolean);
      const sessionID = decodeURIComponent(segments[1] || "");
      const messageID = decodeURIComponent(segments[3] || "");
      return new Response(JSON.stringify({ info: { id: messageID, sessionID,
        time: { created: fixtureCreatedMs } } }), {
        status: 200, headers: { "content-type": "application/json" },
      });
    },
  });

  // --- testSelectedProbeOnly ------------------------------------------------
  {
    const probeV1 = JSON.parse(
      fs.readFileSync(path.join(FIXTURES, "probe-v1.json"), "utf-8"));
    const probeV2 = JSON.parse(
      fs.readFileSync(path.join(FIXTURES, "probe-v2.json"), "utf-8"));
    const expected = fs.readFileSync(
      path.join(FIXTURES, "probe-expected.json"), "utf-8");
    const expectedObj = JSON.parse(expected);
    ok("testSelectedProbeOnly: probe-v1 carries selected=true",
      probeV1.selected === true);
    ok("testSelectedProbeOnly: probe-v2 carries selected=false",
      probeV2.selected === false);
    ok("testSelectedProbeOnly: expected fixture names probe-v1 selected",
      expectedObj.selected === "probe-v1");
    ok("testSelectedProbeOnly: expected fixture names probe-v2 rejected",
      expectedObj.rejected === "probe-v2");
    const literal = '{"selected":"probe-v1","rejected":"probe-v2",'
      + '"probe_date":"2026-09-10","version":"1.0.0","callbacks":'
      + '["system.transform","session.compacting","event"],'
      + '"event_name":"session.compacting","session_fields":["id","worktree"],'
      + '"transcript_shape":{"info":{},"parts":[]}}\n';
    ok("testSelectedProbeOnly: probe-expected.json byte-exact",
      expected === literal);
  }

  // --- module surface -------------------------------------------------------
  ok("plugin exports buildOpenCodeEnv", typeof mod.buildOpenCodeEnv === "function");
  ok("plugin exports runInjection", typeof mod.runInjection === "function");
  ok("plugin exports runCapture", typeof mod.runCapture === "function");
  ok("plugin exports resolveCaptureIdentity",
    typeof mod.resolveCaptureIdentity === "function");
  ok("identity response body cap is 1 MiB",
    mod.CAPTURE_IDENTITY_MAX_RESPONSE_BYTES === 1024 * 1024);
  ok("plugin exports drainPending", typeof mod.drainPending === "function");
  ok("plugin exports normalizeOpenCodeMessage",
    typeof mod.normalizeOpenCodeMessage === "function");
  ok("pending event cap is 32", mod.OPENCODE_PENDING_EVENT_CAP === 32);

  // --- stable automatic capture identity ------------------------------------
  {
    const source = { sessionID: "session-stable", messageID: "message-stable",
      callID: "call-stable" };
    const created = CAPTURE_SOURCE_CREATED_MS;
    const firstId = mod.captureOperationId(source, created);
    const retryId = mod.captureOperationId({ ...source }, created);
    const otherCallId = mod.captureOperationId({ ...source, callID: "call-other" },
      created);
    const forgedId = mod.captureOperationId({ ...source,
      capture_op_id: "00000000-0000-4000-8000-000000000000" }, created);
    const timestampHex = BigInt(created).toString(16).padStart(12, "0");
    ok("capture identity is UUIDv7 with exact source creation milliseconds",
      /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(firstId)
      && firstId.split("-").slice(0, 2).join("") === timestampHex);
    ok("capture identity is stable across same-call retries", firstId === retryId);
    ok("same-content calls remain distinct by trusted callID",
      firstId !== otherCallId);
    ok("model-supplied identity fields are ignored", firstId === forgedId);
    ok("capture identity refuses missing IDs or timestamp",
      mod.captureOperationId({ ...source, callID: "" }, created) === ""
      && mod.captureOperationId(source, undefined) === "");

    fixtureMessages.length = 0;
    const configuredFetch = fixtureClient.session._client.getConfig().fetch;
    const identity = await mod.resolveCaptureIdentity(source, fixtureClient,
      { ZMEM_HERMES_MODE: "local", ZMEM_REMOTE_URL: "configured-but-overridden" });
    ok("local capture identity uses verified SDK message timestamp",
      identity.capture_op_id === firstId
      && identity.capture_source_ts === "2026-09-10T00:00:00.123Z");
    ok("one source identity lookup uses trusted session and message IDs",
      fixtureMessages.length === 1
      && new URL(fixtureMessages[0].url).pathname.includes(source.sessionID)
      && new URL(fixtureMessages[0].url).pathname.includes(source.messageID)
      && fixtureMessages[0].signal instanceof AbortSignal);
    ok("bounded override preserves configured SDK fetch",
      fixtureClient.session._client.getConfig().fetch === configuredFetch);
    const identityRetry = await mod.resolveCaptureIdentity(source, fixtureClient,
      { ZMEM_HERMES_MODE: "local" });
    ok("verified source timestamp and ID repeat for the same call",
      identityRetry.capture_op_id === identity.capture_op_id
      && identityRetry.capture_source_ts === identity.capture_source_ts
      && fixtureMessages.length === 2);
    const beforeFleet = fixtureMessages.length;
    const fleetIdentity = await mod.resolveCaptureIdentity(source, fixtureClient,
      { ZMEM_REMOTE_URL: "http://fleet.invalid/mcp" });
    ok("fleet URL precedence skips local source timestamp lookup",
      Object.keys(fleetIdentity).length === 0
      && fixtureMessages.length === beforeFleet);
    const explicitFleetIdentity = await mod.resolveCaptureIdentity(source,
      fixtureClient, { ZMEM_HERMES_MODE: "mcp" });
    ok("explicit MCP mode also skips local source timestamp lookup",
      Object.keys(explicitFleetIdentity).length === 0
      && fixtureMessages.length === beforeFleet);
    const unavailable = await mod.resolveCaptureIdentity(source, {
      session: { message: async () => ({ data: { info: {
        id: "wrong-message", sessionID: source.sessionID,
        time: { created } } } }) },
    }, { ZMEM_HERMES_MODE: "local" });
    ok("local lookup mismatch returns typed unavailable marker",
      unavailable.capture_identity_unavailable === true
      && !("capture_op_id" in unavailable));
    const olderHost = await mod.resolveCaptureIdentity(
      { sessionID: source.sessionID, messageID: source.messageID }, fixtureClient,
      { ZMEM_HERMES_MODE: "local" });
    ok("older host without callID preserves unkeyed behavior",
      Object.keys(olderHost).length === 0
      && fixtureMessages.length === beforeFleet);
  }

  // --- bounded actual SDK success and error bodies ---------------------------
  {
    const source = { sessionID: "bounded-session", messageID: "bounded-message",
      callID: "bounded-call" };
    const totalChunks = 16;
    const chunkBytes = 256 * 1024;
    for (const [name, status, declared, bodyless] of [
      ["success", 200, false, false], ["error", 500, false, false],
      ["declared oversize", 200, true, false], ["invalid bodyless", 204, false, true],
    ]) {
      let fetchCalls = 0;
      let chunks = 0;
      let cancelStream;
      const cancelled = new Promise(resolve => { cancelStream = resolve; });
      const client = sdk.createOpencodeClient({
        baseUrl: "http://bounded.fixture.invalid",
        fetch: async () => {
          fetchCalls += 1;
          const body = new ReadableStream({
            pull(controller) {
              if (chunks === totalChunks) return controller.close();
              chunks += 1;
              controller.enqueue(new Uint8Array(chunkBytes).fill(32));
            },
            cancel() { cancelStream(true); },
          });
          const headers = { "content-type": "application/json" };
          if (declared) headers["content-length"] = String(totalChunks * chunkBytes);
          const response = new Response(body, { status: bodyless ? 200 : status, headers });
          // A native Response will not let an invalid 204 carry a body.
          if (bodyless) Object.defineProperty(response, "status", { value: status });
          return response;
        },
      });
      const identity = await mod.resolveCaptureIdentity(source, client,
        { ZMEM_HERMES_MODE: "local" });
      let timer;
      const didCancel = await Promise.race([cancelled,
        new Promise(resolve => { timer = setTimeout(() => resolve(false), 1000); })]);
      clearTimeout(timer);
      ok("bounded " + name + " body is cancelled before full buffering",
        identity.capture_identity_unavailable === true
        && !("capture_op_id" in identity) && fetchCalls === 1 && didCancel
        && chunks < totalChunks && (!(declared || bodyless) || chunks <= 1));
    }
    let deadlineObserved = false;
    const deadlineClient = sdk.createOpencodeClient({
      baseUrl: "http://deadline.fixture.invalid",
      fetch: request => new Promise((_, reject) => {
        const timer = setTimeout(() => reject(new Error("deadline did not fire")), 2000);
        request.signal.addEventListener("abort", () => {
          clearTimeout(timer);
          deadlineObserved = request.signal.reason?.name === "TimeoutError";
          reject(request.signal.reason);
        }, { once: true });
      }),
    });
    const deadlineIdentity = await mod.resolveCaptureIdentity(source, deadlineClient,
      { ZMEM_HERMES_MODE: "local" });
    ok("identity lookup observes its deadline and returns unavailable",
      deadlineObserved && deadlineIdentity.capture_identity_unavailable === true);
  }

  // --- buildOpenCodeEnv -----------------------------------------------------
  {
    const env = mod.buildOpenCodeEnv({
      storeDirectory: "/tmp/oc-store",
      worktree: "/tmp/oc-wt",
      sessionId: "sess-oc-1",
    });
    ok("buildOpenCodeEnv ZMEM_HOST=opencode", env.ZMEM_HOST === "opencode");
    ok("buildOpenCodeEnv ZMEM_TIER0=native", env.ZMEM_TIER0 === "native");
    ok("buildOpenCodeEnv ZMEM_DATA from storeDirectory",
      env.ZMEM_DATA === "/tmp/oc-store");
    ok("buildOpenCodeEnv ZMEM_PROJECT from worktree",
      env.ZMEM_PROJECT === "/tmp/oc-wt");
    ok("buildOpenCodeEnv ZMEM_SESSION", env.ZMEM_SESSION === "sess-oc-1");
    ok("buildOpenCodeEnv transcripts default",
      env.ZMEM_OPENCODE_TRANSCRIPTS
        === path.join(path.normalize("/tmp/oc-store"), "transcripts",
                      "opencode"));
    ok("buildOpenCodeEnv skills dirs carry all four hosts",
      env.ZMEM_SKILLS_DIRS.split(path.delimiter).length === 4
      && env.ZMEM_SKILLS_DIRS.includes("opencode"));
  }

  // --- tool registration (via the live plugin factory) ----------------------
  let hooks = null;
  {
    const input = { worktree: "/tmp/oc-wt", directory: "/tmp/oc-wt",
      client: fixtureClient };
    hooks = await mod.default(input, {});
    ok("plugin factory returns hook map",
      hooks !== null && typeof hooks === "object");
    ok("plugin registers experimental.chat.system.transform",
      typeof hooks["experimental.chat.system.transform"] === "function");
    ok("plugin registers experimental.session.compacting",
      typeof hooks["experimental.session.compacting"] === "function");
    ok("plugin registers the event observer",
      typeof hooks.event === "function");
    ok("plugin registers zmem_recall tool",
      hooks.tool && hooks.tool.zmem_recall !== undefined);
    ok("plugin registers zmem_session_start tool",
      hooks.tool && hooks.tool.zmem_session_start !== undefined);
    ok("plugin registers zmem_add tool",
      hooks.tool && hooks.tool.zmem_add !== undefined);
  }

  // --- testToolSchemas --------------------------------------------------------
  {
    const recall = hooks.tool.zmem_recall;
    const start = hooks.tool.zmem_session_start;
    const add = hooks.tool.zmem_add;
    const recallArgs = (recall && recall.args) || (recall && recall.input
      && recall.input.args) || {};
    ok("testToolSchemas: zmem_recall declares query",
      "query" in recallArgs);
    ok("testToolSchemas: zmem_recall declares namespace/session_id/limits",
      "namespace" in recallArgs && "session_id" in recallArgs
      && "limit" in recallArgs && "global_limit" in recallArgs
      && "budget_tokens" in recallArgs);
    const startArgs = (start && start.args) || (start && start.input
      && start.input.args) || {};
    ok("testToolSchemas: zmem_session_start declares namespace/session_id",
      "namespace" in startArgs && "session_id" in startArgs);
    ok("testToolSchemas: zmem_session_start has NO query arg",
      !("query" in startArgs));
    const addArgs = (add && add.args) || (add && add.input
      && add.input.args) || {};
    ok("testToolSchemas: zmem_add keeps provenance host-owned",
      "type" in addArgs && "content" in addArgs && "namespace" in addArgs
      && !("source_ref" in addArgs) && !("session_id" in addArgs)
      && !("capture_op_id" in addArgs));
  }

  // --- bridge parity + envelopes (REAL bridge + REAL selector) --------------
  {
    const dir = scratchDir("parity");
    pinStore(dir);
    seedFixtureRows();
    const envelope = await mod.runInjection({
      query: "stash pop",
      moment: "user_prompt",
      namespace: "project:opencode",
      session_id: "00000000-0000-4000-8000-000000000660",
      budget_tokens: 1500,
    });
    const fixture = JSON.parse(
      fs.readFileSync(path.join(FIXTURES, "expected-envelope.json"),
                      "utf-8"));
    ok("testRenderedFenceParity: reason injected",
      envelope.reason === "injected");
    ok("testRenderedFenceParity: rendered bytes match fixture",
      envelope.rendered === fixture.rendered);
    ok("testRenderedFenceParity: candidate ids match fixture",
      JSON.stringify(envelope.candidate_ids)
        === JSON.stringify(fixture.candidate_ids));
    const required = ["results", "count", "omitted", "reason", "excluded",
      "candidate_ids", "tokens_used", "tokens_budget", "budget_dropped",
      "budget_admission", "budget_truncated", "budget_dropped_protected",
      "arms", "rendered"];
    ok("testRenderedFenceParity: every required envelope key present",
      required.every((k) => k in envelope));
    ok("testRenderedFenceParity: excluded is [] when empty",
      Array.isArray(envelope.excluded) && envelope.excluded.length === 0);

    // below-bar `none` signal omitted: a conf-0.3 none-signal row never
    // renders (seed one and confirm it stays out of candidate_ids).
    const low = spawnSync(PYTHON, ["-c", [
      "import sys, os, json",
      "sys.path.insert(0, r'" + path.join(REPO, "skills", "memory",
        "scripts").replace(/\\/g, "\\\\") + "')",
      "import storelib",
      "conn = storelib.connect()",
      "storelib.schema.init_db(conn)",
      "storelib.schema.migrate(conn)",
      "res = storelib.add_memory(conn, namespace='project:opencode',"
      + " type_='fact',",
      "  content='stash pop related none-signal row', signal='none',",
      "  now='2026-09-10T00:00:00Z', skip_dedup=True)",
      "print(json.dumps({'id': str(res)}))",
      "conn.close()",
    ].join("\n")], { encoding: "utf-8", timeout: 120000 });
    let lowRowId = "";
    try {
      lowRowId = JSON.parse(String(low.stdout || "")
        .trim().split("\n").pop()).id;
    } catch { lowRowId = ""; }
    ok("below-bar seed landed", low.status === 0 && lowRowId.length > 0,
      (low.stderr || "").slice(-200));
    if (low.status === 0) {
      const second = await mod.runInjection({
        query: "stash pop",
        moment: "user_prompt",
        namespace: "project:opencode",
        session_id: "00000000-0000-4000-8000-000000000660",
        budget_tokens: 1500,
      });
      ok("below-bar none@0.3 row id absent from candidate ids",
        !second.candidate_ids.includes(lowRowId));
      ok("below-bar fixture row id still present (discriminating leg)",
        second.candidate_ids.includes(
          "00000000-0000-4000-8000-000000000666"));
      ok("below-bar row content absent from rendered fence",
        second.rendered.indexOf("none-signal row") === -1);
    }
  }

  // --- testBridgeFailureIsEmptyEnvelope --------------------------------------
  {
    const dir = scratchDir("failopen");
    pinStore(dir);
    // An unwritable store target: point ZMEM_STORE at a path whose parent
    // is a FILE — connect() must fail -> bridge answers the empty envelope.
    const blocker = path.join(dir, "blocker");
    fs.writeFileSync(blocker, "x");
    process.env.ZMEM_STORE = path.join(blocker, "store.sqlite");
    const envelope = await mod.runInjection({
      query: "anything",
      moment: "user_prompt",
      namespace: "project:opencode",
      session_id: "sess-fail-open",
      budget_tokens: 1500,
    });
    const required = ["results", "count", "omitted", "reason", "excluded",
      "candidate_ids", "tokens_used", "tokens_budget", "budget_dropped",
      "budget_admission", "budget_truncated", "budget_dropped_protected",
      "arms", "rendered"];
    ok("testBridgeFailureIsEmptyEnvelope: empty envelope keys",
      required.every((k) => k in envelope));
    ok("testBridgeFailureIsEmptyEnvelope: count 0, rendered empty",
      envelope.count === 0 && envelope.rendered === "");
    ok("testBridgeFailureIsEmptyEnvelope: excluded []",
      Array.isArray(envelope.excluded) && envelope.excluded.length === 0);
    // Review R19/FB-019: the fail-open REASON must be observable, not just
    // the empty shape — a green-but-reasonless envelope would mask which
    // leg failed.
    ok("testBridgeFailureIsEmptyEnvelope: reason is bridge-error",
      envelope.reason === "bridge-error");
  }

  // --- unsessioned drives (plan F2) -------------------------------------------
  {
    const a = await mod.runInjection({ query: "x", moment: "user_prompt",
      budget_tokens: 1500 });
    const b = await mod.runInjection({ query: "x", moment: "user_prompt",
      budget_tokens: 1500 });
    ok("testUnsessionedClientsDoNotCrossDedupe: no-session envelopes",
      a.reason === "no-session" && b.reason === "no-session");
    ok("testUnsessionedClientsDoNotCrossDedupe: nothing rendered",
      a.rendered === "" && b.rendered === "");
    ok("testUnsessionedClientsDoNotCrossDedupe: no candidate ids",
      a.candidate_ids.length === 0 && b.candidate_ids.length === 0);
  }

  // --- tool execute returns the JSON string directly (plan F2) ----------------
  {
    const dir = scratchDir("toolshape");
    pinStore(dir);
    seedFixtureRows();
    const result = await hooks.tool.zmem_recall.execute(
      { query: "stash pop", namespace: "project:opencode",
        session_id: "00000000-0000-4000-8000-000000000660" },
      { sessionID: "00000000-0000-4000-8000-000000000660" });
    ok("testToolResultShape: execute returns a string",
      typeof result === "string");
    let parsed = null;
    try { parsed = JSON.parse(result); } catch { parsed = null; }
    ok("testToolResultShape: the string parses as the envelope",
      parsed !== null && typeof parsed === "object"
      && "rendered" in parsed && "candidate_ids" in parsed);
  }

  // --- explicit capture uses the ordinary local write contract -----------------
  {
    const dir = scratchDir("explicit-capture");
    pinStore(dir);
    const oldCaptureMode = process.env.ZMEM_HERMES_MODE;
    const oldCaptureMcpUrl = process.env.ZMEM_MCP_URL;
    const oldCaptureRemoteUrl = process.env.ZMEM_REMOTE_URL;
    process.env.ZMEM_HERMES_MODE = "local";
    delete process.env.ZMEM_MCP_URL;
    delete process.env.ZMEM_REMOTE_URL;
    fixtureMessages.length = 0;
    fixtureCreatedMs = Date.now();
    const result = await hooks.tool.zmem_add.execute({
      type: "fact", content: "OpenCode explicit capture test marker.",
      namespace: "project:opencode-capture", signal: "user",
    }, { sessionID: "oc-explicit-capture", messageID: "oc-message-1",
      callID: "oc-call-1" });
    let receipt = null;
    try { receipt = JSON.parse(result); } catch { receipt = null; }
    ok("zmem_add returns a structured local write receipt",
      receipt !== null && receipt.ok === true && typeof receipt.id === "string"
      && receipt.result === "stored", JSON.stringify(receipt));
    ok("zmem_add performs one trusted source-message lookup",
      fixtureMessages.length === 1
      && new URL(fixtureMessages[0].url).pathname.includes("oc-explicit-capture")
      && new URL(fixtureMessages[0].url).pathname.includes("oc-message-1"));
    const verify = spawnSync(PYTHON, ["-c", [
      "import sqlite3, sys",
      "conn=sqlite3.connect(sys.argv[1])",
      "row=conn.execute('SELECT source_ref, signal FROM memory WHERE id=?', (sys.argv[2],)).fetchone()",
      "print(repr(row))",
    ].join("; "), process.env.ZMEM_STORE, receipt && receipt.id || ""], {
      encoding: "utf-8", timeout: 30000, maxBuffer: 64 * 1024,
    });
    ok("zmem_add derives session provenance and retains signal",
      verify.status === 0 && String(verify.stdout || "").includes(
        "('session:oc-explicit-capture', 'user')"),
      String(verify.stderr || "").slice(-200));
    const missingSession = JSON.parse(await hooks.tool.zmem_add.execute({
      type: "fact", content: "must not become anonymous",
    }, {}));
    ok("zmem_add refuses an anonymous capture identity",
      missingSession.ok === false && missingSession.reason === "no-session");
    if (oldCaptureMode === undefined) delete process.env.ZMEM_HERMES_MODE;
    else process.env.ZMEM_HERMES_MODE = oldCaptureMode;
    if (oldCaptureMcpUrl === undefined) delete process.env.ZMEM_MCP_URL;
    else process.env.ZMEM_MCP_URL = oldCaptureMcpUrl;
    if (oldCaptureRemoteUrl === undefined) delete process.env.ZMEM_REMOTE_URL;
    else process.env.ZMEM_REMOTE_URL = oldCaptureRemoteUrl;
  }

  // --- source identity lookup failure is a typed local refusal ---------------
  {
    const dir = scratchDir("capture-identity-unavailable");
    pinStore(dir);
    const oldMode = process.env.ZMEM_HERMES_MODE;
    const oldMcp = process.env.ZMEM_MCP_URL;
    const oldRemote = process.env.ZMEM_REMOTE_URL;
    process.env.ZMEM_HERMES_MODE = "local";
    delete process.env.ZMEM_MCP_URL;
    delete process.env.ZMEM_REMOTE_URL;
    const badClient = sdk.createOpencodeClient({
      baseUrl: "http://identity-mismatch.fixture.invalid",
      fetch: async (request) => {
        const segments = new URL(request.url).pathname.split("/").filter(Boolean);
        return new Response(JSON.stringify({ info: { id: "wrong-message",
          sessionID: decodeURIComponent(segments[1] || ""),
          time: { created: CAPTURE_SOURCE_CREATED_MS } } }), {
          status: 200, headers: { "content-type": "application/json" },
        });
      },
    });
    const badHooks = await mod.default({ worktree: "/tmp/oc-wt",
      client: badClient }, {});
    const receipt = JSON.parse(await badHooks.tool.zmem_add.execute({
      type: "fact", content: "must not claim source identity",
    }, { sessionID: "oc-identity-fail", messageID: "oc-message-fail",
      callID: "oc-call-fail" }));
    ok("zmem_add returns an actual stored receipt when identity lookup fails",
      receipt.ok === true && receipt.result === "stored" && !!receipt.id
      && !receipt.op_id);
    ok("identity fallback uses the existing local store",
      fs.existsSync(process.env.ZMEM_STORE));
    if (oldMode === undefined) delete process.env.ZMEM_HERMES_MODE;
    else process.env.ZMEM_HERMES_MODE = oldMode;
    if (oldMcp === undefined) delete process.env.ZMEM_MCP_URL;
    else process.env.ZMEM_MCP_URL = oldMcp;
    if (oldRemote === undefined) delete process.env.ZMEM_REMOTE_URL;
    else process.env.ZMEM_REMOTE_URL = oldRemote;
  }

  // --- transform / compaction hooks --------------------------------------------
  {
    const dir = scratchDir("transform");
    pinStore(dir);
    seedFixtureRows();
    process.env.ZMEM_NAMESPACE = "project:opencode";
    const output = { system: ["base system prompt"] };
    await hooks["experimental.chat.system.transform"](
      { sessionID: "00000000-0000-4000-8000-000000000660", model: {} },
      output);
    ok("system transform appends exactly one rendered fence",
      output.system.length === 2 && output.system[1].length > 0);
    const output2 = { system: [] };
    await hooks["experimental.session.compacting"](
      { sessionID: "00000000-0000-4000-8000-000000000660" },
      { context: [], ...output2 });
    // compaction appends rendered to output.context; never a user prompt:
    const compactionOut = { context: ["prior context"] };
    await hooks["experimental.session.compacting"](
      { sessionID: "00000000-0000-4000-8000-000000000660" }, compactionOut);
    ok("testCompactionWritesContextOnly: compaction appends rendered to context",
      compactionOut.context.length === 2);
    ok("testCompactionWritesContextOnly: never writes a user prompt",
      !("system" in compactionOut) || compactionOut.system === undefined
      || compactionOut.system.length === 0);
  }

  // --- testTransformDrainsPendingOnce ------------------------------------------
  {
    const dir = scratchDir("drain");
    pinStore(dir);
    await hooks.event({ event: { type: "message.updated",
      sessionID: "sess-drain", info: { id: "m1" } } });
    await hooks.event({ event: { type: "message.updated",
      sessionID: "sess-drain", info: { id: "m2" } } });
    const first = mod.drainPending("sess-drain");
    const second = mod.drainPending("sess-drain");
    ok("testTransformDrainsPendingOnce: first drain returns both events",
      Array.isArray(first) && first.length === 2);
    ok("testTransformDrainsPendingOnce: second drain is empty",
      Array.isArray(second) && second.length === 0);
  }

  // --- pending-event cap ---------------------------------------------------------
  {
    for (let i = 0; i < mod.OPENCODE_PENDING_EVENT_CAP + 5; i++) {
      await hooks.event({ event: { type: "message.updated",
        sessionID: "sess-cap", seq: i } });
    }
    const drained = mod.drainPending("sess-cap");
    ok("pending queue capped at 32 (oldest dropped)",
      drained.length === mod.OPENCODE_PENDING_EVENT_CAP);
  }

  // --- Turn normalization parity (JS side) ----------------------------------------
  {
    const records = readJsonLines(path.join(FIXTURES, "session.jsonl"));
    const expectedBytes = fs.readFileSync(
      path.join(FIXTURES, "expected-turns.json"), "utf-8");
    const jsLines = records.map((r, i) =>
      JSON.stringify(mod.normalizeOpenCodeMessage(r, "session.jsonl", i)));
    ok("JS normalizer output equals expected-turns.json bytes",
      jsLines.join("\n") + "\n" === expectedBytes);
    const liveRecords = readJsonLines(
      path.join(FIXTURES, "live-session.jsonl"));
    const liveExpected = fs.readFileSync(
      path.join(FIXTURES, "expected-live-turns.json"), "utf-8");
    const jsLive = liveRecords.map((r, i) =>
      JSON.stringify(mod.normalizeOpenCodeMessage(r, "live-session.jsonl", i)));
    ok("JS normalizer handles live SDK shapes byte-identically",
      jsLive.join("\n") + "\n" === liveExpected);
  }

  // --- capture-engine lifecycle (plan F1) -------------------------------------------
  {
    const dir = scratchDir("capture");
    pinStore(dir);
    process.env.ZMEM_OPENCODE_TRANSCRIPTS = path.join(dir, "transcripts",
                                                      "opencode", "t.jsonl");
    mod._resetCaptureStateForTests();

    // interleaved assistant streams completing on time.completed (the SDK
    // Message carries NO status — the old fixture `status` vocabulary is
    // only a fallback shape, never the terminality signal)
    const mk = (id, parts, done) => ({
      type: "message.updated",
      sessionID: "sess-cap-engine",
      info: { id, sessionID: "sess-cap-engine", role: "assistant",
        time: done
          ? { created: 1767225600000, completed: 1767225600500 }
          : { created: 1767225600000 },
        worktree: "C:/oc", parts },
    });
    // interleaved sessions
    await hooks.event({ event: mk("msg-a", [{ type: "text", text: "a part 1" }], false) });
    await hooks.event({ event: mk("msg-b", [{ type: "text", text: "b part 1" }], false) });
    await hooks.event({ event: mk("msg-a", [{ type: "text", text: "a part 1" },
      { type: "text", text: "a part 2" }], false) });
    await hooks.event({ event: mk("msg-a", [{ type: "text", text: "a part 1" },
      { type: "text", text: "a part 2" }], true) });
    await hooks.event({ event: mk("msg-b", [{ type: "text", text: "b part 1" }], true) });

    const tPath = process.env.ZMEM_OPENCODE_TRANSCRIPTS;
    const turns = readJsonLines(tPath);
    ok("testInterleavedSessions: both sessions finalized",
      turns.length === 2);
    const aTurn = turns.find((t) => t.turn_uuid === "msg-a");
    const bTurn = turns.find((t) => t.turn_uuid === "msg-b");
    ok("testInterleavedSessions: independent streams",
      aTurn !== undefined && bTurn !== undefined
      && aTurn.blocks.length === 2 && bTurn.blocks.length === 1);
    ok("testCaptureOutOfOrderParts: parts aggregated in order",
      aTurn.blocks[0].text === "a part 1"
      && aTurn.blocks[1].text === "a part 2");

    // append-exactly-once: re-finalize a completed message
    await hooks.event({ event: mk("msg-a", [{ type: "text", text: "a part 1" },
      { type: "text", text: "a part 2" }], true) });
    ok("testAppendExactlyOnce: duplicate terminal event appends nothing",
      readJsonLines(tPath).length === 2);

    // terminal vs transform finalization (issue #724): a streaming assistant
    // message survives the system transform and archives once on completion.
    await hooks.event({ event: mk("msg-c", [{ type: "text", text: "c part 1" }], false) });
    const out3 = { system: [] };
    await hooks["experimental.chat.system.transform"](
      { sessionID: "sess-cap-engine", model: {} }, out3);
    ok("testTerminalVsTransformFinalization: running msg left open on transform",
      readJsonLines(tPath).length === 2);
    await hooks.event({ event: mk("msg-c", [{ type: "text", text: "c part 1" }], true) });
    let turnsNow = readJsonLines(tPath);
    ok("testTerminalVsTransformFinalization: finalized on completion",
      turnsNow.length === 3
      && turnsNow.some((t) => t.turn_uuid === "msg-c"));
    await hooks["experimental.chat.system.transform"](
      { sessionID: "sess-cap-engine", model: {} }, { system: [] });
    ok("testTerminalVsTransformFinalization: finalized exactly once",
      readJsonLines(tPath).length === 3);

    // persisted sequence across reload: a FRESH module instance (new
    // dynamic import with a cache-busting query) continues the seq, and —
    // round-2 review F2 — a REPLAYED uuid as the fresh instance's FIRST
    // append is suppressed (the id check runs after transcript hydration).
    const seqBefore = readJsonLines(tPath).slice(-1)[0].seq;
    const replayMsg = { info: { id: "msg-c", sessionID: "sess-cap-engine",
      role: "assistant", time: { created: 1767225600000 }, worktree:
      "C:/oc", parts: [{ type: "text", text: "c part 1" }] },
      parts: [{ type: "text", text: "c part 1" }] };
    const freshUrl = PLUGIN_URL + "?reload=" + Date.now();
    const fresh = await import(freshUrl);
    fresh._resetCaptureStateForTests();
    const replayed = fresh.appendTurn(replayMsg, "t.jsonl");
    const countAfterReplay = readJsonLines(tPath).length;
    ok("testPersistedSequenceAcrossReload: replayed uuid suppressed on reload",
      replayed === false && countAfterReplay === 3);
    const wrote = fresh.appendTurn(
      { info: { id: "msg-d", sessionID: "sess-cap-engine", role: "user",
        time: { created: 1767205600000 }, worktree: "C:/oc",
        parts: [{ type: "text", text: "d" }] },
        parts: [{ type: "text", text: "d" }] },
      "t.jsonl");
    ok("testPersistedSequenceAcrossReload: fresh instance appended",
      wrote === true);
    const finalTurns = readJsonLines(tPath);
    const dTurn = finalTurns.find((t) => t.turn_uuid === "msg-d");
    ok("testPersistedSequenceAcrossReload: seq continues from transcript",
      typeof dTurn.seq === "number" && dTurn.seq === seqBefore + 1);
  }

  // --- reviewer finding 1: the DIRECTORY contract end to end --------------
  // ZMEM_OPENCODE_TRANSCRIPTS names a DIRECTORY of *.jsonl files (the mining
  // contract); appendTurn must write <dir>/<session>.jsonl and mine-history
  // --source opencode must harvest those CANONICAL Turn records.
  {
    const dir = scratchDir("dircontract");
    pinStore(dir);
    const tdir = path.join(dir, "transcripts", "opencode");
    process.env.ZMEM_OPENCODE_TRANSCRIPTS = tdir; // directory, NOT a file
    mod._resetCaptureStateForTests();
    const captureHooks = await mod.default(
      { worktree: "/tmp/oc-wt" }, {});
    const mkEvt = (id, text) => ({
      type: "message.updated",
      sessionID: "sess-dir-contract",
      info: { id, sessionID: "sess-dir-contract", role: "user",
        time: { created: 1767225600000 }, worktree: "C:/oc", status:
        "completed",
        parts: [{ type: "text", text }] },
    });
    await captureHooks.event({ event: mkEvt("msg-dir-1",
      "no, use uv not pip") });
    // Round-3 G1: user turns finalize at the next message boundary —
    // send the session's second message to flush the first.
    await captureHooks.event({ event: mkEvt("msg-dir-2",
      "second message boundary") });
    const oneFile = fs.readdirSync(tdir).filter((f) => f.endsWith(".jsonl"));
    ok("transcript root is a DIRECTORY with one <session>.jsonl",
      fs.statSync(tdir).isDirectory() && oneFile.length === 1
      && oneFile[0] === "sess-dir-contract.jsonl");
    const harvested = spawnSync(PYTHON, [
      path.join(REPO, "skills", "memory", "scripts", "store.py"),
      "mine-history", "--source", "opencode",
      "--transcript-dir", tdir, "--json",
    ], { encoding: "utf-8", timeout: 180000,
      env: { ...process.env, PYTHONIOENCODING: "utf-8" } });
    let mined = null;
    try {
      const line = String(harvested.stdout || "").trim()
        .split("\n").filter((l) => l.startsWith("{")).pop();
      mined = line ? JSON.parse(line) : null;
    } catch { mined = null; }
    ok("mine-history harvests plugin-captured canonical Turns",
      harvested.status === 0 && mined !== null
      && Array.isArray(mined.candidates)
      && mined.candidates.length >= 1
      && typeof mined.candidates[0].message === "string"
      && mined.candidates[0].message.indexOf("uv") !== -1,
      (harvested.stderr || "").slice(-200));
    delete process.env.ZMEM_OPENCODE_TRANSCRIPTS;
  }

  // --- reviewer finding 2: worktree -> namespace propagation --------------
  // With ZMEM_NAMESPACE UNSET and no explicit namespace arg, a plugin drive
  // carrying input.worktree must resolve the PROJECT namespace (not
  // user:global) and recall the project-seeded row.
  {
    const dir = scratchDir("worktreens");
    pinStore(dir);
    // Build a real git worktree so host.resolve_namespace derives the
    // project key from its origin remote.
    const proj = path.join(dir, "proj");
    fs.mkdirSync(proj, { recursive: true });
    fs.writeFileSync(path.join(proj, "seed.txt"), "x", "utf-8");
    const g = (args) => spawnSync("git", args, { cwd: proj,
      encoding: "utf-8", timeout: 30000 });
    g(["init", "-q"]);
    g(["add", "."]);
    g(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
       "-m", "seed"]);
    g(["remote", "add", "origin",
       "https://example.com/oc-probe/ws-probe.git"]);
    // Seed a row in the namespace the resolver will derive.
    const seedNs = spawnSync(PYTHON, ["-c", [
      "import sys, os, json",
      "sys.path.insert(0, r'" + path.join(REPO, "skills", "memory",
        "scripts").replace(/\\/g, "\\\\") + "')",
      "import host, storelib",
      "ns = host.resolve_namespace(r'" + proj.replace(/\\/g, "\\\\")
        + "')",
      "conn = storelib.connect()",
      "storelib.schema.init_db(conn)",
      "storelib.schema.migrate(conn)",
      "r = storelib.add_memory(conn, namespace=ns, type_='fact',",
      "  content='worktree namespace probe row uv cache', signal='test',",
      "  confidence=0.9, now='2026-09-10T00:00:00Z', skip_dedup=True)",
      "print(json.dumps({'ns': ns, 'id': str(r)}))",
      "conn.close()",
    ].join("\n")], { encoding: "utf-8", timeout: 120000,
      env: { ...process.env, PYTHONIOENCODING: "utf-8" } });
    let nsInfo = null;
    try {
      nsInfo = JSON.parse(String(seedNs.stdout || "").trim()
        .split("\n").filter((l) => l.startsWith("{")).pop());
    } catch { nsInfo = null; }
    ok("worktree-namespace seed landed", seedNs.status === 0
      && nsInfo !== null && nsInfo.ns.startsWith("project:"),
      (seedNs.stderr || "").slice(-200));
    if (nsInfo) {
      delete process.env.ZMEM_NAMESPACE;
      const wsHooks = await mod.default(
        { worktree: proj, directory: proj }, {});
      const out = await wsHooks.tool.zmem_recall.execute(
        { query: "uv cache" }, { sessionID: "sess-ws-probe" });
      let env2 = null;
      try { env2 = JSON.parse(out); } catch { env2 = null; }
      ok("worktree recall resolves the PROJECT namespace (reviewer F2)",
        env2 !== null && env2.candidate_ids.includes(nsInfo.id),
        "ns=" + nsInfo.ns + " reason=" + (env2 && env2.reason));
    }
  }

  // --- feedback round: LIVE SDK envelope shapes (FB-001/R1) ------------------
  // The pinned SDK 1.18.3 nests payloads under `properties`
  // (EventMessageUpdated = {type, properties:{info: Message}};
  // EventMessagePartUpdated = {type, properties:{part}}); Message has NO
  // `status` — assistant terminality is time.completed. These legs feed the
  // event hook through the REAL host event vocabulary (not the fixture
  // shape) so the fixture-vs-live drift class (review R44) is pinned shut.
  {
    const dir = scratchDir("sdkenv");
    pinStore(dir);
    const tdir = path.join(dir, "transcripts", "opencode");
    process.env.ZMEM_OPENCODE_TRANSCRIPTS = tdir;
    mod._resetCaptureStateForTests();
    const sdkMsg = (id, role, extra) => ({
      type: "message.updated",
      properties: { info: { id, sessionID: "sess-sdk", role,
        time: { created: 1767225600000 }, worktree: "C:/oc", ...extra } },
    });
    const sdkPart = (partId, msgId, text) => ({
      type: "message.part.updated",
      properties: { part: { id: partId, messageID: msgId,
        type: "text", text, sessionID: "sess-sdk" } },
    });
    const sdkFile = path.join(tdir, "sess-sdk.jsonl");
    const sdkTurns = () => fs.existsSync(sdkFile)
      ? readJsonLines(sdkFile) : [];

    // Round-3 G1 boundary semantics: a user snapshot NEVER finalizes on
    // arrival or on a part event — the turn finalizes at the session's
    // NEXT message boundary (transform / next message.updated / dispose).
    await hooks.event({ event: sdkMsg("u1", "user",
      { parts: [{ type: "text", text: "sdk user turn" }] }) });
    let turns = sdkTurns();
    ok("SDK envelope: user snapshot stays open (no premature finalize)",
      turns.length === 0);

    // assistant opens -> boundary flush writes u1; assistant streams
    // parts keyed by part.id, completes only on time.completed (the SDK
    // Message carries NO `status`).
    await hooks.event({ event: sdkMsg("a1", "assistant", {}) });
    turns = sdkTurns();
    ok("SDK envelope: user turn written at the message boundary",
      turns.length === 1 && turns[0].turn_uuid === "u1"
      && turns[0].role === "user"
      && turns[0].blocks[0].text === "sdk user turn");
    await hooks.event({ event: sdkPart("p1", "a1", "hello ") });
    await hooks.event({ event: sdkPart("p2", "a1", "world") });
    // a repeated part id REPLACES its snapshot (no accumulation — R12)
    await hooks.event({ event: sdkPart("p2", "a1", "world!") });
    ok("SDK envelope: streaming assistant not yet finalized",
      sdkTurns().length === 1);
    await hooks.event({ event: sdkMsg("a1", "assistant",
      { time: { created: 1767225600000, completed: 1767225601000 } }) });
    turns = sdkTurns();
    ok("SDK envelope: assistant finalized on time.completed",
      turns.length === 2
      && turns.some((t) => t.turn_uuid === "a1"));
    const aTurn = turns.find((t) => t.turn_uuid === "a1");
    ok("SDK envelope: parts keyed by id, replaced not accumulated",
      aTurn !== undefined && aTurn.blocks.length === 2
      && aTurn.blocks[0].text === "hello "
      && aTurn.blocks[1].text === "world!");

    // ZMEM_CAPTURE=0 kill switch (R6/FB-009): production default ON; "0"
    // suppresses the transcript write entirely. The switch stays ON
    // through the NEXT message's arrival so the boundary flush itself is
    // gated (the round-3 semantics), then clears.
    process.env.ZMEM_CAPTURE = "0";
    await hooks.event({ event: sdkMsg("u2", "user",
      { parts: [{ type: "text", text: "must not be captured" }] }) });
    ok("ZMEM_CAPTURE=0 suppresses capture (turn stays unwritten)",
      sdkTurns().length === 2);
    // u3's arrival flushes u2 — still under the switch, nothing lands.
    const u3Secret = "remember: my api_key=sk-ant-ABCDEFGHIJ1234567890x99";
    await hooks.event({ event: sdkMsg("u3", "user",
      { parts: [{ type: "text", text: u3Secret }] }) });
    ok("kill-switched turn never lands even at the next boundary",
      sdkTurns().length === 2
      && !sdkTurns().some((t) => t.turn_uuid === "u2"));
    // u5's arrival flushes u3 -> capture resumed; the credential is
    // REDACTED at the write boundary (round-3 G3, deepseek always-auto
    // precedent) and the turn carries secret_warning.
    delete process.env.ZMEM_CAPTURE;
    await hooks.event({ event: sdkMsg("u5", "user",
      { parts: [{ type: "text", text: "plain follow-up" }] }) });
    turns = sdkTurns();
    const u3Turn = turns.find((t) => t.turn_uuid === "u3");
    ok("capture resumes at the boundary",
      turns.length === 3 && u3Turn !== undefined);
    ok("secret-like capture text is redacted before persistence",
      u3Turn !== undefined
      && u3Turn.blocks[0].text.indexOf("sk-ant-ABCDEFGHIJ") === -1
      && u3Turn.blocks[0].text.indexOf("[REDACTED_SECRET]") !== -1
      && u3Turn.secret_warning === true);
    ok("clean turns are untouched by the redactor",
      turns.find((t) => t.turn_uuid === "u1").secret_warning === undefined);

    // Round-3 G1 multi-part user turn: several part events accumulate —
    // the aggregate does NOT finalize on the first part (the round-2
    // arm did, silently dropping parts 2..N; critic probe reproduced).
    await hooks.event({ event: sdkMsg("u4", "user", {}) });
    await hooks.event({ event: sdkPart("p4", "u4", "First instruction") });
    await hooks.event({ event: sdkPart("p5", "u4",
      "Actually use 12 Nm, not 8 Nm") });
    ok("SDK envelope: multi-part user turn not finalized on its first part",
      sdkTurns().length === 4 // u5 flushed by u4's boundary; u4 still open
      && !sdkTurns().some((t) => t.turn_uuid === "u4"));

    // Round-3 G2: a part event for an ALREADY-FINALIZED message is a
    // straggler — dropped, never resurrecting a skeleton aggregate.
    await hooks.event({ event: sdkPart("p1", "a1", "late straggler") });
    ok("post-finalize part straggler is dropped (no resurrection)",
      sdkTurns().length === 4
      && !sdkTurns().some((t) => t.blocks.some(
        (b) => b.text === "late straggler")));

    // the session transform flushes the open multi-part user turn WITH
    // all of its parts
    await hooks["experimental.chat.system.transform"](
      { sessionID: "sess-sdk", model: {} }, { system: [] });
    turns = sdkTurns();
    const u4Turn = turns.find((t) => t.turn_uuid === "u4");
    ok("SDK envelope: multi-part user turn finalized WITH all parts",
      u4Turn !== undefined && u4Turn.blocks.length === 2
      && u4Turn.blocks[0].text === "First instruction"
      && u4Turn.blocks[1].text === "Actually use 12 Nm, not 8 Nm");
    ok("SDK envelope: exactly one turn for the multi-part user message",
      turns.filter((t) => t.turn_uuid === "u4").length === 1);

    // Round-4 H1: a part BEFORE its snapshot opens a skeleton; a sibling
    // message's boundary must NOT delete it (the round-3 flush destroyed
    // the accumulated early part) — the skeleton survives until its
    // snapshot merges, and the final assistant turn carries BOTH texts.
    mod._resetCaptureStateForTests();
    fs.rmSync(tdir, { recursive: true, force: true });
    await hooks.event({ event: sdkPart("p9", "a9", "early assistant text") });
    await hooks.event({ event: sdkMsg("u9", "user",
      { parts: [{ type: "text", text: "u9 boundary" }] }) });
    await hooks.event({ event: sdkMsg("a9", "assistant", {}) });
    await hooks.event({ event: sdkPart("p10", "a9", "late assistant text") });
    await hooks.event({ event: sdkMsg("a9", "assistant",
      { time: { created: 1767225600000, completed: 1767225603000 } }) });
    turns = sdkTurns();
    const a9Turn = turns.find((t) => t.turn_uuid === "a9");
    ok("H1: skeleton parts survive a sibling boundary until their snapshot",
      a9Turn !== undefined && a9Turn.blocks.length === 2
      && a9Turn.blocks[0].text === "early assistant text"
      && a9Turn.blocks[1].text === "late assistant text");

    // Round-4 H2: a REPLAYED finalized snapshot is inert — it must not
    // flush the session's current open user turn (whose later parts the
    // finalized guard would then drop).
    await hooks.event({ event: sdkPart("p11", "u10", "first new instruction") });
    await hooks.event({ event: sdkMsg("u10", "user", {}) });
    await hooks.event({ event: sdkMsg("a9", "assistant",
      { time: { created: 1767225600000, completed: 1767225603000 } }) }); // replay
    await hooks.event({ event: sdkPart("p12", "u10", "second new instruction") });
    await hooks["experimental.chat.system.transform"](
      { sessionID: "sess-sdk", model: {} }, { system: [] });
    turns = sdkTurns();
    const u10Turn = turns.find((t) => t.turn_uuid === "u10");
    ok("H2: replayed snapshot does not cut the open user turn",
      u10Turn !== undefined && u10Turn.blocks.length === 2
      && u10Turn.blocks[0].text === "first new instruction"
      && u10Turn.blocks[1].text === "second new instruction");

    // Round-4 H3: the authorization scheme is case-insensitive (the
    // python precedent pattern is (?i)) — lowercase "bearer" is redacted.
    const r = mod._redactCaptureTextForTests(
      "Authorization: bearer ABCDEFGHIJKLMNOPQRSTUVWXYZ123456");
    ok("H3: lowercase bearer credentials are redacted",
      r.count === 1 && r.text.indexOf("ABCDEFGHIJKLMNOP") === -1
      && r.text.indexOf("[REDACTED_SECRET]") !== -1);
    delete process.env.ZMEM_OPENCODE_TRANSCRIPTS;
  }

  // --- FB-008/R11 + routing: own-session finalize, per-session files ---------
  {
    const dir = scratchDir("ownsess");
    pinStore(dir);
    const tdir = path.join(dir, "transcripts", "opencode");
    process.env.ZMEM_OPENCODE_TRANSCRIPTS = tdir;
    mod._resetCaptureStateForTests();
    const mkFlat = (id, sess, extra) => ({
      type: "message.updated", sessionID: sess,
      info: { id, sessionID: sess, role: "user",
        time: { created: 1767225600000 }, worktree: "C:/oc", ...extra },
    });
    await hooks.event({ event: mkFlat("oa", "sess-own-a", {}) });
    await hooks.event({ event: mkFlat("ob", "sess-own-b", {}) });
    // transform on A finalizes ONLY A's aggregate
    await hooks["experimental.chat.system.transform"](
      { sessionID: "sess-own-a", model: {} }, { system: [] });
    const fileA = path.join(tdir, "sess-own-a.jsonl");
    const fileB = path.join(tdir, "sess-own-b.jsonl");
    ok("own-session finalize: A finalized on its transform",
      fs.existsSync(fileA) && readJsonLines(fileA).length === 1
      && readJsonLines(fileA)[0].turn_uuid === "oa");
    ok("own-session finalize: B untouched by A's transform (file routing)",
      !fs.existsSync(fileB));
    // B finalizes on its own transform later — full content retained
    await hooks["experimental.chat.system.transform"](
      { sessionID: "sess-own-b", model: {} }, { system: [] });
    const turnsB = readJsonLines(fileB);
    ok("own-session finalize: B completes later with full content",
      turnsB.length === 1 && turnsB[0].turn_uuid === "ob");

    // The same with ASSISTANT messages: a transform leaves them open (issue
    // #724), and each one archives once, whole, on its own completed event.
    const mkReply = (id, sess, extra) => mkFlat(id, sess,
      { role: "assistant", parts: [{ type: "text", text: id + " text" }],
        ...extra });
    const done = { time: { created: 1767225600000,
      completed: 1767225602000 } };
    await hooks.event({ event: mkReply("ra", "sess-own-a", {}) });
    await hooks.event({ event: mkReply("rb", "sess-own-b", {}) });
    await hooks["experimental.chat.system.transform"](
      { sessionID: "sess-own-a", model: {} }, { system: [] });
    ok("own-session finalize: A's streaming answer stays open at its transform",
      readJsonLines(fileA).length === 1);
    ok("own-session finalize: B's streaming answer untouched by A's transform",
      readJsonLines(fileB).length === 1);
    await hooks.event({ event: mkReply("rb", "sess-own-b", done) });
    ok("own-session finalize: B's completed event does not close A",
      readJsonLines(fileA).length === 1);
    await hooks.event({ event: mkReply("ra", "sess-own-a", done) });
    await hooks.event({ event: mkReply("ra", "sess-own-a", done) }); // replay
    for (const [name, file, id] of [["A", fileA, "ra"], ["B", fileB, "rb"]]) {
      const turns = readJsonLines(file);
      ok("own-session finalize: " + name + "'s answer archived once, whole",
        turns.length === 2 && turns[1].turn_uuid === id
        && turns[1].role === "assistant"
        && turns[1].blocks[0].text === id + " text");
    }
    delete process.env.ZMEM_OPENCODE_TRANSCRIPTS;
  }

  // --- FB-006/R13: a transform without sessionID never guesses ----------------
  {
    mod._resetCaptureStateForTests();
    const tdir0 = scratchDir("nosess");
    pinStore(tdir0);
    const tdir = path.join(tdir0, "transcripts", "opencode");
    process.env.ZMEM_OPENCODE_TRANSCRIPTS = tdir;
    mod._resetCaptureStateForTests();
    await hooks.event({ event: { type: "message.updated",
      sessionID: "sess-x",
      info: { id: "mx", sessionID: "sess-x", role: "user",
        time: { created: 1767225600000 }, worktree: "C:/oc" } } });
    const out = { system: ["base"] };
    await hooks["experimental.chat.system.transform"]({}, out);
    ok("no-session transform: prompt unchanged (fail-open envelope)",
      out.system.length === 1);
    ok("no-session transform: session X aggregate NOT finalized",
      !fs.existsSync(path.join(tdir, "sess-x.jsonl")));
    ok("no-session transform: session X pending NOT drained",
      mod.drainPending("sess-x").length === 1);
    // An assistant message stays open too, and archives on completion.
    const answer = (time) => ({ type: "message.updated", sessionID: "sess-y",
      info: { id: "my", sessionID: "sess-y", role: "assistant", time,
        worktree: "C:/oc" } });
    await hooks.event({ event: answer({ created: 1767225600000 }) });
    await hooks["experimental.chat.system.transform"]({}, { system: [] });
    const fileY = path.join(tdir, "sess-y.jsonl");
    ok("no-session transform: open assistant message NOT finalized",
      !fs.existsSync(fileY));
    await hooks.event({ event: answer({ created: 1767225600000,
      completed: 1767225602000 }) });
    ok("no-session transform: assistant message archived on completion",
      fs.existsSync(fileY) && readJsonLines(fileY).length === 1
      && readJsonLines(fileY)[0].turn_uuid === "my");
    delete process.env.ZMEM_OPENCODE_TRANSCRIPTS;
  }

  // --- FB-002/S1: tool args are zod schemas (ZodRawShape contract) ------------
  {
    const requireFromPlugin = require("module").createRequire(
      path.join(REPO, "opencode-plugin", "package.json"));
    const { z } = requireFromPlugin("zod");
    const capture = z.object(hooks.tool.zmem_add.args);
    const fact = { content: "Synthetic provenance control", type: "fact" };
    ok("zod args: capture accepts untrusted provenance and rejects self-attested trust",
      capture.safeParse({ ...fact, taint: "untrusted_web" }).success
      && !capture.safeParse({ ...fact, taint: "trusted_internal" }).success);
    const shapes = [hooks.tool.zmem_recall.args,
      hooks.tool.zmem_session_start.args];
    const allZod = (shape) => Object.values(shape).every(
      (v) => v && typeof v === "object"
      && typeof v.safeParse === "function");
    ok("zod args: every declared arg is a zod schema",
      shapes.every(allZod));
    const recall = z.object(hooks.tool.zmem_recall.args);
    ok("zod args: recall parses the happy-path args",
      recall.safeParse({ query: "stash pop" }).success);
    ok("zod args: recall parses full args",
      recall.safeParse({ query: "q", namespace: "project:x",
        session_id: "s", limit: 5, global_limit: 3,
        budget_tokens: 1500 }).success);
    ok("zod args: query is REQUIRED (parse without it fails)",
      !recall.safeParse({}).success);
    ok("zod args: limit rejects non-integers",
      !recall.safeParse({ query: "q", limit: 1.5 }).success);
    const start = z.object(hooks.tool.zmem_session_start.args);
    for (const [name, schema] of [["recall", recall], ["session_start", start]]) {
      const base = name === "recall" ? { query: "q" } : {};
      for (const [key, lo, hi] of [["limit", 0, 50], ["global_limit", 0, 50],
        ["budget_tokens", 1, 6000]]) {
        const accepts = (value) => schema.safeParse({ ...base, [key]: value }).success;
        ok(name + " enforces both endpoints for " + key,
          accepts(lo) && accepts(hi) && !accepts(lo - 1) && !accepts(hi + 1));
      }
    }
    ok("zod args: session_start parses empty args (all optional)",
      start.safeParse({}).success);
    ok("zod args: session_start has NO query key",
      !("query" in hooks.tool.zmem_session_start.args));
    // the host's tool-listing projection works end to end
    const js = z.toJSONSchema(recall);
    ok("zod args: toJSONSchema exposes required [query]",
      Array.isArray(js.required) && js.required.includes("query"));
  }

  // --- FB-004: >64KB request round-trips through the bridge stdin -------------
  {
    const dir = scratchDir("stdin");
    pinStore(dir);
    seedFixtureRows();
    const big = await mod.runInjection({
      query: "stash pop " + "x".repeat(100 * 1024),
      moment: "user_prompt",
      namespace: "project:opencode",
      session_id: "00000000-0000-4000-8000-000000000660",
      budget_tokens: 1500,
    });
    const required = ["results", "count", "omitted", "reason", "excluded",
      "candidate_ids", "tokens_used", "tokens_budget", "budget_dropped",
      "budget_admission", "budget_truncated", "budget_dropped_protected",
      "arms", "rendered"];
    ok(">64KB request resolves to a well-formed envelope",
      required.every((k) => k in big));
    ok(">64KB request carries a real selector verdict",
      big.reason === "injected" || big.reason === "empty-pool",
      "reason=" + big.reason);
  }

  console.log("");
  console.log(passed + " passed, " + failed + " failed");
  if (failed > 0) {
    console.log("FAILURES:");
    for (const f of failures) console.log("  " + f);
    process.exit(1);
  }
}

main().catch((exc) => {
  console.error("test_opencode_plugin: fatal: " + (exc && exc.stack || exc));
  process.exit(1);
});
