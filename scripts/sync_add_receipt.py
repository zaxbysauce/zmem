#!/usr/bin/env python3
"""Copy the confirmed-add rule into the adapters that cannot rely on importing it.

The MCP server and the Hermes plugin are packaged apart from the storelib
helper, and a mixed installation can lack it. Each keeps a generated copy of
``confirmed_add``. Edit only the helper, then run this script. ``--check`` (and
tests/test_add_outcome_followup.py) fail when a copy differs.
"""
import ast
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "skills" / "memory" / "scripts" / "storelib" / "add_outcome.py"
TARGETS = (
    ROOT / "hermes-plugin" / "__init__.py",
    ROOT / "hermes-plugin" / "server" / "mcp_server.py",
)
BEGIN = ("# BEGIN GENERATED confirmed_add. Edit storelib/add_outcome.py, then run\n"
         "# python scripts/sync_add_receipt.py\n")
END = "# END GENERATED confirmed_add\n"


def _rule():
    source = SOURCE.read_text(encoding="utf-8")
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and node.name == "confirmed_add":
            text = ast.get_source_segment(source, node)
            return text.replace("def confirmed_add(", "def _confirmed_add(", 1) + "\n"
    raise SystemExit(f"confirmed_add is missing from {SOURCE}")


def render(text):
    """Return ``text`` with its generated block rewritten from the source."""
    head, begin, rest = text.partition(BEGIN)
    _, end, tail = rest.partition(END)
    if not begin or not end:
        raise SystemExit("generated confirmed_add markers are missing")
    return head + BEGIN + _rule() + END + tail


def drifted():
    """Name the adapters whose copy differs from the source."""
    stale = []
    for target in TARGETS:
        text = target.read_text(encoding="utf-8")
        if render(text) != text:
            stale.append(str(target.relative_to(ROOT)))
    return stale


def main(argv):
    if argv == ["--check"]:
        stale = drifted()
        for name in stale:
            print(f"stale confirmed_add copy: {name}", file=sys.stderr)
        return 1 if stale else 0
    if argv:
        print("usage: sync_add_receipt.py [--check]", file=sys.stderr)
        return 2
    for target in TARGETS:
        data = target.read_bytes().decode("utf-8")
        newline = "\r\n" if "\r\n" in data else "\n"
        text = render(data.replace("\r\n", "\n"))
        target.write_bytes(text.replace("\n", newline).encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
