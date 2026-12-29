// Bounded, fail-open operator diagnostics for the DeepSeek adapter.
//
// Kept dependency-free so it is importable (and testable) without the host's
// `@deepseek-ai/dsh-llm` runtime package.

function safeField(value, limit) {
  const cleaned = String(value).replace(/[^A-Za-z0-9._:@-]/g, "_");
  return cleaned.slice(0, limit) || "-";
}

export function noteRetainFailure(sessionId, reason) {
  try {
    console.error("[zmem] auto-retain failed session="
      + safeField(sessionId, 128) + " reason=" + safeField(reason, 64));
  } catch { /* fail-open */ }
}

export function noteRegistryFailure(sessionId, detail = "") {
  try {
    console.error("[zmem] session identity registration failed session="
      + safeField(sessionId, 128)
      + (detail ? " detail=" + safeField(detail, 64) : ""));
  } catch { /* fail-open */ }
}

export function noteCaptureRefusal(sessionId, reason) {
  try {
    console.error("[zmem] capture refused session="
      + safeField(sessionId, 128) + " reason=" + safeField(reason, 64)
      + (reason === "hub_missing_apply_ops"
        ? "; the hub does not offer apply_ops, nothing was queued"
        : "; set ZMEM_NAMESPACE to another project name"));
  } catch { /* fail-open */ }
}
