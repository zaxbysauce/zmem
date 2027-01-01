// A small OpenCode host for tests/test_product_opencode.py (issue #618).
//
// It loads the shipped plugin package and calls the hooks in the order of
// OpenCode 1.18.3 (plugin/index.ts, plugin/shared.ts, session/prompt.ts,
// session/compaction.ts, session/llm/request.ts). The plugin, the bridge, the
// transport, the selector and the delivery ledger are the real ones. Only the
// MCP wire call is replaced (_a12_fake_hub, mode "store"). One scenario per
// process; the result is one JSON line and the Python file has the assertions.
// Run: node tests/_product_opencode_host.mjs <scenario>
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { finish, hubCalls, scratch, setHub } from "./_a12_opencode_common.mjs";

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const PACKAGE = path.join(REPO, "opencode-plugin");
const SCRIPTS = path.join(REPO, "skills", "memory", "scripts");
const PYTHON = process.env.ZMEM_PYTHON
  || (process.platform === "win32" ? "python" : "python3");
const NAMESPACE = "project:allowed";
const hubStore = path.join(scratch, "hub", "store.sqlite");
const clientStore = process.env.ZMEM_STORE;
fs.mkdirSync(path.dirname(hubStore), { recursive: true });
process.env.A12_HUB_STORE = hubStore;
process.env.ZMEM_HERMES_DEADLINE_S = "7.5"; // the highest value it accepts
const MCP_URL = process.env.ZMEM_MCP_URL;

// --- the stores ---------------------------------------------------------------

function python(store, args) {
  const env = { ...process.env, ZMEM_STORE: store,
    ZMEM_DATA: path.dirname(store) };
  for (const key of ["ZMEM_MCP_URL", "ZMEM_MCP_TOKEN", "A12_FAKE_HUB",
    "PYTHONPATH"]) delete env[key];
  const done = spawnSync(PYTHON, args, { env, encoding: "utf-8",
    timeout: 120000 });
  if (done.status !== 0) {
    throw new Error(args.slice(0, 3).join(" ") + " failed: "
      + String(done.stderr || done.error).slice(-600));
  }
  return done.stdout;
}

function remember(store, content) {
  const out = JSON.parse(python(store, [path.join(SCRIPTS, "store.py"), "add",
    "--namespace", NAMESPACE, "--type", "fact", "--signal", "user",
    "--taint", "trusted_internal", "--content", content,
    "--source-ref", "session:seed", "--json"]));
  return out.id;
}

const purge = (store, id) => python(store,
  [path.join(SCRIPTS, "store.py"), "purge", "--id", id]);

// The rows that the hub counts as delivered to the session.
function credited(sessionID) {
  return JSON.parse(python(hubStore, ["-c", [
    "import json, os, sys",
    "sys.path.insert(0, sys.argv[1])",
    "import storelib",
    "from storelib import delivery_ledger",
    "conn = storelib.connect()",
    "rows = delivery_ledger.delivered(",
    "    os.path.dirname(os.environ['ZMEM_STORE']), sys.argv[2], conn=conn)",
    "conn.close()",
    "print(json.dumps([row['id'] for row in rows]))",
  ].join("\n"), SCRIPTS, sessionID]));
}

const reservations = () => {
  const ops = path.join(path.dirname(hubStore), "ops");
  return !fs.existsSync(ops) ? [] : fs.readdirSync(ops)
    .filter((name) => /^resv-.*\.reserve$/.test(name));
};

// --- the loader ---------------------------------------------------------------

// plugin/shared.ts resolvePluginEntrypoint: the package.json of the folder, or
// of the folder that holds the configured file, names the entry.
function entryFor(spec) {
  const folder = fs.statSync(spec).isDirectory() ? spec : path.dirname(spec);
  const pkg = JSON.parse(
    fs.readFileSync(path.join(folder, "package.json"), "utf-8"));
  return path.join(folder, pkg.main);
}

// plugin/shared.ts readV1Plugin, then plugin/index.ts getLegacyPlugins.
function pluginsOf(mod) {
  const value = mod.default;
  if (value !== null && typeof value === "object" && !Array.isArray(value)
      && ("id" in value || "server" in value || "tui" in value)) {
    if (typeof value.server !== "function") {
      throw new TypeError("Plugin must default export an object with server()");
    }
    if (typeof value.id !== "string" || !value.id.trim()) {
      throw new TypeError("Path plugin must export id"); // resolvePluginId
    }
    return [value.server];
  }
  const found = [];
  for (const entry of new Set(Object.values(mod))) {
    const server = typeof entry === "function" ? entry
      : entry && typeof entry === "object" ? entry.server : undefined;
    if (typeof server !== "function") {
      throw new TypeError("Plugin export is not a function");
    }
    found.push(server);
  }
  return found;
}

const load = async (file) => await import(pathToFileURL(file).href);

const logs = [];
const toasts = [];
const client = {
  app: { log: async (request) => { logs.push(request.body); } },
  tui: { showToast: async (request) => { toasts.push(request.body); } },
};

async function start() {
  let factory;
  try {
    [factory] = pluginsOf(await load(entryFor(PACKAGE)));
  } catch {
    // Scenario "load" owns this defect. It must not hide the others.
    factory = (await load(path.join(PACKAGE, "index.mjs"))).default;
  }
  return await factory({ client, worktree: "", directory: "" }, {});
}

// --- the session loop ---------------------------------------------------------

let clock = 0;
const nextId = () => "msg_" + String(clock += 1).padStart(6, "0");

class Session {
  constructor(hooks, id) {
    this.hooks = hooks;
    this.id = id;
    this.users = []; // stored user messages, oldest first
  }

  // Hooks that an older plugin does not have are skipped, as the host does.
  async call(name, input, output = {}) {
    if (this.hooks[name]) await this.hooks[name](input, output);
    return output;
  }

  async event(type, properties) {
    await this.hooks.event({ event: { type, properties } });
  }

  // createUserMessage: the hook, then the stored message, then its event.
  async prompt() {
    const info = await this.announce();
    this.users.push(info);
    await this.publish(info);
  }

  async announce() {
    const info = { id: nextId(), sessionID: this.id, role: "user",
      time: { created: clock } };
    await this.call("chat.message", { sessionID: this.id },
      { message: info, parts: [] });
    return info;
  }

  publish(info) {
    return this.event("message.updated", { info });
  }

  // A user message that OpenCode adds itself: no chat.message.
  async synthetic() {
    const info = { id: nextId(), sessionID: this.id, role: "user",
      time: { created: clock } };
    this.users.push(info);
    await this.publish(info);
  }

  messagesTransform() {
    return this.call("experimental.chat.messages.transform", {},
      { messages: this.users.map((info) => ({ info, parts: [] })) });
  }

  // request.ts prepare(): also runs again for a retry of the same request.
  async system(agent = "build") {
    const output = await this.call("experimental.chat.system.transform",
      { sessionID: this.id, model: {} }, { system: ["base"] });
    await this.call("chat.params", { sessionID: this.id, agent,
      message: this.users[this.users.length - 1] });
    return output.system.slice(1);
  }

  async step() {
    await this.messagesTransform();
    return await this.system();
  }

  title() {
    return this.system("title");
  }

  async compact() {
    const { context } = await this.call("experimental.session.compacting",
      { sessionID: this.id }, { context: [] });
    await this.messagesTransform();
    const system = await this.system("compaction");
    const retry = await this.system("compaction");
    await this.event("message.updated", { info: { id: nextId(),
      sessionID: this.id, role: "assistant", summary: true,
      time: { created: clock, completed: clock } } });
    return { context, system, retry };
  }

  async idle() {
    await this.event("session.status",
      { sessionID: this.id, status: { type: "idle" } });
    await this.event("session.idle", { sessionID: this.id });
  }
}

function useLocal() {
  setHub("");
  delete process.env.ZMEM_MCP_URL;
}

// setHub clears the call log; a change of the mode in a scenario must not.
function useHub(mode = "store") {
  process.env.ZMEM_MCP_URL = MCP_URL;
  process.env.A12_FAKE_HUB = mode;
}

const prefetches = () => hubCalls().filter((c) => c.tool === "prefetch");
const until = async (ready) => {
  for (let i = 0; i < 600 && !ready(); i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
};
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// --- the scenarios ------------------------------------------------------------

const scenarios = {
  async load() {
    const out = { folder: null, file: null };
    for (const [key, spec] of [["folder", PACKAGE],
      ["file", path.join(PACKAGE, "index.mjs")]]) {
      try {
        const plugins = pluginsOf(await load(entryFor(spec)));
        const hooks = await plugins[0]({ client, worktree: "" }, {});
        out[key] = { plugins: plugins.length, hooks: Object.keys(hooks) };
      } catch (exc) {
        out[key] = { error: String(exc) };
      }
    }
    try {
      pluginsOf(await load(path.join(PACKAGE, "index.mjs")));
      out.direct = "loaded";
    } catch (exc) {
      out.direct = String(exc);
    }
    useLocal();
    remember(clientStore, "MARKER-LOAD is the release codeword");
    const session = new Session(await start(), "s-load");
    await session.prompt();
    out.first = await session.step();
    await sleep(0);
    out.logs = logs;
    return out;
  },

  // One turn with every kind of request, then a second prompt.
  async turn(store = hubStore) {
    const out = {};
    const one = remember(store, "MARKER-ONE is the release codeword");
    const session = new Session(await start(), "s-turn");
    await session.prompt();
    out.earlyTitle = await session.title();
    out.callsAfterTitle = prefetches().length;
    await session.messagesTransform();
    [out.step1, out.lateTitle] = await Promise.all(
      [session.system(), session.title()]);
    out.step2 = await session.step();
    out.providerRetry = await session.system();
    out.calls = prefetches().length;
    out.credit1 = store === hubStore ? credited(session.id) : null;
    const two = remember(store, "MARKER-TWO is the staging codeword");
    out.compaction = await session.compact();
    out.compactionCall = prefetches().slice(-1)[0] || null;
    await session.synthetic();
    out.afterCompaction = await session.step();
    out.credit2 = store === hubStore ? credited(session.id) : null;
    out.callsBeforePrompt2 = prefetches().length;
    await session.idle();
    await session.prompt();
    out.prompt2 = await session.step();
    out.prompt2Again = await session.step();
    out.callsEnd = prefetches().length;
    out.credit3 = store === hubStore ? credited(session.id) : null;
    return { ...out, one, two };
  },

  async local() {
    useLocal();
    return await scenarios.turn(clientStore);
  },

  async failure() {
    remember(hubStore, "MARKER-ONE is the release codeword");
    const hooks = await start();
    const out = {};
    const short = new Session(hooks, "s-short");
    await short.prompt();
    useHub("unreachable");
    out.down = await short.step();
    useHub();
    out.back = await short.step();
    out.again = await short.step();
    out.shortCalls = prefetches().length;
    const dead = new Session(hooks, "s-dead");
    await dead.prompt();
    useHub("unreachable");
    out.dead = [];
    for (let i = 0; i < 5; i += 1) out.dead.push(await dead.step());
    out.deadCalls = prefetches().length - out.shortCalls;
    useHub();
    await dead.prompt();
    out.nextPrompt = await dead.step();
    return out;
  },

  // A PostgreSQL hub: the notice of issue #723 stays on every step.
  async refusal() {
    useHub("postgres");
    const session = new Session(await start(), "s-pg");
    await session.prompt();
    const steps = [await session.title()];
    for (let i = 0; i < 3; i += 1) steps.push(await session.step());
    return { steps, toasts: toasts.length, calls: prefetches().length };
  },

  // Hosts that do not run the hooks which tell the requests apart.
  async otherHosts() {
    remember(hubStore, "MARKER-ONE is the release codeword");
    const noStep = new Session(await start(), "s-no-step");
    await noStep.prompt();
    const out = { noStep: [] };
    for (let i = 0; i < 3; i += 1) out.noStep.push(await noStep.system());
    out.noStepCalls = prefetches().length;
    const noPrompt = new Session(await start(), "s-no-prompt");
    noPrompt.users.push({ id: nextId(), sessionID: noPrompt.id, role: "user" });
    out.noPrompt = [await noPrompt.step(), await noPrompt.step()];
    const neither = new Session(await start(), "s-neither");
    out.neither = await neither.system();
    const nameless = { system: [] };
    await neither.hooks["experimental.chat.system.transform"]({}, nameless);
    out.nameless = nameless.system;
    return out;
  },

  async sessions() {
    const out = {};
    const hooks = await start();
    const a = new Session(hooks, "s-a");
    const b = new Session(hooks, "s-b");
    const alpha = remember(hubStore, "MARKER-ALPHA belongs to the first one");
    await a.prompt();
    out.a1 = await a.step();
    purge(hubStore, alpha);
    remember(hubStore, "MARKER-BETA belongs to the second one");
    await b.prompt();
    [out.b1, out.a2] = await Promise.all([b.step(), a.step()]);
    out.b2 = await b.step();
    out.calls = prefetches().map((c) => c.arguments.session_id);
    await a.idle();
    out.lateTitle = await a.title();
    out.callsAfterTitle = prefetches().length;
    await a.prompt();
    out.a3 = await a.step();
    out.b3 = await b.step();
    return out;
  },

  // A prompt that waits, and an idle event that arrives late.
  async replaced() {
    const out = {};
    const session = new Session(await start(), "s-replaced");
    remember(hubStore, "MARKER-ONE is the release codeword");
    await session.prompt();
    out.first = await session.step();
    remember(hubStore, "MARKER-TWO is the staging codeword");
    await session.messagesTransform(); // a step of the first prompt starts
    const second = await session.announce();
    out.stepOfFirst = await session.system();
    out.beforeStored = await session.step();
    await session.synthetic(); // has a higher id than the waiting prompt
    out.afterContinue = await session.step();
    session.users.splice(1, 0, second); // the host sorts by id
    out.second = await session.step();
    await session.idle(); // of the first prompt, before the second message
    await session.publish(second);
    out.secondAgain = await session.step();
    out.calls = prefetches().length;
    // A compaction takes a stored prompt out of the list before its first step.
    remember(hubStore, "MARKER-THREE is the archive codeword");
    await session.prompt();
    await session.compact();
    session.users = [];
    await session.synthetic();
    out.third = await session.step();
    return out;
  },

  // Cancel before the hub selects, then the user sends the prompt again. The
  // hub stand-in runs in the bridge process, so the cancel stops it too. A real
  // hub goes on, and a selection that it finishes uses up the rows.
  async cancelled() {
    const out = {};
    const one = remember(hubStore, "MARKER-ONE is the release codeword");
    const session = new Session(await start(), "s-cancel");
    process.env.A12_HUB_DELAY = "5";
    await session.prompt();
    const open = session.step();
    await until(() => prefetches().length === 1);
    const before = Date.now();
    await session.idle();
    out.cancelled = await open;
    out.releasedMs = Date.now() - before;
    delete process.env.A12_HUB_DELAY;
    await sleep(6000); // longer than the work of the cancelled call
    out.creditAfterCancel = credited(session.id);
    await session.prompt();
    out.retry = await session.step();
    out.retryAgain = await session.step();
    out.credit = credited(session.id);
    return { ...out, one };
  },

  async reservation() {
    const out = {};
    const one = remember(hubStore, "MARKER-ONE is the release codeword");
    process.env.ZMEM_RESERVATION_TTL_S = "1";
    const session = new Session(await start(), "s-reserve");
    await session.prompt();
    out.context = (await session.compact()).context;
    const held = reservations();
    out.held = held.length;
    await sleep(1500);
    out.ack = held.length ? JSON.parse(python(hubStore,
      [path.join(SCRIPTS, "store.py"), "prefetch-ack", "--reservation",
        held[0].slice("resv-".length, -".reserve".length)])) : null;
    out.credit = credited(session.id);
    out.step = await session.step();
    out.creditAfterStep = credited(session.id);
    return { ...out, one };
  },

  async removed() {
    remember(hubStore, "MARKER-ONE is the release codeword");
    const hooks = await start();
    const gone = new Session(hooks, "s-gone");
    await gone.prompt();
    const out = { before: await gone.step() };
    await gone.event("session.deleted", { info: { id: gone.id } });
    out.deleted = await gone.title();
    const session = new Session(hooks, "s-dispose");
    await session.prompt();
    out.live = await session.step();
    out.calls = prefetches().length;
    await hooks.dispose();
    await session.prompt();
    out.disposed = [await session.step(), await session.title()];
    out.disposedCompaction = (await session.compact()).context;
    out.callsAfter = hubCalls().length;
    return out;
  },

  // A new prompt while the selection of the old turn still runs, and no idle
  // event between them. The old selection would reach the hub first.
  async competing() {
    const one = remember(hubStore, "MARKER-ONE is the release codeword");
    const session = new Session(await start(), "s-competing");
    process.env.A12_HUB_DELAY = "2";
    await session.prompt();
    const open = session.step();
    await until(() => prefetches().length === 1);
    process.env.A12_HUB_DELAY = "4";
    await session.prompt();
    const second = await session.step();
    delete process.env.A12_HUB_DELAY;
    return { one, first: await open, second, again: await session.step(),
      calls: prefetches().length, credit: credited(session.id) };
  },

  // More sessions than the limit push out a turn whose selection still runs.
  async evicted() {
    remember(hubStore, "MARKER-ONE is the release codeword");
    const hooks = await start();
    const victim = new Session(hooks, "s-victim");
    process.env.A12_HUB_DELAY = "5";
    await victim.prompt();
    const open = victim.step();
    await until(() => prefetches().length === 1);
    const before = Date.now();
    for (let i = 0; i < 300; i += 1) {
      const other = new Session(hooks, "s-other-" + i);
      await other.prompt();
      await other.messagesTransform();
    }
    const out = { memory: await open, releasedMs: Date.now() - before };
    await sleep(6000); // longer than the work of the ended call
    return { ...out, credit: credited(victim.id) };
  },

  // Dispose while the hub works for a request that no turn owns.
  async disposing() {
    remember(hubStore, "MARKER-ONE is the release codeword");
    const out = {};
    for (const [key, ask] of [
      ["compaction", async (session) => (await session.compact()).context],
      ["noPrompt", (session) => session.system()],
    ]) {
      const hooks = await start();
      process.env.A12_HUB_DELAY = "5";
      const seen = prefetches().length;
      const open = ask(new Session(hooks, "s-" + key));
      await until(() => prefetches().length > seen);
      const before = Date.now();
      await hooks.dispose();
      out[key] = { memory: await open, releasedMs: Date.now() - before };
      delete process.env.A12_HUB_DELAY;
    }
    return out;
  },

  async bounded() {
    remember(hubStore, "MARKER-ONE is the release codeword");
    const hooks = await start();
    const first = new Session(hooks, "s-first");
    await first.prompt();
    await first.step();
    const open = async (from, to) => {
      for (let i = from; i < to; i += 1) {
        const other = new Session(hooks, "s-other-" + i);
        await other.prompt();
        await other.messagesTransform();
      }
    };
    await open(0, 200);
    await first.step();
    const out = { inside: prefetches().length };
    await open(200, 300);
    await first.step();
    out.outside = prefetches().length;
    await open(300, 600);
    out.evictedTitle = await first.title();
    out.callsAfterTitle = prefetches().length;
    return out;
  },
};

useHub();
let result;
try {
  result = await scenarios[process.argv[2]]();
  const broken = hubCalls().find((c) => c.tool === "harness-error");
  if (broken) throw new Error("the hub stand-in failed: " + broken.stderr);
} catch (exc) {
  console.error(exc && exc.stack || exc);
  process.exitCode = 1;
}
console.log("RESULT " + JSON.stringify(result === undefined ? null : result));
const failed = process.exitCode;
finish();
if (failed) process.exitCode = failed;
