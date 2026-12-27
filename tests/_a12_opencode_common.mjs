// Shared harness for the test_a12_opencode_*.mjs suites (issues #723-#725).
//
// Drives the REAL opencode-plugin/index.mjs and the REAL python bridge. The
// two host packages are replaced by tiny in-memory stubs, so the suites do not
// depend on opencode-plugin/node_modules; the hub is the fake in
// _a12_fake_hub. The leading underscore keeps CI's test_* loop off this file.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire, register } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, "..");

const STUBS = {
  "@opencode-ai/plugin": "export const tool = (spec) => spec;",
  zod: "const chain = new Proxy(function () {}, { get: () => chain,"
    + " apply: () => chain }); export const z = chain;",
};
register("data:text/javascript," + encodeURIComponent(
  "const stubs = " + JSON.stringify(STUBS) + ";\n"
  + "export async function resolve(spec, ctx, next) {\n"
  + "  if (Object.hasOwn(stubs, spec)) return { shortCircuit: true,\n"
  + "    url: 'data:text/javascript,' + encodeURIComponent(stubs[spec]) };\n"
  + "  return next(spec, ctx);\n}\n"));

export const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "zmem-a12-"));
export const transcripts = path.join(scratch, "transcripts");
const callLog = path.join(scratch, "calls.jsonl");

for (const key of Object.keys(process.env)) {
  if (/^(ZMEM_|A12_)/.test(key) && key !== "ZMEM_PYTHON") delete process.env[key];
}
Object.assign(process.env, {
  ZMEM_DATA: scratch,
  ZMEM_STORE: path.join(scratch, "store.sqlite"),
  ZMEM_OPENCODE_TRANSCRIPTS: transcripts,
  ZMEM_MODELS_DIR: path.join(scratch, "missing-models"),
  ZMEM_MODEL_AUTODOWNLOAD: "0",
  ZMEM_NAMESPACE: "project:allowed",
  ZMEM_MCP_URL: "http://fake-hub.invalid/mcp",
  ZMEM_MCP_TOKEN: "a12-token",
  A12_CALLS: callLog,
  A12_SCRIPTS: path.join(REPO, "skills", "memory", "scripts"),
  PYTHONPATH: path.join(HERE, "_a12_fake_hub"),
});
createRequire(import.meta.url)("./_store_guard.js"); // issue #244 isolation

export function setHub(mode) {
  process.env.A12_FAKE_HUB = mode;
  fs.rmSync(callLog, { force: true });
}

export function hubCalls() {
  if (!fs.existsSync(callLog)) return [];
  return fs.readFileSync(callLog, "utf-8").split("\n").filter(Boolean)
    .map((line) => JSON.parse(line));
}

export async function loadPlugin(client, options = {}) {
  const mod = await import(pathToFileURL(
    path.join(REPO, "opencode-plugin", "index.mjs")).href);
  mod._resetCaptureStateForTests();
  return await mod.default({ client, worktree: "" }, options);
}

let failed = 0;

export async function check(name, body) {
  try {
    await body();
    console.log("  PASS  " + name);
  } catch (exc) {
    failed += 1;
    console.log("  FAIL  " + name + " :: " + (exc && exc.message || exc));
  }
}

export function finish() {
  try {
    fs.rmSync(scratch, { recursive: true, force: true, maxRetries: 5,
      retryDelay: 200 });
  } catch { /* a registry child may still hold a handle on Windows */ }
  console.log(failed ? failed + " case(s) FAILED" : "all cases passed");
  process.exitCode = failed ? 1 : 0;
}
