"""Issue #699: failure evidence survives a backslash; absolute paths do not.

Each report goes through the real client transport, hub tool, engine and store.
Only the MCP SDK is a stand-in (tests/support/fake_mcp_hub.py).

Run: python tests/test_a12_stop_evidence_paths.py
"""

from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-699-"))
atexit.register(shutil.rmtree, _SCRATCH, True)
os.environ["ZMEM_STORE"] = str(_SCRATCH / "guard-pin.sqlite")
os.environ["ZMEM_DATA"] = str(_SCRATCH)

sys.path[:0] = [str(REPO_ROOT / "tests"), str(REPO_ROOT / "tests" / "support"),
                str(SCRIPTS_DIR)]
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)
import fake_mcp_hub  # noqa: E402

NS = "project:evidence699"
REGEX_ERROR = r"re.error: bad escape \d at position 3"
RELATIVE_PATH = r"src\app\main.py:10"


def _hub(name):
    return fake_mcp_hub.fake_hub(
        tempfile.mkdtemp(prefix=name + "-", dir=_SCRATCH), "test-699")


def _contents(store):
    if not Path(store).exists():
        return []
    conn = sqlite3.connect(store)
    try:
        return [row[0] for row in conn.execute(
            "SELECT content FROM memory ORDER BY rowid")]
    finally:
        conn.close()


def test_regex_and_relative_path_recorded():
    texts = (REGEX_ERROR, RELATIVE_PATH)
    with _hub("relative") as hub:
        results = [hub.http().stop_evidence(
            NS, session_id="s%d" % index, count=1,
            details=[{"tool": "Bash", "error": text}])
            for index, text in enumerate(texts)]
        contents = _contents(hub.store)
    assert all(result.get("ok") is True for result in results), results
    assert len(contents) == 2, contents
    for content, text in zip(contents, texts):
        assert "Bash: " + text in content, contents


def test_absolute_path_is_dropped_not_the_report():
    path = r"C:\data\x\secret.txt"
    details = [
        {"tool": "Read", "error": path + " leaked"},
        {"tool": path, "error": "plain failure"},
        "D:/work/client-list.csv is locked",
        {"tool": "Bash", "error": REGEX_ERROR},
    ]
    with _hub("absolute") as hub:
        result = hub.http().stop_evidence(
            NS, session_id="s1", count=4, details=details)
        contents = _contents(hub.store)
        stored = b"".join(item.read_bytes() for item in
                          hub.store.parent.rglob("*") if item.is_file())
    assert result.get("ok") is True, result
    assert len(contents) == 1, contents
    for kept in ("4 failed tool call(s)", "Read: ", "plain failure",
                 "Bash: " + REGEX_ERROR):
        assert kept in contents[0], (kept, contents)
    for part in (b"secret.txt", b"client-list"):
        assert part not in stored, part


def test_refusal_reason():
    # An identity field still refuses the whole report.
    with _hub("refusal") as hub:
        result = hub.http().stop_evidence(
            NS, session_id=r"C:\data\session", count=1,
            details=[{"tool": "Bash", "error": "boom"}])
        contents = _contents(hub.store)
    assert result == {"ok": False, "reason": "hub-refused"}, result
    assert contents == []


def test_identity_fields_still_refuse_paths():
    good = {"namespace": NS, "session_id": "s1", "agent_id": "a1"}
    with _hub("identity") as hub:
        for field in good:
            for value in ("C:\\x\\y", "/srv/x", "..", "a\\b"):
                result = asyncio.run(hub.call(
                    "stop_evidence", count=1, details=[],
                    **{**good, field: value}))
                assert (result.get("error"), result.get("field")) == (
                    "path-shaped-field", field), (field, value, result)
        assert _contents(hub.store) == []


def test_local_failure_keeps_its_reason():
    from fleet import transport

    async def broken(*_args):
        raise RuntimeError("local setup problem")

    http = transport.McpHttp(
        url="http://hub.invalid/mcp", token="test-699", call_fn=broken,
        executor=transport.DeadlineExecutor(), deadline_s=5.0)
    assert http.stop_evidence(NS, session_id="s1", count=1) == {
        "ok": False, "reason": "empty-pool"}


def _home_dirs(value):
    """@U and @h keep home-shaped paths out of this file (test_doc_drift)."""
    if isinstance(value, dict):
        return {key: _home_dirs(item) for key, item in value.items()}
    return value.replace("@U", "Users").replace("@h", "home")


def test_evidence_text_table():
    kept = (
        REGEX_ERROR, RELATIVE_PATH,
        r"invalid escape sequence '\d'",
        r"unterminated character set in [\w-]+\.\d+",
        r"pattern \d\d\d-\d\d failed",
        r"line 3\nre.error: missing )",
        r"src\\app\\main.py:10 in repr form",
        r"[REDACTED_PATH] line 3: bad escape \d",
        "HTTP 500 from https://api.example.test/v1/x",
        "GET /api/v1/users returned 500",
        "ratio 3/4 and a/b/c.py",
        r"src\new\test\run.py:3",
        "https://@h/bob/x is down",
    )
    dropped = (
        r"C:\data\x", "C:/data/x", r"open C:\Program Files\Foo\bar.exe",
        r"cwd=C:\@U\bob", r'{"p": "C:\\@U\\bob"}', r"line\nC:\@U\bob",
        r"\\host\share\x", r"cannot open \\host\share\x",
        r"\\\\host\\share\\x", r"line\n\\host\share\x", r"\\?\C:\x",
        r"\@U\bob\x", r"cannot open \@U\bob\x", r"at \x\secret.txt",
        "/srv/app/x", "open /@h/bob/x", "file:///srv/app/x",
        r"[REDACTED_PATH] Doe\proj\x", r"[REDACTED_PATH] Files (x86)\Foo",
        r"'[REDACTED_PATH] Big Folder\x", r"a\..\b", "a/../b", "..",
        "x" * 190 + r" C:\@U\bob\private",
        r"line\n\\nas\share\x", r"line\n/@h/bob/x", r"line\nD:/work/x",
        "cwd:/@h/bob/x", {"path": "C:\\@U\\bob"},
    )
    with _hub("table") as hub:
        clean = hub.module._path_free_evidence
        for text in map(_home_dirs, kept):
            assert clean(text) == text, text
        for text in map(_home_dirs, dropped):
            assert clean(text) == "[REDACTED_PATH]", text


def _main():
    for name, check in list(globals().items()):
        if name.startswith("test_") and callable(check):
            check()
            print("PASS", name)


if __name__ == "__main__":
    _main()
