"""OpenCode bridge fleet-routing tests.

The native plugin starts this bridge in a fresh Python process, so exercise
the bridge directly with a tiny transport seam.  The important invariant is
that a configured hub is authoritative: a remote read must not touch the
client's local SQLite path.
"""
from __future__ import annotations

import importlib.util
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
BRIDGE_PATH = REPO_ROOT / "skills" / "memory" / "scripts" / "opencode_bridge.py"


def _envelope() -> dict:
    return {
        "results": [{"id": "hub-memory"}],
        "count": 1,
        "omitted": 0,
        "reason": "ok",
        "excluded": [],
        "candidate_ids": ["hub-memory"],
        "tokens_used": 4,
        "tokens_budget": 1500,
        "budget_dropped": 0,
        "budget_admission": 0,
        "budget_truncated": 0,
        "budget_dropped_protected": 0,
        "arms": {},
        "rendered": "hub result",
    }


class OpenCodeBridgeFleetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="zmem-opencode-bridge-")
        self.addCleanup(self.tmp.cleanup)
        self.seen: dict = {}
        self._old_modules = {
            key: sys.modules.get(key) for key in ("fleet", "fleet.transport")
        }
        self.addCleanup(self._restore_modules)
        self.bridge = self._load_bridge()

    def _restore_modules(self) -> None:
        for key, value in self._old_modules.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    def _load_bridge(self):
        name = "zmem_test_opencode_bridge"
        sys.modules.pop(name, None)
        spec = importlib.util.spec_from_file_location(name, BRIDGE_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        self.addCleanup(lambda: sys.modules.pop(name, None))
        return module

    def _install_mcp_transport(self) -> None:
        seen = self.seen

        class TransportMode:
            mcp = object()
            local = object()

        class DeadlineExecutor:
            pass

        class McpHttp:
            def __init__(self, **kwargs):
                seen["init"] = kwargs

            def prefetch(self, query, **kwargs):
                seen["prefetch"] = {"query": query, **kwargs}
                return _envelope()

            def add(self, content, **kwargs):
                seen["add"] = {"content": content, **kwargs}
                return {"ok": True, "id": "hub-write", "result": "stored"}

        transport = types.ModuleType("fleet.transport")
        transport.TransportMode = TransportMode
        transport.DeadlineExecutor = DeadlineExecutor
        transport.McpHttp = McpHttp
        transport.resolve_deadline_s = lambda: 3.25
        transport.resolve_transport_mode = lambda _env: (TransportMode.mcp,
                                                          "mode=mcp")
        fleet = types.ModuleType("fleet")
        fleet.__path__ = []
        sys.modules["fleet"] = fleet
        sys.modules["fleet.transport"] = transport

    def test_remote_prefetch_uses_hub_without_creating_client_store(self):
        self._install_mcp_transport()
        client_store = Path(self.tmp.name) / "must-not-exist.sqlite"
        with mock.patch.dict(os.environ, {
            "ZMEM_MCP_URL": "",
            "ZMEM_REMOTE_URL": "http://fleet.example.test/mcp",
            "ZMEM_MCP_TOKEN": "test-token",
            "ZMEM_STORE": str(client_store),
            "ZMEM_HERMES_DEADLINE_S": "3.25",
        }, clear=False):
            result = self.bridge.run_request({
                "query": "where is the fleet decision",
                "namespace": "project:opencode-fixture",
                "session_id": "oc-session-1",
                "moment": "user_prompt",
                "budget_tokens": 1500,
            })

        self.assertEqual(result, _envelope())
        self.assertFalse(client_store.exists(), "remote route opened client SQLite")
        self.assertEqual(self.seen["init"]["url"],
                         "http://fleet.example.test/mcp")
        self.assertIsNone(self.seen["init"]["token"])
        self.assertEqual(self.seen["init"]["deadline_s"], 3.25)
        self.assertEqual(self.seen["prefetch"], {
            "query": "where is the fleet decision",
            "namespace": "project:opencode-fixture",
            "session_id": "oc-session-1",
            "moment": "user_prompt",
            "ops_tokens": [],
            "lane": None,
        })

    def test_mcp_url_precedes_remote_url(self):
        self._install_mcp_transport()
        with mock.patch.dict(os.environ, {
            "ZMEM_MCP_URL": "http://primary.example.test/mcp",
            "ZMEM_REMOTE_URL": "http://legacy.example.test/mcp",
        }, clear=False):
            result = self.bridge.run_request({
                "query": "",
                "namespace": "user:global",
                "session_id": "oc-session-2",
                "moment": "session_start",
            })

        self.assertEqual(result["rendered"], "hub result")
        self.assertEqual(self.seen["init"]["url"],
                         "http://primary.example.test/mcp")

    def test_remote_nondefault_bounds_are_forwarded(self):
        """Reduced and extended OpenCode bounds reach an updated hub.

        Defaults stay absent for old-hub compatibility (covered above); the
        shared transport adds these fields only when OpenCode explicitly
        overrides one of the three bounded values.
        """
        self._install_mcp_transport()
        client_store = Path(self.tmp.name) / "must-not-exist.sqlite"
        with mock.patch.dict(os.environ, {
            "ZMEM_MCP_URL": "",
            "ZMEM_REMOTE_URL": "http://fleet.example.test/mcp",
            "ZMEM_STORE": str(client_store),
        }, clear=False):
            result = self.bridge.run_request({
                "query": "bounded recall",
                "namespace": "project:opencode-fixture",
                "session_id": "oc-session-bounds",
                "moment": "user_prompt",
                "limit": 2,
                "global_limit": 0,
                "budget_tokens": 2200,
            })

        self.assertEqual(result, _envelope())
        self.assertEqual(self.seen["prefetch"], {
            "query": "bounded recall",
            "namespace": "project:opencode-fixture",
            "session_id": "oc-session-bounds",
            "moment": "user_prompt",
            "ops_tokens": [],
            "lane": None,
            "limit": 2,
            "global_limit": 0,
            "budget_tokens": 2200,
        })
        self.assertFalse(client_store.exists(), "remote route opened client SQLite")

    def test_bounds_accept_inclusive_endpoints(self):
        for key, low, high in (("limit", 0, 50), ("global_limit", 0, 50),
                               ("budget_tokens", 1, 6000)):
            for value in (low, high):
                with self.subTest(key=key, value=value):
                    self.assertEqual(self.bridge._request_bound({key: value}, key, -1), value)

    def test_invalid_bounds_fail_before_transport(self):
        self._install_mcp_transport()
        for key, value in (("limit", 1.5), ("global_limit", True),
                           ("budget_tokens", 2.25), ("limit", -1),
                           ("limit", 51), ("global_limit", -1),
                           ("global_limit", 51), ("budget_tokens", 0),
                           ("budget_tokens", 6001)):
            with self.subTest(key=key, value=value):
                self.seen.clear()
                result = self.bridge.run_request({
                    "query": "strict bounded field", "namespace": "user:global",
                    "session_id": "oc-bound-shape", "moment": "user_prompt",
                    key: value,
                })
                self.assertEqual(result["reason"], "bridge-error")
                self.assertNotIn("prefetch", self.seen,
                                 "invalid bound reached fleet transport")

    def test_native_capture_rejects_self_declared_trusted_provenance(self):
        request = {
            "operation": "capture", "session_id": "native-session",
            "type": "fact", "content": "Synthetic provenance control",
            "taint": "trusted_internal", "signal": "test",
        }
        with mock.patch.object(self.bridge, "_capture_local") as local, \
             mock.patch.object(self.bridge, "_capture_remote") as remote:
            result = self.bridge.run_request(request)
        self.assertEqual(result, {"ok": False, "reason": "invalid-taint"})
        local.assert_not_called()
        remote.assert_not_called()

    def test_remote_capture_uses_authoritative_hub_and_session_provenance(self):
        """An explicit OpenCode write is an authenticated hub write, never a
        client-side SQLite fallback.  ``source_ref`` is derived here rather
        than accepted from the model request, preserving capture identity."""
        self._install_mcp_transport()
        client_store = Path(self.tmp.name) / "must-not-exist.sqlite"
        with mock.patch.dict(os.environ, {
            "ZMEM_MCP_URL": "",
            "ZMEM_REMOTE_URL": "http://fleet.example.test/mcp",
            "ZMEM_STORE": str(client_store),
        }, clear=False):
            result = self.bridge.run_request({
                "operation": "capture",
                "content": "OpenCode captures must use the fleet hub.",
                "type": "fact",
                "namespace": "project:opencode-fixture",
                "session_id": "oc-write-session",
                "tags": "fleet,opencode",
                "signal": "user",
                "taint": "untrusted_web",
                # A hostile payload cannot forge a different provenance.
                "source_ref": "session:forged",
                "capture_identity_unavailable": True,
            })

        self.assertEqual(result, {
            "ok": True, "id": "hub-write", "result": "stored"})
        self.assertEqual(self.seen["add"], {
            "content": "OpenCode captures must use the fleet hub.",
            "type_": "fact",
            "namespace": "project:opencode-fixture",
            "signal": "user",
            "source_ref": "session:oc-write-session",
            "tags": "fleet,opencode",
            "taint": "untrusted_web",
            "expiry_class": None,
            "inject_until": None,
        })
        self.assertFalse(client_store.exists(),
                         "remote capture opened client SQLite")

    def test_local_capture_identity_unavailable_falls_back_to_unkeyed_write(self):
        self._install_mcp_transport()
        transport = sys.modules["fleet.transport"]
        transport.resolve_transport_mode = lambda _env: (
            transport.TransportMode.local, "mode=local")
        store_path = str(Path(self.tmp.name) / "identity-refused.sqlite")
        with mock.patch.dict(os.environ, {"ZMEM_STORE": store_path}, clear=True):
            with mock.patch.object(self.bridge, "_capture_local") as local:
                local.return_value = {"ok": True, "id": "stored-id",
                                      "result": "stored"}
                result = self.bridge.run_capture_request({
                    "content": "cannot checkpoint without source identity",
                    "type": "fact", "namespace": "user:global",
                    "session_id": "oc-identity-refused",
                    "capture_identity_unavailable": True,
                    "capture_op_id": "a2f37dd1-9838-4b66-b15d-9ccbc89c3147",
                    "capture_source_ts": "2026-12-05T14:15:16Z",
                })
        self.assertEqual(result, {"ok": True, "id": "stored-id",
                                  "result": "stored"})
        local.assert_called_once()
        self.assertEqual(local.call_args.kwargs["capture_op_id"], "")
        self.assertEqual(local.call_args.kwargs["capture_source_ts"], "")

    def test_capture_hub_refusal_is_returned_without_local_fallback(self):
        self._install_mcp_transport()
        # Replace the fixture's add result with a real transport-shaped
        # authorization refusal.  The bridge must expose it to OpenCode.
        transport = sys.modules["fleet.transport"]
        original = transport.McpHttp.add
        transport.McpHttp.add = lambda _self, _content, **_kwargs: {
            "ok": False, "reason": "namespace_not_allowed"}
        self.addCleanup(setattr, transport.McpHttp, "add", original)
        client_store = Path(self.tmp.name) / "must-not-exist.sqlite"
        with mock.patch.dict(os.environ, {
            "ZMEM_REMOTE_URL": "http://fleet.example.test/mcp",
            "ZMEM_STORE": str(client_store),
        }, clear=False):
            result = self.bridge.run_capture_request({
                "content": "denied write", "type": "fact",
                "namespace": "project:foreign", "session_id": "oc-denied",
            })
        self.assertEqual(result, {"ok": False, "reason": "namespace_not_allowed"})
        self.assertFalse(client_store.exists(),
                         "refused remote capture fell back to local SQLite")

    def test_hub_legacy_write_receipt_is_normalized_only_with_real_id(self):
        """Both the current and installed 0.165 hub serialize successful
        writes as {result,id,warnings}, not the newer CLI's top-level ok."""
        accepted = self.bridge._normalize_capture_response({
            "result": "stored", "id": "hub-legacy-id", "warnings": []})
        self.assertEqual(accepted, {
            "ok": True, "id": "hub-legacy-id", "result": "stored",
            "warnings": []})
        rejected = self.bridge._normalize_capture_response({
            "result": "stored", "raw": "legacy success without id"})
        self.assertEqual(rejected, {
            "ok": False, "reason": "capture-invalid-response"})

    def test_local_capture_accepts_queued_only_with_valid_receipt_and_source_id(self):
        """A local durable queue acknowledgement carries its stable source operation ID."""
        operation_id = "a2f37dd1-9838-4b66-b15d-9ccbc89c3147"
        source_ts = "2026-12-05T14:15:16Z"
        seen: dict = {}

        class FakeChild:
            def __init__(self, payload):
                self.stdout = io.BytesIO(payload)
                self.stderr = io.BytesIO()
                self.returncode = 0

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.returncode = -9

        def fake_popen(argv, **kwargs):
            seen.setdefault("argv", list(argv))
            return FakeChild(('{"ok":true,"result":"queued","op_id":"'
                              + operation_id + '"}\n').encode("utf-8"))

        with mock.patch.object(self.bridge.subprocess, "Popen", side_effect=fake_popen):
            result = self.bridge._capture_local(
                content="queued local capture", type_="fact",
                namespace="-user:global", session_id="oc-local-queued",
                tags="-leading", signal="none", taint="untrusted_tool",
                expiry_class="", inject_until="",
                capture_op_id=operation_id, capture_source_ts=source_ts)

        self.assertEqual(result, {
            "ok": True, "result": "queued", "op_id": operation_id})
        with mock.patch.object(self.bridge.subprocess, "Popen", side_effect=fake_popen):
            missing_identity = self.bridge._capture_local(
                content="queued local capture", type_="fact",
                namespace="user:global", session_id="oc-local-queued",
                tags="", signal="none", taint="untrusted_tool",
                expiry_class="", inject_until="")
        self.assertEqual(missing_identity, {
            "ok": False, "reason": "local-capture-invalid-response"})
        self.assertEqual(seen["argv"][seen["argv"].index("--capture-op-id") + 1],
                         operation_id)
        self.assertEqual(seen["argv"][seen["argv"].index("--capture-source-ts") + 1],
                         source_ts)
        self.assertIn("--namespace=-user:global", seen["argv"])
        self.assertIn("--tags=-leading", seen["argv"])
        self.assertEqual(self.bridge._normalize_capture_response(
            {"ok": True, "result": "queued", "op_id": operation_id}),
            {"ok": False, "reason": "capture-invalid-response"},
            "remote normalization must not accept local queue custody")
        self.assertEqual(self.bridge._normalize_capture_response(
            {"ok": True, "result": "queued"}, allow_queued=True),
            {"ok": False, "reason": "capture-invalid-response"},
            "missing operation IDs cannot acknowledge durable custody")

    def test_local_quarantined_capture_receipt_requires_a_valid_operation_id(self):
        operation_id = "a2f37dd1-9838-4b66-b15d-9ccbc89c3147"
        receipt = {
            "ok": False, "result": "quarantined", "op_id": operation_id,
            "reason": "capture_backlog_quarantined",
        }
        self.assertEqual(self.bridge._normalize_capture_response(
            receipt, allow_queued=True), {
                "ok": False, "reason": "capture_backlog_quarantined",
                "op_id": operation_id,
            })
        receipt["op_id"] = "not-the-requested-operation"
        self.assertEqual(self.bridge._normalize_capture_response(
            receipt, allow_queued=True), {
                "ok": False, "reason": "capture-invalid-response"})

    def test_local_refusal_remains_non_custodial(self):
        """The OpenCode bridge has no checkpoint owner; refusal remains non-custodial."""
        response = self.bridge._normalize_capture_response(
            {"ok": False, "reason": "capture-backlog-unavailable"},
            allow_queued=True)
        self.assertEqual(response, {
            "ok": False, "reason": "capture-backlog-unavailable"})
        self.assertNotIn("op_id", response)

    def test_local_capture_rejects_nonzero_success_payload(self):
        """A malicious/buggy CLI cannot turn ``ok:true`` stdout into an
        acknowledgement after a failing exit status."""
        class FakeChild:
            def __init__(self):
                self.stdout = io.BytesIO(b'{"ok":true,"result":"stored"}\n')
                self.stderr = io.BytesIO()
                self.returncode = 2

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.returncode = -9

        with mock.patch.object(self.bridge.subprocess, "Popen",
                               return_value=FakeChild()):
            result = self.bridge._capture_local(
                content="must not acknowledge", type_="fact",
                namespace="user:global", session_id="oc-local-fail",
                tags="", signal="none", taint="untrusted_tool",
                expiry_class="", inject_until="")
        self.assertEqual(result, {"ok": False, "reason": "local-capture-failed"})

    def test_local_capture_bounds_overflow_and_uses_private_stdin(self):
        """Large content must travel via the normal stdin sentinel, while an
        oversized child response is rejected after bounded reader cleanup."""
        seen: dict = {}

        class FakeChild:
            def __init__(self, payload):
                self.stdout = io.BytesIO(payload)
                self.stderr = io.BytesIO()
                self.returncode = 0

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.returncode = -9

        def fake_popen(argv, **kwargs):
            seen.setdefault("argv", list(argv))
            seen["stdin"] = kwargs["stdin"].read()
            return FakeChild(b"x" * (self.bridge.LOCAL_CAPTURE_STDOUT_BYTES + 1))

        content = "z" * 32769
        with mock.patch.object(self.bridge.subprocess, "Popen", side_effect=fake_popen):
            result = self.bridge._capture_local(
                content=content, type_="fact", namespace="user:global",
                session_id="oc-local-large", tags="", signal="none",
                taint="untrusted_tool", expiry_class="", inject_until="")
        self.assertEqual(result, {
            "ok": False, "reason": "local-capture-output-too-large"})
        self.assertIn("--content", seen["argv"])
        self.assertEqual(seen["argv"][seen["argv"].index("--content") + 1], "-")
        self.assertEqual(seen["stdin"], content.encode("utf-8"))


if __name__ == "__main__":  # pragma: no cover - unittest entry point
    unittest.main()
