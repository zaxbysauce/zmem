"""Issue #715: a hub that needs seconds to send the snapshot still gets it
stored, the prompt does not wait for it, and a failure is reported honestly.

At base the hook downloads the snapshot before it answers, with at most a
quarter of its remaining time. A hub that needs longer never gets its
snapshot stored, the printed reason is ``hub-unreachable`` and
``doctor --fleet`` says nothing.

The end-to-end tests run the real ``broker_cli.py`` against a hub on a local
socket. The ``mcp`` package is replaced by tests/support/fake_mcp, so they
also run where the real package is not installed.

Run: python tests/test_a40_snapshot_time.py
"""

from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import asyncio
import contextlib
import io
import json
import os
import shutil
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import test_a12_snapshot_parallel_refresh as a12

import doctor  # noqa: E402  (a12 puts the scripts dir on sys.path)
from fleet import snapshot as fsnap  # noqa: E402
from fleet import transport  # noqa: E402

BROKER_CLI = a12.SCRIPTS_DIR / "fleet" / "broker_cli.py"
LAUNCHER = a12.REPO_ROOT / "hooks" / "zmem-launch.js"
FAKE_MCP = Path(__file__).resolve().parent / "support" / "fake_mcp"
HOOK_LIMIT_S = 12  # hooks/timeout-budget.json: the launcher's watchdog
MEMORY = "live memory from the hub"


class Hub(socketserver.ThreadingTCPServer):
    """Answers the calls of tests/support/fake_mcp. ``delays`` maps a tool to
    seconds of silence before its answer."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, **delays):
        super().__init__(("127.0.0.1", 0), _HubCall)
        self.delays = delays
        self.closing = threading.Event()
        self.snapshot_sent = threading.Event()
        self.snapshot_calls = []
        self.url = "http://127.0.0.1:%d/mcp" % self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def stop(self):
        self.closing.set()  # open calls end now, without an answer
        self.shutdown()
        self.server_close()

    def answer(self, tool):
        if tool == "snapshot":
            self.snapshot_sent.set()
            return a12.make_payload(3)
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
        delay = self.server.delays.get(tool, self.server.delays.get("every", 0))
        if self.server.closing.wait(delay):
            return
        with contextlib.suppress(OSError):
            self.wfile.write(
                json.dumps(self.server.answer(tool)).encode("utf-8") + b"\n")


class Client:
    def __init__(self, tmp):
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

    def prompt(self, argv=None):
        """One user prompt; returns (output, seconds). The call returns when
        the hook has ended and nothing holds its output pipes any more, which
        is also what the launcher and the host wait for."""
        started = time.monotonic()
        done = subprocess.run(
            argv or [sys.executable, str(BROKER_CLI), "UserPromptSubmit"],
            input=json.dumps({"session_id": "s1", "prompt": "what is new?",
                              "cwd": str(self.data)}),
            env=self.env, cwd=self.data, capture_output=True, text=True,
            encoding="utf-8", timeout=60)
        assert done.returncode == 0, done.stderr
        return done.stdout, time.monotonic() - started

    def wait_for_snapshot(self, seconds=30):
        deadline = time.monotonic() + seconds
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

    def worker_runs(self):
        """Whether a process that uses this data dir is still alive."""
        if not Path("/proc/self/environ").exists():
            return False  # Windows: the removal of the dir shows it
        needle = f"ZMEM_DATA={self.data}".encode()
        for environ in Path("/proc").glob("[0-9]*/environ"):
            with contextlib.suppress(OSError):
                if (needle in environ.read_bytes().split(b"\0")
                        and environ.parent.name != str(os.getpid())):
                    return True
        return False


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
        deadline = time.monotonic() + 30
        while tmp.exists() and time.monotonic() < deadline:
            if "c" in locals() and c.worker_runs():
                time.sleep(0.1)
                continue
            shutil.rmtree(tmp, ignore_errors=True)
            time.sleep(0.1)
    assert not tmp.exists(), "a refresh process did not end"


def stopped_refresh(c, call):
    """One refresh whose hub call is ``call``, with a limit of 0.3 seconds;
    returns what it printed."""
    http = transport.McpHttp(
        url="http://hub.invalid", executor=transport.DeadlineExecutor(),
        call_fn=call, deadline_s=0.3)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert fsnap._refresh(http, c.env, None) is False
    return err.getvalue()


async def _too_slow(*_args):
    await asyncio.sleep(30)


async def _refused(*_args):
    raise ConnectionRefusedError("no hub here")


def write_pair(c):
    fsnap._build_from_payload(a12.make_payload(1), c.env)


def snapshot_check(c):
    return doctor._check_fleet_snapshot_age(c.store)


# --- AC1: the snapshot is stored, the prompt does not wait ----------------

def test_slow_payload_is_stored():
    hub = Hub(snapshot=5)
    with client(hub) as c:
        output, _seconds = c.prompt()
        assert MEMORY in output, output
        assert not hub.snapshot_sent.is_set(), "the prompt waited for it"
        assert c.wait_for_snapshot() == (3, "valid")
        assert hub.snapshot_calls[0]["deadline_ms"] >= 60_000


def test_launcher_does_not_wait_for_the_download():
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("no node")
    hub = Hub(snapshot=5)
    with client(hub) as c:
        output, _seconds = c.prompt([node, str(LAUNCHER), "recall"])
        assert MEMORY in output, output
        assert not hub.snapshot_sent.is_set(), "the launcher waited for it"
        assert c.wait_for_snapshot() == (3, "valid")


def test_next_prompt_starts_no_second_download():
    hub = Hub(snapshot=5)
    with client(hub) as c:
        c.prompt()
        c.prompt()
        assert c.wait_for_snapshot() == (3, "valid")
        c.prompt()  # the snapshot is fresh now
        time.sleep(1)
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
            output, _seconds = c.prompt()
            assert MEMORY in output, output
            assert not c.marker.exists()
            assert fsnap._load(c.env)[0] is None  # and readers fail open
        assert hub.snapshot_calls == []


def test_reconnect_refreshes_a_fresh_pair_and_clears_the_stamp():
    hub = Hub()
    with client(hub) as c:
        write_pair(c)
        fsnap.write_stamp(c.env)
        c.prompt()
        deadline = time.monotonic() + 30
        while fsnap.stamp_present(c.env) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not fsnap.stamp_present(c.env)
        assert c.wait_for_snapshot() == (3, "valid")


def test_worker_ends_at_its_own_limit():
    hub = Hub(snapshot=600)
    with client(hub) as c:
        write_pair(c)
        code = (f"import sys; sys.path.insert(0, {str(a12.SCRIPTS_DIR)!r})\n"
                f"sys.path.insert(0, {str(FAKE_MCP)!r})\n"
                "from fleet import snapshot\n"
                "snapshot.WORKER_LIMIT_S = 3\n"
                "snapshot._run_refresh_worker()\n")
        done = subprocess.run(
            [sys.executable, "-c", code], env=c.env, cwd=c.data,
            capture_output=True, text=True, encoding="utf-8", timeout=30)
        assert done.returncode != 0, done.stderr
        assert len(hub.snapshot_calls) == 1, done.stderr
        check = snapshot_check(c)
        assert check["status"] == "pass", check  # the old pair is still good


# --- AC2: the reason ------------------------------------------------------

def test_reason_is_a_time_limit():
    with client() as c:
        printed = stopped_refresh(c, _too_slow)
        assert "refresh refused" in printed
        assert "hub-unreachable" not in printed, printed
        assert "(time-limit)" in printed, printed
        assert json.loads(c.marker.read_text("utf-8"))["reason"] == "time-limit"


def test_unreachable_hub_keeps_its_reason():
    with client() as c:
        printed = stopped_refresh(c, _refused)
        assert "(hub-unreachable): hub-unreachable" in printed, printed


def test_time_limit_is_not_retried_at_every_prompt():
    # A download that ran into its limit is expensive. The next one waits for
    # the interval even when a fresh pair and an armed stamp exist, unlike
    # after an outage.
    for call, wanted_calls in ((_too_slow, 0), (_refused, 1)):
        with client() as c:
            write_pair(c)
            fsnap.write_stamp(c.env)
            stopped_refresh(c, call)
            hub = a12.Hub(a12.make_payload(2))
            fsnap._maybe_refresh(hub, c.env)
            assert hub.calls == wanted_calls, call.__name__


# --- AC3: doctor ----------------------------------------------------------

def test_doctor_shows_failed_refresh():
    with client() as c:
        assert snapshot_check(c)["status"] == "skip"
        assert not c.broker.exists(), "doctor must not create anything"
        stopped_refresh(c, _too_slow)
        check = snapshot_check(c)
        assert check["status"] == "warn", check
        assert "time-limit" in check["summary"], check
        assert check["details"]["last_failure"] == "time-limit", check
        assert 0 <= check["details"]["last_failure_age_s"] < 60, check


def test_doctor_tells_a_running_refresh_from_a_dead_one():
    with client() as c:
        fsnap._write_backoff_marker(c.env, fsnap._BACKOFF_KIND_UNFINISHED,
                                    "unfinished")
        check = snapshot_check(c)
        assert check["status"] == "skip", check
        assert "in progress" in check["summary"], check
        marker = json.loads(c.marker.read_text("utf-8"))
        marker["failed_at"] -= 3600
        c.marker.write_text(json.dumps(marker), encoding="utf-8")
        check = snapshot_check(c)
        assert check["status"] == "warn", check
        assert "unfinished" in check["summary"], check


def test_doctor_reads_old_and_broken_markers():
    with client() as c:
        c.broker.mkdir()
        for text, status in (
                (json.dumps({"failed_at": time.time(), "kind": "transport"}),
                 "warn"),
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


# --- AC4: the prompt returns in time --------------------------------------

def test_prompt_deadline():
    for delays in ({"every": 600}, {"snapshot": 600}):
        with client(Hub(**delays)) as c:
            output, seconds = c.prompt()
            assert seconds < HOOK_LIMIT_S, f"{delays}: {seconds:.1f} s"
            assert "<<<ZMEM_JSON>>>" in output, output
            assert (MEMORY in output) == ("snapshot" in delays), output


def load_tests(_loader, _tests, _pattern):
    return unittest.TestSuite(
        unittest.FunctionTestCase(value) for name, value in globals().items()
        if name.startswith("test_") and callable(value))


if __name__ == "__main__":
    unittest.main(verbosity=2)
