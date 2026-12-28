#!/usr/bin/env node
// Issue #707: replacement survives the real DeepSeek queue and apply path.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { registerTools } from '../deepseek-plugin/tools.mjs';
import { runTool } from '../deepseek-plugin/launcher.mjs';
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'zmem-a12-update-'));
for (const k of Object.keys(process.env)) if (k.startsWith('ZMEM_') || ['CLAUDE_PLUGIN_DATA','ZCODE_PLUGIN_DATA'].includes(k)) delete process.env[k];
Object.assign(process.env, { ZMEM_STORE:path.join(tmp,'store.sqlite'), ZMEM_DATA:tmp,
  ZMEM_MODELS_DIR:path.join(tmp,'missing'), ZMEM_MODEL_AUTODOWNLOAD:'0', ZMEM_NAMESPACE:'user:global' });
createRequire(import.meta.url)('./_store_guard.js');
const tools = {};
registerTools({tools:{register: spec => { tools[spec.name] = spec; }}});
async function check(name, override) {
  const oldContent = 'original a12 ' + name + ' windlass';
  const newContent = 'replacement a12 ' + name + ' ledger';
  const added = await tools.zmem_add.execute({namespace:'project:a12', type:'fact', content:oldContent});
  assert.equal(added.value?.status, 'committed', JSON.stringify(added));
  const id = added.value.canonical_id;
  const result = await tools.zmem_supersede.execute({id, content:newContent, ...(override ? {namespace:override} : {})});
  assert.equal(result.value?.status, 'committed', JSON.stringify(result));
  const successorId = result.value.canonical_id;
  assert.notEqual(successorId, id, 'replacement must have a distinct successor id: ' + JSON.stringify(result));
  const old = await runTool(['get','--id',id]);
  const successor = await runTool(['get','--id',successorId]);
  assert.equal(old.code, 0, JSON.stringify(old.raw));
  assert.equal(successor.code, 0, JSON.stringify(successor.raw));
  assert.equal(old.result.content, oldContent);
  assert.ok(old.result.superseded_at, JSON.stringify(old.result));
  assert.equal(successor.result.content, newContent);
  assert.equal(successor.result.update_of, id);
  assert.equal(successor.result.namespace, override || 'project:a12');
  assert.equal(successor.result.superseded_at, null);
}
try {
  const checks = { inherited: () => check('inherited'), explicit: () => check('explicit','project:other') };
  const selected = process.argv.slice(2);
  for (const name of selected) assert.ok(checks[name], 'unknown check: ' + name);
  let failures=0;
  for (const name of selected.length ? selected : Object.keys(checks)) {
    try { await checks[name](); console.log('PASS ' + name); }
    catch (e) { failures++; console.error('FAIL ' + name + ': ' + e.message); }
  }
  if (failures) process.exitCode=1;
} finally { fs.rmSync(tmp,{recursive:true,force:true}); }
