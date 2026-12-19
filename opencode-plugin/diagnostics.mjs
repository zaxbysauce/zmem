// Bounded, fail-open operator diagnostics for the OpenCode adapter.
//
// Kept dependency-free so it is importable (and testable) without the host's
// `@opencode-ai/plugin` runtime package.

export function noteSessionRegistrationFailure(sessionId, detail = "") {
  try {
    console.error("[zmem] session identity registration failed session="
      + String(sessionId).slice(0, 128)
      + (detail ? " detail=" + String(detail) : ""));
  } catch { /* fail-open */ }
}
