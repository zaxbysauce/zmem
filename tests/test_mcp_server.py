"""Finding 3 of issue #35: runtime tests for the MCP server's 5-tool surface.

``mcp_server.py`` defines 5 ``@mcp.tool()`` closures (recall, add, search,
supersede, recent). The ONLY prior test (test_surface_consistency.py) read the
file as source text and asserted a substring was absent — no tool was ever
invoked, and no output shape was ever asserted. Regressions in the
network-facing surface (malformed args, validation errors, result shapes)
shipped undetected.

These tests construct the real FastMCP server via ``build_server`` and invoke
each tool through the ToolManager (the context-free path), covering success and
error paths for all 5 tools.

CI constraint (issue #35): CI runs ``python tests/test_*.py`` with stdlib only
(no ``pip install``; see .github/workflows/ci.yml). The ``mcp`` package is not
stdlib, so the whole module skip-guards on its availability. The tests run
wherever ``mcp`` is installed (the deployment env, dev machines, any future CI
that installs deps) and skip cleanly in stdlib-only CI.

Run: python tests/test_mcp_server.py
"""

from __future__ import annotations
# The CI MCP step runs this module via `python -m unittest
# tests/<file>.py`, which puts the REPO ROOT on sys.path (not
# tests/) — resolve the guard by file location so both execution
# shapes import it (issue #244).
import os as _os
import sys as _sys

_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import asyncio
import importlib.util
import inspect
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = REPO_ROOT / "hermes-plugin" / "server"
sys.path.insert(0, str(SERVER_DIR))

MCP_AVAILABLE = importlib.util.find_spec("mcp") is not None


@unittest.skipUnless(MCP_AVAILABLE,
                     "mcp package not installed (MCP server tests need it)")
class ClampLimitTest(unittest.TestCase):
    """Direct unit tests of the in-process limit clamp (mcp_server._clamp_limit)
    that do NOT depend on a seeded store. The integration clamp tests in
    McpServerToolSurfaceTest below prove the cap binds end-to-end; these pin
    the clamp logic itself."""

    def setUp(self):
        import mcp_server
        self.clamp = mcp_server._clamp_limit
        self.hard_max = mcp_server._HARD_LIMIT_MAX
        self.default = mcp_server._DEFAULT_LIMIT

    def test_none_returns_default(self):
        self.assertEqual(self.clamp(None), self.default)

    def test_large_value_clamped_to_hard_max(self):
        self.assertEqual(self.clamp(999), self.hard_max)
        self.assertEqual(self.clamp(10000), self.hard_max)

    def test_small_value_clamped_to_one(self):
        self.assertEqual(self.clamp(0), 1)
        self.assertEqual(self.clamp(-5), 1)

    def test_in_range_value_passes_through(self):
        self.assertEqual(self.clamp(5), 5)
        self.assertEqual(self.clamp(self.hard_max), self.hard_max)

    def test_non_numeric_returns_default(self):
        self.assertEqual(self.clamp("bogus"), self.default)
        self.assertEqual(self.clamp(None), self.default)


class HealthHelperCITest(unittest.TestCase):
    """#39 E2 / PRR-007: the /health payload (liveness + readiness) must be
    minimal, never leak paths/tokens, and never raise. This is the SINGLE
    source of truth for the _compute_health() contract — it runs in every
    environment (no skip guard), so CI validates it even when the mcp package
    is absent (CI is stdlib-only). When mcp IS absent, setUp injects a minimal
    stub of mcp.server.auth.provider into sys.modules (mcp_server transitively
    imports mcp via auth.py) and tearDown restores it (cubic-re #2/#3). The
    route-registration test (which needs the real FastMCP object) lives in the
    MCP-guarded McpServerToolSurfaceTest class below."""

    def setUp(self):
        # Snapshot sys.modules so tearDown can restore exactly (cubic-re #3:
        # never leak the injected stub into a shared-process runner).
        self._saved_sys_modules = sys.modules.copy()
        if not MCP_AVAILABLE:
            import types
            for mod_name in ("mcp", "mcp.server", "mcp.server.auth",
                             "mcp.server.auth.provider"):
                sys.modules[mod_name] = types.ModuleType(mod_name)
            provider = sys.modules["mcp.server.auth.provider"]
            provider.AccessToken = type("AccessToken", (), {})
            provider.TokenVerifier = type("TokenVerifier", (), {})
        import mcp_server
        self.mcp_server = mcp_server

    def tearDown(self):
        # Restore sys.modules to the pre-setUp snapshot so injected stubs don't
        # leak to other test modules in a shared-process run (cubic-re #3).
        sys.modules.clear()
        sys.modules.update(self._saved_sys_modules)

    def test_compute_health_returns_minimal_shape(self):
        h = self.mcp_server._compute_health()
        self.assertIsInstance(h, dict)
        # Exactly these three keys — nothing else (no paths, no tokens, no reason).
        self.assertEqual(set(h.keys()), {"ok", "store_resolved", "embeddings_available"})
        self.assertTrue(h["ok"], "ok must be True if the handler ran (liveness)")
        self.assertIsInstance(h["store_resolved"], bool)
        self.assertIsInstance(h["embeddings_available"], bool)

    def test_worker_mode_health_reports_local_write_readiness(self):
        from unittest import mock
        import types

        probe = mock.Mock(return_value={"available": False, "reason": "model_missing"})
        with mock.patch.dict(os.environ, {"ZMEM_EMBEDDING_WORKER": "1"}), \
             mock.patch.dict(sys.modules, {"embeddings": types.SimpleNamespace(availability_status=probe)}), \
             mock.patch.object(self.mcp_server, "_resolve_store_py", return_value=REPO_ROOT / "skills/memory/scripts/store.py"):
            status = self.mcp_server._log_embedding_availability(return_status=True)
        self.assertFalse(status["available"])
        probe.assert_called_once_with(purpose="write")

    def test_compute_health_leaks_no_paths_or_tokens(self):
        """The server is unauthenticated by design; the response must not leak
        install details (paths, tokens, model dirs, namespace)."""
        h = self.mcp_server._compute_health()
        blob = repr(h)
        for forbidden in (os.environ.get("ZMEM_MCP_TOKEN", ""),
                          "store.sqlite", "minilm.onnx", "models_dir",
                          "token", "ZMEM_HOME", "ZMEM_STORE"):
            if forbidden:
                self.assertNotIn(forbidden, blob,
                                 f"/health must not leak {forbidden!r}: {blob}")

    def test_compute_health_never_raises(self):
        """Even if the embeddings probe can't resolve the store, _compute_health
        must return a dict (degraded to store_resolved/embeddings_available =
        False), never raise."""
        orig = self.mcp_server._resolve_zmem_home
        self.mcp_server._resolve_zmem_home = lambda: (_ for _ in ()).throw(RuntimeError("nope"))
        try:
            h = self.mcp_server._compute_health()
            self.assertFalse(h["store_resolved"])
            self.assertTrue(h["ok"])  # liveness is independent of readiness
        finally:
            self.mcp_server._resolve_zmem_home = orig

    def test_compute_health_survives_system_exit(self):
        """_resolve_zmem_home raises SystemExit(2) on a missing/invalid ZMEM_HOME
        (it's a BaseException, not caught by bare `except Exception`). The health
        endpoint must degrade to store_resolved=False, not 500."""
        orig = self.mcp_server._resolve_zmem_home

        def _raise():
            raise SystemExit(2)
        self.mcp_server._resolve_zmem_home = _raise
        try:
            h = self.mcp_server._compute_health()
            self.assertFalse(h["store_resolved"], h)
            self.assertTrue(h["ok"])  # the server process is still alive
        finally:
            self.mcp_server._resolve_zmem_home = orig


@unittest.skipUnless(MCP_AVAILABLE,
                     "mcp package not installed (MCP server tests need it)")
class McpServerToolSurfaceTest(unittest.TestCase):
    """Invoke all 5 MCP tools through the ToolManager and assert their result
    shapes for success and error paths."""

    @classmethod
    def setUpClass(cls):
        # Isolated store + env. build_server() resolves store.py from ZMEM_HOME
        # (the repo root) and needs ZMEM_MCP_TOKEN (load_expected_token).
        cls.tmp = tempfile.mkdtemp(prefix="zmem-mcp-test-")
        cls.store_path = os.path.join(cls.tmp, "store.sqlite")
        cls._saved_env = {
            k: os.environ.get(k) for k in (
                "ZMEM_HOME", "ZMEM_STORE", "ZMEM_MCP_TOKEN",
                "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR", "ZMEM_DATA",
            )
        }
        os.environ["ZMEM_HOME"] = str(REPO_ROOT)
        os.environ["ZMEM_STORE"] = cls.store_path
        os.environ["ZMEM_MCP_TOKEN"] = "test-token-for-suite"
        os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        os.environ["ZMEM_MODELS_DIR"] = os.path.join(cls.tmp, "no-such-models")
        os.environ.pop("ZMEM_DATA", None)
        import mcp_server  # noqa: E402 — imported lazily after env is set
        cls.mcp_server = mcp_server
        cls.server = mcp_server.build_server(host="127.0.0.1", port=0, use_tls=False)

    @classmethod
    def tearDownClass(cls):
        import shutil
        for k, v in cls._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_local_fallback_renderer_matches_tier_marker_matrix(self):
        saved_path = list(sys.path)
        sys.path.insert(0, str(REPO_ROOT / "skills" / "memory" / "scripts"))
        try:
            from storelib.recall import _format_fenced_recall
        finally:
            sys.path[:] = saved_path

        cases = (
            ("project", False, "[tier=project]"),
            ("domain", False, "[tier=domain]"),
            ("fleet_host", False, "[tier=fleet_host]"),
            ("cross_project", False, "[tier=cross_project]"),
            ("user_global", False, "[tier=user_global]"),
            ("cross", False, "[tier=cross]"),
            ("unknown", False, "[tier=unknown]"),
            (None, False, "[tier=unknown]"),
            (None, True, None),
        )
        for index, (tier, legacy, expected_marker) in enumerate(cases):
            row = {
                "id": f"marker-{index}",
                "confidence": 0.9,
                "signal": "test",
                "namespace": "project:marker",
                "type": "lesson",
                "content": "tier marker parity",
            }
            if tier is not None:
                row["tier"] = tier
            canonical = _format_fenced_recall(
                [row], "header", legacy_injection_wire=legacy
            )
            fallback = self.mcp_server._local_fenced_recall(
                [row], "header", legacy_injection_wire=legacy
            )
            canonical_bullet = next(
                line for line in canonical.splitlines() if line.startswith("- ")
            )
            fallback_bullet = next(
                line for line in fallback.splitlines() if line.startswith("- ")
            )
            if expected_marker is None:
                self.assertNotIn("[tier=", canonical_bullet)
                self.assertNotIn("[tier=", fallback_bullet)
            else:
                self.assertIn(expected_marker, canonical_bullet)
                self.assertIn(expected_marker, fallback_bullet)


    # -- helpers ------------------------------------------------------------

    def _call(self, name: str, **args):
        """Invoke a tool through the ToolManager (context-free) and return the
        raw result. FastMCP tool closures return a dict, so this returns the
        dict directly (verified against mcp 1.28.1; requirements pin
        mcp>=1.28.1,<2.0.0)."""
        return asyncio.run(
            self.server._tool_manager.call_tool(name, args, context=None))

    def _ns(self):
        """A unique namespace per test method so tests never couple through the
        shared store (dedup/content/order-dependence). All tool tests share one
        store.sqlite (setUpClass), so scoping each test to its own namespace
        makes them order-independent and merge-safe."""
        return f"user:test-{uuid.uuid4().hex[:8]}"

    def _add(self, content="a reusable lesson for tests", type_="fact",
             tags=None, signal="none", namespace=None):
        return self._call("add", type=type_, content=content,
                          namespace=namespace or self._ns(),
                          tags=tags, signal=signal)

    def _add_test_signal(self, content, namespace=None):
        """Add with signal=test so confidence (0.9) clears recent's default
        min_confidence=0.5 filter. The plain add() helper uses signal=none
        (confidence 0.2, below the recall floor by design — #36 M3), which
        recent filters out by design."""
        return self._add(content=content, namespace=namespace or self._ns(),
                         signal="test")

    def test_namespace_less_mcp_reads_keep_legacy_store_wide_dispatch(self):
        calls = []
        original = self.mcp_server._run_store

        def capture(args, input_text=None):
            calls.append(list(args))
            return {"ok": True, "stdout": '{"results": [], "count": 0}',
                    "stderr": "", "returncode": 0}

        self.mcp_server._run_store = capture
        try:
            for namespace in (None, "*"):
                self._call("recall", query="legacy wildcard", namespace=namespace)
                self._call("recent", namespace=namespace)
                self._call("search", query="legacy wildcard", namespace=namespace)
        finally:
            self.mcp_server._run_store = original

        self.assertEqual(len(calls), 6, calls)
        for argv in calls:
            self.assertIn("--legacy-unscoped", argv, argv)
            self.assertNotIn("--namespace", argv, argv)

    def test_namespace_less_mcp_search_keeps_legacy_store_wide_results(self):
        query = f"mcpsearchprobe {uuid.uuid4().hex}"
        expected = set()
        for suffix in ("one", "two"):
            namespace = f"project:search-outside-{uuid.uuid4().hex}"
            stored = self._add_test_signal(
                content=f"{query} {suffix}", namespace=namespace)
            expected.add(stored["id"])

        for namespace in (None, "*"):
            result = self._call("search", query=query,
                                namespace=namespace, limit=10)
            with self.subTest(namespace=namespace):
                self.assertEqual(
                    {row["id"] for row in result["results"]}, expected, result)

    def test_scoped_token_rejects_omitted_and_wildcard_read_namespaces(self):
        token_file = os.path.join(self.tmp, "scoped-read-token.json")
        with open(token_file, "w", encoding="utf-8") as f:
            json.dump({"token": "scoped-read-secret",
                       "namespaces": ["project:allowed"]}, f)
        saved = {key: os.environ.get(key)
                 for key in ("ZMEM_MCP_TOKEN", "ZMEM_MCP_TOKEN_FILE")}
        os.environ.pop("ZMEM_MCP_TOKEN", None)
        os.environ["ZMEM_MCP_TOKEN_FILE"] = token_file
        calls = []
        original = self.mcp_server._run_store

        def capture(args, input_text=None):
            calls.append(list(args))
            return {"ok": True, "stdout": '{"results": [], "count": 0}',
                    "stderr": "", "returncode": 0}

        self.mcp_server._run_store = capture
        try:
            scoped = self.mcp_server.build_server(
                host="127.0.0.1", port=0, use_tls=False)
            for name, namespace in (
                ("recall", None), ("recall", "*"),
                ("recent", None), ("recent", "*"),
                ("search", None), ("search", "*"),
            ):
                args = {"namespace": namespace}
                if name in {"recall", "search"}:
                    args["query"] = "scoped wildcard refusal"
                result = asyncio.run(scoped._tool_manager.call_tool(
                    name, args, context=None))
                with self.subTest(tool=name, namespace=namespace):
                    self.assertEqual(result.get("error"),
                                     "namespace_not_allowed", result)
        finally:
            self.mcp_server._run_store = original
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertEqual(calls, [],
                         "scoped reads without an allowed namespace must not "
                         "reach the legacy-unscoped store path")

    def test_evidence_show_hides_missing_and_unassociated_ids_for_scoped_token(self):
        """Issue #171: scoped callers get one non-oracular denial shape."""
        token_file = os.path.join(self.tmp, "scoped-evidence-token.json")
        with open(token_file, "w", encoding="utf-8") as f:
            json.dump({"token": "scoped-evidence-secret",
                       "namespaces": ["project:allowed"]}, f)
        saved = {key: os.environ.get(key)
                 for key in ("ZMEM_MCP_TOKEN", "ZMEM_MCP_TOKEN_FILE")}
        os.environ.pop("ZMEM_MCP_TOKEN", None)
        os.environ["ZMEM_MCP_TOKEN_FILE"] = token_file
        calls = []
        original = self.mcp_server._run_store

        def missing_or_unassociated(args, input_text=None):
            calls.append(list(args))
            return {"ok": False, "stdout": "",
                    "stderr": "[zmem] evidence id not found\n", "returncode": 1}

        self.mcp_server._run_store = missing_or_unassociated
        try:
            scoped = self.mcp_server.build_server(
                host="127.0.0.1", port=0, use_tls=False)
            expected = {
                "error": "namespace_not_allowed", "namespace": "project:allowed",
                "detail": "evidence id is not associated with the requested namespace",
            }
            missing = asyncio.run(scoped._tool_manager.call_tool(
                "evidence_show", {"id": "missing-evidence",
                                  "namespace": "project:allowed"}, context=None))
            unassociated = asyncio.run(scoped._tool_manager.call_tool(
                "evidence_show", {"id": "unassociated-evidence",
                                  "namespace": "project:allowed"}, context=None))
            self.assertEqual(missing, expected)
            self.assertEqual(unassociated, expected)
            self.assertEqual(
                json.dumps(missing, sort_keys=True, separators=(",", ":")),
                json.dumps(unassociated, sort_keys=True, separators=(",", ":")),
                "scoped missing and unassociated responses must be byte-identical",
            )
            self.assertEqual(calls, [
                ["evidence", "scoped-show", "--namespace", "project:allowed",
                 "--id", "missing-evidence", "--limit", "100", "--json"],
                ["evidence", "scoped-show", "--namespace", "project:allowed",
                 "--id", "unassociated-evidence", "--limit", "100", "--json"],
            ])
        finally:
            self.mcp_server._run_store = original
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_evidence_show_keeps_unscoped_missing_id_error(self):
        original = self.mcp_server._run_store

        def missing(args, input_text=None):
            return {"ok": False, "stdout": "",
                    "stderr": "[zmem] evidence id not found\n", "returncode": 1}

        self.mcp_server._run_store = missing
        try:
            result = self._call("evidence_show", id="missing-evidence")
        finally:
            self.mcp_server._run_store = original
        self.assertEqual(result, {"error": "evidence id not found"})

    def test_evidence_for_keeps_unscoped_missing_memory_error(self):
        original = self.mcp_server._run_store

        def missing(args, input_text=None):
            return {"ok": False, "stdout": "",
                    "stderr": "memory id not found\n", "returncode": 1}

        self.mcp_server._run_store = missing
        try:
            result = self._call("evidence_for", memory_id="missing-memory")
        finally:
            self.mcp_server._run_store = original
        self.assertEqual(result, {"error": "memory id not found"})

    def test_evidence_for_hides_missing_and_foreign_memory_for_scoped_token(self):
        """Issue #171: evidence_for cannot expose global memory existence."""
        token_file = os.path.join(self.tmp, "scoped-evidence-for-token.json")
        with open(token_file, "w", encoding="utf-8") as f:
            json.dump({"token": "scoped-evidence-for-secret",
                       "namespaces": ["project:allowed"]}, f)
        saved = {key: os.environ.get(key)
                 for key in ("ZMEM_MCP_TOKEN", "ZMEM_MCP_TOKEN_FILE")}
        os.environ.pop("ZMEM_MCP_TOKEN", None)
        os.environ["ZMEM_MCP_TOKEN_FILE"] = token_file
        original = self.mcp_server._run_store

        def distinct_store_outcomes(args, input_text=None):
            memory_id = args[args.index("--memory-id") + 1]
            if memory_id == "missing-memory":
                return {"ok": False, "stdout": "",
                        "stderr": "[zmem] memory id not found\n", "returncode": 1}
            return {"ok": True, "stdout": json.dumps({
                "memory_id": "foreign-memory", "namespace": "project:foreign",
                "evidence": [{"id": "foreign-evidence", "excerpt": "must not leak"}],
            }), "stderr": "", "returncode": 0}

        self.mcp_server._run_store = distinct_store_outcomes
        try:
            scoped = self.mcp_server.build_server(
                host="127.0.0.1", port=0, use_tls=False)
            expected = {
                "error": "namespace_not_allowed", "namespace": None,
                "detail": "memory is not associated with an allowed namespace",
            }
            missing = asyncio.run(scoped._tool_manager.call_tool(
                "evidence_for", {"memory_id": "missing-memory"}, context=None))
            foreign = asyncio.run(scoped._tool_manager.call_tool(
                "evidence_for", {"memory_id": "foreign-memory"}, context=None))
            self.assertEqual(missing, expected)
            self.assertEqual(foreign, expected)
            self.assertEqual(
                json.dumps(missing, sort_keys=True, separators=(",", ":")),
                json.dumps(foreign, sort_keys=True, separators=(",", ":")),
                "scoped missing and foreign responses must be byte-identical",
            )
            self.assertNotIn("foreign-evidence", str(foreign))
            self.assertNotIn("project:foreign", str(foreign))
        finally:
            self.mcp_server._run_store = original
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_scoped_evidence_operational_failures_log_without_changing_denial(self):
        """Only the exact store marker is an expected scoped denial."""
        token_file = os.path.join(self.tmp, "scoped-evidence-operational-token.json")
        with open(token_file, "w", encoding="utf-8") as f:
            json.dump({"token": "scoped-evidence-secret", "namespaces": ["project:allowed"]}, f)
        saved = {key: os.environ.get(key)
                 for key in ("ZMEM_MCP_TOKEN", "ZMEM_MCP_TOKEN_FILE")}
        os.environ.pop("ZMEM_MCP_TOKEN", None)
        os.environ["ZMEM_MCP_TOKEN_FILE"] = token_file
        original = self.mcp_server._run_store

        def outcomes(args, input_text=None):
            value = args[args.index("--memory-id") + 1] if "--memory-id" in args else args[args.index("--id") + 1]
            if value in {"expected-memory", "expected-evidence"}:
                return {"ok": False, "stdout": "", "stderr": "namespace_not_allowed\n", "returncode": 1}
            if value in {"trace-memory", "trace-evidence"}:
                return {"ok": False, "stdout": "", "stderr": "Traceback: secret-token\n", "returncode": 1}
            return {"ok": False, "stdout": "", "stderr": "store.py timed out after 30s\n", "returncode": 124}

        self.mcp_server._run_store = outcomes
        try:
            scoped = self.mcp_server.build_server(host="127.0.0.1", port=0, use_tls=False)
            expected_for = {
                "error": "namespace_not_allowed", "namespace": None,
                "detail": "memory is not associated with an allowed namespace",
            }
            expected_show = {
                "error": "namespace_not_allowed", "namespace": "project:allowed",
                "detail": "evidence id is not associated with the requested namespace",
            }
            self.assertEqual(asyncio.run(scoped._tool_manager.call_tool(
                "evidence_for", {"memory_id": "expected-memory"}, context=None)), expected_for)
            self.assertEqual(asyncio.run(scoped._tool_manager.call_tool(
                "evidence_show", {"id": "expected-evidence", "namespace": "project:allowed"}, context=None)), expected_show)
            with self.assertLogs("zmem-mcp", level="WARNING") as logged:
                for memory_id in ("trace-memory", "timeout-memory"):
                    self.assertEqual(asyncio.run(scoped._tool_manager.call_tool(
                        "evidence_for", {"memory_id": memory_id}, context=None)), expected_for)
                for evidence_id in ("trace-evidence", "timeout-evidence"):
                    self.assertEqual(asyncio.run(scoped._tool_manager.call_tool(
                        "evidence_show", {"id": evidence_id, "namespace": "project:allowed"}, context=None)), expected_show)
            rendered = "\n".join(logged.output)
            self.assertEqual(
                rendered.count("zmem_mcp_scoped_evidence_lookup_failed"), 4
            )
            self.assertIn("failure_class=store_failure returncode=1", rendered)
            self.assertIn("failure_class=timeout returncode=124", rendered)
            self.assertNotIn("secret-token", rendered)
            self.assertNotIn("project:allowed", rendered)
        finally:
            self.mcp_server._run_store = original
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_unscoped_evidence_show_uses_one_composite_store_call(self):
        calls = []
        original = self.mcp_server._run_store

        def composite(args, input_text=None):
            calls.append(list(args))
            return {
                "ok": True,
                "stdout": json.dumps({
                    "id": "evidence-bridge", "associations": [
                        {"memory_id": "memory-bridge", "namespace": "project:bridge"},
                    ],
                }),
                "stderr": "",
                "returncode": 0,
            }

        self.mcp_server._run_store = composite
        try:
            result = self._call("evidence_show", id="evidence-bridge")
        finally:
            self.mcp_server._run_store = original
        self.assertEqual(result["associations"], [
            {"memory_id": "memory-bridge", "namespace": "project:bridge"},
        ])
        self.assertEqual(calls, [[
            "evidence", "show-with-associations", "--namespace", "",
            "--id", "evidence-bridge", "--limit", "100", "--json",
        ]])

    def test_evidence_selector_utf8_bounds_reject_before_store_subprocess(self):
        calls = []
        original = self.mcp_server._run_store

        def capture(args, input_text=None):
            calls.append(list(args))
            return {"ok": True, "stdout": "{}", "stderr": "", "returncode": 0}

        self.mcp_server._run_store = capture
        try:
            at_limit = "x" * 256
            self.assertEqual(
                self.mcp_server._bounded_evidence_selector(at_limit, "id"),
                (at_limit, None),
            )
            utf8_at_limit = "é" * 128
            self.assertEqual(len(utf8_at_limit.encode("utf-8")), 256)
            self.assertEqual(
                self.mcp_server._bounded_evidence_selector(utf8_at_limit, "id"),
                (utf8_at_limit, None),
            )
            for name, args, expected_error in (
                ("evidence_for", {"memory_id": "x" * 257},
                 "at most 256 UTF-8 bytes"),
                ("evidence_show", {"id": "x" * 257},
                 "at most 256 UTF-8 bytes"),
                ("evidence_show", {"id": "é" * 129},
                 "at most 256 UTF-8 bytes"),
                ("evidence_show", {"id": "ok", "namespace": "n" * 257},
                 "at most 256 UTF-8 bytes"),
                ("evidence_show", {"id": "ok", "namespace": " " * 257},
                 "at most 256 UTF-8 bytes"),
                ("evidence_show", {"id": chr(0)}, "must not contain NUL"),
                ("evidence_show", {"id": chr(0xD800)},
                 "must be valid UTF-8 text"),
            ):
                result = asyncio.run(self.server._tool_manager.call_tool(
                    name, args, context=None
                ))
                with self.subTest(tool=name, expected_error=expected_error):
                    self.assertIn(expected_error, result["error"])
            self.assertEqual(calls, [])
        finally:
            self.mcp_server._run_store = original

    # -- recall -------------------------------------------------------------

    def test_recall_success_returns_results_and_count(self):
        # Use a query term that actually appears in the content (FTS5 has no
        # stemming, so "testing" won't match "pytest"). A unique namespace per
        # test isolates it from other tests' rows on the shared store.
        # Use a grounded signal (test) so the row clears the recall confidence
        # floor — a 'none'-signal row now sits below the floor by design (#36 M3).
        ns = self._ns()
        self._add_test_signal(
            content="always run pytest before committing changes", namespace=ns)
        result = self._call("recall", query="pytest", namespace=ns, limit=5)
        self.assertIsInstance(result, dict)
        self.assertIn("results", result)
        self.assertIn("count", result)
        self.assertIsInstance(result["results"], list)
        self.assertGreaterEqual(result["count"], 1)
        if result["results"]:
            item = result["results"][0]
            for key in ("id", "type", "content"):
                self.assertIn(key, item)

    def test_recall_empty_query_returns_error(self):
        result = self._call("recall", query="", namespace=self._ns(), limit=5)
        self.assertIn("error", result)
        self.assertIn("query", result["error"])

    def test_recall_limit_is_clamped_to_hard_max(self):
        """limit=999 must be clamped to _HARD_LIMIT_MAX (50), not rejected.
        Seeds enough rows that the cap actually binds (count would exceed 50
        without clamping) — a bare empty-namespace count<=50 would be vacuous."""
        ns = self._ns()
        for i in range(55):
            self._add_test_signal(content=f"clamp seed row {i}", namespace=ns)
        result = self._call("recall", query="clamp", namespace=ns, limit=999)
        self.assertIsInstance(result, dict)
        self.assertIn("results", result)
        # The clamp caps at 50 even though 55 rows match and limit=999.
        self.assertLessEqual(result["count"], 50)
        self.assertEqual(result["count"], 50,
                         "limit=999 must be clamped to exactly the 50 hard max")

    # -- add ----------------------------------------------------------------

    def test_add_success_returns_stored(self):
        result = self._add(content="prefer small reviewable commits",
                           type_="lesson", signal="user")
        self.assertEqual(result.get("result"), "stored")
        # v13 (issue #65, 10.8): --json structured write result — the id is a
        # first-class field (no more raw stdout scraping).
        self.assertIn("id", result)
        self.assertRegex(result["id"], r"^[0-9a-f-]{36}$")

    def test_mcp_add_accepts_fleet_scope(self):
        result = self._call(
            "add", type="fact", content="fleet namespace write",
            namespace="fleet:dgx-spark", signal="test"
        )
        self.assertEqual(result.get("result"), "stored", result)

    def test_add_bad_type_returns_error(self):
        result = self._call("add", type="bogus", content="x", namespace=self._ns())
        self.assertIn("error", result)
        self.assertIn("type", result["error"])

    def test_add_empty_content_returns_error(self):
        result = self._call("add", type="fact", content="", namespace=self._ns())
        self.assertIn("error", result)
        self.assertIn("content", result["error"])

    def test_add_bad_signal_returns_error(self):
        result = self._call("add", type="fact", content="x",
                            namespace=self._ns(), signal="bogus")
        self.assertIn("error", result)
        self.assertIn("signal", result["error"])

    def test_add_long_content_is_rejected_not_truncated(self):
        # Content over _MAX_CONTENT_CHARS (65536) is REJECTED with a clear
        # error, not silently truncated. Previously MCP truncated at 32000
        # while ingest-jsonl rejected at 65536 — a 32k–65k row written here
        # was silently mangled and broke Tier-3 sync import elsewhere. All
        # write paths now enforce one cap consistently (#36 M17).
        cap = self.mcp_server._MAX_CONTENT_CHARS
        long_content = "z" * (cap + 1)
        result = self._call("add", type="fact", content=long_content,
                            namespace=self._ns())
        self.assertIn("error", result)
        self.assertIn(str(cap), result["error"])

    # -- search (alias of recall) ------------------------------------------

    def test_search_returns_same_shape_as_recall(self):
        ns = self._ns()
        self._add(content="search alias shape check", namespace=ns)
        search_result = self._call("search", query="alias", namespace=ns, limit=5)
        recall_result = self._call("recall", query="alias", namespace=ns, limit=5)
        # search delegates to recall, so the shape must be identical.
        self.assertEqual(set(search_result.keys()), set(recall_result.keys()))

    def test_search_is_keyword_only_not_hybrid_alias(self):
        """Issue #71 cleanup + PR-review PRR-007: search pins `--no-hybrid` +
        `--link-hops 0` (keyword-only, no link expansion) — NEVER a hybrid
        recall alias. Runtime pin: spy on the store subprocess argv via the
        same seam the concurrency tests use, so a dead literal or conditional
        argv construction still fails the test (a source-inspection assert
        cannot)."""
        captured = {}

        async def _spy(argv, **kwargs):
            captured["argv"] = list(argv)
            return {"ok": True, "returncode": 0, "stdout": '{"results": [], "count": 0}',
                    "stderr": ""}

        self.mcp_server._MAX_CONCURRENT_STORE = 1
        # Issue #286 review N-4: search draws from the READ pool — reset it
        # alongside the legacy alias so the planted seam takes effect.
        self.mcp_server._read_semaphore = None
        original = self.mcp_server._run_store_async
        self.mcp_server._run_store_async = _spy
        try:
            self._call("search", query="nonexistent-probe-zz",
                       namespace=self._ns(), limit=5)
        finally:
            self.mcp_server._run_store_async = original
            self.mcp_server._store_semaphore = None
            self.mcp_server._read_semaphore = None
        argv = captured.get("argv", [])
        self.assertTrue(argv, "search must invoke the store subprocess")
        self.assertIn("--no-hybrid", argv,
                      "search must pin --no-hybrid (keyword-only contract)")
        self.assertIn("--link-hops", argv)
        self.assertEqual(argv[argv.index("--link-hops") + 1], "0",
                         "search must pin --link-hops 0 (no link expansion)")

    def test_search_empty_query_returns_error(self):
        result = self._call("search", query="", namespace=self._ns(), limit=5)
        self.assertIn("error", result)

    # -- supersede ----------------------------------------------------------

    def test_supersede_success(self):
        ns = self._ns()
        # Use a grounded signal (test) so the row clears the recall confidence
        # floor — a 'none'-signal row now sits below the floor by design (#36 M3).
        self._add_test_signal(content="temporary fact to supersede", namespace=ns)
        # Recall to find the id of the just-added row.
        recalled = self._call("recall", query="temporary", namespace=ns, limit=5)
        self.assertGreater(recalled["count"], 0, "could not find added row to supersede")
        mid = recalled["results"][0]["id"]
        result = self._call("supersede", id=mid, reason="test supersede")
        self.assertEqual(result.get("result"), "superseded")
        self.assertEqual(result.get("id"), mid)

    def test_supersede_empty_id_returns_error(self):
        result = self._call("supersede", id="")
        self.assertIn("error", result)
        self.assertIn("id", result["error"])

    # -- issue #59, 4.5/4.7: taint + update + invalidate tools ------------

    def _add_for(self, content, namespace, signal="test"):
        result = self._call("add", type="fact", content=content,
                            namespace=namespace, signal=signal)
        self.assertEqual(result.get("result"), "stored", result)
        return result

    def test_add_accepts_valid_taint_override(self):
        ns = self._ns()
        result = self._call("add", type="fact",
                            content="web fetched content for taint override",
                            namespace=ns, signal="test", taint="untrusted_web")
        self.assertEqual(result.get("result"), "stored", result)

    def test_add_rejects_unknown_taint(self):
        ns = self._ns()
        result = self._call("add", type="fact",
                            content="row with unknown taint",
                            namespace=ns, signal="test", taint="banana")
        self.assertIn("error", result)
        self.assertIn("taint", result["error"])

    def test_update_success_is_append_only_via_lineage(self):
        ns = self._ns()
        self._add_for("original lesson alpha to update via mcp", ns)
        recalled = self._call("recall", query="original lesson alpha",
                              namespace=ns, limit=5)
        old_id = recalled["results"][0]["id"]

        result = self._call("update", id=old_id,
                            content="revised lesson beta via mcp",
                            taint="untrusted_web")
        self.assertEqual(result.get("result"), "updated", result)
        # v13 (issue #65, 10.8): structured write result — the replacement row
        # id + created_new flag (no more raw stdout scraping).
        self.assertIn("id", result)
        self.assertTrue(result.get("created_new"))

        # The OLD row is gone from live recall; the NEW content is findable.
        after = self._call("recall", query="revised lesson beta",
                           namespace=ns, limit=5)
        self.assertGreater(after["count"], 0, after)
        new_ids = [x["id"] for x in after["results"]]
        self.assertNotIn(old_id, new_ids,
                         "the replaced row must be tombstoned, not live")

    def test_update_refused_for_unknown_id(self):
        ns = self._ns()
        result = self._call("update",
                            id="00000000-0000-0000-0000-000000000000",
                            content="orphan content")
        self.assertIn("error", result)
        self.assertIn("no memory", result["error"])

    def test_update_rejects_unknown_taint(self):
        ns = self._ns()
        self._add_for("update taint validation target", ns)
        recalled = self._call("recall", query="update taint validation",
                              namespace=ns, limit=5)
        mid = recalled["results"][0]["id"]
        result = self._call("update", id=mid, content="x", taint="banana")
        self.assertIn("error", result)
        self.assertIn("taint", result["error"])

    def test_update_empty_content_returns_error(self):
        result = self._call("update", id="anything", content="")
        self.assertIn("error", result)
        self.assertIn("content", result["error"])

    def test_invalidate_success_removes_from_productive_recall(self):
        ns = self._ns()
        self._add_for("fact that becomes false and is invalidated", ns)
        recalled = self._call("recall", query="fact that becomes false",
                              namespace=ns, limit=5)
        mid = recalled["results"][0]["id"]

        result = self._call("invalidate", id=mid, reason="the API contract changed")
        self.assertEqual(result.get("result"), "invalidated", result)
        self.assertEqual(result.get("id"), mid)

        after = self._call("recall", query="fact that becomes false",
                           namespace=ns, limit=5)
        self.assertNotIn(mid, [x["id"] for x in after["results"]],
                         "invalidated row must be gone from live recall")

    def test_invalidate_requires_reason(self):
        result = self._call("invalidate", id="anything", reason="")
        self.assertIn("error", result)
        self.assertIn("reason", result["error"])

    def test_recall_items_carry_v9_provenance_fields(self):
        ns = self._ns()
        self._add_for("provenance shape probe quokka", ns)
        recalled = self._call("recall", query="provenance shape probe",
                              namespace=ns, limit=5)
        self.assertGreater(recalled["count"], 0, recalled)
        item = recalled["results"][0]
        for key in ("valid_from", "valid_until", "update_of", "taint"):
            self.assertIn(key, item, f"recall item missing {key}")

    # -- recent -------------------------------------------------------------

    def test_recent_returns_results(self):
        # signal=test → confidence 0.9, which clears recent's default
        # min_confidence=0.5 filter (signal=none → 0.3 would be filtered out).
        # Unique namespace so the >=3 assertion is about THIS test's rows only.
        ns = self._ns()
        for i in range(3):
            self._add_test_signal(content=f"recent row number {i}", namespace=ns)
        result = self._call("recent", namespace=ns, limit=10)
        self.assertIsInstance(result, dict)
        self.assertIn("results", result)
        self.assertGreaterEqual(result["count"], 3)

    def test_recent_limit_clamped(self):
        """limit=999 must be clamped to 50. Seeds enough rows that the cap
        binds (a bare empty-namespace count<=50 would be vacuous)."""
        ns = self._ns()
        for i in range(55):
            self._add_test_signal(content=f"recent clamp row {i}", namespace=ns)
        result = self._call("recent", namespace=ns, limit=999)
        self.assertIsInstance(result, dict)
        self.assertLessEqual(result["count"], 50)
        self.assertEqual(result["count"], 50,
                         "limit=999 must be clamped to exactly the 50 hard max")

    def test_search_never_expands_and_respects_hard_cap(self):
        """v11 final-critic: MCP search aliases the CLI recall subcommand, so
        without an explicit --link-hops 0 it would (a) diverge from the
        documented "search never expands" contract and (b) append up to 2
        link-expansion rows PAST the 50-row hard cap on a linked store. Seeds
        55 mutually-linked rows so both failure modes would bind."""
        ns = self._ns()
        for i in range(55):
            self._add_test_signal(
                content=f"search clamp seed row shared tokens {i}",
                namespace=ns)
        # PRR-003 (swarm PR review): the regression only bites if the seeded
        # rows actually LINKED (pairwise Jaccard 1.0 on the 6 shared tokens) —
        # assert the precondition so the no-expansion assertions below cannot
        # pass vacuously on a store with zero edges.
        conn = sqlite3.connect(self.store_path)
        try:
            n_links = conn.execute(
                "SELECT count(*) FROM memory_link ml JOIN memory m "
                "ON m.id = ml.src_id WHERE m.namespace = ?", (ns,)).fetchone()[0]
        finally:
            conn.close()
        self.assertGreater(
            n_links, 0,
            "precondition failed: seeded rows formed no links — the "
            "no-expansion assertions below would be vacuous")
        result = self._call("search", query="search clamp seed shared tokens",
                            namespace=ns, limit=999)
        self.assertIsInstance(result, dict)
        self.assertIn("results", result)
        self.assertLessEqual(result["count"], 50,
                             "hard cap must bound search output")
        for item in result["results"]:
            self.assertNotIn(
                "link_relation", item,
                "search never link-expands — expansion rows must not appear")

    def test_recent_empty_namespace_returns_empty_results(self):
        """An empty namespace returns a well-formed {results: [], count: 0}
        (the 'no-data' edge for recent — it has no required args, so this is
        the realistic non-happy path rather than a validation error)."""
        result = self._call("recent", namespace=self._ns(), limit=5)
        self.assertIsInstance(result, dict)
        self.assertIn("results", result)
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["results"], [])

    def test_recent_non_numeric_limit_is_rejected_at_schema(self):
        """A non-numeric limit is rejected by FastMCP's pydantic schema
        validation BEFORE _clamp_limit runs (limit is typed `int`). This is the
        realistic error path for recent (it has no required args): an invalid
        limit type raises a validation error rather than reaching the tool."""
        with self.assertRaises(Exception):
            # pydantic raises ValidationError (a ValueError subclass) on the
            # int coercion; the ToolManager propagates it from call_tool.
            self._call("recent", namespace=self._ns(), limit="not-a-number")

    def test_prefetch_tool_schema(self):
        """Issue #159 (Workstream H-2): the prefetch tool's pydantic schema —
        query/namespace/session_id/moment are REQUIRED (the store-side
        selector refuses an unattributed passive read), lane stays OPTIONAL
        (None must reach the selector as None, never a defaulted host lane),
        and ops_tokens defaults to []. Introspected through the same
        ToolManager the _call helper uses."""
        tools = {t.name: t.parameters
                 for t in self.server._tool_manager.list_tools()}
        self.assertIn("prefetch", tools,
                      f"prefetch tool missing from surface: {sorted(tools)}")
        params = tools["prefetch"]
        self.assertEqual(set(params.get("required", [])),
                         {"query", "namespace", "session_id", "moment"},
                         f"prefetch required args drifted: {params}")
        props = params.get("properties", {})
        # lane is accepted but optional — never defaulted to a host lane.
        self.assertIn("lane", props)
        self.assertNotIn("lane", params.get("required", []))
        self.assertIsNone(props["lane"].get("default"))
        # ops_tokens is an optional string array defaulting to [].
        self.assertIn("ops_tokens", props)
        self.assertNotIn("ops_tokens", params.get("required", []))
        self.assertEqual(props["ops_tokens"].get("type"), "array")
        self.assertEqual(props["ops_tokens"].get("default"), [])

        # session_start (issue #159 rework): the schema now exposes the
        # session attribution and lane pass-through parameters, both optional.
        self.assertIn("session_start", tools,
                      f"session_start tool missing from surface: {sorted(tools)}")
        ss_props = tools["session_start"].get("properties", {})
        self.assertIn("session_id", ss_props)
        self.assertIn("lane", ss_props)
        ss_required = tools["session_start"].get("required", [])
        self.assertNotIn("session_id", ss_required)
        self.assertNotIn("lane", ss_required)

    def test_recall_global_limit_reaches_the_strict_check(self):
        """Issue #769: FastMCP must list the argument (the client looks for it
        in the schema) and must not turn True or "2" into a number."""
        tools = {t.name: t.parameters
                 for t in self.server._tool_manager.list_tools()}
        for name in ("recall", "recall_preview"):
            self.assertIn("global_limit", tools[name]["properties"])
            self.assertNotIn("global_limit", tools[name].get("required", []))
        for bad in (True, "2", 1.5, -1, 51):
            answer = self._call("recall", query="q", namespace=self._ns(),
                                global_limit=bad)
            self.assertIn("global_limit must be", answer.get("error", ""), bad)
        answer = self._call("recall", query="q", namespace=self._ns(),
                            global_limit=0)
        self.assertNotIn("error", answer)

    # -- #36 M4: capture-mode auto + warning surfacing ---------------------

    def test_add_secret_content_redacted_and_warnings_surfaced(self):
        """MCP add defaults to --capture-mode auto, so secret-like content is
        redacted and a warning surfaces in the response (#36 M4)."""
        ns = self._ns()
        # A github PAT-shaped token (ghp_ + 36 alnum) matches SECRET_PATTERNS.
        result = self._call(
            "add", type="fact",
            content="deploy token: ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
            namespace=ns, signal="test")
        self.assertEqual(result.get("result"), "stored", result)
        # v13 (issue #65, 10.8): warnings are STRUCTURED objects — a redaction
        # carries {"type": "redacted", "count": N, "message": ...}.
        warnings = result.get("warnings") or []
        redaction_warnings = [
            w for w in warnings
            if isinstance(w, dict) and w.get("type") == "redacted"
        ]
        self.assertGreater(len(redaction_warnings), 0,
                           f"expected a redaction warning, got: {warnings}")
        self.assertGreater(redaction_warnings[0].get("count", 0), 0)
        # The warning never carries the secret itself.
        self.assertNotIn("ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
                         str(warnings))

    def test_add_secret_source_ref_returns_structured_error(self):
        """When source_ref itself carries secret-like text, auto mode now
        QUARANTINES (issue #180: store.py exit 0 with the shared quarantine
        envelope). The MCP server forwards that envelope — result
        "quarantined", id null — never a crash and never a stored row (#36
        M4 parity with the new contract)."""
        ns = self._ns()
        result = self._call(
            "add", type="fact",
            content="benign content with no secrets",
            namespace=ns, signal="test",
            source_ref="creds ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789")
        # Quarantine envelope forwarded — success path, not an error path.
        self.assertEqual(result.get("result"), "quarantined")
        self.assertIsNone(result.get("id"))
        warnings = result.get("warnings") or []
        self.assertTrue(any(w.get("type") == "quarantined"
                            and w.get("reason") == "source_ref_secret_like"
                            for w in warnings), warnings)
        self.assertNotIn("ghp_", json.dumps(result))

    def test_add_clean_content_no_warnings(self):
        """A clean add surfaces no SECRET-related warnings. (The test env has no
        embeddings model, so a degraded-embeddings notice may appear — that is
        unrelated to capture-mode secret detection and is filtered out here.)"""
        ns = self._ns()
        result = self._call("add", type="fact", content="a normal clean lesson",
                            namespace=ns, signal="test")
        self.assertEqual(result.get("result"), "stored", result)
        secret_warnings = [
            w for w in (result.get("warnings") or [])
            if isinstance(w, dict) and w.get("type") in ("redacted", "advisory")
            and ("secret" in str(w.get("message", "")).lower()
                 or "redacted" in str(w.get("message", "")).lower())
        ]
        self.assertEqual(secret_warnings, [],
                         f"clean content should not produce secret warnings: {secret_warnings}")

    # -- #39 E2: /health route registration ---------------------------------

    def test_health_route_is_registered(self):
        """The /health custom_route must actually be registered on the FastMCP
        server (not just defined as a function). Proves the decorator ran; a
        silent try/except degradation would leave no route. FastMCP stores
        custom routes in `_custom_starlette_routes` (mcp>=1.28.1)."""
        # Introspect the registered routes. The attribute name is an
        # implementation detail of FastMCP; check the documented one and fall
        # back to scanning for any /health-shaped route if it differs.
        routes = getattr(self.server, "_custom_starlette_routes", None)
        if routes is None:
            self.skipTest("FastMCP version does not expose _custom_starlette_routes; "
                          "route registration cannot be introspected")
        paths = [getattr(r, "path", None) for r in routes]
        self.assertIn("/health", paths,
                      f"/health route not registered. paths={paths}")

    # -- #36 M6: concurrency cap -------------------------------------------

    def test_concurrency_semaphore_bounds_subprocesses(self):
        """The asyncio.Semaphore caps concurrent store.py subprocesses. With
        max_concurrent=1 (forced small), concurrent recall calls serialize
        (at most one subprocess in flight at a time) (#36 M6).

        Seeds the store AND runs the concurrent gather inside ONE asyncio.run
        so the lazy semaphore is constructed and used on the same event loop
        (robust across Python versions — cubic-10)."""
        import asyncio
        # Issue #286: pools are split — pin BOTH bounds (the seed add draws
        # from the write pool, the recall gather from the read pool) and
        # reset BOTH lazy semaphores so they rebuild at 1 permit each.
        original = self.mcp_server._MAX_CONCURRENT_STORE
        original_read = self.mcp_server._MAX_CONCURRENT_READ
        original_write = self.mcp_server._MAX_CONCURRENT_WRITE
        self.mcp_server._MAX_CONCURRENT_STORE = 1
        self.mcp_server._MAX_CONCURRENT_READ = 1
        self.mcp_server._MAX_CONCURRENT_WRITE = 1
        self.mcp_server._store_semaphore = None
        self.mcp_server._read_semaphore = None
        in_flight = {"count": 0, "peak": 0}
        original_run_store = self.mcp_server._run_store

        def counting_run_store(args, input_text=None):
            in_flight["count"] += 1
            in_flight["peak"] = max(in_flight["peak"], in_flight["count"])
            try:
                return original_run_store(args, input_text=input_text)
            finally:
                in_flight["count"] -= 1

        self.mcp_server._run_store = counting_run_store
        try:
            ns = self._ns()

            async def seed_and_gather():
                # Seed within the same loop that gathers, so the semaphore is
                # built and acquired on one event loop (cubic-10).
                await self.server._tool_manager.call_tool(
                    "add",
                    {"type": "fact", "content": "seed row for concurrency test",
                     "namespace": ns, "signal": "test"},
                    context=None)
                tasks = [
                    self.server._tool_manager.call_tool(
                        "recall",
                        {"query": "seed", "namespace": ns, "limit": 5},
                        context=None)
                    for _ in range(4)
                ]
                return await asyncio.gather(*tasks)

            asyncio.run(seed_and_gather())
            # With max_concurrent=1, peak simultaneous _run_store calls must be 1.
            self.assertLessEqual(in_flight["peak"], 1,
                                 f"peak {in_flight['peak']} exceeded cap of 1")
        finally:
            self.mcp_server._run_store = original_run_store
            self.mcp_server._MAX_CONCURRENT_STORE = original
            self.mcp_server._MAX_CONCURRENT_READ = original_read
            self.mcp_server._MAX_CONCURRENT_WRITE = original_write
            self.mcp_server._store_semaphore = None
            self.mcp_server._read_semaphore = None

    def test_cancellation_does_not_release_permit_prematurely(self):
        """cubic-6: if a request is cancelled while its subprocess is running,
        the semaphore permit must NOT be freed until the worker actually
        completes — otherwise the concurrency cap is briefly exceeded. This
        ties release to the concurrent future (worker completion), not the
        asyncio wrapper future (which cancels immediately)."""
        import asyncio
        original = self.mcp_server._MAX_CONCURRENT_STORE
        # Issue #286: the direct _run_store_async call below draws from the
        # WRITE pool (default pool argument) — pin the write bound and reset
        # the lazy write semaphore so it rebuilds at 1 permit.
        original_write = self.mcp_server._MAX_CONCURRENT_WRITE
        self.mcp_server._MAX_CONCURRENT_STORE = 1
        self.mcp_server._MAX_CONCURRENT_WRITE = 1
        self.mcp_server._store_semaphore = None
        original_run_store = self.mcp_server._run_store
        # A blocking _run_store that waits on an event we control.
        release_event = {"go": False}

        def blocking_run_store(args, input_text=None):
            while not release_event["go"]:
                import time
                time.sleep(0.01)
            return original_run_store(args, input_text=input_text)

        self.mcp_server._run_store = blocking_run_store
        try:
            async def cancel_while_running():
                loop = asyncio.get_running_loop()
                sem = self.mcp_server._get_store_semaphore()
                # Start a call that acquires the single permit and blocks.
                task = asyncio.ensure_future(
                    self.mcp_server._run_store_async(["recall", "--query", "x"]))
                await asyncio.sleep(0.1)  # let it acquire + block in the worker
                # The permit is held; a second acquire must time out.
                try:
                    await asyncio.wait_for(sem.acquire(), timeout=0.3)
                    sem.release()
                    held = False
                except asyncio.TimeoutError:
                    held = True
                # Cancel the blocking task.
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                # Even AFTER cancellation, the permit must STILL be held until
                # the worker finishes (cubic-6: no premature release).
                try:
                    await asyncio.wait_for(sem.acquire(), timeout=0.3)
                    sem.release()
                    still_held_after_cancel = False
                except asyncio.TimeoutError:
                    still_held_after_cancel = True
                # Now release the worker; the permit should free.
                release_event["go"] = True
                await asyncio.sleep(0.3)
                return held, still_held_after_cancel

            held, still_held = asyncio.run(cancel_while_running())
            self.assertTrue(held, "permit must be held while worker runs")
            self.assertTrue(still_held,
                            "permit must STILL be held after cancellation until "
                            "the worker completes (cubic-6)")
        finally:
            release_event["go"] = True
            self.mcp_server._run_store = original_run_store
            self.mcp_server._MAX_CONCURRENT_STORE = original
            self.mcp_server._MAX_CONCURRENT_WRITE = original_write
            self.mcp_server._store_semaphore = None


@unittest.skipUnless(MCP_AVAILABLE,
                     "mcp package not installed (MCP server tests need it)")
class McpDefaultNamespaceTest(unittest.TestCase):
    """Issue #71 C: ZMEM_MCP_DEFAULT_NS — the opt-in configured default
    namespace for MCP writes. Unset → the historical user:global default
    (#65 10.1). A near-miss env value refuses with a structured error naming
    the env var. An explicit client namespace always wins."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="zmem-mcp-defns-")
        cls.store_path = os.path.join(cls.tmp, "store.sqlite")
        cls._saved_env = {
            k: os.environ.get(k) for k in (
                "ZMEM_HOME", "ZMEM_STORE", "ZMEM_MCP_TOKEN",
                "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR", "ZMEM_DATA",
                "ZMEM_MCP_DEFAULT_NS",
            )
        }
        os.environ["ZMEM_HOME"] = str(REPO_ROOT)
        os.environ["ZMEM_STORE"] = cls.store_path
        os.environ["ZMEM_MCP_TOKEN"] = "test-token-for-suite"
        os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        os.environ["ZMEM_MODELS_DIR"] = os.path.join(cls.tmp, "no-such-models")
        os.environ.pop("ZMEM_DATA", None)
        os.environ.pop("ZMEM_MCP_DEFAULT_NS", None)
        import mcp_server  # noqa: E402 — imported lazily after env is set
        cls.mcp_server = mcp_server
        cls.server = mcp_server.build_server(host="127.0.0.1", port=0, use_tls=False)
        # Initialize the schema: the near-miss-env test runs FIRST
        # (alphabetical method order) and its refused add never reaches
        # store.py, so the namespace probe would hit a table-less store.
        import subprocess
        env = {**os.environ,
               "ZMEM_MODELS_DIR": os.environ["ZMEM_MODELS_DIR"],
               "ZMEM_MODEL_AUTODOWNLOAD": "0",
               "PYTHONUTF8": "1"}
        subprocess.run(
            [sys.executable, str(REPO_ROOT / "skills" / "memory" / "scripts" / "store.py"),
             "stats"],
            capture_output=True, text=True, check=True, env=env)

    @classmethod
    def tearDownClass(cls):
        import shutil
        for k, v in cls._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _call(self, name: str, **args):
        return asyncio.run(
            self.server._tool_manager.call_tool(name, args, context=None))

    def _namespaces_with(self, marker: str) -> set[str]:
        conn = sqlite3.connect(self.store_path)
        try:
            rows = conn.execute(
                "SELECT namespace FROM memory WHERE content LIKE ?",
                (f"%{marker}%",)).fetchall()
            return {r[0] for r in rows}
        finally:
            conn.close()

    def test_add_omitted_namespace_defaults_to_user_global(self):
        os.environ.pop("ZMEM_MCP_DEFAULT_NS", None)
        marker = "defns-unset-default"
        res = self._call("add", type="fact", content=marker)
        self.assertNotIn("error", res, res)
        self.assertEqual(self._namespaces_with(marker), {"user:global"})

    def test_add_omitted_namespace_uses_env_default(self):
        os.environ["ZMEM_MCP_DEFAULT_NS"] = "project:github.com/zaxbysauce/zmem"
        marker = "defns-env-project"
        try:
            res = self._call("add", type="fact", content=marker)
            self.assertNotIn("error", res, res)
            self.assertEqual(self._namespaces_with(marker),
                             {"project:github.com/zaxbysauce/zmem"})
        finally:
            os.environ.pop("ZMEM_MCP_DEFAULT_NS", None)

    def test_add_env_default_near_miss_refuses_with_env_name(self):
        os.environ["ZMEM_MCP_DEFAULT_NS"] = "global"
        marker = "defns-env-nearmiss"
        try:
            res = self._call("add", type="fact", content=marker)
            self.assertIn("error", res, res)
            self.assertIn("ZMEM_MCP_DEFAULT_NS", str(res["error"]))
            self.assertEqual(self._namespaces_with(marker), set())
        finally:
            os.environ.pop("ZMEM_MCP_DEFAULT_NS", None)

    def test_add_explicit_namespace_beats_env_default(self):
        os.environ["ZMEM_MCP_DEFAULT_NS"] = "project:from-env"
        marker = "defns-explicit-wins"
        try:
            res = self._call("add", type="fact", content=marker,
                             namespace="user:test-explicit")
            self.assertNotIn("error", res, res)
            self.assertEqual(self._namespaces_with(marker),
                             {"user:test-explicit"})
        finally:
            os.environ.pop("ZMEM_MCP_DEFAULT_NS", None)


@unittest.skipUnless(MCP_AVAILABLE,
                     "mcp package not installed (MCP server tests need it)")
class McpCapturePolicyTest(unittest.TestCase):
    """Issue #180: the MCP `add` tool forwards the CLI's quarantine envelope
    verbatim (envelope-forwarding contract — the stub isolates the adapter;
    end-to-end remote-safety against the REAL store is pinned at
    test_add_secret_source_ref_returns_structured_error)."""

    QUARANTINE_STDOUT = json.dumps({
        "id": None,
        "result": "quarantined",
        "warnings": [{"type": "quarantined",
                      "reason": "source_ref_secret_like"}],
    })

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="zmem-mcp-quar-")
        cls._saved_env = {
            k: os.environ.get(k) for k in (
                "ZMEM_HOME", "ZMEM_STORE", "ZMEM_MCP_TOKEN",
                "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR", "ZMEM_DATA",
            )
        }
        os.environ["ZMEM_HOME"] = str(REPO_ROOT)
        os.environ["ZMEM_STORE"] = os.path.join(cls.tmp, "store.sqlite")
        os.environ["ZMEM_MCP_TOKEN"] = "test-token-for-quarantine-suite"
        os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        os.environ["ZMEM_MODELS_DIR"] = os.path.join(cls.tmp, "no-such-models")
        os.environ.pop("ZMEM_DATA", None)
        import mcp_server  # noqa: E402 — imported lazily after env is set
        cls.mcp_server = mcp_server
        cls.server = mcp_server.build_server(host="127.0.0.1", port=0,
                                             use_tls=False)

    @classmethod
    def tearDownClass(cls):
        import shutil
        for k, v in cls._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _call(self, name: str, **args):
        return asyncio.run(
            self.server._tool_manager.call_tool(name, args, context=None))

    def test_add_quarantine_result_is_remote_safe(self):
        argv_batches = []
        original = self.mcp_server._run_store

        def quarantining_run_store(args, input_text=None):
            argv_batches.append(list(args))
            return {"ok": True, "stdout": self.QUARANTINE_STDOUT,
                    "stderr": "", "returncode": 0}

        self.mcp_server._run_store = quarantining_run_store
        try:
            response = self._call(
                "add", type="fact", content="sshpass -p pw180A ssh host",
                namespace="user:global", source_ref="file:fixture-safe")
        finally:
            self.mcp_server._run_store = original

        # The write crossed the subprocess boundary in auto mode with a JSON
        # contract — the capture bar is the store's, never the adapter's.
        self.assertEqual(len(argv_batches), 1, argv_batches)
        argv = argv_batches[0]
        for token in ("--capture-mode", "auto", "--json"):
            self.assertIn(token, argv, argv)

        self.assertEqual(response.get("result"), "quarantined", response)
        self.assertIsNone(response.get("id"), response)
        self.assertEqual(response.get("warnings"),
                         [{"type": "quarantined",
                           "reason": "source_ref_secret_like"}], response)
        # Envelope-forwarding contract: the adapter passes the store's
        # structured result through verbatim (no local path or detail added).
        # Real end-to-end remote-safety (no credential in the response) is
        # pinned against the REAL store at test_add_secret_source_ref_...


if __name__ == "__main__":
    unittest.main(verbosity=2)
