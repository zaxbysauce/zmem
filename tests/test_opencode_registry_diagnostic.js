#!/usr/bin/env node
// test_opencode_registry_diagnostic.js - OpenCode adapter diagnostic (#608).
//
// Drives the REAL opencode-plugin/diagnostics.mjs (the module index.mjs calls
// when a registry write fails) and statically proves index.mjs wires it into
// both failure branches. The full host test (tests/test_opencode_plugin.js)
// needs @opencode-ai/plugin installed; this check deliberately does not.
//
// Run: node tests/test_opencode_registry_diagnostic.js   (exit 0 = all pass)

"use strict";
require("./_store_guard.js"); // issue #244 isolation guard

const fs = require("fs");
const path = require("path");
const { pathToFileURL } = require("url");

const REPO = path.resolve(__dirname, "..");
const DIAGNOSTICS_URL = pathToFileURL(
  path.join(REPO, "opencode-plugin", "diagnostics.mjs")).href;
const INDEX_SOURCE = path.join(REPO, "opencode-plugin", "index.mjs");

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
  ok("diagnostics exports noteSessionRegistrationFailure",
    typeof mod.noteSessionRegistrationFailure === "function");

  const errors = [];
  const originalError = console.error;
  console.error = (...args) => { errors.push(args.join(" ")); };
  try {
    mod.noteSessionRegistrationFailure("sess-oc-608", "code=0 registered=false");
  } finally {
    console.error = originalError;
  }
  ok("a failed registration is reported on the host console",
    errors.some((line) => line.includes("session identity registration failed")
      && line.includes("sess-oc-608")), errors.join(" | "));

  const hostile = [];
  console.error = (...args) => { hostile.push(args.join(" ")); };
  try {
    mod.noteSessionRegistrationFailure("evil\n[zmem] forged", "y".repeat(500));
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
    mod.noteSessionRegistrationFailure("sess-oc-608-throwing-console");
  } catch {
    threw = true;
  } finally {
    console.error = originalError;
  }
  ok("the diagnostic is fail-open when the console throws", !threw);

  const source = fs.readFileSync(INDEX_SOURCE, "utf8");
  ok("index.mjs imports the diagnostics module",
    /from "\.\/diagnostics\.mjs"/.test(source));
  ok("index.mjs reports the spawn-error branch",
    /noteOnce\("spawn-error"\)/.test(source));
  ok("index.mjs reports the failed-receipt branch",
    /noteOnce\("code="/.test(source));
  ok("index.mjs bounds retries and duplicate notes",
    /REGISTRATION_FAILURE_CAP/.test(source)
    && /if \(noted\) return;/.test(source));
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
  console.error("test_opencode_registry_diagnostic: fatal: "
    + (exc && exc.stack || exc));
  process.exit(1);
});
