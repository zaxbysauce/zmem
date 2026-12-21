"""The reconnect flush and live prefetch share the passive-hook deadline."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    from fleet import opqueue
    from storelib import remote_gate
finally:
    sys.path.pop(0)


class ReconnectDeadlineTest(unittest.TestCase):
    def test_expired_preparation_leaves_write_pending_and_uses_offline_path(self):
        for bounds in ({}, {"limit": 2}):
            with self.subTest(bounds=bounds):
                self.check_expired_preparation(bounds)

    def check_expired_preparation(self, bounds):
        release = threading.Event()
        finished = threading.Event()

        def prepare():
            release.wait(4)
            finished.set()

        server = Mock()
        envelope = {"ok": True, "reason": "offline"}
        offline = Mock(return_value=(envelope, None))
        with tempfile.TemporaryDirectory(prefix="zmem-647-deadline-") as scratch:
            env = {
                "ZMEM_STORE": str(Path(scratch) / "store.sqlite"),
                "ZMEM_HERMES_DEADLINE_S": "0.15",
            }
            with patch.dict(os.environ, env):
                queued = opqueue.enqueue("local", "add", {"content": "reconnect"})
                out, err = io.StringIO(), io.StringIO()
                try:
                    with (
                        patch.object(remote_gate, "_prepare_mcp_client", side_effect=prepare),
                        patch.object(remote_gate, "_hub", return_value=server),
                        patch.object(remote_gate, "_offline_prefetch", offline),
                        contextlib.redirect_stdout(out),
                        contextlib.redirect_stderr(err),
                        self.assertRaises(SystemExit) as result,
                    ):
                        started = time.monotonic()
                        try:
                            remote_gate._route_prefetch(SimpleNamespace(**bounds))
                        finally:
                            elapsed = time.monotonic() - started
                    self.assertLess(elapsed, 1.5)
                    self.assertFalse(finished.is_set())
                    self.assertEqual(server.mock_calls, [])
                    self.assertEqual(
                        [row["op_id"] for row in opqueue.pending("local")],
                        [queued["op_id"]],
                    )
                    if bounds:
                        self.assertEqual(result.exception.code, 2)
                        self.assertIn("hub-unreachable", err.getvalue())
                        offline.assert_not_called()
                    else:
                        self.assertEqual(result.exception.code, 0)
                        self.assertEqual(json.loads(out.getvalue()), envelope)
                        offline.assert_called_once()
                finally:
                    release.set()
                    self.assertTrue(finished.wait(3))

    def test_live_prefetch_gets_only_time_remaining_after_startup_and_flush(self):
        clock = [0.0]

        def prepare():
            clock[0] += 1.0

        def flush(*args, **kwargs):
            clock[0] += 0.5

        with (
            patch.dict(os.environ, {"ZMEM_HERMES_DEADLINE_S": "6"}),
            patch.object(remote_gate.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(remote_gate, "_prepare_mcp_client", side_effect=prepare),
            patch.object(remote_gate, "_hub", return_value=Mock()),
            patch.object(opqueue, "flush", side_effect=flush) as write,
            patch.object(remote_gate, "_forward_prefetch", return_value={"ok": True}) as read,
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as result,
        ):
            remote_gate._route_prefetch(SimpleNamespace())

        self.assertEqual(result.exception.code, 0)
        write.assert_called_once()
        read.assert_called_once()
        write_budget = write.call_args.kwargs["deadline_ms"]
        read_budget = read.call_args.args[-1]
        self.assertEqual(write_budget, 1250)
        self.assertEqual(read_budget, 4500)
        print(
            f"Simulated SDK startup 1000 ms and flush 500 ms: "
            f"flush budget {write_budget} ms, live prefetch budget {read_budget} ms"
        )


if __name__ == "__main__":
    unittest.main()
