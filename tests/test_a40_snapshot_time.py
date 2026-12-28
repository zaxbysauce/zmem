"""Issue #715: a hub that needs seconds to send the snapshot still gets it
stored, the prompt does not wait for it, and a failure is reported honestly.

At base the hook downloads the snapshot before it answers, with at most a
quarter of its remaining time. A hub that needs longer never gets its
snapshot stored, the printed reason is ``hub-unreachable`` and
``doctor --fleet`` says nothing.

The end-to-end tests run the real ``broker_cli.py`` against a hub on a local
socket, which holds its answer until the test releases it. The ``mcp``
package is replaced by tests/support/fake_mcp, so they also run where the
real package is not installed.

Run: python tests/test_a40_snapshot_time.py
"""

from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import asyncio
import contextlib
import errno
import gc
import io
import json
import os
import shutil
import socketserver
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import test_a12_snapshot_parallel_refresh as a12

import doctor  # noqa: E402  (a12 puts the scripts dir on sys.path)
from fleet import snapshot as fsnap  # noqa: E402
from fleet import transport  # noqa: E402

BROKER_CLI = a12.SCRIPTS_DIR / "fleet" / "broker_cli.py"
LAUNCHER = a12.REPO_ROOT / "hooks" / "zmem-launch.js"
FAKE_MCP = Path(__file__).resolve().parent / "support" / "fake_mcp"
HOOK_LIMIT_S = 12  # hooks/timeout-budget.json: the launcher's watchdog
MEMORY = "live memory from the hub"
# Only ends a test that hangs. The one result that depends on the speed of
# the machine is the time limit that test_prompt_deadline checks.
PATIENCE_S = 120
HAS_PROC = Path("/proc/self/environ").exists()


class Hub(socketserver.ThreadingTCPServer):
    """Answers the calls of tests/support/fake_mcp. A call of a tool in
    ``hold`` ("every": all of them) gets no answer before ``release()``."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, *hold, payload=None):
        super().__init__(("127.0.0.1", 0), _HubCall)
        self.hold = hold
        self.payload = payload or a12.make_payload(3)
        self.released = threading.Event()
        self.closing = False
        self.snapshot_calls = []
        self.url = "http://127.0.0.1:%d/mcp" % self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def release(self):
        self.released.set()

    def stop(self):
        self.closing = True  # held calls end now, without an answer
        self.release()
        self.shutdown()
        self.server_close()

    def wait_for_snapshot_call(self):
        wait_until(lambda: self.snapshot_calls, "no refresh asked the hub")

    def answer(self, tool):
        if tool == "snapshot":
            return self.payload
        if tool == "prefetch":
            return {**transport._empty_envelope("ok"), "count": 1,
                    "rendered": MEMORY}
        return {"ok": False}


class _HubCall(socketserver.StreamRequestHandler):
    def handle(self):
        request = json.loads(self.rfile.readline() or b"{}")
        tool = request.get("tool")
        if tool == "snapshot":
            self.server.snapshot_calls.append(request["arguments"])
        if tool in self.server.hold or "every" in self.server.hold:
            self.server.released.wait()
        if self.server.closing:
            return
        with contextlib.suppress(OSError):
            self.wfile.write(
                json.dumps(self.server.answer(tool)).encode("utf-8") + b"\n")


def wait_until(check, message):
    deadline = time.monotonic() + PATIENCE_S
    while not check():
        assert time.monotonic() < deadline, message
        time.sleep(0.05)


class Client:
    def __init__(self, tmp):
        self.tmp = tmp
        self.data = tmp / "data"
        self.data.mkdir()
        self.broker = self.data / "broker"
        self.marker = self.broker / "refresh-backoff.json"
        self.store = self.data / "store.sqlite"
        self.env = {
            **{k: v for k, v in os.environ.items()
               if not k.startswith(("ZMEM_", "CLAUDE_", "ZCODE_"))},
            "HOME": str(tmp), "USERPROFILE": str(tmp),
            "ZMEM_DATA": str(self.data), "ZMEM_NAMESPACE": "project:a40",
            "ZMEM_MCP_TOKEN": "test", "ZMEM_PYTHON": sys.executable,
            "PYTHONPATH": str(FAKE_MCP), "PYTHONUTF8": "1",
        }

    def connect(self, hub):
        self.env.update(ZMEM_MODE="remote", ZMEM_REMOTE_URL=hub.url)

    def prompt(self, argv=None, cwd=None, **env):
        """One user prompt; returns (output, seconds). The call returns when
        the hook has ended and nothing holds its output pipes any more, which
        is also what the launcher and the host wait for."""
        started = time.monotonic()
        done = subprocess.run(
            argv or [sys.executable, str(BROKER_CLI), "UserPromptSubmit"],
            input=json.dumps({"session_id": "s1", "prompt": "what is new?",
                              "cwd": str(self.data)}),
            env={**self.env, **env}, cwd=cwd or self.data,
            capture_output=True, text=True, encoding="utf-8",
            timeout=PATIENCE_S)
        assert done.returncode == 0, done.stderr
        return done.stdout, time.monotonic() - started

    def connected_prompt(self, argv=None, **options):
        """A prompt that the hub answered. A busy machine can need more time
        than the hook has for that; then the prompt is repeated."""
        for _attempt in range(10):
            output, seconds = self.prompt(argv, **options)
            if MEMORY in output:
                return output, seconds
            fsnap.clear_stamp(self.env)
        raise AssertionError(f"no prompt reached the hub: {output}")

    def run_worker(self, setup=""):
        """Run the body of the detached process in a child and wait for it.
        ``setup`` runs first and can change ``snapshot``."""
        code = (f"import sys; sys.path.insert(0, {str(a12.SCRIPTS_DIR)!r})\n"
                f"sys.path.insert(0, {str(FAKE_MCP)!r})\n"
                f"from fleet import snapshot\n{setup}\n"
                "sys.exit(snapshot._run_refresh_worker())\n")
        return subprocess.run(
            [sys.executable, "-c", code], env=self.env, cwd=self.tmp,
            capture_output=True, text=True, encoding="utf-8",
            timeout=PATIENCE_S)

    def write_marker(self, kind, age=0.0):
        fsnap._write_backoff_marker(self.env, kind, kind)
        self.age_marker(age)

    def age_marker(self, age):
        marker = json.loads(self.marker.read_text("utf-8"))
        marker["failed_at"] -= age
        self.marker.write_text(json.dumps(marker), encoding="utf-8")

    def reason(self):
        try:
            return json.loads(self.marker.read_text("utf-8"))["reason"]
        except (OSError, ValueError):
            return None  # absent, or being written

    def wait_for_reason(self, reason):
        wait_until(lambda: self.reason() == reason,
                   f"the marker says {self.reason()}, not {reason}")

    def wait_for_snapshot(self):
        deadline = time.monotonic() + PATIENCE_S
        while time.monotonic() < deadline:
            conn, meta = fsnap._load(self.env)
            if conn is not None:
                rows = conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
                conn.close()
                # The worker clears its marker after the publish.
                if not self.marker.exists():
                    return rows, fsnap._state(meta)
            time.sleep(0.1)
        raise AssertionError(
            "no snapshot stored; the broker dir holds "
            f"{sorted(p.name for p in self.broker.glob('*'))}")

    def workers(self):
        """The processes that use this data dir; needs HAS_PROC."""
        needle = f"ZMEM_DATA={self.data}".encode()
        found = []
        for environ in Path("/proc").glob("[0-9]*/environ"):
            with contextlib.suppress(OSError):
                if (needle in environ.read_bytes().split(b"\0")
                        and environ.parent.name != str(os.getpid())):
                    found.append(int(environ.parent.name))
        return found


@contextlib.contextmanager
def client(hub=None):
    tmp = Path(tempfile.mkdtemp(prefix="zmem-a40-"))
    try:
        c = Client(tmp)
        if hub is not None:
            c.connect(hub)
        yield c
    finally:
        if hub is not None:
            hub.stop()
        deadline = time.monotonic() + PATIENCE_S
        while tmp.exists() and time.monotonic() < deadline:
            if "c" in locals() and c.workers():
                time.sleep(0.1)
                continue
            # storelib.readonly leaves a corrupt file open until then, and
            # Windows does not remove an open file.
            gc.collect()
            shutil.rmtree(tmp, ignore_errors=True)
            time.sleep(0.1)
    assert not tmp.exists(), "a refresh process did not end"


def stopped_refresh(c, call, limit=PATIENCE_S):
    """One refresh whose hub call is ``call``; returns what it printed."""
    http = transport.McpHttp(
        url="http://hub.invalid", executor=transport.DeadlineExecutor(),
        call_fn=call, deadline_s=limit)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert fsnap._refresh(http, c.env, None) is False
    return err.getvalue()


def timed_out_refresh(c):
    return stopped_refresh(c, _never, limit=0.3)


async def _never(*_args):
    await asyncio.Event().wait()


async def _refused(*_args):
    raise ConnectionRefusedError("no hub here")


def write_pair(c, rows=1):
    fsnap._build_from_payload(a12.make_payload(rows), c.env)


def refused_payload(c, payload):
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert fsnap._refresh(a12.Hub(payload), c.env, None) is False
    return snapshot_check(c)["details"]


def snapshot_check(c):
    return doctor._check_fleet_snapshot_age(c.store)


@contextlib.contextmanager
def fake_start(error=None):
    """Replaces the start of the detached process; yields the starts."""
    starts = []

    def popen(argv, **kwargs):
        data = Path(kwargs["env"]["ZMEM_DATA"])
        starts.append({**kwargs, "argv": argv, "marker": json.loads(
            (data / "broker" / "refresh-backoff.json").read_text("utf-8"))})
        if error is not None:
            raise error

    with mock.patch.object(fsnap.subprocess, "Popen", popen):
        yield starts


# --- AC1: the snapshot is stored, the prompt does not wait ----------------

def test_slow_payload_is_stored():
    hub = Hub("snapshot")
    with client(hub) as c:
        c.connected_prompt()  # returns although the hub holds its answer
        hub.wait_for_snapshot_call()
        assert not (c.broker / "snapshot.sqlite").exists()
        hub.release()
        assert c.wait_for_snapshot() == (3, "valid")
        assert hub.snapshot_calls[0]["deadline_ms"] >= 60_000


def test_launcher_does_not_wait_for_the_download():
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("no node")
    hub = Hub("snapshot")
    with client(hub) as c:
        # Without its watchdog a launcher that waits runs into the timeout.
        c.connected_prompt([node, str(LAUNCHER), "recall"],
                           ZMEM_LAUNCHER_WATCHDOG_MS="3600000")
        hub.release()
        assert c.wait_for_snapshot() == (3, "valid")


def test_next_prompt_starts_no_second_download():
    hub = Hub("snapshot")
    with client(hub) as c:
        c.connected_prompt()
        c.connected_prompt()
        hub.release()
        assert c.wait_for_snapshot() == (3, "valid")
        c.connected_prompt()  # the snapshot is fresh now
        # A started process has a marker until the hub has answered it.
        assert not c.marker.exists()
        assert len(hub.snapshot_calls) == 1


def test_connected_prompt_does_not_open_the_snapshot():
    # Another process holds the file; the prompt must neither wait for it
    # nor take the snapshot for a missing one and download it again.
    hub = Hub()
    with client(hub) as c:
        write_pair(c)
        with contextlib.closing(sqlite3.connect(
                c.broker / "snapshot.sqlite", isolation_level=None)) as held:
            held.execute("BEGIN EXCLUSIVE")
            c.connected_prompt()
            assert not c.marker.exists()
            assert fsnap._load(c.env)[0] is None  # and readers fail open
        assert hub.snapshot_calls == []


def test_reconnect_refreshes_a_fresh_pair_and_clears_the_stamp():
    hub = Hub()
    with client(hub) as c:
        write_pair(c)
        fsnap.write_stamp(c.env)
        c.prompt()
        for _attempt in range(10):
            if hub.snapshot_calls or c.marker.exists():
                break
            c.prompt()  # the hub did not answer in time: still armed
        wait_until(lambda: not fsnap.stamp_present(c.env), "still armed")
        assert c.wait_for_snapshot() == (3, "valid")


def test_worker_ends_at_its_own_limit():
    hub = Hub("snapshot")
    with client(hub) as c:
        write_pair(c)
        # The limit starts to run when the hub has the call, so that a slow
        # start of the process cannot use it up.
        called = c.tmp / "called"

        def report():
            hub.wait_for_snapshot_call()
            called.touch()

        threading.Thread(target=report, daemon=True).start()
        done = c.run_worker(
            "import os, threading, time\n"
            "class Timer(threading.Timer):\n"
            "    def run(self):\n"
            f"        while not os.path.exists({str(called)!r}):\n"
            "            time.sleep(0.05)\n"
            "        super().run()\n"
            "threading.Timer = Timer\n"
            "snapshot.WORKER_LIMIT_S = 0.2")
        assert done.returncode == 1, done.stderr
        assert len(hub.snapshot_calls) == 1, done.stderr
        check = snapshot_check(c)
        assert check["status"] == "pass", check  # the old pair is still good


# --- the detached process ---------------------------------------------------

def test_marker_is_written_before_the_process_starts():
    # A process that dies at once must leave a trace, and the next prompt
    # must not start a second one.
    with client() as c, fake_start() as starts:
        fsnap._start_refresh(c.env)
        assert starts[0]["marker"]["reason"] == "unfinished"


def test_dead_process_blocks_only_until_its_limit():
    # Issue #437: after a reconnect the refresh is retried soon. A process
    # that was killed cannot hold that up for a whole refresh interval.
    limit = fsnap.WORKER_LIMIT_S
    assert limit < fsnap.REFRESH_INTERVAL_S
    for fresh_pair in (True, False):
        for age, starts_wanted in ((0, 0), (limit - 60, 0), (limit + 1, 1)):
            with client() as c, fake_start() as starts:
                if fresh_pair:
                    write_pair(c)
                fsnap.write_stamp(c.env)
                c.write_marker("unfinished", age)
                fsnap._start_refresh(c.env)
                assert len(starts) == starts_wanted, (fresh_pair, age)


def test_crash_is_reported_when_another_refresh_removed_the_marker():
    # Two prompts at once start two processes. The first one can remove the
    # marker of the second one before that has the lock.
    with client(Hub()) as c:
        c.broker.mkdir()  # as the hook does; else the process ends at once
        done = c.run_worker(
            "import os\n"
            "snapshot._refresh_locked = lambda *_args: os._exit(9)")
        assert done.returncode == 9, done.stderr
        assert c.reason() == "unfinished"


def test_completed_refresh_cleans_up_before_the_next_one_can_start():
    states, clear = [], fsnap.clear_stamp

    def clear_and_look(env):
        with fsnap._refresh_lock(env) as locked:
            states.append(locked)
        clear(env)

    with client() as c:
        fsnap.write_stamp(c.env)
        with mock.patch.object(fsnap, "clear_stamp", clear_and_look):
            assert fsnap._maybe_refresh(a12.Hub(a12.make_payload(1)), c.env)
        assert states == [False], "the lock was free during the clean-up"
        assert not c.marker.exists()
        assert not fsnap.stamp_present(c.env)


def test_marker_is_written_and_removed_under_the_lock():
    # An earlier refresh can remove the marker until it frees the lock, and
    # the next prompt can write its own as soon as this one frees it.
    real_lock, real_refresh = fsnap._refresh_lock, fsnap._refresh_locked
    during, at_release = [], []

    with client() as c:
        @contextlib.contextmanager
        def lock(env):
            with real_lock(env) as locked:
                c.marker.unlink(missing_ok=True)  # the earlier refresh
                yield locked
                at_release.append(
                    (c.marker.exists(), fsnap.stamp_present(env)))

        def refresh(*args):
            during.append(c.marker.exists())
            return real_refresh(*args)

        fsnap.write_stamp(c.env)
        with mock.patch.object(fsnap, "_refresh_lock", lock), \
                mock.patch.object(fsnap, "_refresh_locked", refresh):
            assert fsnap._maybe_refresh(a12.Hub(a12.make_payload(1)), c.env)
    assert during == [True], f"marker during the refresh: {during}"
    assert at_release == [(False, False)], (
        f"(marker, stamp) when the lock is freed: {at_release}")


def test_failed_start_is_reported_and_not_repeated_at_every_prompt():
    for fresh_pair in (True, False):
        with client() as c, fake_start(
                BlockingIOError(errno.EAGAIN, "no process")) as starts:
            if fresh_pair:
                write_pair(c)
            fsnap.write_stamp(c.env)
            for _prompt in range(3):
                fsnap._start_refresh(c.env)
            assert len(starts) == 1, "each prompt tries to start a process"
            details = snapshot_check(c)["details"]
            assert details["last_failure"] == "start-failed", details
            assert "EAGAIN" in details["last_failure_detail"], details
            c.age_marker(fsnap.WORKER_LIMIT_S + 1)
            fsnap._start_refresh(c.env)
            assert len(starts) == 2, "the retry waits longer than the limit"


def test_disk_error_is_not_retried_at_every_prompt():
    # Each attempt is a full download, also beside a fresh pair.
    def full_disk(*_args):
        raise OSError(errno.ENOSPC, "No space left")

    for fresh_pair in (True, False):
        with client() as c:
            if fresh_pair:
                write_pair(c)
            fsnap.write_stamp(c.env)
            hub = a12.Hub(a12.make_payload(2))
            with mock.patch.object(fsnap, "_fill_source", full_disk):
                for _prompt in range(3):
                    assert not fsnap._maybe_refresh(hub, c.env)
            assert c.reason() == "storage-error"
            assert hub.calls == 1, (fresh_pair, hub.calls)
            c.age_marker(fsnap.WORKER_LIMIT_S + 1)
            assert fsnap._maybe_refresh(hub, c.env), fresh_pair


def test_refused_payload_is_not_retried_at_every_prompt():
    # Issue #437: the same bad row comes back with every download. Without a
    # usable pair the wait is the whole interval.
    payload = a12.make_payload(1)
    payload["rows"][0][0] = "legacy-id-777"
    for fresh_pair, wait in ((True, fsnap.WORKER_LIMIT_S),
                             (False, fsnap.REFRESH_INTERVAL_S)):
        with client() as c:
            if fresh_pair:
                write_pair(c)
            fsnap.write_stamp(c.env)
            hub = a12.Hub(payload)
            for age, calls in ((0, 1), (0, 1), (wait - 60, 1), (61, 2)):
                if age:
                    c.age_marker(age)
                fsnap._maybe_refresh(hub, c.env)
                assert hub.calls == calls, (fresh_pair, age, hub.calls)
            assert c.reason() == "payload-invalid"


def test_denied_directory_does_not_hold_up_the_hook():
    # tempfile.mkdtemp on Windows takes this error for a name that exists,
    # and tries again for as long as the hook lives.
    real, tries = os.mkdir, []

    def denied(path, *args, **kwargs):
        if Path(path).parent.name != "payload-src":
            return real(path, *args, **kwargs)
        tries.append(path)
        if len(tries) > 20:
            raise OSError(errno.EIO, "enough")
        raise PermissionError(errno.EACCES, "denied")

    with client() as c, fake_start() as starts:
        (c.broker / "payload-src").mkdir(parents=True)
        with mock.patch.object(os, "mkdir", denied):
            fsnap._start_refresh(c.env)
        assert len(tries) == 1, len(tries)
        assert starts == [], "a refresh that cannot store its result"


def test_failed_marker_write_keeps_the_old_marker():
    # A full disk must not turn the marker into an empty file, which reads
    # as "no failure".
    def full_disk(_value, handle):
        handle.write("{")
        raise OSError(errno.ENOSPC, "No space left")

    with client() as c:
        c.write_marker("unfinished")
        with mock.patch.object(fsnap.json, "dump", full_disk):
            assert not fsnap._write_backoff_marker(c.env, "worker", "x")
        assert c.reason() == "unfinished"
        files = [p.name for p in c.broker.rglob("*") if p.is_file()]
        assert files == [c.marker.name], files


def test_process_does_not_belong_to_the_hook():
    # Not to its session (the launcher kills that), its pipes, or its
    # directory: Windows cannot update a plugin directory that is in use.
    with client() as c, fake_start() as starts:
        fsnap._start_refresh(c.env)
        start = starts[0]
        if os.name == "nt":
            # CREATE_NO_WINDOW, which DETACHED_PROCESS would switch off. A
            # venv's python.exe starts the real one, which then would open a
            # console window.
            assert start["creationflags"] & 0x08000000, start
            assert not start["creationflags"] & 0x00000008, start
        else:
            assert start["start_new_session"] is True, start
        for stream in ("stdin", "stdout", "stderr"):
            assert start[stream] == subprocess.DEVNULL, stream
        cwd = Path(start["cwd"])
        assert cwd == Path(cwd.anchor), "only a root is never in the way"
    hub = Hub("snapshot")
    with client(hub) as c:
        plugin = c.tmp / "plugin"
        plugin.mkdir()
        c.connected_prompt(cwd=plugin)
        hub.wait_for_snapshot_call()
        workers = c.workers()
        assert workers or not HAS_PROC
        for pid in workers:
            assert os.getsid(pid) == pid
        plugin.rename(c.tmp / "updated")
        hub.release()
        assert c.wait_for_snapshot() == (3, "valid")


def test_relative_paths_keep_their_meaning_in_the_process():
    hub = Hub()
    with client(hub) as c:
        c.connected_prompt(cwd=c.tmp, ZMEM_DATA="data")
        assert c.wait_for_snapshot() == (3, "valid")
    with client() as c, fake_start() as starts:
        fsnap._start_refresh({**c.env, "ZMEM_MCP_TOKEN_FILE": "t.json"})
        token_file = starts[0]["env"]["ZMEM_MCP_TOKEN_FILE"]
        assert token_file == os.path.abspath("t.json")
    here = os.getcwd()
    two = os.pathsep.join
    for key, value, wanted in (
            ("SSL_CERT_FILE", "ca.pem", os.path.abspath("ca.pem")),
            ("SSL_CERT_DIR", "certs", os.path.abspath("certs")),
            ("SSL_CERT_DIR", two(["a", "", here]),
             two([os.path.abspath("a"), here])),
            # An empty entry of PYTHONPATH is the current directory.
            ("PYTHONPATH", two(["lib", "", here]),
             two([os.path.abspath("lib"), here, here])),
            ("PYTHONPATH", "", "")):
        with client() as c, fake_start() as starts:
            fsnap._start_refresh({**c.env, key: value})
            got = starts[0]["env"][key]
            assert got == wanted, (key, value, got)


def test_process_does_not_bring_back_a_removed_data_dir():
    hub = Hub()
    with client(hub) as c:
        shutil.rmtree(c.data)
        c.run_worker()
        assert not c.data.exists(), "created by a late start"
        assert hub.snapshot_calls == [], "nobody can use this download"
    if not HAS_PROC:
        return  # on Windows the open lock file keeps the directory
    for payload in (a12.make_payload(2), {"error": "too big"}):
        hub = Hub("snapshot", payload=payload)
        with client(hub) as c:
            c.connected_prompt()
            hub.wait_for_snapshot_call()
            assert c.workers()
            shutil.rmtree(c.data)
            hub.release()
            wait_until(lambda: not c.workers(), "the process did not end")
            assert not c.data.exists(), sorted(c.data.rglob("*"))


# --- AC2: the reason ------------------------------------------------------

def test_reason_is_a_time_limit():
    with client() as c:
        printed = timed_out_refresh(c)
        assert "refresh refused" in printed
        assert "hub-unreachable" not in printed, printed
        assert "(time-limit)" in printed, printed
        assert c.reason() == "time-limit"


def test_unreachable_hub_keeps_its_reason():
    with client() as c:
        printed = stopped_refresh(c, _refused)
        assert "(hub-unreachable): hub-unreachable" in printed, printed


def test_time_limit_is_not_retried_at_every_prompt():
    # A download that ran into its limit is expensive. The next one waits for
    # the interval even when a fresh pair and an armed stamp exist, unlike
    # after an outage.
    for fail, wanted_calls in (
            (timed_out_refresh, 0),
            (lambda c: stopped_refresh(c, _refused), 1)):
        with client() as c:
            write_pair(c)
            fsnap.write_stamp(c.env)
            fail(c)
            hub = a12.Hub(a12.make_payload(2))
            fsnap._maybe_refresh(hub, c.env)
            assert hub.calls == wanted_calls


# --- the detail of a refusal ------------------------------------------------

def test_refused_row_is_named_by_doctor():
    # Issue #437: the operator must learn which row blocks the refresh. The
    # process that finds it has no stderr that anybody reads.
    payload = a12.make_payload(3)
    payload["rows"][1][0] = "legacy-id-777"
    hub = Hub(payload=payload)
    with client(hub) as c:
        c.connected_prompt()
        c.wait_for_reason("payload-invalid")
        check = snapshot_check(c)
        for part in ("payload-invalid", "row 1", "legacy-id-777"):
            assert part in check["summary"], check
        assert "row 1" in check["details"]["last_failure_detail"], check


def test_doctor_names_the_refusal_beside_a_damaged_pair():
    # That pair is what makes the refresh due.
    payload = a12.make_payload(1)
    payload["rows"][0][0] = "legacy-id-777"
    for damage in (lambda c: (c.broker / "snapshot.sqlite").unlink(),
                   lambda c: (c.broker / "snapshot.sqlite").write_bytes(b"x")):
        with client() as c:
            write_pair(c)
            damage(c)
            details = refused_payload(c, payload)
            assert "legacy-id-777" in details["last_failure_detail"], details


def test_refusal_detail_holds_no_memory_text():
    text = "the text of a memory"
    short_row = ["id", text]
    not_an_id = a12.make_row("x")
    not_an_id[0] = [text]
    bad_scalar = a12.make_payload(1)
    bad_scalar["payload_bytes"] = text
    bad_expiry = a12.make_payload(1)
    bad_expiry["expiry"] = [[text]]
    payloads = [
        ({**a12.make_payload(0), "rows": [a12.make_row("ok"), short_row]},
         "row 1"),
        ({**a12.make_payload(0), "rows": [not_an_id]}, "row 0"),
        (bad_scalar, "payload_bytes"),
        (bad_expiry, "expiry"),
    ]
    for payload, named in payloads:
        with client() as c:
            details = refused_payload(c, payload)
            assert named in details["last_failure_detail"], details
            for path in c.data.rglob("*"):
                if path.is_file():
                    assert text.encode() not in path.read_bytes(), path.name


def test_refusal_detail_is_bounded_and_printable():
    for bad_id in ("x\x1b[2J\n\u202e" + "y" * 5000, "\U0001f600" * 5000):
        payload = a12.make_payload(1)
        payload["rows"][0][0] = bad_id
        with client() as c:
            detail = refused_payload(c, payload)["last_failure_detail"]
            assert "row 0" in detail, detail
            assert len(detail) <= 200, len(detail)
            assert detail.isascii() and detail.isprintable(), detail


def test_disk_error_is_not_an_invalid_payload():
    def full_disk(src, dst, **_kwargs):
        if Path(dst) == c.marker:
            return os.replace(src, dst)
        raise OSError(errno.ENOSPC, "No space left", "/srv/me/snapshot")

    def full_database(src, _payload, _prepared):
        with contextlib.closing(sqlite3.connect(src)) as conn:
            conn.execute("CREATE TABLE t (x)")
            conn.execute("PRAGMA max_page_count = 2")
            conn.execute("INSERT INTO t VALUES (zeroblob(1000000))")

    def full_in_vacuum(**_kwargs):
        try:
            full_database(":memory:", None, None)
        except sqlite3.Error as exc:
            raise ValueError("snapshot compaction failed") from exc

    for name, fake, code in (
            ("_replace", full_disk, "ENOSPC"),
            ("_fill_source", full_database, "SQLITE_FULL"),
            ("build_snapshot", full_in_vacuum, "SQLITE_FULL")):
        with client() as c, mock.patch.object(fsnap, name, fake):
            details = refused_payload(c, a12.make_payload(1))
            assert details["last_failure"] == "storage-error", details
            assert code in details["last_failure_detail"], details
            assert "/srv/me" not in c.marker.read_text("utf-8")


def test_unexpected_error_in_the_process_is_reported():
    with client(Hub()) as c:
        c.write_marker("unfinished")
        done = c.run_worker(
            "def fail(*_args): raise RuntimeError('the text of a memory')\n"
            "snapshot._refresh_and_clear = fail")
        assert done.returncode == 1, done.stderr
        details = snapshot_check(c)["details"]
        assert details["last_failure"] == "worker-error", details
        assert details["last_failure_detail"] == "RuntimeError", details


def test_unexpected_error_is_reported_before_the_lock_is_free():
    # The next refresh can take the lock at once, and the marker is then its.
    with client(Hub()) as c:
        c.broker.mkdir()
        done = c.run_worker(
            "import contextlib\n"
            "def fail(*_args): raise RuntimeError('the text of a memory')\n"
            "snapshot._refresh_locked = fail\n"
            "real_lock = snapshot._refresh_lock\n"
            "@contextlib.contextmanager\n"
            "def lock(env):\n"
            "    try:\n"
            "        with real_lock(env) as locked:\n"
            "            try:\n"
            "                yield locked\n"
            "            finally:\n"
            f"                print(open({str(c.marker)!r}).read())\n"
            "    finally:\n"
            "        snapshot._write_backoff_marker(\n"
            "            env, 'refused', 'hub-refused')  # the next refresh\n"
            "snapshot._refresh_lock = lock")
        assert done.returncode == 1, done.stderr
        assert c.reason() == "hub-refused", (
            f"the marker of the next refresh became {c.reason()}")
        ours = json.loads(done.stdout)
        assert (ours["reason"], ours["detail"]) == (
            "worker-error", "RuntimeError"), ours


def test_marker_is_owner_only():
    with client() as c:
        real_open = fsnap.os.open
        scratch_root = c.marker.parent / "payload-src"
        create_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        reasons = ("payload-invalid", "hub-refused")
        for index, reason in enumerate(reasons):
            scratch_opens = []
            final_opens = []

            def observe_open(path, flags, mode=0o777, **kwargs):
                if isinstance(path, (str, os.PathLike)):
                    opened = Path(path)
                    if opened == c.marker:
                        final_opens.append(opened)
                    if (opened.name == c.marker.name
                            and opened.parent.parent == scratch_root
                            and flags == create_flags):
                        scratch_opens.append((opened, mode))
                return real_open(path, flags, mode, **kwargs)

            with mock.patch.object(fsnap.os, "open", new=observe_open):
                assert fsnap._write_backoff_marker(c.env, "refused", reason) is True
            assert not final_opens, "the marker must be published by replacement"
            assert len(scratch_opens) == 1, "expected exactly one marker scratch open"
            scratch, requested_mode = scratch_opens[0]
            assert requested_mode == 0o600, "marker scratch mode must be 0600"
            marker = json.loads(c.marker.read_text(encoding="utf-8"))
            assert marker["reason"] == reason, "published marker reason differs"
            assert not scratch.exists(), "published scratch marker remains"

            # Windows does not expose POSIX ownership bits in stat().
            if os.name != "nt":
                assert stat.S_IMODE(c.marker.stat().st_mode) == 0o600, reason
                if index == 0:
                    c.marker.chmod(0o644)


def test_marker_reason_is_optional():
    with client() as c:
        fsnap._write_backoff_marker(c.env, fsnap._BACKOFF_KIND_REFUSED)
        details = snapshot_check(c)["details"]
        assert details["last_failure"] == "refused", details


# --- AC3: doctor ----------------------------------------------------------

def test_doctor_shows_failed_refresh():
    with client() as c:
        assert snapshot_check(c)["status"] == "skip"
        assert not c.broker.exists(), "doctor must not create anything"
        timed_out_refresh(c)
        check = snapshot_check(c)
        assert check["status"] == "warn", check
        assert "time-limit" in check["summary"], check
        assert check["details"]["last_failure"] == "time-limit", check
        assert check["details"]["last_failure_age_s"] >= 0, check


def test_doctor_tells_a_running_refresh_from_a_dead_one():
    with client() as c:
        c.write_marker("unfinished")
        check = snapshot_check(c)
        assert check["status"] == "skip", check
        assert "in progress" in check["summary"], check
        c.write_marker("unfinished", 3600)
        check = snapshot_check(c)
        assert check["status"] == "warn", check
        assert "unfinished" in check["summary"], check


def test_doctor_reads_old_and_broken_markers():
    with client() as c:
        c.broker.mkdir()
        for text, status in (
                (json.dumps({"failed_at": time.time(), "kind": "transport"}),
                 "warn"),
                (json.dumps({"failed_at": time.time(), "kind": "transport",
                             "detail": ["x"]}), "warn"),
                ("[]", "skip"), ("{", "skip"),
                ('{"failed_at": 1e400}', "skip"),
                ('{"failed_at": "x"}', "skip")):
            c.marker.write_text(text, encoding="utf-8")
            assert snapshot_check(c)["status"] == status, text


def test_doctor_adds_the_failure_to_an_existing_snapshot():
    with client() as c:
        write_pair(c)
        stopped_refresh(c, _refused)
        check = snapshot_check(c)
        assert check["status"] == "pass", check
        assert check["details"]["last_failure"] == "hub-unreachable", check


def test_doctor_uses_the_metadata_inside_the_snapshot():
    # As a reader does when a publish ended between its two files.
    with client() as c:
        sidecar = c.broker / "snapshot.meta.json"
        write_pair(c, rows=1)
        older = sidecar.read_bytes()
        write_pair(c, rows=2)
        for write in (lambda: sidecar.write_bytes(older), sidecar.unlink):
            write()
            check = snapshot_check(c)
            assert check["status"] == "pass", check
            assert check["details"]["revision"] == 2, check


# --- AC4: the prompt returns in time --------------------------------------

def test_prompt_deadline():
    for held, prompt in (("every", Client.prompt),
                         ("snapshot", Client.connected_prompt)):
        with client(Hub(held)) as c:
            output, seconds = prompt(c)
            assert seconds < HOOK_LIMIT_S, f"{held}: {seconds:.1f} s"
            assert "<<<ZMEM_JSON>>>" in output, output
            assert (MEMORY in output) == (held == "snapshot"), output


def load_tests(_loader, _tests, _pattern):
    return unittest.TestSuite(
        unittest.FunctionTestCase(value) for name, value in globals().items()
        if name.startswith("test_") and callable(value))


if __name__ == "__main__":
    unittest.main(verbosity=2)
