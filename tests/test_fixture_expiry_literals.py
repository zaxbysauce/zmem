"""Keep future-dated test fixtures from silently expiring with the calendar."""

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_LITERAL = "2027-01-01"
TARGETS = (
    "tests/test_state_expiry.py",
    "tests/test_jsonl_sync.py",
    "tests/test_injection_recall.py",
    "tests/test_audit_sync_replay.py",
    "tests/test_live_expiry.py",
    "tests/test_explain_recall.py",
    "tests/test_followup_n11.py",
    "tests/test_jsonl_sync_review_r1.py",
    "tests/test_live_expiry_gate_hardening.py",
    "tests/test_q01_purge.py",
    "tests/test_t03_peer_kinds.py",
)


def find_forbidden_literals():
    """Return bounded hits from the explicit AC4 file set only."""
    hits = []
    for relative_path in TARGETS:
        path = REPO_ROOT / relative_path
        if not path.is_file():
            raise FileNotFoundError(f"AC4 target is missing: {relative_path}")
        with path.open("r", encoding="utf-8") as source:
            for line_number, line in enumerate(source, start=1):
                if FORBIDDEN_LITERAL in line:
                    hits.append((relative_path, line_number))
    return hits


def main():
    try:
        hits = find_forbidden_literals()
    except (OSError, UnicodeError) as exc:
        print(f"FAIL: could not inspect the AC4 fixture files: {exc}")
        return 1

    if hits:
        print(
            f"FAIL: found {len(hits)} hard-coded {FORBIDDEN_LITERAL} "
            "fixture occurrence(s):"
        )
        for relative_path, line_number in hits:
            print(f"  {relative_path}:{line_number}")
        return 1

    print(f"OK: no hard-coded {FORBIDDEN_LITERAL} fixtures in {len(TARGETS)} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
