"""Run a contract suite once the durable capture surface is present."""
from pathlib import Path
import subprocess
import sys

SUITES = {
    "enqueue": ["test_capture_backlog_enqueue.py"],
    "enqueue-failure": ["test_capture_backlog_enqueue.py", "-k", "enqueue_failure"],
    "replay": ["test_capture_backlog_replay.py"],
    "quarantine": ["test_capture_backlog_quarantine.py"],
    "bounds": ["test_capture_backlog_bounds.py"],
}

if len(sys.argv) != 2 or sys.argv[1] not in SUITES:
    raise SystemExit("choose a capture backlog acceptance suite")
root = Path(__file__).resolve().parents[2]
backlog = root / "skills/memory/scripts/storelib/capture_backlog.py"
if not backlog.is_file():
    print("NEW_SURFACE_ABSENT: durable capture backlog")
    raise SystemExit(127)

suite, *options = SUITES[sys.argv[1]]
command = [sys.executable, "-B", "-X", "utf8", str(root / "tests" / suite), *options]
raise SystemExit(subprocess.run(command, cwd=root).returncode)
