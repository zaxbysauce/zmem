"""Read a GitHub workflow as data, for the tests that pin the CI lanes.

The tests carry no YAML dependency, so this reads the subset that the workflow
files use: mappings, sequences, quoted and plain scalars, one-line flow lists,
and block scalars. Anything else raises. Every scalar stays a string.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"

_KEY = re.compile(r"""("[^"]*"|'[^']*'|[^\s"'#\[{&*!|>-][^:#]*?)\s*:(?:\s+(.*))?$""")
_TEST_FILE = re.compile(r"\btests/test_\w+\.py\b(?!::)")


def _scalar(text: str):
    text = text.strip()
    if text.startswith('"'):
        return json.JSONDecoder().raw_decode(text)[0]
    if text.startswith("'"):
        return re.match(r"'((?:[^']|'')*)'", text)[1].replace("''", "'")
    text = re.split(r"\s+#", text)[0]
    if text.startswith("["):
        if not text.endswith("]"):
            raise ValueError(f"flow list over several lines: {text!r}")
        return [_scalar(part) for part in text[1:-1].split(",") if part.strip()]
    if text[:1] in tuple("{&*!%@`"):
        raise ValueError(f"unsupported YAML: {text!r}")
    return text


class _Reader:
    def __init__(self, text: str):
        self.lines = text.splitlines()
        self.at = 0

    def peek(self):
        """(indent, text) of the next line with content, or (-1, '')."""
        while self.at < len(self.lines):
            line = self.lines[self.at]
            body = line.strip()
            if body and not body.startswith("#"):
                return len(line) - len(line.lstrip(" ")), body
            self.at += 1
        return -1, ""

    def node(self, indent: int):
        return (self.sequence if self.peek()[1].startswith("- ")
                else self.mapping)(indent)

    def sequence(self, indent: int) -> list:
        out = []
        while self.peek()[0] == indent and self.peek()[1].startswith("- "):
            # "- key: value" is the first line of a mapping two columns in.
            line = self.lines[self.at]
            self.lines[self.at] = line[:indent] + " " + line[indent + 1:]
            inner, body = self.peek()
            if _KEY.match(body):
                out.append(self.mapping(inner))
            else:
                out.append(_scalar(body))
                self.at += 1
        return out

    def mapping(self, indent: int) -> dict:
        out = {}
        while self.peek()[0] == indent:
            body = self.peek()[1]
            match = _KEY.match(body)
            if not match:
                raise ValueError(f"line {self.at + 1}: not a key: {body!r}")
            key, value = _scalar(match[1]), (match[2] or "").strip()
            if key in out:
                raise ValueError(f"line {self.at + 1}: duplicate key {key!r}")
            self.at += 1
            if value[:1] in ("|", ">"):
                out[key] = self.block(indent, value[0])
            elif value and not value.startswith("#"):
                out[key] = _scalar(value)
            else:
                below, text = self.peek()
                nested = below > indent or (below == indent and text.startswith("- "))
                out[key] = self.node(below) if nested else None
        if self.peek()[0] > indent:
            raise ValueError(f"line {self.at + 1}: unexpected indentation")
        return out

    def block(self, indent: int, style: str) -> str:
        rows = []
        while self.at < len(self.lines):
            line = self.lines[self.at]
            if line.strip() and len(line) - len(line.lstrip(" ")) <= indent:
                break
            rows.append(line)
            self.at += 1
        while rows and not rows[-1].strip():
            rows.pop()
        first = next((row for row in rows if row.strip()), "")
        width = len(first) - len(first.lstrip(" "))
        rows = [row[width:] for row in rows]
        return (" " if style == ">" else "\n").join(rows) + "\n"


def parse(text: str) -> dict:
    reader = _Reader(text)
    document = reader.node(0)
    if reader.peek() != (-1, ""):
        raise ValueError(f"line {reader.at + 1}: text after the document")
    return document


def ci_jobs() -> dict:
    return parse(CI_YML.read_text(encoding="utf-8"))["jobs"]


def commands(step: dict) -> list[str]:
    """The shell lines of a step. Comments are dropped, continuations joined."""
    text = re.sub(r"\\\n\s*", " ", step.get("run") or "")
    lines = [line.strip() for line in text.splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def python_test_files(step: dict) -> set[str]:
    """The whole test files that the step gives to Python by name.

    A text that echo prints is not a run, and neither is one test of a file
    (``file::test``).
    """
    found = set()
    for line in commands(step):
        if line.startswith(("echo ", "printf ")):
            continue
        for call in re.findall(r"\bpython3?\b([^|;&]*)", line):
            found.update(_TEST_FILE.findall(call))
    return found


def python_test_nodes(step: dict) -> dict[str, set[str]]:
    """The single tests (``file::test``) that the step runs, per file."""
    nodes: dict[str, set[str]] = {}
    for line in commands(step):
        if line.startswith(("echo ", "printf ")) or "python" not in line:
            continue
        for path, name in re.findall(r"\b(tests/test_\w+\.py)::(\w+)", line):
            nodes.setdefault(path, set()).add(name)
    return nodes


def bash() -> str:
    """A bash that can run a workflow step. Windows needs the one from Git."""
    if os.name == "nt":
        for variable in ("ProgramFiles", "ProgramFiles(x86)"):
            path = Path(os.environ.get(variable) or "missing", "Git", "bin", "bash.exe")
            if path.is_file():
                return str(path)
        raise RuntimeError("Git Bash is required; the WSL stub cannot run a step")
    found = shutil.which("bash")
    if not found:
        raise RuntimeError("bash is required")
    return found
