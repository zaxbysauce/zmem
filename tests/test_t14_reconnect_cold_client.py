"""Run from the repository root, with TEMP/TMP set to owned test scratch."""

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import asyncio
import builtins
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd() / "skills" / "memory" / "scripts"))
from fleet import opqueue, transport
from storelib import remote_gate


def test_reconnect_flush_survives_cold_client():
    delivered = []
    startup = []

    class Session:
        def __init__(self, read, write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def initialize(self):
            pass

        async def call_tool(self, tool, arguments):
            # Let cancellation queued during blocking startup run before dispatch.
            await asyncio.sleep(0)
            assert tool == "apply_ops"
            delivered.extend(arguments["ops"])
            payload = {"ok": True, "receipts": [
                {"op_id": op["op_id"], "status": "committed"}
                for op in arguments["ops"]
            ]}
            return SimpleNamespace(isError=False, content=[
                SimpleNamespace(text=json.dumps(payload))
            ])

    class Stream:
        async def __aenter__(self):
            return (None, None, None)

        async def __aexit__(self, *exc):
            pass

    original_import = builtins.__import__
    def sdk_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "mcp":
            if not startup:
                startup.append(True)
                time.sleep(0.8)
            return SimpleNamespace(ClientSession=Session)
        if name == "mcp.client.streamable_http":
            return SimpleNamespace(streamablehttp_client=lambda *a, **kw: Stream())
        return original_import(name, globals, locals, fromlist, level)

    with tempfile.TemporaryDirectory(prefix="cold-reconnect-") as scratch:
        env = {"ZMEM_STORE": str(Path(scratch) / "store.json")}
        with patch.dict(os.environ, env, clear=True):
            queued = opqueue.enqueue("local", "add",
                                     {"content": "cold reconnect acceptance"},
                                     env=env)
            assert opqueue.pending("local", env)[0]["op_id"] == queued["op_id"]
            http = transport.McpHttp(url="http://localhost", token="test",
                                     executor=transport.DeadlineExecutor(),
                                     deadline_s=2.0)
            args = SimpleNamespace()
            with patch.object(builtins, "__import__", side_effect=sdk_import), \
                 patch.object(remote_gate, "_hub", return_value=http), \
                 patch.object(transport, "resolve_deadline_s", return_value=2.0), \
                 patch.object(remote_gate, "_forward_prefetch", return_value={}), \
                 patch.object(remote_gate, "_emit_json"), \
                 contextlib.redirect_stdout(io.StringIO()):
                remote_gate._route_prefetch(args)

            assert startup, "SDK import seam was not exercised"
            assert delivered, "apply_ops never reached the hub adapter after cold startup"
            assert [op["op_id"] for op in delivered] == [queued["op_id"]], delivered
            assert delivered[0]["op"] == queued["op"]
            assert delivered[0]["args"] == queued["args"]
            rows = [json.loads(line) for line in
                    opqueue.queue_path("local", env).read_text(encoding="utf-8").splitlines()]
            matching = [row for row in rows if row["op_id"] == queued["op_id"]]
            assert len(matching) == 1
            assert matching[0]["status"] == "committed", matching
            assert matching[0]["receipt"]["status"] == "committed", matching
            assert not opqueue.pending("local", env)


if __name__ == "__main__":
    test_reconnect_flush_survives_cold_client()
