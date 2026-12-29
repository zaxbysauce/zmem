#!/usr/bin/env node
// test_deepseek_plugin.js - DeepSeek adapter failure-diagnostic test (#608).
//
// The DeepSeek adapter's host runtime package (@deepseek-ai/dsh-llm) is not
// installable in this repository, so index.mjs cannot be imported standalone.
// This test therefore exercises the REAL diagnostics module the adapter calls,
// proves it is fail-open and bounded, and statically proves index.mjs wires it
// into the registration failure branch (the same source-level technique the
// repository's host-wiring tests use).
//
// Run: node tests/test_deepseek_plugin.js   (exit 0 = all pass)

"use strict";
require("./_store_guard.js"); // issue #244 isolation guard

const fs = require("fs");
const path = require("path");
const { pathToFileURL } = require("url");

const REPO = path.resolve(__dirname, "..");
const DIAGNOSTICS_URL = pathToFileURL(
  path.join(REPO, "deepseek-plugin", "diagnostics.mjs")).href;
const INDEX_SOURCE = path.join(REPO, "deepseek-plugin", "index.mjs");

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

async function main() {
  const mod = await import(DIAGNOSTICS_URL);
  ok("diagnostics exports noteRegistryFailure",
    typeof mod.noteRegistryFailure === "function");

  const errors = [];
  const originalError = console.error;
  console.error = (...args) => { errors.push(args.join(" ")); };
  try {
    mod.noteRegistryFailure("sid-ds-608-failure", "code=0");
    mod.noteCaptureRefusal("capture", "hub_missing_apply_ops");
  } finally {
    console.error = originalError;
  }
  ok("a failed registration is reported on the host console",
    errors.some((line) => line.includes("session identity registration failed")
      && line.includes("sid-ds-608-failure")), errors.join(" | "));

  ok("a hub refusal names the missing tool without suggesting a namespace change",
    errors.some((line) => line.includes("hub_missing_apply_ops")
      && line.includes("nothing was queued") && !line.includes("ZMEM_NAMESPACE")));

  const hostile = [];
  console.error = (...args) => { hostile.push(args.join(" ")); };
  try {
    mod.noteRegistryFailure("evil\n[zmem] forged", "x".repeat(500));
  } finally {
    console.error = originalError;
  }
  const hostileLine = hostile.join("\n");
  ok("the diagnostic neutralizes newlines and bounds both fields",
    !/[\r\n]/.test(hostileLine) && hostileLine.length < 260,
    JSON.stringify(hostileLine).slice(0, 200));

  console.error = () => { throw new Error("console unavailable"); };
  let threw = false;
  try {
    mod.noteRegistryFailure("sid-ds-608-throwing-console");
  } catch {
    threw = true;
  } finally {
    console.error = originalError;
  }
  ok("the diagnostic is fail-open when the console throws", !threw);

  const source = fs.readFileSync(INDEX_SOURCE, "utf8");
  ok("index.mjs wires the diagnostic into the registration failure branch",
    /noteRegistryFailure\(registryIdent\.session/.test(source));
  ok("index.mjs keeps the fire-and-forget registration non-blocking",
    /Promise\.resolve\(backend\.runTool/.test(source)
    && !/await\s+backend\.runTool\(\["session-register"/.test(source));
}

main().then(() => {
  console.log("");
  console.log(passed + " passed, " + failed + " failed");
  if (failed) {
    console.log("FAILURES:");
    for (const f of failures) console.log("  " + f);
  }
  process.exit(failed ? 1 : 0);
}).catch((exc) => {
  console.error("test_deepseek_plugin: fatal: " + (exc && exc.stack || exc));
  process.exit(1);
});
