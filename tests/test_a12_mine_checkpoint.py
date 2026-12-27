"""Issue #729: every correction in a transcript is offered, never lost.

Run: python tests/test_a12_mine_checkpoint.py
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import hashlib
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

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

    def line(self, record: dict, cwd=None) -> bytes:
        return (json.dumps(dict(record, cwd=str(cwd or self.project)),
                           ensure_ascii=False) + "\n").encode("utf-8")

    def user(self, text: str, cwd=None, **extra) -> bytes:
        return self.line(dict(extra, type="user", message={
            "role": "user", "content": [{"type": "text", "text": text}]}), cwd)

    def error(self, tid: str, text: str = ERROR, cwd=None,
              **extra) -> bytes:
        return self.line(dict(extra, type="assistant", message={
            "role": "assistant", "content": [
                {"type": "tool_use", "id": tid, "name": "Bash", "input": {}}]}
        ), cwd) + self.line(dict(extra, type="user", message={
            "role": "user", "content": [
                {"type": "tool_result", "content": text, "is_error": True,
                 "tool_use_id": tid}]}), cwd)

    def append(self, data: bytes) -> None:
        with open(self.transcript, "ab") as handle:
            handle.write(data)

    def command(self) -> list:
        return [sys.executable, str(SCRIPTS / "store.py"), "mine-history",
                "--transcript-dir", str(self.root), "--all-projects",
                "--queue", "--json"]

    def run(self, *extra: str, timeout: int = 60):
        return subprocess.run(
            self.command() + list(extra), env=self.env, capture_output=True,
            text=True, encoding="utf-8", timeout=timeout)

    def mine(self, *extra: str, rc: int = 0, timeout: int = 60) -> dict:
        result = self.run(*extra, timeout=timeout)
        assert result.returncode == rc, (result.returncode, result.stderr)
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


def test_deleted_directory_of_stored_counts_does_not_block_the_folder():
    with box() as b:
        gone = b.project / "sub"
        gone.mkdir()
        b.append(b.error("t1", cwd=gone))
        b.mine()
        gone.rmdir()
        other = b.transcript.with_name("new.jsonl")
        other.write_bytes(b.error("t2") + b.user(CORRECTIONS[0]))
        report = b.mine()
        assert b.queued() == [CORRECTIONS[0]], b.queued()
        # The unattributable occurrence is left out, not filed elsewhere.
        assert report["error_patterns"] == [], report
        b.review()
        b.mine()
        assert b.queued() == [], b.queued()


def test_stored_counts_alone_can_be_offered():
    with box() as b:
        b.append(b.error("t1"))
        b.mine()
        b.mine("--min-count", "1")
        assert len(b.queued()) == 1, b.queued()
        assert "pending" not in b.checkpoint()


def test_full_queue_loses_nothing():
    with box() as b:
        texts = ["no, use tool%03dx not tool%03dy" % (i, i)
                 for i in range(130)]
        b.append(b"".join(b.user(t) for t in texts)
                 + b.error("t1") + b.error("t2"))
        seen = []
        errors = 0
        for rc in (2, 0, 0):
            # Windows starts icacls for each admitted item.
            b.mine(rc=rc, timeout=240)
            queued = b.queued()
            seen += [m for m in queued if m in texts]
            errors += sum(m not in texts for m in queued)
            b.review()
        assert sorted(seen) == sorted(texts), (len(seen), len(set(seen)))
        assert errors == 1, errors
        assert "offered" not in b.checkpoint()


def test_held_transcript_skips_the_oldest_errors():
    with box() as b:
        b.append(b"".join(b.user(t) for t in CORRECTIONS[:3])
                 + b.error("t1", ERROR + " OLD1")
                 + b.error("t2", ERROR + " OLD2"))
        b.mine("--limit", "1")
        b.review()
        b.append(b.error("t3", ERROR + " NEW3")
                 + b.error("t4", ERROR + " NEW4"))
        (pattern,) = b.mine("--limit", "1")["error_patterns"]
        samples = "".join(pattern["sample_errors"])
        assert "NEW3" in samples and "OLD" not in samples, samples


def test_held_error_count_is_not_capped():
    with box() as b:
        b.append(b.user(CORRECTIONS[0]) + b.user(CORRECTIONS[1])
                 + b"".join(b.error("t%d" % i)
                            for i in range(1002)))
        b.mine("--limit", "1")
        b.review()
        assert b.mine("--limit", "1")["error_patterns"] == []


def test_new_chunk_errors_are_not_skipped():
    with box() as b:
        b.append(b.user(CORRECTIONS[0], chunk_id="1")
                 + b.user(CORRECTIONS[1], chunk_id="1")
                 + b.error("t1", chunk_id="1") + b.error("t2", chunk_id="1"))
        b.mine("--limit", "1")
        first = b.queued()
        b.review()
        b.append(b.error("t3", chunk_id="2") + b.error("t4", chunk_id="2"))
        assert len(b.mine()["error_patterns"]) == 1
        # The correction cut in the old chunk is not skipped either.
        (other,) = set(CORRECTIONS[:2]) - set(first)
        assert other in b.queued(), b.queued()
        assert first[0] not in b.queued(), b.queued()


def test_held_transcript_with_deleted_cwd_does_not_block_the_folder():
    # --limit 0 cuts everything, so no offered hash is stored.
    for limit in ("1", "0"):
        with box() as b:
            gone = b.project / "sub"
            gone.mkdir()
            b.append(b.user(CORRECTIONS[0], cwd=gone)
                     + b.user(CORRECTIONS[1], cwd=gone))
            b.mine("--limit", limit)
            offered = b.queued()
            assert len(offered) == int(limit), offered
            b.review()
            held = b.checkpoint()
            gone.rmdir()
            other = b.transcript.with_name("new.jsonl")
            other.write_bytes(b.user(CORRECTIONS[2]))
            for path in (b.data / "history-checkpoints").glob("*.json"):
                os.utime(path, (1, 1))
            b.mine()
            assert b.queued() == [CORRECTIONS[2]], (limit, b.queued())
            # `sweep` deletes checkpoints by age: a waiting one stays fresh.
            for path in (b.data / "history-checkpoints").glob("*.json"):
                assert path.stat().st_mtime > 1, (limit, path.name)
            b.review()
            checkpoints = [
                json.loads(p.read_text(encoding="utf-8")) for p in
                (b.data / "history-checkpoints").glob("*.json")]
            assert held in checkpoints, (limit, checkpoints)
            gone.mkdir()
            b.mine()
            assert sorted(b.queued() + offered) == sorted(CORRECTIONS[:2]), (
                limit, b.queued())


def test_unqueueable_folder_does_not_use_up_the_limit():
    with box() as b:
        b.append(b.user(CORRECTIONS[0]))
        os.utime(b.transcript, (time.time() - 1000,) * 2)
        other = b.root / "gone"
        other.mkdir()
        (other / "s.jsonl").write_bytes(
            b.user(CORRECTIONS[1], cwd=b.project / "never-existed"))
        b.mine("--limit", "1")
        assert b.queued() == [CORRECTIONS[0]], b.queued()


def test_stale_writer_cannot_move_progress_back():
    with tempfile.TemporaryDirectory() as tmp:
        transcript = Path(tmp) / "s.jsonl"
        transcript.write_bytes(b'{"a":1}\n{"b":2}\n')
        states = []
        for size in (16, 8):
            state = hm._empty_checkpoint(transcript, "s")
            state.update(offset=size, prefix_sha256=hashlib.sha256(
                transcript.read_bytes()[:size]).hexdigest())
            states.append(state)
        for state in states:
            hm.write_suffix_checkpoint(Path(tmp), transcript, "s", state)
        assert hm.read_suffix_checkpoint(
            Path(tmp), transcript, "s")["offset"] == 16


@contextmanager
def _lock_create(tmp: str, denied: int):
    """Deny the first ``denied`` creations of the lock, on a fake clock.

    Yields ``(write, calls, checkpoints)``. Each look at the clock is 1 s.
    """
    transcript = Path(tmp) / "s.jsonl"
    transcript.write_bytes(b'{"a":1}\n')
    state = hm._empty_checkpoint(transcript, "s")
    state.update(offset=8, prefix_sha256=hashlib.sha256(
        transcript.read_bytes()).hexdigest())
    real_open, calls = os.open, []

    def create(path, *args, **kwargs):
        if str(path).endswith(".lock"):
            calls.append(path)
            if len(calls) <= denied:
                raise PermissionError(13, "Permission denied")
        return real_open(path, *args, **kwargs)

    clock = mock.Mock(monotonic=mock.Mock(side_effect=itertools.count()),
                      time=time.time)
    with mock.patch.object(hm, "time", clock), \
            mock.patch.object(hm.os, "open", create):
        yield (lambda: hm.write_suffix_checkpoint(
            Path(tmp), transcript, "s", state), calls,
            Path(tmp) / "history-checkpoints")


def test_lock_denied_once_is_retried():
    """Windows denies the lock while its last owner is still deleting it."""
    with tempfile.TemporaryDirectory() as tmp:
        with _lock_create(tmp, denied=1) as (write, calls, checkpoints):
            write()
        assert len(calls) == 2, calls
        (path,) = checkpoints.iterdir()
        assert json.loads(path.read_text(encoding="utf-8"))["offset"] == 8


def test_lock_denied_for_good_is_reported_after_the_deadline():
    with tempfile.TemporaryDirectory() as tmp:
        with _lock_create(tmp, denied=99) as (write, calls, checkpoints):
            try:
                write()
            except PermissionError:
                pass
            else:
                raise AssertionError("the denied lock was not reported")
        # The clock reads 0 at the start and 3, the deadline, at try 3.
        assert len(calls) == 3, calls
        assert list(checkpoints.iterdir()) == []


def test_lock_held_by_another_writer_is_still_a_timeout():
    with tempfile.TemporaryDirectory() as tmp:
        with _lock_create(tmp, denied=0) as (write, calls, checkpoints):
            write()
            (path,) = checkpoints.iterdir()
            before = path.read_bytes()
            lock = path.with_name(path.name + ".lock")
            lock.write_bytes(b"")
            try:
                write()
            except TimeoutError:
                pass
            else:
                raise AssertionError("the held lock was ignored")
        assert lock.exists() and path.read_bytes() == before


def test_line_separator_inside_a_tool_error():
    with box() as b:
        b.append(b.error("t1", ERROR + "\u2028x")
                 + b.error("t2", ERROR + "\u2028y"))
        assert len(b.mine()["error_patterns"]) == 1


def test_deeply_nested_input_is_only_an_unreadable_line():
    with box() as b:
        deep = b"[" * 200000 + b"]" * 200000 + b"\n"
        b.append(b.user(CORRECTIONS[0]) + deep + b.user(CORRECTIONS[1]))
        b.mine()
        assert sorted(b.queued()) == sorted(CORRECTIONS[:2]), b.queued()
        b.review()
        (path,) = (b.data / "history-checkpoints").glob("*.json")
        path.write_bytes(b"[" * 200000)
        b.mine()
        assert sorted(b.queued()) == sorted(CORRECTIONS[:2]), b.queued()


def test_cut_fence_does_not_remove_later_records():
    with box() as b:
        fence = "<<<ZMEM_UNTRUSTED_FENCE:%s>>>"
        end = "<<<END_ZMEM_UNTRUSTED_FENCE:%s>>>"
        b.append(b.user("see " + fence % "ab" + " cut")
                 + b.user(CORRECTIONS[0])
                 + b.user("x " + fence % "cd" + CORRECTIONS[1] + end % "cd"))
        b.mine()
        assert b.queued() == [CORRECTIONS[0]], b.queued()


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
        assert back["pending"] == {"ok_type": 2, "huge": 10 ** 12}
        assert back["offered"] == ["0123456789abcdef"]


def _seen(b, seen: list) -> None:
    """Record what the queue offers, then review it."""
    seen.extend(b.queued())
    b.review()


def _write_stale(b, *extra: str) -> None:
    """Store what a run writes when it read the checkpoint before the last run.

    The other run starts from no checkpoint, as the last run did, and its
    state is written after the last run's.
    """
    (path,) = (b.data / "history-checkpoints").glob("*.json")
    last = path.read_bytes()
    path.unlink()
    b.mine(*extra)
    stale = b.checkpoint()
    path.write_bytes(last)
    hm.write_suffix_checkpoint(b.data, b.transcript, "session", stale)


def test_stale_run_does_not_erase_offered_corrections():
    with box() as b:
        b.append(b"".join(b.user(text) for text in CORRECTIONS))
        seen = []
        b.mine("--limit", "1")
        _seen(b, seen)
        _write_stale(b, "--limit", "0")
        b.mine()
        _seen(b, seen)
        assert sorted(seen) == sorted(CORRECTIONS), seen


def test_stale_run_with_nothing_new_does_not_erase_held_progress():
    with box() as b:
        seen = []
        b.append(b.user(CORRECTIONS[0]))
        b.mine()
        _seen(b, seen)
        # A run that finds nothing new writes this same state again.
        stale = b.checkpoint()
        b.append(b.user(CORRECTIONS[1]) + b.user(CORRECTIONS[2]))
        b.mine("--limit", "1")
        _seen(b, seen)
        hm.write_suffix_checkpoint(b.data, b.transcript, "session", stale)
        held = b.checkpoint().get("held")
        b.mine()
        _seen(b, seen)
        assert sorted(seen) == sorted(CORRECTIONS[:3]), seen
        assert held is True


def test_stale_run_does_not_erase_offered_errors():
    with box() as b:
        b.append(b.user(CORRECTIONS[0]) + b.user(CORRECTIONS[1])
                 + b.error("t1") + b.error("t2"))
        assert len(b.mine("--limit", "1")["error_patterns"]) == 1
        _write_stale(b, "--limit", "0", "--min-count", "3")
        assert b.mine()["error_patterns"] == []


def test_stale_run_does_not_restore_offered_counts():
    with box() as b:
        b.append(b.error("t1"))
        b.mine()
        stale = b.checkpoint()
        assert len(b.mine("--min-count", "1")["error_patterns"]) == 1
        hm.write_suffix_checkpoint(b.data, b.transcript, "session", stale)
        b.append(b.error("t2"))
        assert b.mine()["error_patterns"] == []


def test_replaced_held_transcript_does_not_keep_old_counts():
    with box() as b:
        b.append(b"".join(b.user("no, use old%dx not old%dy" % (i, i))
                          for i in range(9))
                 + b"".join(b.error("t%d" % i) for i in range(5)))
        b.mine("--limit", "1")
        b.review()
        b.transcript.write_bytes(
            b.user(CORRECTIONS[0]) + b.user(CORRECTIONS[1])
            + b.error("n1") + b.error("n2"))
        assert len(b.mine("--limit", "1")["error_patterns"]) == 1
        assert b.checkpoint()["counted"] == {"connection_refused": 2}
        assert b.mine()["error_patterns"] == []


def test_count_left_out_of_a_pattern_is_kept():
    with box() as b:
        gone = b.project / "sub"
        gone.mkdir()
        b.append(b.error("t1", cwd=gone))
        b.mine()
        gone.rmdir()
        b.transcript.with_name("new.jsonl").write_bytes(
            b.error("t2") + b.error("t3"))
        (pattern,) = b.mine()["error_patterns"]
        assert pattern["count"] == 2, pattern
        gone.mkdir()
        b.append(b.error("t4", cwd=gone))
        patterns = b.mine()["error_patterns"]
        assert [p["count"] for p in patterns] == [2], patterns
        assert b.mine()["error_patterns"] == []


def test_large_min_count_is_reached_over_two_runs():
    with box() as b:
        b.append(b"".join(b.error("a%d" % i) for i in range(1200)))
        assert b.mine("--min-count", "1500")["error_patterns"] == []
        b.append(b"".join(b.error("b%d" % i) for i in range(300)))
        patterns = b.mine("--min-count", "1500")["error_patterns"]
        assert [p["count"] for p in patterns] == [1500], patterns


def test_absurd_stored_count_costs_no_memory():
    with box() as b:
        b.append(b.error("t1"))
        b.mine()
        (path,) = (b.data / "history-checkpoints").glob("*.json")
        state = dict(b.checkpoint(), pending={"connection_refused": 10 ** 12})
        path.write_text(json.dumps(state) + "\n", encoding="utf-8")
        patterns = b.mine()["error_patterns"]
        assert [p["count"] for p in patterns] == [10 ** 12], patterns

# Runs ``mine-history``; the steps happen after it read its transcripts and
# queued its items, just before it writes its first checkpoint.
OVERLAP = """
import json, runpy, subprocess, sys
scripts, transcript = sys.argv[1:3]
steps, rewrite = json.loads(sys.argv[3])
sys.path.insert(0, scripts)
import history_mining as hm
write = hm.write_suffix_checkpoint
def replace(text):
    with open(transcript, "wb") as handle:
        handle.write(text.encode("utf-8"))
def late(*args, **kwargs):
    hm.write_suffix_checkpoint = write
    for step in steps:
        if isinstance(step, str):
            replace(step)
        else:
            subprocess.run(step, check=True, stdout=subprocess.DEVNULL)
    if rewrite:
        name, number, text = rewrite
        real, calls = getattr(hm, name), []
        def rewriting(*a):
            result = real(*a)
            calls.append(name)
            if len(calls) == number:
                replace(text)
            return result
        setattr(hm, name, rewriting)
    return write(*args, **kwargs)
hm.write_suffix_checkpoint = late
sys.argv = [scripts + "/store.py"] + sys.argv[4:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def _overlap(b, args: tuple, *steps, rewrite=None) -> None:
    """One run with ``args``; the steps happen before its late write.

    A step is the new content of the transcript, or the arguments of a whole
    other run. ``rewrite`` is ``(function, number, content)``: during the late
    write, call ``number`` of that function also replaces the transcript.
    """
    if rewrite:
        rewrite = (*rewrite[:2], rewrite[2].decode("utf-8"))
    command = b.command()
    steps = [step.decode("utf-8") if isinstance(step, bytes)
             else command + list(step) for step in steps]
    result = subprocess.run(
        [sys.executable, "-c", OVERLAP, str(SCRIPTS), str(b.transcript),
         json.dumps([steps, rewrite]), *command[2:], *args],
        env=b.env, capture_output=True, text=True, encoding="utf-8",
        timeout=120)
    assert result.returncode == 0, (result.returncode, result.stderr)


def test_run_that_skipped_a_chunk_keeps_what_another_run_owes():
    with box() as b:
        old = b.user(CORRECTIONS[0], chunk_id="1") + b.user(
            CORRECTIONS[1], chunk_id="1")
        both = old + b.user(CORRECTIONS[2], chunk_id="2")
        seen = []
        # The late run read chunk 2 before the other run held chunk 1.
        b.append(both)
        _overlap(b, (), old, ("--limit", "1"), both)
        _seen(b, seen)
        assert sorted(seen) == sorted([CORRECTIONS[0], CORRECTIONS[2]]), seen
        b.mine()
        _seen(b, seen)
        assert sorted(seen) == sorted(CORRECTIONS[:3]), seen


def test_late_held_run_still_offers_its_older_chunk():
    with box() as b:
        old = b.user(CORRECTIONS[0], chunk_id="1") + b.user(
            CORRECTIONS[1], chunk_id="1")
        seen = []
        b.append(old)
        _overlap(b, ("--limit", "1"),
                 old + b.user(CORRECTIONS[2], chunk_id="2"), ())
        _seen(b, seen)
        b.mine()
        _seen(b, seen)
        # Also the correction of chunk 2 is not offered a second time.
        assert sorted(seen) == sorted(CORRECTIONS[:3]), seen


def test_late_held_run_does_not_hide_a_skipped_part():
    """Records between the late run's end and the newest chunk stay owed."""
    with box() as b:
        old = b.user(CORRECTIONS[0], chunk_id="1") + b.user(
            CORRECTIONS[1], chunk_id="1")
        seen = []
        b.append(old)
        _overlap(b, ("--limit", "1"),
                 old + b.user(CORRECTIONS[3], chunk_id="1")
                 + b.user(CORRECTIONS[2], chunk_id="2"), ())
        _seen(b, seen)
        b.mine()
        _seen(b, seen)
        assert sorted(seen) == sorted(CORRECTIONS), seen


def test_transcript_rewritten_during_a_late_write_loses_nothing():
    """Hashes of bytes that no run offered must not be stored as offered."""
    # The second check is the last one before the hashes are read. The chunk
    # search works on bytes that were already read for them.
    for function, number in (("_state_matches_transcript", 2),
                             ("_latest_chunk", 1)):
        with box() as b:
            old = b.user(CORRECTIONS[0], chunk_id="1") + b.user(
                CORRECTIONS[1], chunk_id="1")
            seen = []
            b.append(old)
            _overlap(b, ("--limit", "1"),
                     old + b.user(CORRECTIONS[2], chunk_id="2"), (),
                     rewrite=(function, number,
                              old + b.user(CORRECTIONS[3], chunk_id="2")))
            _seen(b, seen)
            assert sorted(seen) == sorted(
                [CORRECTIONS[0], CORRECTIONS[2]]), (function, seen)
            b.mine()
            _seen(b, seen)
            assert sorted(seen) == sorted(CORRECTIONS), (function, seen)


def test_errors_of_another_chunk_are_not_subtracted():
    with box() as b:
        old = b"".join(b.error("a%d" % i, chunk_id="1") for i in range(3))
        both = old + b.error("b1", chunk_id="2") + b.error("b2", chunk_id="2")
        b.append(both)
        # The late run offers the two errors of chunk 2. The other run stored
        # the three of chunk 1, which the late run never saw.
        _overlap(b, (), old, ("--min-count", "5"), both)
        assert b.checkpoint()["pending"] == {"connection_refused": 3}
        b.review()
        patterns = b.mine()["error_patterns"]
        assert [p["count"] for p in patterns] == [3], patterns


def test_stored_counts_that_a_late_run_offered_do_not_return():
    with box() as b:
        b.append(b.error("t1"))
        b.mine()
        b.append(b.error("t2"))
        _overlap(b, (), ("--min-count", "5"))
        assert len(b.queued()) == 1, b.queued()
        assert "pending" not in b.checkpoint(), b.checkpoint()


def test_late_run_of_replaced_bytes_is_ignored():
    with box() as b:
        seen = []
        b.append(b.user(CORRECTIONS[0]) + b.user(CORRECTIONS[1]))
        _overlap(b, (), b.user(CORRECTIONS[2]), ())
        _seen(b, seen)
        assert sorted(seen) == sorted(CORRECTIONS[:3]), seen
        b.mine()
        assert b.queued() == [], b.queued()


def test_runs_of_different_length_offer_each_correction_once():
    for late in "short", "long":
        with box() as b:
            short = b.user(CORRECTIONS[0]) + b.user(CORRECTIONS[1])
            long = short + b.user(CORRECTIONS[2]) + b.user(CORRECTIONS[3])
            seen = []
            if late == "short":
                b.append(short)
                _overlap(b, (), long, ("--limit", "3"))
            else:
                b.append(long)
                _overlap(b, ("--limit", "3"), short, (), long)
            _seen(b, seen)
            assert sorted(seen) == sorted(CORRECTIONS[:3]), (late, seen)
            b.mine()
            _seen(b, seen)
            assert sorted(seen) == sorted(CORRECTIONS), (late, seen)
            b.mine()
            assert b.queued() == [], (late, b.queued())
            assert "held" not in b.checkpoint(), late


def test_late_count_does_not_include_offered_errors():
    for late in "counter", "offerer":
        with box() as b:
            two = b.error("t1") + b.error("t2")
            three = two + b.error("t3")
            if late == "counter":
                b.append(three)
                _overlap(b, ("--min-count", "5"), two, (), three)
            else:
                b.append(two)
                _overlap(b, (), three, ("--min-count", "5"))
            assert len(b.queued()) == 1, (late, b.queued())
            b.review()
            # One error is left, so one more gives a pattern of two.
            assert b.mine()["error_patterns"] == [], late
            b.append(b.error("t4"))
            patterns = b.mine()["error_patterns"]
            assert [p["count"] for p in patterns] == [2], (late, patterns)


def test_only_offered_errors_after_the_kept_position_are_skipped():
    with box() as b:
        short = b.user(CORRECTIONS[0]) + b.error("t1") + b.error("t2")
        long = (short + b.user(CORRECTIONS[1]) + b.user(CORRECTIONS[2])
                + b.error("t3") + b.error("t4"))
        b.append(long)
        _overlap(b, ("--limit", "1"), short, (), long)
        b.review()
        # The late run offered four errors, two of them after the kept
        # position: skip those two, but not t5 and t6.
        b.append(b.error("t5") + b.error("t6"))
        patterns = b.mine()["error_patterns"]
        assert [p["count"] for p in patterns] == [2], patterns


def test_furthest_complete_run_wins():
    with box() as b:
        first, second = b.user(CORRECTIONS[0]), b.user(CORRECTIONS[1])
        b.append(first + second)
        _overlap(b, (), first, (), first + second)
        assert b.checkpoint()["offset"] == len(first + second)
        assert "held" not in b.checkpoint()


def test_combined_run_ignores_counts_of_replaced_bytes():
    with box() as b:
        b.append(b"".join(b.user("no, use old%dx not old%dy" % (i, i))
                          for i in range(9))
                 + b"".join(b.error("t%d" % i) for i in range(5)))
        b.mine("--limit", "1")
        b.review()
        b.transcript.write_bytes(
            b.user(CORRECTIONS[0]) + b.user(CORRECTIONS[1])
            + b.error("n1") + b.error("n2"))
        _write_stale(b, "--limit", "1")
        assert b.checkpoint()["counted"] == {"connection_refused": 2}
        assert b.mine()["error_patterns"] == []


@contextmanager
def _denied(target, name: str, suffix: str, times: int):
    """``target.name`` is denied ``times`` times for paths with ``suffix``."""
    real, calls = getattr(target, name), []

    def operation(path, *args, **kwargs):
        # os.replace is judged by its destination, the others by their path.
        if str(args[0] if name == "replace" else path).endswith(suffix):
            calls.append(path)
            if len(calls) <= times:
                raise PermissionError(13, "Permission denied")
        return real(path, *args, **kwargs)

    clock = mock.Mock(monotonic=time.monotonic, time=time.time)
    with mock.patch.object(hm, "time", clock), \
            mock.patch.object(target, name, operation):
        yield calls


def _two_states(tmp: str) -> tuple:
    transcript = Path(tmp) / "s.jsonl"
    transcript.write_bytes(b'{"a":1}\n{"b":2}\n')
    states = []
    for size in (8, 16):
        state = hm._empty_checkpoint(transcript, "s")
        state.update(offset=size, prefix_sha256=hashlib.sha256(
            transcript.read_bytes()[:size]).hexdigest())
        states.append(state)
    return transcript, states[0], states[1]


def test_file_denied_once_is_retried():
    for target, name, suffix in (
            (os, "replace", ".json"), (Path, "read_text", ".json"),
            (Path, "unlink", ".lock")):
        with tempfile.TemporaryDirectory() as tmp:
            transcript, first, second = _two_states(tmp)
            hm.write_suffix_checkpoint(Path(tmp), transcript, "s", first)
            with _denied(target, name, suffix, 1) as calls:
                hm.write_suffix_checkpoint(Path(tmp), transcript, "s", second)
            assert len(calls) == 2, (name, calls)
            (path,) = (Path(tmp) / "history-checkpoints").iterdir()
            assert json.loads(path.read_text(encoding="utf-8"))[
                "offset"] == 16, name


def test_file_denied_for_good_fails_the_write():
    for target, name in ((os, "replace"), (Path, "read_text")):
        with tempfile.TemporaryDirectory() as tmp:
            transcript, first, second = _two_states(tmp)
            hm.write_suffix_checkpoint(Path(tmp), transcript, "s", first)
            (path,) = (Path(tmp) / "history-checkpoints").iterdir()
            before = path.read_bytes()
            with _denied(target, name, ".json", 99) as calls:
                try:
                    hm.write_suffix_checkpoint(
                        Path(tmp), transcript, "s", second)
                except PermissionError:
                    pass
                else:
                    raise AssertionError("%s was not reported" % name)
            assert len(calls) == 7, (name, calls)
            # The old checkpoint stays; no lock and no temporary file does.
            assert list(path.parent.iterdir()) == [path], name
            assert path.read_bytes() == before, name


def test_unreadable_checkpoint_is_not_a_first_run():
    with box() as b:
        b.append(b.user(CORRECTIONS[0]))
        b.mine()
        b.review()
        (path,) = (b.data / "history-checkpoints").glob("*.json")
        path.unlink()
        path.mkdir()  # every system refuses to read a directory
        result = b.run()
        assert result.returncode == 2, result.stderr
        assert "%s cannot be read" % path.name in result.stderr, result.stderr
        payload = json.loads(result.stdout)
        assert payload["error"] == "checkpoint unreadable", payload
        (named,) = payload["unreadable_checkpoints"]
        assert Path(named).name == path.name, named
        assert b.queued() == [], b.queued()


def test_unreadable_checkpoint_skips_only_its_transcript():
    with box() as b:
        b.append(b.user(CORRECTIONS[0]))
        b.transcript.with_name("bad2.jsonl").write_bytes(
            b.user(CORRECTIONS[1]))
        b.mine()
        b.review()
        paths = sorted((b.data / "history-checkpoints").glob("*.json"))
        assert len(paths) == 2, paths
        for path in paths:
            path.unlink()
            path.mkdir()
        b.transcript.with_name("good.jsonl").write_bytes(
            b.user(CORRECTIONS[2]))
        command = b.command()
        command.remove("--queue")
        report = subprocess.run(
            command, env=b.env, capture_output=True, text=True,
            encoding="utf-8", timeout=60)
        result = b.run()
        for run in report, result:
            assert run.returncode == 2, run.stderr
            payload = json.loads(run.stdout)
            assert [c["message"] for c in payload["corrections"]] == [
                CORRECTIONS[2]], payload
            assert payload["scanned"] == {"files": 3, "skipped": 2}, payload
            assert payload["error"] == "checkpoint unreadable", payload
            assert sorted(Path(p).name for p in payload[
                "unreadable_checkpoints"]) == [p.name for p in paths], payload
        assert b.queued() == [CORRECTIONS[2]], b.queued()


# Runs ``mine-history`` while every checkpoint read is denied, without waits.
DENIED = """
import runpy, sys, time, types
sys.path.insert(0, sys.argv[1])
import history_mining as hm
real, reads = hm.Path.read_text, []
def read_text(path, *args, **kwargs):
    if path.parent.name == "history-checkpoints":
        reads.append(path.name)
        raise PermissionError(13, "Permission denied")
    return real(path, *args, **kwargs)
hm.Path.read_text = read_text
hm.time = types.SimpleNamespace(
    time=time.time, monotonic=time.monotonic, sleep=lambda seconds: None)
sys.argv = [sys.argv[1] + "/store.py"] + sys.argv[2:]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
finally:
    print("READS %d" % len(reads), file=sys.stderr)
"""


def test_only_the_first_denied_checkpoint_is_retried():
    with box() as b:
        for name in "one", "two", "three":
            b.transcript.with_name(name + ".jsonl").write_bytes(
                b.user(CORRECTIONS[0]))
        result = subprocess.run(
            [sys.executable, "-c", DENIED, str(SCRIPTS), *b.command()[2:]],
            env=b.env, capture_output=True, text=True, encoding="utf-8",
            timeout=60)
        assert result.returncode == 2, result.stderr
        # Seven tries for the first file, one for each of the other two.
        assert "READS 9" in result.stderr, result.stderr
        assert result.stderr.count("cannot be read") == 3, result.stderr
        payload = json.loads(result.stdout)
        assert len(set(payload["unreadable_checkpoints"])) == 3, payload
        assert b.queued() == [], b.queued()


def test_damaged_checkpoint_is_a_first_run():
    with box() as b:
        b.append(b.user(CORRECTIONS[0]))
        b.mine()
        b.review()
        (path,) = (b.data / "history-checkpoints").glob("*.json")
        path.write_bytes(b"{cut")
        assert "error" not in b.mine()
        assert b.queued() == [CORRECTIONS[0]], b.queued()


def test_failed_checkpoint_write_names_the_error():
    with box() as b:
        b.append(b.user(CORRECTIONS[0]))
        b.mine()
        (path,) = (b.data / "history-checkpoints").glob("*.json")
        path.with_name(path.name + ".lock").write_bytes(b"")
        result = b.run()
        assert result.returncode == 2, result.stderr
        assert "not advanced (TimeoutError)" in result.stderr, result.stderr


def test_refresh_of_waiting_transcripts_stops_after_one_failure():
    with box() as b:
        gone = b.project / "sub"
        gone.mkdir()
        text = b.user(CORRECTIONS[0], cwd=gone) + b.user(
            CORRECTIONS[1], cwd=gone)
        b.append(text)
        b.transcript.with_name("other.jsonl").write_bytes(text)
        b.mine("--limit", "0")
        gone.rmdir()
        paths = list((b.data / "history-checkpoints").glob("*.json"))
        assert len(paths) == 2, paths
        for path in paths:
            path.with_name(path.name + ".lock").write_bytes(b"")
        result = b.run()
        assert result.returncode == 0, result.stderr
        assert result.stderr.count("skipping held transcript") == 2, (
            result.stderr)
        assert result.stderr.count("could not refresh") == 1, result.stderr


def test_impossible_stored_count_is_ignored():
    with box() as b:
        b.append(b.error("t1"))
        b.mine()
        (path,) = (b.data / "history-checkpoints").glob("*.json")
        for size, expected in ((int("9" * 4300), []), (2 ** 53 + 1, []),
                               (2 ** 53, [2 ** 53])):
            state = dict(b.checkpoint(), pending={"connection_refused": size})
            path.write_text(json.dumps(state) + "\n", encoding="utf-8")
            patterns = b.mine()["error_patterns"]
            assert [p["count"] for p in patterns] == expected, patterns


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
