// ZMem native DeepSeek (dsh/Cordis) adapter — plugin entry (issues #374/#375).
// Wires the pinned 0.2.1-rc.2 event surface (see docs/plans reference and
// tests/fixtures/deepseek/scenario.mjs): first-accepted-pre-step delivery
// with reserve-then-admit-then-ack, tools/result capture, turn-stopping
// nudge, compaction serialization, dispose drain. Fail-open everywhere.
import fs from "node:fs";
import path from "node:path";
import { homedir, tmpdir } from "node:os";
const pathJoin = (...a) => a.join(path.sep).split(/[\/]+/).join(path.sep);
import { createUserMessage } from "@deepseek-ai/dsh-llm";
import { identity, ledgerKey } from "./identity.mjs";
import * as backend from "./launcher.mjs";
import { registerTools, TOOL_SPECS } from "./tools.mjs";
import { noteCaptureRefusal, noteRegistryFailure, noteRetainFailure }
  from "./diagnostics.mjs";
import { classifyUserCorrection, classifyToolOutcome, ownSessionEvents,
  runRetention } from "./capture.mjs";
import { CAPS, boundReceipts, boundCaptureQueue, maskNamespace, maskSecrets }
  from "./state.mjs";

const STATE_SCHEMA = "zmem-deepseek-state-v1";
const COMPACTION_EVENTS = new Set(["compaction/start", "compaction/end",
  "compaction/prune", "compaction/summary"]);
const SOURCE_KIND = "zmem";
// Knowledge routing policy (PR2) rides its OWN source kind, deliberately
// NOT SOURCE_KIND: the session/event admission matcher commits a pending
// recall reservation on any user/message admitted with kind "zmem", so a
// policy message sharing that kind could false-ack a recall that was never
// admitted. A distinct kind also keeps the frozen t13/t14 zmem-message
// assertions (sourceKind === "zmem") untouched under default-off.
const POLICY_SOURCE_KIND = "zmem-policy";
const CAPTURE_OFF = () =>
  (process.env.ZMEM_CAPTURE || "").trim() === "0" ||
  (process.env.ZMEM_INJECT || "") === "0";
// Kill-switch parity: ZMEM_CAPTURE gates capture/state-mutation only;
// passive recall delivery gates on ZMEM_INJECT alone, so an operator
// disabling capture does not silently disable recall.
const INJECT_OFF = () => (process.env.ZMEM_INJECT || "") === "0";
// Waits for `promise` unless the host cancels first.
const untilAbort = (promise, signal) => new Promise((resolve) => {
  if (signal?.aborted) return resolve();
  signal?.addEventListener("abort", resolve, { once: true });
  promise.then(resolve, resolve);
});

// "~" as the Python side expands it.
const expandHome = (p) => (p || "").replace(/^~(?=[\\/]|$)/, () => homedir());

function statePath() {
  return process.env.ZMEM_DEEPSEEK_STATE || "";
}

function loadState() {
  if (!statePath()) return null;
  try { return JSON.parse(fs.readFileSync(statePath(), "utf8")); }
  catch { return null; }
}

export function currentState() { return loadState(); }

export function plugin(ctx, config = {}) {
  // In-flight capture admissions: turn-stopping drains these (bounded by
  // this process's own spawns) before deciding nudge eligibility, so the
  // decision never races the async capture pipeline.
  const pendingCaptures = new Set();
  const trackCapture = (promise) => {
    pendingCaptures.add(promise);
    Promise.resolve(promise).finally(() => pendingCaptures.delete(promise))
      .catch(() => {});
    return promise;
  };
  const state = {
    schema: STATE_SCHEMA,
    sessions: {},
    captureQueue: [],
    receipts: [],
    autoRetainEffective: false,
    closeoutReceipt: null,
    persistsAcrossDispose: true,
    secondStoreCreated: false,
    // top-level projection of the most recent session (the observers'
    // accessors; per-session entries are authoritative)
    deliveredText: "", reserved: false, reservationId: null, acked: false,
    backendMode: "local", storePathUsed: null, envelopeKeys: [],
    pendingReceipts: 0, compactionResets: 0, deadlineApplied: false,
    bounded: false, guidance: "next-request-gap", reason: "",
    nudgeCount: 0, nudgeBound: 1, selfTriggeredContinuation: false,
    ledgerKey: "", ledgerKeyDistinct: true,
    // Knowledge routing policy (PR2) top-level preview (observers'
    // accessors; per-session policyResolved/policyDelivered entries are
    // authoritative). Empty string + "none" = no policy lane engaged.
    policyDeliveredText: "", policyReason: "none",
    pendingAtDispose: 0, disposeDrained: 0,
  };
  const writeState = () => {
    // AC13 pin 3 (#481), corrected (FB-008): the earlier wording
    // "policyDeliveredText is retained per-session" overstated it —
    // policyDeliveredText is the single TOP-LEVEL projection of the
    // most recently delivered policy text, NOT a per-session value and
    // NOT bounded with a session entry (the per-session state is the
    // policyResolved/policyDelivered flags). It persists at top level
    // in this state file until a later delivery replaces it —
    // disclosed here at the state-file write site.
    if (!statePath()) return;
    try {
      // The backend refuses a namespace that holds a credential, but that
      // answer comes after the first write here, or never (capture off). So
      // every string is masked on its way to disk (issue #698).
      fs.writeFileSync(statePath(), JSON.stringify(state,
        (key, value) => typeof value !== "string" ? value
          : key === "namespace" ? maskNamespace(value) : maskSecrets(value), 1));
    } catch { /* fail-open observability */ }
  };
  const recordCaptureSuccess = (result) => {
    const status = { ok: true, namespace: String(result.namespace || "") };
    if (typeof result.id === "string") status.id = result.id;
    if (typeof result.op_id === "string") status.op_id = result.op_id;
    if (typeof result.evicted_id === "string") status.evicted_id = result.evicted_id;
    state.lastCaptureResult = status;
  };
  const captureRefusalNoted = new Set();
  const recordCaptureRefusal = (sid, result) => {
    const reason = String(result.reason || "capture_refused").slice(0, 64);
    state.lastCaptureResult = { ok: false, retryable: false, reason,
      hint: String(result.hint || "").slice(0, 200) };
    // A quoted example is an ordinary refusal and needs no line.
    const key = JSON.stringify([sid, reason]);
    if ((reason === "namespace_secret_like" || reason === "hub_missing_apply_ops")
        && !captureRefusalNoted.has(key)) {
      captureRefusalNoted.add(key);
      noteCaptureRefusal(sid, reason);
    }
    writeState();
  };
  // Effective auto-retain (issue #375 AC2), mirroring retain.py's
  // _retention_enabled + _config_gate_value semantics: exact env "0"/"1"
  // wins; unset falls to the store-side <data>/config.json auto_retain
  // (strict boolean, missing -> false, non-bool -> false with the value
  // never escalated). Derived, never self-reported from nothing.
  const resolveAutoRetain = () => {
    const env = (process.env.ZMEM_AUTO_RETAIN || "").trim();
    if (env === "1") return true;
    if (env === "0" || env) return env === "1";
    try {
      // The paths the driver gets: childEnv pins ZMEM_DATA and drops
      // ZMEM_STORE in remote mode.
      const child = backend.childEnv();
      const dataDir = (child.ZMEM_STORE
        && path.dirname(expandHome(child.ZMEM_STORE)))
        || expandHome(child.ZMEM_DATA) || pathJoin(homedir(), ".zmem");
      const cfg = JSON.parse(fs.readFileSync(
        pathJoin(dataDir, "config.json"), "utf8").replace(/^\uFEFF/, ""));
      return cfg.auto_retain === true;
    } catch {
      return false;
    }
  };
  state.autoRetainEffective = resolveAutoRetain();
  globalThis.__zmemDsPluginState = state;
  globalThis.__zmemDsWriteState = writeState;

  const sessionOf = (agent) => {
    const ident = identity(agent);
    if (!state.sessions[ident.session]) {
      state.sessions[ident.session] = {
        namespace: ident.namespace, lane: "deepseek",
        ledgerKey: ledgerKey(ident), acked: false, deliveredText: "",
        reserved: false, reservationId: null, ledgerKeyDistinct: true,
        // PR2 knowledge policy: attempted-once latch + delivered flag.
        // policyResolved bounds cost (at most ONE helper spawn per session
        // within THIS adapter process — the plugin does not rehydrate the
        // persisted state file at boot, so a fresh process re-primes the
        // session and may deliver exactly once more, mirroring the recall
        // delivery epoch at agent/created); policyDelivered records that
        // the text actually rode a message.
        policyResolved: false, policyDelivered: false,
      };
    }
    return { ident, entry: state.sessions[ident.session] };
  };

  const project = (ident, entry) => {
    state.ledgerKey = entry.ledgerKey;
    state.ledgerKeyDistinct =
      Object.values(state.sessions).filter(
        (s) => s.ledgerKey === entry.ledgerKey).length === 1;
    state.backendMode =
      (process.env.ZMEM_REMOTE_URL || "").trim() ? "remote" : "local";
    state.storePathUsed =
      process.env.ZMEM_STORE || (state.backendMode === "local"
        ? `${process.env.ZMEM_DATA || ""}/store.sqlite` : null);
  };

  ctx.on("agent/created", async (payload) => {
    // Identity is not capture. Register the host-observed id BEFORE the
    // capture/injection kill switches (the SessionStart payload registers
    // before its own gate), so ZMEM_CAPTURE=0 cannot silently disable a
    // closeout control. Deliberately not awaited: the session-start
    // injection path must not pay an extra interpreter boot, and the
    // write is best-effort either way.
    try {
      const registryIdent = sessionOf(payload.agent).ident;
      if (registryIdent.session
          && !(process.env.ZMEM_REMOTE_URL || "").trim()) {
        Promise.resolve(backend.runTool(["session-register",
          "--session-id", registryIdent.session, "--host", "deepseek"]))
          .then((raw) => {
            // The launcher returns the child's output; a failed identity
            // write would otherwise be discarded (this is fire-and-forget).
            const registered = !!(raw && raw.result
              && raw.result.registered === true);
            if (!registered) {
              noteRegistryFailure(registryIdent.session,
                "code=" + String(raw && raw.code));
            }
          })
          .catch(() => {
            noteRegistryFailure(registryIdent.session);
          });
      }
    } catch { /* fail-open */ }
    if (CAPTURE_OFF()) return;
    try {
      const { ident, entry } = sessionOf(payload.agent);
      // Fresh-process epoch (issue #374 AC1 retry leg): a NEW adapter
      // process for a session re-primes context like the hook hosts'
      // SessionStart does — clear the session's delivery ledger through
      // the EXISTING backend verb so the anti-repeat guarantee stays
      // within one process lifetime, and a rerun delivers exactly once
      // more with an idempotent ack.
      // LOCAL mode only: in remote mode this ALLOW-LOCAL command would
      // CONNECT a local store (the no-split-brain violation) — the
      // delivery ledger for remote sessions lives hub-side.
      if (!(process.env.ZMEM_REMOTE_URL || "").trim()) {
        await backend.runTool(["ledger-clear", "--session-id",
          ident.session,
          ...(ident.principal
            ? ["--principal", ident.principal, "--harness", "deepseek"]
            : [])]);
      }
      await backend.runMoment("session_start", {
        session: ident.session, namespace: ident.namespace, cwd: ident.cwd });
      project(ident, entry);
      writeState();
    } catch { /* fail-open */ }
  });

  ctx.on("agent/pre-step", async ({ agent, messages, signal }, next) => {
    const decision = await next();
    if (!decision || decision.kind !== "enter") {
      return decision; // rejection/cancellation passes through untouched
    }
    // Handler gate = injection parity: recall delivery below must not be
    // suppressed by the CAPTURE kill switch (only INJECT=0 does that).
    // Correction capture inside the loop keeps its own CAPTURE gate.
    if (INJECT_OFF()) return decision;
    // Original-user-input correction capture (issue #375 AC1; capability
    // matrix row correction-capture: "original user messages at accepted
    // pre-step"): the shared python entry owns gates/redaction/dedup;
    // plugin-, tool- and replay-sourced text is filtered by the source
    // kind here and by the python gates there.
    for (const m of (decision.messages || [])) {
      if (!CAPTURE_OFF() && classifyUserCorrection(m)) {
        const ctext = (Array.isArray(m.content) ? m.content : [])
          .map((b) => (b && b.type === "text" ? b.text || "" : "")).join(" ");
        if (ctext && ctext.length >= 5) {
          const sid = String(agent?.id || "");
          trackCapture(backend.runCapture("correction", ctext, {
            session: sid,
            namespace: (process.env.ZMEM_NAMESPACE || ""),
            cwd: path.isAbsolute(process.env.ZMEM_CWD || "") ? path.resolve(process.env.ZMEM_CWD) : "",
            event_id: (m.source.captureEventId || null),
          })).then((r) => {
            if (r.result && r.result.ok) {
              recordCaptureSuccess(r.result);
              if (!r.result.deduped) {
                state.captureQueue = boundCaptureQueue(
                  [...state.captureQueue, {
                    kind: "correction", redacted: true,
                    deduped: Boolean(r.result.deduped),
                    text: String(r.result.text || ""),
                    host: "deepseek", session: sid,
                    namespace: String(r.result.namespace || ""),
                  }], CAPS.captureQueue, sid);
              }
              writeState();
            } else if (r.result && r.result.retryable) {
              state.lastCaptureResult = { ok: false, retryable: true,
                reason: String(r.result.reason || "capture_unavailable"),
                hint: String(r.result.hint || "") };
              writeState();
            } else if (r.result && r.result.ok === false) {
              recordCaptureRefusal(sid, r.result);
            }
          }).catch(() => { /* fail-open */ });
        }
      }
    }
    let ident, entry;
    try {
      ({ ident, entry } = sessionOf(agent));
    } catch { return decision; }
    if (INJECT_OFF()) return decision;
    // Knowledge routing policy (PR2): once per session, AFTER the inject
    // gate — INJECT=0 appends nothing (and never spawns the helper);
    // CAPTURE=0 does NOT suppress it (the launcher then passes --no-capture
    // so the helper renders read-routing without a capture invitation).
    // The policy is a HOST-authored instruction, so it rides BEFORE the
    // fenced untrusted recall text and carries its own source kind
    // (POLICY_SOURCE_KIND — never SOURCE_KIND, see the const note).
    // One bounded helper spawn per session (policyResolved latches even on
    // empty/absent results so the default-off path never respawns), and
    // the append is independent of recall: a missing envelope below still
    // delivers the policy.
    let policyMsg = null;
    try {
      if (!entry.policyResolved) {
        entry.policyResolved = true;
        const pol = await backend.runPolicy();
        state.policyReason = (pol && pol.reason) ? pol.reason : "none";
        if (pol && pol.text) {
          policyMsg = createUserMessage({
            content: [{ type: "text", text: pol.text }],
            source: { kind: POLICY_SOURCE_KIND, form: "knowledge-policy" },
          });
          entry.policyDelivered = true;
          // FB-008 correction: policyDeliveredText is the single
          // TOP-LEVEL projection of the most recently delivered policy
          // text — NOT per-session and NOT bounded with the session
          // entry (the per-session state is the
          // policyResolved/policyDelivered flags above); each later
          // delivery replaces it.
          state.policyDeliveredText = pol.text;
        }
        project(ident, entry);
        writeState();
      }
    } catch { /* fail-open: no policy append */ }
    const withPolicy = policyMsg
      ? { ...decision, messages: [...decision.messages, policyMsg] }
      : decision;
    try {
      const query = (messages || [])
        .filter((m) => m?.source?.kind === "user")
        .map((m) => m?.content?.map?.((b) => b?.text || "")
          .join(" ") || "")
        .join(" ").slice(0, 400);
      const moment = await backend.runMoment("user_prompt", {
        query, session: ident.session, namespace: ident.namespace,
        cwd: ident.cwd });
      const envelope = moment.envelope;
      if (!envelope) {
        state.reason = "no-envelope: code=%s out=%s err=%s".replace(
          "code=%s", "code=" + moment.raw.code)
          // Mask before the cut: a cut token no longer matches a pattern.
          .replace("out=%s",
            "out=" + maskSecrets(moment.raw.out, 200))
          .replace("err=%s",
            "err=" + maskSecrets(moment.raw.err, 300));
      }
      const rendered = envelope && envelope.rendered;
      state.envelopeKeys = envelope ? Object.keys(envelope).sort() : [];
      state.deadlineApplied = true;
      if (!rendered) {
        if (envelope) state.reason = envelope.reason || "empty";
        project(ident, entry); writeState();
        return withPolicy;
      }
      state.reserved = Boolean(envelope.reservation);
      state.reservationId = envelope.reservation || null;
      entry.reserved = state.reserved;
      entry.reservationId = state.reservationId;
      // Bounded payload: cap the delivered text (declare the bound).
      const bound = 6000;
      const text = rendered.length > bound
        ? rendered.slice(0, bound) : rendered;
      state.bounded = rendered.length > bound;
      // The model gets ``text``; the state keeps a masked copy.
      state.deliveredText = maskSecrets(rendered, bound);
      state.acked = false;
      entry.deliveredText = state.deliveredText;
      entry.acked = false;
      state.pendingMsgId = null;
      const msg = createUserMessage({
        content: [{ type: "text", text }],
        source: { kind: SOURCE_KIND, form: "recall" },
      });
      state.pendingMsgId = msg.id;
      state.pendingIdent = ident.session;
      project(ident, entry);
      writeState();
      // Spread the decision carrying any policy append — startsRequestSeries
      // and every other field survive the appends (README contract; frozen
      // series probe).
      return { ...withPolicy, messages: [...withPolicy.messages, msg] };
    } catch {
      state.reason = "fail-open";
      writeState();
      return withPolicy;
    }
  });

  ctx.on("session/event", (session, event) => {
    const type = String(event?.type || "");
    // Admission observation -> acknowledge the reservation NOW (and only
    // now): OUR appended zmem message reached the durable session log —
    // matched by the zmem source kind (the user's own messages carry
    // kind "user"; the recall message carries SOURCE_KIND), or by exact
    // message id when the host preserves it. Matching only the session
    // let any later user/message event commit a recall that was never
    // admitted (PR #409 review, #374 AC1).
    const evData = (event && event.data) || {};
    const evMsg = (evData.message && typeof evData.message === "object")
      ? evData.message : ((event && event.message) || null);
    const evMsgId = String(evMsg?.id ?? event?.id ?? "");
    const evKind = String(evMsg?.source?.kind ?? evData?.source?.kind ?? "");
    if (type === "user/message" && state.pendingMsgId &&
        String(session?.id || "") === String(state.pendingIdent) &&
        (evKind === SOURCE_KIND ||
         (!!evMsgId && evMsgId === String(state.pendingMsgId)))) {
      const entry = state.sessions[state.pendingIdent];
      const reservation = state.reservationId;
      state.pendingMsgId = null;
      if (reservation) {
        // Bounded SYNCHRONOUS ack at the admission moment: the durable
        // delivery-ledger write must land before the runtime can dispose
        // (emit-mode listeners' async tails are not awaited). acked is
        // set from the ack RESULT, not before it.
        try {
          // acked only on an explicit backend success: ackReservationSync
          // reports { ok: false } for nonzero/timeout spawns without
          // throwing, and a false-admitted recall suppresses the
          // reservation for the rest of the session.
          const ack = backend.ackReservationSync(reservation);
          if (ack && ack.ok === true) {
            state.acked = true;
            if (entry) entry.acked = true;
          }
        } catch { /* fail-open: stay unacked, never false-admitted */ }
      } else {
        state.acked = false;
      }
      writeState();
      return;
    }
    if (COMPACTION_EVENTS.has(type) && type === "compaction/end") {
      // Serialize the in-memory admission/ledger view reset before the
      // next accepted request; persisted state is NEVER cleared.
      state.compactionResets += 1;
      state.deliveredText = "";
      state.reserved = false;
      state.reservationId = null;
      writeState();
    }
  });

  ctx.on("tools/pre-execute", async (exec, next) => {
    // Context collection only: the in-flight call cannot be changed (the
    // declared capability gap; guidance rides the NEXT accepted pre-step).
    state.guidance = "next-request-gap";
    return next();
  });

  ctx.on("tools/result", (exec, result) => {
    if (CAPTURE_OFF() || !classifyToolOutcome(exec, result)) return;
    const text = String(result.error?.message || "").slice(0, 2000);
    if (!text) return;
    const sid = String(exec?.agent?.id || "");
    trackCapture(backend.runCapture("failure", text, {
      session: sid,
      namespace: (process.env.ZMEM_NAMESPACE || ""),
      cwd: path.isAbsolute(process.env.ZMEM_CWD || "") ? path.resolve(process.env.ZMEM_CWD) : "",
    })).then((r) => {
      if (r.result && r.result.ok) {
        recordCaptureSuccess(r.result);
        if (!r.result.deduped) {
          state.captureQueue = boundCaptureQueue(
          [...state.captureQueue, {
            kind: "failure", redacted: true, deduped: Boolean(r.result.deduped),
            // FB-016a: the queued text is the capture entry's REDACTED
            // r.result.text (hooks/lib/zmem-capture-entry.py returns the
            // redacted form for failure captures too, already bounded to
            // 120 chars there) — NEVER the raw error message, which can
            // carry secret-shaped tokens the entry just neutralized while
            // this entry is labelled redacted: true. Falls back to an
            // empty string, never to the raw text.
            text: String(r.result.text || ""),
            host: "deepseek", session: sid,
            namespace: String(r.result.namespace || ""),
          }], CAPS.captureQueue, sid);
        }
        writeState();
      } else if (r.result && r.result.retryable) {
        state.lastCaptureResult = { ok: false, retryable: true,
          reason: String(r.result.reason || "capture_unavailable"),
          hint: String(r.result.hint || "") };
        writeState();
      } else if (r.result && r.result.ok === false) {
        recordCaptureRefusal(sid, r.result);
      }
    }).catch(() => { /* fail-open */ });
  });

  const retainFailureNoted = new Set();
  // Fail-open, but visible: recorded in state, one stderr line per session.
  const noteRetainFailureOnce = (agentId, reason) => {
    const sid = String(agentId || "");
    if (retainFailureNoted.has(sid)) return;
    retainFailureNoted.add(sid);
    noteRetainFailure(sid, reason);
  };
  const reportRetainFailure = (agentId, cause) => {
    const reason = "retain_error:" + String(cause).slice(0, 40);
    state.lastRetainResult = { ok: false, count: 0, reason };
    noteRetainFailureOnce(agentId, reason);
    writeState();
  };
  ctx.on("agent/turn-stopping", async (payload) => {
    // Bounded reflection nudge (issue #375 AC3). Eligibility predicate =
    // THIS process captured eligible review evidence (a non-deduped
    // correction or failure for a session); idempotency = an O_EXCL
    // once-per-session marker next to the delivery-ledger sidecars (the
    // #398 closeout-reminder pattern); the bound is fixed at 1. The nudge
    // is surfaced as state for the HOST/closeout surface — the plugin
    // NEVER issues a self-triggered followup/inject (no recursion by
    // construction).
    if (CAPTURE_OFF()) return;
    // Auto-retain (issue #718) runs on every turn when enabled, like the
    // other hosts' Stop.
    const signal = payload.signal;
    if (state.autoRetainEffective && process.env.ZMEM_REFLECT !== "0") {
      try {
        await untilAbort(Promise.allSettled([...pendingCaptures]), signal);
        const { ident } = sessionOf(payload.agent);
        const result = await runRetention(ident.session,
          ownSessionEvents(payload.agent.session), { signal });
        if (result) {
          state.lastRetainResult = result;
          if (result.ok !== true) {
            noteRetainFailureOnce(payload.agent?.id,
              result.reason || "not_filed");
          }
          writeState();
        } else if (!signal?.aborted) {
          // The driver timed out or crashed.
          reportRetainFailure(payload.agent?.id, "no_result");
        }
      } catch (error) {
        // A host API change would otherwise retain nothing in silence.
        // Only the error's class is recorded.
        try {
          reportRetainFailure(payload.agent?.id, error?.name || "Error");
        } catch { /* fail-open */ }
      }
    }
    if (signal?.aborted) return;
    if (state.nudgeCount >= state.nudgeBound) return;
    try {
      // Drain this process's in-flight captures first: eligibility must
      // observe the turn's own admissions, not a mid-flight pipeline.
      await Promise.allSettled([...pendingCaptures]);
      const { ident } = sessionOf(payload.agent);
      const eligible = state.captureQueue.some(
        (e) => e && e.session === ident.session && !e.deduped
          && (e.kind === "correction" || e.kind === "failure"));
      if (!eligible) {
        writeState();
        return;
      }
      // The shared reflect hook runs FIRST within the same bound: its own
      // eligibility (source_exists) and signal-change idempotency govern
      // whether a prompt is emitted; the plugin surfaces the outcome as
      // state and NEVER issues a self-triggered followup. The
      // once-per-session marker below still caps the nudge count.
      // reflectHookRan is the invocation-time observable (final-critic
      // finding 1): set the moment the hook subprocess is invoked — a
      // wiring-removal mutant leaves it unset and C10 fails. The hook's
      // exit status is fail-open by contract and not part of the claim.
      state.reflectHookRan = true;
      try {
        // Retention ran above with the records; the hook's own stage has
        // none and no resolved namespace.
        await backend.runReflect(ident.session, ident.namespace,
          { env: { ZMEM_AUTO_RETAIN: "0" }, signal });
      } catch { /* fail-open */ }
      let once = false;
      // Host-managed tmpdir, never the process CWD: with no plugin-data
      // env var set the marker must still land somewhere writable without
      // creating ./ops in whatever directory the harness launched from.
      const marker = pathJoin(
        (expandHome(process.env.ZMEM_DATA || process.env.ZCODE_PLUGIN_DATA
          || process.env.CLAUDE_PLUGIN_DATA) || tmpdir()), "ops",
        ("nudged-" + ident.session).slice(0, 80));
      try {
        fs.mkdirSync(pathJoin(marker, ".."), { recursive: true });
        const fd = fs.openSync(marker, "wx");
        fs.closeSync(fd);
        once = true;
      } catch {
        // Existing marker (or a failed probe): this session was already
        // nudged — report the bound as reached so the observable state is
        // truthful instead of showing an uncounted nudge.
        once = false;
      }
      state.nudgeCount = once
        ? state.nudgeCount + 1
        : state.nudgeBound;
      state.selfTriggeredContinuation = false;
      writeState();
    } catch { /* fail-open */ }
  });

  ctx.on("agent/disposed", async () => {
    // Bounded drain of owned pending work (the delivery-ledger ack AND
    // this process's in-flight captures — the same bounded
    // Promise.allSettled drain agent/turn-stopping already uses, no new
    // machinery). Best-effort only: the pinned dsh runtime dispatches
    // agent/disposed in "emit" mode and does NOT await this listener,
    // so the drain below can be cut short at teardown. No capture data
    // is lost by that (each capture's durable write happens in its own
    // Python child); the exposure is the delivery-ledger ack
    // bookkeeping. The disclosure fields (persistsAcrossDispose,
    // pendingAtDispose) are written to the state file BEFORE the
    // un-awaited drain so they land durably even when the drain is cut
    // short at teardown; disposeDrained is added AFTER the drain from
    // settled-ok outcomes (best effort — a cut-short drain undercounts
    // it by design). A capture still pending at dispose is disclosed in
    // pendingAtDispose, NOT in disposeDrained; its outcome is preserved
    // in captureQueue/state — never silently dropped. Ordinary disposal
    // is NOT persisted-session termination: per-session entries persist.
    state.persistsAcrossDispose = true;
    // AC13 pin 2 (#481): disposeDrained DERIVES from actual drain outcomes
    // (how many pending captures settled at this dispose), with the legacy
    // pending-at-dispose count DISCLOSED in its own field.
    const pendingCount = pendingCaptures.size;
    state.pendingAtDispose =
      (state.pendingAtDispose || 0) + pendingCount;
    writeState();
    if (pendingCount > 0) {
      try {
        const settled = await Promise.allSettled([...pendingCaptures]);
        const drained = settled.filter(
          (s) => s.status === "fulfilled" && s.value
            && s.value.result && s.value.result.ok).length;
        state.disposeDrained = (state.disposeDrained || 0) + drained;
      } catch { /* fail-open */ }
    }
    writeState();
  });

  try {
    registerTools(ctx, {
      onToolsError: (err) => {
        state.toolsError = maskSecrets((err && err.message) || err, 300);
        writeState();
      },
      onReceipt: (receipt) => {
        // FB-008 phantom-pending fix, scoped so the FROZEN write-time
        // retention law below is not rewritten: enqueue and flush
        // report the SAME op_id, and a TERMINAL (flush) receipt
        // RETIRES only its own stale PENDING twin — the phantom a
        // committed outcome would otherwise leave behind in
        // pendingReceipts. Same-status twins and every other receipt
        // flow through boundReceipts untouched, so the frozen
        // terminal-first bound still governs the retained window.
        const opId = receipt && receipt.op_id;
        const base = (receipt && receipt.status !== "pending"
          && opId != null && opId !== "")
          ? state.receipts.filter(
              (x) => !(x && x.op_id === opId && x.status === "pending"))
          : state.receipts;
        state.receipts = boundReceipts(
          [...base, receipt], CAPS.receipts);
        state.pendingReceipts = state.receipts.filter(
          (x) => x.status === "pending").length;
        writeState();
      },
      onCloseout: (receipt) => {
        state.closeoutReceipt = receipt;
        writeState();
      },
    });
  } catch (err) {
    state.toolsError = maskSecrets((err && err.message) || err, 300);
    writeState();
  }
}

// Cordis dependency injection: ctx.tools (dsh ToolRuntime) requires an
// explicit inject declaration on the plugin (bare ctx access throws
// 'cannot get property "tools" without inject').
plugin.inject = ["tools"];

export { TOOL_SPECS };
export default plugin;
