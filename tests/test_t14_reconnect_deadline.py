"""The reconnect flush and live prefetch share the passive-hook deadline."""

import asyncio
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
    from fleet import opqueue, transport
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

    def test_only_successful_deepseek_flush_opens_second_window(self):
        for outcome, completed_at, read_ms in (
            ({"ok": True}, 8.5, 7300),
            ({"ok": True}, 15.8, None),
            (None, 7.4, 500),
            ({"ok": False, "error": "store_failure"}, 7.4, 500),
        ):
            with self.subTest(outcome=outcome, completed_at=completed_at):
                clock = [0.0]

                def finish_flush(*args, **kwargs):
                    self.assertEqual(kwargs["absolute_deadline"], 7.9)
                    clock[0] = completed_at
                    return outcome

                with (
                    patch.dict(os.environ, {"ZMEM_HERMES_DEADLINE_S": "7.9"}),
                    patch.object(remote_gate.time, "monotonic", side_effect=lambda: clock[0]),
                    patch.object(remote_gate, "_prepare_mcp_client"),
                    patch.object(remote_gate, "_hub", return_value=Mock()),
                    patch.object(opqueue, "flush", side_effect=finish_flush) as write,
                    patch.object(remote_gate, "_forward_prefetch", return_value={"ok": True}) as read,
                    patch.object(remote_gate, "_offline_prefetch", return_value=({"ok": True}, None)),
                    contextlib.redirect_stdout(io.StringIO()),
                    self.assertRaises(SystemExit) as result,
                ):
                    remote_gate._route_prefetch(SimpleNamespace(lane="deepseek"))

                self.assertEqual(result.exception.code, 0)
                write.assert_called_once()
                self.assertLessEqual(clock[0], 15.8)
                if read_ms is None:
                    read.assert_not_called()
                else:
                    read.assert_called_once()
                    self.assertEqual(read.call_args.args[-1], read_ms)

    def test_unreachable_deepseek_flush_uses_only_first_window(self):
        for failure in ("refused", "timeout"):
            with self.subTest(failure=failure):
                self.check_unreachable_deepseek_flush(failure)

    def check_unreachable_deepseek_flush(self, failure):
        finished = threading.Event()

        async def unreachable(*args):
            try:
                if failure == "refused":
                    raise ConnectionRefusedError
                await asyncio.sleep(2)
                self.fail("flush transport exceeded its deadline")
            finally:
                finished.set()

        http = transport.McpHttp(
            url="http://localhost", token="test", deadline_s=0.2,
            executor=transport.DeadlineExecutor(), call_fn=unreachable)
        apply_ops = http.apply_ops
        responses = []

        def observe_apply(*args, **kwargs):
            result = apply_ops(*args, **kwargs)
            responses.append(result)
            return result

        envelope = {"ok": True, "reason": "offline"}
        with tempfile.TemporaryDirectory(prefix="zmem-647-unreachable-") as scratch:
            env = {
                "ZMEM_STORE": str(Path(scratch) / "store.sqlite"),
                "ZMEM_HERMES_DEADLINE_S": "0.2",
            }
            with patch.dict(os.environ, env):
                queued = opqueue.enqueue("local", "add", {"content": "reconnect"})
                out = io.StringIO()
                with (
                    patch.object(http, "apply_ops", side_effect=observe_apply) as call,
                    patch.object(remote_gate, "_prepare_mcp_client"),
                    patch.object(remote_gate, "_hub", return_value=http),
                    patch.object(remote_gate, "_forward_prefetch") as read,
                    patch.object(remote_gate, "_offline_prefetch", return_value=(envelope, None)),
                    contextlib.redirect_stdout(out),
                    self.assertRaises(SystemExit) as result,
                ):
                    started = time.monotonic()
                    remote_gate._route_prefetch(SimpleNamespace(lane="deepseek"))
                self.assertLess(time.monotonic() - started, 0.7)
                self.assertEqual(result.exception.code, 0)
                self.assertEqual(json.loads(out.getvalue()), envelope)
                read.assert_not_called()
                call.assert_called_once()
                self.assertTrue(finished.wait(1))
                self.assertEqual(responses, [{"ok": False, "reason": "hub-unreachable"}])
                self.assertEqual(
                    [row["op_id"] for row in opqueue.pending("local")],
                    [queued["op_id"]],
                )

    def test_absolute_flush_deadline_stops_dispatch_between_chunks(self):
        clock = [0.0]
        rows = [{"op_id": str(i), "status": "pending"} for i in range(257)]

        def apply(ops, **kwargs):
            self.assertEqual(len(ops), 256)
            self.assertEqual(kwargs["deadline_ms"], 250)
            clock[0] = 0.25
            return {"ok": True, "receipts": [{"op_id": "0", "status": "committed"}]}

        http = Mock()
        http.apply_ops.side_effect = apply
        with (
            patch.object(opqueue, "_read_entries", return_value=rows),
            patch.object(opqueue, "mark_receipts") as mark,
            patch.object(opqueue.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            result = opqueue.flush("local", http, absolute_deadline=0.25)

        self.assertTrue(result["ok"])
        http.apply_ops.assert_called_once()
        mark.assert_called_once()


if __name__ == "__main__":
    unittest.main()
