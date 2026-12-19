// Bounded, fail-open operator diagnostics for the DeepSeek adapter.
//
// Kept dependency-free so it is importable (and testable) without the host's
// `@deepseek-ai/dsh-llm` runtime package.

export function noteRegistryFailure(sessionId, detail = "") {
  try {
    console.error("[zmem] session identity registration failed session="
      + String(sessionId).slice(0, 128)
      + (detail ? " detail=" + String(detail) : ""));
  } catch { /* fail-open */ }
}
