// ZMem native OpenCode adapter — plugin entry (issue #66).
//
// Runtime wiring uses the LIVE @opencode-ai/plugin hook surface
// (experimental.chat.system.transform, experimental.session.compacting,
// event, and tool registration via the exported tool() helper). The
// historical probe fixtures under tests/fixtures/opencode/ pin the
// SELECTION mechanism (probe-v1 selected / probe-v2 rejected) with the
// 2026-09-10 probe vocabulary; this module maps that selection onto the
// current SDK names so every registered hook is invokable by the real
// host (no dead registrations).
//
// Store boundary: every store READ and WRITE goes through ONE python
// subprocess per injection — skills/memory/scripts/opencode_bridge.py — which
// owns the #158 selector call. The single exception is the session-identity
// registration at zmem_session_start (registerSession): a storeless sidecar
// append (one registry line, no SQLite, no selection) the bridge has no
// operation for. This module never imports storelib, opens SQLite, reads the
// delivery ledger, or writes the correction queue.
//
// Fail-open everywhere: a bridge failure answers the empty envelope and
// never throws into OpenCode. An unknown-session drive (no callback
// sessionID, no buffered event session) skips the bridge entirely and
// answers the empty envelope WITHOUT a delivery-ledger entry — sessions
// must never share an injection identity (plan F2).

import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { noteSessionRegistrationFailure } from "./diagnostics.mjs";
import { pathToFileURL } from "node:url";
import { tool } from "@opencode-ai/plugin";
import { z } from "zod";

const PLUGIN_DIR = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.dirname(PLUGIN_DIR);
const PLUGIN_VERSION = readPluginVersion();
const BRIDGE = path.join(REPO_ROOT, "skills", "memory", "scripts",
                         "opencode_bridge.py");
// The session-register verb is a storeless sidecar (one registry line, no
// SQLite), so it never rides the injection bridge; this plugin spawns it
// directly (see registerSession).
const STORE = path.join(REPO_ROOT, "skills", "memory", "scripts", "store.py");
// Hosts may pin the interpreter explicitly (the fleet live proof uses the
// same supported Python as the hub).  Keep the platform fallback for normal
// standalone installs that do not configure one.
const PYTHON = process.env.ZMEM_PYTHON
  || (process.platform === "win32" ? "python" : "python3");

function readPluginVersion() {
  try {
    return String(JSON.parse(fs.readFileSync(
      path.join(PLUGIN_DIR, "package.json"), "utf-8")).version || "unknown");
  } catch {
    return "unknown";
  }
}

// Pending-event buffer: the event observer stores at most this many events
// per session (oldest dropped) and the next system transform drains them
// exactly once (issue #66 design step 4).
export const OPENCODE_PENDING_EVENT_CAP = 32;

const ENVELOPE_REQUIRED_KEYS = ["results", "count", "omitted", "reason",
  "excluded", "candidate_ids", "tokens_used", "tokens_budget",
  "budget_dropped", "budget_admission", "budget_truncated",
  "budget_dropped_protected", "arms", "rendered"];

// (The stream-aware UTF-8 decoder for pipe chunks lives INSIDE callBridge
// since the round-2 review: per-chunk toString("utf-8") corrupts a multibyte
// codepoint split across chunk boundaries, and a module-level singleton
// would share stream state across concurrent bridge calls.)

const EMPTY_ENVELOPE_REASON = "bridge-error";

function emptyEnvelope(budget = 1500, reason = EMPTY_ENVELOPE_REASON) {
  const env = {
    results: [], count: 0, omitted: 0, reason, excluded: [],
    candidate_ids: [], tokens_used: 0, tokens_budget: budget,
    budget_dropped: 0, budget_admission: 0, budget_truncated: 0,
    budget_dropped_protected: 0, arms: {}, rendered: "",
  };
  return env;
}

function isEnvelope(value) {
  return value !== null && typeof value === "object"
    && ENVELOPE_REQUIRED_KEYS.every((k) => k in value);
}

// --- Canonical env (issue #66 design step 3) --------------------------------

// `skills` of a Claude Code moved with CLAUDE_CONFIG_DIR, or null when that
// adds nothing: blank, not a directory, the same directory as ~/.claude, or
// already listed. Follows host.py resolve_skills_dirs(), except that a
// `~user` value is not supported here: Node cannot look up another home.
function relocatedClaudeSkills(home, listed) {
  let root = (process.env.CLAUDE_CONFIG_DIR || "").trim();
  if (!root) return null;
  if (root.startsWith("~")) {
    if (root !== "~" && !root.startsWith("~/") && !root.startsWith(`~${path.sep}`)) return null;
    root = path.join(home, root.slice(1));
  }
  root = path.resolve(root);
  // The list is one delimited string: such a path would become two.
  if (root.includes(path.delimiter)) return null;
  let info;
  try {
    info = fs.statSync(root, { bigint: true });
  } catch {
    return null;
  }
  if (!info.isDirectory()) return null;
  try {
    const standard = fs.statSync(path.join(home, ".claude"), { bigint: true });
    if (standard.dev === info.dev && standard.ino === info.ino) return null;
  } catch {
    // no default directory to be the same as
  }
  const skills = path.join(root, "skills");
  const key = (dir) => path.resolve(dir).toLowerCase();
  return listed.some((dir) => key(dir) === key(skills)) ? null : skills;
}

export function buildOpenCodeEnv(input) {
  const storeDirectory = (input && input.storeDirectory)
    || path.join(homeDir(), ".zmem");
  const worktree = (input && input.worktree) || "";
  const sessionId = (input && input.sessionId) || "";
  const dataDir = expandHome(storeDirectory);
  const delimiter = path.delimiter;
  const home = homeDir();
  const skillsDirs = [
    path.join(home, ".codex", "skills"),
    path.join(home, ".claude", "skills"),
    path.join(home, ".zcode", "skills"),
    path.join(home, ".config", "opencode", "skills"),
  ];
  const relocatedSkills = relocatedClaudeSkills(home, skillsDirs);
  if (relocatedSkills) skillsDirs.splice(2, 0, relocatedSkills);
  return {
    ZMEM_HOST: "opencode",
    ZMEM_TIER0: "native",
    ZMEM_DATA: dataDir,
    ZMEM_PROJECT: worktree,
    ZMEM_SESSION: sessionId,
    ZMEM_NAMESPACE: process.env.ZMEM_NAMESPACE || "",
    ZMEM_OPENCODE_TRANSCRIPTS:
      process.env.ZMEM_OPENCODE_TRANSCRIPTS
      || path.join(dataDir, "transcripts", "opencode"),
    ZMEM_SKILLS_DIRS: process.env.ZMEM_SKILLS_DIRS || skillsDirs.join(delimiter),
  };
}

function homeDir() {
  return process.env.USERPROFILE || process.env.HOME || "";
}

function expandHome(p) {
  if (!p) return p;
  if (p === "~") return homeDir();
  if (p.startsWith("~/") || p.startsWith("~\\")) {
    return path.join(homeDir(), p.slice(2));
  }
  return p;
}

const POSTGRES_UNSUPPORTED_NOTICE = "ZMem adds no memory to conversation "
  + "requests: the hub uses PostgreSQL and requires a delivery acknowledgment "
  + "that the OpenCode adapter does not support "
  + "(postgres-reservation-required).";
const NOTICE_LINE_MAX = 3; // user turns with no reply to judge them by
const NOTICE_TOTAL_MAX = 10; // user turns per session, whatever happens
const CONTINUING_FINISH = new Set(["tool-calls", "unknown"]);
// Archived tool output is cut to its start and end. Full outputs can push a
// session file past the miner's 8 MB limit, which skips the whole file.
const ARCHIVE_TOOL_TEXT_MAX = 4000;
const AUXILIARY_AGENTS = new Set(["title", "summary", "compaction"]);
// Held memory (issue #618): at most this many sessions and bytes of text.
const TURN_SESSIONS_MAX = 256;
const TURN_BYTES_MAX = 4 * 1024 * 1024;
// An empty answer can hide a failure (the transport reports some failures as
// "empty-pool"), so a turn asks once more. After that the empty answer stands:
// a dead hub must not delay every model call of a long turn.
const TURN_ATTEMPTS = 2;

// --- Injection bridge (ONE python subprocess per request) --------------------
//
// Bounds (review R2/R3/R30/F-004/F-005): the spawn carries a hard 30s
// timeout with kill + empty-envelope fallback (deepseek precedent), the
// stdin stream carries an error listener (a child that exits before the
// write flushes would otherwise crash the host process), and stderr is
// drained and surfaced on abnormal exits.

const BRIDGE_TIMEOUT_MS = 30000;
// A bridge response is a small JSON envelope or a structured write receipt.
// Never let a broken/malicious child turn its stdout pipe into unbounded host
// memory; capture content itself is capped server-side well below this limit.
const BRIDGE_MAX_STDOUT_BYTES = 1024 * 1024;

function emptyCaptureResult(reason = "bridge-error") {
  return { ok: false, reason };
}

function bridgeFallback(request, reason) {
  return request && request.operation === "capture"
    ? emptyCaptureResult(reason)
    : emptyEnvelope(request && request.budget_tokens || 1500, reason);
}

function isCaptureResult(value) {
  return value !== null && typeof value === "object"
    && typeof value.ok === "boolean";
}

async function callBridge(request, spawnEnv, signal) {
  return await new Promise((resolve) => {
    const child = spawn(PYTHON, [BRIDGE], {
      stdio: ["pipe", "pipe", "pipe"],
      env: spawnEnv,
    });
    // Per-call decoder (review round-2 F3): concurrent callBridge calls
    // must not share TextDecoder stream state; a module-level singleton
    // would corrupt interleaved multi-byte output. TextDecoder(stream)
    // instead of per-chunk toString: a multibyte codepoint split across
    // pipe chunks would decode as U+FFFD pairs.
    const decoder = new TextDecoder("utf-8");
    let out = "";
    let stdoutBytes = 0;
    let errTail = "";
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (signal) signal.removeEventListener("abort", onAbort);
      resolve(value);
    };
    const timer = setTimeout(() => {
      try { child.kill(); } catch { /* already gone */ }
      finish(bridgeFallback(request, "bridge-timeout"));
    }, BRIDGE_TIMEOUT_MS);
    const onAbort = () => {
      try { child.kill(); } catch { /* already gone */ }
      finish(bridgeFallback(request, "turn-ended"));
    };
    if (signal) signal.addEventListener("abort", onAbort);
    child.stdout.on("data", (chunk) => {
      stdoutBytes += chunk.length;
      if (stdoutBytes > BRIDGE_MAX_STDOUT_BYTES) {
        try { child.kill(); } catch { /* already gone */ }
        finish(bridgeFallback(request, "bridge-output-too-large"));
        return;
      }
      out += decoder.decode(chunk, { stream: true });
    });
    child.stderr.on("data", (chunk) => {
      errTail = (errTail + chunk.toString("utf-8")).slice(-800);
    });
    // A child that exits before the stdin write flushes emits an error on
    // the stdin stream; without this listener it is an uncaughtException
    // (host crash). Drain and let the close/error arms settle the promise.
    child.stdin.on("error", () => {});
    child.on("error", (exc) => {
      try {
        process.stderr.write("[zmem-opencode] bridge spawn failed: "
          + String(exc && exc.message || exc) + "\n");
      } catch { /* best-effort */ }
      finish(bridgeFallback(request, "bridge-error"));
    });
    child.on("close", (code) => {
      // decode() with NO options flushes the trailing partial codepoint
      // (a {stream:true} empty decode would wedge stale bytes in the
      // decoder for the next call — review round-2 F3).
      out += decoder.decode();
      try {
        const parsed = JSON.parse(out);
        if (request && request.operation === "capture" && isCaptureResult(parsed)) {
          finish(parsed);
        } else if ((!request || request.operation !== "capture") && isEnvelope(parsed)) {
          if (!Array.isArray(parsed.excluded)) parsed.excluded = [];
          finish(parsed);
        } else {
          finish(bridgeFallback(request, "bridge-invalid-response"));
        }
      } catch {
        if (errTail.trim()) {
          try {
            process.stderr.write("[zmem-opencode] bridge stderr (tail): "
              + errTail.trim() + "\n");
          } catch { /* best-effort */ }
        }
        finish(bridgeFallback(request, "bridge-error"));
      }
    });
    child.stdin.write(JSON.stringify(request), "utf-8");
    child.stdin.end();
  });
}

export async function runInjection(request, spawnEnv, signal) {
  const req = request || {};
  if (!req.session_id) {
    // Unknown session: fail open WITHOUT a ledger entry (plan F2) — no
    // bridge call, no shared injection identity.
    return emptyEnvelope(req.budget_tokens || 1500, "no-session");
  }
  return await callBridge(req, spawnEnv || process.env, signal);
}

// Session identity registration (FC-1): the closeout gate verifies an id
// against the local session registry, so ONLY the host-observed session id
// may be written here — a model-supplied session_id override must never
// decide what the gate trusts. Fire-and-forget and fail-open: registration
// must never delay or break session-start injection.
const IDENTITY_WRITE_TIMEOUT_MS = 10000;
// One identity record per session, not one per prompt: the transform hook
// fires on every chat request, so a second write for the same id would grow
// the registry without adding a verifiable fact.
const registeredSessionIds = new Set();
// A persistently broken environment must not spawn python on every chat
// request: after this many failed attempts the id stays latched.
const REGISTRATION_FAILURE_CAP = 3;
const registrationFailures = new Map();

function registerSession(sessionId, spawnEnv) {
  if (!sessionId || registeredSessionIds.has(sessionId)) return;
  registeredSessionIds.add(sessionId);
  try {
    const child = spawn(PYTHON, [STORE, "session-register",
      "--session-id", sessionId, "--host", "opencode"], {
      // stdout is read so the latch below can key on the verb's own
      // `registered` answer: it answers rc 0 even when the write fails, so
      // the exit status alone would latch a session that never registered.
      stdio: ["ignore", "pipe", "ignore"],
      env: spawnEnv,
      windowsHide: true,
    });
    let stdout = "";
    if (child.stdout) {
      child.stdout.setEncoding("utf8");
      child.stdout.on("data", (chunk) => {
        if (stdout.length < 4096) stdout += chunk;
      });
      // child.unref() does not unref a piped stdio handle, so a slow
      // writer could still hold the host open until the deadline.
      if (typeof child.stdout.unref === "function") child.stdout.unref();
    }
    // A child that dies (missing interpreter, refused write) is silent by
    // design; without this listener an ENOENT becomes an uncaughtException.
    // The write is bounded and decoupled: an identity sidecar must never pin
    // the host process or outlive it (the sibling fire-and-forget writers
    // reap a deadline too), while stdio stays ignored so injection is never
    // delayed or broken.
    const deadline = setTimeout(() => {
      try { child.kill(); } catch { /* fail-open */ }
    }, IDENTITY_WRITE_TIMEOUT_MS);
    if (typeof deadline.unref === "function") deadline.unref();
    // A failed write must not latch the dedupe: drop the id so a later
    // host hook can retry it, otherwise one transient failure suppresses
    // every later attempt for the session.
    let noted = false;
    const noteOnce = (detail) => {
      if (noted) return;
      noted = true;
      const count = (registrationFailures.get(sessionId) || 0) + 1;
      registrationFailures.set(sessionId, count);
      if (count <= REGISTRATION_FAILURE_CAP) {
        noteSessionRegistrationFailure(sessionId, detail);
      }
      // Stop retrying after the cap; a later success clears the count.
      if (count < REGISTRATION_FAILURE_CAP) {
        registeredSessionIds.delete(sessionId);
      }
    };
    child.on("error", () => {
      clearTimeout(deadline);
      noteOnce("spawn-error");
    });
    // `close` fires after the stdio streams drain; `exit` can fire first,
    // which would read an empty receipt and un-latch a good write.
    child.on("close", (code) => {
      clearTimeout(deadline);
      let written = false;
      try {
        written = JSON.parse(stdout.trim()).registered === true;
      } catch { written = false; }
      if (code !== 0 || !written) {
        noteOnce("code=" + String(code) + " registered=" + String(written));
      } else {
        registrationFailures.delete(sessionId);
      }
      // Bound the latch: a long-lived host handles many sessions.
      if (registeredSessionIds.size > 512) registeredSessionIds.clear();
    });
    if (typeof child.unref === "function") child.unref();
  } catch { /* fail-open */ }
}

// OpenCode 1.18.3 spreads runtime toolCtx into plugin execute ctx;
// the pinned source traces toolCtx.callID:
// https://github.com/anomalyco/opencode/blob/v1.18.3/packages/opencode/src/tool/registry.ts#L130-L163
export const CAPTURE_IDENTITY_TIMEOUT_MS = 1000;
export const CAPTURE_IDENTITY_MAX_RESPONSE_BYTES = 1024 * 1024;
const MAX_CAPTURE_ID_PART_BYTES = 512;
const MAX_UUID7_TIMESTAMP_MS = 0xffffffffffff;

function captureContextParts(context) {
  const parts = [context && context.sessionID, context && context.messageID,
    context && context.callID];
  if (parts.some((value) => typeof value !== "string" || !value
      || value.trim() !== value
      || Buffer.byteLength(value, "utf-8") > MAX_CAPTURE_ID_PART_BYTES)) {
    return null;
  }
  return parts;
}

export function captureOperationId(context, sourceCreatedMs) {
  const parts = captureContextParts(context);
  if (!parts || !Number.isSafeInteger(sourceCreatedMs)
      || sourceCreatedMs < 0 || sourceCreatedMs > MAX_UUID7_TIMESTAMP_MS) return "";
  const identity = JSON.stringify(["zmem-opencode-capture-v1", ...parts]);
  const bytes = createHash("sha256").update(identity, "utf-8").digest();
  let timestamp = BigInt(sourceCreatedMs);
  for (let i = 5; i >= 0; i--) {
    bytes[i] = Number(timestamp & 0xffn);
    timestamp >>= 8n;
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x70;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = bytes.toString("hex");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16),
    hex.slice(16, 20), hex.slice(20, 32)].join("-");
}

function fleetConfigured(env) {
  const explicit = String((env && env.ZMEM_HERMES_MODE) || "").trim();
  if (explicit === "mcp") return true;
  if (explicit) return false; // local or invalid mode takes precedence over URLs
  return !!(String((env && env.ZMEM_MCP_URL) || "").trim()
    || String((env && env.ZMEM_REMOTE_URL) || "").trim());
}

// For the OpenCode log: what this process runs, which the files on disk do not
// prove. It checks only the configuration: that a local store exists is for the
// doctor to say. Not awaited: the server can wait for this plugin.
function reportLoaded(client, env) {
  const app = client && client.app;
  if (!app || typeof app.log !== "function") return;
  const explicit = String(env.ZMEM_HERMES_MODE || "").trim();
  const transport = fleetConfigured(env) ? "mcp"
    : !explicit || explicit === "local" ? "local" : "unavailable";
  try {
    Promise.resolve(app.log({ body: { service: "zmem", level: "info",
      message: "ZMem " + PLUGIN_VERSION + " loaded, configured transport: "
        + transport + " (store.py doctor checks it)",
    } })).catch(() => {});
  } catch { /* fail-open */ }
}

function boundedIdentityFetch(client) {
  const sdkClient = client && client.session && client.session._client;
  if (!sdkClient || typeof sdkClient.getConfig !== "function") {
    throw new Error("OpenCode SDK fetch config unavailable");
  }
  const config = sdkClient.getConfig();
  const underlyingFetch = config && (config.fetch || globalThis.fetch);
  if (typeof underlyingFetch !== "function") {
    throw new Error("OpenCode SDK fetch unavailable");
  }
  return async (request, init) => {
    const response = await underlyingFetch(request, init);
    const contentLength = Number(response.headers && response.headers.get("content-length"));
    const cancelBody = () => {
      if (!response.body) return;
      try {
        const pendingCancel = response.body.cancel();
        if (pendingCancel && typeof pendingCancel.catch === "function") {
          pendingCancel.catch(() => {});
        }
      } catch { /* bounded refusal */ }
    };
    if (Number.isFinite(contentLength)
        && contentLength > CAPTURE_IDENTITY_MAX_RESPONSE_BYTES) {
      cancelBody();
      throw new RangeError("OpenCode source response exceeds byte limit");
    }
    const bodylessStatus = [204, 205, 304].includes(response.status);
    if (!response.body) return response;
    if (bodylessStatus) {
      cancelBody();
      throw new TypeError("OpenCode bodyless response had a body");
    }
    let totalBytes = 0;
    const limitedBody = response.body.pipeThrough(new TransformStream({
      transform(chunk, controller) {
        if (!(chunk instanceof Uint8Array)) {
          throw new TypeError("OpenCode response chunk was not bytes");
        }
        totalBytes += chunk.byteLength;
        if (totalBytes > CAPTURE_IDENTITY_MAX_RESPONSE_BYTES) {
          throw new RangeError("OpenCode source response exceeds byte limit");
        }
        controller.enqueue(chunk);
      },
    }));
    return new Response(limitedBody, {
      status: response.status,
      statusText: response.statusText,
      headers: response.headers,
    });
  };
}

export async function resolveCaptureIdentity(context, client, env = process.env) {
  if (fleetConfigured(env)) return {};
  const parts = captureContextParts(context);
  if (!parts) return {}; // older/partial hosts retain unkeyed behavior
  try {
    if (!client || !client.session || typeof client.session.message !== "function") {
      return { capture_identity_unavailable: true };
    }
    const response = await client.session.message({
      path: { id: parts[0], messageID: parts[1] },
      signal: AbortSignal.timeout(CAPTURE_IDENTITY_TIMEOUT_MS),
      fetch: boundedIdentityFetch(client),
    });
    const info = response && response.data && response.data.info;
    const created = info && info.time && info.time.created;
    if (!info || info.id !== parts[1] || info.sessionID !== parts[0]
        || !Number.isSafeInteger(created) || created < 0
        || created > MAX_UUID7_TIMESTAMP_MS) {
      return { capture_identity_unavailable: true };
    }
    let captureOpId;
    try { captureOpId = captureOperationId(context, created); }
    catch { captureOpId = ""; }
    if (!captureOpId) return { capture_identity_unavailable: true };
    return { capture_op_id: captureOpId,
      capture_source_ts: new Date(created).toISOString() };
  } catch {
    return { capture_identity_unavailable: true };
  }
}

export async function runCapture(request, spawnEnv) {
  const req = request || {};
  if (!req.session_id) {
    // Writes, like injection, must not use an anonymous shared identity.
    return emptyCaptureResult("no-session");
  }
  return await callBridge({ ...req, operation: "capture" },
    spawnEnv || process.env);
}

// --- Pending event queue -----------------------------------------------------

const pending = new Map(); // sessionId -> array of events (cap per session)

export function drainPending(sessionId) {
  const drained = pending.get(sessionId) || [];
  pending.delete(sessionId);
  return drained;
}

function bufferEvent(sessionId, event) {
  if (!sessionId) return;
  const queue = pending.get(sessionId) || [];
  queue.push(event);
  while (queue.length > OPENCODE_PENDING_EVENT_CAP) {
    queue.shift(); // drop the OLDEST entry when the cap is exceeded
  }
  pending.set(sessionId, queue);
}

// --- Turn normalization + transcript capture (plan F1/F2) --------------------
//
// Accepts BOTH raw shapes: the fixture shape ({info:{...time, worktree},
// parts:[{type:text,text}|{type:tool,name,text}]}) and the LIVE SDK shape
// (time as {created:<epoch-ms>}; tool parts {type:tool, tool,
// state:{status,output,error}}). Byte-compatible with the python adapter in
// storelib/mine.py (tests/test_opencode_plugin.js x tests/test_mine_history
// pin the same fixtures on both sides).

function normalizeTs(value) {
  if (value === null || value === undefined || typeof value === "boolean") {
    return null;
  }
  if (typeof value === "number") {
    return new Date(value).toISOString().replace(/\.\d{3}Z$/, "Z");
  }
  if (typeof value === "object" && "created" in value) {
    return normalizeTs(value.created);
  }
  if (typeof value === "string") {
    const parsed = Date.parse(value);
    if (Number.isNaN(parsed)) return null;
    return new Date(parsed).toISOString().replace(/\.\d{3}Z$/, "Z");
  }
  return null;
}

function cutToolText(text) {
  if (text.length <= ARCHIVE_TOOL_TEXT_MAX) return text;
  const half = ARCHIVE_TOOL_TEXT_MAX / 2;
  // Do not split a surrogate pair: a lone half breaks the Python readers.
  const head = text.slice(0, half).replace(/[\uD800-\uDBFF]$/, "");
  const tail = text.slice(-half).replace(/^[\uDC00-\uDFFF]/, "");
  return head + "\n[... zmem cut "
    + (text.length - head.length - tail.length) + " characters ...]\n" + tail;
}

function normalizeBlocks(parts) {
  const blocks = [];
  for (const part of parts || []) {
    if (!part || typeof part !== "object") continue;
    if (part.type === "text") {
      blocks.push({ type: "text", text: part.text || "" });
    } else if (part.type === "tool") {
      const name = part.name || part.tool || "";
      const state = part.state;
      const text = (state && typeof state === "object"
        && (state.output || state.error)) || part.text || "";
      blocks.push({ type: "tool", name, text });
    }
  }
  return blocks;
}

export function normalizeOpenCodeMessage(message, sourcePath, seq) {
  const info = (message && message.info) || {};
  return {
    session_id: info.sessionID || info.session_id || "",
    workdir: info.worktree || info.workdir || "",
    turn_uuid: info.id || "",
    parent_uuid: info.parentID || info.parent_id || null,
    seq: seq,
    ts: normalizeTs(info.time),
    role: info.role || "",
    blocks: normalizeBlocks(message && message.parts),
    source_path: sourcePath,
    harness: "opencode",
  };
}

let ownTranscriptRoot = null; // the default that the plugin entry filled in

function defaultTranscriptRoot() {
  return path.join(process.env.ZMEM_DATA || path.join(homeDir(), ".zmem"),
                   "transcripts", "opencode");
}

// ZMEM_OPENCODE_TRANSCRIPTS (and the <ZMEM_DATA>/transcripts/opencode
// default) is a DIRECTORY of *.jsonl transcripts per the mining contract
// (store.py mine-history --source opencode globs <dir>/*.jsonl); a path
// ending in .jsonl is honored as a direct FILE override for test callers.
function transcriptRoot() {
  return expandHome(process.env.ZMEM_OPENCODE_TRANSCRIPTS
    || defaultTranscriptRoot());
}

// True for the default folder, which only this plugin writes. The plugin
// entry exports the variable, so a nested host inherits the default as a set
// value: compare the path, not only what this module filled in. A symlink to
// the folder, or another letter case on macOS, does not count as the default.
function usesOwnTranscriptRoot() {
  const root = path.resolve(transcriptRoot());
  return [ownTranscriptRoot, defaultTranscriptRoot()].some(
    (own) => own && path.resolve(expandHome(own)) === root);
}

// POSIX: opens a session file of the default archive to read and append, and
// makes the folder 0700 and the file 0600, because an earlier version left
// them open to other users. Throws before anything is read or written.
// Type, owner and mode are checked and changed on the open descriptors, and
// O_NOFOLLOW refuses a symlink as the LAST path component: the folder itself
// and the file itself. Not covered: a symlink higher in the path, a folder
// that its owner replaces between the two opens, and a reader that opened the
// file before it became private.
function openOwnArchive(target) {
  const { O_RDONLY, O_RDWR, O_APPEND, O_CREAT, O_DIRECTORY, O_NOFOLLOW,
    O_NONBLOCK } = fs.constants;
  const openPrivate = (file, flags, mode, isRightType) => {
    const fd = fs.openSync(file, flags | O_NOFOLLOW | O_NONBLOCK, mode);
    try {
      let stat = fs.fstatSync(fd);
      if (!isRightType(stat) || stat.uid !== process.geteuid()) {
        throw new Error("wrong type or owner: " + file);
      }
      if (stat.mode & 0o077) {
        fs.fchmodSync(fd, mode);
        stat = fs.fstatSync(fd); // some mounts ignore a chmod
      }
      if (stat.mode & 0o077) throw new Error("open to other users: " + file);
      return fd;
    } catch (exc) {
      fs.closeSync(fd);
      throw exc;
    }
  };
  try {
    fs.closeSync(openPrivate(path.dirname(target), O_RDONLY | O_DIRECTORY,
      0o700, (stat) => stat.isDirectory()));
    return openPrivate(target, O_RDWR | O_APPEND | O_CREAT, 0o600,
      (stat) => stat.isFile());
  } catch (exc) {
    throw new Error("the default archive must be a real folder and file that "
      + "you own and that is closed to other users (" + exc.message + "). Fix "
      + "it, or set ZMEM_OPENCODE_TRANSCRIPTS to a folder that you choose");
  }
}

function transcriptFileFor(sessionId) {
  const root = transcriptRoot();
  if (root.endsWith(".jsonl")) return root; // explicit file override
  const safe = String(sessionId || "session").replace(/[^A-Za-z0-9._-]/g, "_");
  return path.join(root, safe + ".jsonl");
}

function readMaxSeq(source) { // a path or an open descriptor
  // Persisted capture state across reloads: the seq counter AND the seen
  // turn_uuid set are recovered from the transcript file itself (review
  // R10 — the old code recovered seq but not uuids, so a replayed event
  // after reload appended a duplicate turn).
  try {
    const raw = fs.readFileSync(source, "utf-8");
    const lines = raw.split("\n").filter((l) => l.trim());
    let maxSeq = -1;
    for (const line of lines) {
      try {
        const turn = JSON.parse(line);
        if (typeof turn.seq === "number" && turn.seq > maxSeq) {
          maxSeq = turn.seq;
        }
        if (turn.turn_uuid) finalizedTurns.add(turn.turn_uuid);
      } catch { /* skip malformed lines */ }
    }
    return maxSeq;
  } catch { /* absent transcript starts at -1 */ }
  return -1;
}

const finalizedTurns = new Set(); // turn_uuid idempotency (durable via transcript)
const seqCounters = new Map();    // per-FILE seq state (per session file)

// Capture-path secret redaction (review R6/FB-009, round-3 G3; the
// deepseek adapter's always-auto precedent): the canonical transcript is
// a PERSISTED ARCHIVE, so secret-like content is redacted at the write
// boundary. This is the high-precision credential core of
// skills/memory/scripts/redaction.py (credential, URL and sshpass shapes)
// with the same [REDACTED_SECRET] marker; the python miner still runs the
// full redact_text pipeline downstream (defense in depth). The generic
// entropy patterns (base64-40+/hex-32+) are intentionally NOT ported — too
// false-positive-prone for a capture path; the python lane still owns them.
const REDACTED_SECRET = "[REDACTED_SECRET]";
const CAPTURE_KEYVALUE_SECRET = /(api[_-]?key|secret|token|password|passwd|pwd|(?<=[_-])pass|private[_-]?key)(\s*[:=]\s*)(\S{8,})/gi;
// A bare "pass" key counts only at the start of a line.
const CAPTURE_BARE_PASS = /((?<![^\n\r\v\f\x1c-\x1e\x85\u2028\u2029])[ \t]*pass[ \t]*[:=][ \t]*)(\S{8,})/gi;
const CAPTURE_SSHPASS = /((?<![A-Za-z0-9_])[sS][sS][hH][pP][aA][sS][sS](?![A-Za-z0-9_])\s+-p\s+)(\S+)/g;
const CAPTURE_BASIC = /(?<![A-Za-z0-9_])Basic\s+[A-Za-z0-9._+/=~-]{4,}(?![A-Za-z0-9._+/=~-])/gi;
// The token shapes of redaction.py (_TOKEN_SHAPES).
// tests/test_a12_masker_parity.mjs compares the ports.
const CAPTURE_TOKEN_SHAPES = [
  String.raw`gh[pousr]_[A-Za-z0-9]{36,}(?![A-Za-z0-9_])`,
  String.raw`github_pat_[A-Za-z0-9_]{20,}(?![A-Za-z0-9_])`,
  String.raw`xox[abprs]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9-])`,
  String.raw`sk-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])`,
  String.raw`AKIA[0-9A-Z]{16}(?![A-Za-z0-9_])`,
  String.raw`AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])`,
  String.raw`glpat-(?=[a-z_-]{0,63}[A-Z0-9])[A-Za-z0-9_-]{20,}(?:\.[0-9a-z]{2}\.[0-9a-z]{9})?`,
  String.raw`npm_[A-Za-z0-9]{36,}(?![A-Za-z0-9_])`,
  String.raw`ASIA[0-9A-Z]{16}(?![A-Za-z0-9_])`,
  String.raw`hf_[A-Za-z0-9]{30,}(?![A-Za-z0-9_])`,
  String.raw`[rs]k_live_[A-Za-z0-9]{16,}(?![A-Za-z0-9_])`,
  String.raw`xapp-[0-9]+-[A-Za-z0-9-]{40,}`,
  String.raw`SG\.[A-Za-z0-9_-]{16,32}\.[A-Za-z0-9_-]{32,64}(?![A-Za-z0-9_-])`,
  String.raw`pypi-[A-Za-z0-9_-]{50,}`,
  String.raw`do[opr]_v1_[A-Za-z0-9]{32,}(?![A-Za-z0-9_])`,
  String.raw`shp(?:at|ca|pa|ss)_[A-Za-z0-9]{32,}(?![A-Za-z0-9_])`,
  String.raw`ya29\.[A-Za-z0-9_-]{20,}`,
  String.raw`ATATT3x[A-Za-z0-9_=-]{20,}`,
];
const CAPTURE_SECRET_SIMPLE = [
  /\bBearer\s+[A-Za-z0-9._+/~-]{16,}(?![A-Za-z0-9._+/~-])/gi,
  ...CAPTURE_TOKEN_SHAPES.map((shape) =>
    new RegExp("(?<![A-Za-z0-9_])" + shape, "g")),
];
// A JSON member ("password": "value"), also inside a JSON string, where each
// quote has a backslash. The closing quote is not required.
const CAPTURE_JSON_KEY = String.raw`((?:api[_-]?key|secret|token|password|passwd|pwd|(?<=["_-])pass|private[_-]?key)`;
const CAPTURE_NOT_MASKED = String.raw`(?!\[REDACTED_SECRET\](?:["\\]|$))`;
const CAPTURE_JSON = [
  new RegExp(CAPTURE_JSON_KEY + String.raw`"\s*:\s*")` + CAPTURE_NOT_MASKED
    + String.raw`(?=(?:[^"\\\r\n]|\\.){8})((?:[^"\\\r\n]*\\.)*[^"\\\r\n]*)`, "gi"),
  new RegExp(CAPTURE_JSON_KEY + String.raw`\\"\s*:\s*\\")` + CAPTURE_NOT_MASKED
    + String.raw`(?=(?:[^"\\\r\n]|\\\\\\?.){8})((?:[^"\\\r\n]*\\\\\\?.)*[^"\\\r\n]*)`,
  "gi"),
];
// A token directly after a terminal code (ESC[31m) or an escaped line break:
// the last letter of the code looks like a part of the word.
const CAPTURE_AFTER_CODE = new RegExp(
  String.raw`(\[[0-9;:]{0,32}m|(?:(?:\x1b|\\x1[bB]|\\u001[bB]|\\033|\\e)\[|\x9b)[0-?]{0,32}[ -/]{0,4}[@-~]|\\[nrt](?!sk-(?!ant-|proj-)[a-z]+-))`
  + "(" + [...CAPTURE_TOKEN_SHAPES,
    String.raw`eyJ[A-Za-z0-9_-]{40,}\.[A-Za-z0-9_-]{10,}`,
    String.raw`[Bb][Ee][Aa][Rr][Ee][Rr]\s+[A-Za-z0-9._+/~-]{16,}`].join("|") + ")", "g");
const PEM_BEGIN = /-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----/g;
const PEM_END = /-----END (?:RSA |EC |OPENSSH |)PRIVATE KEY-----/g;
// One line of a key without its END line: base64 or a header. Then lines that
// were joined with spaces: long pieces and the short last one.
const PEM_BODY = [
  /(?:(?:\r\n|\r(?!\n)|\n|(?:\\+r)?\\+n)[ \t>|]*)+(?:[A-Za-z0-9+/=]+|(?:Proc-Type|DEK-Info):[^\r\n\\"']*)[ \t]*(?=[\r\n\\"'`<]|$)/y,
  /(?:[ \t]*[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=]))+(?:[ \t]+[A-Za-z0-9+/=]+(?![^\s\\"'`<]))?/y,
];

// /\beyJ[\w-]{40,}\.[\w-]{10,}/ by maximal runs: the regex is quadratic on
// repeated "-eyJ".
function redactJwts(text) {
  const run = /[A-Za-z0-9_-]+/g;
  const tail = /[A-Za-z0-9_-]*/y;
  let out = "";
  let cursor = 0;
  let count = 0;
  for (let m = run.exec(text); m; m = run.exec(text)) {
    const end = run.lastIndex;
    if (text[end] !== ".") continue;
    const head = /\beyJ/.exec(m[0]);
    if (!head || m[0].length - head.index - 3 < 40) continue;
    tail.lastIndex = end + 1;
    tail.test(text);
    if (tail.lastIndex - end - 1 < 10) continue;
    out += text.slice(cursor, m.index + head.index) + REDACTED_SECRET;
    cursor = tail.lastIndex;
    run.lastIndex = cursor;
    count += 1;
  }
  return { text: out + text.slice(cursor), count };
}

function pemBodyEnd(text, start) {
  let end = start;
  const more = (piece) => {
    piece.lastIndex = end;
    if (!piece.test(text)) return false;
    end = piece.lastIndex;
    return true;
  };
  while (PEM_BODY.some(more));
  return end;
}

// A block up to its END line, or without one up to the last line of the key.
// A failed search for END is not done again: that would be quadratic.
function redactPemBlocks(text) {
  let out = "";
  let cursor = 0;
  let count = 0;
  let ends = true;
  PEM_BEGIN.lastIndex = 0;
  for (let b = PEM_BEGIN.exec(text); b; b = PEM_BEGIN.exec(text)) {
    out += text.slice(cursor, b.index) + REDACTED_SECRET;
    cursor = PEM_BEGIN.lastIndex;
    PEM_END.lastIndex = cursor;
    ends = ends && PEM_END.test(text);
    cursor = ends ? PEM_END.lastIndex : pemBodyEnd(text, cursor);
    PEM_BEGIN.lastIndex = cursor;
    count += 1;
  }
  return { text: out + text.slice(cursor), count };
}

// RFC 7617: a Basic value is a credential only when it decodes to
// "user:password", so prose such as "Basic auth is on" survives.
function isBasicCredential(value) {
  const cleaned = value.replace(/-/g, "+").replace(/_/g, "/")
    .replace(/[^A-Za-z0-9+/=]/g, "");
  const padded = cleaned + "=".repeat((4 - (cleaned.length % 4)) % 4);
  return /^[A-Za-z0-9+/]*={0,2}$/.test(padded)
    && Buffer.from(padded, "base64").includes(":");
}

// scheme://user:password@ -> only the password is masked. A scan, not one
// regex: a regex is quadratic on repeated "a://b:" in large tool output.
function redactUrlPasswords(text) {
  const userRun = /[^\s:/@]+/y;
  const passwordRun = /[^\s@]*/y;
  let out = "";
  let cursor = 0;
  let count = 0;
  let barrier = -1;
  for (let q = text.indexOf("://"); q >= 0; q = text.indexOf("://", q + 1)) {
    let s = q;
    while (s > 0 && /[A-Za-z0-9+.-]/.test(text[s - 1])) s -= 1;
    let scheme = false;
    for (let p = s; p < q && !scheme; p += 1) {
      scheme = /[A-Za-z]/.test(text[p])
        && !(p > 0 && /[A-Za-z0-9_]/.test(text[p - 1]));
    }
    userRun.lastIndex = q + 3;
    if (!scheme || !userRun.test(text)) continue;
    const start = userRun.lastIndex + 1;
    if (text[start - 1] !== ":" || start < barrier) continue;
    passwordRun.lastIndex = start;
    passwordRun.test(text);
    const end = passwordRun.lastIndex;
    if (text[end] === "@" && end > start) {
      count += 1;
      if (text.slice(start, end) !== REDACTED_SECRET) {
        out += text.slice(cursor, start) + REDACTED_SECRET;
        cursor = end;
      }
      q = end;
    } else if (end > barrier) {
      barrier = end;
    }
  }
  return { text: out + text.slice(cursor), count };
}

function redactCaptureText(text) {
  let out = String(text == null ? "" : text);
  let count = 0;
  const maskValue = (match, lead, value) => {
    count += 1;
    return value === REDACTED_SECRET ? match : lead + REDACTED_SECRET;
  };
  // First, because the key=value rule would take the first word of a key
  // block and leave its body.
  const keys = redactPemBlocks(out);
  out = keys.text;
  count += keys.count;
  for (const re of CAPTURE_JSON) out = out.replace(re, maskValue);
  // key=value span semantics (issue #180 parity): keep key + separator,
  // mask only the value; a value already equal to the marker is detected
  // (counted) but not rewritten.
  out = out.replace(CAPTURE_KEYVALUE_SECRET,
    (match, key, sep, value) => {
      count += 1;
      if (value === REDACTED_SECRET) return match;
      return key + sep + REDACTED_SECRET;
    });
  out = out.replace(CAPTURE_BARE_PASS, maskValue);
  out = out.replace(CAPTURE_BASIC, (match) => {
    if (!isBasicCredential(match.split(/\s+/)[1])) return match;
    count += 1;
    return REDACTED_SECRET;
  });
  for (const re of CAPTURE_SECRET_SIMPLE) {
    out = out.replace(re, (match) => {
      count += 1;
      return match === REDACTED_SECRET ? match : REDACTED_SECRET;
    });
  }
  const jwts = redactJwts(out);
  out = jwts.text;
  count += jwts.count;
  out = out.replace(CAPTURE_AFTER_CODE, maskValue);
  out = out.replace(CAPTURE_SSHPASS, maskValue);
  const urls = redactUrlPasswords(out);
  return { text: urls.text, count: count + urls.count };
}

export function _redactCaptureTextForTests(text) {
  return redactCaptureText(text);
}

export function appendTurn(message, sourcePath) {
  let fd = null;
  try {
    // Capture kill switch (review R6/UR-3 — deepseek ZMEM_CAPTURE parity):
    // production default is ON; "0" disables transcript capture entirely.
    if ((process.env.ZMEM_CAPTURE || "") === "0") return false;
    const info = (message && message.info) || {};
    const turnUuid = info.id || "";
    if (!turnUuid || finalizedTurns.has(turnUuid)) return false;
    // Hydrate FIRST (review round-2 F2): on reload the first appendTurn
    // for a file may itself be a REPLAYED turn — the id check must run
    // after readMaxSeq has recovered the seen-uuid set from the transcript.
    const target = transcriptFileFor(info.sessionID || info.session_id);
    // The default archive is opened and checked before it is read. A path the
    // user chose is left to the user. Windows has no mode bits: there the ACL
    // of the parent folder applies, and nothing checks it.
    if (process.platform !== "win32" && usesOwnTranscriptRoot()) {
      fs.mkdirSync(path.dirname(target), { recursive: true, mode: 0o700 });
      fd = openOwnArchive(target);
    }
    if (!seqCounters.has(target)) {
      seqCounters.set(target, readMaxSeq(fd === null ? target : fd));
    }
    if (finalizedTurns.has(turnUuid)) return false; // exactly once
    const seq = seqCounters.get(target) + 1;
    const turn = normalizeOpenCodeMessage(message, sourcePath, seq);
    // Redact BEFORE persistence (round-3 G3): the shapes redactCaptureText
    // knows are masked and flag the turn. It does not catch every secret;
    // tests/test_a12_opencode_redaction_parity.mjs lists the known misses.
    let redactions = 0;
    turn.blocks = (turn.blocks || []).map((b) => {
      if (b && typeof b === "object" && typeof b.text === "string") {
        const r = redactCaptureText(b.text);
        redactions += r.count;
        // Cut AFTER redaction, so that a cut cannot hide a secret from it.
        const text = b.type === "tool" ? cutToolText(r.text) : r.text;
        return text === b.text ? b : { ...b, text };
      }
      return b;
    });
    if (redactions) turn.secret_warning = true;
    const line = JSON.stringify(turn) + "\n";
    if (fd === null) fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.appendFileSync(fd === null ? target : fd, line, "utf-8");
    seqCounters.set(target, seq);
    finalizedTurns.add(turnUuid);
    return true;
  } catch (exc) {
    // Fail-open capture: a non-directory or unreadable override logs ONE
    // diagnostic and performs no write (the mining CLI owns the exit-1
    // refusal shape for unreadable transcript dirs).
    try {
      process.stderr.write(
        "[zmem-opencode] transcript append skipped: " + String(exc) + "\n");
    } catch { /* best-effort */ }
    return false;
  } finally {
    try {
      if (fd !== null) fs.closeSync(fd);
    } catch { /* the turn is written or refused already */ }
  }
}

export function _resetCaptureStateForTests() {
  finalizedTurns.clear();
  seqCounters.clear();
  openMessages.clear();
}

// Message capture engine (review R1/F-001 rewrite): the pinned SDK
// (@opencode-ai/sdk 1.18.3) wraps every event payload in `properties`
// (EventMessageUpdated = {type, properties:{info: Message}};
// EventMessagePartUpdated = {type, properties:{part}}); the fixture/
// legacy vocabulary carries the same fields flat. Both shapes are read.
// Terminality: the SDK Message type has NO `status` field — an assistant
// message is finished when `time.completed` (or time.error) exists, and a
// user message arrives complete. Parts are keyed by part id and replaced
// in place (streamed part updates must not accumulate snapshots).
const openMessages = new Map(); // messageID -> aggregate

function readEventEnvelope(event) {
  if (!event || typeof event !== "object") return null;
  const props = (event.properties && typeof event.properties === "object")
    ? event.properties
    : event; // fixture/legacy flattened shape
  const raw = props.message || props.info || null;
  const info = (raw && typeof raw === "object" && raw.info
    && typeof raw.info === "object") ? raw.info : raw;
  return {
    props,
    info: (info && typeof info === "object") ? info : null,
    part: (props.part && typeof props.part === "object") ? props.part : null,
    sessionID: props.sessionID
      || ((info && typeof info === "object") ? info.sessionID : "") || "",
  };
}

function messageFinished(info) {
  if (!info || typeof info !== "object") return false;
  if (info.role === "user") return true; // user messages arrive complete
  const time = info.time;
  // SDK AssistantMessage carries errors at the TOP level (info.error);
  // time.error covers the flat fixture vocabulary.
  return !!(time && typeof time === "object"
    && (time.completed || time.error)) || info.error != null;
}

export function _ingestMessageEvent(event) {
  if (!event || typeof event !== "object") return;
  const envelope = readEventEnvelope(event);
  if (!envelope) return;
  const { info, part, sessionID } = envelope;

  // Part-delta event (SDK: message.part.updated carries properties.part
  // with .messageID + .id): upsert by part id into the open aggregate.
  // Parts NEVER finalize: a user turn can carry several part events (and
  // delta updates to the same part id), so the aggregate accumulates until
  // a turn boundary (the session's NEXT message.updated, the session's
  // own system transform, or dispose) — round-3 G1.
  if (part && !info) {
    const messageID = part.messageID || "";
    if (!messageID) return;
    let existing = openMessages.get(messageID);
    if (!existing) {
      if (finalizedTurns.has(messageID)) return; // post-finalize straggler
      // Part BEFORE its message snapshot (robust ordering): open a
      // skeleton so early parts are not dropped; the snapshot's info
      // merges in when it arrives.
      existing = { sessionID: part.sessionID || "", info: {},
        partsById: new Map(), terminal: false };
      openMessages.set(messageID, existing);
    }
    if (part.id != null) {
      existing.partsById.set(String(part.id), part);
    } else {
      existing.partsById.set(String(existing.partsById.size), part);
    }
    return;
  }

  if (!info) return;
  const messageID = info.id;
  if (!messageID) return;
  const finished = messageFinished(info);

  let existing = openMessages.get(messageID);
  if (!existing) {
    // Round-4 H2: a replayed snapshot of an ALREADY-FINALIZED message is
    // inert — it must not manufacture a new-message boundary (the round-3
    // flush would otherwise cut the CURRENT open user turn, whose later
    // parts the finalized guard then drops).
    if (finalizedTurns.has(messageID)) return;
    // Turn boundary (round-3 G1): a NEW message id in a session implies
    // every EARLIER message of that session is complete — flush its open
    // aggregates first (user turns accumulate HERE until this boundary;
    // the session's own transform and dispose also flush).
    const boundarySession = info.sessionID || info.session_id || sessionID;
    if (boundarySession) finalizeUserTurns(boundarySession);
    existing = {
      sessionID: boundarySession,
      info: {},
      partsById: new Map(),
      terminal: false,
    };
  }
  // Latest info wins (session/role/time transitions).
  existing.info = { ...existing.info, ...info };
  existing.sessionID = existing.info.sessionID
    || existing.info.session_id || existing.sessionID || sessionID;
  existing.terminal = finished || existing.terminal;
  // A parts array ON THE INCOMING snapshot replaces the map (authoritative
  // ordering); an update WITHOUT parts leaves the accumulated part deltas
  // intact (a rebuild from the stale merged array would clobber them —
  // review round-2 nit).
  if (Array.isArray(info.parts)) {
    existing.partsById = new Map();
    let i = 0;
    for (const p of info.parts) {
      existing.partsById.set(String((p && p.id != null) ? p.id : i), p);
      i += 1;
    }
  }
  openMessages.set(messageID, existing);
  if (existing.terminal && existing.info.role !== "user") {
    // Assistant terminality is authoritative — SDK part events precede
    // the completed snapshot. User snapshots are NEVER finalized here:
    // their parts stream independently and may continue after this
    // event (round-3 G1; finalize at the next turn boundary / transform /
    // dispose).
    finalizeMessage(messageID);
  }
}

function finalizeMessage(messageID) {
  const entry = openMessages.get(messageID);
  if (!entry) return;
  openMessages.delete(messageID);
  const parts = Array.from(entry.partsById.values());
  const info = { ...entry.info };
  if (!info.sessionID && entry.sessionID) info.sessionID = entry.sessionID;
  // RAW message shape {info, parts} — the same vocabulary normalizeOpen-
  // CodeMessage and the miner's RAW-shape lane read; parts ride TOP LEVEL
  // (info.parts is NOT the capture contract).
  appendTurn({ info, parts },
    path.basename(transcriptFileFor(entry.sessionID)));
}

function finalizeUserTurns(sessionId) {
  // The turn-boundary flush (round-3 G1): USER turns finalize here; a
  // still-streaming ASSISTANT message owns its lifecycle via its upcoming
  // completed snapshot and must not be cut. Round-4 H1: uuid-LESS
  // skeletons (part-before-snapshot) are NOT finalizable — finalizing
  // would delete the aggregate and lose its accumulated parts before
  // their snapshot merges; they stay open until it does (dispose flushes
  // them as the last resort, where appendTurn no-ops on the missing uuid).
  // The system transform uses this too (issue #724): OpenCode publishes the
  // empty assistant message BEFORE it calls that hook. A falsy sessionId
  // finalizes NOTHING, and other sessions are never touched (R11/CS-003).
  if (!sessionId) return;
  for (const [messageID, entry] of Array.from(openMessages)) {
    if (entry.sessionID !== sessionId) continue;
    if (entry.info && entry.info.role === "assistant"
        && !entry.terminal) continue;
    if (!entry.info || !entry.info.id) continue; // H1: keep skeletons
    finalizeMessage(messageID);
  }
}

function finalizeAllPending() {
  // dispose-only flush: no further events can arrive.
  for (const messageID of Array.from(openMessages.keys())) {
    finalizeMessage(messageID);
  }
}

// --- Plugin entry: live SDK hook wiring --------------------------------------

export default async function zmemPlugin(input, options = {}) {
  const opts = options || {};
  const storeDirectory = opts.storeDirectory
    || (input && input.worktree && process.env.ZMEM_DATA) || undefined;
  const pluginEnv = buildOpenCodeEnv({
    storeDirectory,
    worktree: input && input.worktree,
    sessionId: "",
  });
  // Review R39: only the path-carrying keys land in the host process env
  // (read by this module's own helpers). Identity keys (ZMEM_HOST, TIER0,
  // PROJECT, SESSION, SKILLS_DIRS, NAMESPACE) stay OUT of the host env so
  // nested hosts launched from OpenCode are never misattributed; they ride
  // the bridge spawn env instead (see callBridge spawn + hook injection).
  for (const key of ["ZMEM_DATA", "ZMEM_OPENCODE_TRANSCRIPTS",
                     "ZMEM_NAMESPACE"]) {
    const value = pluginEnv[key];
    if (value !== "" && value !== undefined && !process.env[key]) {
      process.env[key] = value;
      if (key === "ZMEM_OPENCODE_TRANSCRIPTS") ownTranscriptRoot = value;
    }
  }
  // Full child env for the bridge: host env + the complete plugin env,
  // RESOLVED AT CALL TIME (a factory-time snapshot would freeze the host
  // env before the caller's pins — identity keys still reach ONLY this
  // child, never the host's other children or process.env itself).
  function bridgeEnv() {
    // pluginEnv values are DEFAULTS: a host/test pin in process.env wins,
    // an empty value never masks one (buildOpenCodeEnv emits "" for unset
    // optionals and a ~/.zmem default that must not override a pin).
    const env = { ...process.env };
    for (const [key, value] of Object.entries(pluginEnv)) {
      if (value !== "" && value !== undefined && !env[key]) env[key] = value;
    }
    return env;
  }

  function sessionIdFor(inputArg) {
    // Review R13/F-006: no cross-session fallback. A transform without a
    // sessionID fails open with the no-session envelope (the SDK types the
    // field optional; guessing an identity would misattribute the ledger).
    return (inputArg && inputArg.sessionID)
      || (inputArg && inputArg.sessionId) || "";
  }

  // Issue #618: OpenCode builds the system prompt again for every model call,
  // and a hub gives a row to a session once. So a user turn asks for memory
  // once, and each of its model calls gets the held answer.
  //
  // The system transform sees only the session and the model. Two other hooks
  // tell what a request is (OpenCode 1.18.3, session/prompt.ts, compaction.ts
  // and llm/request.ts). The host awaits both before it:
  // - chat.message runs for each new user prompt. Messages that OpenCode adds
  //   itself (continue after compaction, subtask summary) do not run it, so
  //   they stay in the turn.
  // - experimental.chat.messages.transform runs before a conversation step and
  //   before a compaction, never for a title.
  // prompt: the newest user prompt. stored: its message was on the event bus.
  // turn: the running turn, or null when no conversation request runs.
  const sessions = new Map(); // sessionID -> { prompt, stored, turn }
  // sessionID -> true after chat.params named the compaction request
  const compacting = new Map();
  let stepHook = null; // does the host run messages.transform? null: unknown
  let disposed = false;
  const shutdown = new AbortController(); // for calls that no turn owns

  function trimSessions(keep) {
    const size = (session) =>
      (session.turn && session.turn.memory && session.turn.memory.bytes) || 0;
    let bytes = 0;
    for (const session of sessions.values()) bytes += size(session);
    const fits = () =>
      sessions.size <= TURN_SESSIONS_MAX && bytes <= TURN_BYTES_MAX;
    if (fits()) return;
    // Sessions without a running turn go first, then the oldest turn.
    const order = [...sessions].sort(
      ([, a], [, b]) => Number(!!a.turn) - Number(!!b.turn));
    for (const [id, session] of order) {
      if (fits()) break;
      if (id === keep) continue;
      bytes -= size(session);
      endTurn(id); // its selection has no reader any more
      sessions.delete(id);
    }
  }

  function trackSession(sessionId) {
    let session = sessions.get(sessionId);
    if (!session) {
      session = { prompt: "", stored: false, turn: null };
      sessions.set(sessionId, session);
      trimSessions(sessionId);
    }
    return session;
  }

  function startTurn(sessionId, session, id) {
    // A selection that still runs competes with the new one for the single
    // delivery of the hub, so it ends. A complete answer stays valid: a request
    // of the old turn can still be in flight with it.
    if (session.turn && session.turn.pending) session.turn.end.abort();
    session.turn = { id, attempts: 0, pending: null, memory: null,
      end: new AbortController() };
    sessions.delete(sessionId); // newest last
    sessions.set(sessionId, session);
  }

  function endTurn(sessionId) {
    const session = sessions.get(sessionId);
    if (!session || !session.turn) return;
    session.turn.end.abort();
    session.turn = null;
  }

  function notePrompt(hookInput, output) {
    const message = output && output.message;
    const sessionId = sessionIdFor(hookInput);
    if (disposed || !sessionId || !message || !message.id) return;
    // The next step starts the turn: a prompt can arrive while one runs.
    const session = trackSession(sessionId);
    session.prompt = String(message.id);
    session.stored = false;
  }

  function noteStep(output) {
    const messages = output && output.messages;
    if (disposed || !Array.isArray(messages)) return;
    stepHook = true;
    let sessionId = "";
    const users = new Set();
    let user = "";
    for (const message of messages) {
      const info = message && message.info;
      if (!info) continue;
      sessionId = String(info.sessionID || "") || sessionId;
      if (info.role !== "user") continue;
      user = String(info.id || "");
      users.add(user);
    }
    if (!sessionId) return;
    if (compacting.get(sessionId) === false) return; // the compaction itself
    compacting.delete(sessionId);
    const session = trackSession(sessionId);
    // A prompt that is not in this step yet belongs to a later step. A higher id
    // alone proves nothing: OpenCode makes the id of a prompt long before it
    // stores it, and can add a message of its own in that time. A compaction
    // can also take a stored prompt out of the list before its first step.
    const prompted = session.prompt !== "" && (users.has(session.prompt)
      || (session.stored && user > session.prompt));
    if (!session.turn) {
      startTurn(sessionId, session, prompted ? session.prompt : user);
    } else if (prompted && session.turn.id !== session.prompt) {
      startTurn(sessionId, session, session.prompt);
    }
  }

  // chat.params names the agent, but only after the system transform.
  function noteAgent(hookInput) {
    const sessionId = sessionIdFor(hookInput);
    const agent = hookInput && hookInput.agent;
    const name = (agent && agent.name) || agent;
    if (typeof name !== "string") return;
    if (name === "compaction" && compacting.has(sessionId)) {
      compacting.set(sessionId, true);
    }
    if (AUXILIARY_AGENTS.has(name)) return;
    compacting.delete(sessionId);
    // A conversation request that no step announced: this host does not run
    // messages.transform. That request got no memory. From now on the first
    // request of a turn asks for it, also when that is a title.
    if (stepHook === null && sessions.has(sessionId)) stepHook = false;
  }

  function noteTurnEvent(type, event) {
    const props = event.properties || event;
    const info = props.info || {};
    if (type === "message.updated") {
      const session = sessions.get(info.sessionID);
      if (session && info.role === "user" && info.id === session.prompt) {
        session.stored = true;
      }
      if (info.role === "assistant" && info.summary
          && (info.error || (info.time && info.time.completed))) {
        compacting.delete(info.sessionID);
      }
    } else if (type === "session.idle" || (type === "session.status"
        && props.status && props.status.type === "idle")) {
      compacting.delete(props.sessionID);
      // The host sends events in order but does not wait for them. An idle
      // event before the message of the running turn belongs to an older turn.
      const session = sessions.get(props.sessionID);
      if (session && session.turn
          && (session.stored || session.turn.id !== session.prompt)) {
        endTurn(props.sessionID);
      }
    } else if (type === "session.deleted") {
      const sessionId = info.id || props.sessionID;
      compacting.delete(sessionId);
      // The session stays known, so that a late title request takes no rows.
      endTurn(sessionId);
    }
  }

  // The memory for one model request, or null when it must not get any.
  async function memoryFor(sessionId) {
    if (disposed || compacting.has(sessionId)) return null;
    const request = {
      query: "",
      moment: "user_prompt",
      session_id: sessionId,
      worktree: input && input.worktree,
      budget_tokens: 1500,
    };
    const session = sessions.get(sessionId);
    if (!session) {
      // This host announces conversation steps, and it did not announce this
      // request: for example a title of a session that trimSessions removed.
      if (stepHook) return null;
      // A host that reports no prompts has no turns: ask for each request.
      const envelope = await runInjection(
        request, bridgeEnv(), shutdown.signal);
      return disposed ? null : envelope;
    }
    if (stepHook === false
        && (!session.turn || session.turn.id !== session.prompt)) {
      startTurn(sessionId, session, session.prompt);
    }
    const turn = session.turn;
    if (!turn) return null; // a title before the first step, or a late request
    if (turn.memory) return turn.memory;
    if (!turn.pending) { // requests at the same time share one call
      turn.attempts += 1;
      turn.pending = runInjection(request, bridgeEnv(), turn.end.signal)
        .catch(() => emptyEnvelope())
        .then((envelope) => {
          const rendered = String(envelope.rendered || "");
          const memory = { rendered, reason: envelope.reason,
            bytes: Buffer.byteLength(rendered, "utf-8") };
          turn.pending = null;
          if (rendered || turn.attempts >= TURN_ATTEMPTS) {
            turn.memory = memory;
            trimSessions(sessionId);
          }
          return memory;
        });
    }
    const memory = await turn.pending;
    return turn.end.signal.aborted ? null : memory;
  }

  reportLoaded(input && input.client, bridgeEnv());

  // Issue #723: a PostgreSQL hub refuses a prefetch without a reservation,
  // and this adapter cannot acknowledge one. Say so. No hook proves that a
  // prepared request reached the model, so the line counts as delivered only
  // when the final answer of a user turn that carried it completes: a finish
  // reason, no error. A tool step is not an answer, and each step is its own
  // request, so every step of the turn carries the line (that also keeps the
  // prompt prefix stable). Losing the line is worse than repeating it.
  const noticeState = new Map(); // sessionID -> counters, see noticeFor
  const toasted = new Set(); // top-level sessionIDs
  const parentOf = new Map(); // child sessionID -> parent sessionID

  function bounded(collection) {
    if (collection.size > 512) collection.clear();
    return collection;
  }

  function topLevelSession(sessionId) {
    let current = sessionId;
    for (let depth = 0; depth < 16 && parentOf.has(current); depth += 1) {
      current = parentOf.get(current);
    }
    return current;
  }

  // turns: user turns that carried the line, so a provider that always fails
  // stays bounded. unjudged: those with no verdict yet. loose: lines that
  // chat.params has not attributed to a turn. open: the running turn that
  // carries the line. carried: its latest request had it. pushed / missed:
  // the transforms since the last conversation request.
  function noticeFor(sessionId) {
    let state = noticeState.get(sessionId);
    if (!state) {
      state = { turns: new Set(), unjudged: new Set(), loose: 0, open: null,
        carried: false, delivered: false, pushed: false, missed: false };
      bounded(noticeState).set(sessionId, state);
    }
    return state;
  }

  function withinLimits(state, lines) {
    return lines < NOTICE_LINE_MAX && state.turns.size < NOTICE_TOTAL_MAX;
  }

  function announceUnsupportedHub(sessionId, envelope, system) {
    const refused = envelope.reason === "postgres-reservation-required";
    const known = noticeState.get(sessionId);
    if (!refused) {
      if (known) known.missed = true;
      return;
    }
    const state = noticeFor(sessionId);
    if (!state.delivered && Array.isArray(system) && (state.open !== null
        || withinLimits(state, state.loose + state.unjudged.size))) {
      system.push("ZMem notice (ignore it if your only task is to write a "
        + "session title or compact this session): "
        + POSTGRES_UNSUPPORTED_NOTICE + " Tell the user this once.");
      state.loose += 1;
      state.pushed = true;
    } else {
      state.missed = true;
    }
    const root = topLevelSession(sessionId);
    const tui = input && input.client && input.client.tui;
    if (toasted.has(root) || !tui || typeof tui.showToast !== "function") {
      return;
    }
    bounded(toasted).add(root);
    try {
      // Not awaited: a slow or absent TUI must not delay the model request.
      Promise.resolve(tui.showToast({ body: {
        title: "ZMem", message: POSTGRES_UNSUPPORTED_NOTICE,
        variant: "warning",
      } })).catch(() => {});
    } catch { /* fail-open */ }
  }

  // chat.params runs before the network call, so it only records who asked.
  function noteRequest(hookInput) {
    const state = noticeState.get(sessionIdFor(hookInput));
    const agent = hookInput && hookInput.agent;
    const name = (agent && agent.name) || agent;
    if (!state || typeof name !== "string") return;
    if (AUXILIARY_AGENTS.has(name)) {
      state.loose = Math.max(0, state.loose - 1);
      return;
    }
    const turn = (hookInput.message && hookInput.message.id) || "";
    // Another transform without the line may belong to this request.
    let carried = state.pushed && !state.missed;
    state.pushed = false;
    state.missed = false;
    if (carried) state.loose = Math.max(0, state.loose - 1);
    // A turn that never got a verdict can leak one line into the next turn;
    // the limits close it here.
    if (!state.turns.has(turn) && !withinLimits(state, state.unjudged.size)) {
      carried = false;
    }
    if (carried) {
      state.turns.add(turn);
      state.unjudged.add(turn);
      state.open = turn;
    } else if (state.open !== turn) {
      state.open = null;
    }
    state.carried = carried;
  }

  function noteReply(event) {
    const info = event.properties && event.properties.info;
    if (!info || info.role !== "assistant" || info.summary) return;
    const state = noticeState.get(info.sessionID);
    if (!state || state.open === null) return;
    if (state.open && info.parentID !== state.open) return;
    if (!info.error) {
      if (!(info.time && info.time.completed)) return;
      // The turn goes on (OpenCode 1.18.3 session/prompt.ts).
      if (CONTINUING_FINISH.has(info.finish)) {
        // Not silent: a new prompt or a compaction can replace this turn.
        state.unjudged.delete(state.open);
        return;
      }
    }
    // A context overflow that starts compaction completes with no finish.
    if (!info.error && info.finish && info.finish !== "error") {
      if (state.carried) state.delivered = true;
    } else {
      state.unjudged.delete(state.open);
    }
    state.open = null;
  }

  function noteParentSession(event) {
    const info = event.properties && event.properties.info;
    if (info && info.id && info.parentID) {
      bounded(parentOf).set(info.id, info.parentID);
    }
  }

  return {
    // Map the historical probe selection onto the live hook names: the
    // selected probe's `system.transform` IS the SDK's
    // experimental.chat.system.transform; `session.compacting` IS
    // experimental.session.compacting; `event` is unchanged.
    "experimental.chat.system.transform": async (hookInput, output) => {
      const sessionId = sessionIdFor(hookInput);
      // Host-level identity registration: this hook runs on every chat
      // request without the model choosing to call a tool, which is what
      // makes the closeout gate's registry write a host fact rather than an
      // assertion by the agent under audit. Deduped in registerSession.
      registerSession(sessionId, bridgeEnv());
      drainPending(sessionId);          // drained exactly once
      finalizeUserTurns(sessionId); // a streaming assistant turn stays open
      const memory = await memoryFor(sessionId);
      if (!memory) return;
      if (memory.rendered && Array.isArray(output.system)) {
        output.system.push(memory.rendered); // exactly one non-empty fence
      }
      announceUnsupportedHub(sessionId, memory, output.system);
    },
    // OpenCode does not catch an error of a hook: it would end the prompt.
    "chat.message": async (hookInput, output) => {
      notePrompt(hookInput, output); // read only
    },
    "experimental.chat.messages.transform": async (_hookInput, output) => {
      noteStep(output); // read only; never changes the messages
    },
    "chat.params": async (hookInput) => {
      noteAgent(hookInput);
      noteRequest(hookInput); // read only; never changes the parameters
    },
    "experimental.session.compacting": async (hookInput, output) => {
      if (disposed) return;
      const sessionId = sessionIdFor(hookInput);
      if (sessionId) bounded(compacting).set(sessionId, false);
      const envelope = await runInjection({
        query: "",
        moment: "precompact",
        session_id: sessionId,
        worktree: input && input.worktree,
        budget_tokens: 1500,
        // Never acknowledged: a compaction must not use up the rows that the
        // conversation still needs. The hub lets the reservation expire.
        reserve: true,
      }, bridgeEnv(), shutdown.signal);
      if (!disposed && envelope && envelope.rendered
          && Array.isArray(output.context)) {
        output.context.push(envelope.rendered);
      }
      // Never writes a user prompt: compaction appends to context only.
    },
    event: async (hookInput) => {
      const evt = hookInput && hookInput.event;
      if (!evt || typeof evt !== "object") return;
      // Review R52: a non-string truthy evt.type must not throw into the
      // host's event dispatch.
      const type = typeof evt.type === "string" ? evt.type : "";
      const envelope = readEventEnvelope(evt);
      const sessionID = envelope ? envelope.sessionID : "";
      if (type.startsWith("message")) {
        _ingestMessageEvent(evt); // capture engine (aggregation + finalize)
        if (type === "message.updated") noteReply(evt);
      }
      if (type === "session.created" || type === "session.updated") {
        noteParentSession(evt);
      }
      noteTurnEvent(type, evt);
      if (type === "session.deleted") {
        const info = envelope && envelope.info;
        pending.delete((info && info.id) || sessionID);
        return;
      }
      bufferEvent(sessionID, evt); // pending-injection buffer (capped)
    },
    tool: {
      zmem_recall: tool({
        description: "Recall memories from the shared ZMem store "
          + "(OpenCode adapter, issue #66).",
        // Review S1: the pinned tool() contract is tool<Args extends
        // z.ZodRawShape> — plain descriptor objects fail zod safeParse on
        // a real host. Declare zod schemas (query REQUIRED per the issue
        // contract; the rest optional).
        args: {
          query: z.string().describe("recall query"),
          namespace: z.string().optional()
            .describe("optional namespace override"),
          session_id: z.string().optional()
            .describe("optional session id override; a hub does not use it "
              + "for this search"),
          limit: z.number().int().min(0).max(50).optional()
            .describe("rows (default 5); 0 stops only the project rows with a "
              + "local store, and returns an empty answer (reason zero-limit) "
              + "with a hub"),
          global_limit: z.number().int().min(0).max(50).optional()
            .describe("most user:global rows that match (default 3). With a "
              + "hub and namespace \"*\" they count inside limit, and there is "
              + "no default. In namespace user:global, limit applies instead, "
              + "but 0 returns an empty answer with a hub"),
          budget_tokens: z.number().int().min(1).max(6000).optional()
            .describe("token budget (default 1500)"),
        },
        execute: async (args, ctx) => {
          const envelope = await runInjection({
            query: args.query,
            moment: "user_prompt",
            session_id: args.session_id || (ctx && ctx.sessionID) || "",
            namespace: args.namespace,
            worktree: (ctx && ctx.worktree) || (input && input.worktree),
            limit: args.limit,
            global_limit: args.global_limit,
            budget_tokens: args.budget_tokens ?? 1500,
            explicit: true, // issue #725: a direct question, not injection
          }, bridgeEnv());
          // ToolResult string arm (plan F2): the JSON string directly.
          return JSON.stringify(envelope);
        },
      }),
      zmem_session_start: tool({
        description: "Session-start memory injection for OpenCode "
          + "(issue #66).",
        args: {
          namespace: z.string().optional()
            .describe("optional namespace override"),
          session_id: z.string().optional()
            .describe("optional session id override"),
          limit: z.number().int().min(0).max(50).optional().describe("rows (default 5)"),
          global_limit: z.number().int().min(0).max(50).optional()
            .describe("user:global rows (default 3)"),
          budget_tokens: z.number().int().min(1).max(6000).optional()
            .describe("token budget (default 1500)"),
        },
        execute: async (args, ctx) => {
          // FC-1d: the closeout identity gate rests on this call, so it
          // carries the HOST-OBSERVED id (ctx.sessionID) only. args.session_id
          // is a model-supplied override and must never decide what the gate
          // trusts; an empty host id skips registration entirely.
          registerSession((ctx && ctx.sessionID) || "", bridgeEnv());
          const envelope = await runInjection({
            query: "",
            moment: "session_start",
            session_id: args.session_id || (ctx && ctx.sessionID) || "",
            namespace: args.namespace,
            worktree: (ctx && ctx.worktree) || (input && input.worktree),
            limit: args.limit,
            global_limit: args.global_limit,
            budget_tokens: args.budget_tokens ?? 1500,
          }, bridgeEnv());
          return JSON.stringify(envelope);
        },
      }),
      zmem_add: tool({
        description: "Capture a reusable memory in the shared ZMem fleet. "
          + "OpenCode records session provenance automatically; do not include "
          + "credentials or private data. Check result for stored, deduped, queued, "
          + "or quarantined. A queued local capture is awaiting replay. A quarantined capture is held for review.",
        args: {
          type: z.enum(["fact", "lesson", "convention", "preference",
            "decision", "constraint", "state"])
            .describe("memory type"),
          content: z.string().describe("durable, reusable memory content"),
          namespace: z.string().optional()
            .describe("optional authorized namespace override"),
          tags: z.string().optional().describe("comma-separated tags"),
          signal: z.enum(["test", "compile", "lint", "reviewer", "user", "none"])
            .optional().describe("grounding signal (default none)"),
          taint: z.enum(["untrusted_tool", "untrusted_web"])
            .optional().describe("untrusted provenance origin (default untrusted_tool)"),
          expiry_class: z.enum(["endpoint", "setting", "metric"]).optional()
            .describe("required when type is state"),
          inject_until: z.string().optional()
            .describe("optional UTC expiry for a state memory"),
        },
        execute: async (args, ctx) => {
          const env = bridgeEnv();
          const identity = await resolveCaptureIdentity(
            ctx, input && input.client, env);
          return JSON.stringify(await runCapture({
            type: args.type,
            content: args.content,
            namespace: args.namespace,
            tags: args.tags,
            signal: args.signal,
            taint: args.taint,
            expiry_class: args.expiry_class,
            inject_until: args.inject_until,
            session_id: (ctx && ctx.sessionID) || "",
            ...identity,
            worktree: (ctx && ctx.worktree) || (input && input.worktree),
          }, env));
        },
      }),
    },
    dispose: async () => {
      // Host shutdown: no further events can arrive, so flush every still-
      // open aggregate (any session — a scoped finalize here would drop
      // half-streamed messages permanently) before clearing the buffer.
      finalizeAllPending();
      disposed = true; // no more memory from this instance
      shutdown.abort();
      for (const sessionId of sessions.keys()) endTurn(sessionId);
      sessions.clear();
      compacting.clear();
      pending.clear();
      openMessages.clear();
      noticeState.clear();
      toasted.clear();
      parentOf.clear();
    },
  };
}
