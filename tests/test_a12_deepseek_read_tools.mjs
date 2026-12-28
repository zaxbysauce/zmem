#!/usr/bin/env node
// Issue #706: execute every advertised read through the real launcher/parser.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { registerTools, TOOL_SPECS } from '../deepseek-plugin/tools.mjs';

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'zmem-a12-read-'));
for (const k of Object.keys(process.env)) if (k.startsWith('ZMEM_') || ['CLAUDE_PLUGIN_DATA','ZCODE_PLUGIN_DATA'].includes(k)) delete process.env[k];
Object.assign(process.env, { ZMEM_STORE: path.join(tmp, 'store.sqlite'), ZMEM_DATA: tmp,
  ZMEM_MODELS_DIR: path.join(tmp, 'no-models'), ZMEM_MODEL_AUTODOWNLOAD: '0', ZMEM_NAMESPACE: 'user:global' });
createRequire(import.meta.url)('./_store_guard.js');
const tools = {};
registerTools({ tools: { register: (spec) => { tools[spec.name] = spec; } } });
const checks = {};
try {
  const added = await tools.zmem_add.execute({namespace:'user:global', type:'fact', content:'cobalt windlass acceptance memory'});
  assert.equal(added.value?.status, 'committed', JSON.stringify(added));
  const id = added.value.canonical_id;
  assert.ok(id, JSON.stringify(added));
  const inputs = { query: 'cobalt', id, namespace: 'user:global' };
  for (const [name, spec] of Object.entries(TOOL_SPECS)) {
    if (spec.write) continue;
    checks[name] = async () => {
      for (const [key, def] of Object.entries(spec.parameters || {})) {
        assert.ok(!def.required || Object.hasOwn(inputs, key), name + ': add a real parser fixture for required ' + key);
      }
      const result = await tools[name].execute(inputs);
      assert.ok(!result.isError, name + ': ' + JSON.stringify(result.error));
      assert.ok(result.value != null, name + ': no JSON result');
      if (name === 'zmem_search' || name === 'zmem_get') {
        assert.ok(JSON.stringify(result.value).includes('cobalt windlass acceptance memory'), name + ': seeded memory missing: ' + JSON.stringify(result.value));
      }
    };
  }
  for (const name of ['zmem_recall', 'zmem_search']) {
    checks[name + '_dash'] = async () => {
      const result = await tools[name].execute({query:'-cobalt'});
      assert.ok(!result.isError, name + ' dash query: ' + JSON.stringify(result.error));
      assert.ok(result.value != null, name + ': no JSON result');
    };
  }
  const selected = process.argv.slice(2);
  for (const name of selected) assert.ok(checks[name], 'unknown read tool: ' + name);
  let failures = 0;
  for (const name of selected.length ? selected : Object.keys(checks)) {
    try { await checks[name](); console.log('PASS ' + name); }
    catch (err) { failures++; console.error('FAIL ' + name + ': ' + err.message); }
  }
  if (failures) process.exitCode = 1;
} finally { fs.rmSync(tmp, {recursive:true, force:true}); }
