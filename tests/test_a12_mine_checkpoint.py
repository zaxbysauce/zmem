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

    def mine(self, *extra: str, rc: int = 0, timeout: int = 60) -> dict:
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "store.py"), "mine-history",
             "--transcript-dir", str(self.root), "--all-projects", "--queue",
             "--json", *extra],
            env=self.env, capture_output=True, text=True, encoding="utf-8",
            timeout=timeout)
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
