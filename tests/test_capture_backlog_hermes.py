"""Hermes tool-call custody through the registered middleware and real store CLI."""
import _store_guard  # noqa: F401
import importlib.util
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

from _capture_backlog_support import BacklogCase

REPO = Path(__file__).resolve().parents[1]


class RecordingContext:
    def __init__(self):
        self.providers = []
        self.middleware = {}
        self.hooks = []

    def register_memory_provider(self, provider):
        self.providers.append(provider)

    def register_hook(self, name, fn):
        self.hooks.append((name, fn))

    def register_middleware(self, name, fn):
        self.middleware[name] = fn


class HermesCaptureCustody(BacklogCase):
    def run_cli(self, *args):
        if args != ("init",):
            return super().run_cli(*args)
        import storelib
        try:
            with patch.dict(os.environ, {"ZMEM_EMBED_PROFILE": "minilm"}):
                storelib._refresh_env_state()
                return super().run_cli(*args)
        finally:
            storelib._refresh_env_state()

    def setUp(self):
        super().setUp()
        os.environ["ZMEM_HOME"] = str(REPO)
        os.environ["ZMEM_NAMESPACE"] = "project:backlog-477"
        os.environ["ZMEM_EMBED_PROFILE"] = "minilm"
        os.environ["ZMEM_MODELS_DIR"] = str(self.root / "no-models")
        os.environ["ZMEM_WRITE_EMBEDDING_WORKER"] = "1"
        agent = types.ModuleType("agent")
        memory_provider = types.ModuleType("agent.memory_provider")
        memory_provider.MemoryProvider = type("MemoryProvider", (), {})
        agent.memory_provider = memory_provider
        modules = patch.dict(sys.modules, {"agent": agent, "agent.memory_provider": memory_provider})
        modules.start()
        self.addCleanup(modules.stop)
        spec = importlib.util.spec_from_file_location(
            "zmem_hermes_backlog_acceptance", REPO / "hermes-plugin" / "__init__.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.context = RecordingContext()
        with patch.object(self.module, "_active_provider_is_zmem", return_value=True):
            self.module.register(self.context)
        self.assertEqual(len(self.context.providers), 1)
        self.provider = self.context.providers[0]
        self.provider.initialize("session-477-hermes")

    def invoke(self, tool_name, arguments, call_id):
        self.assertIn("tool_execution", self.context.middleware,
                      "native registration must connect the tool execution middleware")
        calls = []

        def next_call(next_args):
            calls.append(next_args)
            return self.provider.handle_tool_call(tool_name, next_args)

        response = self.context.middleware["tool_execution"](
            tool_name=tool_name, args=dict(arguments), original_args=dict(arguments),
            next_call=next_call, tool_call_id=call_id, session_id="session-477-hermes",
        )
        self.assertEqual(len(calls), 1, "middleware must dispatch the tool exactly once")
        return json.loads(response)

    def test_add_queues_once_per_runtime_call_without_content_exposure(self):
        text = "Hermes constellation has a confidential synthetic marker."
        forged = "01234567-89ab-4cde-8fab-0123456789ab"
        args = {"type": "fact", "content": text, "capture_op_id": forged}
        first = self.invoke("zmem_add", args, "hermes-call-477-a")
        second = self.invoke("zmem_add", args, "hermes-call-477-a")
        other = self.invoke("zmem_add", args, "hermes-call-477-b")
        self.assertEqual(first.get("result"), "queued", first)
        self.assertEqual(second.get("result"), "queued", second)
        self.assertEqual(other.get("result"), "queued", other)
        self.assertTrue(first.get("op_id"))
        self.assertEqual(first["op_id"], second.get("op_id"))
        self.assertNotEqual(first["op_id"], other.get("op_id"))
        self.assertNotEqual(first["op_id"], forged)
        self.assertNotIn(text, json.dumps([first, second, other]))
        self.assertEqual(self.rows(), [])
        status = self.status()
        self.assertEqual(status["counts"]["pending"], 2)
        self.assertEqual({item["op_id"] for item in status["items"]},
                         {first["op_id"], other["op_id"]})

    def test_session_end_note_reports_queued_without_claiming_a_write(self):
        note = "Synthetic session note owns a stable tool invocation."
        first = self.invoke("zmem_session_end", {"note": note}, "hermes-call-477-end")
        second = self.invoke("zmem_session_end", {"note": note}, "hermes-call-477-end")
        self.assertEqual(first.get("result"), "queued", first)
        self.assertEqual(first.get("written"), False, first)
        self.assertTrue(first.get("op_id"))
        self.assertEqual(second.get("op_id"), first["op_id"])
        self.assertEqual(second.get("result"), "queued", second)
        self.assertEqual(second.get("written"), False, second)
        self.assertNotIn(note, json.dumps([first, second]))
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.status()["counts"]["pending"], 1)

    def test_no_note_does_not_create_a_capture(self):
        response = self.invoke("zmem_session_end", {}, "hermes-call-477-empty")
        self.assertEqual(response.get("result"), "session_ended")
        self.assertEqual(response.get("written"), False)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.status()["counts"]["pending"], 0)


if __name__ == "__main__":
    unittest.main()
