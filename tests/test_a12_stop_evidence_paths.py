"""Issue #699: failure evidence survives a backslash; absolute paths do not.

Each report goes through the real client transport, hub tool, engine and store.
Only the MCP SDK is a stand-in (tests/support/fake_mcp_hub.py).

Run: python tests/test_a12_stop_evidence_paths.py
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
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


def _client(text):
    """The error text that the client sends for one failed tool call."""
    from fleet import broker
    from storelib import mine

    saved = mine._failures_from_transcript
    mine._failures_from_transcript = lambda _path: (
        [{"tool": "Bash", "error": text}], [])
    try:
        details, _total = broker._extract_evidence(
            {"transcript_path": "t"}, agent=False)
    finally:
        mine._failures_from_transcript = saved
    return details[0]["error"]


def _leaks(secret, text):
    return any(secret[start:start + 8] in text
               for start in range(len(secret) - 7))


def _home_dirs(value):
    """@U and @h keep home-shaped paths out of this file (test_doc_drift)."""
    if isinstance(value, dict):
        return {key: _home_dirs(item) for key, item in value.items()}
    return value.replace("@U", "Users").replace("@h", "home")


def test_evidence_text_table():
    kept = (
        r"bad escape \d", r"re.error: bad escape \d at position 3 in \d+\.",
        r"src\app\main.py:10",
        r"invalid escape sequence '\d'",
        r"unterminated character set in [\w-]+\.\d+", r"set [\w-a-z]", r"[\\w-]+",
        r"pattern \d\d\d-\d\d failed", r"\d\d-\d\d", r"line 3\nre.error: missing )",
        r"src\\app\\main.py:10 in repr form", r"[REDACTED_PATH] line 3: bad escape \d",
        "HTTP 500 from https://api.example.test/v1/x", "GET /api/v1/users returned 500",
        "ratio 3/4 and a/b/c.py", r"src\new\test\run.py:3", "https://@h/bob/x is down",
        r"port:\d+", r"Error:\nfoo", r"key:\t1", r"'\bfoo\b'", r"'\\bfoo\\b'", r"\tfoo\n", r"\\tfoo\\n",
        r"bad \\d in \\w+\\.x", r"[REDACTED_PATH] line 3 in src\app\x.py",
        r"Error:\nfoo\nbar", r"failed\r\nfoo\r\nbar", r"Error:\r\n\tfoo", r"call last)\nfoo\nbar",
        r"'\nTraceback (most recent call last):\n  File'", r"Error:\\nfoo\\nbar",
        r"\u0041bc", r"(\d+)\s+(\w+)", r"^\.py$ and \.\w+\.",
        "expected </div> or <br />", "n/a and/or yes", "Cannot find module '@/components/x'",
        "schema #/definitions/x", "../x/y and ./a/b", r"..\x\y", r"\p{L}\1\2 \k<name>",
        "https://example.test:8080/a?b=c/d", r"glob **/x.py and src/*/y", r"\d+\sitems",
        r"\.py\b", r"foo\.bar\nbaz", r"(\w+)\t(\d+)\r\n", r"\\d{4}-\\d{2}", r"a\nb\nc", r"\s*=\s*",
        r"\d", r"\w+", r"\\n", r"foo:\\nbar\\nbaz qux", r"at 3 \nTraceback ends", r"x\n\tat com.acme.Foo", r"re \bfoo\b", r"it\'s here", r'{"a": "b\"c"}', "3 / 4", "I/O error", "TCP/IP 10/20", "2026-12-24 10:30:00 WARN x:1",
        "[REDACTED_PATH]: No such file in src/app", r"'[REDACTED_PATH]' not in src\app",
    )
    dropped = (
        r"C:\data\x", "C:/data/x", r"open C:\Program Files\Foo\bar.exe", r"cwd=C:\@U\bob",
        r'{"p": "C:\\@U\\bob"}', r"line\nC:\@U\bob", r"\\host\share\x", r"cannot open \\host\share\x",
        r"\\\\host\\share\\x", r"line\n\\host\share\x", r"\\?\C:\x", r"\\.\pipe\x", r"\@U\bob\x",
        r"cannot open \@U\bob\x", r"at \x\secret.txt", "/srv/app/x", "open /@h/bob/x",
        "file:///srv/app/x", r"[REDACTED_PATH] Doe\proj\x", r"[REDACTED_PATH] Files (x86)\Foo",
        r"'[REDACTED_PATH] Big Folder\x", "[REDACTED_PATH] Doe/proj/x", r"a\..\b", "a/../b", "..",
        "x" * 190 + r" C:\@U\bob\private", r"line\n\\nas\share\x", r"line\n/@h/bob/x",
        r"line\nD:/work/x", "cwd:/@h/bob/x", {"path": "C:\\@U\\bob"},
        r")\@U\bob\x", r"]\@U\bob\x", r"C:@U\bob\x", r"\Program Files\x", r"open \Program Files\x",
        r"\secret.txt", r"open \secret.txt", r"%USERPROFILE%\x", r"open \\srv", r"open \\nas", "open /srv/app/x",
        "cat /etc/passwd", "read /data/client/x failed", "in /c/@U/bob/x now", r"openC:\@U\bob",
        r"\notes.txt", r"open \notes.txt", r"open \temp\reports", r"open \reports\x", r"open \reports\notes",
        r"open \new folder\x", r"\data files\x", r"\s\share", r"\\s\share", r"open \\10.0.0.1\x",
        r"-I/usr/include", "GET /@h/bob/x", r'"\/srv\/app\/x"', "//srv/share/x", "x</srv/app/x",
        r"$env:TEMP\x", "~/x", ")/srv/app", "/bin/sh: 1: foo: not found", r"line\n/srv/x", r"line\n\data\x",
        r"cwd:\\nas\temp", r"[\\team\news]", r"[\team\news]", r"\backup", r"\tools", r"\hr", r"*\@U\bob", r"}\@U\bob",
        r"open \nas\.git", r"(\\nas\new", r"open \backup", r"open \tools now", r"/x", r"cwd:\\new folder\temp", r"cwd:\\\\nas\\temp",
        r"\Документы\x", r"\2024 reports\x", r"\.ssh\id_rsa", r"\$Recycle.Bin\S-1", r"C:Program Files\x", "scp me@host:/srv/x",
        "denied: '/etc'", "a,/etc/passwd", "+/etc/passwd", "@/@h/bob/x", r"C:\\data", r"_C:\data\x", r"路径C:\data\x",
    )
    with _hub("table") as hub:
        clean = hub.module._path_free_evidence
        for text in map(_home_dirs, kept):
            assert clean(text) == text, text
        for text in map(_home_dirs, dropped):
            assert clean(text) == "[REDACTED_PATH]", text


def test_terminal_codes_do_not_hide_a_path():
    esc = "\x1b"
    path = "/@h/bob/x.js"
    dropped = (
        esc + "[4m" + path + esc + "[24m", esc + "[4mC:\\new\\tools\\bob",
        esc + "[4m\\\\srv\\share\\bob", esc + "[1;4;38;5;12m" + path,
        esc + "[4m" + esc + "[36m" + path, esc + "[2K" + path,
        esc + "[?25l" + path, esc + "(B" + path, esc + "7" + path,
        "\x9b4m" + path, "[4m" + path, "[1m[4m" + path,
        r"\x1b[4m" + path, r"\u001b[4m" + path, r"\033[4m" + path,
        "1:" + esc + "[4m" + path, "open" + esc + "[4m" + path,
        "/ho" + esc + "[1mme/bob/x", "C:" + esc + "[1m\\data\\bob",
        esc + "]8;;https://x.test/a" + esc + "\\" + path,
        esc + "]8;;https://x.test/a\x07" + path, esc + "[4" + path,
        esc + "[" + path, esc + "[C:\\data\\bob", esc + "C:\\data\\bob",
    )
    hub_only = (
        esc + "[36m/data/client/x.js", "out" + esc + "[4m\\data\\x",
        esc + "[4m\\data\\x", esc + "]8;;file://" + path,
        esc + "[3" + esc + "[0m1m/data/client/x",
    )
    kept = (
        (esc + "[31mbad escape \\d" + esc + "[0m", r"bad escape \d"),
        (esc + "[2msrc/" + esc + "[22m" + esc + "[1mapp.js" + esc + "[0m",
         "src/app.js"),
        (r"\x1b[31mred\x1b[0m", "red"), (r"\033[31mred", "red"),
        ("50% done" + esc + "[K", "50% done"),
        (esc + "[1mGET /api/v1/users" + esc + "[0m 500",
         "GET /api/v1/users 500"),
        ("set [0-9;]m and a[3m b", "set [0-9;]m and a[3m b"),
        (esc + "]8;;file://" + path + "\x07docs" + esc + "]8;;\x07", "docs"),
    )

    with _hub("terminal") as hub:
        clean = hub.module._path_free_evidence
        for text in map(_home_dirs, dropped):
            assert "bob" not in _client(text), (ascii(text), _client(text))
            assert clean(text) == "[REDACTED_PATH]", ascii(text)
        for text in map(_home_dirs, hub_only):
            assert clean(text) == "[REDACTED_PATH]", ascii(text)
            assert clean(_client(text)) == "[REDACTED_PATH]", ascii(text)
        for text, shown in kept:
            text = _home_dirs(text)
            assert _client(text) == shown, (ascii(text), _client(text))
            assert clean(text) == shown, (ascii(text), clean(text))


def test_terminal_codes_do_not_hide_a_token():
    body = "A1B2C3D4E5F6G7H8"
    tokens = ("AK" + "IA" + body, "AI" + "za" + body * 2 + "J9K",
              "ghp_" + "a1B2c3D4e5" * 4, "sk-" + "a1B2c3D4e5" * 3,
              "0f1e2d3c" * 5)
    with _hub("token") as hub:
        clean = hub.module._path_free_evidence
        for token in tokens:
            half = len(token) // 2
            for code in ("\x1b[0m", "\x1b[1;31m", "\x9b0m", r"\x1b[0m",
                         r"\033[0m"):
                for text in (token + code + "foo", code + token,
                             "foo" + code + token, code + token + code,
                             token[:half] + code + token[half:]):
                    for shown in (_client(text), clean(text)):
                        assert not _leaks(token, shown), (ascii(text), shown)
            # The cut at the read limit must not leave the start of a token.
            text = "\x1b[0m" * 995 + token
            for shown in (_client(text), clean(text)):
                assert not _leaks(token, shown), shown


def test_no_secret_shape_gets_past_the_evidence_rules():
    """What the plain redaction hides, the evidence text must hide too."""
    import redaction

    word = "s3cr3tPassw0rd" * 2
    basic = base64.b64encode(("user:" + word).encode("ascii")).decode("ascii")
    samples = (
        ("password=", word, ""), ("pass=", word, ""),
        ("Bearer ", word, ""), ("Basic ", basic, ""),
        ("-----BEGIN " + "PRIVATE KEY-----\n", word,
         "\n-----END " + "PRIVATE KEY-----"),
        ("", "ghp_" + "a1B2c3D4e5" * 4, ""),
        ("", "github_pat_" + "a1B2c3D4e5" * 3, ""),
        ("", "xoxb-" + "a1B2c3D4e5" * 2, ""),
        ("", "sk-ant-" + "a1B2c3D4e5" * 3, ""),
        ("", "sk-proj-" + "a1B2c3D4e5" * 3, ""),
        ("", "sk-" + "a1B2c3D4e5" * 3, ""),
        ("", "AK" + "IA" + "A1B2C3D4E5F6G7H8", ""),
        ("", "AI" + "za" + "A1B2C3D4E5F6G7H8" * 2 + "J9K", ""),
        ("", "eyJ" + "a1B2c3D4e5" * 4 + "." + "f6G7h8I9j0" * 2, ""),
        ("", "a1B2c3D4e5" * 5, ""), ("", "0f1e2d3c" * 4, ""),
        ("sshpass -p ", word, ""), ("--password=", word, ""),
        ("mysql -p", word, ""),
        ("https://user:", word, "@db.example.test"),
        # Issue #758.
        ('"password": "', word, '"'), (r'{\"password\": \"', word, r'\"}'),
        ("\\n", "ghp_" + "a1B2c3D4e5" * 4, ""),
        ("", "glpat-" + "a1B2c3D4e5" * 2, ""),
        ("", "npm_" + "a1B2c3D4e5" * 4, ""),
        ("", "AS" + "IA" + "A1B2C3D4E5F6G7H8", ""),
        ("", "hf_" + "a1B2c3D4e5" * 4, ""),
        ("", "sk_" + "live_" + "a1B2c3D4e5" * 3, ""),
        ("", "xapp-1-A1B2C3D4E5-1234567890123-" + "a1B2c3D4e5" * 4, ""),
        ("", "SG." + "a1B2c3D4e5" * 2 + "." + "a1B2c3D4e5" * 4, ""),
        ("", "pypi-" + "a1B2c3D4e5" * 6, ""),
        ("", "dop_v1_" + "0f1e2d3c" * 8, ""),
        ("", "shpat_" + "0f1e2d3c" * 4, ""),
        ("", "ya29." + "a1B2c3D4e5" * 5, ""),
        ("", "ATATT3x" + "a1B2c3D4e5" * 5, ""),
    )
    for pattern in redaction.SECRET_PATTERNS:
        if pattern not in redaction.SECRET_REFUSAL_PATTERNS:
            assert any(pattern.search("".join(sample)) for sample in samples), (
                pattern.pattern)
    # Some shapes share one pattern, and each needs its own sample.
    for shape in redaction._TOKEN_SHAPES + redaction._MORE_TOKEN_SHAPES:
        assert any(re.match(shape, secret) for _head, secret, _tail in samples), shape

    codes = ("\x1b[0m", "\x1b[38;5;12m", "\x1b[K", "\x1b[", "\x1b[4", "\x1b",
             "\x1b7", "\x1b(B", "\x9b0m", "\x1b]8;;https://x.test/a\x07",
             r"\x1b[0m", r"\033[0m", "\0", "\x1b[38;5;12m ")
    hidden = 0
    with _hub("sweep") as hub:
        clean = hub.module._path_free_evidence
        for head, secret, tail in samples:
            half = len(secret) // 2
            for code in codes:
                for middle in (
                        code + head + secret + tail, head + code + secret + tail,
                        head + secret[:half] + code + secret[half:] + tail,
                        head + secret + code + tail, head + secret + tail + code):
                    for text in (middle, "x" + middle, middle + "foo",
                                 middle + "9 ", "x" + middle + " foo"):
                        plain = redaction.redact_training_text(text)[0]
                        if _leaks(secret, plain):
                            continue
                        hidden += 1
                        for shown in (_client(text), clean(text)):
                            assert not _leaks(secret, shown), (
                                ascii(text), shown)
    assert hidden > 1000, hidden


def test_plain_redaction_keeps_terminal_codes():
    import redaction

    for text in (r"use \033[0m to reset", "limit [10m/s]", "\x1b[1mbold\x1b[0m"):
        assert redaction.redact_training_text(text) == (text, 0), ascii(text)


def test_path_search_time_is_bounded():
    import redaction

    units = ("\x1b", "\x1b[", "\x1b[4m", "\x1b]", "\x1b]8;;a", "\x1b7", "\x9b",
             "[1m", "[;", r"\x1b[", r"\x1b]", "\\", "/", "C:", "a", r"\n")
    with _hub("time") as hub:
        clean = hub.module._path_free_evidence
        for first in units:
            for second in units:
                for check in (clean, redaction.strip_terminal_codes):
                    started = time.perf_counter()
                    check((first + second) * 50000)
                    spent = time.perf_counter() - started
                    assert spent < 3, (ascii(first + second), spent)


def _main():
    for name, check in list(globals().items()):
        if name.startswith("test_") and callable(check):
            check()
            print("PASS", name)


if __name__ == "__main__":
    _main()
