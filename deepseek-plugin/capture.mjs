// Capture delegation (issues #375 AC1/AC2): classification gates, always-on
// redaction, dedup and queue/opqueue routing all live in the shared python
// entry hooks/lib/zmem-capture-entry.py — the "same contract as
// zmem-capture-correction.sh" clause of the interface freeze. This module
// only classifies WHAT to send (original user text vs plugin/context vs
// tool outcome) and forwards.
import path from "node:path";
import * as backend from "./launcher.mjs";

export function classifyUserCorrection(message) {
  // Only ORIGINAL user input (source.kind === "user") is a correction
  // candidate; plugin-sourced/context/tool/replayed text never is.
  if (!message || !message.source) return null;
  if (message.source.kind !== "user") return null;
  const text = (message.content || [])
    .map((b) => (b && b.type === "text" ? b.text || "" : "")).join(" ");
  if (!text || text.length < 5) return null;
  return { kind: "correction", text };
}

// Bounds on what auto-retain gets per turn: the newest events, then the newest
// bytes. Older records are trimmed (earlier turns already offered them); a
// single record larger than the byte cap can never be sent and is counted.
const RETAIN_EVENT_LIMIT = 200;
export const RETAIN_MAX_BYTES = 1024 * 1024;

const asciiJson = (value) => JSON.stringify(value)
  .replace(/[\u0080-\uffff]/g,
    (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));

// stdin for the retention driver (issue #718): the session id plus the events
// retain.py's deepseek adapter reads. ASCII, so length is the byte count.
export function retainPayload(session, events, stats = {}) {
  const all = (events || []).filter((e) =>
    (e?.type === "user/message" && e.data?.source?.kind === "user") ||
    (e?.type === "tool/result" && e.data?.error));
  const wanted = all.slice(-RETAIN_EVENT_LIMIT);
  const head = `{"session_id":${asciiJson(session || "")},"messages":[`;
  const kept = [];
  let size = head.length + 2;
  let full = false;
  stats.dropped = 0;
  stats.trimmed = all.length - wanted.length;
  for (let i = wanted.length - 1; i >= 0; i--) {
    const record = asciiJson(wanted[i]);
    if (head.length + record.length + 2 > RETAIN_MAX_BYTES) {
      stats.dropped += 1;
      continue;
    }
    full ||= size + record.length + 1 > RETAIN_MAX_BYTES;
    if (full) {
      stats.trimmed += 1;
      continue;
    }
    size += record.length + 1;
    kept.unshift(record);
  }
  return head + kept.join(",") + "]}";
}

// This session's own events: a fork also holds its parent's, which the parent
// already offered. ownEvents() and snapshotEvents() are both marked deprecated
// in dsh-session 0.2.1-rc.2.
export function ownSessionEvents(session) {
  if (typeof session.ownEvents === "function") return session.ownEvents();
  const inherited = session.inheritedEventCount;
  if (typeof inherited === "number") return session.snapshotEvents(inherited);
  // A fork whose prefix length is unknown: offer nothing.
  return session.header?.parentSession ? [] : session.snapshotEvents();
}

// The retention driver alone, not the whole reflect hook. The driver keeps the
// opt-in gate, its store children the capture kill switch and the redaction;
// the caller keeps the hook's ZMEM_REFLECT switch.
export async function runRetention(session, events, { signal } = {}) {
  const cwd = process.env.ZMEM_CWD || "";
  const stats = {};
  const r = await backend.run(["python", "-X", "utf8",
    path.join(backend.ROOT, "hooks", "lib", "zmem-retain-process.py"),
    "--host", "deepseek", "--session", session,
    "--namespace", process.env.ZMEM_NAMESPACE || "",
    "--cwd", path.isAbsolute(cwd) ? path.resolve(cwd) : "",
    "--transcript", "-"],
  { timeoutMs: 12000, stdin: retainPayload(session, events, stats), signal });
  const result = backend.lastJson(r.out);
  if (result && stats.trimmed) result.trimmed = stats.trimmed;
  if (result && stats.dropped) {
    result.dropped = stats.dropped;
    if (result.reason === "no_readable_records") {
      result.reason = "records_too_large";
    }
  }
  return result;
}

export function classifyToolOutcome(exec, result) {
  // Only immutable FINAL failures/denials are evidence; success is not.
  if (!result || result.isError !== true) return null;
  const text = String(result.error?.message || "");
  if (!text) return null;
  return { kind: "failure", text };
}

