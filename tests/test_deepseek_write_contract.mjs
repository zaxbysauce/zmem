import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { runTool } from "../deepseek-plugin/launcher.mjs";
import { registerTools, TOOL_SPECS } from "../deepseek-plugin/tools.mjs";

test("DeepSeek recall and search pass the complete dash-prefixed query", () => {
  const query = "--cobalt windlass";
  assert.deepEqual(TOOL_SPECS.zmem_recall.cli({ query }), [
    "recall", `--query=${query}`, "--json",
  ]);
  assert.deepEqual(TOOL_SPECS.zmem_search.cli({ query }), [
    "search", `--text=${query}`, "--json",
  ]);
});

test("DeepSeek writes preserve retirement and replacement scope and refuse blank content", async (t) => {
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "zmem-deepseek-write-"));
  t.after(() => fs.rmSync(scratch, { recursive: true, force: true }));
  for (const key of Object.keys(process.env)) {
    if (key.startsWith("ZMEM_") || ["CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA"].includes(key)) {
      delete process.env[key];
    }
  }
  Object.assign(process.env, {
    ZMEM_STORE: path.join(scratch, "store.sqlite"),
    ZMEM_DATA: scratch,
    ZMEM_MODELS_DIR: path.join(scratch, "missing"),
    ZMEM_MODEL_AUTODOWNLOAD: "0",
    ZMEM_NAMESPACE: "user:global",
  });
  createRequire(import.meta.url)("./_store_guard.js");

  const tools = new Map();
  registerTools({ tools: { register: (spec) => tools.set(spec.name, spec) } });
  const call = (name, args) => tools.get(name).execute(args);
  const seed = async (content) => {
    const result = await call("zmem_add", { namespace: "project:contract", content });
    assert.equal(result.value?.status, "committed", JSON.stringify(result));
    return result.value.canonical_id;
  };
  const load = async (id) => {
    const result = await runTool(["get", "--id", id]);
    assert.equal(result.code, 0, JSON.stringify(result.raw));
    return result.result;
  };

  const retiredId = await seed("A cobalt record to retire");
  const retired = await call("zmem_supersede", { id: retiredId });
  assert.equal(retired.value?.status, "committed", JSON.stringify(retired));
  assert.equal(retired.value.canonical_id, retiredId);
  assert.ok((await load(retiredId)).superseded_at);

  const updateId = await seed("An amber record to replace");
  const updated = await call("zmem_update", { id: updateId, content: "A revised amber record" });
  assert.equal(updated.value?.status, "committed", JSON.stringify(updated));
  const successor = await load(updated.value.canonical_id);
  assert.equal(successor.namespace, "project:contract");
  assert.equal(successor.update_of, updateId);

  const refusedId = await seed("A silver record that must stay active");
  const refused = await call("zmem_supersede", { id: refusedId, content: null });
  assert.equal(refused.isError, true, JSON.stringify(refused));
  assert.equal(refused.error.info.code, "bad_op");
  assert.equal((await load(refusedId)).superseded_at, null);
});
