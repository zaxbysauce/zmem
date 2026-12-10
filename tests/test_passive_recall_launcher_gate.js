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

    const fixtureBroker = path.join(root, "skills", "memory", "scripts", "fleet", "broker_cli.py");
    fs.mkdirSync(path.dirname(fixtureBroker), { recursive: true });
    fs.writeFileSync(fixtureBroker, [
        "import json, os, sys",
        "from pathlib import Path",
        "assert sys.argv[1:] == ['PreToolUse', '--await-delivery']",
        "length = int(sys.stdin.buffer.readline())",
        "payload = json.loads(sys.stdin.buffer.read(length))",
        "assert payload['session_id'] == 'fixture session'",
        "payload = {'additionalContext': os.environ['ZMEM_TEST_CONTEXT']}",
        "print('<<<ZMEM_JSON>>>' + json.dumps(payload) + '<<<END>>>', flush=True)",
        "answer = sys.stdin.buffer.read(1)",
        "Path(os.environ['ZMEM_514_MARKER']).write_bytes(answer)",
        "",
    ].join("\n"), "utf8");

    for (const [context, confirmation] of [
        ["résumé for recall", "1"], ["é".repeat(5000), "0"], ["\u2028".repeat(2000), "0"],
    ]) {
        fs.unlinkSync(marker);
        const reply = spawnSync(process.execPath, [launcher, "pretool-recall"], {
            input: JSON.stringify({
                session_id: "fixture session", tool_name: "Bash", tool_input: { command: "git stash pop" },
            }),
            env: { ...process.env, PLUGIN_ROOT: root, ZMEM_514_MARKER: marker,
                ZMEM_TEST_CONTEXT: context, ZMEM_HOST: "codex", ZMEM_INJECT: "1", ZMEM_QUERY_CONTEXT: "1",
                ZMEM_DATA: tmp, ZMEM_PYTHON: process.platform === "win32" ? "python" : "python3",
                ZMEM_REMOTE_URL: "http://127.0.0.1:1/mcp" },
            encoding: "utf8", timeout: 15000,
        });
        assert.strictEqual(reply.status, 0, reply.stderr);
        const output = JSON.parse(reply.stdout).hookSpecificOutput?.additionalContext;
        assert.strictEqual(output === context, confirmation === "1");
        assert.strictEqual(fs.readFileSync(marker, "utf8"), confirmation, "launcher delivery confirmation");
    }
} finally {
    fs.rmSync(tmp, { recursive: true, force: true });
}
