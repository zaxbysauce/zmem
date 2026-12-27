"""Issue #730: "nothing found" and "nothing readable" look different.

Run: python tests/test_a12_miner_yield.py
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
STORE_PY = REPO / "skills" / "memory" / "scripts" / "store.py"
KEYS = ("files_seen", "turns_parsed", "lines_skipped")
SECRET_WORD = "zebracontent"


def _run(data: str, args: list, stdin: str = None):
    env = dict(os.environ, ZMEM_DATA=data, ZMEM_AUTO_RETAIN="1",
               ZMEM_CAPTURE="1")
    env.pop("ZMEM_STORE", None)
    result = subprocess.run(
        [sys.executable, str(STORE_PY), *args], env=env, input=stdin,
        capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    return result


def _warnings(stderr: str) -> list:
    return [line for line in stderr.splitlines() if "warning:" in line]


def _counts(payload: dict) -> tuple:
    return tuple(payload.get(key) for key in KEYS)


def _write(folder: Path, name: str, lines: list) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(
        "".join(line + "\n" for line in lines), encoding="utf-8")


def _turn(role: str, text: str) -> str:
    return json.dumps({"type": role, "message": {
        "role": role, "content": text}})


RETAIN = ["--namespace", "project:a12", "--session", "s", "--host", "claude"]


def test_counts_present():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "t"
        _write(root / "proj", "a.jsonl", [
            _turn("user", "hello there"), _turn("assistant", "hi"),
            json.dumps({"type": "summary"}), "not json"])
        args = ["mine-history", "--transcript-dir", str(root),
                "--all-projects", "--json"]
        for extra in ([], ["--queue"], ["--queue"]):
            result = _run(tmp, args + extra)
            assert _counts(json.loads(result.stdout)) == (1, 2, 1), result.stdout
            assert not _warnings(result.stderr), result.stderr
        text = _run(tmp, args[:-1]).stdout
        assert "files_seen=1 turns_parsed=2 lines_skipped=1" in text, text

        archive = Path(tmp) / "opencode"
        _write(archive, "s.jsonl", [json.dumps({
            "info": {"id": "1", "role": "user"},
            "parts": [{"type": "text", "text": "hello there"}]})])
        result = _run(tmp, ["mine-history", "--source", "opencode",
                            "--transcript-dir", str(archive), "--json"])
        assert _counts(json.loads(result.stdout)) == (1, 1, 0), result.stdout

        row = json.dumps({
            "evidence_id": "e-1", "text": "Remember: use staged deploys",
            "timestamp": "2026-09-10T10:00:00Z", "session": "s",
            "namespace": "project:a12", "host": "claude", "kind": "explicit"})
        result = _run(tmp, ["retain"] + RETAIN, stdin=row + "\nnot json\n")
        payload = json.loads(result.stdout)
        assert _counts(payload) == (1, 1, 1), result.stdout
        assert payload["count"] == 1 and payload["ok"] is True
        assert not _warnings(result.stderr), result.stderr


def test_warns_on_unreadable_source():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "t"
        foreign = json.dumps({"tool": "Shell", "text": SECRET_WORD})
        _write(root / "proj", "a.jsonl", [foreign])
        _write(root / "proj", "b.jsonl", [foreign])

        def check(result, source, counts):
            assert _counts(json.loads(result.stdout)) == counts, result.stdout
            (warning,) = _warnings(result.stderr)
            assert source in warning, warning
            assert SECRET_WORD not in result.stderr, result.stderr

        check(_run(tmp, ["mine-history", "--transcript-dir", str(root),
                         "--all-projects", "--json"]), "claude", (2, 0, 2))

        archive = Path(tmp) / "opencode"
        _write(archive, "s.jsonl", [json.dumps(
            {"info": {"id": "1", "role": "assistant"}, "parts": []})])
        check(_run(tmp, ["mine-history", "--source", "opencode",
                         "--transcript-dir", str(archive), "--json"]),
              "opencode", (1, 0, 1))

        check(_run(tmp, ["retain"] + RETAIN, stdin=foreign + "\n"),
              "claude", (1, 0, 1))

        adapted = _run(tmp, ["retain-adapt", "--input", "-"] + RETAIN,
                       stdin=foreign + "\n")
        assert adapted.stdout == ""
        (warning,) = _warnings(adapted.stderr)
        assert "claude" in warning and SECRET_WORD not in adapted.stderr


def test_invalid_timestamp_is_not_a_turn():
    with tempfile.TemporaryDirectory() as tmp:
        row = json.dumps({
            "evidence_id": "e", "text": "Remember: use staged deploys",
            "timestamp": "bad", "session": "s", "namespace": "project:a12",
            "host": "claude"})
        result = _run(tmp, ["retain"] + RETAIN, stdin=row + "\n")
        assert _counts(json.loads(result.stdout)) == (1, 0, 1), result.stdout
        assert len(_warnings(result.stderr)) == 1, result.stderr


def test_adapter_counts():
    with tempfile.TemporaryDirectory() as tmp:
        cases = {
            "codex": ("MEMORY.md", [
                "# User preferences", "- use uv always", "# Other", "- zz"],
                (1, 1, 1)),
            "hermes": ("s.jsonl", [
                json.dumps({"role": "user", "content": "hello there"}),
                "nope", json.dumps({"role": "user", "content": [1]})],
                (1, 1, 2)),
            "deepseek": ("s.jsonl", [
                json.dumps({"format": "dsh-session-export", "version": 1}),
                json.dumps({"type": "assistant/message", "data": {}})],
                (1, 1, 0)),
        }
        for source, (name, lines, expected) in cases.items():
            folder = Path(tmp) / source
            _write(folder, name, lines)
            target = folder / name if source == "codex" else folder
            result = _run(tmp, ["mine-history", "--source", source,
                                "--transcript-dir", str(target), "--json"])
            counts = _counts(json.loads(result.stdout))
            assert counts == expected, (source, result.stdout)


def test_undecodable_transcript_has_no_turns():
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "t" / "proj"
        folder.mkdir(parents=True)
        (folder / "a.jsonl").write_bytes(
            (_turn("user", "hello there") + "\n").encode("utf-8") + b"\xff\n")
        result = _run(tmp, ["mine-history", "--transcript-dir",
                            str(folder.parent), "--all-projects", "--json"])
        assert _counts(json.loads(result.stdout)) == (1, 0, 2), result.stdout


def test_transcript_the_miner_refuses_has_no_turns():
    """A bad last byte makes the miner skip the file, so no turn was read."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "t" / "proj"
        folder.mkdir(parents=True)
        (folder / "a.jsonl").write_bytes(
            (_turn("user", "hello there") + "\n").encode("utf-8") + b"\xff")
        result = _run(tmp, ["mine-history", "--transcript-dir",
                            str(folder.parent), "--all-projects", "--json"])
        payload = json.loads(result.stdout)
        assert payload["scanned"]["skipped"] == 1, result.stdout
        assert _counts(payload) == (1, 0, 2), result.stdout
        assert len(_warnings(result.stderr)) == 1, result.stderr


def test_record_without_readable_content_is_not_a_turn():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "t"
        unreadable = [None, 5, "", [], ["no, use uv not pip"]]
        _write(root / "proj", "a.jsonl", [
            json.dumps({"type": "user", "message": {"content": content}})
            for content in unreadable] + [json.dumps({"type": "user"})])
        result = _run(tmp, ["mine-history", "--transcript-dir", str(root),
                            "--all-projects", "--json"])
        assert _counts(json.loads(result.stdout)) == (1, 0, 6), result.stdout
        assert len(_warnings(result.stderr)) == 1, result.stderr


def test_rejection_without_a_message_is_a_turn():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "t"
        _write(root / "proj", "a.jsonl", [json.dumps({
            "type": "user", "toolUseResult": "The user doesn't want to "
                                             "proceed with this tool use."})])
        result = _run(tmp, ["mine-history", "--transcript-dir", str(root),
                            "--all-projects", "--json"])
        payload = json.loads(result.stdout)
        assert len(payload["rejections"]) == 1, result.stdout
        assert _counts(payload) == (1, 1, 0), result.stdout
        assert not _warnings(result.stderr), result.stderr


def test_tool_turn_and_rejection_are_turns():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "t"
        _write(root / "proj", "a.jsonl", [
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "1", "name": "Bash"}]}}),
            json.dumps({"type": "user", "message": {"content": None},
                        "toolUseResult": "The user doesn't want to proceed "
                                         "with this tool use."})])
        result = _run(tmp, ["mine-history", "--transcript-dir", str(root),
                            "--all-projects", "--json"])
        payload = json.loads(result.stdout)
        assert len(payload["rejections"]) == 1, result.stdout
        assert _counts(payload) == (1, 2, 0), result.stdout
        assert not _warnings(result.stderr), result.stderr


def _drive(tmp: str, host: str, text: str) -> tuple:
    """Run the hook driver on one payload: (counts, stderr lines)."""
    transcript = Path(tmp) / "t.jsonl"
    transcript.write_text(text, encoding="utf-8")
    env = dict(os.environ, ZMEM_DATA=tmp, ZMEM_AUTO_RETAIN="1",
               ZMEM_CAPTURE="1")
    env.pop("ZMEM_STORE", None)
    result = subprocess.run(
        [sys.executable, str(REPO / "hooks/lib/zmem-retain-process.py"),
         "--transcript", str(transcript), *RETAIN[:-1], host],
        env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
    return _counts(json.loads(result.stdout)), result.stderr.splitlines()


def test_hook_driver_warns_once_on_malformed_input():
    with tempfile.TemporaryDirectory() as tmp:
        counts, lines = _drive(
            tmp, "claude", "not json %s\n{cut\n" % SECRET_WORD)
        assert counts == (1, 0, 2), (counts, lines)
        assert len(lines) == 1, lines
        assert "warning: no turns read from 2 claude" in lines[0], lines
        assert SECRET_WORD not in lines[0], lines


def test_hook_driver_is_quiet_on_empty_input():
    with tempfile.TemporaryDirectory() as tmp:
        # DeepSeek sends an empty list after a turn with no user message.
        for host, text in (("claude", "\n"),
                           ("deepseek", '{"session_id":"s","messages":[]}')):
            _, lines = _drive(tmp, host, text)
            assert lines == [], (host, lines)


def test_hook_driver_counts_an_unreadable_transcript():
    with tempfile.TemporaryDirectory() as tmp:
        transcript = Path(tmp) / "t.jsonl"
        transcript.write_text(
            json.dumps({"tool": "x", "text": SECRET_WORD}) + "\n",
            encoding="utf-8")
        env = dict(os.environ, ZMEM_DATA=tmp, ZMEM_AUTO_RETAIN="1",
                   ZMEM_CAPTURE="1")
        env.pop("ZMEM_STORE", None)
        result = subprocess.run(
            [sys.executable, str(REPO / "hooks/lib/zmem-retain-process.py"),
             "--transcript", str(transcript)] + RETAIN,
            env=env, capture_output=True, text=True, encoding="utf-8",
            timeout=60)
        assert _counts(json.loads(result.stdout)) == (1, 0, 1), (
            result.stdout, result.stderr)
        assert _warnings(result.stderr), result.stderr


def test_hermes_hook_forwards_adapter_warning():
    spec = importlib.util.spec_from_file_location(
        "zmem_hermes_reflect_a12",
        REPO / "hermes-plugin" / "hooks" / "zmem-hermes-reflect.py")
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    children = [
        subprocess.CompletedProcess([], 0, "", (
            "[zmem] retain: skipped payload record\n"
            "[zmem] retain: warning: no turns read from 1 record(s)\n")),
        subprocess.CompletedProcess([], 0, "", ""),
    ]
    err = io.StringIO()
    with mock.patch.object(hook, "_auto_retain_enabled", lambda: True), \
            mock.patch.object(hook, "_scripts_dir", lambda: STORE_PY.parent), \
            mock.patch.object(hook.subprocess, "run", side_effect=children), \
            mock.patch.object(hook.sys, "stderr", err):
        hook._retain_compatibility_payload(
            {"x": 1}, session_id="s", namespace="project:a12")
    assert "warning: no turns read" in err.getvalue(), err.getvalue()


def test_hook_driver_forwards_the_warning():
    spec = importlib.util.spec_from_file_location(
        "zmem_retain_process", REPO / "hooks" / "lib" / "zmem-retain-process.py")
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    stderr = ("[zmem] retain: skipped payload record\n"
              "[zmem] retain: warning: no turns read from 1 claude record(s)\n")
    logged = []
    with mock.patch.object(driver, "_log_diagnostic", logged.append), \
            mock.patch.object(driver.sys, "stderr",
                              mock.Mock(buffer=io.BytesIO())):
        driver._forward(0, stderr, "adapter")
    assert "warning: no turns read" in logged[0], logged


if __name__ == "__main__":
    tests = [value for name, value in list(globals().items())
             if name.startswith("test_") and callable(value)]
    failures = 0
    for test in tests:
        try:
            test()
            print("ok   %s" % test.__name__)
        except Exception as exc:  # noqa: BLE001 - report every test
            failures += 1
            print("FAIL %s: %r" % (test.__name__, exc))
    print("Ran %d tests, %d failed" % (len(tests), failures))
    sys.exit(1 if failures else 0)
