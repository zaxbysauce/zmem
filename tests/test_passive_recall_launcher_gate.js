#!/usr/bin/env node
"use strict";

// Focused #514 supplementary coverage.  The cheap case drives the actual
// launcher process and proves no hook child executes; the hazardous case uses
// the same input shape and proves it stays on the established path.
require("./_store_guard.js");

const assert = require("assert");
const { spawnSync } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const repo = path.resolve(__dirname, "..");
const launcher = path.join(repo, "hooks", "zmem-launch.js");
const { normalizeCheapReadOperation } = require(launcher);
const cheapReadCases = require("./fixtures/passive-recall-cheap-read.json");
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "zmem-514-launch-"));
const root = path.join(tmp, "plugin");
const hookDir = path.join(root, "hooks");
const marker = path.join(tmp, "child-ran");
fs.mkdirSync(hookDir, { recursive: true });
const hook = path.join(hookDir, "zmem-pretool-recall.sh");
fs.writeFileSync(hook, "#!/usr/bin/env bash\nprintf child > \"$ZMEM_514_MARKER\"\nprintf '@@ZMEM@@{}\\n'\n", "utf8");
try { fs.chmodSync(hook, 0o700); } catch { /* Windows is best effort */ }

function invoke(command, tool = "Bash", logCap = "262144") {
    const env = { ...process.env, PLUGIN_ROOT: root, ZMEM_514_MARKER: marker,
        ZMEM_HOST: "codex", ZMEM_INJECT: "1", ZMEM_QUERY_CONTEXT: "1",
        ZMEM_STORE: path.join(tmp, "store.sqlite"), ZMEM_BG_LOG_MAX_BYTES: logCap };
    return spawnSync(process.execPath, [launcher, "pretool-recall"], {
        input: JSON.stringify({ session_id: "fixture session", tool_name: tool, tool_input: { command } }),
        encoding: "utf8", env, timeout: 15000,
    });
}

try {
    for (const [operation, expected] of cheapReadCases) {
        assert.strictEqual(normalizeCheapReadOperation(operation), expected, JSON.stringify(operation));
    }
    assert.strictEqual(normalizeCheapReadOperation(`git${" ".repeat(1024)}status`), "git status");
    const cheap = invoke("git status");
    assert.strictEqual(cheap.status, 0, cheap.stderr);
    assert.deepStrictEqual(JSON.parse(cheap.stdout), {});
    assert.strictEqual(fs.existsSync(marker), false, "cheap read spawned hook child");
    const decisionLog = path.join(tmp, "zmem-decisions.log");
    const decision = fs.readFileSync(decisionLog, "utf8");
    assert.match(decision, /^\[\d+\] zmem-hook status=silent reason=cheap-read ids=\[\] all=\[\] sid=fixture_session moment=pretool\n$/);
    const capped = invoke("git status", "Bash", String(Buffer.byteLength(decision)));
    assert.strictEqual(capped.status, 0, capped.stderr);
    assert.strictEqual(fs.readFileSync(decisionLog, "utf8"), decision);

    const hazard = invoke("git stash pop");
    assert.strictEqual(hazard.status, 0, hazard.stderr);
    assert.strictEqual(fs.existsSync(marker), true, "hazard did not reach hook child");

    for (const [command, tool] of [["git status", "Write"], ["cat file\npwd", "Bash"]]) {
        fs.unlinkSync(marker);
        const event = invoke(command, tool);
        assert.strictEqual(event.status, 0, event.stderr);
        assert.strictEqual(fs.existsSync(marker), true, `${tool} event bypassed the hook child`);
    }
} finally {
    fs.rmSync(tmp, { recursive: true, force: true });
}
