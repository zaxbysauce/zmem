"""Offline exclusion proof, NOT a matrix pass or workflow override.

Use trusted, separately verified artifact downloads from the CI Ubuntu test
job and the three Windows container Python jobs, not PR-head labels. Example:
  python scripts/ci/paired.py SHA LINUX_RUN:ATTEMPT WIN_RUN:ATTEMPT \
    linux-artifact win1/paired win2/paired win3/paired
Each Windows directory is the paired/ child of its own extracted artifact.
Only the listed direct unittest files can supply positive proof. Other skip
logs are blockers. Check job outcomes and native receipts separately.
"""
import argparse
import ast
from pathlib import Path
import re
import sys

# Explicit per-case review only: (filename.py.log, full unittest ID, exact reason).
# Empty pending actual paired receipts. Never infer permission from reason text.
REVIEWED = frozenset()


def read(root, lane, sha, attempt):
    lines = (root / "manifest").read_text(encoding="utf-8").splitlines()
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or not re.fullmatch(r"[1-9]\d*:[1-9]\d*", attempt):
        raise ValueError("expected full checkout SHA and run:attempt")
    if not lines or lines[0] != f"{lane} {sha} {attempt.replace(':', ' ')}" or lines[-1] != "END 0":
        raise ValueError(f"{root}: wrong provenance, incomplete loop or native failure")
    logs = {}
    for line in lines[1:-1]:
        m = re.fullmatch(r"(test_[\w.-]+\.py\.log) 0", line)
        if not m or m[1] in logs:
            raise ValueError(f"{root}: bad, failed or duplicate receipt: {line!r}")
        logs[m[1]] = (root / m[1]).read_text(encoding="utf-8")
    if not logs or set(logs) != {f.name for f in root.glob("*.log")}:
        raise ValueError(f"{root}: missing or unindexed logs")
    return logs


def parse(log):
    # unittest -v: identity, optionally a first docstring line, then result.
    # Never guess attribution through noisy output, subtests or a partial footer.
    log = log.replace("\r\n", "\n")
    footer = re.search(r"\n-{6,}\nRan ([1-9]\d*) tests? in [0-9.]+s\n\n"
                       r"OK(?: \(skipped=([1-9]\d*)\))?\n(?:CHECK-PASS\n)?\Z", log)
    if not footer:
        raise ValueError("no complete ordinary unittest footer")
    body = log[:footer.start()].strip("\n")
    rows = {}
    while body:
        m = re.match(r"(test\w*) \((__main__\.[\w.]+\.\1)\)(?:\n[^\n]*)? \.\.\. "
                     r"(ok|skipped [^\n]+)(?:\n|\Z)", body)
        if not m or m[2] in rows:
            raise ValueError(f"ambiguous or duplicate result near {body[:120]!r}")
        reason = None
        if m[3] != "ok":
            reason = ast.literal_eval(m[3][8:])
            if not isinstance(reason, str) or not reason:
                raise ValueError("missing reason")
        rows[m[2]] = reason
        body = body[m.end():]
    if len(rows) != int(footer[1]) or sum(x is not None for x in rows.values()) != int(footer[2] or 0):
        raise ValueError("identity count or skip count disagrees with footer")
    return rows


def check(linux, windows, reviewed):
    errors = []
    for name, log in sorted(windows.items()):
        try:
            rows = parse(log)
            peer = parse(linux.get(name, ""))
            if rows.keys() != peer.keys():
                errors.append(f"{name}: differing identities: {sorted(rows.keys() ^ peer.keys())}")
            for identity, reason in rows.items():
                if reason is None:
                    continue
                key = name, identity, reason
                passed = identity in peer and peer[identity] is None
                print(f"{key!r} ordinary_linux_pass={passed} reviewed={key in reviewed}")
                if not passed or key not in reviewed:
                    errors.append(f"unproven exclusion: {key!r}")
        except (ValueError, SyntaxError) as exc:
            errors.append(f"{name}: {exc}")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sha")
    parser.add_argument("linux_attempt")
    parser.add_argument("windows_attempt")
    parser.add_argument("linux", type=Path)
    parser.add_argument("windows", type=Path, nargs=3)
    args = parser.parse_args()
    linux = read(args.linux, "linux", args.sha, args.linux_attempt)
    windows = {}
    for i, root in enumerate(args.windows, 1):
        shard = read(root, f"python-{i}", args.sha, args.windows_attempt)
        if windows.keys() & shard.keys():
            raise ValueError("duplicate file across Windows shards")
        windows.update(shard)
    inventory = Path(__file__).with_name("paired-files.txt").read_text().splitlines()
    expected = {Path(f).name + ".log" for f in inventory}
    if not expected or len(expected) != len(inventory) or linux.keys() != expected or windows.keys() != expected:
        raise ValueError(f"missing files or unclassified skips: Linux {linux.keys() ^ expected}, "
                         f"Windows {windows.keys() ^ expected}")
    errors = check(linux, windows, REVIEWED)
    for error in errors:
        print(error, file=sys.stderr)
    print(f"{len(expected)} paired files; {len(errors)} blockers")
    return int(bool(errors))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        sys.exit(str(error))
