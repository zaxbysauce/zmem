#!/usr/bin/env node
// test_launcher.js — Phase 3 host-adapter tests for zmem-launch.js.
//
// Drives the REAL zmem-launch.js + zmem-session-start.sh / zmem-recall.sh
// against a TEMP ZMEM_DATA store (never the box store). Covers CRITIC BLOCKER 2:
//   - per-host envelope translation (claude → hookSpecificOutput, zcode → bare)
//   - payload survives stray consolidate-style stdout noise (sentinel extraction)
//   - canonical ZMEM_NAMESPACE == host.resolve_namespace(project) (P2/P3 gap)
//   - encoded-budget truncation stays <= budget
//   - stdin bytes replayed to the child verbatim
//   - no ~5s session-start stall
//
// Run: node tests/test_launcher.js   (exit 0 = all pass)

"use strict";
require("./_store_guard.js"); // issue #244 isolation guard

const { spawnSync, execFileSync } = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const path = require("path");
// The default skills list follows CLAUDE_CONFIG_DIR: clear an inherited one.
delete process.env.CLAUDE_CONFIG_DIR;

const REPO = path.resolve(__dirname, "..");
const LAUNCHER = path.join(REPO, "hooks", "zmem-launch.js");
const STORE_PY = path.join(REPO, "skills", "memory", "scripts", "store.py");
const HOST_PY = path.join(REPO, "skills", "memory", "scripts", "host.py");
const launch = require(path.join(REPO, "hooks", "zmem-launch.js"));

const PYTHON = process.platform === "win32" ? "python" : "python3";

let passed = 0;
let failed = 0;
const failures = [];

function ok(name, cond, detail) {
    if (cond) {
        passed++;
        console.log("  PASS  " + name);
    } else {
        failed++;
        failures.push(name + (detail ? "  — " + detail : ""));
        console.log("  FAIL  " + name + (detail ? "  — " + detail : ""));
    }
}

function eq(name, actual, expected) {
    ok(name, actual === expected, `expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
}

// --- helpers ---------------------------------------------------------------

// A clean env with all host/canonical vars stripped, plus overrides applied.
function envWith(overrides) {
    const e = { ...process.env };
    for (const k of [
        "ZMEM_HOST", "ZMEM_ROOT", "ZMEM_DATA", "ZMEM_STORE", "ZMEM_PROJECT", "ZMEM_SESSION",
        "ZMEM_TRANSCRIPT", "ZMEM_AGENT_TRANSCRIPT", "ZMEM_AGENT_TYPE",
        "ZMEM_AGENT_ID", "ZMEM_NAMESPACE", "ZMEM_SKILLS_DIRS",
        "ZMEM_TIER0", "ZMEM_CTX_BUDGET", "ZMEM_SESSION_SOURCE", "ZMEM_CAPTURE",
        "PLUGIN_ROOT", "PLUGIN_DATA", "CODEX_PROJECT_DIR",
        // issue #66: OPENCODE_PLUGIN_ROOT now drives host detection ahead of
        // PLUGIN_ROOT — an ambient OpenCode session must not flip the host of
        // every sandboxed subprocess leg below (finding F10).
        "OPENCODE_PLUGIN_ROOT",
        "CLAUDE_PLUGIN_ROOT", "ZCODE_PLUGIN_ROOT", "CLAUDE_PROJECT_DIR",
        "ZCODE_PROJECT_DIR", "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA",
        "CLAUDE_SESSION_ID", "CLAUDE_PLUGIN_OPTION_STOREDIRECTORY",
        "ZMEM_CONVENTION_INTERVAL", "ZMEM_INJECT", "ZMEM_BASH_PATH",
        "ZCODE_SESSION_ID", "ZMEM_LAUNCHER_WATCHDOG_MS",
    ]) {
        delete e[k];
    }
    return Object.assign(e, overrides);
}

// Guardrail the envWith contract: stripping ZMEM_STORE is load-bearing (it
// outranks ZMEM_DATA in host.resolve_store_path), so an ambient value must
// never survive into a sandboxed subprocess env.
{
    const saved = process.env.ZMEM_STORE;
    process.env.ZMEM_STORE = "C:\\ambient-store\\store.sqlite";
    const out = envWith({ ZMEM_DATA: "C:\\sandbox" });
    if (saved === undefined) delete process.env.ZMEM_STORE;
    else process.env.ZMEM_STORE = saved;
    ok("envWith: strips ambient ZMEM_STORE (would otherwise outrank the sandbox ZMEM_DATA)",
        !("ZMEM_STORE" in out) && out.ZMEM_DATA === "C:\\sandbox",
        "ZMEM_STORE present: " + Object.prototype.hasOwnProperty.call(out, "ZMEM_STORE"));
}

function runLauncher(hook, payload, env, timeout = 30000) {
    return spawnSync("node", [LAUNCHER, hook], {
        input: payload,
        env,
        encoding: "utf8",
        timeout: timeout,
    });
}

// Evidence adapters receive both successful and failed PostToolUse-shaped
// payloads.  Keep the fake writer local so these assertions exercise the real
// exported adapter functions without creating a store or a detached process.
function captureEvidence(payload, meta = payload) {
    let data = "";
    const child = {
        stdin: { write(value) { data += value; }, end() {}, on() {} },
        on(eventName, callback) {
            if (eventName === "close" && typeof callback === "function") callback();
            return this;
        },
        unref() {},
    };
    const ok = launch.recordEvidence(
        "codex", "convention-capture", payload, meta,
        { ZMEM_ROOT: REPO }, () => "2026-09-17T00:00:00Z", () => child,
    );
    return { ok, row: data ? JSON.parse(data) : null };
}

// Issue #170 acceptance seam: exercise the three closed launcher lanes with
// deterministic IDs and the later #183 edit/user_prompt semantics preserved.
function testEvidenceCaptureForHost(host) {
    const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "zmem-evidence-" + host + "-"));
    const session = "fixture-session-" + host;
    const expected = JSON.parse(fs.readFileSync(
        path.join(REPO, "tests", "fixtures", "evidence", "expected-" + host + ".json"),
        "utf8",
    ));
    const refPath = "fixture/" + host + ".json";
    const events = [
        {
            hook: "convention-capture",
            payload: { session_id: session, tool_name: "Bash", tool_input: { command: "git status" } },
        },
        {
            hook: "convention-capture",
            payload: { session_id: session, tool_name: "Bash", tool_input: { command: "python -m unittest" } },
        },
        {
            hook: "capture-failure",
            payload: {
                session_id: session, tool_name: "Bash",
                tool_input: { command: "exit 1" }, error: "permission denied",
            },
        },
        {
            hook: "reflect",
            payload: { session_id: session, stop_hook_active: false, result: "complete" },
        },
    ];
    const env = {
        ZMEM_ROOT: REPO,
        ZMEM_STORE: path.join(scratch, "store.sqlite"),
        ZMEM_DATA: scratch,
        ZMEM_MODELS_DIR: path.join(scratch, "missing-models"),
        ZMEM_MODEL_AUTODOWNLOAD: "0",
        ZMEM_NAMESPACE: "project:issue170",
        ZMEM_HOST: host,
    };
    const rows = [];
    events.forEach((event, index) => {
        let input = "";
        const calls = [];
        const child = {
            stdin: {
                write(value) { input += String(value); },
                end() {},
            },
            on(eventName, callback) {
                if (eventName === "close") callback();
                return this;
            },
            unref() {},
        };
        const id = expected[index].id;
        event.payload.evidence_id = id;
        event.payload.ref_path = refPath;
        if (event.hook === "capture-failure") event.payload.error = "permission denied";
        const accepted = launch.recordEvidence(
            host,
            event.hook,
            event.payload,
            { session_id: session, evidence_id: id },
            env,
            () => "2026-09-10T00:00:00Z",
            (...args) => { calls.push(args); return child; },
        );
        ok("issue #170 " + host + " writer accepts " + event.hook, accepted, "writer rejected");
        eq("issue #170 " + host + " writer emits one detached call", calls.length, 1);
        const row = input ? JSON.parse(input) : null;
        rows.push(row);
        eq("issue #170 " + host + " lane is closed host", row && row.lane, host);
        eq("issue #170 " + host + " kind is deterministic", row && row.kind, expected[index].kind);
        eq("issue #170 " + host + " moment is deterministic", row && row.moment, expected[index].moment);
        eq("issue #170 " + host + " timestamp has second precision", row && row.ts, "2026-09-10T00:00:00Z");
        eq("issue #170 " + host + " fixture ID is preserved", row && row.id, id);
        ok("issue #170 " + host + " writer is detached", calls[0] && calls[0][2] && calls[0][2].detached,
            JSON.stringify(calls[0] && calls[0][2]));
        eq("issue #170 " + host + " writer stdio is ignored", JSON.stringify(calls[0] && calls[0][2] && calls[0][2].stdio),
            JSON.stringify(["pipe", "ignore", "ignore"]));
    });
    const hydrated = rows.map((row) => ({
        id: row.id,
        session_id: row.session_id,
        lane: row.lane,
        moment: row.moment,
        kind: row.kind,
        ts: row.ts,
        hash: crypto.createHash("sha256").update(`${row.kind}|${row.ts}|${row.excerpt}`).digest("hex"),
        excerpt: row.excerpt,
        ref_path: row.ref_path,
        ref_offset: row.ref_offset,
    }));
    eq("issue #170 " + host + " four rows match committed expected fixture",
        JSON.stringify(hydrated), JSON.stringify(expected));

    // Preserve the later #183 edit classification alongside the canonical
    // host fixture, whose two successful events intentionally use Bash.
    let editInput = "";
    const editChild = {
        stdin: { write(value) { editInput += String(value); }, end() {} },
        on(eventName, callback) {
            if (eventName === "close" && typeof callback === "function") callback();
            return this;
        },
        unref() {},
    };
    launch.recordEvidence(
        host,
        "convention-capture",
        { session_id: session, tool_name: "Edit", tool_input: { file_path: "src/main.py" } },
        { session_id: session, evidence_id: "00000000-0000-4000-8000-000000009999" },
        env,
        () => "2026-09-10T00:00:00Z",
        () => editChild,
    );
    eq("issue #170 " + host + " preserves #183 edit kind", JSON.parse(editInput).kind, "edit");
    fs.rmSync(scratch, { recursive: true, force: true });
}

function testEvidenceFailureIsolation() {
    let attempts = 0;
    const payload = {
        session_id: "issue170-isolation",
        tool_name: "Bash",
        tool_input: { command: "git status" },
    };
    let threw = false;
    let accepted = false;
    try {
        accepted = launch.recordEvidence(
            "codex", "convention-capture", payload,
            { session_id: payload.session_id, evidence_id: "00000000-0000-4000-8000-000000001899" },
            { ZMEM_ROOT: REPO },
            () => "2026-09-10T00:00:00Z",
            () => { attempts++; throw new Error("writer unavailable"); },
        );
    } catch (error) {
        threw = true;
    }
    eq("issue #170 writer failure returns fail-open false", accepted, false);
    eq("issue #170 writer failure does not throw", threw, false);
    eq("issue #170 writer failure attempts one spawn", attempts, 1);
    const invalid = launch.recordEvidence(
        "codex", "convention-capture", { tool_name: "Bash" }, {},
        { ZMEM_ROOT: REPO }, () => "2026-09-10T00:00:00Z",
        () => { throw new Error("must not spawn"); },
    );
    eq("issue #170 invalid writer payload fails open", invalid, false);
}

console.log("\n[issue #170] named evidence-writer acceptance seams");
for (const host of ["claude", "codex", "zcode"]) testEvidenceCaptureForHost(host);
testEvidenceFailureIsolation();

{
    const nestedFailure = {
        tool_name: "Edit",
        tool_input: { file_path: "src/conflict.py" },
        session_id: "s-status",
        status: "ok",
        result: { status: "failed", message: "permission denied" },
    };
    const nested = captureEvidence(nestedFailure);
    eq("evidence: nested failure beats successful top-level status", nested.ok, false);
    eq("evidence: nested failure cannot create edit row", nested.row, null);
    const normalized = launch.normalizeCodexFailurePayload(nestedFailure);
    eq("codex failure: nested failure is normalized", normalized !== null, true);
    eq("codex failure: nested message is actionable", normalized && normalized.error,
        "permission denied");

    const toolResultFailure = {
        tool_name: "Write",
        tool_input: { file_path: "src/tool-result.py" },
        session_id: "s-status",
        status: "success",
        tool_result: { status: "error", message: "tool rejected" },
    };
    eq("evidence: tool_result failure beats success", captureEvidence(toolResultFailure).ok, false);
    eq("codex failure: tool_result failure is normalized",
        launch.normalizeCodexFailurePayload(toolResultFailure).error, "tool rejected");

    const success = {
        tool_name: "Edit",
        tool_input: { file_path: "src/success.py" },
        session_id: "s-status",
        status: "success",
        result: { status: "ok", message: "written" },
    };
    const successfulRow = captureEvidence(success);
    eq("evidence: all-success payload remains admitted", successfulRow.ok, true);
    eq("evidence: all-success payload remains edit", successfulRow.row && successfulRow.row.kind, "edit");
    eq("codex failure: all-success payload remains absent", launch.normalizeCodexFailurePayload(success), null);

    for (const [label, value] of [
        ["false", false], ["zero", 0], ["empty", ""], ["whitespace", "   "],
        ["null", null], ["empty-array", []], ["empty-object", {}],
    ]) {
        const controlled = {
            tool_name: "Edit",
            tool_input: { file_path: `src/control-${label}.py` },
            session_id: "s-status",
            status: "success",
            result: { status: "ok" },
            error: value,
        };
        const controlledRow = captureEvidence(controlled);
        eq(`evidence: ${label} error control remains successful`, controlledRow.ok, true);
        eq(`codex failure: ${label} error control remains absent`,
            launch.normalizeCodexFailurePayload(controlled), null);
    }

    for (const [label, value] of [["one", 1], ["two", 2], ["negative-one", -1]]) {
        for (const [carrier, wrapped] of [
            ["top-level", { error: value }],
            ["result", { result: { status: "ok", error: value } }],
            ["tool-result", { tool_result: { status: "ok", error: value } }],
            ["tool-output", { tool_output: { status: "ok", error: value } }],
        ]) {
            const numericFailure = {
                tool_name: "Edit",
                tool_input: { file_path: `src/numeric-${carrier}-${label}.py` },
                session_id: "s-status",
                status: "ok",
                ...wrapped,
            };
            const numericRow = captureEvidence(numericFailure);
            eq(`evidence: ${carrier} numeric ${label} is rejected`, numericRow.ok, false);
            eq(`evidence: ${carrier} numeric ${label} has no row`, numericRow.row, null);
            eq(`codex failure: ${carrier} numeric ${label} has no fabricated error`,
                launch.normalizeCodexFailurePayload(numericFailure), null);
        }
    }

    for (const [carrier, wrapped] of [
        ["top-level", { error: 1 }],
        ["result", { result: { status: "ok", error: 1 } }],
        ["tool-result", { tool_result: { status: "ok", error: 1 } }],
        ["tool-output", { tool_output: { status: "ok", error: 1 } }],
    ]) {
        const numericWithMessage = {
            tool_name: "Edit",
            tool_input: { file_path: `src/numeric-${carrier}-message.py` },
            session_id: "s-status",
            status: "ok",
            stderr: "write refused",
            ...wrapped,
        };
        eq(`evidence: ${carrier} numeric failure with stderr is rejected`,
            captureEvidence(numericWithMessage).ok, false);
        eq(`codex failure: ${carrier} numeric failure preserves stderr`,
            launch.normalizeCodexFailurePayload(numericWithMessage).error,
            "write refused");
    }

    const outputFailure = {
        tool_name: "Edit",
        tool_input: { file_path: "src/tool-output.py" },
        session_id: "s-status",
        status: "ok",
        tool_output: { status: "error", error_type: "denied" },
    };
    eq("evidence: tool_output failure cannot create edit row", captureEvidence(outputFailure).ok, false);
    eq("codex failure: tool_output type is actionable",
        launch.normalizeCodexFailurePayload(outputFailure).error, "denied");

    const splitFailure = captureEvidence(
        { tool_name: "Edit", tool_input: { file_path: "src/meta-failure.py" }, session_id: "s-status" },
        { status: "ok", result: { status: "failed", message: "meta refused" }, session_id: "s-status" },
    );
    eq("evidence: metadata failure cannot create edit row", splitFailure.ok, false);
}

function resolveNs(projectDir) {
    const code =
        "import sys; sys.path.insert(0, sys.argv[1]); import host; " +
        "print(host.resolve_namespace(sys.argv[2]))";
    return execFileSync(
        PYTHON,
        ["-c", code, path.dirname(HOST_PY), projectDir],
        { encoding: "utf8" }
    ).trim();
}

// Render a value exactly as the hooks do when interpolating it into the
// suggested `store.py add ...` command — i.e. through shlex.quote.
//
// Do NOT assume a value is quote-free just because it looks benign: whether
// shlex.quote adds quotes depends on the CONTENT, and a test fixture does not
// control that. A GitHub Windows runner's temp dir resolves to an 8.3 short
// path (a `C:\Users\<runner8.3>\...` form); `~` is shell-special, so the
// namespace derived from it comes back single-quoted there while the identical
// assertion passes unquoted on a developer box. Asking Python for the answer
// keeps the expectation right for whatever the path happens to be.
function shquote(s) {
    return execFileSync(
        PYTHON,
        ["-c", "import shlex,sys; sys.stdout.write(shlex.quote(sys.argv[1]))", s],
        { encoding: "utf8" }
    );
}

// Resolve the store path store.py would pick from the AMBIENT (raw process.env)
// environment — the path an env-less subprocess would open. Delegated to
// host.resolve_store_path() (same pattern as resolveNs above) so the precedence
// cannot drift between the test and the runtime. Used by the hostile-injection
// isolation guard to detect writes into a real (non-sandbox) store.
function defaultStorePath() {
    const code =
        "import sys; sys.path.insert(0, sys.argv[1]); import host; " +
        "print(host.resolve_store_path())";
    return execFileSync(
        PYTHON,
        ["-c", code, path.dirname(HOST_PY)],
        { encoding: "utf8" }
    ).trim();
}

// Read-only total row count of a store. 0 when the file does not exist. Throws
// (rather than returning a sentinel) if the file exists but cannot be read, so
// the isolation guard can never pass vacuously on a broken store.
function countStoreRows(dbPath) {
    if (!fs.existsSync(dbPath)) return 0;
    // A concurrent live zmem writer can transiently hold the DB lock; retry a
    // few times so the isolation guard doesn't fail spuriously on a locked
    // table read (the lock clears once the writer commits).
    const code = [
        "import sqlite3, sys, time",
        "for attempt in range(4):",
        "    try:",
        "        c = sqlite3.connect(sys.argv[1], timeout=5.0)",
        "        print(c.execute(\"SELECT COUNT(*) FROM memory\").fetchone()[0])",
        "        break",
        "    except sqlite3.OperationalError as e:",
        "        if 'locked' not in str(e).lower() or attempt == 3:",
        "            print('ERR')",
        "            break",
        "        time.sleep(0.2)",
    ].join("\n");
    const r = execFileSync(PYTHON, ["-c", code, dbPath], { encoding: "utf8" }).trim();
    if (r === "ERR") throw new Error("countStoreRows: could not read store " + dbPath);
    return parseInt(r, 10);
}

// Isolation guard: the hostile sub-tests execute a rendered `store.py add ...`
// through bash. If that child ever inherits the ambient environment instead of a
// sandboxed ZMEM_DATA, it opens/creates and writes the DEFAULT store. Assert the
// default store is untouched (same file existence, same total row count) across
// fn. This fails the suite if any of the guarded calls leaks, so the class cannot
// regress silently.
function assertNoDefaultStoreLeak(label, fn) {
    const db = defaultStorePath();
    const existedBefore = fs.existsSync(db);
    const rowsBefore = countStoreRows(db);
    fn();
    const existedAfter = fs.existsSync(db);
    const rowsAfter = countStoreRows(db);
    ok("isolation[" + label + "]: hostile subprocess must not open/write the default store (" + db + ")",
        existedAfter === existedBefore && rowsAfter === rowsBefore,
        `exists ${existedBefore}->${existedAfter}, rows ${rowsBefore}->${rowsAfter}`);
}

function seed(dataDir, namespace, type, content, confidence) {
    execFileSync(
        PYTHON,
        [STORE_PY, "add", "--namespace", namespace, "--type", type,
            "--content", content, "--confidence", String(confidence), "--signal", "user"],
        { env: envWith({ ZMEM_DATA: dataDir }), encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }
    );
}

// --- temp workspace --------------------------------------------------------
const TMP_ROOT = path.join(REPO, ".tmp-tests");
fs.mkdirSync(TMP_ROOT, { recursive: true });
const TMP = fs.mkdtempSync(path.join(TMP_ROOT, "zmem-p3-"));
const DATA = path.join(TMP, "data");
const PROJ = path.join(TMP, "proj");
fs.mkdirSync(DATA, { recursive: true });
fs.mkdirSync(PROJ, { recursive: true });

console.log("\n[0] Git-for-Windows child PATH derivation");

if (process.platform === "win32") {
    const fakeGitRoot = path.join(TMP, "PortableGit");
    const fakeUsrBin = path.join(fakeGitRoot, "usr", "bin");
    const fakeGitBin = path.join(fakeGitRoot, "bin");
    fs.mkdirSync(fakeUsrBin, { recursive: true });
    fs.mkdirSync(fakeGitBin, { recursive: true });
    const fakeBash = path.join(fakeUsrBin, "bash.exe");
    fs.writeFileSync(fakeBash, "");
    const child = launch.buildChildEnv({ PATH: "C:\\Windows" }, fakeBash);
    const pathParts = child.PATH.split(path.delimiter);
    ok("child PATH contains Git bin", pathParts.includes(fakeGitBin), child.PATH);
    ok(
        "child PATH avoids usr/usr/bin",
        !pathParts.includes(path.join(fakeGitRoot, "usr", "usr", "bin")),
        child.PATH
    );

    const directGitRoot = path.join(TMP, "PortableGit-direct");
    const directGitBin = path.join(directGitRoot, "bin");
    const directUsrBin = path.join(directGitRoot, "usr", "bin");
    fs.mkdirSync(directGitBin, { recursive: true });
    fs.mkdirSync(directUsrBin, { recursive: true });
    const directBash = path.join(directGitBin, "bash.exe");
    fs.writeFileSync(directBash, "");
    const directChild = launch.buildChildEnv({ PATH: "C:\\Windows" }, directBash);
    const directParts = directChild.PATH.split(path.delimiter);
    ok("direct Git bin PATH contains usr/bin", directParts.includes(directUsrBin), directChild.PATH);
    ok("direct Git bin PATH keeps bin", directParts.includes(directGitBin), directChild.PATH);
}

const NS = resolveNs(PROJ); // non-git dir → project:<abspath key>
seed(DATA, NS, "lesson", "Always run the launcher tests before pushing.", 0.9);
seed(DATA, NS, "fact", "The host adapter exports canonical ZMEM_ env.", 0.8);

const SESSION_PAYLOAD = JSON.stringify({
    session_id: "sess-p3",
    transcript_path: "C:\\tmp\\transcript.jsonl",
    cwd: PROJ,
    hook_event_name: "SessionStart",
    source: "startup",
});

console.log("\n[1] End-to-end envelope translation (real session-start.sh, seeded temp store)");

{
    const r = runLauncher("session-start", SESSION_PAYLOAD, envWith({
        ZMEM_DATA: DATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
    }));
    let obj = null;
    try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
    ok("claude: stdout is valid JSON", obj !== null, r.stdout.slice(0, 200));
    ok("claude: has hookSpecificOutput", !!(obj && obj.hookSpecificOutput));
    eq("claude: hookEventName == SessionStart",
        obj && obj.hookSpecificOutput && obj.hookSpecificOutput.hookEventName, "SessionStart");
    ok("claude: additionalContext contains seeded row",
        !!(obj && obj.hookSpecificOutput &&
            /Always run the launcher tests/.test(obj.hookSpecificOutput.additionalContext)));
    ok("claude: NOT a bare additionalContext", !(obj && obj.additionalContext));
}

{
    // Issue #117: distinct session id — the delivery ledger now suppresses
    // re-delivery for a repeated session id, and this leg tests envelope
    // SHAPE (bare additionalContext), not dedup.
    const ZC_PAYLOAD = JSON.stringify({
        ...JSON.parse(SESSION_PAYLOAD), session_id: "sess-p3-zcode",
    });
    const r = runLauncher("session-start", ZC_PAYLOAD, envWith({
        ZMEM_DATA: DATA, ZCODE_PLUGIN_ROOT: REPO, ZCODE_PROJECT_DIR: PROJ,
    }));
    let obj = null;
    try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
    ok("zcode: stdout is valid JSON", obj !== null, r.stdout.slice(0, 200));
    ok("zcode: bare additionalContext (no hookSpecificOutput)",
        !!(obj && obj.additionalContext && !obj.hookSpecificOutput));
    ok("zcode: additionalContext contains seeded row",
        !!(obj && /canonical ZMEM_ env/.test(obj.additionalContext || "")));
}

console.log("\n[2] Payload survives stray organize-style stdout noise");

{
    // Wrapper plugin root: runs the REAL session-start.sh (via ZMEM_ROOT=repo),
    // then prints organize-style noise onto the SAME stdout stream after the
    // sentinel. host.py copied in so the launcher resolves the same namespace.
    const WROOT = path.join(TMP, "wrap");
    fs.mkdirSync(path.join(WROOT, "hooks"), { recursive: true });
    fs.mkdirSync(path.join(WROOT, "skills", "memory", "scripts"), { recursive: true });
    fs.copyFileSync(HOST_PY, path.join(WROOT, "skills", "memory", "scripts", "host.py"));
    const repoBash = REPO.replace(/\\/g, "/");
    const wrapper =
        "#!/usr/bin/env bash\n" +
        "set -u\n" +
        `export ZMEM_ROOT="${REPO.replace(/\\/g, "\\\\")}"\n` +
        `bash "${repoBash}/hooks/zmem-session-start.sh"\n` +
        "rc=$?\n" +
        'echo "[zmem] merged 9 memories into 3"\n' +
        'printf "stray non-json line\\n"\n' +
        "exit $rc\n";
    fs.writeFileSync(path.join(WROOT, "hooks", "zmem-session-start.sh"), wrapper);

    // Issue #117: distinct session id (dedup would suppress a third
    // delivery of the same rows to sess-p3); this leg tests noise handling.
    const NOISE_PAYLOAD = JSON.stringify({
        ...JSON.parse(SESSION_PAYLOAD), session_id: "sess-p3-noise",
    });
    const r = runLauncher("session-start", NOISE_PAYLOAD, envWith({
        ZMEM_DATA: DATA, CLAUDE_PLUGIN_ROOT: WROOT, CLAUDE_PROJECT_DIR: PROJ,
    }));
    let obj = null;
    try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
    ok("noise: launcher stdout is clean single JSON envelope", obj !== null, r.stdout.slice(0, 200));
    ok("noise: no [zmem] merged leaked into launcher stdout",
        !/\[zmem\] merged/.test(r.stdout));
    eq("noise: still SessionStart envelope",
        obj && obj.hookSpecificOutput && obj.hookSpecificOutput.hookEventName, "SessionStart");
    ok("noise: seeded row still present despite trailing noise",
        !!(obj && obj.hookSpecificOutput &&
            /Always run the launcher tests/.test(obj.hookSpecificOutput.additionalContext)));
}

console.log("\n[3] extractPayload — sentinel extraction robustness (unit)");

{
    ok("extract: noise bracketing sentinel",
        JSON.stringify(launch.extractPayload(
            'garbage\n<<<ZMEM_JSON>>>{"additionalContext":"x"}<<<END>>>\n[zmem] merged 3'
        )) === '{"additionalContext":"x"}');
    ok("extract: LAST complete pair wins",
        launch.extractPayload(
            '<<<ZMEM_JSON>>>{"additionalContext":"OLD"}<<<END>>>' +
            '<<<ZMEM_JSON>>>{"additionalContext":"NEW"}<<<END>>>'
        ).additionalContext === "NEW");
    ok("extract: trailing unterminated START ignored",
        launch.extractPayload(
            '<<<ZMEM_JSON>>>{"additionalContext":"real"}<<<END>>><<<ZMEM_JSON>>>{trunc'
        ).additionalContext === "real");
    eq("extract: missing sentinel → null", launch.extractPayload("no sentinel here"), null);
    eq("extract: invalid JSON in sentinel → null",
        launch.extractPayload("<<<ZMEM_JSON>>>{not json}<<<END>>>"), null);
}

console.log("\n[4] Canonical ZMEM_NAMESPACE == host.resolve_namespace(project)");

{
    // envdump helper plugin root (not a translated hook → passthrough stdout).
    const EROOT = path.join(TMP, "envroot");
    fs.mkdirSync(path.join(EROOT, "hooks"), { recursive: true });
    fs.mkdirSync(path.join(EROOT, "skills", "memory", "scripts"), { recursive: true });
    fs.copyFileSync(HOST_PY, path.join(EROOT, "skills", "memory", "scripts", "host.py"));
    const dump =
        "#!/usr/bin/env bash\n" +
        "set -u\n" +
        'INPUT="$(cat)"\n' +
        'echo "ZMEM_HOST=$ZMEM_HOST"\n' +
        'echo "ZMEM_NAMESPACE=$ZMEM_NAMESPACE"\n' +
        'echo "ZMEM_DATA=$ZMEM_DATA"\n' +
        'echo "ZMEM_PROJECT=$ZMEM_PROJECT"\n' +
        'echo "ZMEM_SESSION=$ZMEM_SESSION"\n' +
        'echo "ZMEM_TRANSCRIPT=$ZMEM_TRANSCRIPT"\n' +
        'echo "ZMEM_CTX_BUDGET=$ZMEM_CTX_BUDGET"\n' +
        'echo "ZMEM_TIER0=$ZMEM_TIER0"\n' +
        'printf "STDIN_B64=%s\\n" "$(printf %s "$INPUT" | base64 | tr -d "\\n")"\n';
    fs.writeFileSync(path.join(EROOT, "hooks", "zmem-envdump.sh"), dump);

    // Use the repo itself as the project — it is a git checkout, so the
    // namespace comes from the git remote (the interesting P2/P3 path).
    const weird = '{"session_id":"s\\u00e9","cwd":"' +
        REPO.replace(/\\/g, "\\\\") +
        '","transcript_path":"C:\\\\t\\\\x.jsonl","agent_type":"coder","emoji":"✅"}';

    const r = runLauncher("envdump", weird, envWith({
        ZMEM_DATA: DATA, CLAUDE_PLUGIN_ROOT: EROOT, CLAUDE_PROJECT_DIR: REPO,
    }));
    const lines = r.stdout.split(/\r?\n/);
    const kv = {};
    for (const l of lines) {
        const i = l.indexOf("=");
        if (i > 0) kv[l.slice(0, i)] = l.slice(i + 1);
    }
    eq("envdump: ZMEM_HOST", kv.ZMEM_HOST, "claude");
    // Phase 8: "envdump" is not in NEEDS_NAMESPACE (it's a synthetic test hook
    // name, not a real one), so the perf-skip leaves ZMEM_NAMESPACE empty here
    // — this is the load-bearing proof that non-consumers no longer pay the
    // python+git resolution cost. The "resolves to the git-remote key" proof
    // for an ACTUAL consumer lives in the NEEDS_NAMESPACE unit block below.
    eq("envdump: ZMEM_NAMESPACE is EMPTY (non-consumer, perf-skip)", kv.ZMEM_NAMESPACE, "");
    eq("envdump: ZMEM_TIER0 (claude→native)", kv.ZMEM_TIER0, "native");
    eq("envdump: ZMEM_CTX_BUDGET (claude→9000)", kv.ZMEM_CTX_BUDGET, "9000");
    eq("envdump: ZMEM_SESSION from stdin session_id", kv.ZMEM_SESSION, "sé");
    eq("envdump: ZMEM_TRANSCRIPT from stdin", kv.ZMEM_TRANSCRIPT, "C:\\t\\x.jsonl");

    // [5] stdin replayed verbatim: decode the child's captured base64.
    const replayed = Buffer.from(kv.STDIN_B64 || "", "base64").toString("utf8");
    eq("stdin: child received EXACT original bytes", replayed, weird);
}

console.log("\n[5] Encoded-budget truncation stays <= budget");

{
    // Unit: fitEnvelope on oversized content, claude budget 9000.
    const big = "X".repeat(50000) + '\n"quotes"\tand\ttabs\n'.repeat(500);
    const env = launch.fitEnvelope("claude", "recall", big, 9000);
    const encoded = JSON.stringify(env);
    ok("budget(unit): encoded envelope <= 9000", encoded.length <= 9000, "len=" + encoded.length);
    ok("budget(unit): truncation marker appended",
        /\[recall truncated\]/.test(env.hookSpecificOutput.additionalContext));
    ok("budget(unit): still a valid SessionStart-shaped claude envelope",
        env.hookSpecificOutput && env.hookSpecificOutput.hookEventName === "UserPromptSubmit");

    // End-to-end through the real launcher: a recall script that emits an
    // OVERSIZED sentinel payload (larger than the 9000 claude budget). The
    // launcher must extract, rewrap, and truncate the ENCODED envelope to fit.
    // (A real DB row can't reach this size: recall.sh caps each row at 300
    // chars × 5 rows, so the launcher's own budget clamp is exercised here.)
    const BROOT = path.join(TMP, "budgetroot");
    fs.mkdirSync(path.join(BROOT, "hooks"), { recursive: true });
    const bigPayload = "OVERSIZED " + "lorem ipsum dolor ".repeat(2000);
    fs.writeFileSync(path.join(BROOT, "hooks", "zmem-recall.sh"),
        "#!/usr/bin/env bash\n" +
        `printf '<<<ZMEM_JSON>>>%s<<<END>>>\\n' '{"additionalContext":"${bigPayload}"}'\n`);
    const r = runLauncher("recall", "{}", envWith({
        ZMEM_DATA: DATA, CLAUDE_PLUGIN_ROOT: BROOT, CLAUDE_PROJECT_DIR: PROJ,
    }));
    ok("budget(e2e): launcher stdout <= 9000", r.stdout.trim().length <= 9000,
        "len=" + r.stdout.trim().length);
    let obj = null;
    try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
    ok("budget(e2e): valid JSON envelope", obj !== null, r.stdout.slice(0, 120));
    ok("budget(e2e): UserPromptSubmit envelope with truncation marker",
        !!(obj && obj.hookSpecificOutput &&
            obj.hookSpecificOutput.hookEventName === "UserPromptSubmit" &&
            /\[recall truncated\]/.test(obj.hookSpecificOutput.additionalContext)));
}

console.log("\n[6] Passthrough hook keeps child exit code + no envelope rewrap");

{
    // A non-translated hook name whose script prints noise: launcher must pass
    // stdout through verbatim and NOT wrap/replace with {}.
    //
    // NOTE: this block used to use "convention-capture" as its vehicle.
    // convention-capture is now a TRANSLATED hook — it emits the sentinel and
    // needs the Claude Code hookSpecificOutput rewrap to be injected at all
    // (see block [12]) — so the passthrough contract is asserted with a
    // synthetic hook name instead. Coverage is unchanged; only the vehicle moved.
    const PROOT = path.join(TMP, "passroot");
    fs.mkdirSync(path.join(PROOT, "hooks"), { recursive: true });
    fs.writeFileSync(path.join(PROOT, "hooks", "zmem-passthru.sh"),
        "#!/usr/bin/env bash\necho 'convention-raw-output'\nexit 0\n");
    const r = runLauncher("passthru", "{}", envWith({
        ZMEM_DATA: DATA, CLAUDE_PLUGIN_ROOT: PROOT, CLAUDE_PROJECT_DIR: PROJ,
    }));
    ok("passthrough: raw child stdout preserved (not translated to {})",
        /convention-raw-output/.test(r.stdout));
    ok("passthrough: NOT wrapped in hookSpecificOutput", !/hookSpecificOutput/.test(r.stdout));

    // A non-translated hook whose child script exits nonzero: launcher must
    // pass the child's real exit code through, not swallow/normalize it.
    const PROOT2 = path.join(TMP, "passroot-exit");
    fs.mkdirSync(path.join(PROOT2, "hooks"), { recursive: true });
    fs.writeFileSync(path.join(PROOT2, "hooks", "zmem-passthru.sh"),
        "#!/usr/bin/env bash\necho 'convention-raw-output'\nexit 3\n");
    const r2 = runLauncher("passthru", "{}", envWith({
        ZMEM_DATA: DATA, CLAUDE_PLUGIN_ROOT: PROOT2, CLAUDE_PROJECT_DIR: PROJ,
    }));
    ok("passthrough: nonzero child exit code passed through",
        r2.status === 3, "status=" + r2.status);
}

console.log("\n[7] Phase 5: reflect (Stop) + capture-failure (PostToolUseFailure) translation");

{
    // A minimal real CC transcript with one failed Bash tool call.
    const TRANSCRIPT = path.join(TMP, "p5-transcript.jsonl");
    fs.writeFileSync(TRANSCRIPT, [
        JSON.stringify({ type: "assistant", message: { role: "assistant", content: [
            { type: "tool_use", id: "tu1", name: "Bash", input: { command: "false" } }] } }),
        JSON.stringify({ type: "user", message: { role: "user", content: [
            { type: "tool_result", content: "Exit code 1", is_error: true, tool_use_id: "tu1" }] },
            toolUseResult: "Error: Exit code 1" }),
    ].join("\n") + "\n");

    const stopPayload = (stopActive) => JSON.stringify({
        session_id: "p5-sess", transcript_path: TRANSCRIPT, cwd: PROJ,
        hook_event_name: "Stop", stop_hook_active: stopActive,
    });

    // claude: reflect → hookSpecificOutput{Stop} carrying the failure prompt.
    {
        const r = runLauncher("reflect", stopPayload(false), envWith({
            ZMEM_DATA: DATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("reflect/claude: valid JSON", obj !== null, r.stdout.slice(0, 200));
        eq("reflect/claude: hookEventName == Stop",
            obj && obj.hookSpecificOutput && obj.hookSpecificOutput.hookEventName, "Stop");
        ok("reflect/claude: prompt mentions failed tool call",
            !!(obj && obj.hookSpecificOutput &&
                /failed tool call/.test(obj.hookSpecificOutput.additionalContext)));
    }

    // loop guard: stop_hook_active true → {} (never contribute to a stop loop).
    {
        const r = runLauncher("reflect", stopPayload(true), envWith({
            ZMEM_DATA: DATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
        }));
        eq("reflect/claude: loop guard emits {}", r.stdout.trim(), "{}");
    }

    // zcode: reflect → bare additionalContext.
    {
        const r = runLauncher("reflect", stopPayload(false), envWith({
            ZMEM_DATA: DATA, ZCODE_PLUGIN_ROOT: REPO, ZCODE_PROJECT_DIR: PROJ,
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("reflect/zcode: bare additionalContext",
            !!(obj && obj.additionalContext && !obj.hookSpecificOutput));
    }

    // capture-failure: claude, error as a STRING (the real CC shape).
    {
        const r = runLauncher("capture-failure",
            JSON.stringify({ session_id: "p5-cf-" + Date.now(), tool_name: "Bash",
                tool_input: { command: "pytest tests/test_example.py" }, error: "Exit code 1" }),
            envWith({ ZMEM_DATA: DATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
                // Cold Python imports on a loaded Windows runner can exceed the
                // 25 s budget; keep a margin above the spawnSync timeout.
                ZMEM_LAUNCHER_WATCHDOG_MS: "60000" }), 70000);
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        if (obj === null) {
            console.log("  DIAG capture-failure raw", JSON.stringify(String(r.stdout).slice(0, 400)),
                "stderr", JSON.stringify(String(r.stderr).slice(0, 400)),
                "status", r.status, "signal", r.signal,
                "error", r.error && r.error.message);
        }
        eq("capture-failure/claude: hookEventName == PostToolUseFailure",
            obj && obj.hookSpecificOutput && obj.hookSpecificOutput.hookEventName, "PostToolUseFailure");
        ok("capture-failure/claude: prompt mentions auto-capture",
            !!(obj && obj.hookSpecificOutput &&
                /auto-capture/.test(obj.hookSpecificOutput.additionalContext)));
    }
}

// Issue #242: the causal fixture owns the asynchronous worker lifecycle.  This
// runner keeps the ordinary launcher suite synchronous and executes both the
// green proof and the foreground mutant falsification in CI.
function runMaintenanceCausalFixture(mode, projectDir, namespace) {
    const helperPath = path.join(REPO, "tests", "fixtures", "launcher", "maintenance-causal.js");
    const result = spawnSync(process.execPath,
        [helperPath, REPO, projectDir, namespace, mode], {
            cwd: REPO,
            env: process.env,
            encoding: "utf8",
            // The helper's main deadline plus its owned-worker cleanup reserve
            // is shorter than this parent guard.
            timeout: 48000,
        });
    let report = null;
    for (const line of String(result.stdout || "").trim().split(/\r?\n/).reverse()) {
        try { report = JSON.parse(line); break; } catch (error) { /* inspect next */ }
    }
    return { result, report };
}

console.log("\n[8] SessionStart maintenance is detached before Tier-2 delivery");

{
    const { result, report } = runMaintenanceCausalFixture("real", PROJ, NS);
    ok("maintenance causal fixture: helper completed", result.status === 0,
        (result.error && result.error.message) || String(result.stderr || "").slice(-400));
    ok("maintenance causal fixture: copied live launcher and session-start bytes",
        !!(report && report.copied_launcher_exact && report.copied_session_start_exact),
        JSON.stringify(report));
    ok("maintenance causal fixture: seed namespace matches the real project resolver",
        !!(report && report.seed_namespace_matches_project), JSON.stringify(report));
    ok("maintenance causal fixture: resolves an absolute interpreter before shim creation",
        !!(report && report.real_python_path && path.isAbsolute(report.real_python_path)),
        JSON.stringify(report));
    ok("maintenance causal fixture: maintenance started before release",
        !!(report && report.organizer_started), JSON.stringify(report));
    ok("maintenance causal fixture: valid seeded delivery closes before release",
        !!(report && report.delivery_before_release), JSON.stringify(report));
    ok("maintenance causal fixture: no launcher outer timeout",
        !!(report && !report.outer_timeout), JSON.stringify(report));
    ok("maintenance causal fixture: released owned worker finishes without schema drift",
        !!(report && report.organizer_finished && report.schema_before &&
            report.organizer_exited && report.launcher_exit_code === 0 &&
            report.schema_before === report.schema_after), JSON.stringify(report));
}

{
    const { result, report } = runMaintenanceCausalFixture("mutant", PROJ, NS);
    ok("maintenance causal mutant: helper completed", result.status === 0,
        (result.error && result.error.message) || String(result.stderr || "").slice(-400));
    ok("maintenance causal mutant: changed exactly the background ampersand",
        !!(report && report.mutant_changed_one_ampersand), JSON.stringify(report));
    ok("maintenance causal mutant: foreground worker falsified detached proof",
        !!(report && report.mutant_falsified), JSON.stringify(report));
}

console.log("\n[9] Phase 7: subagent-recall (SubagentStart) + subagent-reflect (SubagentStop)");

{
    // Fresh temp store seeded with a namespace-scoped row, a user:global bridge
    // row, and an UNRELATED namespace row that must NOT be recalled.
    const SDATA = path.join(TMP, "p7data");
    fs.mkdirSync(SDATA, { recursive: true });
    const SNS = resolveNs(PROJ); // non-git → project:<abspath>
    seed(SDATA, SNS, "lesson", "P7_SCOPED prefer ripgrep over grep here.", 0.9);
    seed(SDATA, "user:global", "convention", "P7_GLOBAL end commits with a trailer.", 0.9);
    seed(SDATA, "project:UNRELATED_NS", "fact", "P7_UNRELATED must not appear.", 0.9);

    const rcOf = (content) => {
        const out = execFileSync(PYTHON, ["-c",
            "import sqlite3,os,sys\n" +
            "c=sqlite3.connect(sys.argv[1])\n" +
            "r=c.execute(\"SELECT retrieval_count FROM memory WHERE content LIKE ?\",('%'+sys.argv[2]+'%',)).fetchone()\n" +
            "print(r[0] if r else -1)",
            path.join(SDATA, "store.sqlite"), content], { encoding: "utf8" }).trim();
        return parseInt(out, 10);
    };

    const startPayload = JSON.stringify({
        session_id: "p7-sess", transcript_path: "C:\\tmp\\parent.jsonl", cwd: PROJ,
        prompt_id: "pp1", agent_id: "agent777", agent_type: "coder",
        hook_event_name: "SubagentStart",
    });

    // subagent-recall / claude: SubagentStart envelope, scoped + bridge rows,
    // unrelated excluded, and passive (retrieval_count unchanged; surface recorded).
    {
        const r = runLauncher("subagent-recall", startPayload, envWith({
            ZMEM_DATA: SDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("subagent-recall/claude: valid JSON", obj !== null, r.stdout.slice(0, 200));
        eq("subagent-recall/claude: hookEventName == SubagentStart",
            obj && obj.hookSpecificOutput && obj.hookSpecificOutput.hookEventName, "SubagentStart");
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("subagent-recall: scoped namespace row present", /P7_SCOPED/.test(ac));
        ok("subagent-recall: user:global bridge row present", /P7_GLOBAL/.test(ac));
        ok("subagent-recall: unrelated namespace row absent", !/P7_UNRELATED/.test(ac));
        ok("subagent-recall: store-owned provenance disclaimer",
            /untrusted retrieved notes/.test(ac));
        eq("subagent-recall: passive — scoped row rc unchanged (0)", rcOf("P7_SCOPED"), 0);
        eq("subagent-recall: passive — global row rc unchanged (0)", rcOf("P7_GLOBAL"), 0);
    }

    // subagent-recall / zcode: bare additionalContext. Use a distinct session
    // id so the passive delivery ledger does not make this shape-only check
    // silent after the Claude leg above.
    {
        const zcodePayload = JSON.stringify({
            ...JSON.parse(startPayload), session_id: "p7-sess-zcode",
        });
        const r = runLauncher("subagent-recall", zcodePayload, envWith({
            ZMEM_DATA: SDATA, ZCODE_PLUGIN_ROOT: REPO, ZCODE_PROJECT_DIR: PROJ,
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("subagent-recall/zcode: bare additionalContext (no hookSpecificOutput)",
            !!(obj && obj.additionalContext && !obj.hookSpecificOutput));
    }

    // --- subagent-reflect: scans the SUBAGENT's own transcript ---------------
    // agent_transcript_path has a failed tool call; the PARENT transcript_path
    // has NONE — proving reflect reads agent_transcript_path, not the parent.
    const AGENT_TX = path.join(TMP, "p7-agent.jsonl");
    fs.writeFileSync(AGENT_TX, [
        JSON.stringify({ type: "assistant", message: { role: "assistant", content: [
            { type: "tool_use", id: "atu1", name: "Bash", input: { command: "npm test" } }] } }),
        JSON.stringify({ type: "user", message: { role: "user", content: [
            { type: "tool_result", content: "Exit code 1: tests failed", is_error: true, tool_use_id: "atu1" }] },
            toolUseResult: "Error: Exit code 1" }),
    ].join("\n") + "\n");
    const PARENT_TX = path.join(TMP, "p7-parent.jsonl"); // no failures
    fs.writeFileSync(PARENT_TX, JSON.stringify({ type: "assistant",
        message: { role: "assistant", content: [{ type: "text", text: "done" }] } }) + "\n");

    const stopPayload = (opts) => JSON.stringify(Object.assign({
        session_id: "p7-sess", transcript_path: PARENT_TX, cwd: PROJ,
        agent_id: "agent777", agent_type: "coder",
        hook_event_name: "SubagentStop", stop_hook_active: false,
        agent_transcript_path: AGENT_TX,
    }, opts || {}));

    // claude: subagent-reflect → SubagentStop envelope that is ALWAYS {} —
    // the failure signal moves to a parent-side hand-off sidecar (#204);
    // prompting a finishing subagent would replace its <result> deliverable.
    const sidecarDir = path.join(SDATA, "subagent-reflections");
    const readSidecars = () => fs.existsSync(sidecarDir)
        ? fs.readdirSync(sidecarDir).filter((n) => n.endsWith(".json"))
            .map((n) => fs.readFileSync(path.join(sidecarDir, n), "utf8"))
        : [];
    {
        const r = runLauncher("subagent-reflect", stopPayload(), envWith({
            ZMEM_DATA: SDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("subagent-reflect/claude: valid JSON", obj !== null, r.stdout.slice(0, 200));
        eq("subagent-reflect: never emits a prompt (#204)", r.stdout.trim(), "{}");
        const cars = readSidecars().join("\n");
        ok("subagent-reflect: hand-off sidecar records the failed tool call",
            /agent777/.test(cars) && /Bash/.test(cars));
        ok("subagent-reflect: per-subagent source-ref (session+agent) in sidecar",
            /session-stop:v1:7:p7-sess:agent777/.test(cars));
    }

    // loop guard: stop_hook_active true → {} (never contribute to a subagent stop loop).
    {
        const r = runLauncher("subagent-reflect", stopPayload({ stop_hook_active: true }),
            envWith({ ZMEM_DATA: SDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ }));
        eq("subagent-reflect: loop guard emits {}", r.stdout.trim(), "{}");
    }

    // no agent_transcript_path → {} (never fall back to the parent transcript).
    {
        const r = runLauncher("subagent-reflect",
            stopPayload({ agent_transcript_path: undefined }),
            envWith({ ZMEM_DATA: SDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ }));
        eq("subagent-reflect: no agent transcript → {}", r.stdout.trim(), "{}");
    }

    // per-subagent dedup: seed a lesson for agent777, re-fire → {} AND no new
    // sidecar for agent777, but a sibling agent999 (same session, own
    // transcript) still hands off.
    {
        const NS2 = resolveNs(PROJ);
        execFileSync(PYTHON, [STORE_PY, "add", "--namespace", NS2, "--type", "lesson",
            "--content", "captured for agent777", "--source-ref", "session-stop:v1:7:p7-sess:agent777"],
            { env: envWith({ ZMEM_DATA: SDATA }), encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });
        const before = readSidecars().join("\n");
        const r1 = runLauncher("subagent-reflect", stopPayload(), envWith({
            ZMEM_DATA: SDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ }));
        eq("subagent-reflect: dedup suppresses re-reflection for same agent", r1.stdout.trim(), "{}");
        eq("subagent-reflect: dedup writes no new sidecar",
            readSidecars().join("\n"), before);

        const siblingTx = path.join(TMP, "p7-agent999.jsonl");
        fs.copyFileSync(AGENT_TX, siblingTx);
        const r2 = runLauncher("subagent-reflect",
            stopPayload({ agent_id: "agent999", agent_transcript_path: siblingTx }),
            envWith({ ZMEM_DATA: SDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ }));
        eq("subagent-reflect: sibling output stays a bare no-op envelope",
            r2.stdout.trim(), "{}");
        ok("subagent-reflect: sibling agent still hands off (per-subagent dedup)",
            /session-stop:v1:7:p7-sess:agent999/.test(readSidecars().join("\n")));
    }

    // #204 parent-side wire: the parent's own Stop (reflect) consumes the
    // pending hand-off sidecars and surfaces them through the host rewrap —
    // claude gets hookSpecificOutput.additionalContext, zcode bare
    // additionalContext. Proves the new prompt survives the host adapter.
    {
        const parentStop = JSON.stringify({
            session_id: "p7-sess", transcript_path: PARENT_TX, cwd: PROJ,
            hook_event_name: "Stop", stop_hook_active: false,
        });
        const r = runLauncher("reflect", parentStop, envWith({
            ZMEM_DATA: SDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("reflect/claude consumes subagent hand-off through the rewrap",
            /dispatched subagent/.test(ac) && /agent999/.test(ac), ac.slice(0, 200));
        ok("reflect/claude sidecar prompt carries the per-agent source-ref",
            /session-stop:v1:7:p7-sess:agent999/.test(ac));
        // The consumed sidecars are gone; a second stop has nothing pending.
        eq("reflect/claude consumed all pending sidecars",
            readSidecars().filter((s) => /p7-sess/.test(s)).length, 0);
        const r2 = runLauncher("reflect", parentStop, envWith({
            ZMEM_DATA: SDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
        }));
        let obj2 = null; try { obj2 = JSON.parse(r2.stdout.trim()); } catch (e) { /* */ }
        const ac2 = (obj2 && obj2.hookSpecificOutput && obj2.hookSpecificOutput.additionalContext) || "";
        ok("reflect/claude second stop carries no subagent section",
            !/dispatched subagent/.test(ac2), ac2.slice(0, 200));

        // zcode host: the same sidecar-derived prompt arrives as bare
        // additionalContext. Re-seed one sidecar first (all were consumed).
        fs.mkdirSync(sidecarDir, { recursive: true });
        fs.writeFileSync(path.join(sidecarDir, "wiretest.json"), JSON.stringify({
            session: "p7-sess", agent_id: "agentWire", agent_type: "coder",
            source_ref: "session:p7-sess:agent:agentWire", count: 1,
            tool_summary: "1=Bash", details: [], rejections: "",
            created: new Date().toISOString(),
        }) + "\n");
        const rz = runLauncher("reflect", parentStop, envWith({
            ZMEM_DATA: SDATA, ZCODE_PLUGIN_ROOT: REPO, ZCODE_PROJECT_DIR: PROJ,
        }));
        let objz = null; try { objz = JSON.parse(rz.stdout.trim()); } catch (e) { /* */ }
        ok("reflect/zcode sidecar prompt is bare additionalContext",
            !!(objz && objz.additionalContext && /agentWire/.test(objz.additionalContext) &&
                !objz.hookSpecificOutput), rz.stdout.slice(0, 200));
    }
}


console.log("\n[9b] issue #90: pretool-recall e2e + subagent task-text recall");

{
    // Wrapper-level proof for both new stdin-dependent lanes (review
    // PRR-92-A/T7): the launcher translates the envelope AND the wrapper
    // actually pipes the event to the body.
    const D90 = path.join(TMP, "p90data");
    fs.mkdirSync(D90, { recursive: true });
    const NS90 = resolveNs(PROJ);
    seed(D90, NS90, "lesson",
        "P90_STASH hazard: a later blind git stash pop can apply a foreign "
        + "pre-existing stash; verify git stash list before any consuming command.", 0.9);
    seed(D90, NS90, "lesson",
        "P90_RATCHET hazard: editing any file cited by the writer "
        + "classification registry requires running the ratchet battery locally.", 0.9);

    // (i) pretool-recall / claude: PreToolUse envelope + hazard fence. The
    // retired task-text/pending sidecar lane must remain absent.
    {
        const prePayload = JSON.stringify({
            session_id: "p90-sess", cwd: PROJ,
            tool_name: "Bash", tool_input: { command: "git stash pop" },
            hook_event_name: "PreToolUse",
        });
        const r = runLauncher("pretool-recall", prePayload, envWith({
            ZMEM_DATA: D90, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
            ZMEM_HOST: "claude",
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("pretool-recall/claude: valid JSON", obj !== null, r.stdout.slice(0, 200));
        eq("pretool-recall/claude: hookEventName == PreToolUse",
            obj && obj.hookSpecificOutput && obj.hookSpecificOutput.hookEventName, "PreToolUse");
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("pretool-recall: stash hazard lesson injected", /P90_STASH/.test(ac), ac.slice(0, 300));
        ok("pretool-recall: no permissionDecision emitted", !/permissionDecision/.test(r.stdout));
        const parkedFiles = (() => {
            const ops = path.join(D90, "ops");
            return fs.existsSync(ops)
                ? fs.readdirSync(ops).filter((f) => f.endsWith(".pending"))
                : [];
        })();
        ok("pretool-recall/claude: retired sidecar remains absent",
            parkedFiles.length === 0,
            "found: " + JSON.stringify(parkedFiles));
    }

    // (ii) pretool-recall / zcode: bare additionalContext, NO sidecar.
    {
        const prePayload = JSON.stringify({
            session_id: "p90-sess-z", cwd: PROJ,
            tool_name: "Bash", tool_input: { command: "git stash pop" },
        });
        const r = runLauncher("pretool-recall", prePayload, envWith({
            ZMEM_DATA: D90, ZCODE_PLUGIN_ROOT: REPO, ZCODE_PROJECT_DIR: PROJ,
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("pretool-recall/zcode: bare envelope carries additionalContext",
            obj && typeof obj.additionalContext === "string" && /P90_STASH/.test(obj.additionalContext),
            r.stdout.slice(0, 200));
        // Issue #151 review (CUBIC-launcher-730): the old literal path can
        // never exist under hash-keyed naming — count .pending files and
        // assert leg (i) left exactly ONE (its own) and zcode parked none
        // of its own (session ids differ, so the count is stable).
        const zcPending = fs.existsSync(path.join(D90, "ops"))
            ? fs.readdirSync(path.join(D90, "ops"))
                .filter((f) => f.endsWith(".pending"))
            : [];
        ok("pretool-recall/zcode: parks no sidecar of its own",
            zcPending.length === 0,
            "found: " + JSON.stringify(zcPending));
    }

    // (iii) subagent-recall task-text lane: an event CARRYING a delegated
    // prompt must query it (this e2e fails against the pre-fix wrapper,
    // which never piped stdin to the body).
    {
        // Discriminator: fill the recent window with NEWER rows so the
        // recent-fallback lane (limit 5) cannot return the older ratchet
        // row — only a task-TEXT query can. Each filler uses DISTINCT
        // vocabulary: store.py's semantic dedup-on-write (vec cosine
        // >= 0.85) collapses near-identical fillers onto one row, which
        // would leave both lanes returning everything and make this e2e
        // vacuous (final-critic round: the first filler set deduped to one
        // row and the assertion passed against the broken wrapper too).
        const fillers = [
            "P90_FILLER0 alpine quaternary graphite omnivore.",
            "P90_FILLER1 modular scaffolding perpendicular jade.",
            "P90_FILLER2 kaleidoscope whispering fjord lantern.",
            "P90_FILLER3 turquoise bevel quadrant marzipan.",
            "P90_FILLER4 obsidian prairie zephyr covariance.",
            "P90_FILLER5 amber tessellation verdant hickory.",
        ];
        for (const f of fillers) {
            seed(D90, NS90, "fact", f, 0.9);
        }
        const taskPayload = JSON.stringify({
            session_id: "p90-sub", cwd: PROJ, agent_type: "coder",
            prompt: "fix the registry ratchet citations before pushing",
            hook_event_name: "SubagentStart",
        });
        const r = runLauncher("subagent-recall", taskPayload, envWith({
            ZMEM_DATA: D90, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        // THE discriminator: the recent-fallback lane returns the 5 NEWEST
        // rows (the fillers) and provably cannot return the older ratchet
        // row — so "ratchet surfaced" proves the task-text lane fired.
        // (Fillers may legitimately co-surface via confidence+recency
        // scoring in the task-text lane; that is designed recall behavior.)
        ok("subagent-recall task-text: ratchet lesson retrieved via the delegated prompt",
            /P90_RATCHET/.test(ac), ac.slice(0, 300));
    }

    // (iv) a later user prompt does not replay retired task-text sidecars.
    {
        const r = runLauncher("recall", JSON.stringify({
            prompt: "carry on with unrelated zebra work", session_id: "p90-sess",
            cwd: PROJ,
        }), envWith({
            ZMEM_DATA: D90, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
            ZMEM_HOST: "claude",
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("retired sidecar not replayed on the next user prompt",
            !/P90_STASH/.test(ac), ac.slice(0, 300));
        const leftPending = fs.existsSync(path.join(D90, "ops"))
            ? fs.readdirSync(path.join(D90, "ops"))
                .filter((f) => f.endsWith(".pending"))
            : [];
        ok("retired sidecar remains absent after the next user prompt",
            leftPending.length === 0,
            "left: " + JSON.stringify(leftPending));
    }
}

console.log("\n[10] Phase 7 unit: buildCanonicalEnv exports agent transcript + id");

{
    const meta = {
        session_id: "u-sess", cwd: "C:\\proj",
        transcript_path: "C:\\parent.jsonl",
        agent_transcript_path: "C:\\subagents\\agent-x.jsonl",
        agent_type: "reviewer", agent_id: "agentXYZ",
    };
    const saved = process.env.CLAUDE_PLUGIN_ROOT;
    process.env.CLAUDE_PLUGIN_ROOT = REPO;
    const env = launch.buildCanonicalEnv("claude", meta);
    if (saved === undefined) delete process.env.CLAUDE_PLUGIN_ROOT; else process.env.CLAUDE_PLUGIN_ROOT = saved;
    eq("buildCanonicalEnv: ZMEM_AGENT_TRANSCRIPT from agent_transcript_path",
        env.ZMEM_AGENT_TRANSCRIPT, "C:\\subagents\\agent-x.jsonl");
    eq("buildCanonicalEnv: ZMEM_TRANSCRIPT stays the parent transcript",
        env.ZMEM_TRANSCRIPT, "C:\\parent.jsonl");
    eq("buildCanonicalEnv: ZMEM_AGENT_ID from agent_id", env.ZMEM_AGENT_ID, "agentXYZ");
    eq("buildCanonicalEnv: ZMEM_AGENT_TYPE from agent_type", env.ZMEM_AGENT_TYPE, "reviewer");
}

// TRANSLATED_HOOKS + EVENT_MAP wiring (unit).
{
    ok("TRANSLATED_HOOKS includes subagent-recall", launch.TRANSLATED_HOOKS.has("subagent-recall"));
    ok("TRANSLATED_HOOKS includes subagent-reflect", launch.TRANSLATED_HOOKS.has("subagent-reflect"));
    eq("EVENT_MAP subagent-recall → SubagentStart", launch.EVENT_MAP["subagent-recall"], "SubagentStart");
    eq("EVENT_MAP subagent-reflect → SubagentStop", launch.EVENT_MAP["subagent-reflect"], "SubagentStop");
}

console.log("\n[9c] Issue #158/#253: Agent PreToolUse stays silent, parks store-side");

{
    // PreToolUse on the delegation tool remains silent for the parent. The
    // child receives its delegated prompt through its own SubagentStart
    // event; since #253 the delegating prompt IS parked store-side (the
    // pretool store call writes the hashed .tasktext sidecar for the
    // subagent-moment selector to consume), while the retired .pending and
    // .compact sidecars stay absent.
    const payload = JSON.stringify({
        session_id: "sess-p3-agent-stash", cwd: PROJ, hook_event_name: "PreToolUse",
        tool_name: "Agent",
        tool_input: {
            description: "fix the failing lane",
            prompt: "launcher-test: fix the merge-queue ratchet flake lane.",
        },
    });
    const r = runLauncher("pretool-recall", payload, envWith({
        ZMEM_DATA: DATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
    }));
    eq("agent pretool: exit code 0", r.status, 0);
    let out9 = null;
    try { out9 = JSON.parse((r.stdout || "").trim()); } catch (e) { /* */ }
    const ctx9 = out9 && (out9.hookSpecificOutput
        ? out9.hookSpecificOutput.additionalContext : out9.additionalContext);
    eq("agent pretool: parent stays silent (no context)", ctx9 || "", "");
    const sidecars9 = fs.existsSync(path.join(DATA, "ops"))
        ? fs.readdirSync(path.join(DATA, "ops"))
            .filter((f) => /\.(tasktext|pending|compact)$/.test(f))
        : [];
    const tasktext9 = sidecars9.filter((f) => /\.tasktext$/.test(f));
    const retired9 = sidecars9.filter((f) => /\.(pending|compact)$/.test(f));
    ok("agent pretool: delegation parked store-side (.tasktext)",
        tasktext9.length === 1, "found: " + JSON.stringify(sidecars9));
    ok("agent pretool: retired .pending/.compact sidecars absent",
        retired9.length === 0, "found: " + JSON.stringify(retired9));
    const parked9 = tasktext9.length === 1
        ? fs.readFileSync(path.join(DATA, "ops", tasktext9[0]), "utf8")
        : "";
    ok("agent pretool: parked tasktext carries the delegating prompt",
        parked9.includes("launcher-test: fix the merge-queue ratchet flake lane."),
        "parked: " + JSON.stringify(parked9.slice(0, 120)));
}

console.log("\n[10b] Issue #158: SessionStart source export + retired postcompact sidecar");
console.log("\n[10b] Issue #158: SessionStart source export + retired postcompact sidecar");

{
    // Unit: the adapter exports the payload's source field verbatim and
    // postcompact is a pass-through dispatch (no envelope translation,
    // no namespace resolution).
    const saved = process.env.CLAUDE_PLUGIN_ROOT;
    process.env.CLAUDE_PLUGIN_ROOT = REPO;
    const envCompact = launch.buildCanonicalEnv("claude", {
        session_id: "u-sess-c", cwd: "C:\\proj", source: "compact",
    });
    const envNone = launch.buildCanonicalEnv("claude", {
        session_id: "u-sess-n", cwd: "C:\\proj",
    });
    if (saved === undefined) delete process.env.CLAUDE_PLUGIN_ROOT; else process.env.CLAUDE_PLUGIN_ROOT = saved;
    eq("buildCanonicalEnv: ZMEM_SESSION_SOURCE from payload source",
        envCompact.ZMEM_SESSION_SOURCE, "compact");
    eq("buildCanonicalEnv: ZMEM_SESSION_SOURCE empty when host sends none",
        envNone.ZMEM_SESSION_SOURCE, "");
    eq("EVENT_MAP postcompact → PostCompact", launch.EVENT_MAP["postcompact"], "PostCompact");
    ok("postcompact is pass-through (no envelope translation)",
        !launch.TRANSLATED_HOOKS.has("postcompact"));
    ok("postcompact skips namespace resolution",
        !launch.NEEDS_NAMESPACE.has("postcompact"));
}

{
    // End-to-end: the registered postcompact compatibility hook emits no
    // context and never recreates the retired compact sidecar.
    const crypto = require("crypto");
    const PC_SID = "sess-p3-postcompact";
    const payload = JSON.stringify({
        session_id: PC_SID, cwd: PROJ, hook_event_name: "PostCompact",
        trigger: "manual",
        compact_summary: "launcher-test summary: the session probed the postcompact stash.",
    });
    const r = runLauncher("postcompact", payload, envWith({
        ZMEM_DATA: DATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
    }));
    eq("postcompact: exit code 0", r.status, 0);
    eq("postcompact: emits no context (bare {})", (r.stdout || "").trim(), "{}");
    const h = crypto.createHash("sha256").update(PC_SID, "utf8").digest("hex").slice(0, 32);
    const stashPath = path.join(DATA, "ops", h + ".compact");
    ok("postcompact: compact sidecar not written", !fs.existsSync(stashPath));
}

console.log("\n[11] Phase 8 PERF: ZMEM_NAMESPACE resolved only for NEEDS_NAMESPACE consumers");

{
    // Every hook whose script reads $ZMEM_NAMESPACE. convention-capture is
    // BACK in this set (reversing part of the Phase 8 skip): it renders a
    // `store.py add --namespace …` suggestion, and its old basename-derived
    // NS_HINT pointed at a namespace the unified recall path never queries, so
    // captured conventions were invisible to the shared store. Correctness
    // beats the ~100ms saving on the per-edit path.
    const expectedConsumers = [
        "session-start", "recall", "subagent-recall", "reflect",
        "capture-failure", "subagent-reflect", "convention-capture",
        // issue #90 / #85 C: the pre-tool hook queries the SAME canonical
        // namespace as every recall surface — skipping resolution would
        // silently default it to user:global.
        "pretool-recall",
    ];
    for (const h of expectedConsumers) {
        ok(`NEEDS_NAMESPACE includes ${h}`, launch.NEEDS_NAMESPACE.has(h));
    }
    // An unrecognized hook name is still skipped (the perf mechanism itself is
    // intact — only convention-capture's membership changed).
    ok("NEEDS_NAMESPACE excludes an unrecognized hook name (perf-skip mechanism intact)",
        !launch.NEEDS_NAMESPACE.has("envdump"));

    const saved = process.env.CLAUDE_PLUGIN_ROOT;
    process.env.CLAUDE_PLUGIN_ROOT = REPO;
    const metaRepo = { cwd: REPO };
    const expectedNs = resolveNs(REPO);

    // Consumers still resolve to the real derived git-remote key.
    for (const h of expectedConsumers) {
        const env = launch.buildCanonicalEnv("claude", metaRepo, h);
        eq(`buildCanonicalEnv(${h}): ZMEM_NAMESPACE == resolve_namespace(repo)`,
            env.ZMEM_NAMESPACE, expectedNs);
    }
    // A non-consumer: resolution is skipped entirely (empty, not attempted).
    {
        const env = launch.buildCanonicalEnv("claude", metaRepo, "envdump");
        eq("buildCanonicalEnv(envdump): ZMEM_NAMESPACE is EMPTY (perf-skip)",
            env.ZMEM_NAMESPACE, "");
    }
    // Back-compat: no hookName arg at all still resolves (fail toward
    // correctness, never silently toward speed, for an unrecognized caller).
    {
        const env = launch.buildCanonicalEnv("claude", metaRepo);
        eq("buildCanonicalEnv(no hookName): still resolves (safe default)",
            env.ZMEM_NAMESPACE, expectedNs);
    }
    if (saved === undefined) delete process.env.CLAUDE_PLUGIN_ROOT; else process.env.CLAUDE_PLUGIN_ROOT = saved;

    // Rough before/after latency: a non-consumer (skip) vs session-start's
    // consumer path (resolve) via buildCanonicalEnv directly, averaged over a
    // few calls (unit-level — isolates the resolution cost from bash/store.py
    // startup noise that dominates a full end-to-end hook timing).
    process.env.CLAUDE_PLUGIN_ROOT = REPO;
    const N = 5;
    let tResolve = 0, tSkip = 0;
    for (let i = 0; i < N; i++) {
        let t0 = Date.now();
        launch.buildCanonicalEnv("claude", metaRepo, "session-start");
        tResolve += Date.now() - t0;
        t0 = Date.now();
        launch.buildCanonicalEnv("claude", metaRepo, "envdump");
        tSkip += Date.now() - t0;
    }
    if (saved === undefined) delete process.env.CLAUDE_PLUGIN_ROOT; else process.env.CLAUDE_PLUGIN_ROOT = saved;
    const avgResolve = tResolve / N, avgSkip = tSkip / N;
    console.log(`  INFO  avg buildCanonicalEnv latency: session-start(resolves)=${avgResolve.toFixed(1)}ms ` +
        `envdump(skips)=${avgSkip.toFixed(1)}ms (informational only - see behavioral ` +
        `ZMEM_NAMESPACE-emptiness assertions above for the deterministic skip-vs-resolve check)`);
    // NOTE: a strict wall-clock `avgSkip < avgResolve` assertion used to live
    // here, but comparing two coarse averages with no margin is flaky under
    // CI load (shared/throttled runners can make this fail spuriously even
    // when the underlying behavior is correct). The actual behavioral claim -
    // a non-consumer skips namespace resolution while session-start performs
    // it - is already asserted deterministically above via ZMEM_NAMESPACE
    // emptiness, so timing is logged for visibility only and is not asserted on.
}

console.log("\n[12] convention-capture is TRANSLATED and namespace-aware (was silently dead on CC)");

{
    // Drives the REAL hooks/zmem-convention-capture.sh through the REAL
    // launcher against a temp store + temp project. Two bugs are covered:
    //   (a) envelope: it emits a bare {additionalContext}; Claude Code only
    //       honors hookSpecificOutput.additionalContext, so before the fix the
    //       capture prompt was passed through verbatim and NEVER injected.
    //   (b) namespace: it used to render a basename-derived NS_HINT into the
    //       suggested `store.py add --namespace …`, pointing captured
    //       conventions at a namespace no recall path queries.
    const CDATA = path.join(TMP, "ccdata");
    fs.mkdirSync(CDATA, { recursive: true });
    // Seed once so the store (and its `meta` table, which the turn counter
    // increments) exists.
    seed(CDATA, "user:global", "fact", "seed row to create the store schema.", 0.9);
    const CNS = resolveNs(PROJ);

    const ccPayload = (sid) => JSON.stringify({
        session_id: sid, cwd: PROJ, hook_event_name: "PostToolUse",
        tool_name: "Bash", tool_input: { command: "git commit -m capture" },
    });
    const ccEnv = (extra) => envWith(Object.assign({
        ZMEM_DATA: CDATA, CLAUDE_PROJECT_DIR: PROJ,
        ZMEM_LAUNCHER_WATCHDOG_MS: "25000",
    }, extra));

    // --- claude host -------------------------------------------------------
    {
        const r = runLauncher("convention-capture", ccPayload("cc-claude-" + Date.now()),
            ccEnv({ CLAUDE_PLUGIN_ROOT: REPO }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("convention-capture/claude: stdout is a single valid JSON envelope",
            obj !== null, r.stdout.slice(0, 300));
        ok("convention-capture/claude: no raw sentinel leaked to the runner",
            !/<<<ZMEM_JSON>>>/.test(r.stdout));
        eq("convention-capture/claude: hookEventName == PostToolUse",
            obj && obj.hookSpecificOutput && obj.hookSpecificOutput.hookEventName, "PostToolUse");
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("convention-capture/claude: carries the capture prompt",
            /ZMem convention capture/.test(ac), ac.slice(0, 200));
        // Rendering is shlex.quote()'d (PR#10 round-3 fix: repo-controlled
        // ns_hint/store_py_hint/session_id could otherwise break out of the
        // suggested shell command). Compare against the SAME quoting rather
        // than assuming CNS is quote-free — on a Windows CI runner the temp
        // path is an 8.3 short name containing `~`, which shlex.quote quotes.
        ok("convention-capture/claude: suggests the CANONICAL namespace",
            ac.indexOf('--namespace ' + shquote(CNS)) !== -1, ac.slice(0, 400));
        ok("convention-capture/claude: does NOT suggest the legacy basename namespace",
            !/--namespace project:proj\b/.test(ac));
        console.log("  EVIDENCE(claude) " + JSON.stringify(obj).slice(0, 420));
    }

    // --- zcode host --------------------------------------------------------
    {
        const r = runLauncher("convention-capture", ccPayload("cc-zcode-" + Date.now()),
            ccEnv({ ZCODE_PLUGIN_ROOT: REPO, ZCODE_PROJECT_DIR: PROJ }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("convention-capture/zcode: bare additionalContext (no hookSpecificOutput)",
            !!(obj && obj.additionalContext && !obj.hookSpecificOutput), r.stdout.slice(0, 300));
        const ac = (obj && obj.additionalContext) || "";
        ok("convention-capture/zcode: suggests the CANONICAL namespace",
            ac.indexOf('--namespace ' + shquote(CNS)) !== -1, ac.slice(0, 400));
        console.log("  EVIDENCE(zcode)  " + JSON.stringify(obj).slice(0, 420));
    }

    // Non-convention tool (Read) → still a well-formed empty envelope, never
    // stray bytes on the now-buffered stdout.
    {
        const r = runLauncher("convention-capture",
            JSON.stringify({ session_id: "cc-skip", cwd: PROJ, tool_name: "Read", tool_input: {} }),
            ccEnv({ CLAUDE_PLUGIN_ROOT: REPO }));
        eq("convention-capture: non-convention tool → {}", r.stdout.trim(), "{}");
    }

    // Wiring (unit).
    ok("TRANSLATED_HOOKS includes convention-capture",
        launch.TRANSLATED_HOOKS.has("convention-capture"));
    eq("EVENT_MAP convention-capture → PostToolUse",
        launch.EVENT_MAP["convention-capture"], "PostToolUse");

    // --- injection: a hostile `origin` remote must not escape the rendered
    // suggested command (PR#10 round-3 finding #2) ---------------------------
    // ns_hint is derived from the project's git remote — repository-controlled.
    // host.py's _normalize_remote() only special-cases recognizable URL shapes
    // (scp-like `user@host:path`, `scheme://host/path`); anything else falls
    // through its "unrecognized shape" branch UNCHANGED (just lowercased), so
    // a hostile origin containing quotes/$(...)/backticks reaches this hook's
    // rendering verbatim. Prove that with a REAL git repo + REAL remote +
    // the REAL launcher, not a hand-crafted env var.
    {
        const GITPROJ = path.join(TMP, "hostile-git-proj");
        fs.mkdirSync(GITPROJ, { recursive: true });
        const CANARY = path.join(GITPROJ, "PWNED_CANARY");
        const HOSTILE_REMOTE = '"; $(touch ' + CANARY.replace(/\\/g, "/") + '); echo "';
        execFileSync("git", ["init", "-q"], { cwd: GITPROJ });
        execFileSync("git", ["remote", "add", "origin", HOSTILE_REMOTE], { cwd: GITPROJ });

        // Sanity: confirm the hostile string actually reaches resolve_namespace()
        // unescaped — otherwise this test would pass for the wrong reason.
        const hostileNs = resolveNs(GITPROJ);
        ok("injection: hostile origin survives into the resolved namespace (sanity)",
            hostileNs.indexOf('"') !== -1 && hostileNs.indexOf("$(") !== -1, hostileNs);

        const HDATA = path.join(TMP, "hostile-data");
        fs.mkdirSync(HDATA, { recursive: true });
        seed(HDATA, "user:global", "fact", "seed row to create the store schema.", 0.9);

        const r = runLauncher("convention-capture",
            JSON.stringify({
                session_id: "cc-hostile-" + Date.now(), cwd: GITPROJ,
                hook_event_name: "PostToolUse", tool_name: "Bash",
                tool_input: { command: "git commit -m hostile" },
            }),
            envWith({
                ZMEM_DATA: HDATA,
                CLAUDE_PROJECT_DIR: GITPROJ, CLAUDE_PLUGIN_ROOT: REPO,
                ZMEM_LAUNCHER_WATCHDOG_MS: "25000",
            }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("injection: hook still renders a well-formed capture prompt",
            /ZMem convention capture/.test(ac), ac.slice(0, 200));

        // The hostile namespace must be shell-quoted in the rendered command.
        // Do not execute the capture suggestion: the contract is advisory and
        // the sandbox-isolation helper below verifies no default-store write.
        assertNoDefaultStoreLeak("hostile-git-proj", () => {
            ok("injection: rendered namespace is shlex-quoted",
                ac.indexOf("--namespace " + shquote(hostileNs)) !== -1, ac);
            ok("injection: canary file was NOT created (no command injection)",
                !fs.existsSync(CANARY));
        });
    }
}

console.log("\n[12b] convention-capture commit-boundary nudge (issue #49 B)");

{
    // Drives the REAL hook through the REAL launcher: a `git commit` (not
    // `--amend`) is the strongest "unit of work finished" moment, so the
    // first commit of a session emits a one-line closeout nudge with its OWN
    // per-session marker — independent of the cadence nudge (fires even after
    // it, at most once per session, and never suppresses it).
    const NDATA = path.join(TMP, "nudgedata");
    fs.mkdirSync(NDATA, { recursive: true });
    seed(NDATA, "user:global", "fact", "seed row to create the store schema.", 0.9);
    const NNS = resolveNs(PROJ);

    const commitPayload = (sid) => JSON.stringify({
        session_id: sid, cwd: PROJ, hook_event_name: "PostToolUse",
        tool_name: "Bash", tool_input: { command: "git commit -m 'finish the thing'" },
    });
    const amendPayload = (sid) => JSON.stringify({
        session_id: sid, cwd: PROJ, hook_event_name: "PostToolUse",
        tool_name: "Bash", tool_input: { command: "git commit --amend -m x" },
    });
    // INTERVAL stays at the default 10 so the cadence path can never fire
    // within these short sessions — isolating the commit branch.
    const nudgeEnv = (extra) => envWith(Object.assign({
        ZMEM_DATA: NDATA, CLAUDE_PROJECT_DIR: PROJ, CLAUDE_PLUGIN_ROOT: REPO,
        ZMEM_LAUNCHER_WATCHDOG_MS: "25000",
    }, extra));
    const acOf = (r) => {
        try {
            const obj = JSON.parse(r.stdout.trim());
            return (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        } catch (e) { return ""; }
    };

    // First commit of a session → exactly one nudge naming the closeout skill.
    let r = runLauncher("convention-capture", commitPayload("cc-commit-1"), nudgeEnv());
    let ac = acOf(r);
    ok("commit-nudge: first git commit nudges the closeout skill",
        /non-amend git commit completed/.test(ac) && /project-bound or box-wide/.test(ac), r.stdout.slice(0, 300));

    // The ring is a sidecar and can initialize a missing data directory; no
    // SQLite store is required for the commit prompt.
    {
        const dead = path.join(TMP, "no-such-data-dir");
        const rd = runLauncher("convention-capture", commitPayload("cc-commit-dead"),
            envWith({ ZMEM_DATA: dead, CLAUDE_PROJECT_DIR: PROJ, CLAUDE_PLUGIN_ROOT: REPO }));
        ok("commit-nudge: missing store still permits sidecar-backed prompt",
            /non-amend git commit completed/.test(rd.stdout), rd.stdout.slice(0, 300));
    }

    // ZCode host leg of AC2: the same commit nudge through the zcode envelope
    // (bare additionalContext, no hookSpecificOutput).
    {
        const rz = runLauncher("convention-capture", commitPayload("cc-commit-zcode"),
            envWith({ ZMEM_DATA: NDATA, ZCODE_PLUGIN_ROOT: REPO, ZCODE_PROJECT_DIR: PROJ }));
        let objz = null; try { objz = JSON.parse(rz.stdout.trim()); } catch (e) { /* */ }
        const acz = (objz && objz.additionalContext) || "";
        ok("commit-nudge: zcode host envelope carries the nudge",
            /non-amend git commit completed/.test(acz) && /project-bound or box-wide/.test(acz)
                && !objz.hookSpecificOutput,
            rz.stdout.slice(0, 300));
    }

    // Second commit in the SAME session → {} (own marker, once per session).
    r = runLauncher("convention-capture", commitPayload("cc-commit-1"), nudgeEnv());
    eq("commit-nudge: second commit same session is silent", r.stdout.trim(), "{}");

    // --amend is never a "unit of work finished" boundary.
    r = runLauncher("convention-capture", amendPayload("cc-commit-2"), nudgeEnv());
    eq("commit-nudge: git commit --amend is silent", r.stdout.trim(), "{}");

    // Commit detection requires tool_name=Bash + tool_input.command: an Edit
    // whose payload merely CONTAINS the string "git commit" must not nudge —
    // covered twice (without and WITH a command key) so the Bash gate itself
    // is proven rather than implied by payload shape.
    r = runLauncher("convention-capture", JSON.stringify({
        session_id: "cc-commit-3", cwd: PROJ, hook_event_name: "PostToolUse",
        tool_name: "Edit", tool_input: { file_path: "notes/git commit.md" },
    }), nudgeEnv());
    eq("commit-nudge: Edit tool with commit-like text is silent", r.stdout.trim(), "{}");
    r = runLauncher("convention-capture", JSON.stringify({
        session_id: "cc-commit-4", cwd: PROJ, hook_event_name: "PostToolUse",
        tool_name: "Edit", tool_input: { command: "git commit -m x" },
    }), nudgeEnv());
    eq("commit-nudge: Edit tool carrying a command key is silent (Bash gate)", r.stdout.trim(), "{}");

    // Cadence prompting was removed by Issue #123. Eligible non-commit events
    // remain silent while still feeding the operation ring.
    {
        const before = fs.existsSync(path.join(NDATA, "ops"))
            ? fs.readdirSync(path.join(NDATA, "ops")).length : 0;
        r = runLauncher("convention-capture", JSON.stringify({
            session_id: "cc-mix", cwd: PROJ, hook_event_name: "PostToolUse",
            tool_name: "Edit", tool_input: { file_path: "a.txt" },
        }), nudgeEnv());
        eq("commit-nudge: non-commit event is prompt-silent", r.stdout.trim(), "{}");
        const after = fs.readdirSync(path.join(NDATA, "ops")).length;
        ok("commit-nudge: non-commit event still appends to the operation ring",
            after === before + 1, `ops files before/after: ${before}/${after}`);
    }

    // Codex host path (AC2's third host): the codex PostToolUse entry routes
    // convention-capture the same way; the nudge must survive the codex
    // envelope. PLUGIN_ROOT is what makes the launcher detect the codex host.
    {
        const codexEnv = envWith({
            ZMEM_DATA: NDATA, PLUGIN_ROOT: REPO, CODEX_PROJECT_DIR: PROJ,
        });
        r = runLauncher("convention-capture", commitPayload("cc-commit-codex"), codexEnv);
        ok("commit-nudge: codex host envelope carries the nudge",
            /non-amend git commit completed/.test(r.stdout) && /project-bound or box-wide/.test(r.stdout),
            r.stdout.slice(0, 300));
        // The codex hooks.json keeps TWO PostToolUse entries — the second
        // (capture-failure) must stay independently registered (no matcher,
        // different verb) so the commit branch inside convention-capture
        // cannot perturb it.
        const codexHooks = JSON.parse(fs.readFileSync(path.join(REPO, "hooks", "hooks.codex.json"), "utf8"));
        eq("commit-nudge: codex PostToolUse still has two entries",
            codexHooks.hooks.PostToolUse.length, 2);
        const verbs = codexHooks.hooks.PostToolUse
            .flatMap((e) => e.hooks || [])
            .map((h) => (h.command || ""));
        ok("commit-nudge: convention-capture and capture-failure stay independent verbs",
            verbs.some((c) => c.indexOf("convention-capture") !== -1)
                && verbs.some((c) => c.indexOf("capture-failure") !== -1),
            JSON.stringify(verbs));
    }

    // Commit markers must be sweepable: the SENTINEL_PREFIXES tuple in
    // store.py has to cover the new .convention-commit-prompted- prefix, or
    // the per-session markers would accumulate forever.
    {
        // Post-split (issue #57) SENTINEL_PREFIXES lives in storelib/backup.py.
        const storeSrc = fs.readFileSync(
            path.join(REPO, "skills", "memory", "scripts", "storelib", "backup.py"), "utf8");
        ok("commit-nudge: SENTINEL_PREFIXES covers the commit marker prefix",
            storeSrc.indexOf('".convention-commit-prompted-"') !== -1);
        const digest = crypto.createHash("sha256").update("cc-commit-1", "utf8")
            .digest("hex").slice(0, 32);
        ok("commit-nudge: commit marker was actually written for the nudged session",
            fs.existsSync(path.join(NDATA, ".convention-commit-prompted-" + digest)));
    }
}

console.log("\n[13] storeDirectory plugin userConfig feeds ZMEM_DATA (claude host only)");

{
    const custom = path.join(TMP, "custom-store");
    const savedRoot = process.env.CLAUDE_PLUGIN_ROOT;
    const savedOpt = process.env.CLAUDE_PLUGIN_OPTION_STOREDIRECTORY;
    const savedData = process.env.ZMEM_DATA;
    const restore = () => {
        if (savedRoot === undefined) delete process.env.CLAUDE_PLUGIN_ROOT;
        else process.env.CLAUDE_PLUGIN_ROOT = savedRoot;
        if (savedOpt === undefined) delete process.env.CLAUDE_PLUGIN_OPTION_STOREDIRECTORY;
        else process.env.CLAUDE_PLUGIN_OPTION_STOREDIRECTORY = savedOpt;
        if (savedData === undefined) delete process.env.ZMEM_DATA;
        else process.env.ZMEM_DATA = savedData;
    };

    process.env.CLAUDE_PLUGIN_ROOT = REPO;
    delete process.env.ZMEM_DATA;
    process.env.CLAUDE_PLUGIN_OPTION_STOREDIRECTORY = custom;
    eq("storeDirectory: claude + no ZMEM_DATA → plugin option wins",
        launch.buildCanonicalEnv("claude", { cwd: PROJ }, "recall").ZMEM_DATA, custom);

    // Explicit env still beats the plugin option.
    process.env.ZMEM_DATA = path.join(TMP, "explicit-store");
    eq("storeDirectory: explicit ZMEM_DATA still overrides the plugin option",
        launch.buildCanonicalEnv("claude", { cwd: PROJ }, "recall").ZMEM_DATA,
        path.join(TMP, "explicit-store"));
    delete process.env.ZMEM_DATA;

    // zcode never sees the CC-only option.
    eq("storeDirectory: zcode ignores CLAUDE_PLUGIN_OPTION_STOREDIRECTORY",
        launch.buildCanonicalEnv("zcode", { cwd: PROJ }, "recall").ZMEM_DATA,
        path.join(os.homedir(), ".zmem"));

    // The manifest default is the LITERAL string "~/.zmem" — CC hands
    // userConfig values through unexpanded, and neither python nor Windows
    // resolves a literal tilde path.
    process.env.CLAUDE_PLUGIN_OPTION_STOREDIRECTORY = "~/.zmem";
    eq("storeDirectory: leading ~ is expanded to the home dir",
        launch.buildCanonicalEnv("claude", { cwd: PROJ }, "recall").ZMEM_DATA,
        path.join(os.homedir(), ".zmem"));

    // Blank/whitespace option falls through to the default rather than
    // producing an empty ZMEM_DATA.
    process.env.CLAUDE_PLUGIN_OPTION_STOREDIRECTORY = "   ";
    eq("storeDirectory: blank option falls through to ~/.zmem",
        launch.buildCanonicalEnv("claude", { cwd: PROJ }, "recall").ZMEM_DATA,
        path.join(os.homedir(), ".zmem"));

    // Review R23/FB-021 NEGATIVE CONTROL: the opencode storeDirectory arm
    // (zmem-launch.js:1453) is gated host === "opencode". Delete that gate
    // and THIS assertion is the one that fails — a non-opencode host must
    // never adopt adapter meta.storeDirectory (that value is ONLY legal via
    // its own host's plugin option, tested above).
    {
        const savedData = process.env.ZMEM_DATA;
        const savedOpt = process.env.CLAUDE_PLUGIN_OPTION_STOREDIRECTORY;
        delete process.env.ZMEM_DATA;
        delete process.env.CLAUDE_PLUGIN_OPTION_STOREDIRECTORY;
        for (const host of ["claude", "zcode", "codex"]) {
            eq("storeDirectory: " + host + " ignores adapter meta.storeDirectory",
                launch.buildCanonicalEnv(host, { cwd: PROJ,
                    storeDirectory: "/tmp/oc-misrouted-store" }, "recall")
                    .ZMEM_DATA,
                path.join(os.homedir(), ".zmem"));
        }
        if (savedData === undefined) delete process.env.ZMEM_DATA;
        else process.env.ZMEM_DATA = savedData;
        if (savedOpt === undefined) delete process.env.CLAUDE_PLUGIN_OPTION_STOREDIRECTORY;
        else process.env.CLAUDE_PLUGIN_OPTION_STOREDIRECTORY = savedOpt;
    }

    restore();
}

console.log("\n[14] Context budget is measured in ENCODED UTF-8 BYTES, not UTF-16 units");

{
    // 4000 emoji: 8000 UTF-16 code units (under a 9000 budget by .length) but
    // 16000 UTF-8 bytes (well over it). The old `.length` check let this
    // through un-truncated and blew the documented encoded-byte budget.
    const emoji = "🚀".repeat(4000);
    const rawEnv = launch.makeEnvelope("claude", "recall", emoji);
    const rawUnits = JSON.stringify(rawEnv).length;
    const rawBytes = Buffer.byteLength(JSON.stringify(rawEnv), "utf8");
    ok("budget(utf8): fixture is UNDER budget by UTF-16 .length (the old check)",
        rawUnits <= 9000, "utf16units=" + rawUnits);
    ok("budget(utf8): fixture is OVER budget in encoded bytes (the real limit)",
        rawBytes > 9000, "bytes=" + rawBytes);
    const env = launch.fitEnvelope("claude", "recall", emoji, 9000);
    const bytes = Buffer.byteLength(JSON.stringify(env), "utf8");
    ok("budget(utf8): encoded envelope <= 9000 BYTES", bytes <= 9000, "bytes=" + bytes);
    ok("budget(utf8): multi-byte content DID trigger truncation",
        /\[recall truncated\]/.test(env.hookSpecificOutput.additionalContext));
    ok("budget(utf8): no lone surrogate left at the cut",
        !/[\uD800-\uDBFF](?![\uDC00-\uDFFF])/.test(env.hookSpecificOutput.additionalContext));

    // Non-Latin script (3 bytes/char, 1 UTF-16 unit) — the case .length
    // under-counts worst.
    const cjk = "記".repeat(4000);
    const cjkEnv = launch.fitEnvelope("claude", "recall", cjk, 9000);
    ok("budget(utf8): CJK content truncated to <= 9000 bytes",
        Buffer.byteLength(JSON.stringify(cjkEnv), "utf8") <= 9000,
        "bytes=" + Buffer.byteLength(JSON.stringify(cjkEnv), "utf8"));

    // ASCII regression: an already-fitting payload is returned untouched.
    const small = launch.fitEnvelope("claude", "recall", "tiny", 9000);
    eq("budget(utf8): fitting payload passes through unchanged",
        small.hookSpecificOutput.additionalContext, "tiny");
}

console.log("\n[15] Recall survives a memory whose CONTENT contains the sentinel");

{
    // A stored memory containing the literal "<<<ZMEM_JSON>>>" used to move the
    // launcher's extraction boundary into the middle of the JSON: the parse
    // failed and the whole recall silently degraded to {} (a self-DoS of that
    // turn's recall — fail-open, not an injection vector). The scripts now
    // neutralize the tokens before wrapping.
    const HDATA = path.join(TMP, "sentineldata");
    fs.mkdirSync(HDATA, { recursive: true });
    const HNS = resolveNs(PROJ);
    seed(HDATA, HNS, "lesson",
        "SENTINEL_CANARY the marker <<<ZMEM_JSON>>> and <<<END>>> appear in this memory verbatim.",
        0.9);

    // main recall path (UserPromptSubmit)
    {
        const r = runLauncher("recall",
            JSON.stringify({ prompt: "tell me about the SENTINEL_CANARY marker memory", cwd: PROJ }),
            envWith({ ZMEM_DATA: HDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("sentinel-in-content/recall: valid JSON envelope (not dropped)",
            obj !== null, r.stdout.slice(0, 300));
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("sentinel-in-content/recall: the canary memory survived the round-trip",
            /SENTINEL_CANARY/.test(ac), ac.slice(0, 300));
        ok("sentinel-in-content/recall: embedded START token was neutralized",
            /ZMEM_JSON_NEUTRALIZED/.test(ac) && !/<<<ZMEM_JSON>>>/.test(ac), ac.slice(0, 300));
    }

    // subagent recall path (SubagentStart) — same wrap pattern, same defense.
    {
        const r = runLauncher("subagent-recall",
            JSON.stringify({ session_id: "sent-sess", cwd: PROJ, agent_id: "a1", agent_type: "coder" }),
            envWith({ ZMEM_DATA: HDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("sentinel-in-content/subagent-recall: valid JSON envelope (not dropped)",
            obj !== null, r.stdout.slice(0, 300));
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("sentinel-in-content/subagent-recall: the canary memory survived",
            /SENTINEL_CANARY/.test(ac), ac.slice(0, 300));
        ok("sentinel-in-content/subagent-recall: embedded START token was neutralized",
            /ZMEM_JSON_NEUTRALIZED/.test(ac) && !/<<<ZMEM_JSON>>>/.test(ac), ac.slice(0, 300));
    }
}

console.log("\n[16] injection: hostile origin remote must not escape reflect / capture-failure / subagent-reflect suggested commands");

{
    // Same vulnerability class as block [12]'s convention-capture test, applied
    // to the three remaining hooks that render a suggested `store.py add ...`
    // command from a git-remote-derived (repository-controlled) namespace:
    // zmem-reflect.sh (two rendered sites: the no-failures success nudge AND
    // the failures-detected prompt), zmem-capture-failure.sh, and
    // zmem-subagent-reflect.sh. All three drive the REAL hook through the REAL
    // launcher against a REAL git repo with a hostile origin remote.
    function makeHostileRepo(name) {
        const dir = path.join(TMP, name);
        fs.mkdirSync(dir, { recursive: true });
        const canary = path.join(dir, "PWNED_CANARY");
        const hostileRemote = '"; $(touch ' + canary.replace(/\\/g, "/") + '); echo "';
        execFileSync("git", ["init", "-q"], { cwd: dir });
        execFileSync("git", ["remote", "add", "origin", hostileRemote], { cwd: dir });
        const hostileNs = resolveNs(dir);
        ok("injection[" + name + "]: hostile origin survives into the resolved namespace (sanity)",
            hostileNs.indexOf('"') !== -1 && hostileNs.indexOf("$(") !== -1, hostileNs);
        return { dir, canary };
    }

    // Extract the suggested `store.py add ...` command from additionalContext,
    // run it through bash exactly as a copy-pasting agent would, and assert the
    // canary was NOT created. Fixed: shlex.quote() renders the hostile content as
    // inert single-quoted text. Broken (pre-fix): bash expands $(touch ...) while
    // parsing the command line, creating the canary before python ever runs.
    //
    // reflect/subagent-reflect/convention-capture wrap the suggested command in
    // a SINGLE pair of backticks; capture-failure does not backtick-fence it at
    // all (it's just an indented line terminated by a real newline). Handle
    // both shapes rather than assuming backtick-fencing everywhere.
    function extractSuggestedCommand(ac) {
        const backtick = /`([^`]*store\.py[^`]*)`/.exec(ac);
        if (backtick) return backtick[1];
        const line = /^[ \t]*(\S[^\n]*store\.py[^\n]*)$/m.exec(ac);
        if (line) return line[1].replace(/`/g, "");
        return null;
    }
    function runSuggestedAndCheckCanary(label, ac, canary, dataDir) {
        const cmd = extractSuggestedCommand(ac);
        ok("injection[" + label + "]: rendered a suggested command", cmd !== null, ac.slice(0, 300));
        if (!cmd) return;
        const runDir = fs.mkdtempSync(path.join(TMP, "hostile-run-"));
        // The rendered command is a real `store.py add`; run it against THIS
        // sub-test's sandbox store, never the ambient/default store. envWith()
        // strips every store-path var (incl. ZMEM_STORE, which outranks ZMEM_DATA
        // in host.resolve_store_path), so a stray higher-precedence var cannot
        // defeat the sandbox. Pass dataDir even though the command may fail before
        // writing (reflect/convention render an invalid --signal); the isolation
        // guard (assertNoDefaultStoreLeak) enforces the default-store untouched.
        const br = spawnSync("bash", ["-c", cmd], {
            cwd: runDir,
            env: envWith({ ZMEM_DATA: dataDir }),
            encoding: "utf8", timeout: 15000,
        });
        ok("injection[" + label + "]: canary file was NOT created (no command injection)",
            !fs.existsSync(canary), "bash stderr: " + (br.stderr || "").slice(0, 300));
    }

    // --- reflect: end-to-end, FAILURES branch (the 2nd unquoted site, ~L253) ---
    {
        const { dir: GITPROJ, canary: CANARY } = makeHostileRepo("hostile-reflect-fail");
        const HDATA = path.join(TMP, "hostile-reflect-fail-data");
        fs.mkdirSync(HDATA, { recursive: true });
        seed(HDATA, "user:global", "fact", "seed row to create the store schema.", 0.9);

        const TRANSCRIPT = path.join(TMP, "hostile-reflect-fail.jsonl");
        fs.writeFileSync(TRANSCRIPT, [
            JSON.stringify({ type: "assistant", message: { role: "assistant", content: [
                { type: "tool_use", id: "htu1", name: "Bash", input: { command: "false" } }] } }),
            JSON.stringify({ type: "user", message: { role: "user", content: [
                { type: "tool_result", content: "Exit code 1", is_error: true, tool_use_id: "htu1" }] },
                toolUseResult: "Error: Exit code 1" }),
        ].join("\n") + "\n");

        const r = runLauncher("reflect", JSON.stringify({
            session_id: "reflect-hostile-fail-" + Date.now(), transcript_path: TRANSCRIPT,
            cwd: GITPROJ, hook_event_name: "Stop", stop_hook_active: false,
        }), envWith({ ZMEM_DATA: HDATA, CLAUDE_PROJECT_DIR: GITPROJ, CLAUDE_PLUGIN_ROOT: REPO,
            ZMEM_LAUNCHER_WATCHDOG_MS: "25000" }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("injection[reflect-fail]: hook still renders the failure reflection prompt",
            /failed tool call/.test(ac), ac.slice(0, 300));
        assertNoDefaultStoreLeak("reflect-fail", () => runSuggestedAndCheckCanary("reflect-fail", ac, CANARY, HDATA));
    }

    // --- reflect: end-to-end, NO-FAILURES branch (the 1st unquoted site, ~L208) ---
    {
        const { dir: GITPROJ, canary: CANARY } = makeHostileRepo("hostile-reflect-nofail");
        const HDATA = path.join(TMP, "hostile-reflect-nofail-data");
        fs.mkdirSync(HDATA, { recursive: true });
        seed(HDATA, "user:global", "fact", "seed row to create the store schema.", 0.9);

        const TRANSCRIPT = path.join(TMP, "hostile-reflect-nofail.jsonl");
        fs.writeFileSync(TRANSCRIPT, JSON.stringify({ type: "assistant",
            message: { role: "assistant", content: [{ type: "text", text: "done" }] } }) + "\n");

        const r = runLauncher("reflect", JSON.stringify({
            session_id: "reflect-hostile-nofail-" + Date.now(), transcript_path: TRANSCRIPT,
            cwd: GITPROJ, hook_event_name: "Stop", stop_hook_active: false,
        }), envWith({ ZMEM_DATA: HDATA, CLAUDE_PROJECT_DIR: GITPROJ, CLAUDE_PLUGIN_ROOT: REPO,
            ZMEM_LAUNCHER_WATCHDOG_MS: "25000" }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("injection[reflect-nofail]: hook still renders the success-reflection nudge",
            /ZMem reflection/.test(ac), ac.slice(0, 300));
        assertNoDefaultStoreLeak("reflect-nofail", () => runSuggestedAndCheckCanary("reflect-nofail", ac, CANARY, HDATA));
    }

    // --- capture-failure: end-to-end (PostToolUseFailure) ----------------------
    {
        const { dir: GITPROJ, canary: CANARY } = makeHostileRepo("hostile-capture-failure");
        const HDATA = path.join(TMP, "hostile-capture-failure-data");
        fs.mkdirSync(HDATA, { recursive: true });

        const r = runLauncher("capture-failure", JSON.stringify({
            session_id: "cf-hostile-" + Date.now(), cwd: GITPROJ, tool_name: "Bash",
            tool_input: { command: "pytest tests/test_example.py" }, error: "Exit code 1",
        }), envWith({ ZMEM_DATA: HDATA, CLAUDE_PROJECT_DIR: GITPROJ, CLAUDE_PLUGIN_ROOT: REPO,
            ZMEM_LAUNCHER_WATCHDOG_MS: "25000" }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("injection[capture-failure]: hook still renders the auto-capture prompt",
            /auto-capture/.test(ac), ac.slice(0, 300));
        assertNoDefaultStoreLeak("capture-failure", () => runSuggestedAndCheckCanary("capture-failure", ac, CANARY, HDATA));
        // Positive case: confirm the SANDBOX store accepts a capture. Use the
        // canonical `python store.py add` invocation (not the copy-paste
        // rendered command): since PR #28 the rendered `store.py` is committed
        // executable (git mode 100755), but driving it through the interpreter
        // keeps this write immune to local shell exec semantics and to the
        // mirrored-commit MODE on non-POSIX checkouts, so it stays robust
        // everywhere. This proves capture lands in the sandbox deterministically.
        const sandboxBefore = countStoreRows(path.join(HDATA, "store.sqlite"));
        execFileSync(PYTHON, [STORE_PY, "add", "--namespace", "user:global", "--type", "lesson",
            "--content", "sandbox positive capture probe", "--signal", "test",
            "--source-ref", "session:fb-positive"],
            { env: envWith({ ZMEM_DATA: HDATA }), encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });
        const sandboxAfter = countStoreRows(path.join(HDATA, "store.sqlite"));
        ok("injection[capture-failure]: the sandbox store accepts captures (positive case)",
            sandboxAfter > sandboxBefore, "sandbox rows before/after: " + sandboxBefore + " -> " + sandboxAfter);
    }

    // --- subagent-reflect: end-to-end (SubagentStop, subagent's own transcript) ---
    {
        const { dir: GITPROJ, canary: CANARY } = makeHostileRepo("hostile-subagent-reflect");
        const HDATA = path.join(TMP, "hostile-subagent-reflect-data");
        fs.mkdirSync(HDATA, { recursive: true });
        seed(HDATA, "user:global", "fact", "seed row to create the store schema.", 0.9);

        const AGENT_TX = path.join(TMP, "hostile-subagent.jsonl");
        fs.writeFileSync(AGENT_TX, [
            JSON.stringify({ type: "assistant", message: { role: "assistant", content: [
                { type: "tool_use", id: "hatu1", name: "Bash", input: { command: "npm test" } }] } }),
            JSON.stringify({ type: "user", message: { role: "user", content: [
                { type: "tool_result", content: "Exit code 1: tests failed", is_error: true, tool_use_id: "hatu1" }] },
                toolUseResult: "Error: Exit code 1" }),
        ].join("\n") + "\n");
        const PARENT_TX = path.join(TMP, "hostile-subagent-parent.jsonl");
        fs.writeFileSync(PARENT_TX, JSON.stringify({ type: "assistant",
            message: { role: "assistant", content: [{ type: "text", text: "done" }] } }) + "\n");

        const SR_SESS = "sr-hostile-" + Date.now();
        const subR = runLauncher("subagent-reflect", JSON.stringify({
            session_id: SR_SESS, transcript_path: PARENT_TX, cwd: GITPROJ,
            agent_id: "agentHostile", agent_type: "coder", hook_event_name: "SubagentStop",
            stop_hook_active: false, agent_transcript_path: AGENT_TX,
        }), envWith({ ZMEM_DATA: HDATA, CLAUDE_PROJECT_DIR: GITPROJ, CLAUDE_PLUGIN_ROOT: REPO }));
        eq("injection[subagent-reflect]: #204 — no prompt, bare {} envelope",
            subR.stdout.trim(), "{}");
        // #204: the suggested-command surface moved to the PARENT reflect
        // prompt consuming the sidecar this subagent just wrote. The hostile
        // (git-remote-derived) namespace and the per-agent refs are rendered
        // there; run the canary check on THAT prompt.
        const parR = runLauncher("reflect", JSON.stringify({
            session_id: SR_SESS, transcript_path: PARENT_TX, cwd: GITPROJ,
            hook_event_name: "Stop", stop_hook_active: false,
        }), envWith({ ZMEM_DATA: HDATA, CLAUDE_PROJECT_DIR: GITPROJ, CLAUDE_PLUGIN_ROOT: REPO }));
        let obj = null; try { obj = JSON.parse(parR.stdout.trim()); } catch (e) { /* */ }
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("injection[subagent-reflect]: parent prompt surfaces the hand-off",
            /dispatched subagent/.test(ac) && /agentHostile/.test(ac), ac.slice(0, 300));
        assertNoDefaultStoreLeak("subagent-reflect", () => runSuggestedAndCheckCanary("subagent-reflect", ac, CANARY, HDATA));
    }
}

// --- E3 (#39): ZMEM_CTX_BUDGET validation + clamping -----------------------
// A negative value is truthy after parseInt and previously bypassed the
// `|| 9000` fallback, making fitEnvelope return {} (silent zero-memory
// injection). resolveBudget must reject/clamp invalid shapes.
(function budgetTests() {
    console.log("\n# E3: ZMEM_CTX_BUDGET validation");
    const { resolveBudget } = launch;
    const warned = [];
    const w = (s) => warned.push(s);

    eq("budget[-5]: negative is invalid -> default 9000", resolveBudget({ ZMEM_CTX_BUDGET: "-5" }, w), 9000);
    eq("budget[0]: zero is invalid -> default 9000", resolveBudget({ ZMEM_CTX_BUDGET: "0" }, w), 9000);
    eq("budget[abc]: non-numeric -> default 9000", resolveBudget({ ZMEM_CTX_BUDGET: "abc" }, w), 9000);
    eq("budget[undefined]: missing -> default 9000", resolveBudget({ ZMEM_CTX_BUDGET: undefined }, w), 9000);
    eq("budget[empty]: empty string -> default 9000", resolveBudget({ ZMEM_CTX_BUDGET: "" }, w), 9000);
    eq("budget[null env]: no env -> default 9000", resolveBudget({}, w), 9000);
    eq("budget[25000]: valid -> 25000", resolveBudget({ ZMEM_CTX_BUDGET: "25000" }, w), 25000);
    eq("budget[30000]: valid -> 30000", resolveBudget({ ZMEM_CTX_BUDGET: "30000" }, w), 30000);
    eq("budget[1]: minimum valid positive -> 1", resolveBudget({ ZMEM_CTX_BUDGET: "1" }, w), 1);
    // Clamp: an absurdly large value is clamped to the sane max, not passed through.
    eq("budget[1000001]: over max -> clamped to 1000000", resolveBudget({ ZMEM_CTX_BUDGET: "1000001" }, w), 1000000);
    eq("budget[1000000]: exactly max -> 1000000", resolveBudget({ ZMEM_CTX_BUDGET: "1000000" }, w), 1000000);

    // Warnings: invalid shapes emit a stderr warning (so the footgun is
    // diagnosable); valid values do not.
    warned.length = 0;
    resolveBudget({ ZMEM_CTX_BUDGET: "-5" }, w);
    ok("budget[-5] emits a stderr warning", warned.length === 1 && /ZMEM_CTX_BUDGET/.test(warned[0]),
       `got ${JSON.stringify(warned)}`);
    warned.length = 0;
    resolveBudget({ ZMEM_CTX_BUDGET: "25000" }, w);
    ok("budget[25000] emits NO warning", warned.length === 0, `got ${JSON.stringify(warned)}`);
    warned.length = 0;
    resolveBudget({ ZMEM_CTX_BUDGET: "1000001" }, w);
    ok("budget[1000001] emits a clamp warning", warned.length === 1 && /clamp/.test(warned[0]),
       `got ${JSON.stringify(warned)}`);

    // The original silent-zero-injection vector is closed: a negative budget
    // no longer reaches fitEnvelope. Demonstrate by confirming resolveBudget
    // never returns a non-positive value for any input shape.
    let allPositive = true;
    for (const v of ["-5", "-1", "0", "", "abc", null, undefined, "NaN", "-999999"]) {
        const b = resolveBudget({ ZMEM_CTX_BUDGET: v }, () => {});
        if (!(b > 0)) { allPositive = false; break; }
    }
    ok("budget: resolveBudget never returns a non-positive value (closes silent-injection vector)", allPositive);
})();

// --- issue #47: capture-correction hook + SessionStart pending note ---------
// Wiring (unit): the new hook is a TRANSLATED, namespace-aware UserPromptSubmit
// consumer on every host (same treatment convention-capture needed for CC).
{
    ok("TRANSLATED_HOOKS includes capture-correction",
        launch.TRANSLATED_HOOKS.has("capture-correction"));
    ok("NEEDS_NAMESPACE includes capture-correction",
        launch.NEEDS_NAMESPACE.has("capture-correction"));
    eq("EVENT_MAP capture-correction → UserPromptSubmit",
        launch.EVENT_MAP["capture-correction"], "UserPromptSubmit");
}

console.log("\n[17] capture-correction: end-to-end through the real launcher (sandbox)");

// Count queued correction candidates under a sandbox DATA dir.
function readQueueItems(dataDir) {
    const qdir = path.join(dataDir, "queue");
    if (!fs.existsSync(qdir)) return [];
    const items = [];
    for (const f of fs.readdirSync(qdir)) {
        if (!f.endsWith(".json")) continue;
        let parsed;
        try { parsed = JSON.parse(fs.readFileSync(path.join(qdir, f), "utf8")); }
        catch (e) { continue; }
        if (Array.isArray(parsed)) items.push(...parsed);
    }
    return items;
}

function encodedNs(namespace) {
    return execFileSync(
        PYTHON,
        ["-c", "import sys; sys.path.insert(0, sys.argv[1]); import correction_queue; sys.stdout.write(correction_queue.encode_namespace(sys.argv[2]))",
            path.join(REPO, "skills", "memory", "scripts"), namespace],
        { encoding: "utf8" }
    );
}

{
    const CDATA = path.join(TMP, "capture-data");
    fs.mkdirSync(CDATA, { recursive: true });
    const CNS = resolveNs(PROJ); // non-git → project:<abspath>

    // --- claude: a correction prompt silently queues one item (no store write)
    {
        const r = runLauncher("capture-correction",
            JSON.stringify({ prompt: "no, use uv not pip for this repo",
                session_id: "cc-e2e-claude", cwd: PROJ }),
            envWith({ ZMEM_DATA: CDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("capture/claude: silent output is a single valid {} envelope (no ack)",
            obj !== null && JSON.stringify(obj) === "{}", r.stdout.slice(0, 200));
        ok("capture/claude: no sentinel leaked to runner", !/<<<ZMEM_JSON>>>/.test(r.stdout));
        const items = readQueueItems(CDATA);
        ok("capture/claude: a candidate was queued", items.length === 1,
            "count=" + items.length);
        ok("capture/claude: queued item is the user correction",
            items.length === 1 && /uv not pip/.test(items[0].message || ""));
        ok("capture/claude: item is source=live-capture",
            items.length === 1 && items[0].source === "live-capture");
        ok("capture/claude: no store.sqlite created (hook never writes store)",
            !fs.existsSync(path.join(CDATA, "store.sqlite")));
    }

    // --- zcode: same, bare envelope, second host writes to the same queue file
    {
        const r = runLauncher("capture-correction",
            JSON.stringify({ prompt: "remember: always pin dependency versions",
                session_id: "cc-e2e-zcode", cwd: PROJ }),
            envWith({ ZMEM_DATA: CDATA, ZCODE_PLUGIN_ROOT: REPO, ZCODE_PROJECT_DIR: PROJ }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("capture/zcode: silent output is {}", obj !== null && JSON.stringify(obj) === "{}",
            r.stdout.slice(0, 200));
        const items = readQueueItems(CDATA);
        ok("capture/zcode: a second candidate was queued (cross-host same file)",
            items.length === 2, "count=" + items.length);
        ok("capture/zcode: remember: item present",
            items.some((it) => /pin dependency/.test(it.message || "")));
    }

    // --- codex: third host appends to the same shared queue file (issue's
    // "identically whether the host is Claude Code, ZCode, or Codex")
    {
        const r = runLauncher("capture-correction",
            JSON.stringify({ prompt: "no, use X not Y here too",
                session_id: "cc-e2e-codex", cwd: PROJ }),
            envWith({ ZMEM_DATA: CDATA, PLUGIN_ROOT: REPO, CODEX_PROJECT_DIR: PROJ }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("capture/codex: silent output is {}", obj !== null && JSON.stringify(obj) === "{}",
            r.stdout.slice(0, 200));
        const items = readQueueItems(CDATA);
        ok("capture/codex: a third candidate was queued (cross-host same file)",
            items.length === 3, "count=" + items.length);
        ok("capture/codex: 'use X not Y' item present",
            items.some((it) => /X not Y/.test(it.message || "")));
    }

    // --- feedback=1: claude emits a translated, non-empty UserPromptSubmit ack
    {
        const r = runLauncher("capture-correction",
            JSON.stringify({ prompt: "use pyright not mypy here",
                session_id: "cc-fb", cwd: PROJ }),
            envWith({ ZMEM_DATA: CDATA, ZMEM_CAPTURE_FEEDBACK: "1",
                CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("capture/feedback/claude: translated to hookSpecificOutput",
            obj && obj.hookSpecificOutput, r.stdout.slice(0, 200));
        eq("capture/feedback/claude: hookEventName == UserPromptSubmit",
            obj && obj.hookSpecificOutput && obj.hookSpecificOutput.hookEventName,
            "UserPromptSubmit");
        ok("capture/feedback/claude: carries the one-line ack",
            obj && obj.hookSpecificOutput &&
                /correction candidate captured/.test(obj.hookSpecificOutput.additionalContext));
    }

    // --- question / non-correction: nothing queued
    {
        const before = readQueueItems(CDATA).length;
        const r = runLauncher("capture-correction",
            JSON.stringify({ prompt: "can you fix the bug?",
                session_id: "cc-q", cwd: PROJ }),
            envWith({ ZMEM_DATA: CDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        ok("capture/question: output {}", obj !== null && JSON.stringify(obj) === "{}",
            r.stdout.slice(0, 200));
        ok("capture/question: nothing new queued", readQueueItems(CDATA).length === before,
            "before=" + before);
    }
}

console.log("\n[18] SessionStart pending-candidate note (real session-start.sh)");

{
    const SDATA = path.join(TMP, "sessionnote-data");
    fs.mkdirSync(path.join(SDATA, "queue"), { recursive: true });
    const SNS = resolveNs(PROJ);

    // Seed a queue item for the namespace the hook will resolve.
    const enc = encodedNs(SNS);
    fs.writeFileSync(path.join(SDATA, "queue", enc + ".json"),
        JSON.stringify([{ schema_version: 1, id: "pending1", message: "no, use uv",
            type: "auto", patterns: "use-X-not-Y", confidence: 0.7,
            sentiment: "correction", decay_days: 60, timestamp: "2026-08-15T00:00:00Z",
            session: "s", namespace: SNS, host: "claude", source: "live-capture" }]));

    // claude
    {
        const r = runLauncher("session-start", SESSION_PAYLOAD, envWith({
            ZMEM_DATA: SDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("session-note/claude: pending-count note present when queue non-empty",
            /correction candidate/.test(ac) && /1 captured/.test(ac), ac.slice(0, 300));
    }

    // empty queue -> no note
    {
        fs.rmSync(path.join(SDATA, "queue", enc + ".json"));
        const r = runLauncher("session-start", SESSION_PAYLOAD, envWith({
            ZMEM_DATA: SDATA, CLAUDE_PLUGIN_ROOT: REPO, CLAUDE_PROJECT_DIR: PROJ,
        }));
        let obj = null; try { obj = JSON.parse(r.stdout.trim()); } catch (e) { /* */ }
        const ac = (obj && obj.hookSpecificOutput && obj.hookSpecificOutput.additionalContext) || "";
        ok("session-note/claude: no note when queue empty",
            !/correction candidate/.test(ac), ac.slice(0, 300));
    }
}

// --- issue #107: systemMessage passthrough (operator channel) ---------------
// The drift notice rides payload.systemMessage; it must reach every host
// envelope, survive the empty-additionalContext (kill-switch) shape, and stay
// absent when the payload carries none (byte-identical old behavior).
{
    const MSG = "zmem: served code drifted from release 9.9.9 - 3 runtime file(s) differ";
    const sent = (obj) => "<<<ZMEM_JSON>>>" + JSON.stringify(obj) + "<<<END>>>";

    const claudeBoth = launch.translate(
        sent({ additionalContext: "ctx", systemMessage: MSG }),
        "claude", "session-start", 9000);
    ok("systemMessage/claude: rides hookSpecificOutput sibling",
        claudeBoth.hookSpecificOutput
            && claudeBoth.hookSpecificOutput.additionalContext === "ctx"
            && claudeBoth.systemMessage === MSG,
        JSON.stringify(claudeBoth));

    const zcodeBoth = launch.translate(
        sent({ additionalContext: "ctx", systemMessage: MSG }),
        "zcode", "session-start", 9000);
    ok("systemMessage/zcode: rides bare additionalContext sibling",
        zcodeBoth.additionalContext === "ctx" && zcodeBoth.systemMessage === MSG,
        JSON.stringify(zcodeBoth));

    const codexKillSwitch = launch.translate(
        sent({ systemMessage: MSG }), "codex", "session-start", 9000);
    ok("systemMessage/codex: emitted with EMPTY additionalContext",
        codexKillSwitch.hookSpecificOutput
            && codexKillSwitch.hookSpecificOutput.additionalContext === ""
            && codexKillSwitch.systemMessage === MSG,
        JSON.stringify(codexKillSwitch));

    const legacyShape = launch.translate(
        sent({ additionalContext: "ctx" }), "claude", "session-start", 9000);
    ok("systemMessage absent: envelope identical to the old shape",
        legacyShape.hookSpecificOutput
            && legacyShape.hookSpecificOutput.additionalContext === "ctx"
            && !("systemMessage" in legacyShape),
        JSON.stringify(legacyShape));

    const neither = launch.translate(
        sent({}), "claude", "session-start", 9000);
    ok("empty payload: still fails open to {}",
        JSON.stringify(neither) === "{}", JSON.stringify(neither));

    const nonString = launch.translate(
        sent({ additionalContext: "ctx", systemMessage: 42 }),
        "claude", "session-start", 9000);
    ok("non-string systemMessage ignored",
        !("systemMessage" in nonString), JSON.stringify(nonString));
}

// --- issue #120: PostToolBatch envelope rewrap (behavioral, not source-grep)
{
    const sent = (obj) => "<<<ZMEM_JSON>>>" + JSON.stringify(obj) + "<<<END>>>";

    ok("hookEventNameFor: posttoolbatch-recall maps to PostToolBatch",
        launch.hookEventNameFor("claude", "posttoolbatch-recall")
            === "PostToolBatch",
        launch.hookEventNameFor("claude", "posttoolbatch-recall"));

    const postbatch = launch.translate(
        sent({ additionalContext: "batch ctx" }),
        "claude", "posttoolbatch-recall", 9000);
    ok("translate: posttoolbatch-recall rewraps under PostToolBatch",
        postbatch.hookSpecificOutput
            && postbatch.hookSpecificOutput.hookEventName === "PostToolBatch"
            && postbatch.hookSpecificOutput.additionalContext === "batch ctx",
        JSON.stringify(postbatch));
}

// --- issue #186: Claude exec-form + launcher-side shell resolution ----------

// Every Claude manifest entry must be exec-form `node` + exactly two args:
// the launcher placeholder path and the event's verb, with each entry's
// existing matcher and timeout preserved and zero shell metacharacters
// outside the required ${CLAUDE_PLUGIN_ROOT} placeholder.
function testClaudeManifestUsesExecForm() {
    console.log("\n[#186] Claude manifest exec-form");
    const manifest = JSON.parse(fs.readFileSync(
        path.join(REPO, "hooks", "hooks.claude.json"), "utf8"));
    const LAUNCHER_ARG0 = "${CLAUDE_PLUGIN_ROOT}/hooks/zmem-launch.js";
    const MATCHERS = {
        "PreToolUse": "Edit|Write|MultiEdit|NotebookEdit|Bash|apply_patch|Agent|Task",
        "PostToolUse": "Edit|Write|MultiEdit|NotebookEdit|Bash|apply_patch",
    };
    const VERBS = {
        "SessionStart": ["session-start"],
        "UserPromptSubmit": ["recall", "capture-correction", "closeout-request"],
        "PreToolUse": ["pretool-recall"],
        "PostToolUse": ["convention-capture"],
        "PostToolBatch": ["posttoolbatch-recall"],
        "PostToolUseFailure": ["capture-failure"],
        "Stop": ["reflect", "closeout-gate"],
        "SubagentStart": ["subagent-recall"],
        "SubagentStop": ["subagent-reflect"],
        "PreCompact": ["precompact"],
        "PostCompact": ["postcompact"],
        "SessionEnd": ["session-end"],
    };
    let count = 0;
    for (const [event, entries] of Object.entries(manifest.hooks || {})) {
        ok("#186: event key known: " + event, event in VERBS, event);
        for (const entry of entries) {
            if (event in MATCHERS) {
                eq("#186: " + event + " matcher preserved", entry.matcher, MATCHERS[event]);
            } else {
                ok("#186: " + event + " has no matcher", entry.matcher === undefined,
                    JSON.stringify(entry.matcher));
            }
            for (const h of entry.hooks || []) {
                count++;
                eq("#186: " + event + " type", h.type, "command");
                eq("#186: " + event + " command", h.command, "node");
                ok("#186: " + event + " has exactly two args",
                    Array.isArray(h.args) && h.args.length === 2, JSON.stringify(h.args));
                if (Array.isArray(h.args) && h.args.length === 2) {
                    eq("#186: " + event + " args[0]", h.args[0], LAUNCHER_ARG0);
                    ok("#186: " + event + " verb " + h.args[1] + " registered",
                        VERBS[event].includes(h.args[1]), h.args[1]);
                    const stripped = h.args.map((a) =>
                        String(a).split("${CLAUDE_PLUGIN_ROOT}").join("")).join(" ");
                    ok("#186: " + event + " args free of shell metacharacters",
                        !/[|&;`><()]/.test(stripped) && !stripped.includes("&&")
                        && !stripped.includes("$("), stripped);
                }
                eq("#186: " + event + " timeout", h.timeout, 15);
            }
        }
    }
    eq("#186: manifest command entry count", count, 15);
}

// All 15 verbs run the REAL launcher + wrapper chain with every Git directory
// stripped from PATH (case-insensitive) and ZMEM_BASH_PATH unset — the host
// shape the issue fixes. Each verb must emit exactly one JSON stdout record
// byte-equal to its committed fixture, with no diagnostic bytes on stdout and
// no bash "script never ran" signature on stderr. A launcher-level silent
// fail-open (spawn ENOENT → {} with empty stderr) is excluded up front by
// asserting the in-process resolveShell() returns an on-disk bash under the
// same stripped-PATH environment.
function testClaudeVerbsRunWithoutGitOnPath() {
    console.log("\n[#186] 15 verbs without Git on PATH");
    const VERBS = [
        "session-start", "recall", "capture-correction", "closeout-request",
        "pretool-recall",
        "convention-capture", "posttoolbatch-recall", "capture-failure",
        "reflect", "closeout-gate", "subagent-recall",
        "subagent-reflect", "precompact",
        "postcompact", "session-end",
    ];
    const FIXDIR = path.join(REPO, "tests", "fixtures", "launcher", "claude");
    const inputPath = path.join(FIXDIR, "input.json");
    const missing = ["input.json", ...VERBS.map((v) => v + ".json")]
        .filter((f) => !fs.existsSync(path.join(FIXDIR, f)));
    ok("#186: fixture set present", missing.length === 0, missing.join(","));
    if (missing.length > 0) return;

    const stripGit = (p) => p.split(path.delimiter)
        .filter((part) => !/git/i.test(part)).join(path.delimiter);

    // Spawnability precondition under the exact stripped-PATH env (no Git on
    // PATH must still resolve a usable bash — POSIX resolves the bare command
    // name "bash" via the remaining PATH, Windows resolves an on-disk
    // absolute path via the known-location probes). Prove the resolved shell
    // can actually spawn, so a launcher-level silent fail-open (spawn ENOENT
    // → {} with empty stderr) cannot masquerade as a verb run below.
    {
        const saved = process.env.PATH;
        const savedBash = process.env.ZMEM_BASH_PATH;
        process.env.PATH = stripGit(process.env.PATH || "");
        delete process.env.ZMEM_BASH_PATH;
        let resolved = null;
        try { resolved = launch.resolveShell(); } catch (e) { resolved = "THREW: " + e.message; }
        let spawnable = false;
        try {
            const probe = spawnSync(resolved, ["-c", "true"], { encoding: "utf8", timeout: 15000 });
            spawnable = !probe.error && probe.status === 0;
        } catch (e) { spawnable = false; }
        if (saved === undefined) delete process.env.PATH; else process.env.PATH = saved;
        if (savedBash === undefined) delete process.env.ZMEM_BASH_PATH;
        else process.env.ZMEM_BASH_PATH = savedBash;
        ok("#186: resolveShell resolves a spawnable bash with Git stripped from PATH",
            typeof resolved === "string" && resolved.length > 0
            && (process.platform === "win32" ? fs.existsSync(resolved) : resolved === "bash")
            && spawnable,
            JSON.stringify(resolved) + " spawnable=" + spawnable);
    }

    const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "zmem-186-verbs-"));
    const verbEnv = envWith({
        PATH: stripGit(process.env.PATH || ""),
        ZMEM_INJECT: "0",
        ZMEM_CAPTURE: "0",
        ZMEM_AUTO_RETAIN: "0",
        ZMEM_REFLECT: "0",
        ZMEM_NAMESPACE: "project:fixture-186",
        ZMEM_MODEL_AUTODOWNLOAD: "0",
        ZMEM_STORE: path.join(scratch, "store.sqlite"),
        ZMEM_DATA: path.join(scratch, "data"),
        ZMEM_MODELS_DIR: path.join(scratch, "missing-models"),
        CLAUDE_PLUGIN_ROOT: REPO,
    });
    fs.mkdirSync(verbEnv.ZMEM_DATA, { recursive: true });
    const payload = fs.readFileSync(inputPath);
    // Prime capture-failure's per-session prompt dedup (marker keyed by the
    // fixture's fixed session_id): its FIRST run emits the auto-capture
    // prompt by design, its second run emits {}. Priming keeps every verb's
    // compared output on the deterministic {} path the fixtures pin.
    spawnSync("node", [LAUNCHER, "capture-failure"], {
        input: payload, env: verbEnv, encoding: "buffer", timeout: 60000,
    });
    const NOT_RUN_SIGNATURES = [
        "No such file or directory",
        "cannot access",
        "command not found",
        "bad interpreter",
        "cannot execute binary file",
    ];
    try {
        for (const verb of VERBS) {
            const expected = fs.readFileSync(path.join(FIXDIR, verb + ".json"));
            const r = spawnSync("node", [LAUNCHER, verb], {
                input: payload, env: verbEnv, encoding: "buffer", timeout: 60000,
            });
            ok("#186: verb " + verb + " stdout fixture-equal",
                !r.error && Buffer.from(expected).equals(r.stdout),
                r.error ? String(r.error)
                    : JSON.stringify((r.stdout || Buffer.alloc(0)).toString("utf8").slice(0, 120)));
            let parsed = null;
            try { parsed = JSON.parse((r.stdout || Buffer.alloc(0)).toString("utf8").trim()); } catch (e) { /* */ }
            ok("#186: verb " + verb + " stdout is one JSON record",
                parsed !== null && typeof parsed === "object" && !Array.isArray(parsed),
                JSON.stringify(parsed));
            const stderrText = (r.stderr || Buffer.alloc(0)).toString("utf8");
            const sig = NOT_RUN_SIGNATURES.find((s) => stderrText.includes(s));
            ok("#186: verb " + verb + " stderr free of not-run signatures",
                sig === undefined, sig || "");
        }
    } finally {
        try { fs.rmSync(scratch, { recursive: true, force: true }); } catch (e) { /* */ }
    }
}

// resolveShell honors an existing ZMEM_BASH_PATH verbatim, ignores a
// nonexistent explicit path, and resolves non-empty when unset; toBashPath
// normalizes Windows drive/forward-slash/UNC/relative inputs to the
// hooks/<script>.sh form and leaves non-Windows absolute input unchanged.
function testResolveShellHonorsZmemBashPath() {
    console.log("\n[#186] resolveShell + toBashPath");
    eq("#186: exports resolveShell", typeof launch.resolveShell, "function");
    eq("#186: exports toBashPath", typeof launch.toBashPath, "function");
    if (typeof launch.resolveShell !== "function" || typeof launch.toBashPath !== "function") return;

    const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "zmem-186-shell-"));
    const savedBash = process.env.ZMEM_BASH_PATH;
    try {
        const real = path.join(scratch, "bash-exists.txt");
        fs.writeFileSync(real, "");
        process.env.ZMEM_BASH_PATH = real;
        eq("#186: existing ZMEM_BASH_PATH wins", launch.resolveShell(), real);

        const bogus = path.join(scratch, "no", "such", "bash");
        process.env.ZMEM_BASH_PATH = bogus;
        ok("#186: nonexistent ZMEM_BASH_PATH falls through",
            launch.resolveShell() !== bogus, launch.resolveShell());

        delete process.env.ZMEM_BASH_PATH;
        ok("#186: unset ZMEM_BASH_PATH resolves non-empty",
            typeof launch.resolveShell() === "string" && launch.resolveShell().length > 0,
            launch.resolveShell());
    } finally {
        if (savedBash === undefined) delete process.env.ZMEM_BASH_PATH;
        else process.env.ZMEM_BASH_PATH = savedBash;
        try { fs.rmSync(scratch, { recursive: true, force: true }); } catch (e) { /* */ }
    }

    if (process.platform === "win32") {
        const cases = [
            ["C:\\plugin\\hooks\\zmem-recall.sh", "hooks/zmem-recall.sh"],
            ["C:/plugin/hooks/zmem-recall.sh", "hooks/zmem-recall.sh"],
            ["hooks/zmem-recall.sh", "hooks/zmem-recall.sh"],
            ["\\\\server\\share\\hooks\\zmem-recall.sh", "hooks/zmem-recall.sh"],
            ["hooks\\zmem-recall.sh", "hooks/zmem-recall.sh"],
        ];
        for (const [inp, want] of cases) {
            let got = null;
            try { got = launch.toBashPath(inp); } catch (e) { got = "THREW: " + e.message; }
            eq("#186: toBashPath(" + JSON.stringify(inp) + ")", got, want);
        }
    } else {
        eq("#186: toBashPath POSIX passthrough",
            launch.toBashPath("/abs/plugin/hooks/zmem-recall.sh"),
            "/abs/plugin/hooks/zmem-recall.sh");
    }
}

testClaudeManifestUsesExecForm();
testClaudeVerbsRunWithoutGitOnPath();
testResolveShellHonorsZmemBashPath();

// --- issue #187: ZCode `process` executor entries ---------------------------

// Execute one manifest entry directly with spawnSync and NO shell: expand the
// ${ZCODE_PLUGIN_ROOT} placeholder the host would expand, then run
// `node <launcher> <verb>` with the entry's own args. This is the runtime
// shape a `type: "process"` entry hands to ZCode's process executor.
function runZcodeProcess(entry, payload, env) {
    const expandedArgs = entry.args.map((arg) =>
        arg.replace("${ZCODE_PLUGIN_ROOT}", env.ZCODE_PLUGIN_ROOT));
    return spawnSync(entry.command, expandedArgs, {
        input: payload, env, encoding: "utf8", timeout: 60000,
    });
}

// Load the seven nested entries from hooks/hooks.zcode.json (no duplicated
// event traversal in the test) and drive each one against the committed
// fixture pair. Every verb must exit 0 with stdout byte-identical to its
// expected fixture (`{}` + one LF), i.e. one JSON object, one newline, no
// sentinel or diagnostic text. Isolation env is pinned BEFORE any hook
// subprocess starts; the priming spawn keeps capture-failure's first-run
// auto-capture prompt off the compared path (per-session marker, same
// pattern as the #186 Claude leg), and ZMEM_REFLECT=0 keeps reflect's
// empty-store prompt off it too (hooks/zmem-reflect.sh kill switch).
function testZcodeProcessEntriesRunFixtureContract() {
    console.log("\n[#187] ZCode process entries — manifest-driven fixture contract");
    const manifestPath = path.join(REPO, "hooks", "hooks.zcode.json");
    const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
    const entries = [];
    for (const [event, groups] of Object.entries(manifest.hooks || {})) {
        for (const group of groups) {
            for (const hook of group.hooks || []) {
                entries.push({ event, hook });
            }
        }
    }
    eq("#187: manifest nested entry count", entries.length, 9);

    const FIXDIR = path.join(REPO, "tests", "fixtures", "launcher");
    const inputPath = path.join(FIXDIR, "zcode-input.json");
    const payload = fs.readFileSync(inputPath);
    // The fixture MUST round-trip as JSON: the launcher fail-opens to meta={}
    // on unparseable input, which would silently turn every leg below into a
    // vacuous pass (review finding F-001, PR #211 round 2).
    const fixtureMeta = JSON.parse(payload.toString("utf8"));
    ok("#187: input fixture round-trips as JSON with the pinned session id",
        fixtureMeta && fixtureMeta.session_id === "00000000-0000-4000-8000-000000000187",
        JSON.stringify(fixtureMeta).slice(0, 120));

    const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "zmem-187-verbs-"));
    const projectDir = fs.mkdtempSync(path.join(os.tmpdir(), "zmem-187-project-"));
    const verbEnv = envWith({
        ZMEM_STORE: path.join(scratch, "store.sqlite"),
        ZMEM_DATA: scratch,
        ZMEM_MODELS_DIR: path.join(scratch, "missing-models"),
        ZMEM_MODEL_AUTODOWNLOAD: "0",
        ZMEM_HOST: "zcode",
        // buildCanonicalEnv OVERWRITES ZMEM_NAMESPACE via resolveNamespace()
        // for every hook in NEEDS_NAMESPACE (hooks/zmem-launch.js NEEDS_
        // NAMESPACE set), so this pin documents the issue's env contract;
        // the hooks under test actually run with resolveNamespace()'s value
        // for ZCODE_PROJECT_DIR. Do not add namespace-dependent assertions.
        ZMEM_NAMESPACE: "project:fixture-187",
        ZMEM_INJECT: "0",
        ZMEM_CAPTURE: "0",
        ZMEM_AUTO_RETAIN: "0",
        ZMEM_REFLECT: "0",
        ZCODE_PLUGIN_ROOT: REPO,
        ZCODE_PROJECT_DIR: projectDir,
    });
    try {
        // Capture is disabled for the fixture contract. Even a priming run
        // must remain state-free and return the deterministic empty envelope.
        const primeEntry = entries.find((e) => e.hook.args && e.hook.args[1] === "capture-failure");
        runZcodeProcess(primeEntry.hook, payload, verbEnv);
        ok("#187: disabled capture writes no prompt marker",
            !fs.readdirSync(scratch).some((name) => name.startsWith(".capture-prompted-")),
            "unexpected marker under " + scratch);

        for (const { event, hook } of entries) {
            const verb = hook.args[1];
            const expectedPath = path.join(FIXDIR, "zcode-" + verb + "-expected.json");
            const expected = fs.readFileSync(expectedPath).toString("utf8");
            const r = runZcodeProcess(hook, payload, verbEnv);
            // Node's spawnSync leaves `error` UNDEFINED on a successful spawn
            // (null is never produced), so the no-spawn-error assertion is the
            // loose == null (covers both).
            ok("#187: " + verb + " (" + event + ") exits 0 with no spawn error",
                r.status === 0 && r.error == null,
                "status=" + r.status + " error=" + String(r.error));
            ok("#187: " + verb + " stdout fixture-byte-equal",
                r.stdout === expected,
                JSON.stringify((r.stdout || "").slice(0, 120)));
            ok("#187: " + verb + " final stdout byte is one newline",
                (r.stdout || "").slice(-1) === "\n",
                JSON.stringify((r.stdout || "").slice(-3)));
            let parsed = null;
            try { parsed = JSON.parse(r.stdout.slice(0, -1)); } catch (e) { /* */ }
            ok("#187: " + verb + " stdout is one JSON object",
                parsed !== null && typeof parsed === "object" && !Array.isArray(parsed),
                JSON.stringify(parsed));
            ok("#187: " + verb + " stdout free of sentinel/diagnostic text",
                !r.stdout.includes("<<<ZMEM_") && !r.stdout.includes("zmem:"),
                JSON.stringify((r.stdout || "").slice(0, 120)));
        }

        // Invalid-budget leg: an operator-set non-numeric budget must keep the
        // fail-open stdout contract AND warn exactly once on stderr.
        const budgetEnv = envWith({
            ZMEM_STORE: path.join(scratch, "store.sqlite"),
            ZMEM_DATA: scratch,
            ZMEM_MODELS_DIR: path.join(scratch, "missing-models"),
            ZMEM_MODEL_AUTODOWNLOAD: "0",
            ZMEM_HOST: "zcode",
            ZMEM_NAMESPACE: "project:fixture-187",
            ZMEM_INJECT: "0",
            ZMEM_CAPTURE: "0",
            ZMEM_AUTO_RETAIN: "0",
            ZMEM_REFLECT: "0",
            ZCODE_PLUGIN_ROOT: REPO,
            ZCODE_PROJECT_DIR: projectDir,
            ZMEM_CTX_BUDGET: "abc",
        });
        const recallEntry = entries.find((e) => e.hook.args && e.hook.args[1] === "recall");
        const expectedRecall = fs.readFileSync(
            path.join(FIXDIR, "zcode-recall-expected.json")).toString("utf8");
        const rb = runZcodeProcess(recallEntry.hook, payload, budgetEnv);
        ok("#187: invalid-budget leg exits 0 with no spawn error",
            rb.status === 0 && rb.error == null,
            "status=" + rb.status + " error=" + String(rb.error));
        ok("#187: invalid-budget stdout byte-identical",
            rb.stdout === expectedRecall,
            JSON.stringify((rb.stdout || "").slice(0, 120)));
        eq("#187: invalid-budget stderr is exactly the warning line",
            rb.stderr,
            "zmem: invalid ZMEM_CTX_BUDGET=\"abc\" (must be a positive integer); "
            + "using default 9000\n");
    } finally {
        try { fs.rmSync(scratch, { recursive: true, force: true }); } catch (e) { /* */ }
        try { fs.rmSync(projectDir, { recursive: true, force: true }); } catch (e) { /* */ }
    }
}

testZcodeProcessEntriesRunFixtureContract();

// --- issue #66: OpenCode host detection, root precedence, canonical env -----
// detectHost()/getPluginRoot() read process.env directly, so these unit legs
// pin and restore the detection vars the same way test_codex_adapter.js's
// withProcessEnv does (the helper is local: test_launcher.js never had one).
function withProcessEnv(overrides, fn) {
    const saved = new Map();
    for (const key of Object.keys(overrides)) {
        saved.set(key, Object.prototype.hasOwnProperty.call(process.env, key) ? process.env[key] : undefined);
        if (overrides[key] === undefined) delete process.env[key];
        else process.env[key] = overrides[key];
    }
    try {
        return fn();
    } finally {
        for (const [key, value] of saved.entries()) {
            if (value === undefined) delete process.env[key];
            else process.env[key] = value;
        }
    }
}

function testDetectHostOpenCode() {
    const OCROOT = path.join(TMP, "oc-plugin-root");
    // ONLY OPENCODE_PLUGIN_ROOT set (every other detection var cleared) —
    // the ambient box env must never leak a competing marker in.
    eq("detectHost(opencode): OPENCODE_PLUGIN_ROOT alone → opencode",
        withProcessEnv({
            ZMEM_HOST: undefined, OPENCODE_PLUGIN_ROOT: OCROOT,
            PLUGIN_ROOT: undefined, PLUGIN_DATA: undefined,
            CLAUDE_PLUGIN_ROOT: undefined, ZCODE_PLUGIN_ROOT: undefined,
        }, () => launch.detectHost()),
        "opencode");
    // Explicit ZMEM_HOST stays the top precedence, as on every host.
    eq("detectHost(opencode): explicit ZMEM_HOST wins over OPENCODE_PLUGIN_ROOT",
        withProcessEnv({ ZMEM_HOST: "claude", OPENCODE_PLUGIN_ROOT: OCROOT },
            () => launch.detectHost()),
        "claude");
    // OPENCODE_PLUGIN_ROOT is FIRST in getPluginRoot()'s resolution list.
    eq("getPluginRoot(opencode): OPENCODE_PLUGIN_ROOT resolved ahead of every other root",
        withProcessEnv({
            OPENCODE_PLUGIN_ROOT: OCROOT,
            PLUGIN_ROOT: path.join(TMP, "codex-root"),
            CLAUDE_PLUGIN_ROOT: path.join(TMP, "claude-root"),
            ZCODE_PLUGIN_ROOT: path.join(TMP, "zcode-root"),
        }, () => launch.getPluginRoot()),
        OCROOT);
}

function testDetectHostRegression() {
    // The pre-#66 branches, unchanged, plus the new precedence slot.
    const base = {
        ZMEM_HOST: undefined, OPENCODE_PLUGIN_ROOT: undefined,
        PLUGIN_ROOT: undefined, PLUGIN_DATA: undefined,
        CLAUDE_PLUGIN_ROOT: undefined, ZCODE_PLUGIN_ROOT: undefined,
    };
    eq("detectHost regression: PLUGIN_ROOT → codex",
        withProcessEnv({ ...base, PLUGIN_ROOT: REPO }, () => launch.detectHost()), "codex");
    eq("detectHost regression: PLUGIN_DATA → codex",
        withProcessEnv({ ...base, PLUGIN_DATA: path.join(TMP, "codex-data") },
            () => launch.detectHost()),
        "codex");
    eq("detectHost regression: CLAUDE_PLUGIN_ROOT → claude",
        withProcessEnv({ ...base, CLAUDE_PLUGIN_ROOT: REPO }, () => launch.detectHost()), "claude");
    eq("detectHost regression: ZCODE_PLUGIN_ROOT → zcode",
        withProcessEnv({ ...base, ZCODE_PLUGIN_ROOT: REPO }, () => launch.detectHost()), "zcode");
    eq("detectHost regression: bare env → zcode fallback",
        withProcessEnv(base, () => launch.detectHost()), "zcode");
    // The #66 precedence: OpenCode's marker outranks Codex's when both are set
    // (an OpenCode session embedding a Codex-style PLUGIN_ROOT must not be
    // misattributed).
    eq("detectHost regression: OPENCODE_PLUGIN_ROOT beats PLUGIN_ROOT",
        withProcessEnv({
            ...base,
            OPENCODE_PLUGIN_ROOT: path.join(TMP, "oc-root"), PLUGIN_ROOT: REPO,
        }, () => launch.detectHost()),
        "opencode");
}

function testBuildCanonicalEnvOpenCode() {
    // "envdump" is the file's perf-skip hookName (see [11]) so no python
    // namespace subprocess runs here. Every process.env input
    // buildCanonicalEnv copies is cleared so the meta object is the sole
    // source under test.
    withProcessEnv({
        ZMEM_DATA: undefined, ZMEM_SKILLS_DIRS: undefined,
        CLAUDE_SESSION_ID: undefined, CLAUDE_PLUGIN_OPTION_STOREDIRECTORY: undefined,
    }, () => {
        const meta = {
            storeDirectory: "/tmp/oc-store",
            worktree: "/tmp/oc-wt",
            session_id: "sess-oc-1",
        };
        const env = launch.buildCanonicalEnv("opencode", meta, "envdump");
        eq("buildCanonicalEnv(opencode): ZMEM_HOST", env.ZMEM_HOST, "opencode");
        eq("buildCanonicalEnv(opencode): ZMEM_TIER0 is native", env.ZMEM_TIER0, "native");
        eq("buildCanonicalEnv(opencode): meta.storeDirectory feeds ZMEM_DATA",
            env.ZMEM_DATA, "/tmp/oc-store");
        eq("buildCanonicalEnv(opencode): meta.session_id feeds ZMEM_SESSION",
            env.ZMEM_SESSION, "sess-oc-1");

        // Explicit env still beats the adapter-supplied storeDirectory.
        const explicit = path.join(TMP, "oc-explicit-store");
        process.env.ZMEM_DATA = explicit;
        eq("buildCanonicalEnv(opencode): explicit ZMEM_DATA overrides meta.storeDirectory",
            launch.buildCanonicalEnv("opencode", meta, "envdump").ZMEM_DATA, explicit);
        delete process.env.ZMEM_DATA;

        // The adapter may send "~/..." — expanded, never passed literally.
        eq("buildCanonicalEnv(opencode): leading ~ in storeDirectory is expanded",
            launch.buildCanonicalEnv("opencode", { storeDirectory: "~/oc" }, "envdump").ZMEM_DATA,
            path.join(os.homedir(), "oc"));

        // No storeDirectory → the box-wide ~/.zmem default.
        eq("buildCanonicalEnv(opencode): no storeDirectory → ~/.zmem default",
            launch.buildCanonicalEnv("opencode", { worktree: "/tmp/oc-wt" }, "envdump").ZMEM_DATA,
            path.join(os.homedir(), ".zmem"));

        // Issue #66 four-directory skills default, box-wide for ALL hosts,
        // ~/.config/opencode/skills LAST (the ordered contract shared with
        // host.py's resolve_skills_dirs).
        const dirs = launch.buildCanonicalEnv("opencode", {}, "envdump")
            .ZMEM_SKILLS_DIRS.split(path.delimiter);
        eq("buildCanonicalEnv(opencode): default skills dirs list all four", dirs.length, 4);
        eq("buildCanonicalEnv(opencode): ~/.codex/skills first",
            dirs[0], path.join(os.homedir(), ".codex", "skills"));
        eq("buildCanonicalEnv(opencode): ~/.claude/skills second",
            dirs[1], path.join(os.homedir(), ".claude", "skills"));
        eq("buildCanonicalEnv(opencode): ~/.zcode/skills third",
            dirs[2], path.join(os.homedir(), ".zcode", "skills"));
        eq("buildCanonicalEnv(opencode): ~/.config/opencode/skills last",
            dirs[3], path.join(os.homedir(), ".config", "opencode", "skills"));
    });
}

console.log("\n[#66] OpenCode host detection, root precedence, and canonical env");
testDetectHostOpenCode();
testDetectHostRegression();
testBuildCanonicalEnvOpenCode();

// --- cleanup + report ------------------------------------------------------
try { fs.rmSync(TMP, { recursive: true, force: true }); } catch (e) { /* */ }

console.log(`\n${passed} passed, ${failed} failed`);
if (failed > 0) {
    console.log("FAILURES:\n  " + failures.join("\n  "));
    process.exit(1);
}
process.exit(0);
