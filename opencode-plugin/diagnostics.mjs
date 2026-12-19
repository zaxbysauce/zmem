// Bounded, fail-open operator diagnostics for the OpenCode adapter.
//
// Kept dependency-free so it is importable (and testable) without the host's
// `@opencode-ai/plugin` runtime package.

function safeField(value, limit) {
  const cleaned = String(value).replace(/[^A-Za-z0-9._:@-]/g, "_");
  return cleaned.slice(0, limit) || "-";
}

export function noteSessionRegistrationFailure(sessionId, detail = "") {
  try {
    console.error("[zmem] session identity registration failed session="
      + safeField(sessionId, 128)
      + (detail ? " detail=" + safeField(detail, 64) : ""));
  } catch { /* fail-open */ }
}
