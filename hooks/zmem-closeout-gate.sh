#!/usr/bin/env bash
set -u

# Keep pass-through bytes ahead of all best-effort gate work. A missing helper,
# store or sidecar I/O error is fail-open by design.
# Stop hooks may be invoked with no stdin.  Keep the historical empty-object
# contract in that case while still preferring the invocation-scoped session.
PAYLOAD="$(cat 2>/dev/null || true)"
export ZMEM_CLOSEOUT_PAYLOAD="$PAYLOAD"
HOOK_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
printf '{}\n'

python - "$HOOK_DIR" <<'PYEOF'
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

store_env = os.environ.get("ZMEM_STORE_PY")
root = os.environ.get("ZMEM_ROOT")
if store_env:
    scripts = Path(store_env).resolve().parent
elif root:
    scripts = Path(root) / "skills" / "memory" / "scripts"
elif len(sys.argv) > 1:
    scripts = Path(sys.argv[1]).resolve().parent / "skills" / "memory" / "scripts"
else:
    scripts = None
default_store = scripts / "store.py" if scripts else None
if scripts:
    sys.path.insert(0, str(scripts))

try:
    from closeout_request import clear_if_matches, increment_blocks, read_request
    try:
        payload = json.loads(os.environ.get("ZMEM_CLOSEOUT_PAYLOAD") or "{}")
    except (TypeError, ValueError, RecursionError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    session_id = os.environ.get("ZMEM_SESSION") or str(payload.get("session_id") or "")
    state = read_request(session_id) if session_id else None
    store = Path(os.environ.get("ZMEM_STORE_PY") or default_store)
    if state is None:
        raise SystemExit(0)
    if not store.is_file():
        print("zmem closeout is armed but closeout-status is unavailable; allowing Stop", file=sys.stderr)
        raise SystemExit(0)
    if state.blocks >= 5:
        print("[zmem] closeout gate: five consecutive blocks; degrading to advisory", file=sys.stderr)
        raise SystemExit(0)
    with tempfile.TemporaryFile(mode="w+b") as output:
        result = subprocess.run(
            [sys.executable, str(store), "closeout-status", "--session-id", session_id],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
        output.seek(0, 2)
        size = output.tell()
        output.seek(0)
        raw = output.read(64 * 1024 + 1) if size <= 64 * 1024 else b""
    try:
        report = json.loads(raw.decode("utf-8"))
    except (TypeError, ValueError, RecursionError):
        report = {}
    if not isinstance(report, dict):
        report = {}
    if result.returncode == 0 and report.get("ack_valid") is True:
        if clear_if_matches(session_id, state.nonce):
            raise SystemExit(0)
        if read_request(session_id) is None:
            # A concurrent operator release won after status completed.
            raise SystemExit(0)
        print("zmem closeout remains armed; request marker changed or cannot be safely cleared", file=sys.stderr)
        raise SystemExit(2)
    fields = []
    for field in ("missing_steps", "stale_steps"):
        value = report.get(field)
        if isinstance(value, list) and value:
            fields.append(f"{field}={','.join(str(item)[:80] for item in value[:5])}")
    rows = report.get("unreviewed_rows")
    if isinstance(rows, list) and rows:
        fields.append(f"unreviewed_rows={len(rows)}")
    status_command = shlex.join([sys.executable, str(store), "closeout-status", "--session-id", session_id])
    release_command = shlex.join([sys.executable, str(store), "closeout-release", "--session-id", session_id])
    # FC-3: the identity refusal is the one state the agent cannot clear by
    # doing more closeout work, so it gets its own bound (three blocks) rather
    # than the five-block loop budget that exists to break agent stop loops on
    # fixable gaps. It shares the same counter, so those blocks are deducted
    # from the five; what it does NOT do is spend them silently and then
    # degrade while claiming receipts are owed. Only the identity-only refusal
    # takes this path; a session that also owes receipts keeps the budgeted
    # report below.
    if report.get("session_verified") is False and not fields:
        reason = report.get("reason")
        if not isinstance(reason, str) or not reason:
            reason = "session id not found in the session registry"
        blocks = increment_blocks(session_id, state.nonce)
        if blocks is None:
            if read_request(session_id) is None:
                # A concurrent release committed while the status command ran.
                raise SystemExit(0)
            blocks = 0
        if blocks > 3:
            print(
                f"[zmem] closeout gate: identity refusal repeated three "
                f"times; degrading to advisory ({reason}; inspect with "
                f"closeout-status)",
                file=sys.stderr,
            )
            raise SystemExit(0)
        print(
            f"zmem closeout is armed ({reason}); the receipts cannot clear this: "
            f"restart or resume the session so its SessionStart registers the "
            f"session identity, then re-ack. Inspect with: {status_command}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    blocks = increment_blocks(session_id, state.nonce)
    if blocks is None:
        if read_request(session_id) is None:
            # A concurrent release committed while the status command ran.
            raise SystemExit(0)
        # A newer arm is conservative: do not mutate it using this stale
        # status result, but make the operator-visible reason explicit.
        blocks = 0
    if blocks <= 5:
        reason = report.get("reason") if isinstance(report.get("reason"), str) else "; ".join(fields)
        if not reason:
            reason = ("request marker is malformed or oversized" if not state.editable
                      else "acknowledgement is missing, stale, or has unreviewed rows")
        print(
            f"zmem closeout is armed ({reason}); inspect with: {status_command}; "
            f"after operator confirmation, release with: {release_command}",
            file=sys.stderr,
        )
        raise SystemExit(2)
except SystemExit:
    raise
except Exception:
    raise SystemExit(0)
PYEOF
status=$?
if [ "$status" -eq 2 ]; then
  exit 2
fi
exit 0
