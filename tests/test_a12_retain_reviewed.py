"""Issue #719: a reviewed auto-retain candidate is not offered again."""
from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
NS = "project:a12-reviewed"


def _scratch():
    scratch = Path(tempfile.mkdtemp(prefix="zmem-a12-reviewed-"))
    atexit.register(shutil.rmtree, scratch, ignore_errors=True)
    return scratch


def _cli(scratch, args, stdin=""):
    env = dict(os.environ)
    env.pop("ZMEM_CAPTURE", None)
    env.update(ZMEM_DATA=str(scratch), ZMEM_STORE=str(scratch / "store.sqlite"),
               ZMEM_MODELS_DIR=str(scratch / "no-models"),
               ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_AUTO_RETAIN="1")
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py")] + args,
        input=stdin, capture_output=True, text=True, encoding="utf-8",
        env=env, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _row(n, text):
    return json.dumps({
        "evidence_id": "e-%d" % n, "text": text,
        "timestamp": "2026-09-10T10:00:0%dZ" % n, "session": "s",
        "namespace": NS, "host": "claude", "kind": "explicit"}) + "\n"


def _retain(scratch, rows):
    return json.loads(_cli(scratch, [
        "retain", "--namespace", NS, "--session", "s", "--host", "claude"],
        "".join(rows)))


def _queue(scratch):
    return json.loads(_cli(scratch, [
        "queue-list", "--namespace", NS, "--json"]))["items"]


FIRST = _row(1, "Remember: use staged deploys")
SECOND = _row(2, "Remember: use staged deploys for the api")


def _yield(turns):
    """The read counts `retain` adds when every line is a readable turn."""
    return {"files_seen": int(turns > 0), "turns_parsed": turns,
            "lines_skipped": 0}


def test_cleared_candidate_stays_cleared():
    for clear_args in (["--all"], ["--id"]):
        scratch = _scratch()
        assert _retain(scratch, [FIRST]) == {
            "count": 1, "ok": True, **_yield(1)}
        queued = _queue(scratch)
        counts = [len(queued)]
        if clear_args == ["--id"]:
            clear_args = ["--id", queued[0]["id"]]
        _cli(scratch, ["queue-clear", "--namespace", NS] + clear_args)
        counts.append(len(_queue(scratch)))
        result = _retain(scratch, [FIRST])
        counts.append(len(_queue(scratch)))
        assert counts == [1, 0, 0], (clear_args, counts)
        assert result == {"count": 0, "ok": True, **_yield(1)}, result


def test_only_new_candidate():
    scratch = _scratch()
    _retain(scratch, [FIRST])
    _cli(scratch, ["queue-clear", "--namespace", NS, "--all"])
    assert _retain(scratch, [FIRST, SECOND]) == {
        "count": 1, "ok": True, **_yield(2)}
    assert [i["evidence_ids"] for i in _queue(scratch)] == [["e-2"]]


def _error_rows(numbers):
    return [json.dumps({
        "evidence_id": "err-%d" % n, "text": "connection refused by the api",
        "runner_error": "connection refused by the api",
        "timestamp": "2026-09-10T10:00:%02dZ" % n, "session": "s",
        "namespace": NS, "host": "claude"}) + "\n" for n in numbers]


def test_outcome_keeps_one_id_as_the_group_changes():
    scratch = _scratch()
    for size in range(2, 9):
        _retain(scratch, _error_rows(range(1, size + 1)))
    assert len(_queue(scratch)) == 1, _queue(scratch)
    _cli(scratch, ["queue-clear", "--namespace", NS, "--all"])
    grown = _retain(scratch, _error_rows(range(1, 10)))
    shrunk = _retain(scratch, _error_rows(range(6, 10)))
    assert grown == {"count": 0, "ok": True, **_yield(9)}, grown
    assert shrunk == {"count": 0, "ok": True, **_yield(4)}, shrunk
    assert _queue(scratch) == []


def test_pending_outcome_follows_its_group():
    scratch = _scratch()
    _retain(scratch, _error_rows(range(1, 3)))
    first = _queue(scratch)[0]
    assert _retain(scratch, _error_rows(range(1, 31))) == {
        "count": 1, "ok": True, **_yield(30)}
    [grown] = _queue(scratch)
    assert grown["id"] == first["id"]
    assert grown["occurrences"] == 30, grown
    assert grown["review_priority"] > first["review_priority"], grown
    assert len(grown["evidence_ids"]) == 20, grown
    assert "err-30" in grown["evidence_ids"], grown
    # A shrunken window must not walk the record back.
    _retain(scratch, _error_rows(range(29, 31)))
    [kept] = _queue(scratch)
    assert (kept["occurrences"], kept["review_priority"]) == (
        30, grown["review_priority"]), kept


def test_handled_record_is_bounded():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import correction_queue as cq
    directory = _scratch()
    total = cq.HANDLED_IDS_MAX + 3
    cq._record_handled(
        NS, [{"id": "id-%d" % n, "retain_hash": "h"} for n in range(total)],
        directory)
    handled = cq.load_handled_ids(NS, directory)
    assert len(handled) == cq.HANDLED_IDS_MAX
    assert "id-2" not in handled and "id-%d" % (total - 1) in handled


def test_lost_outcome_refresh_is_not_a_success():
    scratch = _scratch()
    _retain(scratch, _error_rows(range(1, 3)))
    env = dict(os.environ, PYTHONPATH=str(SCRIPTS))
    env.pop("ZMEM_CAPTURE", None)
    env.update(ZMEM_DATA=str(scratch), ZMEM_STORE=str(scratch / "store.sqlite"),
               ZMEM_MODELS_DIR=str(scratch / "no-models"),
               ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_AUTO_RETAIN="1")
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c",
         "import runpy, sys\n"
         "import correction_queue as cq\n"
         "cq._atomic_write = lambda *a, **k: False\n"
         "sys.argv = sys.argv[1:]\n"
         "runpy.run_path(sys.argv[0], run_name='__main__')\n",
         str(SCRIPTS / "store.py"), "retain", "--namespace", NS,
         "--session", "s", "--host", "claude"],
        input="".join(_error_rows(range(1, 9))), capture_output=True,
        text=True, encoding="utf-8", env=env, timeout=60, check=False)
    [queued] = _queue(scratch)
    assert queued["occurrences"] == 2, queued
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "count": 0, "ok": False, **_yield(8)}, (
        "lost refresh reported as success", result.stdout, result.stderr)


def test_busy_queue_is_named():
    """Still ok:true: nothing is lost, the next run offers the same."""
    sys.path.insert(0, str(SCRIPTS))
    import correction_queue as cq
    scratch = _scratch()
    (scratch / "queue").mkdir()
    with cq.queue_lock(NS, scratch / "queue") as acquired:
        assert acquired
        result = _retain(scratch, [FIRST])
    assert result == {"count": 0, "ok": True, "reason": "queue_busy",
                      **_yield(1)}, (
        "busy queue has no reason", result)
    assert _retain(scratch, [FIRST]) == {
        "count": 1, "ok": True, **_yield(1)}


if __name__ == "__main__":
    for _name, _test in list(globals().items()):
        if _name.startswith("test_") and callable(_test):
            _test()
            print("ok", _name)
