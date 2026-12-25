"""Issue #729: every correction in a transcript is offered, never lost.

Run: python tests/test_a12_mine_checkpoint.py
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import history_mining as hm  # noqa: E402

CORRECTIONS = [
    "no, use uv not pip", "no, use pnpm not npm",
    "no, use pytest not unittest", "no, use ruff not flake8",
]
ERROR = "Error: connect ECONNREFUSED 127.0.0.1:5432"


class Box:
    def __init__(self, tmp: str):
        self.data = Path(tmp) / "data"
        self.project = Path(tmp) / "proj"
        self.root = Path(tmp) / "transcripts"
        folder = self.root / "proj"
        for directory in (self.data, self.project, folder):
            directory.mkdir(parents=True)
        self.transcript = folder / "session.jsonl"
        self.env = dict(os.environ, ZMEM_DATA=str(self.data),
                        ZMEM_CAPTURE_MODE="auto")
        self.env.pop("ZMEM_STORE", None)

    def line(self, record: dict) -> bytes:
        return (json.dumps(dict(record, cwd=str(self.project)),
                           ensure_ascii=False) + "\n").encode("utf-8")

    def user(self, text: str) -> bytes:
        return self.line({"type": "user", "message": {
            "role": "user", "content": [{"type": "text", "text": text}]}})

    def error(self, tid: str) -> bytes:
        return self.line({"type": "assistant", "message": {
            "role": "assistant", "content": [
                {"type": "tool_use", "id": tid, "name": "Bash", "input": {}}]}}
        ) + self.line({"type": "user", "message": {
            "role": "user", "content": [
                {"type": "tool_result", "content": ERROR, "is_error": True,
                 "tool_use_id": tid}]}})

    def append(self, data: bytes) -> None:
        with open(self.transcript, "ab") as handle:
            handle.write(data)

    def mine(self, *extra: str) -> dict:
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "store.py"), "mine-history",
             "--transcript-dir", str(self.root), "--all-projects", "--queue",
             "--json", *extra],
            env=self.env, capture_output=True, text=True, encoding="utf-8",
            timeout=60)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def queued(self) -> list:
        messages = []
        for path in sorted((self.data / "queue").glob("*.json")):
            messages += [i["message"]
                         for i in json.loads(path.read_text(encoding="utf-8"))]
        return messages

    def review(self) -> None:
        """What a closeout does: the reviewed items leave the queue."""
        for path in (self.data / "queue").glob("*.json"):
            path.unlink()

    def checkpoint(self) -> dict:
        (path,) = (self.data / "history-checkpoints").glob("*.json")
        return json.loads(path.read_text(encoding="utf-8"))


@contextmanager
def box():
    tmp = tempfile.mkdtemp(prefix="zmem-a12-")
    try:
        yield Box(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_limit_does_not_lose():
    with box() as b:
        b.append(b"".join(b.user(text) for text in CORRECTIONS))
        b.mine("--limit", "1")
        assert len(b.queued()) == 1, b.queued()
        b.mine()
        assert sorted(b.queued()) == sorted(CORRECTIONS), b.queued()
        b.review()
        b.mine()
        assert b.queued() == []


def test_limit_moves_on_after_review():
    with box() as b:
        b.append(b"".join(b.user(text) for text in CORRECTIONS) + b.error("t1"))
        seen = []
        for _ in CORRECTIONS:
            b.mine("--limit", "1")
            assert len(b.queued()) == 1, (seen, b.queued())
            seen += b.queued()
            b.review()
        assert sorted(seen) == sorted(CORRECTIONS), seen
        raw = json.dumps(b.checkpoint())
        assert not any(text in raw for text in CORRECTIONS), raw
        assert "offered" not in b.checkpoint()
        # The held transcript was re-read, but its one error counted once.
        assert b.checkpoint()["pending"] == {"connection_refused": 1}


def test_held_transcript_offers_a_pattern_once():
    with box() as b:
        b.append(b"".join(b.user(text) for text in CORRECTIONS)
                 + b.error("t1") + b.error("t2"))
        seen = []
        patterns = 0

        def run():
            nonlocal patterns
            patterns += len(b.mine("--limit", "1")["error_patterns"])
            seen.extend(m for m in b.queued() if m in CORRECTIONS)
            b.review()

        run()
        run()
        assert patterns == 1, patterns
        # Errors appended while the transcript is still held are offered.
        b.append(b.error("t3") + b.error("t4"))
        run()
        assert patterns == 2, patterns
        run()
        run()
        assert patterns == 2, patterns
        assert sorted(seen) == sorted(CORRECTIONS), seen
        assert "counted" not in b.checkpoint()


def test_replaced_held_transcript_counts_again():
    with box() as b:
        b.append(b"".join(b.user(text) for text in CORRECTIONS)
                 + b.error("t1") + b.error("t2"))
        assert len(b.mine("--limit", "1")["error_patterns"]) == 1
        b.review()
        b.transcript.write_bytes(b.error("t8") + b.error("t9"))
        assert len(b.mine()["error_patterns"]) == 1


def test_half_written_line():
    with box() as b:
        # The cut also falls inside the two bytes of the e-acute.
        second = b.user("no, use caf\u00e9 not cafe")
        cut = second.index("\u00e9".encode("utf-8")) + 1
        b.append(b.user(CORRECTIONS[0]) + second[:cut])
        b.mine()
        assert b.queued() == [CORRECTIONS[0]], b.queued()
        b.append(second[cut:])
        b.mine()
        assert "no, use caf\u00e9 not cafe" in b.queued(), b.queued()


def test_crlf_and_no_final_newline():
    with box() as b:
        b.append(b.user(CORRECTIONS[0]).rstrip(b"\n") + b"\r\n"
                 + b.user(CORRECTIONS[1]).rstrip(b"\n"))
        b.mine()
        assert sorted(b.queued()) == sorted(CORRECTIONS[:2]), b.queued()
        assert b.checkpoint()["offset"] == b.transcript.stat().st_size
        b.review()
        b.append(b"\n" + b.user(CORRECTIONS[2]))
        b.mine()
        assert b.queued() == [CORRECTIONS[2]], b.queued()


def test_checkpoint_inside_a_line_is_repaired():
    """A checkpoint written by the older client can point into a record."""
    with box() as b:
        first, second = b.user(CORRECTIONS[0]), b.user(CORRECTIONS[1])
        b.append(first + second[:20])
        import hashlib
        _, _, name = hm._checkpoint_identity(b.transcript, "session")
        directory = b.data / "history-checkpoints"
        directory.mkdir()
        old = hm._empty_checkpoint(b.transcript, "session")
        old["offset"] = len(first) + 20
        old["prefix_sha256"] = hashlib.sha256(first + second[:20]).hexdigest()
        (directory / name).write_text(json.dumps(old) + "\n", encoding="utf-8")
        b.append(second[20:])
        b.mine()
        assert b.queued() == [CORRECTIONS[1]], b.queued()


def test_unicode_line_separator_inside_a_record():
    with box() as b:
        b.append(b.user("no, use uv not pip\u2028ever"))
        b.mine()
        assert len(b.queued()) == 1, b.queued()


def test_count_over_two_runs():
    with box() as b:
        b.append(b.error("t1"))
        assert b.mine()["error_patterns"] == []
        first = b.checkpoint()
        b.append(b.error("t2"))
        (pattern,) = b.mine()["error_patterns"]
        assert first["pending"] == {"connection_refused": 1}
        assert "ECONNREFUSED" not in json.dumps(first)
        assert pattern["count"] == 2, pattern
        assert pattern["suggested_guideline"]
        assert "" not in pattern["sample_errors"]
        assert len(b.queued()) == 1, b.queued()
        assert "pending" not in b.checkpoint()


def test_rewritten_transcript_counts_once():
    with box() as b:
        b.append(b.error("t1"))
        b.mine()
        b.transcript.write_bytes(b.error("t9"))
        assert b.mine()["error_patterns"] == []
        assert b.checkpoint()["pending"] == {"connection_refused": 1}


def test_truncated_to_a_half_line_persists():
    with box() as b:
        b.append(b.user(CORRECTIONS[0]) * 3)
        b.mine()
        short = b.user(CORRECTIONS[1])
        b.transcript.write_bytes(short + short[:10])
        b.mine()
        assert b.checkpoint()["offset"] == len(short)


def test_bad_stored_counts_are_ignored():
    with tempfile.TemporaryDirectory() as tmp:
        transcript = Path(tmp) / "s.jsonl"
        transcript.write_text("{}\n", encoding="utf-8")
        state = hm._empty_checkpoint(transcript, "s")
        state.update(offset=3, pending={
            "ok_type": 2, "bool": True, "negative": -1, "Not A Type": 1,
            "huge": 10 ** 12}, offered=["0123456789abcdef", "raw text", 5])
        hm.write_suffix_checkpoint(Path(tmp), transcript, "s", state)
        back = hm.read_suffix_checkpoint(Path(tmp), transcript, "s")
        assert back["offset"] == 3
        assert back["pending"] == {"ok_type": 2, "huge": hm.MAX_PENDING_COUNT}
        assert back["offered"] == ["0123456789abcdef"]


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
