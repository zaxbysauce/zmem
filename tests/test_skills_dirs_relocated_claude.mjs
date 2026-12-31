#!/usr/bin/env node
// The hook launcher and the OpenCode adapter add a relocated Claude Code's
// skills directory to the default ZMEM_SKILLS_DIRS. Same case table as
// test_skills_dirs_relocated_claude.py.
// Run: node --test tests/test_skills_dirs_relocated_claude.mjs
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire, register } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, "..");
const require = createRequire(import.meta.url);
require("./_store_guard.js"); // issue #244 isolation

// The host packages are stubbed: only the env builder is under test.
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

const launcher = require(path.join(REPO, "hooks", "zmem-launch.js"));
const plugin = await import(pathToFileURL(
  path.join(REPO, "opencode-plugin", "index.mjs")).href);
const { cases } = JSON.parse(fs.readFileSync(
  path.join(HERE, "fixtures", "claude_config_dir_cases.json"), "utf-8"));

const KEYS = ["HOME", "USERPROFILE", "CLAUDE_CONFIG_DIR", "ZMEM_SKILLS_DIRS"];

function withCase(entry, body) {
  const root = fs.realpathSync.native(
    fs.mkdtempSync(path.join(os.tmpdir(), "zmem-ccd-")));
  const saved = Object.fromEntries(KEYS.map((k) => [k, process.env[k]]));
  const cwd = process.cwd();
  try {
    for (const dir of ["home", "cwd", ...entry.dirs]) {
      fs.mkdirSync(path.join(root, dir), { recursive: true });
    }
    for (const file of entry.files || []) {
      fs.writeFileSync(path.join(root, file), "x");
    }
    for (const key of KEYS) delete process.env[key];
    process.env.HOME = process.env.USERPROFILE = path.join(root, "home");
    if (entry.value !== null) {
      process.env.CLAUDE_CONFIG_DIR = entry.value.replace("{ROOT}", () => root);
    }
    process.chdir(path.join(root, "cwd"));
    body(root);
  } finally {
    process.chdir(cwd);
    for (const key of KEYS) {
      if (saved[key] === undefined) delete process.env[key];
      else process.env[key] = saved[key];
    }
    fs.rmSync(root, { recursive: true, force: true });
  }
}

function expected(root, entry) {
  const home = path.join(root, "home");
  const dirs = [path.join(home, ".codex", "skills"),
    path.join(home, ".claude", "skills")];
  if (entry.skills !== null) dirs.push(path.join(root, entry.skills, "skills"));
  dirs.push(path.join(home, ".zcode", "skills"),
    path.join(home, ".config", "opencode", "skills"));
  return dirs;
}

const BUILDERS = {
  launcher: () => launcher.buildCanonicalEnv("claude", {}, "envdump"),
  opencode: () => plugin.buildOpenCodeEnv({}),
};

for (const [name, build] of Object.entries(BUILDERS)) {
  for (const entry of cases) {
    test(`${name}: ${entry.name}`, () => withCase(entry, (root) => {
      assert.deepEqual(
        build().ZMEM_SKILLS_DIRS.split(path.delimiter), expected(root, entry));
    }));
  }

  test(`${name}: explicit ZMEM_SKILLS_DIRS wins`, () => withCase(
    cases.find((c) => c.name === "absolute"), (root) => {
      process.env.ZMEM_SKILLS_DIRS = path.join(root, "only");
      assert.equal(build().ZMEM_SKILLS_DIRS, path.join(root, "only"));
    }));

  test(`${name}: a root that holds the list delimiter adds nothing`, () => {
    const entry = { dirs: [`a${path.delimiter}b`], value: `{ROOT}/a${path.delimiter}b`,
      skills: null };
    withCase(entry, (root) => assert.deepEqual(
      build().ZMEM_SKILLS_DIRS.split(path.delimiter), expected(root, entry)));
  });

  test(`${name}: a symlink to the default root adds nothing`, (t) => {
    const entry = cases.find((c) => c.name === "same as default");
    withCase(entry, (root) => {
      const link = path.join(root, "linked");
      try {
        fs.symlinkSync(path.join(root, "home", ".claude"), link, "junction");
      } catch (error) {
        t.skip(`symlink creation unavailable: ${error.code}`);
        return;
      }
      process.env.CLAUDE_CONFIG_DIR = link;
      assert.deepEqual(
        build().ZMEM_SKILLS_DIRS.split(path.delimiter), expected(root, entry));
    });
  });
}
