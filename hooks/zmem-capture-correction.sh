#!/usr/bin/env bash
# zmem-capture-correction.sh — UserPromptSubmit hook for ZMem live correction capture.
#
# ZMem's design is that hooks never write to the store (hooks nudge; the agent
# writes via the closeout bar). So this hook captures user corrections
# ("no, use X", "don't refactor unrelated code", "remember: ...") into a
# NAMESPACE-SCOPED SIDECAR QUEUE (skills/memory/scripts/correction_queue.py)
# that the `/closeout` skill reviews — writing only what clears the bar as an
# `add --signal user` row. Ported from claude-reflect (issue #47, PR 2/4).
#
# It is registered as a SECOND entry under UserPromptSubmit alongside `recall`
# (Claude Code, ZCode, and Codex), kept separate for latency + failure
# isolation: a capture failure NEVER affects recall, and vice versa.
#
# BEHAVIOR:
#   - Reads JSON from stdin: {"prompt": "...", "session_id": "...", "cwd": "...", ...}
#   - Trivial/empty prompts, non-corrections, and zmem's own injected context
#     are all silent no-ops (empty {} envelope, exit 0).
#   - On a detected correction: appends one queue item.
#   - OUTPUT: silent (empty {}) by default to preserve the context budget; when
#     ZMEM_CAPTURE_FEEDBACK=1 emit a one-line additionalContext acknowledgment.
#   - Emits the <<<ZMEM_JSON>>>…<<<END>>> sentinel; the launcher (zmem-launch.js)
#     translates it into the host envelope (this hook is in TRANSLATED_HOOKS).
#   - Non-blocking: always exits 0. Fail-open on any error.
#
# Cross-platform: uses Git Bash (invoked via full path in hooks.json). Windows
# Python cannot resolve Cygwin paths (/c/...) so we convert with cygpath.

set -u

# --- Read stdin (one JSON line) ---------------------------------------------
INPUT="$(cat)"

# --- Cross-platform setup ---
IS_WINDOWS=0
if [[ "$(uname -s 2>/dev/null)" == MINGW* ]] || [[ "$(uname -s 2>/dev/null)" == CYGWIN* ]] || [[ "$(uname -s 2>/dev/null)" == MSYS* ]]; then
  IS_WINDOWS=1
fi

# Resolve python binary. On Windows, python3 is often a Microsoft Store stub;
# prefer python. On POSIX, prefer python3. Verify it actually runs.
PYTHON_BIN=""
if [ "$IS_WINDOWS" -eq 1 ]; then
  if python --version >/dev/null 2>&1; then
    PYTHON_BIN="python"
  elif python3 --version >/dev/null 2>&1; then
    PYTHON_BIN="python3"
  fi
else
  if python3 --version >/dev/null 2>&1; then
    PYTHON_BIN="python3"
  elif python --version >/dev/null 2>&1; then
    PYTHON_BIN="python"
  fi
fi
if [ -z "$PYTHON_BIN" ]; then
  printf '%s\n' '<<<ZMEM_JSON>>>{}<<<END>>>'
  exit 0
fi

# Convert a path for the local python (Windows needs backslash, POSIX passes through).
to_py_path() {
  if [ "$IS_WINDOWS" -eq 0 ]; then
    printf '%s' "$1"
    return
  fi
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -w "$1"
  else
    local p="$1"
    if [[ "$p" =~ ^/([a-zA-Z])/(.*)$ ]]; then
      local drive="${BASH_REMATCH[1]}"
      local rest="${BASH_REMATCH[2]}"
      printf '%s:\\%s' "$drive" "${rest//\//\\}"
    else
      printf '%s' "$p"
    fi
  fi
}

# Build a sub-path with the correct separator for the platform.
join_path() {
  local base="$1"; shift
  local sep
  if [ "$IS_WINDOWS" -eq 1 ]; then
    sep='\'
  else
    sep='/'
  fi
  printf '%s' "$base"
  for part in "$@"; do
    printf '%s%s' "$sep" "$part"
  done
}

# Canonical env from the host adapter (zmem-launch.js); legacy vars as fallback.
PLUGIN_ROOT="${ZMEM_ROOT:-${ZCODE_PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT:-}}}"
PROJECT="${ZMEM_PROJECT:-${ZCODE_PROJECT_DIR:-${CLAUDE_PROJECT_DIR:-}}}"

# Resolve plugin root for the scripts dir (host adapter exports ZMEM_ROOT).
if [ -z "$PLUGIN_ROOT" ]; then
  SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
  PLUGIN_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
fi
SCRIPTS_DIR_PY="$(join_path "$(to_py_path "$PLUGIN_ROOT")" skills memory scripts)"

# --- Determine namespace + session + host ------------------------------
# Canonical key from the host adapter (closes the basename/remote split). The
# launcher sets ZMEM_NAMESPACE for this hook (it is a NEEDS_NAMESPACE consumer).
# Legacy fallback matches the other hooks for manual invocation.
NS="${ZMEM_NAMESPACE:-}"
# Trim as the capture entry and retain driver do: one project, one queue.
NS="${NS#"${NS%%[![:space:]]*}"}"
NS="${NS%"${NS##*[![:space:]]}"}"
SESSION="${ZMEM_SESSION:-}"
HOST="${ZMEM_HOST:-}"

# Export the store location so correction_queue's queue dir follows the same
# chain as the store (ZMEM_STORE > ZMEM_DATA > ... > ~/.zmem).
export ZMEM_DATA="${ZMEM_DATA:-}"
export ZMEM_STORE="${ZMEM_STORE:-}"

# --- Run the capture logic via python (guaranteed-valid JSON envelope) ---
# Pipe $INPUT (already read above with `cat`) into python: the python block reads
# its stdin, mirroring the recall hook so the payload is never double-consumed.
OUT="$(printf '%s' "$INPUT" | "$PYTHON_BIN" -c '
import hashlib, json, os, sys

raw_stdin = sys.stdin.read() if not sys.stdin.isatty() else ""
prompt = ""
try:
    obj = json.loads(raw_stdin)
    prompt = obj.get("prompt", "")
except Exception:
    prompt = ""

# Bail on empty/trivial prompts — same guard as the recall hook (no value on
# one-word prompts, and nothing actionable to capture).
if not prompt or not prompt.strip() or len(prompt.strip()) < 5:
    print("{}")
    sys.exit(0)

scripts_dir = sys.argv[1]
sys.path.insert(0, scripts_dir)

try:
    import corrections
    import correction_queue as cq
except Exception:
    print("{}")
    sys.exit(0)

# zmem never captures its own injected context as a user correction.
assessment = corrections.assess_capture_message(prompt)
if assessment.refusal:
    print("{}")
    sys.exit(0)

# Issue #247: a pasted closeout-remote/harvest block is bulk import data
# for /ingest-harvest, never a correction candidate.
if corrections.is_harvest_paste(prompt):
    print("{}")
    sys.exit(0)

item_type, patterns, confidence, sentiment, decay_days = assessment.pattern
if not item_type:
    print("{}")
    sys.exit(0)

if not sys.argv[3]:
    print(json.dumps({"additionalContext": "zmem: capture could not resolve the project namespace; retry the correction."}))
    sys.exit(0)

item = cq.make_item(
    message=prompt,
    type_=item_type,
    patterns=patterns,
    confidence=confidence,
    sentiment=sentiment,
    decay_days=decay_days,
    session=sys.argv[2],
    namespace=sys.argv[3],
    host=sys.argv[4],
)
item["explicit_correction"] = item_type in ("explicit", "guardrail")
# A replay of the same host event (or, for hosts without event IDs, the same
# correction in one session) is admitted only once. Explicit queue-add has no
# dedup key, so intentional manual duplicate notes remain possible.
event_id = obj.get("prompt_id") or obj.get("message_id") or obj.get("uuid")
if event_id or sys.argv[2]:
    from redaction import redact_secret_like_text, redact_training_text
    safe_text = redact_training_text(redact_secret_like_text(prompt)[0])[0]
    identity = str(event_id) if event_id else " ".join(safe_text.split()).lower()
    item["dedup_key"] = hashlib.sha256(
        ("hook\0" + sys.argv[3] + "\0" + sys.argv[2] + "\0" + identity).encode("utf-8")).hexdigest()
_refused = _too_large = False
if os.environ.get("ZMEM_REMOTE_URL", "").strip():
    # Consent comes before any write: the text would leave this machine.
    # ZMEM_CAPTURE has the same rule as in the other capture hooks (a trimmed
    # 0). A capture mode of off stores nothing on the hub.
    from capture_quality import remote_capture_enabled
    if not remote_capture_enabled():
        print("{}")
        sys.exit(0)
    # issue #288: in remote mode the correction candidate feeds the
    # durable op queue (capture intent = auto) instead of the local
    # correction-queue sidecar; the broker flushes it to the hub.
    # scripts_dir (sys.argv[1]) is already on sys.path above.
    # NOTE: keep every string below DOUBLE-quoted - this python block
    # rides inside a bash single-quoted string.
    try:
        from fleet import opqueue as _oq
        from redaction import redact_training_text as _rt
        _v = (os.environ.get("ZMEM_CAPTURE_MODE", "") or "").strip().lower()
        _mode = (_v if _v in ("auto", "reviewed", "manual") else "manual") if _v else "auto"
        _msg, _cnt = _rt(item.get("message", ""))
        # The hub admits memory types only, so the detector class is a tag.
        _entry = _oq.enqueue("local", "capture",
                    {"content": _msg, "capture_mode": _mode,
                     "namespace": sys.argv[3],
                     "type": "lesson",
                     "tags": "correction-" + item_type,
                     "signal": "user",
                     "confidence": confidence,
                     "source_ref": "session:" + sys.argv[2]},
                     env=dict(os.environ), dedup_key=item.get("dedup_key"))
        _too_large = _entry.get("error") == "operation_too_large"
        if _too_large:
            # No request can hold it. Keep it in the local queue below.
            raise ValueError("operation_too_large")
        _refused = _entry.get("status") == "rejected"
        _ok = _sent = not _refused
    except Exception as _exc:
        # The enqueue failed (overflow, a local-disk problem, an import
        # failure): fall back to the LOCAL correction-queue sidecar so the
        # candidate is still durably held for review - a failed remote
        # enqueue must degrade to the local sink, never to a silent drop.
        # stderr carries the reason (the 2>/dev/null below keeps it out of
        # the model context; the hook log shows it to an operator).
        # The failure can come before the credential check in enqueue. So the
        # namespace is checked here too, before a lock file gets its name
        # (issue #698). When the check cannot run, nothing is stored.
        _ok = False
        _sink = "nothing was stored"
        try:
            from redaction import namespace_has_credential as _credential
            _refused = _credential(sys.argv[3])
            if not _refused:
                with cq.queue_lock(sys.argv[3]) as _acquired:
                    _result = cq._append_queue_locked(sys.argv[3], item) if _acquired else {"ok": False, "reason": "lock_held"}
                _ok = _result["ok"]
                if _ok:
                    _sink = "fell back to the local correction queue"
        except Exception:
            _ok = False
        print("zmem capture-correction: op-queue enqueue failed ("
              + type(_exc).__name__ + "); " + _sink, file=sys.stderr)
else:
    with cq.queue_lock(sys.argv[3]) as _acquired:
        _result = cq._append_queue_locked(sys.argv[3], item) if _acquired else {"ok": False, "reason": "lock_held"}
    _ok = _result["ok"]

# Silent by default (empty {} — preserve the context budget). ZMEM_CAPTURE_FEEDBACK=1
# emits a one-line acknowledgment (the claude-reflect "Learning captured" behavior);
# the launcher rewraps additionalContext per host. Only ack when the append actually
# persisted — a failed write must not claim the candidate was captured.
if _refused:
    print(json.dumps({"additionalContext": "zmem: correction was not captured; the project namespace looks like a credential. Rename the git remote or the folder, or save the text with store.py add --namespace."}))
elif not _ok:
    print(json.dumps({"additionalContext": "zmem: correction was not captured; retry after queue contention or capacity is resolved."}))
elif _too_large or locals().get("_result", {}).get("evicted_id") is not None:
    _note = ("correction is too large to send to the hub; it was kept in the local correction queue"
             if _too_large else "correction captured")
    if _result.get("evicted_id") is not None:
        _note += "; evicted queue item " + str(_result["evicted_id"])
    print(json.dumps({"additionalContext": "zmem: " + _note}))
elif os.environ.get("ZMEM_CAPTURE_FEEDBACK", "") == "1":
    _next = "queued for the hub" if locals().get("_sent") else "will be reviewed at closeout"
    print(json.dumps({"additionalContext": "zmem: correction candidate captured (" + _next + ")."}))
else:
    print("{}")
' "$SCRIPTS_DIR_PY" "$SESSION" "$NS" "$HOST" 2>/dev/null || echo '{}')"

# Neutralize any sentinel tokens that could appear in captured content (the
# launcher locates the payload by scanning for the literal markers).
OUT="${OUT//<<<ZMEM_JSON>>>/<<<ZMEM_JSON_NEUTRALIZED>>>}"
OUT="${OUT//<<<END>>>/<<<END_NEUTRALIZED>>>}"

# Wrap the payload in the sentinel so the host adapter can extract it robustly.
printf '<<<ZMEM_JSON>>>%s<<<END>>>\n' "$OUT"
exit 0
